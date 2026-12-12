"""Build and run a daily lighting schedule from the observed home journal."""

import asyncio
import json
import logging
import random
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timedelta

from ..execution import Execution
from .evaluate import same
from .journal import REPLAY_ACTOR, daytype, unpack
from .learner import Pattern
from .model import finite, wall_time
from .risk import low_risk_accessory
from .store import MODEL_RECORD

log = logging.getLogger("switchboard.routines.replay")

REPLAY = "vacation_replay"
REPLAY_WRITE = ContextVar("replay_write", default=None)
OUTAGE_SECONDS = 120
SCHEMA = """
CREATE TABLE IF NOT EXISTS home_replay_days (
    day TEXT PRIMARY KEY, hash TEXT NOT NULL, status TEXT NOT NULL, plan TEXT NOT NULL,
    next_action INTEGER NOT NULL DEFAULT 0, touched TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS home_replay_off_retries (
    day TEXT NOT NULL, seq INTEGER NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL,
    PRIMARY KEY(day, seq));
CREATE TABLE IF NOT EXISTS home_replay_outages (
    start REAL PRIMARY KEY, finish REAL NOT NULL);
CREATE TABLE IF NOT EXISTS home_replay_ownership (
    accessory_id TEXT PRIMARY KEY, day TEXT NOT NULL, since REAL NOT NULL,
    values_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS home_replay_intents (
    accessory_id TEXT PRIMARY KEY, day TEXT NOT NULL, characteristic TEXT NOT NULL,
    value TEXT NOT NULL, before TEXT NOT NULL, since REAL NOT NULL, final BOOLEAN NOT NULL,
    seq INTEGER NOT NULL, stream TEXT NOT NULL, cursor INTEGER,
    observed BOOLEAN NOT NULL DEFAULT 0);
"""


def light_fields(row):
    """Apply replay only to writable characteristics of light services."""
    return {
        c["id"]: c
        for service in row.get("services", ())
        if service["type"] == "lightbulb"
        for c in service.get("characteristics", ())
        if c.get("writable") and c.get("readable", True)
    }


def replay_matches(settings, row):
    room = row.get("room") or ""
    if "lights" in settings:
        label = f"{room}/{row.get('name') or ''}".casefold()
        return label in {
            "/".join(part.strip().casefold() for part in name.split("/", 1))
            for name in settings["lights"]
        }
    return room.casefold() in {name.casefold() for name in settings.get("rooms", ())}


