"""Errors that name the fix, waits that end, and a change feed that replaces polling."""

import argparse
import asyncio
import gzip
import json
from datetime import date

import pytest
from aiohttp.test_utils import TestClient, TestServer

from switchboard import wait as waiting
from switchboard.changes import Changes
from switchboard.core import Core
from switchboard.errors import CapabilityError
from switchboard.names import known_name
from switchboard.protocol import Protocol
from switchboard.schema import drop_undeclared, obj, validate
from switchboard.server import create_app

SCHEMA = obj(
    {
        "title": {"type": "string", "minLength": 1, "maxLength": 5},
        "column": {"type": "string", "enum": ["Ideas", "Done"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "steps": {"type": "array", "maxItems": 1, "items": obj({"label": {"type": "string"}})},
    },
    ("title",),
)


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ({}, "arguments: missing required title"),
        ({"title": "a", "colum": "Done"}, "unknown field colum; did you mean column?"),
        ({"title": "a", "column": "done"}, "arguments.column: must be one of Ideas, Done"),
        ({"title": "a", "limit": 100}, "arguments.limit: must be from 1 to 50"),
        ({"title": "a", "limit": "5"}, "arguments.limit: must be integer"),
        ({"title": "private words"}, "arguments.title: is 13 characters, limit 5"),
        ({"title": "a", "steps": [{}, {}]}, "arguments.steps: has 2 items, allowed 0 to 1"),
        ({"title": "a", "steps": [{"x": 1}]}, "arguments.steps[]: unknown field x"),
    ],
)
def test_argument_errors_name_the_field_and_rule_but_not_the_value(value, says):
    with pytest.raises(CapabilityError) as caught:
        validate(value, SCHEMA)
    assert says in str(caught.value)
    assert "private" not in str(caught.value)


def test_unusual_field_names_are_not_repeated():
    with pytest.raises(CapabilityError) as caught:
        validate({"title": "a", "my secret sentence": 1}, SCHEMA)
    assert "secret sentence" not in str(caught.value)


def test_undeclared_output_fields_are_dropped_at_any_depth():
    value = {"title": "a", "extra": 1, "steps": [{"label": "b", "path": "/private"}]}
    assert drop_undeclared(value, SCHEMA) == ["result.extra", "result.steps[].path"]
    assert value == {"title": "a", "steps": [{"label": "b"}]}


async def test_one_stray_field_no_longer_costs_the_whole_answer(core, monkeypatch):
    seen = []
    monkeypatch.setattr(Core, "report_undeclared", lambda self, name, paths: seen.extend(paths))
    capability = core.registry.capabilities["jobs_list"]

    async def handler(core, client, args):
        return {"status": "ok", "jobs": [], "limit": 20, "stray": "x"}

    object.__setattr__(capability, "handler", handler)
    result = await core.call("dot", "jobs_list", {})
    assert result["outcome"] == "ok" and "stray" not in result
    assert seen == ["result.stray"]


async def test_doctor_answer_fits_its_schema_with_every_alert_channel(core, monkeypatch):
    from switchboard.alerts import AlertDelivery

    channels = {name: {"status": "ok", "reason": "valid"} for name in ("ntfy", "email", "webhook")}
    monkeypatch.setattr(AlertDelivery, "config_status", lambda self: channels)
    result = await core.call("owner", "ops_switchboard_status", {})
    assert "error" not in result
    assert result["checks"]["alerts_webhook"]["status"] == "ok"


async def test_tool_listing_has_no_output_schema_for_clients_to_cache(core):
    reply = await Protocol(core).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, "dot"
    )
    assert reply["result"]["tools"]
    assert not any("outputSchema" in tool for tool in reply["result"]["tools"])
    assert all("outputSchema" in tool for tool in core.registry.manifest())


def test_known_name_forgives_spelling_and_lists_the_closest():
    names = {"media_api", "Homebridge (Pi)", "cortex"}
    assert known_name("Media API", names, "probe") == "media_api"
    assert known_name("homebridge-pi", names, "probe") == "Homebridge (Pi)"
    with pytest.raises(CapabilityError, match="Unknown probe. Closest: cortex"):
        known_name("cortx", names, "probe")
    with pytest.raises(CapabilityError, match="Configured: Homebridge"):
        known_name("zzz", names, "probe")


