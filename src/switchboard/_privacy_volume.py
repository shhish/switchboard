"""Isolated child for one volume read; exits with a fixed code, never prints file names."""

import errno
import os
import stat
import sys

RESULTS = {0: "readable", 10: "wedged", 11: "denied", 12: "not_mounted", 13: "unknown"}

SCAN_LIMIT = 512
MAX_DEPTH = 5


def read_file(root):
    remaining = SCAN_LIMIT

    def walk(directory, depth):
        nonlocal remaining
        with os.scandir(directory) as entries:
            for entry in entries:
                remaining -= 1
                if not entry.name.startswith("."):
                    if depth < MAX_DEPTH and entry.is_dir(follow_symlinks=False):
                        if remaining and walk(entry.path, depth + 1):
                            return True
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        except FileNotFoundError:
                            continue
                        try:
                            if stat.S_ISREG(os.fstat(fd).st_mode) and os.read(fd, 1):
                                return True
                        finally:
                            os.close(fd)
                if remaining <= 0:
                    break
        return False

    return walk(root, 0)


def check(path):
    try:
        # Do mount detection here too: no potentially wedged filesystem calls in the
        # monitor process. Configured paths must be volume roots, not subdirectories.
        volume = os.stat(path, follow_symlinks=False)
        parent = os.stat(os.path.dirname(path))
        if volume.st_dev == parent.st_dev:
            return 12
        return 0 if read_file(path) else 13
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
