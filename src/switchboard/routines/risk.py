"""Classify the writes in a checked routine using HomeRelay's device metadata."""

from .evaluate import Unresolved, describe
from .language import MODEL_NAME, SECURE_TARGETS, routine_steps
from .scene_model import SCENE_CATEGORIES
from .scene_model import scene_targets as engine_scene_targets
from .validator import selectors, state_id

LOW_RISK_TYPES = SCENE_CATEGORIES
OWNER_SERVICES = {
    "thermostat",
    "heaterCooler",
    "heater",
    "airConditioner",
    "door",
    "window",
    "windowCovering",
    "airPurifier",
    "humidifier",
    "dehumidifier",
    "humidifierDehumidifier",
    "valve",
    "faucet",
    "sprinkler",
    "irrigationSystem",
    "smokeSensor",
    "carbonMonoxideSensor",
}


def low_risk_accessory(row):
    """Require a known category and check composite accessories for sensitive services."""
    services = row.get("services")
    category = row.get("category")
    if (
        not isinstance(category, str)
        or category not in LOW_RISK_TYPES
        or not isinstance(services, list)
        or not services
    ):
        return False
    for service in services:
        kind = service.get("type") if isinstance(service, dict) else None
        if (
            not isinstance(kind, str)
            or kind in OWNER_SERVICES
            or any(word in kind.casefold() for word in ("lock", "garage", "security", "alarm"))
        ):
            return False
        if kind not in LOW_RISK_TYPES | {"accessoryInformation"} and (
            service.get("writable_types")
            or any(
                isinstance(char, dict) and char.get("writable") is True
                for char in service.get("characteristics") or ()
            )
        ):
            return False
    return True


def scene_matches(ref, scenes):
    return [
        scene
        for scene in scenes
        if isinstance(scene, dict)
        and any(
            isinstance(value, str) and ref.casefold() == value.casefold()
            for value in (scene.get("id"), scene.get("name"))
        )
    ]


def scene_action_target(action):
    target = (
        action.get("accessory_id", action.get("accessoryId")) if isinstance(action, dict) else None
    )
    if target is None and isinstance(action, dict) and action.get("type") == "characteristicWrite":
        ref = action.get("characteristic")
        target = ref.get("accessoryId") if isinstance(ref, dict) else None
    return target if isinstance(target, str) and target else None


def scene_targets(ref, scenes):
    matches = scene_matches(ref, scenes)
    if len(matches) != 1 or not isinstance(actions := matches[0].get("actions"), list):
        return None
    targets = [scene_action_target(action) for action in actions]
    return None if None in targets else targets


def assess_risk(definition, index, scenes, *, model=None):
    from ..domains.common import sanitize_text

    reasons = []
    if definition.get("model") == MODEL_NAME:
        return {"level": "low", "reasons": reasons}
    for path, step in routine_steps(definition):
        kind = step["kind"]
        if kind in ("home.set_secure", "call"):
            reasons.append(f"Step {path} uses {step.get('tool', kind)}")
        if kind == "home.set":
            if "targetTemperature" in step["values"]:
                reasons.append(f"Step {path} sets a target temperature")
            try:
                targets = index.accessories_for(step["device"])
            except Unresolved:
                reasons.append(f"Step {path} has an unresolved accessory selector")
                continue
        elif kind == "scene.run":
            if not model or step["scene"] not in model.get("scenes", {}):
                reasons.append(f"Step {path} has an unresolved engine scene")
                continue
            targets = sorted(engine_scene_targets(model, step["scene"], index))
        elif kind == "home.scene":
            targets = scene_targets(step["scene"], scenes)
            if targets is None:
                reasons.append(f"Step {path} has an opaque or unresolved scene")
                continue
        else:
            continue
        for aid in targets:
            if not low_risk_accessory(index.accessories.get(aid, {})):
                device = index.accessories.get(aid, {})
                reason = sanitize_text(device.get("category") or "unknown category", 40)
                label = sanitize_text(index.label(aid), 120)
                reasons.append(f"Step {path} controls {label} ({reason})")
    return {"level": "owner" if reasons else "low", "reasons": list(dict.fromkeys(reasons))}


