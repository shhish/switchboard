"""Workflow language, delivery and replay through fake HomeRelay and an injected clock."""

import asyncio
from datetime import date, datetime, timedelta
from textwrap import indent

import pytest

from switchboard.ask_actions import apply_action, validate_action
from switchboard.execution import ROUTINE_CAUSE
from switchboard.routines.journal import REPLAY_ACTOR
from switchboard.routines.language import RoutineError, parse
from switchboard.routines.model import parse_model
from switchboard.routines.risk import assess_risk
from switchboard.routines.sun import next_event

from .conftest import change_policy
from .test_house import (
    LOCATION,
    MODEL,
    ZONE,
    activate_model,
    at,
    home,
    house,
    restart,
    sensor,
    set_variable,
)
from .test_routines import activate, char, until

FIXTURES = (home, house)


def workflow(steps, options="", name="home.gaps"):
    return f"routine: {name}\ntriggers: [manual]\n{options}\nsteps:\n{indent(steps, '  ')}"


@pytest.mark.parametrize(
    ("step", "options", "problem"),
    [
        ("- home.set: {device: Hall/Ceiling, toggle: false}", "", "toggle"),
        ("- home.set: {device: Hall/Ceiling, toggle: true, on: true}", "", "toggle"),
        ("- home.set: {device: Hall/Ceiling, brightness: {by: nope}}", "", "finite by"),
        ("- home.set: {device: Hall/Ceiling, hue: {by: 20}}", "", "supported field"),
        ("- choose: [{steps: [stop]}]", "", "when"),
        ("- wait_until: {time: '25:04', timeout: 5m}", "", "timeout"),
        ("- wait_until: {sun: noon, days: [none]}", "", "sunrise"),
        ("- repeat: {while: {trigger: a}, until: {trigger: b}}\n  steps: [break]", "", "one of"),
        ("- repeat: {max: 1001, count: 1}\n  steps: [break]", "", "1 to 1000"),
        ("- break", "", "only valid inside repeat"),
        ("- notify: OK\n  continue_on_error: sure", "", "continue_on_error"),
        ("- stop", "max_runtime: 8d", "max_runtime"),
        ("- stop", "on_error: {notify: yes, steps: [break]}", "only valid inside repeat"),
        ("- notify: {message: hi, tier: critical}", "", "tier"),
        ("- notify: {message: hi, cooldown: 1h}", "", "requires a key"),
    ],
)
def test_parser_errors(step, options, problem):
    with pytest.raises(RoutineError, match=problem):
        parse(workflow(step, options))


def test_parser_collects_errors_in_nested_and_cleanup_steps():
    with pytest.raises(RoutineError) as invalid:
        parse(
            workflow(
                "- choose: [{when: {trigger: yes}, steps: [break]}]\n"
                "- wait_until: {time: '99:00', timeout: 1m}",
                "max_runtime: 8d\non_error: {notify: incorrect, steps: [break]}",
            )
        )
    assert len(invalid.value.problems) >= 6
    assert (
        parse(workflow("- repeat: {while: {trigger: a}, steps: [break]}"))["steps"][0]["count"]
        == 100
    )


async def run(core, routine="home.gaps", *, finish=True):
    result = await core.call("claude", "routines_run", {"routine": routine})
    assert result["status"] == "running", result
    run_id = result["run_id"]
    if finish:
        await until(lambda: core.routines.store.run(run_id)["status"] not in ("running", "waiting"))
    return run_id


@pytest.mark.parametrize(
    ("states", "target", "expected"),
    [
        ((False, False), "Kitchen/Main light", [("main-on", True)]),
        ((True, False), "{room: Kitchen, type: light}", [("main-on", False), ("sink-on", False)]),
        ((False, False), "{room: Kitchen, type: light}", [("main-on", True), ("sink-on", True)]),
        ((False, None), "{room: Kitchen, type: light}", []),
    ],
)
async def test_toggle_live_state(house, states, target, expected):
    core, fake, _ = house
    await sensor(core, fake, "main-on", states[0])
    await sensor(core, fake, "sink-on", states[1])
    source = workflow(f"- home.set: {{device: {target}, toggle: true}}")
    await activate(core, source)
    run_id = await run(core)
    assert [(row[1], row[2]["value"]) for row in fake.writes] == expected
    saved = core.routines.store.run(run_id)
    assert saved["status"] == ("succeeded" if expected else "failed")
    if not expected:
        assert "unknown on state" in saved["error"]


async def test_relative_values_clamp_per_device_and_fail_when_unknown(house):
    core, fake, _ = house
    fake.row("k-main")["services"][0]["characteristics"].append(
        {**char("main-bri", "brightness", 92, True), "min": 0, "max": 100}
    )
    fake.row("k-sink")["services"][0]["characteristics"][-1].update(min=10, max=80, value=60)
    await core.routines.refresh_index()
    source = workflow("- home.set: {device: {room: Kitchen, type: light}, brightness: {by: 20}}")
    proposal = await activate(core, source)
    assert proposal["risk"]["level"] == "low"
    run_id = await run(core)
    assert core.routines.store.run(run_id)["status"] == "succeeded"
    assert [(w[1], w[2]["value"]) for w in fake.writes] == [("main-bri", 100), ("sink-bri", 80)]
    await sensor(core, fake, "sink-bri", None)
    run_id = await run(core)
    assert "unknown brightness state" in core.routines.store.run(run_id)["error"]
    assert len(fake.writes) == 2


@pytest.mark.parametrize("overdue", [False, True])
async def test_relative_and_toggle_are_indeterminate_if_interrupted(house, overdue):
    core, fake, clock = house
    proposal = await activate(
        core,
        workflow(
            "- home.set: {device: Kitchen/Main light, toggle: true}",
            "max_runtime: 30s" if overdue else "",
        ),
    )
    engine = core.routines
    engine.store.add_run("interrupted", proposal["routine"], proposal["hash"], {}, 0, None, None)
    engine.store.start_step("interrupted", "0", "home.set", {"nonrepeatable": True})
    if overdue:
        clock.advance(31)
    fresh = await restart(core, clock)
    await until(lambda: fresh.store.run("interrupted")["status"] == "indeterminate")
    assert not fake.writes


