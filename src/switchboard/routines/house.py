"""Current house state. All mutations are synchronous until saved to SQLite."""

from datetime import UTC, datetime, timedelta

from ..errors import CapabilityError
from .house_store import HouseStore
from .language import canonical
from .model import EMPTY_MODEL, expiry, normalize_value, occupancy_sensors, until_value
from .period import PeriodSchedule

UNREACHABLE_GRACE_S = 120


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts is not None else None


def display_duration(seconds):
    parts = []
    whole = int(seconds)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        amount, whole = divmod(whole, size)
        if amount:
            parts.append(f"{amount}{unit}")
    remainder = round(whole + seconds % 1, 6)
    if remainder or not parts:
        parts.append(f"{remainder:g}s")
    return "".join(parts)


def history_since(value):
    if not value:
        return float("-inf")
    try:
        at = datetime.fromisoformat(value)
        if at.utcoffset() is not None:
            return at.timestamp()
    except (ValueError, OverflowError):
        pass
    raise CapabilityError("invalid_arguments", "since must be an ISO time with a timezone")


class HouseState:
    def __init__(self, storage, clock, occupancies, changed=lambda: None):
        self.store = HouseStore(storage, changed)
        self.clock = clock
        self.occupancies = occupancies
        self.model = EMPTY_MODEL
        self.records = {}
        self.keys = {}
        self.clear_since = {}
        self.reconciled_at = None
        self.sensors = {}
        self.cover = None
        self.cover_until = 0
        self.cloud_pending_until = 0
        self.next_prune = 0
        self.loaded = False

    def load(self, model, index):
        if self.loaded and self.model == model:
            return
        self.loaded = True
        saved = self.store.load()
        self.model = model
        self.keys = {name: canonical(var) for name, var in model["variables"].items()}
        for name in saved.keys() - self.keys.keys():
            self.store.remove(name)
        self.records = {}
        for name, key in self.keys.items():
            if name in saved:
                old_key, record = saved[name]
                if old_key == key:
                    self.records[name] = record
                else:
                    self.records[name] = {
                        "value": record["value"],
                        "since": record["since"],
                        "set_by": "model",
                        "until": None,
                        "override": False,
                        "definition_changed": True,
                    }
                    self.store.save(name, key, self.records[name], None, self.clock())
                    self.clear_since.pop(name, None)
        self.rebuild(index)

    def rebuild(self, index, *, fresh=False):
        now = index.clock()
        if fresh or self.reconciled_at is not None and self.reconciled_at > now:
            self.reconciled_at = now
        watches = {
            name: occupancy_sensors(index, definition)[0]
            for name, definition in self.model["variables"].items()
            if definition["type"] == "occupancy"
        }
        self.clear_since = {
            name: since
            for name, since in self.clear_since.items()
            if not fresh and name in watches and self.sensors.get(name) == watches[name]
        }
        self.sensors = watches
        self.occupancies.rebuild(index)

    def value(self, name):
        record = self.records.get(name)
        if record and not record.get("definition_changed"):
            return record["value"]
        definition = self.model["variables"].get(name, {})
        return definition.get("default", definition.get("value"))

    def values(self):
        return {name: self.value(name) for name in self.keys}

    def schedule(self, definition, now, zone, location, decisions):
        return PeriodSchedule(
            definition,
            now,
            zone,
            location,
            self.cover if now < self.cover_until else None,
            decisions,
            defer_weather=now < self.cloud_pending_until,
        )

    def update(
        self,
        name,
        value,
        now,
        source,
        *,
        since=None,
        until=None,
        override=False,
        event_cause=None,
        cause=None,
        extra=None,
        keep=None,
    ):
        previous = self.records.get(name)
        old = previous["value"] if previous else None
        changed = (
            old != value
            or type(old) is not type(value)
            and not (type(old) in (int, float) and type(value) in (int, float))
        )
        record = {
            "value": value,
            "since": (
                previous["since"] if previous and not changed else now if since is None else since
            ),
            "set_by": source,
            "until": until,
            "override": override,
        }
        if previous and "seq" in previous:
            record["seq"] = previous["seq"]
        if keep and previous:
            record.update({key: previous[key] for key in keep if key in previous})
        record.update(extra or {})
        change = (
            {
                "name": name,
                "from": old,
                "to": value,
                **self.public(record),
                "at": iso(now),
                "cause": cause or event_cause or source,
            }
            if changed
            else None
        )
        if previous != record or change is not None:
            event = self.store.save(name, self.keys[name], record, change, now, event_cause)
            self.records[name] = record
            return event
        return None

    @staticmethod
    def public(record):
        return {
            "value": record["value"],
            "since": iso(record["since"]),
            "set_by": record["set_by"],
            "until": "next" if record.get("next_from") is not None else iso(record["until"]),
            "override": record["override"],
        }

    def definition(self, name):
        if name not in self.model["variables"]:
            raise CapabilityError("not_found", f"No house variable '{name}'")
        return self.model["variables"][name]

    def set(self, name, value, until, now, zone, source, cause, validate_value=None):
        definition = self.definition(name)
        kind = definition["type"]
        try:
            value = normalize_value(definition, value)
            if validate_value:
                validate_value(value)
            if kind == "setting" and until is not None:
                raise ValueError("settings do not expire")
            until = (
                "next"
                if kind == "period" and until is None
                else until_value(until, next_allowed=kind == "period")
                if until is not None
                else None
            )
            at = expiry(until, now, zone)
        except (ValueError, OverflowError, OSError) as exc:
            raise CapabilityError("invalid_variable_value", f"{name}: {exc}") from None
        return self.update(
            name,
            value,
            now,
            source,
            until=at,
            override=kind == "period" or at is not None,
            event_cause=cause,
            extra=(
                {"next_from": now, "override_cause": cause}
                if until == "next"
                else {"override_cause": cause}
                if at is not None
                else None
            ),
            keep=("decisions", "boundary_at"),
        )

    def reset(self, name, now, zone, location, source, cause):
        definition = self.definition(name)
        if definition["type"] in ("occupancy", "person_home"):
            raise CapabilityError(
                "invalid_variable_value", f"{name}: {definition['type']} is computed"
            )
        if definition["type"] == "period":
            return self.period(name, definition, now, zone, location, reset_by=source, cause=cause)
        return self.update(
            name,
            definition.get("default", definition.get("value")),
            now,
            source,
            event_cause=cause,
        )

    def period(self, name, definition, now, zone, location, *, reset_by=None, cause=None):
        old = self.records.get(name, {})
        cutoff = (datetime.fromtimestamp(now, zone).date() - timedelta(days=8)).isoformat()
        decisions = {key: at for key, at in old.get("decisions", {}).items() if key[:10] >= cutoff}
        schedule = self.schedule(definition, now, zone, location, decisions)
        boundary = schedule.current(decide=True)
        extra = {"decisions": decisions, "boundary_at": boundary.at if boundary else None}
        if not reset_by and old.get("override"):
            next_from = old.get("next_from")
            until = old["until"]
            if (next_from is not None and (boundary is None or boundary.at <= next_from)) or (
                until is not None and until > now
            ):
                if next_from is not None:
                    extra["next_from"] = next_from
                extra["override_cause"] = self.override_ancestor(old)
                return self.update(
                    name, old["value"], now, old["set_by"], until=until, override=True, extra=extra
                )
        expired = not reset_by and old.get("override") and old.get("until") is not None
        source = reset_by or ("expiry" if expired else "schedule")
        if (
            not reset_by
            and not old.get("override")
            and not old.get("definition_changed")
            and "boundary_at" in old
            and old["boundary_at"] == extra["boundary_at"]
        ):
            source = old["set_by"]
        return self.update(
            name,
            boundary.value if boundary else None,
            now,
            source,
            since=None if reset_by or old.get("override") else boundary.at if boundary else None,
            event_cause=cause
            or (self.override_ancestor(old) if old.get("override") and not reset_by else None),
            cause="expired"
            if expired
            else "schedule"
            if old.get("override") and not reset_by
            else None,
            extra=extra,
        )

    def occupancy_delay(self, definition):
        hold = definition["hold"]
        if isinstance(hold, dict):
            value = self.value(hold["var"])
            return value if isinstance(value, int | float) and value > 0 else None
        return hold

    def unreported_occupancy(self, name, previous, now, index, sensors):
        self.clear_since.pop(name, None)
        outages = [index.accessories[aid]["unreachable_since_ms"] for aid, _ in sensors]
        if outages and None not in outages:
            since = max(max(outages) / 1000, self.reconciled_at or 0)
            if now - since > UNREACHABLE_GRACE_S:
                return "unknown"
        return previous or "unknown"

    def occupancy(
        self,
        name,
        definition,
        now,
        index,
        sensor_id=None,
        sensor_ts=None,
        cause=None,
        characteristic_id=None,
    ):
        old = self.records.get(name, {})
        evidence = dict(old.get("evidence", {}))
        sensors = self.sensors.get(name, [])
        reachable = [
            (aid, index.chars[cid]) for aid, cid in sensors if index.accessories[aid]["reachable"]
        ]
        reported = [(aid, c) for aid, c in reachable if c["seen"] and c["value"] in (0, 1)]
        detected = [aid for aid, c in reported if c["value"] == 1]
        reading_detected = any(
            aid == sensor_id
            and cid == characteristic_id
            and index.chars[cid]["seen"]
            and index.chars[cid]["value"] == 1
            for aid, cid in sensors
            if index.accessories[aid]["reachable"]
        )
        hold = self.occupancy_delay(definition)
        report_aid = None
        if detected:
            self.clear_since.pop(name, None)
            value = "occupied"
            if old.get("value") != value or reading_detected:
                report_aid = sensor_id if sensor_id in detected else detected[0]
                evidence["last_occupied"] = iso(sensor_ts if sensor_ts is not None else now)
        elif not reported:
            value = self.unreported_occupancy(name, old.get("value"), now, index, sensors)
        else:
            # A reachable sensor that has never reported (a stale bridge
            # accessory, say) is ignored rather than holding the room occupied.
            first_clear = name not in self.clear_since
            since, clear_cause = self.clear_since.setdefault(name, (now, cause))
            if cause is None:
                cause = clear_cause
            value = (
                "empty"
                if hold is not None and now - since >= hold
                else old.get("value") or "unknown"
            )
            if first_clear and (old.get("value") != "empty" or sensor_id is not None):
                report_aid = (
                    sensor_id if sensor_id in {aid for aid, _ in reported} else reported[0][0]
                )
            if value == "empty" and old.get("value") != value:
                evidence["last_empty"] = iso(now)
        if report_aid is not None:
            evidence["last_cause"] = {
                "sensor": index.label(report_aid),
                "ts": iso(sensor_ts if sensor_ts is not None else now),
            }
            evidence["last_reading"] = "detected" if detected else "cleared"
        elif value == "unknown" and old.get("value") != value and sensor_id in index.accessories:
            evidence["last_cause"] = {"sensor": index.label(sensor_id), "ts": iso(sensor_ts or now)}
        return self.update(
            name,
            value,
            now,
            "sensors",
            extra={"evidence": evidence},
            event_cause=cause,
        )

    def update_computed(
        self,
        now,
        zone,
        location,
        index,
        *,
        occupancy_only=False,
        sensor_id=None,
        sensor_ts=None,
        cause=None,
        characteristic_id=None,
        compute_occupancy=True,
        action=None,
        holds=None,
        managed_only=False,
        event_rooms=None,
        evaluate_person=True,
        reconciled=False,
    ):
        changes = []
        if not occupancy_only:
            if now >= self.next_prune:
                self.store.prune(now)
                self.next_prune = now + 3600
            for name, definition in self.model["variables"].items():
                if definition["type"] in ("occupancy", "person_home"):
                    continue
                record = self.records.get(name)
                if definition["type"] == "period":
                    change = self.period(name, definition, now, zone, location)
                elif not record or record.get("definition_changed"):
                    change = self.update(
                        name,
                        definition.get("default", definition.get("value")),
                        now,
                        "model",
                    )
                elif record["until"] is not None and record["until"] <= now:
                    change = self.expire_variable(name, definition, record, now, zone, location)
                else:
                    continue
                if change:
                    changes.append(change)
        if not compute_occupancy:
            return changes
        if evaluate_person:
            if change := self.occupancies.person(now, index, action, sensor_ts, cause):
                changes.append(change)
                if event_rooms is not None:
                    event_rooms = event_rooms | self.occupancies.gates
                    if change["new"] == "away":
                        event_rooms.update(
                            name
                            for name, record in self.records.items()
                            if record.get("occupancy", {}).get("hold")
                        )
        for name in self.sensors if event_rooms is None else sorted(event_rooms):
            definition = self.model["variables"][name]
            if not managed_only or self.occupancies.managed(name, definition, holds):
                change = self.occupancies.room(
                    name,
                    definition,
                    now,
                    zone,
                    index,
                    sensor_id=sensor_id,
                    sensor_ts=sensor_ts,
                    cause=cause,
                    characteristic_id=characteristic_id,
                    action=action,
                    holds=holds,
                    reconciled=reconciled,
                )
                if change:
                    changes.append(change)
        return changes

    @staticmethod
    def override_ancestor(record):
        source = record.get("set_by") or ""
        return record.get("override_cause") or (source if source.startswith("routine:") else None)

    def next_expiry(self, *, include_holds=True):
        return min(
            (
                at
                for record in self.records.values()
                for at in (
                    record["until"],
                    (record.get("occupancy", {}).get("hold") or {}).get("until")
                    if include_holds
                    else None,
                )
                if at is not None
            ),
            default=None,
        )

    def hold_due(self, now):
        return any(
            hold["until"] is not None and hold["until"] <= now
            for record in self.records.values()
            if (hold := record.get("occupancy", {}).get("hold"))
        )

    def expire(self, now, zone, location):
        return [
            change
            for name, record in list(self.records.items())
            if record["until"] is not None and record["until"] <= now
            if (
                change := self.expire_variable(
                    name, self.definition(name), record, now, zone, location
                )
            )
        ]

    def expire_variable(self, name, definition, record, now, zone, location):
        if definition["type"] == "period":
            return self.period(name, definition, now, zone, location)
        return self.update(
            name,
            definition["default"],
            now,
            "expiry",
            event_cause=self.override_ancestor(record),
            cause="expired",
        )

    def describe(self, name, now, zone, location):
        definition = self.definition(name)
        record = self.records.get(name)
        if record is None or record.get("definition_changed"):
            record = {
                "value": self.value(name) if definition["type"] != "occupancy" else "unknown",
                "since": None,
                "set_by": "model",
                "until": None,
                "override": False,
            }
        result = {
            "name": name,
            "label": definition["label"],
            "type": definition["type"],
            **self.public(record),
        }
        kind = definition["type"]
        if kind in ("choice", "period", "person_home"):
            result["values"] = definition["values"]
        if kind == "period":
            result.update(
                self.schedule(definition, now, zone, location, record.get("decisions", {})).view()
            )
        if kind == "setting":
            result.update(
                {key: definition[key] for key in ("unit", "min", "max") if key in definition}
            )
            if definition["unit"] == "duration":
                result["display"] = display_duration(record["value"])
        if kind == "occupancy":
            evidence = record.get("evidence", {})
            result.update(
                {key: evidence.get(key) for key in ("last_occupied", "last_empty", "last_cause")}
            )
            state = record.get("occupancy", {})
            hold = state.get("hold") or {}
            score = {"occupied": 1.0, "empty": 0.0}.get(record["value"])
            contributors = []
            if state:
                score, contributors = self.occupancies.describe(name, record, now, zone)
            elif (cause := evidence.get("last_cause")) and score == 1.0:
                contributors = [
                    (
                        f"{cause['sensor'][:180]} {evidence.get('last_reading', 'reported')}",
                        datetime.fromisoformat(cause["ts"]).timestamp(),
                    )
                ]
            result.update(
                probability=round(score, 2) if score is not None else None,
                evidence=[
                    {"label": label, "age_s": max(0, int(now - at))} for label, at in contributors
                ],
                held_by=hold.get("by"),
                held_until=iso(hold.get("until")),
                gate=self.occupancies.gate(name),
            )
        return result
