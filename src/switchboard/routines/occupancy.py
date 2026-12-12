"""Presence sources and weighted evidence for rooms that opt in."""

import math
from collections import defaultdict
from datetime import datetime

from ..errors import CapabilityError
from .evaluate import Unresolved
from .house import iso
from .journal import ACTUATORS, journal_guard, journal_text, manual
from .language import WORDS
from .model import EVIDENCE_TYPES, OCCUPANCY_DECAY, evidence_devices, expiry, until_value

ENTRY_S = 120
CLOCK_SKEW_S = 5
EVIDENCE_LOG_ODDS = 3.3
# At 0.25, a fresh 0.3-weight signal stays below the entry threshold.
MAX_EVIDENCE_PRIOR = 0.25
LIGHTS = ("lightbulb", "switch")
PRESENCE = ("motion", "occupancy")
FUSION_KEYS = ("purpose", "evidence", "max_without_evidence")


def reading(index, aid, cid):
    char = index.chars[cid]
    return char["value"] if index.accessories[aid]["reachable"] and char["seen"] else None


class Occupancy:
    def __init__(self, engine):
        self.engine = engine
        self.sources = []
        self.sources_resolved = True
        self.person_devices = set()
        self.manual_presence = False
        self.evidence = {}
        self.rooms = {}
        self.device_rooms = defaultdict(set)
        self.manual_rooms = defaultdict(set)
        self.gates = set()
        self.gated_motion = set()
        self.stuck_sensors = set()

    @property
    def house(self):
        return self.engine.house

    def rebuild(self, index):
        model = self.house.model["variables"]
        person = model.get("person_home", {})
        has_person = person.get("type") == "person_home"
        self.sources = []
        self.sources_resolved = True
        for source in person.get("sources", ()):
            try:
                if "state" in source:
                    self.sources.extend(
                        {"state_pair": pair}
                        for pair in evidence_devices(index, source["state"], ("on",), state=True)
                    )
                elif "door_lock" in source:
                    self.sources.extend(
                        {"lock_pair": pair}
                        for pair in evidence_devices(index, source["door_lock"], ("lockState",))
                    )
                else:
                    self.sources.append(source)
            except Unresolved:
                self.sources_resolved = False
        self.person_devices = {
            pair
            for source in self.sources
            for key in ("state_pair", "lock_pair")
            if (pair := source.get(key))
        }
        self.manual_presence = any(source.get("manual_actions") for source in self.sources)

        self.evidence, self.rooms, self.gates, self.gated_motion = {}, {}, set(), set()
        self.device_rooms.clear()
        self.manual_rooms.clear()
        for name, sensors in self.house.sensors.items():
            definition = model[name]
            aliases = self.engine.journal.room_names(name)
            rooms = {index.accessories[aid]["room"].casefold() for aid, _ in sensors}
            self.rooms[name] = (rooms if len(rooms) == 1 else set()) | aliases
            items = []
            for i, item in enumerate(definition.get("evidence", ())):
                if "device" in item:
                    try:
                        pairs = evidence_devices(index, item["device"], EVIDENCE_TYPES)
                    except Unresolved:
                        continue
                    items.extend((f"{i}:device:{cid}", aid, cid, item) for aid, cid in pairs)
                else:
                    items.append((f"{i}:manual", None, None, item))
                    for alias in self.rooms[name]:
                        self.manual_rooms[alias].add(name)
            self.evidence[name] = items
            for aid, cid in [*sensors, *((aid, cid) for _, aid, cid, _ in items if cid)]:
                self.device_rooms[(aid, cid)].add(name)
                self.device_rooms[(aid, None)].add(name)
            if has_person and definition.get("person_gate", True):
                self.gates.add(name)
                self.gated_motion.update(cid for _, cid in sensors)
                self.gated_motion.update(
                    cid for _, _, cid, _ in items if cid and index.chars[cid]["type"] in PRESENCE
                )
        self.reconcile_stuck_sensors(index, model)

    def reconcile_stuck_sensors(self, index, model):
        self.stuck_sensors = self.engine.issues.active_stuck_sensors()
        for name, cid in tuple(self.stuck_sensors):
            aid = index.chars.get(cid, {}).get("accessory_id")
            if not model.get(name, {}).get("max_without_evidence") or (
                self.engine.house_snapshot_ready and (aid, cid) not in self.house.sensors[name]
            ):
                self.stuck(name, aid, cid, index, self.engine.clock(), False)

    def affected(self, index, aid, cid, action):
        names = self.device_rooms.get((aid, cid), set())
        person = (aid, cid) in self.person_devices or (
            cid is None and any(device == aid for device, _ in self.person_devices)
        )
        if action:
            char, _ = action
            if self.light_action(char):
                room = index.accessories[aid]["room"].casefold()
                names = names | self.manual_rooms.get(room, set())
            person = person or (self.manual_presence and self.manual_presence_action(char))
        return names, person

    def gate(self, name):
        return self.person_value() if name in self.gates else None

    def person_value(self):
        definition = self.house.model["variables"].get("person_home", {})
        if definition.get("type") == "person_home":
            return self.house.value("person_home")
        return None

    def suppress_motion(self, cid):
        return cid in self.gated_motion and self.person_value() == "away"

    def managed(self, name, definition, holds):
        return (
            any(key in definition for key in FUSION_KEYS)
            or name in self.gates
            or (holds is not None and name in holds)
            or bool(self.house.records.get(name, {}).get("occupancy", {}).get("hold"))
        )

    def action(self, index, event, update, at, now):
        if not -CLOCK_SKEW_S <= now - at <= ENTRY_S:
            return None
        if update[0] != "value" or update[2] is None or update[3] is None:
            return None
        char = index.chars[update[1]]
        actor, _ = self.engine.journal.actor(event)
        return (char | {"value": update[3]}, actor) if manual(actor) else None

    def qualifies_as_return(self, index, change, action, at):
        if change[0] != "value" or not -CLOCK_SKEW_S <= self.engine.clock() - at <= ENTRY_S:
            return False
        try:
            (presence,) = index.resolve({"ref": "States/Home Presence"})
        except Unresolved:
            return False
        if reading(index, *presence) not in (False, 0):
            return False
        char = index.chars[change[1]]
        device = index.accessories[char["accessory_id"]]
        if char["service_type"] == "state" and device["name"].casefold() == "phone on wi-fi":
            return change[2] in (False, 0) and change[3] in (True, 1)
        if not action:
            return False
        char, actor = action
        return (
            self.manual_presence
            and self.manual_presence_action(char)
            or actor == "outside"
            and char["value"] == 0
            and any(
                source.get("lock_pair") == (char["accessory_id"], char["id"])
                for source in self.sources
            )
        )

    @staticmethod
    def manual_presence_action(char):
        return (
            char["writable"]
            and char["service_type"] in ACTUATORS
            and char["type"] not in (*PRESENCE, "name", "configuredName", "identify")
        )

    def person(self, now, index, action, at, cause):
        name = "person_home"
        definition = self.house.model["variables"].get(name, {})
        if definition.get("type") != name:
            return None
        if (
            not self.engine.connected
            or not self.engine.house_snapshot_ready
            or not self.sources_resolved
            or any(reading(index, *pair) is None for pair in self.person_devices)
        ):
            # Keep the last decision and its grace/arrival timestamps during outages.
            return None
        old = self.house.records.get(name, {})
        old = {} if old.get("definition_changed") else old
        signals = []
        arrival = old.get("arrival")
        for source in self.sources:
            if "state_pair" in source:
                signal = reading(index, *source["state_pair"])
                if signal in (0, 1):
                    signals.append(bool(signal))
            elif "variable" in source:
                value = self.house.value(source["variable"])
                if value is None:
                    return None
                signals.append(value not in source["away_values"])
            elif action:
                char, actor = action
                if (source.get("manual_actions") and self.manual_presence_action(char)) or (
                    old.get("value") == "away"
                    and at >= old["since"]
                    and actor == "outside"
                    and source.get("lock_pair") == (char["accessory_id"], char["id"])
                    and char["value"] == 0
                ):
                    observed = min(now, at)
                    arrival = max(observed, arrival) if arrival is not None else observed

        grace = definition["grace"]
        arrived = arrival is not None and now - arrival < max(grace, ENTRY_S)
        away_since = old.get("away_since")
        if any(signals):
            value, away_since, arrival = "home", None, None
        elif arrived:
            value, away_since = "home", arrival
        elif signals:
            away_since = now if away_since is None else away_since
            value = "away" if now - away_since >= grace else old.get("value", "unknown")
        else:
            value, away_since = "unknown", None
        return self.house.update(
            name,
            value,
            now,
            "presence",
            event_cause=cause,
            extra={"away_since": away_since, "arrival": arrival if arrived else None},
        )

    def set_hold(self, room, on, until, now, zone, source):
        key = room.strip().casefold()
        names = [name for name, aliases in self.rooms.items() if key in aliases]
        if key in self.rooms:
            name = key
        elif len(names) == 1:
            name = names[0]
        else:
            code = "invalid_arguments" if names else "not_found"
            raise CapabilityError(code, f"Expected one occupancy variable for '{room}'")

        if on and self.person_value() == "away":
            raise CapabilityError("blocked", "The person is away")
        try:
            if not on and until is not None:
                raise ValueError("until requires on: true")
            end = expiry(until_value(until), now, zone) if until is not None else None
        except (ValueError, OverflowError, OSError) as exc:
            raise CapabilityError("invalid_arguments", str(exc)) from None
        return name, {"by": source, "until": end} if on else None

    def hold_without_snapshot(self, name, hold, now, cause):
        old = self.house.records.get(name, {})
        state = dict(old.get("occupancy", {}))
        if hold is None and not state.get("hold"):
            return None
        value = old.get("value", "unknown")
        state.setdefault("natural", value)
        state["hold"] = hold
        return self.house.update(
            name,
            "occupied" if hold else value,
            now,
            "hold",
            event_cause=cause,
            extra={"evidence": old.get("evidence", {}), "occupancy": state},
        )

    def active_sensors(self, name, index, hard):
        return {
            cid: info
            for aid, cid in self.house.sensors[name]
            if (info := hard.get(cid))
            and not (info.get("dog") or info.get("stale"))
            and reading(index, aid, cid) == 1
        }

    def contributions(self, index, now, pieces, hard):
        result = []
        for at, weight, decay, label, _ in pieces.values():
            amount = weight * 2 ** (-max(0, now - at) / decay)
            if amount >= 0.001:
                result.append((amount, at, label))
        for cid, info in hard.items():
            device = index.accessories[index.chars[cid]["accessory_id"]]
            result.append((EVIDENCE_LOG_ODDS, info["at"], f"{device['name']} detected"))
        return result

    def score(self, name, now, zone, contributions, hard):
        if hard:
            return 1.0
        if not contributions:
            return 0.0
        local = datetime.fromtimestamp(now, zone)
        prior = min(MAX_EVIDENCE_PRIOR, self.engine.learner.rhythms.room_prior(name, local))
        odds = math.log(prior / (1 - prior)) + sum(item[0] for item in contributions)
        return 1 / (1 + math.exp(-odds))

    def describe(self, name, record, now, zone):
        state = record["occupancy"]
        index = self.engine.house_index
        gate = self.gate(name)
        if gate == "away" or (state.get("stuck_only") and not state["hold"]):
            return 0.0, []
        hard = self.active_sensors(name, index, state.get("hard", {}))
        contributions = self.contributions(index, now, state.get("pieces", {}), hard)
        score = 1.0 if state["hold"] else self.score(name, now, zone, contributions, hard)
        if record["value"] == "unknown" and not state.get("reported") and not contributions:
            score = None
        return score, [
            (journal_text(label), at) for _, at, label in sorted(contributions, reverse=True)[:5]
        ]

    def room(
        self,
        name,
        definition,
        now,
        zone,
        index,
        *,
        sensor_id=None,
        sensor_ts=None,
        characteristic_id=None,
        cause=None,
        action=None,
        holds=None,
        reconciled=False,
    ):
        house = self.house
        old = house.records.get(name, {})
        state = old.get("occupancy", {})
        hold = holds[name] if holds is not None and name in holds else state.get("hold")
        person = self.person_value()
        if hold and (person == "away" or (hold["until"] is not None and hold["until"] <= now)):
            hold = None
        gate = self.gate(name)
        fused = any(key in definition for key in FUSION_KEYS)
        if not (fused or gate is not None or hold or state.get("hold")):
            return house.occupancy(
                name, definition, now, index, sensor_id, sensor_ts, cause, characteristic_id
            )

        reported, hard, levels, pieces, last_fresh = self.collect(
            name, definition, now, index, state, gate, fused, action, sensor_ts, reconciled
        )
        valid_hard = self.active_sensors(name, index, hard)
        sensors = house.sensors[name]
        cap = definition.get("max_without_evidence")
        if cap and valid_hard and last_fresh is not None and now - last_fresh >= cap:
            for cid, info in valid_hard.items():
                info["stale"] = True
                self.stuck(name, index.chars[cid]["accessory_id"], cid, index, now, True)
            pieces = {key: piece for key, piece in pieces.items() if piece[-1] not in valid_hard}
            valid_hard.clear()

        stuck_only = bool(
            cap
            and reported
            and not valid_hard
            and any(info.get("stale") for info in hard.values())
            and (last_fresh is None or now - last_fresh >= cap)
        )
        contributions = self.contributions(index, now, pieces, valid_hard)
        score = self.score(name, now, zone, contributions, valid_hard)
        dog = any(
            info.get("dog") and reading(index, index.chars[cid]["accessory_id"], cid) == 1
            for cid, info in hard.items()
            if cid in index.chars
        )
        dog_start = state.get("dog_start")
        if gate == "away" and dog and dog_start is None:
            with journal_guard("record dog activity"):
                dog_start = self.engine.journal.dog(name, now)
        elif dog_start is not None and (gate != "away" or not dog):
            with journal_guard("finish dog activity"):
                self.engine.journal.dog(name, now, entry=dog_start)
            dog_start = None

        delay = house.occupancy_delay(definition)
        old_value = state.get("natural", old.get("value"))
        first_clear = False
        if gate == "away" or stuck_only:
            value = "empty"
            house.clear_since.pop(name, None)
        elif score >= 0.5 and (reported or contributions):
            value = "occupied"
            house.clear_since.pop(name, None)
        elif not reported and not contributions:
            devices = sensors + [(aid, cid) for _, aid, cid, _ in self.evidence[name] if cid]
            value = house.unreported_occupancy(name, old_value, now, index, devices)
        elif score < 0.3:
            first_clear = name not in house.clear_since
            clear, clear_cause = house.clear_since.setdefault(name, (now, cause))
            cause = cause or clear_cause
            value = (
                "empty" if delay is not None and now - clear >= delay else old_value or "unknown"
            )
        else:
            house.clear_since.pop(name, None)
            value = old_value or "unknown"

        natural = value
        if hold:
            value = "occupied"
        elif not fused and gate is None and natural == "empty" and delay is not None:
            # Preserve the all-clear interval observed while a legacy room was held.
            clear, clear_cause = house.clear_since.get(name, (now, cause))
            house.clear_since[name] = (min(clear, now - delay), clear_cause)
        old_value = old.get("value")
        details = dict(old.get("evidence", {}))
        if value == "empty" and old_value != value:
            details["last_empty"] = iso(now)
        report_aid = None
        if valid_hard and (old_value != "occupied" or characteristic_id in valid_hard):
            cid = characteristic_id if characteristic_id in valid_hard else next(iter(valid_hard))
            report_aid = index.chars[cid]["accessory_id"]
            details["last_occupied"] = iso(
                sensor_ts if characteristic_id == cid and sensor_ts is not None else now
            )
        elif first_clear:
            clear_devices = {aid for aid, cid in sensors if reading(index, aid, cid) == 0}
            if clear_devices and (old.get("value") != "empty" or sensor_id is not None):
                report_aid = sensor_id if sensor_id in clear_devices else min(clear_devices)
        if value == "occupied" and old_value != value and not valid_hard:
            details["last_occupied"] = iso(sensor_ts if action else now)
        if report_aid is not None:
            actual_report = any(
                aid == report_aid and cid == characteristic_id for aid, cid in sensors
            )
            details["last_cause"] = {
                "sensor": index.label(report_aid),
                "ts": iso(sensor_ts if actual_report and sensor_ts is not None else now),
            }
            details["last_reading"] = "detected" if valid_hard else "cleared"
        elif (
            value == "unknown"
            and old_value != value
            and sensor_id in index.accessories
            and any(aid == sensor_id for aid, _ in sensors)
            and not any(
                (info := hard.get(cid, {})).get("stale") or info.get("dog")
                for aid, cid in sensors
                if aid == sensor_id
            )
        ):
            details["last_cause"] = {"sensor": index.label(sensor_id), "ts": iso(sensor_ts or now)}
        return house.update(
            name,
            value,
            now,
            "hold" if hold else "presence_gate" if gate == "away" else "sensors",
            event_cause=cause,
            extra={
                "evidence": details,
                "occupancy": {
                    "hold": hold,
                    "natural": natural,
                    "hard": hard,
                    "levels": sorted(levels),
                    "pieces": pieces,
                    "last_fresh": last_fresh,
                    "dog_start": dog_start,
                    "reported": reported,
                    "stuck_only": stuck_only,
                },
            },
        )

    def collect(
        self, name, definition, now, index, state, gate, fused, action, sensor_ts, reconciled
    ):
        house = self.house
        reported = False
        last_fresh = state.get("last_fresh")
        hard = {cid: dict(info) for cid, info in state.get("hard", {}).items()}
        levels = set(state.get("levels", ()))
        pieces = dict(state.get("pieces", {}))
        watched = {key for key, _, cid, _ in self.evidence[name] if cid}
        for key in levels - watched:
            levels.remove(key)
            pieces.pop(key, None)
        half_life = OCCUPANCY_DECAY[definition.get("purpose", "living")]
        for aid, cid in house.sensors[name]:
            char = index.chars[cid]
            value = reading(index, aid, cid)
            previous = hard.get(cid)
            if value not in (0, 1):
                continue
            reported = True
            at = min(now, char["since_ms"] / 1000)
            if value == 1:
                current = dict(previous) if previous else {"at": at}
                if (name, cid) in self.stuck_sensors:
                    current["stale"] = True
                if not previous and not current.get("stale"):
                    last_fresh = max(at, last_fresh) if last_fresh is not None else at
                if gate == "away" and not current.get("stale"):
                    current["dog"] = True
                else:
                    current.pop("dog", None)
                hard[cid] = current
            else:
                hard.pop(cid, None)
                if (name, cid) in self.stuck_sensors:
                    self.stuck(name, aid, cid, index, now, False)
                if (
                    fused
                    and not reconciled
                    and previous
                    and not (previous.get("dog") or previous.get("stale"))
                ):
                    pieces[f"motion:{cid}"] = [
                        at,
                        EVIDENCE_LOG_ODDS,
                        half_life,
                        f"{index.accessories[aid]['name']} cleared",
                        cid,
                    ]

        for key, aid, cid, item in self.evidence[name]:
            char = index.chars.get(cid)
            if char:
                value = reading(index, aid, cid)
                if value is None:
                    pieces.pop(key, None)
                    levels.discard(key)
                    continue
                reported = True
                if char["type"] in PRESENCE:
                    if value != 1:
                        levels.discard(key)
                        if (aid, cid) not in house.sensors[name]:
                            hard.pop(cid, None)
                        continue
                    if hard.get(cid, {}).get("stale"):
                        pieces.pop(key, None)
                        continue
                    if gate == "away":
                        levels.discard(key)
                        hard.setdefault(cid, {"at": now})["dog"] = True
                        continue
                    dog = hard.get(cid, {}).pop("dog", False)
                    if key in levels:
                        continue
                    levels.add(key)
                    at = now if dog else min(now, char["since_ms"] / 1000)
                    label = f"{index.accessories[aid]['name']} detected"
                elif action and action[0]["id"] == cid:
                    at = sensor_ts
                    word = next(
                        (
                            word
                            for word, raw in WORDS.get(char["type"], {}).items()
                            if raw == action[0]["value"]
                        ),
                        "changed",
                    )
                    label = f"{index.accessories[aid]['name']} {word}"
                else:
                    continue
            elif action and self.room_light(name, index, action[0]):
                char = action[0]
                device = index.accessories[char["accessory_id"]]["name"]
                at = sensor_ts
                label = (
                    f"You turned {device} {'on' if char['value'] else 'off'}"
                    if char["type"] == "on"
                    else f"You changed {device}"
                )
            else:
                continue
            if gate != "away" and (key not in pieces or pieces[key][0] < at):
                if item["weight"]:
                    pieces[key] = [
                        at,
                        EVIDENCE_LOG_ODDS * item["weight"],
                        item.get("decay", half_life),
                        label,
                        cid,
                    ]
                    observed = min(now, at)
                    last_fresh = max(observed, last_fresh) if last_fresh is not None else observed

        if gate == "away":
            pieces.clear()
        if not definition["sensors"]:
            reported = reported or any(key.endswith(":manual") for key in pieces)
        return reported, hard, levels, pieces, last_fresh

    @staticmethod
    def light_action(char):
        return (
            char["writable"]
            and char["service_type"] in LIGHTS
            and char["type"] not in ("name", "configuredName", "identify")
        )

    def room_light(self, name, index, char):
        return self.light_action(char) and (
            index.accessories[char["accessory_id"]]["room"].casefold() in self.rooms[name]
        )

    def stuck(self, name, aid, cid, index, now, active):
        label = journal_text(index.label(aid)) if aid else None
        with journal_guard("update stuck sensor issue"), self.engine.issues.db:
            self.engine.issues.observe(
                "stuck_sensor",
                f"{name}:{cid}",
                active,
                now,
                f"{label} stayed detected",
                "The occupancy limit elapsed without fresh evidence.",
                aid,
                label,
                room=name,
            )
            if active:
                self.stuck_sensors.add((name, cid))
            else:
                self.stuck_sensors.discard((name, cid))
