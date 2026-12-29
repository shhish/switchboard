"""Typed Git workflows: bounded reads and allowlisted, commit-pinned Gitea writes."""

import asyncio
import base64
import re
import time
from urllib.parse import quote

import yaml

from .client_timeout import CI_WAIT_DEFAULT_S
from .domains.common import sanitize_text
from .errors import CapabilityError
from .gitea import PAGE_SIZE, SLUG, GiteaHTTPError
from .localgit import LocalGit
from .services import redact_line

SHA = re.compile(r"[0-9a-fA-F]{40,64}")
REPO_BUDGET = 25
MAX_PR_PAGE = 1_000_000
WORKFLOW_BUDGET = 30
WORKFLOW_BYTES = 64 * 1024
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+([-.][0-9A-Za-z.]+)?"
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CLOSING_REF = re.compile(
    rf"\b(?:clos(?:e|es|ed)|fix(?:es|ed)?|resolv(?:e|es|ed))\s+"
    rf"(?:(?P<repo>(?:{SLUG}/)?{SLUG}))?#(?P<number>[1-9][0-9]{{0,9}})\b",
    re.IGNORECASE | re.ASCII,
)


class _LandReadTimeout(TimeoutError):
    pass


def invalid():
    raise CapabilityError("backend_invalid", "gitea: incomplete or invalid response")


def mapping(value):
    if not isinstance(value, dict):
        invalid()
    return value


def text(value, limit=300):
    return sanitize_text(value if isinstance(value, str) else "", limit)


def subject(value):
    return text(value.partition("\n")[0] if isinstance(value, str) else "", 300)


def sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        invalid()
    return value.lower()  # Gitea reports lowercase hex.


async def bounded_map(function, rows):
    semaphore = asyncio.Semaphore(6)

    async def one(row):
        async with semaphore:
            return await function(row)

    return await asyncio.gather(*(one(row) for row in rows))


MERGE_STYLES = {
    "merge": "allow_merge_commits",
    "squash": "allow_squash_merge",
    "rebase": "allow_rebase",
    "fast-forward-only": "allow_fast_forward_only_merge",
}


def merge_style(asked, data):
    """The style asked for if the repository allows it, else the repository's own default.
    A mirrored repository allows only fast-forwards: a merge commit would go public."""
    settings = data["base"].get("repo") or {}
    if asked is None:
        style = settings.get("default_merge_style")
        return style if style in MERGE_STYLES else "merge"
    if settings.get(MERGE_STYLES[asked]) is False:
        allowed = [name for name, flag in MERGE_STYLES.items() if settings.get(flag) is True]
        raise CapabilityError(
            "invalid_arguments",
            f"This repository does not allow method {asked}; "
            f"allowed: {', '.join(allowed) or 'none'}. Leave method out for its default",
        )
    return asked


