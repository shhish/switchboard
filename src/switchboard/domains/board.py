"""The shared Slate board: discovery, cards and allowlisted writes."""

from ..approvals import APPROVAL_ID_PATTERN
from ..protocol import MCP_WAIT_SLICE_S
from ..schema import obj, string
from .common import array

COLUMNS = ("Ideas", "Up next", "In progress", "Needs you", "Done")

B = {"type": "boolean"}
ID = {"type": "integer", "minimum": 1}
S = string(200)
COLUMN = {"type": "string", "enum": list(COLUMNS)}
CARD_REF = string(240)
CARD_TITLE = {
    **string(70),
    "description": "Name the work in at most 70 characters.",
    "x-maxLengthHint": "put the rest in body",
}
CARD_BODY = {
    "type": "string",
    "maxLength": 8000,
    "description": "At most 8000 characters. Add short context, a blank line, then details.",
    "x-maxLengthHint": "put the rest in a card comment",
}
CARD_SUMMARY = {**string(140), "description": "One line about the card or its current progress."}
CARD_STEP = obj(
    {"label": string(60), "state": {"type": "string", "enum": ["todo", "doing", "done"]}},
    ("label", "state"),
)
CARD_STEPS = {**array(CARD_STEP), "maxItems": 10}
CARD_LINKS = {
    **array(
        obj(
            {
                "label": string(40),
                "url": {**string(2048), "description": "Absolute HTTP or HTTPS URL"},
                "card": {**CARD_REF, "description": "Slate reference in repo#number form"},
            },
            ("label",),
        )
    ),
    "maxItems": 6,
}
CARD_PROGRESS_INPUTS = {
    "summary": CARD_SUMMARY,
    "steps": {
        **CARD_STEPS,
        "description": "Replace the checklist. Use unique labels and at most one doing step.",
    },
    "step": {
        **CARD_STEP,
        "description": "Update by label or append. Applied after steps when both are supplied.",
    },
    "links": {
        **CARD_LINKS,
        "description": "One destination per link. Replace matching labels in place and append new "
        "labels. Drop the oldest entries past six.",
    },
}
ASK_PROMPT = {
    **string(120),
    "description": "One standalone sentence or question, at most 120 characters. The owner "
    "should be able to answer without opening the card. Put context in detail and checks in "
    "evidence.",
    "x-maxLengthHint": "put the rest in detail",
}
ASK_DETAIL = {
    **string(400),
    "description": "Brief context for the question, at most 400 characters. Put extended "
    "context in the card body and checks in evidence.",
    "x-maxLengthHint": "put the rest in the card body",
}
NULL_TEXT = {"type": ["string", "null"], "maxLength": 200}
ASK_ID = {**string(20), "pattern": r"^ask_[0-9a-f]{16}$"}
LOCAL_ID = {**string(32), "pattern": r"^[a-z0-9][a-z0-9_-]{0,31}$"}
ASK_KIND_FIELDS = {
    "confirm": ("yes_label", "no_label", "recommended", "destructive", "action"),
    "choice": ("options", "multiple", "allow_other", "recommended"),
    "text": (),
    "form": ("fields",),
    "plan": ("steps", "destructive"),
    "secret": ("destination",),
}
ASK_KIND_ONLY_FIELDS = frozenset(field for fields in ASK_KIND_FIELDS.values() for field in fields)
KIND = {"type": "string", "enum": list(ASK_KIND_FIELDS)}
ACTION_TYPE = {
    "type": "string",
    "enum": [
        "grant_scope",
        "grant_scopes",
        "add_ask_media_root",
        "add_secret_destination",
        "run_as_root",
        "approve_routine",
    ],
}
SECRET_STORE = {"type": "string", "enum": ["keychain", "file"]}
SECRET_CHARSET = {"type": "string", "enum": ["hex", "alnum", "base64url", "printable"]}
SECRET_LENGTH = {"type": "integer", "minimum": 1, "maximum": 4096}
# A destination an agent proposes; the owner's Yes adds it to the hand-over allowlist.
HANDOVER = obj(
    {
        "name": LOCAL_ID,
        "label": string(80),
        "store": SECRET_STORE,
        "service": {**string(72), "pattern": r"^homelab\.[a-z0-9][a-z0-9._-]{0,62}$"},
        "charset": SECRET_CHARSET,
        "min_length": SECRET_LENGTH,
        "max_length": SECRET_LENGTH,
    },
    ("name", "label"),
)
ROOT_STEPS = {
    **array({**array({"type": "string", "maxLength": 4096}), "minItems": 1, "maxItems": 64}),
    "minItems": 1,
    "maxItems": 5,
}
ROOT_ARGS = {"type": "object"}
# Used when the asker's reason is too long for a prompt; the reason is then the detail.
ROOT_PROMPT = "Approve this root request?"
ROOT_KEY = obj(
    {"name": {**string(40), "pattern": r"^[A-Za-z0-9 ._-]+$"}, "x963": string(88)}, ("name", "x963")
)
ROOT_TIMEOUT = {"type": "integer", "minimum": 5, "maximum": 7200}
ACTION = obj(
    {
        "type": ACTION_TYPE,
        "client": string(64),
        "scope": string(100),
        "grants": {
            **array(obj({"client": string(64), "scope": string(100)}, ("client", "scope"))),
            "minItems": 2,
            "maxItems": 8,
        },
        "path": string(1024),
        "recipe": string(41),
        "args": ROOT_ARGS,
        "steps": ROOT_STEPS,
        "timeout": ROOT_TIMEOUT,
        "manage": {"type": "string", "enum": ["add-key", "update-recipes", "update-helper"]},
        "key": ROOT_KEY,
        "handover": HANDOVER,
        "routine": string(64),
        "enable_token": string(26),
        "reason": string(200),
        "hash": {**string(64), "pattern": "^[0-9a-f]{64}$"},
    },
    ("type",),
)
ACTION["description"] = (
    "Confirm asks only. Owner yes applies a scope/picture-root/secret-destination change "
    "or routine approval, or sends a phone-signed root request. "
    "Switchboard generates the summary. Routine activation and its single permission grant "
    "use a one-tap confirmation."
)
ACTION_RESULT = obj(
    {
        "type": {
            "type": "string",
            "enum": [*ACTION_TYPE["enum"], "approve_signin", "approve_capability"],
        },
        "approval_id": {**string(36), "pattern": APPROVAL_ID_PATTERN},
        "summary": string(400000),
        "routine": string(64),
        "hash": {**string(64), "pattern": "^[0-9a-f]{64}$"},
        "sign_payload": string(524288),
        "kind": {
            "type": "string",
            "enum": ["recipe", "custom", "add-key", "update-recipes", "update-helper"],
        },
        "recipe": string(41),
        "steps": {**ROOT_STEPS, "minItems": 0},
        "job": {**string(32), "pattern": "^[0-9a-f]{32}$"},
        "exit": {"type": "integer"},
        "output": {"type": "string", "maxLength": 4000},
        "changes": obj(
            {k: array(string(100)) for k in ("added", "removed", "changed")},
            ("added", "removed", "changed"),
        ),
        "result": {"type": "string", "enum": ["applied", "already", "failed", "running"]},
        "message": string(2000),
    },
    ("type", "summary"),
)
# Base64 plus the response envelope must fit the registry's 500,000 character cap.
ASK_MEDIA_MAX_BYTES = 360 * 1024
OPTION = obj(
    {"id": LOCAL_ID, "label": string(80), "detail": string(200), "image": string(4096)},
    ("id", "label"),
)
PICTURE = obj({"image": string(4096), "caption": string(120)}, ("image",))
STEP = obj(
    {"id": LOCAL_ID, "label": string(120), "detail": string(200), "optional": B},
    ("id", "label"),
)
EVIDENCE_VALUE = {
    **string(100),
    "type": ["string", "null"],
    "description": "Optional evidence value, up to 100 characters. Null means absent.",
    "x-maxLengthHint": "put supporting detail in the card body",
}
EVIDENCE = obj(
    {
        "label": {**string(100), "description": "Evidence label, up to 100 characters."},
        "value": EVIDENCE_VALUE,
        "state": {"type": "string", "enum": ["done", "failed", "pending"]},
    },
    ("label",),
)
WAIT_ARGS = {"ask_id": ASK_ID, "timeout_s": {"type": "integer", "minimum": 0, "maximum": 280}}
FIELD_OPTION = obj({"id": LOCAL_ID, "label": string(80)}, ("id", "label"))
FIELD = obj(
    {
        "id": LOCAL_ID,
        "label": string(80),
        "type": {
            "type": "string",
            "enum": ["text", "multiline", "number", "toggle", "choice", "date"],
        },
        "required": B,
        "placeholder": string(80),
        "options": {**array(FIELD_OPTION), "minItems": 2, "maxItems": 8},
    },
    ("id", "label", "type", "required"),
)
ANSWER = obj(
    {
        "signature": {
            **string(200),
            "description": (
                "Base64 DER signature over action.sign_payload bytes, from the paired phone."
            ),
        },
        "choice": {**array(LOCAL_ID), "maxItems": 8},
        "other": string(500),
        "text": string(4000),
        "note": string(1000),
        "approve": B,
        "steps": {**array(LOCAL_ID), "maxItems": 10},
        # Field IDs and value types are validated against the stored form in the handler.
        "values": {"type": "object"},
        # Secret asks only: the value goes to the allowlisted store and is never kept.
        "secret": {**string(4096), "description": "Secret asks only; never stored or echoed."},
        "decline": {"type": "boolean", "enum": [True]},
    }
)
# What an answer looks like once recorded: a secret ask keeps only whether one was provided.
ANSWER_OUT = obj(
    {
        **{k: v for k, v in ANSWER["properties"].items() if k not in {"secret", "decline"}},
        "provided": B,
    }
)
HANDOVER_OUT = obj(
    {
        "name": LOCAL_ID,
        "label": string(80),
        "store": SECRET_STORE,
        "where": string(300),
        "charset": SECRET_CHARSET,
        "min_length": SECRET_LENGTH,
        "max_length": SECRET_LENGTH,
        "replaces": B,
    },
    ("name", "label", "store", "where", "charset", "min_length", "max_length", "replaces"),
)
ASK_PROPERTIES = {
    "id": ASK_ID,
    "card": CARD_REF,
    "from": S,
    "kind": KIND,
    "prompt": string(300),
    "pictures": {
        **array(
            obj(
                {
                    "id": {"type": "string", "enum": ["pic1", "pic2", "pic3", "pic4"]},
                    "caption": {"type": ["string", "null"], "minLength": 1, "maxLength": 120},
                },
                ("id",),
            )
        ),
        "maxItems": 4,
    },
    "detail": {"type": ["string", "null"], "maxLength": 2000},
    "options": {
        **array(
            obj(
                {
                    "id": LOCAL_ID,
                    "label": string(80),
                    "detail": {"type": ["string", "null"], "maxLength": 200},
                    "image": B,
                },
                ("id", "label", "detail", "image"),
            )
        ),
        "maxItems": 8,
    },
    "multiple": B,
    "allow_other": B,
    "recommended": {"type": ["string", "null"], "maxLength": 32},
    "destructive": B,
    "fields": {
        **array(
            obj(
                {
                    **FIELD["properties"],
                    "placeholder": {"type": ["string", "null"], "maxLength": 80},
                    "options": {**array(FIELD_OPTION), "maxItems": 8},
                },
                FIELD["properties"],
            )
        ),
        "maxItems": 8,
    },
    "steps": {
        **array(obj({**STEP["properties"], "detail": NULL_TEXT}, STEP["properties"])),
        "maxItems": 10,
    },
    "evidence": {
        **array(
            obj(
                EVIDENCE["properties"],
                EVIDENCE["properties"],
            )
        ),
        "maxItems": 8,
    },
    "state": {"type": "string", "enum": ["open", "answered", "withdrawn"]},
    "created": string(80),
    "answered": {"type": ["string", "null"], "maxLength": 80},
    "answered_by": NULL_TEXT,
    "answer": {**ANSWER_OUT, "type": ["object", "null"]},
    "handover": {**HANDOVER_OUT, "type": ["object", "null"]},
    "answer_text": {"type": ["string", "null"], "maxLength": 600},
}
ASK = obj({**ASK_PROPERTIES, "action": ACTION_RESULT}, ASK_PROPERTIES)
ANSWERED_PROPERTIES = {
    "ask_id": ASK_ID,
    "card": CARD_REF,
    "from": S,
    "prompt": string(300),
    "answer_text": {"type": "string", "maxLength": 600},
    "answered": string(80),
    "answered_by": S,
}
COUNT = {"type": "integer", "minimum": 0}
SIGNED = {
    "ask_id": ASK_ID,
    "card": CARD_REF,
    "title": string(80),
    "asked_by": S,
    "answered": string(80),
    "result": {"type": "string", "enum": ["applied", "failed", "declined", "pending"]},
}
SIGNED = obj(SIGNED, SIGNED)

