"""Regressions for the house variables and events review."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

import pytest

from switchboard.errors import CapabilityError
from switchboard.routines.engine import RoutineEngine
from switchboard.routines.period import PeriodSchedule
from switchboard.routines.sun import elevation, sun_times
from switchboard.routines.templates import render

from .test_house import (
    LOCATION,
    MODEL,
    ZONE,
    activate_model,
    advance,
    approve_model,
    at,
    period,
    propose_model,
    reach,
    restart,
    sensor,
    set_variable,
    variable,
)
from .test_house import house as _house
from .test_routines import activate, char, home, until  # noqa: F401

house = _house

OCCUPANCY = "kitchen_occupied"
ROUTINE = "home.occupancy_review"


async def test_slow_empty_condition_cannot_supersede_fresh_motion(house, monkeypatch):
    core, fake, clock = house
    await activate_model(core)
    await sensor(core, fake, "motion", True)
    await activate(
        core,
        f"""
routine: {ROUTINE}
mode: restart
triggers: [{{variable: {{name: {OCCUPANCY}}}}}]
conditions: {{time: {{after: "00:00"}}}}
steps:
  - if: {{variable: {{name: {OCCUPANCY}, is: occupied}}}}
    then: [{{home.set: {{device: Kitchen/Main light, on: true}}}}]
    else: [{{home.set: {{device: Kitchen/Main light, on: false}}}}]
""",
    )
    eng = core.routines
    empty_waiting, unblock = asyncio.Event(), asyncio.Event()
    evaluate = eng.evaluator.evaluate

    async def slow_condition(condition, run=None, notes=None):
        if (run or {}).get("trigger", {}).get("value") == "empty":
            empty_waiting.set()
            await unblock.wait()
        return await evaluate(condition, run, notes)

    monkeypatch.setattr(eng.evaluator, "evaluate", slow_condition)
    await sensor(core, fake, "motion", False)
    tick = asyncio.create_task(advance(core, clock, 150))
    try:
        await asyncio.wait_for(empty_waiting.wait(), 2)
        await sensor(core, fake, "motion", True)
        await until(lambda: len(fake.writes) == 1)
    finally:
        unblock.set()
        await tick
    await until(lambda: not eng.tasks)
    assert [run["trigger"]["value"] for run in eng.store.runs(ROUTINE)] == ["occupied"]
    assert fake.writes[0][:3] == ("POST", "k-main", {"on": True})


async def test_startup_and_launch_each_run_id_once(house, monkeypatch):
    core, fake, clock = house
    await activate_model(core)
    await advance(core, clock, 150)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await activate(
        core,
        f"""
routine: {ROUTINE}
triggers: [{{variable: {{name: {OCCUPANCY}, to: occupied}}}}]
steps: [{{home.set: {{device: Kitchen/Main light, on: true}}}}]
""",
    )
    fake.row("k-motion")["services"][0]["characteristics"][0]["value"] = True
    calls = []
    release = asyncio.Event()
    execute = RoutineEngine.execute

    async def track_execute(eng, run, version):
        calls.append(run["run_id"])
        await release.wait()
        await execute(eng, run, version)

    monkeypatch.setattr(RoutineEngine, "execute", track_execute)
    eng = await restart(core, clock)
    await until(lambda: calls)
    row = eng.store.runs(ROUTINE)[0]
    task = eng.tasks[row["run_id"]]
    eng.launch(row, eng.versions[ROUTINE])
    assert eng.tasks[row["run_id"]] is task
    release.set()
    await until(lambda: not eng.tasks)
    assert calls == [row["run_id"]]
    assert len(fake.writes) == 1


async def test_snapshot_reconciles_motion_between_accessories_and_states(house, monkeypatch):
    core, fake, clock = house
    backend_get = core.backends.get
    injected = False

    async def get(name, path, **kwargs):
        nonlocal injected
        if path == "/accessories":
            return deepcopy(fake.rows)
        if path == "/states" and not injected:
            injected = True
            clock.advance(1)
            fake.row("k-motion")["services"][0]["characteristics"][0]["value"] = True
            fake.push("motion", True, ts=datetime.fromtimestamp(clock(), UTC).isoformat())
            clock.advance(1)
            await asyncio.sleep(0.05)
        return await backend_get(name, path, **kwargs)

    monkeypatch.setattr(core.backends, "get", get)
    await activate_model(core)
    eng = core.routines
    await eng.refresh_index()
    await until(lambda: eng.pending_seq == str(fake.seq) or eng.store.meta("homerelay_seq"))
    await advance(core, clock, 150)
    assert (await variable(core, OCCUPANCY))["value"] == "occupied"
    assert OCCUPANCY not in eng.house.clear_since


async def test_returning_sensor_requires_a_new_report(house):
    core, fake, clock = house
    await activate_model(core)
    await sensor(core, fake, "motion", True)
    await reach(core, fake, "k-motion", False)
    await advance(core, clock, 150)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await reach(core, fake, "k-motion", True)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await core.routines.refresh_index()
    await advance(core, clock, 150)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await restart(core, clock)
    await advance(core, clock, 150)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await sensor(core, fake, "motion", True)
    assert (await variable(core, OCCUPANCY))["value"] == "occupied"


@pytest.mark.parametrize(
    "name,normal,overridden",
    [("guests", "false", "true"), ("time_of_day", "Morning", "Night")],
)
async def test_expiry_retains_routine_ancestry(house, name, normal, overridden):
    core, _, clock = house
    await activate_model(core)
    await activate(
        core,
        f"""