class Git:
    sleep = staticmethod(asyncio.sleep)
    clock = staticmethod(time.monotonic)

    def __init__(self, core, *, sleep=None, clock=None):
        self.core = core
        self.api = core.backends.gitea
        self.sleep = sleep or getattr(core, "git_sleep", None) or self.sleep
        self.clock = clock or getattr(core, "git_clock", None) or self.clock

    def repo(self, value):
        owner = self.core.config.backends["gitea"]["owner"]
        if not isinstance(value, str):
            raise CapabilityError("invalid_arguments", "Invalid repository name")
        full = value if "/" in value else owner + "/" + value
        parts = full.split("/")
        if len(parts) != 2 or parts[0] != owner or not all(re.fullmatch(SLUG, p) for p in parts):
            raise CapabilityError(
                "invalid_arguments", "Repository must belong to the configured Gitea owner"
            )
        return full

    def path(self, repo):
        return "/repos/" + "/".join(quote(p, safe="") for p in repo.split("/"))

    async def info(self, repo):
        return mapping(await self.api.request(self.path(repo)))

    def require_write(self, repo):
        self.core.policy.require_git_repo(repo)

    async def repositories(self, query=None):
        rows, truncated = await self.api.pages(
            "/repos/search",
            key="data",
            params={"q": query or "", "private": "true", "sort": "updated", "order": "desc"},
        )
        owner = self.core.config.backends["gitea"]["owner"]
        result = []
        for row in rows:
            full = row.get("full_name", "")
            if isinstance(full, str) and full.startswith(owner + "/"):
                self.repo(full)
                result.append(row)
        return result, truncated

    async def branch_sha(self, repo, branch):
        data = mapping(
            await self.api.request(self.path(repo) + "/branches/" + quote(branch, safe=""))
        )
        return sha(mapping(data.get("commit")).get("id"))

    async def commit_sha(self, repo, ref):
        """The full commit SHA for a branch, a tag, or a full or shortened SHA."""
        if SHA.fullmatch(ref):
            return ref.lower()
        try:
            return await self.branch_sha(repo, ref)
        except CapabilityError as exc:
            if exc.code != "not_found":
                raise
        data = mapping(
            await self.api.request(
                self.path(repo) + "/git/commits/" + quote(ref, safe=""),
                params={"stat": "false", "files": "false", "verification": "false"},
            )
        )
        return sha(data.get("sha"))

    async def runs(self, repo, params=None, cap=200):
        return await self.api.pages(
            self.path(repo) + "/actions/runs", params=params, key="workflow_runs", cap=cap
        )

    def run_row(self, row):
        if type(row.get("id")) is not int or row["id"] < 1:
            invalid()
        return {
            "id": row["id"],
            "name": text(row.get("name")),
            "status": text(row.get("status"), 40),
            "conclusion": text(row.get("conclusion"), 40),
            "head_branch": text(row.get("head_branch"), 256),
            "head_sha": sha(row.get("head_sha")),
            "event": text(row.get("event"), 80),
            "path": text(row.get("path"), 300),
        }

    async def ci(self, repo, commit):
        commit = sha(commit)
        data = mapping(
            await self.api.request(
                self.path(repo) + "/commits/" + commit + "/status", params={"page": 1, "limit": 50}
            )
        )
        if data.get("sha") != commit:
            invalid()
        statuses = data.get("statuses")
        count = data.get("total_count")
        if statuses is None and count == 0:
            statuses = []  # Gitea sends null, not [], for a commit with no statuses.
        if not isinstance(statuses, list) or type(count) is not int or count < 0:
            invalid()
        checks = []
        for item in statuses[:50]:
            item = mapping(item)
            checks.append(
                {
                    "name": text(item.get("context")),
                    "state": text(item.get("status"), 40),
                    "description": text(item.get("description")),
                }
            )
        runs, truncated = await self.runs(repo, {"head_sha": commit})
        # Keep the latest attempt for each workflow/event on this exact commit.
        current = [self.run_row(row) for row in runs if row.get("head_sha") == commit]
        latest = {}
        for run in sorted(current, key=lambda r: r["id"], reverse=True):
            key = (run["path"] or str(run["id"]), run["event"])
            latest.setdefault(key, run)
        current = list(latest.values())
        incomplete = truncated or count != len(statuses) or count > len(checks)
        states = [check["state"] for check in checks]
        states += [
            "success"
            if r["status"] == "completed" and r["conclusion"] == "success"
            else "skipped"
            if r["status"] == "completed" and r["conclusion"] == "skipped"
            else "pending"
            if r["status"] != "completed"
            else "failure"
            for r in current
        ]
        # A skipped duplicate (e.g. the push run beside a pull_request run) says
        # nothing about the commit. It cannot pass on its own, though: a commit
        # whose only checks were skipped stays unknown.
        all_skipped = bool(states) and all(s == "skipped" for s in states)
        states = [s for s in states if s != "skipped"]
        # Both the combined status and each visible check must agree. Unknown or
        # incomplete data can never authorize a write or the no-checks exception.
        combined_state = data.get("state")
        if not isinstance(combined_state, str):
            invalid()
        if count or combined_state not in {"pending", "success"}:
            states.append(combined_state)
        if incomplete or all_skipped:
            state = "unknown"
        elif not states:
            state = "no_checks"
        elif any(s in {"failure", "error"} for s in states):
            state = "failure"
        elif all(s == "success" for s in states):
            state = "success"
        elif all(s in {"success", "pending", "running", "queued"} for s in states):
            state = "pending"
        else:
            state = "unknown"
        return {
            "sha": commit,
            "state": state,
            "checks": checks,
            "runs": current,
            "truncated": incomplete,
        }

    def gate(self, ci, allow_no_checks=False):
        if ci["state"] != "success" and not (allow_no_checks and ci["state"] == "no_checks"):
            raise CapabilityError(
                "git_ci_denied",
                "CI must succeed for the exact commit; absent, incomplete or pending checks "
                "do not pass",
            )

    async def has_pr_workflows(self, repo, base):
        """Inspect base-branch workflows; incomplete or invalid files fail closed."""
        if not isinstance(base, str) or not base:
            invalid()
        remaining = WORKFLOW_BUDGET
        for directory in (".gitea/workflows", ".github/workflows"):
            path = self.path(repo) + "/contents/" + directory
            rows = await self.api.request(path, params={"ref": base}, missing=True)
            if rows is None:
                continue
            if not isinstance(rows, list):
                invalid()
            for row in rows:
                row = mapping(row)
                name = row.get("name")
                if not isinstance(name, str) or "/" in name or "\\" in name:
                    invalid()
                if not name.lower().endswith((".yml", ".yaml")):
                    continue
                if row.get("type") != "file" or remaining == 0:
                    return True
                remaining -= 1
                size = row.get("size")
                if type(size) is not int or not 0 <= size <= WORKFLOW_BYTES:
                    return True
                file = mapping(
                    await self.api.request(path + "/" + quote(name, safe=""), params={"ref": base})
                )
                content = file.get("content")
                if (
                    file.get("encoding") != "base64"
                    or not isinstance(content, str)
                    or len(content) > 2 * WORKFLOW_BYTES
                ):
                    return True
                try:
                    raw = base64.b64decode("".join(content.split()), validate=True)
                    if len(raw) > WORKFLOW_BYTES:
                        return True
                    workflow = yaml.safe_load(raw)
                except (ValueError, yaml.YAMLError, UnicodeError, RecursionError):
                    return True
                if not isinstance(workflow, dict):
                    return True
                # PyYAML's YAML 1.1 resolver treats an unquoted `on` as True.
                for key in ("on", True):
                    if key not in workflow:
                        continue
                    events = workflow[key]
                    if not isinstance(events, (str, list, dict)):
                        return True
                    triggers = [events] if isinstance(events, str) else events
                    if "pull_request" in triggers or "pull_request_target" in triggers:
                        return True
        return False

    def pr_row(self, repo, data):
        data = mapping(data)
        head, base = mapping(data.get("head")), mapping(data.get("base"))
        if type(data.get("number")) is not int or data["number"] < 1:
            invalid()
        return {
            "repo": repo,
            "number": data["number"],
            "title": text(data.get("title"), 200),
            "author": text(mapping(data.get("user", {})).get("login"), 100),
            "head": text(head.get("ref"), 256),
            "base": text(base.get("ref"), 256),
            "head_sha": sha(head.get("sha")),
            "draft": data.get("draft") is True,
            "mergeable": data.get("mergeable") is True,
            "merged": data.get("merged") is True,
            "state": text(data.get("state"), 20),
            "updated": text(data.get("updated_at"), 80),
        }

    async def repos(self, args):
        rows, truncated = await self.repositories(args.get("query"))
        limit = args.get("limit", 25)
        if len(rows) > limit:  # CI lookups cost three requests per repo
            rows, truncated = rows[:limit], True

        async def one(data):
            repo = self.repo(data["full_name"])
            branch = data.get("default_branch")
            if not isinstance(branch, str) or not branch:
                invalid()
            try:
                ci = await self.ci(repo, await self.branch_sha(repo, branch))
                state = ci["state"]
            except CapabilityError as exc:
                if exc.code != "not_found":
                    raise
                state = "unknown"  # An empty repository has no default-branch commit.
            count = data.get("open_pr_counter", 0)
            if type(count) is not int or count < 0:
                invalid()
            return {
                "repo": repo,
                "default_branch": text(branch, 256),
                "open_prs": count,
                "updated": text(data.get("updated_at"), 80),
                "ci_state": state,
            }

        return {
            "status": "ok",
            "repos": await bounded_map(one, rows),
            "limit": limit,
            "truncated": truncated,
        }

    async def prs(self, args):
        limit = args.get("limit", 20)
        params = {"state": args.get("state", "open"), "sort": "recentupdate"}

        def list_row(repo, data):
            row = self.pr_row(repo, data)
            body = data.get("body")
            refs = (
                (
                    f"{self.repo(match['repo']) if match['repo'] else repo}#{match['number']}"
                    if not match["repo"] or "/" not in match["repo"]
                    else f"{match['repo']}#{match['number']}"
                )
                for match in CLOSING_REF.finditer(body if isinstance(body, str) else "")
            )
            row["closing_refs"] = list(dict.fromkeys(refs))[:50]
            return row

        next_page = None
        if "repo" in args:
            repo = self.repo(args["repo"])
            path = self.path(repo) + "/pulls"
            page = args.get("page", 1)
            params["limit"] = min(limit, PAGE_SIZE)
            data = await self.api.page(path, {**params, "page": page})
            truncated = len(data) > limit or (
                len(data) == limit
                and (
                    page == MAX_PR_PAGE
                    or bool(await self.api.page(path, {**params, "page": page + 1}))
                )
            )
            rows = [list_row(repo, row) for row in data[:limit]]
            if truncated and page < MAX_PR_PAGE:
                next_page = page + 1
        else:
            if "page" in args:
                raise CapabilityError("invalid_arguments", "Paging requires a repository")
            repos, truncated = await self.repositories()
            if args.get("state", "open") == "open":
                # Repo search reports open PR counts, so skip repos with none.
                repos = [r for r in repos if r.get("open_pr_counter")]
            if len(repos) > REPO_BUDGET:  # newest-updated first; bound backend fan-out
                repos, truncated = repos[:REPO_BUDGET], True

            async def one(data):
                repo = self.repo(data["full_name"])
                rows, cut = await self.api.pages(
                    self.path(repo) + "/pulls", params=params, cap=limit + 1
                )
                return [list_row(repo, row) for row in rows], cut

            batches = await bounded_map(one, repos)
            rows = [row for batch, _ in batches for row in batch]
            rows.sort(key=lambda row: row["updated"], reverse=True)
            truncated = truncated or any(cut for _, cut in batches) or len(rows) > limit

        async def with_ci(row):
            try:
                row["ci_state"] = (await self.ci(row["repo"], row["head_sha"]))["state"]
            except CapabilityError:
                row["ci_state"] = "unknown"
            return row

        result = {
            "status": "ok",
            "prs": await bounded_map(with_ci, rows[:limit])
            if args.get("include_ci", True)
            else rows[:limit],
            "limit": limit,
            "truncated": truncated,
        }
        if next_page is not None:
            result["next_page"] = next_page
        return result

    async def pr(self, args):
        repo = self.repo(args["repo"])
        path = self.path(repo) + f"/pulls/{args['number']}"
        data = mapping(await self.api.request(path))
        row = self.pr_row(repo, data)
        body = data.get("body") or ""
        row["body"] = text(body, 6000)
        if args.get("summary", False):
            return {"status": "ok", "pr": row, "truncated": len(body) > 6000}
        (files, fcut), (commits, ccut), (reviews, rcut), ci = await asyncio.gather(
            self.api.pages(path + "/files", cap=100),
            self.api.pages(path + "/commits", cap=100),
            self.api.pages(path + "/reviews", cap=100),
            self.ci(repo, row["head_sha"]),
        )
        row.update(
            files=[
                {
                    "path": text(f.get("filename"), 1024),
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                }
                for f in files
            ],
            commits=[
                {
                    "sha": sha(c.get("sha"))[:12],
                    "subject": subject(mapping(c.get("commit")).get("message")),
                }
                for c in commits
            ],
            reviews=[
                {
                    "author": text(mapping(r.get("user", {})).get("login"), 100),
                    "state": text(r.get("state"), 40),
                }
                for r in reviews
            ],
            ci=ci,
        )
        return {
            "status": "ok",
            "pr": row,
            "truncated": fcut or ccut or rcut or row["ci"]["truncated"] or len(body) > 6000,
        }

    async def ci_runs(self, args):
        repo = self.repo(args["repo"])
        limit = args.get("limit", 20)
        params = {
            key: args[key] for key in ("branch", "status", "event", "head_sha") if key in args
        }
        rows, truncated = await self.runs(repo, params, cap=limit + 1)
        if not rows and "branch" in params and "head_sha" not in params:
            # Gitea leaves the branch empty on pull request runs, so ask by commit.
            params["head_sha"] = await self.branch_sha(repo, params.pop("branch"))
            rows, truncated = await self.runs(repo, params, cap=limit + 1)

        async def one(data):
            run = self.run_row(data)
            jobs, cut = await self.api.pages(
                self.path(repo) + f"/actions/runs/{run['id']}/jobs", key="jobs", cap=100
            )
            run["jobs"] = [
                {
                    "id": j.get("id"),
                    "name": text(j.get("name")),
                    "status": text(j.get("status"), 40),
                    "conclusion": text(j.get("conclusion"), 40),
                }
                for j in jobs
            ]
            run["truncated"] = cut
            return run

        runs = await bounded_map(one, rows[:limit])
        return {
            "status": "ok",
            "runs": runs,
            "limit": limit,
            "truncated": truncated or len(rows) > limit or any(run["truncated"] for run in runs),
        }

    async def failed_jobs(self, repo, run_id, timeout_s):
        # Diagnostics are best effort. Unavailable job metadata must not change the CI result.
        try:
            async with asyncio.timeout(timeout_s):
                jobs, _ = await self.api.pages(
                    self.path(repo) + f"/actions/runs/{run_id}/jobs", key="jobs", cap=20
                )
        except (CapabilityError, TimeoutError):
            return []
        failures = []
        for job in jobs:
            job_id = job.get("id")
            if job.get("conclusion") != "failure" or type(job_id) is not int or job_id < 1:
                continue
            steps = job.get("steps")
            failures.append(
                {
                    "run_id": run_id,
                    "job_id": job_id,
                    "name": redact_line(text(job.get("name"))),
                    "failed_steps": [
                        redact_line(text(step.get("name")))
                        for step in (steps if isinstance(steps, list) else [])
                        if isinstance(step, dict) and step.get("conclusion") == "failure"
                    ][:10],
                }
            )
        return failures

    async def land_ci_failure(self, repo, ci, budget):
        failed = [run for run in ci["runs"] if run["conclusion"] == "failure"][:10]
        failures = []
        if budget > 0:
            jobs = await asyncio.gather(
                *(self.failed_jobs(repo, run["id"], budget) for run in failed[:5])
            )
            failures = [job for run_jobs in jobs for job in run_jobs]
        details = {
            "sha": ci["sha"],
            "failed_runs": [run["id"] for run in failed],
            "failed_checks": [
                redact_line(check["name"])
                for check in ci["checks"]
                if check["state"] in ("failure", "error")
            ][:10],
            "failed_jobs": failures[:10],
        }
        title_runs = {
            run["id"]
            for run in failed
            if run["event"] == "pull_request"
            and run["path"].partition("@")[0] == ".gitea/workflows/validate.yml"
        }
        if any(
            job["run_id"] in title_runs and "PR title convention" in job["failed_steps"]
            for job in failures
        ):
            details["reason"] = (
                "PR title convention failed. Use type(scope): summary "
                "and wait for CI on the edited PR."
            )
        return details

    async def ci_log(self, args):
        repo = self.repo(args["repo"])
        data = await self.api.request(
            self.path(repo) + f"/actions/jobs/{args['job_id']}/logs", text=True
        )
        # Match only redacted, control-stripped data: filters cannot expose whether
        # a secret occurred, and terminal escapes cannot conceal credentials.
        raw = data.splitlines()
        tail = raw[-1600:]
        lines = [redact_line(ANSI.sub("", line)) for line in tail]
        needle = args.get("contains", "").casefold()
        matches = [line for line in lines if needle in line.casefold()]
        limit = args.get("lines", 100)
        return {
            "status": "ok",
            "repo": repo,
            "job_id": args["job_id"],
            "lines": matches[-limit:],
            "matched": len(matches),
            "truncated": len(raw) > 1600
            or len(matches) > limit
            or any(len(line) > 500 for line in tail),
        }

    async def ci_wait(self, args):
        from .domains.common import require_one

        require_one(args, "number", "ref")
        repo = self.repo(args["repo"])
        timeout_s = args.get("timeout_s", CI_WAIT_DEFAULT_S)
        start_time = self.clock()
        deadline = start_time + timeout_s

        terminal_states = {"success", "failure", "no_checks"}

        async def resolve_head():
            if "number" in args:
                path = self.path(repo) + f"/pulls/{args['number']}"
                data = mapping(await self.api.request(path))
                row = self.pr_row(repo, data)
                return row["head_sha"]
            return await self.commit_sha(repo, args["ref"])

        async def read():
            return await self.ci(repo, await resolve_head())

        # A slow runs listing or a stalled Gitea request is not "Gitea is down": keep
        # polling until the deadline and report the last state seen (or time out).
        ci_info = None
        while True:
            try:
                ci_info = await read()
            except CapabilityError as exc:
                if exc.code not in ("backend_down", "backend_invalid"):
                    raise
                if self.clock() >= deadline:
                    if ci_info is None:
                        raise
                    break
            if ci_info is not None and ci_info["state"] in terminal_states:
                break
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            await self.sleep(min(15, remaining))

        waited_s = int(round(self.clock() - start_time))
        timed_out = ci_info["state"] not in terminal_states

        return {
            "status": "ok",
            "repo": repo,
            "sha": ci_info["sha"],
            "state": ci_info["state"],
            "checks": ci_info["checks"],
            "runs": ci_info["runs"],
            "truncated": ci_info["truncated"],
            "waited_s": waited_s,
            "timed_out": timed_out,
        }

    async def local_status(self, args):
        repo = args.get("repo")
        if repo is not None:
            if "/" in repo:
                repo = self.repo(repo).split("/")[1]
            if not re.fullmatch(SLUG, repo):
                raise CapabilityError("invalid_arguments", "Invalid local repository name")
        return await LocalGit(self.core.config).status(repo)

    async def pr_create(self, args):
        repo = self.repo(args["repo"])
        self.require_write(repo)
        base = args.get("base") or mapping(await self.info(repo)).get("default_branch")
        if not isinstance(base, str) or not base:
            invalid()
        path = self.path(repo) + "/pulls"
        try:
            data = await self.api.request(
                path,
                payload={
                    "head": args["head"],
                    "base": base,
                    "title": args["title"],
                    "body": args.get("body", ""),
                },
            )
        except CapabilityError as exc:
            # A slow Gitea often opened it before we stopped waiting; 409 says it exists.
            if exc.code != "backend_down" and getattr(exc, "status", None) != 409:
                raise
            for data in await self.api.page(path, {"state": "open", "limit": PAGE_SIZE}):
                row = self.pr_row(repo, data)
                if (row["head"], row["base"]) == (args["head"], base):
                    return {"status": "done", "pr": row, "existing": True}
            raise
        return {"status": "done", "pr": self.pr_row(repo, data), "existing": False}

    async def pr_comment(self, args):
        repo = self.repo(args["repo"])
        self.require_write(repo)
        self.pr_row(repo, await self.api.request(self.path(repo) + f"/pulls/{args['number']}"))
        data = mapping(
            await self.api.request(
                self.path(repo) + f"/issues/{args['number']}/comments",
                payload={"body": args["body"]},
            )
        )
        if type(data.get("id")) is not int:
            invalid()
        return {"status": "done", "repo": repo, "number": args["number"], "comment_id": data["id"]}

    async def pr_update(self, args):
        changes = {key: args[key] for key in ("title", "body") if key in args}
        if not changes:
            raise CapabilityError("invalid_arguments", "Give a title, a body or both")
        repo = self.repo(args["repo"])
        self.require_write(repo)
        path = self.path(repo) + f"/pulls/{args['number']}"
        if self.pr_row(repo, await self.api.request(path))["state"] != "open":
            raise CapabilityError("git_update_denied", "PR must be open")
        data = await self.api.request(path, method="PATCH", payload=changes)
        return {"status": "done", "pr": self.pr_row(repo, data)}

    async def pr_merge(self, args, *, expected_head=None):
        repo = self.repo(args["repo"])
        self.require_write(repo)
        path = self.path(repo) + f"/pulls/{args['number']}"
        data = mapping(await self.api.request(path))
        row = self.pr_row(repo, data)
        if expected_head is not None and row["head_sha"] != expected_head:
            raise CapabilityError("git_head_changed", "PR head changed while landing")
        if (
            row["state"] != "open"
            or data.get("draft") is not False
            or row["merged"]
            or not row["mergeable"]
        ):
            raise CapabilityError("git_merge_denied", "PR must be open, not draft, and mergeable")
        ci = await self.ci(repo, row["head_sha"])
        allow_no_checks = args.get("allow_no_checks", False)
        self.gate(ci, allow_no_checks)
        if (
            ci["state"] == "no_checks"
            and allow_no_checks
            and await self.has_pr_workflows(repo, data["base"].get("ref"))
        ):
            raise CapabilityError(
                "git_ci_denied",
                "This repository runs CI on pull requests; wait for its checks instead of "
                "allow_no_checks",
            )
        method = merge_style(args.get("method"), data)
        await self.api.request(
            path + "/merge",
            payload={
                "Do": method,
                "delete_branch_after_merge": args.get("delete_branch", True),
                "head_commit_id": row["head_sha"],
            },
        )
        merged = mapping(await self.api.request(path))
        merged_sha = merged.get("merge_commit_sha")
        if (
            merged.get("merged") is not True
            or not isinstance(merged_sha, str)
            or not SHA.fullmatch(merged_sha)
        ):
            raise CapabilityError(
                "backend_ambiguous",
                "Merge accepted but merged commit not verified; inspect git_pr before retrying",
            )
        return {"status": "done", "repo": repo, "number": args["number"], "merged_sha": merged_sha}

    async def ci_rerun(self, args):
        repo = self.repo(args["repo"])
        self.require_write(repo)
        path = self.path(repo) + f"/actions/runs/{args['run_id']}"
        run = mapping(await self.api.request(path))
        conclusion = run.get("conclusion")
        # Gitea refuses rerun-failed-jobs on a run with no failed jobs: re-run the
        # whole run then, unless the caller explicitly asked for failed jobs only.
        failed_only = args.get("failed_only", conclusion in ("failure", "cancelled"))
        await self.api.request(
            path + ("/rerun-failed-jobs" if failed_only else "/rerun"), payload={}
        )
        result = {
            "status": "requested",
            "repo": repo,
            "run_id": args["run_id"],
            "failed_only": failed_only,
            "stale": False,
        }
        # A re-run replays the run's original commit; say so when the branch moved on.
        branch, head = run.get("head_branch"), run.get("head_sha")
        if run.get("event") in ("push", "schedule") and isinstance(branch, str) and branch:
            try:
                current = await self.branch_sha(repo, branch)
            except CapabilityError:
                current = None
            if current and isinstance(head, str) and current != head.lower():
                result["stale"] = True
        return result

    async def pr_land(self, args):
        """Validate before accepting the job; the job itself never raises."""
        repo = self.repo(args["repo"])
        self.require_write(repo)
        data = mapping(await self.api.request(self.path(repo) + f"/pulls/{args['number']}"))
        row = self.pr_row(repo, data)
        if row["state"] != "open" or row["draft"] or row["merged"]:
            raise CapabilityError("git_merge_denied", "PR must be open and not a draft")
        merge_style(args.get("method"), data)
        return repo

    async def land(self, args, *, pressure=None, progress=None):
        """Rebase, wait for CI, re-run a failure when the host was overloaded, merge."""
        repo = self.repo(args["repo"])
        number = args["number"]
        path = self.path(repo) + f"/pulls/{number}"
        started = self.clock()
        deadline = started + args.get("timeout_s", 1800)
        steps = []

        def step(kind, detail=""):
            steps.append(
                {"at_s": int(round(self.clock() - started)), "step": kind, "detail": detail}
            )
            del steps[:-40]
            if progress:
                progress(kind)

        def done(status, **extra):
            return {"status": status, "repo": repo, "number": number, "steps": steps, **extra}

        def transient(exc):
            return exc.code == "backend_down" or (
                isinstance(exc, GiteaHTTPError) and 500 <= exc.status < 600
            )

        def failure(exc):
            return str(exc) if isinstance(exc, GiteaHTTPError) else exc.code

        async def read_with_retry(call, read, *args):
            delay = 5
            while (remaining := deadline - self.clock()) > 0:
                # Only retries are recorded: a step per poll would push the rebase and
                # rerun steps out of the 40-step window during a long CI wait.
                try:
                    async with asyncio.timeout(remaining):
                        return await read(*args)
                except TimeoutError:
                    break
                except CapabilityError as exc:
                    if not transient(exc) and exc.code != "backend_invalid":
                        step("backend_error", f"{call}: {failure(exc)}")
                        raise
                    step(
                        "backend_retry",
                        f"{call}: {failure(exc)}" if isinstance(exc, GiteaHTTPError) else call,
                    )
                remaining = deadline - self.clock()
                if remaining > 0:
                    await self.sleep(min(delay, remaining))
                    delay = min(delay * 2, 30)
            raise _LandReadTimeout(f"gitea unreachable: {call}")

        async def read_pr():
            data = mapping(await self.api.request(path))
            return data, self.pr_row(repo, data)

        def closed_or_draft(row):
            if row["state"] != "open":
                return "PR is closed"
            if row["draft"]:
                return "PR is a draft"
            return None

        async def rebase(row, *, force=False):
            if not force and row["mergeable"]:
                # Count commits that are on the base and missing from the PR head.
                # Gitea 28 returns HTTP 500 when asked to rebase an up-to-date head.
                try:
                    base = await self.branch_sha(repo, row["base"])
                    comparison = await self.api.request(
                        f"{self.path(repo)}/compare/{row['head_sha']}...{base}",
                        params={"limit": 1},
                    )
                    count = mapping(comparison).get("total_commits")
                    if type(count) is int and count == 0:
                        step("rebase_up_to_date")
                        return
                except CapabilityError:
                    pass  # A fork head may be unavailable to the compare API.
            step("rebase")
            try:
                await self.api.request(path + "/update", method="POST", params={"style": "rebase"})
            except CapabilityError as exc:
                # Up to date already, or a real conflict: the merge check below decides.
                step("rebase_skipped", text(f"{exc.code}: {exc}", 120))
            await self.sleep(5)

        async def load_level():
            if pressure is None:
                return None
            try:
                return (await pressure()).get("level")
            except Exception:
                return None

        retries = args.get("flake_retries", 1)
        rebases = 0
        try:
            while True:
                data, row = await read_with_retry("pr_read", read_pr)
                if row["merged"]:
                    return done("merged", merged_sha=text(data.get("merge_commit_sha"), 64))
                if reason := closed_or_draft(row):
                    return done("blocked", reason=reason)
                if rebases == 0 or not row["mergeable"]:
                    if rebases >= 3:
                        return done("blocked", reason="still not mergeable after 3 rebases")
                    rebases += 1
                    async with asyncio.timeout(max(0, deadline - self.clock())):
                        await rebase(row)
                    continue
                head_sha = row["head_sha"]
                ci = await read_with_retry("ci_read", self.ci, repo, head_sha)
                while ci["state"] in ("pending", "unknown"):
                    await self.sleep(min(20, max(0, deadline - self.clock())))
                    if self.clock() >= deadline:
                        return done("timeout", reason="CI did not finish", sha=head_sha)
                    ci = await read_with_retry("ci_read", self.ci, repo, head_sha)
                step("ci", ci["state"])
                if ci["state"] == "failure":
                    details = await self.land_ci_failure(repo, ci, min(5, deadline - self.clock()))
                    failed = details["failed_runs"]
                    if (
                        retries <= 0
                        or not failed
                        or "reason" in details
                        or self.clock() >= deadline
                    ):
                        return done("ci_failed", **details)
                    # Only spend a retry once the Mac is no longer critical: load flakes repeat.
                    while await load_level() == "critical":
                        if self.clock() >= deadline:
                            return done("timeout", reason="host pressure stayed critical")
                        step("wait_pressure")
                        await self.sleep(30)
                    retries -= 1
                    for run_id in failed[:5]:
                        step("rerun", str(run_id))
                        await self.api.request(
                            self.path(repo) + f"/actions/runs/{run_id}/rerun-failed-jobs",
                            payload={},
                        )
                    await self.sleep(20)
                    continue
                step("merge")
                merge_args = {
                    "repo": repo,
                    "number": number,
                    "method": args.get("method"),
                    "delete_branch": args.get("delete_branch", True),
                    "allow_no_checks": args.get("allow_no_checks", False),
                }
                delay = 5
                while (remaining := deadline - self.clock()) > 0:
                    try:
                        async with asyncio.timeout(remaining):
                            merged = await self.pr_merge(merge_args, expected_head=head_sha)
                    except CapabilityError as exc:
                        # A failed receipt can follow a successful merge. Read before any retry.
                        data, row = await read_with_retry("pr_read", read_pr)
                        if row["merged"]:
                            merged_sha = text(data.get("merge_commit_sha"), 64)
                            step("merged_after_error", failure(exc))
                            return done("merged", merged_sha=merged_sha)
                        if reason := closed_or_draft(row):
                            return done("blocked", reason=reason)
                        if row["head_sha"] != head_sha:
                            step("head_changed")
                            break  # Wait for CI on the new exact head in the outer loop.
                        if transient(exc):
                            step("backend_retry", f"merge: {failure(exc)}")
                            await self.sleep(min(delay, max(0, deadline - self.clock())))
                            delay = min(delay * 2, 30)
                            if self.clock() >= deadline:
                                return done("timeout", reason=f"merge: {failure(exc)}")
                            continue
                        if exc.code in ("git_merge_denied", "backend_error") and rebases < 3:
                            step("merge_refused", failure(exc))
                            rebases += 1
                            async with asyncio.timeout(max(0, deadline - self.clock())):
                                await rebase(row, force=True)
                            break
                        return done("blocked", reason=failure(exc))
                    step("merged", merged["merged_sha"])
                    return done("merged", merged_sha=merged["merged_sha"])
                else:
                    return done("timeout", reason="Merge did not finish")
        except _LandReadTimeout as exc:
            return done("timeout", reason=str(exc))
        except TimeoutError:
            return done("timeout", reason="Gitea operation exceeded landing deadline")
        except CapabilityError as exc:
            return done("blocked", reason=failure(exc))

    async def tag_create(self, args):
        repo = self.repo(args["repo"])
        self.require_write(repo)
        if not re.fullmatch(TAG, args["tag"]) or not args["message"].strip():
            raise CapabilityError("invalid_arguments", "Tag must be a semantic v-version")
        path = self.path(repo)
        if (
            await self.api.request(path + "/tags/" + quote(args["tag"], safe=""), missing=True)
            is not None
        ):
            raise CapabilityError("git_tag_denied", "Release tag already exists")
        target = args.get("target") or (await self.info(repo)).get("default_branch")
        if not isinstance(target, str) or not target:
            invalid()
        commit = await self.commit_sha(repo, target)
        self.gate(await self.ci(repo, commit))
        # Send the resolved SHA, never a movable branch or tag name.
        await self.api.request(
            path + "/tags",
            payload={"tag_name": args["tag"], "target": commit, "message": args["message"]},
        )
        return {"status": "done", "repo": repo, "tag": args["tag"], "sha": commit}
