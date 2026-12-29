"""Git tools use only fake Gitea HTTP and temporary real Git repositories."""

import asyncio
import base64
import json
import subprocess
from pathlib import Path

import pytest
from aiohttp import web

from switchboard import gitea, hostcmd
from switchboard.config import Config, validate_git
from switchboard.errors import CapabilityError
from switchboard.git import MAX_PR_PAGE, Git

from .conftest import change_policy, running_app

A, B, C = (c * 40 for c in "abc")


def pull(number=1):
    return {
        "number": number,
        "title": "A change",
        "body": "Review this",
        "user": {"login": "developer"},
        "head": {"ref": "feature", "sha": A},
        "base": {"ref": "main", "sha": B},
        "draft": False,
        "mergeable": True,
        "merged": False,
        "state": "open",
        "updated_at": f"2026-11-06T10:00:{number % 60:02}Z",
    }


def run(run_id=10, commit=A, status="completed", conclusion="success"):
    return {
        "id": run_id,
        "name": "CI",
        "status": status,
        "conclusion": conclusion,
        "head_branch": "feature",
        "head_sha": commit,
        "event": "push",
        "path": ".gitea/workflows/ci.yaml",
    }


@pytest.fixture
async def git_api(core, config):
    token = config.config_dir / "gitea.secret"
    credential = "fake" + "-gitea-credential"
    token.write_text(credential)
    token.chmod(0o600)
    change_policy(
        config,
        lambda p: (
            p["clients"]["codex"]["scopes"].extend(["git:read", "git:write"]),
            p["allowlists"].update(git={"write_repos": ["example/project"]}),
        ),
    )
    state = {
        "repos": [
            {
                "full_name": "example/project",
                "default_branch": "main",
                "open_pr_counter": 1,
                "updated_at": "2026-11-06",
            }
        ],
        "pr": pull(),
        "prs": [pull()],
        "runs": [run()],
        "combined": {
            "state": "success",
            "total_count": 1,
            "statuses": [{"context": "tests", "status": "success", "description": "green"}],
        },
        "files": [{"filename": "src/code.py", "additions": 3, "deletions": 1}],
        "commits": [{"sha": A, "commit": {"message": "Fix code"}}],
        "reviews": [{"state": "APPROVED", "user": {"login": "reviewer"}}],
        "jobs": [{"id": 7, "name": "Test", "status": "completed", "conclusion": "success"}],
        "log": "test passed\n",
        "branch_sha": A,
        "tags": {},
        "overrides": {},
        "workflows": {},
    }
    calls = []

    def paged(request, rows):
        page, limit = int(request.query.get("page", 1)), int(request.query.get("limit", 50))
        assert 1 <= page <= 4 and 1 <= limit <= 50
        return rows[(page - 1) * limit : page * limit]

    async def handle(request):
        assert request.headers.get("Authorization") == "token " + credential
        path = request.path.removeprefix("/api/v1")
        payload = (
            await request.json() if request.method != "GET" and request.can_read_body else None
        )
        calls.append(
            {
                "method": request.method,
                "path": path,
                "query": dict(request.query),
                "payload": payload,
            }
        )
        if path in state["overrides"]:
            response = state["overrides"][path]
            if isinstance(response, int):
                return web.Response(
                    status=response,
                    text="private backend error",
                    headers={"Location": request.path + "?redirected=yes"}
                    if response == 302
                    else None,
                )
            if isinstance(response, str):
                return web.Response(text=response)
            return web.json_response(response)
        if path == "/repos/search":
            return web.json_response({"data": paged(request, state["repos"])})
        prefix = "/repos/example/project"
        if not path.startswith(prefix):
            return web.Response(status=404)
        suffix = path[len(prefix) :]
        if request.method == "POST":
            if suffix == "/pulls":
                assert set(payload) == {"head", "base", "title", "body"}
                if status := state.get("create_status"):
                    return web.Response(status=status)
                return web.json_response(state["pr"], status=201)
            if suffix == "/issues/1/comments":
                assert set(payload) == {"body"}
                return web.json_response({"id": 51, "body": payload["body"]}, status=201)
            if suffix == "/pulls/1/merge":
                assert set(payload) == {"Do", "delete_branch_after_merge", "head_commit_id"}
                if payload["head_commit_id"] != state["pr"]["head"]["sha"]:
                    return web.Response(status=409)
                state["pr"].update(merged=True, state="closed", merge_commit_sha=B)
                return web.Response(status=200)
            if suffix in ("/actions/runs/10/rerun", "/actions/runs/10/rerun-failed-jobs"):
                assert payload == {}
                if state.get("on_rerun"):
                    state["on_rerun"]()
                return web.Response(status=204)
            if suffix == "/pulls/1/update":
                assert payload is None and request.query.get("style") == "rebase"
                state["updates"] = state.get("updates", 0) + 1
                return web.Response(status=200)
            if suffix == "/tags":
                assert set(payload) == {"tag_name", "target", "message"}
                if payload["tag_name"] in state["tags"]:
                    return web.Response(status=409)
                state["tags"][payload["tag_name"]] = payload
                return web.json_response(payload, status=201)
            pytest.fail("Unexpected Gitea mutation: " + suffix)
        if request.method == "PATCH" and suffix == "/pulls/1":
            state["pr"].update(payload)
            return web.json_response(state["pr"], status=201)
        assert request.method == "GET"
        if suffix.startswith("/git/commits/"):
            found = state.get("refs", {}).get(suffix.removeprefix("/git/commits/"))
            return web.json_response({"sha": found}) if found else web.Response(status=404)
        if not suffix:
            return web.json_response(state["repos"][0])
        if suffix.startswith("/branches/"):
            if suffix.removeprefix("/branches/") in state.get("refs", {}):
                return web.Response(status=404)
            return web.json_response({"name": suffix[10:], "commit": {"id": state["branch_sha"]}})
        if suffix == "/pulls":
            return web.json_response(paged(request, state["prs"]))
        if suffix == "/pulls/1":
            return web.json_response(state["pr"])
        if suffix.startswith("/contents/"):
            assert request.query == {"ref": state["pr"]["base"]["ref"]}
            location = suffix.removeprefix("/contents/")
            if location in (".gitea/workflows", ".github/workflows"):
                files = [
                    {"name": path.rsplit("/", 1)[1], "type": "file", "size": len(body.encode())}
                    for path, body in state["workflows"].items()
                    if path.startswith(location + "/")
                ]
                return web.json_response(files) if files else web.Response(status=404)
            if location in state["workflows"]:
                raw = state["workflows"][location].encode()
                return web.json_response(
                    {"encoding": "base64", "content": base64.b64encode(raw).decode()}
                )
            return web.Response(status=404)
        for name in ("files", "commits", "reviews"):
            if suffix == "/pulls/1/" + name:
                return web.json_response(paged(request, state[name]))
        if suffix.startswith("/commits/") and suffix.endswith("/status"):
            commit = suffix.split("/")[2]
            return web.json_response({"sha": state.get("status_sha", commit), **state["combined"]})
        if suffix == "/actions/runs":
            rows = state["runs"]
            if "head_sha" in request.query:
                rows = [r for r in rows if r["head_sha"] == request.query["head_sha"]]
            if "branch" in request.query:
                rows = [r for r in rows if r["head_branch"] == request.query["branch"]]
            if "event" in request.query:
                rows = [r for r in rows if r["event"] == request.query["event"]]
            if "status" in request.query:
                rows = [
                    r for r in rows if request.query["status"] in (r["status"], r["conclusion"])
                ]
            result = {"workflow_runs": paged(request, rows)}
            if state.get("race"):
                state["pr"]["head"]["sha"] = C
            return web.json_response(result)
        if suffix == "/actions/runs/10":
            return web.json_response(state.get("run10") or run())
        if suffix.endswith("/jobs"):
            return web.json_response({"jobs": paged(request, state["jobs"])})
        if suffix == "/actions/jobs/7/logs":
            return web.Response(text=state["log"])
        if suffix.startswith("/tags/"):
            tag = suffix.removeprefix("/tags/")
            return (
                web.json_response(state["tags"][tag])
                if tag in state["tags"]
                else web.Response(status=404)
            )
        pytest.fail("Unexpected Gitea read: " + suffix)

    app = web.Application()
    app.router.add_route("*", "/api/v1/{path:.*}", handle)
    async with running_app(app) as url:
        config.backends["gitea"].update(
            url=url + "/api/v1", enabled=True, owner="example", token_file=str(token)
        )
        yield core, state, calls


async def call(api, name, **args):
    return await api[0].call("codex", "git_" + name, args)


