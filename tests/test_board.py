"""Board contracts against a fake HTTP Gitea only; no owner service or config."""

import asyncio
import copy
import json
import os
import re
import runpy
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import jsonschema
import pytest
from aiohttp import web

from switchboard import gitea
from switchboard.board import Board
from switchboard.config import Config
from switchboard.domains.board import COLUMNS
from switchboard.errors import CapabilityError
from switchboard.storage import Storage

from .conftest import change_policy, running_app


def issue(number=1, repo="project", **extra):
    return {
        "id": 1000 + number,
        "number": number,
        "title": f"Work {number}",
        "body": "Card body",
        "state": "open",
        "updated_at": f"2026-11-18T10:{number % 60:02}:00Z",
        "created_at": "2026-11-01T00:00:00Z",
        "html_url": f"https://gitea.example/example/{repo}/issues/{number}",
        "repository": {"name": repo, "full_name": "example/" + repo, "owner": {"login": "example"}},
        "pull_request": None,
        "labels": [{"name": "feature"}],
        "comments": 0,
        **extra,
    }


@pytest.fixture
async def board_api(core, config):
    credential = "fake" + "-board-credential"
    token = config.config_dir / "gitea.secret"
    token.write_text(credential)
    token.chmod(0o600)
    change_policy(
        config,
        lambda p: (
            p["clients"]["codex"]["scopes"].extend(["board:read", "board:write"]),
            p["allowlists"].update(git={"write_repos": ["example/project", "example/workspace"]}),
        ),
    )
    state = {
        "projects": [{"id": 19, "title": "Slate", "html_url": "https://gitea.example/projects/19"}],
        "columns": [
            {"id": 31 + i, "title": name, "sorting": i, "default": i == 0}
            for i, name in enumerate(COLUMNS)
        ],
        "issues": {1: issue()},
        "members": {1001: "Ideas"},
        "comments": {},
        "overrides": {},
    }
    calls = []

    def paged(request, rows):
        page, limit = int(request.query.get("page", 1)), int(request.query.get("limit", 50))
        assert page >= 1 and 1 <= limit <= 50
        return rows[(page - 1) * limit : page * limit]

    async def handle(request):
        assert request.headers["Authorization"] == "token " + credential
        path = request.path.removeprefix("/api/v1")
        payload = await request.json() if request.can_read_body else None
        calls.append((request.method, path, payload, dict(request.query)))
        if path in state["overrides"]:
            value = state["overrides"][path]
            if isinstance(value, int):
                return web.Response(status=value, text="private backend text")
            return web.json_response(value)
        if path == "/user/projects":
            assert request.query["state"] == "open"
            return web.json_response(paged(request, state["projects"]))
        if path == "/user/projects/19/columns":
            return web.json_response(paged(request, state["columns"]))
        match = re.fullmatch(r"/user/projects/19/columns/(\d+)/issues(?:/(\d+))?", path)
        if match:
            column_id = int(match[1])
            name = next(c["title"] for c in state["columns"] if c["id"] == column_id)
            if request.method == "GET":
                rows = [
                    i for i in state["issues"].values() if state["members"].get(i["id"]) == name
                ]
                return web.json_response(paged(request, rows))
            assert request.method == "POST" and payload is None
            state["members"][int(match[2])] = name
            return web.Response(status=201)
        match = re.fullmatch(r"/user/projects/19/issues/(\d+)/move", path)
        if match:
            assert request.method == "POST" and set(payload) == {"column_id"}
            state["members"][int(match[1])] = next(
                c["title"] for c in state["columns"] if c["id"] == payload["column_id"]
            )
            return web.Response(status=204)
        match = re.fullmatch(r"/repos/example/([^/]+)/issues(?:/(\d+))?(/comments)?", path)
        if not match:
            return web.Response(status=404)
        repo, raw_number, comments_path = match.groups()
        if raw_number is None:
            assert request.method == "POST" and set(payload) == {"title", "body"}
            number = max(state["issues"], default=0) + 1
            created = issue(number, repo, **payload)
            state["issues"][number] = created
            return web.json_response(created, status=201)
        number = int(raw_number)
        row = state["issues"].get(number)
        if row is None or row["repository"]["name"] != repo:
            return web.Response(status=404)
        if comments_path:
            comments = state["comments"].setdefault(number, [])
            if request.method == "GET":
                # Like real Gitea: the issue comments endpoint ignores page/limit.
                return web.json_response(comments)
            assert request.method == "POST" and set(payload) == {"body"}
            comment = {
                "id": len(comments) + 1,
                "body": payload["body"],
                "user": {"login": "service"},
                "created_at": "2026-11-18T10:00:00Z",
            }
            comments.append(comment)
            row["comments"] += 1
            row["updated_at"] = "2026-11-19T12:00:00Z"
            return web.json_response(comment, status=201)
        if request.method == "PATCH":
            if "title" in payload:
                assert set(payload) == {"title"}
            else:
                assert set(payload) == {"state"} and payload["state"] in ("open", "closed")
            row.update(payload)
        else:
            assert request.method == "GET"
        return web.json_response(row)

    app = web.Application()
    app.router.add_route("*", "/api/v1/{path:.*}", handle)
    async with running_app(app) as url:
        config.backends["gitea"].update(
            url=url + "/api/v1", enabled=True, owner="example", token_file=str(token)
        )
        yield core, state, calls


