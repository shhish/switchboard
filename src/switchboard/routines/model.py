"""The versioned house model and its validation rules."""

import math
from datetime import UTC, datetime, timedelta

import yaml

from .evaluate import Unresolved
from .language import (
    CLOCK,
    MODEL_NAME,
    SUN_EVENTS,
    Loader,
    RoutineError,
    closed,
    condition,
    days,
    house_name,
    parse_duration,
    selector,
    text,
)
from .scene_model import parse_scenes

EMPTY_MODEL = {"model": MODEL_NAME, "variables": {}, "events": {}}
OCCUPANCY_VALUES = ("occupied", "empty", "unknown")
PERSON_VALUES = ("home", "away", "unknown")
OCCUPANCY_DECAY = {
    "passage": 45,
    "kitchen": 240,
    "bathroom": 450,
    "living": 510,
    "office": 600,
    "bedroom": 1200,
    "utility": 90,
}
EVIDENCE_TYPES = ("motion", "occupancy", "lockState", "contact", "doorState")
FIELDS = {
    "choice": ("values", "default"),
    "switch": ("default",),
    "setting": ("unit", "value", "min", "max"),
    "period": ("values", "schedule"),
    "occupancy": ("sensors", "hold", "purpose", "evidence", "max_without_evidence", "person_gate"),
}


class ModelLoader(Loader):
    def __init__(self, stream):
        super().__init__(stream)
        self.problems = []

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    self.problems.append(
                        f"line {key.start_mark.line + 1}: duplicate key '{key.value}'"
                    )
                seen.add(key.value)
        return super().construct_mapping(node, deep)


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def clock(value, path, problems):
    if not isinstance(value, str) or not CLOCK.fullmatch(value):
        problems.append(f"{path}: expected a clock time like 07:00")
        return None
    hour, minute = value.split(":")
    return f"{int(hour):02d}:{minute}"


def wall_time(day, at, zone):
    """Use the first fold, and move missing spring-forward times by the DST gap."""
    hour, minute = map(int, at.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).timestamp()


def until_value(value, *, next_allowed=False):
    """Validate and normalize expiry syntax without resolving relative times yet."""
    if value == "next" and next_allowed:
        return value
    if isinstance(value, str):
        if CLOCK.fullmatch(value):
            return value
        if not next_allowed:
            try:
                parsed = datetime.fromisoformat(value)
                if parsed.utcoffset() is not None:
                    return parsed.isoformat()
            except ValueError:
                pass
    problems = []
    seconds = parse_duration(value, "until", problems, minimum=1)
    if problems:
        choices = (
            "next, a duration or a clock time"
            if next_allowed
            else ("a duration, a clock time or an ISO time with a timezone")
        )
        raise ValueError(f"until must be {choices}")
    return seconds


def expiry(value, now, zone):
    if value in (None, "next"):
        return None
    if isinstance(value, int | float):
        at = now + value
    elif CLOCK.fullmatch(value):
        day = datetime.fromtimestamp(now, zone).date()
        at = wall_time(day, value, zone)
        if at <= now:
            at = wall_time(day + timedelta(days=1), value, zone)
    else:
        at = datetime.fromisoformat(value).timestamp()
    try:
        datetime.fromtimestamp(at, UTC)
    except (ValueError, OSError, OverflowError):
        raise ValueError("until is outside the supported UTC date range") from None
    if at <= now:
        raise ValueError("until must be in the future")
    return at


def normalize_value(definition, value, *, read=False):
    """Convert a user value to the variable's stored representation."""
    kind = definition["type"]
    if kind in ("choice", "period") and isinstance(value, str) and value in definition["values"]:
        return value
    if kind == "switch" and type(value) is bool:
        return value
    if kind in ("occupancy", "person_home"):
        if read and value in (OCCUPANCY_VALUES if kind == "occupancy" else PERSON_VALUES):
            return value
        raise ValueError(f"{kind} is computed")
    if kind == "setting":
        unit = definition["unit"]
        if unit == "duration":
            problems = []
            value = parse_duration(value, "value", problems)
            if not problems and not read and value <= 0:
                problems.append("value: duration must be positive")
            if problems:
                raise ValueError(problems[0])
        if not finite(value):
            raise ValueError("expected a finite number")
        lower, upper = definition.get("min"), definition.get("max")
        if not read and (
            (lower is not None and value < lower) or (upper is not None and value > upper)
        ):
            raise ValueError(f"value must satisfy min {lower} and max {upper}")
        return value
    if kind == "switch":
        raise ValueError("expected true or false")
    raise ValueError(f"expected one of {', '.join(definition['values'])}")


