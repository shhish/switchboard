"""Regressions from the independent review of the home journal and learner."""

import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, timedelta

import pytest
import yaml

from switchboard.errors import CapabilityError
from switchboard.routines import learner
from switchboard.routines.house import iso
from switchboard.routines.journal import DAY

from .conftest import change_policy
from .test_home_learning import (
    MODEL,
    activate,
    activate_model,
    advance,
    at,
    context,
    journal,
    observe,
    record,
    sensor,
    set_variable,
    suggestions,
    until,
)
from .test_house import house as house
from .test_house import service
from .test_routines import char
from .test_routines import home as home

DRAFT = {
    "type": "routine_yaml",
    "routine": "test.learned",
    "yaml": (
        "routine: test.learned\ntriggers: [manual]\nsteps: [{notify: {title: Test, message: Test}}]"
    ),
}


def add_suggestion(eng, proposal, ts=None, name="test"):
    with eng.store.db:
        return eng.learner.save(
            learner.Pattern("manual_habit", (name,), "Test", "Evidence", [], 1, proposal),
            eng.clock() if ts is None else ts,
        )


@pytest.mark.parametrize(
    ("nested", "expected"),
    [
        ("home_variable_set", "invalid_value"),
        ("home_model_propose", "invalid_model"),
        ("routines_propose", "scope_denied"),
        ("routines_activate", "not_found"),
        ("routines_request_approval", "backend_down"),
        ("activation_hint", "backend_down"),
        ("disabled", "suggestion_stale"),
        ("superseded", "suggestion_stale"),
    ],
)
async def test_accept_propagates_nested_errors_and_leaves_feedback_open(
    house, monkeypatch, nested, expected
):
    core, _, clock = house
    eng = core.routines
    await activate_model(core)
    draft = DRAFT
    if nested == "home_variable_set":
        draft = {"type": "setting_change", "name": "guests", "from": False, "to": True}
    if nested == "home_model_propose":
        from switchboard.routines.store import MODEL_RECORD

        draft = {
            "type": "model_yaml",
            "yaml": MODEL,
            "base_hash": eng.store.version(routine=MODEL_RECORD, status="active")["hash"],
        }
    if nested in {"routines_activate", "activation_hint"}:
        change_policy(
            core.config,
            lambda policy: policy["clients"]["claude"]["scopes"].append("routines:activate"),
        )
    if nested == "routines_propose":
        change_policy(
            core.config,
            lambda policy: policy["clients"]["claude"]["scopes"].remove("routines:propose"),
        )
    eng.store.set_meta(
        "home_learning_day", datetime.fromtimestamp(clock(), eng.zone).date().isoformat()
    )
    async with eng.learner.feedback:
        ident = add_suggestion(eng, draft)
    call = core.call

    async def nested_call(client, tool, args, ctx=None):
        if tool == "routines_propose" and nested in {"disabled", "superseded"}:
            return {
                "status": nested,
                "routine": draft["routine"],
                "hash": "0" * 64,
                "risk": {"level": "low"},
            }
        if tool == "routines_activate" and nested == "activation_hint":
            return {"status": "owner_required", "request_approval": {"error": expected}}
        if tool == nested and tool != "routines_propose":
            return CapabilityError(expected, "Injected capability error").result()
        return await call(client, tool, args, ctx)

    monkeypatch.setattr(core, "call", nested_call)
    for _ in range(2):
        response = await call(
            "claude", "home_suggestion_update", {"id": ident, "status": "accepted"}
        )
        assert response["error"]["code"] == expected, response
        row = eng.store.db.execute(
            "SELECT status,receipt FROM home_suggestions WHERE id=?", (ident,)
        ).fetchone()
        assert tuple(row) == ("new", None)


