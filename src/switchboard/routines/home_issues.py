"""Durable Apple Home issues and detection from device health and the run journal."""

import json
from datetime import UTC, datetime

from ..domains.common import sanitize_text
from ..execution import ulid
from .evaluate import Unresolved
from .journal import journal_guard, journal_text
from .model import evidence_devices
from .risk import LOW_RISK_TYPES

SCAN_S = 600
BATTERY_NOTICE_S = 7 * 86400
NOTE_LIMIT = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS home_issues (
    id TEXT PRIMARY KEY, key TEXT UNIQUE, kind TEXT NOT NULL, accessory_id TEXT,
    accessory_label TEXT, title TEXT NOT NULL, detail TEXT NOT NULL,
    status TEXT NOT NULL, opened_at REAL NOT NULL, last_seen_at REAL NOT NULL,
    resolved_at REAL, snooze_until REAL, source TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '[]',
    detected INTEGER NOT NULL DEFAULT 0, last_notified_at REAL);
CREATE INDEX IF NOT EXISTS home_issues_opened ON home_issues(opened_at DESC);
CREATE INDEX IF NOT EXISTS routine_runs_issue_scan ON routine_runs(finished_at)
    WHERE status IN ('failed', 'indeterminate', 'succeeded');
CREATE INDEX IF NOT EXISTS routine_steps_issue_scan ON routine_steps(finished_at)
    WHERE kind='home.set' AND status IN ('done', 'failed');
