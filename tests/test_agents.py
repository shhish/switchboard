"""Agent coordination contracts against private temporary state and fake process info."""

import ctypes
import json
import os
from datetime import UTC, datetime, timedelta

import jsonschema
import pytest
import yaml

from switchboard import agents, capacity
from switchboard.config import Config
from switchboard.domains import build_registry

from .conftest import bearer, change_policy

AGENT_TOOLS = [name for name in build_registry().capabilities if name.startswith("agents_")]


@pytest.fixture
def clock(core):
    now = [100_000]
    core.agents.clock = lambda: now[0]
    return now


def grant_board(config):
    def grant(policy):
        for client in ("codex", "claude"):
            policy["clients"][client]["scopes"].extend(("board:read", "board:write"))

    change_policy(config, grant)


@pytest.fixture
def coordination(core, config, clock):
    grant_board(config)

    async def call(tool, *, client="codex", **args):
        name = "agents_" + tool
        result = await core.call(client, name, args)
        schema = core.registry.capabilities[name].advertised_output_schema()
        jsonschema.validate(result, schema)
        return result

    return call


@pytest.mark.parametrize("name", [*AGENT_TOOLS, "ops_capacity"])
def test_flat_closed_input_schemas(name):
    tool = build_registry().capabilities[name]
    schema = tool.wire_schema
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert not schema.keys() & {"oneOf", "anyOf", "allOf"}
    assert 120 >= len(tool.description.split(". Use when ", 1)[0])
    assert len(tool.description) <= 400
    assert all(word in tool.description for word in ("Use when", "Requires", "Returns"))
    assert tool.scope == (
        "ops:read"
        if name == "ops_capacity"
        else "board:read"
        if name == "agents_list"
        else "board:write"
    )
    assert tool.idempotent == (name not in {"agents_send", "agents_inbox"})


async def test_token_identity_and_policy(server, config):
    core, url, http = server
    grant_board(config)

    async def post(name, caller, args):
        async with http.post(
            f"{url}/v1/call/{name}", headers=bearer(config, caller), json=args
        ) as response:
            return await response.json()

    rejected = await post("agents_hello", "codex", {"session": "same", "client": "claude"})
    assert rejected["error"]["code"] == "invalid_arguments"
    for bad in ("", "space here", "newline\n", "x" * 129):
        result = await post("agents_hello", "codex", {"session": bad})
        assert result["error"]["code"] == "invalid_arguments"
    result = await post("agents_hello", "codex", {"session": "claude:same"})
    assert result["agent_id"] == "codex:claude:same"
    result = await post("agents_hello", "claude", {"session": "same"})
    assert result["agent_id"] == "claude:same"
    await post("agents_bye", "codex", {"session": "same"})
    result = await post("agents_list", "codex", {})
    assert {row["agent_id"] for row in result["agents"]} == {"claude:same", "codex:claude:same"}
    assert not set(AGENT_TOOLS) & {tool["name"] for tool in core.tools("agy")}
    for name in AGENT_TOOLS:
        denied = await post(name, "agy", {})
        assert denied["outcome"] == "blocked" and denied["error"]["code"] == "scope_denied"
    assert core.audit.tail(1)[0]["decision"] == "denied"


def test_native_process_lookup_checks_uid_status_and_start(monkeypatch):
    def lookup(pid, flavor, arg, pointer, size):
        assert flavor == 3 and arg == 0 and size == 136
        info = ctypes.cast(pointer, ctypes.POINTER(agents.ProcBSDInfo)).contents
        info.pid = pid
        info.uid = os.getuid() + (pid == 3)
        info.status = 5 if pid == 4 else 2
        info.start_sec = 37
        info.start_usec = 421
        return size if pid != 5 else 0

    monkeypatch.setattr(agents, "proc_pidinfo", lambda: lookup)
    assert agents.process_start(2) == 37_000_421
    for pid in (3, 4, 5):
        assert agents.process_start(pid) is None