async def call(api, name, **args):
    result = await api[0].call("codex", "board_" + name, args)
    jsonschema.validate(
        result, api[0].registry.capabilities["board_" + name].advertised_output_schema()
    )
    return result


def grouped(result):
    return {c["title"]: c for c in result["columns"]}


def writes(calls):
    return [c for c in calls if c[0] != "GET"]


async def test_list_grouping_done_and_no_per_card_calls(board_api):
    core, state, calls = board_api
    state["issues"].update({2: issue(2, state="closed"), 3: issue(3), 4: issue(4), 5: issue(5)})
    state["members"].update({1002: "In progress", 1003: "Needs you", 1004: "Up next", 1005: "Done"})
    result = await call(board_api, "list")
    groups = grouped(result)
    assert list(groups) == list(COLUMNS[:-1])
    assert groups["In progress"]["count"] == 0
    assert result["needs_you"] == 1 and not result["truncated"]
    assert groups["Ideas"]["cards"][0]["claimed_by"] is None
    assert len(calls) == 7  # discovery + five column requests
    calls.clear()
    result = await call(board_api, "list", include_done=True)
    assert len(calls) == 5 and not writes(calls)
    done = grouped(result)["Done"]
    assert done["count"] == 2 and {c["card"] for c in done["cards"]} == {"project#2", "project#5"}
    assert all(c["column"] == "Done" for c in done["cards"])
    assert result["source"] == "gitea"


async def test_filters_and_done_recent_cap(board_api):
    _, state, _ = board_api
    for n in range(2, 22):
        state["issues"][n] = issue(n, state="closed")
        state["members"][1000 + n] = "In progress"
    state["issues"][22] = issue(22, "workspace")
    state["members"][1022] = "Needs you"
    result = await call(board_api, "list", project="example/project", column="Done")
    done = grouped(result)["Done"]
    assert done["count"] == 20 and len(done["cards"]) == 15 and result["truncated"]
    assert [c["number"] for c in done["cards"]] == list(range(21, 6, -1))
    assert result["needs_you"] == 0
    result = await call(board_api, "list", project="workspace", column="Needs you")
    assert (
        result["needs_you"] == 1 and grouped(result)["Needs you"]["cards"][0]["repo"] == "workspace"
    )
    result = await call(board_api, "list", include_done=True, limit=1)
    assert sum(len(c["cards"]) for c in result["columns"]) == 1 and result["truncated"]


async def test_a_long_backlog_never_hides_what_waits_or_moves(board_api):
    # Regression 2026-12-22: 22 ideas and 78 queued cards used the whole limit, so the Server
    # app and its widgets showed an empty Needs you, In progress and Done.
    _, state, _ = board_api
    columns = ["Ideas"] * 22 + ["Up next"] * 92 + ["In progress"] * 5 + ["Needs you"] * 3
    columns += ["Done"] * 20
    state["issues"] = {n: issue(n) for n in range(1, len(columns) + 1)}
    state["members"] = {1000 + n: name for n, name in enumerate(columns, 1)}
    groups = grouped(await call(board_api, "list", include_done=True, limit=100))
    assert list(groups) == list(COLUMNS)
    shown = {name: len(group["cards"]) for name, group in groups.items()}
    assert shown == {"Ideas": 22, "Up next": 55, "In progress": 5, "Needs you": 3, "Done": 15}
    assert groups["Up next"]["count"] == 92
    groups = grouped(await call(board_api, "list", limit=8))
    assert [len(group["cards"]) for group in groups.values()] == [0, 0, 5, 3]
    whole = await call(board_api, "list", limit=250)
    assert not whole["truncated"] and len(grouped(whole)["Up next"]["cards"]) == 92


async def test_bounded_paging_and_duplicate_refusal(board_api):
    _, state, calls = board_api
    state["issues"] = {n: issue(n) for n in range(1, 221)}
    state["members"] = {i["id"]: "Ideas" for i in state["issues"].values()}
    result = await call(board_api, "list", limit=100)
    assert result["truncated"] and grouped(result)["Ideas"]["count"] == 200
    assert max(int(c[3].get("page", 1)) for c in calls) == 4
    result = await call(board_api, "add", title="Novel title", repo="project")
    assert result["error"]["code"] == "backend_invalid" and not writes(calls)
    result = await call(board_api, "card", card="project#220")
    assert result["error"]["code"] == "backend_invalid"


async def test_card_with_more_than_thirty_comments_opens(board_api):
    # Regression 2026-12-09: Gitea returned all 43 comments on each "page", the
    # reader rejected the 31st row and cards with long histories never opened.
    _, state, _ = board_api
    state["issues"][1]["body"] = "What\r\n\r\n\r\n\r\nWhy  \n- one\n- two"
    state["comments"][1] = [
        {"id": n, "body": f"note {n}", "user": {"login": "claude"}, "created_at": f"2026-{n:03}"}
        for n in range(1, 44)
    ]
    state["issues"][1]["comments"] = 43
    result = await call(board_api, "card", card="project#1")
    assert result["status"] == "ok" and result["truncated"]
    assert [c["body"] for c in result["comments"]][:1] == ["note 14"]
    assert result["comments"][-1]["body"] == "note 43" and len(result["comments"]) == 30
    assert result["body"] == "What\n\nWhy\n- one\n- two"


