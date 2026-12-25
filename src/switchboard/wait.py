"""`sb wait`: block until something ends, so an agent runs one background command.

Exit codes: 0 it went well, 1 it did not, 75 the time ran out (as sim-lease uses it).
"""

import asyncio
import re
import time

import aiohttp

from .errors import CapabilityError

TIMED_OUT = 75
SLICE_S = 50
DONE = {"succeeded", "failed", "cancelled"}
RETRY_S = 5


def job_verdict(job):
    if job["status"] not in DONE:
        return None
    outcome = (job.get("result") or {}).get("status")
    # A landing job succeeds as a job even when CI failed; the result has the answer.
    return job["status"] == "succeeded" and outcome not in {"ci_failed", "blocked", "timeout"}


def ci_verdict(ci):
    return None if ci["timed_out"] else ci["state"] in {"success", "no_checks"}


def ask_verdict(result):
    return None if result["timed_out"] else result["ask"]["state"] == "answered"


async def wait(args, call, *, clock=time.monotonic, sleep=asyncio.sleep):
    """`call(capability, arguments)` returns the tool's JSON. Returns (exit code, result)."""
    deadline = clock() + args.timeout
    kind, job_id = args.kind, args.job_id if args.kind == "job" else None
    result = {"status": "error", "error": {"code": "timeout", "message": "Nothing answered yet"}}
    while (left := deadline - clock()) > 0:
        slice_s = max(1, min(SLICE_S, int(left)))
        if kind == "land" and job_id is None:
            # Starting is safe to repeat: landing reads the PR afresh and treats a merged
            # one as done, so a stalled Gitea or a restart here only costs a retry.
            request = (
                "git_pr_land",
                {
                    "repo": args.repo,
                    "number": args.number,
                    "timeout_s": max(60, min(3600, int(left))),
                },
            )
            verdict = None
        elif kind in ("job", "land"):
            request = "jobs_get", {"job_id": job_id, "wait_s": slice_s}
            verdict = job_verdict
        elif kind == "ci":
            where = args.ref.removeprefix("#")
            target = {"number": int(where)} if re.fullmatch(r"[1-9][0-9]{0,8}", where) else None
            request = (
                "git_ci_wait",
                {
                    "repo": args.repo,
                    **(target or {"ref": where}),
                    "timeout_s": max(30, min(600, int(left))),
                },
            )
            verdict = ci_verdict
        else:
            request = "board_ask_wait", {"ask_id": args.ask_id, "timeout_s": slice_s}
            verdict = ask_verdict
        began = clock()
        try:
            answer = await call(*request)
        except (aiohttp.ClientError, TimeoutError, CapabilityError):
            answer = None  # A deploy restarts the service; landings resume after it.
        if answer is None or (answer.get("error") or {}).get("retryable"):
            await sleep(RETRY_S)
            continue
        result = answer
        if "error" in answer:
            return 1, answer
        if verdict is None:
            job_id = answer["job_id"]
            continue
        if (good := verdict(answer)) is not None:
            return (0 if good else 1), answer
        if clock() - began < 1:
            await sleep(RETRY_S)  # Nothing to wait on in the server: do not spin.
    return TIMED_OUT, result
