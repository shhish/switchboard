"""House model and routine runtime tests with an injected clock and fake HomeRelay."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import yaml

from switchboard.routines import engine as engine_module
from switchboard.routines.language import RoutineError
from switchboard.routines.model import parse_model, wall_time
from switchboard.routines.period import PeriodSchedule
from switchboard.routines.store import MODEL_RECORD
from switchboard.routines.sun import sun_times

from .test_routines import accessory, activate, char, home, until  # noqa: F401

ZONE = ZoneInfo("America/New_York")
LOCATION = (39.2, -76.86)
MODEL = """
model: house.model
variables:
  time_of_day:
    label: Time of day
    type: period
    values: [Morning, Afternoon, Evening, Night]
    schedule:
      - {value: Night, start: {at: "23:30"}, days: [fri, sat]}
      - {value: Afternoon, start: {at: "12:00"}}
      - {value: Night, start: {at: "22:30"}, days: [sun, mon, tue, wed, thu]}
      - {value: Morning, start: {sun: sunrise, earliest: "06:30"}}
      - {value: Evening, start: {sun: sunset, offset: -15m, latest: "19:00"}}
  house_mode:
    {label: House mode, type: choice, values: [Home, Away, Sleep, Vacation], default: Home}
  guests: {label: Guests, type: switch, default: false}
  kitchen_off_delay:
    {label: Kitchen off delay, type: setting, unit: duration, value: 2m30s, min: 30s, max: 30m}
  night_brightness: {label: Night brightness, type: setting, unit: percent, value: 20}
  kitchen_occupied:
    label: Kitchen
    type: occupancy
    sensors: [Kitchen/Motion, Kitchen/Presence]
    hold: {var: kitchen_off_delay}
events:
  leaving: {label: Leaving}
  bedtime: {label: Bedtime}
"""

KITCHEN = """
routine: home.kitchen_lights
mode: restart
triggers:
  - variable: {name: kitchen_occupied}
steps:
  - if: {variable: {name: kitchen_occupied, is: occupied}}
    then:
      - if:
          any:
            - variable: {name: time_of_day, is: Night}
            - variable: {name: house_mode, is: Sleep}
        then:
          - home.set: {device: Kitchen/Sink bulb, on: true, brightness: {var: night_brightness}}
        else:
          - home.set: {device: Kitchen/Main light, on: true}
  - if: {variable: {name: kitchen_occupied, is: empty}}
    then:
      - home.set: {device: {room: Kitchen, type: light}, on: false}