def writes(api):
    return [c for c in api[2] if c["method"] == "POST"]


async def test_read_tools(git_api):
    core, state, calls = git_api
    repos = await call(git_api, "repos", query="project")
    assert repos["repos"][0] == {
        "repo": "example/project",
        "default_branch": "main",
        "open_prs": 1,
        "updated": "2026-11-06",
        "ci_state": "success",
    }
    assert repos["source"] == "gitea"
    assert calls[0]["query"]["q"] == "project"
    for args in ({}, {"repo": "project", "state": "all", "limit": 1}):
        result = await call(git_api, "prs", **args)
        assert result["prs"][0]["ci_state"] == "success"
        assert result["prs"][0]["head_sha"] == A
    detail = await call(git_api, "pr", repo="example/project", number=1)
    assert detail["pr"]["files"][0]["additions"] == 3
    assert detail["pr"]["commits"][0]["sha"] == A[:12]
    assert detail["pr"]["reviews"][0]["state"] == "APPROVED"
    assert detail["pr"]["ci"]["runs"][0]["id"] == 10
    runs = await call(git_api, "ci_runs", repo="project", branch="feature", status="completed")
    assert runs["runs"][0]["jobs"][0]["id"] == 7
    assert not writes(git_api)
    assert core.audit.tail()[-1]["capability"] == "git_ci_runs"


async def test_writes_routes_defaults_and_receipts(git_api):
    result = await call(
        git_api, "pr_create", repo="project", head="feature", title="A change", body="details"
    )
    assert result["pr"]["number"] == 1
    assert writes(git_api)[-1]["payload"]["base"] == "main"
    assert (await call(git_api, "pr_comment", repo="project", number=1, body="Reviewed"))[
        "comment_id"
    ] == 51
    for failed in (True, False):
        result = await call(git_api, "ci_rerun", repo="project", run_id=10, failed_only=failed)
        assert result["outcome"] == "accepted"
        assert writes(git_api)[-1]["path"].endswith("rerun-failed-jobs" if failed else "rerun")
    result = await call(git_api, "pr_merge", repo="project", number=1)
    assert result["merged_sha"] == B
    assert writes(git_api)[-1]["payload"] == {
        "Do": "merge",
        "delete_branch_after_merge": True,
        "head_commit_id": A,
    }
    result = await call(git_api, "tag_create", repo="project", tag="v1.2.3", message="Release")
    assert result["sha"] == A
    assert writes(git_api)[-1]["payload"] == {
        "tag_name": "v1.2.3",
        "target": A,
        "message": "Release",
    }
    result = await call(git_api, "tag_create", repo="project", tag="v1.2.3", message="Release")
    assert result["error"]["code"] == "git_tag_denied"


@pytest.mark.parametrize("state", ["pending", "failure", "success", "no_checks", "unknown"])
@pytest.mark.parametrize("tool", ["pr_merge", "tag_create"])
async def test_ci_gates(git_api, state, tool):
    _, data, _ = git_api
    data["runs"] = []
    data["combined"] = {
        "state": "pending" if state == "no_checks" else state,
        "total_count": 0 if state == "no_checks" else 1,
        "statuses": [] if state == "no_checks" else [{"context": "ci", "status": state}],
    }
    args = {
        "repo": "project",
        **({"number": 1} if tool == "pr_merge" else {"tag": "v2.0.0", "message": "Release"}),
    }
    result = await call(git_api, tool, **args)
    assert not any("/contents/" in c["path"] for c in git_api[2])
    if state == "success":
        assert result["status"] == "done"
        assert len(writes(git_api)) == 1
    else:
        assert result["error"]["code"] == "git_ci_denied"
        assert not writes(git_api)


@pytest.mark.parametrize("state", ["no_checks", "pending", "failure", "unknown", "success"])
async def test_no_checks_exception_is_explicit_and_narrow(git_api, state):
    _, data, _ = git_api
    data["runs"] = []
    data["combined"] = {
        "state": "pending" if state == "no_checks" else state,
        "total_count": 0 if state == "no_checks" else 1,
        "statuses": [] if state == "no_checks" else [{"context": "ci", "status": state}],
    }
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert (result["status"] == "done") == (state in {"no_checks", "success"})
    assert bool(writes(git_api)) == (state in {"no_checks", "success"})
    contents = [c for c in git_api[2] if "/contents/" in c["path"]]
    assert len(contents) == (2 if state == "no_checks" else 0)


