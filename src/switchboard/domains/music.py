"""Private Apple Music library analysis, playlist management and playback."""

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256

from ..errors import CapabilityError
from ..music import (
    BOOL,
    COUNT,
    DATE,
    ID,
    IDS,
    METHODS,
    PATH,
    PLAYLIST,
    SECONDS,
    SMART_FIELDS,
    SMART_MATCH,
    SMART_OPERATORS,
    SNAPSHOT_TIMEOUT,
    TEXT,
    YEAR,
    array,
    enum,
    invalid_response,
    normalized,
    record,
    track_date,
)
from ..schema import obj, string
from .common import ERROR, require_one

UNAVAILABLE = {"no longer available", "removed", "ineligible"}
FILTERS = enum(
    "all",
    "never_played",
    "unavailable",
    "duplicates",
    "missing_artwork",
    "loved",
    "disliked",
    "rated",
    "unrated",
    "top_played",
    "most_skipped",
    "recently_added",
    "recently_played",
)
NAME = {**string(200), "pattern": r"^[^\x00]*\S[^\x00]*$"}
SMART_RULE = record(field=enum(*SMART_FIELDS), operator=enum(*SMART_OPERATORS), value=string(255))
STARS = {"type": "integer", "minimum": 0, "maximum": 5}
TRACK_IDS = array(ID, 200, 1)
LIMIT = {"type": "integer", "minimum": 1, "maximum": 200}
PAGING = {"limit": LIMIT, "offset": COUNT}
ROW = obj(
    {
        "id": ID,
        "name": TEXT,
        "artist": TEXT,
        "album": TEXT,
        "genre": TEXT,
        "year": YEAR,
        "cloud": TEXT,
        "plays": COUNT,
        "skips": COUNT,
        "duration_s": SECONDS,
        "rating": STARS,
        "loved": BOOL,
        "disliked": BOOL,
        "added": DATE,
        "played": DATE,
        "group_key": string(32),
    },
    ("id",),
)
PLAYLIST_ROW = record(**PLAYLIST["properties"], folder_path=array(TEXT, 64))
TOTAL = {"type": "integer", "minimum": 0}
BUCKET = record(name=TEXT, count=TOTAL)
PERIOD = record(year={"type": ["integer", "null"]}, tracks=COUNT)
REPORT = record(
    tracks=COUNT,
    hours={"type": "number", "minimum": 0},
    plays=TOTAL,
    by_cloud_status=array(BUCKET, 20_000),
    by_kind=array(BUCKET, 20_000),
    never_played=COUNT,
    unavailable=COUNT,
    duplicate_groups=COUNT,
    loved=COUNT,
    disliked=COUNT,
    rated=COUNT,
    top_artists_by_plays=array(BUCKET, 10),
    top_artists_by_tracks=array(BUCKET, 10),
    top_genres_by_plays=array(BUCKET, 10),
    top_genres_by_tracks=array(BUCKET, 10),
    decades=array(PERIOD, 1001),
    added_per_year=array(PERIOD, 10_000),
    playlists_by_kind=array(BUCKET, 4),
)
REPORT["properties"]["missing_artwork"] = COUNT
# Leave room for the public result envelope and its serialization.
RESULT_LIMIT = 490_000
ROW_BUDGET = 480_000
SCAN_TIMEOUT = METHODS["artwork_missing"][0]
TIMEOUTS = {
    "music_library_report": SNAPSHOT_TIMEOUT + SCAN_TIMEOUT + 65,
    "music_tracks_find": SNAPSHOT_TIMEOUT + SCAN_TIMEOUT,
    "music_playlists": 65,
    "music_playlist_tracks": SNAPSHOT_TIMEOUT + 65,
    "music_playlist_create": 185,
    "music_smart_playlist_create": METHODS["playlist_import"][0] + 5,
    "music_artwork_set": SNAPSHOT_TIMEOUT + 155,
}


def capability_timeout(name):
    if budget := TIMEOUTS.get(name):
        return budget
    method = name.removeprefix("music_")
    operation = {"tracks_update": "track_update", "tracks_remove": "tracks_delete"}.get(
        method, method
    )
    return METHODS[operation][0] + 5 if operation in METHODS else 0


def helper_handler(operation):
    async def handler(core, client, args):
        result = await core.backends.music.call(f"music.{operation}", args)
        return {"status": "ok", **result}

    return handler


