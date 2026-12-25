"""Home advisor behavior through the engine, with fake weather and HomeRelay reports."""

import asyncio
import json
import sqlite3
import threading
from collections import defaultdict
from datetime import datetime, timedelta

import pytest

from switchboard.routines.house import iso
from switchboard.routines.language import RoutineError
from switchboard.routines.model import parse_model

from .conftest import change_policy
from .test_house import MODEL, activate_model, at, home, house, sensor, set_variable
from .test_routines import accessory, char

FIXTURES = (home, house)
DAY = "2026-12-07"
ADVISORS = """
advisors:
  dog_walk: {lock: Hall/Front lock, foyer: Hall/Motion}
  window:
    enabled: true
    sensors: [Bedroom/Temperature, Kitchen/Temperature]
"""


class Inputs:
    def __init__(self, clock):
        self.clock = clock
        self.raw = defaultdict(list)
        self.gaps = []
        self.reports = True
        self.missing_series = set()
        self.outdoor = 22
        self.outdoor_age = 0
        self.stale = False
        self.rain_at = None
        self.rain_chance = 60
        self.temps = True
        self.indoor_age = 0
        self.forecast_temp = 71.6
        self.forecast_hole = None
        self.raw_calls = []

    async def weather(self, kind, args):
        now = self.clock()
        if kind == "now":
            return {
                "status": "ok",
                "stale": self.stale,
                "observed_at": iso(now - self.outdoor_age),
                "temp_c": self.outdoor,
            }
        assert kind == "hourly"
        current = int(now // 3600) * 3600
        return {
            "status": "ok",
            "stale": self.stale,
            "hours": [
                {
                    "hour": iso(hour),
                    "temp_f": self.forecast_temp,
                    "precip_percent": self.rain_chance if hour == self.rain_at else 5,
                }
                for hour in range(current, current + 12 * 3600, 3600)
                if hour != self.forecast_hole
            ],
        }

    async def history(self, params):
        assert set(params) == {"series", "from", "to", "step"}
        assert params["step"] == "raw"
        start, stop = (int(params[k]) for k in ("from", "to"))
        ids = params["series"].split(",")
        self.raw_calls.append(ids)
        rows = []
        for cid in ids if self.reports and self.missing_series.isdisjoint(ids) else ():
            points = self.raw[cid][:]
            if self.temps and cid in ("bed-temp", "kitchen-temp"):
                points.append(
                    {
                        "t": int((self.clock() - self.indoor_age) * 1000),
                        "value": 26 if cid == "bed-temp" else 25,
                        "origin": "poll",
                        "provenance": "readback",
                        "reported_at": iso(self.clock() - self.indoor_age),
                    }
                )
            rows.append(
                {
                    "series": {"characteristicId": cid},
                    "points": sorted(
                        (p for p in points if start <= p["t"] < stop), key=lambda p: p["t"]
                    ),
                }
            )
        return {
            "series": rows,
            "gaps": [g for g in self.gaps if g[0] < stop and g[1] > start],
        }

    def report(self, cid, when, value, origin="notification", **fields):
        self.raw[cid].append(
            {"t": int(when * 1000), "value": value, "origin": origin, "via": "outside", **fields}
        )

    def lock_readback(self, when):
        self.report(
            "lock-state", when, 1, origin="poll", provenance="readback", reported_at=iso(when)
        )


def device(aid, name, room, service_type, *chars):
    return accessory(
        aid,
        name,
        room,
        service_type,
        [{"id": aid + "-service", "type": service_type, "characteristics": list(chars)}],
    )


@pytest.fixture
async def advisors(house, monkeypatch):
    core, relay, clock = house
    eng = core.routines
    inputs = Inputs(clock)
    core.alerts.task.cancel()
    await asyncio.gather(core.alerts.task, return_exceptions=True)
    relay.rows += [
        device(
            "front-lock",
            "Front lock",
            "Hall",
            "lock",
            char("lock-state", "lockState", 1),
            char("lock-target", "lockTarget", 1, True),
        ),
        device(
            "bed-temp",
            "Temperature",
            "Bedroom",
            "temperatureSensor",
            char("bed-temp", "currentTemperature", 26),
        ),
        device(
            "kitchen-temp",
            "Temperature",
            "Kitchen",
            "temperatureSensor",
            char("kitchen-temp", "currentTemperature", 25),
        ),
    ]
    get = core.backends.get

    async def read(backend, path="", **kwargs):
        if backend == "home" and path == "/history":
            return await inputs.history(kwargs["params"])
        return await get(backend, path, **kwargs)

    monkeypatch.setattr(core.backends, "get", read)
    monkeypatch.setattr(core.backends.weather, "read", inputs.weather)
    await eng.refresh_index()
    eng.device_reports.reachable_since["front-lock"] = at(DAY, "00:00")
    await activate_model(core, MODEL + ADVISORS)
    # These tests drive the injected clock and tick the individual providers manually.
    ticker = next(task for task in eng.loops if task.get_coro().__name__ == "tick_loop")
    ticker.cancel()
    await asyncio.gather(ticker, return_exceptions=True)
    if eng.advisor_task:
        await eng.advisor_task
    # Core's startup tick may have recorded a digest date with the real clock.
    with eng.store.db:
        eng.store.db.execute("DELETE FROM home_digest_state")
    eng.dog_walks.next_tick = eng.window_advisor.next_tick = 0
    return core, eng, clock, inputs, relay


def journal(eng, when, kind, value, previous, context=None):
    aid = "motion-1" if kind == "motion" else "front-lock"
    with eng.store.db:
        eng.journal.record(
            "walk_signal",
            at=when,
            accessory_id=aid,
            characteristic=kind,
            actor="outside",
            to=value,
            context=context,
            **{"from": previous},
        )


def pair(eng, start, end, context=None, *, include_motion=True, relock=True):
    if include_motion:
        journal(eng, start - 5, "motion", 1, 0, context)
    journal(eng, start, "lockState", 0, 1, context)
    if relock:
        journal(eng, start + 10, "lockState", 1, 0, context)
    journal(eng, end, "lockState", 0, 1, context)
    if include_motion:
        journal(eng, end + 5, "motion", 1, 0, context)


async def notices(eng, key):
    return eng.store.db.execute(
        "SELECT * FROM home_notifications WHERE group_key=? ORDER BY at,id", (key,)
    ).fetchall()


@pytest.mark.parametrize(
    ("duration", "context", "expected"),
    [
        (28 * 60, {}, "high"),
        (299, {}, None),
        (28 * 60, {"guests": True}, None),
        (28 * 60, {"house_mode": "Vacation"}, None),
        (28 * 60, {"person_home": "away"}, None),
        (3 * 3600 + 1, {}, None),
    ],
)
async def test_walk_pairs(advisors, duration, context, expected):
    core, eng, clock, _, relay = advisors
    ended = clock() - 120
    pair(eng, ended - duration, ended, context)
    await eng.dog_walks.tick()
    result = await core.call("claude", "home_dog_walks", {})
    walks = result["walks"]
    if expected is None:
        assert walks == []
    else:
        assert len(walks) == 1
        assert (walks[0]["duration_s"], walks[0]["confidence"]) == (duration, expected)
        assert walks[0]["source"] == "inferred"
    assert eng.house.value("house_mode") == "Home"
    assert relay.writes == []


@pytest.mark.parametrize("missing_series", [set(), {"lock-state"}])
async def test_fills_missing_motion_and_deduplicates_lock_targets(advisors, missing_series):
    _, eng, clock, inputs, _ = advisors
    ended = clock() - 120
    started = ended - 25 * 60
    pair(eng, started, ended, include_motion=False)
    journal(eng, started - 2, "lockTarget", 0, 1)
    journal(eng, started + 9, "lockTarget", 1, 0)
    journal(eng, ended - 2, "lockTarget", 0, 1)
    inputs.report("c-motion", started - 5, 1)
    inputs.report("c-motion", started + 40, 0)
    inputs.report("c-motion", ended + 5, 1)
    inputs.missing_series = missing_series
    await eng.dog_walks.tick()
    clock.advance(300)
    await eng.dog_walks.tick()
    rows = await eng.dog_walks.list(0, 10)
    assert [(row["started"], row["ended"], row["confidence"]) for row in rows] == [
        (iso(started), iso(ended), "high")
    ]
    assert any(set(ids) == {"lock-state", "c-motion"} for ids in inputs.raw_calls)
    assert all("lock-target" not in ids for ids in inputs.raw_calls)


async def test_engine_journals_foyer_then_lock_and_logs_the_walk(advisors):
    core, eng, clock, _, _ = advisors
    eng.index.chars["lock-state"]["value"] = 0
    start = clock()

    async def event(cid, value):
        await eng.on_event(
            {
                "type": "characteristic",
                "characteristicId": cid,
                "ts": iso(clock()),
                "value": value,
                "origin": "notification",
                "via": "outside",
            }
        )

    await event("c-motion", True)
    clock.advance(10)
    await event("lock-state", 1)
    await event("c-motion", False)
    clock.advance(1200)
    await event("lock-state", 0)
    clock.advance(3)
    await event("c-motion", True)
    clock.advance(120)
    await eng.advisor_tick()
    if eng.advisor_task:
        await eng.advisor_task
    result = await core.call("claude", "home_journal", {"kinds": ["walk_signal"]})
    assert len(result["entries"]) == 5
    assert (await eng.dog_walks.list(0, 1))[0]["started"] == iso(start)


async def test_transition_in_middle_rejects_a_pair(advisors):
    core, eng, clock, _, _ = advisors
    start = clock()
    await set_variable(core, "guests", True)
    clock.advance(60)
    await set_variable(core, "guests", False)
    clock.advance(20 * 60)
    pair(eng, start - 300, clock() - 120, {})
    await eng.dog_walks.tick()
    assert (await eng.dog_walks.list(0, 10)) == []


async def test_quiet_departure_and_late_return_motion(advisors):
    _, eng, clock, _, _ = advisors
    now = clock()
    pair(eng, now - 1800, now - 150, include_motion=False, relock=False)
    journal(eng, now - 29, "motion", 1, 0)
    await eng.dog_walks.tick()
    assert (await eng.dog_walks.list(0, 10)) == []
    clock.advance(3600)
    pair(eng, clock() - 1800, clock() - 180, relock=False)
    await eng.dog_walks.tick()
    assert (await eng.dog_walks.list(0, 10))[0]["confidence"] == "low"


async def test_trash_return_cannot_start_a_later_walk(advisors):
    _, eng, clock, _, _ = advisors
    ended = clock() - 120
    started = ended - 30 * 60
    trash_return = started - 20 * 60
    pair(eng, trash_return - 80, trash_return)
    journal(eng, trash_return + 15, "lockState", 1, 0)
    pair(eng, started, ended)
    journal(eng, started + 5, "motion", 1, 0)
    await eng.dog_walks.tick()
    rows = await eng.dog_walks.list(0, 10)
    assert [(row["started"], row["ended"]) for row in rows] == [(iso(started), iso(ended))]


async def test_log_feedback_and_digest(advisors):
    core, eng, clock, _, _ = advisors
    start = clock() - 2000
    result = await core.call(
        "claude",
        "home_dog_walk_log",
        {"started": iso(start), "ended": iso(start + 1680), "note": "Park"},
    )
    walk = (await eng.dog_walks.list(0, 10))[0]
    assert result["walk"] == {"id": walk["id"], "status": "confirmed"}
    assert (walk["source"], walk["status"], walk["duration_s"]) == ("manual", "confirmed", 1680)
    result = await core.call(
        "claude", "home_dog_walk_log", {"id": walk["id"], "ended": iso(start + 720)}
    )
    assert result["walk"]["id"] == walk["id"]
    edited = (await eng.dog_walks.list(0, 10))[0]
    assert (edited["duration_s"], edited["source"], edited["note"]) == (720, "corrected", "Park")
    again = await core.call("claude", "home_dog_walk_log", {"id": walk["id"], "note": "Short loop"})
    assert again["walk"]["id"] == walk["id"]
    assert (await eng.dog_walks.list(0, 10))[0]["ended"] == iso(start + 720)
    preview = await core.call("claude", "home_digest_preview", {})
    assert "Walks: 1 (12 min)" in preview["lines"]
    rejected = await core.call(
        "claude", "home_dog_walk_update", {"id": walk["id"], "status": "not_a_walk"}
    )
    assert rejected["walk"]["status"] == "not_a_walk"
    preview = await core.call("claude", "home_digest_preview", {})
    assert "Walks: 0" in preview["lines"]
    assert (await core.call("claude", "home_dog_walks", {"since": iso(clock())}))["walks"] == []
    confirmed = await core.call(
        "claude", "home_dog_walk_update", {"id": walk["id"], "status": "confirmed"}
    )
    assert confirmed["walk"]["status"] == "confirmed"
    assert (await eng.dog_walks.list(0, 10))[0]["confidence"] == "high"
    logged = await core.call("claude", "home_dog_walk_log", {})
    assert logged["walk"]["id"] == (await eng.dog_walks.list(0, 10))[0]["id"]
    assert (await eng.dog_walks.list(0, 10))[0]["duration_s"] == 0


async def test_rejected_pattern_downgrades_later_match(advisors):
    _, eng, clock, _, _ = advisors
    end = clock() - 120
    start = end - 1500
    first = await eng.dog_walks.log(start - 86400 * 7, end - 86400 * 7, None)
    await eng.dog_walks.update(first["id"], "not_a_walk")
    pair(eng, start, end)
    await eng.dog_walks.tick()
    assert [r["confidence"] for r in (await eng.dog_walks.list(0, 10))] == ["low", "high"]


async def test_overdue_threshold_cooldown_and_sleep(advisors, monkeypatch):
    core, eng, clock, _, _ = advisors
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(_, payload):
        assert payload["title"] == "Dog walk"

    monkeypatch.setattr(core.alerts, "send", send)
    clock.now = at(DAY, "13:00")
    await eng.dog_walks.log(clock() - 6 * 3600, clock() - 6 * 3600, None)
    await set_variable(core, "time_of_day", "Afternoon", until="23:59")
    await eng.dog_walks.tick()
    assert not (await notices(eng, "dog_walk_gap"))
    clock.advance(60)
    await eng.dog_walks.tick()
    assert [n["message"] for n in (await notices(eng, "dog_walk_gap"))] == ["Last out 6 h ago"]
    assert (await notices(eng, "dog_walk_gap"))[0]["tier"] == "normal"
    await core.alerts.deliver_due(now=clock())
    clock.advance(3 * 3600 - 60)
    await eng.dog_walks.tick()
    assert len(await notices(eng, "dog_walk_gap")) == 1
    clock.advance(60)
    await eng.dog_walks.tick()
    assert len(await notices(eng, "dog_walk_gap")) == 2
    await set_variable(core, "house_mode", "Sleep")
    clock.advance(3 * 3600)
    await eng.dog_walks.tick()
    assert len(await notices(eng, "dog_walk_gap")) == 2


async def test_model_advisor_settings_apply(advisors):
    core, eng, clock, inputs, _ = advisors
    inputs.lock_readback(at(DAY, "09:00"))
    source = MODEL.replace(
        "variables:\n",
        "variables:\n"
        "  dog_walk_gap: {label: Walk gap, type: setting, unit: duration, value: 2h}\n"
        "  sitter_deadline: {label: Sitter, type: setting, unit: duration, value: 10h30m}\n",
    )
    await activate_model(core, source + ADVISORS)
    await set_variable(core, "time_of_day", "Morning", until="23:59")
    if eng.advisor_task:
        await eng.advisor_task
    eng.dog_walks.next_tick = 0
    clock.now = at(DAY, "10:29")
    await eng.dog_walks.log(clock() - 7201, clock() - 7201, None)
    await eng.dog_walks.tick()
    assert (await notices(eng, "dog_walk_gap"))[0]["message"] == "Last out 2 h ago"
    await set_variable(core, "house_mode", "Vacation")
    clock.advance(60)
    await eng.dog_walks.tick()
    assert (await notices(eng, "dog_sitter"))[0]["at"] == at(DAY, "10:30")


async def test_rain_median_slot_uses_day_type_and_daily_cap(advisors):
    _, eng, clock, inputs, _ = advisors
    clock.now = at(DAY, "16:00")
    for day, slot in (("2026-12-04", "17:55"), ("2026-12-03", "18:05"), ("2026-12-05", "16:15")):
        started = at(day, slot)
        await eng.dog_walks.log(started, started + 1200, None)
    inputs.rain_at = at(DAY, "18:00")
    inputs.rain_chance = 59
    await eng.dog_walks.tick()
    assert not (await notices(eng, "dog_walk_rain"))
    inputs.rain_chance = 60
    clock.advance(60)
    await eng.dog_walks.tick()
    clock.advance(60)
    await eng.dog_walks.tick()
    assert [n["message"] for n in (await notices(eng, "dog_walk_rain"))] == [
        "Rain from 18:00, go earlier?"
    ]


@pytest.mark.parametrize("activity", ["none", "door", "history_gap", "journal"])
async def test_sitter_deadline_and_door_coverage(advisors, activity, monkeypatch):
    core, eng, clock, inputs, _ = advisors
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(channel, payload):
        assert channel == "ntfy" and payload["tier"] == "urgent"

    monkeypatch.setattr(core.alerts, "send", send)
    await set_variable(core, "house_mode", "Vacation")
    clock.now = at(DAY, "11:59")
    await eng.dog_walks.tick()
    assert not (await notices(eng, "dog_sitter"))
    if activity == "door":
        inputs.report("lock-state", at(DAY, "08:00"), 0)
    if activity == "history_gap":
        inputs.gaps = [[int(at(DAY, "02:00") * 1000), int(at(DAY, "03:00") * 1000)]]
    if activity == "journal":
        journal(eng, at(DAY, "10:00"), "lockState", 0, 1)
    inputs.lock_readback(at(DAY, "09:00"))
    clock.advance(60)
    await eng.dog_walks.tick()
    clock.advance(120)
    await eng.dog_walks.tick()
    rows = await notices(eng, "dog_sitter")
    if activity == "none":
        assert [(r["tier"], r["message"]) for r in rows] == [
            ("urgent", "No one has been in yet today (sitter?)")
        ]
        await core.alerts.deliver_due(now=clock())
        delivery = eng.store.db.execute(
            "SELECT delivered_at FROM alert_outbox WHERE dedupe_key=?", (rows[0]["source"],)
        ).fetchone()
        assert delivery["delivered_at"] == clock()
    else:
        assert rows == []


async def window_samples(eng, clock, minutes):
    for _ in range(minutes):
        await eng.window_advisor.tick()
        clock.advance(60)


@pytest.mark.parametrize("close_reason", ["rain", "warmth"])
async def test_window_dwell_close_hysteresis_daily_cap(advisors, close_reason, monkeypatch):
    core, eng, clock, inputs, relay = advisors
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(_, payload):
        assert payload["title"] == "Window advisor"

    monkeypatch.setattr(core.alerts, "send", send)
    await window_samples(eng, clock, 30)
    assert not (await notices(eng, "window_open"))
    await eng.window_advisor.tick()
    assert [r["message"] for r in (await notices(eng, "window_open"))] == [
        "It's 4 °C cooler outside than the bedroom until about 22:00. Open a window?"
    ]
    await core.alerts.deliver_due(now=clock())
    clock.advance(29 * 60)
    inputs.rain_at = at(DAY, "12:00") if close_reason == "rain" else None
    inputs.outdoor = 27 if close_reason == "warmth" else 22
    await eng.window_advisor.tick()
    assert not (await notices(eng, "window_close"))
    clock.advance(60)
    if close_reason == "warmth":
        inputs.outdoor = 26.9
    else:
        inputs.rain_chance = 59
    await eng.window_advisor.tick()
    assert not (await notices(eng, "window_close"))
    clock.advance(60)
    inputs.rain_chance = 60
    inputs.outdoor = 27
    await eng.window_advisor.tick()
    row = await notices(eng, "window_close")
    assert len(row) == 1
    assert row[0]["message"] == (
        "Rain in about an hour, close the windows?"
        if close_reason == "rain"
        else "It's warmer outside now"
    )
    inputs.outdoor = 22
    await window_samples(eng, clock, 40)
    assert len(await notices(eng, "window_open")) == len(await notices(eng, "window_close")) == 1
    result = (await core.call("claude", "home_advisors", {}))["window"]
    assert result["last_open"]["tier"] == result["last_close"]["tier"] == "normal"
    assert relay.writes == []


@pytest.mark.parametrize(
    "bad", ["indoor", "outdoor", "nws", "forecast", "temperature", "away", "vacation"]
)
async def test_window_blocked_by_stale_data_and_modes(advisors, bad):
    core, eng, clock, inputs, _ = advisors
    if bad == "indoor":
        inputs.indoor_age = timedelta(hours=2).total_seconds()
    elif bad == "outdoor":
        inputs.outdoor_age = timedelta(hours=2).total_seconds()
    elif bad == "nws":
        inputs.stale = True
    elif bad == "forecast":
        inputs.forecast_hole = at(DAY, "11:00")
    elif bad == "temperature":
        inputs.outdoor = 23.01
    else:
        await set_variable(core, "house_mode", bad.title())
    await window_samples(eng, clock, 32)
    assert not (await notices(eng, "window_open"))


async def test_window_sleep_is_digest_and_loss_resets_dwell(advisors):
    core, eng, clock, inputs, _ = advisors
    await window_samples(eng, clock, 25)
    inputs.temps = False
    await window_samples(eng, clock, 1)
    inputs.temps = True
    await set_variable(core, "house_mode", "Sleep")
    await window_samples(eng, clock, 30)
    assert not (await notices(eng, "window_open"))
    await eng.window_advisor.tick()
    assert [(r["tier"], r["state"]) for r in (await notices(eng, "window_open"))] == [
        ("digest", "digest")
    ]
    preview = await core.call("claude", "home_digest_preview", {})
    assert any(line.startswith("Window advisor:") for line in preview["lines"])
    assert not eng.store.db.execute(
        "SELECT 1 FROM alert_outbox WHERE dedupe_key LIKE 'window_open:%'"
    ).fetchone()


def test_closed_advisor_config():
    assert parse_model("model: house.model").get("advisors") is None
    assert parse_model("model: house.model\nadvisors: {window: {enabled: true}}")["advisors"] == {
        "window": {"enabled": True}
    }
    with pytest.raises(RoutineError, match="unknown"):
        parse_model("model: house.model\nadvisors: {window: {enabled: true, auto_open: true}}")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("home_dog_walks", {}),
        ("home_dog_walk_log", {}),
        ("home_dog_walk_update", {"id": 1, "status": "confirmed"}),
        ("home_advisors", {}),
    ],
)
async def test_scope_denials(advisors, tool, args):
    core, _, _, _, _ = advisors
    result = await core.call("agy", tool, args)
    assert result["error"]["code"] == "scope_denied"


