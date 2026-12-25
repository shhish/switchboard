"""Scoped access to the home journal, rhythms and learner feedback."""

import json
import math
from datetime import date, datetime

from ..errors import CapabilityError
from ..memory import CALL_CONTEXT
from ..routines.advisor_inputs import ADVICE_ID_OFFSET
from ..routines.house import history_since, iso
from ..routines.journal import DAY, KINDS
from ..routines.language import NOTIFICATION_TIERS
from ..routines.playback import (
    DAY_RESULT_CHARS,
    MAX_EXAMPLES,
    MAX_MOMENTS,
    day_bounds,
    day_playback,
    timing_replay,
)
from ..routines.store import MODEL_RECORD
from ..schema import obj, string
from .common import array, output
from .routines import ANY, engine

STATUSES = ("new", "accepted", "dismissed", "snoozed", "superseded")
STATUS = {"type": "string", "enum": list(STATUSES)}
FEEDBACK = {"type": "string", "enum": ["accepted", "dismissed", "snoozed"]}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 500}
JOURNAL_RESULT = 480_000
DOG_WALK_STATUS = {"type": "string", "enum": ["pending", "confirmed", "not_a_walk"]}
DOG_WALK_ID = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}
DOG_WALK = obj(
    {
        "id": DOG_WALK_ID,
        "started": string(64),
        "ended": string(64),
        "duration_s": {"type": "integer", "minimum": 0},
        "confidence": {"type": "string", "enum": ["high", "low"]},
        "source": {"type": "string", "enum": ["inferred", "manual", "corrected"]},
        "note": {"type": ["string", "null"], "maxLength": 500},
        "status": DOG_WALK_STATUS,
    },
    ("id", "started", "ended", "duration_s", "confidence", "source", "note", "status"),
)
NUMBER = {"type": "number"}
COUNT = {"type": "integer", "minimum": 0}
NULLABLE_NUMBER = {"type": ["number", "null"]}
LOCAL_DATE = {**string(10), "pattern": r"^\d{4}-\d{2}-\d{2}$"}
PLAYBACK_LIGHT = obj(
    {
        "accessory_id": {"type": "string"},
        "name": {"type": "string"},
        "room": {"type": "string"},
        "kind": {"type": "string", "enum": ["light", "switch"]},
        "spans": {**array({**array(NUMBER), "minItems": 2, "maxItems": 2}), "minItems": 1},
        "assumed": {"type": "boolean"},
    },
    ("accessory_id", "name", "room", "kind", "spans"),
)
PLAYBACK_VISIT = obj(
    {"room": string(), "label": string(), "start": NUMBER, "end": NUMBER},
    ("room", "label", "start", "end"),
)
PLAYBACK_MOMENT = obj(
    {
        "at": NUMBER,
        "kind": {"type": "string", "enum": ["device", "routine", "scene", "false_off"]},
        **{
            key: {"type": "string"}
            for key in ("room", "routine", "scene", "accessory", "characteristic")
        },
        **{key: {"type": ["string", "number", "boolean", "null"]} for key in ("from", "to")},
        "gap_s": NUMBER,
    },
    ("at", "kind"),
)
TIMING_OPTION = obj(
    {"value": NUMBER, "went_dark": COUNT, "extra_minutes_per_day": NUMBER},
    ("value", "went_dark", "extra_minutes_per_day"),
)
TIMING_EXAMPLE = obj(
    {"left": string(64), "back": string(64), "gap_s": NUMBER}, ("left", "back", "gap_s")
)
JOURNAL_MEMORY_OPTOUT = "Personal home activity stays in the home journal and learner."


def timestamp(value, field, default):
    if value is None:
        return default
    try:
        at = history_since(value)
        if math.isfinite(at):
            iso(at)
            return at
    except (CapabilityError, ValueError, OSError, OverflowError):
        pass
    raise CapabilityError("invalid_arguments", f"{field} must be an ISO time with a timezone")


