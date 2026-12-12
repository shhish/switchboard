"""Dog walk history, door-pair inference and notification-only reminders."""

import asyncio
import json
from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from statistics import median

from ..errors import CapabilityError
from .advisor_inputs import forecast, rain_hours
from .evaluate import Unresolved, same, word_value
from .house import iso
from .journal import DAY, daytype, journal_text, unpack
from .learner import clock_minute, time_label
from .model import finite, wall_time

MOTION_S = 120
MIN_WALK = 300
MAX_WALK = 3 * 3600
COOLDOWN = 3 * 3600
FORBIDDEN = {"guests": True, "house_mode": "Vacation", "person_home": "away"}
DOOR_KINDS = ("lockState", "contact", "doorState")
KINDS = (*DOOR_KINDS, "motion")
RETURN_MATCH_S = 180
SCHEMA = """
CREATE TABLE IF NOT EXISTS home_dog_walks (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, ended REAL NOT NULL,
    duration_s INTEGER NOT NULL, confidence TEXT NOT NULL, source TEXT NOT NULL,
    note TEXT, status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS home_dog_walks_ended ON home_dog_walks(ended DESC,id DESC);
CREATE INDEX IF NOT EXISTS home_dog_walks_started ON home_dog_walks(started);
CREATE TABLE IF NOT EXISTS home_digest_walks (walk_id INTEGER PRIMARY KEY, day TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS advisor_meta (key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS home_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL,
    room TEXT, routine TEXT, source TEXT UNIQUE, context TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS home_journal_advisor_time ON home_journal(at DESC,id DESC);
CREATE TABLE IF NOT EXISTS home_insights (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
    evidence TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);

"""


@dataclass(frozen=True)
class Signal:
    at: float
    kind: str
    value: int
    previous: int | None = None
    outside: bool = False


def signal(at, kind, value, previous=None, actor=None):
    value = word_value(kind, value)
    if value in (0, 1):
        return Signal(at, kind, int(value), word_value(kind, previous), actor == "outside")
    return None


def observed_changes(signals, kind):
    """Normalize door contact and bolt observations to open=0 and closed=1."""
    changes = []
    for item in sorted((s for s in signals if s.kind == kind), key=lambda s: s.at):
        if item.previous == item.value:
            continue
        if changes and item.value == changes[-1].value and item.at - changes[-1].at <= 8:
            prior = changes[-1]
            changes[-1] = replace(
                prior,
                previous=prior.previous if prior.previous is not None else item.previous,
                outside=prior.outside or item.outside,
            )
            continue
        changes.append(item)
    if kind == "contact":
        changes = [
            replace(s, value=1 - s.value, previous=1 - s.previous if s.previous in (0, 1) else None)
            for s in changes
        ]
    return changes


def infer_pairs(signals):
    motion = sorted({s.at for s in signals if s.kind == "motion" and s.value == 1})
    door = sorted({s.at for s in signals if s.kind in ("contact", "doorState")})
    for kind in DOOR_KINDS:
        yield from pair_changes(observed_changes(signals, kind), motion, door)


def pair_changes(changes, motion, door):
    departure, relock, arrived = None, None, None
    for change in changes:
        at = change.at
        if change.value == 1:
            if departure is not None:
                relock = change
            elif change.previous == 0:
                before = bisect_right(motion, at) - 1
                if (
                    before >= 0
                    and at - MOTION_S <= motion[before]
                    and (arrived is None or motion[before] > arrived)
                ):
                    departure, relock = motion[before], change
            continue

        after = bisect_left(motion, at)
        if departure is not None and after < len(motion) and motion[after] <= at + MOTION_S:
            quiet_after = departure + MOTION_S
            quiet = (
                relock is None
                and bisect_right(motion, quiet_after) == after
                and bisect_right(door, quiet_after) == bisect_left(door, at)
            )
            if (relock and (relock.outside or relock.kind != "lockState")) or quiet:
                before = bisect_left(motion, departure)
                high = (
                    relock is not None
                    and relock.outside
                    and change.kind == relock.kind == "lockState"
                    and before > 0
                    and departure - motion[before - 1] <= MOTION_S
                )
                arrived = motion[after]
                # A short trip still used this return unlock. It cannot also
                # become the start of the next candidate.
                if MIN_WALK <= at - departure <= MAX_WALK:
                    yield departure, at, arrived, "high" if high else "low"
                departure, relock = None, None
                continue
        departure, relock = at, None


