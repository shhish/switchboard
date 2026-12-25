"""Bounded, privacy-safe allocated-space scans of configured local roots."""

import asyncio
import heapq
import json
import os
import stat
import threading
import time
from pathlib import Path

from .errors import CapabilityError
from .mounts import mounted_volumes

HOUR = 3600
MAX_SECONDS = 90
MAX_ENTRIES = 3_000_000
GIB = 1024**3
DATA_ROOT = Path("/System/Volumes/Data")
PROTECTED = (
    "Desktop",
    "Documents",
    "Downloads",
    "Pictures",
    "Movies",
    "Music",
    "Library/Containers",
    "Library/Group Containers",
    "Library/Mail",
    "Library/Messages",
    "Library/Safari",
    "Library/Calendars",
    "Library/Reminders",
    "Library/Mobile Documents",
    "Library/CloudStorage",
    "Library/Application Support/AddressBook",
    "Library/Application Support/CallHistoryDB",
    "Library/Application Support/com.apple.TCC",
    "Library/Photos",
    "Library/HomeKit",
    "Library/IdentityServices",
    "Library/Metadata/CoreSpotlight",
    "Library/Suggestions",
    "Library/Cookies",
    "Library/Accounts",
)


def display(path, home):
    if path.is_relative_to(home):
        return "~" + ("/" + str(path.relative_to(home)) if path != home else "")
    return str(path)


