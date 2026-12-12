"""Deterministic home patterns and proposed changes from journal evidence."""

import asyncio
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from math import ceil
from pathlib import Path
from statistics import median

import yaml

from ..errors import CapabilityError
from ..execution import ulid
from .evaluate import Unresolved, same
from .journal import DAY, REPLAY_ACTOR, daytype, journal_guard, journal_text, manual, unpack
from .language import DAYS, SECURE_TARGETS, Loader, RoutineError, canonical, parse, walk_steps
from .model import finite, parse_model, wall_time
from .period import anchored, clamp, sun_times
from .rhythms import DAYTYPES, Rhythms, presence, probabilities, rhythm_rows, slot_time
from .store import MODEL_RECORD
from .validator import check

SCHEMA = """
CREATE TABLE IF NOT EXISTS home_insights (
    id TEXT PRIMARY KEY, signature TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    title TEXT NOT NULL, detail TEXT NOT NULL, evidence TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS home_suggestions (
    id TEXT PRIMARY KEY, signature TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    why TEXT NOT NULL, proposed_change TEXT NOT NULL, evidence TEXT NOT NULL,
    confidence REAL NOT NULL, support INTEGER NOT NULL, status TEXT NOT NULL,
    dismissed_signature TEXT, created REAL NOT NULL, updated REAL NOT NULL,
    note TEXT, receipt TEXT);
CREATE INDEX IF NOT EXISTS home_suggestions_signature ON home_suggestions(signature,updated DESC);
CREATE INDEX IF NOT EXISTS home_suggestions_status ON home_suggestions(status,updated DESC);
"""
MIN_CONFIDENCE = 0.6
CLOSED_RETENTION = 180 * DAY


@dataclass
class Pattern:
    kind: str
    shape: tuple
    title: str
    why: str
    rows: list
    confidence: float
    proposal: dict | None = None
    support: int | None = None

    @property
    def signature(self):
        return sha256(canonical([self.kind, self.shape]).encode()).hexdigest()


def clock_minute(at, zone):
    local = datetime.fromtimestamp(at, zone)
    return local.hour * 60 + local.minute


def time_label(minute):
    minute %= 1440
    return f"{minute // 60:02d}:{minute % 60:02d}"


def window(rows, width, zone):
    """Find the densest circular clock window, favoring distinct days in a tie."""
    times = sorted((clock_minute(row["at"], zone), row["id"], row) for row in rows)
    extended = times + [(minute + 1440, ident, row) for minute, ident, row in times]
    best, best_score = [], (0, 0)
    j = 0
    day_counts = defaultdict(int)
    for i, (anchor, _, row) in enumerate(times):
        while j < len(extended) and extended[j][0] <= anchor + width:
            day_counts[local_date(extended[j][2], zone)] += 1
            j += 1
        score = j - i, len(day_counts)
        if score > best_score:
            best = [item[2] for item in extended[i:j]]
            best_score = score
        day = local_date(row, zone)
        day_counts[day] -= 1
        if not day_counts[day]:
            del day_counts[day]
    return best


def local_date(row, zone):
    return datetime.fromtimestamp(row["at"], zone).date()


def dates(rows, zone):
    return {local_date(row, zone) for row in rows}


def covered_by(rows, period, samples, zone):
    if period is not None:
        return [r for r in rows if r["context"]["time_of_day"] == period]
    center = center_minute(samples, zone)
    return [r for r in rows if abs((clock_minute(r["at"], zone) - center + 720) % 1440 - 720) <= 45]


def center_minute(rows, zone):
    first = clock_minute(rows[0]["at"], zone)
    offsets = [(clock_minute(r["at"], zone) - first + 720) % 1440 - 720 for r in rows]
    return round(first + median(offsets)) % 1440


def describe_action(row):
    char, target = row["characteristic"], row["to"]
    if char in {"on", "active"}:
        return "on" if target else "off"
    return f"{char} to {target}"


