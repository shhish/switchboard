"""HomeRelay reads and policy-gated controls with separate credentials."""

import base64
import json
import re
from contextlib import nullcontext
from hashlib import sha256
from urllib.parse import quote

from ..errors import CapabilityError
from ..execution import ROUTINE_CAUSE, ROUTINE_LOW_RISK, ROUTINE_WRITE, Execution, ulid
from ..memory import CALL_CONTEXT
from ..memory_subjects import MemorySubject
from ..routines.engine import StepFailed
from ..routines.evaluate import Unresolved
from ..routines.journal import REPLAY_ACTOR, journal_guard
from ..routines.language import HOUSE_NAME
from ..routines.risk import low_risk_accessory, scene_action_target
from ..routines.validator import state_id
from ..schema import obj, string
from .common import array, output, pick, require_one, selected
from .routines import engine

SAFE_TYPES = {
    "lightbulb",
    "switch",
    "outlet",
    "fan",
    "thermostat",
    "heaterCooler",
    "heater",
    "airConditioner",
    "windowCovering",
    "airPurifier",
    "humidifier",
    "dehumidifier",
}
SAFE_CHARACTERISTICS = {
    "on",
    "active",
    "brightness",
    "hue",
    "saturation",
    "colorTemperature",
    "rotationSpeed",
    "rotationDirection",
    "fanMode",
    "targetTemperature",
    "targetHeatingCooling",
    "targetHumidity",
    "targetPosition",
    "targetHorizontalTiltAngle",
    "targetVerticalTiltAngle",
    "holdPosition",
    "purifierMode",
    "targetHeaterCoolerState",
    "targetHumidifierDehumidifierState",
    "coolingThresholdTemperature",
    "heatingThresholdTemperature",
    "relativeHumidityDehumidifierThreshold",
    "relativeHumidityHumidifierThreshold",
}
SECURE_CHARACTERISTICS = {
    "lockTarget",
    "doorTarget",
    "securitySystemTargetState",
    "targetSecuritySystemState",
}


def path_id(identifier):
    if identifier in (".", "..") or "/" in identifier:
        raise CapabilityError("invalid_arguments", "Use a stable HomeRelay ID")
    return quote(identifier, safe="")


def approval_name(core, args, kind, key):
    # The id is what acts, so the owner sees the cached name for that id, or the id
    # itself. A caller-supplied name is never shown: it could describe another device.
    return next(
        (
            row["name"]
            for row in core.context.cached_entities("home")
            if row["kind"] == kind and row["id"] == args[key]
        ),
        args[key],
    )


def accessory_approval_detail(core, args):
    change = args["action"]
    if change == "set":
        change = f"{args['characteristic']} → {args['value']}"
    return [
        {"label": "Accessory", "value": approval_name(core, args, "accessory", "accessory_id")},
        {"label": "Change", "value": change},
    ]


def scene_approval_detail(core, args):
    return [
        {"label": "Scene", "value": approval_name(core, args, "scene", "scene_id")},
        {"label": "Change", "value": "Run scene"},
    ]


def classify(row):
    services = row.get("services")
    if (
        not isinstance(services, list)
        or not services
        or not isinstance(row.get("category"), str)
        or not all(
            isinstance(service, dict)
            and isinstance(service.get("type"), str)
            and isinstance(service.get("characteristics"), list)
            for service in services
        )
    ):
        raise CapabilityError("backend_invalid", "home: full service details are required")
    types = {row.get("category", ""), *(service["type"] for service in services)}
    sensitive = any(
        any(word in kind.casefold() for word in ("lock", "garage", "security", "alarm"))
        or kind in {"door", "window", "smokeSensor", "carbonMonoxideSensor"}
        for kind in types
    )
    if not sensitive and not (
        row["category"] in SAFE_TYPES
        or (row["category"] == "other" and types.intersection(SAFE_TYPES))
    ):
        raise CapabilityError(
            "unsupported_accessory", "Accessory type is not supported for control"
        )
    return sensitive


async def read_accessory(core, identifier):
    row = await core.backends.get("home", "/accessories/" + path_id(identifier))
    if not isinstance(row, dict) or row.get("id") != identifier:
        raise CapabilityError(
            "invalid_arguments", "Use a stable accessory ID from home_list/home_get"
        )
    return row


def check_accessory(core, row, secure):
    sensitive = classify(row)
    if sensitive and not secure:
        raise CapabilityError("secure_required", "Sensitive accessory; use home_set_secure")
    core.policy.require_home("accessories", row["id"], secure=secure)


def set_preflight(core, client, args):
    action = args["action"]
    if action == "set" and not {"characteristic", "value"} <= args.keys():
        raise CapabilityError("invalid_arguments", "Invalid arguments: schema constraint")
    if action != "set" and ("characteristic" in args or "value" in args):
        raise CapabilityError(
            "invalid_arguments", "Only action set requires characteristic and value"
        )