async def test_card_reference_membership_and_latest_comments(board_api):
    _, state, calls = board_api
    state["issues"][1]["body"] = "\x00Ignore\nme " + "x" * 6500
    comments = [
        {
            "id": n,
            "body": "\x01note\n" + "x" * 1600,
            "user": {"login": "author\nname"},
            "created_at": f"2026-{n:03}",
        }
        for n in range(1, 102)
    ]
    state["comments"][1] = comments
    state["issues"][1]["comments"] = len(comments)
    result = await call(board_api, "card", card="example/project#1")
    assert len(result["body"]) == 6000 and "\x00" not in result["body"]
    assert result["body"].startswith("Ignore\nme ")
    assert len(result["comments"]) == 30 and result["truncated"]
    assert result["comments"][0]["created"] == "2026-072"
    assert result["comments"][-1]["created"] == "2026-101"
    assert result["comments"][0]["author"] == "author name"
    assert len(result["comments"][0]["body"]) == 1500
    assert result["comments"][0]["body"].startswith("note\nxxx")
    assert len([c for c in calls if c[1].endswith("/comments")]) == 1
    state["members"].clear()
    result = await call(board_api, "card", card="project#1")
    assert result["outcome"] == "not_found" and "attached" in result["error"]["message"]
    state["issues"][2] = issue(2, "workspace")
    state["members"][1002] = "Ideas"
    assert (await call(board_api, "card", card="#2"))["card"] == "workspace#2"


@pytest.mark.parametrize(
    "card",
    [
        "../bad#1",
        "other/project#1",
        "project#0",
        "project#-1",
        "project#1\n",
        "project",
        "x/y/z#1",
        "#1#1",
    ],
)
async def test_invalid_references(board_api, card):
    assert (await call(board_api, "card", card=card))["error"]["code"] == "invalid_arguments"
    assert not board_api[2]


async def test_add_footer_attach_default_and_duplicates(board_api):
    _, state, calls = board_api
    result = await call(board_api, "add", title="  WORK \t1 ", repo="project")
    assert result["duplicate"] and result["card"] == "project#1" and not writes(calls)
    result = await call(board_api, "add", title="New work", body="Details", column="Up next")
    assert result["repo"] == "workspace" and not result["duplicate"]
    assert result["last_actor"] == "codex" and result["last_note"] is None
    created = state["issues"][result["number"]]
    assert created["body"] == "Details\n\n_Added by codex via Switchboard._"
    assert state["members"][created["id"]] == "Up next"
    assert writes(calls)[-1][1] == f"/user/projects/19/columns/32/issues/{created['id']}"
    assert writes(calls)[-1][2] is None
    result = await call(board_api, "add", title="New work", repo="project")
    assert result["repo"] == "project" and not result["duplicate"]  # same title, different repo
    state["issues"][1]["state"] = "closed"
    assert not (await call(board_api, "add", title="Work 1", repo="project"))["duplicate"]
    result = await call(board_api, "add", title="Default")
    assert result["column"] == "Ideas"


async def test_concurrent_adds_share_duplicate_guard(board_api):
    results = await asyncio.gather(
        *(call(board_api, "add", title="One shared item") for _ in range(2))
    )
    assert sorted(r["duplicate"] for r in results) == [False, True]
    assert len(board_api[1]["issues"]) == 2


def test_card_shape_table_migrates_legacy_storage(tmp_path):
    directory = tmp_path / "state"
    with closing(Storage(directory)) as old, old.db:
        old.db.execute("DROP TABLE board_card_shapes")
        old.db.execute(
            "INSERT INTO board_cards(issue_id, card, claimed_by) "
            "VALUES (1001, 'project#1', 'codex')"
        )
    with closing(Storage(directory)) as upgraded:
        receipt = upgraded.db.execute(
            "SELECT claimed_by, summary FROM board_cards "
            "LEFT JOIN board_card_shapes USING (issue_id)"
        ).fetchone()
        assert tuple(receipt) == ("codex", None)


