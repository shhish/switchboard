"""Checks a parsed routine against the live system, before the owner sees it.

Every device and scene must resolve, every `call` must name a real tool with
arguments its schema accepts, and the scopes the routine needs (which the
approval binds) must all be held by the author.
"""

from ..errors import CapabilityError
from ..schema import validate
from .evaluate import Unresolved
from .language import (
    EVENTS,
    MAX_RUNTIME,
    SECURE_TARGETS,
    routine_steps,
    step_conditions,
    walk_conditions,
)
from .model import EMPTY_MODEL, finite, normalize_value, until_value
from .scene_model import unknown_scene_rooms
from .templates import fields, has_template

# Tools a routine may never call: approvals and routine management stay with
# people, and nothing reaches past Switchboard's own policy.
FORBIDDEN = {
    "approvals_confirm",
    "routines_approve",
    "routines_propose",
    "routines_pause",
    "routines_run",
    "routines_disable",
    "home_model_propose",
    "home_scene_sync_restore",
    "home_journal_forget",
    "home_learn_now",
    "home_suggestion_update",
}

# A State the owner flips in the Home app to pause every routine.
PAUSE_STATE = "routines-paused"

STEP_SCOPES = {
    "home.set": "home:control",
    "home.scene": "home:control",
    "scene.run": "home:control",
    "state.set": "home:control",
    "home.set_secure": "home:secure",
    "variable.set": "routines:run",
    "variable.reset": "routines:run",
    "event.fire": "routines:run",
}


def selectors(definition):
    """Every device selector, with a path for messages."""
    for i, t in enumerate(definition["triggers"]):
        if "device" in t:
            yield f"triggers[{i}]", t["device"]
    for name in ("conditions", "until"):
        for cond in walk_conditions(definition.get(name)):
            if "device" in cond:
                yield name, cond["device"]
    for path, step in routine_steps(definition):
        for cond in step_conditions(step):
            if "device" in cond:
                yield f"steps.{path}", cond["device"]
        if "device" in step:
            yield f"steps.{path}", step["device"]


def all_conditions(definition):
    for name in ("conditions", "until"):
        yield from walk_conditions(definition.get(name))
    for _, step in routine_steps(definition):
        yield from step_conditions(step)


def check(core, definition, index, scenes, author, model=EMPTY_MODEL, values=None):
    """Returns (scopes, problems, warnings)."""
    problems, reads_model = check_model_references(definition, model, values)
    warnings = []
    scopes = {"routines:read"} if reads_model else set()
    uses_home = False
    for where, sel in selectors(definition):
        uses_home = True
        try:
            index.resolve(sel) if not where.startswith(
                "steps"
            ) or "device" not in sel else index.accessories_for(sel)
        except Unresolved as exc:
            problems.append(f"{where}: {exc}")
    if uses_home:
        scopes.add("home:read")
    for cond in all_conditions(definition):
        if cond["kind"] == "weather":
            scopes.add("weather:read")
        elif cond["kind"] == "calendar":
            scopes.add("calendar:read")
    for path, step in routine_steps(definition):
        kind = step["kind"]
        where = f"steps.{path}"
        if kind in STEP_SCOPES:
            scopes.add(STEP_SCOPES[kind])
        if kind == "home.set":
            check_home_set(index, step, where, problems)
        elif kind == "home.set_secure":
            check_secure(index, step, where, problems)
        elif kind == "state.set":
            try:
                if state_id(index, step["state"]) == PAUSE_STATE:
                    problems.append(f"{where}: routines can't change the Routines paused State")
            except Unresolved as exc:
                problems.append(f"{where}: {exc}")
        elif kind == "scene.run":
            scopes.add("routines:run")
        elif kind == "home.scene":
            if not any(
                step["scene"].casefold()
                in (s.get("id", "").casefold(), s.get("name", "").casefold())
                for s in scenes
            ):
                problems.append(f"{where}: no scene '{step['scene']}'")
        elif kind == "call":
            cap = core.registry.capabilities.get(step["tool"])
            if cap is None:
                problems.append(f"{where}: no tool '{step['tool']}'")
                continue
            if cap.name in FORBIDDEN or cap.name.startswith("routines_"):
                problems.append(f"{where}: routines can't call {cap.name}")
                continue
            scopes.add(cap.scope)
            if cap.name in ("home_scene_run", "home_scene_undo"):
                scopes.add("home:control")
            if has_template(step["args"]):
                warnings.append(
                    f"{where}: arguments use values from the run; checked again when it runs"
                )
            else:
                try:
                    validate(step["args"], cap.input_schema)
                except CapabilityError:
                    problems.append(f"{where}: arguments don't match {cap.name}'s schema")
            if cap.tier == "approval":
                warnings.append(f"{where}: {cap.name} asks you to approve each time it runs")
    for scope in sorted(scopes) if author else ():
        try:
            core.policy.require_scope(author, scope)
        except CapabilityError:
            problems.append(f"needs scope {scope}, which {author} doesn't have")
    return scopes, problems, warnings