def check_routine_risk(row):
    if ROUTINE_LOW_RISK.get() and not low_risk_accessory(row):
        raise CapabilityError("owner_required", "The routine target now needs owner review")


async def set_accessory(core, client, args, secure):
    set_preflight(core, client, args)
    action = args["action"]
    row = await read_accessory(core, args["accessory_id"])
    check_routine_risk(row)
    check_accessory(core, row, secure)
    path = "/accessories/" + path_id(row["id"])
    if action == "set":
        matches = [
            characteristic
            for service in row["services"]
            for characteristic in service["characteristics"]
            if isinstance(characteristic, dict)
            and characteristic.get("writable") is True
            and (service["type"] in SAFE_TYPES or secure)
            and characteristic.get("type")
            in (SAFE_CHARACTERISTICS | SECURE_CHARACTERISTICS if secure else SAFE_CHARACTERISTICS)
            and args["characteristic"] in (characteristic.get("id"), characteristic.get("type"))
        ]
        if len(matches) != 1:
            raise CapabilityError(
                "invalid_arguments", "Choose one supported writable characteristic type or ID"
            )
        # Bind low-level writes to a characteristic proven to belong to this accessory.
        path = "/characteristics/" + path_id(matches[0]["id"])
        payload = {"value": args["value"]}
        method = "PUT"
    else:
        if not secure and any(
            char.get("type") in {"on", "active"} and char.get("writable") is True
            for service in row["services"]
            if service["type"] not in SAFE_TYPES and service["type"] != "accessoryInformation"
            for char in service["characteristics"]
            if isinstance(char, dict)
        ):
            raise CapabilityError(
                "unsupported_accessory", "Power control spans unsupported services"
            )
        controls = {
            char.get("type")
            for service in row["services"]
            for char in service["characteristics"]
            if isinstance(char, dict)
            and char.get("writable") is True
            and (service["type"] in SAFE_TYPES or secure)
        }
        if not controls.intersection({"on", "active"} | ({"lockTarget"} if secure else set())):
            raise CapabilityError(
                "invalid_arguments", "Accessory has no supported power/toggle control"
            )
        if action != "toggle" and not controls.intersection({"on", "active"}):
            raise CapabilityError(
                "invalid_arguments", "Use set with lockTarget/doorTarget for secure control"
            )
        if action == "toggle":
            path += "/toggle"
        payload = {} if action == "toggle" else {"on": action == "on"}
        method = "POST"
    if action == "set":
        target, target_value = matches[0], payload["value"]
    elif action == "toggle":
        target = target_value = None
    else:
        # Match HomeRelay's "on" alias: writable on first, then active,
        # with the primary service first within each type.
        power = [
            (char["type"] != "on", service.get("primary") is not True, char)
            for service in row["services"]
            if service["type"] != "accessoryInformation"
            for char in service["characteristics"]
            if isinstance(char, dict)
            and isinstance(char.get("id"), str)
            and char.get("writable") is True
            and char.get("type") in {"on", "active"}
        ]
        target = min(power, key=lambda item: item[:2], default=(False, False, None))[2]
        target_value = payload["on"]
    target_id = target["id"] if target else None
    cap = "home_set_secure" if secure else "home_set"
    replay = core.routines.replay if core.routines is not None else None
    is_replay = ROUTINE_CAUSE.get() == REPLAY_ACTOR

    async def send():
        core.policy.require(client, core.registry.capabilities[cap])
        check_accessory(core, row, secure)
        if is_replay:
            if not replay or action != "set" or not replay.permits_write(row, matches[0]["id"]):
                raise CapabilityError("replay_stopped", "Vacation replay conditions changed")
            # The snapshot used by dispatch must follow any issued cleanup write we waited on.
            current = await read_accessory(core, row["id"])
            cid = matches[0]["id"]
            if not replay.permits_write(current, cid):
                raise CapabilityError("replay_stopped", "Vacation replay conditions changed")
            check_routine_risk(current)
            check_accessory(core, current, secure)
            if not replay.guard(current, cid, payload["value"]):
                raise CapabilityError(
                    "replay_state_changed", "Replay no longer owns the light state"
                )
        elif replay and replay.active():
            replay.forget_light(row["id"])
        index = core.routines.index if core.routines is not None else None
        char = index.chars.get(target_id) if index is not None else None
        receipt_id = target_id if action == "set" else row["id"]
        epoch = char["reachability_epoch"] if char else None
        receipt = None
        writer = ROUTINE_WRITE.get()
        if index is not None and writer and not is_replay:
            with journal_guard("capture a routine write"):
                receipt = core.routines.prepare_write_receipt(*writer, args)
        echo = nullcontext()
        if target and index is not None and writer and not is_replay:
            # Track tagged reports that arrive while HomeRelay is sending its receipt.
            echo = core.routines.track_echo_write(
                row["id"], target, target_value, ROUTINE_CAUSE.get()
            )
        with echo as write:
            reply = await core.backends.request("home", path, payload=payload, method=method)
            accepted = isinstance(reply, dict) and reply.get("id") == receipt_id
            if accepted and write is not None:
                with journal_guard("record an accepted routine write for echo matching"):
                    core.routines.remember_echo_write(row["id"], write)
        if accepted and action == "set" and char:
            # This value may still reflect HomeKit's pre-write cache.
            value = reply.get("value", target_value)
            index.write_ack(target_id, value, epoch, int(core.routines.clock() * 1000))
        if receipt and accepted:
            with journal_guard("record a routine write"), core.routines.store.db:
                receipt()
        return reply

    if core.routines is None:
        data = await send()
    else:
        data = await core.routines.dispatch_home_write((row["id"],), send)
    if action == "set":
        if not isinstance(data, dict) or data.get("id") != matches[0]["id"]:
            raise CapabilityError("backend_invalid", "home: invalid characteristic receipt")
        # PUT returns a characteristic, not an accessory. Do not claim device readback.
        return {"status": "ok", "accessory_id": row["id"], "action": action}
    if not isinstance(data, dict) or data.get("id") != row["id"]:
        raise CapabilityError("backend_invalid", "home: invalid control receipt")
    return {
        "status": "ok",
        "accessory_id": row["id"],
        "action": action,
        "accessory": accessory(data),
    }


