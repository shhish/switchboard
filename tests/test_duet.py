"""Duet calls use authenticated clients and isolated state, including HTTP sync."""

import asyncio
import base64
import hashlib
import json
import os
import re
import stat
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from jsonschema import validate

from switchboard import duet_apps
from switchboard.domains import duet

from .conftest import bearer

PROJECT_ID = "ff000000-0000-4000-8000-000000000001"
ARCHIVED_ID = "ff000000-0000-4000-8000-000000000002"
NOW = datetime(2026, 12, 14, 2, tzinfo=UTC)
GENERATED = "2026-12-13T18:00:00Z"
AGENT_TOOLS = {
    "duet_projects",
    "duet_todos",
    "duet_add",
    "duet_complete",
    "duet_move",
    "duet_list_edit",
}
CORTEX_TOOLS = {
    "duet_mirror_put",
    "duet_inbox_pending",
    "duet_inbox_ack",
    "duet_done_pending",
    "duet_done_ack",
    "duet_moves_pending",
    "duet_moves_ack",
    "duet_lines_pending",
    "duet_lines_ack",
    "duet_apps",
}


@pytest.fixture
def duet_policy(config):
    path = config.config_dir / "policy.yaml"
    path.write_bytes((Path(__file__).parents[1] / "config" / "policy.example.yaml").read_bytes())
    return path


@pytest.fixture
async def duet_core(core, duet_policy, monkeypatch):
    monkeypatch.setattr(duet, "now", lambda: NOW)
    return core


def project(id=PROJECT_ID, name="Example  App", **changes):
    return {
        "id": id,
        "name": name,
        "kind": "building",
        "repo": "Example",
        "color": "indigo",
        "archived": False,
        **changes,
    }


def todo(n=1, **changes):
    return {
        "id": str(UUID(int=n)),
        "title": "Review  changes",
        "note": "",
        "project": PROJECT_ID,
        "list": False,
        "when": "inbox",
        "day": None,
        "time": None,
        "deadline": None,
        "deadlineTime": None,
        "repeat": "none",
        "habit": False,
        "streak": 0,
        "handoff": None,
        "openLines": None,
        "created": GENERATED,
        "updated": GENERATED,
        **changes,
    }


def snapshot(*todos, **changes):
    return {
        "generatedAt": GENERATED,
        "timeZone": "America/New_York",
        "projects": [
            project(),
            project(ARCHIVED_ID, "Archived", kind="life", repo=None, archived=True),
        ],
        "todos": list(todos),
        **changes,
    }


def line(n, title, done=False, quantity=""):
    return {"id": str(UUID(int=1000 + n)), "title": title, "quantity": quantity, "done": done}


def shopping(*lines, **changes):
    still_open = sum(not item["done"] for item in lines)
    return todo(
        **{"title": "Safeway", "list": True, "openLines": still_open, "lines": [*lines], **changes}
    )


async def put(core, data):
    return await core.call("cortex", "duet_mirror_put", {"snapshot": data})


async def test_policy_discovery_and_calls(duet_core, duet_policy):
    for client in (
        "owner",
        "claude",
        "codex",
        "agy",
        "deepseek",
        "cortex",
        "remote",
        "dot",
        "orb",
        "openclaw",
        "dream",
    ):
        names = {
            tool["name"] for tool in duet_core.tools(client) if tool["name"].startswith("duet_")
        }
        expected = (
            CORTEX_TOOLS
            if client == "cortex"
            else AGENT_TOOLS
            if client in ("owner", "claude", "codex", "agy")
            else set()
        )
        assert names == expected
        for tool in (AGENT_TOOLS | CORTEX_TOOLS) - expected:
            result = await duet_core.call(client, tool, {})
            assert result["error"]["code"] == "scope_denied"
    # A scope copied to another client still cannot admit a phone-only tool.
    data = yaml.safe_load(duet_policy.read_text())
    data["clients"]["owner"]["scopes"].append("duet:sync")
    duet_policy.write_text(yaml.safe_dump(data))
    for tool in CORTEX_TOOLS:
        assert (await duet_core.call("owner", tool, {}))["error"]["code"] == "scope_denied"
    assert CORTEX_TOOLS.isdisjoint(tool["name"] for tool in duet_core.tools("owner"))


@pytest.mark.parametrize(
    "data",
    [
        snapshot(extra=True),
        snapshot(projects=[project(extra=True)]),
        snapshot(todo(lines=[])),
        snapshot(todo(habit=1)),
        snapshot(todo(streak=True)),
        snapshot(todo(id="invalid")),
        snapshot(todo(note="n" * 2001)),
        snapshot(todo(title="a" * 201)),
        snapshot(projects=[project(name="a" * 201)]),
        snapshot(projects=[project()] * 501),
        snapshot(*([todo()] * 3001)),
        snapshot(*([todo(note="é" * 2000)] * 500)),
        snapshot(todo(day="2026-02-30")),
        snapshot(todo(deadlineTime="24:00")),
        snapshot(todo(updated="2026-12-13T18:00:00")),
        snapshot(todo(list=True)),
        snapshot(todo(openLines=0)),
        snapshot(todo(note="\ud800")),
        snapshot(timeZone="No/Such_Zone"),
    ],
)
async def test_invalid_snapshot(duet_core, data):
    assert (await put(duet_core, data))["error"]["code"] == "invalid_arguments"
    assert not (duet_core.config.state_dir / "duet" / "mirror.json").exists()