def unique_tracks(core, client, args):
    ids = args.get("track_ids", ())
    if len(set(ids)) != len(ids):
        raise CapabilityError("invalid_arguments", "Track IDs must be unique")


def approval_ready(core, client, args):
    core.backends.music.require_enabled()
    unique_tracks(core, client, args)


def register(registry):
    def declare(
        name,
        title,
        description,
        inputs,
        result,
        *,
        tier="read",
        preflight=None,
        max_chars=RESULT_LIMIT,
        approval_detail=None,
    ):
        tool = "music_" + name
        return registry.declare(
            tool,
            title,
            description,
            inputs,
            scope="music:read" if tier == "read" else "music:write",
            tier=tier,
            service="music",
            timeout_s=capability_timeout(tool),
            idempotent=tier == "read",
            output_schema=result,
            preflight=preflight,
            approval_detail=approval_detail,
            max_result_chars=max_chars,
            audit_hash_fields=frozenset(
                {
                    "query",
                    "artist",
                    "genre",
                    "name",
                    "image_path",
                    "track_id",
                    "track_ids",
                    "playlist_id",
                    "source_playlist_id",
                    "parent_id",
                    "rules",
                }
            ),
            memory=None,
            memory_optout="Private Apple Music library and listening activity",
        )

    @declare(
        "library_report",
        "Analyze Apple Music library",
        "Apple Music library statistics. Use when reviewing library size, plays, duplicate "
        "candidates, "
        "availability or listening history. Requires music:read and Music Automation access. "
        "Returns "
        "library totals, top artists and genres, years, playlist counts and an optional slow "
        "artwork scan.",
        obj({"include_artwork": BOOL}),
        REPORT,
    )
    async def library_report(core, client, args):
        music = core.backends.music
        tracks = await music.snapshot()
        playlists = (await music.call("music.playlists"))["playlists"]
        result = report(tracks.values(), playlists)
        if args.get("include_artwork", False):
            result["missing_artwork"] = len(tracks.keys() & await music.artwork_missing())
        if len(json.dumps(result)) > ROW_BUDGET:
            raise CapabilityError(
                "backend_invalid", "Apple Music breakdown exceeds the report size limit"
            )
        return {"status": "ok", **result}

    @declare(
        "tracks_find",
        "Find Apple Music tracks",
        "Apple Music library tracks and duplicate groups. Use when filtering or searching by "
        "all query "
        "words, artist, genre or year. Requires music:read and Music Automation access. "
        "Returns up to "
        "200 compact rows, total matches and next offset; missing artwork triggers a slow scan.",
        obj(
            {
                "filter": FILTERS,
                "query": string(500),
                "artist": string(300),
                "genre": string(300),
                "year_from": {**YEAR, "type": "integer"},
                "year_to": {**YEAR, "type": "integer"},
                **PAGING,
            }
        ),
        page_schema("tracks", ROW, 200),
    )
    async def tracks_find(core, client, args):
        if args.get("year_from", 0) > args.get("year_to", 9999):
            raise CapabilityError("invalid_arguments", "year_from must be at or before year_to")
        if "query" in args and not args["query"].split():
            raise CapabilityError("invalid_arguments", "Music query must contain words")
        music = core.backends.music
        tracks = await music.snapshot()
        mode = args.get("filter", "all")
        missing = await music.artwork_missing() if mode == "missing_artwork" else frozenset()
        filtered = find_tracks(tracks.values(), mode, args, missing)
        offset, limit = args.get("offset", 0), args.get("limit", 50)
        return page(
            "tracks",
            (compact(track, group) for track, group in filtered[offset : offset + limit]),
            len(filtered),
            offset,
            limit,
        )

    @declare(
        "playlists",
        "List Apple Music playlists",
        "Apple Music playlists and folders. Use when browsing playlists or resolving a "
        "playlist or folder ID. "
        "Requires music:read and Music Automation access. Returns playlist kinds, folder "
        "paths, track counts, "
        "durations and a next offset when the result fills.",
        obj({"offset": COUNT}),
        page_schema("playlists", PLAYLIST_ROW, 20_000, has_limit=False),
    )
    async def playlists(core, client, args):
        result = await core.backends.music.call("music.playlists")
        rows = result["playlists"]
        by_id = {row["id"]: row for row in rows}
        if len(by_id) != len(rows):
            raise invalid_response()
        offset = args.get("offset", 0)
        return page(
            "playlists",
            ({**row, "folder_path": folder_path(row, by_id)} for row in rows[offset:]),
            len(rows),
            offset,
        )

    @declare(
        "playlist_tracks",
        "List Apple Music playlist tracks",
        "Apple Music playlist track order. Use when reviewing the contents of a playlist. Requires "
        "music:read, Music Automation access and a playlist ID. Returns up to 200 rows and paging "
        "information, with ID-only rows when library metadata is unavailable.",
        obj({"playlist_id": ID, **PAGING}, ("playlist_id",)),
        page_schema("tracks", ROW, 200),
    )
    async def playlist_tracks(core, client, args):
        music = core.backends.music
        offset, limit = args.get("offset", 0), args.get("limit", 50)
        result = await music.call(
            "music.playlist_tracks", {**args, "limit": limit, "offset": offset}
        )
        ids = result["ids"]
        library = await music.snapshot() if ids else {}
        return page(
            "tracks",
            (
                compact(library[track_id]) if track_id in library else {"id": track_id}
                for track_id in ids
            ),
            result["total"],
            offset,
            limit,
        )

    create_result = record(playlist=PLAYLIST)
    create_result["properties"].update(added=COUNT, missing=IDS, add_error=ERROR)

    @declare(
        "playlist_create",
        "Create Apple Music playlist",
        "Apple Music playlist creation. Use when starting a playlist, optionally in a folder "
        "and with "
        "up to 200 distinct library tracks. Requires music:write, Music Automation access and "
        "a name. "
        "Returns the created playlist and the add outcome when tracks were requested.",
        obj({"name": NAME, "parent_id": ID, "track_ids": IDS}, ("name",)),
        create_result,
        tier="write",
        preflight=unique_tracks,
        max_chars=20_000,
    )
    async def playlist_create(core, client, args):
        music = core.backends.music
        arguments = {key: value for key, value in args.items() if key != "track_ids"}
        created = await music.call("music.playlist_create", arguments)
        result = {"status": "ok", "missing": [], **created}
        if args.get("track_ids"):
            try:
                added = await music.call(
                    "music.playlist_add",
                    {
                        "playlist_id": created["playlist"]["id"],
                        "track_ids": args["track_ids"],
                    },
                )
                result.update(added)
            except CapabilityError as exc:
                result["add_error"] = exc.result()["error"]
        return result

    @declare(
        "smart_playlist_create",
        "Create Apple Music smart playlist",
        "Live-updating Apple Music smart playlist creation. Use when tracks should match all "
        "text rules by default or any with match=any, optionally inside a folder. "
        "Requires music:write, Music Automation "
        "access, a name of 1–200 characters and 1–10 rules with values of 1–255 characters. "
        "Returns the created smart playlist.",
        obj(
            {
                "name": NAME,
                "parent_id": ID,
                "match": enum(*SMART_MATCH),
                "rules": array(SMART_RULE, 10, 1),
            },
            ("name", "rules"),
        ),
        METHODS["playlist_import"][1],
        tier="write",
        max_chars=10_000,
    )
    async def smart_playlist_create(core, client, args):
        result = await core.backends.music.import_smart_playlist(**args)
        return {"status": "ok", **result}

    for action, title, description in (
        (
            "add",
            "Add tracks to Apple Music playlist",
            "Apple Music playlist additions. Use when appending tracks in order from the library "
            "or a user or smart playlist via source_playlist_id, including playlist-only songs. "
            "Requires music:write, Music Automation access, a writable playlist ID and 1–200 "
            "distinct track IDs. "
            "Returns the number added and missing IDs. Existing occurrences may be repeated.",
        ),
        (
            "remove",
            "Remove tracks from Apple Music playlist",
            "Apple Music playlist removals. Use when removing every occurrence of selected "
            "tracks from a "
            "playlist. Requires music:write, Music Automation access, a writable playlist ID "
            "and 1–200 "
            "distinct track IDs. Returns the number removed and missing IDs.",
        ),
    ):
        operation = f"playlist_{action}"
        fields = {"playlist_id": ID, "track_ids": TRACK_IDS}
        if action == "add":
            fields["source_playlist_id"] = {
                **ID,
                "description": "Optional user or smart playlist to look up the track IDs in.",
            }
        declare(
            operation,
            title,
            description,
            obj(fields, ("playlist_id", "track_ids")),
            METHODS[operation][1],
            tier="write",
            preflight=unique_tracks,
            max_chars=8_000,
        )(helper_handler(operation))

    declare(
        "playlist_rename",
        "Rename Apple Music playlist",
        "Apple Music playlist rename. Use when changing a playlist or folder name. Requires "
        "music:write, "
        "Music Automation access, a playlist ID and a name of 1–200 characters. Returns the "
        "renamed playlist.",
        obj({"playlist_id": ID, "name": NAME}, ("playlist_id", "name")),
        METHODS["playlist_rename"][1],
        tier="write",
        max_chars=10_000,
    )(helper_handler("playlist_rename"))

    declare(
        "playlist_delete",
        "Delete Apple Music playlist",
        "Apple Music playlist deletion. Use when the owner wants to delete a playlist or "
        "empty folder. "
        "Requires music:write, Music Automation access, a playlist ID and one-time owner approval. "
        "Returns confirmation of deletion.",
        obj({"playlist_id": ID}, ("playlist_id",)),
        METHODS["playlist_delete"][1],
        tier="approval",
        preflight=approval_ready,
        max_chars=8_000,
        approval_detail=lambda core, args: [{"label": "Playlist ID", "value": args["playlist_id"]}],
    )(helper_handler("playlist_delete"))

    @declare(
        "tracks_update",
        "Update Apple Music track ratings and preferences",
        "Apple Music ratings and preferences. Use when setting stars, loved or disliked "
        "flags. Requires "
        "music:write, Music Automation access, 1–200 distinct library track IDs and at least "
        "one edit. "
        "Returns the number updated and missing IDs. Ratings are 0–5 stars.",
        obj(
            {"track_ids": TRACK_IDS, "rating": STARS, "loved": BOOL, "disliked": BOOL},
            ("track_ids",),
        ),
        METHODS["track_update"][1],
        tier="write",
        preflight=unique_tracks,
        max_chars=8_000,
    )
    async def tracks_update(core, client, args):
        payload = {"track_ids": args["track_ids"]}
        if "rating" in args:
            payload["rating"] = args["rating"] * 20
        if "loved" in args:
            payload["favorited"] = args["loved"]
        if "disliked" in args:
            payload["disliked"] = args["disliked"]
        if len(payload) == 1:
            raise CapabilityError("invalid_arguments", "Specify rating, loved or disliked")
        return {"status": "ok", **await core.backends.music.call("music.track_update", payload)}

    declare(
        "tracks_remove",
        "Remove tracks from Apple Music library",
        "Apple Music library track deletion. Use when removing owner-reviewed tracks from the "
        "library. "
        "Requires music:write, Music Automation access, 1–200 distinct track IDs and one-time "
        "owner "
        "approval. Returns the number deleted and missing IDs.",
        obj({"track_ids": TRACK_IDS}, ("track_ids",)),
        METHODS["tracks_delete"][1],
        tier="approval",
        preflight=approval_ready,
        max_chars=12_000,
        approval_detail=lambda core, args: [
            {"label": "Tracks to delete", "value": str(len(args["track_ids"]))}
        ],
    )(helper_handler("tracks_delete"))

    declare(
        "artwork_export",
        "Export Apple Music track artwork",
        "Apple Music track artwork export. Use when saving the current cover image for one "
        "track. Requires "
        "music:read, Music Automation access and a track ID. Returns a local file path and "
        "image format.",
        obj({"track_id": ID}, ("track_id",)),
        METHODS["artwork_export"][1],
        max_chars=51_000,
    )(helper_handler("artwork_export"))

    @declare(
        "artwork_set",
        "Set Apple Music track artwork",
        "Apple Music track artwork edits. Use when applying a JPEG or PNG from the Music "
        "import directory "
        "(up to 10 MB), or looking up the first track's album on iTunes with lookup=true. Requires "
        "music:write, Music Automation access, 1–50 distinct track IDs and one image source. "
        "Returns "
        "updated, missing and failed tracks.",
        obj({"track_ids": array(ID, 50, 1), "image_path": PATH, "lookup": BOOL}, ("track_ids",)),
        METHODS["artwork_set"][1],
        tier="write",
        preflight=unique_tracks,
        max_chars=8_000,
    )
    async def artwork_set(core, client, args):
        require_one(args, "lookup", "image_path")
        music = core.backends.music
        music.require_enabled()
        ids = args["track_ids"]
        if "image_path" in args:
            result = await music.call(
                "music.artwork_set",
                {"track_ids": ids, "path": music.import_path(args["image_path"])},
            )
        elif args["lookup"] is True:
            result = await music.lookup_artwork(ids)
        else:
            raise CapabilityError("invalid_arguments", "Use lookup=true or supply an image path")
        return {"status": "ok", **result}

    declare(
        "now_playing",
        "Get Apple Music playback state",
        "Apple Music now playing and player state. Use when checking current playback. "
        "Requires music:read "
        "and Music Automation access. Returns the current track, playlist ID, position, "
        "shuffle, repeat and volume.",
        obj(),
        METHODS["now_playing"][1],
        max_chars=35_000,
    )(helper_handler("now_playing"))

    @declare(
        "control",
        "Control Apple Music playback",
        "Apple Music playback control. Use when starting, pausing, toggling, skipping or "
        "stopping playback, "
        "or setting shuffle. Requires music:write and Music Automation access. Use at most "
        "one playlist "
        "or track ID, with play only. Returns the resulting player state and current track.",
        obj(
            {
                "action": enum("play", "pause", "playpause", "next", "previous", "stop"),
                "playlist_id": ID,
                "track_id": ID,
                "shuffle": BOOL,
            },
            ("action",),
        ),
        METHODS["control"][1],
        tier="write",
        max_chars=35_000,
    )
    async def control(core, client, args):
        targets = {"playlist_id", "track_id"} & args.keys()
        if len(targets) > 1 or (targets and args["action"] != "play"):
            raise CapabilityError(
                "invalid_arguments", "Use one playlist or track ID with play only"
            )
        return {"status": "ok", **await core.backends.music.call("music.control", args)}