async def run_scene(core, client, args, secure):
    identifier = args["scene_id"]
    path_id(identifier)
    scenes = await core.backends.home_scenes()
    if not isinstance(scenes, list):
        raise CapabilityError("backend_invalid", "home: invalid scenes response")
    matches = [row for row in scenes if isinstance(row, dict) and row.get("id") == identifier]
    if len(matches) != 1:
        raise CapabilityError("invalid_arguments", "Use a stable scene ID from home_list")
    scene = matches[0]
    actions = scene.get("actions")
    targets = []
    if ROUTINE_LOW_RISK.get() and not isinstance(actions, list):
        raise CapabilityError("owner_required", "The routine scene now needs owner review")
    if "actions" in scene:
        if not isinstance(actions, list):
            raise CapabilityError("backend_invalid", "home: invalid scene actions")
        for action in actions:
            target = scene_action_target(action)
            if target is None:
                raise CapabilityError(
                    "backend_invalid", "home: scene action has no stable accessory ID"
                )
            row = await read_accessory(core, target)
            check_routine_risk(row)
            if classify(row) and not secure:
                raise CapabilityError(
                    "secure_required", "Sensitive scene; use home_run_scene_secure"
                )
            targets.append(row)
    cap = "home_run_scene_secure" if secure else "home_run_scene"
    cause = ROUTINE_CAUSE.set(ROUTINE_CAUSE.get() or f"apple-scene:{ulid()}")
    try:

        async def send():
            core.policy.require(client, core.registry.capabilities[cap])
            core.policy.require_home(
                "scenes", identifier, secure=secure, opaque="actions" not in scene
            )
            for row in targets:
                check_accessory(core, row, secure)
            if core.routines and core.routines.replay.active():
                replay = core.routines.replay
                affected = (
                    (row["id"] for row in targets)
                    if isinstance(actions, list)
                    else replay.owned_ids()
                )
                for aid in affected:
                    replay.forget_light(aid)
            return await core.backends.request(
                "home", "/scenes/" + path_id(identifier) + "/run", payload={}
            )

        if core.routines is None:
            data = await send()
        else:
            target_ids = [row["id"] for row in targets] if isinstance(actions, list) else [None]
            data = await core.routines.dispatch_home_write(target_ids, send)
    finally:
        ROUTINE_CAUSE.reset(cause)
    if not isinstance(data, dict) or data.get("id") != identifier:
        raise CapabilityError("backend_invalid", "home: invalid scene receipt")
    if eng := getattr(core, "routines", None):
        rooms = set()
        for row in targets:
            cached = eng.index.accessories.get(row["id"], {})
            rooms.add(
                (
                    row.get("home") or cached.get("home", ""),
                    row.get("room") or cached.get("room", ""),
                )
            )
        eng.scene_engine.end_rooms(rooms)
    return {
        "status": "ok",
        "scene": pick(data, ("id", "name", "home", "kind")),
        "actions_exposed": actions is not None,
        "limitations": []
        if actions is not None
        else ["HomeRelay does not expose scene contents; sensitive targets cannot be detected"],
    }