def solar(spec, path, problems):
    b = closed(spec, path, problems, ("sun", "offset"), ("sun",))
    event = b.get("sun")
    if event not in SUN_EVENTS:
        problems.append(f"{path}.sun: one of {', '.join(SUN_EVENTS)}")
    offset = b.get("offset", 0)
    sign = -1 if isinstance(offset, str) and offset.startswith("-") else 1
    if isinstance(offset, str) and offset[:1] in "+-":
        offset = offset[1:]
    return {
        "sun": event,
        "offset_s": sign * parse_duration(offset, f"{path}.offset", problems, maximum=4 * 3600),
    }


def start_rule(value, path, problems):
    kinds = ("at", "sun", "dark", "light")
    b = closed(value, path, problems, (*kinds, "offset", "earliest", "latest"))
    found = [kind for kind in kinds if kind in b]
    out = {}
    if len(found) != 1:
        problems.append(f"{path}: give exactly one of at, sun, dark or light")
    elif (kind := found[0]) == "sun":
        out.update(solar({key: b[key] for key in ("sun", "offset") if key in b}, path, problems))
    elif kind == "at":
        out["at"] = clock(b[kind], f"{path}.at", problems)
    else:
        field = "below" if kind == "dark" else "above"
        cloudy = "cloudy_" + field
        p = f"{path}.{kind}"
        threshold = closed(b[kind], p, problems, (field, cloudy), (field, cloudy))
        for key in (field, cloudy):
            degree = threshold.get(key)
            if not finite(degree) or not -90 <= degree <= 90:
                problems.append(f"{p}.{key}: expected degrees between -90 and 90")
        out[kind] = {key: threshold.get(key) for key in (field, cloudy)}
    if "offset" in b and "sun" not in b:
        problems.append(f"{path}.offset: requires sun")
    for key in ("earliest", "latest"):
        if key in b:
            p = f"{path}.{key}"
            out[key] = (
                solar(b[key], p, problems)
                if isinstance(b[key], dict)
                else {"at": clock(b[key], p, problems)}
            )
    early = out.get("earliest", {}).get("at")
    late = out.get("latest", {}).get("at")
    if early and late and early > late:
        problems.append(f"{path}: earliest must be at or before latest")
    return out


def setting(spec, path, problems):
    unit = spec.get("unit")
    result = {"unit": unit}
    if unit not in ("duration", "number", "percent"):
        problems.append(f"{path}.unit: duration, number or percent")
    for key in ("min", "max", "value"):
        if key not in spec and key != "value":
            continue
        value = spec.get(key)
        if unit == "duration":
            before = len(problems)
            result[key] = parse_duration(value, f"{path}.{key}", problems)
            if key == "value" and len(problems) == before and result[key] <= 0:
                problems.append(f"{path}.value: duration must be positive")
        elif not finite(value) or (unit == "percent" and not 0 <= value <= 100):
            problems.append(
                f"{path}.{key}: expected "
                + ("a percentage from 0 to 100" if unit == "percent" else "a number")
            )
        else:
            result[key] = value
    if unit == "percent":
        result.setdefault("min", 0)
        result.setdefault("max", 100)
    lower, upper, value = (result.get(key) for key in ("min", "max", "value"))
    if lower is not None and upper is not None and lower > upper:
        problems.append(f"{path}: min must be at or below max")
    if value is not None and (
        (lower is not None and value < lower) or (upper is not None and value > upper)
    ):
        problems.append(f"{path}.value: must be within min/max")
    return result


