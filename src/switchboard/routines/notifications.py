"""Durable home notifications delivered through Switchboard's alert outbox."""

import json
from datetime import datetime, timedelta

from .journal import journal_text
from .model import wall_time

DEFAULT_QUIET = {"from": "23:00", "to": "07:00"}
DEFAULT_DIGEST = "20:00"
RETENTION = 30 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS home_notifications (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL UNIQUE, at REAL NOT NULL, tier TEXT NOT NULL,
    group_key TEXT, title TEXT NOT NULL, message TEXT NOT NULL,
    state TEXT NOT NULL, deliver_at REAL, digested_at REAL, expires_at REAL);
CREATE INDEX IF NOT EXISTS home_notifications_at ON home_notifications(at DESC, id DESC);
CREATE INDEX IF NOT EXISTS home_notifications_key ON home_notifications(group_key, at DESC)
    WHERE state != 'suppressed';
CREATE INDEX IF NOT EXISTS home_notifications_pending ON home_notifications(deliver_at)
    WHERE state='deferred';
CREATE INDEX IF NOT EXISTS home_notifications_digest ON home_notifications(at)
    WHERE digested_at IS NULL AND state IN ('digest','suppressed');
CREATE TABLE IF NOT EXISTS home_digest_state (
    day TEXT PRIMARY KEY, at REAL NOT NULL);
-- Walk ids each digest counted. Its own table so older releases (which insert two
-- unnamed values into home_digest_state) keep working after a rollback.
CREATE TABLE IF NOT EXISTS home_digest_walk_receipts (
    day TEXT PRIMARY KEY, at REAL NOT NULL, walk_ids TEXT NOT NULL);
