"""Occupancy evidence, dog activity and holds through the fake HomeRelay."""

import json
from datetime import datetime

import pytest
import yaml

from switchboard.errors import CapabilityError
from switchboard.routines.engine import RoutineEngine
from switchboard.routines.house import iso
from switchboard.routines.rhythms import SLOTS

from . import test_house
from .test_house import (
    MODEL,
    ZONE,
    activate,
    activate_model,
    advance,
    char,
    home,  # noqa: F401
    reach,
    restart,
    sensor,
    service,
    set_variable,
    until,
    variable,
)

house = test_house.house
ROOM = "kitchen_occupied"
MOTION = """
routine: home.occupancy_v2
triggers:
  - variable: {name: kitchen_occupied, to: occupied}
  - device: {device: Kitchen/Motion, to: detected}
  - held: {device: Kitchen/Motion, is: detected, for: 2s}
steps:
  - home.set: {device: Kitchen/Main light, on: true}
"""


def model(*, person=None, **changes):
    data = yaml.safe_load(MODEL)
    data["variables"][ROOM].update({"sensors": ["Kitchen/Motion"], "hold": "10s"} | changes)
    if person is not None:
        data["person_home"] = person
    return yaml.safe_dump(data)


async def event(core, fake, cid, value, *, via="outside", skew=0, **extra):
    for row in fake.rows:
        for svc in row["services"]:
            for characteristic in svc["characteristics"]:
                if characteristic["id"] == cid:
                    characteristic["value"] = value
    seq = fake.push(
        cid,
        value,
        via=via,
        ts=datetime.fromtimestamp(core.routines.clock() + skew, ZONE).isoformat(),
        **extra,
    )
    await until(
        lambda: str(seq) in (core.routines.pending_seq, core.routines.store.meta("homerelay_seq"))
    )


async def room(core):
    return await variable(core, ROOM)


async def hold(core, on, **extra):
    result = await core.call(
        "claude", "home_occupancy_hold", {"room": "Kitchen", "on": on, **extra}
    )
    assert result["status"] == "ok", result
    return result["variable"]


async def rhythm(core, clock, prior):
    slots = {kind: [prior] * SLOTS for kind in ("weekday", "weekend")}
    core.routines.store.set_meta(
        "home_learning_day", datetime.fromtimestamp(clock(), ZONE).date().isoformat()
    )
    learner = core.routines.learner
    # Let an in-flight nightly run finish before seeding the test's slots.
    async with learner.feedback:
        learner.rhythms.replace([("room", ROOM, clock(), json.dumps({"slots": slots}))])


async def stuck_issues(core, **args):
    result = await core.call("claude", "home_issues", args)
    assert result["status"] == "ok", result
    return [item for item in result["issues"] if item["kind"] == "stuck_sensor"]


async def test_manual_light_evidence_decays_and_explains(house):
    core, fake, clock = house
    await activate_model(
        core, model(purpose="passage", evidence=[{"manual_lights": True, "weight": 0.9}])
    )
    await advance(core, clock, 10)
    assert (await room(core))["value"] == "empty"
    await event(core, fake, "main-on", True, via="automation")
    assert (await room(core))["value"] == "empty"
    await event(core, fake, "main-on", False, via="homerelay", by="Homeyy")
    entry = await room(core)
    assert entry["value"] == "occupied"
    assert entry["probability"] == 0.83
    assert entry["evidence"] == [{"label": "You turned Main light off", "age_s": 0}]
    assert entry["held_by"] is None and entry["gate"] is None
    await advance(core, clock, 45)
    entry = await room(core)
    assert entry["value"] == "occupied" and 0.5 < entry["probability"] < 0.55
    assert entry["evidence"][0]["age_s"] == 45
    await advance(core, clock, 40)
    assert (await room(core))["value"] == "occupied"
    await advance(core, clock, 30)
    assert (await room(core))["value"] == "occupied"
    await advance(core, clock, 10)
    assert (await room(core))["value"] == "empty"


