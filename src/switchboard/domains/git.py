"""Gitea workflows and read-only local checkout inventory."""

import re

from .. import host_pressure
from ..errors import CapabilityError
from ..git import MAX_PR_PAGE, TAG, Git
from ..memory_subjects import MemorySubject
from ..schema import obj, string
from .common import array, output, require_one

S = {"type": "string"}
B = {"type": "boolean"}
N = {"type": "integer", "minimum": 0}
ID = {"type": "integer", "minimum": 1}
REPO = string(201)
REF = {**string(256), "pattern": r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$"}
REF_EXACT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
LIMIT = {"type": "integer", "minimum": 1, "maximum": 50}
METHOD = {"type": "string", "enum": ["merge", "squash", "rebase", "fast-forward-only"]}
STATE = {"type": "string", "enum": ["success", "failure", "pending", "no_checks", "unknown"]}
RUN_FIELDS = {
    "id": ID,
    "name": S,
    "status": S,
    "conclusion": S,
    "head_branch": S,
    "head_sha": S,
    "event": S,
    "path": S,
}
RUN = obj(RUN_FIELDS, RUN_FIELDS)
CHECK = obj({"name": S, "state": S, "description": S}, ("name", "state", "description"))
CI = obj(
    {
        "sha": S,
        "state": STATE,
        "checks": {**array(CHECK), "maxItems": 50},
        "runs": {**array(RUN), "maxItems": 200},
        "truncated": B,
    },
    ("sha", "state", "checks", "runs", "truncated"),
)
PR_FIELDS = {
    "repo": S,
    "number": ID,
    "title": S,
    "author": S,
    "head": S,
    "base": S,
    "head_sha": S,
    "draft": B,
    "mergeable": B,
    "merged": B,
    "state": S,
    "updated": S,
}
PR = obj(PR_FIELDS, PR_FIELDS)
PR_LIST = obj(
    {**PR_FIELDS, "ci_state": STATE, "closing_refs": {**array(string(220)), "maxItems": 50}},
    (*PR_FIELDS, "closing_refs"),
)
DETAIL = obj(
    {
        **PR_FIELDS,
        "body": {"type": "string", "maxLength": 6000},
        "files": {
            **array(
                obj({"path": S, "additions": N, "deletions": N}, ("path", "additions", "deletions"))
            ),
            "maxItems": 100,
        },
        "commits": {**array(obj({"sha": S, "subject": S}, ("sha", "subject"))), "maxItems": 100},
        "reviews": {**array(obj({"author": S, "state": S}, ("author", "state"))), "maxItems": 100},
        "ci": CI,
    },
    (*PR_FIELDS, "body"),
)
JOB = obj(
    {"id": ID, "name": S, "status": S, "conclusion": S}, ("id", "name", "status", "conclusion")
)
RUN_JOBS = obj(
    {**RUN_FIELDS, "jobs": {**array(JOB), "maxItems": 100}, "truncated": B},
    (*RUN_FIELDS, "jobs", "truncated"),
)
COMMIT = obj({"sha": S, "age_s": N, "subject": S}, ("sha", "age_s", "subject"))
CHECKOUT_FIELDS = {
    "repo": S,
    "root": N,
    "path": S,
    "branch": S,
    "upstream": S,
    "ahead": N,
    "behind": N,
    **{key: N for key in ("staged", "unstaged", "untracked", "conflicted", "stash_count")},
    "last_commit": {**COMMIT, "type": ["object", "null"]},
    "merge_in_progress": B,
    "rebase_in_progress": B,
}
CHECKOUT = obj(CHECKOUT_FIELDS, CHECKOUT_FIELDS)


def register(registry):
    def declare(
        name,
        title,
        description,
        inputs,
        result,
        *,
        required=(),
        write=False,
        hashes=(),
        max_chars=None,
        timeout=90,
    ):
        async def handler(core, client, args):
            # The schema pattern is matched with re.search, where "$" also accepts a
            # trailing newline; branch and tag names must match exactly.
            for key in ("head", "base", "branch", "target", "ref"):
                if key in args and not REF_EXACT.fullmatch(args[key]):
                    raise CapabilityError("invalid_arguments", f"Invalid {key}")
            if name == "git_ci_wait":
                require_one(args, "number", "ref")
            git = getattr(core, "git", None) or Git(core)
            return await getattr(git, name.removeprefix("git_"))(args)

        registry.declare(
            name,
            title,
            description,
            obj(inputs, required),
            scope="git:write" if write else "git:read",
            tier="write" if write else "read",
            idempotent=not write,
            timeout_s=timeout,
            max_result_chars=max_chars,
            service="local_git" if name == "git_local_status" else "gitea",
            output_schema=result,
            audit_hash_fields=frozenset(hashes),
            memory=MemorySubject(
                "git", arg_keys=("repo",), result_paths=("repo", "pr.repo", "checkouts[].repo")
            )
            if name != "git_repos"
            else None,
            memory_optout="Repository discovery is a bulk listing",
        )(handler)

    declare(
        "git_repos",
        "Gitea repositories",
        "Gitea repositories: default branch, open PRs and latest CI. "
        "Use when finding Gitea repositories. Requires git:read. Returns up to limit (default 25) "
        "repositories with default branch, open PR count, update time and current "
        "default-branch CI state; pagination is bounded.",
        {"query": string(100), "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
        output(
            repos={
                **array(
                    obj(
                        {
                            "repo": S,
                            "default_branch": S,
                            "open_prs": N,
                            "updated": S,
                            "ci_state": STATE,
                        },
                        ("repo", "default_branch", "open_prs", "updated", "ci_state"),
                    )
                ),
                "maxItems": 200,
            }
        ),
    )
    declare(
        "git_prs",
        "Gitea pull requests",
        "Gitea pull requests across repos with branches, CI state and mergeability. "
        "Use when finding pull requests in one or all owner repositories. Requires git:read. "
        "Returns up to 50 PRs (default 20) with closing references and head CI. "
        "Use next_page with repo, or set include_ci=false for a lighter read.",
        {
            "repo": REPO,
            "state": {"type": "string", "enum": ["open", "closed", "all"]},
            "limit": LIMIT,
            "page": {"type": "integer", "minimum": 1, "maximum": MAX_PR_PAGE},
            "include_ci": B,
        },
        output(prs={**array(PR_LIST), "maxItems": 50}, next_page={**ID, "maximum": MAX_PR_PAGE}),
        max_chars=450_000,
    )
    declare(
        "git_pr",
        "Gitea pull request detail",
        "Gitea pull request detail: body, files, commits, reviews and CI checks. "
        "Use when reviewing a pull request and its CI. Requires git:read. Returns bounded "
        "untrusted body, up to 100 files, commits and reviews each, plus exact-head checks "
        "and Actions runs. Set summary=true to read PR metadata and body only.",
        {"repo": REPO, "number": ID, "summary": B},
        output(pr=DETAIL, truncated=B),
        required=("repo", "number"),
    )
    declare(
        "git_ci_runs",
        "Gitea Actions runs",
        "Gitea Actions CI runs and jobs for a repo. "
        "Use when checking Actions runs and jobs. Requires git:read. Returns up to 50 runs "
        "(default 20), optionally by branch/status/event/head_sha, and up to 100 jobs each. A PR "
        "branch gives its newest commit's runs. Results are bounded and untrusted.",
        {
            "repo": REPO,
            "branch": REF,
            "status": {
                "type": "string",
                "enum": [
                    "queued",
                    "in_progress",
                    "waiting",
                    "completed",
                    "success",
                    "failure",
                    "cancelled",
                    "skipped",
                ],
            },
            "event": {
                "type": "string",
                "enum": ["push", "pull_request", "schedule", "workflow_dispatch"],
            },
            "head_sha": {**string(40), "pattern": "^[0-9a-f]{40}$"},
            "limit": LIMIT,
        },
        output(runs={**array(RUN_JOBS), "maxItems": 50}),
        required=("repo",),
    )
    declare(
        "git_ci_log",
        "Redacted Gitea job log",
        "Gitea Actions CI job log tail, redacted. "
        "Use when diagnosing one Actions job log. Requires git:read. Returns 1-400 redacted, "
        "ANSI-stripped lines from a bounded 1600-line tail (2 MiB response cap); contains is "
        "a literal case-insensitive filter on redacted text. Logs are untrusted.",
        {
            "repo": REPO,
            "job_id": ID,
            "lines": {"type": "integer", "minimum": 1, "maximum": 400},
            "contains": string(80),
        },
        output(
            repo=S,
            job_id=ID,
            lines={**array({"type": "string", "maxLength": 500}), "maxItems": 400},
            matched=N,
            truncated=B,
        ),
        required=("repo", "job_id"),
        max_chars=240_000,  # 400 lines x 500 chars plus JSON framing.
    )
    declare(
        "git_ci_wait",
        "Wait for CI completion",
        "Wait for Gitea Actions CI completion on a PR or commit ref. "
        "Use when waiting for CI checks to complete before merging or tagging. Requires git:read. "
        "Returns terminal CI state (success, failure, no_checks) or timed_out with checks. "
        "MCP calls return within 50 s. For longer waits run "
        "`sb wait ci <repo> <number>` in the background.",
        {
            "repo": REPO,
            "number": ID,
            "ref": REF,
            "timeout_s": {"type": "integer", "minimum": 30, "maximum": 600},
        },
        output(
            repo=S,
            sha=S,
            state=STATE,
            checks={**array(CHECK), "maxItems": 50},
            runs={**array(RUN), "maxItems": 200},
            truncated=B,
            waited_s=N,
            timed_out=B,
        ),
        required=("repo",),
        timeout=660,
    )
    declare(
        "git_local_status",
        "Local checkout and worktree status",
        "Local git checkouts and worktrees: branch, dirty files, ahead/behind, stashes. "
        "Use when checking shared checkouts before editing. Requires git:read. Returns up to "
        "100 checkouts/worktrees under configured roots, relative paths, branch/upstream, "
        "ahead/behind, change/stash counts, last commit and merge/rebase flags; fixed "
        "read-only git commands.",
        {"repo": REPO},
        output(checkouts={**array(CHECKOUT), "maxItems": 100}),
    )
    declare(
        "git_pr_create",
        "Open Gitea pull request",
        "Open a Gitea pull request. "
        "Use when opening a pull request from an already-pushed branch. Requires git:write "
        "and a repository allowlist entry. Returns the created PR; base defaults to the "
        "default branch. existing=true means the branch's open PR was found instead, unchanged, "
        "so a retry after a timeout is safe.",
        {
            "repo": REPO,
            "head": REF,
            "base": REF,
            "title": string(200),
            "body": {"type": "string", "maxLength": 12000},
        },
        output(pr=PR, existing=B),
        required=("repo", "head", "title"),
        write=True,
        hashes=("title", "body"),
    )
    declare(
        "git_pr_comment",
        "Comment on Gitea pull request",
        "Comment on a Gitea pull request. "
        "Use when posting one pull request comment. Requires git:write and a repository "
        "allowlist entry. Returns the comment ID; body is untrusted data and non-idempotent. "
        "Inspect the PR before retrying a timeout.",
        {"repo": REPO, "number": ID, "body": string(12000)},
        output(repo=S, number=ID, comment_id=ID),
        required=("repo", "number", "body"),
        write=True,
        hashes=("body",),
    )
    declare(
        "git_pr_update",
        "Edit Gitea pull request",
        "Edit a Gitea pull request title or body. "
        "Use when a title breaks the repo's convention or a description is out of date. "
        "Requires git:write, an allowlisted repo and an open PR. Returns the PR; fields "
        "you leave out stay as they are. A new title reruns CI where the workflow checks titles.",
        {
            "repo": REPO,
            "number": ID,
            "title": string(200),
            "body": {"type": "string", "maxLength": 12000},
        },
        output(pr=PR),
        required=("repo", "number"),
        write=True,
        hashes=("title", "body"),
    )
    declare(
        "git_pr_merge",
        "Merge green Gitea pull request",
        "Merge a Gitea pull request when CI is green. "
        "Use when merging an open, non-draft, mergeable pull request. Requires git:write and "
        "an allowlisted repo. Returns verified merged SHA; pins head_commit_id. Requires green "
        "CI or explicit allow_no_checks with no checks/runs; refused for repos with "
        "pull-request CI. Deletes branch by default.",
        {
            "repo": REPO,
            "number": ID,
            "method": METHOD,
            "delete_branch": B,
            "allow_no_checks": B,
        },
        output(repo=S, number=ID, merged_sha=S),
        required=("repo", "number"),
        write=True,
    )
    declare(
        "git_ci_rerun",
        "Rerun Gitea Actions",
        "Rerun Gitea Actions CI jobs. "
        "Use when retrying a flaky Actions run once. Requires git:write and a repository "
        "allowlist entry. Returns acceptance; failed jobs only when the run failed, else the "
        "whole run; stale true means the run replays an older commit than its branch head. "
        "Non-idempotent.",
        {"repo": REPO, "run_id": ID, "failed_only": B},
        output(repo=S, run_id=ID, failed_only=B, stale=B),
        required=("repo", "run_id"),
        write=True,
    )
    declare(
        "git_tag_create",
        "Create green release tag",
        "Create a release tag on Gitea when CI is green. "
        "Use when releasing a snapshot-published repository after merge. Requires git:write "
        "and an allowlisted repo. Returns a new annotated semantic v-version tag pinned to a "
        "CI-successful SHA; target is a branch, tag or SHA, defaulting to the default branch. "
        "No overwrite.",
        {
            "repo": REPO,
            "tag": {**string(100), "pattern": "^" + TAG + "$"},
            "target": REF,
            "message": string(2000),
        },
        output(repo=S, tag=S, sha=S),
        required=("repo", "tag", "message"),
        write=True,
        hashes=("message",),
    )


def resume_landings(core):
    """Carry on the PR landings a restart (usually a deploy) interrupted.

    git.land reads the PR afresh and treats an already merged one as done, so starting
    it again is safe. The client's scope is checked again in case it changed meanwhile.
    """
    capability = core.registry.capabilities["git_pr_land"]
    git = getattr(core, "git", None) or Git(core)
    for job_id, name, client, args in core.jobs.interrupted:
        if name != capability.name or not core.policy.allowed(client, capability):
            core.jobs.update(job_id, "failed", result={"reason": "service restarted"})
            continue

        async def operation(_job_id, args=args):
            return await git.land(args, pressure=host_pressure.sample)

        core.jobs.start(job_id, operation, resume=args)
    core.jobs.interrupted = []


def register_land(registry):
    @registry.declare(
        "git_pr_land",
        "Land a Gitea pull request",
        "Gitea PR landing: rebase, wait for CI, merge. Use when landing an authorized PR. "
        "Requires git:write and an allowlisted repo. Returns a job; wait with `sb wait job <id>`. "
        "Ends merged, ci_failed (names checks and steps), blocked or timeout. Reruns failures up "
        "to flake_retries (default 1), except title lint. allow_no_checks only permits absent "
        "checks/runs on bases without PR workflows.",
        obj(
            {
                "repo": REPO,
                "number": ID,
                "flake_retries": {"type": "integer", "minimum": 0, "maximum": 2},
                "timeout_s": {"type": "integer", "minimum": 60, "maximum": 3600},
                "method": METHOD,
                "delete_branch": B,
                "allow_no_checks": B,
            },
            ("repo", "number"),
        ),
        scope="git:write",
        tier="write",
        idempotent=False,
        timeout_s=60,
        service="gitea",
        output_schema=output(job_id=string(64)),
        memory=MemorySubject("git", arg_keys=("repo",), result_paths=()),
    )
    async def land(core, client, args):
        git = getattr(core, "git", None) or Git(core)
        await git.pr_land(args)

        async def operation(job_id):
            return await git.land(args, pressure=host_pressure.sample)

        return core.jobs.submit("git_pr_land", client, operation, resume=args)