def variable(value, path, problems):
    kind = value.get("type") if isinstance(value, dict) else None
    fields = FIELDS.get(kind, ()) if isinstance(kind, str) else ()
    b = closed(value, path, problems, ("label", "type", *fields), ("label", "type"))
    out = {"label": text(b.get("label"), f"{path}.label", problems), "type": kind}
    if not fields:
        problems.append(f"{path}.type: one of {', '.join(FIELDS)}")
        return out
    if kind == "setting":
        return out | setting(b, path, problems)
    if kind == "switch":
        if not isinstance(b.get("default"), bool):
            problems.append(f"{path}.default: expected true or false")
        return out | {"default": b.get("default")}
    if kind == "occupancy":
        sensors = b.get("sensors", [])
        if not isinstance(sensors, list) or (not sensors and not b.get("evidence")):
            problems.append(f"{path}.sensors: expected a non-empty list of selectors")
            sensors = []
        hold = b.get("hold")
        if isinstance(hold, dict):
            hold = closed(hold, f"{path}.hold", problems, ("var",), ("var",))
            out["hold"] = {"var": house_name(hold.get("var"), f"{path}.hold.var", problems)}
        else:
            out["hold"] = parse_duration(hold, f"{path}.hold", problems)
        out["sensors"] = [
            selector(sensor, f"{path}.sensors[{i}]", problems) for i, sensor in enumerate(sensors)
        ]
        if "purpose" in b:
            if b["purpose"] not in tuple(OCCUPANCY_DECAY):
                problems.append(f"{path}.purpose: one of {', '.join(OCCUPANCY_DECAY)}")
            out["purpose"] = b["purpose"]
        if "person_gate" in b:
            if type(b["person_gate"]) is not bool:
                problems.append(f"{path}.person_gate: expected true or false")
            out["person_gate"] = b["person_gate"]
        if "max_without_evidence" in b:
            out["max_without_evidence"] = parse_duration(
                b["max_without_evidence"], f"{path}.max_without_evidence", problems, minimum=1
            )
        if "evidence" in b:
            out["evidence"] = occupancy_evidence(b["evidence"], f"{path}.evidence", problems)
        return out

    values = b.get("values")
    if not isinstance(values, list) or not values:
        problems.append(f"{path}.values: expected a non-empty list of value names")
        values = []
    values = [text(item, f"{path}.values[{i}]", problems) for i, item in enumerate(values)]
    if len(values) != len(set(values)):
        problems.append(f"{path}.values: value names must be unique")
    out["values"] = values
    if kind == "choice":
        try:
            out["default"] = normalize_value(out, b.get("default"))
        except ValueError as exc:
            problems.append(f"{path}.default: {exc}")
    else:
        schedule = b.get("schedule")
        if not isinstance(schedule, list) or not schedule:
            problems.append(f"{path}.schedule: expected a non-empty list of boundaries")
            schedule = []
        out["schedule"] = []
        for i, entry in enumerate(schedule):
            p = f"{path}.schedule[{i}]"
            row = closed(entry, p, problems, ("value", "start", "days"), ("value", "start"))
            if row.get("value") not in values:
                problems.append(f"{p}.value: expected a declared period value")
            out["schedule"].append(
                {
                    "value": row.get("value"),
                    "start": start_rule(row.get("start"), f"{p}.start", problems),
                    "days": days(row.get("days"), f"{p}.days", problems),
                }
            )
    return out


def occupancy_evidence(value, path, problems):
    if not isinstance(value, list) or len(value) > 32:
        problems.append(f"{path}: expected up to 32 evidence items")
        return []
    result = []
    for i, item in enumerate(value):
        p = f"{path}[{i}]"
        row = closed(item, p, problems, ("device", "manual_lights", "weight", "decay"), ("weight",))
        source = {}
        if "device" in row and "manual_lights" not in row:
            source["device"] = selector(row["device"], f"{p}.device", problems)
        elif row.get("manual_lights") is True and "device" not in row:
            source["manual_lights"] = True
        else:
            problems.append(f"{p}: give one device or manual_lights: true")
        weight = row.get("weight")
        if not finite(weight) or not 0 <= weight <= 1:
            problems.append(f"{p}.weight: expected a number from 0 to 1")
        source["weight"] = weight
        if "decay" in row:
            source["decay"] = parse_duration(row["decay"], f"{p}.decay", problems, minimum=1)
        result.append(source)
    return result