async def test_weak_sensor_and_motion_blip_bridge_stillness(house):
    core, fake, clock = house
    await activate_model(
        core, model(purpose="passage", evidence=[{"device": "Kitchen/Presence", "weight": 0.3}])
    )
    await advance(core, clock, 10)
    await sensor(core, fake, "presence", 1)
    assert (await room(core))["value"] == "empty"
    await sensor(core, fake, "motion", True)
    await advance(core, clock, 1)
    await sensor(core, fake, "motion", False)
    assert (await room(core))["probability"] >= 0.5
    await advance(core, clock, 80)
    await sensor(core, fake, "presence", 1)  # Repeated report is not new evidence.
    entry = await room(core)
    assert entry["value"] == "occupied" and 0.3 < entry["probability"] < 0.5
    assert len(entry["evidence"]) == 2
    await advance(core, clock, 60)
    await advance(core, clock, 10)
    assert (await room(core))["value"] == "empty"


@pytest.mark.parametrize("prior", [0.05, 0.4, 0.6])
async def test_rhythm_requires_evidence_to_enter_or_hold_occupancy(house, prior):
    core, fake, clock = house
    await rhythm(core, clock, prior)
    await activate_model(
        core, model(purpose="passage", evidence=[{"manual_lights": True, "weight": 0.9}])
    )
    await advance(core, clock, 10)
    entry = await room(core)
    assert (entry["value"], entry["probability"]) == ("empty", 0.0)
    await event(core, fake, "main-on", True)
    entry = await room(core)
    assert entry["value"] == "occupied" and entry["probability"] >= 0.5
    await advance(core, clock, 600)
    assert (await room(core))["value"] == "occupied"  # Clear hold has just started.
    await advance(core, clock, 10)
    entry = await room(core)
    assert (entry["value"], entry["probability"], entry["evidence"]) == ("empty", 0.0, [])


@pytest.mark.parametrize(
    ("prior", "weak_score", "motion_score", "half_life_score"),
    [
        (0.05, 0.12, 0.59, 0.22),
        (0.6, 0.47, 0.90, 0.63),
    ],
)
async def test_weak_evidence_and_motion_decay_at_prior_extremes(
    house, prior, weak_score, motion_score, half_life_score
):
    core, fake, clock = house
    await rhythm(core, clock, prior)
    await activate_model(
        core, model(purpose="kitchen", evidence=[{"device": "Kitchen/Presence", "weight": 0.3}])
    )
    await advance(core, clock, 10)
    await sensor(core, fake, "presence", 1)
    entry = await room(core)
    assert (entry["value"], entry["probability"]) == ("empty", weak_score)
    await sensor(core, fake, "presence", 0)
    await advance(core, clock, 2500)
    await sensor(core, fake, "motion", True)
    assert (await room(core))["value"] == "occupied"
    await sensor(core, fake, "motion", False)
    entry = await room(core)
    assert (entry["value"], entry["probability"]) == ("occupied", motion_score)
    await advance(core, clock, 240)
    assert (await room(core))["probability"] == half_life_score


async def test_explanations_show_only_top_five_contributors(house):
    core, fake, _ = house
    names = [f"Presence {n}" for n in range(6)]
    fake.rows += [
        service(
            f"presence-{n}", name, "occupancySensor", char(f"presence-value-{n}", "occupancy", 1)
        )
        for n, name in enumerate(names)
    ]
    await core.routines.refresh_index()
    await activate_model(
        core,
        model(
            evidence=[
                {"device": f"Kitchen/{name}", "weight": (i + 1) / 10}
                for i, name in enumerate(names)
            ]
        ),
    )
    entry = await room(core)
    assert entry["value"] == "occupied"
    assert entry["probability"] == round(entry["probability"], 2)
    assert entry["evidence"] == [
        {"label": f"{name} detected", "age_s": 0} for name in reversed(names[1:])
    ]


async def test_stuck_sensor_opens_one_issue_and_recovers_after_clear(house):
    core, fake, clock = house
    await activate_model(core, model(max_without_evidence="1m"))
    await sensor(core, fake, "motion", True)
    assert (await room(core))["probability"] == 1.0
    await advance(core, clock, 35)
    await sensor(core, fake, "motion", True)
    await restart(core, clock)
    await advance(core, clock, 26)
    assert (await room(core))["value"] == "empty"
    issues = await stuck_issues(core, status="open")
    assert len(issues) == 1
    updated = await core.call(
        "claude", "home_issue_update", {"id": issues[0]["id"], "note": "Checking the sensor"}
    )
    assert updated["status"] == "ok" and updated["issue"]["kind"] == "stuck_sensor", updated
    await sensor(core, fake, "motion", True)
    assert (await room(core))["value"] == "empty"
    await sensor(core, fake, "motion", False)
    await sensor(core, fake, "motion", True)
    assert (await room(core))["value"] == "occupied"
    resolved = await stuck_issues(core, status="resolved")
    assert [item["id"] for item in resolved] == [issues[0]["id"]]


