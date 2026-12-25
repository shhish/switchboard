"""Read registered Apple app assets and cache Duet's rendered icons."""

import base64
import hashlib
import json
import os
import re
import signal
import struct
import subprocess
import tempfile
from pathlib import Path
from threading import Lock
from time import monotonic

from .auth import private_dir

ICON_SIZE = 180
RENDER_SECONDS = 60
SKIP_DIRS = {"build", ".build", "DerivedData"}
ICON_LOCK = Lock()
PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def asset_paths(repo):
    accent_paths, icon_paths = [], []
    for root, dirs, _files in repo.walk():
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS and not name.startswith(".")]
        for name, matches in (("AppIcon.icon", icon_paths), ("AccentColor.colorset", accent_paths)):
            if name in dirs:
                path = root / name
                if not path.is_symlink():
                    matches.append(path)
                dirs.remove(name)

    def rank(path):
        parts = path.relative_to(repo).parts
        return (parts[0] != repo.name, len(parts), parts)

    return min(accent_paths, key=rank, default=None), min(icon_paths, key=rank, default=None)


def rgb(components):
    channels = [components[key] for key in ("red", "green", "blue")]
    bare_hex = any(
        isinstance(v, str) and re.fullmatch(r"[0-9A-Fa-f]{1,2}", v) and not v.isdecimal()
        for v in channels
    )
    byte_strings = any(isinstance(v, str) and v.isdecimal() and int(v) > 1 for v in channels)
    result = []
    for value in channels:
        if isinstance(value, str) and value.startswith(("0x", "0X", "#")):
            number, maximum = int(value.removeprefix("#"), 16), 255
        elif bare_hex and isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{1,2}", value):
            number, maximum = int(value, 16), 255
        elif type(value) is int or (isinstance(value, str) and value.isdecimal() and byte_strings):
            number, maximum = int(value), 255
        elif type(value) in (float, str):
            number, maximum = float(value), 1
        else:
            raise ValueError
        if not 0 <= number <= maximum:
            raise ValueError
        result.append(round(number * (255 / maximum)))
    return "#" + "".join(f"{channel:02X}" for channel in result)


def read_accent(path):
    if path is None:
        return None
    try:
        colors = json.loads((path / "Contents.json").read_bytes())["colors"]
        light = dark = None
        for entry in colors:
            if entry.get("idiom") != "universal":
                continue
            appearances = entry.get("appearances", [])
            is_dark = {"appearance": "luminosity", "value": "dark"} in appearances
            if appearances and not is_dark:
                continue
            try:
                color = rgb(entry["color"]["components"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if is_dark:
                dark = color
            else:
                light = color
        return {"light": light, "dark": dark or light} if light else None
    except (AttributeError, OSError, KeyError, TypeError, ValueError):
        return None


def newest_mtime(bundle):
    newest = bundle.stat().st_mtime_ns
    for root, dirs, files in bundle.walk():
        for name in dirs + files:
            newest = max(newest, (root / name).lstat().st_mtime_ns)
    return newest


def png_size(data):
    if len(data) >= 24 and data.startswith(PNG_HEADER):
        return struct.unpack(">II", data[16:24])
    return 0, 0


def run_render_command(command, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    with subprocess.Popen(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    ) as process:
        try:
            code = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    if code:
        raise subprocess.CalledProcessError(code, command)


def render_icon(bundle, directory, deadline):
    with tempfile.TemporaryDirectory(prefix=".render-", dir=directory) as out:
        output = Path(out)
        run_render_command(
            [
                "/usr/bin/xcrun",
                "actool",
                str(bundle),
                "--compile",
                out,
                "--app-icon",
                "AppIcon",
                "--platform",
                "iphoneos",
                "--minimum-deployment-target",
                "26.0",
                "--target-device",
                "iphone",
                "--output-partial-info-plist",
                str(output / "info.plist"),
            ],
            deadline,
        )
        sizes = [(png_size(path.read_bytes()), path) for path in output.glob("*.png")]
        if not sizes:
            return None
        _, largest = max(sizes, key=lambda entry: entry[0][0] * entry[0][1])
        scaled = output / "duet.png"
        run_render_command(
            [
                "/usr/bin/sips",
                "-z",
                str(ICON_SIZE),
                str(ICON_SIZE),
                str(largest),
                "--out",
                str(scaled),
            ],
            deadline,
        )
        data = scaled.read_bytes()
        return data if png_size(data) == (ICON_SIZE, ICON_SIZE) else None


def read_icon(bundle, state_dir, deadline):
    if bundle is None:
        return None
    try:
        directory = state_dir / "duet-icons"
        private_dir(directory)
        mtime = newest_mtime(bundle)
        key = hashlib.sha256(os.fsencode(bundle)).hexdigest()[:24]
        cached = directory / f"{key}-{ICON_SIZE}-{mtime}.png"
        try:
            return cached.read_bytes()
        except FileNotFoundError:
            pass
        if not ICON_LOCK.acquire(timeout=max(0, deadline - monotonic())):
            return None
        try:
            # Other calls can have populated this entry while we waited for the renderer.
            if cached.is_file():
                return cached.read_bytes()
            data = render_icon(bundle, directory, min(deadline, monotonic() + RENDER_SECONDS))
            if data is not None and newest_mtime(bundle) == mtime:
                fd, name = tempfile.mkstemp(prefix=".icon-", dir=directory)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(data)
                    os.replace(name, cached)
                finally:
                    Path(name).unlink(missing_ok=True)
                for previous in directory.glob(f"{key}-{ICON_SIZE}-*.png"):
                    if previous != cached:
                        previous.unlink(missing_ok=True)
                return data
        finally:
            ICON_LOCK.release()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def list_assets(workspace, state_dir, selected):
    try:
        registry = json.loads((workspace / "config" / "apple-apps.json").read_bytes())["apps"]
    except (OSError, KeyError, TypeError, ValueError):
        return []
    if not isinstance(registry, list):
        return []
    # Bound cold lists as a whole as well as single-app rendering.
    deadline = monotonic() + RENDER_SECONDS
    apps = []
    for app in registry:
        if not isinstance(app, dict) or not all(
            isinstance(app.get(key), str) for key in ("repo", "name")
        ):
            continue
        relative = Path(app["repo"])
        repo = relative.name
        root = workspace / relative
        if not repo or not root.is_relative_to(workspace) or ".." in relative.parts:
            continue
        if selected is not None and repo.casefold() != selected.casefold():
            continue
        accent, icon = asset_paths(root) if root.is_dir() else (None, None)
        data = read_icon(icon, state_dir, deadline)
        entry = {
            "repo": repo,
            "name": app["name"],
            "accent": read_accent(accent),
            "icon_sha": hashlib.sha256(data).hexdigest()[:16] if data is not None else None,
        }
        if selected is not None and data is not None:
            entry["icon_png_b64"] = base64.b64encode(data).decode("ascii")
        apps.append(entry)
    return apps
