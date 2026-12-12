"""Regression cases for the engine gaps review, with fake HomeRelay and an injected clock."""

import asyncio
import json
import sqlite3
from datetime import date, datetime

import pytest

from switchboard.alerts import AlertDelivery
from switchboard.ask_actions import apply_action, validate_action
from switchboard.routines.home_issues import SCAN_S
from switchboard.routines.journal import REPLAY_ACTOR
from switchboard.routines.model import parse_model

from .conftest import change_policy
from .test_house import ZONE, at, home, house, reach, restart, sensor
from .test_routine_gaps import REPLAY_MODEL, replay_day, run, start_vacation, workflow
from .test_routines import activate, until

FIXTURES = (home, house)


@pytest.mark.parametrize("legacy", [False, True])
async def test_breaker_hash_cannot_self_activate_after_reproposal(house, legacy, monkeypatch):
    core, _, _ = house
    eng = core.routines
    original = workflow("- stop")
    first = await activate(core, original)
    version = eng.store.version(hashed=first["hash"])
    if legacy:
        eng.store.set_status("home.gaps", "disabled", "5 failed runs in a row")
    else:
        eng.store.disable_version(version, "breaker", "test-disable", "5 failed runs in a row")
    await activate(core, workflow("- notify: replacement"))
    change_policy(
        core.config,
        lambda policy: policy["clients"]["claude"]["scopes"].append("routines:activate"),
    )
    filed = []

    async def add(*args):
        return {"card": "switchboard#1"}

    async def ask(client, request, routine_snapshot=None):
        filed.append(validate_action(core, request["action"], routine_snapshot=routine_snapshot))
        return {"ask": {"id": "ask_0123456789abcdef"}}

    monkeypatch.setattr(core.board, "add", add)
    monkeypatch.setattr(core.board, "ask", ask)
    await core.call("claude", "routines_propose", {"yaml": original})
    args = {key: first[key] for key in ("routine", "hash")}
    assert (await core.call("claude", "routines_activate", args))["status"] == "owner_required"
    assert (
        filed and (await apply_action(core, "ask_test_breaker", filed[-1]))["result"] == "applied"
    )
    assert eng.store.version(hashed=first["hash"])["status"] == "active"
    disabled = await core.call(
        "claude", "routines_disable", {"routine": "home.gaps", "reason": "Confirmed working"}
    )
    assert disabled["status"] == "disabled"
    assert (await core.call("claude", "routines_enable", args))["status"] == "approved"


async def replay_on(core, clock, *, time="19:00"):
    eng = core.routines
    replay_day(eng, "2026-11-30", time=time)
    await start_vacation(core, clock, REPLAY_MODEL.replace("jitter: 15m", "jitter: 0s"))
    actions = eng.replay.preview(date(2026, 12, 7))["actions"]
    clock.now = actions[0]["at"] - 1
    await eng.replay.tick()
    clock.advance(1)
    return eng, actions


async def test_replay_final_off_due_at_one_survives_late_tick(house):
    core, fake, clock = house
    eng, actions = await replay_on(core, clock, time="23:59")
    await eng.replay.tick()
    final = actions[-1]
    with eng.store.db:
        row = eng.replay.active()
        plan = json.loads(row["plan"])
        plan["actions"][-1]["at"] = at("2026-12-08", "01:00")
        eng.store.db.execute(
            "UPDATE home_replay_days SET plan=? WHERE day=?", (json.dumps(plan), row["day"])
        )
    final["at"] = at("2026-12-08", "01:00")
    clock.now = final["at"] + 0.25
    await eng.replay.tick()
    assert [write[2]["value"] for write in fake.writes] == [True, False]