async def test_hold_on_off_expiry_restart_and_scope(house):
    core, fake, clock = house
    await activate_model(core, model())
    await advance(core, clock, 10)
    denied = await core.call("dot", "home_occupancy_hold", {"room": "Kitchen", "on": True})
    assert denied["error"]["code"] == "scope_denied", denied
    entry = await hold(core, True)
    assert entry["value"] == "occupied" and entry["held_by"] == "claude"
    await restart(core, clock)
    assert (await room(core))["held_by"] == "claude"
    entry = await hold(core, False)
    assert entry["held_by"] is None and entry["value"] == "empty"
    assert (await hold(core, True, until="5s"))["held_until"] is not None
    clock.advance(5)
    entry = await room(core)  # Expiry also runs between ticks.
    assert entry["held_by"] is None and entry["value"] == "empty"


async def test_person_away_grace_dog_journal_and_hold_release(house):
    core, fake, clock = house
    await activate_model(
        core,
        model(
            person={
                "grace": "10s",
                "sources": [
                    {"variable": "house_mode", "away_values": ["Away", "Vacation"]},
                    {"manual_actions": True},
                ],
            }
        ),
    )
    await hold(core, True)
    await set_variable(core, "house_mode", "Away")
    await advance(core, clock, 9)
    assert (await variable(core, "person_home"))["value"] != "away"
    assert (await room(core))["held_by"] == "claude"
    await advance(core, clock, 1)
    assert (await variable(core, "person_home"))["value"] == "away"
    assert (await room(core))["held_by"] is None
    await activate(core, MOTION)
    await sensor(core, fake, "motion", True)
    assert (await room(core))["value"] == "empty"
    assert (await room(core))["gate"] == "away"
    await advance(core, clock, 6)
    await sensor(core, fake, "motion", False)
    journal = await core.call("claude", "home_journal", {"kinds": ["dog"], "room": "Kitchen"})
    assert journal["status"] == "ok", journal
    assert [(row["room"], row["duration_s"]) for row in journal["entries"]] == [(ROOM, 6)]
    assert not fake.writes
    assert not core.routines.store.open_runs()
    await event(core, fake, "main-on", True, via="outside")
    assert (await variable(core, "person_home"))["value"] == "home"
    assert (await room(core))["gate"] == "home"


async def test_state_source_and_outside_unlock(house):
    core, fake, clock = house
    fake.rows.append(service("k-lock", "Lock", "lock", char("lock-state", "lockState", 1)))
    await core.routines.refresh_index()
    source = model(
        person={
            "grace": "10s",
            "sources": [
                {"state": "States/Guest mode"},
                {"door_lock": "Kitchen/Lock"},
            ],
        },
        person_gate=False,
    )
    await activate_model(core, source)
    assert (await variable(core, "person_home"))["value"] == "unknown"
    await advance(core, clock, 10)
    assert (await variable(core, "person_home"))["value"] == "away"
    await event(core, fake, "lock-state", 0, via="automation")
    assert (await variable(core, "person_home"))["value"] == "away"
    await event(core, fake, "lock-state", 1)
    await event(core, fake, "lock-state", 0, skew=5)
    assert (await variable(core, "person_home"))["value"] == "home"
    await advance(core, clock, 121)
    assert (await variable(core, "person_home"))["value"] == "away"
    await core.routines.on_event(
        {
            "type": "characteristic",
            "accessoryId": "state:guest-mode",
            "characteristicId": "state:guest-mode:on",
            "origin": "bridge",
            "value": True,
        }
    )
    assert (await variable(core, "person_home"))["value"] == "home"
    assert (await room(core))["gate"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"purpose": "ballroom"},
        {"person_gate": "true"},
        {"max_without_evidence": -1},
        {"evidence": [{"manual_lights": True, "weight": 1.1}]},
        {"evidence": [{"device": "Kitchen/Presence", "weight": 0.2, "decay": "0s"}]},
        {"evidence": [{"device": "Kitchen/Sink bulb", "weight": 0.5}]},
    ],
)
async def test_invalid_occupancy_model(house, changes):
    core, _, _ = house
    result = await core.call("claude", "home_model_plan", {"yaml": model(**changes)})
    assert result["error"]["code"] == "invalid_model", result


def person_by_mode(*, grace="0s"):
    return {"grace": grace, "sources": [{"variable": "house_mode", "away_values": ["Away"]}]}


