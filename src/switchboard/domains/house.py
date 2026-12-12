"""House model, variable state and events on the existing routines scopes."""

from ..errors import CapabilityError
from ..execution import ROUTINE_CAUSE
from ..memory_subjects import MemorySubject
from ..routines.evaluate import HomeIndex, Unresolved
from ..routines.house import history_since
from ..routines.language import HOUSE_NAME, MODEL_NAME, RoutineError, definition_hash
from ..routines.model import EVIDENCE_TYPES, evidence_devices, occupancy_sensors, parse_model
from ..routines.scene_model import coverage
from ..routines.store import MODEL_RECORD
from ..schema import obj, string
from .common import array, output
from .routines import ANY, HASH, REQUEST_HINT, RISK, engine, version_row

NAME = {"type": "string", "pattern": f"^{HOUSE_NAME.pattern}$", "maxLength": 64}
SCALAR = {"type": ["string", "number", "boolean"], "maxLength": 200}
UNTIL = {"type": ["string", "number"], "maxLength": 64}
MODEL_INPUT = obj({"yaml": string(20_000)}, ("yaml",))


async def prepare_model(core, source, *, preview_scenes=False):
    try:
        model = parse_model(source)
    except RoutineError as exc:
        raise CapabilityError("invalid_model", "; ".join(exc.problems)) from None
    eng = engine(core)
    devices, problems = {}, []
    index = eng.index
    occupancies = {
        name: definition
        for name, definition in model["variables"].items()
        if definition["type"] == "occupancy"
    }
    sources = model["variables"].get("person_home", {}).get("sources", [])
    scene_report = None
    if (
        occupancies
        or "scenes" in model
        or "vacation_replay" in model
        or any("state" in row or "door_lock" in row for row in sources)
    ):
        if not eng.index_ready or "scenes" in model or "vacation_replay" in model:
            index = HomeIndex(eng.clock)
            try:
                rows = await core.backends.get("home", "/accessories")
                states = (
                    await core.backends.get("home", "/states")
                    if any("state" in row for row in sources)
                    else []
                )
                if not isinstance(rows, list):
                    raise CapabilityError("backend_invalid", "home: invalid accessory listing")
                rooms = []
                if model.get("scenes") or model.get("vacation_replay"):
                    try:
                        rooms = await core.backends.get("home", "/rooms")
                    except CapabilityError:
                        pass
                index.load(
                    [*rows, *index.state_rows(states)],
                    rooms=rooms if isinstance(rooms, list) else (),
                )
            except CapabilityError:
                raise CapabilityError(
                    "home_unavailable", "HomeRelay is unreachable; can't check house model devices"
                ) from None
        for name, definition in occupancies.items():
            pairs, issues = occupancy_sensors(index, definition)
            problems.extend(f"variables.{name}.{issue}" for issue in issues)
            devices[name] = [
                {"device": index.label(aid), "characteristic": index.chars[cid]["type"]}
                for aid, cid in pairs
            ]
            for i, item in enumerate(definition.get("evidence", ())):
                if "device" in item:
                    try:
                        evidence_devices(index, item["device"], EVIDENCE_TYPES)
                    except Unresolved as exc:
                        problems.append(f"variables.{name}.evidence[{i}].device: {exc}")
        for i, row in enumerate(sources):
            try:
                if "state" in row:
                    evidence_devices(index, row["state"], ("on",), state=True)
                if "door_lock" in row:
                    evidence_devices(index, row["door_lock"], ("lockState",))
            except Unresolved as exc:
                problems.append(f"person_home.sources[{i}]: {exc}")
        if replay := model.get("vacation_replay"):
            rooms = index.rooms | {
                device["room"].casefold() for device in index.accessories.values()
            }
            if "lights" in replay:
                from ..routines.risk import low_risk_accessory

                for name in replay["lights"]:
                    try:
                        candidates = index.accessories_for({"ref": name})
                        row = index.accessories[candidates[0]]
                        if not low_risk_accessory(row) or not any(
                            service["type"] == "lightbulb" for service in row["services"]
                        ):
                            raise Unresolved(f"'{name}' is not a supported light")
                    except Unresolved as exc:
                        problems.append(f"vacation_replay.lights: {exc}")
            else:
                problems.extend(
                    f"vacation_replay.rooms: unknown room '{room}'"
                    for room in replay["rooms"]
                    if room.casefold() not in rooms
                )
        if "scenes" in model:
            values = eng.preview_values(model)
            problems.extend(coverage(model, index, values, eng.scene_engine.elevation())[2])
            if preview_scenes:
                apple = []
                if any(scene["sync_to_home"] for scene in model["scenes"].values()):
                    try:
                        apple = await core.backends.home_scenes()
                    except CapabilityError:
                        pass  # A later sync records the backend error and retries.
                scene_report = eng.scene_engine.report(model, index, values, apple=apple)
    if problems:
        raise CapabilityError("invalid_model", "; ".join(problems))
    return model, devices, definition_hash(model, ()), scene_report, index