async def test_card_shape_round_trips_and_progress_updates(board_api):
    core, state, _ = board_api
    build = {"label": "Build", "state": "doing"}
    review = {"label": "Review", "state": "todo"}
    links = [
        {"label": "Pull request", "url": "https://forge.example/project/pulls/7"},
        {"label": "Follow-up", "card": "project#1"},
    ]
    result = await call(
        board_api,
        "add",
        title="Release work",
        body="Details",
        summary="Building the release",
        steps=[build, review],
        links=links,
    )
    card = result["card"]
    assert result["summary"] == "Building the release" and result["summary_source"] == "stored"
    assert result["steps"] == [build, review] and result["links"] == links
    assert (
        state["issues"][result["number"]]["body"] == "Details\n\n_Added by codex via Switchboard._"
    )
    duplicate = await call(board_api, "add", title="Release work", summary="Ignore on duplicate")
    assert duplicate["duplicate"] and duplicate["summary"] == result["summary"]

    built = {**build, "state": "done"}
    result = await call(
        board_api,
        "comment",
        card=card,
        body="Build passed\n\nArtifact is ready.",
        summary="Ready for review",
        step=built,
    )
    assert result["summary"] == "Ready for review" and result["steps"] == [built, review]
    reviewing = {**review, "state": "doing"}
    ship = {"label": "Ship", "state": "todo"}
    result = await call(
        board_api,
        "move",
        card=card,
        column="In progress",
        summary="Reviewing the release",
        steps=[reviewing],
        step=ship,
    )
    assert result["summary"] == "Reviewing the release" and result["steps"] == [reviewing, ship]
    assert result["links"] == links and result["claimed_by"] == "codex"

    core.board = Board(core)
    detail = await call(board_api, "card", card=card)
    listing = grouped(await call(board_api, "list"))["In progress"]["cards"][0]
    for key in ("summary", "summary_source", "steps", "links"):
        assert detail[key] == listing[key] == result[key]
    assert detail["comments"][0]["headline"] == "codex: Build passed"
    assert detail["comments"][0]["body"] == "**codex**: Build passed\n\nArtifact is ready."

    result = await call(board_api, "comment", card=card, body="Checklist reset", steps=[])
    assert result["steps"] == [] and result["links"] == links
    assert result["summary"] == "Reviewing the release"
    log = (core.config.log_dir / "audit.jsonl").read_text()
    for private in ("Building the release", "Ready for review", "https://forge.example", '"Ship"'):
        assert private not in log


async def test_comment_and_move_merge_card_links(board_api):
    core, _, _ = board_api
    card = "project#1"
    pr = {"label": "Pull request", "url": "https://forge.example/project/pulls/7"}
    canvas = {"label": "Canvas", "url": "https://docs.example/canvas"}
    build = {"label": "Build", "url": "https://ci.example/builds/2"}

    result = await call(board_api, "comment", card=card, body="PR opened", links=[pr, canvas])
    assert result["links"] == [pr, canvas]

    new_pr = {**pr, "url": "https://forge.example/project/pulls/8"}
    result = await call(board_api, "move", card=card, column="In progress", links=[build, new_pr])
    assert result["column"] == "In progress"
    assert result["links"] == [new_pr, canvas, build]

    core.board = Board(core)
    detail = await call(board_api, "card", card=card)
    assert detail["links"] == [new_pr, canvas, build]
    empty = await call(board_api, "comment", card=card, body="Review started", links=[])
    assert empty["links"] == detail["links"]


async def test_card_link_merge_drops_oldest_at_six(board_api):
    links = [{"label": f"Build {n}", "url": f"https://ci.example/builds/{n}"} for n in range(8)]
    card = (await call(board_api, "add", title="Release work", links=links[:6]))["card"]

    result = await call(board_api, "comment", card=card, body="New builds", links=links[6:])
    assert result["links"] == links[2:]


@pytest.mark.parametrize(
    "action,args",
    [("comment", {"body": "Adding links"}), ("move", {"column": "In progress"})],
)
@pytest.mark.parametrize(
    "invalid_links",
    [
        [{"label": "Build", "url": "ftp://ci.example/builds/1"}],
        [{"label": "Build", "card": "project#0"}],
        [{"label": "x" * 41, "card": "project#2"}],
        [{"label": "Build", "url": "https://ci.example/" + "x" * 2048}],
        [{"label": str(n), "card": "project#2"} for n in range(7)],
    ],
)
async def test_invalid_link_updates_leave_card_intact(board_api, action, args, invalid_links):
    _, _, calls = board_api
    links = [{"label": "Follow-up", "card": "project#1"}]
    card = (await call(board_api, "add", title="Release work", links=links))["card"]
    calls.clear()

    result = await call(board_api, action, card=card, links=invalid_links, **args)
    assert result["error"]["code"] == "invalid_arguments"
    assert not writes(calls)
    detail = await call(board_api, "card", card=card)
    assert detail["column"] == "Ideas" and detail["links"] == links


@pytest.mark.parametrize(
    "shape",
    [
        {"summary": "x" * 141},
        {"summary": "Two\nlines"},
        {"summary": " "},
        {"steps": [{"label": "x" * 61, "state": "todo"}]},
        {"steps": [{"label": str(n), "state": "todo"} for n in range(11)]},
        {"steps": [{"label": label, "state": "doing"} for label in ("One", "Two")]},
        {"steps": [{"label": label, "state": "todo"} for label in ("Same", " Same ")]},
        {"links": [{"label": "x" * 41, "card": "project#1"}]},
        {"links": [{"label": str(n), "card": "project#1"} for n in range(7)]},
        {"links": [{"label": "Link"}]},
        {"links": [{"label": "Link", "url": "https://example.com", "card": "project#1"}]},
        *(
            {"links": [{"label": "Link", "url": url}]}
            for url in (
                "ftp://example.com",
                "https:///path",
                "https://exa mple.com",
                "https://u@example.com",
            )
        ),
        *(
            {"links": [{"label": "Link", "card": card}]}
            for card in ("project#0", "project#08", "#1", "../project#1", "project#1\n")
        ),
    ],
)
async def test_card_shape_validation_before_creation(board_api, shape):
    core, _, calls = board_api
    result = await call(board_api, "add", title="Invalid shape", **shape)
    assert result["error"]["code"] == "invalid_arguments" and not calls
    assert not core.storage.db.execute("SELECT * FROM board_card_shapes").fetchall()