@pytest.mark.parametrize("weighted", [False, True])
async def test_arrival_reuses_a_still_detected_dog_sensor(house, weighted):
    core, fake, _ = house
    extras = {"evidence": [{"device": "Kitchen/Presence", "weight": 0.9}]} if weighted else {}
    await activate_model(core, model(person=person_by_mode(), **extras))
    await set_variable(core, "house_mode", "Away")
    cid = "presence" if weighted else "motion"
    await sensor(core, fake, cid, True)
    assert (await room(core))["value"] == "empty"
    await set_variable(core, "house_mode", "Home")
    entry = await room(core)
    assert (entry["gate"], entry["value"]) == ("home", "occupied")
    assert not core.routines.house.occupancies.suppress_motion(cid)


async def test_departure_keeps_stale_detection_out_of_dog_journal(house):
    core, fake, clock = house
    await activate_model(core, model(person=person_by_mode(), max_without_evidence="10s"))
    await sensor(core, fake, "motion", True)
    before = (await room(core))["last_cause"]
    await advance(core, clock, 11)
    await set_variable(core, "house_mode", "Away")
    await sensor(core, fake, "motion", True)
    assert (await room(core))["last_cause"] == before
    result = await core.call("claude", "home_journal", {"kinds": ["dog"], "room": "Kitchen"})
    assert result["status"] == "ok" and result["entries"] == [], result


async def test_offline_restart_preserves_away_and_does_not_restart_grace(house, monkeypatch):
    core, fake, clock = house
    await activate_model(
        core,
        model(
            person={
                "grace": "10s",
                "sources": [{"state": "States/Guest mode"}],
            }
        ),
    )
    await advance(core, clock, 10)
    saved = core.routines.house.records["person_home"].copy()
    assert saved["value"] == "away"
    await core.routines.close()
    eng = core.routines = RoutineEngine(core, clock)
    eng.zone = eng.evaluator.zone = ZONE
    real_stream = eng.stream_once

    async def offline():
        raise CapabilityError("backend_down", "Fake HomeRelay offline")

    with monkeypatch.context() as outage:
        outage.setattr(eng, "stream_once", offline)
        await eng.start()
        assert (await variable(core, "person_home"))["value"] == "away"
        assert eng.house.records["person_home"] == saved
        denied = await core.call("claude", "home_occupancy_hold", {"room": ROOM, "on": True})
        assert denied["error"]["code"] == "blocked", denied

    assert eng.stream_once == real_stream
    await until(lambda: eng.house_snapshot_ready)
    await sensor(core, fake, "motion", True)
    assert (await room(core))["value"] == "empty"
    assert eng.house.records["person_home"]["away_since"] == saved["away_since"]


async def test_unresolved_state_preserves_arrival_and_away_timers(house):
    core, fake, clock = house
    await activate_model(
        core,
        model(
            person={
                "grace": "10s",
                "sources": [{"state": "States/Guest mode"}, {"manual_actions": True}],
            }
        ),
    )
    await advance(core, clock, 10)
    await event(core, fake, "main-on", True)
    saved = core.routines.house.records["person_home"].copy()
    assert saved["value"] == "home" and saved["arrival"] is not None
    states = fake.states[:]
    fake.states.clear()
    await core.routines.refresh_index()
    await advance(core, clock, 121)
    assert (await variable(core, "person_home"))["value"] == "home"
    assert core.routines.house.records["person_home"] == saved
    fake.states[:] = states
    await core.routines.refresh_index()
    assert (await variable(core, "person_home"))["value"] == "away"


async def test_returning_evidence_sensor_counts_first_report_even_with_unchanged_value(house):
    core, fake, clock = house
    await activate_model(core, model(evidence=[{"device": "Kitchen/Presence", "weight": 0.9}]))
    await sensor(core, fake, "presence", 1)
    assert (await room(core))["evidence"]
    await reach(core, fake, "k-presence", False)
    await advance(core, clock, 10)
    assert (await room(core))["evidence"] == []
    await reach(core, fake, "k-presence", True)
    assert (await room(core))["evidence"] == []
    await sensor(core, fake, "presence", 1)
    assert (await room(core))["evidence"] == [{"label": "Presence detected", "age_s": 0}]