def person_definition(value, variables, problems):
    path = "person_home"
    spec = closed(value, path, problems, ("sources", "grace"), ("sources",))
    grace = parse_duration(spec.get("grace", "10m"), "person_home.grace", problems)
    sources = spec.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 32:
        problems.append("person_home.sources: expected 1–32 sources")
        sources = []
    result = []
    kinds = ("state", "variable", "door_lock", "manual_actions")
    for i, item in enumerate(sources):
        p = f"person_home.sources[{i}]"
        row = closed(item, p, problems, (*kinds, "away_values"))
        defined = row.keys() & set(kinds)
        if len(defined) != 1 or ("away_values" in row and "variable" not in row):
            problems.append(f"{p}: give one State, variable, door lock or manual_actions source")
            continue
        kind = next(iter(defined))
        if kind in ("state", "door_lock"):
            result.append({kind: selector(row[kind], f"{p}.{kind}", problems)})
        elif kind == "manual_actions":
            if row[kind] is not True:
                problems.append(f"{p}.manual_actions: expected true")
            result.append({kind: True})
        else:
            name = house_name(row[kind], f"{p}.variable", problems)
            definition = variables.get(name, {})
            away = row.get("away_values")
            if name == path or definition.get("type") not in ("choice", "switch", "period"):
                problems.append(f"{p}.variable: expected a choice, switch or period variable")
            elif not isinstance(away, list) or not away:
                problems.append(f"{p}.away_values: expected a non-empty list of variable values")
            else:
                try:
                    away = [normalize_value(definition, item, read=True) for item in away]
                except ValueError as exc:
                    problems.append(f"{p}.away_values: {exc}")
            result.append({kind: name, "away_values": away})
    return {
        "type": "person_home",
        "label": "Person home",
        "default": "unknown",
        "values": list(PERSON_VALUES),
        "sources": result,
        "grace": grace,
    }


def notification_settings(value, problems):
    path = "notifications"
    b = closed(value, path, problems, ("quiet", "digest_at"))
    out = {}
    if "quiet" in b:
        quiet = closed(b["quiet"], "notifications.quiet", problems, ("from", "to"), ("from", "to"))
        out["quiet"] = {
            key: clock(quiet.get(key), f"notifications.quiet.{key}", problems)
            for key in ("from", "to")
        }
    if "digest_at" in b:
        out["digest_at"] = clock(b["digest_at"], "notifications.digest_at", problems)
    return out


def advisor_settings(value, problems):
    settings = closed(value, "advisors", problems, ("window", "dog_walk"))
    result = {}
    for name, fields in (("window", ("sensors",)), ("dog_walk", ("lock", "foyer"))):
        if name not in settings:
            continue
        path = f"advisors.{name}"
        spec = closed(settings[name], path, problems, ("enabled", *fields))
        enabled = spec.get("enabled", name == "dog_walk")
        if type(enabled) is not bool:
            problems.append(f"{path}.enabled: expected true or false")
        result[name] = normalized = {"enabled": enabled}
        for field in fields:
            if field not in spec:
                continue
            if field != "sensors":
                normalized[field] = selector(spec[field], f"{path}.{field}", problems)
                continue
            sensors = spec[field]
            if not isinstance(sensors, list) or not 1 <= len(sensors) <= 20:
                problems.append(f"{path}.sensors: expected 1 to 20 temperature selectors")
            else:
                normalized[field] = [
                    selector(item, f"{path}.sensors[{i}]", problems)
                    for i, item in enumerate(sensors)
                ]
    return result


def replay_settings(value, variables, problems):
    path = "vacation_replay"
    b = closed(
        value, path, problems, ("when", "rooms", "lights", "jitter", "require_away"), ("when",)
    )
    when = closed(b.get("when"), f"{path}.when", problems, ("variable", "is"), ("variable", "is"))
    cond = condition(
        {"variable": {"name": when.get("variable"), "is": when.get("is")}}, f"{path}.when", problems
    )
    if var := variables.get(cond["name"]):
        try:
            cond["is"] = normalize_value(var, cond.get("is"), read=True)
        except (ValueError, OverflowError) as exc:
            problems.append(f"{path}.when.is: {exc}")
    else:
        problems.append(f"{path}.when.variable: unknown variable")
    targets = {}
    for key in ("rooms", "lights"):
        if key not in b:
            continue
        entries = b[key]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 50:
            problems.append(f"{path}.{key}: expected 1 to 50 names")
            continue
        names = [text(item, f"{path}.{key}[{i}]", problems) for i, item in enumerate(entries)]
        if len({name.casefold() for name in names}) != len(names):
            problems.append(f"{path}.{key}: names must be unique")
        if key == "lights" and any(
            len(name.split("/")) != 2 or not all(name.split("/")) for name in names
        ):
            problems.append(f"{path}.lights: use Room/Name")
        targets[key] = names
    if not b.keys() & {"rooms", "lights"}:
        problems.append(f"{path}: supply rooms or lights")
    require_away = b.get("require_away", True)
    if type(require_away) is not bool:
        problems.append(f"{path}.require_away: expected true or false")
    jitter = parse_duration(b.get("jitter", "15m"), f"{path}.jitter", problems, maximum=86400)
    return {"when": cond, **targets, "jitter_s": jitter, "require_away": require_away}