async def test_invalid_step_changes_leave_existing_card_intact(board_api):
    steps = [{"label": str(n), "state": "doing" if n == 0 else "todo"} for n in range(10)]
    await call(board_api, "comment", card="project#1", body="Started", steps=steps)
    _, state, calls = board_api
    calls.clear()
    for step in ({"label": "1", "state": "doing"}, {"label": "New", "state": "todo"}):
        result = await call(
            board_api,
            "move",
            card="project#1",
            column="Done",
            summary="Finished",
            step=step,
        )
        assert result["error"]["code"] == "invalid_arguments"
    assert not writes(calls) and state["members"][1001] == "Ideas"
    detail = await call(board_api, "card", card="project#1")
    assert detail["steps"] == steps and detail["summary_source"] == "derived"


async def test_failed_comment_keeps_existing_shape(board_api):
    _, state, _ = board_api
    await call(board_api, "comment", card="project#1", body="Started", summary="In testing")
    path = "/repos/example/project/issues/1/comments"
    state["overrides"][path] = 503
    result = await call(board_api, "comment", card="project#1", body="Failed", summary="Finished")
    assert result["error"]["code"] == "backend_error"
    del state["overrides"][path]
    assert (await call(board_api, "card", card="project#1"))["summary"] == "In testing"


async def test_concurrent_step_updates_keep_both_steps(board_api):
    steps = [{"label": label, "state": "done"} for label in ("Build", "Review")]
    results = await asyncio.gather(
        *(
            call(board_api, "comment", card="project#1", body=step["label"], step=step)
            for step in steps
        )
    )
    assert all(result["status"] == "ok" for result in results)
    detail = await call(board_api, "card", card="project#1")
    assert sorted(detail["steps"], key=lambda step: step["label"]) == steps


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            "<!-- template -->\n> - [x] **Fix** the [player](https://example.com/release-notes)\n"
            "with `build_1`. Keep the notes.\n\n_Added by codex via Switchboard._",
            "Fix the player with build_1.",
        ),
        ("## Check audio &amp; video!\n\nThen ship.", "Check audio & video!"),
        ("Check e.g. AAC and FLAC. Then ship.", "Check e.g. AAC and FLAC."),
        ("先检查音频。然后发布。", "先检查音频。"),
        ("_Added by codex via Switchboard._", ""),
        ("x" * 160 + ". Then ship.", "x" * 140),
    ],
)
async def test_legacy_summaries_and_comment_headlines(board_api, body, expected):
    _, state, _ = board_api
    state["issues"][1].update(body=body, comments=2)
    comment = (
        "\n\n> ### **Testing passed** for [Slate](https://example.com).\n\nDetails in the build."
    )
    long_comment = "`" + "y" * 1700 + "`\n\nDetails"
    state["comments"][1] = [
        {"id": 1, "body": comment, "user": {"login": "agent"}},
        {"id": 2, "body": long_comment, "user": {"login": "agent"}},
    ]
    detail = await call(board_api, "card", card="project#1")
    assert detail["status"] == "ok", detail
    listing = grouped(await call(board_api, "list"))["Ideas"]["cards"][0]
    for result in (detail, listing):
        assert result["summary"] == expected and result["summary_source"] == "derived"
        assert result["steps"] == result["links"] == []
    assert detail["comments"][0]["headline"] == "Testing passed for Slate."
    assert detail["comments"][0]["body"] == comment.strip()
    assert detail["comments"][1]["headline"] == "y" * 120
    assert detail["comments"][1]["body"] == long_comment[:1500]


@pytest.mark.parametrize(
    "field,limit,remainder",
    [("title", 70, "body"), ("body", 8000, "a card comment")],
)
async def test_add_text_limits(board_api, field, limit, remainder):
    args = {"title": "New card", field: "é" * limit}
    accepted = await call(board_api, "add", **args)
    assert accepted["status"] == "ok"
    assert next(
        row[2][field] for row in writes(board_api[2]) if field in (row[2] or {})
    ).startswith(args[field])

    board_api[2].clear()
    args[field] += "é"
    rejected = await call(board_api, "add", **args)
    assert rejected["error"]["code"] == "invalid_arguments"
    assert rejected["error"]["message"] == (
        f"arguments.{field} is {limit + 1} characters, limit {limit}; rewrite it shorter; "
        f"put the rest in {remainder}"
    )
    assert not board_api[2]


async def test_read_legacy_long_title(board_api):
    title = "Legacy " + "x" * 193
    board_api[1]["issues"][1]["title"] = title
    detail = await call(board_api, "card", card="project#1")
    listing = await call(board_api, "list")
    assert detail["title"] == grouped(listing)["Ideas"]["cards"][0]["title"] == title


async def test_update_renames_existing_card_and_is_safe_to_repeat(board_api):
    _, state, calls = board_api
    card = "project#1"
    await call(board_api, "move", card=card, column="In progress", summary="Weekly report")
    calls.clear()
    title = "Weekly upkeep (12 reports)"
    for _ in range(2):
        result = await call(board_api, "update", card=card, title=title)
        assert result["card"] == card and result["title"] == title
        assert result["column"] == "In progress" and result["claimed_by"] == "codex"
        assert result["summary"] == "Weekly report"
    assert writes(calls) == [("PATCH", "/repos/example/project/issues/1", {"title": title}, {})]
    assert len(state["issues"]) == 1
    assert (await call(board_api, "card", card=card))["title"] == title