@pytest.mark.parametrize(("is_value", "expected"), [("clear", 1), ("detected", "otherwise")])
async def test_choose_runs_first_matching_branch_and_journals_it(house, is_value, expected):
    core, fake, _ = house
    await activate(
        core,
        workflow(
            "- choose:\n"
            "    - when: {trigger: never}\n"
            "      steps: [stop]\n"
            f"    - when: {{device: Kitchen/Motion, is: {is_value}}}\n"
            "      steps: [{home.set: {device: Kitchen/Main light, on: true}}]\n"
            "  otherwise: [{home.set: {device: Kitchen/Main light, on: false}}]"
        ),
    )
    run_id = await run(core)
    assert core.routines.store.step(run_id, "0")["output"]["branch"] == expected
    assert fake.writes[0][2]["on"] is (expected == 1)


async def test_resumes_an_if_left_started_by_previous_engine(house):
    core, fake, clock = house
    proposal = await activate(
        core,
        workflow(
            "- if: {device: Kitchen/Motion, is: clear}\n"
            "  then: [{home.set: {device: Kitchen/Main light, on: true}}]"
        ),
    )
    store = core.routines.store
    store.add_run("legacy-if", proposal["routine"], proposal["hash"], {}, 0, None, None)
    store.start_step("legacy-if", "0", "if")
    fresh = await restart(core, clock)
    await until(lambda: fresh.store.run("legacy-if")["status"] == "succeeded")
    assert fresh.store.step("legacy-if", "0")["output"]["branch"] == "then"
    assert [w[2] for w in fake.writes] == [{"on": True}]


@pytest.mark.parametrize(
    ("target", "day", "hour", "expected"),
    [
        ("{time: '02:30', days: [sun]}", "2026-03-08", "01:50", "03:30"),
        ("{time: '01:30', days: [sun]}", "2026-11-01", "00:50", "01:30"),
        ("{sun: sunrise, offset: -15m30s, days: [sun]}", "2026-03-08", "01:50", None),
    ],
)
async def test_wait_clock_and_sun_keep_the_dst_deadline_on_restart(
    house, target, day, hour, expected
):
    core, fake, clock = house
    clock.now = at(day, hour)
    await activate(
        core,
        workflow(f"- wait_until: {target}\n- home.set: {{device: Kitchen/Main light, on: true}}"),
    )
    run_id = await run(core, finish=False)
    await until(lambda: (core.routines.store.step(run_id, "0") or {}).get("wake_at"))
    deadline = core.routines.store.step(run_id, "0")["wake_at"]
    if expected:
        assert deadline == at(day, expected)
    else:
        hit = next_event("sunrise", datetime.fromtimestamp(clock.now, ZONE), *LOCATION, ZONE, -15.5)
        assert abs(deadline - hit.timestamp()) < 0.001
    await core.routines.close()
    clock.now = deadline + 1
    fresh = await restart(core, clock)
    await until(lambda: fresh.store.run(run_id)["status"] == "succeeded")
    assert fresh.store.step(run_id, "0")["wake_at"] == deadline
    assert fake.writes[0][2] == {"on": True}


async def test_guarded_repeats_break_innermost_and_cap(house):
    core, _, _ = house
    await activate(
        core,
        workflow(
            "- repeat: {while: {device: Kitchen/Motion, is: clear}, max: 2}\n"
            "  steps:\n"
            "    - repeat: {until: {trigger: never}, max: 9}\n"
            "      steps: [break, {notify: unreachable}]\n"
            "    - notify: each pass\n"
            "- repeat: {until: {device: Kitchen/Motion, is: clear}}\n"
            "  steps: [{notify: unreachable}]\n"
            "- repeat: {while: {trigger: never}}\n"
            "  steps: [{notify: unreachable}]"
        ),
    )
    run_id = await run(core)
    store = core.routines.store
    paths = {row["path"] for row in store.steps(run_id) if row["kind"] == "notify"}
    assert paths == {"0#0.1", "0#1.1"}
    assert store.step(run_id, "1#0")["output"]["proceed"] is False
    assert store.step(run_id, "2#0")["output"]["proceed"] is False


@pytest.mark.parametrize("continue_on_error", [False, True])
async def test_error_cleanup_and_continue(house, continue_on_error):
    core, fake, _ = house
    await sensor(core, fake, "main-on", None)
    continuation = "\n  continue_on_error: true" if continue_on_error else ""
    await activate(
        core,
        workflow(
            "- home.set: {device: Kitchen/Main light, toggle: true}"
            + continuation
            + "\n- home.set: {device: Kitchen/Sink bulb, on: true}",
            "on_error:\n  notify: true\n  steps:\n"
            "    - home.set: {device: Kitchen/Sink bulb, on: false}\n"
            "    - home.set: {device: Kitchen/Main light, toggle: true}\n"
            "    - home.set: {device: Kitchen/Sink bulb, on: true}",
        ),
    )
    run_id = await run(core)
    store = core.routines.store
    assert store.step(run_id, "0")["status"] == "failed"
    assert store.run(run_id)["status"] == ("succeeded" if continue_on_error else "failed")
    assert [w[2] for w in fake.writes] == [{"on": continue_on_error}]
    notices = await core.call("claude", "home_notifications", {})
    if continue_on_error:
        assert store.step(run_id, "on_error") is None
        assert notices["entries"] == []
    else:
        assert store.step(run_id, "on_error.1")["status"] == "failed"
        assert store.step(run_id, "on_error.2") is None
        assert [(row["tier"], row["key"]) for row in notices["entries"]] == [
            ("digest", "home.gaps")
        ]
        assert "step 0" in notices["entries"][0]["message"]


async def test_max_runtime_includes_waits_and_survives_restart(house):
    core, fake, clock = house
    await activate_model(core, MODEL)
    await activate(
        core,
        workflow(
            "- wait: 2h\n- home.set: {device: Kitchen/Main light, on: true}",
            "max_runtime: {var: kitchen_off_delay}\n"
            "on_error: {notify: true, steps: [{home.set: {device: Kitchen/Sink bulb, on: false}}]}",
        ),
    )
    run_id = await run(core, finish=False)
    await until(lambda: (core.routines.store.step(run_id, "0") or {}).get("wake_at"))
    await core.routines.close()
    clock.advance(3600)
    fresh = await restart(core, clock)
    await until(lambda: fresh.store.run(run_id)["status"] == "stopped")
    assert fresh.store.run(run_id)["error"] == "max_runtime"
    assert [w[2] for w in fake.writes] == [{"on": False}]
    assert fresh.store.step(run_id, "on_error.0")["status"] == "done"


