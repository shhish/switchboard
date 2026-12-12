"""Apple Music over the signed helper, with private in-memory library snapshots."""

import asyncio
import json
import os
import plistlib
import re
import stat
import struct
import tempfile
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from yarl import URL

from .errors import CapabilityError
from .eventkit import EventKit
from .remote import project
from .schema import obj, string

PAGE_SIZE = 1000
SNAPSHOT_TIMEOUT = 245
MAX_IMAGE = 10 * 1024 * 1024
ITUNES_SEARCH = "https://itunes.apple.com/search"
ARTWORK_HTTP_TIMEOUT = 15
ID = {**string(16), "pattern": r"^[0-9A-F]{16}$"}
TEXT = {"type": "string", "maxLength": 300}
COUNT = {"type": "integer", "minimum": 0, "maximum": 2**63 - 1}
SECONDS = {"type": "number", "minimum": 0, "maximum": 2**53 - 1}
BOOL = {"type": "boolean"}
DATE = {"type": ["string", "null"], "minLength": 1, "maxLength": 64}
YEAR = {"type": ["integer", "null"], "minimum": 0, "maximum": 9999}
PATH = {**string(4096), "pattern": r"^/[^\x00]+$"}
RATING = {"type": "integer", "enum": [0, 20, 40, 60, 80, 100]}


def enum(*values):
    return {"type": "string", "enum": list(values)}


def array(items, maximum, minimum=0):
    return {"type": "array", "items": items, "minItems": minimum, "maxItems": maximum}


def record(**fields):
    return obj(fields, fields)


STATUS = record(
    running=BOOL, automation=enum("authorized", "not_determined", "denied", "unavailable")
)
TRACK = record(
    id=ID,
    name=TEXT,
    artist=TEXT,
    album=TEXT,
    album_artist=TEXT,
    genre=TEXT,
    year=YEAR,
    duration_s=SECONDS,
    plays=COUNT,
    skips=COUNT,
    rating=RATING,
    favorited=BOOL,
    disliked=BOOL,
    cloud=TEXT,
    added=DATE,
    played=DATE,
    kind=TEXT,
)
PLAYLIST_KIND = enum("user", "smart", "folder", "special")
NULLABLE_ID = {**ID, "type": ["string", "null"]}
PLAYLIST = record(
    id=ID,
    name=TEXT,
    kind=PLAYLIST_KIND,
    special=TEXT,
    parent_id=NULLABLE_ID,
    tracks=COUNT,
    duration_s=SECONDS,
    shared=BOOL,
)
PLAYER = record(
    state=enum("playing", "paused", "stopped", "fast forwarding", "rewinding"),
    track={**TRACK, "type": ["object", "null"]},
)
IDS = array(ID, 200)
ARTWORK_IDS = array(ID, 50)
# Artist and contains were verified with a live Music import. The other
# field and operator codes come from the iTunes format and are unverified in Music.
SMART_FIELDS = {
    "name": 0x02,
    "album": 0x03,
    "artist": 0x04,
    "genre": 0x08,
    "comment": 0x0E,
    "composer": 0x12,
    "album_artist": 0x47,
}
SMART_OPERATORS = {
    "is": 0x01000001,
    "contains": 0x01000002,
    "starts_with": 0x01000004,
    "ends_with": 0x01000008,
    "is_not": 0x03000001,
    "does_not_contain": 0x03000002,
}
SMART_MATCH = {"all": 0, "any": 1}
SMART_PLAYLIST = record(**(PLAYLIST["properties"] | {"kind": enum("smart")}))
# All methods are explicitly admitted. Access prompting uses a separate owner-only entry point.
METHODS = {
    "status": (10, STATUS),
    "tracks": (60, record(total=COUNT, tracks=array(TRACK, PAGE_SIZE))),
    "artwork_missing": (180, record(ids=array(ID, 110_000))),
    "playlists": (60, record(playlists=array(PLAYLIST, 20_000))),
    "playlist_tracks": (60, record(total=COUNT, ids=array(ID, PAGE_SIZE))),
    "playlist_create": (60, record(playlist=PLAYLIST)),
    "playlist_import": (60, record(playlist=SMART_PLAYLIST)),
    "playlist_rename": (60, record(playlist=PLAYLIST)),
    "playlist_add": (120, record(added=COUNT, missing=IDS)),
    "playlist_remove": (120, record(removed=COUNT, missing=IDS)),
    "playlist_delete": (60, record(deleted={**BOOL, "enum": [True]})),
    "track_update": (120, record(updated=COUNT, missing=IDS)),
    "tracks_delete": (120, record(deleted=COUNT, missing=IDS)),
    "artwork_export": (60, record(path=PATH, format=enum("jpeg", "png"))),
    "artwork_set": (120, record(updated=COUNT, missing=ARTWORK_IDS, failed=ARTWORK_IDS)),
    "now_playing": (
        10,
        record(
            **PLAYER["properties"],
            playlist_id=NULLABLE_ID,
            position_s={**SECONDS, "type": ["number", "null"]},
            shuffle=BOOL,
            repeat=enum("off", "one", "all"),
            volume={"type": "integer", "minimum": 0, "maximum": 100},
        ),
    ),
    "control": (30, PLAYER),
}
WRITES = {
    "playlist_create",
    "playlist_import",
    "playlist_rename",
    "playlist_add",
    "playlist_remove",
    "playlist_delete",
    "track_update",
    "tracks_delete",
    "artwork_set",
    "control",
}


