"""Regression coverage for the small routine-engine reliability subset."""

import asyncio
import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from switchboard.routines.evaluate import HomeIndex
from switchboard.routines.language import parse, routine_steps
from switchboard.routines.learner import LearningAnalysis
from switchboard.routines.model import parse_model

from .test_home_learning import journal
from .test_house import MODEL, activate_model, advance, char, sensor, service, set_variable
from .test_house import home as home
from .test_house import house as house
from .test_occupancy import ROOM, event
from .test_routines import activate, until
from .test_scenes import MODEL as SCENE_MODEL
from .test_scenes import activate_model as activate_scene_model
from .test_scenes import light
from .test_scenes import scene_home as scene_home

LIVE_CONFIG = Path(
    os.environ.get("SWITCHBOARD_LIVE_ROUTINES_DIR", Path.home() / "workspace/docs/home-automation")
)
PLAN_FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture
def live_config():
    if not LIVE_CONFIG.is_dir():
        pytest.skip("Live YAML checkout unavailable; set SWITCHBOARD_LIVE_ROUTINES_DIR")
    return LIVE_CONFIG


def frame(cid, value, **extra):
    return {
        "type": "characteristic",
        "characteristicId": cid,
        "origin": "notification",
        "value": value,
        **extra,
    }


async def test_scene_colour_echo_does_not_stop_evening_fade_or_latch_presence(
    scene_home, monkeypatch
):
    core, relay, clock = scene_home
    engine = core.routines
    runtime = engine.scene_engine
    relay.rows[1]["services"][0]["characteristics"].extend(
        [char("c-hue", "hue", 20, True), char("c-sat", "saturation", 10, True)]
    )
    relay.states.append({"id": "home-presence", "name": "Home Presence", "on": False})
    await engine.refresh_index()
    source = SCENE_MODEL.replace("    adaptive: true", "    adaptive: true\n    fade: 8s")
    source += """
person_home:
  grace: 10m
  sources: [{state: States/Home Presence}, {manual_actions: true}]
"""
    relay.characteristic("c-on")["value"] = True
    await engine.refresh_index()
    await activate_scene_model(core, source)
    emitted = False

    async def sleep(delay):
        nonlocal emitted
        await clock.sleep(delay)
        if not emitted:
            emitted = True
            assert any(cid == "c-temp" for _, cid, _, _ in relay.writes)
            relay.update("c-hue", 40, via="outside")
            relay.update("c-sat", 50, via="outside")
            await until(lambda: engine.index.chars["c-sat"]["value"] == 50)

    monkeypatch.setattr(runtime, "sleep", sleep)
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert emitted
    assert engine.house.records["person_home"]["arrival"] is None
    assert "light-1" not in runtime.manual_until
    assert relay.characteristic("c-bri")["value"] == 70
    assert not result["interrupted"]
    clock.advance(3)
    relay.update("c-bri", 35, via="outside")
    await until(lambda: engine.index.chars["c-bri"]["value"] == 35)
    assert engine.house.records["person_home"]["arrival"] == clock()
    assert "light-1" in runtime.manual_until


@pytest.mark.parametrize("invalid_receipt", [False, True])
async def test_rejected_colour_write_does_not_hide_manual_hue(
    scene_home, monkeypatch, invalid_receipt
):
    core, relay, clock = scene_home
    engine = core.routines
    relay.rows[1]["services"][0]["characteristics"].append(char("c-hue", "hue", 20, True))
    relay.characteristic("c-on")["value"] = True
    relay.states.append({"id": "home-presence", "name": "Home Presence", "on": False})
    await engine.refresh_index()
    await activate_scene_model(
        core,
        SCENE_MODEL
        + """
person_home:
  grace: 10m
  sources: [{state: States/Home Presence}, {manual_actions: true}]
""",
    )
    await advance(core, clock, 601)
    assert engine.house.value("person_home") == "away"
    if invalid_receipt:
        request = core.backends.request

        async def wrong_receipt(backend, path, **kwargs):
            if path == "/characteristics/c-temp" and kwargs.get("method") == "PUT":
                return {"id": "other-characteristic"}
            return await request(backend, path, **kwargs)

        monkeypatch.setattr(core.backends, "request", wrong_receipt)
    else:
        relay.failed_writes.add("c-temp")

    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "partial"
    assert result["interrupted"] == ["light-1"]

    clock.advance(3)
    relay.update("c-hue", 75, via="outside")
    await until(lambda: engine.index.chars["c-hue"]["value"] == 75)
    assert engine.house.records["person_home"]["arrival"] == clock()
    assert "light-1" in engine.scene_engine.manual_until