class VacationReplay:
    def __init__(self, engine):
        self.engine = engine
        self.db = engine.store.db
        self.db.executescript(SCHEMA)
        self.task = None
        self.tick_lock = asyncio.Lock()
        self.pending = None
        self.awaiting_history = False

    @property
    def settings(self):
        return self.engine.house.model.get("vacation_replay")

    @property
    def zone(self):
        return self.engine.zone

    def allowed(self):
        settings = self.settings
        if not settings or self.engine.paused():
            return False
        cond = settings["when"]
        person = self.engine.house.value("person_home")
        return (
            same(self.engine.house.value(cond["name"]), cond["is"])
            and person not in (None, "unknown")
            and (not settings["require_away"] or person == "away")
        )

    def history(self, name, start, stop):
        transitions = self.db.execute(
            "SELECT at,record FROM house_history WHERE name=? AND at>=? AND at<? ORDER BY at,id",
            (name, start, stop),
        ).fetchall()
        before = self.db.execute(
            "SELECT record FROM house_history WHERE name=? AND at<? "
            "ORDER BY at DESC,id DESC LIMIT 1",
            (name, start),
        ).fetchone()
        samples = self.db.execute(
            "SELECT at,json_extract(context,?) AS value FROM home_journal "
            "WHERE at>=? AND at<? AND json_type(context,?) NOT IN ('null') ORDER BY at,id",
            (f"$.{name}", start, stop, f"$.{name}"),
        )
        # Changes are authoritative where recorded. Snapshots also cover old journal data.
        initial = json.loads(before["record"])["to"] if before else None
        if initial is None and transitions:
            initial = json.loads(transitions[0]["record"])["from"]
        return sorted(
            [
                (start, initial),
                *((row["at"], row["value"]) for row in samples),
                *((row["at"], json.loads(row["record"])["to"]) for row in transitions),
            ],
            key=lambda pair: pair[0],
        )

    def qualifying(self, day):
        start = wall_time(day, "00:00", self.zone)
        evening = wall_time(day, "18:00", self.zone)
        stop = wall_time(day + timedelta(days=1), "00:00", self.zone)
        cond = self.settings["when"]
        for name, forbidden in (
            ("house_mode", "Vacation"),
            ("guests", True),
            ("maintenance", True),
            (cond["name"], cond["is"]),
        ):
            if any(same(value, forbidden) for _, value in self.history(name, start, stop)):
                return False
        presence = [*self.history("person_home", start, stop), (stop, None)]
        home_seconds = sum(
            max(0, end - max(at, evening))
            for (at, value), (end, _) in zip(presence, presence[1:], strict=False)
            if value == "home"
        )
        return home_seconds > (stop - evening) / 2

    def source_day(self, target):
        offsets = (7, 14, 21, *(i for i in range(1, 29) if i not in (7, 14, 21)))
        for offset in offsets:
            day = target - timedelta(days=offset)
            if daytype(day) == daytype(target) and self.qualifying(day):
                return day
        return None

    def device(self, aid):
        row = self.engine.index.accessories.get(aid)
        if (
            row
            and row.get("category") not in ("switch", "outlet")
            and replay_matches(self.settings, row)
            and low_risk_accessory(row)
            and any(service["type"] == "lightbulb" for service in row["services"])
        ):
            return row
        return None

    def characteristic(self, aid, field):
        device = self.device(aid)
        if not device:
            return None
        index = self.engine.index
        matches = [
            cid
            for cid in device["char_ids"]
            if index.chars[cid]["type"] == field
            and index.chars[cid]["service_type"] == "lightbulb"
            and index.chars[cid]["writable"]
        ]
        return matches[0] if len(matches) == 1 else None

    def permits_write(self, row, characteristic):
        return (
            self.allowed()
            and self.engine.connected
            and not self.awaiting_history
            and self.pending is not None
            and bool(self.active(self.pending["day"]))
            and row.get("category") not in ("switch", "outlet")
            and replay_matches(self.settings, row)
            and characteristic in light_fields(row)
        )

    def guard(self, row, characteristic, value):
        pending = REPLAY_WRITE.get()
        if pending is None:
            return False
        before = {
            cid: field["value"]
            for cid, field in light_fields(row).items()
            if field.get("value") is not None
        }
        if pending["final"]:
            owner = self.owner(row["id"])
            if (
                not owner
                or owner["day"] != pending["day"]
                or pending["touched"]
                or not self.matches_values(before, json.loads(owner["values_json"]))
            ):
                return False
        pending["since"] = int(self.engine.clock() * 1000) / 1000
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO home_replay_intents "
                "(accessory_id,day,characteristic,value,before,since,final,seq,stream,cursor) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    row["id"],
                    pending["day"],
                    characteristic,
                    json.dumps(value),
                    json.dumps(before),
                    pending["since"],
                    pending["final"],
                    pending["seq"],
                    self.engine.stream_store,
                    self.engine.event_cursor(),
                ),
            )
        return True

    @staticmethod
    def matches_values(current, expected):
        return bool(expected) and all(
            cid in current and same(current[cid], value) for cid, value in expected.items()
        )

    def owner(self, aid):
        return self.db.execute(
            "SELECT * FROM home_replay_ownership WHERE accessory_id=?", (aid,)
        ).fetchone()

    def owned_ids(self):
        return [
            row["accessory_id"]
            for row in self.db.execute("SELECT accessory_id FROM home_replay_ownership")
        ]

    def forget_light(self, aid, *, at=None):
        if (
            self.pending
            and self.pending["aid"] == aid
            and (at is None or at >= self.pending["since"])
        ):
            self.pending["touched"] = True
        with self.db:
            for table in ("home_replay_ownership", "home_replay_intents"):
                self.db.execute(
                    f"DELETE FROM {table} WHERE accessory_id=? AND (? IS NULL OR since<=?)",
                    (aid, at, at),
                )

    def observe(self, event, *, at, seq):
        if event.get("type") != "characteristic":
            return
        if event.get("origin") == "sample":
            return
        char = self.engine.index.chars.get(event.get("characteristicId"))
        if char and char["service_type"] == "lightbulb" and char["writable"]:
            if event.get("cause") == REPLAY_ACTOR:
                if seq is not None:
                    with self.db:
                        self.db.execute(
                            "UPDATE home_replay_intents SET observed=1 "
                            "WHERE characteristic=? AND value=? AND stream=? AND since<=? "
                            "AND (cursor IS NULL OR cursor<?)",
                            (
                                char["id"],
                                json.dumps(event.get("value")),
                                self.engine.stream_store,
                                at + 0.001,
                                seq,
                            ),
                        )
                return
            # Polls can repeat observations without any action having taken place.
            if event.get("origin") == "poll" and same(char["value"], event.get("value")):
                return
            self.forget_light(char["accessory_id"], at=at)

    def history_gap(self):
        if self.pending:
            self.pending["touched"] = True
        with self.db:
            for intent in self.db.execute("SELECT * FROM home_replay_intents").fetchall():
                self.advance_intent(intent)
                self.record(
                    intent["day"],
                    "write_uncertain",
                    seq=intent["since"],
                    accessory_id=intent["accessory_id"],
                    reason="unverified_history",
                )
            self.db.execute("DELETE FROM home_replay_intents")
            self.db.execute("DELETE FROM home_replay_ownership")
        self.awaiting_history = False

    def reconnect(self, cursor, previous_store, store):
        has_state = (
            self.owned_ids()
            or self.db.execute("SELECT 1 FROM home_replay_intents LIMIT 1").fetchone()
        )
        if has_state:
            if cursor is None or not store or store != previous_store:
                self.history_gap()
            else:
                self.awaiting_history = True

    def history_caught_up(self):
        if not self.awaiting_history:
            return
        for intent in self.db.execute("SELECT * FROM home_replay_intents").fetchall():
            aid = intent["accessory_id"]
            device = self.device(aid) if self.settings else None
            current = (
                {
                    cid: self.engine.index.chars[cid]["value"]
                    for cid in device["char_ids"]
                    if self.engine.index.chars[cid]["seen"]
                }
                if device and device["reachable"]
                else {}
            )
            expected = json.loads(intent["before"])
            expected[intent["characteristic"]] = json.loads(intent["value"])
            if intent["observed"] and self.matches_values(current, expected):
                with self.db:
                    self.advance_intent(intent)
                    self.confirm(intent)
            elif (
                intent["final"]
                and (owner := self.owner(aid))
                and self.matches_values(current, json.loads(owner["values_json"]))
            ):
                # The resumed stream shows no intervening write and the light is unchanged.
                # Keep the final off due, even if the previous request lost its receipt.
                with self.db:
                    self.db.execute("DELETE FROM home_replay_intents WHERE accessory_id=?", (aid,))
            else:
                self.forget_light(aid)
                with self.db:
                    self.advance_intent(intent)
                    self.record(
                        intent["day"],
                        "write_uncertain",
                        seq=intent["since"],
                        accessory_id=aid,
                        reason="unverified_write",
                    )
        self.awaiting_history = False

    def advance_intent(self, intent):
        self.db.execute(
            "UPDATE home_replay_days SET next_action=? WHERE day=? AND next_action=?",
            (intent["seq"] + 1, intent["day"], intent["seq"]),
        )
        self.db.execute(
            "DELETE FROM home_replay_off_retries WHERE day=? AND seq=?",
            (intent["day"], intent["seq"]),
        )

    def confirm(self, intent):
        aid, cid, day = intent["accessory_id"], intent["characteristic"], intent["day"]
        char = self.engine.index.chars.get(cid, {})
        value = json.loads(intent["value"])
        before = json.loads(intent["before"])
        owner = self.owner(aid)
        with self.db:
            if char.get("type") == "on" and value is False:
                self.db.execute("DELETE FROM home_replay_ownership WHERE accessory_id=?", (aid,))
            elif owner or (char.get("type") == "on" and same(before.get(cid), False)):
                values = json.loads(owner["values_json"]) if owner else {}
                self.db.execute(
                    "INSERT OR REPLACE INTO home_replay_ownership VALUES (?,?,?,?)",
                    (
                        aid,
                        max(day, owner["day"]) if owner else day,
                        intent["since"],
                        json.dumps({**before, **values, cid: value}),
                    ),
                )
            self.db.execute("DELETE FROM home_replay_intents WHERE accessory_id=?", (aid,))

    def preview(self, day):
        active = self.active(day.isoformat())
        if active:
            return json.loads(active["plan"])
        return self.build_plan(day)

    def build_plan(self, day):
        plan = {"date": day.isoformat(), "source_day": None, "actions": []}
        settings = self.settings
        if not settings:
            return {**plan, "reason": "not_configured"}
        source = self.source_day(day)
        if source is None:
            return {**plan, "reason": "no_source_day"}
        plan["source_day"] = source.isoformat()
        start = wall_time(source, "00:00", self.zone)
        stop = wall_time(source + timedelta(days=1), "00:00", self.zone)
        target_start = wall_time(day, "00:00", self.zone)
        latest = wall_time(day + timedelta(days=1), "01:00", self.zone)
        rng = random.Random(day.isoformat())
        actions = plan["actions"]
        labels = {}
        sessions = defaultdict(list)
        open_sessions = {}
        through = wall_time(source + timedelta(days=1), "01:00", self.zone)
        for row in self.db.execute(
            "SELECT * FROM home_journal WHERE kind='device' AND at>=? AND at<? ORDER BY at,id",
            (start, through),
        ):
            event = unpack(row)
            aid, field, value = (
                event.get("accessory_id"),
                event.get("characteristic"),
                event.get("to"),
            )
            if (
                event.get("actor") == REPLAY_ACTOR
                or event.get("category", "lightbulb") in {"switch", "outlet"}
                or event.get("service_type", "lightbulb") != "lightbulb"
                or field not in {"on", "brightness"}
                or not self.characteristic(aid, field)
            ):
                continue
            if field == "on":
                if not (type(value) in (bool, int) and value in (0, 1)):
                    continue
                value = bool(value)
            elif not finite(value):
                continue
            session = open_sessions.get(aid)
            if event["at"] >= stop and (session is None or (field == "on" and value)):
                continue
            labels[aid] = self.engine.index.label(aid)
            action = {
                "at": event["at"],
                "accessory_id": aid,
                "accessory": labels[aid],
                "characteristic": field,
                "value": value,
            }
            if session is None or (field == "on" and value):
                session = []
                sessions[aid].append(session)
                if field == "on" and value:
                    open_sessions[aid] = session
            session.append(action)
            if field == "on" and not value:
                open_sessions.pop(aid, None)

        for groups in sessions.values():
            previous_end = target_start
            bases = []
            for session in groups:
                local = datetime.fromtimestamp(session[0]["at"], self.zone)
                base = (
                    wall_time(day, local.strftime("%H:%M"), self.zone)
                    + local.second
                    + local.microsecond / 1e6
                )
                bases.append(base)
            for i, (session, base) in enumerate(zip(groups, bases, strict=True)):
                source_at = session[0]["at"]
                duration = session[-1]["at"] - source_at
                # Put jitter within the available space between adjacent sessions.
                next_base = bases[i + 1] if i + 1 < len(bases) else latest
                lower = max(previous_end, base - settings["jitter_s"])
                upper = min(
                    latest - duration, max(base, next_base - duration), base + settings["jitter_s"]
                )
                if lower > upper:
                    # A fold can collapse two source sessions onto the same local time.
                    plan.setdefault("skipped_sessions", []).append(
                        {
                            "accessory_id": session[0]["accessory_id"],
                            "source_at": source_at,
                            "reason": "session_conflict",
                        }
                    )
                    continue
                at = rng.uniform(lower, upper)
                for action in session:
                    actions.append({**action, "at": round(at + (action["at"] - source_at), 3)})
                previous_end = at + duration
        actions.sort(key=lambda action: action["at"])
        if actions:
            off_at = min(actions[-1]["at"] + 1800, latest)
            actions.extend(
                {
                    "at": off_at,
                    "accessory_id": aid,
                    "accessory": labels[aid],
                    "characteristic": "on",
                    "value": False,
                    "final": True,
                }
                for aid in sorted({action["accessory_id"] for action in actions})
            )
        return plan

    def record(self, day, action, *, seq=None, **data):
        self.engine.journal.record(
            "replay",
            routine=REPLAY,
            replay_date=day,
            actor=REPLAY_ACTOR,
            action=action,
            source=f"replay:{day}:{action}:{seq if seq is not None else ''}",
            **data,
        )

    def active(self, day=None):
        if day is not None:
            return self.db.execute(
                "SELECT * FROM home_replay_days WHERE status='running' AND day=?", (day,)
            ).fetchone()
        return next(iter(self.active_days()), None)

    def active_days(self):
        return self.db.execute(
            "SELECT * FROM home_replay_days WHERE status='running' ORDER BY day"
        ).fetchall()

    def stop(self, row, reason):
        with self.db:
            self.db.execute(
                "UPDATE home_replay_days SET status='finished', plan='{}', touched='[]' "
                "WHERE day=?",
                (row["day"],),
            )
            self.db.execute("DELETE FROM home_replay_off_retries WHERE day=?", (row["day"],))
            self.db.execute("DELETE FROM home_replay_ownership WHERE day=?", (row["day"],))
            self.db.execute("DELETE FROM home_replay_intents WHERE day=?", (row["day"],))
            self.record(row["day"], "stop", reason=reason)

    def state_changed(self, *, arrival=False, unknown=False, model_hash=None):
        rows = self.active_days()
        if not rows:
            return
        blocked = arrival or unknown or not self.allowed()
        for row in rows:
            model_changed = model_hash is not None and row["hash"] != model_hash
            if blocked or model_changed:
                if self.task and self.task is not asyncio.current_task():
                    self.task.cancel()
                reason = (
                    "person_home"
                    if arrival or unknown
                    else "model_changed"
                    if model_changed
                    else "condition_changed"
                )
                self.stop(row, reason)

    def skipped_session(self, day, session):
        self.engine.journal.record(
            "replay",
            routine=REPLAY,
            replay_date=day,
            actor=REPLAY_ACTOR,
            action="session",
            source=f"replay:{day}:session:{session['accessory_id']}:{session['source_at']}",
            status="skipped",
            **session,
        )

    def start(self, day, version, now):
        if self.db.execute(
            "SELECT 1 FROM home_replay_days WHERE day=?", (day.isoformat(),)
        ).fetchone():
            return None
        plan = self.build_plan(day)
        actions = plan["actions"]
        # A first activation does not backfill old lighting events.
        cursor = next((i for i, a in enumerate(actions) if a["at"] >= now), len(actions))
        status = "running" if cursor < len(actions) else "finished"
        with self.db:
            self.db.execute(
                "INSERT INTO home_replay_days(day,hash,status,plan,next_action) VALUES (?,?,?,?,?)",
                (
                    day.isoformat(),
                    version["hash"],
                    status,
                    json.dumps(plan) if status == "running" else "{}",
                    cursor,
                ),
            )
            self.record(day.isoformat(), "start", source_day=plan["source_day"])
            for session in plan.get("skipped_sessions", ()):
                self.skipped_session(day.isoformat(), session)
            if not plan["source_day"]:
                self.engine.learner.save(
                    Pattern(
                        "vacation_replay",
                        (day.isoformat(),),
                        "Vacation replay has no source day",
                        "No day with confirmed home presence qualified in the last 28 days.",
                        [],
                        1,
                    ),
                    now,
                )
            if status == "finished":
                self.record(day.isoformat(), "stop", reason=plan.get("reason", "no_actions_due"))
        return self.active(day.isoformat()) if status == "running" else None

    def schedule(self):
        if not self.settings:
            return
        if self.task and not self.task.done():
            # The engine can keep ticking while a slow HomeRelay write is pending.
            if self.can_tick():
                self.record_tick(self.engine.clock())
            return
        self.task = asyncio.create_task(self.tick())
        self.task.add_done_callback(self.finished)

    @staticmethod
    def finished(task):
        if not task.cancelled() and (error := task.exception()):
            log.error("Vacation replay tick failed (%s)", type(error).__name__)

    async def tick(self):
        async with self.tick_lock:
            await self.run_tick()

    def can_tick(self):
        return (
            self.allowed()
            and self.engine.connected
            and self.engine.index_ready
            and not self.awaiting_history
        )

    def record_tick(self, now):
        previous = self.engine.store.meta("replay_last_tick")
        with self.db:
            if previous is not None and now - float(previous) > OUTAGE_SECONDS:
                self.db.execute(
                    "INSERT OR IGNORE INTO home_replay_outages VALUES (?,?)", (float(previous), now)
                )
            self.engine.store.set_meta("replay_last_tick", now)
        return float(previous) if previous is not None else None

    async def run_tick(self):
        self.state_changed()
        if not self.can_tick():
            return
        version = self.engine.store.version(routine=MODEL_RECORD, status="active")
        if not version:
            return
        now = self.engine.clock()
        day = datetime.fromtimestamp(now, self.zone).date()
        previous = self.record_tick(now)
        cutoff = day - timedelta(days=30)
        with self.db:
            self.db.execute(
                "DELETE FROM home_replay_days WHERE day<? AND status='finished'",
                (cutoff.isoformat(),),
            )
            self.db.execute(
                "DELETE FROM home_replay_outages WHERE finish<?",
                (wall_time(cutoff, "00:00", self.zone),),
            )
        self.state_changed(model_hash=version["hash"])
        midnight = wall_time(day, "00:00", self.zone)
        yesterday = self.db.execute(
            "SELECT 1 FROM home_replay_days WHERE day=? AND hash=?",
            ((day - timedelta(days=1)).isoformat(), version["hash"]),
        ).fetchone()
        start = now
        if previous is not None:
            start = midnight if yesterday else max(min(previous, now), midnight)
        self.start(day, version, start)
        await self.run_due(version, now)

    async def write(self, day, version, action, seq):
        from .engine import StepFailed

        aid, field, value = action["accessory_id"], action["characteristic"], action["value"]
        cid = self.characteristic(aid, field)
        if cid is None:
            return "skipped", "device_changed"
        if not self.active(day) or not self.allowed():
            return "skipped", "condition_changed"
        owner = self.owner(aid)
        final = action.get("final", False)
        if final and (not owner or owner["day"] != day):
            return "skipped", "device_not_owned"
        pending = {
            "aid": aid,
            "day": day,
            "touched": False,
            "final": final,
            "since": int(self.engine.clock() * 1000) / 1000,
            "seq": seq,
        }
        self.pending = pending
        token = REPLAY_WRITE.set(pending)
        try:
            await self.engine.call_tool(
                {"run_id": f"{REPLAY}:{day}", "actor": REPLAY_ACTOR},
                {
                    **version,
                    "routine": REPLAY,
                    "scopes": ["home:control"],
                    "approved_by": "vacation replay (low risk)",
                },
                "home_set",
                {"accessory_id": aid, "action": "set", "characteristic": cid, "value": value},
                Execution.new("routine", f"{REPLAY}:{day}"),
            )
        except StepFailed as exc:
            if exc.code == "replay_state_changed":
                self.forget_light(aid)
                return "skipped", exc.code
            if exc.code == "replay_stopped":
                return "skipped", exc.code
            return "failed", exc.code
        finally:
            REPLAY_WRITE.reset(token)
            self.pending = None
        intent = self.db.execute(
            "SELECT * FROM home_replay_intents WHERE accessory_id=?", (aid,)
        ).fetchone()
        if intent:
            if not pending["touched"] and self.active(day):
                self.confirm(intent)
            else:
                with self.db:
                    self.db.execute("DELETE FROM home_replay_intents WHERE accessory_id=?", (aid,))
        return "done", None

    def log_action(self, day, seq, action, status, reason):
        self.record(
            day,
            "action",
            seq=seq,
            scheduled_at=action["at"],
            accessory_id=action["accessory_id"],
            accessory=action["accessory"],
            status=status,
            characteristic=action["characteristic"],
            value=action["value"],
            reason=reason,
            final=bool(action.get("final")),
        )

    def due_actions(self, now):
        due = []
        for row in self.active_days():
            day = row["day"]
            schedule = json.loads(row["plan"])["actions"]
            for seq, action in enumerate(schedule[row["next_action"] :], row["next_action"]):
                if action["at"] > now:
                    break
                due.append((action["at"], day, seq, 0, action))
            for retry in self.db.execute(
                "SELECT * FROM home_replay_off_retries WHERE day=? AND due<=?", (day, now)
            ):
                seq = retry["seq"]
                due.append((retry["due"], day, seq, retry["attempts"], schedule[seq]))
        return sorted(due, key=lambda item: item[:4])

    def missed(self, at):
        return (
            self.db.execute(
                "SELECT 1 FROM home_replay_outages WHERE start<=? AND finish>? LIMIT 1", (at, at)
            ).fetchone()
            is not None
        )

    async def run_due(self, version, now):
        for _, day, seq, attempts, action in self.due_actions(now):
            if not self.allowed():
                self.state_changed()
                return
            if not self.engine.connected or not self.engine.index_ready or self.awaiting_history:
                return
            if not self.active(day):
                continue
            final = action.get("final")
            if not final and self.missed(action["at"]):
                status, reason = "skipped", "missed"
            else:
                status, reason = await self.write(day, version, action, seq)
            with self.db:
                label = f"{seq}.retry.{attempts}" if attempts else seq
                self.log_action(day, label, action, status, reason)
                if final and status == "failed":
                    self.db.execute(
                        "INSERT OR REPLACE INTO home_replay_off_retries VALUES (?,?,?,?)",
                        (day, seq, self.engine.clock() + 60, attempts + 1),
                    )
                elif attempts:
                    self.db.execute(
                        "DELETE FROM home_replay_off_retries WHERE day=? AND seq=?", (day, seq)
                    )
                if not attempts:
                    self.db.execute(
                        "UPDATE home_replay_days SET next_action=? WHERE day=?", (seq + 1, day)
                    )
        for row in self.active_days():
            complete = row["next_action"] >= len(json.loads(row["plan"])["actions"])
            if (
                complete
                and not self.db.execute(
                    "SELECT 1 FROM home_replay_off_retries WHERE day=?", (row["day"],)
                ).fetchone()
            ):
                self.stop(row, "finished")