async def test_liveness_sweeps_claims_and_retains_ended(core, coordination, clock):
    call = coordination
    procs = {17: 999}
    core.agents.get_process_start = procs.get
    await call("hello", session="pid", pid=17, repo="app", branch="main", state="working")
    await call("claim", session="pid", kind="service", target="backend")
    await call("hello", session="fresh", card="app#3")
    await call("hello", session="unreadable", pid=18)
    assert (await call("list"))["summary"] == {"codex": 2}
    clock[0] += 10
    result = await call("hello", session="fresh", client="claude", repo="app", branch="main")
    assert result["conflicts"] == ["codex:pid"]
    assert result["summary"] == {"codex": 2, "claude": 1}
    clock[0] += 10
    await call("hello", session="pid", doing="Build\ncheck\x00", host_session="parent")
    row = (await call("list", repo="app", kind="codex"))["agents"][0]
    assert row["state"] == "working" and row["since"] == 100_000
    assert (
        row["last_seen"] == clock[0] and row["pid_start"] == 999 and row["host_session"] == "parent"
    )
    assert row["doing"] == "Build check"
    procs[17] = 1000  # PID reused.
    clock[0] += agents.PIDLESS_TTL
    assert not (await call("list"))["agents"]
    ended = (await call("list", include_ended=True))["agents"]
    assert len(ended) == 4 and all(row["state"] == "ended" and not row["claims"] for row in ended)
    await call("hello", session="returning", pid=17)
    clock[0] += agents.HEARTBEAT_TTL
    assert not (await call("list"))["agents"]
    clock[0] += agents.RETENTION
    core.agents.maintain()
    assert not (await call("list", include_ended=True))["agents"]


async def test_cut_off_sessions_are_handed_to_one_working_app_session(core, coordination, clock):
    procs = {n: n for n in range(10, 20)}
    core.agents.get_process_start = procs.get

    async def hello(session, **args):
        return await coordination("hello", client="claude", session=session, **args)

    async def prompt(session):
        result = await hello(session, state="working", app_session=f"local_{session}")
        return {row["agent_id"].split(":")[1]: row["reason"] for row in result["cut_off"]}

    for pid, name in enumerate(("limit", "killed", "closed", "idle", "ended", "back"), 10):
        await hello(name, pid=pid, repo="app", doing="Ship it")
        assert await prompt(name) == {}
    await hello("limit", state="idle", stopped="usage_limit")
    await hello("idle", state="idle")
    del procs[11], procs[13]  # Both processes die; only one was at work.
    await coordination("bye", client="claude", session="closed", cut_off=True)
    await coordination("bye", client="claude", session="ended")

    # A session the app did not start cannot message the others, so it gets no list.
    assert not (await hello("terminal", state="working"))["cut_off"]
    clock[0] += 60
    found = await prompt("back")
    assert found == {
        "limit": "usage_limit",
        "killed": "process_ended",
        "closed": "process_ended",
    }
    assert await prompt("back") == {}  # One list, one caller.
    await hello("killed", pid=17)
    assert await prompt("killed") == {}
    clock[0] += agents.WAKE_RETRY
    assert set(await prompt("back")) == {"limit", "closed"}
    clock[0] += agents.WAKE_RETRY
    assert set(await prompt("back")) == {"limit", "closed"}
    clock[0] += agents.WAKE_RETRY
    assert await prompt("back") == {}  # Nobody answered three times.
    await hello("killed", state="idle", stopped="usage_limit")
    # The limit was still on, so the earlier offers for it do not count.
    assert set(await prompt("back")) == {"limit", "killed"}
    clock[0] += agents.RETENTION
    core.agents.maintain()
    assert not core.agents.db.execute("SELECT * FROM agent_cutoffs").fetchall()


async def test_an_app_address_belongs_to_one_process(core, coordination):
    procs = {1: 1, 2: 2}
    core.agents.get_process_start = procs.get

    async def hello(session, **args):
        await coordination("hello", client="claude", session=session, **args)
        rows = (await coordination("list", client="claude"))["agents"]
        return {row["session"]: row["app_session"] for row in rows}

    await hello("app", pid=1)
    assert (await hello("app", state="working", app_session="local_a"))["app"] == "local_a"
    # A helper started inside that session inherits its environment, not its address.
    await hello("helper", pid=2)
    seen = await hello("helper", state="working", app_session="local_a")
    assert seen == {"app": "local_a", "helper": None}
    # The same process after /clear is the same app session.
    await hello("cleared", pid=1)
    assert (await hello("cleared", state="working", app_session="local_a"))["cleared"] == "local_a"