@pytest.mark.parametrize("verified", [False, True])
async def test_replay_persists_prewrite_intent_before_backend_applies(house, monkeypatch, verified):
    core, fake, clock = house
    eng, actions = await replay_on(core, clock)
    request = core.backends.request
    applied = asyncio.Event()

    async def crash_after_write(backend, path, **kwargs):
        result = await request(backend, path, **kwargs)
        if kwargs.get("payload") == {"value": True}:
            applied.set()
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(core.backends, "request", crash_after_write)
    eng.replay.schedule()
    await asyncio.wait_for(applied.wait(), 5)
    tables = {row[0] for row in eng.store.db.execute("SELECT name FROM sqlite_master")}
    assert "home_replay_intents" in tables
    intent = eng.store.db.execute("SELECT * FROM home_replay_intents").fetchone()
    assert intent["accessory_id"] == "k-main"
    assert json.loads(intent["before"])["main-on"] is False
    if verified:
        seq = fake.push(
            "main-on",
            True,
            origin="write",
            cause=REPLAY_ACTOR,
            ts=datetime.fromtimestamp(clock(), ZONE).isoformat(),
        )
        await until(lambda: eng.event_cursor() == seq)
    await eng.close()
    monkeypatch.setattr(core.backends, "request", request)
    clock.advance(180)
    eng = await restart(core, clock)
    if verified:
        assert eng.replay.awaiting_history
        fake.heartbeat()
        await until(lambda: not eng.replay.awaiting_history)
    clock.now = actions[-1]["at"]
    await eng.replay.tick()
    assert [write[2]["value"] for write in fake.writes] == ([True, False] if verified else [True])


async def test_relative_ack_ignores_old_poll_and_reachability_needs_reading(house):
    core, fake, clock = house
    dev = fake.row("k-sink")["services"][0]["characteristics"]
    dev[1].update(value=40, min=0, max=100, step=1)
    eng = core.routines
    await eng.refresh_index()
    await activate(core, workflow("- home.set: {device: Kitchen/Sink bulb, brightness: {by: 10}}"))
    stale = datetime.fromtimestamp(clock() - 2, ZONE).isoformat()
    await run(core)
    await eng.on_event(
        {
            "type": "characteristic",
            "characteristicId": "sink-bri",
            "value": 40,
            "origin": "poll",
            "ts": stale,
        },
        seq=1,
    )
    await run(core)
    assert [write[2]["value"] for write in fake.writes] == [50, 60]
    await reach(core, fake, "k-sink", False)
    await reach(core, fake, "k-sink", True)
    refused = await run(core)
    assert eng.store.run(refused)["status"] == "failed"
    await sensor(core, fake, "sink-bri", 65)
    await run(core)
    assert fake.writes[-1][2]["value"] == 75


async def test_newer_write_waits_for_dispatched_cleanup_on_same_device(house, monkeypatch):
    core, fake, _ = house
    await sensor(core, fake, "main-on", None)
    eng = core.routines
    await activate(
        core,
        workflow(
            "- home.set: {device: Kitchen/Main light, toggle: true}\n"
            "- home.set: {device: Kitchen/Sink bulb, on: true}",
            "mode: parallel\non_error:\n  steps:\n"
            "    - home.set: {device: Kitchen/Sink bulb, on: false}",
        ),
    )
    accepted, release = asyncio.Event(), asyncio.Event()
    request = core.backends.request
    issued = []

    async def slow(backend, path, **kwargs):
        if kwargs.get("payload") == {"on": False} and path.endswith("k-sink"):

            async def finish():
                accepted.set()
                await release.wait()
                return await request(backend, path, **kwargs)

            task = asyncio.create_task(finish())
            issued.append(task)
            return await asyncio.shield(task)
        return await request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", slow)
    a = await run(core, finish=False)
    await asyncio.wait_for(accepted.wait(), 5)
    try:
        await sensor(core, fake, "main-on", False)
        b = await run(core, finish=False)
        await until(lambda: any(w[1] == "main-on" for w in fake.writes))
        await asyncio.sleep(0.05)
        assert not [w for w in fake.writes if w[1] == "k-sink"]
    finally:
        release.set()
        await asyncio.gather(*issued)
    await until(lambda: eng.store.run(b)["status"] == "succeeded")
    assert [w[2]["on"] for w in fake.writes if w[1] == "k-sink"] == [False, True]
    assert eng.store.step(a, "on_error")["status"] == "skipped"


@pytest.mark.parametrize("startup", [False, True])
async def test_reactivating_hash_does_not_revive_old_run(house, startup):
    core, _, clock = house
    eng = core.routines
    original = workflow("- wait: 45m\n- home.set: {device: Kitchen/Main light, on: true}")
    first = await activate(core, original)
    run_id = await run(core, finish=False)
    await until(lambda: eng.store.step(run_id, "0") is not None)
    if startup:
        await eng.close()
        second = eng.store.add_version("home.gaps", "", {}, (), "claude", "replacement")
        assert second["status"] == "proposed"
        eng.store.approve("replacement", "owner")
        eng.store.approve(first["hash"], "owner")
        eng = await restart(core, clock)
    else:
        await activate(core, workflow("- stop"))
        assert (await activate(core, original))["hash"] == first["hash"]
    await until(lambda: eng.store.run(run_id)["status"] not in ("running", "waiting"))