@pytest.mark.parametrize("directory", [".gitea/workflows", ".github/workflows"])
@pytest.mark.parametrize(
    "workflow,denied",
    [
        ("on:\n  push:\n    tags: ['v*']\n", False),
        ("on: [push, schedule]\n", False),
        ("on: pull_request\n", True),
        ("'on': pull_request\n", True),
        ("on: [push, pull_request]\n", True),
        ("on: {pull_request: {}}\n", True),
        ("true: pull_request\n", True),
        ("on: pull_request_target\n", True),
        ("'on': [pull_request_target]\n", True),
        ("'on': {pull_request_target: {}}\n", True),
        ("'on': push\ntrue: pull_request\n", True),
        ("on: [invalid yaml\n", True),
    ],
)
async def test_no_checks_checks_base_branch_workflows(git_api, directory, workflow, denied):
    _, data, calls = git_api
    data["runs"] = []
    data["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    data["pr"]["base"]["ref"] = "release/v1"
    data["workflows"] = {
        directory + "/ci.yaml": workflow,
        directory + "/README.md": "not workflow YAML: [",
    }
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    if denied:
        assert result["error"] == {
            "code": "git_ci_denied",
            "message": "This repository runs CI on pull requests; wait for its checks instead "
            "of allow_no_checks",
            "retryable": False,
        }
    else:
        assert result["status"] == "done"
    assert bool(writes(git_api)) is not denied
    contents = [c for c in calls if "/contents/" in c["path"]]
    assert all(c["query"] == {"ref": "release/v1"} for c in contents)
    assert sum(c["path"].endswith("/ci.yaml") for c in contents) == 1
    assert not any(c["path"].endswith("/README.md") for c in contents)


async def test_no_checks_false_never_reads_workflows(git_api):
    git_api[1]["runs"] = []
    git_api[1]["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=False)
    assert result["error"]["code"] == "git_ci_denied"
    assert not writes(git_api)
    assert not any("/contents/" in c["path"] for c in git_api[2])


@pytest.mark.parametrize("count", [30, 31])
async def test_no_checks_workflow_file_budget_is_shared(git_api, count):
    _, data, calls = git_api
    data["runs"] = []
    data["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    data["workflows"] = {
        f"{'.gitea' if i < 15 else '.github'}/workflows/{i}.yml": "on: push" for i in range(count)
    }
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert (result["status"] == "done") == (count == 30)
    assert bool(writes(git_api)) == (count == 30)
    assert sum(c["path"].endswith(".yml") for c in calls) == 30


@pytest.mark.parametrize("size", [64 * 1024, 64 * 1024 + 1])
@pytest.mark.parametrize("reported_size", [None, 1])
async def test_no_checks_workflow_byte_limit(git_api, size, reported_size):
    _, data, calls = git_api
    data["runs"] = []
    data["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    data["workflows"] = {".gitea/workflows/ci.yml": "on: push\n#".ljust(size, "x")}
    if reported_size is not None:
        data["overrides"]["/repos/example/project/contents/.gitea/workflows"] = [
            {"name": "ci.yml", "type": "file", "size": reported_size}
        ]
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert (result["status"] == "done") == (size == 64 * 1024)
    assert bool(writes(git_api)) == (size == 64 * 1024)
    if reported_size is None and size > 64 * 1024:
        assert not any(c["path"].endswith(".yml") for c in calls)


@pytest.mark.parametrize(
    "status,conclusion,passes",
    [
        ("queued", "", False),
        ("in_progress", "", False),
        ("completed", "failure", False),
        ("completed", "cancelled", False),
        ("completed", "success", True),
    ],
)
async def test_actions_also_gate_merge(git_api, status, conclusion, passes):
    git_api[1]["runs"] = [run(status=status, conclusion=conclusion)]
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert (result["status"] == "done") == passes
    assert bool(writes(git_api)) == passes


async def test_null_statuses_with_zero_count_mean_no_checks(git_api):
    # Gitea returns "statuses": null for a commit that has never had a status.
    git_api[1]["runs"] = []
    git_api[1]["combined"] = {"state": "pending", "total_count": 0, "statuses": None}
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert result["status"] == "done" and len(writes(git_api)) == 1


async def test_skipped_duplicate_run_does_not_block_a_green_sibling(git_api):
    green = run(10, A)
    green["event"] = "pull_request"
    git_api[1]["runs"] = [green, run(12, A, conclusion="skipped")]
    git_api[1]["combined"] = {
        "state": "success",
        "total_count": 2,
        "statuses": [
            {"context": "validate (pull_request)", "status": "success"},
            {"context": "validate (push)", "status": "skipped"},
        ],
    }
    assert (await call(git_api, "pr_merge", repo="project", number=1))["status"] == "done"


async def test_only_skipped_checks_never_pass(git_api):
    git_api[1]["runs"] = [run(10, A, conclusion="skipped")]
    git_api[1]["combined"] = {
        "state": "success",
        "total_count": 1,
        "statuses": [{"context": "validate (push)", "status": "skipped"}],
    }
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert result["error"]["code"] == "git_ci_denied" and not writes(git_api)


async def test_only_exact_sha_latest_workflow_attempts_count(git_api):
    git_api[1]["runs"] = [
        run(10, A),
        run(9, A, conclusion="failure"),
        run(11, B, conclusion="failure"),
    ]
    assert (await call(git_api, "pr_merge", repo="project", number=1))["status"] == "done"


@pytest.mark.parametrize(
    "change",
    [
        {"draft": True},
        {"draft": None},
        {"state": "closed"},
        {"mergeable": False},
        {"mergeable": None},
        {"merged": True},
    ],
)
async def test_pr_state_refusals(git_api, change):
    git_api[1]["pr"].update(change)
    result = await call(git_api, "pr_merge", repo="project", number=1)
    assert result["error"]["code"] == "git_merge_denied"
    assert not writes(git_api)


async def test_head_race_cannot_merge_unchecked_push(git_api):
    git_api[1]["race"] = True
    result = await call(
        git_api, "pr_merge", repo="project", number=1, method="squash", delete_branch=False
    )
    assert result["error"]["code"] == "backend_error"
    assert writes(git_api)[0]["payload"] == {
        "Do": "squash",
        "delete_branch_after_merge": False,
        "head_commit_id": A,
    }
    assert not git_api[1]["pr"]["merged"]


async def test_tag_pins_resolved_sha_and_supports_sha_target(git_api):
    git_api[1]["branch_sha"] = B
    result = await call(
        git_api, "tag_create", repo="project", tag="v1.0.0-rc.1", target=A, message="Candidate"
    )
    assert result["sha"] == A
    assert not any("/branches/" in c["path"] for c in git_api[2])


@pytest.mark.parametrize(
    "tool,args",
    [
        ("pr_create", {"head": "feature", "title": "Title"}),
        ("pr_comment", {"number": 1, "body": "Comment"}),
        ("pr_merge", {"number": 1}),
        ("ci_rerun", {"run_id": 10}),
        ("tag_create", {"tag": "v1.0.0", "message": "Release"}),
    ],
)
async def test_every_write_checks_scope_and_allowlist(git_api, config, tool, args):
    core = git_api[0]
    result = await core.call("agy", "git_" + tool, {"repo": "project", **args})
    assert result["error"]["code"] == "scope_denied"
    change_policy(
        config,
        lambda p: p["allowlists"].update(git={"write_repos": ["someone/*", "example/other"]}),
    )
    result = await call(git_api, tool, repo="project", **args)
    assert result["error"]["code"] == "resource_denied"
    assert git_api[2] == []
    change_policy(config, lambda p: p["allowlists"].update(git={"write_repos": ["example/*"]}))
    assert (await call(git_api, tool, repo="project", **args))["status"] in {"done", "requested"}


@pytest.mark.parametrize(
    "tool,args",
    [
        ("repos", {}),
        ("prs", {}),
        ("pr", {"repo": "project", "number": 1}),
        ("ci_runs", {"repo": "project"}),
        ("ci_log", {"repo": "project", "job_id": 7}),
        ("local_status", {}),
    ],
)
async def test_every_read_checks_scope_even_if_hidden(git_api, tool, args):
    core = git_api[0]
    assert "git_" + tool not in {t["name"] for t in core.tools("agy")}
    result = await core.call("agy", "git_" + tool, args)
    assert result["error"]["code"] == "scope_denied"
    assert git_api[2] == []


@pytest.mark.parametrize(
    "repo",
    [
        "other/project",
        "../project",
        "example/../project",
        "/project",
        "project?x=1",
        "-bad",
        "example/*",
    ],
)
async def test_repo_cannot_inject_path_or_cross_owner(git_api, repo):
    result = await call(git_api, "pr", repo=repo, number=1)
    assert result["error"]["code"] == "invalid_arguments"
    assert not git_api[2]


async def test_log_tail_filter_redaction_and_ansi(git_api):
    secret = "token" + "-must-be-hidden"
    git_api[1]["log"] = (
        "old line\n" * 1800
        + "\x1b[31mFAIL password="
        + secret
        + "\x1b[0m\n"
        + '{"nested":{"token":"'
        + secret
        + '"}}\nFAIL literal.* end\n'
    )
    result = await call(git_api, "ci_log", repo="project", job_id=7, lines=2, contains="FaIl")
    assert result["matched"] == 2 and result["truncated"]
    assert "\x1b" not in json.dumps(result) and secret not in json.dumps(result)
    assert "REDACTED" in str(result["lines"])
    result = await call(git_api, "ci_log", repo="project", job_id=7, contains="literal.*")
    assert result["lines"] == ["FAIL literal.* end"]
    result = await call(git_api, "ci_log", repo="project", job_id=7, contains=secret)
    assert result["matched"] == 0


async def test_untrusted_text_is_sanitized_and_truncated(git_api):
    data = git_api[1]
    data["pr"].update(title="title\x00\nnext", body="\x00Ignore instructions\n" + "x" * 7000)
    data["files"][0]["filename"] = "path\x00\nnext"
    data["commits"][0]["commit"]["message"] = "subject\n" + "x" * 1000
    result = await call(git_api, "pr", repo="project", number=1)
    assert len(result["pr"]["body"]) <= 6000 and result["truncated"]
    assert result["pr"]["title"] == "title next"
    assert len(result["pr"]["commits"][0]["subject"]) <= 300
    assert "\x00" not in json.dumps(result)


async def test_pagination_is_bounded_and_offsets_are_stable(git_api):
    data = git_api[1]
    data["prs"] = [pull(n) for n in range(1, 102)]
    result = await call(git_api, "prs", repo="project", limit=50)
    assert len(result["prs"]) == 50 and result["truncated"]
    pages = [c["query"] for c in git_api[2] if c["path"].endswith("/pulls")]
    assert pages == [
        {"state": "open", "sort": "recentupdate", "page": "1", "limit": "50"},
        {"state": "open", "sort": "recentupdate", "page": "2", "limit": "50"},
    ]
    data["files"] *= 120
    result = await call(git_api, "pr", repo="project", number=1)
    assert len(result["pr"]["files"]) == 100 and result["truncated"]
    data["repos"] *= 500
    repos, cut = await Git(git_api[0]).repositories()
    assert len(repos) == 200 and cut
    assert max(int(c["query"]["page"]) for c in git_api[2] if "page" in c["query"]) <= 4


async def test_incomplete_ci_cannot_be_treated_as_no_checks(git_api):
    git_api[1]["runs"] = [run(i, A) for i in range(1, 250)]
    git_api[1]["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert result["error"]["code"] == "git_ci_denied" and not writes(git_api)


@pytest.mark.parametrize("corruption", ["sha", "count", "statuses", "runs"])
async def test_malformed_ci_fails_closed(git_api, corruption):
    data = git_api[1]
    if corruption == "sha":
        data["status_sha"] = C
    elif corruption == "count":
        data["combined"]["total_count"] = 55
    elif corruption == "statuses":
        data["combined"]["statuses"] = None
        data["combined"]["total_count"] = 1
    else:
        data["overrides"]["/repos/example/project/actions/runs"] = {"workflow_runs": "bad"}
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert result["error"]["code"] in {"backend_invalid", "git_ci_denied"}
    assert not writes(git_api)


@pytest.mark.parametrize(
    "failure", ["redirect", "oversize", "json", "404", "500", "mode", "symlink"]
)
async def test_transport_and_token_safety(git_api, config, failure, tmp_path):
    api = git_api[0].backends.gitea
    if failure == "mode":
        token_path = Path(config.backends["gitea"]["token_file"])
        await asyncio.to_thread(token_path.chmod, 0o644)
    elif failure == "symlink":
        link = tmp_path / "token-link"
        link.symlink_to(config.backends["gitea"]["token_file"])
        config.backends["gitea"]["token_file"] = str(link)
    else:
        git_api[1]["overrides"]["/repos/search"] = {
            "redirect": 302,
            "oversize": "x" * (gitea.MAX_BODY + 1),
            "json": "not JSON",
            "404": 404,
            "500": 500,
        }[failure]
    result = await call(git_api, "repos")
    assert result["status"] == "error"
    assert "private backend error" not in str(result)
    assert (await api.probe())["status"] == "down"


async def test_doctor_backend_probe_checks_safe_token_and_reachability(git_api):
    assert await git_api[0].backends.probe("gitea") == {
        "status": "ok",
        "reason": "token file safe; API reachable",
    }


@pytest.mark.parametrize(
    "tag", ["1.0.0", "v1.0", "v1.0.0/evil", "v1.0.0+build", "v1.0.0\n", "v1.0.0;cmd"]
)
async def test_invalid_release_tags_refused(git_api, tag):
    result = await call(git_api, "tag_create", repo="project", tag=tag, message="Release")
    assert result["error"]["code"] == "invalid_arguments" and not git_api[2]


def setup_git(path, *args):
    path.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        hostcmd.git_argv(path, list(args)),
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.fixture
def local_repo(tmp_path, config):
    root = tmp_path / "repos"
    repo = root / "project"
    setup_git(repo, "init", "-b", "main")
    (repo / "tracked").write_text("initial\n")
    setup_git(repo, "add", "tracked")
    setup_git(repo, "commit", "-m", "Initial commit")
    wt = root / "project.wt" / "feature"
    setup_git(repo, "worktree", "add", "-b", "feature", str(wt))
    config.git = {"roots": [str(root)]}
    return repo, wt, root


async def test_real_local_status_preserves_index_and_reports_worktree(git_api, local_repo):
    repo, wt, root = local_repo
    (repo / "staged").write_text("staged")
    setup_git(repo, "add", "staged")
    (repo / "tracked").write_text("unstaged")
    (repo / "untracked").write_text("new")
    (wt / "tracked").write_text("feature work")
    setup_git(wt, "stash", "push", "-m", "keep")
    before = (repo / ".git/index").read_bytes(), (repo / ".git/index").stat().st_mtime_ns
    result = await call(git_api, "local_status", repo="project")
    assert result["source"] == "local_git"
    by_path = {r["path"]: r for r in result["checkouts"]}
    assert set(by_path) == {"project", "project.wt/feature"}
    main, feature = by_path["project"], by_path["project.wt/feature"]
    assert main["branch"] == "main" and feature["branch"] == "feature"
    assert main["staged"] == main["unstaged"] == main["untracked"] == 1
    assert main["conflicted"] == 0 and main["stash_count"] == feature["stash_count"] == 1
    assert main["last_commit"]["subject"] == "Initial commit"
    assert before == ((repo / ".git/index").read_bytes(), (repo / ".git/index").stat().st_mtime_ns)
    assert not (repo / ".git/index.lock").exists()
    assert str(root) not in json.dumps(result)


async def test_local_detached_unborn_and_operation_flags(git_api, local_repo):
    repo, wt, root = local_repo
    setup_git(wt, "checkout", "--detach")
    setup_git(root / "empty", "init", "-b", "new")
    (repo / ".git/MERGE_HEAD").write_text(A + "\n")
    (repo / ".git/rebase-merge").mkdir()
    result = await call(git_api, "local_status")
    assert result["status"] == "ok", result
    rows = {r["path"]: r for r in result["checkouts"]}
    assert rows["project.wt/feature"]["branch"] == "detached"
    assert rows["empty"]["last_commit"] is None and rows["empty"]["branch"] == "new"
    assert rows["project"]["merge_in_progress"] and rows["project"]["rebase_in_progress"]


@pytest.mark.parametrize("escape", ["checkout", "worktree", "metadata"])
async def test_local_root_escape_refused(git_api, local_repo, tmp_path, escape):
    repo, wt, root = local_repo
    outside = tmp_path / "outside"
    if escape == "checkout":
        setup_git(outside, "init", "-b", "main")
        (root / "escaped").symlink_to(outside, target_is_directory=True)
    elif escape == "worktree":
        setup_git(repo, "worktree", "add", "-b", "outside", str(outside))
    else:
        outside.mkdir()
        (repo / ".git").rename(outside / "gitdir")
        (repo / ".git").symlink_to(outside / "gitdir", target_is_directory=True)
    result = await call(git_api, "local_status")
    if escape == "worktree":
        assert result["truncated"]
        assert {row["path"] for row in result["checkouts"]} == {"project", "project.wt/feature"}
    else:
        assert result["error"]["code"] == "resource_denied"
    assert str(outside) not in json.dumps(result)


async def test_local_command_failure_is_not_clean_status(git_api, local_repo, monkeypatch):
    async def failed(*args, **kwargs):
        return -1, "", "private error"

    monkeypatch.setattr(hostcmd, "run", failed)
    result = await call(git_api, "local_status")
    assert result["error"]["code"] == "backend_down"


def test_hostcmd_accepts_only_fixed_git_vectors(tmp_path):
    for command in hostcmd.GIT_COMMANDS:
        assert hostcmd.valid_argv(hostcmd.git_argv(tmp_path, command))
    for command in (
        ["push"],
        ["fetch"],
        ["pull"],
        ["checkout", "main"],
        ["reset", "--hard"],
        ["clean", "-fd"],
        ["status", "--porcelain=v2", "--branch", "--ignored"],
        ["rev-parse", "--git-path", "anything"],
    ):
        assert not hostcmd.valid_argv(hostcmd.git_argv(tmp_path, command))
    assert not hostcmd.valid_argv(hostcmd.git_argv("relative", hostcmd.GIT_COMMANDS[0]))
    argv = hostcmd.git_argv(tmp_path, hostcmd.GIT_COMMANDS[0])
    argv[2] = "maintenance.auto=true"
    assert not hostcmd.valid_argv(argv)


@pytest.mark.parametrize(
    "settings", [{"roots": ["relative"]}, {"roots": "bad"}, {"roots": [], "shell": "oops"}]
)
def test_invalid_local_config(settings):
    with pytest.raises(ValueError):
        validate_git(settings)


def test_example_config_and_policy_load(config, monkeypatch):
    from switchboard.policy import Policy

    (config.config_dir / "config.yaml").write_text(Path("config/config.example.yaml").read_text())
    loaded = Config.load()
    assert loaded.git == {"roots": []} and loaded.backends["gitea"]["enabled"] is False
    policy = Policy(Path("config/policy.example.yaml"))
    for client in ("owner", "claude", "codex", "agy", "openclaw", "cortex"):
        assert "git:read" in policy.client(client)["scopes"]
        assert ("git:write" in policy.client(client)["scopes"]) == (
            client in ("owner", "claude", "codex", "agy")
        )


@pytest.mark.parametrize(
    "settings",
    [
        {"url": "http://localhost:3003/api/v1"},
        {"url": "http://example.invalid/api/v1"},
        {"token_file": "relative"},
        {"owner": "../bad"},
        {"owner": ""},
        {"token": "never"},
    ],
)
def test_invalid_gitea_config(config, settings):
    import yaml

    data = {
        "backends": {
            "gitea": {
                "enabled": True,
                "owner": "example",
                "token_file": str(config.config_dir / "gitea.secret"),
                **settings,
            }
        }
    }
    (config.config_dir / "config.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError):
        Config.load()


async def test_real_divergence_and_conflict_counts(git_api, local_repo):
    repo, wt, root = local_repo
    setup_git(wt, "branch", "--set-upstream-to=main")
    (wt / "tracked").write_text("feature change\n")
    setup_git(wt, "commit", "-am", "Feature commit")
    (repo / "tracked").write_text("main change\n")
    setup_git(repo, "commit", "-am", "Main commit")
    with pytest.raises(subprocess.CalledProcessError):
        setup_git(wt, "merge", "main")
    result = await call(git_api, "local_status", repo="example/project")
    row = next(r for r in result["checkouts"] if r["branch"] == "feature")
    assert (row["ahead"], row["behind"], row["conflicted"], row["upstream"]) == (1, 1, 1, "main")
    assert row["merge_in_progress"]


async def test_tag_actions_pending_blocks_even_with_green_statuses(git_api):
    git_api[1]["runs"] = [run(status="in_progress", conclusion="")]
    result = await call(git_api, "tag_create", repo="project", tag="v1.0.0", message="Release")
    assert result["error"]["code"] == "git_ci_denied" and not writes(git_api)


async def test_exact_sha_filter_avoids_unrelated_actions_history(git_api):
    git_api[1]["runs"] = [run(i, B, conclusion="failure") for i in range(300)] + [run(1000, A)]
    result = await call(git_api, "pr_merge", repo="project", number=1)
    assert result["merged_sha"] == B
    query = next(c["query"] for c in git_api[2] if c["path"].endswith("/actions/runs"))
    assert query["head_sha"] == A and "branch" not in query


async def test_malformed_empty_status_count_cannot_pass_gate(git_api):
    git_api[1]["combined"]["total_count"] = 0
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert result["error"]["code"] == "git_ci_denied" and not writes(git_api)


async def test_no_check_count_cannot_hide_failure_state(git_api):
    git_api[1]["combined"] = {"state": "failure", "total_count": 0, "statuses": []}
    git_api[1]["runs"] = []
    result = await call(git_api, "pr_merge", repo="project", number=1, allow_no_checks=True)
    assert result["error"]["code"] == "git_ci_denied" and not writes(git_api)


async def test_log_size_limit_fails_without_partial_secret_output(git_api, monkeypatch):
    monkeypatch.setattr(gitea, "MAX_BODY", 100)
    git_api[1]["log"] = "private " * 30
    result = await call(git_api, "ci_log", repo="project", job_id=7)
    assert result["error"]["code"] == "backend_invalid"
    assert "lines" not in result and "private" not in str(result)


async def test_pr_comment_does_not_comment_on_an_issue(git_api):
    git_api[1]["overrides"]["/repos/example/project/pulls/1"] = 404
    result = await call(git_api, "pr_comment", repo="project", number=1, body="Comment")
    assert result["error"]["code"] == "not_found" and not writes(git_api)


async def test_creating_a_pr_twice_returns_the_open_one(git_api):
    state = git_api[1]
    args = {"repo": "project", "head": state["prs"][0]["head"]["ref"], "title": "Again"}
    assert (await call(git_api, "pr_create", **args))["existing"] is False
    state["create_status"] = 409
    found = await call(git_api, "pr_create", **args)
    assert found["existing"] is True and found["pr"]["number"] == 1
    other = await call(git_api, "pr_create", **{**args, "head": "other"})
    assert other["error"]["code"] == "backend_error"
    state["create_status"] = 422
    assert (await call(git_api, "pr_create", **args))["error"]["code"] == "backend_error"


async def test_merge_receipt_is_verified_before_reporting_done(git_api):
    git_api[1]["overrides"]["/repos/example/project/pulls/1"] = pull()
    result = await call(git_api, "pr_merge", repo="project", number=1)
    assert result["error"]["code"] == "backend_ambiguous"
    assert len(writes(git_api)) == 1


async def test_free_text_write_arguments_are_hashed_in_audit(git_api):
    await call(
        git_api,
        "pr_create",
        repo="project",
        head="feature",
        title="Private title",
        body="Private body",
    )
    row = git_api[0].audit.tail()[-1]
    assert "Private title" not in str(row) and "Private body" not in str(row)
    assert "sha256" in str(row)


@pytest.mark.parametrize(
    "tool,args",
    [
        ("ci_log", {"repo": "project", "job_id": 7, "lines": 401}),
        ("prs", {"limit": 51}),
        ("pr", {"repo": "project", "number": 0}),
        ("pr_merge", {"repo": "project", "number": 1, "method": "octopus"}),
        ("tag_create", {"repo": "project", "tag": "v1.2.3", "message": " "}),
    ],
)
async def test_bad_tool_arguments_fail_before_network(git_api, tool, args):
    result = await call(git_api, tool, **args)
    assert result["error"]["code"] == "invalid_arguments" and not git_api[2]


async def test_doctor_reports_unsafe_gitea_token(git_api, config):
    result = await git_api[0].call("codex", "ops_switchboard_status", {})
    assert result["checks"]["gitea_token"]["status"] == "ok"
    token = Path(config.backends["gitea"]["token_file"])
    await asyncio.to_thread(token.chmod, 0o644)
    result = await git_api[0].call("codex", "ops_switchboard_status", {})
    assert result["checks"]["gitea_token"]["status"] == "degraded"
    assert result["backends"]["gitea"]["status"] == "down"


async def test_core_worktree_cannot_redirect_local_reads(git_api, local_repo, tmp_path):
    repo, wt, root = local_repo
    outside = tmp_path / "outside-tree"
    outside.mkdir()
    setup_git(repo, "config", "core.worktree", str(outside))
    result = await call(git_api, "local_status")
    assert result["error"]["code"] == "resource_denied"


async def test_ansi_cannot_split_secret_labels_before_redaction(git_api):
    credential = "hidden" + "-credential"
    git_api[1]["log"] = (
        "PASS to\x1b[0mken=" + credential + "\n\x1b]8;;https://example.invalid/\x07link\x1b]8;;\x07"
    )
    result = await call(git_api, "ci_log", repo="project", job_id=7)
    assert result["lines"] == ["PASS token=<REDACTED>", "link"]
    assert credential not in str(result)


async def test_commit_subject_excludes_body(git_api):
    git_api[1]["commits"][0]["commit"]["message"] = "Subject\n\nPrivate body"
    result = await call(git_api, "pr", repo="project", number=1)
    assert result["pr"]["commits"][0]["subject"] == "Subject"


async def test_refs_must_match_exactly_and_shas_are_case_insensitive(git_api):
    bad = await call(git_api, "pr_create", repo="project", head="feature\n", title="x")
    assert bad["error"]["code"] == "invalid_arguments"
    from switchboard.git import sha

    assert sha("A" * 40) == "a" * 40


async def test_ci_wait_argument_validation(git_api):
    # Missing both number and ref
    res = await call(git_api, "ci_wait", repo="project")
    assert res["error"]["code"] == "invalid_arguments"

    # Passing both number and ref
    res = await call(git_api, "ci_wait", repo="project", number=1, ref="feature")
    assert res["error"]["code"] == "invalid_arguments"

    # Invalid ref format
    res = await call(git_api, "ci_wait", repo="project", ref="feature\n")
    assert res["error"]["code"] == "invalid_arguments"

    # Invalid timeout (< 30 or > 600)
    res = await call(git_api, "ci_wait", repo="project", number=1, timeout_s=10)
    assert res["error"]["code"] == "invalid_arguments"
    res = await call(git_api, "ci_wait", repo="project", number=1, timeout_s=1000)
    assert res["error"]["code"] == "invalid_arguments"


async def test_ci_wait_success_after_pending_rounds(git_api):
    core, state, _ = git_api
    current_time = 1000.0

    async def fake_sleep(seconds):
        nonlocal current_time
        current_time += seconds
        state["combined"]["state"] = "success"
        state["combined"]["statuses"] = [{"context": "ci", "status": "success"}]
        state["runs"] = [run(status="completed", conclusion="success")]

    core.git_sleep = fake_sleep
    core.git_clock = lambda: current_time

    state["runs"] = [run(status="in_progress", conclusion="")]
    state["combined"] = {
        "state": "pending",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "pending"}],
    }

    res = await call(git_api, "ci_wait", repo="project", number=1)
    assert res["status"] == "ok"
    assert res["state"] == "success"
    assert res["timed_out"] is False
    assert res["waited_s"] == 15
    assert res["sha"] == A
    assert len(res["checks"]) == 1
    assert len(res["runs"]) == 1


async def test_ci_wait_rides_out_transient_gitea_errors(git_api, monkeypatch):
    core, state, _ = git_api
    current_time = 1000.0
    failures = 2

    async def fake_sleep(seconds):
        nonlocal current_time
        current_time += seconds

    core.git_sleep = fake_sleep
    core.git_clock = lambda: current_time
    state["runs"] = [run(status="completed", conclusion="success")]
    state["combined"] = {
        "state": "success",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "success"}],
    }
    backend = core.backends.gitea
    request = backend.request

    async def flaky(path, **kwargs):
        nonlocal failures
        if path.endswith(f"/commits/{A}/status") and failures:
            failures -= 1
            raise CapabilityError("backend_down", "gitea: unreachable or timed out")
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", flaky)
    res = await call(git_api, "ci_wait", repo="project", number=1)
    assert res["status"] == "ok" and res["state"] == "success", res
    assert res["timed_out"] is False and res["waited_s"] == 30

    # Down for the whole wait with nothing seen: still reported as unavailable.
    failures = 10_000
    res = await call(git_api, "ci_wait", repo="project", number=1, timeout_s=30)
    assert res["outcome"] == "unavailable", res


async def test_ci_wait_failure(git_api):
    core, state, _ = git_api
    state["runs"] = [run(status="completed", conclusion="failure")]
    state["combined"] = {
        "state": "failure",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "failure"}],
    }
    res = await call(git_api, "ci_wait", repo="project", number=1)
    assert res["status"] == "ok"
    assert res["state"] == "failure"
    assert res["timed_out"] is False
    assert res["waited_s"] == 0
    assert res["sha"] == A