def time_range(args, start, stop):
    a = timestamp(args.get(start), start, float("-inf"))
    b = timestamp(args.get(stop), stop, float("inf"))
    if a >= b:
        raise CapabilityError("invalid_arguments", f"{start} must be before {stop}")
    return a, b


def cursor_value(value, tool="home_journal"):
    if value is None:
        return None
    try:
        time, ident = value.split("/", 1)
        at, row = float(time), int(ident)
        if not math.isfinite(at) or not 0 < row < 2**63:
            raise ValueError
        return at, row
    except ValueError:
        raise CapabilityError("invalid_arguments", f"Use a cursor returned by {tool}") from None


def insight_row(row):
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "detail": row["detail"],
        "evidence": json.loads(row["evidence"]),
        "created": iso(row["created"]),
        "expires": iso(row["expires"]),
    }


def suggestion_row(row):
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "why": row["why"],
        "proposed_change": json.loads(row["proposed_change"]),
        "evidence": json.loads(row["evidence"]),
        "confidence": row["confidence"],
        "status": row["status"],
        "dismissed_signature": row["dismissed_signature"],
        "created": iso(row["created"]),
        "updated": iso(row["updated"]),
        "note": row["note"],
    }


async def apply(core, client, eng, change):
    async def call(tool, args):
        result = await core.call(client, tool, args, CALL_CONTEXT.get())
        if error := result.get("error"):
            raise CapabilityError(error["code"], error["message"], hint=error.get("hint"))
        return result

    kind = change["type"]
    if kind == "diff_summary":
        return {"status": "review_required", "summary": change["summary"]}
    if kind == "setting_change":
        eng.expire_house()
        current = eng.house.value(change["name"])
        if current not in (change["from"], change["to"]):
            raise CapabilityError(
                "suggestion_stale", "The setting changed since this suggestion was made"
            )
        return await call("home_variable_set", {"name": change["name"], "value": change["to"]})

    is_model = kind == "model_yaml"
    record = MODEL_RECORD if is_model else change["routine"]
    active = eng.store.version(routine=record, status="active")
    if (active["hash"] if active else None) != change.get("base_hash"):
        raise CapabilityError(
            "suggestion_stale", "The active version changed since this suggestion was made"
        )
    proposal = await call(
        "home_model_propose" if is_model else "routines_propose", {"yaml": change["yaml"]}
    )
    if proposal["status"] in {"disabled", "superseded"}:
        raise CapabilityError("suggestion_stale", "The proposed version was disabled or superseded")
    target = {
        "routine": proposal["model"] if is_model else proposal["routine"],
        "hash": proposal["hash"],
    }
    receipt = {"proposal": proposal}
    hint = proposal.get("request_approval", {})
    if proposal["status"] in {"active", "approved"} or hint.get("ask_id"):
        return receipt
    if proposal["risk"]["level"] == "low" and core.policy.allowed(
        client, core.registry.capabilities["routines_activate"]
    ):
        activation = await call("routines_activate", target)
        if activation["status"] == "owner_required" and not activation.get("ask_id"):
            error = activation.get("request_approval", {}).get("error", "owner_required")
            raise CapabilityError(error, "The owner approval ask could not be created")
        receipt["activation"] = activation
    else:
        receipt["approval"] = await call("routines_request_approval", target)
    return receipt