@pytest.mark.parametrize("replacement", ["accessory", "characteristic", "scene"])
async def test_owner_tap_is_bound_to_exact_home_targets(house, replacement):
    core, fake, _ = house
    steps = (
        "- home.scene: Movie"
        if replacement == "scene"
        else "- home.set: {device: Kitchen/Sink bulb, brightness: 23}"
    )
    proposal = await core.call("claude", "routines_propose", {"yaml": workflow(steps)})
    action = validate_action(
        core, {"type": "approve_routine", "routine": "home.gaps", "hash": proposal["hash"]}
    )
    if replacement == "scene":
        fake.scenes[0]["id"] = "new-movie-id"
    elif replacement == "characteristic":
        fake.row("k-sink")["services"][0]["characteristics"][1]["id"] = "new-brightness"
    else:
        fake.row("k-sink")["id"] = "new-k-sink"
    assert (await apply_action(core, "ask_test_replaced_target", action))["result"] == "failed"


async def test_replay_stream_gap_revokes_cleanup_ownership_even_if_state_matches(house):
    core, fake, clock = house
    eng, actions = await replay_on(core, clock)
    await eng.replay.tick()
    await eng.on_frame({"event": "gap"}, {"type": "gap", "reason": "lost"})
    clock.now = actions[-1]["at"]
    await eng.replay.tick()
    assert [w[2]["value"] for w in fake.writes] == [True]


@pytest.mark.parametrize("newer_run", [False, True])
async def test_interrupted_nonrepeatable_cleanup_stays_indeterminate(house, newer_run):
    core, _, clock = house
    eng = core.routines
    proposal = await activate(core, workflow("- stop", "on_error: {steps: [stop]}"))
    version = eng.store.version(hashed=proposal["hash"])
    saved = eng.journal_run(version, {"kind": "manual"}, None, 0)
    run_id = saved["run_id"]
    eng.store.start_step(
        run_id,
        "on_error",
        "on_error",
        {
            "status": "failed",
            "reason": "test failure",
            "step": "0",
            "cleanup_deadline": clock() + 2,
        },
    )
    eng.store.start_step(run_id, "on_error.0", "call", {"nonrepeatable": True})
    if newer_run:
        newer = eng.journal_run(version, {"kind": "manual"}, None, 0)
        eng.finish_run(newer["run_id"], "succeeded")
    else:
        clock.advance(3)
    eng = await restart(core, clock)
    await until(lambda: eng.store.run(run_id)["status"] not in ("running", "waiting"))
    assert eng.store.run(run_id)["status"] == "indeterminate"


async def test_digest_send_crash_is_uncertain_and_visible_without_resend(house, monkeypatch):
    core, _, clock = house
    clock.now = at("2026-12-07", "20:00")
    eng = core.routines
    sends = []

    async def crash(channel, payload):
        sends.append((channel, payload["title"]))
        raise asyncio.CancelledError

    async def send(channel, payload):
        sends.append((channel, payload["title"]))

    monkeypatch.setattr(AlertDelivery, "channels", lambda _: ["ntfy"])
    monkeypatch.setattr(AlertDelivery, "send", lambda _, *args: crash(*args))
    eng.notify("digest-test", "Reminder", "Check")
    eng.notifications.tick()
    with pytest.raises(asyncio.CancelledError):
        await core.alerts.deliver_due(now=clock())
    worker = AlertDelivery(core.config, core.storage)
    monkeypatch.setattr(worker, "send", send)
    await worker.deliver_due(now=clock())
    assert sends == [("ntfy", "Home digest")]
    preview = await core.call("claude", "home_digest_preview", {})
    assert preview["uncertain_deliveries"][0]["channel"] == "ntfy"


async def test_explicit_notify_persistence_failure_fails_step(house, monkeypatch):
    core, _, _ = house
    eng = core.routines
    await activate(core, workflow("- notify: {title: Urgent, message: Check, tier: urgent}"))

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("fake insert fault")

    monkeypatch.setattr(eng.notifications, "add", unavailable)
    run_id = await run(core)
    assert eng.store.step(run_id, "0")["status"] == "failed"
    assert eng.store.run(run_id)["status"] == "failed"