async def test_rhythm_cache_reuses_slots_and_invalidates_after_replace_and_forget(house):
    core, fake, clock = house
    await activate_model(core, model(evidence=[{"manual_lights": True, "weight": 0.9}]))
    await rhythm(core, clock, 0.05)
    selects = []
    db = core.storage.db

    def trace(sql):
        if "SELECT data FROM home_rhythms" in sql:
            selects.append(sql)

    db.set_trace_callback(trace)
    try:
        await event(core, fake, "main-on", True)
        low = (await room(core))["probability"]
        assert (await room(core))["probability"] == low
        assert len(selects) == 1
        await rhythm(core, clock, 0.6)
        high = (await room(core))["probability"]
        assert high > low and len(selects) == 2
        forgotten = await core.call(
            "owner", "home_journal_forget", {"from": iso(clock() - 1), "to": iso(clock() + 1)}
        )
        assert forgotten["status"] == "ok", forgotten
        assert low < (await room(core))["probability"] < high
        assert len(selects) == 3
    finally:
        db.set_trace_callback(None)


async def test_event_routing_skips_repeats_and_limits_work_to_affected_rooms(house, monkeypatch):
    core, fake, _ = house
    office = service("o-motion", "Motion", "motionSensor", char("office-motion", "motion", False))
    office["room"] = "Office"
    fake.rows.append(office)
    fake.rows.append(
        service(
            "k-temp",
            "Temperature",
            "temperatureSensor",
            char("temperature", "currentTemperature", 20),
        )
    )
    await core.routines.refresh_index()
    source = yaml.safe_load(model(evidence=[{"manual_lights": True, "weight": 0.9}]))
    source["variables"]["office_occupied"] = {
        "label": "Office",
        "type": "occupancy",
        "purpose": "office",
        "sensors": ["Office/Motion"],
        "hold": "10s",
    }
    await activate_model(core, yaml.safe_dump(source))
    fusion = core.routines.house.occupancies
    evaluate = fusion.room
    evaluated = []

    def track(name, *args, **kwargs):
        if kwargs.get("sensor_ts") is not None:
            evaluated.append(name)
        return evaluate(name, *args, **kwargs)

    monkeypatch.setattr(fusion, "room", track)
    await sensor(core, fake, "temperature", 21)
    await sensor(core, fake, "motion", False)
    assert evaluated == []
    await event(core, fake, "main-on", True)
    assert evaluated == [ROOM]
    evaluated.clear()
    await sensor(core, fake, "office-motion", True)
    assert evaluated == ["office_occupied"]


async def test_probability_ages_on_reads_and_ticks_without_writing_house_values(house):
    core, fake, clock = house
    await activate_model(
        core, model(purpose="passage", evidence=[{"manual_lights": True, "weight": 0.9}])
    )
    await event(core, fake, "main-on", True)
    initial = await room(core)
    writes = []
    db = core.storage.db

    def trace(sql):
        if "INSERT INTO house_values" in sql:
            writes.append(sql)

    db.set_trace_callback(trace)
    try:
        await advance(core, clock, 15)
        ticked = await room(core)
        clock.advance(10)
        read = await room(core)
        assert initial["probability"] > ticked["probability"] > read["probability"]
        assert initial["value"] == ticked["value"] == read["value"] == "occupied"
        assert read["evidence"][0]["age_s"] == 25
        assert writes == []
    finally:
        db.set_trace_callback(None)


async def test_group_selector_keeps_independent_evidence_through_reachability_loss(house):
    core, fake, _ = house
    fake.rows.append(
        service("k-other", "Other presence", "occupancySensor", char("other", "occupancy", 0))
    )
    await core.routines.refresh_index()
    await activate_model(
        core,
        model(
            evidence=[
                {"device": {"room": "Kitchen", "type": "occupancy"}, "weight": 0.3},
            ]
        ),
    )
    await sensor(core, fake, "presence", 1)
    await sensor(core, fake, "other", 1)
    entry = await room(core)
    assert {item["label"] for item in entry["evidence"]} == {
        "Presence detected",
        "Other presence detected",
    }
    await reach(core, fake, "k-other", False)
    assert (await room(core))["evidence"] == [{"label": "Presence detected", "age_s": 0}]


