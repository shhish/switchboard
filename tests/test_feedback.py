from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from switchboard import cli
from switchboard.domains import feedback

from .conftest import domain_payload


async def test_report_list_close_and_dedupe(core):
    first = await core.call(
        "dot",
        "switchboard_report_issue",
        {"kind": "bug", "title": "search misses year", "details": "Dune 2021 not matched"},
    )
    assert first["status"] == "ok" and first["duplicate"] is False
    again = await core.call(
        "openclaw",
        "switchboard_report_issue",
        {"kind": "bug", "title": "search misses year", "details": "same thing"},
    )
    assert domain_payload(again) == {
        "status": "ok",
        "issue_id": first["issue_id"],
        "duplicate": True,
    }

    listed = (await core.call("codex", "switchboard_list_issues", {}))["issues"]
    assert [i["issue_id"] for i in listed] == [first["issue_id"]]
    assert listed[0]["client"] == "dot"

    closed = await core.call(
        "codex",
        "switchboard_close_issue",
        {"issue_id": first["issue_id"], "resolution": "fixed in abc123"},
    )
    assert closed["status"] == "ok"
    assert (await core.call("codex", "switchboard_list_issues", {}))["issues"] == []
    reclose = await core.call(
        "codex", "switchboard_close_issue", {"issue_id": first["issue_id"], "resolution": "x"}
    )
    assert reclose["error"]["code"] == "issue_not_open"


async def test_feedback_scopes_enforced(core):
    # agy only has jobs:read in the test policy.
    denied = await core.call(
        "agy",
        "switchboard_report_issue",
        {"kind": "ops", "title": "t", "details": "d"},
    )
    assert "error" in denied


async def test_new_issue_rate_limit_survives_closure_and_allows_dedupe(core, monkeypatch):
    now = 100_000
    monkeypatch.setattr(feedback, "time", SimpleNamespace(time=lambda: now))

    async def report(title, client="codex"):
        return await core.call(
            client, "switchboard_report_issue", {"kind": "bug", "title": title, "details": "d"}
        )

    db = core.storage.db
    with db:
        db.executemany(
            "INSERT INTO issues VALUES (?, 'codex', 'bug', ?, 'd', NULL, 'open', NULL, 1, 1)",
            [(f"iss_{n:012x}", f"old {n}") for n in range(60)],
        )
    first = await report("first")
    now += 1
    for n in range(1, feedback.MAX_NEW_PER_CLIENT):
        assert (await report(f"new {n}"))["status"] == "ok"

    assert (await report("new 1"))["duplicate"]
    assert (await report("another client", "dot"))["status"] == "ok"
    closed = await core.call(
        "codex",
        "switchboard_close_issue",
        {"issue_id": first["issue_id"], "resolution": "fixed"},
    )
    assert closed["status"] == "ok"
    capped = await report("first")
    assert capped["error"]["code"] == "issue_limit"
    assert "1970-01-03T03:46:40+00:00" in capped["error"]["message"]
    now += feedback.ISSUE_WINDOW_S - 1
    assert (await report("first"))["status"] == "ok"
    assert (await report("still capped"))["error"]["code"] == "issue_limit"


@pytest.mark.parametrize("order", ["newest", "oldest"])
async def test_issue_pages_ties_filters_and_total(core, order):
    db = core.storage.db
    ids = [f"iss_{n:012x}" for n in range(105)]
    with db:
        db.executemany(
            "INSERT INTO issues VALUES (?, 'codex', 'bug', 't', 'd', ?, 'open', NULL, ?, 1)",
            [
                (issue_id, ["media_search", "media.search"][n % 2], n // 20)
                for n, issue_id in enumerate(ids)
            ],
        )
        db.executemany(
            "INSERT INTO issues VALUES (?, ?, ?, 't', 'd', ?, ?, NULL, 0, 1)",
            [
                ("iss_000000000100", "codex", "bug", "media_search", "closed"),
                ("iss_000000000101", "codex", "ops", "media_search", "open"),
                ("iss_000000000102", "codex", "bug", "media_request", "open"),
                ("iss_000000000103", "dot", "bug", "media_search", "open"),
            ],
        )
    args = {"limit": 10, "client": "codex", "capability": "media.search", "kind": "bug"}
    if order == "oldest":
        args["order"] = order
    seen = []
    for page in range(11):
        result = await core.call("codex", "switchboard_list_issues", args)
        assert result["total"] == 105 and result["limit"] == 10
        assert result["truncated"] == (page < 10)
        assert len(result["issues"]) == (10 if page < 10 else 5)
        assert all(issue["capability"] == "media_search" for issue in result["issues"])
        seen.extend(issue["issue_id"] for issue in result["issues"])
        args["after"] = result["next"]
    assert result["next"] is None
    assert seen == (ids if order == "oldest" else ids[::-1])

    bad = await core.call("codex", "switchboard_list_issues", {"after": "nan:iss_000000000000"})
    assert bad["error"]["code"] == "invalid_arguments"
    closed = await core.call("codex", "switchboard_list_issues", {"status": "closed"})
    assert closed["total"] == 1


async def test_issues_cli_passes_list_flags(config, monkeypatch):
    request = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(cli, "request", request)
    args = cli.parser().parse_args(
        "--client codex issues list --order oldest --limit 5 --after 1.0:iss_000000000000 "
        "--client dot --capability media_search --kind bug --status all".split()
    )
    assert await cli.execute(args, config) == {"status": "ok"}
    request.assert_awaited_once_with(
        config,
        "codex",
        "POST",
        "/v1/call/switchboard_list_issues",
        {
            "order": "oldest",
            "limit": 5,
            "after": "1.0:iss_000000000000",
            "client": "dot",
            "capability": "media_search",
            "kind": "bug",
            "status": "all",
        },
    )