routine: home.expiry_review
triggers: [manual, {{variable: {{name: {name}, to: {normal}}}}}]
steps: [{{variable.set: {{name: {name}, value: {overridden}, until: 1s}}}}]
""",
    )
    result = await core.call("claude", "routines_run", {"routine": "home.expiry_review"})
    await until(lambda: core.routines.store.run(result["run_id"])["status"] == "succeeded")
    eng = await restart(core, clock)
    await advance(core, clock, 1)
    await until(lambda: not eng.tasks)
    history = await core.call("claude", "home_variable_history", {"name": name})
    assert history["history"][0]["cause"] == "expired"
    assert "its own action" in eng.skips["home.expiry_review"]["reason"]
    assert len(eng.store.runs("home.expiry_review")) == 1


async def test_outbox_recovers_unjournaled_change_and_deduplicates_after_journaling(
    house, monkeypatch
):
    core, _, clock = house
    await activate_model(core)
    await activate(
        core,
        """
routine: home.away_review
triggers: [{variable: {name: house_mode, to: Away}}]
steps: [stop]
""",
    )
    eng = core.routines
    # Simulate a process exit after the transaction but before dispatch.
    eng.house.set("house_mode", "Away", None, clock(), ZONE, "claude", None)
    assert not eng.store.runs("home.away_review")
    store_cls = type(eng.house.store)
    with monkeypatch.context() as patch:
        patch.setattr(store_cls, "acknowledge", lambda self, seq: None, raising=False)
        eng = await restart(core, clock)
        await until(lambda: eng.store.runs("home.away_review"))
        run_id = eng.store.runs("home.away_review")[0]["run_id"]
        await until(lambda: not eng.tasks)
        assert eng.house.store.pending()

    eng = await restart(core, clock)
    await until(lambda: not eng.house.store.pending())
    assert [run["run_id"] for run in eng.store.runs("home.away_review")] == [run_id]
    assert eng.store.run(run_id)["status"] == "succeeded"


async def test_observed_light_window_does_not_invent_next_boundary(house):
    core, _, clock = house
    clock.now = at("2026-12-07", "10:00")
    source = MODEL.replace(
        '{value: Afternoon, start: {at: "12:00"}}',
        "{value: Afternoon, start: {light: {above: 10, cloudy_above: 40}}}",
    )
    await activate_model(core, source)
    eng = core.routines
    eng.house.cover = 100
    eng.house.cover_until = clock() + 86400
    await set_variable(core, "time_of_day", "Night")
    noon = sun_times(date(2026, 12, 7), *LOCATION, ZONE).solar_noon.timestamp()
    clock.now = noon - 1
    await eng.tick()
    clock.now = noon + 1
    await eng.tick()
    assert (await variable(core, "time_of_day"))["until"] == "next"
    await restart(core, clock)
    row = await variable(core, "time_of_day")
    assert (row["value"], row["until"]) == ("Night", "next")


async def test_initial_cloud_grace_prevents_midpoint_latch_but_respects_latest(house, monkeypatch):
    core, _, clock = house
    start = int(at("2026-12-07", "14:00"))
    clock.now = next(
        instant
        for instant in range(start, start + 10800)
        if 7.8 <= elevation(datetime.fromtimestamp(instant, ZONE), *LOCATION) <= 8.2
    )
    ready = asyncio.Event()

    async def weather_read(tool, args):
        await ready.wait()
        return {
            "status": "ok",
            "cloud_cover_percent": 0,
            "observed_at": datetime.fromtimestamp(clock(), UTC).isoformat(),
        }

    monkeypatch.setattr(core.backends.weather, "read", weather_read)
    monkeypatch.setitem(core.config.weather, "enabled", True)
    source = MODEL.replace(
        '{value: Evening, start: {sun: sunset, offset: -15m, latest: "19:00"}}',
        '{value: Evening, start: {dark: {below: 6, cloudy_below: 11}, latest: "16:00"}}',
    )
    await activate_model(core, source)
    assert (await variable(core, "time_of_day"))["value"] == "Afternoon"
    eng = core.routines
    ready.set()
    await until(lambda: eng.house.cover == 0)
    assert (await variable(core, "time_of_day"))["value"] == "Afternoon"
    clock.now = at("2026-12-07", "16:00")
    eng.house.cover = None
    eng.house.cloud_pending_until = clock() + 2
    await eng.tick()
    row = await variable(core, "time_of_day")
    assert row["value"] == "Evening"
    assert any(entry["basis"] == "latest" for entry in row["today"])


def test_dst_inversion_and_shifted_solar_weekday():
    definition = period(
        [
            {"value": "Day", "start": {"at": "01:00"}},
            {"value": "Night", "start": {"at": "01:30", "earliest": "02:30", "latest": "03:00"}},
        ]
    )
    gap = PeriodSchedule(definition, at("2026-03-08", "04:00"), ZONE, LOCATION, None, {})
    assert gap.current().value == "Day"
    assert gap.view()["problems"][0]["latest"].startswith("2026-03-08T03:00")

    friday = date(2026, 7, 3)
    shifted = sun_times(friday, *LOCATION, ZONE).sunset + timedelta(hours=4)
    assert shifted.weekday() == 5
    for weekday, wanted in (("fri", "Day"), ("sat", "Night")):
        definition = period(
            [
                {"value": "Day", "start": {"at": "07:00"}},
                {"value": "Night", "start": {"sun": "sunset", "offset": "4h"}, "days": [weekday]},
            ]
        )
        schedule = PeriodSchedule(definition, shifted.timestamp(), ZONE, LOCATION, None, {})
        assert schedule.current().value == wanted


async def test_due_expiry_is_observed_before_overwrite_and_schedules_timer(house):
    core, _, clock = house
    await activate_model(core)
    await activate(
        core,
        """
