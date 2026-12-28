"""Duet's private phone mirror and agent queues."""

import asyncio
import json
import os
import tempfile
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import duet_apps
from ..auth import private_dir
from ..errors import CapabilityError
from ..registry import Capability
from ..schema import obj, string

MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_PENDING = 200
MAX_PROJECTS = 500
MAX_TODOS = 3000
MAX_LINES = 500
MAX_LINE_EDITS = 100
SYNC_SCOPE = "duet:sync"
DELIVERY = "within seconds by Duet on the owner's Mac, or when Duet next opens on the phone"
LINES_DELIVERY = "within seconds by Duet on the owner's Mac"
PRIVATE_TODO_FIELDS = frozenset({"title", "note", "project", "new_project"})

BOOL = {"type": "boolean"}
COUNT = {"type": "integer", "minimum": 0}
UUID = {
    "type": "string",
    "pattern": r"^[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}(?![\s\S])",
}
DAY = {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?![\s\S])"}
TIME = {"type": "string", "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9](?![\s\S])"}
STAMP = {
    "type": "string",
    "maxLength": 64,
    "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])(?![\s\S])",
}
QUEUE_ID = {
    "type": "string",
    "pattern": r"^dq_(?:[0-9a-f]{32}|[0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{26})(?![\s\S])",
}
DONE_ID = {
    "type": "string",
    "pattern": r"^dd_(?:[0-9a-f]{32}|[0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{26})(?![\s\S])",
}
MOVE_ID = {"type": "string", "pattern": r"^dm_[0-9a-f]{32}(?![\s\S])"}
LINES_ID = {"type": "string", "pattern": r"^dl_[0-9a-f]{32}(?![\s\S])"}
NAME = {"type": "string", "maxLength": 200}
REFERENCE = string(200)


def nullable(schema):
    return {**schema, "type": [schema["type"], "null"]}


def choices(*values):
    return {"type": "string", "enum": list(values)}


def rows(item, maximum):
    return {"type": "array", "items": item, "maxItems": maximum}


def record(**properties):
    return obj(properties, properties)


PROJECT = record(
    id=UUID,
    name=NAME,
    kind=choices("building", "life"),
    repo=nullable({"type": "string"}),
    color={"type": "string"},
    archived=BOOL,
)
LINE = record(id=UUID, title=NAME, quantity=NAME, done=BOOL)
TODO = record(
    id=UUID,
    title=NAME,
    note={"type": "string", "maxLength": 2000},
    project=nullable(UUID),
    list=BOOL,
    when=choices("inbox", "today", "day", "later", "waiting"),
    day=nullable(DAY),
    time=nullable(TIME),
    deadline=nullable(DAY),
    deadlineTime=nullable(TIME),
    repeat=choices("none", "daily", "weekdays", "weekly", "monthly", "yearly"),
    habit=BOOL,
    streak=COUNT,
    handoff=nullable({"type": "string"}),
    openLines=nullable(COUNT),
    created=STAMP,
    updated=STAMP,
)
LINES = nullable(rows(LINE, MAX_LINES))
TODO_RESULT = record(
    **dict(TODO["properties"], when=choices(*TODO["properties"]["when"]["enum"], "upcoming")),
    lines=LINES,
    project_name=nullable(NAME),
)
# Duet builds before list lines leave the key out.
MIRRORED_TODO = obj({**TODO["properties"], "lines": LINES}, TODO["required"])
SNAPSHOT = obj(
    {
        "generatedAt": STAMP,
        "projects": rows(PROJECT, MAX_PROJECTS),
        "todos": rows(MIRRORED_TODO, MAX_TODOS),
        "timeZone": string(255),
    },
    ("generatedAt", "projects", "todos"),
)
ADD_WHEN = {"type": "string", "oneOf": [choices("inbox", "today", "later"), DAY]}
NOTE = {"type": "string", "maxLength": 6000}
QUEUE_PROPERTIES = {
    "id": QUEUE_ID,
    "title": REFERENCE,
    "note": NOTE,
    "project": nullable(UUID),
    "projectName": nullable(NAME),
    "when": ADD_WHEN,
    "from": string(64),
    "created": STAMP,
}
PENDING = rows(record(**QUEUE_PROPERTIES), MAX_PENDING)
DONE_PROPERTIES = {
    "id": DONE_ID,
    "todo": UUID,
    "title": NAME,
    "from": string(64),
    "created": STAMP,
}
DONE = rows(record(**DONE_PROPERTIES), MAX_PENDING)
MOVE_PROPERTIES = {**DONE_PROPERTIES, "id": MOVE_ID, "day": DAY}
MOVES = rows(record(**MOVE_PROPERTIES), MAX_PENDING)
LINE_TEXTS = rows(REFERENCE, MAX_LINE_EDITS)
LINE_IDS = rows(UUID, MAX_LINE_EDITS)
LINES_PROPERTIES = {
    **DONE_PROPERTIES,
    "id": LINES_ID,
    "add": LINE_TEXTS,
    "check": LINE_IDS,
    "uncheck": LINE_IDS,
}
LINE_EDITS = rows(record(**LINES_PROPERTIES), MAX_PENDING)
ACCENT = {"type": "string", "pattern": r"^#[0-9A-F]{6}$"}
APP = obj(
    {
        "repo": {"type": "string"},
        "name": {"type": "string"},
        "accent": {**record(light=ACCENT, dark=ACCENT), "type": ["object", "null"]},
        "icon_sha": nullable({"type": "string", "pattern": r"^[0-9a-f]{16}$"}),
        "icon_png_b64": {"type": "string"},
    },
    ("repo", "name", "accent", "icon_sha"),
)


