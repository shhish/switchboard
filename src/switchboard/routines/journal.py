"""The home timeline, fed by routine execution and HomeRelay's observed events."""

import calendar
import json
import logging
from contextlib import contextmanager
from datetime import date, datetime

from ..secretscan import looks_secret
from .evaluate import same
from .house import iso
from .model import finite, wall_time
from .sun import elevation

log = logging.getLogger("switchboard.routines.journal")

DAY = 86_400
REPLAY_ACTOR = "routine:vacation_replay"
KINDS = (
    "presence",
    "dog",
    "device",
    "variable",
    "event",
    "routine",
    "routine_state",
    "replay",
    "skip",
    "override",
    "false_off",
    "issue",
    "scene",
    "scene_snapshot",
    "scene_sync_backup",
    "walk_signal",
)
ACTUATORS = {
    "lightbulb",
    "switch",
    "outlet",
    "fan",
    "lock",
    "lockMechanism",
    "thermostat",
    "heaterCooler",
    "doorLock",
    "garageDoor",
    "door",
    "window",
    "windowCovering",
    "airPurifier",
    "humidifier",
    "dehumidifier",
    "humidifierDehumidifier",
    "heater",
    "airConditioner",
    "valve",
    "sprinkler",
    "faucet",
    "showerHead",
    "securitySystem",
    "television",
    "speaker",
}
PERCENT_LEVELS = {"brightness", "rotationSpeed", "targetPosition"}
LEVEL_DELTAS = {
    **dict.fromkeys(PERCENT_LEVELS, 15),
    "colorTemperature": 15,
    "targetTemperature": 1,
    "heatingThresholdTemperature": 1,
    "coolingThresholdTemperature": 1,
}
CONTROL_CLIENTS = {"switchboard", "switchboard-control"}
UNKNOWN_HOLD = object()
SCHEMA = """
CREATE TABLE IF NOT EXISTS home_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL,
    room TEXT, routine TEXT, source TEXT UNIQUE, context TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS home_journal_time ON home_journal(at DESC, id DESC);
CREATE INDEX IF NOT EXISTS home_journal_accessory_time
    ON home_journal(json_extract(data,'$.accessory_id'), at)
    WHERE kind IN ('device','walk_signal');
CREATE INDEX IF NOT EXISTS home_journal_kind_time ON home_journal(kind, at DESC, id DESC);
CREATE INDEX IF NOT EXISTS home_journal_scene
    ON home_journal(json_extract(data, '$.scene'), at DESC, id DESC)
    WHERE kind='scene_snapshot';
CREATE INDEX IF NOT EXISTS home_journal_room_time ON home_journal(room, at DESC, id DESC)
    WHERE room IS NOT NULL;
CREATE INDEX IF NOT EXISTS home_journal_routine_time ON home_journal(routine, at DESC, id DESC)
    WHERE routine IS NOT NULL;
CREATE TABLE IF NOT EXISTS journal_monthly (
    month TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL, bucket TEXT NOT NULL,
    total REAL NOT NULL, PRIMARY KEY(month, kind, subject, bucket));
CREATE TABLE IF NOT EXISTS journal_device_values (
    stream TEXT NOT NULL, characteristic TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY(stream, characteristic));
CREATE TABLE IF NOT EXISTS journal_stream (
    stream TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS journal_presence (
    room TEXT PRIMARY KEY, label TEXT NOT NULL, started REAL NOT NULL, detections INTEGER NOT NULL,
    definition TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS journal_writes (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, routine TEXT NOT NULL, room TEXT NOT NULL,
    accessory TEXT NOT NULL, label TEXT NOT NULL, characteristic TEXT NOT NULL,
    value TEXT NOT NULL, at REAL NOT NULL, evidence TEXT NOT NULL, hold_s REAL);
CREATE INDEX IF NOT EXISTS journal_writes_room ON journal_writes(room, at DESC);
CREATE INDEX IF NOT EXISTS journal_writes_run ON journal_writes(run, at DESC);
CREATE INDEX IF NOT EXISTS journal_writes_time ON journal_writes(at);
"""