async def test_jobs_get_waits_for_the_end_and_checks_ownership_first(core):
    release = asyncio.Event()

    async def work(job_id):
        await release.wait()
        return {"answer": 42}

    job_id = core.jobs.submit("test.work", "dot", work)["job_id"]
    early = await core.call("dot", "jobs_get", {"job_id": job_id, "wait_s": 0})
    assert early["status"] in {"queued", "running"}
    pending = asyncio.create_task(core.call("dot", "jobs_get", {"job_id": job_id, "wait_s": 50}))
    await asyncio.sleep(0)
    assert not pending.done()
    denied = await core.call("claude", "jobs_get", {"job_id": job_id, "wait_s": 50})
    assert denied["error"]["code"] == "job_not_found"
    release.set()
    assert (await asyncio.wait_for(pending, 2))["result"] == {"answer": 42}


@pytest.mark.parametrize(("asked", "sent"), [(None, 50), (600, 50), (30, 30)])
async def test_mcp_ci_wait_answers_before_the_client_gives_up(core, monkeypatch, asked, sent):
    calls = []

    async def call(client, name, arguments, ctx=None):
        calls.append(arguments)
        return {"status": "ok"}

    monkeypatch.setattr(core, "call", call)
    arguments = {"repo": "a", **({"timeout_s": asked} if asked else {})}
    await Protocol(core).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "git_ci_wait", "arguments": arguments},
        },
        "dot",
    )
    assert calls == [{"repo": "a", "timeout_s": sent}]


def job(status, outcome=None):
    return {"status": status, "result": {"status": outcome} if outcome else None}


def ci(state, timed_out=False):
    return {"timed_out": timed_out, "state": state}


def ask(state):
    return {"timed_out": state == "open", "ask": {"state": state}}


GONE = {"status": "error", "error": {"code": "job_not_found", "retryable": False}}


@pytest.mark.parametrize(
    ("kind", "answers", "code"),
    [
        ("land", [job("running"), job("succeeded", "merged")], 0),
        ("land", [job("succeeded", "ci_failed")], 1),
        ("job", [job("failed")], 1),
        ("ci", [ci("pending", timed_out=True), ci("success")], 0),
        ("ci", [ci("failure")], 1),
        ("ask", [ask("open"), ask("answered")], 0),
        ("ask", [ask("withdrawn")], 1),
        ("job", [TimeoutError(), job("succeeded")], 0),
        ("job", [GONE], 1),
        ("job", [job("running")] * 100, 75),
    ],
)
async def test_sb_wait_ends_with_an_exit_code_that_tells_the_truth(kind, answers, code):
    now, starts = [0.0], []
    answers = list(answers)

    async def call(name, arguments):
        if name == "git_pr_land":
            starts.append(arguments)
            if len(starts) == 1:
                return {"status": "error", "error": {"code": "backend_down", "retryable": True}}
            if len(starts) == 2:
                raise TimeoutError
            return {"status": "queued", "job_id": "job_1"}
        now[0] += 10
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(seconds):
        now[0] += seconds

    args = argparse.Namespace(
        kind=kind, repo="a", number=1, ref="#1", job_id="job_1", ask_id="ask_1", timeout=300
    )
    result = await waiting.wait(args, call, clock=lambda: now[0], sleep=sleep)
    assert result[0] == code
    assert len(starts) == (3 if kind == "land" else 0)  # A stalled start is tried again.


async def test_change_feed_answers_on_a_change_and_reveals_only_versions(core, monkeypatch):
    monkeypatch.setattr(core.policy, "allowed", lambda client, cap: True)
    first = await core.changes.wait("owner", "", 0)
    pending = asyncio.create_task(core.changes.wait("owner", first["cursor"], 25))
    await asyncio.sleep(0)
    assert not pending.done()
    core.changes.bump("duet")
    second = await asyncio.wait_for(pending, 2)
    assert second["topics"]["duet"] != first["topics"]["duet"]
    assert second["topics"]["home_variables"] == first["topics"]["home_variables"]
    # A restart starts a new epoch, so an old cursor or version never looks current.
    assert Changes(core).state("owner")["topics"]["duet"] != first["topics"]["duet"]


