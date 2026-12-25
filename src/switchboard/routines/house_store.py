"""Durable current values, occupancy evidence, period decisions and history."""

import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS house_values (
    name TEXT PRIMARY KEY, definition TEXT NOT NULL, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS house_history (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, at REAL NOT NULL, record TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS house_history_name_at ON house_history(name, at DESC, id DESC);
CREATE INDEX IF NOT EXISTS house_history_at ON house_history(at);
CREATE TABLE IF NOT EXISTS house_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, definition TEXT NOT NULL,
    previous TEXT NOT NULL, value TEXT NOT NULL, cause TEXT NOT NULL, ancestor TEXT, at REAL);
"""

RETENTION_S = 90 * 86400
MAX_HISTORY = 5000


class HouseStore:
    def __init__(self, storage, changed=lambda: None):
        self.db = storage.db
        self.changed = changed
        self.db.executescript(SCHEMA)
        if "at" not in {row["name"] for row in self.db.execute("PRAGMA table_info(house_outbox)")}:
            with self.db:
                self.db.execute("ALTER TABLE house_outbox ADD COLUMN at REAL")

    def load(self):
        return {
            row["name"]: (row["definition"], json.loads(row["record"]))
            for row in self.db.execute("SELECT * FROM house_values")
        }

    def prune(self, now):
        with self.db:
            self.db.execute("DELETE FROM house_history WHERE at < ?", (now - RETENTION_S,))

    def remove(self, name):
        with self.db:
            self.db.execute("DELETE FROM house_values WHERE name=?", (name,))
            self.db.execute("DELETE FROM house_outbox WHERE name=?", (name,))
        self.changed()

    def save(self, name, definition, record, change, now, ancestor=None):
        event = None
        with self.db:
            if change is not None:
                cursor = self.db.execute(
                    "INSERT INTO house_outbox "
                    "(name, definition, previous, value, cause, ancestor, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        name,
                        definition,
                        json.dumps(change["from"]),
                        json.dumps(change["to"]),
                        change["cause"],
                        ancestor,
                        now,
                    ),
                )
                record["seq"] = cursor.lastrowid
                event = {
                    "seq": cursor.lastrowid,
                    "name": name,
                    "definition": definition,
                    "old": change["from"],
                    "new": change["to"],
                    "cause": change["cause"],
                    "ancestor": ancestor,
                    "at": now,
                }
            self.db.execute(
                "INSERT INTO house_values VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET definition=excluded.definition, "
                "record=excluded.record",
                (name, definition, json.dumps(record)),
            )
            if change is not None:
                self.db.execute(
                    "INSERT INTO house_history (name, at, record) VALUES (?, ?, ?)",
                    (name, now, json.dumps(change)),
                )
                self.db.execute(
                    "DELETE FROM house_history WHERE name=? AND id IN ("
                    "SELECT id FROM house_history WHERE name=? ORDER BY at DESC, id DESC "
                    "LIMIT -1 OFFSET ?)",
                    (name, name, MAX_HISTORY),
                )

        self.changed()
        return event

    def pending(self):
        return [
            {
                "seq": row["seq"],
                "name": row["name"],
                "definition": row["definition"],
                "old": json.loads(row["previous"]),
                "new": json.loads(row["value"]),
                "cause": row["cause"],
                "ancestor": row["ancestor"],
                "at": row["at"],
            }
            for row in self.db.execute("SELECT * FROM house_outbox ORDER BY seq")
        ]

    def before_gap(self, name, at):
        """The last value before the latest stretch of `unknown`, and when that began."""
        row = self.db.execute(
            "SELECT at, record FROM house_history WHERE name=? AND at<=? "
            "AND json_extract(record,'$.to')='unknown' "
            "AND json_extract(record,'$.from')!='unknown' "
            "ORDER BY at DESC, id DESC LIMIT 1",
            (name, at),
        ).fetchone()
        return (json.loads(row["record"])["from"], row["at"]) if row else (None, None)

    def acknowledge(self, seq):
        with self.db:
            self.db.execute("DELETE FROM house_outbox WHERE seq=?", (seq,))

    def history(self, name, limit, since, now):
        return [
            json.loads(row["record"])
            for row in self.db.execute(
                "SELECT record FROM house_history WHERE name=? AND at>=? "
                "ORDER BY at DESC, id DESC LIMIT ?",
                (name, max(since, now - RETENTION_S), limit),
            )
        ]