def invalid_response():
    return CapabilityError("backend_invalid", "Invalid Apple Music helper response")


def project_result(data, schema):
    # The shared projector clips arrays. A Music page must fail on overflow to preserve offsets.
    try:
        for key, spec in schema["properties"].items():
            if spec.get("type") == "array" and isinstance(data.get(key), list):
                if len(data[key]) > spec["maxItems"]:
                    raise ValueError
        return project(data, schema)
    except (CapabilityError, ValueError):
        raise invalid_response() from None


def track_date(value):
    return datetime.fromisoformat(value) if value is not None else None


def validate_track(track):
    for key in ("added", "played"):
        value = track[key]
        try:
            if value is not None and ("T" not in value or track_date(value).utcoffset() is None):
                raise ValueError
        except ValueError:
            raise invalid_response() from None


def image_format(header):
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    return None


def smart_playlist_xml(name, match, rules):
    criteria = bytearray(
        struct.pack(">4sIII120x", b"SLst", 0x00010001, len(rules), SMART_MATCH[match])
    )
    for rule in rules:
        value = rule["value"].encode("utf-16-be")
        criteria.extend(
            struct.pack(
                ">II44xI",
                SMART_FIELDS[rule["field"]],
                SMART_OPERATORS[rule["operator"]],
                len(value),
            )
        )
        criteria.extend(value)
    return plistlib.dumps(
        {
            "Major Version": 1,
            "Minor Version": 1,
            "Tracks": {},
            "Playlists": [
                {
                    "Name": name,
                    "Smart Info": bytes([1, 1, 0, 1]) + bytes(108),
                    "Smart Criteria": bytes(criteria),
                    "Playlist Items": [],
                }
            ],
        }
    )


