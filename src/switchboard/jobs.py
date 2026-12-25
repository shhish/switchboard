"""Persistent local job handles; tasks cooperate with cancellation."""

import asyncio
import json
import time
import uuid

from .errors import CapabilityError
from .names import canonical_name

RESUME_WINDOW_S = 2 * 3600


def resume_args(row):
    """Arguments a running job left for the next start, or None."""
    try:
        value = json.loads(row["result"] or "null")
    except ValueError:
        return None
    resume = value.get("resume") if isinstance(value, dict) else None
    return resume if row["status"] == "running" and isinstance(resume, dict) else None


class Jobs:
    def __init__(self, storage):
        self.db = storage.db
        self.tasks = {}
        self.closing = False
        # A job submitted with resume arguments is safe to run again from the start; its
        # owner picks it up from here. Any other interrupted job failed: never claim that
        # an interrupted action succeeded.
        self.interrupted = []
        for row in self.db.execute("SELECT * FROM jobs WHERE status='running'").fetchall():
            resume = resume_args(row)
            if resume is not None and time.time() - row["created_at"] < RESUME_WINDOW_S:
                self.interrupted.append((row["id"], row["capability"], row["client"], resume))
        kept = [job_id for job_id, *_ in self.interrupted]
        with self.db:
            self.db.execute(
                f"""UPDATE jobs SET status='failed',result=?,updated_at=?
                WHERE status='running' AND id NOT IN ({",".join("?" for _ in kept)})""",
                (json.dumps({"reason": "service restarted"}), time.time(), *kept),
            )

    def create(self, capability, client):
        capability = canonical_name(capability)
        job_id = "job_" + uuid.uuid4().hex
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)",
                (job_id, capability, client, "queued", 0, None, now, now),
            )
        return {"job_id": job_id, "status": "queued"}

    def get(self, job_id, client):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or (client != "owner" and row["client"] != client):
            raise CapabilityError("job_not_found", "Job does not exist or is not accessible")
        result = dict(row)
        result["capability"] = canonical_name(result["capability"])
        result["job_id"] = result.pop("id")
        result["result"] = (
            json.loads(result["result"]) if result["result"] and resume_args(row) is None else None
        )
        return result

    async def wait(self, job_id, client, wait_s):
        """The job as soon as it ends, or as it stands after wait_s."""
        self.get(job_id, client)  # Ownership is checked before waiting.
        if task := self.tasks.get(job_id):
            await asyncio.wait({task}, timeout=wait_s)
        return self.get(job_id, client)

    def list(self, client, limit=20):
        rows = self.db.execute(
            """SELECT id FROM jobs WHERE (?='owner' OR client=?)
            ORDER BY created_at DESC LIMIT ?""",
            (client, client, limit),
        )
        return [self.get(row["id"], client) for row in rows]

    def update(self, job_id, status, *, progress=0, result=None):
        if status not in {"queued", "running", "succeeded", "failed", "cancelled"}:
            raise ValueError("Invalid job status")
        if not 0 <= progress <= 1:
            raise ValueError("Job progress must be 0..1")
        with self.db:
            self.db.execute(
                """UPDATE jobs SET status=?,progress=?,result=?,updated_at=?
                WHERE id=? AND status IN ('queued','running')""",
                (status, progress, json.dumps(result, allow_nan=False), time.time(), job_id),
            )

    def cancel(self, job_id, client):
        job = self.get(job_id, client)
        if job["status"] in ("queued", "running"):
            self.update(job_id, "cancelled", result={"reason": "cancelled by client"})
            if task := self.tasks.get(job_id):
                task.cancel()
        return self.get(job_id, client)

    def submit(self, capability, client, operation, *, resume=None):
        """operation(job_id) can update progress; remote cancellation needs a future handler.

        Pass resume (JSON arguments) only for an operation that re-reads its state and is
        safe to start again; a restart then leaves the job running for its owner to resume.
        """
        handle = self.create(capability, client)
        self.start(handle["job_id"], operation, resume=resume)
        return handle

    def start(self, job_id, operation, *, resume=None):
        kept = {"resume": resume} if resume is not None else None

        async def run():
            self.update(job_id, "running", result=kept)
            try:
                result = await operation(job_id)
                self.update(job_id, "succeeded", progress=1, result=result)
            except asyncio.CancelledError:
                if not (self.closing and kept):
                    self.update(job_id, "cancelled", result={"reason": "cancelled"})
                raise
            except Exception:
                self.update(job_id, "failed", result={"reason": "handler failed"})
            finally:
                self.tasks.pop(job_id, None)

        task = asyncio.create_task(run())
        self.tasks[job_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(job_id, None))

    async def close(self):
        self.closing = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
