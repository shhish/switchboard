"""Home issue detection, durable journal evidence and the public tool workflow."""

from datetime import UTC, datetime

import pytest

from switchboard.core import Core
from switchboard.routines.engine import RoutineEngine
from switchboard.routines.home_issues import BATTERY_NOTICE_S, SCAN_S

from .conftest import change_policy
from .test_routines import accessory, char, home_rows


@pytest.fixture
async def issues(config, monkeypatch):
    change_policy(config, lambda p: p["clients"]["codex"]["scopes"].append("routines:run"))
    core = Core(config)
    now = [1_800_000_000.0]
    eng = core.routines = RoutineEngine(core, clock=lambda: now[0])
    notices = []
    monkeypatch.setattr(eng, "notify", lambda *args, **kwargs: notices.append(args))
    eng.index_ready = eng.connected = True
    try:
        yield core, now, notices
    finally:
        await core.close()


async def test_device_issues_detect_and_recover_with_notification_throttle(issues):
    core, now, notices = issues
    eng = core.routines
    battery = char("battery-level", "batteryLevel", 20)
    lost = accessory("lost", "Lamp", "Office", "lightbulb", [], reachable=False)
    empty = accessory("empty", "Fan", "Office", "fan", [])
    working = accessory(
        "working",
        "Switch",
        "Office",
        "switch",
        [{"type": "switch", "characteristics": [char("power", "on", False)]}],
    )
    sensor = accessory(
        "battery",
        "Sensor",
        "Office",
        "sensor",
        [{"type": "battery", "characteristics": [battery]}],
    )
    eng.index.load([lost, empty, working, sensor])
    await eng.tick()
    assert {item["kind"] for item in eng.issues.list("open", 20)[0]} == {"battery"}

    eng.index.apply({"type": "characteristic", "characteristicId": "battery-level", "value": 75})
    now[0] += SCAN_S - 1
    await eng.tick()
    assert eng.issues.list("open", 20)[0][0]["kind"] == "battery"
    now[0] += 1
    await eng.tick()
    assert eng.issues.list("resolved", 20)[0][0]["kind"] == "battery"
    eng.index.apply({"type": "characteristic", "characteristicId": "battery-level", "value": 19})
    now[0] += 3601
    await eng.tick()
    assert {item["kind"] for item in eng.issues.list("open", 20)[0]} == {
        "battery",
        "unreachable",
        "no_state",
    }
    assert len(notices) == 3

    eng.index.apply({"type": "reachability", "accessoryId": "lost", "reachable": True})
    eng.index.apply({"type": "characteristic", "characteristicId": "battery-level", "value": 75})
    eng.index.load(
        [
            {**lost, "reachable": True, "state": {"on": False}},
            {**empty, "state": {"on": False}},
            working,
            sensor,
        ]
    )
    eng.index.apply({"type": "characteristic", "characteristicId": "battery-level", "value": 75})
    now[0] += SCAN_S
    await eng.tick()
    resolved, _ = eng.issues.list("resolved", 20)
    assert {item["kind"] for item in resolved} == {"battery", "unreachable", "no_state"}
    assert all(item["notes"][-1]["text"] == "Condition cleared." for item in resolved)
    assert len(notices) == 3

    now[0] += BATTERY_NOTICE_S
    eng.index.apply({"type": "characteristic", "characteristicId": "battery-level", "value": 20})
    await eng.tick()
    assert len(notices) == 4


async def test_unobserved_time_does_not_count_and_false_is_a_value(issues):
    core, now, notices = issues
    eng = core.routines
    row = accessory("fan", "Fan", "Office", "fan", [], reachable=False)
    eng.index.load([row])
    await eng.tick()
    now[0] += 1801
    eng.index.reset_health()
    eng.index.load([row])
    await eng.tick()
    assert not notices
    now[0] += 1801
    await eng.tick()
    assert len(notices) == 1
    assert eng.issues.list("open", 20)[0][0]["kind"] == "unreachable"