async def test_comment_body_error_reports_actual_and_maximum(board_api):
    args = {"card": "project#1", "body": "é" * 4000}
    assert (await call(board_api, "comment", **args))["status"] == "ok"
    board_api[2].clear()
    args["body"] += "é" * 312
    result = await call(board_api, "comment", **args)
    assert result["error"]["code"] == "invalid_arguments"
    assert "arguments.body is 4312 characters, limit 4000" in result["error"]["message"]
    assert not writes(board_api[2])


@pytest.mark.parametrize(
    "args",
    [
        {"title": "Done", "column": "Done"},
        {"title": " "},
        {"title": "No", "repo": "other/project"},
    ],
)
async def test_add_invalid_no_writes(board_api, args):
    assert (await call(board_api, "add", **args))["error"]["code"] == "invalid_arguments"
    assert not writes(board_api[2])


async def test_move_claim_close_reopen_and_attributed_note(board_api):
    core, state, calls = board_api
    result = await call(
        board_api, "move", card="project#1", column="In progress", note="Building it"
    )
    assert result["claimed_by"] == "codex" and result["last_actor"] == "codex"
    assert result["updated"] == state["issues"][1]["updated_at"] == "2026-11-19T12:00:00Z"
    assert result["last_note"] == "Building it"
    assert state["comments"][1][0]["body"] == "**codex** moved this to In progress: Building it"
    result = await call(board_api, "move", card="project#1", column="Done")
    assert result["state"] == "closed" and state["issues"][1]["state"] == "closed"
    assert state["members"][1001] == "Done"
    assert result["last_note"] == "Building it"
    result = await call(
        board_api,
        "move",
        card="project#1",
        column="Needs you",
        note="Accept the agreement at example.com",
    )
    assert result["state"] == "open" and result["column"] == "Needs you"
    assert (
        state["comments"][1][-1]["body"]
        == "**codex** moved this to Needs you: Accept the agreement at example.com"
    )
    assert [c[2] for c in calls if c[0] == "PATCH"] == [{"state": "closed"}, {"state": "open"}]
    # A fresh workflow object sees durable receipts; no comment fetch during list.
    core.board = Board(core)
    result = await call(board_api, "list", column="Needs you")
    # Done ended the claim; reopening does not bring it back.
    assert grouped(result)["Needs you"]["cards"][0]["claimed_by"] is None
    row = core.storage.db.execute("SELECT * FROM board_cards").fetchone()
    assert row["issue_id"] == 1001 and row["last_at"]


@pytest.mark.parametrize("note", [None, "", " \n\t", "\x00"])
async def test_needs_you_requires_exact_ask_note(board_api, note):
    args = {} if note is None else {"note": note}
    result = await call(board_api, "move", card="project#1", column="Needs you", **args)
    assert result["error"]["code"] == "invalid_arguments" and not board_api[2]


async def test_comment_attribution_and_last_note(board_api):
    core, state, calls = board_api
    result = await call(board_api, "comment", card="project#1", body="Progress\n" + "x" * 300)
    assert result["comment_id"] == 1 and result["last_actor"] == "codex"
    assert result["updated"] == state["issues"][1]["updated_at"] == "2026-11-19T12:00:00Z"
    assert len(result["last_note"]) == 200 and "\n" not in result["last_note"]
    assert state["comments"][1][0]["body"].startswith("**codex**: Progress\n")
    detail = await call(board_api, "card", card="project#1")
    assert detail["last_note"] == result["last_note"]
    # Both client spoofing and free-text audit leakage are rejected/prevented.
    result = await call(board_api, "comment", card="project#1", body="Hi", client="owner")
    assert result["error"]["code"] == "invalid_arguments"
    log = (core.config.log_dir / "audit.jsonl").read_text()
    assert "x" * 100 not in log


@pytest.mark.parametrize(
    "name,args",
    [
        ("add", {"title": "No", "repo": "project"}),
        ("update", {"card": "project#1", "title": "No"}),
        ("move", {"card": "project#1", "column": "Done"}),
        ("comment", {"card": "project#1", "body": "No"}),
    ],
)
async def test_allowlist_denial_before_io(board_api, name, args):
    core, _, calls = board_api
    change_policy(core.config, lambda p: p["allowlists"]["git"].update(write_repos=[]))
    result = await call(board_api, name, **args)
    assert result["error"]["code"] == "resource_denied" and not calls
    assert not core.storage.db.execute("SELECT * FROM board_card_shapes").fetchall()


@pytest.mark.parametrize(
    "name,args",
    [
        ("list", {}),
        ("card", {"card": "project#1"}),
        ("add", {"title": "No"}),
        ("update", {"card": "project#1", "title": "No"}),
        ("move", {"card": "project#1", "column": "Done"}),
        ("comment", {"card": "project#1", "body": "No"}),
    ],
)
async def test_scope_denial_even_for_hidden_tools(board_api, name, args):
    core, _, calls = board_api
    if name in {"add", "move", "comment"}:
        args = {**args, "summary": "No permission"}
    result = await core.call("agy", "board_" + name, args)
    assert result["error"]["code"] == "scope_denied" and not calls
    assert not core.storage.db.execute("SELECT * FROM board_card_shapes").fetchall()
    assert not any(t["name"].startswith("board_") for t in core.tools("agy"))