async def test_risk_checks_cleanup_branches_and_relative_temperature(house):
    core, _, _ = house
    eng = core.routines
    definition = parse(
        workflow(
            "- home.set: {device: Kitchen/Main light, toggle: true}",
            "on_error:\n  steps:\n    - choose:\n"
            "        - when: {trigger: never}\n"
            "          steps:\n"
            "            - home.set: {device: Kitchen/Main light, targetTemperature: {by: 1}}",
        )
    )
    assert assess_risk(definition, eng.index, ())["level"] == "owner"
    definition.pop("on_error")
    assert assess_risk(definition, eng.index, ())["level"] == "low"


@pytest.mark.parametrize("owner_risk", [False, True])
async def test_enable_uses_the_same_version_and_journals_who(house, monkeypatch, owner_risk):
    core, _, _ = house
    eng = core.routines
    proposal = await activate(
        core,
        workflow(
            "- home.set_secure: {device: Garage/Door, target: closed}" if owner_risk else "- stop"
        ),
    )
    more = {"routine": proposal["routine"], "hash": proposal["hash"]}
    disable = {"routine": proposal["routine"], "reason": "Pause"}
    denied = await core.call("claude", "routines_enable", more)
    assert denied["error"]["code"] == "scope_denied"
    change_policy(
        core.config, lambda p: p["clients"]["claude"]["scopes"].append("routines:activate")
    )
    disabled = await core.call("claude", "routines_disable", disable)
    assert disabled["status"] == "disabled"

    actions = []

    async def add(client, args):
        return {"card": "switchboard#1"}

    async def ask(client, args, routine_snapshot=None):
        actions.append(validate_action(core, args["action"], routine_snapshot=routine_snapshot))
        return {"ask": {"id": "ask_0123456789abcdef"}}

    monkeypatch.setattr(core.board, "add", add)
    monkeypatch.setattr(core.board, "ask", ask)
    result = await core.call("claude", "routines_enable", more)
    if owner_risk:
        assert result["status"] == "owner_required"
        assert result["ask_id"] == "ask_0123456789abcdef"
        assert eng.store.version(hashed=proposal["hash"])["status"] == "disabled"
        assert (await apply_action(core, result["ask_id"], actions[0]))["result"] == "applied"
    else:
        assert result["status"] == "approved"
        assert not actions
        notices = await core.call("claude", "home_notifications", {})
        assert notices["entries"][0]["tier"] == "digest"
    assert result["hash"] == proposal["hash"]
    assert result["version"] == proposal["version"]
    rows = await core.call("claude", "home_journal", {"kinds": ["routine_state"]})
    # Both operations share the fake timestamp. Row ID breaks ties.
    assert [row["state"] for row in rows["entries"]] == ["enabled", "disabled"]
    assert rows["entries"][0]["reason"] == "Turned back on"
    assert rows["entries"][0]["by"] == ("owner (Server app)" if owner_risk else "claude")
    if owner_risk:
        assert (await core.call("claude", "routines_disable", disable))["status"] == "disabled"
        assert (await apply_action(core, result["ask_id"], actions[0]))["result"] == "failed"
        assert eng.store.version(hashed=proposal["hash"])["status"] == "disabled"


async def test_tiers_quiet_window_cooldown_digest_cap_and_retention(house, monkeypatch):
    core, _, clock = house
    eng = core.routines
    pushes = []
    monkeypatch.setattr(core.alerts, "queue", lambda key, payload, now=None: pushes.append(payload))
    clock.now = at("2026-12-08", "23:30")
    assert (
        eng.notify("a", "The lamp", "Paused", tier="normal", group="lamp", cooldown=3600)
        == "deferred"
    )
    for i in range(3):
        assert (
            eng.notify(f"s{i}", "The lamp", "Paused", tier="normal", group="lamp", cooldown=3600)
            == "suppressed"
        )
    assert eng.notify("b", "Water leak", "Check the kitchen", tier="urgent") == "queued"
    assert [row["tier"] for row in pushes] == ["urgent"]
    for i in range(16):
        eng.notify(f"item{i}", f"Notice {i}", "Update", tier="digest")
    eng.notify("grouped", "Notice 0", "Update two", tier="digest")
    eng.notifications.tick()
    assert len(pushes) == 1
    clock.now = at("2026-12-09", "07:00")
    eng.notifications.tick()
    assert [row["tier"] for row in pushes] == ["urgent", "normal"]
    preview = await core.call("claude", "home_digest_preview", {})
    assert preview["at"].startswith("2026-12-09T20:00")
    assert len(preview["items"]) == len(preview["lines"]) == 17
    assert len(preview["push_lines"]) == 16
    assert preview["push_lines"][-1] == "and 2 more"
    assert "(+3 more)" in preview["lines"][0]
    assert "(+1 more)" in preview["lines"][1]
    assert sum(len(group["entries"]) for group in preview["items"]) == 20
    assert [entry["state"] for entry in preview["items"][0]["entries"]] == ["suppressed"] * 3
    assert [entry["message"] for entry in preview["items"][1]["entries"]] == [
        "Update",
        "Update two",
    ]
    first = await core.call("claude", "home_notifications", {"tier": "digest", "limit": 1})
    second = await core.call(
        "claude",
        "home_notifications",
        {
            "tier": "digest",
            "limit": 1,
            "cursor": first["cursor"],
        },
    )
    assert first["entries"][0]["id"] != second["entries"][0]["id"]
    clock.now = at("2026-12-09", "20:00")
    eng.notifications.tick()
    eng.notifications.tick()
    assert [row["tier"] for row in pushes] == ["urgent", "normal", "digest"]
    assert pushes[-1]["body"].splitlines() == preview["push_lines"]
    clock.advance(86400)
    eng.notifications.tick()
    assert len(pushes) == 3
    clock.advance(30 * 86400)
    eng.notifications.tick()
    assert (await core.call("claude", "home_notifications", {}))["entries"] == []