"""


SAFETY_ISSUES = {
    "front_door_unlocked",
    "leak",
    "leakSensor",
    "leakDetected",
    "water_leak",
    "smoke",
    "smokeSensor",
    "co",
    "carbon_monoxide",
    "carbonMonoxide",
    "carbonMonoxideSensor",
}


def issue_tier(kind, category):
    return "urgent" if kind in SAFETY_ISSUES or category in SAFETY_ISSUES else "digest"


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None


class HomeIssues:
    def __init__(self, store, clock, journal=None):
        self.store = store
        self.db = store.db
        self.clock = clock
        self.journal = journal
        self.db.executescript(SCHEMA)

    def view(self, row):
        value = dict(row)
        value.pop("detected")
        value.pop("last_notified_at")
        if row["kind"] == "scene_coverage":
            value["severity"] = "low"
        for key in ("opened_at", "last_seen_at", "resolved_at", "snooze_until"):
            value[key] = iso(value[key])
        notes = json.loads(value["notes"])
        value["notes"] = notes[-NOTE_LIMIT:]
        if len(notes) > NOTE_LIMIT:
            value["notes_truncated"] = True
        return value

    def get(self, ident):
        return self.db.execute("SELECT * FROM home_issues WHERE id=?", (ident,)).fetchone()

    def active_stuck_sensors(self):
        return {
            tuple(row["key"].removeprefix("stuck_sensor:").split(":", 1))
            for row in self.db.execute(
                "SELECT key FROM home_issues WHERE kind='stuck_sensor' AND detected=1"
            )
        }

    def expire_snoozes(self, now):
        with self.db:
            self.db.execute(
                "UPDATE home_issues SET status='open', snooze_until=NULL "
                "WHERE status='snoozed' AND snooze_until<=?",
                (now,),
            )

    def list(self, status, limit):
        self.expire_snoozes(self.clock())
        sql = "SELECT * FROM home_issues"
        args = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        rows = self.db.execute(
            sql + " ORDER BY opened_at DESC, rowid DESC LIMIT ?", (*args, limit + 1)
        ).fetchall()
        return [self.view(row) for row in rows[:limit]], len(rows) > limit

    def add(self, client, title, detail, aid=None, label=None):
        now = self.clock()
        ident = "issue_" + ulid(now)
        with self.db:
            self.db.execute(
                "INSERT INTO home_issues "
                "(id, kind, accessory_id, accessory_label, title, detail, status, "
                "opened_at, last_seen_at, source) "
                "VALUES (?, 'manual', ?, ?, ?, ?, 'open', ?, ?, ?)",
                (ident, aid, label, title, detail, now, now, client),
            )
            self.record_issue(ident, "manual", "open", now, aid, label)
            self.send_notice(ident, now, title, detail, "manual", aid)
        return self.view(self.get(ident))

    def update(self, row, client, *, status=None, note=None, snooze_until=None):
        now = self.clock()
        status = status or row["status"]
        resolved_at = (row["resolved_at"] or now) if status == "resolved" else None
        with self.db:
            self.db.execute(
                "UPDATE home_issues SET status=?, resolved_at=?, snooze_until=?, notes=? "
                "WHERE id=?",
                (
                    status,
                    resolved_at,
                    snooze_until if status == "snoozed" else None,
                    self.notes(row, client, note, now),
                    row["id"],
                ),
            )
            if status != row["status"] and status in {"open", "resolved"}:
                room = row["key"].partition(":")[2] if row["kind"] == "silent_sensor" else None
                self.record_issue(
                    row["id"],
                    row["kind"],
                    status,
                    now,
                    row["accessory_id"],
                    row["accessory_label"],
                    room=room,
                )
        return self.view(self.get(row["id"]))

    def notes(self, row, author, note, now):
        if note is None:
            return row["notes"]
        return json.dumps([*json.loads(row["notes"]), {"at": iso(now), "by": author, "text": note}])

    def record_issue(self, *args, **kwargs):
        if self.journal:
            with journal_guard("record an issue transition"):
                self.journal.issue(*args, **kwargs)

    def send_notice(self, ident, now, title, detail, kind, aid):
        if self.journal is None or kind == "routine_failed":
            return
        engine = self.journal.engine
        device = engine.index.accessories.get(aid, {})
        tier = issue_tier(kind, device.get("category"))
        engine.notify(
            f"home-issue:{ident}:{now}",
            title,
            detail,
            tier=tier,
            group=f"home-issue:{ident}",
            origin=kind,
            commit=False,
        )

    def observe(
        self, kind, subject, active, now, title="", detail="", aid=None, label=None, *, room=None
    ):
        key = f"{kind}:{subject}"
        row = self.db.execute("SELECT * FROM home_issues WHERE key=?", (key,)).fetchone()
        if not active:
            if row and row["detected"]:
                if self.journal:
                    self.journal.engine.notifications.resolve(
                        f"home-issue:{row['id']}", commit=False
                    )
                self.db.execute(
                    "UPDATE home_issues SET detected=0, status='resolved', resolved_at=?, "
                    "snooze_until=NULL, notes=? WHERE id=?",
                    (
                        row["resolved_at"] if row["resolved_at"] is not None else now,
                        self.notes(row, "auto", "Condition cleared.", now),
                        row["id"],
                    ),
                )
                if row["status"] != "resolved":
                    self.record_issue(
                        kind=kind,
                        status="resolved",
                        at=now,
                        ident=row["id"],
                        aid=row["accessory_id"],
                        label=row["accessory_label"],
                        room=room,
                    )
            return None
        if row and row["detected"]:
            self.db.execute(
                "UPDATE home_issues SET last_seen_at=?, title=?, detail=?, "
                "accessory_label=COALESCE(?, accessory_label) WHERE id=?",
                (now, title, detail, label, row["id"]),
            )
            return None

        ident = row["id"] if row else "issue_" + ulid(now)
        last_notice = row["last_notified_at"] if row else None
        notify = kind != "battery" or last_notice is None or now - last_notice >= BATTERY_NOTICE_S
        self.db.execute(
            "INSERT INTO home_issues "
            "(id, key, kind, accessory_id, accessory_label, title, detail, status, "
            "opened_at, last_seen_at, source, detected, last_notified_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, 'auto', 1, ?) "
            "ON CONFLICT(key) DO UPDATE SET status='open', detected=1, resolved_at=NULL, "
            "snooze_until=NULL, opened_at=excluded.opened_at, last_seen_at=excluded.last_seen_at, "
            "title=excluded.title, detail=excluded.detail, "
            "accessory_label=COALESCE(excluded.accessory_label, accessory_label), "
            "last_notified_at=excluded.last_notified_at",
            (ident, key, kind, aid, label, title, detail, now, now, now if notify else last_notice),
        )
        self.record_issue(ident, kind, "open", now, aid, label, room=room)
        if notify:
            self.send_notice(ident, now, title, detail, kind, aid)
        return notify

    def safety_observations(self, index, now):
        if not self.journal:
            return
        eng = self.journal.engine
        house = eng.house
        away = house.value("person_home") == "away"
        night = house.value("time_of_day") == "Night"
        sources = house.model["variables"].get("person_home", {}).get("sources", ())
        for source in sources:
            if "door_lock" not in source:
                continue
            try:
                targets = evidence_devices(index, source["door_lock"], ("lockState",))
            except Unresolved:
                continue
            if len(targets) != 1:
                continue
            aid, cid = targets[0]
            if index.accessories[aid]["reachable"] and index.chars[cid]["value"] is not None:
                yield (
                    "front_door_unlocked",
                    aid,
                    (away or night) and index.chars[cid]["value"] == 0,
                    now,
                    "Front door unlocked",
                    f"{index.label(aid)} is unlocked.",
                    aid,
                    index.label(aid),
                )
        if house.value("person_home") in ("home", "away"):
            lights_on = any(
                char["service_type"] == "lightbulb"
                and char["type"] == "on"
                and char["value"] is True
                and index.accessories[char["accessory_id"]]["reachable"]
                for char in index.chars.values()
            )
            yield (
                "lights_left_on",
                "house",
                away and lights_on,
                now,
                "Lights left on",
                "Some lights are still on while the house is empty.",
            )

    def device_observations(self, index, now):
        now_ms = int(now * 1000)
        for aid, device in index.accessories.items():
            if aid.startswith("state:") or not device["reachability_known"]:
                continue
            label = journal_text(index.label(aid))
            unreachable = device["unreachable_since_ms"]
            if unreachable is None or now_ms - unreachable > 30 * 60 * 1000:
                yield (
                    "unreachable",
                    aid,
                    unreachable is not None,
                    now,
                    f"{label} is unreachable",
                    "Unreachable for more than 30 minutes.",
                    aid,
                    label,
                )
            if not device["reachable"]:
                continue
            empty = device["empty_since_ms"]
            if device["category"] in LOW_RISK_TYPES and (
                empty is None or now_ms - empty > 60 * 60 * 1000
            ):
                yield (
                    "no_state",
                    aid,
                    empty is not None,
                    now,
                    f"{label} has no state",
                    "Reachable with no state or readable values for more than one hour.",
                    aid,
                    label,
                )
            battery = {"batteryLevel": [], "lowBattery": []}
            for cid in device["char_ids"]:
                char = index.chars[cid]
                if char["type"] in battery and char["readable"]:
                    battery[char["type"]].append(char["value"])
            for kind, values in battery.items():
                if not values and kind in device["state"]:
                    values.append(device["state"][kind])
            levels, flags = battery["batteryLevel"], battery["lowBattery"]
            readings = [
                value <= 20 for value in levels if type(value) in (int, float) and 0 <= value <= 100
            ] + [value == 1 for value in flags if type(value) in (bool, int) and value in (0, 1)]
            # A missing reading cannot clear an active warning.
            if any(readings) or (readings and len(readings) == len(levels) + len(flags)):
                yield (
                    "battery",
                    aid,
                    any(readings),
                    now,
                    f"{label} battery is low",
                    "HomeRelay reported low battery or a level at or below 20%.",
                    aid,
                    label,
                )

    def journal_observations(self, index, since):
        latest_runs = self.db.execute(
            "SELECT routine, status, error, finished_at FROM routine_runs "
            "WHERE status IN ('failed', 'indeterminate', 'succeeded') AND finished_at>=? "
            "ORDER BY finished_at, rowid",
            (since,),
        )
        runs = {row["routine"]: row for row in latest_runs}
        for routine, row in runs.items():
            yield (
                "routine_failed",
                routine,
                row["status"] != "succeeded",
                row["finished_at"],
                f"{routine} {row['status']}",
                sanitize_text(row["error"] or "", 400),
            )
        latest_steps = self.db.execute(
            "SELECT s.output, s.error, s.finished_at, r.routine "
            "FROM routine_steps s JOIN routine_runs r USING (run_id) "
            "WHERE s.kind='home.set' AND s.status IN ('done', 'failed') AND s.finished_at>=? "
            "ORDER BY s.finished_at, s.rowid",
            (since,),
        )
        writes = {}
        for row in latest_steps:
            evidence = json.loads(row["output"] or "{}")
            for aid in evidence.get("accessories", []):
                writes[aid] = (False, row, None)
            if aid := evidence.get("failed_accessory"):
                writes[aid] = (True, row, evidence.get("failed_accessory_label"))
        for aid, (failed, row, recorded_label) in writes.items():
            label = sanitize_text(
                index.label(aid) if aid in index.accessories else recorded_label or aid, 200
            )
            yield (
                "write_failed",
                aid,
                failed,
                row["finished_at"],
                f"{label} write failed",
                sanitize_text(f"{row['routine']}: {row['error'] or ''}", 400),
                aid,
                label,
            )

    def safety_scan(self, index):
        with self.db:
            for item in self.safety_observations(index, self.clock()):
                self.observe(*item)

    def scan(self, index, *, live):
        now = self.clock()
        previous = self.store.meta("home_issues_scan_at")
        if previous is not None and now - float(previous) < SCAN_S:
            return
        self.expire_snoozes(now)
        with self.db:
            if live:
                for item in self.device_observations(index, now):
                    self.observe(*item)
            for item in self.journal_observations(index, float(previous or 0)):
                self.observe(*item)
            self.store.set_meta("home_issues_scan_at", now)