async def test_path_claims_both_directions_symlinks_and_release(
    coordination, monkeypatch, tmp_path
):
    call = coordination
    monkeypatch.setenv("HOME", str(tmp_path))
    tree = tmp_path / "source"
    tree.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(tree, target_is_directory=True)
    file = tree / "views" / "Main  View.swift"
    await call("hello", session="owner")
    await call("hello", session="other", client="claude")
    for first, second in ((tree, file), (file, tree)):
        acquired = await call("claim", session="owner", kind="worktree", target=str(first))
        assert acquired["target"] == str(first.resolve())
        blocked = await call(
            "claim",
            session="other",
            client="claude",
            kind="path",
            target=str(second),
            exclusive=True,
        )
        assert blocked["outcome"] == "blocked"
        assert blocked["conflicts"][0]["agent_id"] == "codex:owner"
        assert not (await call("list", kind="claude"))["agents"][0]["claims"]
        shared = await call(
            "claim",
            session="other",
            client="claude",
            kind="path",
            target=str(alias / second.relative_to(tree)),
        )
        assert shared["outcome"] == "ok" and shared["conflicts"] == blocked["conflicts"]
        assert (await call("release", session="other", client="claude"))["released"] == 1
        sibling = await call(
            "claim",
            session="other",
            client="claude",
            kind="path",
            target=str(tmp_path / "source-other"),
            exclusive=True,
        )
        assert sibling["conflicts"] == []
        assert (await call("release", session="other", client="claude"))["released"] == 1
        assert (await call("release", session="owner", target=str(first)))["released"] == 1

    outside = tmp_path / "escape"
    outside.symlink_to("/", target_is_directory=True)
    for target, error in (
        ("relative", "invalid_arguments"),
        (str(outside / "x"), "resource_denied"),
    ):
        result = await call("claim", session="owner", kind="path", target=target)
        assert result["error"]["code"] == error


@pytest.mark.parametrize(("kind", "target"), [("service", "backend"), ("card", "app#3")])
async def test_exact_claims_bye_and_reassignment(coordination, kind, target):
    call = coordination
    for client in ("claude", "codex"):
        await call("hello", client=client, session="worker", card="app#3")
    args = {"session": "worker", "kind": kind, "target": target, "exclusive": True}
    assert (await call("claim", client="claude", **args))["outcome"] == "ok"
    assert (await call("claim", **args))["outcome"] == "blocked"
    assert (await call("bye", client="claude", session="worker"))["outcome"] in {"ok", "done"}
    assert (await call("claim", **args))["conflicts"] == []
    assert (await call("list", card="app#3"))["summary"] == {"codex": 1}


async def test_messaging_delivery_uses_current_address_and_per_recipient_markers(coordination):
    call = coordination
    await call("hello", session="sender")
    await call("hello", session="one", repo="other", client="claude")
    await call("hello", session="two", repo="app", card="app#3")
    deliveries = [
        ("agent:claude:one", 1),
        ("card:app#3", 1),
        ("repo:app", 1),
        ("all", 3),
    ]
    ids = []
    for to, reaches in deliveries:
        sent = await call("send", session="sender", to=to, text="Hello\nfrom\x00 sender")
        assert sent["reaches"] == reaches
        ids.append(sent["id"])
    updated = await call("hello", session="one", repo="app", card="app#3", client="claude")
    assert updated["unread"] == 4
    assert updated["conflicts"] == ["codex:two"]
    first = await call("inbox", session="one", client="claude", limit=2)
    assert [m["id"] for m in first["messages"]] == ids[:2]
    assert first["truncated"] and first["limit"] == 2
    for message in first["messages"]:
        assert message["from"] == "codex:sender" and message["text"] == "Hello from sender"
    second = await call("inbox", session="two")
    assert [m["id"] for m in second["messages"]] == ids[1:]
    await call("hello", session="one", repo="other", card="", client="claude")
    third = await call("inbox", session="one", client="claude")
    assert [m["id"] for m in third["messages"]] == ids[3:]
    assert (await call("inbox", session="two"))["messages"] == []
    assert (await call("send", session="sender", to="bogus:x", text="hi"))["error"]["code"] == (
        "invalid_arguments"
    )


async def test_agent_ids_are_accepted_where_sessions_are(core, coordination):
    await coordination("hello", client="claude", session="abc")
    await coordination("hello", session="def")
    for to in ("claude:abc", "agent:abc", "abc", "agent:claude:abc"):
        # The sender may also give the ID that agents_hello returned.
        sent = await coordination("send", session="codex:def", to=to, text="Hi")
        assert sent["reaches"] == 1
    inbox = await coordination("inbox", client="claude", session="claude:abc")
    assert {row["to"] for row in inbox["messages"]} == {"agent:claude:abc"}
    refused = await core.call("codex", "agents_send", {"session": "def", "to": "abd", "text": "Hi"})
    assert refused["error"]["code"] == "invalid_arguments"
    # Another client's ID never becomes this client's identity.
    assert (await coordination("hello", session="claude:abc"))["agent_id"] == "codex:claude:abc"