def state_id(index, ref):
    """A State's id from its name or id (States are accessories in room States)."""
    key = ref.removeprefix("state:").casefold()
    for a in index.accessories.values():
        if a["room"] == "States" and key in (
            a["id"].removeprefix("state:").casefold(),
            a["name"].casefold(),
        ):
            return a["id"].removeprefix("state:")
    raise Unresolved(f"No State '{ref}'")


def check_home_set(index, step, where, problems):
    try:
        aids = index.accessories_for(step["device"])
    except Unresolved as exc:
        problems.append(f"{where}: {exc}")
        return
    from ..domains.home import SECURE_CHARACTERISTICS  # here: avoids an import cycle

    for aid in aids:
        writable = {
            c["type"] for c in index.chars.values() if c["accessory_id"] == aid and c["writable"]
        }
        for key in [*step["values"], *(("on",) if step.get("toggle") else ())]:
            if key in SECURE_CHARACTERISTICS:
                problems.append(f"{where}: '{key}' needs home.set_secure")
            elif key == "on" and writable & {"on", "active"}:
                continue
            elif key not in writable:
                problems.append(f"{where}: {index.label(aid)} has no writable '{key}'")


def check_secure(index, step, where, problems):
    try:
        aids = index.accessories_for(step["device"])
    except Unresolved as exc:
        problems.append(f"{where}: {exc}")
        return
    want, _ = SECURE_TARGETS[step["values"]["target"]]
    if len(aids) != 1:
        problems.append(f"{where}: home.set_secure acts on one device; {len(aids)} match")
    for aid in aids:
        types = {c["type"] for c in index.chars.values() if c["accessory_id"] == aid}
        if want not in types:
            problems.append(
                f"{where}: {index.label(aid)} can't be set to {step['values']['target']}"
            )


def value_references(definition):
    """Collect the numeric references and their permitted bounds."""
    yield "cooldown", definition["cooldown_s"], ("duration",), 0, 86400
    if "max_runtime_s" in definition:
        yield "max_runtime", definition["max_runtime_s"], ("duration",), 1, MAX_RUNTIME
    for path, step in routine_steps(definition):
        kind = step["kind"]
        if kind == "wait":
            yield f"steps.{path}.wait", step["seconds"], ("duration",), 1, 86400
        elif kind == "wait_until" and "target" not in step:
            yield f"steps.{path}.wait_until.for", step["for_s"], ("duration",), 0, 7 * 86400
            yield f"steps.{path}.wait_until.timeout", step["timeout_s"], ("duration",), 1, 86400
        elif kind == "notify" and "cooldown_s" in step:
            yield f"steps.{path}.notify.cooldown", step["cooldown_s"], ("duration",), 1, MAX_RUNTIME
        elif kind == "home.set":
            for name, value in step["values"].items():
                if isinstance(value, dict) and "by" in value:
                    continue
                yield f"steps.{path}.home.set.{name}", value, ("number", "percent"), None, None


