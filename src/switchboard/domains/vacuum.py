"""Robot vacuum reads and commands through the loopback Roborock bridge."""

import asyncio
from datetime import UTC, datetime

from ..errors import CapabilityError
from ..memory_subjects import MemorySubject
from ..remote import project
from ..schema import obj, string
from .common import array, sanitize_text

BACKEND = "roborock"
MAX_ROOMS = 64
HISTORY_LIMIT = {"type": "integer", "minimum": 1, "maximum": 30}
REPEAT = {"type": "integer", "minimum": 1, "maximum": 3}
ACTIONS = ["start", "resume", "pause", "stop", "dock", "locate"]
BOOL = {"type": "boolean"}
INT = {"type": "integer", "minimum": -(2**53 - 1), "maximum": 2**53 - 1}
NUM = {**INT, "type": "number"}
PERCENT = {"type": "integer", "minimum": 0, "maximum": 100}


def nullable(schema):
    return {**schema, "type": [schema["type"], "null"]}


def record(**properties):
    return obj(properties, properties)


def rows(item, maximum):
    return {**array(item), "maxItems": maximum}


FAULTS = record(
    error=nullable({"type": "string", "maxLength": 240}),
    dock_error=nullable({"type": "string", "maxLength": 240}),
    water_shortage=nullable(BOOL),
)
STATUS = record(
    name=string(120),
    model=string(80),
    connection=string(32),
    state=string(64),
    active=BOOL,
    docked=BOOL,
    battery=PERCENT,
    fan_speed=nullable(string(64)),
    mop_route=nullable(string(64)),
    water_mode=nullable(string(64)),
    mop_attached=nullable(BOOL),
    run_area_m2=nullable(NUM),
    run_minutes=nullable(INT),
    clean_percent=nullable(INT),
    dnd=nullable(BOOL),
    updated_at={**INT, "minimum": 0},
    **FAULTS["properties"],
)
ROOM = {
    "segment_id": INT,
    "name": nullable({"type": "string", "maxLength": 120}),
}
ROOMS = record(rooms=rows(record(**ROOM), MAX_ROOMS))
CLEAN = obj(
    {
        "action": {"type": "string", "enum": [*ACTIONS, "clean_rooms"]},
        "rooms": rows(string(120), 12),
        "vacuum": STATUS,
        "status_unavailable": {"type": "boolean", "enum": [True]},
    },
    ("action", "rooms"),
)
CONSUMABLE = record(
    name={"type": "string", "enum": ["main_brush", "side_brush", "filter", "sensors"]},
    used_hours=NUM,
    life_hours=INT,
    left_percent=INT,
)
CONSUMABLES = record(consumables=rows(CONSUMABLE, 4))
MAINTENANCE = record(
    **CONSUMABLES["properties"],
    faults=FAULTS,
    needs_attention=rows(string(260), 7),
)

RUN_FIELDS = {
    "minutes": NUM,
    "area_m2": NUM,
    "complete": nullable(BOOL),
    "start_type": nullable(string(64)),
    "clean_type": nullable(string(64)),
}
TOTALS = {"total_hours": NUM, "total_area_m2": NUM, "total_runs": INT}
BRIDGE_HISTORY = record(
    **TOTALS,
    records=rows(record(begin=NUM, end=NUM, **RUN_FIELDS), 60),
)
HISTORY = record(
    **TOTALS,
    records=rows(record(begin=string(40), end=string(40), **RUN_FIELDS), 30),
    limit=HISTORY_LIMIT,
)

POINT = nullable(record(x=NUM, y=NUM))
BOX = {**rows(NUM, 4), "minItems": 4}
MAP_FIELDS = {
    "map_name": nullable(string(120)),
    "vacuum": POINT,
    "vacuum_room": nullable(INT),
    "charger": POINT,
    "cleaned_rooms": rows(INT, MAX_ROOMS),
}
FLOOR = nullable({"type": "number", "minimum": 0})
BRIDGE_MAP = record(**MAP_FIELDS, rooms=rows(record(**ROOM, floor_m2=FLOOR, box_mm=BOX), MAX_ROOMS))
MAP = record(
    **MAP_FIELDS,
    vacuum_room_name=ROOM["name"],
    rooms=rows(record(**ROOM, floor_m2=FLOOR, box_m=BOX), MAX_ROOMS),
)