@pytest.mark.parametrize("status", ["failed", "indeterminate"])
async def test_journal_issues_resolve_after_success(issues, status):
    core, now, notices = issues
    eng = core.routines
    eng.index.load(home_rows())
    eng.store.add_run("first", "home.test", "hash", {}, 0, None, None)
    eng.store.start_step("first", "0", "home.set")
    eng.store.finish_step(
        "first",
        "0",
        "failed",
        {"accessories": [], "failed_accessory": "light-1"},
        "backend_error",
    )
    eng.finish_run("first", status, status)
    await eng.tick()
    initial, _ = eng.issues.list("open", 20)
    assert {item["kind"] for item in initial} == {"write_failed", "routine_failed"}
    assert (
        next(item for item in initial if item["kind"] == "write_failed")["accessory_label"]
        == "Hall/Ceiling"
    )
    assert len(notices) == 2

    now[0] += SCAN_S
    eng.store.add_run("second", "home.test", "new-hash", {}, 0, None, None)
    eng.store.start_step("second", "0", "home.set")
    eng.store.finish_step("second", "0", "done", {"accessories": ["light-1"]})
    eng.store.finish_run("second", "succeeded")
    await eng.tick()
    resolved, _ = eng.issues.list("resolved", 20)
    assert {item["id"] for item in initial} == {item["id"] for item in resolved}
    assert all(item["notes"][-1]["by"] == "auto" for item in resolved)
    assert len(notices) == 2


async def test_manual_issues_add_list_annotate_snooze_and_resolve(issues):
    core, now, notices = issues
    core.routines.index.load(home_rows())
    denied = await core.call("dot", "home_issue_add", {"title": "Lamp flickers"})
    assert denied["error"]["code"] == "scope_denied"
    first = await core.call(
        "codex",
        "home_issue_add",
        {"title": "Lamp flickers", "detail": "After sunset", "accessory": "Hall/Ceiling"},
    )
    row = first["issue"]
    assert row["kind"] == "manual" and row["source"] == "codex" and row["key"] is None
    assert row["accessory_id"] == "light-1" and row["accessory_label"] == "Hall/Ceiling"
    ident = row["id"]
    invalid = await core.call("codex", "home_issue_update", {"id": ident, "status": "snoozed"})
    assert invalid["error"]["code"] == "invalid_arguments"
    until = datetime.fromtimestamp(now[0] + 3600, UTC).isoformat()
    snoozed = await core.call(
        "codex",
        "home_issue_update",
        {"id": ident, "note": "Checking tomorrow", "snooze_until": until},
    )
    assert snoozed["issue"]["status"] == "snoozed" and snoozed["issue"]["snooze_until"] == until
    assert snoozed["issue"]["notes"][0]["text"] == "Checking tomorrow"
    assert not (await core.call("codex", "home_issues", {"status": "open"}))["issues"]
    now[0] += 3601
    await core.routines.tick()
    assert (await core.call("codex", "home_issues", {"status": "open"}))["issues"][0]["id"] == ident
    resolved = await core.call("codex", "home_issue_update", {"id": ident, "status": "resolved"})
    assert resolved["issue"]["status"] == "resolved" and resolved["issue"]["resolved_at"]
    assert len(notices) == 1


async def test_battery_flag_is_independent_of_percentage(issues):
    core, now, notices = issues
    eng = core.routines
    eng.index.load(
        [
            accessory(
                "sensor",
                "Sensor",
                "Office",
                "sensor",
                [
                    {
                        "type": "battery",
                        "characteristics": [
                            char("battery-level", "batteryLevel", 85),
                            char("low-battery", "lowBattery", 1),
                        ],
                    }
                ],
            ),
        ]
    )
    await eng.tick()
    assert eng.issues.list("open", 10)[0][0]["kind"] == "battery"
    assert len(notices) == 1
    eng.index.apply({"type": "characteristic", "characteristicId": "low-battery", "value": None})
    now[0] += SCAN_S
    await eng.tick()
    assert eng.issues.list("open", 10)[0]
    eng.index.apply({"type": "characteristic", "characteristicId": "low-battery", "value": 0})
    now[0] += SCAN_S
    await eng.tick()
    assert eng.issues.list("resolved", 10)[0][0]["kind"] == "battery"
    assert len(notices) == 1


@pytest.mark.parametrize("kind", ["front_door_unlocked", "lights_left_on", "added_later"])
async def test_every_detected_kind_can_be_listed(issues, kind):
    core, now, _ = issues
    eng = core.routines
    with eng.issues.db:
        eng.issues.observe(kind, "thing", True, now[0], "Title", "Detail", None, None)
    result = await core.call("claude", "home_issues", {})
    assert result["status"] == "ok", result
    assert [item["kind"] for item in result["issues"]] == [kind]
