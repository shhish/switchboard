#!/usr/bin/env python3
"""Estimate past routine-write misattributions using the read-only home journal."""

import argparse
import json
import subprocess
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime, timedelta

WINDOW = timedelta(seconds=60)


def timestamp(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("Use an ISO timestamp with a timezone")
    return at


def journal_rows(sb, since, kinds, until=None):
    args = {"since": since.isoformat(), "kinds": kinds, "limit": 500}
    if until is not None:
        args["until"] = until.isoformat()
    while True:
        result = subprocess.run(
            [sb, "--client", "codex", "call", "home_journal", "--json", json.dumps(args)],
            capture_output=True,
            check=False,
            timeout=30,
        )
        if result.returncode:
            raise RuntimeError(f"home_journal failed (exit {result.returncode})")
        page = json.loads(result.stdout)
        if page.get("status") != "ok":
            raise RuntimeError("home_journal did not return a journal page")
        yield from page["entries"]
        cursor = page["cursor"]
        if not cursor and not page.get("truncated"):
            return
        if not cursor or cursor == args.get("cursor"):
            raise RuntimeError("home_journal did not advance its cursor")
        args["cursor"] = cursor


def target_key(row):
    return row["accessory_id"], row["characteristic"]


def report(runs, rows, since):
    writes = defaultdict(list)
    for run in runs:
        for write in run["writes"]:
            at = datetime.fromtimestamp(write["at"], UTC)
            writes[target_key(write)].append((at, run["run"], run["routine"], write["to"]))
    pending = {key: deque(sorted(items, key=lambda item: item[0])) for key, items in writes.items()}

    rows = list(rows)
    overrides = [row for row in rows if row["kind"] == "override" and timestamp(row["at"]) >= since]
    by_device = Counter(row["device_entry"] for row in overrides)
    by_routine = Counter()
    devices = (row for row in rows if row["kind"] == "device")
    for event in sorted(devices, key=lambda row: (timestamp(row["at"]), row["id"])):
        candidates = pending.get(target_key(event))
        if not candidates:
            continue
        at = timestamp(event["at"])
        while candidates and candidates[0][0] < at - WINDOW:
            candidates.popleft()
        unattributed = event["actor"] in {"outside", "unknown"}
        for i, (written_at, run, routine, value) in enumerate(candidates):
            if written_at > at:
                break
            if value == event["to"] and (unattributed or event.get("run") == run):
                del candidates[i]
                if unattributed and event["id"] in by_device:
                    by_routine[routine] += by_device[event["id"]]
                break
    return {
        "overrides": len(overrides),
        "would_reclassify": by_routine.total(),
        "by_routine": dict(sorted(by_routine.items())),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since", type=timestamp, help="Inclusive ISO time (default: four days ago)"
    )
    parser.add_argument("--until", type=timestamp, help="Exclusive ISO time (default: now)")
    parser.add_argument("--sb", default="sb", help="Switchboard CLI executable (default: sb)")
    args = parser.parse_args()
    until = args.until or datetime.now(UTC)
    since = args.since or until - timedelta(days=4)
    if since >= until:
        parser.error("--since must precede --until")
    lookback = since - WINDOW
    try:
        # The journal publishes the write list when the routine finishes, which
        # can be later than the requested reporting interval.
        runs = journal_rows(args.sb, lookback, ["routine"])
        events = journal_rows(args.sb, lookback, ["device", "override"], until)
        counts = report(runs, events, since)
    except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(
        json.dumps(
            {
                "since": since.isoformat(),
                "until": until.isoformat(),
                **counts,
                "basis": "Estimate from routine write summaries and recorded device events.",
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