routine: home.expired_review
triggers: [{variable: {name: guests, to: false}}]
steps: [stop]
""",
    )
    await set_variable(core, "guests", True, until="1s")
    clock.advance(2)
    await set_variable(core, "guests", True)
    history = await core.call("claude", "home_variable_history", {"name": "guests"})
    assert [row["cause"] for row in history["history"][:2]] == ["claude", "expired"]
    assert len(core.routines.store.runs("home.expired_review")) == 1
    await set_variable(core, "guests", True, until="1s")
    assert core.routines.expiry_deadline == clock() + 1
    clock.advance(1)
    await until(lambda: core.routines.house.value("guests") is False)
    assert (await variable(core, "guests"))["value"] is False


async def test_bare_var_template_is_rejected_and_cannot_render_values(house):
    core, _, _ = house
    await activate_model(core)
    source = """
routine: home.template_review
triggers: [manual]
steps: [{notify: {message: "{{ var }}"}}]
"""
    for tool in ("routines_plan", "routines_propose"):
        result = await core.call("claude", tool, {"yaml": source})
        assert result["error"]["code"] == "invalid_routine"
        assert "var.<name>" in result["error"]["message"]
    assert render("{{ var }}", {"var": {"guests": True}}) == ""


async def test_literal_history_reference_is_checked_by_plans_and_model_approval(house):
    core, _, _ = house
    await activate_model(core)
    source = """