async def test_engine_issue_tiers_and_explicit_notify_settings(house):
    core, _, _ = house
    eng = core.routines
    with eng.store.db:
        eng.issues.observe("leak", "leak-1", True, eng.clock(), "Leak detected", "Water")
        eng.issues.observe("stuck_sensor", "motion-1", True, eng.clock(), "Motion stuck", "Hours")
    await activate(
        core,
        workflow("- notify: {title: Ready, message: Done, tier: digest, key: done, cooldown: 1h}"),
    )
    await run(core)
    rows = (await core.call("claude", "home_notifications", {}))["entries"]
    assert {row["title"]: row["tier"] for row in rows} == {
        "Ready": "digest",
        "Motion stuck": "digest",
        "Leak detected": "urgent",
    }


REPLAY_MODEL = """
model: house.model
variables:
  house_mode: {label: House mode, type: choice, values: [Home, Away, Vacation], default: Home}
person_home:
  sources: [{variable: house_mode, away_values: [Away, Vacation]}]
  grace: 1s
vacation_replay:
  when: {variable: house_mode, is: Vacation}
  rooms: [Kitchen]
  jitter: 15m
"""


def replay_day(
    engine,
    day,
    *,
    home=True,
    mode="Home",
    time="19:00",
    guests=False,
    maintenance=False,
    field="on",
    value=True,
    aid="k-main",
    category="lightbulb",
):
    when = at(day, time)
    context = {
        **engine.journal.snapshot(when),
        "house_mode": mode,
        "person_home": "home" if home else "away",
        "guests": guests,
        "maintenance": maintenance,
    }
    with engine.store.db:
        engine.journal.record("variable", at=at(day, "18:00"), context=context)
        engine.journal.record(
            "device",
            at=when,
            context=context,
            room="Kitchen",
            accessory_id=aid,
            actor="outside",
            characteristic=field,
            category=category,
            to=value,
        )


@pytest.mark.parametrize(
    ("offsets", "expected"),
    [
        ((7, 14, 21, 1), 7),
        ((14, 21, 1), 14),
        ((21, 1), 21),
        ((2, 3, 28), 3),
        ((2,), None),
        ((28,), 28),
    ],
)
async def test_replay_source_fallbacks(house, offsets, expected):
    core, _, _ = house
    eng = core.routines
    eng.house.load(parse_model(REPLAY_MODEL), eng.house_index)
    day = date(2026, 12, 7)  # Monday. The two previous days are the weekend.
    for offset in offsets:
        source = (day - timedelta(days=offset)).isoformat()
        replay_day(eng, source)
    if 7 not in offsets:
        replay_day(eng, (day - timedelta(days=7)).isoformat(), mode="Vacation")
    if 14 not in offsets:
        replay_day(eng, (day - timedelta(days=14)).isoformat(), home=False)
    actual = eng.replay.source_day(day)
    assert actual == (day - timedelta(days=expected) if expected else None)


async def start_vacation(core, clock, source=REPLAY_MODEL):
    await activate_model(core, source)
    await set_variable(core, "house_mode", "Vacation")
    clock.advance(2)
    await core.routines.update_house()
    assert core.routines.house.value("person_home") == "away"


@pytest.mark.parametrize("stop", [None, "mode", "arrival"])
async def test_vacation_replay_timing_final_off_and_attribution(house, monkeypatch, stop):
    core, fake, clock = house
    eng = core.routines
    replay_day(eng, "2026-11-30", time="23:55")
    await start_vacation(core, clock)
    preview = await core.call("claude", "home_replay_preview", {"date": "2026-12-07"})
    assert preview["source_day"] == "2026-11-30"
    actions = preview["actions"]
    assert len(actions) == 2
    assert actions == (await core.call("claude", "home_replay_preview", {}))["actions"]
    on, off = (datetime.fromisoformat(action["at"]).timestamp() for action in actions)
    assert abs(on - at("2026-12-07", "23:55")) <= 900
    assert off == min(on + 1800, at("2026-12-08", "01:00"))
    assert actions[-1]["final"] and actions[-1]["value"] is False
    causes = []
    request = core.backends.request

    async def capture(backend, path, **kwargs):
        if kwargs.get("method") in ("PUT", "POST"):
            causes.append(ROUTINE_CAUSE.get())
        return await request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", capture)
    await eng.replay.tick()
    clock.now = on
    await eng.replay.tick()
    assert [w[2] for w in fake.writes] == [{"value": True}]
    with eng.store.db:
        eng.journal.device(
            {
                "type": "characteristic",
                "characteristicId": "main-on",
                "value": True,
                "via": "homerelay",
                "cause": REPLAY_ACTOR,
            },
            on,
        )
    records = await core.call("claude", "home_journal", {"since": "2026-12-07T00:00:00-05:00"})
    assert (
        next(row for row in records["entries"] if row["kind"] == "device")["actor"] == REPLAY_ACTOR
    )
    assert not any(row["kind"] == "override" for row in records["entries"])
    assert eng.store.db.execute("SELECT COUNT(*) FROM journal_writes").fetchone()[0] == 0
    if stop == "mode":
        await set_variable(core, "house_mode", "Away")
    if stop == "arrival":
        clock.now = off - 1
        eng.house.records["person_home"]["value"] = "home"
        eng.replay.state_changed(arrival=True)
    clock.now = off
    await eng.replay.tick()
    assert len(fake.writes) == (1 if stop else 2)
    assert causes == [REPLAY_ACTOR] * len(fake.writes)
    if not stop:
        assert fake.writes[-1][2] == {"value": False}
    rows = (await core.call("claude", "home_journal", {"kinds": ["replay"]}))["entries"]
    rows = [row for row in rows if row["replay_date"] == "2026-12-07"]
    assert (
        [row["action"] for row in rows] == ["stop", "action", "start"]
        if stop
        else [
            "stop",
            "action",
            "action",
            "start",
        ]
    )