async def read(core, path, schema, **kwargs):
    data = await core.backends.get(BACKEND, path, **kwargs)
    if not isinstance(data, dict):
        raise CapabilityError("backend_invalid", "Invalid Roborock bridge response")
    # Reject an overfull collection rather than resolve an action against an incomplete map.
    for key, spec in schema["properties"].items():
        if spec["type"] == "array" and isinstance(items := data.get(key), list):
            if len(items) > spec["maxItems"]:
                raise CapabilityError("backend_invalid", "Roborock bridge returned too many items")
    try:
        return project(data, schema)
    except CapabilityError:
        raise CapabilityError("backend_invalid", "Invalid Roborock bridge response") from None


async def read_status(core):
    status = await read(core, "/status", STATUS)
    for field in ("error", "dock_error"):
        if status[field] is not None:
            status[field] = sanitize_text(status[field], 240)
    return status


def resolve_rooms(requested, rooms):
    by_name = {}
    for room in rooms:
        if name := (room["name"] or "").strip():
            by_name.setdefault(name.casefold(), {})[room["segment_id"]] = name

    selected = {}
    for name in requested:
        matches = by_name.get(name.strip().casefold(), {})
        if not matches:
            known = ", ".join(
                sanitize_text(next(iter(segments.values())), 60)
                for segments in list(by_name.values())[:12]
            )
            if len(by_name) > 12:
                known += ", …"
            raise CapabilityError(
                "not_found", f"Unknown vacuum room. Known rooms: {known or 'none'}"
            )
        if len(matches) > 1:
            raise CapabilityError("ambiguous", "More than one vacuum room has that name")
        selected.update(matches)
    return selected


def local_time(seconds):
    try:
        return datetime.fromtimestamp(seconds, UTC).astimezone().isoformat()
    except (ValueError, OverflowError, OSError):
        raise CapabilityError("backend_invalid", "Invalid Roborock history timestamp") from None


def metres(point):
    return {axis: value / 1000 for axis, value in point.items()} if point is not None else None


