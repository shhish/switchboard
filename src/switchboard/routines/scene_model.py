"""House scene definitions, inventory validation and current action resolution."""

import math
from dataclasses import dataclass, field

from .evaluate import same
from .language import closed, house_name, parse_duration, reference, text

SCENE_CATEGORIES = {"lightbulb", "switch", "outlet", "fan"}
RANGES = {
    "brightness": (0, 100),
    "colorTemperature": (1, 65535),
    "hue": (0, 360),
    "saturation": (0, 100),
}
LEVELS = ("on", *RANGES)
INTEGER_FORMATS = {"int", "uint8", "uint16", "uint32", "uint64"}
# HomeRelay can expose these by name or as custom characteristics. Hidden
# characteristics are omitted from its inventory, so a model can opt out too.
HOMEKIT_ADAPTIVE = {
    "supportedcharacteristicvaluetransitionconfiguration",
    "characteristicvaluetransitioncontrol",
    "characteristicvaluetransitioncount",
    "supportedvaluetransitionconfiguration",
    "valuetransitioncontrol",
    "valuetransitioncount",
    "custom.00000143",
    "custom.00000144",
    "custom.0000024b",
}


def number(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def in_range(value, limits):
    return number(value) and limits[0] <= value <= limits[1]


def flag(body, key, path, problems):
    value = body.get(key, False)
    if type(value) is not bool:
        problems.append(f"{path}.{key}: expected true or false")
    return value is True


def look(value, path, variables, problems, *, override=False):
    spec = closed(value, path, problems, (*LEVELS, "adaptive_owner") if override else LEVELS)
    result = {}
    for key, value in spec.items():
        where = f"{path}.{key}"
        if key == "adaptive_owner" and override:
            if value != "homekit":
                problems.append(f"{where}: expected homekit")
            result[key] = value
        elif key == "on":
            if type(value) is not bool:
                problems.append(f"{where}: expected true or false")
            result[key] = value
        elif key in RANGES:
            limits = RANGES[key]
            if isinstance(value, dict) and "var" in value:
                ref = reference(value, where, problems)
                setting = variables.get(ref["var"], {})
                if setting.get("unit") not in ("number", "percent"):
                    problems.append(f"{where}: '{ref['var']}' must be a number or percent setting")
                elif not in_range(setting.get("value"), limits):
                    problems.append(f"{where}: setting default must be in {limits[0]}–{limits[1]}")
                result[key] = ref
            elif isinstance(value, dict):
                curve = closed(
                    value, where, problems, ("curve", "from", "to"), ("curve", "from", "to")
                )
                if curve.get("curve") != "dusk":
                    problems.append(f"{where}.curve: expected dusk")
                for end in ("from", "to"):
                    if not in_range(curve.get(end), limits):
                        problems.append(
                            f"{where}.{end}: expected a number in {limits[0]}–{limits[1]}"
                        )
                result[key] = dict(curve)
            else:
                if not in_range(value, limits):
                    problems.append(f"{where}: expected a number in {limits[0]}–{limits[1]}")
                result[key] = value
    return result


def rooms(value, path, variables, problems):
    if not isinstance(value, dict):
        problems.append(f"{path}: expected a room mapping")
        return {}
    result = {}
    for name, definition in value.items():
        where = f"{path}.{name}"
        name = text(name, where, problems)
        if any(existing.casefold() == name.casefold() for existing in result):
            problems.append(f"{where}: duplicate room")
        spec = closed(definition, where, problems, ("default", "lights"))
        overrides = spec.get("lights", {})
        if not isinstance(overrides, dict):
            problems.append(f"{where}.lights: expected an accessory mapping")
            overrides = {}
        result[name] = {
            "default": look(spec.get("default", {}), f"{where}.default", variables, problems),
            "lights": {
                text(ref, f"{where}.lights", problems): "skip"
                if action == "skip"
                else look(action, f"{where}.lights.{ref}", variables, problems, override=True)
                for ref, action in overrides.items()
            },
        }
    return result


def parse_scenes(value, variables, problems):
    if not isinstance(value, dict):
        problems.append("scenes: expected a mapping")
        return {}
    result = {}
    labels = set()
    for name, definition in value.items():
        path = f"scenes.{name}"
        house_name(name, path, problems)
        spec = closed(
            definition,
            path,
            problems,
            ("label", "sync_to_home", "rooms", "variants", "only_if_on", "fade", "adaptive"),
            ("label", "rooms"),
        )
        label = text(spec.get("label"), f"{path}.label", problems)
        if label in {".", ".."} or label.casefold() in labels:
            problems.append(f"{path}.label: expected a unique scene label")
        labels.add(label.casefold())
        scene = {
            "label": label,
            "rooms": rooms(spec.get("rooms"), f"{path}.rooms", variables, problems),
            **{
                key: flag(spec, key, path, problems)
                for key in ("sync_to_home", "only_if_on", "adaptive")
            },
            "fade_s": parse_duration(spec.get("fade", 0), f"{path}.fade", problems, maximum=10),
        }
        result[name] = scene
        if "variants" not in spec:
            continue
        path += ".variants"
        variants = spec["variants"]
        if not isinstance(variants, dict):
            problems.append(f"{path}: expected a variant mapping")
            continue
        by = house_name(variants.get("by"), f"{path}.by", problems)
        variable = variables.get(by, {})
        if variable.get("type") not in ("period", "choice"):
            problems.append(f"{path}.by: '{by}' must be a period or choice variable")
        cases = {}
        scene["variants"] = {"by": by, "cases": cases}
        for choice, override in variants.items():
            if choice == "by":
                continue
            where = f"{path}.{choice}"
            if choice not in (variable.get("values") or []):
                problems.append(f"{where}: unknown value for '{by}'")
            row = closed(override, where, problems, ("use", "rooms"))
            if len(row.keys() & {"use", "rooms"}) != 1:
                problems.append(f"{where}: expected one of use or rooms")
            if "use" in row:
                target = house_name(row["use"], f"{where}.use", problems)
                if target not in value:
                    problems.append(f"{where}.use: unknown scene '{target}'")
                cases[choice] = {"use": target}
            elif "rooms" in row:
                cases[choice] = {
                    "rooms": rooms(row["rooms"], f"{where}.rooms", variables, problems)
                }
    for name in result:
        for branch in branches(result, name):
            if branch is None:
                problems.append(f"scenes.{name}.variants: scene redirects form a cycle")
                break
    return result


def branches(scenes, name):
    """Every distinct reachable look, including the base, for coverage and risk."""
    visited = set()

    def visit(target, path, ancestors):
        if target in ancestors:
            yield None
        elif target in scenes and target not in visited:
            visited.add(target)
            scene = scenes[target]
            yield (path or "base", scene["rooms"])
            for choice, case in scene.get("variants", {}).get("cases", {}).items():
                branch = f"{path}/{choice}" if path else choice
                if "rooms" in case:
                    yield (branch, case["rooms"])
                else:
                    yield from visit(case["use"], branch, ancestors | {target})

    yield from visit(name, "", set())


def selected(scenes, name, values):
    path = []
    scene = scenes[name]
    while variants := scene.get("variants"):
        choice = values.get(variants["by"])
        case = variants["cases"].get(choice)
        if case is None:
            break
        path.append(
            {
                "by": variants["by"],
                "value": choice,
                **({"use": case["use"]} if "use" in case else {}),
            }
        )
        if "rooms" in case:
            return scene, case["rooms"], path
        scene = scenes[case["use"]]
    return scene, scene["rooms"], path


def unknown_scene_rooms(scenes, name, rooms):
    known = {
        room.casefold()
        for branch in branches(scenes, name)
        if branch is not None
        for room in branch[1]
    }
    return [room for room in rooms if room.casefold() not in known]


def dusk(elevation, start, end):
    fraction = min(1, max(0, (6 - elevation) / 12)) if elevation is not None else 0
    return round(start + (end - start) * fraction)


def power(device, index):
    return scene_char(device, index, "on", writable=False)


def scene_char(device, index, key, *, writable=True):
    # Match HomeRelay's preference for the primary service and power before active.
    types = ("on", "active") if key == "on" else (key,)
    hits = [
        index.chars[cid]
        for cid in device["char_ids"]
        if index.chars[cid]["type"] in types and (not writable or index.chars[cid]["writable"])
    ]
    return min(
        hits, key=lambda char: (not char["primary"], types.index(char["type"])), default=None
    )


def level(value, char):
    # Match the HomeRelay coercion of visible HomeKit metadata. Comparing the
    # coerced value avoids re-syncing the same fractional setting on every tick.
    fmt = char.get("format")
    if type(value) is bool:
        if char["type"] != "active" and fmt not in INTEGER_FORMATS:
            return value
        value = int(value)
    lower, upper, step = (char.get(key) for key in ("min", "max", "step"))
    if number(lower):
        value = max(value, lower)
    if number(upper):
        value = min(value, upper)
    if number(step) and step > 0:
        base = lower if number(lower) else 0
        value = round(base + math.floor((value - base) / step + 0.5) * step, 6)
        if number(upper):
            value = min(value, upper)
    if fmt in INTEGER_FORMATS:
        value = math.floor(value + 0.5)
    choices = char.get("validValues")
    return value if not choices or value in choices else None


def homekit_adaptive(device, index, override):
    return override == "homekit" or any(
        (index.chars[cid]["type"] or "").casefold() in HOMEKIT_ADAPTIVE
        for cid in device["char_ids"]
    )


@dataclass
class Action:
    accessory_id: str
    room: tuple
    label: str
    values: dict = field(default_factory=dict)
    chars: dict = field(default_factory=dict)
    adaptive: set = field(default_factory=set)
    homekit_owned: bool = False

    def public(self):
        return {
            "accessory_id": self.accessory_id,
            "room": self.room[1],
            "name": self.label,
            "values": self.values,
        }


def room_looks(looks, index, problems):
    for name, spec in looks.items():
        devices = [
            device
            for device in index.accessories.values()
            if not device["id"].startswith("state:")
            and device["room"].casefold() == name.casefold()
        ]
        if not devices and name.casefold() not in index.rooms:
            problems.append(f"Unknown room '{name}'")
        overrides = {}
        for ref, look in spec["lights"].items():
            key = ref.casefold()
            matches = [
                d
                for d in devices
                if key
                in (d["id"].casefold(), d["name"].casefold(), f"{d['room']}/{d['name']}".casefold())
            ]
            if len(matches) != 1:
                problems.append(
                    f"{name}: accessory '{ref}' is {'ambiguous' if matches else 'unknown'}"
                )
            elif matches[0]["id"] in overrides:
                problems.append(f"{name}: duplicate override for '{ref}'")
            else:
                overrides[matches[0]["id"]] = look
        for device in devices:
            aid = device["id"]
            if aid in overrides or device["category"] in SCENE_CATEGORIES:
                yield device, spec["default"], overrides.get(aid, {})


def resolve(looks, index, values, elevation):
    actions, notes, gaps, problems = [], [], [], []
    for device, default, override in room_looks(looks, index, problems):
        if override == "skip":
            continue
        aid = device["id"]
        action = Action(aid, (device["home"], device["room"]), index.label(aid))
        action.homekit_owned = homekit_adaptive(device, index, override.get("adaptive_owner"))
        look = override if override.get("on") is False else default | override
        for key, value in look.items():
            if key == "adaptive_owner":
                continue
            char = scene_char(device, index, key)
            if not char:
                notes.append(f"{action.label}: {key} is unsupported")
                continue
            if key == "colorTemperature" and action.homekit_owned:
                notes.append(f"{action.label}: HomeKit owns colorTemperature")
                continue
            adaptive = isinstance(value, dict)
            if adaptive:
                if "var" in value:
                    ref = value["var"]
                    value = values.get(ref)
                    if not in_range(value, RANGES[key]):
                        notes.append(
                            f"{action.label}: {ref} is unavailable or out of range for {key}"
                        )
                        continue
                else:
                    if elevation is None:
                        notes.append(
                            f"{action.label}: {key} uses the dusk starting value "
                            "without a solar location"
                        )
                    value = dusk(elevation, value["from"], value["to"])
            target = level(value, char)
            if target is None:
                notes.append(f"{action.label}: {value} is unsupported for {key}")
                continue
            action.values[key] = target
            action.chars[key] = char["id"]
            if adaptive:
                action.adaptive.add(key)
        if action.values:
            actions.append(action)
        elif device["category"] in SCENE_CATEGORIES:
            gaps.append({"accessory_id": aid, "name": action.label, "room": device["room"]})
    return actions, notes, gaps, problems


def homekit_overrides(model, name, index, values):
    _, looks, _ = selected(model["scenes"], name, values)
    return {
        device["id"]
        for device, _, override in room_looks(looks, index, [])
        if isinstance(override, dict) and override.get("adaptive_owner") == "homekit"
    }


def scene_targets(model, name, index):
    targets = set()
    for branch in branches(model.get("scenes", {}), name):
        if branch is not None:
            for device, default, override in room_looks(branch[1], index, []):
                if override != "skip" and (default | override).keys() & set(LEVELS):
                    targets.add(device["id"])
    return targets


def eligible(action, index, scene, *, only_on=False):
    if not (scene["only_if_on"] or only_on):
        return action.values
    device = index.accessories[action.accessory_id]
    char = power(device, index)
    if not device["reachable"] or not char or not same(char["value"], True):
        return {}
    if scene["only_if_on"]:
        return {key: value for key, value in action.values.items() if key != "on"}
    return action.values


def current_scene(model, name, index, values, elevation, *, rooms=None):
    scene, looks, variant = selected(model["scenes"], name, values)
    if rooms is not None:
        selected_rooms = {room.casefold() for room in rooms}
        looks = {room: look for room, look in looks.items() if room.casefold() in selected_rooms}
    actions, notes, gaps, problems = resolve(looks, index, values, elevation)
    return scene, variant, actions, notes, gaps, problems


def coverage(model, index, values, elevation):
    gaps, covered, problems = {}, set(), []
    for name in model.get("scenes", {}):
        rows = gaps[name] = []
        for variant, looks in branches(model["scenes"], name):
            actions, _, missing, errors = resolve(looks, index, values, elevation)
            rows.extend({"variant": variant, **gap} for gap in missing)
            covered.update(action.accessory_id for action in actions)
            problems.extend(f"scenes.{name}.{variant}: {error}" for error in errors)
    uncovered = [
        {"accessory_id": aid, "name": index.label(aid), "room": d["room"]}
        for aid, d in index.accessories.items()
        if d["category"] == "lightbulb" and aid not in covered
    ]
    return gaps, uncovered, list(dict.fromkeys(problems))