class Music(EventKit):
    def __init__(self, config):
        super().__init__(config, backend="music")
        self.artwork_dir = Path.home() / "Library/Application Support/switchboard/music-artwork"
        self._snapshot = None
        self._missing = None
        self._snapshot_lock = asyncio.Lock()
        self._missing_lock = asyncio.Lock()
        self._generation = 0

    def require_enabled(self):
        if not self.config.backends["music"]["enabled"]:
            raise CapabilityError("backend_disabled", "music is disabled")

    def _invalidate(self):
        self._generation += 1
        self._snapshot = self._missing = None

    async def call(self, method, args=None):
        prefix, _, operation = method.partition(".")
        if prefix != "music" or operation not in METHODS:
            raise CapabilityError("invalid_arguments", "Unknown Apple Music operation")
        args = args or {}
        timeout, schema = METHODS[operation]
        writing = operation in WRITES
        if writing:
            self._invalidate()
        try:
            data = project_result(await self._request(method, args, timeout), schema)
            if operation in {"tracks", "playlist_tracks"}:
                rows = data["tracks"] if operation == "tracks" else data["ids"]
                remaining = max(0, data["total"] - args.get("offset", 0))
                if len(rows) != min(args.get("limit", PAGE_SIZE), remaining):
                    raise invalid_response()
            if operation == "tracks":
                for row in data["tracks"]:
                    validate_track(row)
            if operation in {"now_playing", "control"} and data["track"] is not None:
                validate_track(data["track"])
            if operation == "playlist_rename" and data["playlist"]["id"] != args["playlist_id"]:
                raise invalid_response()
            if operation in {"playlist_create", "playlist_import"} and data["playlist"][
                "parent_id"
            ] != args.get("parent_id"):
                raise invalid_response()
            if "missing" in data:
                validate_write_counts(data, args["track_ids"])
            if operation == "artwork_export":
                try:
                    _, fmt = self._check_artwork(data["path"], "export")
                    if fmt != data["format"]:
                        raise ValueError
                except (OSError, ValueError):
                    raise invalid_response() from None
            return data
        finally:
            # A helper can apply part of a write before returning an error or timing out.
            if writing:
                self._invalidate()

    async def request_access(self):
        """Local authenticated owner CLI only."""
        return project_result(await self._request("music.request_access", {}, 180), STATUS)

    async def import_smart_playlist(self, name, rules, match="all", parent_id=None):
        self.require_enabled()
        try:
            data = smart_playlist_xml(name, match, rules)
        except ValueError:
            raise CapabilityError(
                "invalid_arguments", "Playlist name and rules must be valid Unicode for Music"
            ) from None
        try:
            folder = self.artwork_subdir("import", create=True)
            with tempfile.NamedTemporaryFile(
                dir=folder, suffix=".xml", delete_on_close=False
            ) as file:
                file.write(data)
                file.close()
                args = {"path": file.name}
                if parent_id is not None:
                    args["parent_id"] = parent_id
                return await self.call("music.playlist_import", args)
        except (OSError, ValueError):
            raise CapabilityError(
                "backend_error", "Could not stage the smart playlist in the Music import directory"
            ) from None

    async def probe(self):
        if not self.config.backends["music"]["enabled"]:
            return {"status": "disabled", "reason": "disabled in config"}
        try:
            status = await self.call("music.status")
        except CapabilityError as exc:
            return {"status": "down", "reason": str(exc)}
        closed = not status["running"] and status["automation"] == "unavailable"
        return {
            "status": "ok" if status["automation"] == "authorized" or closed else "degraded",
            "reason": "reachable; Music is closed and opens on demand"
            if closed
            else "reachable; Automation status reported without prompting",
            **status,
        }

    async def snapshot(self):
        self.require_enabled()
        async with asyncio.timeout(SNAPSHOT_TIMEOUT), self._snapshot_lock:
            if self._snapshot and time.monotonic() < self._snapshot[0]:
                return self._snapshot[1]
            generation = self._generation
            tracks = {}
            total = None
            while total is None or len(tracks) < total:
                page = await self.call("music.tracks", {"offset": len(tracks), "limit": PAGE_SIZE})
                if total is not None and total != page["total"]:
                    raise invalid_response()
                total = page["total"]
                for track in page["tracks"]:
                    if track["id"] in tracks:
                        raise invalid_response()
                    tracks[track["id"]] = track
            if generation == self._generation:
                self._snapshot = (time.monotonic() + 300, tracks)
            return tracks

    async def artwork_missing(self):
        self.require_enabled()
        async with self._missing_lock:
            if self._missing and time.monotonic() < self._missing[0]:
                return self._missing[1]
            generation = self._generation
            ids = (await self.call("music.artwork_missing"))["ids"]
            if len(set(ids)) != len(ids):
                raise invalid_response()
            missing = frozenset(ids)
            if generation == self._generation:
                self._missing = (time.monotonic() + 3600, missing)
            return missing

    def artwork_subdir(self, kind, *, create=False):
        path = self.artwork_dir / kind
        for directory in (self.artwork_dir, path):
            if create:
                directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
        return path

    def _check_artwork(self, value, kind):
        path = Path(value)
        if path.parent != self.artwork_subdir(kind) or not path.is_absolute():
            raise ValueError
        # O_NONBLOCK also avoids hanging on a FIFO before fstat rejects it.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError
            if not 0 < info.st_size <= MAX_IMAGE or not (fmt := image_format(file.read(8))):
                raise ValueError
        return str(path), fmt

    def import_path(self, value):
        try:
            if "\x00" in value:
                raise ValueError
            path, _ = self._check_artwork(value, "import")
            return path
        except (OSError, ValueError):
            raise CapabilityError(
                "invalid_arguments",
                "Use a regular JPEG or PNG up to 10 MB directly inside the "
                "Music artwork import directory",
            ) from None

    async def lookup_artwork(self, track_ids):
        track = (await self.snapshot()).get(track_ids[0])
        if track is None:
            raise CapabilityError("not_found", "First track is absent from the Music library")
        artist, album = track["artist"], track["album"]
        wanted = (normalized(artist), normalized(album))
        if not all(wanted):
            raise CapabilityError(
                "invalid_arguments", "Artwork lookup needs a track artist and album"
            )
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=ARTWORK_HTTP_TIMEOUT)
        ) as session:
            try:
                search = await fetch_bytes(
                    session,
                    ITUNES_SEARCH,
                    256 * 1024,
                    params={"entity": "album", "limit": "5", "term": f"{artist} {album}"},
                )
                results = json.loads(search)["results"]
                if not isinstance(results, list) or len(results) > 5:
                    raise ValueError
            except (ValueError, KeyError, TypeError, RecursionError):
                raise CapabilityError(
                    "backend_invalid", "Invalid iTunes album search response"
                ) from None
            match = next(
                (
                    row
                    for row in results
                    if isinstance(row, dict)
                    and (normalized(row.get("artistName")), normalized(row.get("collectionName")))
                    == wanted
                ),
                None,
            )
            if match is None:
                raise CapabilityError(
                    "not_found", "No iTunes album matches the track artist and album"
                )
            data = await fetch_bytes(session, artwork_url(match.get("artworkUrl100")), MAX_IMAGE)
        fmt = image_format(data)
        if not fmt:
            raise CapabilityError("backend_invalid", "iTunes artwork is not a JPEG or PNG")
        try:
            folder = self.artwork_subdir("import", create=True)
            with tempfile.NamedTemporaryFile(
                dir=folder, suffix=f".{fmt}", delete_on_close=False
            ) as image:
                image.write(data)
                image.close()
                return await self.call(
                    "music.artwork_set", {"track_ids": track_ids, "path": image.name}
                )
        except (OSError, ValueError):
            raise CapabilityError(
                "backend_error", "Could not stage iTunes artwork in the Music import directory"
            ) from None