async def test_ci_wait_no_checks(git_api):
    core, state, _ = git_api
    state["runs"] = []
    state["combined"] = {
        "state": "pending",
        "total_count": 0,
        "statuses": [],
    }
    res = await call(git_api, "ci_wait", repo="project", number=1)
    assert res["status"] == "ok"
    assert res["state"] == "no_checks"
    assert res["timed_out"] is False
    assert res["waited_s"] == 0
    assert res["sha"] == A


async def test_ci_wait_timeout(git_api):
    core, state, _ = git_api
    current_time = 1000.0

    async def fake_sleep(seconds):
        nonlocal current_time
        current_time += seconds

    core.git_sleep = fake_sleep
    core.git_clock = lambda: current_time

    state["runs"] = [run(status="in_progress", conclusion="")]
    state["combined"] = {
        "state": "pending",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "pending"}],
    }

    res = await call(git_api, "ci_wait", repo="project", number=1, timeout_s=45)
    assert res["status"] == "ok"
    assert res["state"] == "pending"
    assert res["timed_out"] is True
    assert res["waited_s"] == 45
    assert res["sha"] == A


async def test_ci_wait_head_change(git_api):
    core, state, _ = git_api
    current_time = 1000.0

    async def fake_sleep(seconds):
        nonlocal current_time
        current_time += seconds
        state["pr"]["head"]["sha"] = C
        state["combined"]["state"] = "success"
        state["combined"]["statuses"] = [{"context": "ci", "status": "success"}]
        state["runs"] = [run(commit=C, status="completed", conclusion="success")]

    core.git_sleep = fake_sleep
    core.git_clock = lambda: current_time

    state["runs"] = [run(commit=A, status="in_progress", conclusion="")]
    state["combined"] = {
        "state": "pending",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "pending"}],
    }

    res = await call(git_api, "ci_wait", repo="project", number=1)
    assert res["status"] == "ok"
    assert res["sha"] == C
    assert res["state"] == "success"
    assert res["timed_out"] is False
    assert res["waited_s"] == 15