routine: home.history_review
triggers: [manual]
steps: [{call: {tool: home_variable_history, args: {name: guests}}}]
"""
    for tool in ("routines_plan", "routines_propose"):
        invalid = await core.call("claude", tool, {"yaml": source.replace("guests", "missing")})
        assert invalid["error"]["code"] == "invalid_routine"
        assert "unknown variable 'missing'" in invalid["error"]["message"]
    dynamic = await core.call(
        "claude", "routines_plan", {"yaml": source.replace("guests", '"{{ trigger.name }}"')}
    )
    assert dynamic["status"] == "ok"
    await activate(core, source)
    replacement = MODEL.replace("  guests: {label: Guests, type: switch, default: false}\n", "")
    reply = await approve_model(core, await propose_model(core, replacement))
    assert reply["error"]["code"] == "model_in_use"
    assert "unknown variable 'guests'" in reply["error"]["message"]


async def test_live_duration_bounds_are_checked_for_writes_plans_and_steps(house):
    core, _, _ = house
    await activate_model(core, MODEL.replace(", min: 30s, max: 30m", ""))
    source = """
routine: home.duration_review
triggers: [manual]
steps:
  - wait: {var: kitchen_off_delay}
  - home.set: {device: Kitchen/Main light, on: false}
"""
    value = await core.call(
        "claude", "home_variable_set", {"name": "kitchen_off_delay", "value": "0s"}
    )
    assert value["error"]["code"] == "invalid_variable_value"
    await activate(core, source)
    value = await core.call(
        "claude", "home_variable_set", {"name": "kitchen_off_delay", "value": "2d"}
    )
    assert value["error"]["code"] == "invalid_variable_value"
    assert "steps.0.wait" in value["error"]["message"]
    eng = core.routines
    eng.house.records["kitchen_off_delay"]["value"] = 0  # legacy stored value
    for args in ({"yaml": source}, {"routine": "home.duration_review"}):
        invalid = await core.call("claude", "routines_plan", args)
        assert "steps.0.wait" in invalid["error"]["message"]
    result = await core.call("claude", "routines_run", {"routine": "home.duration_review"})
    await until(lambda: eng.store.run(result["run_id"])["status"] == "failed")
    assert "positive duration" in eng.store.step(result["run_id"], "0")["error"]
    assert eng.store.step(result["run_id"], "1") is None


async def test_unrenderable_expiry_does_not_poison_current_value(house):
    core, _, _ = house
    await activate_model(core)
    result = await core.call(
        "claude",
        "home_variable_set",
        {"name": "guests", "value": False, "until": "9999-12-31T23:59:59-05:00"},
    )
    assert result["error"]["code"] == "invalid_variable_value"
    assert (await variable(core, "guests"))["until"] is None


async def test_battery_update_does_not_replace_detection_evidence(house):
    core, fake, clock = house
    fake.row("k-motion")["services"][0]["characteristics"].append(char("battery", "battery", 80))
    await activate_model(core)
    await sensor(core, fake, "motion", True)
    original = await variable(core, OCCUPANCY)
    clock.advance(10)
    await sensor(core, fake, "battery", 79)
    current = await variable(core, OCCUPANCY)
    assert current["last_occupied"] == original["last_occupied"]
    assert current["last_cause"] == original["last_cause"]


async def test_queued_transition_is_journaled_before_ack_and_survives_restart(house):
    core, _, clock = house
    await activate_model(core)
    name = "home.queued_review"
    await activate(
        core,
        f"""