def now():
    return datetime.now(UTC)


def today(snapshot):
    return now().astimezone(ZoneInfo(snapshot.get("timeZone", "UTC"))).date()


def validate_scheduled_day(value, snapshot):
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise CapabilityError("invalid_arguments", "Invalid Duet calendar date") from None
    if day < today(snapshot):
        raise CapabilityError("invalid_arguments", "Duet dates cannot be in the past")


def encode(value):
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    except UnicodeError:
        raise CapabilityError("invalid_arguments", "Duet requires valid UTF-8 text") from None


def validate_snapshot(snapshot):
    if len(encode(snapshot)) > MAX_SNAPSHOT_BYTES:
        raise CapabilityError("invalid_arguments", "Duet snapshots are limited to 2 MiB")
    try:
        ZoneInfo(snapshot.get("timeZone", "UTC"))
        datetime.fromisoformat(snapshot["generatedAt"])
        for todo in snapshot["todos"]:
            datetime.fromisoformat(todo["created"])
            datetime.fromisoformat(todo["updated"])
            for key in ("day", "deadline"):
                if todo[key] is not None:
                    date.fromisoformat(todo[key])
            if todo["list"] != (todo["openLines"] is not None):
                raise ValueError
            if todo.get("lines") is not None and not todo["list"]:
                raise ValueError
    except (ValueError, ZoneInfoNotFoundError):
        raise CapabilityError(
            "invalid_arguments", "Invalid Duet date, time zone, or open list line count"
        ) from None