async def test_snapshot_replace_is_atomic_and_audited(duet_core, monkeypatch):
    initial = snapshot(todo(note="Private detail"))
    receipt = await put(duet_core, initial)
    assert receipt["stored"] and receipt["todos"] == 1 and receipt["projects"] == 2
    assert receipt["receivedAt"] == NOW.isoformat()
    path = duet_core.config.state_dir / "duet" / "mirror.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    old = {"snapshot": initial, "received_at": receipt["receivedAt"]}
    assert json.loads(path.read_bytes()) == old
    replacement = snapshot()
    replace = os.replace

    def fail_before_replace(source, target):
        assert target == path
        assert json.loads(path.read_bytes()) == old
        assert json.loads(Path(source).read_bytes())["snapshot"] == replacement
        raise OSError("injected interruption")

    with monkeypatch.context() as scoped:
        scoped.setattr(duet.os, "replace", fail_before_replace)
        assert (await put(duet_core, replacement))["error"]["code"] == "internal_error"
    assert list(path.parent.iterdir()) == [path]
    assert json.loads(path.read_bytes()) == old

    def observe_replace(source, target):
        assert json.loads(path.read_bytes()) == old
        replace(source, target)
        assert json.loads(path.read_bytes())["snapshot"] == replacement

    monkeypatch.setattr(duet.os, "replace", observe_replace)
    assert (await put(duet_core, replacement))["todos"] == 0
    assert "Private detail" not in json.dumps(duet_core.audit.tail())


async def test_mirror_has_scoped_http_body_limit(server, config, duet_policy):
    _, url, session = server
    data = snapshot(*(todo(n, note="note " * 400) for n in range(40)))
    assert 64 * 1024 < len(json.dumps(data)) < duet.MAX_SNAPSHOT_BYTES
    async with session.post(
        f"{url}/v1/call/duet_mirror_put", json={"snapshot": data}, headers=bearer(config, "cortex")
    ) as response:
        assert response.status == 200
        assert (await response.json())["todos"] == 40
    for client, tool in (("cortex", "duet_apps"), ("codex", "duet_mirror_put")):
        async with session.post(
            f"{url}/v1/call/{tool}", json={"snapshot": data}, headers=bearer(config, client)
        ) as response:
            assert response.status == 413


async def test_mirror_reads_filters_and_staleness(duet_core):
    async def read(tool, **kwargs):
        result = await duet_core.call("codex", f"duet_{tool}", kwargs)
        validate(result, duet_core.registry.capabilities[f"duet_{tool}"].advertised_output_schema())
        return result

    for tool in ("projects", "todos"):
        missing = await read(tool)
        assert missing[tool] == [] and missing["as_of"] is None and missing["stale"]
    rows = [
        todo(1, when="today", title="One"),
        todo(2, when="day", day="2026-12-13", title="Two", project=PROJECT_ID.upper()),
        todo(3, when="later", deadline="2026-12-12", title="Three", note="Find mE"),
        todo(4, when="day", day="2026-12-14", title="Four", project=ARCHIVED_ID),
        todo(5, when="waiting", title="Five", list=True, openLines=0, project=None),
        todo(6, title="Six"),
    ]
    assert (await put(duet_core, snapshot(*rows)))["stored"]
    result = await read("projects")
    assert [row["open_todos"] for row in result["projects"]] == [4, 1]
    assert result["projects"][1]["archived"]
    assert result["as_of"] == GENERATED and not result["stale"]
    for kind, expected in (
        ("today", ["One", "Two", "Three"]),
        ("upcoming", ["Four"]),
        ("waiting", ["Five"]),
        ("lists", ["Five"]),
        ("later", ["Three"]),
        ("inbox", ["Six"]),
        ("all", ["One", "Two", "Three", "Four", "Five", "Six"]),
    ):
        assert [t["title"] for t in (await read("todos", when=kind))["todos"]] == expected
    result = await read("todos", project="example  APP", limit=1)
    assert result["total"] == 4 and result["truncated"] and result["limit"] == 1
    assert result["todos"][0]["project_name"] == "Example  App"
    assert [t["title"] for t in (await read("todos", query="FIND Me"))["todos"]] == ["Three"]
    assert [t["title"] for t in (await read("todos", query="oNe"))["todos"]] == ["One"]
    assert (await read("todos", project=ARCHIVED_ID))["total"] == 1
    assert (await read("todos", project="missing"))["outcome"] == "not_found"
    assert (await put(duet_core, snapshot(generatedAt="2026-12-13T02:00:00Z")))["stored"]
    assert not (await read("projects"))["stale"]
    assert (await put(duet_core, snapshot(generatedAt="2026-12-13T01:59:59Z")))["stored"]
    assert (await read("todos"))["stale"]