def page_schema(field, row, limit, *, has_limit=True):
    fields = {
        field: array(row, limit),
        "total": COUNT,
        "offset": COUNT,
        "next_offset": {
            **COUNT,
            "type": ["integer", "null"],
        },
    }
    if has_limit:
        fields["limit"] = LIMIT
    return record(**fields)


def page(field, candidates, total, offset, limit=None):
    rows = []
    remaining = ROW_BUDGET
    for row in candidates:
        size = len(json.dumps(row)) + 2
        if size > remaining:
            break
        rows.append(row)
        remaining -= size
    next_offset = offset + len(rows)
    more = next_offset < total
    return {
        "status": "ok",
        field: rows,
        "total": total,
        "offset": offset,
        "next_offset": next_offset if more else None,
        "truncated": more,
        **({"limit": limit} if limit is not None else {}),
    }


def folder_path(row, playlists):
    parts = []
    visited = {row["id"]}
    parent = row["parent_id"]
    while parent is not None:
        if parent in visited or len(parts) == 64:
            raise invalid_response()
        folder = playlists.get(parent)
        if folder is None or folder["kind"] != "folder":
            raise invalid_response()
        visited.add(parent)
        parts.append(folder["name"])
        parent = folder["parent_id"]
    return parts[::-1]


# Match only final, recognizable edition/credit markers. Preserve titles like "Live Forever".
FEATURING = r"(?:\((?:feat\.?|featuring|ft\.)\s+[^()]+\)|\s+(?:feat\.?|featuring|ft\.)\s+.+)"
CREDIT = re.compile(r"\s*" + FEATURING + r"$", re.IGNORECASE)
EDITION = re.compile(
    r"\s*(?:\((?:\d{4}\s+)?remaster(?:ed)?\b[^()]*\)|"
    r"\s+[-–—]\s+live(?:\s+(?:at|from|in)\s+.+)?|" + FEATURING + r")$",
    re.IGNORECASE,
)