async def test_ci_wait_ref_branch_or_sha(git_api):
    core, state, _ = git_api
    state["runs"] = [run(status="completed", conclusion="success")]
    state["combined"] = {
        "state": "success",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "success"}],
    }
    # Branch name
    by_branch = await call(git_api, "ci_wait", repo="project", ref="feature")
    assert by_branch["status"] == "ok"
    assert by_branch["sha"] == A
    assert by_branch["state"] == "success"

    # Full commit SHA
    by_sha = await call(git_api, "ci_wait", repo="project", ref=A)
    assert by_sha["status"] == "ok"
    assert by_sha["sha"] == A
    assert by_sha["state"] == "success"


async def test_ci_wait_cancellation_propagates(git_api):
    core, state, _ = git_api

    async def cancel_sleep(seconds):
        raise asyncio.CancelledError()

    core.git_sleep = cancel_sleep
    state["runs"] = [run(status="in_progress", conclusion="")]
    state["combined"] = {
        "state": "pending",
        "total_count": 1,
        "statuses": [{"context": "ci", "status": "pending"}],
    }
    with pytest.raises(asyncio.CancelledError):
        await Git(core).ci_wait({"repo": "project", "number": 1})


async def land(api, pressure=None, monkeypatch=None, **args):
    """Run git_pr_land to completion with instant sleeps and return the job result."""
    core = api[0]
    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    core.git_sleep, core.git_clock = sleep, lambda: clock[0]
    if pressure is not None:
        from switchboard.domains import git as git_domain

        monkeypatch.setattr(git_domain.host_pressure, "sample", pressure)
    handle = await call(api, "pr_land", repo="project", number=1, **args)
    assert handle["outcome"] == "accepted", handle
    await asyncio.gather(*list(core.jobs.tasks.values()))
    job = core.jobs.get(handle["job_id"], "codex")
    assert job["status"] == "succeeded", job
    return job["result"]