async def test_add_dedupe_pending_cap_and_ack(duet_core):
    async def add(title, *, client="codex", **kwargs):
        return await duet_core.call(client, "duet_add", {"title": title, **kwargs})

    assert (await put(duet_core, snapshot()))["stored"]
    title = "Private  queue item"
    note = "Another private\nline"
    results = await asyncio.gather(
        add(title, project="example  app", note=note, when="2026-12-13"),
        add(title, client="claude", project=PROJECT_ID.upper(), note="other content"),
    )
    first, duplicate = sorted(results, key=lambda result: result["duplicate"])
    assert first["from"] == "codex" and first["when"] == "2026-12-13"
    assert first["title"] == title and first["note"] == note
    assert first["projectName"] == "Example  App" and first["project"] == PROJECT_ID
    assert first["delivered"] == duet.DELIVERY
    assert first["outcome"] == "accepted" and not first["duplicate"]
    assert (
        duplicate["id"] == first["id"] and duplicate["duplicate"] and duplicate["from"] == "codex"
    )
    second = await add(title)
    assert second["id"] != first["id"] and second["project"] is None and second["when"] == "inbox"
    for selector in ("unknown", "Archived", ARCHIVED_ID):
        missing = await add("Other", project=selector)
        assert missing["outcome"] == "not_found"
        assert "Example  App" in missing["error"]["message"]
        assert "new_project" in missing["error"]["message"]
        assert "Archived" not in missing["error"]["message"]
    for invalid_when in ("2026-12-12", "2026-02-30", "tomorrow"):
        assert (await add("Other", when=invalid_when))["error"]["code"] == "invalid_arguments"
    assert (await add("   "))["error"]["code"] == "invalid_arguments"

    queue = (await duet_core.call("cortex", "duet_inbox_pending", {}))["todos"]
    assert [item["id"] for item in queue] == [first["id"], second["id"]]
    assert queue[0]["title"] == title and queue[0]["note"] == note
    assert (await duet_core.call("agy", "duet_todos", {"query": "no matches"}))["pending"] == queue
    assert title not in json.dumps(duet_core.audit.tail()) and "Another private" not in json.dumps(
        duet_core.audit.tail()
    )
    assert title not in (duet_core.config.log_dir / "audit.jsonl").read_text()

    queue += [{**queue[1], "id": f"dq_{n:032x}", "title": f"Item {n}"} for n in range(198)]
    duet.write(duet_core, "inbox.json", queue)
    assert (await add("Over cap"))["error"]["code"] == "duet_inbox_full"
    assert (await add(title, project=PROJECT_ID))["duplicate"]
    ack = "duet_inbox_ack"
    assert (await duet_core.call("cortex", ack, {"ids": [first["id"]] * 201}))["error"][
        "code"
    ] == "invalid_arguments"
    ids = [first["id"], first["id"], "dq_" + "f" * 32]
    assert (await duet_core.call("cortex", ack, {"ids": ids}))["acked"] == 1
    assert (await duet_core.call("cortex", ack, {"ids": ids}))["acked"] == 0
    remaining = (await duet_core.call("cortex", "duet_inbox_pending", {}))["todos"]
    assert remaining == queue[1:]
    assert (await add("Over cap"))["status"] == "queued"


