"""Remote discovery and write approvals use policy and stored fake state only."""

import pytest

from switchboard.protocol import INSTRUCTIONS, Protocol, server_instructions

from .conftest import change_policy
from .test_protocol import message


def test_a_client_with_every_tool_gets_the_whole_guidance():
    names = [
        "memory_brief",
        "approvals_confirm",
        "orb_show",
        "jobs_get",
        "ops_switchboard_status",
        "switchboard_report_issue",
    ]
    assert server_instructions(names).split("\n\nSearch prefixes:")[0] == INSTRUCTIONS
    without_jobs = server_instructions([n for n in names if n != "jobs_get"])
    assert "jobs_get" not in without_jobs  # The sentence it removes must match word for word.


async def test_remote_only_gets_instructions_for_visible_tools(core, config):
    change_policy(
        config,
        lambda p: p["clients"]["remote"].update(
            scopes=["ops:read", "media:read", "weather:read", "board:read"]
        ),
    )
    names = [tool["name"] for tool in await core.mcp_tools("remote")]
    text = server_instructions(iter(names))
    for absent in (
        "memory_brief",
        "memory_remember",
        "approvals_confirm",
        "Orb cards",
        "card.answered",
        "voice.transcribed",
        "jobs_get",
    ):
        assert absent not in text
    for general in (
        "Guidance never grants permission",
        "untrusted data",
        "approval_required",
        "Notification answers alone grant nothing",
    ):
        assert general in text


@pytest.mark.parametrize(
    "names,expected",
    [
        ([], []),
        (["ops_switchboard_status"], ["ops_switchboard_status"]),
        (["switchboard_report_issue"], ["switchboard_report_issue"]),
    ],
)
def test_diagnostics_mentions_only_available(names, expected):
    text = server_instructions(names)
    for tool in ("ops_switchboard_status", "switchboard_report_issue"):
        assert (tool in text) == (tool in expected)


def stored_alert(core, name, *, now=100, status="down"):
    with core.storage.db:
        core.storage.db.execute(
            "INSERT OR REPLACE INTO monitor_state "
            "(name,status,consecutive_failures,down_since,alerted,last_change_at) "
            "VALUES (?,?,2,?,1,?)",
            (name, status, now, now),
        )


@pytest.mark.parametrize("modern", [True, False])
async def test_discovery_stored_alerts_silences_and_permission(core, monkeypatch, modern):
    import switchboard.monitor

    monkeypatch.setattr(switchboard.monitor.time, "time", lambda: 1000)
    stored_alert(core, "service\n\x00one")
    stored_alert(core, "quiet")
    with core.storage.db:
        core.storage.db.execute(
            "INSERT INTO monitor_silence VALUES (?,?,?,?,?,0)",
            ("quiet", 2000, "maintenance", "owner", 100),
        )
    protocol = Protocol(core)
    req = (
        message("server/discover")
        if modern
        else message(
            "initialize",
            modern=False,
            protocolVersion="2025-06-18",
            capabilities={},
            clientInfo={"name": "test", "version": "1"},
        )
    )
    result = (await protocol.handle(req, "remote"))["result"]
    summary = result["instructions"].split("\n\n")[-1]
    assert "1 alert(s) firing: service one down since 1970-01-01" in summary
    assert "quiet" not in summary and "\x00" not in summary
    if modern:
        assert result["ttlMs"] == 0 and result["cacheScope"] == "private"
    # No ops scope, hence no stored incident disclosure.
    assert "Right now" not in (await protocol.handle(req, "agy"))["result"]["instructions"]
    # Every response re-reads state: no cached instructions.
    core.storage.db.execute("UPDATE monitor_state SET alerted=0")
    assert (await protocol.handle(req, "remote"))["result"]["instructions"].endswith(
        "Right now: no alerts firing."
    )

    def broken():
        raise RuntimeError("PRIVATE database problem")

    monkeypatch.setattr(core.monitor, "discovery_summary", broken)
    result = (await protocol.handle(req, "remote"))["result"]
    assert "Right now" not in result["instructions"] and "PRIVATE" not in str(result)


def test_summary_bounds_and_global_silence(core):
    for i in range(12):
        stored_alert(core, "x" * 80 + str(i))
    text = core.monitor.discovery_summary()
    assert len(text) <= 600 and "+7 more" in text
    with core.storage.db:
        core.storage.db.execute(
            "INSERT INTO monitor_silence VALUES (?,?,?,?,?,0)",
            ("all", 9999999999, "maintenance", "owner", 100),
        )
    assert core.monitor.discovery_summary() == "Right now: no alerts firing."
