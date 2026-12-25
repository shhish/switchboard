"""Allocated-space walks are bounded and never open protected directories."""

import asyncio
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard import storage_breakdown as breakdown
from switchboard.storage_config import storage_settings

from .conftest import change_policy

LABEL = "disk-" + "a" * 20


def walk(roots, home, **kwargs):
    return breakdown.scan(roots, 3, 15, kwargs.pop("mounts", []), home, threading.Event(), **kwargs)


def test_scan_protected_paths_links_mounts_sizes_and_errors(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for relative in breakdown.PROTECTED:
        protected = home / relative
        protected.mkdir(parents=True, exist_ok=True)
        (protected / "private").write_text("never read")
    safe = home / "safe"
    (safe / "sub").mkdir(parents=True)
    (safe / "large").write_bytes(b"x" * 4096)
    (safe / "sub" / "small").write_bytes(b"y" * 8192)
    (safe / "error").touch()
    (safe / "loop").symlink_to(home, target_is_directory=True)
    mounted = home / "OrbStack"
    mounted.mkdir()
    seen = []
    original = os.scandir
    original_open = os.open
    fd_paths = {}

    def opened(path, flags, *, dir_fd=None):
        fd = original_open(path, flags, dir_fd=dir_fd)
        fd_paths[fd] = Path(path) if dir_fd is None else fd_paths[dir_fd] / path
        return fd

    monkeypatch.setattr(breakdown.os, "open", opened)

    class Entry:
        def __init__(self, entry):
            self.entry = entry
            self.path = entry.path
            self.name = entry.name

        def stat(self, *, follow_symlinks):
            assert follow_symlinks is False
            if self.entry.name == "error":
                raise PermissionError("PRIVATE")
            info = self.entry.stat(follow_symlinks=False)
            blocks = 2 * breakdown.GIB // 512 if self.entry.name == "large" else info.st_blocks
            return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_blocks=blocks)

    class Entries:
        def __init__(self, path):
            fd = path
            path = fd_paths[fd]
            assert not any(path.is_relative_to(home / p) for p in breakdown.PROTECTED)
            assert path != mounted
            seen.append(path)
            self.iterator = original(fd)

        def __next__(self):
            return Entry(next(self.iterator))

        def close(self):
            self.iterator.close()

    monkeypatch.setattr(breakdown.os, "scandir", Entries)
    result = walk([home], home, mounts=[{"mount": str(mounted)}])
    assert not result["partial"] and result["errors"] == 1
    assert "PRIVATE" not in json.dumps(result)
    assert result["files"][0]["path"] == "~/safe/large"
    assert result["files"][0]["allocated_bytes"] == 2 * breakdown.GIB
    assert result["scanned_bytes"] >= 2 * breakdown.GIB
    assert {"path", "root", "depth", "allocated_bytes"} == set(result["folders"][0])
    assert set(result["not_scanned"]) == {"~/" + p for p in breakdown.PROTECTED} | {"~/OrbStack"}
    assert len(seen) == len(set(seen))  # No symlink recursion.
    assert walk([home / "Documents"], home)["not_scanned"] == ["~/Documents"]
    assert walk([home / "Documents" / "private"], home)["not_scanned"] == ["~/Documents/private"]


def test_budget_partial_and_top_per_depth(tmp_path, monkeypatch):
    for i in range(10):
        path = tmp_path / str(i)
        (path / "child").mkdir(parents=True)
        (path / "child" / "file").write_bytes(b"x" * 8192)
    monkeypatch.setattr(breakdown, "MAX_ENTRIES", 5)
    result = walk([tmp_path], tmp_path)
    assert result["partial"] and result["reason"] == "entry budget"
    assert result["scanned_bytes"] > 0 and result["folders"]
    monkeypatch.setattr(breakdown, "MAX_ENTRIES", 1000)
    ticks = iter([0, 1, 91])
    result = walk([tmp_path], tmp_path, clock=lambda: next(ticks))
    assert result["partial"] and result["reason"] == "time budget"
    result = breakdown.scan([tmp_path], 2, 5, [], tmp_path, threading.Event())
    assert len(result["folders"]) == 10
    assert all(sum(f["depth"] == level for f in result["folders"]) == 5 for level in (1, 2))


@pytest.fixture
async def configured(core, config, tmp_path, monkeypatch):
    root = tmp_path / "scan"
    root.mkdir()
    (root / "folder").mkdir()
    (root / "folder" / "file").write_bytes(b"x" * 4096)
    config.storage = storage_settings(
        {"enabled": True, "breakdown": {"roots": {LABEL: [str(root)]}}}
    )
    change_policy(config, lambda p: p["clients"]["codex"]["scopes"].append("ops:diagnose"))
    sample = {
        "volumes": [
            {
                "label": LABEL,
                "mount": str(root),
                "role": None,
                "used_bytes": 20000,
                "free_bytes": 30000,
            }
        ]
    }
    with core.storage.db:
        core.storage.db.execute(
            "INSERT INTO storage_inventory VALUES ('mac',?,?)", (123, json.dumps(sample))
        )
    monkeypatch.setattr(core.storage_breakdown, "mounts", lambda: [])
    return core, root