async def test_add_later_and_new_project(duet_core):
    async def add(title, *, client="codex", **kwargs):
        return await duet_core.call(client, "duet_add", {"title": title, **kwargs})

    assert (await put(duet_core, snapshot()))["stored"]

    later = await add("Someday  task", when="later")
    assert later["status"] == "queued" and not later["duplicate"]
    assert later["when"] == "later" and later["project"] is None and later["projectName"] is None

    fresh = await add("Buy milk", new_project="  Personal  ", when="later")
    assert not fresh["duplicate"] and fresh["when"] == "later"
    assert fresh["project"] is None and fresh["projectName"] == "Personal"

    matched = await add("Active match", new_project="  EXAMPLE  APP  ")
    assert not matched["duplicate"] and matched["when"] == "inbox"
    assert matched["project"] == PROJECT_ID and matched["projectName"] == "Example  App"
    assert (await add("Active match", project=PROJECT_ID))["id"] == matched["id"]

    archived_name = await add("Archived name", new_project="archived")
    assert not archived_name["duplicate"]
    assert archived_name["project"] is None and archived_name["projectName"] == "archived"

    # Duplicates collapse for the same new_project (case-insensitive), without colliding
    # against no-project items or other new_project names.
    fresh_dup = await add("Buy milk", client="claude", new_project="personal")
    assert fresh_dup["duplicate"] and fresh_dup["id"] == fresh["id"]
    inbox_same_title = await add("Buy milk")
    assert not inbox_same_title["duplicate"] and inbox_same_title["id"] != fresh["id"]
    assert inbox_same_title["project"] is None and inbox_same_title["projectName"] is None
    work_same_title = await add("Buy milk", new_project="Work")
    assert not work_same_title["duplicate"] and work_same_title["id"] != fresh["id"]
    assert work_same_title["projectName"] == "Work"
    assert (await add("Buy milk", new_project="work"))["id"] == work_same_title["id"]

    for bad in (
        {"project": "Example  App", "new_project": "Personal"},
        {"new_project": ""},
        {"new_project": "   "},
        {"new_project": "p" * 201},
    ):
        assert (await add("Bad", **bad))["error"]["code"] == "invalid_arguments"

    missing = await add("Missing", project="Does Not Exist")
    assert missing["outcome"] == "not_found"
    assert "new_project" in missing["error"]["message"]

    pending_reply = await duet_core.call("cortex", "duet_inbox_pending", {})
    todos_reply = await duet_core.call("agy", "duet_todos", {"query": "no matches"})
    for name, reply in (
        ("duet_add", fresh),
        ("duet_inbox_pending", pending_reply),
        ("duet_todos", todos_reply),
    ):
        validate(reply, duet_core.registry.capabilities[name].advertised_output_schema())
    assert [item["id"] for item in pending_reply["todos"]] == [
        later["id"],
        fresh["id"],
        matched["id"],
        archived_name["id"],
        inbox_same_title["id"],
        work_same_title["id"],
    ]
    assert todos_reply["pending"] == pending_reply["todos"]
    audit = json.dumps(duet_core.audit.tail())
    assert "Personal" not in audit and "archived" not in audit and "Work" not in audit


async def test_complete_and_ack_round_trip(duet_core, monkeypatch):
    async def read_queue():
        return (await duet_core.call("cortex", "duet_done_pending", {}))["done"]

    title = "Private  completion title"
    first_todo = todo(id="AB000000-0000-4000-8000-000000000001", title=title)
    second_todo = todo(2, title=title)
    assert await read_queue() == []
    assert (await put(duet_core, snapshot(first_todo, second_todo)))["stored"]
    assert (await duet_core.call("codex", "duet_todos", {}))["completing"] == []
    inbox = await duet_core.call("codex", "duet_add", {"title": "Example addition"})

    result, duplicate = sorted(
        await asyncio.gather(
            duet_core.call("codex", "duet_complete", {"id": first_todo["id"]}),
            duet_core.call("claude", "duet_complete", {"id": first_todo["id"].lower()}),
        ),
        key=lambda row: row["duplicate"],
    )
    item = {
        "id": result["id"],
        "todo": first_todo["id"],
        "title": title,
        "from": "codex",
        "created": NOW.isoformat(),
    }
    assert re.fullmatch(r"dd_[0-9a-f]{32}", item["id"])
    for row, is_duplicate in ((result, False), (duplicate, True)):
        assert {key: row[key] for key in item} == item
        assert row["status"] == "queued" and row["outcome"] == "accepted"
        assert row["duplicate"] is is_duplicate and row["delivered"] == duet.DELIVERY
        assert "notes" not in row

    monkeypatch.setattr(duet, "now", lambda: NOW + timedelta(seconds=1))
    second = await duet_core.call("codex", "duet_complete", {"id": second_todo["id"]})
    queue = await read_queue()
    assert queue == [item, {key: second[key] for key in item}]
    assert queue[0]["created"] < queue[1]["created"]
    path = duet_core.config.state_dir / "duet" / "done.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_bytes()) == queue

    listed = await duet_core.call("codex", "duet_todos", {"limit": 1})
    schema = duet_core.registry.capabilities["duet_todos"].advertised_output_schema()
    validate(listed, schema)
    # Both are being completed, so neither is listed as open; their IDs are reported instead.
    assert listed["todos"] == []
    assert listed["total"] == 0 and not listed["truncated"]
    assert listed["completing"] == [first_todo["id"], second_todo["id"]]
    assert [row["id"] for row in listed["pending"]] == [inbox["id"]]
    projects = await duet_core.call("codex", "duet_projects", {})
    assert projects["projects"][0]["open_todos"] == 2

    async def ack(ids):
        return await duet_core.call("cortex", "duet_done_ack", {"ids": ids})

    for invalid_ids in ([inbox["id"]], [item["id"] + "\n"], [item["id"]] * 201):
        assert (await ack(invalid_ids))["error"]["code"] == "invalid_arguments"
    assert (await ack([item["id"]] * 2 + ["dd_" + "f" * 32]))["acked"] == 1
    assert (await ack([item["id"]]))["acked"] == 0
    assert await read_queue() == queue[1:]
    assert (await duet_core.call("codex", "duet_todos", {}))["completing"] == [second_todo["id"]]
    assert (await ack([second["id"]]))["acked"] == 1
    assert await read_queue() == []

    invalid = await duet_core.call(
        "codex", "duet_complete", {"id": first_todo["id"], "title": title}
    )
    assert invalid["error"]["code"] == "invalid_arguments"
    audit = json.dumps(duet_core.audit.tail())
    assert title not in audit and first_todo["id"] not in audit
    assert title not in (duet_core.config.log_dir / "audit.jsonl").read_text()