def read(core, filename, default):
    path = core.config.state_dir / "duet" / filename
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def write(core, filename, value):
    data = encode(value)
    directory = core.config.state_dir / "duet"
    private_dir(directory)
    fd, temp = tempfile.mkstemp(prefix=".duet-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, directory / filename)
    finally:
        Path(temp).unlink(missing_ok=True)


def mirror(core):
    return read(core, "mirror.json", {}).get(
        "snapshot", {"generatedAt": None, "projects": [], "todos": []}
    )


def metadata(snapshot):
    generated_at = snapshot["generatedAt"]
    return {
        "status": "ok",
        "as_of": generated_at,
        "stale": generated_at is None
        or now() - datetime.fromisoformat(generated_at) > timedelta(hours=24),
    }


def pending(core):
    return read(core, "inbox.json", [])


def pending_completions(core):
    return read(core, "done.json", [])


def pending_moves(core):
    return read(core, "moves.json", [])


def pending_lines(core):
    return read(core, "lines.json", [])


def match_project_name(projects, name):
    key = name.casefold()
    matches = [project for project in projects if project["name"].casefold() == key]
    if len(matches) > 1:
        raise CapabilityError(
            "invalid_arguments", "Multiple Duet projects match. Use a project ID."
        )
    return matches[0] if matches else None


def resolve_project(projects, reference, *, allow_new=False):
    key = reference.casefold()
    for project in projects:
        if project["id"].casefold() == key:
            return project
    if (match := match_project_name(projects, reference)) is not None:
        return match
    names = ", ".join(project["name"] for project in projects) or "none"
    hint = ". Use new_project to create one." if allow_new else ""
    raise CapabilityError("not_found", f"Duet project not found. Valid projects: {names}{hint}")


def keep_lines(snapshot, previous):
    """Carry over lines an older Duet left out, while the list still has as many open."""
    known = {todo["id"].lower(): todo.get("lines") for todo in previous["todos"]}

    def kept(todo):
        lines = known.get(todo["id"].lower())
        if "lines" in todo or not todo["list"] or lines is None:
            return todo
        same = todo["openLines"] == sum(not line["done"] for line in lines)
        return {**todo, "lines": lines} if same else todo

    return {**snapshot, "todos": [kept(todo) for todo in snapshot["todos"]]}


async def mirror_put(core, _client, args):
    snapshot = args["snapshot"]
    validate_snapshot(snapshot)
    snapshot = keep_lines(snapshot, mirror(core))
    received_at = now().isoformat()
    write(core, "mirror.json", {"snapshot": snapshot, "received_at": received_at})
    return {
        "status": "ok",
        "stored": True,
        "receivedAt": received_at,
        "todos": len(snapshot["todos"]),
        "projects": len(snapshot["projects"]),
    }


async def inbox_pending(core, _client, _args):
    return {"status": "ok", "todos": pending(core)}


def acknowledge(core, filename, ids):
    # Queue mutations have no awaits between reading and committing in the loopback service.
    queue = read(core, filename, [])
    ids = set(ids)
    remaining = [item for item in queue if item["id"] not in ids]
    acked = len(queue) - len(remaining)
    if acked:
        write(core, filename, remaining)
    return {"status": "ok", "acked": acked}


async def inbox_ack(core, _client, args):
    return acknowledge(core, "inbox.json", args["ids"])


async def done_pending(core, _client, _args):
    return {"status": "ok", "done": pending_completions(core)}


async def done_ack(core, _client, args):
    return acknowledge(core, "done.json", args["ids"])


async def moves_pending(core, _client, _args):
    return {"status": "ok", "moves": pending_moves(core)}


async def moves_ack(core, _client, args):
    return acknowledge(core, "moves.json", args["ids"])


async def lines_pending(core, _client, _args):
    return {"status": "ok", "lines": pending_lines(core)}


async def lines_ack(core, _client, args):
    return acknowledge(core, "lines.json", args["ids"])


async def projects(core, _client, _args):
    snapshot = mirror(core)
    counts = Counter(todo["project"].lower() for todo in snapshot["todos"] if todo["project"])
    return {
        **metadata(snapshot),
        "projects": [
            {**project, "open_todos": counts[project["id"].lower()]}
            for project in snapshot["projects"]
        ],
    }


def matches_when(todo, when, local_day):
    if when == "all":
        return True
    if when == "lists":
        return todo["list"]
    dates = [value for value in (todo["day"], todo["deadline"]) if value is not None]
    if when == "today":
        return todo["when"] == "today" or any(value <= local_day for value in dates)
    if when == "upcoming":
        return any(value > local_day for value in dates)
    return todo["when"] == when


async def todos(core, _client, args):
    snapshot = mirror(core)
    project_names = {project["id"].lower(): project["name"] for project in snapshot["projects"]}
    selected = None
    if "project" in args:
        selected = resolve_project(snapshot["projects"], args["project"])["id"].lower()
    local_day = today(snapshot).isoformat()
    query = args.get("query", "").casefold()
    when = args.get("when", "all")
    limit = args.get("limit", 50)
    completing = [item["todo"] for item in pending_completions(core)]
    # A to-do ticked off elsewhere is done for every reader, even before the phone applies it.
    done = {todo_id.lower() for todo_id in completing}
    moves = pending_moves(core)
    move_days = {item["todo"].lower(): item["day"] for item in moves}
    matches = []
    for todo in snapshot["todos"]:
        todo_id = todo["id"].lower()
        if todo_id in done:
            continue
        project = (todo["project"] or "").lower()
        if selected is not None and project != selected:
            continue
        if todo_id in move_days:
            day = move_days[todo_id]
            todo = {**todo, "day": day}
            if todo["deadline"] is not None and todo["deadline"] < day:
                todo["deadline"] = day
            if todo["when"] == "today" and day > local_day:
                todo["when"] = "upcoming"
        if not matches_when(todo, when, local_day):
            continue
        lines = todo.get("lines")
        texts = [todo["title"], todo["note"], *(line["title"] for line in lines or [])]
        if any(query in text.casefold() for text in texts):
            matches.append({**todo, "lines": lines, "project_name": project_names.get(project)})
    return {
        **metadata(snapshot),
        "todos": matches[:limit],
        "total": len(matches),
        "limit": limit,
        "truncated": len(matches) > limit,
        "pending": pending(core),
        "completing": completing,
        "moving": [item["todo"] for item in moves],
        "pending_lines": pending_lines(core),
    }


def same_queued_project(item, project_id, project_name):
    item_project = (item.get("project") or "").lower()
    if project_id is not None:
        return item_project == project_id.lower()
    return (
        not item_project
        and (item.get("projectName") or "").casefold() == (project_name or "").casefold()
    )


async def add(core, client, args):
    if "project" in args and "new_project" in args:
        raise CapabilityError("invalid_arguments", "Duet accepts project or new_project, not both")
    title = args["title"]
    if not title.strip():
        raise CapabilityError("invalid_arguments", "Duet needs a nonblank title")
    new_project = None
    if "new_project" in args:
        new_project = args["new_project"].strip()
        if not new_project:
            raise CapabilityError("invalid_arguments", "Duet needs a nonblank project name")
    when = args.get("when", "inbox")
    snapshot = mirror(core)
    if when not in {"inbox", "today", "later"}:
        validate_scheduled_day(when, snapshot)
    active_projects = [project for project in snapshot["projects"] if not project["archived"]]
    project_id = project_name = None
    if "project" in args:
        project = resolve_project(active_projects, args["project"], allow_new=True)
        project_id, project_name = project["id"], project["name"]
    elif new_project is not None:
        if (match := match_project_name(active_projects, new_project)) is not None:
            project_id, project_name = match["id"], match["name"]
        else:
            project_name = new_project
    queue = pending(core)
    for item in queue:
        if item["title"] == title and same_queued_project(item, project_id, project_name):
            return {"status": "queued", **item, "duplicate": True, "delivered": DELIVERY}
    if len(queue) >= MAX_PENDING:
        raise CapabilityError("duet_inbox_full", "Duet already has 200 pending to-dos")
    item = {
        "id": f"dq_{uuid4().hex}",
        "title": title,
        "note": args.get("note", ""),
        "project": project_id,
        "projectName": project_name,
        "when": when,
        "from": client,
        "created": now().isoformat(),
    }
    write(core, "inbox.json", [*queue, item])
    return {"status": "queued", **item, "duplicate": False, "delivered": DELIVERY}


async def complete(core, client, args):
    todo_id = args["id"].lower()
    todo = next((todo for todo in mirror(core)["todos"] if todo["id"].lower() == todo_id), None)
    if todo is None:
        raise CapabilityError("not_found", "Duet to-do not found in the current snapshot")
    queue = pending_completions(core)
    for item in queue:
        if item["todo"].lower() == todo_id:
            return {"status": "queued", **item, "duplicate": True, "delivered": DELIVERY}
    if len(queue) >= MAX_PENDING:
        raise CapabilityError("duet_done_full", "Duet already has 200 pending completions")
    item = {
        "id": f"dd_{uuid4().hex}",
        "todo": todo["id"],
        "title": todo["title"],
        "from": client,
        "created": now().isoformat(),
    }
    write(core, "done.json", [*queue, item])
    return {"status": "queued", **item, "duplicate": False, "delivered": DELIVERY}


async def move(core, client, args):
    todo_id = args["id"].lower()
    snapshot = mirror(core)
    todo = next((todo for todo in snapshot["todos"] if todo["id"].lower() == todo_id), None)
    if todo is None:
        raise CapabilityError("not_found", "Duet to-do not found in the current snapshot")
    day = args["day"]
    validate_scheduled_day(day, snapshot)
    queue = pending_moves(core)
    for index, item in enumerate(queue):
        if item["todo"].lower() == todo_id:
            # A new id, so an acknowledgement for the earlier fetch can't clear the new day.
            item = {**item, "id": f"dm_{uuid4().hex}", "day": day, "created": now().isoformat()}
            queue[index] = item
            write(core, "moves.json", queue)
            return {"status": "queued", **item, "duplicate": True, "delivered": DELIVERY}
    if len(queue) >= MAX_PENDING:
        raise CapabilityError("duet_moves_full", "Duet already has 200 pending moves")
    item = {
        "id": f"dm_{uuid4().hex}",
        "todo": todo["id"],
        "title": todo["title"],
        "day": day,
        "from": client,
        "created": now().isoformat(),
    }
    write(core, "moves.json", [*queue, item])
    return {"status": "queued", **item, "duplicate": False, "delivered": DELIVERY}


def find_list(snapshot, reference):
    key = reference.strip().casefold()
    lists = [todo for todo in snapshot["todos"] if todo["list"]]
    matches = [todo for todo in lists if todo["id"].casefold() == key] or [
        todo for todo in lists if todo["title"].strip().casefold() == key
    ]
    if len(matches) > 1:
        raise CapabilityError("invalid_arguments", "Multiple Duet lists match. Use a list ID.")
    if not matches:
        names = ", ".join(todo["title"] for todo in lists) or "none"
        raise CapabilityError("not_found", f"Duet list not found. Open lists: {names}")
    return matches[0]


def find_line(lines, reference):
    key = reference.strip().casefold()
    matches = [line for line in lines if line["id"].casefold() == key] or [
        line for line in lines if line["title"].strip().casefold() == key
    ]
    if len(matches) > 1:
        raise CapabilityError("invalid_arguments", "Multiple list items match. Use an item ID.")
    if not matches:
        raise CapabilityError(
            "not_found", "List item not found. Nothing was changed. Read the list with duet_todos."
        )
    return matches[0]["id"]


async def list_edit(core, client, args):
    todo = find_list(mirror(core), args["list"])
    add = [text.strip() for text in args.get("add", [])]
    if not all(add):
        raise CapabilityError("invalid_arguments", "Duet needs nonblank list items")
    lines = todo.get("lines")
    if lines is None and (args.get("check") or args.get("uncheck")):
        raise CapabilityError("unavailable", "Duet has not shared this list's items yet")
    check, uncheck = (
        list(dict.fromkeys(find_line(lines, reference) for reference in args.get(key, [])))
        for key in ("check", "uncheck")
    )
    if not (add or check or uncheck):
        raise CapabilityError("invalid_arguments", "Give items to add, check or uncheck")
    if set(check) & set(uncheck):
        raise CapabilityError("invalid_arguments", "An item cannot be both checked and unchecked")
    queue = pending_lines(core)
    if len(queue) >= MAX_PENDING:
        raise CapabilityError("duet_lines_full", "Duet already has 200 pending list edits")
    item = {
        "id": f"dl_{uuid4().hex}",
        "todo": todo["id"],
        "title": todo["title"],
        "add": add,
        "check": check,
        "uncheck": uncheck,
        "from": client,
        "created": now().isoformat(),
    }
    write(core, "lines.json", [*queue, item])
    return {"status": "queued", **item, "delivered": LINES_DELIVERY}


async def apps(core, _client, args):
    workspace = Path.home() / "workspace" / "projects"
    assets = await asyncio.to_thread(
        duet_apps.list_assets, workspace, core.config.state_dir, args.get("repo")
    )
    return {"status": "ok", "apps": assets}


def register(registry):
    registry.add(
        Capability(
            "duet_mirror_put",
            "Replace the Duet mirror",
            "Duet mirror: replace the phone snapshot. Use when Cortex syncs open to-dos "
            "and projects. "
            "Requires the Cortex client and duet:sync, with a snapshot up to 2 MiB. "
            "Returns receipt time and record counts.",
            obj({"snapshot": SNAPSHOT}, ("snapshot",)),
            SYNC_SCOPE,
            mirror_put,
            output_schema=record(stored=BOOL, receivedAt=STAMP, todos=COUNT, projects=COUNT),
            tier="write",
            idempotent=False,
            memory=None,
            audit_hash_fields=frozenset({"snapshot"}),
        )
    )
    registry.add(
        Capability(
            "duet_inbox_pending",
            "Read the Duet delivery inbox",
            "Duet inbox: pending agent to-dos. Use when Cortex delivers to-dos to the phone. "
            "Requires the Cortex client and duet:sync. Returns the full queue, oldest first.",
            obj(),
            SYNC_SCOPE,
            inbox_pending,
            output_schema=record(todos=PENDING),
            result_verbatim_fields=frozenset({"title"}),
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_inbox_ack",
            "Acknowledge Duet inbox deliveries",
            "Duet inbox: acknowledge delivered to-dos. Use when the phone has saved them. "
            "Requires the Cortex client and duet:sync, with at most 200 queue IDs. "
            "Returns the number removed.",
            obj({"ids": rows(QUEUE_ID, MAX_PENDING)}, ("ids",)),
            SYNC_SCOPE,
            inbox_ack,
            output_schema=record(acked=COUNT),
            tier="write",
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_done_pending",
            "Read pending Duet completions",
            "Duet completions: pending requests to mark to-dos done. Use when Cortex delivers "
            "completions to the phone. Requires the Cortex client and duet:sync. Returns the "
            "full completion queue, oldest first.",
            obj(),
            SYNC_SCOPE,
            done_pending,
            output_schema=record(done=DONE),
            result_verbatim_fields=frozenset({"title"}),
            max_result_chars=500_000,  # 200 titles of up to 200 characters, with JSON escaping.
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_done_ack",
            "Acknowledge delivered Duet completions",
            "Duet completions: acknowledge delivered completion requests. Use when the phone has "
            "applied them. Requires the Cortex client and duet:sync, with at most 200 completion "
            "queue IDs. Returns the number removed.",
            obj({"ids": rows(DONE_ID, MAX_PENDING)}, ("ids",)),
            SYNC_SCOPE,
            done_ack,
            output_schema=record(acked=COUNT),
            tier="write",
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_moves_pending",
            "Read pending Duet moves",
            "Duet moves: pending requests to reschedule to-dos. Use when Cortex delivers moves "
            "to Duet. Requires the Cortex client and duet:sync. Returns the full move queue.",
            obj(),
            SYNC_SCOPE,
            moves_pending,
            output_schema=record(moves=MOVES),
            result_verbatim_fields=frozenset({"title"}),
            max_result_chars=500_000,  # 200 titles of up to 200 characters, with JSON escaping.
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_moves_ack",
            "Acknowledge delivered Duet moves",
            "Duet moves: acknowledge delivered rescheduling requests. Use when Duet has applied "
            "them. Requires the Cortex client and duet:sync, with at most 200 move queue IDs. "
            "Returns the number removed.",
            obj({"ids": rows(MOVE_ID, MAX_PENDING)}, ("ids",)),
            SYNC_SCOPE,
            moves_ack,
            output_schema=record(acked=COUNT),
            tier="write",
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_lines_pending",
            "Read pending Duet list edits",
            "Duet list items: pending additions and ticks. Use when Cortex delivers list edits to "
            "Duet. Requires the Cortex client and duet:sync. Returns the full queue, oldest first.",
            obj(),
            SYNC_SCOPE,
            lines_pending,
            output_schema=record(lines=LINE_EDITS),
            result_verbatim_fields=frozenset({"title", "add"}),
            max_result_chars=500_000,
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_lines_ack",
            "Acknowledge delivered Duet list edits",
            "Duet list items: acknowledge delivered list edits. Use when Duet has applied them. "
            "Requires the Cortex client and duet:sync, with at most 200 list-edit queue IDs. "
            "Returns the number removed.",
            obj({"ids": rows(LINES_ID, MAX_PENDING)}, ("ids",)),
            SYNC_SCOPE,
            lines_ack,
            output_schema=record(acked=COUNT),
            tier="write",
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_projects",
            "List Duet projects",
            "Duet projects: names, IDs and open counts. Use when reading the owner's Duet projects "
            "or choosing a to-do destination. Requires duet:read. Returns projects, snapshot age "
            "and archive status.",
            obj(),
            "duet:read",
            projects,
            output_schema=record(
                projects=rows(record(**PROJECT["properties"], open_todos=COUNT), MAX_PROJECTS),
                as_of=nullable(STAMP),
                stale=BOOL,
            ),
            result_verbatim_fields=frozenset({"name"}),
            memory=None,
        )
    )
    registry.add(
        Capability(
            "duet_todos",
            "List Duet to-dos",
            "Duet to-dos and lists: open to-dos, and the items inside lists. Use when reading the "
            "owner's Duet to-dos or a shopping list (when=lists) by project, date or text. "
            "Requires duet:read. Returns up to 200 matches, snapshot age and pending edits. "
            "To-dos being completed are left out and listed by ID. Pending moves are applied.",
            obj(
                {
                    "project": REFERENCE,
                    "when": choices(
                        "today", "inbox", "upcoming", "later", "waiting", "lists", "all"
                    ),
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                }
            ),
            "duet:read",
            todos,
            output_schema=record(
                todos=rows(TODO_RESULT, 200),
                total=COUNT,
                as_of=nullable(STAMP),
                stale=BOOL,
                pending=PENDING,
                completing=rows(UUID, MAX_PENDING),
                moving=rows(UUID, MAX_PENDING),
                pending_lines=LINE_EDITS,
            ),
            result_verbatim_fields=frozenset({"title", "project_name", "quantity", "add"}),
            memory=None,
            audit_hash_fields=frozenset({"project", "query"}),
        )
    )
    registry.add(
        Capability(
            "duet_add",
            "Queue a Duet to-do",
            "Duet to-dos: add one to-do. Use when the owner asks for Duet or names a Duet project. "
            "For items inside a list use duet_list_edit. Requires duet:write, a title, optional "
            "when (inbox, today, later or YYYY-MM-DD), and at most one of project (active) or "
            "new_project (creates a personal project if missing). Returns the queued to-do.",
            obj(
                {
                    "title": REFERENCE,
                    "note": NOTE,
                    "project": REFERENCE,
                    "new_project": REFERENCE,
                    "when": ADD_WHEN,
                },
                ("title",),
            ),
            "duet:write",
            add,
            output_schema=record(**QUEUE_PROPERTIES, duplicate=BOOL, delivered={"type": "string"}),
            tier="write",
            idempotent=False,
            memory=None,
            memory_optout="Private Duet text is not a shared-memory subject.",
            audit_hash_fields=PRIVATE_TODO_FIELDS,
            result_verbatim_fields=frozenset({"title"}),
        )
    )
    registry.add(
        Capability(
            "duet_complete",
            "Queue a Duet to-do completion",
            "Duet to-dos: mark one item done. Use when the owner asks to complete an open Duet "
            "to-do. Requires duet:write and a to-do ID from the current mirror. Returns the "
            "completion request queued for Duet on the Mac or phone.",
            obj({"id": REFERENCE}, ("id",)),
            "duet:write",
            complete,
            output_schema=record(**DONE_PROPERTIES, duplicate=BOOL, delivered={"type": "string"}),
            tier="write",
            idempotent=False,
            memory=None,
            memory_optout="Private Duet text is not a shared-memory subject.",
            audit_hash_fields=PRIVATE_TODO_FIELDS | {"id"},
            result_verbatim_fields=frozenset({"title"}),
        )
    )
    registry.add(
        Capability(
            "duet_move",
            "Queue a Duet to-do move",
            "Duet to-dos: move one item to another day. Use when the owner asks to reschedule an "
            "open Duet to-do. Requires duet:write, a to-do ID from the current mirror, and today "
            "or a future date in YYYY-MM-DD. Returns the move queued for Duet on the Mac or phone.",
            obj({"id": REFERENCE, "day": DAY}, ("id", "day")),
            "duet:write",
            move,
            output_schema=record(**MOVE_PROPERTIES, duplicate=BOOL, delivered={"type": "string"}),
            tier="write",
            idempotent=False,
            memory=None,
            memory_optout="Private Duet text is not a shared-memory subject.",
            audit_hash_fields=PRIVATE_TODO_FIELDS | {"id"},
            result_verbatim_fields=frozenset({"title"}),
        )
    )
    registry.add(
        Capability(
            "duet_list_edit",
            "Queue edits to a Duet list",
            "Duet list items: add, tick or untick items in a list such as groceries. Use when the "
            "owner wants something on, or ticked off, a Duet list. Requires duet:write, a list "
            "name or ID, and up to 100 items each to add ('Lemons' or 'Cranberries, 2 bags'), "
            "check or uncheck (name or ID). Returns the edit queued for Duet on the Mac.",
            obj(
                {
                    "list": REFERENCE,
                    "add": LINE_TEXTS,
                    "check": LINE_TEXTS,
                    "uncheck": LINE_TEXTS,
                },
                ("list",),
            ),
            "duet:write",
            list_edit,
            output_schema=record(**LINES_PROPERTIES, delivered={"type": "string"}),
            tier="write",
            idempotent=False,
            memory=None,
            memory_optout="Private Duet text is not a shared-memory subject.",
            audit_hash_fields=PRIVATE_TODO_FIELDS | {"list", "add", "check", "uncheck"},
            result_verbatim_fields=frozenset({"title", "add"}),
        )
    )
    registry.add(
        Capability(
            "duet_apps",
            "Read Duet app project appearance",
            "Duet building projects: registered app accents and icons. Use when Cortex serves app "
            "appearance to Duet. Requires the Cortex client and duet:sync. Returns colors and icon "
            "hashes, plus PNG data when a repo is specified and the icon is available.",
            obj({"repo": string(255)}),
            SYNC_SCOPE,
            apps,
            output_schema=record(apps={"type": "array", "items": APP}),
            timeout_s=65,
            memory=None,
            memory_optout="App appearance lookups do not need shared memory.",
        )
    )