def register(registry):
    @registry.declare(
        "home_dog_walks",
        "List dog walks",
        "Dog walk history. Use when checking the last walk or reviewing an inference. "
        "Requires home read access. Returns up to 200 walks, including rejected entries, "
        "with timestamps, duration, confidence, source, note and status.",
        obj({"since": string(64), "limit": {"type": "integer", "minimum": 1, "maximum": 200}}),
        scope="home:read",
        memory=None,
        max_result_chars=180_000,
        output_schema=output(walks=array(DOG_WALK)),
    )
    async def dog_walks(core, client, args):
        walks = engine(core).dog_walks
        since = timestamp(args.get("since"), "since", float("-inf"))
        limit = args.get("limit", 50)
        rows = await walks.list(since, limit + 1)
        return {
            "status": "ok",
            "walks": rows[:limit],
            "limit": limit,
            "truncated": len(rows) > limit,
        }

    @registry.declare(
        "home_dog_walk_log",
        "Log or correct a dog walk",
        "Record a dog walk. Use when adding a manual walk or correcting a start or end. "
        "Requires routine run access and zoned ISO times when supplied. Pass a walk ID to "
        "edit its times or note. Returns only the walk ID and status.",
        obj({"id": DOG_WALK_ID, "started": string(64), "ended": string(64), "note": string(500)}),
        scope="routines:run",
        tier="write",
        idempotent=False,
        memory=None,
        audit_hash_fields=frozenset({"note"}),
        output_schema=output(
            walk=obj({"id": DOG_WALK_ID, "status": DOG_WALK_STATUS}, ("id", "status"))
        ),
    )
    async def dog_walk_log(core, client, args):
        eng = engine(core)
        ended = timestamp(args.get("ended"), "ended", None)
        started = timestamp(args.get("started"), "started", None)
        walk = await eng.dog_walks.log(started, ended, args.get("note"), args.get("id"))
        return {"status": "ok", "walk": {"id": walk["id"], "status": walk["status"]}}

    @registry.declare(
        "home_dog_walk_update",
        "Confirm or reject a dog walk",
        "Dog walk feedback. Use when confirming a walk or marking it not_a_walk. "
        "Requires routine run access and a walk ID from home_dog_walks. "
        "Returns only ID and status.",
        obj(
            {"id": DOG_WALK_ID, "status": {"type": "string", "enum": ["confirmed", "not_a_walk"]}},
            ("id", "status"),
        ),
        scope="routines:run",
        tier="write",
        memory=None,
        output_schema=output(
            walk=obj({"id": DOG_WALK_ID, "status": DOG_WALK_STATUS}, ("id", "status"))
        ),
    )
    async def dog_walk_update(core, client, args):
        walk = await engine(core).dog_walks.update(args["id"], args["status"])
        return {"status": "ok", "walk": {"id": walk["id"], "status": walk["status"]}}

    @registry.declare(
        "home_advisors",
        "Inspect the window advisor",
        "Window advice status. Use when checking whether cooling is sustained or why a "
        "notice is waiting. Requires home read access. Returns whether the advisor is enabled, "
        "its current state and its latest open and close notices.",
        obj(),
        scope="home:read",
        memory=None,
        output_schema=output(
            window=obj(
                {
                    "enabled": {"type": "boolean"},
                    "state": string(64),
                    "cool_since": {"type": ["string", "null"]},
                    "last_open": {"type": ["object", "null"]},
                    "last_close": {"type": ["object", "null"]},
                },
                ("enabled", "state", "cool_since", "last_open", "last_close"),
            )
        ),
    )
    async def advisors(core, client, args):
        return {"status": "ok", "window": await engine(core).window_advisor.describe()}

    @registry.declare(
        "home_notifications",
        "List home notifications",
        "Home notification history. Use when checking which notices queued, waited, or were "
        "suppressed. Requires home read access. Returns up to 200 notices with tier, digest "
        "status and a paging cursor.",
        obj(
            {
                "since": string(64),
                "tier": {"type": "string", "enum": list(NOTIFICATION_TIERS)},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "cursor": string(64),
            }
        ),
        scope="home:read",
        memory=None,
        max_result_chars=250_000,
        output_schema=output(entries=array(), cursor={"type": ["string", "null"]}),
    )
    async def notifications(core, client, args):
        eng = engine(core)
        limit = args.get("limit", 100)
        since = timestamp(args.get("since"), "since", float("-inf"))
        cursor = cursor_value(args.get("cursor"), "home_notifications")
        rows, more = eng.notifications.list(since, args.get("tier"), limit, cursor)
        return {
            "status": "ok",
            "entries": [
                {**row, "at": iso(row["at"]), "digested_at": iso(row["digested_at"])}
                for row in rows
            ],
            "cursor": f"{rows[-1]['at']}/{rows[-1]['id']}" if more else None,
            "limit": limit,
            "truncated": more,
        }

    @registry.declare(
        "home_digest_preview",
        "Preview the home digest",
        "Upcoming home notification digest. Use when checking what the daily push would say. "
        "Requires home read access. Returns its local delivery time, grouped notices, "
        "suppression counts and the text that will be sent.",
        obj(),
        scope="home:read",
        memory=None,
        max_result_chars=500_000,
        output_schema=output(
            at=string(64),
            items=array(),
            lines=array(string()),
            push_lines=array(string()),
            uncertain_deliveries=array(),
            remaining={"type": "integer"},
        ),
    )
    async def digest_preview(core, client, args):
        eng = engine(core)
        if eng.advisor_db.path.is_file():
            await eng.dog_walks.refresh_digest()
        result = eng.notifications.preview()
        result["at"] = datetime.fromtimestamp(result["at"], eng.zone).isoformat()
        for entry in result["uncertain_deliveries"]:
            entry["at"] = datetime.fromtimestamp(entry["at"], eng.zone).isoformat()
        return result

    @registry.declare(
        "home_replay_preview",
        "Preview vacation lighting replay",
        "Vacation lighting schedule. Use when reviewing the lighting that would replay on a "
        "given local date. Requires home read access. Returns the source day, scheduled "
        "device actions and final offs.",
        obj({"date": LOCAL_DATE}),
        scope="home:read",
        memory=None,
        max_result_chars=500_000,
        output_schema=output(
            date=string(10),
            source_day={"type": ["string", "null"]},
            actions=array(),
            skipped_sessions=array(),
            reason=string(64),
        ),
    )
    async def replay_preview(core, client, args):
        eng = engine(core)
        try:
            day = (
                date.fromisoformat(args["date"])
                if "date" in args
                else datetime.fromtimestamp(eng.clock(), eng.zone).date()
            )
            result = eng.replay.preview(day)
        except (ValueError, OverflowError, OSError):
            raise CapabilityError(
                "invalid_arguments", "date must be a valid local calendar date"
            ) from None
        return {
            "status": "ok",
            **result,
            "actions": [
                {**action, "at": datetime.fromtimestamp(action["at"], eng.zone).isoformat()}
                for action in result["actions"]
            ],
        }

    @registry.declare(
        "home_journal",
        "Read the home journal",
        "Home activity journal and context. Use when tracing occupancy, dog activity, device "
        "changes, routine runs or overrides. Requires home read access. Accepts ISO times with "
        "offsets, kind, room and routine filters. Returns 500 rows at most and a paging cursor.",
        obj(
            {
                "since": string(64),
                "until": string(64),
                "kinds": {**array({"type": "string", "enum": list(KINDS)}), "maxItems": len(KINDS)},
                "room": string(200),
                "routine": string(64),
                "limit": LIMIT,
                "cursor": string(64),
            }
        ),
        scope="home:read",
        memory=None,
        memory_optout=JOURNAL_MEMORY_OPTOUT,
        max_result_chars=500_000,
        output_schema=output(entries=array(), cursor={"type": ["string", "null"]}),
    )
    async def journal(core, client, args):
        start, stop = time_range(args, "since", "until")
        limit = args.get("limit", 100)
        eng = engine(core)
        query = dict(
            since=start,
            until=stop,
            kinds=args.get("kinds"),
            room=args.get("room"),
            routine=args.get("routine"),
            limit=limit,
            cursor=cursor_value(args.get("cursor")),
        )
        rows, more = eng.journal.list(**query)
        if eng.advisor_db.path.is_file() and (
            not args.get("kinds") or "walk_signal" in args["kinds"]
        ):
            if args.get("room"):
                query["room"] = eng.journal.canonical_room(args["room"])

            def advisor_rows(db):
                return eng.journal.list(db=db, id_offset=ADVICE_ID_OFFSET, **query)

            extra, extra_more = await eng.advisor_db.run(advisor_rows)
            rows = sorted([*rows, *extra], key=lambda row: (row["at"], row["id"]), reverse=True)
            more = more or extra_more or len(rows) > limit
            rows = rows[:limit]
        entries, size, cursor = [], 0, None
        for row in rows:
            row_cursor = f"{row['at']}/{row['id']}"
            entry = {**row, "at": iso(row["at"])}
            size += len(json.dumps(entry))
            if size > JOURNAL_RESULT and entries:
                more = True
                break
            entries.append(entry)
            cursor = row_cursor
        return {
            "status": "ok",
            "entries": entries,
            "cursor": cursor if more else None,
            "limit": limit,
            "truncated": more,
        }

    @registry.declare(
        "home_day",
        "Play back a day at home",
        "Home journal day playback. Use when showing a past day or today minute by minute. "
        "Requires home read access and an optional local date (YYYY-MM-DD, defaults to today). "
        "Returns lamp and wall-switch levels, room visits, moments and solar times in elapsed "
        "local-day minutes.",
        obj({"date": LOCAL_DATE}),
        scope="home:read",
        memory=None,
        memory_optout=JOURNAL_MEMORY_OPTOUT,
        max_result_chars=DAY_RESULT_CHARS,
        output_schema=output(
            date=LOCAL_DATE,
            sunrise=NULLABLE_NUMBER,
            sunset=NULLABLE_NUMBER,
            now=NULLABLE_NUMBER,
            day_minutes=COUNT,
            lights=array(PLAYBACK_LIGHT),
            visits=array(PLAYBACK_VISIT),
            moments={**array(PLAYBACK_MOMENT), "maxItems": MAX_MOMENTS},
        ),
    )
    async def home_day(core, client, args):
        eng = engine(core)
        now = eng.clock()
        try:
            day = (
                date.fromisoformat(args["date"])
                if "date" in args
                else datetime.fromtimestamp(now, eng.zone).date()
            )
            start, end = day_bounds(day, eng.zone)
        except (ValueError, OverflowError, OSError):
            raise CapabilityError(
                "invalid_arguments", "date must be a valid local calendar date"
            ) from None
        rows = eng.journal.day_rows(start, end, now)
        return {
            "status": "ok",
            **day_playback(rows, day, now, eng.zone, eng.evaluator.location),
        }

    @registry.declare(
        "home_timing_replay",
        "Replay occupancy off delays",
        "Home occupancy off-delay replay. Use when comparing lighting time after a visit. "
        "Requires home read access and a bounded off-delay setting used by active occupancy. "
        "Returns estimated dark gaps, added lighting time and recent examples from 1–30 days "
        "(14 by default).",
        obj(
            {"variable": string(64), "days": {"type": "integer", "minimum": 1, "maximum": 30}},
            ("variable",),
        ),
        scope="home:read",
        memory=None,
        memory_optout=JOURNAL_MEMORY_OPTOUT,
        output_schema=output(
            current=NUMBER,
            min=NUMBER,
            max=NUMBER,
            days=NUMBER,
            visits=COUNT,
            assumed_visits=COUNT,
            known_from={"type": ["number", "null"]},
            options=array(TIMING_OPTION),
            examples={**array(TIMING_EXAMPLE), "maxItems": MAX_EXAMPLES},
        ),
    )
    async def home_timing_replay(core, client, args):
        eng = engine(core)
        variable = args["variable"]
        variables = eng.house.model["variables"]
        setting = variables.get(variable, {})
        rooms = [
            name
            for name, definition in variables.items()
            if definition["type"] == "occupancy" and definition["hold"] == {"var": variable}
        ]
        if not rooms or setting.get("type") != "setting" or setting.get("unit") != "duration":
            raise CapabilityError(
                "invalid_arguments",
                "variable must be an off-delay setting used by active occupancy",
            )
        if "min" not in setting or "max" not in setting:
            raise CapabilityError(
                "invalid_arguments", "The off-delay setting must have model min and max values"
            )
        now = eng.clock()
        start = now - args.get("days", 14) * DAY
        rows, changes, oldest = eng.journal.timing_rows(rooms, variable, start, now)
        return {
            "status": "ok",
            **timing_replay(
                rows,
                changes,
                current=eng.house.value(variable),
                minimum=setting["min"],
                maximum=setting["max"],
                start=start,
                now=now,
                oldest=oldest,
                zone=eng.zone,
            ),
        }

    @registry.declare(
        "home_journal_forget",
        "Forget a home journal range",
        "Home journal range deletion. Use when the owner asks to forget detailed activity within "
        "a range. Requires the owner client, routine approval access and two ISO times with "
        "offsets. "
        "Returns the number of detail rows deleted.",
        obj({"from": string(64), "to": string(64)}, ("from", "to")),
        scope="routines:approve",
        memory=None,
        memory_optout="Personal home activity stays in the home journal and learner.",
        tier="write",
        idempotent=True,
        timeout_s=30,
        output_schema=output(deleted={"type": "integer"}),
    )
    async def forget(core, client, args):
        if client != "owner":
            raise CapabilityError(
                "owner_required", "Only the owner can delete home journal entries"
            )
        start, stop = time_range(args, "from", "to")
        eng = engine(core)
        learner = eng.learner
        async with learner.feedback:
            deleted = learner.forget(start, stop)
            if eng.advisor_db.path.is_file():

                def forget_advisor(db):
                    with db:
                        return db.execute(
                            "DELETE FROM home_journal WHERE at>=? AND at<?", (start, stop)
                        ).rowcount

                deleted += await eng.advisor_db.run(forget_advisor)
            return {"status": "ok", "deleted": deleted}

    @registry.declare(
        "home_rhythms",
        "Read room and routine rhythms",
        "Home occupancy and routine rhythms. Use when reviewing typical room use or routine run "
        "times. Requires home read access. An optional room name filters occupancy. Returns "
        "weekday and weekend quarter-hour slots and plain summaries.",
        obj({"room": string(200)}),
        scope="home:read",
        memory=None,
        memory_optout="Personal home activity stays in the home journal and learner.",
        max_result_chars=500_000,
        output_schema=output(
            rooms=array(), routines=array(), computed={"type": ["string", "null"]}
        ),
    )
    async def rhythms(core, client, args):
        result = engine(core).learner.rhythms.list(args.get("room"))
        return {"status": "ok", **result, "computed": iso(result["computed"])}

    @registry.declare(
        "home_insights",
        "Read recent home insights",
        "Home learning insights. Use when reviewing recurring patterns or routine health. "
        "Requires home read access. Returns up to 100 unexpired findings with journal evidence.",
        obj(),
        scope="home:read",
        memory=None,
        memory_optout="Personal home activity stays in the home journal and learner.",
        max_result_chars=500_000,
        output_schema=output(insights=array()),
    )
    async def insights(core, client, args):
        eng = engine(core)
        rows = eng.store.db.execute(
            "SELECT * FROM home_insights WHERE expires>? "
            "ORDER BY created DESC,rowid DESC LIMIT 101",
            (eng.clock(),),
        ).fetchall()
        if eng.advisor_db.path.is_file():

            def advisor_insights(db):
                return db.execute(
                    "SELECT * FROM home_insights WHERE expires>? ORDER BY created DESC LIMIT 101",
                    (eng.clock(),),
                ).fetchall()

            extra = await eng.advisor_db.run(advisor_insights)
            rows = sorted([*rows, *extra], key=lambda row: row["created"], reverse=True)
        return {
            "status": "ok",
            "insights": [insight_row(row) for row in rows[:100]],
            "truncated": len(rows) > 100,
        }

    @registry.declare(
        "home_suggestions",
        "Read suggested home changes",
        "Suggested home settings and routines. Use when reviewing improvements the home learner "
        "found. Requires home read access. Accepts an optional status filter. Returns up to 50 "
        "suggestions with confidence, evidence and the proposed change.",
        obj({"status": STATUS}),
        scope="home:read",
        memory=None,
        memory_optout="Personal home activity stays in the home journal and learner.",
        max_result_chars=500_000,
        output_schema=output(suggestions=array()),
    )
    async def suggestions(core, client, args):
        db = engine(core).store.db
        where = "WHERE status=?" if "status" in args else ""
        rows = db.execute(
            f"SELECT * FROM home_suggestions {where} ORDER BY updated DESC,rowid DESC LIMIT 51",
            (args["status"],) if where else (),
        )
        results, size = [], 0
        truncated = False
        for row in rows:
            if len(results) == 50:
                truncated = True
                break
            result = suggestion_row(row)
            size += len(json.dumps(result))
            if size > JOURNAL_RESULT:
                truncated = True
                break
            results.append(result)
        return {"status": "ok", "suggestions": results, "truncated": truncated}

    @registry.declare(
        "home_suggestion_update",
        "Respond to a home suggestion",
        "Home suggestion feedback. Use when accepting, dismissing or snoozing a proposed change. "
        "Requires routine run access. Accepting uses the normal write and proposal permissions. "
        "Returns the updated suggestion and any setting, proposal or approval receipt.",
        obj({"id": string(64), "status": FEEDBACK, "note": string(500)}, ("id", "status")),
        scope="routines:run",
        memory=None,
        memory_optout="Personal home activity stays in the home journal and learner.",
        tier="write",
        idempotent=True,
        timeout_s=100,
        audit_hash_fields=frozenset({"note"}),
        max_result_chars=250_000,
        output_schema=output(suggestion=ANY, result={"type": ["object", "null"]}),
    )
    async def update(core, client, args):
        eng = engine(core)
        status, ident = args["status"], args["id"]
        db = eng.store.db
        async with eng.learner.feedback:
            row = db.execute("SELECT * FROM home_suggestions WHERE id=?", (ident,)).fetchone()
            if row is None:
                raise CapabilityError("not_found", "No suggestion has this id")
            if row["status"] == status:
                result = json.loads(row["receipt"]) if row["receipt"] else None
                return {"status": "ok", "suggestion": suggestion_row(row), "result": result}
            if row["status"] in {"accepted", "dismissed", "superseded"}:
                raise CapabilityError(
                    "suggestion_closed", "This suggestion has already been closed"
                )
            result = None
            if status == "accepted":
                result = await apply(core, client, eng, json.loads(row["proposed_change"]))
            # Record acceptance once the normal write or approval path succeeds.
            receipt = json.dumps(result) if result is not None else None
            with db:
                db.execute(
                    "UPDATE home_suggestions SET status=?,note=?,updated=?,dismissed_signature=?, "
                    "receipt=? WHERE id=?",
                    (
                        status,
                        args.get("note"),
                        eng.clock(),
                        row["signature"] if status == "dismissed" else None,
                        receipt,
                        ident,
                    ),
                )
            row = db.execute("SELECT * FROM home_suggestions WHERE id=?", (ident,)).fetchone()
            return {"status": "ok", "suggestion": suggestion_row(row), "result": result}

    @registry.declare(
        "home_learn_now",
        "Run the home learner now",
        "Run home learning on journal evidence. Use when refreshing insights or checking for "
        "repeated patterns. Requires routine run access and is limited to once every 10 minutes. "
        "Returns counts of insights, suggestions and sensor issues.",
        obj(),
        scope="routines:run",
        memory=None,
        memory_optout="Personal home activity stays in the home journal and learner.",
        tier="write",
        idempotent=False,
        timeout_s=30,
        output_schema=output(
            insights={"type": "integer"},
            suggestions={"type": "integer"},
            sensor_issues={"type": "integer"},
        ),
    )
    async def learn(core, client, args):
        eng = engine(core)
        async with eng.learner.feedback:
            return {"status": "ok", **await eng.learner.learn(eng.clock())}
