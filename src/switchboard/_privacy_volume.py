"""Isolated child for one volume read; exits with a fixed code, never prints file names."""

import errno
import os
import sys

RESULTS = {0: "readable", 10: "wedged", 11: "denied", 12: "not_mounted", 13: "unknown"}


def check(path):
    try:
        # Do mount detection here too: no potentially wedged filesystem calls in the
        # monitor process. Configured paths must be volume roots, not subdirectories.
        volume = os.stat(path, follow_symlinks=False)
        parent = os.stat(os.path.dirname(path))
        if volume.st_dev == parent.st_dev:
            return 12
        with os.scandir(path) as entries:
            next(entries, None)  # Force a directory read, including for an empty root.
        return 0
    except OSError as exc:
        if exc.errno == errno.EINTR:
            return 10
        if exc.errno in {errno.EPERM, errno.EACCES}:
            return 11
        if exc.errno in {errno.ENOENT, errno.ENOTDIR}:
            return 12
        return 13


if __name__ == "__main__":
    sys.exit(check(sys.argv[1]) if len(sys.argv) == 2 else 13)