def normalized(value):
    if not isinstance(value, str):
        return ""
    text = value.casefold().replace("’", "").replace("'", "")
    return " ".join(re.sub(r"[^\w]+|_", " ", text).split())


def artwork_url(value):
    try:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError
        url = URL(value)
        if (
            url.scheme != "https"
            or not (url.host or "").endswith(".mzstatic.com")
            or url.port != 443
            or url.user is not None
            or url.password is not None
        ):
            raise ValueError
        path, count = re.subn(r"/100x100[^/.]*(?=\.[a-zA-Z]+$)", "/1200x1200bb", url.raw_path)
        if count != 1:
            raise ValueError
        return url.with_path(path, encoded=True, keep_query=True)
    except ValueError:
        raise CapabilityError("backend_invalid", "iTunes returned an invalid artwork URL") from None


async def fetch_bytes(session, url, maximum, *, params=None):
    try:
        async with session.get(url, params=params, allow_redirects=False) as response:
            if response.status != 200:
                raise CapabilityError("backend_error", "iTunes artwork request failed")
            if response.content_length is not None and response.content_length > maximum:
                raise CapabilityError("backend_invalid", "iTunes response exceeded the size limit")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(data) + len(chunk) > maximum:
                    raise CapabilityError(
                        "backend_invalid", "iTunes response exceeded the size limit"
                    )
                data.extend(chunk)
            return data
    except (aiohttp.ClientError, TimeoutError):
        raise CapabilityError("backend_down", "iTunes artwork service unavailable") from None


def validate_write_counts(data, ids):
    unavailable = data["missing"] + data.get("failed", [])
    if len(set(unavailable)) != len(unavailable) or not set(unavailable) <= set(ids):
        raise invalid_response()
    # Playlist removal may remove several occurrences of the same track.
    for key in ("added", "updated", "deleted"):
        if key in data and data[key] > len(set(ids)) - len(unavailable):
            raise invalid_response()