async def finish(core, result):
    assert result["status"] == "queued", result
    job = core.jobs.tasks[result["job_id"]]
    await job
    record = core.jobs.get(result["job_id"], "codex")
    assert record["status"] == "succeeded", record
    return record["result"]


async def test_job_cache_refresh_expiry_and_denial(configured, monkeypatch):
    core, root = configured
    args = {"label": LABEL}
    first = await core.call("codex", "storage_breakdown", args)
    second = await core.call("codex", "storage_breakdown", {**args, "refresh": True})
    assert first["job_id"] == second["job_id"]
    scanned = await finish(core, first)
    assert scanned["used_bytes"] == 20000 and scanned["free_bytes"] == 30000
    assert scanned["volume_sampled_at"] == 123
    cached = await core.call("codex", "storage_breakdown", args)
    assert cached["status"] == "ok" and cached["sampled_at"] == scanned["sampled_at"]
    # Cached results survive a new service object, not just an in-memory object.
    core.storage_breakdown = breakdown.StorageBreakdown(core)
    monkeypatch.setattr(core.storage_breakdown, "mounts", lambda: [])
    assert (await core.call("codex", "storage_breakdown", args))["status"] == "ok"
    (root / "new").mkdir()
    refreshed = await finish(
        core, await core.call("codex", "storage_breakdown", {**args, "refresh": True})
    )
    assert any(f["path"].endswith("/new") or f["path"] == "new" for f in refreshed["folders"])
    with core.storage.db:
        core.storage.db.execute("UPDATE storage_breakdown_cache SET sampled_at=0")
    await finish(core, await core.call("codex", "storage_breakdown", args))
    denied = await core.call("remote", "storage_breakdown", args)
    assert denied["error"]["code"] == "scope_denied"
    assert "storage_breakdown" not in {t["name"] for t in core.tools("remote")}


async def test_scan_cancellation_stops_worker(configured, monkeypatch):
    core, _ = configured
    entered = threading.Event()
    stopped = threading.Event()

    def slow(roots, depth, limit, mounts, home, cancel):
        entered.set()
        assert cancel.wait(5)
        stopped.set()
        return {}

    monkeypatch.setattr(breakdown, "scan", slow)
    handle = await core.call("codex", "storage_breakdown", {"label": LABEL})
    assert await asyncio.to_thread(entered.wait, 5)
    task = core.jobs.tasks[handle["job_id"]]
    core.jobs.cancel(handle["job_id"], "codex")
    await asyncio.gather(task, return_exceptions=True)
    assert stopped.is_set() and core.storage_breakdown.running is None
    assert core.jobs.get(handle["job_id"], "codex")["status"] == "cancelled"


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"unknown": []},
        {"roots": {"path": ["/tmp"]}},
        {"roots": {LABEL: ["relative"]}},
        {"roots": {LABEL: ["/tmp/../private"]}},
    ],
)
def test_breakdown_config_closed(value):
    with pytest.raises(ValueError):
        storage_settings({"breakdown": value})


async def test_cache_projection_and_failed_start_release(configured, monkeypatch):
    core, root = configured
    for i in range(10):
        (root / str(i) / "child").mkdir(parents=True)
    await finish(
        core,
        await core.call("codex", "storage_breakdown", {"label": LABEL, "depth": 3, "limit": 10}),
    )
    cached = await core.call("codex", "storage_breakdown", {"label": LABEL, "depth": 2, "limit": 5})
    assert cached["status"] == "ok"
    assert len(cached["folders"]) == 10
    assert [r["depth"] for r in cached["folders"]] == [1] * 5 + [2] * 5

    def unavailable():
        raise OSError("PRIVATE mounts")

    monkeypatch.setattr(core.storage_breakdown, "mounts", unavailable)
    handle = await core.call("codex", "storage_breakdown", {"label": LABEL, "refresh": True})
    task = core.jobs.tasks[handle["job_id"]]
    await task
    assert core.jobs.get(handle["job_id"], "codex")["status"] == "failed"
    assert core.storage_breakdown.running is None


def test_data_home_alias_and_case_variants_protected(tmp_path, monkeypatch):
    data = tmp_path / "data"
    root = data / "Users" / "example"
    (root / "documents").mkdir(parents=True)
    (root / "documents" / "private").write_text("must never read")
    monkeypatch.setattr(breakdown, "DATA_ROOT", data)
    result = walk([root], Path("/", "Users", "example"))
    assert result["not_scanned"] == [str(root / "documents")]
    assert result["folders"] == [] and result["scanned_bytes"] == 0