async def test_complete_requires_todo_in_current_mirror(duet_core):
    mirrored = todo()
    args = {"id": mirrored["id"]}
    assert (await duet_core.call("codex", "duet_complete", args))["error"]["code"] == "not_found"
    assert (await put(duet_core, snapshot(mirrored)))["stored"]
    for unknown in (PROJECT_ID, todo(2)["id"], "unknown"):
        missing = await duet_core.call("codex", "duet_complete", {"id": unknown})
        assert missing["error"]["code"] == "not_found"
    assert (await duet_core.call("codex", "duet_complete", args))["status"] == "queued"
    assert (await put(duet_core, snapshot()))["stored"]
    assert (await duet_core.call("codex", "duet_complete", args))["error"]["code"] == "not_found"
    assert (await duet_core.call("cortex", "duet_done_pending", {}))["done"][0]["todo"] == args[
        "id"
    ]


async def test_complete_cap_allows_duplicate_and_ack_frees_slot(duet_core):
    todos = [todo(n) for n in range(201)]
    assert (await put(duet_core, snapshot(*todos)))["stored"]

    async def complete(n):
        return await duet_core.call("codex", "duet_complete", {"id": todos[n]["id"]})

    queue = [
        {
            "id": f"dd_{n:032x}",
            "todo": row["id"],
            "title": row["title"],
            "from": "codex",
            "created": NOW.isoformat(),
        }
        for n, row in enumerate(todos[:199])
    ]
    duet.write(duet_core, "done.json", queue)
    assert (await complete(199))["status"] == "queued"
    assert (await complete(200))["error"]["code"] == "duet_done_full"
    duplicate = await complete(0)
    assert duplicate["duplicate"] and duplicate["id"] == queue[0]["id"]
    assert (await duet_core.call("cortex", "duet_done_ack", {"ids": [duplicate["id"]]}))[
        "acked"
    ] == 1
    assert (await complete(200))["status"] == "queued"
    assert len((await duet_core.call("cortex", "duet_done_pending", {}))["done"]) == 200


async def test_move_overlay_and_ack_round_trip(duet_core):
    async def read_queue():
        return (await duet_core.call("cortex", "duet_moves_pending", {}))["moves"]

    async def listed(when):
        return await duet_core.call("agy", "duet_todos", {"when": when})

    async def ack(ids):
        return await duet_core.call("cortex", "duet_moves_ack", {"ids": ids})

    title = "Private  move title"
    mirrored = todo(
        id="AB000000-0000-4000-8000-000000000001",
        title=title,
        when="today",
        day="2026-12-13",
        deadline="2026-12-13",
    )
    assert await read_queue() == []
    assert (await put(duet_core, snapshot(mirrored)))["stored"]
    assert (await listed("today"))["moving"] == []
    assert (await listed("today"))["total"] == 1

    day = "2026-12-14"
    result = await duet_core.call("codex", "duet_move", {"id": mirrored["id"].lower(), "day": day})
    item = {
        "id": result["id"],
        "todo": mirrored["id"],
        "title": title,
        "day": day,
        "from": "codex",
        "created": NOW.isoformat(),
    }
    assert re.fullmatch(r"dm_[0-9a-f]{32}", item["id"])
    assert {key: result[key] for key in item} == item
    assert result["status"] == "queued" and result["outcome"] == "accepted"
    assert not result["duplicate"] and result["delivered"] == duet.DELIVERY
    assert await read_queue() == [item]
    path = duet_core.config.state_dir / "duet" / "moves.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_bytes()) == [item]
    assert (await duet_core.call("cortex", "duet_done_pending", {}))["done"] == []

    today = await listed("today")
    assert today["todos"] == [] and today["total"] == 0
    assert today["moving"] == [mirrored["id"]] and today["completing"] == []
    upcoming = await listed("upcoming")
    schema = duet_core.registry.capabilities["duet_todos"].advertised_output_schema()
    validate(upcoming, schema)
    assert upcoming["todos"] == [
        {
            **mirrored,
            "day": day,
            "deadline": day,
            "when": "upcoming",
            "lines": None,
            "project_name": "Example  App",
        }
    ]
    assert upcoming["moving"] == [mirrored["id"]]

    invalid_ids = (["dd_" + "f" * 32], [item["id"] + "\n"], [item["id"]] * (duet.MAX_PENDING + 1))
    for ids in invalid_ids:
        assert (await ack(ids))["error"]["code"] == "invalid_arguments"
    done_ack = await duet_core.call("cortex", "duet_done_ack", {"ids": [item["id"]]})
    assert done_ack["error"]["code"] == "invalid_arguments"
    assert (await ack([item["id"]] * 2 + ["dm_" + "f" * 32]))["acked"] == 1
    assert (await ack([item["id"]]))["acked"] == 0
    assert await read_queue() == []
    original = await listed("today")
    assert original["moving"] == []
    assert original["todos"] == [{**mirrored, "lines": None, "project_name": "Example  App"}]
    audit = json.dumps(duet_core.audit.tail())
    assert title not in audit and mirrored["id"].lower() not in audit
    assert title not in (duet_core.config.log_dir / "audit.jsonl").read_text()