async def test_replay_insight_validation_and_scope_denials(house):
    core, _, clock = house
    eng = core.routines
    invalid = await core.call(
        "claude", "home_model_plan", {"yaml": REPLAY_MODEL.replace("[Kitchen]", "[Mystery]")}
    )
    assert "unknown room" in invalid["error"]["message"]
    await start_vacation(core, clock)
    await eng.replay.tick()
    preview = await core.call("claude", "home_replay_preview", {})
    assert preview["reason"] == "no_source_day"
    notices = await core.call("claude", "home_insights", {})
    assert any(row["kind"] == "vacation_replay" for row in notices["insights"])
    for name in ("home_replay_preview", "home_notifications", "home_digest_preview"):
        result = await core.call("dot", name, {})
        assert result["error"]["code"] == "scope_denied"


async def test_final_off_retries_while_away_after_restart(house, monkeypatch):
    core, fake, clock = house
    eng = core.routines
    replay_day(eng, "2026-11-30")
    await start_vacation(core, clock)
    await sensor(core, fake, "sink-on", False)  # Establish a durable HomeRelay stream cursor.
    plan = eng.replay.preview(date(2026, 12, 7))
    await eng.replay.tick()
    clock.now = plan["actions"][0]["at"]
    await eng.replay.tick()
    real_request = core.backends.request

    async def fail_off(backend, path, **kwargs):
        from switchboard.errors import CapabilityError

        if kwargs.get("payload") == {"value": False}:
            raise CapabilityError("backend_down", "Fake temporary failure")
        return await real_request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", fail_off)
    clock.now = plan["actions"][-1]["at"]
    await eng.replay.tick()
    assert eng.replay.active()
    assert [w[2] for w in fake.writes] == [{"value": True}]
    monkeypatch.setattr(core.backends, "request", real_request)
    clock.advance(60)
    eng = await restart(core, clock)
    fake.heartbeat()
    await until(lambda: not eng.replay.awaiting_history)
    eng.replay.schedule()
    await until(lambda: eng.replay.active() is None)
    assert [row[2] for row in fake.writes] == [{"value": True}, {"value": False}]


async def test_live_max_runtime_stops_a_wait_and_runs_cleanup(house, monkeypatch):
    from switchboard.routines import engine as engine_module

    core, fake, clock = house
    monkeypatch.setattr(engine_module, "TICK_S", 0.01)
    await activate(
        core,
        workflow(
            "- wait: 1h",
            "max_runtime: 30s\non_error:\n  steps:\n"
            "    - home.set: {device: Kitchen/Main light, on: false}",
        ),
    )
    run_id = await run(core, finish=False)
    await until(lambda: (core.routines.store.step(run_id, "0") or {}).get("wake_at"))
    clock.advance(31)
    await until(lambda: core.routines.store.run(run_id)["status"] == "stopped")
    assert core.routines.store.step(run_id, "0")["status"] == "stopped"
    assert [w[2] for w in fake.writes] == [{"on": False}]


def test_house_model_parser_collects_notification_and_replay_errors():
    source = """
model: house.model
notifications:
  quiet: {from: "28:00", to: "x"}
  digest_at: noon
vacation_replay:
  when: {variable: house_mode, is: Vacation}
  rooms: []
  jitter: -10m
  require_away: maybe
"""
    with pytest.raises(RoutineError) as exc:
        parse_model(source)
    assert len(exc.value.problems) == 7


async def test_dynamic_targets_are_saved_before_uncertain_write_and_restart(house, monkeypatch):
    core, fake, clock = house
    from switchboard.errors import CapabilityError

    for aid, cid, value in (("k-main", "main-dimmer", 41), ("k-sink", "sink-bri", 51)):
        fields = fake.row(aid)["services"][0]["characteristics"]
        fields[:] = [item for item in fields if item["id"] != cid]
        fields.append({**char(cid, "brightness", value, True), "min": 0, "max": 100, "step": 5})
    await core.routines.refresh_index()
    await activate(
        core, workflow("- home.set: {device: {room: Kitchen, type: light}, brightness: {by: 7}}")
    )
    eng = core.routines
    request = core.backends.request
    attempts = []
    writing_second = asyncio.Event()

    async def interrupt(backend, path, **kwargs):
        if kwargs.get("method") == "PUT":
            attempts.append((path, kwargs["payload"]["value"]))
            running = eng.store.runs("home.gaps")[0]
            detail = eng.store.step(running["run_id"], "0")["detail"]
            assert set(detail["targets"]) == {"k-main", "k-sink"}
            if path.endswith("main-dimmer") and len(attempts) == 1:
                raise CapabilityError("backend_down", "uncertain fake receipt")
            if path.endswith("sink-bri"):
                writing_second.set()
                await asyncio.Event().wait()
        return await request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", interrupt)
    run_id = await run(core, finish=False)
    await asyncio.wait_for(writing_second.wait(), 5)
    assert eng.store.step(run_id, "0")["detail"]["completed"] == {"k-main": 1}
    await eng.close()
    fake.row("k-sink")["services"][0]["characteristics"][-1]["value"] = 6
    monkeypatch.setattr(core.backends, "request", request)
    fresh = await restart(core, clock)
    await until(lambda: fresh.store.run(run_id)["status"] == "succeeded")
    assert attempts == [("/characteristics/main-dimmer", 50)] * 2 + [
        ("/characteristics/sink-bri", 60),
    ]
    assert [(w[1], w[2]["value"]) for w in fake.writes] == [
        ("main-dimmer", 50),
        ("sink-bri", 60),
    ]


async def test_concurrent_relative_writes_use_the_preceding_confirmed_target(house):
    core, fake, _ = house
    fake.row("k-sink")["services"][0]["characteristics"][-1].update(
        min=0, max=100, step=1, value=40
    )
    await core.routines.refresh_index()
    await activate(
        core,
        workflow(
            "- home.set: {device: Kitchen/Sink bulb, brightness: {by: 10}}",
            "mode: parallel",
        ),
    )
    ids = await asyncio.gather(run(core, finish=False), run(core, finish=False))
    await until(lambda: all(core.routines.store.run(i)["status"] == "succeeded" for i in ids))
    assert [w[2]["value"] for w in fake.writes] == [50, 60]


async def test_toggle_reports_every_unknown_selected_device(house):
    core, fake, _ = house
    await sensor(core, fake, "main-on", None)
    await sensor(core, fake, "sink-on", None)
    await activate(
        core, workflow("- home.set: {device: {type: light, room: Kitchen}, toggle: true}")
    )
    row = core.routines.store.run(await run(core))
    assert "Kitchen/Main light" in row["error"] and "Kitchen/Sink bulb" in row["error"]
    assert not fake.writes