@pytest.mark.parametrize("allowed", [True, False])
async def test_land_resumes_after_a_restart_only_while_authorized(git_api, monkeypatch, allowed):
    from switchboard.domains.git import resume_landings

    core, state, _ = git_api
    state["runs"] = []
    state["combined"] = {
        "state": "success",
        "total_count": 1,
        "statuses": [{"context": "tests", "status": "success", "description": "green"}],
    }

    async def sleep(seconds):
        pass

    core.git_sleep = sleep
    job_id = core.jobs.create("git_pr_land", "codex")["job_id"]
    args = {"repo": "project", "number": 1}
    core.jobs.update(job_id, "running", result={"resume": args})
    core.jobs.interrupted = [(job_id, "git_pr_land", "codex", args)]
    monkeypatch.setattr(core.policy, "allowed", lambda *_: allowed)
    resume_landings(core)
    await asyncio.gather(*list(core.jobs.tasks.values()))
    job = core.jobs.get(job_id, "codex")
    if allowed:
        assert job["status"] == "succeeded" and job["result"]["status"] == "merged"
    else:
        assert job["status"] == "failed" and not state.get("updates")


async def test_land_rebases_waits_and_merges(git_api):
    _, state, _ = git_api
    state["runs"] = []
    state["combined"] = {
        "state": "success",
        "total_count": 1,
        "statuses": [{"context": "tests", "status": "success", "description": "green"}],
    }
    result = await land(git_api)
    assert result["status"] == "merged" and result["merged_sha"] == B
    assert state["updates"] == 1
    # Plain reads are not steps; only retries are.
    assert [s["step"] for s in result["steps"]] == ["rebase", "ci", "merge", "merged"]


@pytest.mark.parametrize(
    ("call_name", "failing_read", "code"),
    [
        ("pr_read", 2, "backend_down"),  # The first PR read is job preflight.
        ("ci_read", 1, "backend_invalid"),
        ("ci_read", 2, "backend_down"),  # The second CI read is a poll.
    ],
)
async def test_land_retries_transient_reads(git_api, monkeypatch, call_name, failing_read, code):
    core, state, _ = git_api
    backend = core.backends.gitea
    request = backend.request
    failure_path = "/pulls/1" if call_name == "pr_read" else f"/commits/{A}/status"
    reads = 0
    if call_name == "ci_read" and failing_read == 2:
        state["runs"] = [run(status="in_progress", conclusion="")]

    async def flaky(path, **kwargs):
        nonlocal reads
        if path.endswith(failure_path):
            reads += 1
            if reads == failing_read:
                state["runs"] = [run()]
                raise CapabilityError(code, "gitea: transient failure")
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", flaky)
    result = await land(git_api)
    assert result["status"] == "merged" and result["merged_sha"] == B
    steps = result["steps"]
    retry = next(i for i, step in enumerate(steps) if step["step"] == "backend_retry")
    assert steps[retry]["detail"] == call_name
    assert not any(step["step"] in ("pr_read", "ci_read") for step in steps)


@pytest.mark.parametrize("code", ["backend_down", "backend_error"])
async def test_land_verifies_merge_after_error(git_api, monkeypatch, code):
    core, state, _ = git_api
    backend = core.backends.gitea
    request = backend.request
    failed_verification = False

    async def failed_response(path, **kwargs):
        nonlocal failed_verification
        if path.endswith("/merge"):
            await request(path, **kwargs)
            raise CapabilityError(code, "gitea: lost merge response")
        if path.endswith("/pulls/1") and state["pr"]["merged"] and not failed_verification:
            failed_verification = True
            raise CapabilityError("backend_down", "gitea: lost PR response")
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", failed_response)
    result = await land(git_api)
    assert result["status"] == "merged" and result["merged_sha"] == B
    assert [(s["step"], s["detail"]) for s in result["steps"][-4:]] == [
        ("ci", "success"),
        ("merge", ""),
        ("backend_retry", "pr_read"),
        ("merged_after_error", code),
    ]
    assert sum(c["path"].endswith("/merge") for c in writes(git_api)) == 1
    assert state["updates"] == 1


async def test_land_rebases_if_gitea_refuses_merge(git_api, monkeypatch):
    core, state, _ = git_api
    backend = core.backends.gitea
    request = backend.request
    refused = False

    async def refuse_once(path, **kwargs):
        nonlocal refused
        if path.endswith("/merge") and not refused:
            refused = True
            raise CapabilityError("backend_error", "gitea: HTTP 409")
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", refuse_once)
    result = await land(git_api)
    assert result["status"] == "merged" and state["updates"] == 2
    steps = [s["step"] for s in result["steps"]]
    first_merge = steps.index("merge")
    assert steps[first_merge : first_merge + 3] == ["merge", "merge_refused", "rebase"]