def step_for(row):
    char, target = row["characteristic"], row["to"]
    device = row["accessory_id"]
    if char in {"lockTarget", "doorTarget"}:
        if char == "lockTarget":
            action = "locked" if target == 1 else "unlocked"
        else:
            action = "closed" if target == 1 else "open"
        return {"home.set_secure": {"device": device, "target": action}}
    value = {"on": bool(target)} if char in {"on", "active"} else {char: target}
    return {"home.set": {"device": device, **value}}


def temperature_band(row):
    temp = row["context"].get("temp_f")
    return int(temp // 10) * 10 if finite(temp) else None


class HomeLearner:
    def __init__(self, engine):
        self.engine = engine
        self.journal = engine.journal
        self.db = self.journal.db
        self.db.executescript(SCHEMA)
        self.rhythms = Rhythms(self.journal)
        path = self.db.execute("PRAGMA database_list").fetchone()["file"]
        self.read_uri = Path(path).as_uri() + "?mode=ro"
        self.feedback = asyncio.Lock()
        self.compacting = False

    @property
    def zone(self):
        return self.engine.zone

    async def tick(self):
        eng = self.engine
        now = eng.clock()
        local = datetime.fromtimestamp(now, self.zone)
        day = local.date().isoformat()
        if self.compacting or eng.store.meta("journal_compaction_day") != day:
            self.compacting = self.journal.compact(now)
            if not self.compacting:
                eng.store.set_meta("journal_compaction_day", day)
        if (
            (local.hour, local.minute) >= (3, 40)
            and eng.store.meta("home_learning_day") != day
            and not self.feedback.locked()
        ):
            async with self.feedback:
                await self.learn(now, nightly=day)

    async def learn(self, now, *, nightly=None):
        last = self.engine.store.meta("home_learned_at")
        if not nightly and last is not None and 0 <= now - float(last) < 600:
            raise CapabilityError("rate_limited", "Home learning can run once every 10 minutes")
        analysis = LearningAnalysis(self.engine)
        patterns, rhythms, observations = await asyncio.to_thread(
            analysis.compute, self.read_uri, now
        )
        with self.db:
            self.rhythms.replace(rhythms)
            self.db.execute("DELETE FROM home_insights WHERE expires<=?", (now,))
            self.db.execute(
                "DELETE FROM home_suggestions WHERE "
                "status IN ('accepted','dismissed','superseded') AND updated<?",
                (now - CLOSED_RETENTION,),
            )
            ids = [
                self.save(pattern, now) for pattern in sorted(patterns, key=lambda p: p.signature)
            ]
            active = {ident for ident in ids if ident}
            pending = self.db.execute("SELECT id FROM home_suggestions WHERE status='new'")
            for row in pending.fetchall():
                if row["id"] not in active:
                    self.db.execute(
                        "UPDATE home_suggestions SET status='superseded', updated=? WHERE id=?",
                        (now, row["id"]),
                    )
            if nightly:
                self.meta("home_learning_day", nightly)
            self.meta("home_learned_at", now)
        issues = self.update_sensor_issues(now, observations)
        return {"insights": len(patterns), "suggestions": len(active), "sensor_issues": issues}

    def update_sensor_issues(self, now, observations):
        engine = self.engine
        count = 0
        for item in observations:
            room, active, *detail = item
            if room not in engine.house.sensors:
                continue
            # Motion may have arrived while the read-only analysis was running.
            last = engine.house.records.get(room, {}).get("evidence", {}).get("last_occupied")
            if active and last and datetime.fromisoformat(last).timestamp() > now:
                continue
            with journal_guard("update a silent sensor issue"), self.db:
                if engine.issues.observe("silent_sensor", room, active, now, *detail, room=room):
                    count += 1
        return count

    def meta(self, key, value):
        self.db.execute(
            "INSERT INTO routine_meta VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def save(self, pattern, now):
        signature = pattern.signature
        evidence = sorted({row["id"] for row in pattern.rows})
        payload = json.dumps(evidence)
        self.db.execute(
            "INSERT INTO home_insights VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(signature) DO UPDATE SET evidence=excluded.evidence, "
            "detail=excluded.detail, "
            "expires=CASE WHEN evidence<>excluded.evidence THEN excluded.expires ELSE expires END",
            (
                "insight_" + ulid(now),
                signature,
                pattern.kind,
                pattern.title,
                pattern.why,
                payload,
                now,
                now + 30 * DAY,
            ),
        )
        if not pattern.proposal:
            return None
        support = pattern.support if pattern.support is not None else len(evidence)
        previous = self.db.execute(
            "SELECT * FROM home_suggestions WHERE signature=? "
            "ORDER BY updated DESC,rowid DESC LIMIT 1",
            (signature,),
        ).fetchone()
        dismissal = self.db.execute(
            "SELECT support FROM home_suggestions WHERE dismissed_signature=? AND updated>? "
            "ORDER BY updated DESC,rowid DESC LIMIT 1",
            (signature, now - 60 * DAY),
        ).fetchone()
        if dismissal and support < 2 * dismissal["support"]:
            return None
        accepted = self.db.execute(
            "SELECT updated FROM home_suggestions WHERE signature=? AND status='accepted' "
            "ORDER BY updated DESC LIMIT 1",
            (signature,),
        ).fetchone()
        if accepted and not self.has_new_evidence(pattern, accepted["updated"]):
            return None
        proposal = json.dumps(pattern.proposal)
        if previous:
            status = previous["status"]
            if status == "snoozed" and now - previous["updated"] < 7 * DAY:
                return None
            if status in {"new", "snoozed"}:
                self.db.execute(
                    "UPDATE home_suggestions SET status='new',title=?,why=?,proposed_change=?,"
                    "evidence=?,confidence=?,support=?,updated=? WHERE id=?",
                    (
                        pattern.title,
                        pattern.why,
                        proposal,
                        payload,
                        pattern.confidence,
                        support,
                        now,
                        previous["id"],
                    ),
                )
                return previous["id"]
        ident = "suggestion_" + ulid(now)
        self.db.execute(
            "INSERT INTO home_suggestions "
            "(id,signature,kind,title,why,proposed_change,evidence,confidence,support,"
            "status,created,updated) "
            "VALUES (?,?,?,?,?,?,?,?,?,'new',?,?)",
            (
                ident,
                signature,
                pattern.kind,
                pattern.title,
                pattern.why,
                proposal,
                payload,
                pattern.confidence,
                support,
                now,
                now,
            ),
        )
        return ident

    def has_new_evidence(self, pattern, since):
        rows = [row for row in pattern.rows if row["at"] > since]
        if pattern.kind == "false_off":
            return len(rows) >= 3
        if pattern.kind == "override_pattern":
            return len({row["run"] for row in rows}) >= 4
        if pattern.kind == "manual_habit":
            return len(dates(rows, self.zone)) >= 4
        return sum(row["kind"] == "skip" for row in rows) >= 4

    def forget(self, start, stop):
        """Remove detailed rows and derived objects that refer to their evidence."""
        with self.db:
            clause = "SELECT id FROM home_journal WHERE at>=? AND at<?"
            for table in ("home_insights", "home_suggestions"):
                self.db.execute(
                    f"DELETE FROM {table} WHERE EXISTS ("
                    f"SELECT 1 FROM json_each({table}.evidence) WHERE value IN ({clause}))",
                    (start, stop),
                )
            count = self.db.execute(
                "DELETE FROM home_journal WHERE at>=? AND at<?", (start, stop)
            ).rowcount
            self.db.execute(
                "DELETE FROM journal_presence WHERE started>=? AND started<?", (start, stop)
            )
            self.db.execute("DELETE FROM journal_writes WHERE at>=? AND at<?", (start, stop))
            self.rhythms.replace(())
        return count


class LearningAnalysis:
    def __init__(self, engine):
        self.zone = engine.zone
        self.index = deepcopy(engine.index)
        self.scenes = deepcopy(engine.scenes)
        self.versions = deepcopy(engine.versions)
        self.model = deepcopy(engine.house.model)
        self.model_version = engine.store.version(routine=MODEL_RECORD, status="active")
        self.values = engine.house.values()
        self.sensors = deepcopy(engine.house.sensors)
        self.clear_since = dict(engine.house.clear_since)
        self.location = engine.evaluator.location
        # Validation with no author reads registry declarations, never policy or storage.
        self.core = engine.core

    def compute(self, read_uri, now):
        kinds = ("override", "false_off", "routine", "skip", "device")
        history = defaultdict(list)
        with closing(sqlite3.connect(read_uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            for row in db.execute(
                "SELECT * FROM home_journal WHERE at>=? AND at<=? AND kind IN (?,?,?,?,?) "
                "ORDER BY at,id",
                (now - 21 * DAY, now, *kinds),
            ):
                entry = unpack(row)
                if entry.get("actor") != REPLAY_ACTOR:
                    history[row["kind"]].append(entry)
            occupancy = presence(db, now, self.zone, self.clear_since)
            rhythms = rhythm_rows(db, now, occupancy, self.zone)
            open_issues = {
                row["key"].partition(":")[2]: row["opened_at"]
                for row in db.execute(
                    "SELECT key,opened_at FROM home_issues "
                    "WHERE kind='silent_sensor' AND detected=1"
                )
            }
        patterns = [
            *self.override_patterns(history),
            *self.false_off_patterns(history, now),
            *self.manual_patterns(history),
            *self.routine_health(history, now),
        ]
        return patterns, rhythms, self.silent_sensors(occupancy, now, open_issues)

    def routine_yaml(self, source, base_hash=None):
        try:
            definition = parse(source)
        except RoutineError:
            return None
        _, problems, _ = check(
            self.core, definition, self.index, self.scenes, None, self.model, self.values
        )
        if not problems:
            return {
                "type": "routine_yaml",
                "yaml": source,
                "base_hash": base_hash,
                "routine": definition["routine"],
            }
        return None

    def model_yaml(self, version, model):
        source = yaml.safe_dump(model, sort_keys=False)
        try:
            parse_model(source)
        except RoutineError:
            return None
        return {"type": "model_yaml", "yaml": source, "base_hash": version["hash"]}

    def override_patterns(self, history):
        groups = defaultdict(list)
        for row in history["override"]:
            groups[
                row["routine"],
                row["accessory_id"],
                row["characteristic"],
                canonical(row["to"]),
                row["context"]["time_of_day"],
            ].append(row)
        for shape, rows in groups.items():
            routine, _, _, _, period = shape
            samples = window(rows, 120, self.zone)
            days = dates(samples, self.zone)
            run_ids = {row["run"] for row in samples}
            if len(run_ids) < 4:
                continue
            center = center_minute(samples, self.zone)
            opportunities = {
                row["run"]
                for row in history["routine"]
                if row["routine"] == routine
                and row["context"]["time_of_day"] == period
                and abs(
                    (clock_minute(row.get("started_at", row["at"]), self.zone) - center + 720)
                    % 1440
                    - 720
                )
                <= 75
            } | run_ids
            confidence = len(run_ids) / len(opportunities)
            if confidence < MIN_CONFIDENCE:
                continue
            row = samples[-1]
            proposal = self.period_adjustment(samples, period) or self.extra_branch(samples, period)
            action = describe_action(row)
            yield Pattern(
                "override_pattern",
                (*shape, row["room"]),
                f"Repeated override of {routine}",
                f"{row['accessory']} was set {action} after {len(run_ids)} of "
                f"{len(opportunities)} comparable runs on {len(days)} days in the last 21 days.",
                samples,
                confidence,
                proposal,
                len(run_ids),
            )

    def period_adjustment(self, rows, period):
        version = self.model_version
        if not version or not period:
            return None
        model = yaml.load(version["yaml"], Loader=Loader)
        raw = model.get("variables", {}).get("time_of_day", {})
        rows_by_day = defaultdict(list)
        for row in rows:
            boundary = row["context"].get("period_started")
            if boundary is not None and 0 <= row["at"] - boundary <= 3600:
                if local_date(row, self.zone) == datetime.fromtimestamp(boundary, self.zone).date():
                    rows_by_day[row["context"]["daytype"]].append(row)
        schedule = version["definition"]["variables"].get("time_of_day", {}).get("schedule", [])
        for kind, samples in sorted(rows_by_day.items(), key=lambda item: (-len(item[1]), item[0])):
            change_days = set(range(5) if kind == "weekday" else (5, 6))
            if len(dates(samples, self.zone)) < 4 or len(samples) / len(rows) < MIN_CONFIDENCE:
                continue
            old_minute = clock_minute(samples[0]["context"]["period_started"], self.zone)
            new_minute = (max(clock_minute(r["at"], self.zone) for r in samples) // 15 + 1) * 15
            if not old_minute < new_minute < 1440:
                continue
            # Change only a matching clock boundary, leaving sunrise/sunset rules intact.
            source = deepcopy(model)
            target = source["variables"]["time_of_day"]
            for index, entry in enumerate(raw.get("schedule", [])):
                parsed = schedule[index]
                days = set(parsed["days"])
                if (
                    entry["value"] != period
                    or entry["start"].keys() != {"at"}
                    or parsed["start"]["at"] != time_label(old_minute)
                    or not days & change_days
                    or any(
                        clock_minute(r["context"]["period_started"], self.zone) != old_minute
                        or local_date(r, self.zone).weekday() not in days
                        for r in samples
                    )
                ):
                    continue
                if self.boundary_conflict(
                    schedule,
                    index,
                    dates(samples, self.zone),
                    days & change_days,
                    old_minute,
                    new_minute,
                ):
                    continue
                edited = {
                    "value": period,
                    "start": {"at": time_label(new_minute)},
                    "days": [DAYS[d] for d in sorted(days & change_days)],
                }
                remaining = days - change_days
                kept = (
                    [{**entry, "days": [DAYS[d] for d in sorted(remaining)]}] if remaining else []
                )
                target["schedule"][index : index + 1] = [*kept, edited]
                proposal = self.model_yaml(version, source)
                if proposal:
                    return {
                        **proposal,
                        "summary": f"Move {period} from {time_label(old_minute)} "
                        f"to {time_label(new_minute)} on {kind}s.",
                    }
        return None

    def boundary_conflict(self, schedule, index, evidence_days, weekdays, old, new):
        # Check evidence dates and the next two weeks of occurrences for seasonal
        # rules. Light-dependent rules can fall anywhere inside their time bounds.
        latest = max(evidence_days)
        relevant = evidence_days | {latest + timedelta(days=i) for i in range(1, 15)}
        for day in sorted(d for d in relevant if d.weekday() in weekdays):
            low = wall_time(day, time_label(old), self.zone)
            high = wall_time(day, time_label(new), self.zone)
            for i, other in enumerate(schedule):
                if i == index or day.weekday() not in other["days"]:
                    continue
                rule = other["start"]
                for offset in (-1, 0, 1):
                    anchor = day + timedelta(days=offset)
                    solar = sun_times(anchor, *self.location, self.zone) if self.location else None
                    bounds = self.boundary_bounds(anchor, rule, solar)
                    if bounds is None:
                        return True
                    if bounds[0] <= high and low <= bounds[1]:
                        return True
        return False

    def boundary_bounds(self, day, rule, solar):
        early = anchored(day, rule["earliest"], self.zone, solar) if "earliest" in rule else None
        late = anchored(day, rule["latest"], self.zone, solar) if "latest" in rule else None
        if "dark" in rule or "light" in rule:
            start = wall_time(day, "00:00", self.zone)
            end = wall_time(day + timedelta(days=1), "00:00", self.zone)
            if solar:
                noon = solar.solar_noon.timestamp()
                start, end = (noon, end) if "dark" in rule else (start, noon)
            return max(start, early) if early is not None else start, late or end
        at = anchored(day, rule, self.zone, solar)
        resolved = clamp(at, early, late) if at is not None else late
        return (resolved, resolved) if resolved is not None else None

    def extra_branch(self, samples, period):
        row = samples[-1]
        routine, room = row["routine"], row["room"]
        version = self.versions.get(routine)
        if version and period and room and all(room in r["context"]["occupied"] for r in samples):
            source = yaml.load(version["yaml"], Loader=Loader)
            occupied = {"variable": {"name": room, "is": "occupied"}}
            empty = {"variable": {"name": room, "is": "empty"}}
            condition = {"all": [occupied, {"variable": {"name": "time_of_day", "is": period}}]}
            addition = {
                "if": condition,
                "then": [{"wait": "5m"}, {"if": condition, "then": [step_for(row)]}],
            }
            branch = self.occupied_branch(version["definition"], source, room, occupied, empty)
            if branch is not None and addition not in branch:
                branch.append(addition)
                proposal = self.routine_yaml(
                    yaml.safe_dump(source, sort_keys=False), version["hash"]
                )
                if proposal:
                    return proposal
        return {
            "type": "diff_summary",
            "summary": f"Review an extra branch for {row['accessory']} ({describe_action(row)}) "
            f"around {time_label(center_minute(samples, self.zone))} "
            "when the room remains occupied.",
        }

    @staticmethod
    def occupied_branch(definition, source, room, occupied, empty):
        # Restart on every occupancy transition cancels the confirmation wait
        # when the room empties. Only simple lighting paths can be edited safely.
        triggers = [{k: v for k, v in t.items() if k != "id"} for t in definition["triggers"]]
        if (
            definition["mode"] != "restart"
            or triggers != [{"kind": "variable", "name": room}]
            or definition["cooldown_s"]
            or definition.get("conditions")
            or definition.get("until")
            or any(
                step["kind"] not in {"if", "home.set"}
                for _, step in walk_steps(definition["steps"])
            )
        ):
            return None
        steps = source["steps"]
        if not all(step.get("if") in (occupied, empty) for step in steps):
            return None
        matches = [step["then"] for step in steps if step["if"] == occupied]
        return matches[0] if len(matches) == 1 else None

    def false_off_patterns(self, history, now):
        groups = defaultdict(list)
        for row in history["false_off"]:
            hold = row.get("hold_s")
            gap = row.get("gap_s")
            if (
                now - 14 * DAY <= row["at"] <= now
                and finite(hold)
                and finite(gap)
                and 0 <= gap <= 300
            ):
                groups[row["routine"], row["room"], hold].append(row)
        for (routine, room, hold), rows in groups.items():
            if len(rows) < 3:
                continue
            gaps = sorted(row["gap_s"] for row in rows)
            p90 = gaps[ceil(0.9 * len(gaps)) - 1]
            target = ceil((hold + p90 + 30) / 30) * 30
            label = self.model["variables"].get(room, {}).get("label", room)
            proposal = self.hold_change(room, target)
            yield Pattern(
                "false_off",
                (routine, room, hold),
                f"{routine} turns lights off before you return",
                f"{len(rows)} returns to {label} within 5 minutes in 14 days. "
                f"The hold was {hold:g} seconds and the 90th-percentile gap was "
                f"{p90:g} seconds. The calculated hold is {target} seconds.",
                rows,
                1.0,
                proposal,
            )

    def hold_change(self, room, target):
        definition = self.model["variables"].get(room, {})
        hold = definition.get("hold")
        if isinstance(hold, dict):
            name = hold["var"]
            var = self.model["variables"][name]
            current = self.values.get(name)
            if finite(current) and current < target <= var.get("max", float("inf")):
                return {"type": "setting_change", "name": name, "from": current, "to": target}
        elif finite(hold) and hold < target:
            version = self.model_version
            if version:
                model = yaml.load(version["yaml"], Loader=Loader)
                model["variables"][room]["hold"] = f"{target}s"
                proposal = self.model_yaml(version, model)
                if proposal:
                    return proposal
        return {
            "type": "diff_summary",
            "summary": "Review the routine's off timing. The calculated hold is already met or no "
            "adjustable hold within the model limits was identified.",
        }

    def routine_covers(self, aid, char, target):
        for version in self.versions.values():
            for _, step in walk_steps(version["definition"]["steps"]):
                if step["kind"] not in {"home.set", "home.set_secure"}:
                    continue
                try:
                    if aid not in self.index.accessories_for(step["device"]):
                        continue
                except Unresolved:
                    continue
                values = step["values"]
                if step["kind"] == "home.set_secure":
                    key, value = SECURE_TARGETS[values["target"]]
                    if char == key and same(value, target):
                        return True
                    continue
                value = values.get("on" if char in {"on", "active"} else char)
                if isinstance(value, dict):
                    value = self.values.get(value["var"])
                if same(value, target):
                    return True
        return False

    def manual_patterns(self, history):
        groups, opportunities, automatic = defaultdict(list), defaultdict(list), set()
        overridden = {row.get("device_entry") for row in history["override"]}
        for row in history["device"]:
            aid, char = row["accessory_id"], row["characteristic"]
            day = row["context"]["daytype"]
            band = (
                temperature_band(row)
                if char not in {"on", "active", "lockTarget", "doorTarget"}
                else None
            )
            subject = aid, char, day, band
            if row["actor"].startswith("routine:"):
                automatic.add((aid, char, canonical(row["to"])))
            if manual(row["actor"]) and row["id"] not in overridden:
                opportunities[subject].append(row)
                groups[subject, canonical(row["to"])].append(row)
        for (subject, target), rows in groups.items():
            aid, char, day, band = subject
            if (
                len(rows) < 4
                or (aid, char, target) in automatic
                or self.routine_covers(aid, char, rows[0]["to"])
            ):
                continue
            periods = defaultdict(list)
            for row in rows:
                if row["context"]["time_of_day"] is not None:
                    periods[row["context"]["time_of_day"]].append(row)
            options = [(None, window(rows, 90, self.zone)), *periods.items()]
            candidates = []
            for period, samples in options:
                n = len(dates(samples, self.zone))
                if n < 4:
                    continue
                comparable = covered_by(opportunities[subject], period, samples, self.zone)
                total = len(dates([*comparable, *samples], self.zone))
                if n / total >= MIN_CONFIDENCE:
                    candidates.append((n, n / total, period, samples, total))
            if not candidates:
                continue
            n, confidence, period, samples, total = max(
                candidates, key=lambda item: (len(item[3]), *item[:2], item[2] is not None)
            )
            row = samples[-1]
            minute = center_minute(samples, self.zone)
            when = time_label(round(minute / 5) * 5)
            shape = (*subject, target, period)
            name = "learned.habit_" + sha256(canonical(shape).encode()).hexdigest()[:12]
            conditions = []
            if period is not None and "time_of_day" in self.model["variables"]:
                conditions.append({"variable": {"name": "time_of_day", "is": period}})
            room = row["room"]
            if room in self.sensors and all(room in r["context"]["occupied"] for r in samples):
                conditions.append({"variable": {"name": room, "is": "occupied"}})
            if band is not None:
                conditions.append(
                    {"weather": {"temp_f": {"above": band - 0.1, "below": band + 10}}}
                )
            draft = {
                "routine": name,
                "triggers": [{"time": {"at": when, "days": day + "s"}}],
                "steps": [step_for(row)],
            }
            if conditions:
                draft["conditions"] = conditions
            proposal = self.routine_yaml(yaml.safe_dump(draft, sort_keys=False))
            if proposal:
                yield Pattern(
                    "manual_habit",
                    shape,
                    f"Automate {row['accessory']} {describe_action(row)}",
                    f"You set {row['accessory']} {describe_action(row)} {len(samples)} times "
                    f"on {n} of {total} comparable {day}s in 21 days. The typical time was {when}.",
                    samples,
                    confidence,
                    proposal,
                    len(samples),
                )

    def routine_health(self, history, now):
        runs, skips, overrides = (defaultdict(list) for _ in range(3))
        for kind, group in (("routine", runs), ("skip", skips), ("override", overrides)):
            for row in history[kind]:
                if row["at"] >= now - 14 * DAY:
                    group[row["routine"]].append(row)
        for routine in sorted(runs.keys() | skips.keys()):
            attempts = len(runs[routine]) + len(skips[routine])
            skip_count = len(skips[routine])
            run_ids = {row["run"] for row in runs[routine]}
            manual_rows = [row for row in overrides[routine] if row["run"] in run_ids]
            overridden = len({row["run"] for row in manual_rows})
            if skip_count >= 4 and skip_count / attempts > 0.8:
                reasons = {r["reason"] for r in skips[routine]}
                proposal = None
                if len(reasons) == 1:
                    proposal = {
                        "type": "diff_summary",
                        "summary": f"Review the trigger or condition behind {next(iter(reasons))}.",
                    }
                yield Pattern(
                    "routine_health",
                    (routine, "skips"),
                    f"{routine} usually skips",
                    f"It skipped {skip_count} of {attempts} triggers in 14 days.",
                    skips[routine] + runs[routine],
                    skip_count / attempts,
                    proposal,
                    skip_count,
                )
            if overridden >= 4 and overridden / len(run_ids) > 0.5:
                yield Pattern(
                    "routine_health",
                    (routine, "overrides"),
                    f"{routine} is often overridden",
                    f"{overridden} of {len(run_ids)} runs were overridden in 14 days.",
                    manual_rows + runs[routine],
                    overridden / len(run_ids),
                    support=overridden,
                )

    def silent_sensors(self, occupancy, now, open_issues):
        intervals, labels = occupancy
        today = datetime.fromtimestamp(now, self.zone).date()
        day_sets = {kind: [] for kind in DAYTYPES}
        day = today
        while min(map(len, day_sets.values())) < 7:
            day -= timedelta(days=1)
            kind = daytype(day)
            if len(day_sets[kind]) < 7:
                day_sets[kind].append(day)
        recent_start = min(day for days in day_sets.values() for day in days)
        recent_at = wall_time(recent_start, "00:00", self.zone)
        active_rooms = Counter()
        active_days = defaultdict(set)
        for room, history in intervals.items():
            high_days = set()
            for start, stop, quality in history:
                if stop <= recent_at:
                    continue
                day = datetime.fromtimestamp(max(start, recent_at), self.zone).date()
                until = datetime.fromtimestamp(max(start, stop - 0.001), self.zone).date()
                while day <= min(until, today):
                    active_days[room].add(day)
                    if quality == "high":
                        high_days.add(day)
                    day += timedelta(days=1)
            active_rooms.update(high_days)

        for room, history in sorted(intervals.items()):
            sensors = self.sensors.get(room, ())
            if not sensors:
                continue
            opened = open_issues.get(room)
            if opened is not None and any(stop > opened for _, stop, _ in history):
                yield room, False
                continue
            if today in active_days[room]:
                continue
            for kind, days in day_sets.items():
                if (
                    active_days[room].intersection(days)
                    or sum(active_rooms[d] > 0 for d in days) < 4
                ):
                    continue
                cutoff = wall_time(days[-1], "00:00", self.zone)
                historical = [
                    (a, b) for a, b, quality in history if b <= cutoff and quality == "high"
                ]
                if len({datetime.fromtimestamp(a, self.zone).date() for a, _ in historical}) < 4:
                    continue
                rhythm = probabilities(historical, days[-1], self.zone)[kind]
                peak = max(rhythm)
                if peak >= 0.7:
                    aid, _ = sensors[0]
                    label = journal_text(labels[room])
                    yield (
                        room,
                        True,
                        f"{label} occupancy sensor is quiet",
                        f"No detection in the last 7 {kind}s despite a typical "
                        f"{slot_time(rhythm.index(peak))} slot at {peak:.0%} occupancy.",
                        aid if len(sensors) == 1 else None,
                        label,
                    )
                    break