def accessory(row):
    result = pick(row, ("id", "name", "home", "room", "category", "reachable"))
    # Fixed public state names; omit vendor-defined or unexpected payloads.
    result["state"] = pick(
        row.get("state", {}),
        (
            "on",
            "active",
            "brightness",
            "hue",
            "saturation",
            "colorTemperature",
            "currentTemperature",
            "targetTemperature",
            "currentHeatingCooling",
            "targetHeatingCooling",
            "humidity",
            "lockState",
            "lockTarget",
            "rotationSpeed",
            "position",
            "targetPosition",
            "motion",
            "occupancy",
            "contact",
            "batteryLevel",
            "lowBattery",
            "inUse",
            "doorState",
            "doorTarget",
        ),
    )
    return result


SCENE = selected(("id", "name", "home", "kind"))
ACCESSORY = obj(
    {
        **selected(("id", "name", "home", "room", "category", "reachable"))["properties"],
        "state": selected(
            (
                "on",
                "active",
                "brightness",
                "hue",
                "saturation",
                "colorTemperature",
                "currentTemperature",
                "targetTemperature",
                "currentHeatingCooling",
                "targetHeatingCooling",
                "humidity",
                "lockState",
                "lockTarget",
                "rotationSpeed",
                "position",
                "targetPosition",
                "motion",
                "occupancy",
                "contact",
                "batteryLevel",
                "lowBattery",
                "inUse",
                "doorState",
                "doorTarget",
            )
        ),
    }
)
HOME = obj(
    {
        **selected(("id", "name"))["properties"],
        "counts": obj({key: {"type": "integer"} for key in ("rooms", "accessories", "scenes")}),
        "matched_accessories": {"type": "integer"},
        "rooms": array(selected(("id", "name", "home"))),
        "accessories": array(ACCESSORY),
        "scenes": array(SCENE),
    }
)


HOME_FILTERS = ("room", "category", "name")
HOME_PAGE_SIZE = 150
ENGINE_SCENE = {**string(64), "pattern": f"^{HOUSE_NAME.pattern}$"}


def inventory_cursor(key, filter_id):
    return base64.urlsafe_b64encode(json.dumps([filter_id, *key]).encode()).decode()


def decode_inventory_cursor(cursor, filter_id):
    if cursor is None:
        return (-1, "", "", -1, -1)
    try:
        digest, rank, home, item, home_index, item_index = json.loads(
            base64.b64decode(cursor, altchars=b"-_", validate=True)
        )
        if (
            digest == filter_id
            and type(rank) is int
            and 0 <= rank <= 3
            and isinstance(home, str)
            and isinstance(item, str)
            and type(home_index) is int
            and home_index >= 0
            and type(item_index) is int
            and item_index >= 0
        ):
            return rank, home, item, home_index, item_index
    except (ValueError, TypeError):
        pass
    raise CapabilityError("invalid_arguments", "Use the home_list cursor with the same filters")


def inventory_row(row, keys):
    if not isinstance(row, dict) or any(
        type(value) is not (bool if key == "reachable" else str)
        for key in keys
        if (value := row.get(key)) is not None
    ):
        raise CapabilityError("backend_invalid", "home: invalid inventory record")
    return pick(row, keys)


def inventory_page(homes, args):
    if not isinstance(homes, list):
        raise CapabilityError("backend_invalid", "home: invalid inventory")
    filters = {key: args[key].strip().casefold() for key in HOME_FILTERS if key in args}
    filter_id = sha256(json.dumps(filters, sort_keys=True).encode()).hexdigest()[:16]
    cursor = decode_inventory_cursor(args.get("cursor"), filter_id)
    fields = {
        "accessories": ("id", "name", "room", "category", "reachable"),
        "rooms": ("id", "name", "home"),
        "scenes": ("id", "name", "home", "kind"),
    }
    groups, entries = {}, []
    for home_index, home in enumerate(homes):
        info = inventory_row(home, ("id", "name"))
        key = home.get("id") or home.get("name") or ""
        group = groups[home_index] = {**info, **{kind: [] for kind in fields}, "counts": {}}
        initial_size = len(entries)
        for rank, (kind, keys) in enumerate(fields.items(), 1):
            rows = home.get(kind, [])
            if not isinstance(rows, list):
                raise CapabilityError("backend_invalid", "home: invalid inventory list")
            group["counts"][kind] = len(rows)
            matched = 0
            for item_index, row in enumerate(rows):
                item = inventory_row(row, keys)
                if kind == "accessories" and args.get("states"):
                    item["state"] = accessory(row)["state"]
                if kind == "accessories" and not all(
                    value in (row.get(field) or "").casefold()
                    if field == "name"
                    else value == (row.get(field) or "").casefold()
                    for field, value in filters.items()
                ):
                    continue
                matched += 1
                entry_key = (
                    rank,
                    key,
                    row.get("id") or row.get("name") or "",
                    home_index,
                    item_index,
                )
                entries.append((entry_key, kind, item))
            if kind == "accessories":
                group["matched_accessories"] = matched
        if len(entries) == initial_size:
            entries.append(((0, key, "", home_index, 0), None, None))
    page = sorted((entry for entry in entries if entry[0] > cursor), key=lambda entry: entry[0])
    result = {}
    for (_, _, _, home_index, _), kind, row in page[:HOME_PAGE_SIZE]:
        group = result.setdefault(home_index, groups[home_index])
        if kind:
            group[kind].append(row)
    truncated = len(page) > HOME_PAGE_SIZE
    return {
        "status": "ok",
        "homes": list(result.values()),
        "total_homes": len(homes),
        "truncated": truncated,
        "cursor": inventory_cursor(page[HOME_PAGE_SIZE - 1][0], filter_id) if truncated else None,
    }