@contextmanager
def journal_guard(action):
    """Keep optional journal and learning work outside the automation failure path."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - best-effort recording
        log.exception(
            "Home journal could not %s", action, exc_info=(type(exc), None, exc.__traceback__)
        )


def journal_text(value, limit=200):
    if not isinstance(value, str):
        return None
    # Import at use time so the journal remains independent of registry initialization.
    from ..domains.common import sanitize_text

    cleaned = sanitize_text(value, len(value))
    return "[REDACTED:secret]" if looks_secret(cleaned) else cleaned[:limit]


def level_text(characteristic, value):
    if characteristic in {"on", "active"}:
        return "on" if value else "off"
    suffix = "%" if characteristic in PERCENT_LEVELS else ""
    return f"{characteristic} to {value}{suffix}"


def daytype(day):
    return "weekday" if day.weekday() < 5 else "weekend"


def manual(actor):
    return actor == "outside" or actor.startswith("app:")


def local_buckets(start, end, zone, minutes):
    """Split an interval at local bucket boundaries, including DST folds and gaps."""
    step = minutes * 60
    while start < end:
        local = datetime.fromtimestamp(start, zone)
        elapsed = local.minute * 60 + local.second + local.microsecond / 1e6
        elapsed %= step
        stop = min(end, start + step - elapsed)
        if stop <= start:  # A wall-clock boundary rounded to the current float.
            stop = min(end, start + step)
        yield local, stop - start
        start = stop


def unpack(row):
    return dict(
        id=row["id"],
        at=row["at"],
        kind=row["kind"],
        room=row["room"],
        routine=row["routine"],
        context=json.loads(row["context"]),
        **json.loads(row["data"]),
    )


def retention_cutoff(now, zone):
    today = datetime.fromtimestamp(now, zone).date()
    year = today.year - 2
    cutoff = date(year, today.month, min(today.day, calendar.monthrange(year, today.month)[1]))
    return wall_time(cutoff, "00:00", zone)


class HomeJournal:
    def __init__(self, engine):
        self.engine = engine
        self.db = engine.store.db
        self.db.executescript(SCHEMA)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(journal_presence)")}
        if "confirmed" not in columns:
            with self.db:
                self.db.execute(
                    "ALTER TABLE journal_presence ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0"
                )
        if not any(
            row["name"] == "hold_s" for row in self.db.execute("PRAGMA table_info(journal_writes)")
        ):
            with self.db:
                self.db.execute("ALTER TABLE journal_writes ADD COLUMN hold_s REAL")

    @property
    def zone(self):
        return self.engine.zone

    def record_at(self, name, at):
        record = self.engine.house.records.get(name, {})
        if record.get("since", at) <= at:
            return record
        # The SSE reader may already have seen a newer transition.
        historical = self.db.execute(
            "SELECT record FROM house_history WHERE name=? AND at<=? "
            "ORDER BY at DESC,id DESC LIMIT 1",
            (name, at),
        ).fetchone()
        return {"value": json.loads(historical["record"])["to"]} if historical else {}

    def snapshot(self, at):
        eng = self.engine
        local = datetime.fromtimestamp(at, self.zone)

        period = self.record_at("time_of_day", at)
        boundary = period.get("boundary_at") if not period.get("override") else None
        cloud, temp = eng.journal_weather(at)
        location = eng.evaluator.location
        return {
            "time_of_day": period.get("value"),
            "house_mode": self.record_at("house_mode", at).get("value"),
            "person_home": self.record_at("person_home", at).get("value"),
            "guests": self.record_at("guests", at).get("value"),
            "maintenance": self.record_at("maintenance", at).get("value"),
            "occupied": [
                name
                for name in sorted(eng.house.sensors)
                if self.record_at(name, at).get("value") == "occupied"
            ],
            "sun_elevation": round(elevation(local, *location), 1) if location else None,
            "cloud": cloud,
            "temp_f": temp,
            "weekday": local.weekday(),
            "daytype": daytype(local),
            "period_started": boundary if boundary is not None and boundary <= at else None,
        }

    def record(
        self, kind, *, at=None, room=None, routine=None, source=None, context=None, db=None, **data
    ):
        at = self.engine.clock() if at is None else at
        for key, limit in {
            "actor": 220,
            "accessory": 200,
            "room_label": 200,
            "what": 600,
            "reason": 500,
            "cause": 128,
            "by": 128,
        }.items():
            if key in data:
                data[key] = journal_text(data[key], limit)
        if trigger := data.get("trigger"):
            data["trigger"] = {
                key: journal_text(value) if isinstance(value, str) else value
                for key, value in trigger.items()
            }
        return (
            (db if db is not None else self.db)
            .execute(
                "INSERT INTO home_journal(at,kind,room,routine,source,context,data) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(source) DO NOTHING",
                (
                    at,
                    kind,
                    room,
                    routine,
                    source,
                    json.dumps(self.snapshot(at) if context is None else context),
                    json.dumps(data),
                ),
            )
            .lastrowid
        )

    def actor(self, event):
        attribution = event.get("_write_attribution")
        if attribution == "manual":
            return "outside", None
        inferred = attribution == "inferred"
        via = None if inferred else event.get("via")
        cause = event.get("_inferred_write_cause") if inferred else event.get("cause")
        if cause == REPLAY_ACTOR:
            return REPLAY_ACTOR, None
        if via in (None, "homerelay"):
            run = (
                self.engine.store.run(cause[8:])
                if isinstance(cause, str) and cause.startswith("routine:")
                else None
            )
            if run:
                return f"routine:{run['routine']}", run["run_id"]
            if isinstance(cause, str) and cause.startswith("scene:"):
                return "scene", None
            by = journal_text(event.get("by"), 128)
            if by and by not in CONTROL_CLIENTS and attribution != "echo":
                return f"app:{by}", None
        if via == "automation":
            automation = event.get("automation")
            name = journal_text(automation.get("name")) if isinstance(automation, dict) else None
            return (f"automation:{name}" if name else "automation"), None
        if attribution == "echo":
            return "unknown", None
        return ("outside" if via == "outside" else "unknown"), None

    def room_names(self, name):
        definition = self.engine.house.model["variables"].get(name, {})
        return {
            definition.get("label", name).casefold(),
            name.removesuffix("_occupied").replace("_", " ").casefold(),
        }

    def canonical_room(self, room):
        room = journal_text(room)
        if not room:
            return None
        matches = [
            name for name in self.engine.house.sensors if room.casefold() in self.room_names(name)
        ]
        return matches[0] if len(matches) == 1 else room

    def reconcile_devices(self, stream):
        # The index now holds the snapshot baseline. Keep the stream watermark
        # so events already journaled before a reconnect cannot be replayed.
        with self.db:
            self.db.execute("DELETE FROM journal_device_values WHERE stream=?", (stream,))

    def device(self, event, at, *, stream="", seq=None):
        if event.get("type") != "characteristic" or event.get("origin") not in (
            None,
            "notification",
            "poll",
            "scene",
        ):
            return
        index = self.engine.index
        cid = event.get("characteristicId")
        char = index.chars.get(cid)
        if (
            not char
            or not char["writable"]
            or char["type"] in {"name", "configuredName", "identify"}
        ):
            return
        aid, characteristic = char["accessory_id"], char["type"]
        device = index.accessories[aid]
        if char["service_type"] not in ACTUATORS and device["category"] not in ACTUATORS:
            return
        value = event.get("value")
        if value is None or not (type(value) is bool or finite(value) or isinstance(value, str)):
            return
        if isinstance(value, str):
            value = journal_text(value)
        with self.db:
            if seq is not None:
                watermark = self.db.execute(
                    "SELECT seq FROM journal_stream WHERE stream=?", (stream,)
                ).fetchone()
                if watermark and seq <= watermark["seq"]:
                    return
                self.db.execute(
                    "INSERT INTO journal_stream VALUES(?,?) "
                    "ON CONFLICT(stream) DO UPDATE SET seq=excluded.seq",
                    (stream, seq),
                )
            actor, run = self.actor(event)
            routine = actor.removeprefix("routine:") if run else None
            scene = event.get("origin") == "scene"
            inferred = event.get("_write_attribution") == "inferred"
            if scene and run and not inferred:
                self.write(run, routine, aid, characteristic, value, at)
            saved = self.db.execute(
                "SELECT value FROM journal_device_values WHERE stream=? AND characteristic=?",
                (stream, cid),
            ).fetchone()
            previous = json.loads(saved["value"]) if saved else char["value"]
            if isinstance(previous, str):
                previous = journal_text(previous)
            if same(previous, value):
                # The initial HomeRelay snapshot can already contain this observed change.
                if saved or not (inferred or event.get("via")):
                    return
                previous = None
            self.db.execute(
                "INSERT INTO journal_device_values VALUES(?,?,?) "
                "ON CONFLICT(stream, characteristic) DO UPDATE SET value=excluded.value",
                (stream, cid, json.dumps(value)),
            )
            room = self.canonical_room(device["room"])
            entry = self.record(
                "device",
                at=at,
                room=room,
                routine=routine,
                accessory=journal_text(index.label(aid)),
                accessory_id=aid,
                category=device["category"],
                service_type=char["service_type"],
                characteristic=characteristic,
                actor=actor,
                run=run,
                origin=event.get("origin"),
                **({"attribution": "inferred"} if inferred else {}),
                **{"from": previous, "to": value},
            )
            if run and not (scene or inferred):
                self.write(run, routine, aid, characteristic, value, at, observed=True)
            elif manual(actor) and room:
                self.override(entry, device, char, room, value, at)

    def occupancy_trigger(self, run):
        trigger = run.get("trigger", {}) if run else {}
        name = trigger.get("name")
        definition = self.engine.house.model["variables"].get(name, {})
        return (
            name
            if trigger.get("kind") == "variable" and definition.get("type") == "occupancy"
            else None
        )

    def off_hold(self, run, at):
        name = self.occupancy_trigger(run)
        if name is None:
            return None
        hold = self.engine.house.model["variables"][name]["hold"]
        if isinstance(hold, dict):
            value = self.record_at(hold["var"], at).get("value")
            return value if finite(value) and value > 0 else None
        return hold

    def write(
        self,
        run,
        routine,
        aid,
        characteristic,
        value,
        at=None,
        *,
        observed=False,
        hold_s=UNKNOWN_HOLD,
    ):
        device = self.engine.index.accessories.get(aid)
        if not device:
            return
        at = self.engine.clock() if at is None else at
        if isinstance(value, str):
            value = journal_text(value)
        evidence = "observed" if observed else "receipt"
        peer = "receipt" if observed else "observed"
        matching = self.db.execute(
            "SELECT id, value FROM journal_writes WHERE run=? AND accessory=? AND characteristic=? "
            "AND at BETWEEN ? AND ? AND evidence=? ORDER BY abs(at-?), id DESC LIMIT 1",
            (run, aid, characteristic, at - 10, at + 10, peer, at),
        ).fetchone()
        if matching and same(json.loads(matching["value"]), value):
            self.db.execute(
                "UPDATE journal_writes SET at=min(at,?),evidence='confirmed', "
                "hold_s=CASE WHEN ? THEN hold_s ELSE ? END WHERE id=?",
                (
                    at,
                    hold_s is UNKNOWN_HOLD,
                    None if hold_s is UNKNOWN_HOLD else hold_s,
                    matching["id"],
                ),
            )
        else:
            if hold_s is UNKNOWN_HOLD:
                hold_s = (
                    self.off_hold(self.engine.store.run(run), at)
                    if characteristic == "on" and same(value, False)
                    else None
                )
            self.db.execute(
                "INSERT INTO journal_writes "
                "(run,routine,room,accessory,label,characteristic,value,at,evidence,hold_s) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    run,
                    routine,
                    journal_text(device["room"]) or "",
                    aid,
                    journal_text(self.engine.index.label(aid)) or "",
                    characteristic,
                    json.dumps(value),
                    at,
                    evidence,
                    hold_s,
                ),
            )
        source = f"run:{run}"
        if self.db.execute("SELECT 1 FROM home_journal WHERE source=?", (source,)).fetchone():
            # Observed scene writes can arrive after the routine's completion receipt.
            self.db.execute(
                "UPDATE home_journal SET data=json_set(data,'$.writes',json(?)) WHERE source=?",
                (json.dumps(self.run_writes(run)), source),
            )

    def run_writes(self, run_id):
        rows = self.db.execute(
            "SELECT label,accessory,characteristic,value,at FROM journal_writes "
            "WHERE run=? ORDER BY at,id",
            (run_id,),
        )
        return [
            {
                "accessory": row["label"],
                "accessory_id": row["accessory"],
                "characteristic": row["characteristic"],
                "to": json.loads(row["value"]),
                "at": row["at"],
            }
            for row in rows
        ]

    def finish_run(self, run, *, explicit_stop):
        status = {
            "succeeded": "done",
            "failed": "failed",
            "indeterminate": "indeterminate",
            "partial": "partial",
        }
        self.record(
            "routine",
            at=run["finished_at"],
            routine=run["routine"],
            source=f"run:{run['run_id']}",
            run=run["run_id"],
            status="stopped" if explicit_stop else status.get(run["status"], "stopped"),
            trigger=run["trigger"],
            started_at=run["started_at"],
            duration=max(0, run["finished_at"] - run["started_at"]),
            writes=self.run_writes(run["run_id"]),
        )

    def light(self, aid):
        device = self.engine.index.accessories.get(aid, {})
        return any(service["type"] == "lightbulb" for service in device.get("services", []))

    def override(self, entry, device, char, room, value, at):
        aid, characteristic = device["id"], char["type"]
        light_on = (
            char["service_type"] == "lightbulb" and characteristic == "on" and same(value, True)
        )
        rows = self.db.execute(
            "SELECT * FROM journal_writes WHERE room=? AND at BETWEEN ? AND ? "
            "ORDER BY at DESC, rowid DESC",
            (journal_text(device["room"]), at - 900, at),
        ).fetchall()
        seen, powered_off = set(), set()
        for row in rows:
            key = row["accessory"], row["characteristic"]
            target = json.loads(row["value"])
            if key[1] in {"on", "active"} and same(target, False):
                powered_off.add(key[0])
            if key in seen:
                continue
            seen.add(key)
            same_target = key == (aid, characteristic)
            opposite = characteristic in {"on", "active"} and not same(value, target)
            changed_level = (
                characteristic in LEVEL_DELTAS
                and aid not in powered_off
                and finite(value)
                and finite(target)
                and abs(value - target) > LEVEL_DELTAS[characteristic]
            )
            other_light = light_on and row["accessory"] != aid and self.light(row["accessory"])
            if not (same_target and (opposite or changed_level) or other_light):
                continue
            minutes = (at - row["at"]) / 60
            label = journal_text(self.engine.index.label(aid))
            action = level_text(characteristic, value)
            setting = level_text(row["characteristic"], target)
            self.record(
                "override",
                at=at,
                room=room,
                routine=row["routine"],
                run=row["run"],
                accessory=label,
                accessory_id=aid,
                characteristic=characteristic,
                to=value,
                write_accessory=row["accessory"],
                write_at=row["at"],
                device_entry=entry,
                what=(
                    f"{label} {action} {minutes:.1f} min after {row['routine']} "
                    f"set {row['label']} {setting}"
                ),
            )
            break

    def dog(self, room, at, *, entry=None):
        with self.db:
            if entry is None:
                return self.record(
                    "dog",
                    at=at,
                    room=room,
                    started=iso(at),
                    duration_s=0,
                    room_label=self.engine.house.model["variables"][room]["label"],
                )
            row = self.db.execute(
                "SELECT at,data FROM home_journal WHERE id=? AND kind='dog' AND room=?",
                (entry, room),
            ).fetchone()
            if row:
                data = json.loads(row["data"])
                data.update(ended=iso(at), duration_s=max(0, at - row["at"]))
                self.db.execute(
                    "UPDATE home_journal SET data=? WHERE id=?", (json.dumps(data), entry)
                )
        return None

    def presence(self, changes, *, detected=None, confirm_pending=False):
        house = self.engine.house
        occupancy = {
            event["name"]: event
            for event in changes
            if house.model["variables"].get(event["name"], {}).get("type") == "occupancy"
        }
        names = set(occupancy)
        if detected is not None:
            names.update(name for name, sensors in house.sensors.items() if detected in sensors)
        if not names and not confirm_pending:
            return
        with self.db:
            for name in sorted(names):
                event = occupancy.get(name)
                new = house.value(name)
                label = journal_text(house.model["variables"][name]["label"])
                if new == "occupied":
                    started = event["at"] if event else house.records[name]["since"]
                    self.db.execute(
                        "INSERT INTO journal_presence(room,label,started,detections,definition) "
                        "VALUES(?,?,?,?,?) ON CONFLICT(room) DO UPDATE SET "
                        "confirmed=CASE WHEN definition=excluded.definition "
                        "THEN confirmed ELSE 0 END, "
                        "detections=CASE WHEN definition=excluded.definition "
                        "THEN detections+excluded.detections ELSE excluded.detections END, "
                        "started=CASE WHEN definition=excluded.definition "
                        "THEN started ELSE excluded.started END, "
                        "label=excluded.label,definition=excluded.definition",
                        (
                            name,
                            label,
                            started,
                            int(detected in house.sensors.get(name, ())),
                            house.keys[name],
                        ),
                    )
                    if detected in house.sensors.get(name, ()):
                        with journal_guard("resolve a silent sensor issue"):
                            self.engine.issues.observe(
                                "silent_sensor",
                                name,
                                False,
                                self.engine.clock(),
                                room=name,
                            )
                    self.confirm_presence(name)
                elif event:
                    row = self.db.execute(
                        "SELECT * FROM journal_presence WHERE room=?", (name,)
                    ).fetchone()
                    self.db.execute("DELETE FROM journal_presence WHERE room=?", (name,))
                    if new == "empty" and row and row["definition"] == house.keys[name]:
                        ended = event["at"]
                        started = row["started"]
                        cleared, _ = house.clear_since.get(name, (ended, None))
                        confidence = (
                            "low" if cleared - started < 10 and row["detections"] <= 1 else "high"
                        )
                        if confidence == "high" and not row["confirmed"]:
                            self.false_off(name, started)
                        self.record(
                            "presence",
                            at=ended,
                            room=name,
                            source=f"house:{event['seq']}",
                            room_label=label,
                            started=iso(started),
                            ended=iso(ended),
                            duration_s=max(0, ended - started),
                            confidence=confidence,
                        )

            if confirm_pending:
                for row in self.db.execute(
                    "SELECT room FROM journal_presence WHERE confirmed=0 AND started<=?",
                    (self.engine.clock() - 10,),
                ).fetchall():
                    self.confirm_presence(row["room"])

    def confirm_presence(self, room):
        row = self.db.execute(
            "SELECT * FROM journal_presence WHERE room=? AND confirmed=0", (room,)
        ).fetchone()
        house = self.engine.house
        if row is None or house.value(room) != "occupied":
            return
        clear, _ = house.clear_since.get(room, (self.engine.clock(), None))
        if row["detections"] >= 2 or clear - row["started"] >= 10:
            self.false_off(room, row["started"])
            self.db.execute("UPDATE journal_presence SET confirmed=1 WHERE room=?", (room,))

    def prune_presence(self):
        # Removed or redefined variables cannot carry a session across revisions.
        with self.db:
            for row in self.db.execute("SELECT room,definition FROM journal_presence").fetchall():
                if self.engine.house.keys.get(row["room"]) != row["definition"]:
                    self.db.execute("DELETE FROM journal_presence WHERE room=?", (row["room"],))

    def false_off(self, room, at):
        rooms = {
            label
            for device in self.engine.index.accessories.values()
            if (label := journal_text(device["room"])) and self.canonical_room(label) == room
        }
        rows = self.db.execute(
            "SELECT * FROM journal_writes WHERE characteristic='on' "
            "AND at BETWEEN ? AND ? ORDER BY at DESC,rowid DESC",
            (at - 300, at),
        )
        seen = set()
        for row in rows:
            aid = row["accessory"]
            if aid in seen:
                continue
            seen.add(aid)
            if not same(json.loads(row["value"]), False) or not self.light(aid):
                continue
            occupancy = self.occupancy_trigger(self.engine.store.run(row["run"]))
            matches = occupancy == room if occupancy is not None else row["room"] in rooms
            if not matches:
                continue
            self.record(
                "false_off",
                at=at,
                room=room,
                routine=row["routine"],
                run=row["run"],
                source=f"false_off:{row['run']}:{room}",
                accessory=row["label"],
                accessory_id=aid,
                gap_s=round(at - row["at"], 3),
                hold_s=row["hold_s"] if occupancy else None,
            )

    def variable(self, event):
        name = event["name"]
        definition = self.engine.house.model["variables"].get(name, {})
        occupancy = definition.get("type") == "occupancy"
        if (
            not occupancy or "unknown" in (event["old"], event["new"])
        ) and self.engine.house.keys.get(name) == event["definition"]:
            with self.db:
                self.record(
                    "variable",
                    at=event["at"],
                    room=name if occupancy else None,
                    name=name,
                    source=f"house:variable:{event['seq']}"
                    if occupancy
                    else f"house:{event['seq']}",
                    value=event["new"],
                    previous=event["old"],
                    cause=event["cause"],
                )

    def issue(self, ident, kind, status, at, aid, label, *, room=None):
        device = self.engine.index.accessories.get(aid, {})
        self.record(
            "issue",
            at=at,
            room=room or self.canonical_room(device.get("room")),
            issue=ident,
            issue_kind=kind,
            status=status,
            accessory=label,
            accessory_id=aid,
        )

    def scene_snapshot(self, scene, since, targets=None):
        target_ids = json.dumps(sorted(targets)) if targets is not None else None
        row = self.db.execute(
            "SELECT * FROM home_journal WHERE kind='scene_snapshot' AND at>=? "
            "AND json_extract(data, '$.scene')=? "
            "AND (? IS NULL OR EXISTS ("
            "SELECT 1 FROM json_each(data, '$.values') WHERE key IN "
            "(SELECT value FROM json_each(?)))) ORDER BY at DESC, id DESC LIMIT 1",
            (since, scene, target_ids, target_ids),
        ).fetchone()
        return unpack(row) if row else None

    def scene_sync_backup(self, scene_id):
        row = self.db.execute(
            "SELECT * FROM home_journal WHERE source=? AND kind='scene_sync_backup'",
            (f"scene_sync_backup:{scene_id}",),
        ).fetchone()
        return unpack(row) if row else None

    def has_source(self, source):
        return (
            self.db.execute("SELECT 1 FROM home_journal WHERE source=?", (source,)).fetchone()
            is not None
        )

    def day_rows(self, start, end, now):
        return [
            unpack(row)
            for row in self.db.execute(
                """
                WITH baseline AS (
                    SELECT *, row_number() OVER (
                        PARTITION BY json_extract(data,'$.accessory_id'),
                            json_extract(data,'$.characteristic')
                        ORDER BY at DESC,id DESC
                    ) AS rank
                    FROM home_journal WHERE kind='device' AND at<?
                        AND ((
                            json_extract(data,'$.characteristic')='on'
                            AND lower(json_extract(data,'$.to')) IN (
                                '0','0.0','1','1.0','on','off','true','false','yes','no')
                        ) OR (
                            json_extract(data,'$.characteristic')='brightness'
                            AND json_type(data,'$.to') IN ('integer','real')
                        ))
                        AND json_extract(data,'$.category') IN ('lightbulb','switch')
                )
                SELECT id,at,kind,room,routine,context,data FROM baseline WHERE rank=1
                UNION ALL
                SELECT id,at,kind,room,routine,context,data FROM home_journal
                WHERE kind IN ('device','routine','scene','false_off') AND at>=? AND at<? AND at<=?
                UNION ALL
                SELECT id,at,kind,room,routine,context,data FROM home_journal
                WHERE kind='presence' AND at>? AND at<=? AND json_extract(data,'$.started')<?
                """,
                (min(start, now), start, end, now, start, now, iso(end)),
            )
        ]

    def timing_rows(self, rooms, variable, start, now):
        placeholders = ",".join("?" for _ in rooms)
        visits = [
            unpack(row)
            for row in self.db.execute(
                f"SELECT * FROM home_journal WHERE kind='presence' AND room IN ({placeholders}) "
                "AND at>=? AND at<=?",
                (*rooms, start, now),
            )
        ]
        # Setting overrides are journaled as variable transitions. Durable
        # house history also includes changes still waiting in the outbox.
        changes = [
            (row["at"], json.loads(row["value"]))
            for row in self.db.execute(
                """
                SELECT at,id,data -> '$.value' AS value,0 AS priority
                FROM home_journal
                WHERE kind='variable' AND json_extract(data,'$.name')=? AND at<=?
                UNION ALL
                SELECT at,id,record -> '$.to' AS value,1 AS priority
                FROM house_history WHERE name=? AND at<=?
                ORDER BY at,priority,id
                """,
                (variable, now, variable, now),
            )
            if row["value"] is not None
        ]
        oldest = self.db.execute("SELECT min(at) FROM home_journal WHERE at<=?", (now,)).fetchone()
        return visits, changes, oldest[0]

    def list(
        self,
        *,
        since,
        until,
        kinds=None,
        room=None,
        routine=None,
        limit=100,
        cursor=None,
        db=None,
        id_offset=0,
    ):
        sql = "SELECT * FROM home_journal WHERE at>=? AND at<?"
        args = [since, until]
        if kinds:
            sql += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            args.extend(kinds)
        if room:
            names = {room, self.canonical_room(room)}
            sql += " AND room IN (" + ",".join("?" for _ in names) + ")"
            args.extend(names)
        if routine:
            sql += " AND routine=?"
            args.append(routine)
        if cursor:
            sql += " AND (at,id)<(?,?)"
            args.extend((cursor[0], cursor[1] - id_offset))
        connection = self.db if db is None else db
        rows = connection.execute(
            sql + " ORDER BY at DESC,id DESC LIMIT ?", (*args, limit + 1)
        ).fetchall()
        return [unpack(row) | {"id": row["id"] + id_offset} for row in rows[:limit]], len(
            rows
        ) > limit

    def compact(self, now, *, batch=200):
        rows = self.db.execute(
            "SELECT * FROM home_journal WHERE at<? AND kind!='scene_sync_backup' "
            "ORDER BY at,id LIMIT ?",
            (retention_cutoff(now, self.zone), batch),
        ).fetchall()
        with self.db:
            for row in rows:
                self.db.executemany(
                    "INSERT INTO journal_monthly VALUES(?,?,?,?,?) "
                    "ON CONFLICT(month,kind,subject,bucket) "
                    "DO UPDATE SET total=total+excluded.total",
                    self.rollup(unpack(row)),
                )
            self.db.executemany(
                "DELETE FROM home_journal WHERE id=?", ((row["id"],) for row in rows)
            )
            snapshots = self.db.execute(
                "DELETE FROM home_journal WHERE id IN (SELECT id FROM home_journal "
                "WHERE kind='scene_snapshot' AND at<? ORDER BY at LIMIT ?)",
                (now - 7 * DAY, batch),
            )
            pruned = self.db.execute(
                "DELETE FROM journal_writes WHERE id IN ("
                "SELECT id FROM journal_writes WHERE at<? ORDER BY at LIMIT ?)",
                (now - 7 * DAY, batch),
            )
        return len(rows) == batch or pruned.rowcount == batch or snapshots.rowcount == batch

    def rollup(self, row):
        local = datetime.fromtimestamp(row["at"], self.zone)
        month = local.strftime("%Y-%m")
        kind = row["kind"]
        if kind == "presence":
            start = datetime.fromisoformat(row["started"]).timestamp()
            for at, seconds in local_buckets(start, row["at"], self.zone, 60):
                yield (
                    at.strftime("%Y-%m"),
                    kind,
                    row["room"],
                    f"{daytype(at)}:{at.hour:02d}",
                    seconds / 3600,
                )
        if kind in {"routine", "skip", "override", "false_off"}:
            yield month, "routine", row["routine"], kind, 1
        if kind == "device" and manual(row["actor"]):
            yield month, "device", row["accessory_id"], f"{row['actor']}:{local.hour:02d}", 1
