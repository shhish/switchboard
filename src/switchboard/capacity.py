"""Read the simulator lease and governor snapshots without invoking their tools."""

import json
import math
import os
import stat
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

DEFAULT_PATHS = {
    "leases_file": "~/.local/state/sim-lease/leases.json",
    "jobs_dir": "~/.local/state/sim-lease/jobs",
    "waiters_dir": "~/.local/state/sim-lease/waiters",
    "governor_file": "~/.local/state/mac-governor/status.json",
}
LIMIT = 50
SCAN_LIMIT = 200
LEASE_FIELDS = ("udid", "name", "owner", "acquired", "expires", "booted_by_lease")
JOB_FIELDS = ("owner", "class", "started", "lease_backed", "forced")
WAITER_FIELDS = ("owner", "kind", "class", "device", "since", "reason")
BOOL_FIELDS = {"booted_by_lease", "lease_backed", "forced"}
SIGNALS = (
    "memorystatus_level",
    "vm_pressure_level",
    "swap_free_bytes",
    "swap_used_bytes",
    "swap_total_bytes",
    "ram_bytes",
    "compressor_pages",
    "compressor_bytes",
    "paging_pages",
    "paging_per_s",
)


def settings(values):
    if not isinstance(values, dict) or set(values) - DEFAULT_PATHS.keys():
        raise ValueError("Invalid capacity settings")
    result = {}
    for key, value in {**DEFAULT_PATHS, **values}.items():
        if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError(f"capacity.{key} must be an absolute path")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError(f"capacity.{key} must be an absolute path")
        result[key] = path
    return result


def read_object(path, limit=1024 * 1024):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as raw:
            info = os.fstat(raw.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return {}
            data = raw.read(limit + 1)
        if len(data) <= limit:
            result = json.loads(data)
            if isinstance(result, dict):
                return result
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def project(row, fields):
    from .domains.common import sanitize_text

    result = {}
    for key in fields:
        value = row.get(key)
        if key in BOOL_FIELDS:
            if type(value) is bool:
                result[key] = value
        elif isinstance(value, str) and (cleaned := sanitize_text(value, 200)):
            result[key] = cleaned
    return result


def records(directory, fields):
    rows = []
    truncated = False
    try:
        with os.scandir(directory) as entries:
            for i, entry in enumerate(islice(entries, SCAN_LIMIT + 1)):
                if i == SCAN_LIMIT:
                    truncated = True
                    break
                if not entry.name.endswith(".json"):
                    continue
                row = project(read_object(entry.path, limit=16 * 1024), fields)
                if row.get("owner"):
                    rows.append(row)
    except OSError:
        pass
    return rows, truncated


def lease_has_expired(row, now):
    try:
        return datetime.fromisoformat(row["expires"]) <= now
    except (KeyError, TypeError, ValueError):
        return False


def governor_status(path):
    governor = read_object(path)
    pressure = project(governor, ("level", "sampled_at"))
    raw = governor.get("signals")
    if isinstance(raw, dict):
        pressure["signals"] = {
            key: raw[key] for key in SIGNALS if key in raw and is_number(raw[key])
        }
        load = raw.get("load_average")
        if isinstance(load, list) and len(load) == 3 and all(is_number(v) for v in load):
            pressure["signals"]["load_average"] = load
    return pressure


def is_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def snapshot(paths):
    leases = []
    for udid, raw in read_object(paths["leases_file"]).items():
        if not isinstance(raw, dict) or not isinstance(raw.get("owner"), str):
            continue
        row = project({**raw, "udid": udid}, LEASE_FIELDS)
        if row.get("owner") and row.get("udid"):
            leases.append(row)
    jobs, jobs_truncated = records(paths["jobs_dir"], JOB_FIELDS)
    waiters, waiters_truncated = records(paths["waiters_dir"], WAITER_FIELDS)

    holds = {}
    now = datetime.now(UTC)
    for lease in leases:
        if not lease_has_expired(lease, now):
            holds.setdefault(lease["owner"], []).append(
                f"simulator {lease.get('name') or lease['udid']}"
            )
    for job in jobs:
        holds.setdefault(job["owner"], []).append(f"{job.get('class') or 'capacity'} job")
    hold_and_wait = [
        {**waiter, "holds": holds[waiter["owner"]][:LIMIT]}
        for waiter in waiters
        if waiter["owner"] in holds
    ]

    lists = {"leases": leases, "jobs": jobs, "waiters": waiters, "hold_and_wait": hold_and_wait}
    result = {
        "status": "ok",
        "pressure": governor_status(paths["governor_file"]),
        **{key: rows[:LIMIT] for key, rows in lists.items()},
        "truncated": jobs_truncated
        or waiters_truncated
        or any(len(rows) > LIMIT for rows in (*lists.values(), *holds.values())),
    }
    # The MCP text representation escapes Unicode and repeats JSON keys for each row.
    overflow = len(json.dumps(result)) - 475_000
    for key in ("hold_and_wait", "waiters", "jobs", "leases"):
        while overflow > 0 and result[key]:
            overflow -= len(json.dumps(result[key].pop())) + 2
            result["truncated"] = True
    return result
