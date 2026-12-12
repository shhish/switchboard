"""List and manage home issues without contacting HomeRelay for existing records."""

from datetime import datetime

from ..errors import CapabilityError
from ..routines.evaluate import Unresolved
from ..schema import obj, string
from .common import array, output, sanitize_text
from .routines import engine

ISSUE_ID = {**string(32), "pattern": "^issue_[0-9A-HJKMNP-TV-Z]{26}$"}
STATUS = {"type": "string", "enum": ["open", "resolved", "snoozed"]}
NULL_TEXT = {"type": ["string", "null"]}
ISSUE_FIELDS = {
    "id": ISSUE_ID,
    "key": NULL_TEXT,
    "kind": {
        "type": "string",
        "enum": [
            "manual",
            "battery",
            "unreachable",
            "no_state",
            "write_failed",
            "routine_failed",
            "silent_sensor",
            "stuck_sensor",
            "scene_coverage",
        ],
    },
    "accessory_id": NULL_TEXT,
    "accessory_label": NULL_TEXT,
    "title": string(250),
    "detail": {"type": "string", "maxLength": 400},
    "status": STATUS,
    "opened_at": string(40),
    "last_seen_at": string(40),
    "resolved_at": NULL_TEXT,
    "snooze_until": NULL_TEXT,
    "source": string(64),
    "notes": array(
        obj({"at": string(40), "by": string(64), "text": string(400)}, ("at", "by", "text"))
    ),
}
ISSUE = obj(
    {**ISSUE_FIELDS, "notes_truncated": {"type": "boolean"}, "severity": {"enum": ["low"]}},
    ISSUE_FIELDS,
)


def register(registry):
    @registry.declare(
        "home_issues",
        "List Home issues",
        "Apple Home device and routine issues. Use when checking what needs attention. "
        "Requires Home read access. Returns newest first with optional status and limit filters "
        "and up to 20 recent notes per issue.",
        obj({"status": STATUS, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}),
        scope="home:read",
        memory=None,
        max_result_chars=500_000,
        output_schema=output(issues=array(ISSUE), limit={"type": "integer"}),
    )
    async def list_issues(core, client, args):
        limit = args.get("limit", 20)
        issues, truncated = engine(core).issues.list(args.get("status"), limit)
        return {"status": "ok", "issues": issues, "limit": limit, "truncated": truncated}

    @registry.declare(
        "home_issue_add",
        "Add a Home issue",
        "Report an Apple Home device or routine issue. Use when logging a problem manually. "
        "Requires a title and routines:run. Optionally supply details and an accessory name, "
        "Room/Name or ID. Returns the new open issue.",
        obj({"title": string(160), "detail": string(400), "accessory": string(256)}, ("title",)),
        scope="routines:run",
        memory=None,
        memory_optout="Home issues keep their own notes and device references.",
        tier="write",
        idempotent=False,
        timeout_s=15,
        audit_hash_fields=frozenset({"detail"}),
        output_schema=output(issue=ISSUE),
    )
    async def add_issue(core, client, args):
        eng = engine(core)
        title = sanitize_text(args["title"], 160)
        if not title:
            raise CapabilityError("invalid_arguments", "Title must not be blank")
        aid = label = None
        if "accessory" in args:
            if not eng.index_ready:
                await eng.refresh_index()
            if not eng.index_ready:
                raise CapabilityError("home_unavailable", "HomeRelay is unreachable")
            try:
                (aid,) = eng.index.accessories_for({"ref": args["accessory"]})
            except Unresolved as exc:
                raise CapabilityError("invalid_arguments", str(exc)) from None
            label = sanitize_text(eng.index.label(aid), 200)
        issue = eng.issues.add(
            client, title, sanitize_text(args.get("detail", ""), 400), aid, label
        )
        return {"status": "ok", "issue": issue}

    @registry.declare(
        "home_issue_update",
        "Update a Home issue",
        "Resolve, reopen, snooze or annotate an Apple Home issue. Use when recording follow-up. "
        "Requires the issue ID and routines:run. Snoozes use a future ISO 8601 time with an "
        "offset. Returns the updated issue.",
        obj(
            {"id": ISSUE_ID, "status": STATUS, "note": string(400), "snooze_until": string(40)},
            ("id",),
        ),
        scope="routines:run",
        memory=None,
        memory_optout="Home issues keep their own notes and device references.",
        tier="write",
        idempotent=False,
        audit_hash_fields=frozenset({"note"}),
        output_schema=output(issue=ISSUE),
    )
    async def update_issue(core, client, args):
        eng = engine(core)
        now = eng.clock()
        eng.issues.expire_snoozes(now)
        if not (row := eng.issues.get(args["id"])):
            raise CapabilityError("not_found", "No Home issue with this ID")
        status = args.get("status")
        note = sanitize_text(args.get("note", ""), 400) or None
        until = row["snooze_until"]
        if raw_until := args.get("snooze_until"):
            if status not in (None, "snoozed"):
                raise CapabilityError("invalid_arguments", "A snooze must use status snoozed")
            try:
                date = datetime.fromisoformat(raw_until)
                if date.tzinfo is None or date.timestamp() <= now:
                    raise ValueError
            except (ValueError, OverflowError, OSError):
                raise CapabilityError(
                    "invalid_arguments", "Give a future snooze_until with a time zone"
                ) from None
            until = date.timestamp()
            status = "snoozed"
        if status == "snoozed" and until is None:
            raise CapabilityError("invalid_arguments", "Give snooze_until to snooze this issue")
        if status is None and note is None:
            raise CapabilityError("invalid_arguments", "Give a status, note or snooze_until")
        issue = eng.issues.update(row, client, status=status, note=note, snooze_until=until)
        return {"status": "ok", "issue": issue}