async def test_move_requires_valid_day_and_current_todo(duet_core):
    mirrored = todo()

    async def move(day, todo_id=mirrored["id"]):
        return await duet_core.call("codex", "duet_move", {"id": todo_id, "day": day})

    assert (await move("2026-12-13"))["error"]["code"] == "not_found"
    assert (await put(duet_core, snapshot(mirrored)))["stored"]
    for day in ("2026-12-12", "2026-02-30", "20261213", "tomorrow"):
        assert (await move(day))["error"]["code"] == "invalid_arguments"
    for unknown in (PROJECT_ID, todo(2)["id"], "unknown"):
        assert (await move("2026-12-13", unknown))["error"]["code"] == "not_found"
    assert (await duet_core.call("cortex", "duet_moves_pending", {}))["moves"] == []
    assert (await move("2026-12-13"))["status"] == "queued"
    assert (await put(duet_core, snapshot()))["stored"]
    assert (await move("2026-12-14"))["error"]["code"] == "not_found"


async def test_move_duplicate_replaces_day(duet_core, monkeypatch):
    mirrored = todo(id="AB000000-0000-4000-8000-000000000001", deadline="2026-12-20")
    assert (await put(duet_core, snapshot(mirrored)))["stored"]
    first = await duet_core.call("codex", "duet_move", {"id": mirrored["id"], "day": "2026-12-14"})

    later = NOW + timedelta(seconds=1)
    monkeypatch.setattr(duet, "now", lambda: later)
    day = "2026-12-15"
    duplicate = await duet_core.call(
        "claude", "duet_move", {"id": mirrored["id"].lower(), "day": day}
    )
    assert duplicate["duplicate"] and duplicate["id"] != first["id"]
    # Acknowledging the earlier fetch leaves the replacement queued.
    assert (await duet_core.call("cortex", "duet_moves_ack", {"ids": [first["id"]]}))["acked"] == 0
    assert duplicate["day"] == day and duplicate["created"] == later.isoformat()
    queue = (await duet_core.call("cortex", "duet_moves_pending", {}))["moves"]
    assert queue == [{key: duplicate[key] for key in duet.MOVE_PROPERTIES}]
    assert queue[0]["from"] == "codex"
    listed = await duet_core.call("codex", "duet_todos", {})
    assert listed["todos"] == [
        {**mirrored, "day": day, "lines": None, "project_name": "Example  App"}
    ]
    assert listed["moving"] == [mirrored["id"]]


async def test_move_cap_allows_duplicate_and_ack_frees_slot(duet_core):
    todos = [todo(n) for n in range(duet.MAX_PENDING + 1)]
    assert (await put(duet_core, snapshot(*todos)))["stored"]

    async def move(n, day="2026-12-14"):
        return await duet_core.call("codex", "duet_move", {"id": todos[n]["id"], "day": day})

    queue = [
        {
            "id": f"dm_{n:032x}",
            "todo": row["id"],
            "title": row["title"],
            "day": "2026-12-14",
            "from": "codex",
            "created": NOW.isoformat(),
        }
        for n, row in enumerate(todos[: duet.MAX_PENDING - 1])
    ]
    duet.write(duet_core, "moves.json", queue)
    assert (await move(duet.MAX_PENDING - 1))["status"] == "queued"
    assert (await move(duet.MAX_PENDING))["error"]["code"] == "duet_moves_full"
    duplicate = await move(0, "2026-12-15")
    assert duplicate["duplicate"] and duplicate["id"] != queue[0]["id"]
    assert duplicate["day"] == "2026-12-15"
    ack = await duet_core.call("cortex", "duet_moves_ack", {"ids": [duplicate["id"]]})
    assert ack["acked"] == 1
    assert (await move(duet.MAX_PENDING))["status"] == "queued"
    queue = (await duet_core.call("cortex", "duet_moves_pending", {}))["moves"]
    assert len(queue) == duet.MAX_PENDING