async def test_evening_failure_stops_tv_dimming_and_runs_failure_handling(scene_home):
    core, relay, _ = scene_home
    engine = core.routines
    relay.rows.extend(
        light(aid, name, "Hall", on=True, brightness=40)
        for aid, name in (("back-a", "Back Lamp A"), ("back-b", "Back Lamp B"))
    )
    relay.states.extend(
        [
            {"id": "tv-playing", "name": "TV Playing", "kind": "switch", "on": True},
            {"id": "cleanup-ran", "name": "Cleanup Ran", "kind": "switch", "on": False},
        ]
    )
    await engine.refresh_index()
    await activate_scene_model(core, SCENE_MODEL)
    await activate(
        core,
        """routine: home.evening_scene
triggers: [manual]
steps:
  - scene.run: {scene: evening}
  - if: {device: States/TV Playing, is: on}
    then:
      - home.set: {device: Hall/Back Lamp A, brightness: 1}
      - home.set: {device: Hall/Back Lamp B, brightness: 1}
on_error:
  notify: true
  steps: [{state.set: {state: Cleanup Ran, on: true}}]
""",
    )
    relay.failed_writes.add("c-temp")
    run_id = (await core.call("claude", "routines_run", {"routine": "home.evening_scene"}))[
        "run_id"
    ]
    await until(lambda: engine.store.run(run_id)["finished_at"] is not None)

    assert engine.store.run(run_id)["status"] == "failed"
    failed = engine.store.step(run_id, "0")
    assert failed["status"] == "failed"
    assert "Hall/Ceiling" in failed["error"]
    assert failed["output"]["interrupted"] == ["light-1"]
    assert {"back-a", "back-b"} <= set(failed["output"]["applied"])
    assert engine.store.step(run_id, "1") is None
    for aid in ("back-a", "back-b"):
        assert relay.characteristic(f"{aid}-brightness")["value"] == 70
    assert relay.states[-1]["on"] is True
    assert engine.store.step(run_id, "on_error.0")["status"] == "done"
    notice = engine.store.db.execute(
        "SELECT title, message FROM home_notifications WHERE source=?",
        (f"routine:{run_id}:failure",),
    ).fetchone()
    assert notice["title"] == "Routine home.evening_scene failed"
    assert "Hall/Ceiling" in notice["message"]
    assert engine.store.counts_as_failure(run_id)


@pytest.mark.parametrize("source", ["manual", "unlock", "wifi"])
async def test_live_presence_return_routine_fires_during_grace(house, live_config, source):
    core, relay, clock = house
    engine = core.routines
    for sid, name, on in (
        ("home-presence", "Home Presence", True),
        ("phone-wifi", "Phone on Wi-Fi", False),
    ):
        relay.states.append({"id": sid, "name": name, "kind": "switch", "on": on})
    relay.rows.append(service("lock", "Main Door", "lockMechanism", char("bolt", "lockState", 1)))
    await engine.refresh_index()
    await activate_model(
        core,
        MODEL
        + """
person_home:
  grace: 10m
  sources:
    - {state: States/Home Presence}
    - {manual_actions: true}
    - {door_lock: Kitchen/Main Door}
""",
    )
    await until(lambda: not engine.house.store.pending())
    source_yaml = (live_config / "routines/presence_return.yaml").read_text()
    source_yaml = source_yaml.replace(
        "\ntriggers:\n", "\ntriggers:\n  - event: {name: returned}\n", 1
    )
    await activate(core, source_yaml)
    relay.states[-2]["on"] = False
    await engine.on_event(frame("state:home-presence:on", False))
    assert engine.house.value("person_home") == "home"
    presence_seq = engine.house.records["person_home"]["seq"]
    assert not engine.store.runs("home.presence_return")
    if source == "manual":
        # A changed value three seconds after a real engine write is still manual.
        await activate(
            core,
            """routine: test.set_brightness
triggers: [manual]
steps: [{home.set: {device: Kitchen/Sink bulb, brightness: 20}}]
""",
        )
        run = await core.call("claude", "routines_run", {"routine": "test.set_brightness"})
        await until(lambda: engine.store.run(run["run_id"])["status"] == "succeeded")
        cause = f"routine:{run['run_id']}"
        await event(
            core, relay, "sink-bri", 20, via="homerelay", by="switchboard-control", cause=cause
        )
        assert not engine.store.runs("home.presence_return")
        clock.advance(3)
        await event(core, relay, "sink-bri", 35)
    elif source == "unlock":
        await event(core, relay, "bolt", 0)
    else:
        # Let the event be the only matching trigger while retaining the real YAML.
        # HomeRelay's normal State frame also reaches the ordinary device trigger.
        engine.device_watch.pop("state:phone-wifi:on")
        relay.states[-1]["on"] = True
        await engine.on_event(frame("state:phone-wifi:on", True))

    await until(lambda: relay.states[-2]["on"], seconds=0.5)
    run = engine.store.runs("home.presence_return")[0]
    assert run["trigger"]["event"] == "returned"
    assert engine.house.value("person_home") == "home"
    assert engine.house.records["person_home"]["seq"] == presence_seq


