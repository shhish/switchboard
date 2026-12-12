"""Routine tables in Switchboard's state database.

Versions are immutable once written; activation flips one version to
`active`. Runs and their step journal survive restarts, so a run resumes where
it stopped instead of repeating writes.
"""

import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS routine_versions (
    routine TEXT NOT NULL, version INTEGER NOT NULL, hash TEXT NOT NULL UNIQUE,
    yaml TEXT NOT NULL, definition TEXT NOT NULL, scopes TEXT NOT NULL, author TEXT NOT NULL,
    status TEXT NOT NULL, created_at REAL NOT NULL, approved_at REAL, approved_by TEXT, note TEXT,
    PRIMARY KEY (routine, version));
CREATE TABLE IF NOT EXISTS routine_runs (
    run_id TEXT PRIMARY KEY, routine TEXT NOT NULL, hash TEXT NOT NULL, trigger TEXT NOT NULL,
    status TEXT NOT NULL, depth INTEGER NOT NULL DEFAULT 0, cause TEXT, started_at REAL NOT NULL,
    finished_at REAL, error TEXT, trace_id TEXT, generation INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS routine_runs_routine ON routine_runs(routine, started_at DESC);
CREATE INDEX IF NOT EXISTS routine_runs_open ON routine_runs(status)
    WHERE status IN ('running', 'waiting');
CREATE TABLE IF NOT EXISTS routine_steps (
    run_id TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
    detail TEXT, output TEXT, error TEXT, wake_at REAL, started_at REAL NOT NULL, finished_at REAL,
    PRIMARY KEY (run_id, path));
CREATE TABLE IF NOT EXISTS routine_held (
    routine TEXT NOT NULL, trigger INTEGER NOT NULL, accessory TEXT NOT NULL,
    since_ms INTEGER NOT NULL, fired INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (routine, trigger, accessory));
CREATE TABLE IF NOT EXISTS routine_fired (
    routine TEXT NOT NULL, trigger INTEGER NOT NULL, fired_ms INTEGER NOT NULL,
    PRIMARY KEY (routine, trigger));
CREATE TABLE IF NOT EXISTS routine_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# A key outside the routine name grammar lets an existing house.model routine
# keep its own versions, while both documents use the same approval store.
MODEL_RECORD = "model:house.model"
OPEN = ("running", "waiting")


class RoutineStore:
    def __init__(self, storage, clock=time.time):
        self.db = storage.db
        self.clock = clock
        self.db.executescript(SCHEMA)
        if "generation" not in {
            r["name"] for r in self.db.execute("PRAGMA table_info(routine_runs)")
        }:
            self.db.execute(
                "ALTER TABLE routine_runs ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
            )
        self.db.execute(
            "INSERT OR IGNORE INTO routine_meta "
            "SELECT 'breaker_block:' || v.hash, '1' FROM routine_versions v "
            "WHERE v.status IN ('disabled','superseded','proposed') AND ("
            "v.note GLOB '[0-9]* failed runs in a row' OR EXISTS (SELECT 1 FROM routine_meta m "
            "WHERE m.key='disabled_cause:' || v.hash AND m.value='breaker'))"
        )
        self.db.commit()

    # MARK: - Meta

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM routine_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key, value):
        with self.db:
            self.db.execute(
                "INSERT INTO routine_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    @property
    def paused(self):
        return self.meta("paused", "0") == "1"

    # MARK: - Versions

    def add_version(self, routine, source, definition, scopes, author, hashed):
        existing = self.db.execute(
            "SELECT routine, version, status, note, hash FROM routine_versions WHERE hash=?",
            (hashed,),
        ).fetchone()
        if existing:
            if existing["status"] == "superseded":
                with self.db:
                    self.preserve_breaker(dict(existing))
                    self.db.execute(
                        "UPDATE routine_versions SET status='proposed', approved_at=NULL, "
                        "approved_by=NULL, note=NULL, created_at=?, author=?, yaml=?, "
                        "definition=?, scopes=? WHERE hash=?",
                        (
                            self.clock(),
                            author,
                            source,
                            json.dumps(definition),
                            json.dumps(sorted(scopes)),
                            hashed,
                        ),
                    )
                    self.db.execute(
                        "INSERT INTO routine_meta VALUES (?,1) ON CONFLICT(key) "
                        "DO UPDATE SET value=CAST(value AS INTEGER)+1",
                        (f"proposal_generation:{hashed}",),
                    )
                return {
                    "routine": existing["routine"],
                    "version": existing["version"],
                    "status": "proposed",
                    "existing": False,
                }
            return {k: existing[k] for k in ("routine", "version", "status")} | {"existing": True}
        with self.db:
            row = self.db.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM routine_versions WHERE routine=?",
                (routine,),
            ).fetchone()
            self.db.execute(
                "INSERT INTO routine_versions "
                "(routine, version, hash, yaml, definition, scopes, author, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?)",
                (
                    routine,
                    row["v"],
                    hashed,
                    source,
                    json.dumps(definition),
                    json.dumps(sorted(scopes)),
                    author,
                    self.clock(),
                ),
            )
        return {"routine": routine, "version": row["v"], "status": "proposed", "existing": False}

    def version(self, *, routine=None, hashed=None, status=None):
        sql = "SELECT * FROM routine_versions WHERE 1=1"
        args = []
        if routine:
            sql += " AND routine=?"
            args.append(routine)
        if hashed:
            sql += " AND hash=?"
            args.append(hashed)
        if status:
            sql += " AND status=?"
            args.append(status)
        row = self.db.execute(sql + " ORDER BY version DESC LIMIT 1", args).fetchone()
        return self.decode(row)

    def versions(self, routine=None):
        sql = "SELECT * FROM routine_versions"
        args = ()
        if routine:
            sql += " WHERE routine=?"
            args = (routine,)
        return [
            self.decode(r) for r in self.db.execute(sql + " ORDER BY routine, version DESC", args)
        ]

    def active(self):
        return [
            self.decode(r)
            for r in self.db.execute("SELECT * FROM routine_versions WHERE status='active'")
        ]

    @staticmethod
    def decode(row):
        if row is None:
            return None
        out = dict(row)
        out["definition"] = json.loads(out["definition"])
        out["scopes"] = json.loads(out["scopes"])
        return out

    def generation(self, hashed):
        return int(self.meta(f"activation_generation:{hashed}", 0))

    def breaker_blocked(self, version):
        return (
            self.meta(f"breaker_block:{version['hash']}") == "1"
            or self.disabled_cause(version) == "breaker"
        )

    def preserve_breaker(self, version):
        if self.breaker_blocked(version):
            self.db.execute(
                "INSERT OR IGNORE INTO routine_meta VALUES (?, '1')",
                (f"breaker_block:{version['hash']}",),
            )

    def approve(self, hashed, approver, *, on_approve=None):
        """Activates one version; the routine's previous active version is superseded."""
        version = self.version(hashed=hashed)
        if version is None:
            return None
        is_owner = approver in ("owner", "owner (Server app)")
        if self.breaker_blocked(version) and not is_owner:
            return None
        with self.db:
            for previous in self.db.execute(
                "SELECT hash,note FROM routine_versions WHERE routine=? AND status='disabled'",
                (version["routine"],),
            ):
                self.preserve_breaker(dict(previous))
            if is_owner:
                self.db.execute(
                    "DELETE FROM routine_meta WHERE key=?", (f"breaker_block:{hashed}",)
                )
            if version["status"] != "active":
                self.db.execute(
                    "INSERT INTO routine_meta VALUES (?,1) ON CONFLICT(key) "
                    "DO UPDATE SET value=CAST(value AS INTEGER)+1",
                    (f"activation_generation:{hashed}",),
                )
            self.db.execute(
                (
                    "UPDATE routine_versions SET status='superseded' "
                    "WHERE routine=? AND status IN ('active','disabled') AND hash!=?"
                ),
                (version["routine"], hashed),
            )
            self.db.execute(
                (
                    "UPDATE routine_versions SET status='active', approved_at=?, "
                    "approved_by=?, note=NULL WHERE hash=?"
                ),
                (self.clock(), approver, hashed),
            )
            if version["routine"] != MODEL_RECORD:
                self.clear_triggers(version["routine"], commit=False)
            self.db.execute(
                "DELETE FROM routine_meta WHERE key IN (?,?)",
                (f"disabled:{hashed}", f"disabled_cause:{hashed}"),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO routine_meta "
                "SELECT ?,coalesce(max(rowid),0) FROM routine_runs WHERE hash=?",
                (f"breaker_floor:{hashed}", hashed),
            )
            if on_approve:
                on_approve()
        return self.version(hashed=hashed)

    def set_status(self, routine, status, note=None, *, only=("active",), on_change=None):
        with self.db:
            cur = self.db.execute(
                (
                    "UPDATE routine_versions SET status=?, note=? "
                    f"WHERE routine=? AND status IN ({','.join('?' * len(only))})"
                ),
                (status, note, routine, *only),
            )
            if cur.rowcount and on_change:
                on_change()
        return cur.rowcount

    def disable_version(self, version, cause, token, note, on_change=None):
        def record():
            self.db.executemany(
                "INSERT OR REPLACE INTO routine_meta VALUES (?,?)",
                (
                    (f"disabled:{version['hash']}", token),
                    (f"disabled_cause:{version['hash']}", cause),
                ),
            )
            if cause == "breaker":
                self.preserve_breaker(version)
            if on_change:
                on_change()

        return self.set_status(version["routine"], "disabled", note, on_change=record)

    def disabled_cause(self, version):
        number, _, reason = (version.get("note") or "").partition(" ")
        legacy = "breaker" if number.isdigit() and reason == "failed runs in a row" else "person"
        return self.meta(f"disabled_cause:{version['hash']}", legacy)

    # MARK: - Runs

    def add_run(
        self, run_id, routine, hashed, trigger, depth, cause, trace_id, *, status="running"
    ):
        with self.db:
            self.db.execute(
                (
                    "INSERT INTO routine_runs "
                    "(run_id, routine, hash, trigger, status, depth, cause, started_at, "
                    "trace_id, generation) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    run_id,
                    routine,
                    hashed,
                    json.dumps(trigger),
                    status,
                    depth,
                    cause,
                    self.clock(),
                    trace_id,
                    self.generation(hashed),
                ),
            )

    def finish_run(self, run_id, status, error=None, *, on_finish=None):
        with self.db:
            updated = self.db.execute(
                (
                    "UPDATE routine_runs SET status=?, finished_at=?, error=? "
                    "WHERE run_id=? AND status IN ('running', 'waiting', 'queued')"
                ),
                (status, self.clock(), error, run_id),
            )
        if updated.rowcount and on_finish is not None:
            on_finish(self.run(run_id))

    def set_run_status(self, run_id, status):
        with self.db:
            self.db.execute(
                (
                    "UPDATE routine_runs SET status=? "
                    "WHERE run_id=? AND status IN ('running', 'waiting', 'queued')"
                ),
                (status, run_id),
            )

    def run(self, run_id):
        row = self.db.execute("SELECT * FROM routine_runs WHERE run_id=?", (run_id,)).fetchone()
        return self.decode_run(row)

    def runs(self, routine=None, limit=20):
        sql = "SELECT * FROM routine_runs"
        args = []
        if routine:
            sql += " WHERE routine=?"
            args.append(routine)
        sql += " ORDER BY started_at DESC LIMIT ?"
        args.append(limit)
        return [self.decode_run(r) for r in self.db.execute(sql, args)]

    def open_runs(self):
        return [
            self.decode_run(r)
            for r in self.db.execute(
                "SELECT * FROM routine_runs "
                "WHERE status IN ('running', 'waiting', 'queued') ORDER BY started_at, rowid"
            )
        ]

    def begin_queued_run(self, run_id):
        with self.db:
            self.db.execute(
                "UPDATE routine_runs SET status='running', started_at=? "
                "WHERE run_id=? AND status='queued'",
                (self.clock(), run_id),
            )

    def queued_runs(self, routine):
        return [
            self.decode_run(row)
            for row in self.db.execute(
                "SELECT * FROM routine_runs WHERE routine=? AND status='queued' "
                "ORDER BY started_at, rowid",
                (routine,),
            )
        ]

    @staticmethod
    def decode_run(row):
        if row is None:
            return None
        out = dict(row)
        out["trigger"] = json.loads(out["trigger"])
        return out

    def counts_as_failure(self, run_id):
        row = self.db.execute(
            "SELECT status,error FROM routine_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        return bool(
            row
            and (
                row["status"] in ("failed", "indeterminate")
                or (row["status"] == "stopped" and row["error"] == "max_runtime")
                or (
                    row["status"] == "succeeded"
                    and self.db.execute(
                        "SELECT 1 FROM routine_steps WHERE run_id=? AND status='failed' "
                        "AND path NOT LIKE 'on_error.%' LIMIT 1",
                        (run_id,),
                    ).fetchone()
                )
            )
        )

    def recent_failures(self, routine, hashed):
        """Consecutive failures since the version was last activated."""
        count = 0
        for row in self.db.execute(
            "SELECT run_id FROM routine_runs WHERE routine=? AND hash=? AND rowid>? "
            "AND status NOT IN ('running','waiting','queued','superseded','cancelled','disabled') "
            "ORDER BY started_at DESC,rowid DESC LIMIT 10",
            (routine, hashed, int(self.meta(f"breaker_floor:{hashed}", 0))),
        ):
            if not self.counts_as_failure(row["run_id"]):
                break
            count += 1
        return count

    def newer_run_started(self, run_id, routine):
        return (
            self.db.execute(
                "SELECT 1 FROM routine_runs candidate "
                "JOIN routine_runs original ON original.run_id=? "
                "WHERE candidate.routine=? AND candidate.status!='queued' "
                "AND (candidate.started_at,candidate.rowid)>(original.started_at,original.rowid) "
                "LIMIT 1",
                (run_id, routine),
            ).fetchone()
            is not None
        )

    def last_started(self, routine):
        row = self.db.execute(
            "SELECT MAX(started_at) AS t FROM routine_runs WHERE routine=? AND status!='queued'",
            (routine,),
        ).fetchone()
        return row["t"]

    # MARK: - Journal

    def step(self, run_id, path):
        row = self.db.execute(
            "SELECT * FROM routine_steps WHERE run_id=? AND path=?", (run_id, path)
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["output"] = json.loads(out["output"]) if out["output"] else None
        out["detail"] = json.loads(out["detail"]) if out["detail"] else None
        return out

    def steps(self, run_id):
        return [
            dict(r)
            | {
                "output": json.loads(r["output"]) if r["output"] else None,
                "detail": json.loads(r["detail"]) if r["detail"] else None,
            }
            for r in self.db.execute(
                "SELECT * FROM routine_steps WHERE run_id=? ORDER BY started_at, path", (run_id,)
            )
        ]

    def record_decision(self, run_id, path, kind, output):
        now = self.clock()
        with self.db:
            self.db.execute(
                "INSERT INTO routine_steps (run_id,path,kind,status,output,started_at,finished_at) "
                "VALUES (?,?,?,'done',?,?,?) ON CONFLICT(run_id,path) DO UPDATE SET "
                "status='done', output=excluded.output, finished_at=excluded.finished_at "
                "WHERE routine_steps.status='started'",
                (run_id, path, kind, json.dumps(output), now, now),
            )

    def start_step(self, run_id, path, kind, detail=None, wake_at=None):
        with self.db:
            self.db.execute(
                (
                    "INSERT INTO routine_steps "
                    "(run_id, path, kind, status, detail, wake_at, started_at) "
                    "VALUES (?, ?, ?, 'started', ?, ?, ?) "
                    "ON CONFLICT(run_id, path) DO UPDATE SET "
                    "status='started', detail=excluded.detail, wake_at=excluded.wake_at"
                ),
                (
                    run_id,
                    path,
                    kind,
                    json.dumps(detail) if detail is not None else None,
                    wake_at,
                    self.clock(),
                ),
            )

    def finish_step(self, run_id, path, status, output=None, error=None):
        with self.db:
            self.db.execute(
                (
                    "UPDATE routine_steps SET status=?, output=?, error=?, finished_at=? "
                    "WHERE run_id=? AND path=?"
                ),
                (
                    status,
                    json.dumps(output) if output is not None else None,
                    error,
                    self.clock(),
                    run_id,
                    path,
                ),
            )

    # MARK: - Triggers

    def held(self, routine, trigger):
        return {
            r["accessory"]: dict(r)
            for r in self.db.execute(
                "SELECT * FROM routine_held WHERE routine=? AND trigger=?", (routine, trigger)
            )
        }

    def all_held(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM routine_held")]

    def hold(self, routine, trigger, accessory, since_ms):
        with self.db:
            self.db.execute(
                (
                    "INSERT OR IGNORE INTO routine_held "
                    "(routine, trigger, accessory, since_ms) VALUES (?, ?, ?, ?)"
                ),
                (routine, trigger, accessory, since_ms),
            )

    def release(self, routine, trigger, accessory=None):
        with self.db:
            if accessory is None:
                self.db.execute(
                    "DELETE FROM routine_held WHERE routine=? AND trigger=?", (routine, trigger)
                )
            else:
                self.db.execute(
                    "DELETE FROM routine_held WHERE routine=? AND trigger=? AND accessory=?",
                    (routine, trigger, accessory),
                )

    def mark_held_fired(self, routine, trigger, accessory):
        with self.db:
            self.db.execute(
                "UPDATE routine_held SET fired=1 WHERE routine=? AND trigger=? AND accessory=?",
                (routine, trigger, accessory),
            )

    def fired(self, routine, trigger):
        row = self.db.execute(
            "SELECT fired_ms FROM routine_fired WHERE routine=? AND trigger=?", (routine, trigger)
        ).fetchone()
        return row["fired_ms"] if row else None

    def set_fired(self, routine, trigger, ms):
        with self.db:
            self.db.execute(
                "INSERT INTO routine_fired (routine, trigger, fired_ms) VALUES (?, ?, ?) "
                "ON CONFLICT(routine, trigger) DO UPDATE SET fired_ms=excluded.fired_ms",
                (routine, trigger, ms),
            )

    def clear_triggers(self, routine, *, commit=True):
        self.db.execute("DELETE FROM routine_held WHERE routine=?", (routine,))
        self.db.execute("DELETE FROM routine_fired WHERE routine=?", (routine,))
        if commit:
            self.db.commit()