async def test_message_rate_limit_retention_and_audit(core, coordination, clock):
    call = coordination
    await call("hello", session="sender", doing="Private progress")
    await call("hello", session="recipient")
    target = "agent:codex:recipient"
    for _ in range(agents.SEND_LIMIT):
        sent = await call("send", session="sender", to=target, text="Private coordination")
        assert sent["outcome"] == "ok"
    assert (await call("send", session="sender", to=target, text="Extra"))["outcome"] == "blocked"
    assert "Private coordination" not in json.dumps(core.audit.tail(35))
    assert "Private progress" not in json.dumps(core.audit.tail(35))
    first = (await call("inbox", session="recipient", limit=1))["messages"][0]["id"]
    clock[0] += agents.HOUR
    await call("hello", session="sender")
    assert (await call("send", session="sender", to=target, text="Later"))["outcome"] == "ok"
    clock[0] += agents.RETENTION - agents.HOUR
    await call("hello", session="recipient")
    inbox = await call("inbox", session="recipient")
    assert [message["text"] for message in inbox["messages"]] == ["Later"]
    assert (
        core.storage.db.execute(
            "SELECT 1 FROM agent_message_reads WHERE message_id=?", (first,)
        ).fetchone()
        is None
    )


async def test_capacity_files_only(core, config, tmp_path, monkeypatch):
    paths = {
        "leases_file": tmp_path / "leases.json",
        "jobs_dir": tmp_path / "jobs",
        "waiters_dir": tmp_path / "waiters",
        "governor_file": tmp_path / "status.json",
    }
    config_file = config.config_dir / "config.yaml"
    config_file.write_text(yaml.safe_dump({"capacity": {k: str(v) for k, v in paths.items()}}))
    core.config.capacity = Config.load().capacity
    assert core.config.capacity == paths

    def fail(*args, **kwargs):
        pytest.fail("Capacity must never inspect a process")

    monkeypatch.setattr(agents, "proc_pidinfo", fail)

    async def snapshot():
        result = await core.call("codex", "ops_capacity", {})
        assert result["outcome"] == "ok"
        return result

    empty = await snapshot()
    assert empty["pressure"] == {}
    for key in ("leases", "jobs", "waiters", "hold_and_wait"):
        assert empty[key] == []

    def write(path, obj):
        path.write_text(json.dumps(obj))

    now = datetime.now(UTC)
    write(
        paths["leases_file"],
        {
            "sim-1": {
                "owner": "Alpha",
                "name": "Phone",
                "holders": [{"pid": 801}],
                "expires": (now + timedelta(hours=1)).isoformat(),
            },
            "sim-2": {"owner": "Expired", "expires": (now - timedelta(seconds=1)).isoformat()},
            "malformed": ["ignored"],
        },
    )
    write(
        paths["governor_file"],
        {
            "level": "critical",
            "sampled_at": "today",
            "signals": {
                "load_average": [1.0, 2.0, 3.0],
                "ram_bytes": 100,
                "pid": 801,
                "swap_free_bytes": float("nan"),
            },
            "top_footprints": [{"pid": 801}],
        },
    )
    for key in ("jobs_dir", "waiters_dir"):
        paths[key].mkdir()
        (paths[key] / "malformed.json").write_text("{invalid")
        write(paths[key] / "wrong-type.json", [])
    write(
        paths["jobs_dir"] / "one.json",
        {"owner": "Beta\x00", "class": "test", "pid": 801, "identity": "process", "forced": "bad"},
    )
    write(paths["waiters_dir"] / "one.json", {"owner": "Alpha", "device": "Tablet", "pid": 801})
    write(paths["waiters_dir"] / "two.json", {"owner": "Beta", "class": "build"})
    write(paths["waiters_dir"] / "three.json", {"owner": "Expired", "class": "build"})
    data = await snapshot()
    assert data["jobs"] == [{"owner": "Beta", "class": "test"}]
    assert data["pressure"] == {
        "level": "critical",
        "sampled_at": "today",
        "signals": {"load_average": [1, 2, 3], "ram_bytes": 100},
    }
    assert {row["owner"]: row["holds"] for row in data["hold_and_wait"]} == {
        "Alpha": ["simulator Phone"],
        "Beta": ["test job"],
    }
    assert '"pid"' not in json.dumps(data) and '"holders"' not in json.dumps(data)
    for index in range(capacity.LIMIT + 1):
        write(paths["jobs_dir"] / f"job-{index}.json", {"owner": "Beta"})
    data = await snapshot()
    assert len(data["jobs"]) == capacity.LIMIT and data["truncated"]
    for index in range(capacity.LIMIT):
        write(paths["jobs_dir"] / f"job-{index}.json", {"owner": "Beta", "class": "🟢" * 200})
        write(paths["waiters_dir"] / f"wait-{index}.json", {"owner": "Beta"})
    data = await snapshot()
    assert len(json.dumps(data)) < core.registry.capabilities["ops_capacity"].max_result_chars
    assert data["truncated"]
    paths["governor_file"].write_text("garbled")
    paths["leases_file"].write_text('["invalid"]')
    data = await snapshot()
    assert data["pressure"] == {} and data["leases"] == []