"""


def at(day, hhmm, *, fold=0):
    return datetime.fromisoformat(f"{day}T{hhmm}").replace(tzinfo=ZONE, fold=fold).timestamp()


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def service(aid, name, kind, *chars):
    return accessory(
        aid,
        name,
        "Kitchen",
        kind,
        [{"id": aid + "-service", "type": kind, "primary": True, "characteristics": list(chars)}],
    )


@pytest.fixture
async def house(home, monkeypatch):  # noqa: F811
    core, fake = home
    monkeypatch.setattr(engine_module, "TICK_S", 3600)
    fake.rows += [
        service("k-motion", "Motion", "motionSensor", char("motion", "motion", False)),
        service("k-presence", "Presence", "occupancySensor", char("presence", "occupancy", 0)),
        service("k-main", "Main light", "lightbulb", char("main-on", "on", False, True)),
        service(
            "k-sink",
            "Sink bulb",
            "lightbulb",
            char("sink-on", "on", False, True),
            char("sink-bri", "brightness", 10, True),
        ),
    ]
    clock = Clock(at("2026-12-07", "10:00"))
    eng = core.routines
    eng.clock = eng.store.clock = eng.index.clock = eng.house_index.clock = eng.evaluator.clock = (
        clock
    )
    eng.zone = eng.evaluator.zone = ZONE
    eng.evaluator.location = LOCATION
    # The engine now starts monitoring before the house model is active.
    # Refresh after the fixture adds the kitchen devices to HomeRelay.
    await until(eng.initial_snapshot.is_set)
    await eng.refresh_index()
    # The engine ticked once with the real clock before the fake one was installed;
    # after 8 PM that tick records today's digest as sent and moves previews a day on.
    with eng.notifications.db:
        eng.notifications.db.execute("DELETE FROM home_digest_state")
    return core, fake, clock


async def restart(core, clock):
    await core.routines.close()
    eng = engine_module.RoutineEngine(core, clock)
    eng.zone = eng.evaluator.zone = ZONE
    eng.evaluator.location = LOCATION
    core.routines = eng
    await eng.start()
    await until(lambda: eng.connected)
    return eng


async def propose_model(core, source=MODEL):
    result = await core.call("claude", "home_model_propose", {"yaml": source})
    assert result["status"] == "proposed", result
    return result["hash"]


async def approve_model(core, hashed):
    return await core.call("owner", "routines_approve", {"routine": "house.model", "hash": hashed})


async def activate_model(core, source=MODEL):
    hashed = await propose_model(core, source)
    result = await approve_model(core, hashed)
    assert result["status"] == "approved", result
    return hashed


async def variable(core, name):
    result = await core.call("claude", "home_variables", {})
    assert result["status"] == "ok", result
    return next(row for row in result["variables"] if row["name"] == name)


async def set_variable(core, name, value, **args):
    result = await core.call("claude", "home_variable_set", {"name": name, "value": value, **args})
    assert result["status"] == "ok", result
    return result["variable"]


async def sensor(core, fake, cid, value):
    for row in fake.rows:
        for svc in row["services"]:
            for characteristic in svc["characteristics"]:
                if characteristic["id"] == cid:
                    characteristic["value"] = value
    seq = fake.push(cid, value, ts=datetime.fromtimestamp(core.routines.clock(), ZONE).isoformat())
    eng = core.routines
    await until(lambda: str(seq) in (eng.pending_seq, eng.store.meta("homerelay_seq")))


async def reach(core, fake, aid, reachable):
    fake.row(aid)["reachable"] = reachable
    await core.routines.on_event(
        {"type": "reachability", "accessoryId": aid, "reachable": reachable}
    )


async def advance(core, clock, seconds):
    clock.advance(seconds)
    await core.routines.tick()


@pytest.mark.parametrize(
    "day,time,expected",
    [
        ("2026-12-07", "00:15", "Night"),
        ("2026-12-07", "06:30", "Night"),
        ("2026-12-07", "08:00", "Morning"),
        ("2026-12-07", "11:59", "Morning"),
        ("2026-12-07", "12:00", "Afternoon"),
        ("2026-12-07", "16:00", "Afternoon"),
        ("2026-12-07", "17:00", "Evening"),
        ("2026-12-07", "22:29", "Evening"),
        ("2026-12-07", "22:30", "Night"),
        ("2026-12-11", "22:30", "Evening"),
        ("2026-12-11", "23:30", "Night"),
        ("2026-12-12", "23:29", "Evening"),
        ("2026-12-12", "23:30", "Night"),
    ],
)
def test_period_schedule(day, time, expected):
    definition = parse_model(MODEL)["variables"]["time_of_day"]
    schedule = PeriodSchedule(definition, at(day, time), ZONE, LOCATION, None, {})
    assert schedule.current().value == expected
    assert schedule.view()["today"] == sorted(schedule.view()["today"], key=lambda b: b["at"])


def period(rows):
    return parse_model(
        yaml.safe_dump(
            {
                "model": "house.model",
                "variables": {
                    "phase": {
                        "label": "Phase",
                        "type": "period",
                        "values": ["Day", "Night"],
                        "schedule": rows,
                    }
                },
            }
        )
    )["variables"]["phase"]


def test_period_dst_gap_and_fold():
    rows = [
        {"value": "Day", "start": {"at": "02:30"}},
        {"value": "Night", "start": {"at": "19:00"}},
    ]
    spring = period(rows)
    for t, value in (("01:59", "Night"), ("03:29", "Night"), ("03:30", "Day")):
        assert (
            PeriodSchedule(spring, at("2026-03-08", t), ZONE, None, None, {}).current().value
            == value
        )
    rows[0]["start"]["at"] = "01:30"
    fall = period(rows)
    at_first = at("2026-11-01", "01:30", fold=0)
    at_second = at("2026-11-01", "01:15", fold=1)
    assert PeriodSchedule(fall, at_first - 1, ZONE, None, None, {}).current().value == "Night"
    for now in (at_first, at_second):
        current = PeriodSchedule(fall, now, ZONE, None, None, {}).current()
        assert (current.value, current.at) == ("Day", at_first)


def test_solar_clock_clamps():
    definition = period(
        [
            {"value": "Day", "start": {"sun": "sunrise", "earliest": "08:00"}},
            {"value": "Night", "start": {"sun": "sunset", "latest": "16:00"}},
        ]
    )
    rule = PeriodSchedule(definition, at("2026-12-07", "12:00"), ZONE, LOCATION, None, {})
    assert [(b["starts"], b["basis"]) for b in rule.view()["today"]] == [
        ("08:00", "earliest"),
        ("16:00", "latest"),
    ]


def test_cloud_starts_dark_earlier_and_latches_live_evidence():
    definition = period(
        [
            {"value": "Day", "start": {"at": "09:00"}},
            {
                "value": "Night",
                "start": {
                    "dark": {"below": 6, "cloudy_below": 11},
                    "earliest": "15:00",
                    "latest": {"sun": "sunset", "offset": "20m"},
                },
            },
        ]
    )
    predictions = []
    live_starts = []
    day = "2026-12-07"
    for cover in (0, 50, 100):
        prediction = PeriodSchedule(definition, at(day, "14:30"), ZONE, LOCATION, cover, {}).view()
        assert prediction["next"]["predicted"] is True
        predictions.append(prediction["next"]["at"])
        decisions = {}
        for now in range(int(at(day, "15:00")), int(at(day, "17:00")), 5):
            result = PeriodSchedule(definition, now, ZONE, LOCATION, cover, decisions).current(
                decide=True
            )
            if result.value == "Night":
                assert f"cloud {cover}%" in result.basis
                break
        assert result.value == "Night"
        live_starts.append(result.at)
        after = PeriodSchedule(
            definition, now + 1, ZONE, LOCATION, 100 - cover, decisions
        ).current()
        assert after == result
    assert predictions[0] > predictions[1] > predictions[2]
    assert live_starts[0] > live_starts[1] > live_starts[2]
    unknown = PeriodSchedule(definition, at(day, "14:30"), ZONE, LOCATION, None, {}).view()
    assert unknown["next"]["at"] == predictions[1]


def test_dark_falls_back_to_solar_latest_and_light_respects_earliest():
    definition = period(
        [
            {
                "value": "Day",
                "start": {
                    "light": {"above": -30, "cloudy_above": -30},
                    "earliest": "07:00",
                },
            },
            {
                "value": "Night",
                "start": {
                    "dark": {"below": -80, "cloudy_below": -80},
                    "latest": {"sun": "sunset", "offset": "20m"},
                },
            },
        ]
    )
    day = datetime.fromisoformat("2026-12-07").date()
    latest = sun_times(day, *LOCATION, ZONE).sunset.timestamp() + 1200
    decisions = {}
    start = wall_time(day, "07:00", ZONE)
    assert PeriodSchedule(definition, start - 1, ZONE, LOCATION, 0, {}).current().value == "Night"
    morning = PeriodSchedule(definition, start, ZONE, LOCATION, 0, decisions).current(decide=True)
    assert (morning.value, morning.at) == ("Day", start)
    assert (
        PeriodSchedule(definition, latest - 1, ZONE, LOCATION, 0, decisions).current().value
        == "Day"
    )
    evening = PeriodSchedule(definition, latest, ZONE, LOCATION, 0, decisions).current(decide=True)
    assert (evening.value, evening.at, evening.basis) == ("Night", latest, "latest")


def test_period_recovers_a_missed_light_boundary_without_latest():
    definition = period(
        [
            {"value": "Day", "start": {"light": {"above": 3, "cloudy_above": 6}}},
            {"value": "Night", "start": {"at": "19:00"}},
        ]
    )
    now = at("2026-12-07", "14:00")
    bright = PeriodSchedule(definition, now, ZONE, LOCATION, 0, {}).current()
    cloudy = PeriodSchedule(definition, now, ZONE, LOCATION, 100, {}).current()
    assert bright == cloudy
    assert bright.value == "Day" and bright.predicted
    assert at("2026-12-07", "07:00") < bright.at < at("2026-12-07", "09:00")


async def test_model_only_runs_while_paused_and_overrides_survive_restart(house):
    core, _, clock = house
    await activate_model(core)
    assert core.routines.loops and not core.routines.versions
    assert (await variable(core, "time_of_day"))["value"] == "Morning"
    override = await set_variable(core, "time_of_day", "Night")
    assert override["override"] and override["until"] == "next"
    await restart(core, clock)
    assert (await variable(core, "time_of_day"))["value"] == "Night"
    await core.call("owner", "routines_pause", {"paused": True})
    clock.now = at("2026-12-07", "12:00")
    await core.routines.tick()
    state = await variable(core, "time_of_day")
    assert (state["value"], state["override"], state["until"]) == ("Afternoon", False, None)
    await set_variable(core, "time_of_day", "Morning", until="12:30")
    await restart(core, clock)
    assert (await variable(core, "time_of_day"))["value"] == "Morning"
    reset = await core.call("claude", "home_variable_reset", {"name": "time_of_day"})
    assert reset["variable"]["value"] == "Afternoon"
    assert reset["variable"]["override"] is False
    await set_variable(core, "time_of_day", "Night", until="3m")
    await advance(core, clock, 180)
    assert (await variable(core, "time_of_day"))["value"] == "Afternoon"


async def test_occupancy_two_sensors_hold_and_restart(house):
    core, fake, clock = house
    await activate_model(core)
    await until(lambda: core.routines.connected)
    assert (await variable(core, "kitchen_occupied"))["value"] == "unknown"
    await sensor(core, fake, "motion", True)
    await advance(core, clock, 1)
    await sensor(core, fake, "motion", False)
    await advance(core, clock, 100)
    await sensor(core, fake, "presence", 1)
    await advance(core, clock, 1)
    await sensor(core, fake, "presence", 0)
    await advance(core, clock, 100)
    assert (await variable(core, "kitchen_occupied"))["value"] == "occupied"
    await restart(core, clock)
    await advance(core, clock, 149)
    assert (await variable(core, "kitchen_occupied"))["value"] == "occupied"
    await advance(core, clock, 1)
    state = await variable(core, "kitchen_occupied")
    assert state["value"] == "empty"
    assert state["last_occupied"] is not None
    assert state["last_empty"] == state["since"]
    assert state["last_cause"]["sensor"] in ("Kitchen/Motion", "Kitchen/Presence")


async def test_occupancy_reachability_and_live_hold(house):
    core, fake, clock = house
    await activate_model(core)
    await until(lambda: core.routines.connected)
    await reach(core, fake, "k-presence", False)
    await sensor(core, fake, "motion", True)
    assert (await variable(core, "kitchen_occupied"))["value"] == "occupied"
    await sensor(core, fake, "motion", False)
    await advance(core, clock, 49)
    delay = await set_variable(core, "kitchen_off_delay", "50s")
    assert (delay["value"], delay["display"]) == (50, "50s")
    assert (await variable(core, "kitchen_occupied"))["value"] == "occupied"
    await advance(core, clock, 1)
    assert (await variable(core, "kitchen_occupied"))["value"] == "empty"
    await reach(core, fake, "k-motion", False)
    assert (await variable(core, "kitchen_occupied"))["value"] == "empty"
    await advance(core, clock, 121)
    assert (await variable(core, "kitchen_occupied"))["value"] == "unknown"
    unknown = await core.routines.evaluator.evaluate(
        {"kind": "variable", "name": "kitchen_occupied", "is": "unknown"}
    )
    assert unknown is None


async def test_occupancy_ignores_a_reachable_sensor_that_never_reported(house):
    core, fake, clock = house
    fake.rows.append(
        service("k-ghost", "Ghost", "occupancySensor", char("ghost", "occupancy", None))
    )
    source = MODEL.replace(
        "sensors: [Kitchen/Motion, Kitchen/Presence]",
        "sensors: [Kitchen/Motion, Kitchen/Presence, Kitchen/Ghost]",
    )
    await core.routines.refresh_index()
    await activate_model(core, source)
    await until(lambda: core.routines.connected)
    await sensor(core, fake, "motion", True)
    await advance(core, clock, 1)
    assert (await variable(core, "kitchen_occupied"))["value"] == "occupied"
    await sensor(core, fake, "motion", False)
    await advance(core, clock, 150)
    assert (await variable(core, "kitchen_occupied"))["value"] == "empty"


@pytest.mark.parametrize("case", ["day", "night", "sleep"])
async def test_kitchen_lights_end_to_end(house, case, monkeypatch):
    core, fake, clock = house
    if case == "night":
        clock.now = at("2026-12-07", "23:00")
    await activate_model(core)
    await advance(core, clock, 150)
    if case == "sleep":
        await set_variable(core, "house_mode", "Sleep")
    if case == "night":
        await set_variable(core, "night_brightness", 27)
    await activate(core, KITCHEN)
    plan = await core.call("claude", "routines_plan", {"routine": "home.kitchen_lights"})
    brightness = 27 if case == "night" else 20
    assert plan["plan"]["references"] == [
        {
            "path": "steps.0.then.0.then.0.home.set.brightness",
            "var": "night_brightness",
            "value": brightness,
        }
    ]
    calls = []
    call = core.call

    async def recording_call(client, name, args, ctx=None):
        if name == "home_set":
            calls.append((clock(), args))
        return await call(client, name, args, ctx)

    monkeypatch.setattr(core, "call", recording_call)
    detection = clock()
    await sensor(core, fake, "motion", True)
    night = case in ("night", "sleep")
    await until(lambda: len(fake.writes) == (2 if night else 1))
    assert calls == (
        [
            (detection, {"accessory_id": "k-sink", "action": "on"}),
            (
                detection,
                {
                    "accessory_id": "k-sink",
                    "action": "set",
                    "characteristic": "brightness",
                    "value": brightness,
                },
            ),
        ]
        if night
        else [(detection, {"accessory_id": "k-main", "action": "on"})]
    )
    await until(lambda: not core.routines.running["home.kitchen_lights"])
    await advance(core, clock, 1)
    await sensor(core, fake, "motion", False)
    cleared = clock()
    await advance(core, clock, 149)
    assert len(calls) == (2 if night else 1)
    await advance(core, clock, 1)
    await until(lambda: len(fake.writes) == (4 if night else 3))
    assert calls[-2:] == [
        (cleared + 150, {"accessory_id": "k-main", "action": "off"}),
        (cleared + 150, {"accessory_id": "k-sink", "action": "off"}),
    ]
    assert all(write[-1].startswith("routine:run_") for write in fake.writes)


@pytest.mark.parametrize(
    "name,value,default,expiry",
    [
        ("guests", True, False, "1m"),
        ("house_mode", "Away", "Home", "10:01"),
        ("house_mode", "Sleep", "Home", "2026-12-07T10:01:00-05:00"),
    ],
)
async def test_defaults_after_expiry(house, name, value, default, expiry):
    core, _, clock = house
    await activate_model(core)
    await set_variable(core, name, value, until=expiry)
    await advance(core, clock, 59)
    assert (await variable(core, name))["value"] == value
    await advance(core, clock, 1)
    state = await variable(core, name)
    assert (state["value"], state["set_by"], state["until"]) == (default, "expiry", None)
    result = await core.call("claude", "home_variable_history", {"name": name, "limit": 1})
    assert len(result["history"]) == 1
    assert result["history"][0]["cause"] == "expired"
    assert result["history"][0]["from"] == value
    assert result["history"][0]["to"] == default


async def test_setting_limits_reset_and_model_revision(house):
    core, _, clock = house
    await activate_model(core)
    for name, value in (
        ("kitchen_off_delay", "29s"),
        ("kitchen_off_delay", "31m"),
        ("night_brightness", -1),
        ("night_brightness", 101),
        ("night_brightness", True),
        ("kitchen_occupied", "empty"),
        ("house_mode", "Missing"),
    ):
        result = await core.call("claude", "home_variable_set", {"name": name, "value": value})
        assert result["error"]["code"] == "invalid_variable_value", result
    await set_variable(core, "kitchen_off_delay", "3m")
    await set_variable(core, "night_brightness", 24.5)
    await restart(core, clock)
    assert (await variable(core, "night_brightness"))["value"] == 24.5
    await activate_model(core, MODEL.replace("value: 20", "value: 30"))
    assert (await variable(core, "night_brightness"))["value"] == 30
    assert (await variable(core, "kitchen_off_delay"))["value"] == 180
    reset = await core.call("claude", "home_variable_reset", {"name": "kitchen_off_delay"})
    assert reset["variable"]["display"] == "2m30s"


async def test_variable_and_event_triggers_preserve_cause_and_stop_self_trigger(house):
    core, _, _ = house
    await activate_model(core)
    await activate(
        core,
        """
