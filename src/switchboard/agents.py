"""Local agent presence, advisory claims and a short-lived inbox."""

import ctypes
import json
import os
import re
import sys
import time
from collections import Counter
from contextlib import contextmanager
from functools import cache

from .errors import CapabilityError
from .secretscan import looks_secret

SESSION_CHARS = r"[A-Za-z0-9._:-]{1,128}"
SESSION_PATTERN = rf"^{SESSION_CHARS}(?![\s\S])"
APP_SESSION_PATTERN = r"^local_[A-Za-z0-9-]{1,64}(?![\s\S])"
CUT_OFF = ("usage_limit", "process_ended")
STATES = ("working", "waiting", "idle", "ended")
CLAIM_KINDS = ("path", "worktree", "service", "card")
PATH_KINDS = {"path", "worktree"}
PIDLESS_TTL = 30 * 60
HEARTBEAT_TTL = 12 * 60 * 60
RETENTION = 7 * 24 * 60 * 60
SEND_LIMIT = 30
# A woken session reports back within seconds; after this it is offered to someone else.
WAKE_RETRY = 10 * 60
WAKE_OFFERS = 3
WAKE_LIMIT = 8
HOUR = 60 * 60
LIST_LIMIT = 50
RESULT_BUDGET = 475_000
CARD = re.compile(r"[A-Za-z0-9_.-]+#[1-9][0-9]*")
REPO = re.compile(r"[A-Za-z0-9_.-]+")
AGENT_ADDRESS = re.compile(rf"[A-Za-z0-9_.-]+:{SESSION_CHARS}")
HELLO_FIELDS = ("model", "host_session", "cwd", "repo", "branch", "card", "doing", "state")
PREVIEW_FIELDS = ("agent_id", "kind", "repo", "card", "doing", "last_seen")


class ProcBSDInfo(ctypes.Structure):
    # Darwin sys/proc_info.h, struct proc_bsdinfo (PROC_PIDTBSDINFO).
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("exit_status", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("ppid", ctypes.c_uint32),
        ("uid", ctypes.c_uint32),
        ("other_ids", ctypes.c_uint32 * 6),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        ("other_info", ctypes.c_uint32 * 6),
        ("start_sec", ctypes.c_uint64),
        ("start_usec", ctypes.c_uint64),
    ]


@cache
def proc_pidinfo():
    if sys.platform != "darwin":
        return None
    try:
        lookup = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    except (OSError, AttributeError):
        return None
    lookup.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lookup.restype = ctypes.c_int
    return lookup


def process_start(pid):
    """Return the start time in Unix microseconds for a running same-UID process."""
    lookup = proc_pidinfo()
    if lookup is None:
        return None
    info = ProcBSDInfo()
    size = ctypes.sizeof(info)
    if lookup(pid, 3, 0, ctypes.byref(info), size) != size:
        return None
    if info.pid != pid or info.uid != os.getuid() or info.status == 5 or not info.start_sec:
        return None
    return info.start_sec * 1_000_000 + info.start_usec