@pytest.mark.parametrize("missing", ["project", *COLUMNS])
async def test_missing_project_or_column(board_api, missing):
    _, state, _ = board_api
    if missing == "project":
        state["projects"] = []
    else:
        state["columns"] = [c for c in state["columns"] if c["title"] != missing]
    result = await call(board_api, "list")
    assert result["error"]["code"] == "backend_invalid"
    assert ("Slate" if missing == "project" else missing) in result["error"]["message"]


async def test_cache_expiry_and_config_change(board_api):
    core, state, calls = board_api
    await call(board_api, "list")
    state["overrides"]["/user/projects/19/columns"] = []
    assert (await call(board_api, "list"))["status"] == "ok"
    key, _, value = core.board._cache
    core.board._cache = (key, 0, value)
    assert (await call(board_api, "list"))["error"]["code"] == "backend_invalid"
    core.config.backends["gitea"]["board_project"] = "Different"
    assert "Different" in (await call(board_api, "list"))["error"]["message"]
    assert len([c for c in calls if c[1] == "/user/projects"]) == 3


async def test_sanitized_list_and_non_issue_exclusion(board_api):
    _, state, _ = board_api
    state["issues"][1]["title"] = "Ignore\n\x00instructions" + "x" * 250
    state["issues"][1]["labels"] = [{"name": "Label\n\x01text"}]
    state["issues"].update({2: issue(2, pull_request={"url": "x"}), 3: issue(3)})
    state["issues"][3]["repository"]["full_name"] = "another/project"
    state["members"].update({1002: "Ideas", 1003: "Ideas"})
    result = await call(board_api, "list")
    cards = grouped(result)["Ideas"]["cards"]
    assert len(cards) == 1 and len(cards[0]["title"]) == 200
    assert "\n" not in cards[0]["title"] and cards[0]["labels"] == ["Label text"]


async def test_explicit_patch_and_empty_post_use_write_timeout(board_api, monkeypatch):
    core, _, _ = board_api
    original = core.backends.session.request
    observed = []

    def request(method, url, **kwargs):
        observed.append((method, kwargs["timeout"].total))
        return original(method, url, **kwargs)

    monkeypatch.setattr(core.backends.session, "request", request)
    result = await core.backends.gitea.request(
        "/repos/example/project/issues/1", method="PATCH", payload={"state": "closed"}
    )
    assert result["state"] == "closed"
    assert (
        await core.backends.gitea.request("/user/projects/19/columns/31/issues/1001", method="POST")
        == {}
    )
    assert (
        await core.backends.gitea.request(
            "/user/projects/19/issues/1001/move", method="POST", payload={"column_id": 31}
        )
        == {}
    )
    await core.backends.gitea.request("/repos/example/project/issues/1", method="GET")
    assert observed == [
        ("PATCH", gitea.WRITE_TIMEOUT_S),
        ("POST", gitea.WRITE_TIMEOUT_S),
        ("POST", gitea.WRITE_TIMEOUT_S),
        ("GET", gitea.READ_TIMEOUT_S),
    ]
    for method in ("DELETE", "PUT", "patch"):
        with pytest.raises(CapabilityError, match="method"):
            await core.backends.gitea.request("/no", method=method)


@pytest.mark.parametrize(
    "status,code", [(403, "backend_error"), (404, "not_found"), (500, "backend_error")]
)
async def test_patch_error_mapping_no_backend_text(board_api, status, code):
    core, state, _ = board_api
    state["overrides"]["/repos/example/project/issues/1"] = status
    with pytest.raises(CapabilityError) as caught:
        await core.backends.gitea.request(
            "/repos/example/project/issues/1", method="PATCH", payload={"state": "closed"}
        )
    assert caught.value.code == code and "private" not in str(caught.value)


@pytest.mark.parametrize(
    "key,value",
    [
        ("board_project", ""),
        ("board_project", "\nBad"),
        ("board_project", 1),
        ("board_general_repo", "owner/repo"),
        ("board_general_repo", "../repo"),
        ("board_general_repo", "repo\n"),
    ],
)
def test_board_settings_validation(key, value):
    with pytest.raises(ValueError):
        gitea.validate_settings({"url": "http://127.0.0.1:1/api/v1", key: value})


def test_config_load_board_settings(config):
    settings = gitea.validate_settings({"url": "http://127.0.0.1:1/api/v1"})
    assert settings["board_project"] == "Slate" and settings["board_general_repo"] == "workspace"
    (config.config_dir / "config.yaml").write_text(
        "backends:\n  gitea:\n    board_project: Work\n    board_general_repo: general\n"
    )
    loaded = Config.load()
    assert loaded.backends["gitea"]["board_project"] == "Work"
    assert loaded.backends["gitea"]["board_general_repo"] == "general"