@pytest.mark.parametrize("mode", ["run", "undo", "toggle_restore", "routine"])
async def test_scene_reports_partial_device_results_without_resending(
    scene_home, monkeypatch, mode
):
    core, relay, _ = scene_home
    engine = core.routines
    await activate_scene_model(core)
    if mode in {"undo", "toggle_restore"}:
        first = await core.call("claude", "home_scene_run", {"scene": "evening"})
        assert first["status"] == "ok"
        await until(lambda: engine.index.chars["sw-on"]["value"] is False)
    if mode == "routine":
        await activate(
            core,
            """routine: test.scene
triggers: [manual]
steps: [{scene.run: {scene: evening}}]
""",
        )

    request = core.backends.request
    attempts = []

    async def fail_brightness(backend, path, **kwargs):
        if path == "/characteristics/c-bri" and kwargs.get("method") == "PUT":
            attempts.append(kwargs["payload"]["value"])
            relay.failed_writes.add("c-bri")
        return await request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", fail_brightness)
    if mode == "routine":
        result = await core.call("claude", "routines_run", {"routine": "test.scene"})
        rid = result["run_id"]
        await until(lambda: engine.store.run(rid)["finished_at"] is not None)
        assert engine.store.run(rid)["status"] == "failed"
        result = engine.store.step(rid, "0")["output"]
    else:
        args = {"scene": "evening"}
        if mode == "toggle_restore":
            args["toggle"] = True
        tool = "home_scene_undo" if mode == "undo" else "home_scene_run"
        result = await core.call("claude", tool, args)
    assert attempts == ([10] if mode in {"undo", "toggle_restore"} else [70])
    assert result["mode"] == (mode if mode in {"undo", "toggle_restore"} else "run")
    assert result["skipped"] == []
    assert result["status"] == "partial"
    assert set(result["applied"]) == {"adaptive", "sw"}
    assert result["interrupted"] == ["light-1"]


async def test_scene_undo_reports_an_unreachable_device(scene_home):
    core, relay, _ = scene_home
    await activate_scene_model(core)
    assert (await core.call("claude", "home_scene_run", {"scene": "evening"}))["status"] == "ok"
    relay.row("light-1")["reachable"] = False
    relay.failed_writes.add("c-bri")
    await core.routines.refresh_index()
    result = await core.call("claude", "home_scene_undo", {"scene": "evening"})
    assert result["status"] == "partial"
    assert result["applied"] == ["adaptive", "sw"]
    assert result["skipped"] == []
    assert result["interrupted"] == ["light-1"]


