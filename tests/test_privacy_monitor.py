"""Privacy incidents and one-tap fixes against fake Gitea and a fake root helper."""

# ruff: noqa: F811

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from switchboard import monitor as monitor_module
from switchboard import privacy_prompts
from switchboard.alert_config import alert_settings, monitor_settings
from switchboard.elevate import ElevateError
from switchboard.monitor import PRIVACY_PROMPTS_PROBE, Monitor

from .conftest import change_policy
from .test_board import board_api  # noqa: F401
from .test_elevate import helper, root_api  # noqa: F401
from .test_monitor import outbox, setup_monitor, state


@pytest.fixture
def privacy_monitor(root_api, monkeypatch):
    api, fake = root_api
    core = api[0]
    fake["status"]["recipes"][0]["id"] = "privacy-reset"
    core.config.probes = []
    core.config.monitor = monitor_settings(
        {
            "privacy_volumes": ["/fake/volume"],
            "privacy_reset": {"enabled": True, "client": "codex", "card": "project#1"},
        }
    )
    core.config.alerts = alert_settings(
        {"ntfy": {"url_file": str(core.config.config_dir / "unused.url")}}
    )
    clock = [1000]
    result = {"status": "degraded", "volumes": {"wedged": 1}, "log": None}
    monkeypatch.setattr(monitor_module.time, "time", lambda: clock[0])
    sample = AsyncMock(side_effect=lambda *args, **kwargs: dict(result))
    monkeypatch.setattr(privacy_prompts, "sample", sample)
    core.monitor.probes = SimpleNamespace(run=AsyncMock(return_value={"services": []}))
    return core, fake, clock, result, sample


async def tick(env, at):
    core, _, clock, _, _ = env
    clock[0] = at
    await core.monitor.cycle()
    task = getattr(core.monitor, "privacy_reset_task", None)
    if task:
        await task
        await asyncio.sleep(0)  # Run the completion callback before the next cycle.


@pytest.mark.parametrize("interval", [60, 90])
async def test_sustained_samples_page_one_ask_and_one_recovery(privacy_monitor, interval):
    core, fake, _, result, sample = privacy_monitor
    core.config.monitor["interval_s"] = interval
    for start in (1000, 1300):
        for at in range(start, start + 300, interval):
            await tick(privacy_monitor, at)
            assert not outbox(core.storage)
            assert not core.board.root_recipe_asks("privacy-reset")
    # First sample is at 1000; third lands at 1600 (three five-minute windows).
    await tick(privacy_monitor, 1600)
    assert state(core.storage, PRIVACY_PROMPTS_PROBE)["consecutive_failures"] == 3
    rows = outbox(core.storage)
    assert len(rows) == 1
    assert "Approve the reset in the Server app" in rows[0]["payload"]
    assert "sudo" not in rows[0]["payload"]
    asks = core.board.root_recipe_asks("privacy-reset")
    assert len(asks) == 1
    action = json.loads(asks[0]["spec"])["action"]
    assert action["recipe"] == "privacy-reset" and action["type"] == "run_as_root"
    assert action["sign_payload"] and asks[0]["asker"] == "codex"
    assert all(c["op"] == "status" for c in fake["calls"])  # No root execution.
    assert sample.await_count == 3
    await tick(privacy_monitor, 1900)
    assert len(core.board.root_recipe_asks("privacy-reset")) == 1
    assert len(outbox(core.storage)) == 1
    result.update(status="up", volumes={"readable": 1})
    await tick(privacy_monitor, 2200)
    await tick(privacy_monitor, 2500)
    assert [json.loads(r["payload"])["kind"] for r in outbox(core.storage)] == ["down", "recovery"]
    assert state(core.storage, PRIVACY_PROMPTS_PROBE)["status"] == "up"
    assert not core.monitor.status()["open_incidents"]
    audit = [json.loads(line) for line in core.audit.path.read_text().splitlines()]
    ask_calls = [r for r in audit if r.get("capability") == "board_ask"]
    assert len(ask_calls) == 1
    assert ask_calls[0]["client"] == "codex" and ask_calls[0]["origin"] == "system"


async def page(env):
    for at in (1000, 1300, 1600):
        await tick(env, at)


async def test_open_reset_on_any_card_blocks_second_even_after_restart(privacy_monitor):
    core = privacy_monitor[0]
    existing = await core.call(
        "codex",
        "board_ask",
        {
            "card": "project#1",
            "kind": "confirm",
            "prompt": "Reset privacy checks?",
            "action": {"type": "run_as_root", "recipe": "privacy-reset"},
        },
    )
    assert existing["status"] == "ok", existing
    await page(privacy_monitor)
    core.monitor = Monitor(
        core.config, core.storage, core.monitor.probes, core.alerts, board=core.board
    )
    await tick(privacy_monitor, 1900)
    assert len(core.board.root_recipe_asks("privacy-reset")) == 1


