"""Agents report problems and ideas here; coding agents read and close them."""

import math
import re
import secrets
import time
from datetime import UTC, datetime

from ..errors import CapabilityError
from ..names import canonical_name
from ..schema import obj, string
from .common import array, output

KINDS = ["bug", "improvement", "missing_capability", "ops"]
MAX_NEW_PER_CLIENT = 25
ISSUE_WINDOW_S = 24 * 60 * 60
ISSUE_ID = string(32)
STATUS = ["open", "closed", "all"]
ORDERS = ["newest", "oldest"]
CURSOR = string(64)
CANONICAL_CAPABILITY = "REPLACE(IFNULL(capability,''),'.','_')"

ISSUE = obj(
    {
        "issue_id": string(32),
        "client": string(64),
        "kind": string(64),
        "title": {"type": "string", "maxLength": 200},
        "details": {"type": "string"},
        "capability": {"type": ["string", "null"]},
        "status": string(32),
        "resolution": {"type": ["string", "null"]},
        "created_at": {"type": "number"},
    },
    (
        "issue_id",
        "client",
        "kind",
        "title",
        "details",
        "capability",
        "status",
        "resolution",
        "created_at",
    ),
)


def row(record):
    return {
        "issue_id": record["id"],
        "client": record["client"],
        "kind": record["kind"],
        "title": record["title"],
        "details": record["details"],
        "capability": canonical_name(record["capability"]),
        "status": record["status"],
        "resolution": record["resolution"],
        "created_at": record["created_at"],
    }


def cursor_key(cursor):
    timestamp, _, issue_id = cursor.partition(":")
    try:
        created_at = float(timestamp)
    except ValueError:
        created_at = math.nan
    if not math.isfinite(created_at) or not re.fullmatch(r"iss_[0-9a-f]{12}", issue_id):
        raise CapabilityError("invalid_arguments", "after must be a next cursor from an issue page")
    return created_at, issue_id