async def test_false_off_collects_five_minutes_at_historical_hold(house, monkeypatch):
    core, relay, clock = house
    engine = core.routines
    await activate_model(core)
    await activate(
        core,
        """routine: test.power_off
triggers: [{variable: {name: kitchen_occupied, to: empty}}]
steps: [{home.set: {device: Kitchen/Main light, on: false}}]
""",
    )
    request = core.backends.request

    async def change_hold_before_receipt(backend, path, **kwargs):
        if path == "/accessories/k-main" and kwargs.get("payload") == {"on": False}:
            await set_variable(core, "kitchen_off_delay", "30s")
        return await request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", change_hold_before_receipt)
    trigger = engine.trigger_info("test.power_off", 0, name=ROOM, old="occupied", value="empty")
    run_id = await engine.fire("test.power_off", trigger, None)
    assert run_id
    await until(lambda: engine.store.run(run_id)["status"] == "succeeded")
    assert engine.house.value("kitchen_off_delay") == 30
    await advance(core, clock, 300)
    await sensor(core, relay, "motion", True)
    await sensor(core, relay, "presence", 1)
    rows = (await journal(core, kinds=["false_off"]))["entries"]
    assert [(row["gap_s"], row["hold_s"]) for row in rows] == [(300, 150)]


def test_false_off_targets_use_comparable_historical_cohorts(house):
    core, _, clock = house
    analysis = LearningAnalysis(core.routines)
    analysis.model = parse_model(MODEL)
    analysis.values = {"kitchen_off_delay": 150}
    rows = [
        {
            "at": clock() - age * 86400,
            "room": ROOM,
            "routine": "test.off",
            "hold_s": hold,
            "gap_s": gap,
        }
        for hold, age, gap in (
            (150, 0, 10),
            (150, 1, 20),
            (150, 14, 91),
            (150, 15, 300),
            (240, 0, 10),
            (240, 1, 20),
            (240, 14, 240),
            (300, 1, 10),
            (300, 2, 20),
            (300, 15, 30),
            (None, 0, 10),
            (None, 1, 20),
            (None, 2, 30),
        )
    ]
    patterns = list(analysis.false_off_patterns({"false_off": rows}, clock()))
    assert {p.shape[2]: p.proposal["to"] for p in patterns} == {150: 300, 240: 510}
    assert len({p.signature for p in patterns}) == 2


@pytest.mark.parametrize("age_at_receipt", [2, 31])
async def test_button_age_uses_stream_receipt_time(house, age_at_receipt):
    core, relay, clock = house
    engine = core.routines
    relay.rows.append(
        service("bell", "Bell", "statelessProgrammableSwitch", char("press", "buttonEvent", 0))
    )
    await engine.refresh_index()
    await activate(
        core,
        """routine: test.bell
triggers: [{device: {device: Kitchen/Bell, to: single}}]
steps: [stop]
""",
    )
    ts = datetime.fromtimestamp(clock() - age_at_receipt, UTC).isoformat()

    class Response:
        @property
        def content(self):
            async def lines():
                yield b"id: 24\n"
                yield ("data: " + json.dumps(frame("press", 0, ts=ts)) + "\n").encode()
                yield b"\n"

            return lines()

    queue = asyncio.Queue()
    await engine.read_frames(Response(), queue)
    clock.advance(35)
    await engine.on_frame(*await queue.get(), house_ingested=True)
    assert bool(engine.store.runs("test.bell")) is (age_at_receipt == 2)


def test_archive_watermark_keeps_latest_accepted_live_report():
    index = HomeIndex(lambda: 8000)
    rows = [service("m", "Motion", "motionSensor", char("motion", "motion", False))]
    index.load(rows)
    index.record_archive("motion", [1000, 2000, 3000])
    index.apply(frame("motion", True), 7000000)
    index.apply(frame("motion", True), 7000010)  # A repeated value is still a report.
    index.apply(frame("motion", True, origin="sample"), 7000020)
    index.record_archive("motion", [4000, 2000])
    index.load(rows)
    assert index.chars["motion"]["live_report_ms"] == 7000010
    assert index.chars["motion"]["report_ms"] == 7000010
    index.record_archive("motion", [7000050, 5000])
    index.record_archive("motion", [7000030])
    assert index.chars["motion"]["report_ms"] == 7000050


@pytest.fixture(params=["fixture", "live"])
def plan_sources(request):
    if request.param == "fixture":
        sources = (PLAN_FIXTURES / "live-routine-plans.yaml").read_text().split("\n---\n")
    else:
        live_config = request.getfixturevalue("live_config")
        sources = [
            (live_config / "house.model.yaml").read_text(),
            *(path.read_text() for path in sorted((live_config / "routines").glob("*.yaml"))),
        ]
    baseline = json.loads((PLAN_FIXTURES / "live-routine-plans.json").read_text())[request.param]
    return sources, baseline