def open_root(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def scan(roots, depth, limit, mounts, home, cancelled, *, clock=time.monotonic):
    """Worker owns no SQLite state. Cancellation is checked before every entry/open."""
    started = clock()
    # Darwin's Data firmlink can expose the same home under two absolute paths.
    homes = {home}
    if home.is_relative_to(DATA_ROOT):
        homes.add(Path("/") / home.relative_to(DATA_ROOT))
    else:
        homes.add(DATA_ROOT / home.relative_to("/"))
    protected = tuple(str(base / path).casefold() for base in homes for path in PROTECTED)
    mount_paths = {Path(row["mount"]) for row in mounts}
    folders, files, skipped = {}, [], set()
    scanned = errors = entries = 0
    reason = None

    def budget():
        if cancelled.is_set():
            return "cancelled"
        if entries >= MAX_ENTRIES:
            return "entry budget"
        if clock() - started >= MAX_SECONDS:
            return "time budget"
        return None

    def protected_path(path):
        value = str(path).casefold()
        return any(value == p or value.startswith(p + "/") for p in protected)

    def row(path, root, level, size):
        return {
            "path": display(path, home)
            if path.is_relative_to(home)
            else str(path.relative_to(root)),
            "root": display(root, home),
            "depth": level,
            "allocated_bytes": size,
        }

    def keep_file(path, root, size):
        if size >= GIB:
            item = (size, str(path), str(root))
            if len(files) < limit:
                heapq.heappush(files, item)
            elif item > files[0]:
                heapq.heapreplace(files, item)

    # Overlapping roots would double-count whole subtrees. Keep the widest first.
    roots = sorted(set(roots), key=lambda p: (len(p.parts), str(p)))
    accepted = []
    for root in roots:
        if not any(root.is_relative_to(p) for p in accepted):
            accepted.append(root)
    for root in accepted:
        if reason := budget():
            break
        if protected_path(root):
            skipped.add(display(root, home))
            continue
        root_fd = None
        try:
            root_fd = open_root(root)
            device = os.fstat(root_fd).st_dev
        except OSError:
            if root_fd is not None:
                os.close(root_fd)
            errors += 1
            continue
        # Frames carry only the current ancestry and one scandir iterator per level.
        # No list of millions of paths, nor recursion proportional to tree depth.
        stack = []
        pending = (root, 0, 0)
        try:
            while pending or stack:
                if reason := budget():
                    break
                if pending:
                    path, level, own_size = pending
                    pending = None
                    fd = None
                    try:
                        fd = (
                            root_fd
                            if not stack
                            else os.open(
                                path.name,
                                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=stack[-1][4],
                            )
                        )
                        if os.fstat(fd).st_dev != device:
                            skipped.add(display(path, home))
                            os.close(fd)
                            continue
                        stack.append([path, level, os.scandir(fd), own_size, fd])
                    except OSError:
                        if fd is not None:
                            os.close(fd)
                        errors += 1
                        continue
                frame = stack[-1]
                try:
                    entry = next(frame[2])
                except StopIteration:
                    path, level, iterator, size, fd = stack.pop()
                    iterator.close()
                    os.close(fd)
                    if stack:
                        stack[-1][3] += size
                    if 1 <= level <= depth:
                        heap = folders.setdefault(level, [])
                        item = (size, str(path), str(root))
                        if len(heap) < limit:
                            heapq.heappush(heap, item)
                        elif item > heap[0]:
                            heapq.heapreplace(heap, item)
                    continue
                except OSError:
                    errors += 1
                    # Keep partial totals from an iterator that failed mid-directory.
                    path, level, iterator, size, fd = stack.pop()
                    iterator.close()
                    os.close(fd)
                    if stack:
                        stack[-1][3] += size
                    if 1 <= level <= depth:
                        heap = folders.setdefault(level, [])
                        heapq.heappush(heap, (size, str(path), str(root)))
                        if len(heap) > limit:
                            heapq.heappop(heap)
                    continue
                entries += 1
                path = frame[0] / entry.name
                if protected_path(path):
                    skipped.add(display(path, home))
                    continue
                # Check mount names before stat: even same-device bind mounts are excluded.
                if path in mount_paths:
                    skipped.add(display(path, home))
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or info.st_dev != device:
                        continue
                    size = info.st_blocks * 512
                    scanned += size
                    if stat.S_ISDIR(info.st_mode):
                        pending = (path, frame[1] + 1, size)
                    else:
                        frame[3] += size
                        if stat.S_ISREG(info.st_mode):
                            keep_file(path, root, size)
                except OSError:
                    errors += 1
        finally:
            if pending:
                path, level, size = pending
                if not stack and path == root:
                    os.close(root_fd)
                elif stack:
                    stack[-1][3] += size
                    if 1 <= level <= depth:
                        heap = folders.setdefault(level, [])
                        heapq.heappush(heap, (size, str(path), str(root)))
                        if len(heap) > limit:
                            heapq.heappop(heap)
            # Include the bytes accumulated in unfinished folders when a budget expires.
            while stack:
                path, level, iterator, size, fd = stack.pop()
                iterator.close()
                os.close(fd)
                if stack:
                    stack[-1][3] += size
                if 1 <= level <= depth:
                    heap = folders.setdefault(level, [])
                    heapq.heappush(heap, (size, str(path), str(root)))
                    if len(heap) > limit:
                        heapq.heappop(heap)
        if reason:
            break
    return {
        "folders": [
            row(Path(path), Path(root), level, size)
            for level, heap in sorted(folders.items())
            for size, path, root in sorted(heap, reverse=True)
        ],
        "files": [
            row(Path(path), Path(root), len(Path(path).relative_to(root).parts), size)
            for size, path, root in sorted(files, reverse=True)
        ],
        "scanned_bytes": scanned,
        "partial": reason is not None,
        "reason": reason,
        "errors": errors,
        "not_scanned": sorted(skipped),
    }


class StorageBreakdown:
    def __init__(self, core):
        self.core = core
        self.db = core.storage.db
        self.running = None
        self.mounts = mounted_volumes

    async def request(self, client, args):
        self.core.disk_health.enabled()
        label = args["label"]
        depth, limit = args.get("depth", 2), args.get("limit", 15)
        if self.running:
            return {**self.running, "truncated": False, "limit": limit}
        cached = self.db.execute(
            "SELECT * FROM storage_breakdown_cache WHERE label=?", (label,)
        ).fetchone()
        if (
            not args.get("refresh", False)
            and cached
            and 0 <= time.time() - cached["sampled_at"] < HOUR
            and cached["depth"] >= depth
            and cached["limit_count"] >= limit
        ):
            result = json.loads(cached["payload"])
            result["folders"] = [
                r
                for level in range(1, depth + 1)
                for r in [f for f in result["folders"] if f["depth"] == level][:limit]
            ]
            result["files"] = result["files"][:limit]
            return {"status": "ok", "limit": limit, **result}
        # Use the existing sample only. This operation never refreshes disks or SMART.
        inventory = self.db.execute(
            "SELECT sampled_at,payload FROM storage_inventory WHERE host='mac'"
        ).fetchone()
        sample = json.loads(inventory["payload"]) if inventory else {}
        volumes = [v for v in sample.get("volumes", []) if v["label"] == label]
        if not volumes:
            raise CapabilityError("not_found", "Local storage label not found; read storage_status")
        volume = next((v for v in volumes if v.get("role") == "data"), volumes[0])
        home = Path.home()
        defaults = (
            [
                home,
                Path("/private/var/folders"),
                Path("/private/tmp"),
                Path("/Library/Caches"),
                Path("/opt"),
            ]
            if volume.get("role") == "data"
            else [Path(volume["mount"])]
        )
        roots = [
            Path(p).expanduser()  # noqa: ASYNC240 - config paths only; no filesystem I/O
            for p in self.core.config.storage["breakdown"]["roots"].get(label, defaults)
        ]

        async def operation(job_id):
            stop = threading.Event()
            worker = None
            try:
                mounts = self.mounts()
                worker = asyncio.create_task(
                    asyncio.to_thread(scan, roots, depth, limit, mounts, home, stop)
                )
                result = await asyncio.shield(worker)
                result.update(
                    label=label,
                    used_bytes=volume["used_bytes"],
                    free_bytes=volume["free_bytes"],
                    sampled_at=time.time(),
                    volume_sampled_at=inventory["sampled_at"],
                )
                with self.db:
                    self.db.execute(
                        "INSERT OR REPLACE INTO storage_breakdown_cache VALUES (?,?,?,?,?)",
                        (label, result["sampled_at"], depth, limit, json.dumps(result)),
                    )
                return {"status": "ok", "limit": limit, **result}
            finally:
                stop.set()
                try:
                    if worker is not None:
                        await asyncio.shield(worker)
                finally:
                    self.running = None

        self.running = self.core.jobs.submit("storage_breakdown", client, operation)
        handle = self.running

        def finished(task):
            if self.running is handle:
                self.running = None

        self.core.jobs.tasks[handle["job_id"]].add_done_callback(finished)
        return {**self.running, "truncated": False, "limit": limit}