@pytest.mark.parametrize(
    "site",
    [
        "device",
        "presence",
        "variable",
        "write",
        "finish_run",
        "skip",
        "event",
        "prune_presence",
        "issues_scan",
        "issue",
        "learner_tick",
        "reconcile_devices",
    ],
)
async def test_optional_recording_failures_do_not_interrupt_automation(house, monkeypatch, site):
    core, fake, clock = house
    eng = core.routines
    await activate_model(core)
    await advance(core, clock, 150)
    await activate(
        core,
        """
routine: test.journal_guard
triggers:
  - event: {name: bedtime}
  - variable: {name: house_mode, to: Sleep}
  - variable: {name: kitchen_occupied, to: occupied}
steps: [{home.set: {device: Kitchen/Main light, on: true}}]
""",
    )
    reached = []
    commit_checks = []

    def broken(*args, **kwargs):
        reached.append(site)
        if site == "finish_run":
            commit_checks.append(not eng.store.db.in_transaction)
            # A second connection must already be able to see the completed state.
            with closing(sqlite3.connect(eng.learner.read_uri, uri=True)) as db:
                row = db.execute(
                    "SELECT finished_at FROM routine_runs WHERE run_id=?", (args[0]["run_id"],)
                ).fetchone()
            commit_checks.append(row[0] is not None)
        raise sqlite3.OperationalError("injected journal failure")

    if site in {"skip", "event"}:
        record_entry = eng.journal.record

        def targeted(kind, **kwargs):
            if kind == site:
                broken()
            return record_entry(kind, **kwargs)

        monkeypatch.setattr(eng.journal, "record", targeted)
    elif site == "issues_scan":
        monkeypatch.setattr(eng.issues, "scan", broken)
    elif site == "learner_tick":

        async def fail_tick():
            broken()

        monkeypatch.setattr(eng.learner, "tick", fail_tick)
    else:
        monkeypatch.setattr(eng.journal, site, broken)

    await eng.reload()
    await eng.refresh_index()
    await sensor(core, fake, "motion", True)
    await until(lambda: len(fake.writes) == 1 and not eng.running["test.journal_guard"])
    await set_variable(core, "house_mode", "Sleep")
    await until(lambda: len(fake.writes) == 2 and not eng.running["test.journal_guard"])
    event = await core.call("claude", "home_event_fire", {"name": "bedtime"})
    assert event["status"] == "fired", event
    await until(lambda: len(fake.writes) == 3)
    eng.skip("test.journal_guard", "test guard")
    issue = await core.call("claude", "home_issue_add", {"title": "Check a light"})
    assert issue["status"] == "ok", issue
    clock.advance(10)
    await eng.tick()
    await until(lambda: eng.learning_task is None or eng.learning_task.done())
    await until(lambda: all(row["finished_at"] for row in eng.store.runs("test.journal_guard")))
    assert [row["status"] for row in eng.store.runs("test.journal_guard")] == ["succeeded"] * 3
    assert all(commit_checks)
    assert eng.connected and reached


async def test_learner_uses_a_read_only_worker_and_keeps_the_event_loop_responsive(
    house, monkeypatch
):
    core, fake, clock = house
    clock.now = at("2026-12-15", "03:39")
    original = learner.LearningAnalysis.compute
    release = threading.Event()
    started = asyncio.Event()
    worker = []
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()

    def work(analysis, uri, now):
        worker.append(threading.get_ident())
        with (
            closing(sqlite3.connect(uri, uri=True)) as db,
            pytest.raises(sqlite3.OperationalError, match="readonly"),
        ):
            db.execute("DELETE FROM home_journal")
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise RuntimeError("the event loop did not respond")
        return original(analysis, uri, now)

    monkeypatch.setattr(learner.LearningAnalysis, "compute", work)
    request = asyncio.create_task(core.call("claude", "home_learn_now", {}))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await observe(core, fake, "main-on", True, via="outside")
        assert (await journal(core, kinds=["device"]))["entries"][0]["to"] is True
        assert not request.done()
        assert len(worker) == 1 and worker[0] != loop_thread
    finally:
        release.set()
        result = await request
    assert result["status"] == "ok", result


async def test_rhythm_history_is_bounded_uses_high_confidence_and_rebuilds_after_forget(house):
    core, _, clock = house
    eng = core.routines
    clock.now = at("2026-12-15", "04:00")
    for room, days_ago, confidence in [
        ("ancient", 190, "high"),
        ("office", 20, "low"),
        ("office", 1, "high"),
    ]:
        start = clock() - days_ago * DAY + 6 * 3600
        record(
            eng,
            "presence",
            start + 3600,
            room=room,
            room_label=room,
            confidence=confidence,
            started=iso(start),
            ended=iso(start + 3600),
            duration_s=3600,
        )
    await eng.learner.tick()
    rows = (await core.call("claude", "home_rhythms", {}))["rooms"]
    assert [row["room"] for row in rows] == ["office"]
    assert rows[0]["slots"]["weekday"][40:44] == [1] * 4
    low = clock() - 20 * DAY + 6 * 3600
    result = await core.call(
        "owner", "home_journal_forget", {"from": iso(low), "to": iso(low + 3601)}
    )
    assert result["deleted"] == 1
    assert not (await core.call("claude", "home_rhythms", {}))["rooms"]
    clock.advance(601)
    assert (await core.call("claude", "home_learn_now", {}))["status"] == "ok"
    assert (await core.call("claude", "home_rhythms", {}))["rooms"] == rows