def preview(eng, model, devices):
    now = eng.clock()
    values = eng.preview_values(model)
    variables = []
    for name, definition in model["variables"].items():
        row = {"name": name, **definition, "current": values[name]}
        if definition["type"] == "period":
            record = eng.house.records.get(name, {})
            decisions = (
                record.get("decisions", {})
                if definition == eng.house.model["variables"].get(name)
                else {}
            )
            row.update(
                eng.house.schedule(
                    definition, now, eng.zone, eng.evaluator.location, decisions
                ).view()
            )
        if name in devices:
            row["resolved_sensors"] = devices[name]
        variables.append(row)
    return {"variables": variables, "events": events(model)}


def events(model):
    return [{"name": name, **definition} for name, definition in sorted(model["events"].items())]


def register(registry):
    @registry.declare(
        "home_model_plan",
        "Preview the house model",
        "House model validation and preview. Use when drafting variables, occupancy, events "
        "or room scenes. Requires house.model YAML and HomeRelay for device selectors. "
        "Returns resolved devices, scene coverage and problems, and the model hash.",
        MODEL_INPUT,
        scope="routines:read",
        memory=MemorySubject("routines", subjects=(MODEL_NAME,)),
        timeout_s=30,
        max_result_chars=100_000,
        audit_hash_fields=frozenset({"yaml"}),
        output_schema=output(model=string(64), hash=HASH, plan=ANY),
    )
    async def plan_model(core, client, args):
        model, devices, hashed, scenes, _ = await prepare_model(
            core, args["yaml"], preview_scenes=True
        )
        return {
            "status": "ok",
            "model": MODEL_NAME,
            "hash": hashed,
            "plan": {**preview(engine(core), model, devices), **(scenes or {})},
        }

    @registry.declare(
        "home_model_propose",
        "Propose the house model",
        "House model proposal. Use when editing home variables, events or room scenes. Requires "
        "house.model YAML and HomeRelay for device selectors. Returns the pending version, "
        "hash, low-risk assessment and approval hint.",
        MODEL_INPUT,
        scope="routines:propose",
        memory=MemorySubject("routines", subjects=(MODEL_NAME,)),
        tier="write",
        idempotent=True,
        timeout_s=30,
        audit_hash_fields=frozenset({"yaml"}),
        output_schema=output(
            model=string(64),
            version={"type": "integer"},
            hash=HASH,
            approve=string(200),
            risk=RISK,
            request_approval=REQUEST_HINT,
            existing={"type": "boolean"},
        ),
    )
    async def propose_model(core, client, args):
        model, _, hashed, _, _ = await prepare_model(core, args["yaml"])
        eng = engine(core)
        if model.get("vacation_replay"):
            core.policy.require_scope(client, "home:control")
        stored = eng.store.add_version(MODEL_RECORD, args["yaml"], model, (), client, hashed)
        command = f"sb routines approve {MODEL_NAME} {hashed}"
        return {
            "status": stored["status"],
            "model": MODEL_NAME,
            "version": stored["version"],
            "hash": hashed,
            "approve": command,
            "risk": {"level": "low", "reasons": []},
            "request_approval": {"routine": MODEL_NAME, "hash": hashed},
            "existing": stored["existing"],
        }

    @registry.declare(
        "home_model_get",
        "Show house model versions",
        "House model versions and YAML. Use when reviewing the active model or a pending proposal. "
        "Requires routine read access. Returns the active version and up to ten pending versions.",
        obj(),
        scope="routines:read",
        memory=MemorySubject("routines", subjects=(MODEL_NAME,)),
        max_result_chars=250_000,
        output_schema=output(active={"type": ["object", "null"]}, pending=array()),
    )
    async def get_model(core, client, args):
        versions = engine(core).store.versions(MODEL_RECORD)
        active = next((v for v in versions if v["status"] == "active"), None)
        pending = [v for v in versions if v["status"] == "proposed"][:10]
        return {
            "status": "ok",
            "active": version_row(active, full=True) if active else None,
            "pending": [version_row(v, full=True) for v in pending],
        }

    @registry.declare(
        "home_variables",
        "List house variables and events",
        "House variables and named events. Use when checking current values, override expiry, "
        "period schedules or occupancy evidence. Requires routine read access. Returns variables, "
        "including occupancy probability, contributors, hold and presence gate, and named events.",
        obj(),
        scope="routines:read",
        memory=MemorySubject("routines", subjects=(MODEL_NAME,)),
        max_result_chars=150_000,
        output_schema=output(variables=array(), events=array()),
    )
    async def list_variables(core, client, args):
        eng = engine(core)
        eng.expire_house()
        eng.compute_house(occupancy_only=True, managed_only=True)
        now = eng.clock()
        return {
            "status": "ok",
            "variables": [
                eng.house.describe(name, now, eng.zone, eng.evaluator.location)
                for name in sorted(eng.house.model["variables"])
            ],
            "events": events(eng.house.model),
        }

    @registry.declare(
        "home_variable_history",
        "Read house variable history",
        "House variable change history. Use when checking when a value changed and what caused it. "
        "Requires a variable name. Limit is 1–200, and since is an optional ISO time with a "
        "timezone. Returns newest changes first.",
        obj(
            {
                "name": NAME,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "since": string(64),
            },
            ("name",),
        ),
        scope="routines:read",
        memory=MemorySubject("routines", subjects=(MODEL_NAME,)),
        max_result_chars=150_000,
        output_schema=output(name=NAME, history=array()),
    )
    async def variable_history(core, client, args):
        eng = engine(core)
        eng.expire_house()
        name = args["name"]
        eng.house.definition(name)
        limit = args.get("limit", 50)
        rows = eng.house.store.history(
            name, limit + 1, history_since(args.get("since")), eng.clock()
        )
        return {
            "status": "ok",
            "name": name,
            "history": rows[:limit],
            "limit": limit,
            "truncated": len(rows) > limit,
        }

    @registry.declare(
        "home_variable_set",
        "Set a house variable",
        "Set a house variable or override a period. Use when changing a writable home variable. "
        "Requires a name and a valid value. Choice and switch may expire; period overrides default "
        "to the next boundary. Returns the updated record.",
        obj({"name": NAME, "value": SCALAR, "until": UNTIL}, ("name", "value")),
        scope="routines:run",
        memory=MemorySubject("routines", arg_keys=("name",)),
        tier="write",
        idempotent=False,
        output_schema=output(variable=ANY),
    )
    async def set_variable(core, client, args):
        cause = ROUTINE_CAUSE.get()
        row = await engine(core).change_variable(
            args["name"], cause or client, cause, value=args["value"], until=args.get("until")
        )
        return {"status": "ok", "variable": row}

    @registry.declare(
        "home_variable_reset",
        "Reset a house variable",
        "Reset a house variable to its default or schedule. Use when clearing a manual value, "
        "expiry or period override. Requires a writable variable name. Returns the updated record.",
        obj({"name": NAME}, ("name",)),
        scope="routines:run",
        memory=MemorySubject("routines", arg_keys=("name",)),
        tier="write",
        idempotent=True,
        output_schema=output(variable=ANY),
    )
    async def reset_variable(core, client, args):
        cause = ROUTINE_CAUSE.get()
        row = await engine(core).change_variable(args["name"], cause or client, cause, reset=True)
        return {"status": "ok", "variable": row}

    @registry.declare(
        "home_occupancy_hold",
        "Hold a room occupied",
        "Room occupancy hold. Use when a room should stay occupied. Requires a room or occupancy "
        "variable name, on or off, and routine run access. Optional expiry accepts a duration, "
        "local clock time or zoned ISO time. Leaving releases the hold. Returns the room variable.",
        obj({"room": string(200), "on": {"type": "boolean"}, "until": UNTIL}, ("room", "on")),
        scope="routines:run",
        memory=MemorySubject("routines", arg_keys=("room",)),
        tier="write",
        idempotent=False,
        output_schema=output(variable=ANY),
    )
    async def hold_occupancy(core, client, args):
        cause = ROUTINE_CAUSE.get()
        row = engine(core).occupancy_hold(
            args["room"], args["on"], args.get("until"), cause or client, cause
        )
        return {"status": "ok", "variable": row}

    @registry.declare(
        "home_event_fire",
        "Fire a house event",
        "Fire a named house event. Use when starting routines that listen for a momentary event, "
        "such as leaving or bedtime. Requires an event defined in the active model. Returns the "
        "fired event name and its source.",
        obj({"name": NAME}, ("name",)),
        scope="routines:run",
        memory=MemorySubject("routines", arg_keys=("name",)),
        tier="write",
        idempotent=False,
        output_schema=output(name=NAME, set_by=string(128)),
    )
    async def fire_event(core, client, args):
        cause = ROUTINE_CAUSE.get()
        return await engine(core).fire_house_event(args["name"], cause or client, cause)
