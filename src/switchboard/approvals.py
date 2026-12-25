"""Exact-argument, expiring, single-use grants. Notifications never grant approval."""

import hashlib
import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Protocol

from .errors import CapabilityError
from .names import canonical_name

APPROVAL_ID_PATTERN = r"^apr_[0-9a-f]{32}$"
FRESH_APPROVAL = (
    "To request a fresh approval, call the original tool again without approval_id. "
    "It will return approval_required."
)


def args_hash(arguments):
    canonical = json.dumps(
        arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ApprovalNotifier(Protocol):
    async def notify(self, approval: dict) -> str | None: ...


class SlateApprovalNotifier:
    def __init__(self, core):
        self.core = core

    async def notify(self, approval):
        approval_id = approval["approval_id"]
        requester = self.core.approvals.pending_record(approval_id)["client"]
        board = self.core.board
        card = await board.add(
            "Switchboard",
            {
                "title": "Approvals waiting",
                "body": "Review one-time capability approvals in the Server app.",
                "column": "Up next",
            },
        )
        result = await board.ask(
            requester,
            {
                "card": card["card"],
                "kind": "confirm",
                "action": {"type": "approve_capability", "approval_id": approval_id},
            },
            capability_approval=True,
        )
        return result["ask"]["id"]


class Approvals:
    def __init__(self, storage, ttl_s=1800, now=time.time):
        self.db = storage.db
        self.ttl_s = ttl_s
        self.now = now

    def request(self, client, capability, arguments, *, detail=None):
        capability = canonical_name(capability)
        now = self.now()
        # Summaries identify the exact grant without embedding user/backend prose.
        # Full arguments remain bound by hash and are shown only through safe adapters.
        from .domains.common import sanitize_text

        safe_detail = (
            [
                {"label": sanitize_text(row["label"], 80), "value": sanitize_text(row["value"], 80)}
                for row in detail[:4]
            ]
            if detail is not None
            else None
        )
        preview = (
            sanitize_text(arguments["title"], 80)
            if isinstance(arguments.get("title"), str)
            else "exact requested action"
        )
        record = {
            "id": "apr_" + uuid.uuid4().hex,
            "client": client,
            "capability": capability,
            "args_hash": args_hash(arguments),
            "status": "pending",
            "summary": f"Approve {capability} for {client}: {preview}",
            "detail": json.dumps(safe_detail, ensure_ascii=False)
            if safe_detail is not None
            else None,
            "created_at": now,
            "expires_at": now + self.ttl_s,
        }
        with self.db:
            self.db.execute(
                """INSERT INTO approvals
                (id,client,capability,args_hash,status,summary,detail,created_at,expires_at)
                VALUES (:id,:client,:capability,:args_hash,:status,:summary,:detail,
                        :created_at,:expires_at)
            """,
                record,
            )
        return {
            "status": "approval_required",
            "approval_id": record["id"],
            "expires_at": datetime.fromtimestamp(record["expires_at"], UTC).isoformat(),
            "summary": record["summary"],
        }

    def get(self, approval_id):
        row = self.db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if row is None:
            raise CapabilityError(
                "approval_invalid",
                f"Approval does not exist or is not accessible. {FRESH_APPROVAL}",
            )
        return self.canonical_record(dict(row))

    def pending_record(self, approval_id):
        if not isinstance(approval_id, str) or not re.fullmatch(APPROVAL_ID_PATTERN, approval_id):
            raise CapabilityError(
                "approval_invalid",
                f"Approval does not exist or is not accessible. {FRESH_APPROVAL}",
            )
        row = self.get(approval_id)
        if row["expires_at"] <= self.now():
            raise CapabilityError("approval_expired", f"Approval expired. {FRESH_APPROVAL}")
        if row["status"] != "pending":
            raise CapabilityError(
                "approval_invalid", f"Approval is already resolved or used. {FRESH_APPROVAL}"
            )
        return row

    @staticmethod
    def canonical_record(row):
        old = row["capability"]
        row["detail"] = json.loads(row["detail"]) if row.get("detail") is not None else None
        row["capability"] = canonical_name(old)
        if old != row["capability"]:
            # Old previews could contain arbitrary argument prose. Do not replay it.
            row["summary"] = (
                f"Approve {row['capability']} for {row['client']}: exact requested action"
            )
        return row

    def resolve(
        self,
        approval_id,
        *,
        actor,
        approve=True,
        trusted=False,
        owner_surface_answer=False,
        expected=None,
    ):
        row = self.get(approval_id)
        if owner_surface_answer:
            # Only the board:answer handler opts in after Core's policy check.
            # This delegates answers for other clients, never trusted self-confirmation.
            if row["client"] == actor:
                raise CapabilityError("approval_forbidden", "Cannot resolve your own approval")
        elif (trusted and row["client"] != actor) or (not trusted and actor != "owner"):
            raise CapabilityError("approval_forbidden", "Cannot resolve another client's approval")
        if row["expires_at"] <= self.now():
            raise CapabilityError("approval_expired", f"Approval expired. {FRESH_APPROVAL}")
        status = "approved" if approve else "denied"
        sql = (
            "UPDATE approvals SET status=?,resolved_at=? "
            "WHERE id=? AND status='pending' AND expires_at>?"
        )
        params = (status, self.now(), approval_id, self.now())
        if expected is not None:
            sql += " AND (client, capability, args_hash) = (?, ?, ?)"
            params += expected
        with self.db:
            cursor = self.db.execute(sql, params)
            if cursor.rowcount != 1:
                if expected is not None:
                    current = self.pending_record(approval_id)
                    if expected != tuple(current[k] for k in ("client", "capability", "args_hash")):
                        raise CapabilityError("approval_mismatch", "Approval request changed")
                raise CapabilityError(
                    "approval_invalid", f"Approval is already resolved or used. {FRESH_APPROVAL}"
                )
        return {"status": status, "approval_id": approval_id}

    def consume(self, approval_id, client, capability, arguments):
        row = self.get(approval_id)
        if (
            row["client"] != client
            or row["capability"] != canonical_name(capability)
            or row["args_hash"] != args_hash(arguments)
        ):
            raise CapabilityError(
                "approval_mismatch", "Approval does not match client, tool and arguments"
            )
        if row["expires_at"] <= self.now():
            raise CapabilityError("approval_expired", f"Approval expired. {FRESH_APPROVAL}")
        with self.db:
            cursor = self.db.execute(
                """UPDATE approvals SET status='used'
                WHERE id=? AND status='approved' AND expires_at>?""",
                (approval_id, self.now()),
            )
            if cursor.rowcount != 1:
                raise CapabilityError(
                    "approval_invalid",
                    f"Approval is not approved or was already used. {FRESH_APPROVAL}",
                )

    def pending(self, caller):
        return [
            self.canonical_record(dict(row))
            for row in self.db.execute(
                "SELECT * FROM approvals WHERE status='pending' AND expires_at>? AND client<>? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 20",
                (self.now(), caller),
            )
        ]

    def list(self):
        return [
            self.canonical_record(dict(row))
            for row in self.db.execute("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 100")
        ]