SUMMARY = {
    "card": CARD_REF,
    "repo": string(100),
    "number": ID,
    "title": {"type": "string", "maxLength": 200},
    "column": COLUMN,
    "state": {"type": "string", "enum": ["open", "closed"]},
    "updated": {"type": "string", "maxLength": 80},
    "url": {"type": "string", "maxLength": 600},
    "labels": {**array({"type": "string", "maxLength": 80}), "maxItems": 20},
    "claimed_by": NULL_TEXT,
    "last_note": NULL_TEXT,
    "last_actor": NULL_TEXT,
    "asks_open": {"type": "integer", "minimum": 0},
    "summary": {"type": "string", "maxLength": CARD_SUMMARY["maxLength"]},
    "summary_source": {"type": "string", "enum": ["stored", "derived"]},
    "steps": CARD_STEPS,
    "links": CARD_LINKS,
}
CARD = obj({**SUMMARY, "open_asks": {**array(ASK), "maxItems": 3}}, (*SUMMARY, "open_asks"))


def register(registry):
    def declare(
        name,
        title,
        description,
        inputs,
        fields,
        *,
        required=(),
        write=False,
        scope=None,
        timeout_s=180,
        service="gitea",
    ):
        async def handler(core, client, args):
            return await getattr(core.board, name.removeprefix("board_"))(client, args)

        registry.declare(
            name,
            title,
            description,
            obj(inputs, required),
            scope=scope or ("board:write" if write else "board:read"),
            tier="write" if write else "read",
            idempotent=not write,
            timeout_s=timeout_s,
            service=service,
            max_result_chars=500_000
            if name
            in {"board_list", "board_card", "board_answer", "board_ask_wait", "board_ask_media"}
            else 150_000,
            output_schema=obj(
                {"status": S, **fields}, ("status", *(key for key in fields if key != "truncated"))
            ),
            audit_hash_fields=frozenset(
                {
                    "title",
                    "body",
                    "note",
                    "prompt",
                    "detail",
                    "options",
                    "pictures",
                    "fields",
                    "steps",
                    "summary",
                    "step",
                    "links",
                    "evidence",
                    "answer",
                    "action",
                    "yes_label",
                    "no_label",
                    "recommended",
                }
            ),
            memory=None,
            memory_optout="Board cards and actor receipts are workflow state, not shared facts",
        )(handler)

    declare(
        "board_list",
        "Slate board",
        "Slate board: cards grouped in board order. Use when choosing or checking shared work. "
        "Requires board:read. Returns untrusted summaries, steps, links, claims, open asks and "
        "answers from the last 72 hours. Limit 1–250 (default 60) goes to Needs you and "
        "In progress first. Done is hidden unless requested, at most 15; closed issues count as "
        "Done. Partial views are marked.",
        {
            "project": {
                **string(201),
                "description": "Filter by repository name or configured-owner/name",
            },
            "column": COLUMN,
            "include_done": {**B, "description": "Include Done; defaults false"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 250},
        },
        {
            "board": obj(
                {"title": S, "url": {"type": "string", "maxLength": 600}}, ("title", "url")
            ),
            "columns": {
                **array(
                    obj(
                        {
                            "title": COLUMN,
                            "count": {"type": "integer", "minimum": 0},
                            "cards": {
                                **array(CARD),
                                "maxItems": 250,
                            },
                        },
                        ("title", "count", "cards"),
                    )
                ),
                "maxItems": 5,
            },
            "answered": {
                **array(obj({**ANSWERED_PROPERTIES, "action": ACTION_RESULT}, ANSWERED_PROPERTIES)),
                "maxItems": 10,
            },
            "needs_you": {"type": "integer", "minimum": 0},
            "truncated": B,
        },
    )
    declare(
        "board_card",
        "Slate card detail",
        "Slate card detail and discussion. Use when reading shared work before acting. "
        "Requires board:read and attached repo#number "
        "(owner/repo#number or general #number accepted). "
        "Returns untrusted summary, steps, links, up to 10 asks (open approvals first), body and "
        "latest 30 comments with headlines and bodies up to 1500 characters. "
        "Absent membership is not_found.",
        {"card": CARD_REF},
        {
            **SUMMARY,
            "asks": {**array(ASK), "maxItems": 10},
            "body": {"type": "string", "maxLength": 6000},
            "created": {"type": "string", "maxLength": 80},
            "comments": {
                **array(
                    obj(
                        {
                            "author": {"type": "string", "maxLength": 100},
                            "created": {"type": "string", "maxLength": 80},
                            "headline": {"type": "string", "maxLength": 120},
                            "body": {"type": "string", "maxLength": 1500},
                        },
                        ("author", "created", "headline", "body"),
                    )
                ),
                "maxItems": 30,
            },
            "truncated": B,
        },
        required=("card",),
    )
    declare(
        "board_add",
        "Add Slate card",
        "Slate card creation. Use when capturing an idea or follow-up. Requires board:write, "
        "allowlisted repo, title ≤70 and body ≤8000 characters. Include a one-line summary, steps "
        "and links when available. Defaults to general repo and Ideas. Done is unavailable. "
        "Returns untrusted card shape and duplicate flag. Non-idempotent except for matching "
        "open repo/title.",
        {
            "title": CARD_TITLE,
            "repo": string(201),
            "body": CARD_BODY,
            "column": {"type": "string", "enum": list(COLUMNS[:-1])},
            "summary": CARD_SUMMARY,
            "steps": CARD_PROGRESS_INPUTS["steps"],
            "links": {
                **CARD_LINKS,
                "description": "PRs, canvases, builds or related cards. One destination per link.",
            },
        },
        {**SUMMARY, "duplicate": B},
        required=("title",),
        write=True,
    )
    declare(
        "board_update",
        "Rename a Slate card",
        "Slate card title update. Use when refreshing an existing card's title. Requires "
        "board:write, an attached card in an allowlisted repository and a single-line title "
        "of up to 70 characters. Returns the untrusted updated card.",
        {"card": CARD_REF, "title": CARD_TITLE},
        SUMMARY,
        required=("card", "title"),
        write=True,
    )
    declare(
        "board_move",
        "Move Slate card",
        "Slate card movement and claiming. Use when starting, finishing or blocking work. "
        "Requires board:write, attached card and allowlisted repo. Needs you requires a note "
        "with an exact physical owner action (≤2000 characters). In progress claims the card. "
        "Done closes, other moves reopen. Notes post as comments. Update summary, steps or links "
        "(merge by label, 6 max). Returns untrusted card shape.",
        {
            "card": CARD_REF,
            "column": COLUMN,
            "note": {
                **string(2000),
                "description": "Required for Needs you: exactly what the owner must do",
            },
            **CARD_PROGRESS_INPUTS,
        },
        SUMMARY,
        required=("card", "column"),
        write=True,
    )
    declare(
        "board_comment",
        "Comment on Slate card",
        "Slate card progress comments. Use when recording progress or context. Requires "
        "board:write, attached card, allowlisted repo and body ≤4000 characters. Lead with a "
        "headline and aim for ≤400 characters. Posts with caller attribution. Update summary, "
        "steps or links (merge by label, 6 max). Returns comment ID and untrusted card shape. "
        "Non-idempotent.",
        {
            "card": CARD_REF,
            "body": {
                **string(4000),
                "description": "One-line headline, then optional details after a blank line. "
                "Aim for 400 characters. The maximum is 4000.",
                "x-maxLengthHint": "post the remaining details in a follow-up comment",
            },
            **CARD_PROGRESS_INPUTS,
        },
        {"comment_id": ID, **SUMMARY},
        required=("card", "body"),
        write=True,
    )
    declare(
        "board_ask",
        "Ask the owner on Slate",
        "Slate structured questions. Use when the owner must decide. Requires board:write, "
        "allowlisted open card, prompt ≤120 and detail ≤400. Confirm takes labels and action. "
        "Choice takes options, multiple and allow_other. Both take recommended. Confirm and "
        "plan take destructive. Form takes fields, plan steps, secret destination. Returns an "
        "untrusted ask and moves the card to Needs you (5 open max).",
        {
            "card": CARD_REF,
            "kind": KIND,
            "action": ACTION,
            "destination": {
                **LOCAL_ID,
                "description": "Secret asks only: an owner-allowlisted hand-over destination.",
            },
            "prompt": ASK_PROMPT,
            "pictures": {
                **array(PICTURE),
                "maxItems": 4,
                "description": "All kinds. PNG/JPEG up to 360 KiB. Errors list allowed roots.",
            },
            "detail": ASK_DETAIL,
            "options": {
                **array(OPTION),
                "minItems": 2,
                "maxItems": 8,
                "description": "Choice only",
            },
            "multiple": {**B, "description": "Choice only"},
            "allow_other": {**B, "description": "Choice only"},
            "recommended": {**LOCAL_ID, "description": "Confirm or choice option ID"},
            "yes_label": {**string(40), "description": "Confirm only"},
            "no_label": {**string(40), "description": "Confirm only"},
            "destructive": {**B, "description": "Confirm or plan"},
            "fields": {**array(FIELD), "minItems": 1, "maxItems": 8},
            "steps": {**array(STEP), "minItems": 1, "maxItems": 10},
            "evidence": {
                **array(EVIDENCE),
                "maxItems": 8,
                "description": "Up to eight evidence lines with a label and optional value/state.",
            },
        },
        {**SUMMARY, "ask": ASK},
        required=("card", "kind", "prompt"),
        write=True,
    )
    declare(
        "board_ask_media",
        "Slate ask picture",
        "Slate ask pictures. Use when viewing an option picture or an ask's own picture. "
        "Requires board:read, ask_id and option_id (option ID or pic1-pic4). "
        "Returns untrusted PNG or JPEG as base64, media type and byte count, "
        "up to 360 KiB; missing asks, options or pictures are not_found. History pictures "
        "are pruned after 30 days closed.",
        {
            "ask_id": ASK_ID,
            "option_id": {
                **LOCAL_ID,
                "description": "Option ID or pic1-pic4 for the ask's own pictures.",
            },
        },
        {
            "ask_id": ASK_ID,
            "option_id": LOCAL_ID,
            "media_type": {"type": "string", "enum": ["image/png", "image/jpeg"]},
            "bytes": {"type": "integer", "minimum": 1, "maximum": ASK_MEDIA_MAX_BYTES},
            "data_base64": string(4 * ((ASK_MEDIA_MAX_BYTES + 2) // 3)),
        },
        required=("ask_id", "option_id"),
    )
    declare(
        "board_answers",
        "Slate answer history",
        "Slate answer history: owner answers per day and signed root requests. Use when "
        "charting how often the owner is asked. Requires board:read; days 1–90 (default 30). "
        "Returns daily counts in the host's time zone (oldest first, zeros included), totals, "
        "and the 10 newest signed requests with an untrusted title and result. "
        "Never returns answers.",
        {"days": {"type": "integer", "minimum": 1, "maximum": 90}},
        {
            "days": {
                **array(
                    obj(
                        {"date": string(10), "answers": COUNT, "signed": COUNT},
                        ("date", "answers", "signed"),
                    )
                ),
                "maxItems": 90,
            },
            "total": COUNT,
            "total_signed": COUNT,
            "signed": {**array(SIGNED), "maxItems": 10},
        },
        timeout_s=15,
        service="switchboard",
    )
    declare(
        "board_ask_wait",
        "Wait for a Slate answer",
        "Slate ask waiting. Use when work can continue after an answer or root job. Requires "
        f"board:read and ask_id; timeout_s 0–280, clamped to {MCP_WAIT_SLICE_S}s per call "
        f"(default {MCP_WAIT_SLICE_S}s). Returns untrusted ask, waited_s and timed_out. "
        "If timed_out, call board_ask_wait with the returned retry arguments to continue. "
        "An answered root ask keeps waiting while its job runs.",
        WAIT_ARGS,
        {
            "ask": ASK,
            "waited_s": {"type": "number", "minimum": 0},
            "timed_out": B,
            "retry": {**obj(WAIT_ARGS, WAIT_ARGS), "type": ["object", "null"]},
        },
        required=("ask_id",),
        timeout_s=MCP_WAIT_SLICE_S + 5,
    )
    declare(
        "board_ask_withdraw",
        "Withdraw a Slate ask",
        "Slate ask withdrawal. Use when a question no longer matters. Requires board:write, "
        "allowlisted repo and an open ask created by this client. Capability approval asks close "
        "on resolution or expiry. Returns sanitized untrusted "
        "summary and withdrawn ask; comments and restores the prior column only after the "
        "last open ask, while the card remains open in Needs you. Non-idempotent.",
        {"ask_id": ASK_ID},
        {**SUMMARY, "ask": ASK},
        required=("ask_id",),
        write=True,
    )
    declare(
        "board_answer",
        "Answer a Slate ask",
        "Slate answers. Use when the owner answers an ask. Requires board:answer, allowlisted "
        "repo and another client's open ask (own add-key needs elevate:pair). Returns untrusted "
        "ask and action result. Yes applies scope, media-root, secret or routine actions. "
        "Yes/no resolves capability approvals. Root needs a signature. Stores secrets privately. "
        "Restores column. Non-idempotent.",
        {"ask_id": ASK_ID, "answer": ANSWER},
        {**SUMMARY, "ask": ASK},
        required=("ask_id", "answer"),
        write=True,
        scope="board:answer",
    )
    declare(
        "board_import_things",
        "Import Things board captures",
        "Things capture into Slate Ideas. Use when importing phone ideas now. "
        "Requires board:write, tasks:write, configured project, Git/Things allowlists and "
        "titles ≤70 characters. "
        "Returns up to 20 sanitized untrusted titles, completed/skipped counts and "
        "errors. Creates a missing project without an area and maps cards before completion. "
        "Unset or unavailable Things is quiet. Bounded reads may truncate.",
        {},
        {
            "imported": {
                **array(
                    obj(
                        {
                            "things_id": string(1000),
                            "card": CARD_REF,
                            "title": {"type": "string", "maxLength": 200},
                        },
                        ("things_id", "card", "title"),
                    )
                ),
                "maxItems": 20,
            },
            "completed": {"type": "integer", "minimum": 0, "maximum": 20},
            "skipped": {"type": "integer", "minimum": 0, "maximum": 800},
            "errors": {
                **array(
                    obj(
                        {
                            "things_id": {"type": ["string", "null"], "maxLength": 1000},
                            "code": string(80),
                            "message": string(200),
                        },
                        ("things_id", "code"),
                    )
                ),
                "maxItems": 20,
            },
            "truncated": B,
        },
        write=True,
    )