routine: home.leave
triggers:
  - event: {name: leaving}
  - variable: {name: house_mode}
steps:
  - variable.set: {name: house_mode, value: Away}
  - event.fire: bedtime
""",
    )
    await activate(
        core,
        """
routine: home.welcome
triggers:
  - variable: {name: house_mode, to: Away, from: Home}
steps:
  - variable.set: {name: guests, value: true}
""",
    )
    await activate(
        core,
        """
routine: home.sleep
triggers: [{event: {name: bedtime}}]
steps:
  - variable.reset: guests
""",
    )
    # A Home->Sleep transition fails the to filter, and Sleep->Away fails from.
    await set_variable(core, "house_mode", "Sleep")
    await until(lambda: core.routines.store.runs("home.sleep"))
    await until(lambda: not core.routines.tasks)
    assert not core.routines.store.runs("home.welcome")
    reset = await core.call("claude", "home_variable_reset", {"name": "house_mode"})
    assert reset["variable"]["value"] == "Home"
    await until(lambda: len(core.routines.store.runs("home.sleep")) == 2)
    await until(lambda: not core.routines.tasks)
    assert len(core.routines.store.runs("home.leave")) == 2
    assert len(core.routines.store.runs("home.welcome")) == 1
    assert "its own action" in core.routines.skips["home.leave"]["reason"]

    # Named events also work directly through the tool, and have no retained value.
    fired = await core.call("claude", "home_event_fire", {"name": "leaving"})
    assert fired["status"] == "fired"
    await until(lambda: len(core.routines.store.runs("home.sleep")) == 3)
    await until(lambda: not core.routines.tasks)
    leave = core.routines.store.runs("home.leave")
    assert len(leave) == 3
    direct = next(r for r in leave if r["trigger"].get("event") == "leaving")
    assert core.routines.store.runs("home.sleep")[0]["routine"] == "home.sleep"
    assert any(
        r["cause"] == f"routine:{direct['run_id']}" for r in core.routines.store.runs("home.sleep")
    )
    history = await core.call("claude", "home_variable_history", {"name": "house_mode"})
    assert sum(r["cause"].startswith("routine:run_") for r in history["history"]) == 2
    listing = await core.call("claude", "home_variables", {})
    assert listing["events"] == [
        {"name": "bedtime", "label": "Bedtime"},
        {"name": "leaving", "label": "Leaving"},
    ]


async def test_model_plan_pending_hash_approval_removal_and_scope_denials(house):
    core, _, _ = house
    empty = await core.call("dot", "home_model_get", {})
    assert empty["active"] is None and empty["pending"] == []
    draft = await core.call("dot", "home_model_plan", {"yaml": MODEL})
    assert draft["status"] == "ok", draft
    assert core.routines.store.versions(MODEL_RECORD) == []
    occupancy = next(r for r in draft["plan"]["variables"] if r["name"] == "kitchen_occupied")
    assert occupancy["resolved_sensors"] == [
        {"device": "Kitchen/Motion", "characteristic": "motion"},
        {"device": "Kitchen/Presence", "characteristic": "occupancy"},
    ]
    for tool, args in (
        ("home_model_propose", {"yaml": MODEL}),
        ("home_variable_set", {"name": "guests", "value": True}),
        ("home_variable_reset", {"name": "guests"}),
        ("home_event_fire", {"name": "leaving"}),
    ):
        result = await core.call("dot", tool, args)
        assert result["error"]["code"] == "scope_denied", result
    hashed = await propose_model(core)
    assert draft["hash"] == hashed
    no_model = await core.call("claude", "routines_plan", {"yaml": KITCHEN})
    assert no_model["error"]["code"] == "invalid_routine"
    plan = await core.call("claude", "routines_plan", {"yaml": KITCHEN, "model_hash": hashed})
    assert plan["status"] == "ok", plan
    assert plan["plan"]["references"][0]["value"] == 20
    proposed = await core.call(
        "claude", "routines_propose", {"yaml": KITCHEN, "model_hash": hashed}
    )
    assert proposed["status"] == "proposed", proposed
    premature = await core.call(
        "owner", "routines_approve", {"routine": proposed["routine"], "hash": proposed["hash"]}
    )
    assert premature["error"]["code"] == "invalid_routine"
    pending = await core.call("dot", "home_model_get", {})
    assert pending["active"] is None and pending["pending"][0]["hash"] == hashed
    assert (await approve_model(core, hashed))["status"] == "approved"
    await activate(core, KITCHEN)
    model = yaml.safe_load(MODEL)
    del model["variables"]["night_brightness"]
    second = await propose_model(core, yaml.safe_dump(model))
    refused = await approve_model(core, second)
    assert refused["error"]["code"] == "model_in_use", refused
    assert "home.kitchen_lights" in refused["error"]["message"]
    assert "night_brightness" in refused["error"]["message"]
    current = await core.call("dot", "home_model_get", {})
    assert current["active"]["hash"] == hashed
    assert current["pending"][0]["hash"] == second


def test_model_parser_lists_duplicate_and_independent_problems():
    source = """