def public(row):
    return dict(row) | {"started": iso(row["started"]), "ended": iso(row["ended"])}


def ago(seconds):
    if seconds >= 3600:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 60)} min"


class DogWalks:
    def __init__(self, engine, history):
        self.engine, self.history = engine, history
        engine.advisor_db.schema.append(SCHEMA)
        self.next_tick = 0
        self.history_key = None
        self.history_until = 0
        self.relay_signals = []
        self.relay_gaps = []
        self.pending = deque(maxlen=1000)
        self.digest_walks = ()
        self.digest_revision = 0
        self.digest_refresh = asyncio.Lock()

    @property
    def zone(self):
        return self.engine.zone

    def selectors(self):
        model = self.engine.house.model
        settings = model.get("advisors", {}).get("dog_walk", {})
        variables = model["variables"]
        locks = [
            src["door_lock"]
            for src in variables.get("person_home", {}).get("sources", ())
            if "door_lock" in src
        ]
        foyer = variables.get("foyer_occupied", {}).get("sensors", ())
        lock = settings.get("lock") or (locks[0] if len(locks) == 1 else None)
        motion = settings.get("foyer") or (foyer[0] if len(foyer) == 1 else None)
        if settings.get("enabled") is not False and lock is not None and motion is not None:
            return lock, motion
        return ()

    def devices(self):
        eng = self.engine
        if not (selectors := self.selectors()):
            return {}, set()
        try:
            matches = [eng.index.accessories_for(sel) for sel in selectors]
        except Unresolved:
            return {}, set()
        if any(len(ids) != 1 for ids in matches):
            return {}, set()
        lock_id, motion_id = (ids[0] for ids in matches)
        lock_kinds = set(KINDS) - {"motion"}
        chars = {
            cid: c
            for aid, kinds in ((lock_id, lock_kinds), (motion_id, {"motion"}))
            for cid in eng.index.accessories[aid]["char_ids"]
            if (c := eng.index.chars[cid])["type"] in kinds
        }
        return chars, {lock_id, motion_id}

    def observe(self, event, at, stream, seq):
        if event.get("type") != "characteristic" or event.get("origin") not in (
            None,
            "notification",
            "poll",
            "write",
            "scene",
        ):
            return
        cid = event.get("characteristicId")
        char = self.engine.index.chars.get(cid)
        if not char or char["type"] not in KINDS or cid not in self.devices()[0]:
            return
        kind = char["type"]
        item = signal(at, kind, event.get("value"), char["value"], event.get("via"))
        if item is None or item.value == item.previous:
            return
        if item.previous is None and (kind != "motion" or event.get("origin") != "notification"):
            return
        eng = self.engine
        aid = char["accessory_id"]
        context = {
            name: eng.house.value(name)
            for name in FORBIDDEN
            if eng.house.records.get(name, {}).get("since", at) <= at
        }
        self.pending.append(
            dict(
                at=at,
                room=eng.index.accessories[aid]["room"],
                source=f"walk-signal:{stream}:{seq}" if seq is not None else None,
                accessory_id=aid,
                accessory=eng.index.label(aid),
                characteristic=kind,
                actor=event.get("via") or "unknown",
                context=context,
                to=item.value,
                **{"from": item.previous},
            )
        )

    def flush_signals(self, db, pending):
        with db:
            for entry in pending:
                self.engine.journal.record("walk_signal", db=db, **entry)

    @staticmethod
    def journal_data(db, start, end, aids):
        signals, exclusions = [], []
        if not aids:
            return signals, exclusions
        placeholders = ",".join("?" for _ in aids)
        filters = (
            "WHERE kind IN ('device','walk_signal') AND "
            f"json_extract(data,'$.accessory_id') IN ({placeholders}) AND at BETWEEN ? AND ?"
        )
        params = (*aids, start, end)
        rows = db.execute(
            f"SELECT * FROM main.home_journal {filters} UNION ALL "
            f"SELECT * FROM house.home_journal {filters} ORDER BY at,id",
            (*params, *params),
        )
        for row in rows:
            item = unpack(row)
            if any(same(item["context"].get(name), value) for name, value in FORBIDDEN.items()):
                exclusions.append(item["at"])
            kind = item.get("characteristic")
            if kind in KINDS and (
                event := signal(
                    item["at"], kind, item.get("to"), item.get("from"), item.get("actor")
                )
            ):
                if event.previous != event.value and (
                    item["kind"] != "device" or event.previous is not None
                ):
                    signals.append(event)
        return signals, exclusions

    def excluded(self, db, start, finish, excluded_at):
        if bisect_left(excluded_at, start) != bisect_right(excluded_at, finish):
            return True
        for name, value in FORBIDDEN.items():
            before = db.execute(
                "SELECT record FROM house.house_history WHERE name=? AND at<=? "
                "ORDER BY at DESC,id DESC LIMIT 1",
                (name, start),
            ).fetchone()
            if before and same(json.loads(before["record"])["to"], value):
                return True
            for row in db.execute(
                "SELECT record FROM house.house_history WHERE name=? AND at>? AND at<=?",
                (name, start, finish),
            ):
                if same(json.loads(row["record"])["to"], value):
                    return True
        return False

    async def relay_data(self, chars, start, end):
        data = await self.history.raw(chars, start, end)
        if data is None:
            return None
        rows, gaps = data
        return self.history_signals(chars, rows), gaps

    @staticmethod
    def history_signals(chars, rows, baselines=None):
        signals = []
        for cid, points in rows.items():
            kind = chars[cid]["type"]
            previous = baselines.get(cid) if baselines is not None else None
            for point in points:
                if point.get("origin") == "sample":
                    continue
                item = signal(
                    point["t"] / 1000, kind, point.get("value"), previous, point.get("via")
                )
                if item is None:
                    continue
                if item.previous != item.value and (
                    item.previous is not None
                    or (kind == "motion" and point.get("origin") == "notification")
                ):
                    signals.append(item)
                previous = item.value
            if baselines is not None:
                baselines[cid] = previous
        return signals

    async def walk_history(self, chars, start, end):
        data = await self.relay_data(chars, start, end)
        if data is not None:
            return data
        # HomeRelay can reject a multi-series request when just one series is missing.
        splits = [
            self.relay_data({cid: char}, start, end)
            for cid, char in chars.items()
            if char["type"] in KINDS
        ]
        reports = [report for report in await asyncio.gather(*splits) if report is not None]
        if reports:
            return (
                [signal for signals, _ in reports for signal in signals],
                [gap for _, gaps in reports for gap in gaps],
            )
        return None

    def match_rejection(self, db, started, duration):
        local = datetime.fromtimestamp(started, self.zone)
        minute = clock_minute(started, self.zone)
        return any(
            daytype(datetime.fromtimestamp(row["started"], self.zone)) == daytype(local)
            and abs((clock_minute(row["started"], self.zone) - minute + 720) % 1440 - 720) <= 30
            for row in db.execute(
                "SELECT started FROM home_dog_walks WHERE status='not_a_walk' "
                "AND started<? AND started>=? AND ABS(duration_s-?)<=300",
                (started, started - 21 * DAY, duration),
            )
        )

    async def scan(self, now, chars, aids):
        if not any(c["type"] == "motion" for c in chars.values()) or not any(
            c["type"] in DOOR_KINDS for c in chars.values()
        ):
            return
        # Keep enough overlap for a full pair and its surrounding motion after a restart.
        start = now - MAX_WALK - 3 * MOTION_S
        worker = self.engine.advisor_db
        signals, exclusions = await worker.run(self.journal_data, start, now, aids)
        # Fill missing reports even when another candidate in the same span is complete.
        # When the journal hasn't changed, there is no need to refetch the same window.
        mark = max((s.at for s in signals), default=None)
        key = (tuple(chars), mark)
        if self.history_key != key or now >= self.history_until:
            if self.history_key is not None and self.history_key[0] != key[0]:
                self.relay_signals, self.relay_gaps = [], []
            self.history_key = key
            self.history_until = now + 5 * 60
            history = await self.walk_history(chars, start, now + 0.001)
            if history is not None:
                self.relay_signals, self.relay_gaps = history
        signals += [s for s in self.relay_signals if start <= s.at <= now]
        await worker.run(self.save_pairs, now, signals, exclusions, self.relay_gaps[:])

    def save_pairs(self, db, now, signals, exclusions, gaps):
        for started, ended, arrived, confidence in infer_pairs(signals):
            if ended + MOTION_S > now or self.excluded(db, started, arrived, exclusions):
                continue
            if any(left < arrived and right > started for left, right in gaps):
                continue
            duration = round(ended - started)
            if self.match_rejection(db, started, duration):
                confidence = "low"
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute(
                    "SELECT 1 FROM home_dog_walks WHERE started<=? AND ended>=? AND duration_s>0",
                    (ended, started),
                ).fetchone():
                    continue
                manual = self.near_return(db, ended, "manual", point_only=True)
                if manual:
                    db.execute(
                        "UPDATE home_dog_walks SET started=?,ended=?,duration_s=? WHERE id=?",
                        (started, ended, duration, manual["id"]),
                    )
                    continue
                db.execute(
                    "INSERT INTO home_dog_walks(started,ended,duration_s,confidence,source,status) "
                    "VALUES (?,?,?,?,'inferred','pending')",
                    (started, ended, duration, confidence),
                )

    @staticmethod
    def near_return(db, ended, source=None, *, point_only=False):
        return db.execute(
            "SELECT * FROM home_dog_walks WHERE (? IS NULL OR source=?) AND status<>'not_a_walk' "
            "AND ended BETWEEN ? AND ? AND (?=0 OR duration_s=0) ORDER BY ABS(ended-?), id LIMIT 1",
            (source, source, ended - RETURN_MATCH_S, ended + RETURN_MATCH_S, point_only, ended),
        ).fetchone()

    async def list(self, since, limit):
        return await self.engine.advisor_db.run(self.read_walks, since, limit)

    @staticmethod
    def read_walks(db, since, limit):
        return [
            public(row)
            for row in db.execute(
                "SELECT * FROM home_dog_walks WHERE ended>=? ORDER BY ended DESC,id DESC LIMIT ?",
                (since, limit),
            )
        ]

    async def log(self, started, ended, note, ident=None):
        result = await self.engine.advisor_db.run(
            self.save_log, self.engine.clock(), started, ended, note, ident
        )
        await self.refresh_digest()
        return result

    def save_log(self, db, now, started, ended, note, ident):
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = None
            if ident is not None:
                row = db.execute("SELECT * FROM home_dog_walks WHERE id=?", (ident,)).fetchone()
                if row is None:
                    raise CapabilityError("not_found", "No walk has that id")
            else:
                candidate = self.near_return(db, ended if ended is not None else now)
                if candidate and (
                    started is None
                    or (
                        started <= candidate["ended"]
                        and (ended is None or ended >= candidate["started"])
                    )
                ):
                    row = candidate
                    if started is None:
                        ended = row["ended"]
            if ended is None:
                ended = row["ended"] if row else now
            if started is None:
                started = row["started"] if row else ended
            if not started <= ended <= now:
                raise CapabilityError(
                    "invalid_arguments", "Use a start at or before the end and no future times"
                )
            try:
                iso(started)
                iso(ended)
            except (ValueError, OverflowError, OSError):
                raise CapabilityError(
                    "invalid_arguments", "Walk times must be representable in UTC"
                ) from None
            note = journal_text(note, 500)
            if row:
                if row["status"] == "not_a_walk":
                    raise CapabilityError(
                        "invalid_arguments", "Confirm the rejected walk before editing it"
                    )
                if (
                    row["status"] == "confirmed"
                    and row["started"] == started
                    and row["ended"] == ended
                    and (note is None or row["note"] == note)
                ):
                    return public(row)
                cursor = db.execute(
                    "UPDATE home_dog_walks SET started=?,ended=?,duration_s=?,confidence='high',"
                    "source='corrected',status='confirmed',note=COALESCE(?,note) "
                    "WHERE id=? RETURNING *",
                    (started, ended, round(ended - started), note, row["id"]),
                )
            else:
                cursor = db.execute(
                    "INSERT INTO home_dog_walks"
                    "(started,ended,duration_s,confidence,source,note,status) "
                    "VALUES (?,?,?,'high','manual',?,'confirmed') RETURNING *",
                    (started, ended, round(ended - started), note),
                )
            return public(cursor.fetchone())

    async def update(self, ident, status):
        result = await self.engine.advisor_db.run(self.save_update, ident, status)
        await self.refresh_digest()
        return result

    @staticmethod
    def save_update(db, ident, status):
        with db:
            row = db.execute(
                "UPDATE home_dog_walks SET status=?,"
                "confidence=CASE WHEN ?='confirmed' THEN 'high' ELSE confidence END,"
                "source=CASE WHEN status<>? THEN 'corrected' ELSE source END "
                "WHERE id=? RETURNING *",
                (status, status, status, ident),
            ).fetchone()
        if row is None:
            raise CapabilityError("not_found", "No walk has that id")
        return public(row)

    @staticmethod
    def read_digest_walks(db):
        return db.execute(
            "SELECT id,ended,duration_s FROM home_dog_walks WHERE status<>'not_a_walk' "
            "AND NOT EXISTS (SELECT 1 FROM home_digest_walks WHERE walk_id=home_dog_walks.id) "
            "AND id NOT IN (SELECT value FROM house.home_digest_walk_receipts, "
            "json_each(walk_ids) WHERE type='integer') ORDER BY ended,id"
        ).fetchall()

    async def refresh_digest(self):
        async with self.digest_refresh:
            while True:
                revision = self.digest_revision
                walks = await self.engine.advisor_db.run(self.read_digest_walks)
                if revision == self.digest_revision:
                    self.digest_walks = walks
                    return

    def digest_line(self, cutoff):
        walks = [r for r in self.digest_walks if r["ended"] <= cutoff]
        if not walks and not self.selectors():
            return None, []
        times = ", ".join(f"{round(row['duration_s'] / 60)} min" for row in walks[:15])
        if len(walks) > 15:
            times += f", +{len(walks) - 15} more"
        summary = f"Walks: {len(walks)}" + (f" ({times})" if times else "")
        return summary, [row["id"] for row in walks]

    def consume_digest(self, walk_ids):
        consumed = set(walk_ids)
        self.digest_walks = [r for r in self.digest_walks if r["id"] not in consumed]
        self.digest_revision += 1

    def setting(self, name, default, maximum=None):
        house = self.engine.house
        if house.model["variables"].get(name, {}).get("unit") == "duration":
            value = house.value(name)
            if finite(value) and value > 0 and (maximum is None or value <= maximum):
                return value
        return default

    def usual_slot(self, db, now, day):
        recent = [
            datetime.fromtimestamp(row["started"], self.zone)
            for row in db.execute(
                "SELECT started FROM home_dog_walks WHERE started>=? AND started<? "
                "AND status<>'not_a_walk'",
                (
                    wall_time(day - timedelta(days=21), "00:00", self.zone),
                    wall_time(day, "00:00", self.zone),
                ),
            )
        ]
        upcoming = []
        for target in (day, day + timedelta(days=1)):
            slots = []
            # Merge nearby samples across the hour boundary before taking the median.
            for minute in sorted(
                local.hour * 60 + local.minute
                for local in recent
                if daytype(local) == daytype(target)
            ):
                if not slots or minute - slots[-1][0] > 60:
                    slots.append([])
                slots[-1].append(minute)
            for slot in slots:
                at = wall_time(target, time_label(round(median(slot))), self.zone)
                if now <= at <= now + 3 * 3600:
                    upcoming.append(at)
        return min(upcoming, default=None)

    @staticmethod
    def last_end(db, now):
        if db.execute(
            "SELECT 1 FROM house.home_notifications WHERE group_key='dog_walk_gap' "
            "AND at>? AND state NOT IN ('suppressed','resolved') LIMIT 1",
            (now - COOLDOWN,),
        ).fetchone():
            return None
        row = db.execute(
            "SELECT ended FROM home_dog_walks WHERE ended<=? AND status<>'not_a_walk' "
            "ORDER BY ended DESC LIMIT 1",
            (now,),
        ).fetchone()
        return row["ended"] if row else None

    def overdue_mode(self):
        house = self.engine.house
        return house.value("house_mode") == "Home" and house.value("time_of_day") in (
            "Morning",
            "Afternoon",
            "Evening",
        )

    async def overdue(self, now):
        eng = self.engine
        ended = await eng.advisor_db.run(self.last_end, now)
        gap = self.setting("dog_walk_gap", 6 * 3600)
        if not self.overdue_mode() or ended is None or now - ended <= gap:
            return
        group = "dog_walk_gap"
        eng.notify(
            f"{group}:{now}",
            "Dog walk",
            f"Last out {ago(now - ended)} ago",
            tier="normal",
            group=group,
            cooldown=COOLDOWN,
        )

    async def rain(self, now, day):
        group = "dog_walk_rain"
        slot = await self.engine.advisor_db.run(self.usual_slot, now, day)
        if slot is None or slot <= now:
            return
        slot_day = datetime.fromtimestamp(slot, self.zone).date()
        start = await self.rain_start(slot, now)
        if start is not None and self.engine.house.value("house_mode") == "Home":
            label = datetime.fromtimestamp(start, self.zone).strftime("%H:%M")
            self.engine.notify(
                f"{group}:{slot_day}",
                "Dog walk",
                f"Rain from {label}, go earlier?",
                tier="normal",
                group=group,
                expires_at=slot,
            )

    async def rain_start(self, slot, now):
        hours = await forecast(self.engine)
        return next(
            (start for start in rain_hours(hours, now, 3 * 3600) if start <= slot < start + 3600),
            None,
        )

    def deadline(self, day):
        minute = int(self.setting("sitter_deadline", 12 * 3600, DAY - 1) // 60)
        return wall_time(day, time_label(minute), self.zone)

    def lock_reachable(self, cid):
        eng = self.engine
        char = eng.index.chars.get(cid)
        accessory = eng.index.accessories.get(char["accessory_id"], {}) if char else {}
        return (
            eng.connected
            and eng.index_ready
            and accessory.get("reachability_known")
            and accessory.get("reachable") is True
        )

    def pending_door_activity(self, start, end, aids):
        return any(
            start <= e["at"] <= end
            and e["characteristic"] in DOOR_KINDS
            and e["accessory_id"] in aids
            for e in self.pending
        )

    async def sitter_evidence(self, now, day, chars, aids):
        """None means unknown coverage, False means observed activity."""
        eng = self.engine
        lock_ids = [cid for cid, c in chars.items() if c["type"] == "lockState"]
        if len(lock_ids) != 1 or not self.lock_reachable(lock_ids[0]):
            return None
        lock = lock_ids[0]
        door = {cid: c for cid, c in chars.items() if c["type"] in DOOR_KINDS}
        midnight = wall_time(day, "00:00", self.zone)
        if not self.covered_lock(lock, midnight):
            return None
        spans = []
        start = midnight
        while start < now:
            end = min(now, start + 6 * 3600)
            spans.append((start, end))
            start = end
        history = await asyncio.gather(*(self.history.raw(door, a, b) for a, b in spans))
        if not self.covered_lock(lock, midnight) or any(
            data is None or data[1] for data in history
        ):
            return None
        points = {cid: [] for cid in door}
        for rows, _ in history:
            for cid, samples in rows.items():
                points[cid].extend(samples)
        since = max(midnight, (eng.index.chars[lock].get("reachable_at") or 0) / 1000)
        report = eng.device_reports.reading(lock, since, now, points[lock], trusted_only=True)
        if report is None or word_value("lockState", report[1]) not in (0, 1):
            return None
        reported = word_value("lockState", report[1])
        if not same(reported, word_value("lockState", eng.index.chars[lock]["value"])):
            return None
        if self.history_signals(door, points):
            return False
        recent, _ = await eng.advisor_db.run(self.journal_data, midnight, eng.clock(), aids)
        if not self.covered_lock(lock, midnight) or not same(
            reported, word_value("lockState", eng.index.chars[lock]["value"])
        ):
            return None
        return not any(s.kind in DOOR_KINDS for s in recent) and not self.pending_door_activity(
            midnight, eng.clock(), aids
        )

    def covered_lock(self, cid, midnight):
        if not self.lock_reachable(cid):
            return False
        aid = self.engine.index.chars[cid]["accessory_id"]
        started = self.engine.device_reports.reachable_since.get(aid)
        return started is not None and started <= midnight

    @staticmethod
    def save_sitter_insight(db, now, day):
        with db:
            db.execute("DELETE FROM home_insights WHERE expires<=?", (now,))
            db.execute(
                "INSERT OR IGNORE INTO home_insights VALUES "
                "(?, 'sitter_check_unavailable', ?, ?, '[]', ?, ?)",
                (
                    f"insight_sitter_{day}",
                    "Sitter check unavailable",
                    "The lock needs a timestamped device report and continuous reachability "
                    "since local midnight.",
                    now,
                    now + 30 * DAY,
                ),
            )

    async def sitter(self, now, day, chars, aids):
        group = "dog_sitter"
        if now < self.deadline(day):
            return
        evidence = await self.sitter_evidence(now, day, chars, aids)
        checked_at = self.engine.clock()
        if (
            self.engine.house.value("house_mode") != "Vacation"
            or datetime.fromtimestamp(checked_at, self.zone).date() != day
        ):
            return
        if evidence is None:
            await self.engine.advisor_db.run(self.save_sitter_insight, checked_at, day)
        elif evidence:
            self.engine.notify(
                f"{group}:{day}",
                "Sitter check",
                "No one has been in yet today (sitter?)",
                tier="urgent",
                group=group,
                expires_at=wall_time(day + timedelta(days=1), "00:00", self.zone),
            )

    async def tick(self):
        eng = self.engine
        now = eng.clock()
        if now < self.next_tick:
            return
        self.next_tick = now + 60
        chars, aids = self.devices()
        if self.pending:
            pending = tuple(self.pending)
            await eng.advisor_db.run(self.flush_signals, pending)
            for entry in pending:
                if self.pending and self.pending[0] is entry:
                    self.pending.popleft()
        if chars and eng.connected and eng.index_ready:
            await self.scan(now, chars, aids)
        if aids or eng.advisor_db.path.is_file():
            await self.refresh_digest()
        mode = eng.house.value("house_mode")
        day = datetime.fromtimestamp(now, self.zone).date()
        if mode == "Vacation" and self.selectors():
            await self.sitter(now, day, chars, aids)
        if mode == "Home":
            if self.overdue_mode():
                await self.overdue(now)
            await self.rain(now, day)