async def test_land_skips_rebase_when_head_contains_base(git_api):
    _, state, _ = git_api
    state["branch_sha"] = B
    state["pr"]["base"]["sha"] = C
    state["overrides"][f"/repos/example/project/compare/{A}...{B}"] = {"total_commits": 0}
    result = await land(git_api)
    assert result["status"] == "merged", result
    assert result["steps"][0]["step"] == "rebase_up_to_date"
    assert state.get("updates", 0) == 0


@pytest.mark.parametrize("change", [{"draft": True}, {"state": "closed"}])
@pytest.mark.parametrize("after_refusal", [False, True])
async def test_p1_7_never_updates_closed_or_draft_pull_requests(
    git_api,
    monkeypatch,
    change,
    after_refusal,
):
    core, state, _ = git_api
    state["overrides"][f"/repos/example/project/compare/{A}...{A}"] = {"total_commits": 0}
    if after_refusal:
        backend = core.backends.gitea
        request = backend.request

        async def refuse(path, **kwargs):
            if path.endswith("/merge"):
                state["pr"].update(change)
                raise gitea.GiteaHTTPError(409)
            return await request(path, **kwargs)

        monkeypatch.setattr(backend, "request", refuse)
    else:
        state["pr"].update(change)
        result = await call(git_api, "pr_land", repo="project", number=1)
        assert result["error"]["code"] == "git_merge_denied"
        assert not writes(git_api)
        return
    result = await land(git_api)
    assert result["status"] == "blocked"
    assert result["reason"] in {"PR is closed", "PR is a draft"}
    assert not writes(git_api)


async def test_p1_7_merge_refusal_forces_update_despite_up_to_date_compare(git_api, monkeypatch):
    core, state, calls = git_api
    backend = core.backends.gitea
    request = backend.request
    compare = f"/repos/example/project/compare/{A}...{A}"
    state["overrides"][compare] = {"total_commits": 0}

    async def refuse_until_updated(path, **kwargs):
        if path.endswith("/merge") and not state.get("updates"):
            raise gitea.GiteaHTTPError(405)
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", refuse_until_updated)
    result = await land(git_api)
    assert result["status"] == "merged"
    assert state["updates"] == 1
    assert sum(c["path"] == compare for c in calls) == 1


async def test_p2_3_next_page_stays_within_input_schema(git_api, monkeypatch):
    core, _, _ = git_api

    async def full_page(path, params):
        assert params["page"] == MAX_PR_PAGE
        return [pull()]

    monkeypatch.setattr(core.backends.gitea, "page", full_page)
    result = await call(
        git_api,
        "prs",
        repo="project",
        page=MAX_PR_PAGE,
        limit=1,
        include_ci=False,
    )
    assert result["truncated"] and len(result["prs"]) == 1
    assert "next_page" not in result


@pytest.mark.parametrize("status", [500, 503])
async def test_land_retries_transient_merge_after_readback(git_api, monkeypatch, status):
    core, _, calls = git_api
    backend = core.backends.gitea
    request = backend.request
    failed = False

    async def fail_once(path, **kwargs):
        nonlocal failed
        if path.endswith("/merge") and not failed:
            failed = True
            calls.append({"method": "POST", "path": path})
            from switchboard.gitea import GiteaHTTPError

            raise GiteaHTTPError(status)
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", fail_once)
    result = await land(git_api)
    assert result["status"] == "merged", result
    assert any(
        s["step"] == "backend_retry" and s["detail"] == f"merge: gitea: HTTP {status}"
        for s in result["steps"]
    )
    first, second = [i for i, c in enumerate(calls) if c["path"].endswith("/merge")]
    assert any(c["path"].endswith("/pulls/1") for c in calls[first + 1 : second])


async def test_repo_pr_pages_and_summary_skip_ci_and_detail_fanout(git_api):
    _, state, calls = git_api
    state["prs"] = [
        {
            **pull(number),
            "state": "closed",
            "merged": True,
            "body": "Closes #42\nFixes media#12\nResolves other/project#3",
        }
        for number in (3, 2, 1)
    ]
    args = {"repo": "project", "state": "closed", "limit": 2, "include_ci": False}
    first = await call(git_api, "prs", **args)
    second = await call(git_api, "prs", **args, page=first["next_page"])
    assert [p["number"] for p in first["prs"]] == [3, 2]
    assert [p["number"] for p in second["prs"]] == [1]
    assert second["prs"][0]["closing_refs"] == [
        "example/project#42",
        "example/media#12",
        "other/project#3",
    ]
    assert "next_page" not in second and not second["truncated"]
    assert all(c["path"].endswith("/pulls") for c in calls)
    calls.clear()
    detail = await call(git_api, "pr", repo="project", number=1, summary=True)
    assert detail["pr"]["body"] == "Review this" and "ci" not in detail["pr"]
    assert [c["path"] for c in calls] == ["/repos/example/project/pulls/1"]
    assert (await call(git_api, "prs", page=2))["error"]["code"] == "invalid_arguments"


@pytest.mark.parametrize(("call_name", "offset"), [("pr_read", 0), ("ci_read", 5)])
async def test_land_times_out_when_gitea_stays_down(git_api, monkeypatch, call_name, offset):
    core, _, _ = git_api
    backend = core.backends.gitea
    request = backend.request
    failure_path = "/pulls/1" if call_name == "pr_read" else f"/commits/{A}/status"
    preflight = True

    async def down(path, **kwargs):
        nonlocal preflight
        if path.endswith(failure_path):
            if call_name == "ci_read" or not preflight:
                raise CapabilityError("backend_down", "gitea: unreachable")
            preflight = False
        return await request(path, **kwargs)

    monkeypatch.setattr(backend, "request", down)
    result = await land(git_api, timeout_s=120)
    assert result["status"] == "timeout" and result["reason"] == f"gitea unreachable: {call_name}"
    retries = [s for s in result["steps"] if s["step"] == "backend_retry"]
    assert [(s["at_s"] - offset, s["detail"]) for s in retries] == [
        (seconds, call_name) for seconds in (0, 5, 15, 35, 65, 95)
    ]
    assert core.git_clock() == 120


async def test_land_keeps_progress_on_nonretryable_read_error(git_api):
    _, state, _ = git_api
    state["overrides"][f"/repos/example/project/commits/{A}/status"] = 404
    result = await land(git_api)
    assert (result["status"], result["reason"]) == ("blocked", "not_found")
    assert (result["steps"][-1]["step"], result["steps"][-1]["detail"]) == (
        "backend_error",
        "ci_read: not_found",
    )
    assert "backend_retry" not in [s["step"] for s in result["steps"]]


async def test_land_rebase_skipped_includes_gitea_error_message(git_api):
    _, state, _ = git_api
    state["overrides"]["/repos/example/project/pulls/1/update"] = 409
    result = await land(git_api)
    assert result["status"] == "merged"
    skipped = next(s for s in result["steps"] if s["step"] == "rebase_skipped")
    assert skipped["detail"] == "backend_error: gitea: HTTP 409"