@pytest.mark.parametrize("evidence", ["missing", "unreachable", "target"])
async def test_sitter_requires_positive_lock_coverage(advisors, evidence):
    core, eng, clock, inputs, _ = advisors
    await set_variable(core, "house_mode", "Vacation")
    clock.now = at(DAY, "12:01")
    if evidence != "missing":
        inputs.raw["lock-state"].append(
            {
                "t": int((clock() - 60) * 1000),
                "reported_at": iso(clock() - 60),
                "provenance": "readback",
                "origin": "poll",
                "value": 1,
            }
        )
    if evidence == "unreachable":
        eng.index.accessories["front-lock"]["reachable"] = False
    if evidence == "target":
        journal(eng, clock() - 30, "lockTarget", 0, 1)
    await eng.dog_walks.tick()
    result = await core.call("claude", "home_insights", {})
    issues = [item for item in result["insights"] if item["kind"] == "sitter_check_unavailable"]
    if evidence == "target":
        assert len(await notices(eng, "dog_sitter")) == 1
        assert not issues
    else:
        assert not (await notices(eng, "dog_sitter"))
        assert issues


async def test_window_archive_sample_never_establishes_freshness(advisors):
    _, eng, clock, inputs, _ = advisors
    inputs.temps = False
    for cid in ("bed-temp", "kitchen-temp"):
        inputs.report(cid, clock(), 26, origin="sample")
    await window_samples(eng, clock, 32)
    assert not (await notices(eng, "window_open"))
    assert eng.window_advisor.cool_since is None