async def test_closed_ask_does_not_repeat_for_same_incident_after_restart(privacy_monitor):
    core = privacy_monitor[0]
    await page(privacy_monitor)
    ask = core.board.root_recipe_asks("privacy-reset")[0]
    # Simulate a declined/withdrawn ask; actual phone answer contracts live in test_elevate.
    with core.storage.db:
        core.storage.db.execute(
            "UPDATE board_asks SET state='withdrawn' WHERE ask_id=?", (ask["ask_id"],)
        )
    core.monitor = Monitor(
        core.config, core.storage, core.monitor.probes, core.alerts, board=core.board
    )
    await tick(privacy_monitor, 1900)
    assert len(core.board.root_recipe_asks("privacy-reset")) == 1
    # A new incident after confirmed recovery can ask again.
    privacy_monitor[3].update(status="up", volumes={"readable": 1})
    await tick(privacy_monitor, 2200)
    privacy_monitor[3].update(status="degraded", volumes={"wedged": 1})
    for at in (2500, 2800, 3100):
        await tick(privacy_monitor, at)
    assert len(core.board.root_recipe_asks("privacy-reset")) == 2


async def test_unavailable_helper_never_files_ask_and_retries_later(privacy_monitor, monkeypatch):
    core = privacy_monitor[0]
    status = core.elevate.status
    monkeypatch.setattr(core.elevate, "status", AsyncMock(side_effect=ElevateError()))
    await page(privacy_monitor)
    await tick(privacy_monitor, 1900)
    assert len(outbox(core.storage)) == 1
    assert not core.board.root_recipe_asks("privacy-reset")
    monkeypatch.setattr(core.elevate, "status", status)
    await tick(privacy_monitor, 2200)
    assert len(core.board.root_recipe_asks("privacy-reset")) == 1


@pytest.mark.parametrize("scope", ["board:write", "elevate:request"])
async def test_automatic_ask_enforces_current_policy(privacy_monitor, scope):
    core = privacy_monitor[0]
    change_policy(core.config, lambda p: p["clients"]["codex"]["scopes"].remove(scope))
    await page(privacy_monitor)
    assert len(outbox(core.storage)) == 1
    assert not core.board.root_recipe_asks("privacy-reset")
    assert '"scope_denied"' in core.audit.path.read_text()


async def test_automatic_ask_enforces_repo_allowlist(privacy_monitor):
    core = privacy_monitor[0]
    change_policy(core.config, lambda p: p["allowlists"]["git"].update(write_repos=[]))
    await page(privacy_monitor)
    assert not core.board.root_recipe_asks("privacy-reset")
    assert '"resource_denied"' in core.audit.path.read_text()


async def test_automatic_fix_disabled_by_default(privacy_monitor):
    core = privacy_monitor[0]
    core.config.monitor["privacy_reset"] = monitor_settings({})["privacy_reset"]
    await page(privacy_monitor)
    assert len(outbox(core.storage)) == 1
    assert not core.board.root_recipe_asks("privacy-reset")


async def test_silenced_privacy_probe_does_not_page_or_ask(privacy_monitor):
    core = privacy_monitor[0]
    core.monitor.silence(PRIVACY_PROMPTS_PROBE, 30, "Maintenance", "codex", now=1000)
    await page(privacy_monitor)
    assert not outbox(core.storage)
    assert not core.board.root_recipe_asks("privacy-reset")


async def test_concurrent_monitor_and_manual_asks_dedupe_under_board_lock(privacy_monitor):
    core = privacy_monitor[0]
    await asyncio.gather(
        core.monitor.privacy_reset_ask("incident"),
        core.call(
            "codex",
            "board_ask",
            {
                "card": "project#1",
                "kind": "confirm",
                "prompt": "Reset privacy checks?",
                "action": {"type": "run_as_root", "recipe": "privacy-reset", "args": {}},
            },
        ),
    )
    assert len(core.board.root_recipe_asks("privacy-reset")) == 1


def test_unknown_breaks_streak_without_recovery_and_logs_never_flap(config):
    storage, _, monitor = setup_monitor(config)
    try:

        def check(status, at, waits=0):
            monitor.process(
                [],
                at,
                prompts={
                    "status": status,
                    "volumes": {},
                    "log": {"waits": waits, "services": {}, "processes": waits},
                },
            )

        for at in (1000, 1300):
            check("degraded", at)
        check("unknown", 1600)
        for at in (1900, 2200):
            check("degraded", at)
            assert not outbox(storage)
        check("degraded", 2500)
        assert len(outbox(storage)) == 1
        check("unknown", 2800)
        assert len(outbox(storage)) == 1
        check("up", 3100, waits=2)
        check("up", 3400, waits=0)
        assert [json.loads(r["payload"])["kind"] for r in outbox(storage)] == ["down", "recovery"]
    finally:
        storage.close()
