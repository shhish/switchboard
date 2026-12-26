"""Fixed, disposable workers for monitor probes that may block in the kernel."""

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

WORKER = Path(__file__)
REAP_TIMEOUT_S = 1


class ChildCleanup:
    """Keep at most one round of stuck workers for a target until the kernel reaps them."""

    def __init__(self):
        self.reaping = {}

    def blocked(self, key):
        for target, children in list(self.reaping.items()):
            children[:] = [child for child in children if child.returncode is None]
            if not children:
                del self.reaping[target]
        return key in self.reaping

    async def finish(self, key, process):
        if process is None:
            return
        if process.returncode is None:
            self.reaping.setdefault(key, []).append(process)
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        # Process has no public close API. The subprocess transport closes every
        # pipe, even if the kernel has not let the child respond to SIGKILL.
        if transport := getattr(process, "_transport", None):
            transport.close()
        if process.returncode is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(REAP_TIMEOUT_S):
                    await process.wait()


children = ChildCleanup()


async def run(name, args, *, timeout_s):
    target = args
    if name in {"lan", "heartbeat"}:
        target = args[1]
    elif name == "plex":
        target = args[0]["url"]
    elif name == "pressure-reading":
        target = args[0]
    elif name == "storage-breakdown":
        target = args["label"]
    key = (name, target)
    if children.blocked(key):
        return None
    process = None
    try:
        async with asyncio.timeout(timeout_s):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                str(WORKER),
                name,
                env={"PATH": "/usr/bin:/bin"},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await process.communicate(json.dumps(args).encode())
            if process.returncode != 0:
                return None
            return json.loads(stdout)
    finally:
        # A blocked syscall can survive SIGKILL. Never wait indefinitely to reap it.
        await children.finish(key, process)


async def sample_filesystem(name, args=None):
    try:
        return await run(name, args, timeout_s=8)
    except (TimeoutError, OSError, ValueError):
        return None


async def work(name, args):
    if name in {"pressure", "pressure-reading"}:
        from switchboard import host_pressure

        if name == "pressure-reading":
            path, reading = args
            host_pressure.GOVERNOR_FILE = path
            return host_pressure.reading(*reading)
        host_pressure.GOVERNOR_FILE = args
        return await host_pressure.sample_local(include_reason=True)
    if name in {"lan", "heartbeat"}:
        from switchboard.errors import CapabilityError
        from switchboard.eventkit import EventKit

        settings, url = args
        if name == "heartbeat":
            from switchboard.alert_config import heartbeat_url
            from switchboard.auth import read_private

            url = heartbeat_url(read_private(Path(url), 2048))
        # A busy Mac answers late; the heartbeat has no other probe waiting on it.
        timeout = 15 if name == "heartbeat" else 4
        try:
            return await EventKit(
                SimpleNamespace(backends={"eventkit": settings}), timeout=timeout
            ).call("net.probe", {"url": url})
        except CapabilityError as exc:
            error = {
                "eventkit_timeout": "timeout",
                "eventkit_unauthorized": "denied",
                "eventkit_resource_denied": "denied",
            }.get(exc.code, "unavailable")
            return {"error": error}
    if name == "plex":
        from switchboard.privacy_prompts import probe_plex

        return await probe_plex(*args)
    if name == "mounts":
        from switchboard.mounts import mounted_volumes

        return mounted_volumes()
    if name == "storage-breakdown":
        from switchboard.storage_breakdown import in_worker

        return in_worker(args)
    if name == "snapshot-disks":
        from switchboard.services import disks

        return disks()
    if name in {"usage", "trash"}:
        from switchboard import disk_health

        return (disk_health.volume_usage if name == "usage" else disk_health.trash_size)(args)
    raise ValueError("Unknown monitor worker")


if __name__ == "__main__":
    # Use the checkout/release that started the worker, even with a shared editable venv.
    sys.path.insert(0, str(WORKER.parent.parent))
    try:
        print(json.dumps(asyncio.run(work(sys.argv[1], json.load(sys.stdin)))))
    except Exception:
        sys.exit(1)  # Probe inputs, private URL and exception details stay in the child.