async def test_resolved_key_cancels_already_queued_deferred_notice(house, monkeypatch):
    core, _, clock = house
    eng = core.routines
    clock.now = at("2026-12-07", "23:30")
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])
    sent = []

    async def send(channel, payload):
        sent.append(payload)

    monkeypatch.setattr(core.alerts, "send", send)
    eng.notify("condition-1", "Held until morning", "Issue", group="condition", tier="normal")
    clock.now = at("2026-12-08", "07:00")
    eng.notifications.tick()
    assert eng.store.db.execute("SELECT id FROM alert_outbox").fetchone()
    eng.notifications.resolve("condition")
    await core.alerts.deliver_due(now=clock())
    assert not sent


async def test_replay_runs_normal_lag_but_skips_writes_during_long_outage(house):
    core, fake, clock = house
    eng = core.routines
    replay_day(eng, "2026-11-30", time="19:01", field="on", value=False)
    eng, actions = await replay_on(core, clock)
    clock.advance(7)
    await eng.replay.tick()
    assert [write[2]["value"] for write in fake.writes] == [True]
    clock.now = actions[1]["at"] + 180
    await eng.replay.tick()
    assert [write[2]["value"] for write in fake.writes] == [True]
    assert (
        eng.store.db.execute(
            "SELECT next_action FROM home_replay_days WHERE day='2026-12-07'"
        ).fetchone()[0]
        == 2
    )


async def test_replay_dispatches_both_days_in_order_across_midnight(house):
    core, fake, clock = house
    eng = core.routines
    replay_day(eng, "2026-12-01", time="00:05", aid="k-sink")
    eng, actions = await replay_on(core, clock, time="23:59")
    await eng.replay.tick()
    today = eng.replay.preview(date(2026, 12, 8))["actions"]
    clock.now = at("2026-12-08", "00:00")
    await eng.replay.tick()
    early = today[0]["at"]
    late = actions[-1]["at"]
    assert early < late
    for when in (early - 1, early, late - 1, late):
        if when >= clock():
            clock.now = when
            await eng.replay.tick()
    assert [(w[1], w[2]["value"]) for w in fake.writes][:3] == [
        ("main-on", True),
        ("sink-on", True),
        ("main-on", False),
    ]


async def test_replay_dst_collision_keeps_jitter_bound_and_journals_skipped_session(house):
    core, _, clock = house
    eng = core.routines
    clock.now = at("2026-11-08", "00:00")
    model = REPLAY_MODEL.replace("jitter: 15m", "jitter: 0s")
    eng.house.load(parse_model(model), eng.house_index)
    source = "2026-11-01"
    replay_day(eng, source, time="01:30")
    replay_day(eng, source, time="01:45", value=False)
    with eng.store.db:
        for time, value in (("01:30", True), ("01:45", False)):
            eng.journal.record(
                "device",
                at=at(source, time, fold=1),
                room="Kitchen",
                category="lightbulb",
                actor="outside",
                accessory_id="k-main",
                characteristic="on",
                to=value,
                context={"person_home": "home", "house_mode": "Home"},
            )
    day = date(2026, 11, 8)
    plan = eng.replay.preview(day)
    assert [w["at"] for w in plan["actions"] if w["value"]] == [at("2026-11-08", "01:30")]
    eng.replay.start(day, {"hash": "fake-version"}, clock())
    assert eng.store.db.execute(
        "SELECT 1 FROM home_journal WHERE kind='replay' AND data LIKE '%session_conflict%'"
    ).fetchone()


async def test_routine_failure_records_issue_and_single_digest_notice(house):
    core, fake, clock = house
    eng = core.routines
    await sensor(core, fake, "main-on", None)
    await activate(core, workflow("- home.set: {device: Kitchen/Main light, toggle: true}"))
    await run(core)
    clock.advance(SCAN_S + 1)
    eng.issues.scan(eng.index, live=True)
    assert eng.store.db.execute("SELECT 1 FROM home_issues WHERE kind='routine_failed'").fetchone()
    assert eng.store.db.execute("SELECT COUNT(*) FROM home_notifications").fetchone()[0] == 1