model: house.model
variables:
  bad-name: {type: switch, label: First, default: maybe}
  bad-name: {type: switch, label: Second, default: 1}
  occupied: {type: occupancy, label: Room, sensors: [], hold: {var: missing}}
events:
  occupied: {label: Occupied}
"""
    with pytest.raises(RoutineError) as raised:
        parse_model(source)
    problems = "\n".join(raised.value.problems)
    for fragment in ("duplicate key", "snake_case", "true or false", "sensors", "both", "duration"):
        assert fragment in problems


async def test_duration_references_and_templates_resolve_live(house, monkeypatch):
    core, _, clock = house
    await activate_model(core)
    source = """
routine: home.settings
cooldown: {var: kitchen_off_delay}
triggers: [{event: {name: leaving}}, manual]
steps:
  - wait_until:
      condition: {variable: {name: night_brightness, above: 5, below: 25}}
      for: {var: kitchen_off_delay}
      timeout: {var: kitchen_off_delay}
  - wait: {var: kitchen_off_delay}
  - notify: {message: "Brightness {{ var.night_brightness }}"}
"""
    proposed = await activate(core, source)
    assert [r["value"] for r in proposed["plan"]["references"]] == [150] * 4
    await set_variable(core, "kitchen_off_delay", "45s")
    plan = await core.call("claude", "routines_plan", {"routine": "home.settings"})
    assert [r["value"] for r in plan["plan"]["references"]] == [45] * 4
    notifications = []
    monkeypatch.setattr(core.routines, "notify", lambda *args, **kwargs: notifications.append(args))

    async def condition_sleep(step, run, deadline, author):
        assert deadline == clock() + 45
        assert step["for_s"] == 45
        assert await core.routines.evaluator.evaluate(step["condition"], {"author": author})
        return {"met": True}

    monkeypatch.setattr(core.routines, "wait_until", condition_sleep)
    run = await core.call("claude", "routines_run", {"routine": "home.settings"})
    await until(lambda: core.routines.store.step(run["run_id"], "1") is not None)
    assert core.routines.store.step(run["run_id"], "1")["wake_at"] == clock() + 45
    # Keep the wait path's saved deadline and replay it after the setting changes.
    await set_variable(core, "night_brightness", 23)
    await set_variable(core, "kitchen_off_delay", "1m")
    await core.routines.close()
    clock.advance(45)
    core.routines.cloud_task = None
    await core.routines.start()
    await until(lambda: notifications)
    assert notifications[-1][-1] == "Brightness 23"
    incompatible = source.replace("wait: {var: kitchen_off_delay}", "wait: {var: night_brightness}")
    invalid = await core.call("claude", "routines_plan", {"yaml": incompatible})
    assert invalid["error"]["code"] == "invalid_routine"
    assert "duration setting" in invalid["error"]["message"]


async def test_cloud_observation_is_used_only_while_fresh(house, monkeypatch):
    core, _, clock = house
    report = {
        "status": "ok",
        "observed_at": datetime.fromtimestamp(clock(), ZONE).isoformat(),
        "cloud_cover_percent": 75,
        "stale": False,
    }

    async def weather_read(tool, args):
        assert (tool, args) == ("now", {})
        return report

    monkeypatch.setattr(core.backends.weather, "read", weather_read)
    engine = core.routines
    await engine.refresh_cloud()
    definition = parse_model(MODEL)["variables"]["time_of_day"]

    def cover():
        return engine.house.schedule(definition, clock(), ZONE, LOCATION, {}).cover

    assert cover() == 75
    report["stale"] = True
    await engine.refresh_cloud()
    assert cover() is None
    report["stale"] = False
    await engine.refresh_cloud()
    clock.advance(3600)
    assert cover() is None
    await engine.refresh_cloud()
    assert cover() is None


async def test_variable_history_keeps_newest_rows_and_applies_since(house, monkeypatch):
    from switchboard.routines import house_store

    core, _, clock = house
    monkeypatch.setattr(house_store, "MAX_HISTORY", 3)
    await activate_model(core)
    for value in (True, False, True, False):
        clock.advance(1)
        await set_variable(core, "guests", value)
    result = await core.call("claude", "home_variable_history", {"name": "guests"})
    assert [row["to"] for row in result["history"]] == [False, True, False]
    since = datetime.fromtimestamp(clock() - 1, ZONE).isoformat()
    result = await core.call("claude", "home_variable_history", {"name": "guests", "since": since})
    assert [row["to"] for row in result["history"]] == [False, True]
    await advance(core, clock, house_store.RETENTION_S + 1)
    result = await core.call("claude", "home_variable_history", {"name": "guests"})
    assert result["history"] == []


async def test_named_event_chain_stops_at_depth_three(house):
    core, _, _ = house
    model = yaml.safe_dump(
        {
            "model": "house.model",
            "events": {f"event_{i}": {"label": f"Event {i}"} for i in range(5)},
        }
    )
    await activate_model(core, model)
    for i in range(5):
        step = f"{{event.fire: event_{i + 1}}}" if i < 4 else "stop"
        await activate(
            core,
            f"""
routine: home.event_{i}
triggers: [{{event: {{name: event_{i}}}}}]
steps: [{step}]
""",
        )
    reply = await core.call("claude", "home_event_fire", {"name": "event_0"})
    assert reply["status"] == "fired"
    await until(lambda: "home.event_4" in core.routines.skips)
    assert "chain deeper than 3" in core.routines.skips["home.event_4"]["reason"]
    assert sorted(row["depth"] for row in core.routines.store.runs()) == [0, 1, 2, 3]


async def test_house_model_approval_preserves_an_existing_routine_with_the_same_name(house):
    core, _, _ = house
    routine = await activate(core, "routine: house.model\ntriggers: [manual]\nsteps: [stop]")
    model_hash = await activate_model(core)
    assert routine["hash"] != model_hash
    assert core.routines.versions["house.model"]["hash"] == routine["hash"]
    versions = await core.call("claude", "routines_get", {"routine": "house.model"})
    assert [version["hash"] for version in versions["versions"]] == [routine["hash"]]
    model = await core.call("claude", "home_model_get", {})
    assert model["active"]["hash"] == model_hash