async def test_choose_records_unknown_branch_and_repeat_resumes_iteration(house):
    core, fake, clock = house
    await sensor(core, fake, "main-on", None)
    await activate(
        core,
        workflow(
            "- repeat: 2\n"
            "  steps:\n"
            "    - choose:\n"
            "        - when: {device: Kitchen/Main light, is: true}\n"
            "          steps: [stop]\n"
            "      otherwise: [{wait_until: {time: '10:01'}}]",
        ),
    )
    run_id = await run(core, finish=False)
    eng = core.routines
    await until(lambda: (eng.store.step(run_id, "0#0.0.otherwise.0") or {}).get("wake_at"))
    assert "Branch 0: unknown" in eng.store.step(run_id, "0#0.0")["output"]["notes"]
    await eng.close()
    # On resume, the first pass keeps its chosen branch. The second can choose anew.
    fake.row("k-main")["services"][0]["characteristics"][0]["value"] = True
    clock.advance(61)
    eng = await restart(core, clock)
    await until(lambda: eng.store.run(run_id)["status"] == "succeeded")
    assert eng.store.step(run_id, "0#0.0")["output"]["branch"] == "otherwise"
    assert eng.store.step(run_id, "0#0.0")["output"]["conditions"] == ["unknown"]
    assert eng.store.step(run_id, "0#1")["output"]["iteration"] == 1
    assert eng.store.step(run_id, "0#1.0")["output"]["branch"] == 0


@pytest.mark.parametrize("superseded", [False, True])
async def test_cleanup_is_bounded_and_gives_way_to_a_new_run(house, monkeypatch, superseded):
    from switchboard.routines import engine as engine_module

    core, fake, clock = house
    monkeypatch.setattr(engine_module, "TICK_S", 0.01)
    await sensor(core, fake, "main-on", None)
    await activate(
        core,
        workflow(
            "- home.set: {device: Kitchen/Main light, toggle: true}",
            "mode: parallel\non_error:\n  timeout: 3s\n  steps:\n"
            "    - wait: 20s\n    - home.set: {device: Kitchen/Sink bulb, on: false}",
        ),
    )
    old = await run(core, finish=False)
    eng = core.routines
    await until(lambda: (eng.store.step(old, "on_error.0") or {}).get("wake_at"))
    if superseded:
        await sensor(core, fake, "main-on", False)
        await run(core)
    else:
        clock.advance(4)
    await until(lambda: eng.store.run(old)["status"] == "failed")
    row = eng.store.step(old, "on_error")
    assert row["output"]["cleanup_reason"] == ("newer_run" if superseded else "cleanup_timeout")
    assert eng.store.step(old, "on_error.1") is None


def test_cleanup_timeout_limits_and_risk():
    with pytest.raises(RoutineError, match="on_error.timeout"):
        parse(workflow("- stop", "on_error: {timeout: 16m, steps: [stop]}"))


@pytest.mark.parametrize("mode", ["max_runtime", "partial"])
async def test_breaker_counts_the_new_failures_and_requires_exact_owner_tap(
    house, monkeypatch, mode
):
    from switchboard.routines import engine as engine_module

    core, fake, clock = house
    eng = core.routines
    monkeypatch.setattr(engine_module, "BREAKER_FAILURES", 2)
    monkeypatch.setattr(engine_module, "TICK_S", 0.01)
    if mode == "partial":
        await sensor(core, fake, "main-on", None)
        source = workflow(
            "- home.set: {device: Kitchen/Main light, toggle: true}\n"
            "  continue_on_error: true\n- stop"
        )
    else:
        source = workflow("- wait: 1h", "max_runtime: 2s")
    proposal = await activate(core, source)
    for _ in range(2):
        ru = await run(core, finish=False)
        if mode == "max_runtime":
            await until(lambda ru=ru: (eng.store.step(ru, "0") or {}).get("wake_at"))
            clock.advance(3)
        await until(lambda ru=ru: eng.store.run(ru)["status"] not in ("running", "waiting"))
        clock.advance(1)
    await until(lambda: eng.store.version(hashed=proposal["hash"])["status"] == "disabled")
    assert eng.store.disabled_cause(eng.store.version(hashed=proposal["hash"])) == "breaker"
    args = {key: proposal[key] for key in ("routine", "hash")}
    change_policy(
        core.config,
        lambda policy: policy["clients"]["claude"]["scopes"].append("routines:activate"),
    )
    wrong = await core.call("claude", "routines_enable", {**args, "hash": "a" * 64})
    assert wrong["status"] == "error"
    direct = await core.call("owner", "routines_approve", args)
    assert direct["error"]["code"] == "owner_required"
    filed = []

    async def add(client, request):
        return {"card": "switchboard#1"}

    async def ask(client, request, routine_snapshot=None):
        filed.append(validate_action(core, request["action"], routine_snapshot=routine_snapshot))
        return {"ask": {"id": "ask_0123456789abcdef"}}

    monkeypatch.setattr(core.board, "add", add)
    monkeypatch.setattr(core.board, "ask", ask)
    result = await core.call("claude", "routines_enable", args)
    assert result["status"] == "owner_required", result
    assert filed[0]["hash"] == args["hash"] and "v1." in filed[0]["summary"]
    assert (await apply_action(core, result["ask_id"], filed[0]))["result"] == "applied"
    assert eng.store.version(hashed=args["hash"])["status"] == "active"
    assert eng.store.recent_failures(args["routine"], args["hash"]) == 0


async def test_deferred_condition_resolution_and_digest_catch_up(house, monkeypatch):
    core, _, clock = house
    eng = core.routines
    sent = []
    monkeypatch.setattr(core.alerts, "queue", lambda key, payload, now=None: sent.append(key))
    clock.now = at("2026-12-06", "23:30")
    eng.notify("cleared", "Quiet", "First", group="clears", tier="normal")
    eng.notify("still", "Quiet", "Second", group="pending", tier="normal")
    eng.notify("digest-entry", "Digest", "Catch-up")
    with eng.store.db:
        eng.notifications.resolve("clears")
    await eng.close()
    clock.now = at("2026-12-08", "07:01")
    eng = await restart(core, clock)
    eng.notifications.tick()
    eng.notifications.tick()
    assert sent == ["still", "home-digest:2026-12-07"]