async def test_walk_rejects_unconfirmed_lock_targets(advisors):
    _, eng, clock, _, _ = advisors
    now = clock()
    journal(eng, now - 1200, "lockTarget", 0, 1)
    journal(eng, now - 1199, "lockTarget", 1, 0)
    journal(eng, now - 180, "lockTarget", 0, 1)
    journal(eng, now - 179, "motion", 1, 0)
    await eng.dog_walks.tick()
    assert (await eng.dog_walks.list(0, 10)) == []


async def test_window_close_dwell_waits_for_confirmed_delivery(advisors):
    _, eng, clock, inputs, _ = advisors
    await window_samples(eng, clock, 31)
    assert await notices(eng, "window_open")
    clock.advance(40 * 60)
    inputs.outdoor = 28
    await eng.window_advisor.tick()
    assert not (await notices(eng, "window_close"))


@pytest.mark.parametrize("check", ["dedupe", "expire"])
async def test_walk_rain_uses_slot_date_and_expires_at_slot(advisors, monkeypatch, check):
    _, eng, clock, inputs, _ = advisors
    slot = at("2026-12-08", "01:00")
    clock.now = at(DAY, "23:50")
    inputs.rain_at = int(slot // 3600) * 3600
    monkeypatch.setattr(eng.dog_walks, "usual_slot", lambda *_: slot)
    if check == "dedupe":
        eng.house.model["notifications"] = {"quiet": {"from": "02:00", "to": "07:00"}}
    await eng.dog_walks.rain(clock(), datetime.fromtimestamp(clock(), eng.zone).date())
    if check == "dedupe":
        clock.advance(20 * 60)
        await eng.dog_walks.rain(clock(), datetime.fromtimestamp(clock(), eng.zone).date())
        assert [r["source"] for r in (await notices(eng, "dog_walk_rain"))] == [
            "dog_walk_rain:2026-12-08"
        ]
    else:
        # Default quiet hours end after the walk slot, so no reminder is created.
        assert not await notices(eng, "dog_walk_rain")


async def test_digest_late_walk_and_changed_cutoff_are_counted_once(advisors):
    _, eng, clock, _, _ = advisors
    clock.now = at(DAY, "19:30")
    await eng.dog_walks.log(clock() - 600, clock(), "first")
    clock.now = at(DAY, "20:00")
    eng.notifications.tick()
    clock.advance(120)
    await eng.dog_walks.log(at(DAY, "19:49"), at(DAY, "19:59"), "late")
    preview = eng.notifications.preview()
    assert "Walks: 1 (10 min)" in preview["lines"]
    eng.house.model["notifications"] = {"digest_at": "18:00"}
    assert "Walks: 1 (10 min)" in eng.notifications.preview()["lines"]

    receipts = eng.store.db.execute(
        "SELECT walk_ids FROM home_digest_walk_receipts WHERE day=?", (DAY,)
    )
    assert json.loads(receipts.fetchone()[0]) == [1]
    # Rollback safety: home_digest_state keeps main's two columns.
    columns = [r[1] for r in eng.store.db.execute("PRAGMA table_info(home_digest_state)")]
    assert columns == ["day", "at"]


async def test_walk_writes_return_only_receipts_to_run_scope(advisors):
    core, eng, clock, _, _ = advisors
    change_policy(core.config, lambda p: p["clients"]["agy"].update(scopes=["routines:run"]))
    first = await eng.dog_walks.log(clock() - 60, clock(), "private")
    updated = await core.call(
        "agy", "home_dog_walk_update", {"id": first["id"], "status": "confirmed"}
    )
    assert updated.get("walk") == {"id": first["id"], "status": "confirmed"}
    logged = await core.call("agy", "home_dog_walk_log", {"note": "other private note"})
    assert set(logged["walk"]) == {"id", "status"}


async def test_advisor_work_is_isolated_and_journal_scan_is_narrow(advisors, monkeypatch):
    _, eng, clock, _, _ = advisors
    with eng.store.db:
        eng.store.db.execute(
            "INSERT INTO home_journal(at,kind,context,data) VALUES (?,'device','broken',?)",
            (clock() - 5, '{"accessory_id":"unrelated"}'),
        )
    event_thread = threading.get_ident()
    original = eng.dog_walks.journal_data
    reads = []

    def journal_read(*args):
        reads.append(threading.get_ident())
        return original(*args)

    monkeypatch.setattr(eng.dog_walks, "journal_data", journal_read)
    await eng.dog_walks.scan(clock(), *eng.dog_walks.devices())
    assert reads and event_thread not in reads

    async def fail():
        raise RuntimeError("advisor tick failed")

    monkeypatch.setattr(eng.dog_walks, "tick", fail)
    await eng.advisor_tick()
    await eng.tick()


@pytest.mark.parametrize("manual_first", [True, False])
async def test_walk_log_reconciles_near_return_in_both_orders(advisors, manual_first):
    _, eng, clock, _, _ = advisors
    returned = clock() - 10
    pair(eng, returned - 900, returned)
    if manual_first:
        await eng.dog_walks.log(None, None, "park")
        clock.advance(120)
        await eng.dog_walks.tick()
    else:
        clock.advance(120)
        await eng.dog_walks.tick()
        await eng.dog_walks.log(None, None, "park")
    rows = await eng.dog_walks.list(0, 10)
    assert len(rows) == 1
    assert (rows[0]["duration_s"], rows[0]["note"]) == (900, "park")


async def test_unrepresentable_utc_walk_is_rejected_before_writing(advisors):
    core, eng, _, _, _ = advisors
    result = await core.call(
        "claude",
        "home_dog_walk_log",
        {
            "started": "0001-01-01T00:00:00+01:00",
        },
    )
    assert (await eng.dog_walks.list(0, 10)) == []
    assert result["error"]["code"] == "invalid_arguments"


async def test_window_uses_live_receipt_when_legacy_history_has_no_provenance(advisors):
    core, eng, clock, inputs, relay = advisors
    inputs.temps = False
    if eng.advisor_task:
        await eng.advisor_task
    eng.window_advisor.next_tick = 0
    for cid, value in (("bed-temp", 26), ("kitchen-temp", 25)):
        inputs.report(cid, clock(), value)
    await eng.window_advisor.tick()
    assert eng.window_advisor.cool_since is None
    clock.advance(60)
    await sensor(core, relay, "bed-temp", 26)
    await sensor(core, relay, "kitchen-temp", 25)
    if eng.advisor_task:
        await eng.advisor_task
    eng.window_advisor.reset("waiting_for_readings")
    eng.window_advisor.next_tick = 0
    now = clock()
    await window_samples(eng, clock, 31)
    assert (await notices(eng, "window_open"))[0]["at"] == now + 30 * 60


async def test_digest_window_dwell_starts_on_transport_confirmation(advisors, monkeypatch):
    core, eng, clock, inputs, _ = advisors
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(_, payload):
        assert payload["title"] == "Home digest"

    monkeypatch.setattr(core.alerts, "send", send)
    await set_variable(core, "house_mode", "Sleep")
    clock.now = at(DAY, "19:59")
    day = datetime.fromtimestamp(clock(), eng.zone).date()
    eng.window_advisor.notify("window_open", day, "Open")
    clock.advance(60)
    eng.notifications.tick()
    clock.advance(40 * 60)
    inputs.outdoor = 28
    await eng.window_advisor.tick()
    assert not (await notices(eng, "window_close"))
    await core.alerts.deliver_due(now=clock())
    clock.advance(29 * 60)
    await eng.window_advisor.tick()
    assert not (await notices(eng, "window_close"))
    clock.advance(60)
    await eng.window_advisor.tick()
    assert (await notices(eng, "window_close"))[0]["state"] == "digest"


async def test_walk_can_use_observed_contact_without_lock_state(advisors):
    _, eng, clock, _, _ = advisors
    returned = clock() - 120
    start = returned - 600
    journal(eng, start, "contact", 1, 0)
    journal(eng, start + 5, "contact", 0, 1)
    journal(eng, returned, "contact", 1, 0)
    journal(eng, returned + 5, "motion", 1, 0)
    await eng.dog_walks.tick()
    assert [(r["duration_s"], r["confidence"]) for r in (await eng.dog_walks.list(0, 10))] == [
        (600, "low")
    ]


async def test_legacy_notification_tick_runs_before_house_update(advisors, monkeypatch):
    _, eng, _, _, _ = advisors
    order = []
    monkeypatch.setattr(eng.notifications, "tick", lambda: order.append("notifications"))

    async def update():
        order.append("house")

    monkeypatch.setattr(eng, "update_house", update)
    await eng.tick()
    assert order == ["notifications", "house"]


async def test_door_watch_and_window_advice_use_same_worker_pass(advisors, monkeypatch):
    core, eng, clock, _, _ = advisors
    sent = []
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(channel, payload):
        assert channel == "ntfy"
        sent.append(payload)

    monkeypatch.setattr(core.alerts, "send", send)
    day = datetime.fromtimestamp(clock(), eng.zone).date()
    eng.notify("door-watch-test", "Door Watch", "Door unlocked", tier="urgent")
    clock.advance(1)
    eng.window_advisor.notify("window_open", day, "Open a window?")
    await set_variable(core, "house_mode", "Away")
    await core.alerts.deliver_due(now=clock())
    assert sent == [
        {
            "kind": "routine",
            "title": "Door Watch",
            "body": "Door unlocked",
            "tier": "urgent",
            "home_kind": "door",
            "at": clock() - 1,
        },
        {
            "kind": "routine",
            "title": "Window advisor",
            "body": "Open a window?",
            "tier": "normal",
            "home_kind": "other",
            "at": clock(),
        },
    ]


async def test_walk_writes_cannot_lock_routine_database(advisors):
    _, eng, _, _, _ = advisors
    path = eng.store.db.execute("PRAGMA database_list").fetchone()["file"]
    blocker = sqlite3.connect(path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        walk = await eng.dog_walks.log(None, None, "Park")
        assert walk["status"] == "confirmed"
        assert blocker.in_transaction
        assert str(eng.advisor_db.path) != path
    finally:
        blocker.close()


@pytest.mark.parametrize("late_build", [False, True])
async def test_expired_sleep_advice_stays_out_of_digest(advisors, monkeypatch, late_build):
    core, eng, clock, _, _ = advisors
    sent = []
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(_, payload):
        sent.append(payload["body"])

    monkeypatch.setattr(core.alerts, "send", send)
    await set_variable(core, "house_mode", "Sleep")
    clock.now = at(DAY, "19:59" if late_build else "20:00")
    if not late_build:
        eng.notifications.tick()
        clock.advance(60)
    day = datetime.fromtimestamp(clock(), eng.zone).date()
    eng.window_advisor.notify("window_open", day, "Expired window advice")
    eng.notify("ordinary-digest", "Routine", "Included")
    if late_build:
        assert any("Expired window advice" in line for line in eng.notifications.preview()["lines"])
        clock.now = at("2026-12-08", "00:01")
    else:
        clock.now = at("2026-12-08", "20:00")
    assert all("Expired window advice" not in line for line in eng.notifications.preview()["lines"])
    eng.notifications.tick()
    await core.alerts.deliver_due(now=clock())
    assert len(sent) == 1
    assert "Routine: Included" in sent[0]
    assert "Expired window advice" not in sent[0]


@pytest.mark.parametrize("missing", ["provenance", "reachability"])
async def test_sitter_requires_provenance_and_unbroken_coverage(advisors, missing):
    core, eng, clock, inputs, _ = advisors
    await set_variable(core, "house_mode", "Vacation")
    clock.now = at(DAY, "11:00")
    if missing == "reachability":
        for reachable in (False, True):
            await eng.on_event(
                {
                    "type": "reachability",
                    "accessoryId": "front-lock",
                    "reachable": reachable,
                    "ts": iso(clock()),
                }
            )
            clock.advance(60)
    clock.now = at(DAY, "12:01")
    if missing == "provenance":
        eng.device_reports.save(
            "lock-state", {"origin": "notification", "value": 1}, received=clock() - 60
        )
    else:
        inputs.lock_readback(clock() - 60)
    await eng.dog_walks.tick()
    clock.advance(60)
    await eng.dog_walks.tick()
    assert not (await notices(eng, "dog_sitter"))
    result = await core.call("claude", "home_insights", {})
    assert [item["kind"] for item in result["insights"]].count("sitter_check_unavailable") == 1


async def test_manual_return_reconciles_confirmed_and_corrected_walks(advisors):
    core, eng, clock, _, _ = advisors
    end = clock() - 120
    pair(eng, end - 900, end)
    await eng.dog_walks.tick()
    inferred = (await eng.dog_walks.list(0, 10))[0]
    await core.call("claude", "home_dog_walk_update", {"id": inferred["id"], "status": "confirmed"})
    response = await core.call("claude", "home_dog_walk_log", {"note": "Park"})
    assert response["walk"]["id"] == inferred["id"]
    assert len(await eng.dog_walks.list(0, 10)) == 1


async def test_busy_advisor_writer_does_not_hold_up_routine_alert(advisors, monkeypatch):
    core, eng, clock, _, _ = advisors
    sent = []
    monkeypatch.setattr(core.alerts, "channels", lambda: ["ntfy"])

    async def send(_, payload):
        sent.append(payload["title"])

    monkeypatch.setattr(core.alerts, "send", send)
    await eng.dog_walks.refresh_digest()
    blocker = sqlite3.connect(eng.advisor_db.path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        blocked = asyncio.create_task(eng.dog_walks.log(None, None, "Park"))
        eng.notify("door-watch-during-write", "Door Watch", "Door unlocked", tier="urgent")
        async with asyncio.timeout(0.2):
            await core.alerts.deliver_due(now=clock())
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await blocked
    finally:
        blocker.close()
    assert sent == ["Door Watch"]


def test_walk_line_failure_never_blocks_deferred_notices_or_digest():
    """A broken walk log must not stop the notification tick (Claude review, Dec 9)."""
    from types import SimpleNamespace

    from switchboard.routines.notifications import HomeNotifications

    def boom(_due):
        raise RuntimeError("walk log broken")

    notifications = HomeNotifications.__new__(HomeNotifications)
    notifications.engine = SimpleNamespace(dog_walks=SimpleNamespace(digest_line=boom))
    assert notifications.walk_line(0) == (None, [])