def migrate(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            agent_id TEXT PRIMARY KEY, kind TEXT NOT NULL, session TEXT NOT NULL,
            model TEXT, pid INTEGER, pid_start INTEGER, host_session TEXT, cwd TEXT,
            repo TEXT, branch TEXT, card TEXT, doing TEXT, state TEXT NOT NULL,
            since REAL NOT NULL, last_seen REAL NOT NULL, ended_at REAL
        );
        CREATE TABLE IF NOT EXISTS agent_claims (
            agent_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
            exclusive INTEGER NOT NULL, created REAL NOT NULL,
            PRIMARY KEY(agent_id, kind, target)
        );
        CREATE TABLE IF NOT EXISTS agent_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, from_agent TEXT NOT NULL,
            recipient TEXT NOT NULL, text TEXT NOT NULL, created REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS agent_messages_rate ON agent_messages(from_agent, created);
        CREATE INDEX IF NOT EXISTS agent_messages_to ON agent_messages(recipient, created);
        CREATE INDEX IF NOT EXISTS agent_messages_age ON agent_messages(created);
        CREATE TABLE IF NOT EXISTS agent_message_reads (
            message_id INTEGER NOT NULL, agent_id TEXT NOT NULL,
            PRIMARY KEY(message_id, agent_id)
        );
        CREATE TABLE IF NOT EXISTS agent_cutoffs (
            agent_id TEXT PRIMARY KEY, reason TEXT NOT NULL, at REAL NOT NULL,
            offered REAL, offers INTEGER NOT NULL DEFAULT 0
        );
    """)
    if "app_session" not in {row["name"] for row in db.execute("PRAGMA table_info(agents)")}:
        db.execute("ALTER TABLE agents ADD COLUMN app_session TEXT")


def agent_id(client, args):
    # Agents also pass the agent ID that agents_hello returned.
    return f"{client}:{args['session'].removeprefix(client + ':')}"


def sanitize_text(value, limit):
    from .domains.common import sanitize_text as sanitize

    return sanitize(value, limit)


def clean_path(value):
    # Preserve spaces inside real filenames.
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value)


def canonical_path(value):
    path = clean_path(value)
    if not os.path.isabs(path):
        raise CapabilityError("invalid_arguments", "Claim paths must be absolute")
    path = os.path.realpath(path)
    roots = (os.path.realpath(os.path.expanduser("~")), os.path.realpath("/Volumes"))
    if not any(os.path.commonpath((path, root)) == root for root in roots):
        raise CapabilityError("resource_denied", "Claim paths must be under home or /Volumes")
    if len(path) > 1024:
        raise CapabilityError("invalid_arguments", "Resolved claim path is too long")
    return path


def target_for(kind, value):
    if kind in PATH_KINDS:
        return canonical_path(value)
    target = sanitize_text(value, 1024)
    if not target or (kind == "card" and not CARD.fullmatch(target)):
        raise CapabilityError(
            "invalid_arguments", "Provide a service name or a card as repo#number"
        )
    return target


def overlaps(kind, target, claim):
    other = claim["target"]
    if kind in PATH_KINDS and claim["kind"] in PATH_KINDS:
        return os.path.commonpath((target, other)) in (target, other)
    return kind == claim["kind"] and target == other


def address(value, live):
    value = sanitize_text(value, 256)
    if value == "all":
        return value
    kind, _, name = value.partition(":")
    pattern = {"agent": AGENT_ADDRESS, "card": CARD, "repo": REPO}.get(kind)
    if pattern and pattern.fullmatch(name):
        return value
    # A bare agent ID or session ID is clear when exactly one live agent has it.
    name = value.removeprefix("agent:")
    matches = [
        row["agent_id"] for row in live.values() if name in (row["agent_id"], row["session"])
    ]
    if len(matches) == 1:
        return f"agent:{matches[0]}"
    raise CapabilityError("invalid_arguments", "Use agent:<id>, card:<repo#n>, repo:<name> or all")


def addresses(agent):
    values = ["all", f"agent:{agent['agent_id']}"]
    values.extend(f"{key}:{agent[key]}" for key in ("card", "repo") if agent[key])
    return values


def prose(value, limit):
    value = sanitize_text(value, limit)
    return "[REDACTED:secret]" if looks_secret(value) else value


def claim_row(row):
    return {**dict(row), "exclusive": bool(row["exclusive"])}


class Agents:
    def __init__(self, db, *, clock=time.time, get_process_start=process_start):
        self.db = db
        self.clock = clock
        self.get_process_start = get_process_start

    @contextmanager
    def snapshot(self):
        # One transaction covers expiry, overlap checks, writes and read receipts.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            yield now, self.sweep(now)

    def sweep(self, now):
        live = {}
        for row in self.db.execute(
            "SELECT * FROM agents WHERE ended_at IS NULL ORDER BY last_seen DESC, agent_id"
        ).fetchall():
            if self.is_live(row, now):
                live[row["agent_id"]] = dict(row)
            else:
                self.end(row, now, cut_off=self.process_gone(row))
        cutoff = now - RETENTION
        self.db.execute(
            "DELETE FROM agent_message_reads WHERE message_id IN "
            "(SELECT id FROM agent_messages WHERE created <= ?)",
            (cutoff,),
        )
        self.db.execute("DELETE FROM agent_messages WHERE created <= ?", (cutoff,))
        self.db.execute("DELETE FROM agents WHERE ended_at <= ?", (cutoff,))
        self.db.execute(
            "DELETE FROM agent_cutoffs WHERE at <= ? "
            "OR agent_id NOT IN (SELECT agent_id FROM agents)",
            (cutoff,),
        )
        return live

    def process_gone(self, row):
        return (
            row["pid"] is not None
            and row["pid_start"] is not None
            and self.get_process_start(row["pid"]) != row["pid_start"]
        )

    def is_live(self, row, now):
        age = now - row["last_seen"]
        if row["pid"] is None:
            return age < PIDLESS_TTL
        return (
            age < HEARTBEAT_TTL
            and row["pid_start"] is not None
            and self.get_process_start(row["pid"]) == row["pid_start"]
        )

    def maintain(self):
        with self.snapshot():
            pass

    def end(self, row, now, *, cut_off=False):
        ident = row["agent_id"]
        # Only a session the desktop app can reopen is worth waking.
        if cut_off and row["app_session"] and row["state"] in ("working", "waiting"):
            self.mark_cut_off(ident, "process_ended", now)
        self.db.execute(
            "UPDATE agents SET state='ended', since=?, ended_at=? "
            "WHERE agent_id=? AND ended_at IS NULL",
            (now, now, ident),
        )
        self.db.execute("DELETE FROM agent_claims WHERE agent_id=?", (ident,))

    def mark_cut_off(self, ident, reason, now):
        self.db.execute(
            "INSERT OR REPLACE INTO agent_cutoffs(agent_id, reason, at) VALUES (?, ?, ?)",
            (ident, reason, now),
        )
        if reason == "usage_limit":
            # The limit is still on, so an earlier offer could not have worked.
            self.db.execute(
                "UPDATE agent_cutoffs SET offered=NULL, offers=0 WHERE reason=?", (reason,)
            )

    def app_session(self, args, previous, pid, live):
        """The desktop app's address for this session.

        A helper started inside a session inherits its environment, address included, so an
        address stays with the live process that already has it.
        """
        value = args.get("app_session", previous.get("app_session"))
        holders = (other for other in live.values() if other["app_session"] == value)
        if value is None or any(other["pid"] != pid for other in holders):
            return None
        return value

    def resumed(self, ident, app_session):
        """This session is at work again, under this ID or an earlier one."""
        self.db.execute(
            "DELETE FROM agent_cutoffs WHERE agent_id=? OR agent_id IN "
            "(SELECT agent_id FROM agents WHERE app_session=?)",
            (ident, app_session),
        )

    def hand_out(self, now):
        """Cut-off sessions for one caller to wake, then nobody else for a while."""
        rows = [
            dict(row)
            for row in self.db.execute(
                "SELECT c.agent_id, a.app_session, c.reason, c.at, a.repo, a.card, a.doing "
                "FROM agent_cutoffs AS c JOIN agents AS a ON a.agent_id=c.agent_id "
                "WHERE a.app_session IS NOT NULL AND c.offers < ? "
                "AND (c.offered IS NULL OR c.offered <= ?) "
                "ORDER BY c.at DESC, c.agent_id LIMIT ?",
                (WAKE_OFFERS, now - WAKE_RETRY, WAKE_LIMIT),
            )
        ]
        self.db.executemany(
            "UPDATE agent_cutoffs SET offered=?, offers=offers+1 WHERE agent_id=?",
            ((now, row["agent_id"]) for row in rows),
        )
        return rows

    def hello(self, client, args):
        ident = agent_id(client, args)
        with self.snapshot() as (now, live):
            previous = live.pop(ident, None)
            if previous is None:
                ended = self.db.execute(
                    "SELECT * FROM agents WHERE agent_id=?", (ident,)
                ).fetchone()
                previous = dict(ended) if ended else {}
            row = {key: previous.get(key) for key in HELLO_FIELDS}
            for key in HELLO_FIELDS:
                if key in args:
                    value = args[key]
                    if key == "cwd":
                        row[key] = clean_path(value) or None
                    else:
                        row[key] = prose(value, 200) or None
            pid = args.get("pid", previous.get("pid"))
            pid_start = self.get_process_start(pid) if "pid" in args else previous.get("pid_start")
            if previous and (pid, pid_start) != (previous["pid"], previous["pid_start"]):
                self.db.execute("DELETE FROM agent_claims WHERE agent_id=?", (ident,))
            state = row["state"] if row["state"] in STATES[:-1] else "idle"
            since = previous["since"] if previous and state == previous["state"] else now
            record = {
                **row,
                "agent_id": ident,
                "kind": client,
                "session": ident.partition(":")[2],
                "pid": pid,
                "pid_start": pid_start,
                "app_session": self.app_session(args, previous, pid, live),
                "state": state,
                "since": since,
                "last_seen": now,
                "ended_at": None,
            }
            fields = ", ".join(record)
            values = ", ".join(f":{key}" for key in record)
            updates = ", ".join(f"{key}=excluded.{key}" for key in record if key != "agent_id")
            self.db.execute(
                f"INSERT INTO agents ({fields}) VALUES ({values}) "
                f"ON CONFLICT(agent_id) DO UPDATE SET {updates}",
                record,
            )
            cut_off = []
            if "stopped" in args:
                self.mark_cut_off(ident, args["stopped"], now)
            elif args.get("state") == "working":
                self.resumed(ident, record["app_session"])
                # Only a session the app started can message the others.
                if "app_session" in args and record["app_session"]:
                    cut_off = self.hand_out(now)
            others = [{key: other[key] for key in PREVIEW_FIELDS} for other in live.values()]
            conflicts = [
                other["agent_id"]
                for other in live.values()
                if (row["card"] and row["card"] == other["card"])
                or (
                    row["repo"]
                    and row["branch"]
                    and (row["repo"], row["branch"]) == (other["repo"], other["branch"])
                )
            ]
            summary = Counter(other["kind"] for other in live.values())
            if self.is_live(record, now):
                summary[client] += 1
            return {
                "status": "ok",
                "agent_id": ident,
                "others": others[:12],
                "conflicts": conflicts[:LIST_LIMIT],
                "summary": dict(summary),
                "unread": self.unread(record),
                "cut_off": cut_off,
                "truncated": len(others) > 12 or len(conflicts) > LIST_LIMIT,
            }

    def bye(self, client, args):
        with self.snapshot() as (now, live):
            if row := live.get(agent_id(client, args)):
                self.end(row, now, cut_off=args.get("cut_off", False))
        return {"status": "done"}

    def list(self, args):
        with self.snapshot() as (_, live):
            filters = {
                key: sanitize_text(args[key], 200)
                for key in ("repo", "card", "kind")
                if key in args
            }
            agents = list(live.values())
            if args.get("include_ended"):
                agents.extend(
                    map(
                        dict,
                        self.db.execute(
                            "SELECT * FROM agents WHERE ended_at IS NOT NULL "
                            "ORDER BY ended_at DESC, agent_id"
                        ),
                    )
                )
            agents = [
                row for row in agents if all(row[key] == value for key, value in filters.items())
            ]
            shown = []
            remaining = RESULT_BUDGET
            for row in agents[:LIST_LIMIT]:
                row["claims"] = []
                row["claims_truncated"] = False
                remaining -= len(json.dumps(row)) + 2
                if remaining < 0:
                    break
                claims = self.db.execute(
                    "SELECT kind, target, exclusive, created FROM agent_claims WHERE agent_id=? "
                    "ORDER BY created, kind, target LIMIT ?",
                    (row["agent_id"], LIST_LIMIT + 1),
                ).fetchall()
                for claim in claims[:LIST_LIMIT]:
                    claim = claim_row(claim)
                    size = len(json.dumps(claim)) + 2
                    if size > remaining:
                        break
                    row["claims"].append(claim)
                    remaining -= size
                row["claims_truncated"] = len(claims) > len(row["claims"])
                shown.append(row)
            return {
                "status": "ok",
                "agents": shown,
                "summary": dict(Counter(row["kind"] for row in agents)),
                "truncated": len(agents) > len(shown)
                or any(row["claims_truncated"] for row in shown),
            }

    @staticmethod
    def require_live(live, ident):
        if ident not in live:
            raise CapabilityError("not_found", "Session is not live. Call agents_hello first.")
        return live[ident]

    def claim(self, client, args):
        ident = agent_id(client, args)
        kind = args["kind"]
        target = target_for(kind, args["target"])
        exclusive = args.get("exclusive", False)
        with self.snapshot() as (now, live):
            self.require_live(live, ident)
            conflicts = [
                claim_row(row)
                for row in self.db.execute(
                    "SELECT * FROM agent_claims WHERE agent_id != ? "
                    "ORDER BY created, agent_id, kind, target",
                    (ident,),
                )
                if overlaps(kind, target, row)
            ]
            blocked = exclusive and bool(conflicts)
            if not blocked:
                self.db.execute(
                    "INSERT INTO agent_claims VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(agent_id, kind, target) DO UPDATE SET "
                    "exclusive=excluded.exclusive",
                    (ident, kind, target, exclusive, now),
                )
            shown = conflicts[:LIST_LIMIT]
            overflow = len(json.dumps(shown)) - RESULT_BUDGET
            while overflow > 0:
                overflow -= len(json.dumps(shown.pop())) + 2
            return {
                "status": "denied" if blocked else "ok",
                "target": target,
                "conflicts": shown,
                "truncated": len(conflicts) > len(shown),
            }

    def release(self, client, args):
        ident = agent_id(client, args)
        with self.snapshot():
            if "target" not in args:
                rows = self.db.execute("DELETE FROM agent_claims WHERE agent_id=?", (ident,))
            else:
                target = sanitize_text(args["target"], 1024)
                path = clean_path(args["target"])
                path = os.path.realpath(path) if os.path.isabs(path) else None
                rows = self.db.execute(
                    "DELETE FROM agent_claims WHERE rowid = ("
                    "SELECT rowid FROM agent_claims WHERE agent_id=? AND "
                    "(CASE WHEN kind IN ('path', 'worktree') THEN target=? ELSE target=? END) "
                    "ORDER BY created DESC, kind LIMIT 1)",
                    (ident, path, target),
                )
            return {"status": "done", "released": rows.rowcount}

    def send(self, client, args):
        ident = agent_id(client, args)
        text = prose(args["text"], 2000)
        if not text:
            raise CapabilityError("invalid_arguments", "Message text is required")
        with self.snapshot() as (now, live):
            self.require_live(live, ident)
            recipient = address(args["to"], live)
            sent = self.db.execute(
                "SELECT COUNT(*) FROM agent_messages WHERE from_agent=? AND created>?",
                (ident, now - HOUR),
            ).fetchone()[0]
            if sent >= SEND_LIMIT:
                return {"status": "denied", "reason": "Rate limit of 30 messages per hour"}
            row = self.db.execute(
                "INSERT INTO agent_messages(from_agent, recipient, text, created) "
                "VALUES (?, ?, ?, ?)",
                (ident, recipient, text, now),
            )
            return {
                "status": "ok",
                "id": row.lastrowid,
                "reaches": sum(recipient in addresses(agent) for agent in live.values()),
            }

    def unread_query(self, agent, selector, suffix="", values=()):
        targets = addresses(agent)
        placeholders = ", ".join("?" for _ in targets)
        return self.db.execute(
            f"SELECT {selector} FROM agent_messages AS m WHERE m.recipient IN ({placeholders}) "
            "AND NOT EXISTS (SELECT 1 FROM agent_message_reads AS r "
            "WHERE r.message_id=m.id AND r.agent_id=?) " + suffix,
            (*targets, agent["agent_id"], *values),
        )

    def unread(self, agent):
        return self.unread_query(agent, "COUNT(*)").fetchone()[0]

    def inbox(self, client, args):
        ident = agent_id(client, args)
        limit = args.get("limit", 20)
        with self.snapshot() as (_, live):
            agent = self.require_live(live, ident)
            rows = self.unread_query(
                agent,
                'id, from_agent AS "from", recipient AS "to", text, created',
                "ORDER BY created, id LIMIT ?",
                (limit + 1,),
            ).fetchall()
            self.db.executemany(
                "INSERT INTO agent_message_reads VALUES (?, ?)",
                ((row["id"], ident) for row in rows[:limit]),
            )
            return {
                "status": "ok",
                "messages": [dict(row) for row in rows[:limit]],
                "limit": limit,
                "truncated": len(rows) > limit,
            }