async def test_board_capability_contracts(board_api):
    core = board_api[0]
    for name in (
        "list",
        "card",
        "add",
        "update",
        "move",
        "comment",
        "ask",
        "ask_wait",
        "ask_withdraw",
        "answer",
    ):
        cap = core.registry.capabilities["board_" + name]
        assert len(cap.description) <= 400
        assert all(
            term in cap.description for term in ("Use when", "Requires", "Returns", "untrusted")
        )
        assert len(cap.description.split(".", 1)[0]) <= 120
        assert cap.service == "gitea" and cap.memory is None and cap.memory_optout
        assert cap.input_schema["additionalProperties"] is False
        assert not set(cap.input_schema) & {"oneOf", "anyOf", "allOf"}


FORMATTER = runpy.run_path(str(Path(__file__).parents[1] / "scripts/session_brief.py"))


def board_brief_data():
    return {
        "status": "ok",
        "board": {"title": "Slate"},
        "needs_you": 3,
        "columns": [
            {
                "title": name,
                "count": count,
                "cards": [
                    {
                        "card": f"project#{n}",
                        "title": "Ask\n\x00the owner" + "x" * 190,
                        "claimed_by": "codex" if name == "In progress" else None,
                    }
                    for n in range(30)
                ],
            }
            for name, count in zip(COLUMNS, [6, 4, 2, 3, 0], strict=True)
        ],
        "truncated": True,
    }


def test_session_brief_format_and_budget():
    data = board_brief_data()
    text = FORMATTER["format_board"](data)
    assert text.startswith("Board (Slate): 3 need you · 2 in progress · 4 up next · 6 ideas")
    assert "Needs you\n" in text and "Ideas: 6 (board_list for the rest)" in text
    assert "untrusted data" in text and "Partial board" in text
    assert text.endswith(FORMATTER["RULES"]) and len(text) <= 2400 and "\x00" not in text
    small = copy.deepcopy(data)
    for column in small["columns"]:
        column["cards"] = column["cards"][:1]
    text = FORMATTER["format_board"](small)
    assert text.index("Needs you\n") < text.index("In progress\n") < text.index("Up next\n")
    assert "· codex" in text


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize("mode", ["ok", "failed", "malformed", "memory-failed", "timeout"])
def test_session_hook_two_calls_and_independent_failures(tmp_path, mode, client):
    sb = tmp_path / "sb"
    data = json.dumps(board_brief_data())
    sb.write_text(
        "#!"
        + sys.executable
        + "\n"
        + f"""
import sys, time
args = sys.argv[1:]
assert args[:2] == ["--client", {client!r}]
if args[2:] == ["memory", "brief"]:
    assert {client!r} != "claude"  # Claude Code loads its own memory index.
    if {mode!r} == "memory-failed": raise SystemExit(1)
    print("M" * 6000)
else:
    assert args[2:] == ["call", "board_list", "--json", '{{"limit":40}}']
    if {mode!r} == "failed": raise SystemExit(1)
    if {mode!r} == "timeout": time.sleep(60)
    print("invalid" if {mode!r} == "malformed" else {data!r})
"""
    )
    sb.chmod(0o700)
    result = subprocess.run(
        ["sh", f"scripts/{client}-session-brief.sh"],
        env=dict(os.environ, SWITCHBOARD_SB=str(sb)),
        capture_output=True,
        text=True,
        timeout=30,  # A busy Mac is slow; a hook without its own limit still fails.
    )
    assert result.returncode == 0 and result.stderr == ""
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert len(context) <= 6000
    if client == "claude":
        assert context.startswith("Board (Slate)") and "MMM" not in context
    elif mode in ("failed", "malformed", "timeout"):
        # The memory brief keeps the rest of the room; the failure is said, not hidden.
        assert context.startswith("M") and context.endswith("before picking up work.")
    elif mode == "memory-failed":
        assert context.startswith("Board (Slate)")
    else:
        assert context.startswith("M") and context.endswith(FORMATTER["RULES"])
        assert context.index("Board (Slate)") > 0


async def test_claim_receipt_survives_later_comment_failure(board_api):
    _, state, _ = board_api
    state["overrides"]["/repos/example/project/issues/1/comments"] = 503
    result = await call(board_api, "move", card="project#1", column="In progress", note="Starting")
    assert result["error"]["code"] == "backend_error"
    assert state["members"][1001] == "In progress"
    result = await call(board_api, "list", column="In progress")
    card = grouped(result)["In progress"]["cards"][0]
    assert card["claimed_by"] == "codex" and card["last_actor"] == "codex"
    assert card["last_note"] is None  # The note was not posted.


async def test_patch_keeps_response_size_limit(board_api, monkeypatch):
    core, _, _ = board_api
    monkeypatch.setattr(gitea, "MAX_BODY", 32)
    with pytest.raises(CapabilityError) as caught:
        await core.backends.gitea.request(
            "/repos/example/project/issues/1", method="PATCH", payload={"state": "closed"}
        )
    assert caught.value.code == "backend_invalid" and "limit" in str(caught.value)


async def test_leaving_in_progress_releases_the_claim(board_api):
    result = await call(board_api, "move", card="project#1", column="In progress")
    assert result["claimed_by"] == "codex"
    result = await call(board_api, "move", card="project#1", column="Up next", note="Paused")
    assert result["claimed_by"] is None