async def test_list_lines_are_read_and_searched(duet_core):
    groceries = shopping(line(1, "Oat  milk", quantity="2"), line(2, "Eggs", done=True))
    assert (await put(duet_core, snapshot(groceries, todo(2))))["stored"]
    result = await duet_core.call("claude", "duet_todos", {"when": "lists"})
    validate(result, duet_core.registry.capabilities["duet_todos"].advertised_output_schema())
    assert [item["lines"] for item in result["todos"]] == [groceries["lines"]]
    found = await duet_core.call("claude", "duet_todos", {"query": "oat  MILK"})
    assert [item["title"] for item in found["todos"]] == ["Safeway"]
    plain = await duet_core.call("claude", "duet_todos", {"query": "review"})
    assert [item["lines"] for item in plain["todos"]] == [None]


async def test_an_older_duet_keeps_known_lines_until_the_count_changes(duet_core):
    groceries = shopping(line(1, "Milk"), line(2, "Eggs", done=True))
    older = {key: value for key, value in groceries.items() if key != "lines"}

    async def lines():
        return (await duet_core.call("claude", "duet_todos", {"when": "lists"}))["todos"][0][
            "lines"
        ]

    assert (await put(duet_core, snapshot(groceries)))["stored"]
    assert (await put(duet_core, snapshot(older)))["stored"]
    assert await lines() == groceries["lines"]
    assert (await put(duet_core, snapshot({**older, "openLines": 2})))["stored"]
    assert await lines() is None


async def test_list_edit_queue_and_ack(duet_core):
    groceries = shopping(line(1, "Milk"), line(2, "Eggs", done=True))
    assert (await put(duet_core, snapshot(groceries, todo(2))))["stored"]
    result = await duet_core.call(
        "claude",
        "duet_list_edit",
        {
            "list": "safeway",
            "add": [" Cranberries, 2 bags ", "Private  thing"],
            "check": ["MILK", groceries["lines"][0]["id"]],
            "uncheck": ["eggs"],
        },
    )
    assert result["status"] == "queued" and result["delivered"] == duet.LINES_DELIVERY
    item = {key: result[key] for key in duet.LINES_PROPERTIES}
    assert item["todo"] == groceries["id"] and item["from"] == "claude"
    assert item["add"] == ["Cranberries, 2 bags", "Private  thing"]
    assert item["check"] == [groceries["lines"][0]["id"]]
    assert item["uncheck"] == [groceries["lines"][1]["id"]]
    assert (await duet_core.call("cortex", "duet_lines_pending", {}))["lines"] == [item]
    listed = await duet_core.call("claude", "duet_todos", {"when": "lists"})
    assert listed["pending_lines"] == [item]
    # Older Duet builds read the inbox as to-dos, so list edits must never land there.
    assert (await duet_core.call("cortex", "duet_inbox_pending", {}))["todos"] == []
    refused = await duet_core.call("cortex", "duet_moves_ack", {"ids": [item["id"]]})
    assert refused["error"]["code"] == "invalid_arguments"
    acked = await duet_core.call("cortex", "duet_lines_ack", {"ids": [item["id"]]})
    assert acked["acked"] == 1
    assert (await duet_core.call("cortex", "duet_lines_pending", {}))["lines"] == []
    assert "Private  thing" not in json.dumps(duet_core.audit.tail())
    assert "Private  thing" not in (duet_core.config.log_dir / "audit.jsonl").read_text()


@pytest.mark.parametrize(
    "arguments,code",
    [
        ({"list": "Costco", "add": ["Milk"]}, "not_found"),
        ({"list": "Review  changes", "add": ["Milk"]}, "not_found"),
        ({"list": "Twice", "add": ["Milk"]}, "invalid_arguments"),
        ({"list": "Safeway"}, "invalid_arguments"),
        ({"list": "Safeway", "add": [" "]}, "invalid_arguments"),
        ({"list": "Safeway", "add": ["x"] * 101}, "invalid_arguments"),
        ({"list": "Safeway", "check": ["Bread"]}, "not_found"),
        ({"list": "Safeway", "check": ["Eggs"]}, "invalid_arguments"),
        ({"list": "Safeway", "check": ["Milk"], "uncheck": ["Milk"]}, "invalid_arguments"),
        ({"list": "Unread", "check": ["Milk"]}, "unavailable"),
    ],
)
async def test_list_edit_refusals_change_nothing(duet_core, arguments, code):
    unread = {key: v for key, v in shopping(id=todo(5)["id"], title="Unread").items()}
    del unread["lines"]
    data = snapshot(
        shopping(line(1, "Milk"), line(2, "Eggs"), line(3, "Eggs")),
        todo(2),
        shopping(id=todo(3)["id"], title="Twice"),
        shopping(id=todo(4)["id"], title="twice"),
        unread,
    )
    assert (await put(duet_core, data))["stored"]
    result = await duet_core.call("claude", "duet_list_edit", arguments)
    assert result["error"]["code"] == code
    assert (await duet_core.call("cortex", "duet_lines_pending", {}))["lines"] == []