async def test_silent_sensor_scan_visits_each_rooms_history_a_bounded_number_of_times(house):
    core, _, clock = house
    analysis = learner.LearningAnalysis(core.routines)
    clock.now = at("2026-12-21", "03:40")
    visits = {}

    class Intervals(list):
        def __init__(self, name, rows):
            super().__init__(rows)
            self.name = name

        def __iter__(self):
            visits[self.name] = visits.get(self.name, 0) + 1
            return super().__iter__()

    history, labels = {}, {}
    start = date(2026, 11, 23)
    for index in range(16):
        name = f"room_{index}"
        analysis.sensors[name] = [(f"sensor-{index}", "motion")]
        samples = []
        for day_offset in range(28):
            day = start + timedelta(days=day_offset)
            # Most rooms go quiet 7 weekdays ago, while one stays occupied.
            if day.weekday() < 5 and (index == 0 or day_offset < 17):
                ts = at(day, "09:30")
                samples.append((ts, ts + 3600, "high"))
        history[name] = Intervals(name, samples)
        labels[name] = name
    issues = list(analysis.silent_sensors((history, labels), clock(), {}))
    assert len(issues) == 15
    assert max(visits.values()) <= 3


async def test_closed_suggestions_and_orphaned_writes_are_pruned_with_indexed_queries(house):
    core, _, clock = house
    eng = core.routines
    db = eng.store.db
    names = {
        row["name"]
        for table in ("home_journal", "journal_writes", "home_suggestions")
        for row in db.execute(f"PRAGMA index_list({table})")
    }
    assert {
        "journal_writes_time",
        "home_journal_room_time",
        "home_journal_routine_time",
        "home_suggestions_status",
    } <= names
    with db:
        eng.journal.write("missing-run", "test.guard", "k-main", "on", False, clock() - 8 * DAY)
        eng.journal.write("recent-run", "test.guard", "k-main", "on", False, clock() - DAY)
    eng.journal.compact(clock())
    assert db.execute("SELECT run FROM journal_writes").fetchone()["run"] == "recent-run"
    assert db.execute("SELECT count(*) FROM journal_writes").fetchone()[0] == 1

    old = [
        add_suggestion(eng, DRAFT, clock() - 181 * DAY, state)
        for state in ("accepted", "superseded", "dismissed")
    ]
    recent = add_suggestion(eng, DRAFT, clock() - 59 * DAY, "recent")
    with db:
        db.executemany(
            "UPDATE home_suggestions SET status=? WHERE id=?",
            zip(("accepted", "superseded", "dismissed"), old, strict=True),
        )
        db.execute("UPDATE home_suggestions SET status='dismissed' WHERE id=?", (recent,))
    clock.advance(601)
    await core.call("claude", "home_learn_now", {})
    assert [row["id"] for row in db.execute("SELECT id FROM home_suggestions")] == [recent]


@pytest.mark.parametrize(
    "kind",
    [
        "garageDoor",
        "door",
        "windowCovering",
        "airPurifier",
        "humidifier",
        "dehumidifier",
        "heater",
        "airConditioner",
        "valve",
        "securitySystem",
    ],
)
async def test_supported_actuators_record_scene_changes_and_deduplicate_echoes(house, kind):
    core, fake, _ = house
    fake.rows.append(
        service("extra", "Extra", kind, char("extra-target", "targetPosition", 0, True))
    )
    await core.routines.refresh_index()
    await observe(core, fake, "extra-target", 80, origin="scene", by="homeyy")
    await observe(core, fake, "extra-target", 80, via="homerelay", by="homeyy")
    rows = (await journal(core, kinds=["device"]))["entries"]
    assert [(r["actor"], r["origin"], r["from"], r["to"]) for r in rows] == [
        ("app:homeyy", "scene", 0, 80),
    ]