@pytest.mark.parametrize("kind", ["routine", "house"])
async def test_superseded_content_is_proposed_again_with_same_version(house, kind):
    core, _, _ = house
    if kind == "routine":
        first = workflow("- stop")
        second = workflow("- notify: New")
        propose_name = "routines_propose"
    else:
        first = "model: house.model\nvariables: {}"
        second = first + "\nevents: {leaving: {label: Leaving}}"
        propose_name = "home_model_propose"
    values = []
    for source in (first, second):
        result = await core.call("claude", propose_name, {"yaml": source})
        assert result["status"] == "proposed", result
        args = {"routine": result.get("routine", "house.model"), "hash": result["hash"]}
        if not values:
            first_action = validate_action(core, {"type": "approve_routine", **args})
        assert (await core.call("owner", "routines_approve", args))["status"] == "approved"
        values.append(result)
    restored = await core.call("claude", propose_name, {"yaml": first})
    assert restored["status"] == "proposed" and restored["existing"] is False
    assert (restored["version"], restored["hash"]) == (values[0]["version"], values[0]["hash"])
    version = core.routines.store.version(hashed=restored["hash"])
    assert version["approved_by"] is None and version["approved_at"] is None
    assert (await apply_action(core, "old-ask", first_action))["result"] == "failed"
    assert core.routines.store.version(hashed=restored["hash"])["status"] == "proposed"


async def test_replay_explicit_light_targets_override_rooms_and_exclude_outlets(house):
    from .test_house import service

    core, fake, _ = house
    fake.rows.append(service("outlet", "Socket", "outlet", char("socket-on", "on", False, True)))
    await core.routines.refresh_index()
    model = REPLAY_MODEL.replace(
        "rooms: [Kitchen]", "rooms: [Other room]\n  lights: [Kitchen/Main light]"
    )
    bad = await core.call(
        "claude",
        "home_model_plan",
        {"yaml": model.replace("Main light", "Socket")},
    )
    assert "supported light" in bad["error"]["message"]
    await activate_model(core, model)
    eng = core.routines
    replay_day(eng, "2026-11-30")
    replay_day(eng, "2026-11-30", aid="outlet", category="outlet")
    replay_day(eng, "2026-11-30", aid="k-sink")
    preview = eng.replay.preview(date(2026, 12, 7))
    assert {action["accessory_id"] for action in preview["actions"]} == {"k-main"}


@pytest.mark.parametrize(
    ("source", "target", "start", "end", "target_hour"),
    [
        ("2026-11-30", "2026-12-07", "23:56", "00:04", "23:56"),
        ("2026-03-01", "2026-03-08", "02:30", "02:38", "03:30"),
        ("2026-10-25", "2026-11-01", "01:30", "01:38", "01:30"),
    ],
)
async def test_replay_sessions_preserve_order_through_midnight_and_dst(
    house,
    source,
    target,
    start,
    end,
    target_hour,
):
    core, _, _ = house
    eng = core.routines
    eng.house.load(parse_model(REPLAY_MODEL.replace("jitter: 15m", "jitter: 0s")), eng.house_index)
    replay_day(eng, source, time=start)
    end_day = (date.fromisoformat(source) + timedelta(days=end < start)).isoformat()
    replay_day(eng, end_day, time=end, value=False)
    actions = eng.replay.preview(date.fromisoformat(target))["actions"]
    assert [action["value"] for action in actions] == [True, False, False]
    assert actions[0]["at"] == at(target, target_hour, fold=0)
    assert actions[1]["at"] - actions[0]["at"] == 480


@pytest.mark.parametrize("interruption", ["human", "routine", "already_on", "unknown", "pause"])
async def test_replay_leaves_lights_it_does_not_own_and_honors_gates(house, interruption):
    core, fake, clock = house
    eng = core.routines
    if interruption == "already_on":
        await sensor(core, fake, "main-on", True)
    replay_day(eng, "2026-11-30")
    await start_vacation(core, clock)
    schedule = eng.replay.preview(date(2026, 12, 7))["actions"]
    await eng.replay.tick()
    clock.now = schedule[0]["at"]
    await eng.replay.tick()
    assert [row[2] for row in fake.writes] == [{"value": True}]
    clock.now = schedule[-1]["at"] - 1
    if interruption in ("human", "routine"):
        await eng.on_event(
            {
                "type": "characteristic",
                "characteristicId": "main-on",
                "value": True,
                "via": "outside" if interruption == "human" else "homerelay",
                "cause": None if interruption == "human" else "routine:other",
                "origin": "notification",
            }
        )
    if interruption == "unknown":
        eng.house.records["person_home"] = {"value": "unknown"}
    if interruption == "pause":
        await eng.on_event(
            {
                "type": "characteristic",
                "characteristicId": "state:routines-paused:on",
                "value": True,
                "origin": "notification",
            }
        )
        assert eng.replay.active() is None
    clock.advance(1)
    await eng.replay.tick()
    assert len(fake.writes) == 1
    assert eng.replay.active() is None


@pytest.mark.parametrize("exclusion", ["mostly_away", "guests", "maintenance"])
async def test_replay_excludes_atypical_evenings(house, exclusion):
    core, _, _ = house
    eng = core.routines
    eng.house.load(parse_model(REPLAY_MODEL), eng.house_index)
    replay_day(
        eng, "2026-11-30", guests=exclusion == "guests", maintenance=exclusion == "maintenance"
    )
    if exclusion == "mostly_away":
        with eng.store.db:
            eng.journal.record(
                "variable",
                at=at("2026-11-30", "19:30"),
                context={"person_home": "away"},
            )
    replay_day(eng, "2026-11-23")
    assert eng.replay.source_day(date(2026, 12, 7)) == date(2026, 11, 23)