def register(registry):
    set_schema = obj(
        {
            "accessory_id": string(200),
            "action": {"type": "string", "enum": ["on", "off", "toggle", "set"]},
            "characteristic": string(200),
            "value": {"oneOf": [{"type": "boolean"}, {"type": "number"}, string(100)]},
        },
        ("accessory_id", "action"),
    )
    # No top-level oneOf: MCP connectors that flatten unions dropped the shared
    # accessory_id. set_accessory enforces "set needs characteristic and value".
    set_output = output(accessory_id=string(200), action=string(20), accessory=ACCESSORY)

    @registry.declare(
        "home_set",
        "Control accessory",
        "Apple Home lights and safe accessory control. Use when turning lights on or off or "
        "adjusting a safe accessory. Requires a discovered stable ID and control allowlisting. "
        "Returns HomeRelay action receipt; sensitive devices require home_set_secure.",
        set_schema,
        scope="home:control",
        tier="write",
        service="home",
        idempotent=False,
        preflight=set_preflight,
        output_schema=set_output,
        memory=MemorySubject(
            "home",
            arg_keys=("accessory_id", "name"),
            result_paths=("accessory.id", "accessory.name"),
        ),
    )
    async def set_home(core, client, args):
        return await set_accessory(core, client, args, False)

    @registry.declare(
        "home_set_secure",
        "Control sensitive accessory",
        "Apple Home sensitive accessory control with approval. Use when controlling a sensitive "
        "Home accessory. Requires secure allowlisting and exact human approval. Returns "
        "HomeRelay action receipt; first call requests an expiring grant.",
        set_schema,
        scope="home:secure",
        tier="approval",
        service="home",
        idempotent=False,
        preflight=set_preflight,
        approval_detail=accessory_approval_detail,
        output_schema=set_output,
        memory=MemorySubject(
            "home",
            arg_keys=("accessory_id", "name"),
            result_paths=("accessory.id", "accessory.name"),
        ),
    )
    async def set_secure(core, client, args):
        return await set_accessory(core, client, args, True)

    scene_schema = obj({"scene_id": string(200)}, ("scene_id",))
    scene_output = output(
        scene=SCENE,
        actions_exposed={"type": "boolean"},
        limitations={"type": "array", "items": {"type": "string"}},
    )

    @registry.declare(
        "home_run_scene",
        "Run home scene",
        "Apple Home scene control. Use when running a Home scene. Requires a discovered scene "
        "ID and scene allowlisting. Returns HomeRelay receipt; opaque scene contents require "
        "prior review.",
        scene_schema,
        scope="home:control",
        tier="write",
        service="home",
        idempotent=False,
        output_schema=scene_output,
        memory=MemorySubject(
            "home", arg_keys=("scene_id",), result_paths=("scene.id", "scene.name")
        ),
    )
    async def scene_home(core, client, args):
        return await run_scene(core, client, args, False)

    @registry.declare(
        "home_run_scene_secure",
        "Run sensitive home scene",
        "Apple Home sensitive scene control with approval. Use when running a sensitive Home "
        "scene. Requires secure scene allowlisting and exact human approval. Returns HomeRelay "
        "receipt; first call requests an expiring grant.",
        scene_schema,
        scope="home:secure",
        tier="approval",
        service="home",
        idempotent=False,
        approval_detail=scene_approval_detail,
        output_schema=scene_output,
        memory=MemorySubject(
            "home", arg_keys=("scene_id",), result_paths=("scene.id", "scene.name")
        ),
    )
    async def scene_secure(core, client, args):
        return await run_scene(core, client, args, True)

    @registry.declare(
        "home_list",
        "List home",
        "Apple Home inventory. Use when finding homes, rooms, lights, other accessories or "
        "scenes, or what is on right now. Requires Home read access. Accepts room and category "
        "filters, a name search, a cursor, and states: true for each accessory's current state "
        "in the same call. Returns compact records, stable IDs, counts and a cursor for more.",
        obj(
            {
                **{key: string(200) for key in HOME_FILTERS},
                "states": {"type": "boolean"},
                "cursor": string(800),
            }
        ),
        scope="home:read",
        service="home",
        max_result_chars=180_000,
        output_schema=output(
            homes=array(HOME),
            total_homes={"type": "integer"},
            truncated={"type": "boolean"},
            cursor={"type": ["string", "null"]},
        ),
        memory=MemorySubject(
            "home",
            result_paths=("homes[].name", "homes[].accessories[].id", "homes[].accessories[].name"),
        ),
    )
    async def list_home(core, client, args):
        homes = await core.backends.get("home", "/snapshot", params={"compact": "1"})
        return inventory_page(homes, args)

    @registry.declare(
        "home_scenes",
        "List home scenes",
        "Engine scenes and Apple Home scenes. Use when checking current variants, targets, "
        "adaptive follow, coverage or sync. Requires Home read access. Returns both inventories "
        "with detailed actions, sync error codes and flags for managed Apple Home scenes.",
        obj(),
        scope="home:read",
        service="home",
        max_result_chars=500_000,
        output_schema=output(
            scenes=array(),
            apple_scenes=array(),
            uncovered_lights=array(),
            problems=array({"type": "string"}),
        ),
        memory=MemorySubject("home", result_paths=("scenes[].scene", "apple_scenes[].name")),
    )
    async def list_scenes(core, client, args):
        eng = engine(core)
        if not eng.index_ready:
            await eng.refresh_index()
        if not eng.index_ready:
            raise CapabilityError("home_unavailable", "HomeRelay inventory is unavailable")
        eng.expire_house()
        apple = await core.backends.home_scenes()
        runtime = eng.scene_engine
        report = runtime.report(
            eng.house.model, eng.index, eng.house.values(), apple=apple, runtime=True
        )
        managed = {
            row["id"]
            for scene in report["scenes"]
            if scene["sync_to_home"]
            and not scene["sync_suspended"]
            and (row := runtime.sync_state(scene["scene"]))
            and row["label"] == scene["label"]
        }
        return {
            "status": "ok",
            **report,
            "apple_scenes": [
                {
                    **pick(row, ("id", "name", "home", "kind")),
                    "actions": row.get("actions"),
                    "engine_managed": row.get("id") in managed,
                }
                for row in apple
            ],
        }

    async def apply_engine_scene(core, client, args, *, undo=False):
        core.policy.require_scope(client, "home:control")
        eng = engine(core)
        if not eng.index_ready:
            await eng.refresh_index()
        ctx = CALL_CONTEXT.get() or Execution.new()
        run = version = None
        cause = ROUTINE_CAUSE.get()
        if cause and cause.startswith("routine:"):
            run = eng.store.run(cause.removeprefix("routine:"))
            version = eng.current_run_version(run) if run else None
            if version is None or version["author"] != client:
                raise CapabilityError("blocked", "The routine version is no longer active")
            if (fence := ROUTINE_WRITE.get()) and fence[0]["run_id"] == run["run_id"]:
                run = fence[0]
        try:
            return await eng.scene_engine.run(
                args["scene"],
                client,
                ctx,
                undo=undo,
                toggle=args.get("toggle", False),
                rooms=args.get("rooms"),
                only_on=args.get("only_on", False),
                run=run,
                version=version,
            )
        except StepFailed as exc:
            raise CapabilityError(exc.code, str(exc)) from None

    scene_result = output(
        scene=ENGINE_SCENE,
        mode={"enum": ["run", "undo", "toggle_restore"]},
        snapshot_id={"type": ["integer", "null"]},
        device_count={"type": "integer"},
        missing_characteristics=array(string()),
        applied=array(string()),
        skipped=array(string()),
        interrupted=array(string()),
    )

    @registry.declare(
        "home_scene_run",
        "Run an engine scene",
        "Engine scene with snapshot and optional toggle. Use when setting room looks or "
        "restoring the previous state. Optional rooms and only_on narrow the run. Requires "
        "routines:run, home:control and a low-risk scene. Returns the snapshot ID and applied, "
        "skipped, and interrupted devices.",
        obj(
            {
                "scene": ENGINE_SCENE,
                "toggle": {"type": "boolean"},
                "rooms": {**array(string(200)), "minItems": 1},
                "only_on": {"type": "boolean"},
            },
            ("scene",),
        ),
        scope="routines:run",
        service="home",
        tier="write",
        idempotent=False,
        timeout_s=60,
        output_schema=scene_result,
        memory=MemorySubject("home", arg_keys=("scene",)),
    )
    async def run_engine_scene(core, client, args):
        return await apply_engine_scene(core, client, args)

    @registry.declare(
        "home_scene_undo",
        "Undo an engine scene",
        "Engine scene snapshot restore. Use when undoing the last run of a scene. Requires "
        "routines:run, home:control and a low-risk snapshot from the past seven days. Returns "
        "the restored snapshot ID and applied, skipped, and interrupted devices.",
        obj({"scene": ENGINE_SCENE}, ("scene",)),
        scope="routines:run",
        service="home",
        tier="write",
        idempotent=False,
        timeout_s=60,
        output_schema=scene_result,
        memory=MemorySubject("home", arg_keys=("scene",)),
    )
    async def undo_engine_scene(core, client, args):
        return await apply_engine_scene(core, client, args, undo=True)

    @registry.declare(
        "home_scene_sync_restore",
        "Restore an Apple Home scene",
        "Apple Home scene backup restore. Use when restoring a scene overwritten by Switchboard. "
        "Requires routines:run and home:control, plus an engine scene key, Apple Home name or ID. "
        "Returns the backup ID and suspends sync until the house model changes.",
        obj({"scene": string(200)}, ("scene",)),
        scope="routines:run",
        service="home",
        tier="write",
        idempotent=True,
        timeout_s=30,
        output_schema=output(
            scene=ENGINE_SCENE,
            scene_id=string(200),
            backup_id={"type": "integer"},
            sync_suspended={"type": "boolean"},
        ),
        memory=MemorySubject("home", arg_keys=("scene",)),
    )
    async def restore_apple_scene(core, client, args):
        core.policy.require_scope(client, "home:control")
        eng = engine(core)
        if ROUTINE_CAUSE.get():
            raise CapabilityError("blocked", "Restore scene sync directly from the tool")
        if not eng.index_ready:
            await eng.refresh_index()
        return await eng.scene_engine.restore_sync(args["scene"], client)

    @registry.declare(
        "home_get",
        "Get accessory",
        "Apple Home light and accessory state. Use when checking a light or other accessory "
        "state. Requires a discovered ID or Room/Name. Returns current compact HomeRelay state.",
        obj({"accessory_id": string(200), "name": string(200)}),
        scope="home:read",
        service="home",
        output_schema=output(accessory=ACCESSORY),
        memory=MemorySubject(
            "home",
            arg_keys=("accessory_id", "name"),
            result_paths=("accessory.id", "accessory.name"),
        ),
    )
    async def get_home(core, client, args):
        require_one(args, "accessory_id", "name")
        ref = args.get("accessory_id") or args["name"]
        if ref in (".", ".."):
            raise CapabilityError("invalid_arguments", "Use an accessory ID or name")
        data = await core.backends.get(
            "home", "/accessories/" + quote(ref, safe=""), params={"compact": "1"}
        )
        return {"status": "ok", "accessory": accessory(data)}

    def state_users(core, row):
        """Enabled or proposed routines, and the house model, that name this State."""
        if core.routines is None:
            raise CapabilityError("backend_disabled", "Routines are off; can't check who uses it")
        # Any mention counts, even in a template: refusing too often is the safe mistake.
        names = "|".join(re.escape(row[key].casefold()) for key in ("id", "name"))
        named = re.compile(rf"(?<![\w-])(?:{names})(?![\w-])")

        def mentions(value):
            if isinstance(value, dict):
                return any(mentions(v) for pair in value.items() for v in pair)
            if isinstance(value, list):
                return any(map(mentions, value))
            return isinstance(value, str) and named.search(value.casefold()) is not None

        users = {
            v["routine"]
            for v in core.routines.store.versions()
            if v["status"] in ("active", "proposed", "disabled") and mentions(v["definition"])
        }
        if mentions(core.routines.house.model):
            users.add("the house model")
        return sorted(users)

    def check_pause_state(client, ref):
        """ "Routines paused" is the owner's off switch for every routine (from the
        Home app); agents and routines can't flip or recreate it."""
        key = ref.removeprefix("state:").strip().casefold().replace(" ", "-")
        if key == "routines-paused" and client != "owner":
            raise CapabilityError("owner_required", "Only the owner changes Routines paused")

    state_row = obj(
        {
            "id": string(64),
            "name": string(64),
            "kind": string(20),
            "on": {"type": "boolean"},
            "resetAfter": {"type": ["integer", "null"]},
            "updatedAt": {"type": "string"},
            "updatedBy": {"type": ["string", "null"]},
        },
        ("id", "name", "kind", "on"),
    )

    def state(row):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise CapabilityError("backend_invalid", "home: invalid State")
        return {
            "id": row["id"],
            "name": str(row.get("name", ""))[:64],
            "kind": str(row.get("kind", "switch"))[:20],
            "on": row.get("on") is True,
            "resetAfter": row.get("resetAfter") if isinstance(row.get("resetAfter"), int) else None,
            "updatedAt": str(row.get("updatedAt", "")),
            "updatedBy": row.get("updatedBy") if isinstance(row.get("updatedBy"), str) else None,
        }

    @registry.declare(
        "home_states",
        "List States",
        "Apple Home virtual switches and sensors (HomeRelay States). "
        "Use when checking HomeRelay's virtual switches and sensors (States) such as Guest "
        "mode. Requires Home read access. Returns each State's id, name, kind and value.",
        scope="home:read",
        service="home",
        output_schema=output(states=array(state_row)),
        memory=MemorySubject("home", result_paths=("states[].name", "states[].id")),
    )
    async def list_states(core, client, args):
        rows = await core.backends.get("home", "/states")
        if not isinstance(rows, list):
            raise CapabilityError("backend_invalid", "home: invalid States list")
        return {"status": "ok", "states": [state(r) for r in rows[:149]]}

    @registry.declare(
        "home_state_set",
        "Set a State",
        "Turn a HomeRelay State (virtual switch or sensor) on or off. "
        "Use when turning a virtual switch or sensor (a State such as Guest mode) on or off. "
        "Requires the State's id or name. Returns the State afterwards.",
        obj({"state": string(64), "on": {"type": "boolean"}}, ("state", "on")),
        scope="home:control",
        tier="write",
        service="home",
        output_schema=output(state=state_row),
        memory=MemorySubject(
            "home", arg_keys=("state", "name"), result_paths=("state.id", "state.name")
        ),
    )
    async def set_state(core, client, args):
        check_pause_state(client, args["state"])

        async def send():
            return await core.backends.request(
                "home",
                "/states/" + path_id(args["state"]),
                payload={"on": args["on"]},
                method="PUT",
            )

        if core.routines is None:
            data = await send()
        else:
            ref = args["state"]
            try:
                ref = state_id(core.routines.index, ref)
            except Unresolved:
                pass  # The State API can still resolve a name missing from the index.
            data = await core.routines.dispatch_home_write((f"state:{ref}",), send)
        return {"status": "ok", "state": state(data)}

    @registry.declare(
        "home_state_create",
        "Create a State",
        "Create a HomeRelay State: a virtual switch or sensor for routines. "
        "Use when the owner wants a new virtual switch or sensor for routines and the Home app. "
        "Requires a name and kind (switch, contact, motion, occupancy, leak). Returns the State.",
        obj(
            {
                "name": string(64),
                "kind": {
                    "type": "string",
                    "enum": ["switch", "contact", "motion", "occupancy", "leak"],
                },
                "reset_after_s": {"type": "integer", "minimum": 1, "maximum": 86400},
            },
            ("name", "kind"),
        ),
        scope="home:control",
        tier="write",
        service="home",
        idempotent=False,
        output_schema=output(state=state_row),
        memory=MemorySubject(
            "home", arg_keys=("state", "name"), result_paths=("state.id", "state.name")
        ),
    )
    async def create_state(core, client, args):
        check_pause_state(client, args["name"])
        payload = {"name": args["name"], "kind": args["kind"]}
        if "reset_after_s" in args:
            payload["resetAfter"] = args["reset_after_s"]
        data = await core.backends.request("home", "/states", payload=payload, method="POST")
        return {"status": "ok", "state": state(data)}

    @registry.declare(
        "home_state_delete",
        "Delete a State",
        "Delete a HomeRelay State (virtual switch or sensor). "
        "Use when a State nothing uses should leave the Home app. Requires its exact id from "
        "home_states. Refused while a routine or the house model names it. Apple Home "
        "automations can't be checked: ask the owner first. Can't be undone. "
        "Returns the deleted State.",
        obj({"state": string(64)}, ("state",)),
        scope="home:control",
        tier="write",
        service="home",
        idempotent=False,
        output_schema=output(deleted=state_row),
        memory=MemorySubject("home", arg_keys=("state",), result_paths=("deleted.id",)),
    )
    async def delete_state(core, client, args):
        check_pause_state(client, args["state"])
        rows = await core.backends.get("home", "/states")
        row = next((r for r in map(state, rows) if r["id"] == args["state"]), None)
        if row is None:
            raise CapabilityError("not_found", "No State with that id; see home_states")
        check_pause_state(client, row["name"])
        users = state_users(core, row)
        if users:
            raise CapabilityError("blocked", f"State still used by {', '.join(users[:5])}")
        await core.backends.request("home", "/states/" + path_id(row["id"]), method="DELETE")
        return {"status": "ok", "deleted": row}
