"""Day playback and occupancy timing against synthetic journal history."""

from datetime import date, datetime, timedelta

import pytest

from switchboard.routines.house import iso
from switchboard.routines.journal import DAY
from switchboard.routines.playback import day_bounds, day_playback, timing_replay

from .test_home_learning import record
from .test_house import LOCATION, MODEL, ZONE, activate_model
from .test_house import house as house
from .test_routines import home as home


def device(at, char, value, *, aid="k-sink", category="lightbulb", service_type="lightbulb"):
    return {
        "kind": "device",
        "at": at,
        "room": "kitchen_occupied",
        "accessory": "Kitchen/Sink bulb",
        "accessory_id": aid,
        "category": category,
        "service_type": service_type,
        "characteristic": char,
        "to": value,
    }


def presence(start, end):
    return {
        "kind": "presence",
        "at": end,
        "room": "kitchen_occupied",
        "room_label": "Kitchen",
        "started": iso(start),
        "ended": iso(end),
    }


def append(eng, row):
    fields = row.copy()
    record(eng, fields.pop("kind"), fields.pop("at"), **fields)


@pytest.mark.parametrize(
    ("day", "day_minutes", "changes", "expected"),
    [
        (date(2025, 3, 9), 1380, [(1, 30, 0), (3, 30, 0)], [90, 150]),
        (date(2025, 11, 2), 1500, [(1, 30, 0), (1, 30, 1)], [90, 150]),
    ],
)
def test_elapsed_minutes_cross_dst_clock_changes(day, day_minutes, changes, expected):
    start, end = day_bounds(day, ZONE)
    first, second = [
        datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE, fold=fold).timestamp()
        for hour, minute, fold in changes
    ]
    result = day_playback(
        [device(start - 5, "on", False), device(first, "on", True), device(second, "on", False)],
        day,
        end + 1,
        ZONE,
        LOCATION,
    )
    assert result["day_minutes"] == day_minutes
    assert result["lights"][0]["spans"] == [[0, 0], [expected[0], 100], [expected[1], 0]]
    assert expected[-1] < result["sunrise"] < result["sunset"] < day_minutes
    assert result["now"] is None


async def test_day_reads_midnight_baselines_completed_visits_and_moments(house):
    core, _, clock = house
    eng = core.routines
    day = datetime.fromtimestamp(clock(), ZONE).date() - timedelta(days=1)
    start, end = day_bounds(day, ZONE)
    rows = [
        device(start - 14 * DAY, "brightness", 35),
        device(start - 120, "on", False),
        device(start - 10, "on", True),
        device(start + 61, "on", False),
        device(start + 80, "brightness", 60),
        device(start + 120, "brightness", 72),
        device(start + 181, "on", True),
        device(start + 198, "brightness", 75),
        device(start + 240, "on", True, aid="k-main", category="switch"),
        device(start + 300, "on", True, aid="other", category="switch", service_type="switch"),
        device(start + 360, "brightness", 90, aid="brightness-only"),
        presence(start - 60, start + 90),
        presence(end - 120, end + 5),
        device(
            start + 420,
            "lockTarget",
            1,
            aid="lock",
            category="doorLock",
            service_type="lockMechanism",
        ),
        device(start + 480, "active", True, aid="fan", category="fan", service_type="fan"),
    ]
    clock.now = end + 45 * 60
    for row in rows:
        append(eng, row)
    record(eng, "routine", start + 300, routine="test.empty", writes=[])
    record(eng, "routine", start + 360, routine="test.light", writes=[{"to": True}])
    record(eng, "scene", start + 390, scene="Sunset")
    record(eng, "false_off", start + 540, room="kitchen_occupied", gap_s=180)

    result = await core.call("claude", "home_day", {"date": day.isoformat()})
    assert result["outcome"] == "ok", result
    assert result["date"] == day.isoformat()
    assert result["now"] is None
    assert result["day_minutes"] == 1440
    lights = {light["accessory_id"]: light for light in result["lights"]}
    assert {aid: light["kind"] for aid, light in lights.items()} == {
        "k-sink": "light",
        "k-main": "light",
        "other": "switch",
    }
    assert lights["k-sink"] == {
        "accessory_id": "k-sink",
        "name": "Kitchen/Sink bulb",
        "room": "kitchen_occupied",
        "kind": "light",
        "spans": [[0, 35], [1, 0], [3, 75]],
    }
    assert lights["k-main"]["spans"] == [[0, 0], [4, 100]]
    assert lights["k-main"]["assumed"] is True
    assert result["visits"] == [
        {"room": "kitchen_occupied", "label": "Kitchen", "start": 0, "end": 1.5},
        {"room": "kitchen_occupied", "label": "Kitchen", "start": 1438, "end": 1440},
    ]
    assert [(m["at"], m["kind"]) for m in result["moments"]] == [
        (6, "routine"),
        (6.5, "scene"),
        (7, "device"),
        (8, "device"),
        (9, "false_off"),
    ]
    assert result["moments"][0]["routine"] == "test.light"
    assert result["moments"][1]["scene"] == "Sunset"
    assert result["moments"][2]["to"] == 1
    assert result["moments"][-1]["gap_s"] == 180

    today = await core.call("claude", "home_day", {})
    assert (today["date"], today["now"]) == ((day + timedelta(days=1)).isoformat(), 45)
    assert today["visits"][0]["start"] == 0
    assert today["visits"][0]["end"] == pytest.approx(5 / 60, abs=0.0001)


