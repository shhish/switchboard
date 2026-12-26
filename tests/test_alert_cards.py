"""Monitor incidents create and recover Slate work against fake Gitea only."""

from types import SimpleNamespace

import pytest

from switchboard.alert_config import alert_settings, monitor_settings
from switchboard.config import validate_probes

from .conftest import change_policy
from .test_board import board_api as _board_api

board_api = _board_api


def setup(core):
    core.config.monitor = monitor_settings(
        {
            "enabled": True,
            "alert_cards": {"repo": "project"},
            "failures_before_alert": 1,
            "reminder_hours": 1,
        }
    )
    core.config.alerts = alert_settings(
        {"ntfy": {"url_file": str(core.config.config_dir / "fake-topic")}}
    )
    core.config.probes = validate_probes([{"name": "sample", "url": "http://127.0.0.1:12345/"}])
    return core.monitor


async def transition(monitor, status, now, name="sample", reason="connection refused"):
    with monitor.db:
        monitor.transition({"name": name}, status, now, reason)
    await monitor.alert_cards.evaluate(now)


def alert_issue(state):
    return next(i for i in state["issues"].values() if i["title"].startswith("Alert:"))


async def test_first_alert_reminder_and_unclaimed_recovery(board_api):
    core, state, calls = board_api
    monitor = setup(core)
    await transition(monitor, "down", 100)
    card = alert_issue(state)
    assert card["title"] == "Alert: Sample is down"
    assert state["members"][card["id"]] == "Up next"
    assert "Probe: sample\nStatus: down\nSince (UTC): 1970-01-01T00:01:40+00:00" in card["body"]
    assert "Reason: connection refused" in card["body"]
    assert card["body"].endswith("alert-probe: sample") and "Added by system" in card["body"]
    assert "ops_service_status" in card["body"] and "allowlist and cooldown" in card["body"]
    await transition(monitor, "down", 3700)
    assert len([i for i in state["issues"].values() if i["title"].startswith("Alert:")]) == 1
    comments = state["comments"][card["number"]]
    assert "Still down (reminder)" in comments[-1]["body"]
    count = len(comments)
    await monitor.alert_cards.evaluate(3701)
    assert len(comments) == count
    await transition(monitor, "up", 3800)
    assert "Recovered at 1970-01-01T01:03:20+00:00 after 1 h 1 min" in comments[-1]["body"]
    assert card["state"] == "closed" and state["members"][card["id"]] == "Done"
    audit = core.storage.db.execute(
        "SELECT * FROM audit_log WHERE capability='board_add' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    assert audit["origin"] == "system" and audit["client"] is None and audit["outcome"] == "ok"


async def test_claimed_card_recovery_only_comments(board_api):
    core, state, _ = board_api
    monitor = setup(core)
    await transition(monitor, "down", 100)
    card = alert_issue(state)
    await core.call(
        "codex", "board_move", {"card": f"project#{card['number']}", "column": "In progress"}
    )
    await transition(monitor, "up", 200)
    assert "Recovered at" in state["comments"][card["number"]][-1]["body"]
    assert card["state"] == "open" and state["members"][card["id"]] == "In progress"


async def test_closed_card_creation_cap_survives_restart(board_api):
    from switchboard.alert_cards import AlertCards

    core, state, _ = board_api
    monitor = setup(core)
    await transition(monitor, "down", 100)
    card = alert_issue(state)
    await transition(monitor, "up", 200)
    await transition(monitor, "down", 300)
    assert len(state["issues"]) == 2  # Original fake card and first alert.
    monitor.alert_cards = AlertCards(monitor)
    await monitor.alert_cards.evaluate(100 + 6 * 3600 - 1)
    assert len(state["issues"]) == 2
    await monitor.alert_cards.evaluate(100 + 6 * 3600)
    assert len(state["issues"]) == 3
    assert card["state"] == "closed"


async def test_storage_guidance_sanitized_reason_and_off_default(board_api):
    core, state, _ = board_api
    monitor = setup(core)
    name = "storage:disk-" + "a" * 20
    await transition(monitor, "down", 100, name, "\ncapacity\x00 exceeded")
    card = alert_issue(state)
    assert "storage_breakdown before deleting" in card["body"]
    assert "Reason: capacity exceeded" in card["body"] and "\x00" not in card["body"]
    core.config.monitor = monitor_settings({})
    await transition(monitor, "down", 300, "off")
    assert (
        core.storage.db.execute("SELECT * FROM monitor_alert_cards WHERE name='off'").fetchone()
        is None
    )


async def test_gitea_failure_retries_next_cycle_and_never_breaks_cycle(board_api, monkeypatch):
    core, state, _ = board_api
    monitor = setup(core)
    # A witness keeps sample an individual incident, not an all-services outage.
    core.config.probes = validate_probes(
        [
            {"name": "sample", "url": "http://127.0.0.1:12345/"},
            {"name": "witness", "url": "http://127.0.0.1:12346/"},
        ]
    )

    async def probes():
        return {
            "services": [{"name": "sample", "status": "down"}, {"name": "witness", "status": "up"}]
        }

    async def privacy(now):
        return None

    monitor.probes = SimpleNamespace(run=probes)
    monkeypatch.setattr(monitor, "privacy_sample", privacy)
    state["overrides"]["/repos/example/project/issues"] = 500
    await monitor.cycle()
    assert not any(i["title"].startswith("Alert:") for i in state["issues"].values())
    assert (
        core.storage.db.execute(
            "SELECT value FROM monitor_meta WHERE key='alert_card_errors'"
        ).fetchone()[0]
        == 1
    )
    state["overrides"].clear()
    await monitor.cycle()  # No new notification needed to retry the stored card work.
    assert alert_issue(state)
    assert (
        core.storage.db.execute(
            "SELECT value FROM monitor_meta WHERE key='alert_card_errors'"
        ).fetchone()[0]
        == 0
    )


async def test_card_repo_allowlist_is_enforced(board_api):
    core, state, _ = board_api
    monitor = setup(core)
    change_policy(core.config, lambda p: p["allowlists"].update(git={"write_repos": []}))
    await transition(monitor, "down", 100)
    assert not any(i["title"].startswith("Alert:") for i in state["issues"].values())
    assert (
        core.storage.db.execute(
            "SELECT value FROM monitor_meta WHERE key='alert_card_errors'"
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize(
    "cards", [True, {"other": "project"}, {"repo": "bad/repo/path"}, {"repo": 3}]
)
def test_alert_cards_config_closed(cards):
    with pytest.raises(ValueError):
        monitor_settings({"alert_cards": cards})


async def test_failed_attachment_retries_same_issue(board_api):
    core, state, _ = board_api
    monitor = setup(core)
    # The first created issue is #2 / id 1002. Fail after creation, before attachment.
    state["overrides"]["/user/projects/19/columns/32/issues/1002"] = 500
    await transition(monitor, "down", 100)
    card = alert_issue(state)
    assert card["id"] not in state["members"]
    row = core.storage.db.execute(
        "SELECT * FROM monitor_alert_cards WHERE name='sample'"
    ).fetchone()
    assert row["card"] == "example/project#2" and row["created_at"] == 100
    state["overrides"].clear()
    await monitor.alert_cards.evaluate(160)
    assert len(state["issues"]) == 2 and state["members"][card["id"]] == "Up next"
    await monitor.alert_cards.evaluate(161)
    assert len(state["issues"]) == 2


async def test_recovery_cards_work_with_phone_recovery_off(board_api):
    core, state, _ = board_api
    monitor = setup(core)
    core.config.monitor["recovery_alerts"] = False
    await transition(monitor, "down", 100)
    await transition(monitor, "up", 200)
    card = alert_issue(state)
    assert card["state"] == "closed"
    assert "Recovered at" in state["comments"][card["number"]][-1]["body"]


@pytest.mark.parametrize(
    ("name", "status", "title"),
    [
        ("storage:disk-1", "down", "Alert: Backups is almost full"),
        ("storage:disk-1", "degraded", "Alert: Backups is filling up"),
        ("smart:disk-1", "down", "Alert: Backups reports a drive health problem"),
    ],
)
async def test_drive_cards_say_what_is_wrong_with_the_drive(board_api, name, status, title):
    core, state, _ = board_api
    monitor = setup(core)
    incident = {"incident_id": "i1", "down_since": 100, "status": status}
    with monitor.db:
        monitor.alert_cards.notice({"name": name, "label": "Backups"}, incident, "down", 100, "95%")
    await monitor.alert_cards.evaluate(100)
    card = alert_issue(state)
    assert card["title"] == title
    assert "storage_status" in card["body"] and "ops_service_restart" not in card["body"]


async def test_a_slow_card_finishes_and_the_rest_wait_their_turn(board_api, monkeypatch):
    from switchboard import alert_cards

    core, _, _ = board_api
    monitor = setup(core)
    with monitor.db:
        for at, name in ((101, "b-second"), (100, "z-first")):
            monitor.transition({"name": name}, "down", at, "refused")
    done, clock = [], [0]
    monkeypatch.setattr(alert_cards, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def sync(row, now):
        clock[0] += alert_cards.START_S + 1
        done.append(row["name"])

    monkeypatch.setattr(monitor.alert_cards, "sync", sync)
    await monitor.alert_cards.evaluate(200)
    assert done == ["z-first"]  # Slow, but never cut off, and no second one was started.


async def test_recovery_closes_a_card_whose_state_was_retired(board_api):
    core, state, _ = board_api
    monitor = setup(core)
    await transition(monitor, "down", 100)
    with monitor.db:
        monitor.db.execute("DELETE FROM monitor_state")
    await transition(monitor, "up", 200)
    assert alert_issue(state)["state"] == "closed"