def register(registry):
    @registry.declare(
        "vacuum_status",
        "Robot vacuum status",
        "Roborock vacuum status and battery. Use when checking whether the robot is cleaning, "
        "paused, charging, or reporting a fault. Requires home:read and the Roborock bridge. "
        "Returns the current state, run progress, settings, and fault indicators.",
        scope="home:read",
        service="vacuum",
        output_schema=record(vacuum=STATUS),
        max_result_chars=32_000,
        memory=MemorySubject("home", result_paths=("vacuum.name",), subjects=("vacuum",)),
    )
    async def status(core, client, args):
        return {"status": "ok", "vacuum": await read_status(core)}

    @registry.declare(
        "vacuum_rooms",
        "Robot vacuum rooms",
        "Roborock vacuum room names and segment IDs. Use when finding room names for a cleaning "
        "command. Requires home:read and the Roborock bridge. Returns up to 64 rooms, including "
        "unnamed segments.",
        scope="home:read",
        service="vacuum",
        output_schema=ROOMS,
        max_result_chars=115_000,
        memory=MemorySubject("home", result_paths=("rooms[].name",), subjects=("vacuum",)),
        result_verbatim_fields=frozenset({"name"}),
    )
    async def rooms(core, client, args):
        return {"status": "ok", **await read(core, "/rooms", ROOMS)}

    @registry.declare(
        "vacuum_clean",
        "Control robot vacuum",
        "Roborock vacuum control. Use when starting, resuming, pausing, stopping, docking or "
        "locating the vacuum. Moves a physical robot; dock sends it home. Requires home:control "
        "and the Roborock bridge. Start alone cleans the whole home; resume only carries on a "
        "paused run. Only start accepts rooms (1–12 names), and repeat (1–3) requires rooms. "
        "Returns the action, rooms and fresh status when available.",
        obj(
            {
                "action": {"type": "string", "enum": ACTIONS},
                "rooms": {**rows(string(60), 12), "minItems": 1},
                "repeat": REPEAT,
            },
            ("action",),
        ),
        scope="home:control",
        tier="write",
        service="vacuum",
        idempotent=False,
        timeout_s=35,
        output_schema=CLEAN,
        max_result_chars=50_000,
        audit_hash_fields=frozenset({"rooms"}),
        memory=MemorySubject(
            "home", arg_keys=("rooms[]",), result_paths=("rooms[]",), subjects=("vacuum",)
        ),
    )
    async def clean(core, client, args):
        action = args["action"]
        if "rooms" in args and action != "start":
            raise CapabilityError("invalid_arguments", "Only start accepts rooms")
        if "repeat" in args and "rooms" not in args:
            raise CapabilityError("invalid_arguments", "Repeat requires named rooms")

        selected = {}
        payload = {"action": action}
        if "rooms" in args:
            rooms = await read(core, "/rooms", ROOMS)
            selected = resolve_rooms(args["rooms"], rooms["rooms"])
            payload = {
                "action": "clean_rooms",
                "segments": list(selected),
                "repeat": args.get("repeat", 1),
            }
        receipt = await core.backends.request(BACKEND, "/command", payload=payload)
        if (
            not isinstance(receipt, dict)
            or receipt.get("ok") is not True
            or receipt.get("action") != payload["action"]
        ):
            raise CapabilityError(
                "backend_error", "Roborock bridge did not acknowledge the command"
            )
        result = {"status": "ok", "action": payload["action"], "rooms": list(selected.values())}
        try:
            result["vacuum"] = await read_status(core)
        except CapabilityError:
            result["status_unavailable"] = True
        return result

    @registry.declare(
        "vacuum_maintenance",
        "Robot vacuum maintenance",
        "Roborock vacuum supplies and faults. Use when checking whether the robot or dock needs "
        "attention. Requires home:read and the Roborock bridge. Returns consumable life, robot "
        "and dock errors, water shortage, and a checklist including supplies at 10% or less.",
        scope="home:read",
        service="vacuum",
        output_schema=MAINTENANCE,
        max_result_chars=32_000,
        memory=MemorySubject("home", subjects=("vacuum",)),
    )
    async def maintenance(core, client, args):
        supplies, status = await asyncio.gather(
            read(core, "/consumables", CONSUMABLES), read_status(core)
        )
        attention = [
            f"{part['name'].replace('_', ' ').capitalize()} at {part['left_percent']}%"
            for part in supplies["consumables"]
            if part["left_percent"] <= 10
        ]
        if status["error"]:
            attention.append(f"Robot error: {status['error']}")
        if status["dock_error"]:
            attention.append(f"Dock error: {status['dock_error']}")
        if status["water_shortage"]:
            attention.append("Water shortage")
        return {
            "status": "ok",
            **supplies,
            "faults": {key: status[key] for key in FAULTS["properties"]},
            "needs_attention": attention,
        }

    @registry.declare(
        "vacuum_history",
        "Robot vacuum cleaning history",
        "Roborock vacuum cleaning history and lifetime totals. Use when checking when the "
        "vacuum last ran or how much it cleaned. Requires home:read and the Roborock bridge. "
        "Returns 1–30 recent runs (default 10, when available) with local ISO 8601 timestamps "
        "and lifetime time, area, and run counts.",
        obj({"limit": HISTORY_LIMIT}),
        scope="home:read",
        service="vacuum",
        output_schema=HISTORY,
        max_result_chars=75_000,
        memory=MemorySubject("home", subjects=("vacuum",)),
    )
    async def history(core, client, args):
        limit = args.get("limit", 10)
        data = await read(core, "/history", BRIDGE_HISTORY, params={"limit": limit})
        records = data["records"][:limit]
        for row in records:
            row["begin"], row["end"] = local_time(row["begin"]), local_time(row["end"])
        return {
            "status": "ok",
            **data,
            "records": records,
            "limit": limit,
            "truncated": len(data["records"]) > limit,
        }

    @registry.declare(
        "vacuum_map",
        "Robot vacuum room map",
        "Roborock vacuum room map and positions. Use when locating the robot or dock or checking "
        "room sizes. Requires home:read and the Roborock bridge. Returns positions and room "
        "bounding boxes in metres, the current room name, and floor_m2: the open floor the robot "
        "can reach (under furniture is not counted).",
        scope="home:read",
        service="vacuum",
        output_schema=MAP,
        max_result_chars=135_000,
        memory=MemorySubject(
            "home", result_paths=("vacuum_room_name", "rooms[].name"), subjects=("vacuum",)
        ),
    )
    async def room_map(core, client, args):
        data = await read(core, "/map", BRIDGE_MAP)
        current_room = None
        for room in data["rooms"]:
            x0, y0, x1, y1 = room.pop("box_mm")
            if x1 < x0 or y1 < y0:
                raise CapabilityError("backend_invalid", "Invalid Roborock room bounding box")
            room["box_m"] = [value / 1000 for value in (x0, y0, x1, y1)]
            if room["segment_id"] == data["vacuum_room"]:
                current_room = room["name"]
        return {
            "status": "ok",
            **data,
            "vacuum": metres(data["vacuum"]),
            "charger": metres(data["charger"]),
            "vacuum_room_name": current_room,
        }