routine: {name}
mode: queued
triggers: [manual, {{variable: {{name: guests, to: true}}}}]
steps: [{{wait: 1m}}]
""",
    )
    manual = await core.call("claude", "routines_run", {"routine": name})
    await until(lambda: core.routines.store.step(manual["run_id"], "0"))
    await set_variable(core, "guests", True)
    await until(lambda: not core.routines.house.store.pending())
    queued = core.routines.store.queued_runs(name)
    assert len(queued) == 1
    clock.advance(60)
    eng = await restart(core, clock)
    await until(lambda: eng.store.step(queued[0]["run_id"], "0"))
    assert eng.store.run(manual["run_id"])["status"] == "succeeded"
    assert eng.store.run(queued[0]["run_id"])["status"] == "running"
    assert len(eng.store.runs(name)) == 2


def reconnect_model(fused):
    return (
        MODEL.replace("type: occupancy", "type: occupancy\n    purpose: kitchen")
        if fused
        else MODEL
    )


async def occupancy_runs(core, routine=ROUTINE):
    result = await core.call("claude", "routines_runs", {"routine": routine})
    assert result["status"] == "ok", result
    return result["runs"]


@pytest.mark.parametrize("fused", [False, True], ids=["legacy", "fused"])
@pytest.mark.parametrize("restart_engine", [False, True], ids=["reconnect", "restart"])
@pytest.mark.parametrize("scenario", ["empty", "cleared", "still_detected"])
async def test_occupancy_restores_known_state_after_stream_reconciliation(
    house, monkeypatch, fused, restart_engine, scenario
):
    core, fake, clock = house
    await activate_model(core, reconnect_model(fused))
    await advance(core, clock, 150)
    if scenario != "empty":
        await sensor(core, fake, "motion", True)
    expected = "empty" if scenario == "empty" else "occupied"
    assert (await variable(core, OCCUPANCY))["value"] == expected
    await activate(
        core,
        f"""
routine: {ROUTINE}
triggers: [{{variable: {{name: {OCCUPANCY}}}}}]
steps: [{{home.set: {{device: Kitchen/Main light, on: false}}}}]
""",
    )
    eng = core.routines
    await until(lambda: not eng.tasks)
    saved = deepcopy(eng.house.records[OCCUPANCY])
    snapshot_started, finish_snapshot = asyncio.Event(), asyncio.Event()
    get = core.backends.get

    async def delayed_get(backend, path, **kwargs):
        if path == "/accessories" and core.routines.connected:
            snapshot_started.set()
            await finish_snapshot.wait()
        return await get(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "get", delayed_get)
    if restart_engine:
        await eng.close()
        eng = core.routines = RoutineEngine(core, clock)
        eng.zone = eng.evaluator.zone = ZONE
        eng.evaluator.location = LOCATION

        async def offline():
            raise CapabilityError("backend_down", "Fake HomeRelay offline")

        with monkeypatch.context() as outage:
            outage.setattr(eng, "stream_once", offline)
            await eng.start()
            assert not eng.connected
            assert (await variable(core, OCCUPANCY))["value"] == expected
            assert eng.house.records[OCCUPANCY] == saved
    else:
        fake.disconnect()
        await until(lambda: not eng.connected)
        assert (await variable(core, OCCUPANCY))["value"] == expected
        assert eng.house.records[OCCUPANCY] == saved

    try:
        await asyncio.wait_for(snapshot_started.wait(), 5)
        if scenario == "cleared":
            # The sensor cleared while disconnected. The new snapshot is still pending.
            fake.row("k-motion")["services"][0]["characteristics"][0]["value"] = False
        elif scenario == "empty":
            # A buffered blip must not drive a transition before the snapshot is reconciled.
            for reading in (True, False):
                fake.push("motion", reading, ts=datetime.fromtimestamp(clock(), UTC).isoformat())
            await until(lambda: len(eng.house_overlap or ()) == 2)
        await advance(core, clock, 180)
        assert (await variable(core, OCCUPANCY))["value"] == expected
        assert eng.house.records[OCCUPANCY] == saved
        assert await occupancy_runs(core) == []
    finally:
        finish_snapshot.set()
    await until(lambda: eng.house_snapshot_ready)
    assert (await variable(core, OCCUPANCY))["value"] == expected
    assert await occupancy_runs(core) == []
    await advance(core, clock, 149)
    assert (await variable(core, OCCUPANCY))["value"] == expected
    await advance(core, clock, 1)
    final = "occupied" if scenario == "still_detected" else "empty"
    assert (await variable(core, OCCUPANCY))["value"] == final
    await until(lambda: not eng.tasks)
    if scenario == "cleared":
        assert len(await occupancy_runs(core)) == 1
        assert len(fake.writes) == 1
    else:
        assert await occupancy_runs(core) == []
        assert fake.writes == []
        if scenario == "empty":
            await sensor(core, fake, "motion", True)
            await until(lambda: len(fake.writes) == 1)
            assert (await variable(core, OCCUPANCY))["value"] == "occupied"


@pytest.mark.parametrize("fused", [False, True], ids=["legacy", "fused"])
@pytest.mark.parametrize("reconnect", [False, True], ids=["live", "after-reconnect"])
async def test_unknown_transitions_are_audited_and_require_explicit_routine_filters(
    house, fused, reconnect
):
    core, fake, clock = house
    await activate_model(core, reconnect_model(fused))
    await advance(core, clock, 150)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await until(lambda: not core.routines.house.store.pending())
    filters = {
        "any_change": "",
        "to_occupied": ", to: occupied",
        "entered_unknown": ", to: unknown",
        "left_unknown": ", from: unknown",
    }
    for name, constraint in filters.items():
        await activate(
            core,
            f"""