async def test_list_edit_cap(duet_core):
    assert (await put(duet_core, snapshot(shopping())))["stored"]
    edit = {"list": "Safeway", "add": ["Milk"]}
    first = await duet_core.call("claude", "duet_list_edit", edit)
    item = {key: first[key] for key in duet.LINES_PROPERTIES}
    duet.write(duet_core, "lines.json", [item] * duet.MAX_PENDING)
    full = await duet_core.call("claude", "duet_list_edit", edit)
    assert full["error"]["code"] == "duet_lines_full"


@pytest.fixture
def assets_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    workspace = tmp_path / "workspace" / "projects"
    registry = workspace / "config" / "apple-apps.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                "apps": [
                    {"repo": "repos/Example", "name": "Example"},
                    {"repo": "repos/Missing", "name": "Missing"},
                ]
            }
        )
    )
    repo = workspace / "repos" / "Example"
    colorset = repo / "Target" / "Assets.xcassets" / "AccentColor.colorset"
    colorset.mkdir(parents=True)
    accents = {
        "colors": [
            {
                "idiom": "universal",
                "color": {"components": {"red": "0.851", "green": 0.541, "blue": "0.157"}},
            },
            {
                "idiom": "universal",
                "appearances": [{"appearance": "luminosity", "value": "dark"}],
                "color": {"components": {"red": "0xF0", "green": 166, "blue": "#4A"}},
            },
        ],
    }
    (colorset / "Contents.json").write_text(json.dumps(accents))
    return repo, colorset, accents


async def test_apps_colors_and_missing_icons(duet_core, assets_fixture):
    repo, colorset, accents = assets_fixture
    for skipped in ("build", ".build", "DerivedData"):
        (repo / skipped / "AppIcon.icon").mkdir(parents=True)
        elsewhere = repo / skipped / "AccentColor.colorset"
        elsewhere.mkdir()
        (elsewhere / "Contents.json").write_text("{}")
    result = await duet_core.call("cortex", "duet_apps", {})
    assert result["apps"] == [
        {
            "repo": "Example",
            "name": "Example",
            "accent": {"light": "#D98A28", "dark": "#F0A64A"},
            "icon_sha": None,
        },
        {"repo": "Missing", "name": "Missing", "accent": None, "icon_sha": None},
    ]
    accents["colors"].pop()
    (colorset / "Contents.json").write_text(json.dumps(accents))
    result = await duet_core.call("cortex", "duet_apps", {"repo": "example"})
    assert result["apps"][0]["accent"] == {"light": "#D98A28", "dark": "#D98A28"}
    assert "icon_png_b64" not in result["apps"][0]
    assert (await duet_core.call("cortex", "duet_apps", {"repo": "unknown"}))["apps"] == []


@pytest.mark.parametrize(
    "channels, expected",
    [((1, 128, 0), "#018000"), ((1.0, 0.5, 0.0), "#FF8000"), (("FF", "80", "01"), "#FF8001")],
)
def test_rgb_variants(channels, expected):
    assert duet_apps.rgb(dict(zip(("red", "green", "blue"), channels, strict=True))) == expected


async def test_icon_cached_and_invalidated_by_bundle_contents(
    duet_core, assets_fixture, monkeypatch
):
    repo, _, _ = assets_fixture
    bundle = repo / "AppIcon.icon"
    bundle.mkdir()
    layer = bundle / "icon.json"
    layer.write_text("original")
    rendered = []

    def render(path, _directory, deadline):
        assert path == bundle and 0 < deadline - duet_apps.monotonic() <= 60
        data = duet_apps.PNG_HEADER + struct.pack(">II", 180, 180) + layer.read_bytes()
        rendered.append(data)
        return data

    monkeypatch.setattr(duet_apps, "render_icon", render)

    async def app(**args):
        return (await duet_core.call("cortex", "duet_apps", args))["apps"][0]

    listing = await app()
    assert "icon_png_b64" not in listing
    assert len(rendered) == 1
    icon = await app(repo="Example")
    assert base64.b64decode(icon["icon_png_b64"]) == rendered[0]
    assert icon["icon_sha"] == listing["icon_sha"] == hashlib.sha256(rendered[0]).hexdigest()[:16]
    assert len(rendered) == 1
    mtime = layer.stat().st_mtime_ns
    layer.write_text("changed")
    os.utime(layer, ns=(mtime, mtime + 1_000_000_000))
    assert (await app())["icon_sha"] != icon["icon_sha"]
    assert len(rendered) == 2
    assert len(list((duet_core.config.state_dir / "duet-icons").glob("*.png"))) == 1
