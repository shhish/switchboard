"""Durable monitor-to-Slate work, using Board's internal system actor."""

import asyncio
import logging
import time
from datetime import UTC, datetime

from .domains.common import sanitize_text
from .errors import CapabilityError
from .execution import Execution
from .monitor import (
    CYCLE_PROBE,
    HOST_PRESSURE_PROBE,
    PRIVACY_PROMPTS_PROBE,
    display_name,
    duration,
)

CREATE_INTERVAL = 6 * 3600
START_S = 15  # No new card work after this; the next cycle carries on.
CARD_S = 60  # Several bounded Gitea calls. Cutting one mid-create can orphan an issue.
# A busy Mac is weather, the monitor cannot report on itself, and a privacy wedge has its own ask.
NO_CARD = {CYCLE_PROBE, HOST_PRESSURE_PROBE, PRIVACY_PROMPTS_PROBE}


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


class AlertCards:
    def __init__(self, monitor):
        self.monitor = monitor
        self.db = monitor.db
        self.lock = asyncio.Lock()

    def enabled(self):
        return bool(self.monitor.board and self.monitor.config.monitor.get("alert_cards"))

    def notice(self, probe, state, kind, now, reason=None):
        name = probe["name"]
        if not self.enabled() or name in NO_CARD:
            return
        if kind == "recovery":
            self.db.execute(
                "UPDATE monitor_alert_cards SET recovered_at=? "
                "WHERE name=? AND recovered_at IS NULL",
                (now, name),
            )
            return
        reason = reason or probe.get("storage_detail") or "No reason recorded"
        self.db.execute(
            "INSERT INTO monitor_alert_cards "
            "(name,title,incident_id,down_since,status,reason,notice_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET title=excluded.title, "
            "incident_id=excluded.incident_id, "
            "down_since=excluded.down_since,status=excluded.status,reason=excluded.reason, "
            "notice_at=excluded.notice_at,recovered_at=NULL,recovery_commented=0,recovery_done=0",
            (
                name,
                sanitize_text(display_name(probe), 45),
                state["incident_id"],
                state["down_since"],
                state["status"],
                sanitize_text(str(reason), 500),
                now,
            ),
        )

    async def write(self, method, args, **kwargs):
        board = self.monitor.board
        started = time.monotonic()
        code, outcome, decision = "cancelled", "cancelled", "allowed"
        try:
            result = await getattr(board, method)("system", args, **kwargs)
            code, outcome = None, "ok"
            return result
        except CapabilityError as exc:
            code, outcome = exc.code, "error"
            if code in {"resource_denied", "policy_invalid"}:
                decision = "denied"
            raise
        except Exception:
            code, outcome = "internal_error", "error"
            raise
        finally:
            board.core.audit.append(
                client=None,
                capability="board_" + method,
                tier="write",
                args=args,
                decision=decision,
                outcome=outcome,
                error_code=code,
                duration=time.monotonic() - started,
                ctx=Execution.new("system"),
            )

    async def evaluate(self, now=None):
        if not self.enabled():
            return
        now = time.time() if now is None else now
        errors = 0
        async with self.lock:
            try:
                started = time.monotonic()
                # Oldest work first, so one failing card cannot starve the others.
                rows = self.db.execute(
                    "SELECT * FROM monitor_alert_cards "
                    "ORDER BY COALESCE(recovered_at, notice_at), name"
                ).fetchall()
                for row in rows:
                    if row["recovery_done"] or (
                        row["recovered_at"] is None
                        and row["handled_at"] is not None
                        and row["handled_at"] >= row["notice_at"]
                    ):
                        continue
                    if time.monotonic() - started >= START_S:
                        break
                    try:
                        async with asyncio.timeout(CARD_S):
                            await self.sync(dict(row), now)
                    except Exception:
                        errors += 1
            except Exception:
                errors += 1
            finally:
                with self.db:
                    self.db.execute(
                        "INSERT OR REPLACE INTO monitor_meta VALUES ('alert_card_errors', ?)",
                        (errors,),
                    )
                if errors:
                    logging.getLogger(__name__).warning("Monitor alert card failures: %d", errors)

    async def sync(self, row, now):
        board = self.monitor.board
        repo = board.repo(self.monitor.config.monitor["alert_cards"]["repo"])
        board.core.policy.require_git_repo(repo)
        card = row["card"]
        summary = None
        if card:
            full, number = board.reference(card)
            # Changing configured repo never permits writes to an old, unallowlisted repo.
            board.core.policy.require_git_repo(full)
            try:
                _, issue, column = await board.lookup(full, number)
            except CapabilityError as exc:
                if exc.code != "not_found":
                    raise
                # Creation succeeded but board attachment may have failed. Reattach
                # that exact issue rather than creating another within the 6 h cap.
                await self.write(
                    "add", {"repo": full, "column": "Up next", "title": "Alert"}, existing_card=card
                )
                _, issue, column = await board.lookup(full, number)
            summary = board.summary(issue, full, column)
        if row["recovered_at"] is not None:
            if not card or row["recovery_done"]:
                return
            if not row["recovery_commented"]:
                await self.write(
                    "comment",
                    {
                        "card": card,
                        "body": f"Recovered at {utc(row['recovered_at'])} after "
                        f"{duration(row['recovered_at'] - row['down_since'])}",
                    },
                )
                with self.db:
                    self.db.execute(
                        "UPDATE monitor_alert_cards SET recovery_commented=1 WHERE name=?",
                        (row["name"],),
                    )
            if summary["state"] == "open":
                await self.write("move", {"card": card, "column": "Done"}, unclaimed_only=True)
            with self.db:
                self.db.execute(
                    "UPDATE monitor_alert_cards SET recovery_done=1 WHERE name=?", (row["name"],)
                )
            return
        if summary and summary["state"] == "open":
            if row["handled_at"] is None or row["notice_at"] > row["handled_at"]:
                await self.write(
                    "comment",
                    {"card": card, "body": f"Still {sanitize_text(row['status'], 20)} (reminder)"},
                )
                with self.db:
                    self.db.execute(
                        "UPDATE monitor_alert_cards SET handled_at=? WHERE name=?",
                        (row["notice_at"], row["name"]),
                    )
            return
        if row["created_at"] is not None and now - row["created_at"] < CREATE_INTERVAL:
            return
        probe, status = sanitize_text(row["name"], 100), sanitize_text(row["status"], 20)
        says = f"is {status}"
        steps = (
            "First steps: ops_service_status, ops_service_logs. "
            "Use ops_service_restart only within its allowlist and cooldown."
        )
        if row["name"].startswith("storage:"):
            says = "is almost full" if status == "down" else "is filling up"
            steps = "First steps: storage_status, then storage_breakdown before deleting anything."
        elif row["name"].startswith("smart:"):
            says = "reports a drive health problem"
            steps = "First steps: storage_status. Check that the data on it is backed up."

        def created(card):
            with self.db:
                self.db.execute(
                    "UPDATE monitor_alert_cards SET card=?,created_at=? WHERE name=?",
                    (card, now, row["name"]),
                )

        result = await self.write(
            "add",
            {
                "repo": repo,
                "column": "Up next",
                "title": f"Alert: {row['title']} {says}",
                "body": f"Probe: {probe}\nStatus: {status}\nSince (UTC): {utc(row['down_since'])}\n"
                f"Reason: {sanitize_text(row['reason'], 500)}\n\n{steps}",
            },
            on_created=created,
            final_line=f"alert-probe: {probe}",
        )
        with self.db:
            self.db.execute(
                "UPDATE monitor_alert_cards SET card=?,created_at=?,handled_at=? WHERE name=?",
                (f"{repo}#{result['number']}", now, row["notice_at"], row["name"]),
            )