def activation_targets(version, index, scenes, *, model):
    """Bind the owner tap to stable identities, independent of labels and current values."""
    targets = []

    def device_ids(aids, fields=None):
        return {
            aid: sorted(
                cid
                for cid in index.accessories[aid]["char_ids"]
                if index.chars[cid]["writable"]
                and (fields is None or cid in fields or index.chars[cid]["type"] in fields)
            )
            for aid in sorted(aids)
        }

    def engine_scene(name):
        return [name, device_ids(engine_scene_targets(model, name, index))]

    def relay_scene(ref):
        matched = []
        for scene in scene_matches(ref, scenes):
            actions = scene.get("actions")
            identities = (
                [
                    [scene_action_target(action), scene_action_characteristic(action)]
                    for action in actions
                ]
                if isinstance(actions, list)
                else None
            )
            matched.append(
                [scene.get("id"), sorted(identities, key=repr) if identities is not None else None]
            )
        return sorted(matched, key=repr)

    definition = version["definition"]
    if definition.get("model") == MODEL_NAME:
        for name in sorted(definition.get("scenes", {})):
            targets.append([name, device_ids(engine_scene_targets(definition, name, index))])
        if settings := definition.get("vacation_replay"):
            from .replay import replay_matches

            aids = [
                aid
                for aid, row in index.accessories.items()
                if replay_matches(settings, row)
                and any(s["type"] == "lightbulb" for s in row["services"])
            ]
            targets.append(["vacation_replay", device_ids(aids, {"on", "brightness"})])
        return targets

    for path, selector in selectors(definition):
        try:
            targets.append([path, [list(pair) for pair in sorted(index.resolve(selector))]])
        except Unresolved:
            targets.append([path, None])
    for path, step in routine_steps(definition):
        kind = step["kind"]
        try:
            if kind in ("home.set", "home.set_secure"):
                if kind == "home.set":
                    fields = set(step["values"]) | set(step.get("characteristic_ids", {}).values())
                    if step.get("toggle") or "on" in fields:
                        fields.update(("on", "active"))
                else:
                    fields = {SECURE_TARGETS[step["values"]["target"]][0]}
                aids = index.accessories_for(step["device"])
                targets.append([path, device_ids(aids, fields)])
            elif kind == "scene.run":
                targets.append([path, engine_scene(step["scene"])])
            elif kind == "home.scene":
                targets.append([path, relay_scene(step["scene"])])
            elif kind == "state.set":
                targets.append([path, state_id(index, step["state"])])
            elif kind == "call":
                tool, args = step["tool"], step["args"]
                if tool in ("home_scene_run", "home_scene_undo"):
                    name = args.get("scene")
                    if isinstance(name, str) and name in model.get("scenes", {}):
                        targets.append([path, engine_scene(name)])
                elif tool in ("home_run_scene", "home_run_scene_secure"):
                    ref = args.get("scene_id")
                    if isinstance(ref, str):
                        targets.append([path, relay_scene(ref)])
                elif tool in ("home_set", "home_set_secure"):
                    aid, characteristic = args.get("accessory_id"), args.get("characteristic")
                    if isinstance(aid, str) and aid in index.accessories:
                        fields = (
                            {characteristic}
                            if isinstance(characteristic, str)
                            else {"on", "active"}
                        )
                        targets.append([path, device_ids([aid], fields)])
                elif tool == "home_state_set" and isinstance(ref := args.get("state"), str):
                    targets.append([path, state_id(index, ref)])
        except Unresolved:
            targets.append([path, None])
    return targets


def scene_action_characteristic(action):
    if not isinstance(action, dict):
        return None
    ref = action.get("characteristic")
    if isinstance(ref, dict):
        return ref.get("characteristicId") or ref.get("id")
    return action.get("characteristic_id") or action.get("characteristicId") or ref


def activation_summary(version, index, scenes, *, model=None):
    from ..domains.common import sanitize_text

    definition = version["definition"]
    name = definition.get("model") or definition["routine"]
    summary = f"Turn on {name} v{version['version']}."
    if name == MODEL_NAME and "model" in definition:
        return (
            f"{summary} Variables: {len(definition['variables'])}. "
            f"Events: {len(definition['events'])}."
            + (
                f" Scenes: {', '.join(scene['label'] for scene in definition['scenes'].values())}."
                if definition.get("scenes")
                else ""
            )
            + (
                " Vacation replay in "
                + ", ".join(
                    definition["vacation_replay"].get(
                        "lights", definition["vacation_replay"].get("rooms", ())
                    )
                )
                + "."
                if definition.get("vacation_replay")
                else ""
            )
        )

    triggers = []
    for trigger in definition["triggers"]:
        kind = trigger["kind"]
        if kind == "variable":
            triggers.append(f"{trigger['name']} changes")
        elif kind == "event":
            triggers.append(f"{trigger['name']} event")
        elif "device" in trigger:
            triggers.append(f"{kind} on {describe(trigger['device'])}")
        else:
            triggers.append(kind)
    controls = []
    for _, step in routine_steps(definition):
        kind = step["kind"]
        try:
            if kind in ("home.set", "home.set_secure"):
                labels = sorted(index.label(aid) for aid in index.accessories_for(step["device"]))
                if kind == "home.set_secure":
                    labels = [f"{label} → {step['values']['target']}" for label in labels]
                controls.extend(labels)
            elif kind == "scene.run":
                controls.append(f"engine scene {step['scene']}")
                controls.extend(
                    sorted(
                        index.label(aid)
                        for aid in engine_scene_targets(model or {}, step["scene"], index)
                    )
                )
            elif kind == "home.scene":
                targets = scene_targets(step["scene"], scenes)
                controls.append(
                    f"scene {step['scene']}" + (" (contents unknown)" if targets is None else "")
                )
                if targets is not None:
                    controls.extend(sorted(index.label(aid) for aid in targets))
            elif kind == "state.set":
                controls.append(index.label(f"state:{state_id(index, step['state'])}"))
            elif kind == "call":
                controls.append(f"tool {step['tool']}")
            elif kind in ("variable.set", "variable.reset", "event.fire"):
                controls.append(f"{kind} {step['name']}")
        except Unresolved:
            controls.append(f"{kind} (target unresolved)")
    summary += f" Triggers: {', '.join(dict.fromkeys(triggers))}."
    if controls:
        summary += f" Controls: {', '.join(dict.fromkeys(controls))}."
    if description := definition.get("description"):
        summary += f" Description: {description}"
    return sanitize_text(summary, 20_000)