def parse_model(source):
    if len(source) > 20_000:
        raise RoutineError(["house.model: at most 20,000 characters"])
    loader = ModelLoader(source)
    try:
        data = loader.get_single_data()
    except (ValueError, yaml.YAMLError) as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise RoutineError([f"Not valid YAML{where}"]) from None
    finally:
        loader.dispose()
    problems = loader.problems
    spec = closed(
        data,
        MODEL_NAME,
        problems,
        (
            "model",
            "variables",
            "events",
            "person_home",
            "scenes",
            "notifications",
            "vacation_replay",
            "advisors",
        ),
        ("model",),
    )
    if spec.get("model") != MODEL_NAME:
        problems.append(f"model: expected {MODEL_NAME}")
    result = {"model": MODEL_NAME, "variables": {}, "events": {}}
    for section in ("variables", "events"):
        entries = spec.get(section, {})
        if not isinstance(entries, dict):
            problems.append(f"{section}: expected a mapping")
            continue
        for name, entry in entries.items():
            path = f"{section}.{name}"
            house_name(name, path, problems)
            if section == "variables":
                result[section][name] = variable(entry, path, problems)
            else:
                b = closed(entry, path, problems, ("label",), ("label",))
                result[section][name] = {"label": text(b.get("label"), f"{path}.label", problems)}
    if "person_home" in spec:
        if "person_home" in result["variables"]:
            problems.append(
                "variables.person_home: reserved by the top-level person_home definition"
            )
        result["variables"]["person_home"] = person_definition(
            spec["person_home"], result["variables"], problems
        )
    for name in result["variables"].keys() & result["events"].keys():
        problems.append(f"{name}: name is used by both a variable and an event")
    for name, var in result["variables"].items():
        hold = var.get("hold")
        if (
            isinstance(hold, dict)
            and (ref := hold["var"])
            and (result["variables"].get(ref, {}).get("unit") != "duration")
        ):
            problems.append(f"variables.{name}.hold: '{ref}' must be a duration setting")
    if "notifications" in spec:
        result["notifications"] = notification_settings(spec["notifications"], problems)
    if "advisors" in spec:
        result["advisors"] = advisor_settings(spec["advisors"], problems)
    if "vacation_replay" in spec:
        result["vacation_replay"] = replay_settings(
            spec["vacation_replay"], result["variables"], problems
        )
    if "scenes" in spec:
        result["scenes"] = parse_scenes(spec["scenes"], result["variables"], problems)
    if problems:
        raise RoutineError(problems)
    return result


def occupancy_sensors(index, definition):
    """Return the sensor characteristics and any selector-level problems."""
    pairs, problems = set(), []
    for selector_index, device in enumerate(definition["sensors"]):
        try:
            aids = index.accessories_for(device)
        except Unresolved as exc:
            problems.append(f"sensors[{selector_index}]: {exc}")
            continue
        for aid in aids:
            chars = [
                (aid, cid)
                for cid, c in index.chars.items()
                if c["accessory_id"] == aid
                and c["type"] in ("motion", "occupancy")
                and device.get("type", c["type"]) == c["type"]
                and device.get("characteristic", c["id"]) in (c["id"], c["type"])
            ]
            if not chars:
                problems.append(
                    f"sensors[{selector_index}]: {index.label(aid)} has no matching "
                    "motion or occupancy value"
                )
            pairs.update(chars)
    return sorted(pairs), problems


def evidence_devices(index, device, types, *, state=False):
    pairs = []
    for aid in index.accessories_for(device):
        hits = [
            (aid, cid)
            for cid in index.accessories[aid]["char_ids"]
            if (char := index.chars[cid])["type"] in types
            and char["readable"]
            and device.get("characteristic", cid) in (cid, char["type"])
            and (not state or char["service_type"] == "state")
        ]
        if not hits:
            raise Unresolved(
                f"{index.label(aid)} has no matching {'State' if state else 'evidence'} value"
            )
        pairs.extend(hits)
    return sorted(pairs)