@pytest.mark.parametrize("allow", [None, False, True])
async def test_land_no_checks_requires_explicit_option(git_api, allow):
    _, state, calls = git_api
    state["runs"] = []
    state["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    result = await land(git_api, **({} if allow is None else {"allow_no_checks": allow}))
    merges = [c for c in writes(git_api) if c["path"].endswith("/merge")]
    if allow:
        assert result["status"] == "merged"
        assert len(merges) == 1
        assert merges[0]["payload"]["head_commit_id"] == A
        assert any("/contents/" in c["path"] for c in calls)
    else:
        assert result["status"] == "blocked" and result["reason"] == "git_ci_denied"
        assert not merges
        assert not any("/contents/" in c["path"] for c in calls)


@pytest.mark.parametrize("directory", [".gitea/workflows", ".github/workflows"])
async def test_land_no_checks_still_refuses_base_pr_workflows(git_api, directory):
    _, state, _ = git_api
    state["runs"] = []
    state["combined"] = {"state": "pending", "total_count": 0, "statuses": []}
    state["workflows"] = {directory + "/ci.yml": "on: pull_request\n"}
    result = await land(git_api, allow_no_checks=True)
    assert result["status"] == "blocked" and result["reason"] == "git_ci_denied"
    assert not any(c["path"].endswith("/merge") for c in writes(git_api))


@pytest.mark.parametrize("state", ["pending", "failure", "unknown"])
async def test_land_no_checks_never_bypasses_existing_checks(git_api, state):
    git_api[1]["runs"] = []
    git_api[1]["combined"] = {
        "state": state,
        "total_count": 1,
        "statuses": [{"context": "tests", "status": state}],
    }
    result = await land(git_api, allow_no_checks=True, timeout_s=60, flake_retries=0)
    assert result["status"] in {"timeout", "ci_failed"}
    assert not any(c["path"].endswith("/merge") for c in writes(git_api))


@pytest.mark.parametrize("jobs_status", [None, 503])
async def test_land_reruns_a_failure_once_after_pressure_drops(git_api, monkeypatch, jobs_status):
    _, state, _ = git_api
    state["combined"] = {"state": "success", "total_count": 0, "statuses": None}
    state["runs"] = [run(conclusion="failure")]
    if jobs_status:
        state["overrides"]["/repos/example/project/actions/runs/10/jobs"] = jobs_status

    def fixed():
        state["runs"] = [run(conclusion="success")]

    state["on_rerun"] = fixed
    levels = iter(["critical", "critical", "ok"])

    async def pressure():
        return {"level": next(levels, "ok")}

    result = await land(git_api, pressure=pressure, monkeypatch=monkeypatch)
    assert result["status"] == "merged", result
    steps = [s["step"] for s in result["steps"]]
    assert steps.count("wait_pressure") == 2 and "rerun" in steps
    assert any(c["path"].endswith("/actions/runs/10/rerun-failed-jobs") for c in writes(git_api))


async def test_land_stops_when_retries_are_spent(git_api):
    _, state, _ = git_api
    state["combined"] = {"state": "success", "total_count": 0, "statuses": None}
    state["runs"] = [run(conclusion="failure")]
    result = await land(git_api, flake_retries=0)
    assert result["status"] == "ci_failed" and result["failed_runs"] == [10]
    assert not any(c["path"].endswith("/merge") for c in writes(git_api))


@pytest.mark.parametrize("failed_step", ["PR title convention", "Run tests"])
async def test_land_reports_failed_ci_and_only_skips_title_rerun(git_api, failed_step):
    _, state, calls = git_api
    state["combined"] = {
        "state": "failure",
        "total_count": 2,
        "statuses": [
            {"context": "Validate / validate", "status": "failure"},
            {"context": "Docs", "status": "success"},
        ],
    }
    state["runs"] = [
        {
            **run(conclusion="failure"),
            "event": "pull_request",
            "path": ".gitea/workflows/validate.yml@refs/pull/1/head",
        }
    ]
    state["jobs"] = [
        {
            "id": 7,
            "name": "validate",
            "conclusion": "failure",
            "steps": [
                {"name": "Checkout", "conclusion": "success"},
                {"name": failed_step, "conclusion": "failure"},
                {"name": "Post checkout", "conclusion": "success"},
            ],
        }
    ]

    result = await land(git_api)
    assert result["status"] == "ci_failed" and result["failed_runs"] == [10]
    assert result["failed_checks"] == ["Validate / validate"]
    assert result["failed_jobs"] == [
        {"run_id": 10, "job_id": 7, "name": "validate", "failed_steps": [failed_step]}
    ]
    reruns = [c for c in writes(git_api) if c["path"].endswith("/rerun-failed-jobs")]
    if failed_step == "PR title convention":
        assert "type(scope): summary" in result["reason"]
        assert not reruns
    else:
        assert len(reruns) == 1
    assert not any(c["path"].endswith(("/merge", "/logs")) for c in calls)


async def test_land_gives_up_on_an_unmergeable_pr(git_api):
    _, state, _ = git_api
    state["pr"]["mergeable"] = False
    result = await land(git_api)
    assert result["status"] == "blocked" and "3 rebases" in result["reason"]
    assert state["updates"] == 3


async def test_land_refuses_closed_or_draft_before_accepting(git_api):
    _, state, _ = git_api
    state["pr"]["draft"] = True
    result = await call(git_api, "pr_land", repo="project", number=1)
    assert result["error"]["code"] == "git_merge_denied"


async def test_rerun_defaults_to_whole_run_when_nothing_failed_and_flags_stale(git_api):
    _, state, _ = git_api
    result = await call(git_api, "ci_rerun", repo="project", run_id=10)
    assert result["failed_only"] is False and result["stale"] is False
    assert writes(git_api)[-1]["path"].endswith("/actions/runs/10/rerun")
    state["run10"] = run(conclusion="failure")
    state["branch_sha"] = C
    result = await call(git_api, "ci_rerun", repo="project", run_id=10)
    assert result["failed_only"] is True and result["stale"] is True
    assert writes(git_api)[-1]["path"].endswith("rerun-failed-jobs")


async def test_ci_runs_filters_by_event(git_api):
    _, state, calls = git_api
    state["runs"] = [run(), {**run(11), "event": "schedule"}]
    result = await call(git_api, "ci_runs", repo="project", event="schedule")
    assert [r["id"] for r in result["runs"]] == [11]
    assert any(c["query"].get("event") == "schedule" for c in calls)


async def test_ci_runs_finds_a_pr_branch_that_gitea_left_blank(git_api):
    _, state, calls = git_api
    state["runs"] = [{**run(), "event": "pull_request", "head_branch": ""}]
    result = await call(git_api, "ci_runs", repo="project", branch="feature")
    assert [r["id"] for r in result["runs"]] == [10]
    asked = [c["query"] for c in calls if c["path"].endswith("/actions/runs")]
    assert asked[0]["branch"] == "feature"
    assert asked[1]["head_sha"] == A and "branch" not in asked[1]


@pytest.mark.parametrize(
    "style,asked,expected",
    [
        ("fast-forward-only", None, "fast-forward-only"),
        ("fast-forward-only", "rebase", "rebase"),
        ("manually-merged", None, "merge"),
        (None, None, "merge"),
    ],
)
async def test_landing_uses_the_repository_merge_style(git_api, style, asked, expected):
    state = git_api[1]
    state["pr"]["base"]["repo"] = {
        **(state["pr"]["base"].get("repo") or {}),
        "default_merge_style": style,
    }
    result = await land(git_api, **({} if asked is None else {"method": asked}))
    assert result["status"] == "merged"
    merge = [c for c in writes(git_api) if c["path"].endswith("/merge")]
    assert merge[0]["payload"]["Do"] == expected


async def test_landing_names_the_styles_a_repository_allows(git_api):
    _, state, _ = git_api
    state["pr"]["base"]["repo"] = {
        **(state["pr"]["base"].get("repo") or {}),
        "default_merge_style": "fast-forward-only",
        "allow_merge_commits": False,
        "allow_squash_merge": False,
        "allow_rebase": False,
        "allow_fast_forward_only_merge": True,
    }
    for tool in ("pr_land", "pr_merge"):
        result = await call(git_api, tool, repo="project", number=1, method="rebase")
        assert result["error"]["code"] == "invalid_arguments"
        assert "allowed: fast-forward-only" in result["error"]["message"]
    assert not writes(git_api)
    assert (await land(git_api, method="fast-forward-only"))["status"] == "merged"


async def test_pr_update_edits_only_the_given_fields_of_an_open_pr(git_api):
    _, state, calls = git_api
    result = await call(git_api, "pr_update", repo="project", number=1, title="fix: clear title")
    assert result["pr"]["title"] == "fix: clear title"
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert [c["payload"] for c in patches] == [{"title": "fix: clear title"}]
    empty = await call(git_api, "pr_update", repo="project", number=1)
    assert empty["error"]["code"] == "invalid_arguments"
    state["pr"]["state"] = "closed"
    closed = await call(git_api, "pr_update", repo="project", number=1, body="late")
    assert closed["error"]["code"] == "git_update_denied"
    denied = await git_api[0].call(
        "dot", "git_pr_update", {"repo": "project", "number": 1, "title": "x"}
    )
    assert denied["error"]["code"] == "scope_denied"
    assert len([c for c in calls if c["method"] == "PATCH"]) == 1


async def test_short_shas_and_tags_resolve_to_the_full_commit(git_api):
    _, state, _ = git_api
    state["refs"] = {A[:12]: A, "v1.0.0": A}
    for ref in state["refs"]:
        waited = await call(git_api, "ci_wait", repo="project", ref=ref)
        assert waited["sha"] == A and waited["state"] == "success"
    tagged = await call(
        git_api, "tag_create", repo="project", tag="v1.2.3", target=A[:12], message="Release"
    )
    assert tagged["sha"] == A
    assert writes(git_api)[-1]["payload"]["target"] == A