async def test_change_feed_follows_policy_and_lets_go_at_shutdown(core, monkeypatch):
    monkeypatch.setattr(core.policy, "allowed", lambda client, cap: cap.name == "duet_todos")
    state = await core.changes.wait("dot", "", 0)
    assert set(state["topics"]) == {"duet"}
    with pytest.raises(CapabilityError):
        await core.changes.wait("nobody", "", 0)
    pending = asyncio.create_task(core.changes.wait("dot", state["cursor"], 25))
    await asyncio.sleep(0)
    core.changes.close()
    await asyncio.wait_for(pending, 2)


async def test_change_feed_route_needs_a_token_and_writes_no_audit_row(core):
    token = (core.config.token_dir / "dot.token").read_text().strip()
    async with TestClient(TestServer(create_app(core))) as client:
        headers = {"Host": "127.0.0.1"}
        assert (await client.get("/v1/changes", headers=headers)).status == 401
        before = core.audit.tail(1)[-1]["id"]
        headers["Authorization"] = "Bearer " + token
        reply = await client.get("/v1/changes?wait_s=0", headers=headers)
        assert reply.status == 200 and "cursor" in json.loads(await reply.text())
        assert core.audit.tail(1)[-1]["id"] == before
        assert (await client.get("/v1/changes?wait_s=x", headers=headers)).status == 400


@pytest.mark.parametrize(
    ("capability", "topic"),
    [("duet_add", "duet"), ("board_move", "board"), ("vacuum_clean", "vacuum")],
)
async def test_writes_move_their_topic_only(core, capability, topic):
    before = dict(core.changes.versions)
    core.changes.wrote(capability)
    moved = {name for name, version in core.changes.versions.items() if version != before[name]}
    assert moved == {topic}


async def test_services_topic_moves_on_a_status_change_not_on_latency(core, monkeypatch):
    core.config.probes = [{"name": "web"}]
    row = {"name": "web", "group": "apps", "status": "up", "latency_ms": 5}

    async def probe(_):
        return dict(row)

    monkeypatch.setattr(core.probes, "bounded_probe", probe)
    await core.probes.run()
    before = core.changes.versions["services"]
    row["latency_ms"] = 9
    await core.probes.run()
    assert core.changes.versions["services"] == before
    row["status"] = "down"
    await core.probes.run()
    assert core.changes.versions["services"] == before + 1


def test_finished_audit_days_are_compressed_oldest_first(config, fake_backends):
    core = Core(config)  # Not started: its housekeeping thread compresses these files too.
    folder = core.config.log_dir
    for day in ("2026-11-01", "2026-11-02", "2026-12-23"):
        path = folder / f"audit-{day}.jsonl"
        path.write_text(day * 1000)
        path.chmod(0o600)
    today = date(2026, 12, 24)
    first = core.audit.compress_oldest(today)
    assert first.name == "audit-2026-11-01.jsonl.gz"
    assert first.stat().st_mode & 0o777 == 0o600
    assert gzip.decompress(first.read_bytes()).decode() == "2026-11-01" * 1000
    assert not (folder / "audit-2026-11-01.jsonl").exists()
    assert core.audit.compress_oldest(today).name == "audit-2026-11-02.jsonl.gz"
    assert core.audit.compress_oldest(today) is None  # Yesterday stays readable.
    core.audit.prune_files(date(2027, 5, 1))
    assert not (folder / "audit-2026-11-01.jsonl.gz").exists()


def test_a_restart_does_not_wait_for_calls_that_only_wait(core, monkeypatch):
    from switchboard import runtime

    options = {}
    monkeypatch.setattr(runtime.web, "run_app", lambda app, **kwargs: options.update(kwargs))
    runtime.serve(core)
    assert options["shutdown_timeout"] <= 5 and options["host"] == "127.0.0.1"
