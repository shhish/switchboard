"""Functional macOS privacy checks in fresh, disposable processes.

Expired approval log lines are optional context only: wedges can produce none,
and healthy Macs can produce some. Recovery uses the phone-approved privacy-reset
recipe; no root command is executed by this probe.
"""

import asyncio
import re
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp

from . import _monitor_probe, hostcmd
from ._privacy_volume import RESULTS
from .backends import Backends
from .errors import CapabilityError

MARKER = hostcmd.PRIVACY_PROMPT_MARKER
ARGV = hostcmd.PRIVACY_PROMPT_ARGV
# e.g. "... watchdog expired for approval entry 193863 (kTCCServicePhotos, pid 98839)"
ENTRY = re.compile(re.escape(MARKER) + r" \d+ \(kTCCService([A-Za-z]{1,64}), pid (\d{1,7})\)")
MAX_SERVICES = 6
VOLUME_TIMEOUT_S = 30
PLEX_DISCOVERY_S = 12
PLEX_RANGE_S = 16
PLEX_FAILURES = 3


def reading(text):
    """Counts of expired approval waits in the window, by permission, plus process count."""
    services = Counter()
    pids = set()
    for service, pid in ENTRY.findall(text):
        services[service] += 1
        pids.add(pid)
    return {
        "waits": sum(services.values()),
        "processes": len(pids),
        "services": dict(services.most_common(MAX_SERVICES)),
    }


async def sample_log():
    """Optional, bounded context; an unreadable log never changes probe status."""
    code, text, _ = await hostcmd.run(ARGV, timeout_s=5)
    if code != 0:
        return None
    return reading(text)


async def sample_volume(path):
    key = ("privacy-volume", path)
    if _monitor_probe.children.blocked(key):
        return "unknown"
    process = None
    try:
        async with asyncio.timeout(VOLUME_TIMEOUT_S):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                str(Path(__file__).with_name("_privacy_volume.py")),
                path,
                env={"PATH": "/usr/bin:/bin"},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return RESULTS.get(await process.wait(), "unknown")
    except (TimeoutError, OSError):
        return "unknown"
    finally:
        await _monitor_probe.children.finish(key, process)


def plex_parts(data, volumes):
    items = data.get("MediaContainer", {}).get("Metadata", [])
    for item in items:
        for media in item.get("Media", []):
            for part in media.get("Part", []):
                key, file = part.get("key"), part.get("file")
                if (
                    isinstance(key, str)
                    and re.fullmatch(r"/library/parts/[0-9]+/(?:[0-9]+/)?file(?:\.[\w-]+)?", key)
                    and isinstance(file, str)
                    and any(Path(file).is_relative_to(root) for root in volumes)
                ):
                    yield file, key


async def probe_plex(settings, volumes):
    """Check distinct catalogued files; a single stale catalog entry is inconclusive."""
    backends = Backends(SimpleNamespace(backends={"plex": settings}))
    async with aiohttp.ClientSession(
        trust_env=False, timeout=aiohttp.ClientTimeout(total=4)
    ) as backends.session:
        parts = {}
        try:
            async with asyncio.timeout(PLEX_DISCOVERY_S):
                sections = await backends.get("plex", "/library/sections")
                for section in sections.get("MediaContainer", {}).get("Directory", [])[:16]:
                    key = section.get("key")
                    if not isinstance(key, str) or not re.fullmatch(r"[0-9]+", key):
                        continue
                    kind = {"movie": 1, "show": 4}.get(section.get("type"))
                    if kind is None:
                        continue
                    items = await backends.get(
                        "plex",
                        f"/library/sections/{key}/all",
                        params={
                            "type": kind,
                            "X-Plex-Container-Start": 0,
                            "X-Plex-Container-Size": 12,
                        },
                    )
                    for file, part in plex_parts(items, volumes):
                        parts.setdefault(file, part)
                        if len(parts) >= PLEX_FAILURES:
                            break
                    if len(parts) >= PLEX_FAILURES:
                        break
        except (TimeoutError, CapabilityError):
            return "unknown"

        async def read_part(part):
            try:
                async with backends.session.get(
                    settings["url"] + part,
                    headers={**backends.headers("plex"), "Range": "bytes=0-0"},
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=PLEX_RANGE_S),
                ) as response:
                    if response.status == 404:
                        return "missing"
                    if response.status in {200, 206} and await response.content.read(1):
                        return "readable"
            except (TimeoutError, aiohttp.ClientError, CapabilityError):
                pass
            return "unknown"

        results = await asyncio.gather(*(read_part(part) for part in set(parts.values())))
        if results.count("missing") >= PLEX_FAILURES:
            return "wedged"
        if "readable" in results:
            return "readable"
    return "unknown"


async def sample(volumes, *, log_detail=False, plex=None):
    async def optional_log():
        try:
            return await sample_log() if log_detail else None
        except Exception:
            return None

    async def playback():
        if not volumes or not plex or not plex.get("enabled", True):
            return None
        url = urlsplit(plex.get("url", ""))
        if url.scheme != "http" or url.hostname != "127.0.0.1" or url.port != 32400:
            return None
        try:
            return (
                await _monitor_probe.run(
                    "plex", [plex, volumes], timeout_s=PLEX_DISCOVERY_S + PLEX_RANGE_S + 5
                )
                or "unknown"
            )
        except (TimeoutError, OSError, ValueError, CapabilityError):
            return "unknown"

    # Each volume and the Plex playback check have independent hard budgets.
    *results, log, plex_result = await asyncio.gather(
        *(sample_volume(path) for path in volumes), optional_log(), playback()
    )
    counts = Counter(results)
    wedged = counts["wedged"] or plex_result == "wedged"
    readable = counts["readable"] or plex_result == "readable"
    status = "degraded" if wedged else "up" if readable else "unknown"
    return {"status": status, "volumes": dict(counts), "log": log, "plex": plex_result}


LABELS = {
    "SystemPolicyRemovableVolumes": "external drives",
    "SystemPolicyNetworkVolumes": "network drives",
    "SystemPolicyAllFiles": "Full Disk Access",
    "SystemPolicyAppBundles": "App Management",
    "SystemPolicyAppData": "other apps' data",
    "SystemPolicyDocumentsFolder": "Documents",
    "SystemPolicyDesktopFolder": "Desktop",
    "SystemPolicyDownloadsFolder": "Downloads",
    "FileProviderDomain": "cloud files",
    "Photos": "Photos",
}


def describe(detail):
    return ", ".join(
        f"{LABELS.get(name, name)} ({count})" for name, count in detail["services"].items()
    )