@pytest.mark.parametrize("gap", [False, True])
async def test_snapshot_reconciles_journal_values_after_refresh_or_gap(house, gap):
    core, fake, _ = house
    eng = core.routines
    await observe(core, fake, "main-on", True, via="outside")
    # HomeRelay changed during the disconnect and refreshed to the opposite value.
    fake.row("k-main")["services"][0]["characteristics"][0]["value"] = False
    if gap:
        await eng.on_frame({"event": "gap"}, {"type": "gap"})
    else:
        await eng.refresh_index()
    await observe(core, fake, "main-on", True, via="outside")
    rows = (await journal(core, kinds=["device"]))["entries"]
    assert [(r["from"], r["to"]) for r in rows] == [(False, True), (False, True)]


async def test_short_ghost_detections_never_feed_false_off_learning(house):
    core, fake, clock = house
    eng = core.routines
    await activate_model(core)
    await set_variable(core, "kitchen_off_delay", "30s")
    await advance(core, clock, 31)
    for i in range(3):
        with eng.store.db:
            eng.journal.write(f"fake-{i}", "test.power", "k-main", "on", False, clock())
        await sensor(core, fake, "motion", True)
        assert not (await journal(core, kinds=["false_off"]))["entries"]
        clock.advance(2)
        await sensor(core, fake, "motion", False)
        await advance(core, clock, 31)
    rows = (await journal(core, kinds=["presence", "false_off"]))["entries"]
    assert [r["confidence"] for r in rows] == ["low"] * 3


async def test_borrowed_sensor_does_not_rename_or_create_false_off_for_another_room(house):
    core, fake, clock = house
    eng = core.routines
    model = yaml.safe_load(MODEL)
    model["variables"]["office"] = {
        "type": "occupancy",
        "label": "Office",
        "hold": "30s",
        "sensors": ["Hall/Motion"],
    }
    await activate_model(core, yaml.safe_dump(model))
    await advance(core, clock, 31)
    with eng.store.db:
        eng.journal.write("hall-run", "test.hall", "light-1", "on", False, clock())
    await sensor(core, fake, "c-motion", True)
    await advance(core, clock, 12)
    assert not (await journal(core, kinds=["false_off"]))["entries"]
    await observe(core, fake, "c-on", True, via="outside")
    rows = (await journal(core, kinds=["device", "override"], room="Hall"))["entries"]
    assert len(rows) == 2 and all(row["room"] == "Hall" for row in rows)
    assert not (await journal(core, kinds=["device", "override"], room="Office"))["entries"]


async def test_newer_power_off_invalidates_old_level_override_evidence(house):
    core, fake, clock = house
    eng = core.routines
    with eng.store.db:
        eng.journal.write("a", "test.level", "k-sink", "brightness", 20, clock() - 120)
        eng.journal.write("b", "test.power", "k-sink", "on", False, clock() - 30)
    await observe(core, fake, "sink-on", True, via="outside")
    await observe(core, fake, "sink-bri", 80, via="outside")
    rows = (await journal(core, kinds=["override"]))["entries"]
    assert [(r["run"], r["characteristic"]) for r in rows] == [("b", "on")]


@pytest.mark.parametrize(
    ("kind", "attribute", "old", "new"),
    [
        ("thermostat", "targetTemperature", 19, 23),
        ("windowCovering", "targetPosition", 0, 40),
        ("lightbulb", "colorTemperature", 160, 330),
    ],
)
async def test_overrides_include_climate_cover_and_color_levels(house, kind, attribute, old, new):
    core, fake, clock = house
    eng = core.routines
    fake.rows.append(service("extra", "Extra", kind, char("extra-target", attribute, old, True)))
    await eng.refresh_index()
    with eng.store.db:
        eng.journal.write("level-run", "test.level", "extra", attribute, old, clock())
    await observe(core, fake, "extra-target", new, via="outside")
    row = (await journal(core, kinds=["override"]))["entries"][0]
    assert row["characteristic"] == attribute and row["to"] == new


async def test_manual_habit_requires_four_distinct_days(house):
    core, _, clock = house
    eng = core.routines
    clock.now = at("2026-12-15", "03:39")
    for i in range(4):
        ts = at("2026-12-14", "09:30") + i * 60
        record(
            eng,
            "device",
            ts,
            room="Kitchen",
            accessory="Kitchen/Main light",
            accessory_id="k-main",
            characteristic="on",
            to=True,
            actor="outside",
        )
    assert (await core.call("claude", "home_learn_now", {}))["suggestions"] == 0
    assert await suggestions(core) == []