async def test_gated_legacy_room_keeps_detection_metadata_after_ignored_reports(house):
    core, fake, clock = house
    await activate_model(
        core, model(person=person_by_mode(), sensors=["Kitchen/Motion", "Kitchen/Presence"])
    )
    await event(core, fake, "motion", True, skew=-2)
    initial = await room(core)
    assert initial["last_occupied"] == iso(clock() - 2)
    assert initial["last_cause"] == {"sensor": "Kitchen/Motion", "ts": iso(clock() - 2)}
    assert core.routines.house.records[ROOM]["evidence"]["last_reading"] == "detected"
    await sensor(core, fake, "presence", 1)
    presence = (await room(core))["last_cause"]
    await sensor(core, fake, "motion", False)
    assert (await room(core))["last_cause"] == presence
    await advance(core, clock, 1)
    await sensor(core, fake, "presence", 0)
    cleared = await room(core)
    assert cleared["last_cause"] == {"sensor": "Kitchen/Presence", "ts": iso(clock())}
    assert core.routines.house.records[ROOM]["evidence"]["last_reading"] == "cleared"
    await advance(core, clock, 11)
    await sensor(core, fake, "motion", False)
    assert (await room(core))["last_cause"] == cleared["last_cause"]
    await set_variable(core, "house_mode", "Away")
    await sensor(core, fake, "motion", True)
    assert (await room(core))["last_cause"] == cleared["last_cause"]


async def test_gated_room_preserves_all_clear_with_old_zero_duration_record(house):
    core, fake, clock = house
    await activate_model(core, model(person=person_by_mode(), hold={"var": "kitchen_off_delay"}))
    await sensor(core, fake, "motion", True)
    house_state = core.routines.house
    house_state.update("kitchen_off_delay", 0, clock(), "legacy")
    await sensor(core, fake, "motion", False)
    await advance(core, clock, 30)
    assert (await room(core))["value"] == "occupied"


@pytest.mark.parametrize("edit", ["label", "sensor", "variable"])
async def test_stuck_issue_resolves_after_model_edit_or_removal(house, edit):
    core, fake, clock = house
    original = model(max_without_evidence="10s")
    await activate_model(core, original)
    await sensor(core, fake, "motion", True)
    await advance(core, clock, 11)
    (issue,) = await stuck_issues(core, status="open")
    revised = yaml.safe_load(original)
    if edit == "label":
        revised["variables"][ROOM]["label"] = "Updated Kitchen"
    elif edit == "sensor":
        revised["variables"][ROOM]["sensors"] = ["Kitchen/Presence"]
    else:
        revised["variables"].pop(ROOM)
    await activate_model(core, yaml.safe_dump(revised))
    if edit == "label":
        assert (await room(core))["value"] == "empty"
        await sensor(core, fake, "motion", False)
    resolved = await stuck_issues(core, status="resolved")
    assert [item["id"] for item in resolved] == [issue["id"]]


async def test_door_evidence_requires_human_attribution(house):
    core, fake, clock = house
    fake.rows.append(service("k-lock", "Lock", "lock", char("lock-state", "lockState", 1)))
    await core.routines.refresh_index()
    await activate_model(core, model(evidence=[{"device": "Kitchen/Lock", "weight": 0.9}]))
    await advance(core, clock, 10)
    await activate(
        core,
        """
routine: home.lock_attribution
triggers: [manual]
steps:
  - home.set: {device: Kitchen/Main light, on: true}
""",
    )
    run = await core.call("claude", "routines_run", {"routine": "home.lock_attribution"})
    assert "run_id" in run, run
    await event(core, fake, "lock-state", 0, via="homerelay", cause=f"routine:{run['run_id']}")
    assert (await room(core))["evidence"] == []
    await event(core, fake, "lock-state", 1, via="automation")
    assert (await room(core))["evidence"] == []
    await event(core, fake, "lock-state", 0, via=None)
    assert (await room(core))["evidence"] == []
    await event(core, fake, "lock-state", 1, via="homerelay", by="Homeyy")
    assert (await room(core))["value"] == "occupied"


async def test_five_seconds_of_future_clock_skew_for_manual_actions(house):
    core, fake, clock = house
    await activate_model(
        core,
        model(
            person={"sources": [{"manual_actions": True}]},
            evidence=[{"manual_lights": True, "weight": 0.9}],
        ),
    )
    await advance(core, clock, 10)
    await event(core, fake, "main-on", True, skew=6)
    assert (await variable(core, "person_home"))["value"] == "unknown"
    assert (await room(core))["value"] == "empty"
    await event(core, fake, "main-on", False, skew=5)
    assert (await variable(core, "person_home"))["value"] == "home"
    entry = await room(core)
    assert entry["value"] == "occupied"
    assert entry["evidence"] == [{"label": "You turned Main light off", "age_s": 0}]