def test_day_keeps_most_recent_moments_in_order():
    day = date(2025, 1, 1)
    start, end = day_bounds(day, ZONE)
    result = day_playback(
        [{"kind": "scene", "at": start + i * 60, "scene": "Sunset"} for i in range(301)],
        day,
        end,
        ZONE,
        None,
    )
    assert result["truncated"] and [m["at"] for m in result["moments"]] == list(range(1, 301))
    assert result["sunrise"] is result["sunset"] is None


def test_opening_minute_retains_carry_in_and_coalesces_only_its_own_changes():
    day = date(2025, 1, 1)
    start, end = day_bounds(day, ZONE)
    result = day_playback(
        [
            device(start - 60, "on", False),
            device(start + 10, "on", True),
            device(start + 30, "brightness", 75),
            device(start + 70, "on", False),
        ],
        day,
        end,
        ZONE,
        None,
    )
    assert result["lights"][0]["spans"] == [[0, 0], [0.5, 75], [1, 0]]


async def test_timing_replay_uses_model_reference_and_historical_delay(house):
    core, _, clock = house
    eng = core.routines
    model = MODEL.replace("kitchen_off_delay", "test_off_delay").replace("max: 30m", "max: 8m")
    await activate_model(core, model)
    now = clock()
    start = now - DAY
    # Historical setting updates predate the visits. The first survives only
    # in the journal, while the change at +1000 is in the durable house history.
    record(eng, "variable", start, name="test_off_delay", value=60, previous=None, cause="model")
    eng.house.update("test_off_delay", 180, start + 1000, "override")
    for entered, ended in [(100, 260), (500, 1180), (1360, 1780), (2020, 2240)]:
        append(eng, presence(start + entered, start + ended))

    result = await core.call(
        "claude", "home_timing_replay", {"variable": "test_off_delay", "days": 1}
    )
    assert result["outcome"] == "ok", result
    assert (result["current"], result["min"], result["max"], result["days"]) == (180, 30, 480, 1)
    assert (result["visits"], result["assumed_visits"], result["known_from"]) == (4, 0, 60)
    options = {option["value"]: option for option in result["options"]}
    assert list(options) == list(range(30, 481, 30))
    # Reconstructed last motions are +200, +1000 and +1600, making
    # gaps of 300, 360 and 420 seconds. Current lighting totals 540 seconds.
    assert options[60] == {"value": 60, "went_dark": 2, "extra_minutes_per_day": -6}
    assert options[120] == {"value": 120, "went_dark": 3, "extra_minutes_per_day": -3}
    assert options[300] == {"value": 300, "went_dark": 2, "extra_minutes_per_day": 6}
    assert options[480] == {"value": 480, "went_dark": 0, "extra_minutes_per_day": 9}
    assert result["examples"] == [
        {
            "left": datetime.fromtimestamp(start + left, ZONE).isoformat(),
            "back": datetime.fromtimestamp(start + back, ZONE).isoformat(),
            "gap_s": back - left,
        }
        for left, back in [(1600, 2020), (1000, 1360)]
    ]


def test_timing_replay_reports_assumed_visits_and_short_coverage():
    start, now = 0, DAY
    result = timing_replay(
        [presence(now - 3600, now - 3000), presence(now - 2650, now - 2400)],
        [(now - 2700, 180)],
        current=120,
        minimum=90,
        maximum=120,
        start=start,
        now=now,
        oldest=None,
        zone=ZONE,
    )
    assert result["days"] == pytest.approx(1 / 24, abs=0.000001)
    assert (result["visits"], result["assumed_visits"]) == (2, 1)
    assert result["examples"][0]["gap_s"] == 470
    assert result["options"][0]["extra_minutes_per_day"] == -12


async def test_timing_rejects_unreferenced_delay_and_reads_require_home_scope(house):
    core, _, _ = house
    await activate_model(core)
    for variable in ("night_brightness", "unused_off_delay", "kitchen_occupied"):
        bad = await core.call("claude", "home_timing_replay", {"variable": variable})
        assert bad["error"]["code"] == "invalid_arguments"
    for tool, args in [
        ("home_day", {"date": "2025-02-30"}),
        ("home_timing_replay", {"variable": "kitchen_off_delay", "days": 31}),
    ]:
        denied = await core.call("dot", tool, args)
        assert denied["error"]["code"] == "scope_denied"
        invalid = await core.call("claude", tool, args)
        assert invalid["error"]["code"] == "invalid_arguments"