def override_samples(eng, days, *, boundary="22:30", minute="22:44"):
    return [
        {
            "id": index,
            "at": ts,
            "routine": "test.occupied",
            "room": "kitchen_occupied",
            "accessory": "Kitchen/Main light",
            "accessory_id": "k-main",
            "characteristic": "on",
            "to": True,
            "context": context(
                eng,
                ts,
                time_of_day="Night",
                period_started=at(day, boundary),
                occupied=["kitchen_occupied"],
            ),
        }
        for index, day in enumerate(days, start=1)
        if (ts := at(day, minute))
    ]


@pytest.mark.parametrize(
    "boundary",
    [
        {"sun": "sunset", "earliest": "22:40"},
        {"dark": {"below": -3, "cloudy_below": 0}, "earliest": "22:35", "latest": "22:44"},
        {"light": {"above": 10, "cloudy_above": 15}, "latest": "22:40"},
    ],
)
async def test_period_move_does_not_cross_solar_or_weather_boundary(house, boundary):
    core, _, _ = house
    eng = core.routines
    model = yaml.safe_load(MODEL)
    model["variables"]["time_of_day"]["schedule"] = [
        {"value": "Night", "start": {"at": "22:30"}},
        {"value": "Morning", "start": boundary},
    ]
    await activate_model(core, yaml.safe_dump(model))
    rows = override_samples(eng, [f"2026-12-{i:02d}" for i in (7, 8, 9, 10)])
    assert learner.LearningAnalysis(eng).period_adjustment(rows, "Night") is None


async def test_period_boundary_tie_is_independent_of_evidence_order(house, monkeypatch):
    core, _, _ = house
    eng = core.routines
    model = yaml.safe_load(MODEL)
    model["variables"]["time_of_day"]["schedule"] = [{"value": "Night", "start": {"at": "22:30"}}]
    await activate_model(core, yaml.safe_dump(model))
    # Make both groups eligible so the test exercises the explicit tie-break.
    monkeypatch.setattr(learner, "MIN_CONFIDENCE", 0.5)
    days = [
        "2026-11-28",
        "2026-11-29",
        "2026-12-05",
        "2026-12-06",
        "2026-12-07",
        "2026-12-08",
        "2026-12-09",
        "2026-12-10",
    ]
    rows = override_samples(eng, days)
    analysis = learner.LearningAnalysis(eng)
    proposed = analysis.period_adjustment(rows, "Night")
    assert proposed == analysis.period_adjustment(list(reversed(rows)), "Night")
    assert "weekdays" in proposed["summary"]


@pytest.mark.parametrize("unsafe", [None, "stop", "wait", "existing"])
async def test_override_branch_edits_only_a_simple_occupied_path(house, unsafe):
    core, _, _ = house
    eng = core.routines
    await activate_model(core)
    occupied = {"variable": {"name": "kitchen_occupied", "is": "occupied"}}
    empty = {"variable": {"name": "kitchen_occupied", "is": "empty"}}
    routine = {
        "routine": "test.occupied",
        "mode": "restart",
        "triggers": [{"variable": {"name": "kitchen_occupied"}}],
        "steps": [
            {"if": occupied, "then": [{"home.set": {"device": "k-sink", "on": True}}]},
            {"if": empty, "then": [{"home.set": {"device": "k-sink", "on": False}}]},
        ],
    }
    if unsafe == "stop":
        routine["steps"].insert(0, "stop")
    elif unsafe == "wait":
        routine["steps"][0]["then"].append({"wait": "1m"})
    elif unsafe == "existing":
        condition = {"all": [occupied, {"variable": {"name": "time_of_day", "is": "Night"}}]}
        routine["steps"][0]["then"].append(
            {
                "if": condition,
                "then": [
                    {"wait": "5m"},
                    {
                        "if": condition,
                        "then": [
                            {
                                "home.set": {
                                    "device": "k-main",
                                    "on": True,
                                }
                            }
                        ],
                    },
                ],
            }
        )
    await activate(core, yaml.safe_dump(routine))
    rows = override_samples(eng, [f"2026-12-{i:02d}" for i in (7, 8, 9, 10)])
    proposal = learner.LearningAnalysis(eng).extra_branch(rows, "Night")
    if unsafe:
        assert proposal["type"] == "diff_summary"
    else:
        assert proposal["type"] == "routine_yaml"
        steps = yaml.safe_load(proposal["yaml"])["steps"]
        assert len(steps) == 2 and steps[1] == routine["steps"][1]
        assert steps[0]["then"][-1]["then"][0] == {"wait": "5m"}
        assert steps[0]["then"][0] == routine["steps"][0]["then"][0]