async def test_replay_restart_skips_elapsed_simulation_writes(house):
    core, fake, clock = house
    eng = core.routines
    replay_day(eng, "2026-11-30", time="19:00", aid="k-sink")
    replay_day(eng, "2026-11-30", time="19:15", field="brightness", value=40, aid="k-sink")
    replay_day(eng, "2026-11-30", time="19:35", value=False, aid="k-sink")
    await start_vacation(core, clock)
    plan = eng.replay.preview(date(2026, 12, 7))
    assert plan["actions"][1]["characteristic"] == "brightness"
    assert not plan["actions"][2].get("final")
    await eng.replay.tick()
    clock.now = plan["actions"][0]["at"]
    await eng.replay.tick()
    await eng.close()
    clock.now = plan["actions"][1]["at"] + 1
    eng = await restart(core, clock)
    assert eng.replay.preview(date(2026, 12, 7)) == plan
    await eng.replay.tick()
    assert [row[2] for row in fake.writes] == [{"value": True}]
    clock.now = plan["actions"][2]["at"]
    await eng.replay.tick()
    assert [row[2] for row in fake.writes] == [{"value": True}, {"value": False}]


@pytest.mark.parametrize("condition", ["away", "night"])
async def test_front_door_and_left_on_lights_notice_tiers(house, condition):
    from .test_house import service

    core, fake, clock = house
    model = REPLAY_MODEL.replace(
        "sources: [{variable: house_mode, away_values: [Away, Vacation]}]",
        "sources: [{variable: house_mode, away_values: [Away, Vacation]}, "
        "{door_lock: Kitchen/Front lock}]",
    ).replace(
        "variables:",
        "variables:\n  time_of_day: {label: Period, type: choice, "
        "values: [Day, Night], default: Day}",
    )
    fake.rows.append(
        service("front-lock", "Front lock", "lock", char("front-state", "lockState", 0))
    )
    await core.routines.refresh_index()
    await activate_model(core, model)
    eng = core.routines
    if condition == "away":
        await set_variable(core, "house_mode", "Away")
        clock.advance(2)
        await eng.update_house()
    else:
        await set_variable(core, "time_of_day", "Night")
    await sensor(core, fake, "main-on", True)
    eng.issues.safety_scan(eng.index)
    notices = (await core.call("claude", "home_notifications", {}))["entries"]
    expected = {"Front door unlocked": "urgent"}
    if condition == "away":
        expected["Lights left on"] = "digest"
    assert {row["title"]: row["tier"] for row in notices} == expected


async def test_enable_revalidates_current_targets_and_author_scopes(house):
    core, fake, _ = house
    proposal = await activate(core, workflow("- home.set: {device: Kitchen/Main light, on: true}"))
    args = {key: proposal[key] for key in ("hash", "routine")}
    assert (
        await core.call(
            "claude",
            "routines_disable",
            {
                "routine": args["routine"],
                "reason": "Recheck",
            },
        )
    )["status"] == "disabled"
    change_policy(
        core.config,
        lambda policy: policy["clients"]["claude"]["scopes"].append("routines:activate"),
    )
    light = fake.row("k-main")
    fake.rows.remove(light)
    missing = await core.call("claude", "routines_enable", args)
    assert missing["error"]["code"] == "invalid_routine"
    fake.rows.append(light)
    change_policy(
        core.config, lambda policy: policy["clients"]["claude"]["scopes"].remove("home:control")
    )
    revoked = await core.call("claude", "routines_enable", args)
    assert "needs scope home:control" in revoked["error"]["message"]
    assert core.routines.store.version(hashed=args["hash"])["status"] == "disabled"


async def test_home_interruptions_apply_at_queue_time(house, monkeypatch):
    core, _, clock = house
    engine = core.routines
    clock.now = at("2026-12-08", "23:30")
    engine.notifications.tick()
    pushes = []
    monkeypatch.setattr(core.alerts, "queue", lambda key, payload, now=None: pushes.append(payload))

    response = await core.call("claude", "home_interruptions", {})
    kinds = {entry["kind"]: entry for entry in response["kinds"]}
    assert {name for name, setting in kinds.items() if setting["locked"]} == {
        "door_sleep",
        "temperature",
    }
    assert all(entry["lane"] == entry["default"] for entry in kinds.values())
    for kind in ("door_sleep", "temperature"):
        refused = await core.call(
            "claude", "home_interruptions_set", {"kind": kind, "lane": "never"}
        )
        assert refused["error"]["code"] == "invalid_arguments"
    for name, args in (
        ("home_interruptions", {}),
        ("home_interruptions_set", {"kind": "temperature", "lane": "digest"}),
    ):
        assert (await core.call("cortex", name, args))["error"]["code"] == "scope_denied"

    async def choose(kind, lane):
        response = await core.call("claude", "home_interruptions_set", {"kind": kind, "lane": lane})
        assert next(entry for entry in response["kinds"] if entry["kind"] == kind)["lane"] == lane

    await choose("presence_question", "now")
    await choose("vacuum_offer", "now")
    await choose("temperature", "digest")
    await choose("lock", "never")
    await choose("door", "never")

    assert (
        engine.notify(
            "routine:run:1", "Someone home?", "Check", group="presence_nudge", tier="normal"
        )
        == "queued"
    )
    assert engine.notify("vacuum:offer:1", "Vacuum?", "Start now?") == "queued"
    assert engine.notify("temp_guard:1", "Too cold", "Check", tier="urgent") == "digest"
    assert engine.notify("lock:1", "Lock", "Unlocked", tier="urgent") == "muted"
    monkeypatch.setattr(
        engine.house, "value", lambda name: "Sleep" if name == "house_mode" else None
    )
    assert engine.notify("door_watch:1", "Door", "Opened", tier="urgent") == "queued"

    await choose("presence_question", "never")
    assert (
        engine.notify(
            "routine:run:1", "Someone home?", "Check", group="presence_nudge", tier="normal"
        )
        == "queued"
    )
    assert len(pushes) == 3
    assert [(row["home_kind"], row.get("category")) for row in pushes] == [
        ("presence_question", "presence"),
        ("vacuum_offer", "vacuum"),
        ("door_sleep", None),
    ]
    assert engine.notifications.preview()["lines"] == ["Too cold: Check"]

    await engine.close()
    engine = await restart(core, clock)
    rows = {entry["kind"]: entry for entry in engine.notifications.interruptions()}
    assert rows["presence_question"]["lane"] == "never"
    assert rows["temperature"]["lane"] == "digest"
    assert rows["door_sleep"]["lane"] == "now"
