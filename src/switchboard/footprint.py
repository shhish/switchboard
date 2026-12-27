"""Real memory per process: Activity Monitor's figure, compressed and swapped pages included.

Resident size (`ps` RSS) hides what macOS has compressed: on 2026-12-26 Plex showed
121 MB while holding 7,260 MB.
"""

import ctypes
import sys


class _Usage(ctypes.Structure):
    # RUSAGE_INFO_V0, sys/resource.h.
    _fields_ = (
        ("uuid", ctypes.c_uint8 * 16),
        ("counters", ctypes.c_uint64 * 7),
        ("phys_footprint", ctypes.c_uint64),
        ("start", ctypes.c_uint64),
        ("exit", ctypes.c_uint64),
    )


def footprint_mb(pid):
    """None when unknown: another user's process, one that has exited, or not a Mac."""
    if sys.platform != "darwin":
        return None
    usage = _Usage()
    if ctypes.CDLL(None).proc_pid_rusage(ctypes.c_int(pid), 0, ctypes.byref(usage)):
        return None
    return round(usage.phys_footprint / 1024**2, 2)