def duplicate_groups(tracks):
    groups = defaultdict(list)
    for track in tracks:
        name, artist = track["name"].strip(), track["artist"].strip()
        while (base := EDITION.sub("", name)) != name:
            name = base.rstrip()
        key = normalized(name), normalized(CREDIT.sub("", artist))
        if all(key):
            groups[key].append(track)
    return {key: group for key, group in groups.items() if len(group) > 1}


def unavailable(track):
    return track["cloud"].strip().casefold() in UNAVAILABLE


def compact(track, group=None):
    fields = {key: track[key] for key in ROW["properties"] if key in track}
    fields["rating"] = track["rating"] // 20
    fields["loved"] = track["favorited"]
    if group is not None:
        fields["group_key"] = group
    return fields


def find_tracks(tracks, mode, args, missing):
    query = args.get("query", "").casefold().split()
    artist = args.get("artist", "").strip().casefold()
    genre = args.get("genre", "").strip().casefold()
    year_from, year_to = args.get("year_from"), args.get("year_to")
    selectors = {
        "never_played": lambda t: t["plays"] == 0,
        "unavailable": unavailable,
        "missing_artwork": lambda t: t["id"] in missing,
        "loved": lambda t: t["favorited"],
        "disliked": lambda t: t["disliked"],
        "rated": lambda t: t["rating"] > 0,
        "unrated": lambda t: t["rating"] == 0,
        "top_played": lambda t: t["plays"] > 0,
        "most_skipped": lambda t: t["skips"] > 0,
        "recently_added": lambda t: t["added"] is not None,
        "recently_played": lambda t: t["played"] is not None,
    }
    select = selectors.get(mode)

    def matches(track):
        if select and not select(track):
            return False
        if artist and track["artist"].strip().casefold() != artist:
            return False
        if genre and track["genre"].strip().casefold() != genre:
            return False
        if year_from is not None and (track["year"] is None or track["year"] < year_from):
            return False
        if year_to is not None and (track["year"] is None or track["year"] > year_to):
            return False
        searchable = " ".join(track[key] for key in ("name", "artist", "album")).casefold()
        return all(word in searchable for word in query)

    if mode == "duplicates":
        rows = []
        for key, group in sorted(duplicate_groups(tracks).items()):
            group_id = sha256("\x00".join(key).encode()).hexdigest()[:32]
            rows.extend((track, group_id) for track in group if matches(track))
        return rows
    rows = [(track, None) for track in tracks if matches(track)]
    if mode in {"top_played", "most_skipped"}:
        field = "plays" if mode == "top_played" else "skips"
        rows.sort(key=lambda row: row[0][field], reverse=True)
    if mode in {"recently_added", "recently_played"}:
        field = "added" if mode == "recently_added" else "played"
        rows.sort(key=lambda row: track_date(row[0][field]), reverse=True)
    return rows