def plan_digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_checked_in_plan_uses_neutral_device_and_state_labels():
    source = (PLAN_FIXTURES / "live-routine-plans.yaml").read_text()
    for label in (
        "Fixture Ventilator",
        "Fixture Corridor",
        "Fixture Outlet",
        "Fixture Presence",
        "Fixture Network",
        "Fixture Playback",
        "Fixture Mode",
    ):
        assert label in source


def test_scene_brief_documents_that_failed_writes_are_not_retried(live_config):
    source = (live_config / "brief-reliability-subset.md").read_text()
    assert "Keep successful device results and make one attempt per scene write." in source


async def test_live_routines_parse_and_plan(house, plan_sources):
    core, relay, _ = house
    (model_source, *routines), baseline = plan_sources
    model = parse_model(model_source)
    observed = {}
    for source in routines:
        definition = parse(source)
        plan = await core.routines.plan(definition, model)
        assert [item["kind"] for item in plan["triggers"]] == [
            trigger["kind"] for trigger in definition["triggers"]
        ]
        assert [(item["path"], item["kind"]) for item in plan["steps"]] == [
            (step_path, step["kind"]) for step_path, step in routine_steps(definition)
        ]
        observed[definition["routine"]] = plan_digest({"definition": definition, "plan": plan})
    assert {"model": plan_digest(model), "routines": observed} == baseline
    assert not relay.writes


async def test_tv_back_lamp_brightness_does_not_hide_a_manual_return(house):
    core, relay, clock = house
    engine = core.routines
    relay.states.extend(
        [
            {"id": "home-presence", "name": "Home Presence", "kind": "switch", "on": False},
            {"id": "tv-playing", "name": "TV Playing", "kind": "switch", "on": False},
        ]
    )
    relay.rows.append(
        service(
            "back-lamp",
            "Back Lamp",
            "lightbulb",
            char("back-on", "on", True, True),
            char("back-bri", "brightness", 40, True),
            char("back-ct", "colorTemperature", 330, True),
        )
    )
    await engine.refresh_index()
    await activate_model(
        core,
        MODEL
        + """
person_home:
  grace: 10m
  sources: [{state: States/Home Presence}, {manual_actions: true}]
""",
    )
    await advance(core, clock, 601)
    await until(lambda: not engine.house.store.pending())
    assert engine.house.value("person_home") == "away"
    await activate(
        core,
        """routine: home.tv_back_lamps
triggers: [{device: {device: States/TV Playing, to: on}}]
steps:
  - if: {device: Kitchen/Back Lamp, is: on}
    then: [{home.set: {device: Kitchen/Back Lamp, brightness: 1}}]
""",
    )
    await activate(
        core,
        """routine: test.returned
triggers: [{event: returned}]
steps: [{state.set: {state: Home Presence, on: true}}]
""",
    )
    await engine.on_event(frame("state:tv-playing:on", True))
    await until(
        lambda: any(cid == "back-bri" and body == {"value": 1} for _, cid, body, _ in relay.writes)
    )
    clock.advance(3)
    await event(core, relay, "back-ct", 370)
    assert engine.house.records["person_home"]["arrival"] == clock()
    await until(lambda: relay.states[-2]["on"])
    assert engine.store.runs("test.returned")[0]["trigger"]["event"] == "returned"


LIGHTS_OFF = """
model: house.model
scenes:
  lights_off:
    label: Lights OFF
    rooms:
      Hall: {default: {on: false}, lights: {Spare: skip}}
"""


async def test_lights_off_keeps_a_manual_on_after_one_failed_write(scene_home, monkeypatch):
    core, relay, _ = scene_home
    await activate_scene_model(core, LIGHTS_OFF)
    request = core.backends.request
    attempts = []
    relay.failed_writes.add("c-on")

    async def write(backend, path, **kwargs):
        if kwargs.get("method") == "PUT" and path == "/characteristics/c-on":
            attempts.append(kwargs["payload"]["value"])
        if kwargs.get("method") == "PUT" and path == "/characteristics/adaptive-on":
            relay.update("c-on", True, via="outside")
            await until(lambda: core.routines.index.chars["c-on"]["value"] is True)
            relay.failed_writes.remove("c-on")
        return await request(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "request", write)
    result = await core.call("claude", "home_scene_run", {"scene": "lights_off"})
    assert relay.characteristic("c-on")["value"] is True
    assert attempts == [False]
    assert result["status"] == "partial"
    assert result["interrupted"] == ["light-1"]
    assert set(result["applied"]) == {"adaptive", "sw"}
    assert result["skipped"] == []