def reference_problem(name, var, value, units, minimum, maximum):
    if var.get("unit") not in units:
        return f"'{name}' must be a {' or '.join(units)} setting"
    if not finite(value):
        return f"'{name}' must supply a finite number"
    if var["unit"] == "duration" and value <= 0:
        return f"'{name}' must supply a positive duration"
    if minimum is not None and not minimum <= value <= maximum:
        return f"'{name}' must supply {minimum}–{maximum} seconds"
    return None


def check_model_references(definition, model, values=None):
    problems = []
    reads = False

    def variable(name, path):
        var = model["variables"].get(name)
        if var is None:
            problems.append(f"{path}: unknown variable '{name}'")
        return var

    def value(var, candidate, path, *, read=False):
        try:
            normalize_value(var, candidate, read=read)
        except (ValueError, OverflowError) as exc:
            problems.append(f"{path}: {exc}")

    def event(name, path):
        if name not in model["events"]:
            problems.append(f"{path}: unknown event '{name}'")

    for i, trigger in enumerate(definition["triggers"]):
        path = f"triggers[{i}]"
        if trigger["kind"] == "variable":
            reads = True
            if var := variable(trigger["name"], path):
                for key in ("to", "from"):
                    if key in trigger:
                        value(var, trigger[key], f"{path}.{key}", read=True)
        elif trigger["kind"] == "event" and trigger["name"] not in EVENTS:
            reads = True
            event(trigger["name"], path)

    for cond in all_conditions(definition):
        if cond["kind"] != "variable":
            continue
        reads = True
        path = f"condition variable '{cond['name']}'"
        if var := variable(cond["name"], path):
            if var["type"] != "setting" and ("above" in cond or "below" in cond):
                problems.append(f"{path}: above and below require a setting")
            for item in cond.get("in", [cond["is"]] if "is" in cond else []):
                value(var, item, path, read=True)

    for path, ref, units, minimum, maximum in value_references(definition):
        if not isinstance(ref, dict):
            continue
        reads = True
        if var := variable(ref["var"], path):
            resolved = var.get("value") if values is None else values.get(ref["var"])
            if problem := reference_problem(ref["var"], var, resolved, units, minimum, maximum):
                problems.append(f"{path}: {problem}")

    for path, step in routine_steps(definition):
        kind = step["kind"]
        path = f"steps.{path}.{kind}"
        if kind == "scene.run":
            scenes = model.get("scenes", {})
            name = step["scene"]
            if name not in scenes:
                problems.append(f"{path}: unknown engine scene '{name}'")
            elif "rooms" in step:
                for room in unknown_scene_rooms(scenes, name, step["rooms"]):
                    problems.append(f"{path}: scene '{name}' has no room '{room}'")
        if kind in ("variable.set", "variable.reset"):
            if var := variable(step["name"], path):
                if var["type"] in ("occupancy", "person_home"):
                    problems.append(f"{path}: '{step['name']}' is computed")
                elif kind == "variable.set":
                    value(var, step["value"], path)
                    if "until" in step:
                        try:
                            if var["type"] == "setting":
                                raise ValueError("settings do not expire")
                            until_value(step["until"], next_allowed=var["type"] == "period")
                        except (ValueError, OverflowError) as exc:
                            problems.append(f"{path}: {exc}")
        elif kind == "event.fire":
            event(step["name"], path)
        elif kind == "call" and step["tool"] in (
            "home_variable_set",
            "home_variable_reset",
            "home_event_fire",
        ):
            problems.append(f"{path}: use variable.set, variable.reset or event.fire")
        if kind == "call" and step["tool"] == "home_variable_history":
            name = step["args"].get("name")
            if isinstance(name, str) and not has_template(name):
                variable(name, path)
        if kind in ("notify", "call"):
            for field in fields(step):
                if field == "var":
                    problems.append(f"{path}: use var.<name> in templates")
                elif field.startswith("var."):
                    reads = True
                    variable(field.removeprefix("var."), path)
    return problems, reads