routine: test.{name}
triggers: [{{variable: {{name: {OCCUPANCY}{constraint}}}}}]
steps: [{{home.set: {{device: Kitchen/Main light, on: true}}}}]
""",
        )

    await reach(core, fake, "k-motion", False)
    await reach(core, fake, "k-presence", False)
    if reconnect:
        eng = core.routines
        fake.disconnect()
        await until(lambda: not eng.connected)
        await advance(core, clock, 180)
        assert (await variable(core, OCCUPANCY))["value"] == "empty"
        await until(lambda: eng.house_snapshot_ready)
    await advance(core, clock, 120)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
    await advance(core, clock, 1)
    assert (await variable(core, OCCUPANCY))["value"] == "unknown"
    await until(lambda: len(fake.writes) >= 1)
    await reach(core, fake, "k-motion", True)
    assert (await variable(core, OCCUPANCY))["value"] == "unknown"
    await sensor(core, fake, "motion", True)
    assert (await variable(core, OCCUPANCY))["value"] == "occupied"
    await until(lambda: not core.routines.tasks)

    # Somebody walked in after the outage: that is an arrival, not a restart.
    assert len(await occupancy_runs(core, "test.any_change")) == 1
    assert len(await occupancy_runs(core, "test.to_occupied")) == 1
    assert len(await occupancy_runs(core, "test.entered_unknown")) == 1
    assert len(await occupancy_runs(core, "test.left_unknown")) == 1
    history = await core.call("claude", "home_variable_history", {"name": OCCUPANCY, "limit": 2})
    assert [(row["from"], row["to"]) for row in history["history"]] == [
        ("unknown", "occupied"),
        ("empty", "unknown"),
    ]
    journal = await core.call(
        "claude", "home_journal", {"room": OCCUPANCY, "kinds": ["variable"], "limit": 2}
    )
    assert journal["status"] == "ok", journal
    assert [(row["previous"], row["value"]) for row in journal["entries"]] == [
        ("unknown", "occupied"),
        ("empty", "unknown"),
    ]


@pytest.mark.parametrize(
    ("before", "gap", "after", "expected"),
    [
        ("empty", 60, "occupied", "empty"),
        ("empty", 50_000, "occupied", "empty"),
        ("empty", 60, "empty", "unknown"),
        ("occupied", 60, "empty", "occupied"),
        ("occupied", 60, "occupied", "unknown"),
        ("occupied", 50_000, "occupied", "empty"),
        (None, 60, "occupied", "unknown"),
    ],
)
async def test_an_outage_is_bridged_not_acted_on(house, before, gap, after, expected):
    core, _, clock = house
    await activate_model(core, reconnect_model(False))
    eng = core.routines
    definition, now = eng.house.definition(OCCUPANCY), clock()
    with eng.house.store.db as db:
        db.execute("DELETE FROM house_history WHERE name=?", (OCCUPANCY,))
        if before:
            db.execute(
                "INSERT INTO house_history (name, at, record) VALUES (?, ?, ?)",
                (OCCUPANCY, now - gap, json.dumps({"from": before, "to": "unknown"})),
            )
    event = {"name": OCCUPANCY, "old": "unknown", "new": after, "at": now}
    assert eng.bridge_gap(definition, event) == expected


async def test_reachable_sensors_without_fresh_readings_keep_last_value(house):
    core, fake, clock = house
    await activate_model(core)
    await advance(core, clock, 150)
    for aid in ("k-motion", "k-presence"):
        row = fake.row(aid)
        row["services"][0]["characteristics"][0]["value"] = None
    await core.routines.refresh_index()
    await advance(core, clock, 180)
    assert (await variable(core, OCCUPANCY))["value"] == "empty"