async def test_lights_off_writes_to_a_recovered_lamp_with_stale_reachability(scene_home):
    core, relay, _ = scene_home
    relay.characteristic("c-on")["value"] = True
    await core.routines.refresh_index()
    await activate_scene_model(core, LIGHTS_OFF)
    core.routines.index.accessories["light-1"]["reachable"] = False

    result = await core.call("claude", "home_scene_run", {"scene": "lights_off"})
    assert any(cid == "c-on" and body == {"value": False} for _, cid, body, _ in relay.writes)
    assert relay.characteristic("c-on")["value"] is False
    assert "light-1" in result["applied"]
    assert result["status"] == "ok"
    assert result["interrupted"] == []


@pytest.mark.parametrize(
    "room, old_hold, zone, sensor_room",
    [
        ("Living Room", "10m", "foyer", "Living Room"),
        ("Bedroom Bathroom", "8m", "closet", "Bedroom"),
    ],
)
async def test_false_off_uses_the_foyer_or_closet_trigger_hold(
    house, room, old_hold, zone, sensor_room
):
    core, relay, clock = house
    engine = core.routines
    lamp = service("zone-lamp", "Zone Light", "lightbulb", char("zone-on", "on", False, True))
    detector = service(
        "zone-sensor", "Zone Motion", "motionSensor", char("zone-motion", "motion", False)
    )
    other = service(
        "other-sensor", "Other Motion", "motionSensor", char("other-motion", "motion", False)
    )
    lamp["room"] = other["room"] = room
    detector["room"] = sensor_room
    relay.rows.extend([lamp, detector, other])
    await engine.refresh_index()
    await activate_model(
        core,
        f"""
model: house.model
variables:
  {zone}_off_delay:
    {{label: Zone off delay, type: setting, unit: duration, value: 2m30s}}
  {zone}_occupied:
    label: {zone.title()}
    type: occupancy
    sensors: [{sensor_room}/Zone Motion]
    hold: {{var: {zone}_off_delay}}
  other_occupied:
    label: {room}
    type: occupancy
    sensors: [{room}/Other Motion]
    hold: {old_hold}
""",
    )
    await activate(
        core,
        f"""routine: home.{zone}_lights
triggers: [{{variable: {{name: {zone}_occupied, to: empty}}}}]
steps: [{{home.set: {{device: {room}/Zone Light, on: false}}}}]
""",
    )
    routine = f"home.{zone}_lights"
    trigger = engine.trigger_info(
        routine, 0, name=f"{zone}_occupied", old="occupied", value="empty"
    )
    run_id = await engine.fire(routine, trigger, None)
    assert run_id
    await until(lambda: engine.store.run(run_id)["finished_at"] is not None)
    write = engine.store.db.execute(
        "SELECT hold_s FROM journal_writes WHERE routine=? AND accessory=?",
        (routine, "zone-lamp"),
    ).fetchone()
    assert write["hold_s"] == 150

    await set_variable(core, f"{zone}_off_delay", "5m")
    clock.advance(20)
    engine.journal.false_off(f"{zone}_occupied", clock())
    rows = (await journal(core, kinds=["false_off"]))["entries"]
    assert [(row["room"], row["hold_s"]) for row in rows] == [(f"{zone}_occupied", 150)]


def test_person_yield_is_not_a_scene_failure():
    """Claude review, Dec 9: a person's change during a scene must never fail the
    routine step, send a failure notice or count toward the circuit breaker. Only real
    failures (unreachable or failing writes) mark a scene partial."""
    from switchboard.routines.scene_engine import SceneTransition

    t = SceneTransition(rooms={"Hall"})
    t.applied.update({"a", "b"})
    t.yielded.add("b")
    assert not t.interrupted
    assert t.applied - t.interrupted - t.yielded == {"a"}