"""


class HomeNotifications:
    def __init__(self, engine):
        self.engine = engine
        self.db = engine.store.db
        self.db.executescript(SCHEMA)
        with self.db:
            for table, column, definition in (("home_notifications", "expires_at", "REAL"),):
                if column not in {
                    r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")
                }:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def settings(self):
        return self.engine.house.model.get("notifications", {})

    def quiet_end(self, now):
        quiet = self.settings().get("quiet", DEFAULT_QUIET)
        zone = self.engine.zone
        day = datetime.fromtimestamp(now, zone).date()
        for start_day in (day - timedelta(days=1), day):
            end_day = start_day + timedelta(days=quiet["from"] > quiet["to"])
            start = wall_time(start_day, quiet["from"], zone)
            end = wall_time(end_day, quiet["to"], zone)
            if start <= now < end:
                return end
        return None

    def enqueue(self, source, at, title, message, tier):
        self.engine.core.alerts.queue(
            source, {"kind": "routine", "title": title, "body": message, "tier": tier}, now=at
        )

    def add(
        self, source, title, message, *, tier="digest", group=None, cooldown=0, expires_at=None
    ):
        row = self.db.execute(
            "SELECT state FROM home_notifications WHERE source=?", (source,)
        ).fetchone()
        if row:
            return row["state"]
        now = self.engine.clock()
        title = journal_text(title, 80) or "Home"
        message = "\n".join(
            journal_text(line, 500) or "" for line in (message or "")[:500].splitlines()
        )
        group = journal_text(group, 200)
        quiet_end = self.quiet_end(now) if tier == "normal" else None
        if expires_at is not None and (quiet_end or now) >= expires_at:
            return "expired"
        previous = (
            group
            and cooldown
            and self.db.execute(
                "SELECT 1 FROM home_notifications "
                "WHERE group_key=? AND at>? AND state NOT IN ('suppressed','resolved')",
                (group, now - cooldown),
            ).fetchone()
        )
        if previous:
            state = "suppressed"
        elif tier == "digest":
            state = "digest"
        elif quiet_end is not None:
            state = "deferred"
        else:
            state = "queued"
            self.enqueue(source, now, title, message, tier)
        self.db.execute(
            "INSERT INTO home_notifications"
            "(source,at,tier,group_key,title,message,state,deliver_at,expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (source, now, tier, group, title, message, state, quiet_end, expires_at),
        )
        return state

    def resolve(self, group, *, commit=True):
        """A producer cleared a condition before its deferred notice was sent."""
        if group := journal_text(group, 200):
            self.db.execute(
                "UPDATE alert_outbox SET superseded_at=? WHERE delivered_at IS NULL "
                "AND failed_at IS NULL AND superseded_at IS NULL AND dedupe_key IN ("
                "SELECT source FROM home_notifications WHERE group_key=? "
                "AND state='queued' AND deliver_at IS NOT NULL)",
                (self.engine.clock(), group),
            )
            self.db.execute(
                "UPDATE home_notifications SET state='resolved' "
                "WHERE group_key=? AND (state='deferred' OR "
                "(state='queued' AND deliver_at IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM alert_outbox WHERE dedupe_key=home_notifications.source "
                "AND delivered_at IS NOT NULL)))",
                (group,),
            )
            if commit:
                self.db.commit()

    def digest_time(self, day):
        return wall_time(day, self.settings().get("digest_at", DEFAULT_DIGEST), self.engine.zone)

    def digest(self, cutoff, *, include_entries=False):
        groups = {}
        for row in self.db.execute(
            "SELECT * FROM home_notifications WHERE at<=? AND at>=? AND digested_at IS NULL "
            "AND state IN ('digest','suppressed') AND (expires_at IS NULL OR expires_at>?) "
            "ORDER BY at,id",
            (cutoff, cutoff - RETENTION, max(cutoff, self.engine.clock())),
        ):
            key = ("key", row["group_key"]) if row["group_key"] else ("title", row["title"])
            item = groups.setdefault(
                key, {"title": row["title"], "message": row["message"], "count": 0, "suppressed": 0}
            )
            if include_entries:
                item.setdefault("entries", []).append(
                    {field: row[field] for field in ("id", "title", "message", "state")}
                )
            item["count" if row["state"] == "digest" else "suppressed"] += 1
            if row["state"] == "digest":
                item.update(title=row["title"], message=row["message"])
        items = list(groups.values())
        lines = []
        for item in items:
            extra = max(0, item["count"] - 1) + item["suppressed"]
            message = " ".join(item["message"].split())[:130]
            line = f"{item['title']}: {message}".rstrip(": ")
            lines.append(line + (f" (+{extra} more)" if extra else ""))
        remaining = max(0, len(items) - 15)
        push_lines = lines[:15]
        if remaining:
            push_lines.append(f"and {remaining} more")
        return {"items": items, "remaining": remaining, "lines": lines, "push_lines": push_lines}

    def preview(self):
        now = self.engine.clock()
        day = datetime.fromtimestamp(now, self.engine.zone).date()
        if self.db.execute(
            "SELECT 1 FROM home_digest_state WHERE day=?", (day.isoformat(),)
        ).fetchone():
            day += timedelta(days=1)
        due = self.digest_time(day)
        uncertain = self.db.execute(
            "SELECT substr(dedupe_key, 13) AS date, channel, sending_at AS at FROM alert_outbox "
            "WHERE dedupe_key GLOB 'home-digest:*' AND last_error_code='uncertain' "
            "ORDER BY sending_at DESC, channel"
        ).fetchall()
        digest = self.digest(due, include_entries=True)
        summary, _ = self.walk_line(due)
        if summary:
            digest["lines"].append(summary)
            digest["push_lines"].append(summary)
        return {
            "status": "ok",
            "at": due,
            **digest,
            "uncertain_deliveries": [dict(row) for row in uncertain],
        }

    def tick(self):
        now = self.engine.clock()
        with self.db:
            self.db.execute("DELETE FROM home_notifications WHERE at<?", (now - RETENTION,))
            self.db.execute("DELETE FROM home_digest_state WHERE at<?", (now - RETENTION,))
            self.db.execute("DELETE FROM home_digest_walk_receipts WHERE at<?", (now - RETENTION,))
            if self.quiet_end(now) is None:
                rows = self.db.execute(
                    "SELECT * FROM home_notifications WHERE state='deferred' AND deliver_at<=?",
                    (now,),
                ).fetchall()
                for row in rows:
                    self.enqueue(row["source"], now, row["title"], row["message"], row["tier"])
                    self.db.execute(
                        "UPDATE home_notifications SET state='queued' WHERE id=?", (row["id"],)
                    )
            day = datetime.fromtimestamp(now, self.engine.zone).date()
            if now < self.digest_time(day):
                day -= timedelta(days=1)
            due = self.digest_time(day)
            if not self.db.execute(
                "INSERT OR IGNORE INTO home_digest_state VALUES (?,?)",
                (day.isoformat(), due),
            ).rowcount:
                return
            digest = self.digest(due)
            summary, walk_ids = self.walk_line(due)
            if summary:
                digest["push_lines"].append(summary)
            if digest["push_lines"]:
                self.enqueue(
                    f"home-digest:{day.isoformat()}",
                    now,
                    "Home digest",
                    "\n".join(digest["push_lines"]),
                    "digest",
                )
                if walk_ids:
                    self.db.execute(
                        "INSERT OR REPLACE INTO home_digest_walk_receipts VALUES (?,?,?)",
                        (day.isoformat(), due, json.dumps(walk_ids)),
                    )
                self.db.execute(
                    "UPDATE home_notifications SET digested_at=? WHERE at<=? "
                    "AND digested_at IS NULL AND state IN ('digest','suppressed') "
                    "AND (expires_at IS NULL OR expires_at>?)",
                    (now, due, now),
                )
        if walk_ids:
            try:
                self.engine.dog_walks.consume_digest(walk_ids)
            except Exception:  # noqa: BLE001 - the walk log must never break the digest
                pass

    def walk_line(self, due):
        """The digest's walks line. A walk-log failure never blocks other notices."""
        try:
            return self.engine.dog_walks.digest_line(due)
        except Exception:  # noqa: BLE001
            return None, []

    def list(self, since, tier, limit, cursor):
        sql = (
            "SELECT id,at,tier,group_key AS key,title,message,state,digested_at "
            "FROM home_notifications WHERE at>=?"
        )
        params = [since]
        if tier:
            sql += " AND tier=?"
            params.append(tier)
        if cursor:
            sql += " AND (at,id)<(?,?)"
            params.extend(cursor)
        rows = self.db.execute(
            sql + " ORDER BY at DESC,id DESC LIMIT ?", (*params, limit + 1)
        ).fetchall()
        return [dict(row) for row in rows[:limit]], len(rows) > limit