def register(registry):
    @registry.declare(
        "switchboard_report_issue",
        "Report a Switchboard issue",
        "Switchboard issue reporting: bugs and missing capabilities. Use when a Switchboard "
        "tool fails, is confusing or lacks a capability. Requires a short issue title and "
        "details without secrets. Returns an issue ID; open reports deduplicate by title and "
        f"capability. Each client can create {MAX_NEW_PER_CLIENT} new issues per rolling 24 hours; "
        "the rate-limit error gives the reset time.",
        obj(
            {
                "kind": {"type": "string", "enum": KINDS},
                "title": string(120),
                "details": string(2000),
                "capability": string(64),
            },
            ("kind", "title", "details"),
        ),
        always_load=True,
        scope="feedback:write",
        tier="write",
        idempotent=False,
        output_schema=output(issue_id={"type": "string"}, duplicate={"type": "boolean"}),
        memory=None,
        memory_optout="No specific backend entity; aggregate or control-plane operation",
    )
    async def report(core, client, args):
        db = core.storage.db
        capability = canonical_name(args.get("capability"))
        with db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT id FROM issues WHERE status='open' AND title=? "
                f"AND {CANONICAL_CAPABILITY}=?",
                (args["title"], capability or ""),
            ).fetchone()
            if existing:
                return {"status": "ok", "issue_id": existing["id"], "duplicate": True}
            now = time.time()
            oldest = db.execute(
                "SELECT created_at FROM issues WHERE client=? AND created_at>? "
                "ORDER BY created_at DESC LIMIT 1 OFFSET ?",
                (client, now - ISSUE_WINDOW_S, MAX_NEW_PER_CLIENT - 1),
            ).fetchone()
            if oldest:
                reset = datetime.fromtimestamp(oldest["created_at"] + ISSUE_WINDOW_S, UTC)
                raise CapabilityError(
                    "issue_limit",
                    f"Limit of {MAX_NEW_PER_CLIENT} new issues per client per rolling 24 hours. "
                    f"Resubmit this report at or after {reset.isoformat()}.",
                )
            issue_id = "iss_" + secrets.token_hex(6)
            db.execute(
                """INSERT INTO issues
                (id,client,kind,title,details,capability,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,'open',?,?)""",
                (
                    issue_id,
                    client,
                    args["kind"],
                    args["title"],
                    args["details"],
                    capability,
                    now,
                    now,
                ),
            )
        return {"status": "ok", "issue_id": issue_id, "duplicate": False}

    @registry.declare(
        "switchboard_list_issues",
        "List Switchboard issues",
        "Switchboard reported issues and resolutions. Use when starting Switchboard maintenance "
        "or reviewing bugs. Requires feedback read access. Returns up to 100 issues and total "
        "matching status, client, capability and kind. Defaults to newest open issues. Set "
        "order=oldest for triage and pass next as after with the same filters and order.",
        obj(
            {
                "status": {"type": "string", "enum": STATUS},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "order": {"type": "string", "enum": ORDERS},
                "after": CURSOR,
                "client": string(64),
                "capability": string(64),
                "kind": {"type": "string", "enum": KINDS},
            }
        ),
        scope="feedback:read",
        output_schema=obj(
            {
                "issues": {**array(ISSUE), "maxItems": 100},
                "total": {"type": "integer", "minimum": 0},
                "next": {**CURSOR, "type": ["string", "null"]},
            },
            ("issues", "total", "next"),
        ),
        memory=None,
        memory_optout="No specific backend entity; aggregate or control-plane operation",
    )
    async def list_issues(core, client, args):
        status = args.get("status", "open")
        limit = args.get("limit", 50)
        filters = {"client": args.get("client"), "kind": args.get("kind")}
        if status != "all":
            filters["status"] = status
        if "capability" in args:
            filters[CANONICAL_CAPABILITY] = canonical_name(args["capability"])
        predicates = [f"{field}=?" for field, value in filters.items() if value is not None]
        params = [value for value in filters.values() if value is not None]
        where = " AND ".join(["1", *predicates])
        db = core.storage.db
        oldest = args.get("order") == "oldest"
        direction, comparison = ("ASC", ">") if oldest else ("DESC", "<")
        after = cursor_key(args["after"]) if "after" in args else None
        (total,) = db.execute(f"SELECT COUNT(*) FROM issues WHERE {where}", params).fetchone()
        if after is not None:
            where += f" AND (created_at, id) {comparison} (?, ?)"
            params.extend(after)
        rows = db.execute(
            f"SELECT * FROM issues WHERE {where} ORDER BY created_at {direction}, id {direction} "
            "LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        truncated = len(rows) > limit
        last = rows[limit - 1] if truncated else None
        return {
            "status": "ok",
            "issues": [row(r) for r in rows[:limit]],
            "limit": limit,
            "total": total,
            "next": f"{last['created_at']}:{last['id']}" if last else None,
            "truncated": truncated,
        }

    @registry.declare(
        "switchboard_close_issue",
        "Close a Switchboard issue",
        "Switchboard issue resolution. Use when recording a fixed or declined Switchboard "
        "issue. Requires an open issue ID and resolution. Returns the closed issue ID.",
        obj({"issue_id": ISSUE_ID, "resolution": string(500)}, ("issue_id", "resolution")),
        scope="feedback:manage",
        tier="write",
        output_schema=output(issue_id={"type": "string"}),
        memory=None,
        memory_optout="No specific backend entity; aggregate or control-plane operation",
    )
    async def close(core, client, args):
        db = core.storage.db
        with db:
            changed = db.execute(
                "UPDATE issues SET status='closed', resolution=?, updated_at=? "
                "WHERE id=? AND status='open'",
                (args["resolution"], time.time(), args["issue_id"]),
            ).rowcount
        if not changed:
            raise CapabilityError("issue_not_open", "No open issue with that id")
        return {"status": "ok", "issue_id": args["issue_id"]}
