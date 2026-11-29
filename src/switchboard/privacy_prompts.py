"""Functional macOS privacy checks in fresh, disposable processes.

Expired approval log lines are optional context only: wedges can produce none,
and healthy Macs can produce some. Recovery uses the phone-approved privacy-reset
recipe; no root command is executed by this probe.
"""

import asyncio
import contextlib
import re
import sys
from collections import Counter
from pathlib import Path

from . import hostcmd
from ._privacy_volume import RESULTS

MARKER = hostcmd.PRIVACY_PROMPT_MARKER
ARGV = hostcmd.PRIVACY_PROMPT_ARGV
# e.g. "... watchdog expired for approval entry 193863 (kTCCServicePhotos, pid 98839)"
ENTRY = re.compile(re.escape(MARKER) + r" \d+ \(kTCCService([A-Za-z]{1,64}), pid (\d{1,7})\)")
MAX_SERVICES = 6
VOLUME_TIMEOUT_S = 20
REAP_TIMEOUT_S = 5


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
    except TimeoutError:
        return "wedged" if process is not None else "unknown"
    except OSError:
        return "unknown"
    finally:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            # A child stuck in the kernel may not die at once. Never let it stall
            # later samples: a wedge that keeps going must still reach its page.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), REAP_TIMEOUT_S)


async def sample(volumes, *, log_detail=False):
    async def optional_log():
        try:
            return await sample_log() if log_detail else None
        except Exception:
            return None

    # Each volume has its own fresh process and budget; one wedge cannot hide another.
    results = await asyncio.gather(*(sample_volume(path) for path in volumes), optional_log())
    counts = Counter(results[:-1])
    status = "degraded" if counts["wedged"] else "up" if counts["readable"] else "unknown"
    return {"status": status, "volumes": dict(counts), "log": results[-1]}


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