def buckets(counts, limit=None):
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0].casefold(), item[0]))
    return [{"name": name, "count": count} for name, count in ranked[:limit]]


def periods(counts):
    return [{"year": year, "tracks": counts[year]} for year in sorted(counts, key=lambda y: y or 0)]


def report(tracks, playlists):
    cloud, kind, decades, added = Counter(), Counter(), Counter(), Counter()
    artists, genres, artist_plays, genre_plays = Counter(), Counter(), Counter(), Counter()
    duration = plays = never_played = gone = loved = disliked = rated = 0
    for track in tracks:
        count = track["plays"]
        duration += track["duration_s"]
        plays += count
        never_played += count == 0
        gone += unavailable(track)
        loved += track["favorited"]
        disliked += track["disliked"]
        rated += track["rating"] > 0
        cloud[track["cloud"]] += 1
        kind[track["kind"]] += 1
        year = track["year"]
        decades[(year // 10) * 10 if year else None] += 1
        added_at = track_date(track["added"])
        added[added_at.year if added_at is not None else None] += 1
        for field, counts, totals in (
            ("artist", artists, artist_plays),
            ("genre", genres, genre_plays),
        ):
            if label := track[field].strip():
                counts[label] += 1
                if count:
                    totals[label] += count
    return {
        "tracks": len(tracks),
        "hours": round(duration / 3600, 3),
        "plays": plays,
        "by_cloud_status": buckets(cloud),
        "by_kind": buckets(kind),
        "never_played": never_played,
        "unavailable": gone,
        "duplicate_groups": len(duplicate_groups(tracks)),
        "loved": loved,
        "disliked": disliked,
        "rated": rated,
        "top_artists_by_plays": buckets(artist_plays, 10),
        "top_artists_by_tracks": buckets(artists, 10),
        "top_genres_by_plays": buckets(genre_plays, 10),
        "top_genres_by_tracks": buckets(genres, 10),
        "decades": periods(decades),
        "added_per_year": periods(added),
        "playlists_by_kind": buckets(Counter(row["kind"] for row in playlists)),
    }