@pytest.mark.parametrize("cross_snapshot", [False, True])
async def test_silent_sensor_uses_today_activity_and_journals_the_logical_room(
    house, cross_snapshot
):
    core, fake, clock = house
    eng = core.routines
    model = yaml.safe_load(MODEL)
    model["variables"]["office"] = {
        "type": "occupancy",
        "label": "Office",
        "hold": "30s",
        "sensors": ["Hall/Motion", "Kitchen/Presence"],
    }
    await activate_model(core, yaml.safe_dump(model))
    clock.now = at("2026-12-21", "03:40")
    for i in range(28):
        day = date(2026, 11, 23) + timedelta(days=i)
        if day.weekday() < 5:
            seed_presence(eng, "office" if i < 17 else "kitchen_occupied", at(day, "09:30"))
    if not cross_snapshot:
        seed_presence(eng, "office", at("2026-12-21", "01:00"))
        result = await core.call("claude", "home_learn_now", {})
        assert result["sensor_issues"] == 0
        assert not (await journal(core, kinds=["issue"], room="Office"))["entries"]
        return

    await eng.learner.tick()
    rows = (await journal(core, kinds=["issue"], room="Office"))["entries"]
    assert [(r["status"], r["room"], r["accessory_id"]) for r in rows] == [("open", "office", None)]
    clock.now = at("2026-12-22", "03:30")
    fake.row("motion-1")["services"][0]["characteristics"][0]["value"] = True
    await eng.refresh_index()  # A snapshot transition with no live detection callback.
    clock.advance(601)
    await eng.learner.tick()
    rows = (await journal(core, kinds=["issue"], room="Office"))["entries"]
    assert [r["status"] for r in rows] == ["resolved", "open"]


def seed_presence(eng, room, start):
    return record(
        eng,
        "presence",
        start + 3600,
        room=room,
        room_label=room.capitalize(),
        started=iso(start),
        ended=iso(start + 3600),
        confidence="high",
        duration_s=3600,
    )


async def test_recent_insights_report_when_results_are_truncated(house):
    core, _, clock = house
    db = core.routines.store.db
    with db:
        db.executemany(
            "INSERT INTO home_insights VALUES(?,?,?,?,?,?,?,?)",
            [
                (str(i), str(i), "manual_habit", "Title", "Detail", "[]", clock(), clock() + 60)
                for i in range(101)
            ],
        )
    result = await core.call("claude", "home_insights", {})
    assert len(result["insights"]) == 100 and result["truncated"] is True


async def test_ingestion_scrubs_untrusted_labels_and_feedback_is_hashed_in_audit(house):
    core, fake, clock = house
    eng = core.routines
    credential = "password: " + "fixtureCredential"
    fake.row("k-main")["name"] = f"Lamp\n{credential}"
    await eng.refresh_index()
    await observe(core, fake, "main-on", True, via="homerelay", by=f"client\n{credential}")
    await observe(
        core,
        fake,
        "main-on",
        False,
        via="automation",
        automation={"name": "Auto\r\n" + "z" * 300 + "\x04"},
    )
    await observe(core, fake, "main-on", True, via="automation", automation={})
    persisted = [
        json.loads(row["data"])
        for row in eng.store.db.execute(
            "SELECT data FROM home_journal WHERE kind='device' ORDER BY id"
        )
    ]
    assert [row["actor"] for row in persisted] == [
        "app:[REDACTED:secret]",
        "automation:Auto " + "z" * 195,
        "automation",
    ]
    assert all(row["accessory"] == "[REDACTED:secret]" for row in persisted)
    assert credential not in json.dumps((await journal(core, kinds=["device"]))["entries"])

    ident = add_suggestion(eng, DRAFT, clock())
    note = "I prefer the light off during breakfast"
    result = await core.call(
        "claude", "home_suggestion_update", {"id": ident, "status": "dismissed", "note": note}
    )
    assert result["suggestion"]["note"] == note
    args = eng.store.db.execute(
        "SELECT args_json FROM audit_log WHERE capability='home_suggestion_update' "
        "ORDER BY seq DESC LIMIT 1"
    ).fetchone()[0]
    assert note not in args and json.loads(args)["note"]["sha256"]
    assert note not in core.audit.path.read_text()
