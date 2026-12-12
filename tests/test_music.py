"""Apple Music tools use a fake native socket and a local fake iTunes API."""

import json
import os
import plistlib
import stat
import subprocess
from pathlib import Path

import aiohttp
import pytest
import yaml
from aiohttp import web
from yarl import URL

from switchboard import cli, music
from switchboard.config import Config
from switchboard.errors import CapabilityError
from switchboard.stdio import _mcp_timeout_s

from .conftest import change_policy, running_app
from .test_eventkit import socket_helper  # noqa: F401

ONE, TWO, THREE, FOUR = (f"{n:016X}" for n in range(1, 5))
LIST, FOLDER = "000000000000000A", "000000000000000F"
STATUS = {"running": True, "automation": "authorized"}
JPEG = b"\xff\xd8\xfffake"
TRACK = {
    "id": ONE,
    "name": "Small Hours!",
    "artist": "The Comets",
    "album": "Night Sky",
    "album_artist": "The Comets",
    "genre": "Rock",
    "year": 1999,
    "duration_s": 1800,
    "plays": 0,
    "skips": 2,
    "rating": 0,
    "favorited": False,
    "disliked": False,
    "cloud": "removed",
    "added": "2026-03-01T10:00:00-05:00",
    "played": None,
    "kind": "AAC audio",
}
TRACKS = [
    TRACK,
    {
        **TRACK,
        "id": TWO,
        "name": "small hours (Remastered 2020) - Live",
        "year": 2001,
        "plays": 8,
        "skips": 1,
        "rating": 80,
        "favorited": True,
        "cloud": "purchased",
        "added": "2026-03-01T12:00:00Z",
        "played": "2026-03-01T12:00:00Z",
    },
    {
        **TRACK,
        "id": THREE,
        "name": "Small Hours Encore",
        "artist": "Another Band",
        "genre": "Jazz",
        "year": None,
        "plays": 2,
        "skips": 4,
        "disliked": True,
        "cloud": "no longer available",
        "added": None,
        "played": "2026-03-01T10:00:00-06:00",
    },
    {
        **TRACK,
        "id": FOUR,
        "name": "Somewhere feat. A Guest",
        "artist": "Another Band",
        "year": 2018,
        "plays": 3,
        "skips": 0,
        "rating": 20,
        "cloud": "ineligible",
        "added": "2024-01-01T00:00:00Z",
    },
]
PLAYLIST = {
    "id": LIST,
    "name": "Evening",
    "kind": "user",
    "special": "none",
    "parent_id": FOLDER,
    "tracks": 3,
    "duration_s": 135.5,
    "shared": False,
}
FOLDER_ROW = {**PLAYLIST, "id": FOLDER, "name": "Mixes", "kind": "folder", "parent_id": None}
PLAYER = {"state": "playing", "track": TRACK}
OTHER = "ABCDEF0123456789"
SMART_RULE = {"field": "artist", "operator": "contains", "value": "Peter Cat Recording Co."}


@pytest.fixture
async def music_helper(config, core, socket_helper, tmp_path):  # noqa: F811
    config.backends["music"]["enabled"] = True
    config.backends["eventkit"]["enabled"] = False
    change_policy(
        config, lambda p: p["clients"]["codex"]["scopes"].extend(["music:read", "music:write"])
    )
    directory = tmp_path / "artwork"
    (directory / "import").mkdir(mode=0o700, parents=True)
    (directory / "export").mkdir(mode=0o700)
    core.backends.music.artwork_dir = directory
    exported = directory / "export" / f"{ONE}.jpg"
    exported.write_bytes(JPEG)
    state, calls, _ = socket_helper
    state.update(
        {
            "music.status": STATUS.copy(),
            "music.request_access": STATUS.copy(),
            "music.tracks": lambda args: track_page(TRACKS, args),
            "music.artwork_missing": {"ids": [ONE, THREE]},
            "music.playlists": {"playlists": [FOLDER_ROW, PLAYLIST]},
            "music.playlist_tracks": lambda args: {
                "total": 4,
                "ids": [ONE, OTHER, TWO, ONE][args["offset"] : args["offset"] + args["limit"]],
            },
            "music.playlist_create": lambda args: {
                "playlist": {
                    **PLAYLIST,
                    "name": args["name"],
                    "parent_id": args.get("parent_id"),
                    "tracks": 0,
                }
            },
            "music.playlist_rename": lambda args: {"playlist": {**PLAYLIST, "name": args["name"]}},
            "music.playlist_add": {"added": 2, "missing": []},
            "music.playlist_remove": {"removed": 2, "missing": []},
            "music.playlist_delete": {"deleted": True},
            "music.track_update": {"updated": 1, "missing": [OTHER]},
            "music.tracks_delete": {"deleted": 1, "missing": []},
            "music.artwork_export": {"path": str(exported), "format": "jpeg"},
            "music.artwork_set": {"updated": 1, "missing": [], "failed": []},
            "music.now_playing": {
                **PLAYER,
                "playlist_id": LIST,
                "position_s": 2.5,
                "shuffle": False,
                "repeat": "off",
                "volume": 50,
            },
            "music.control": PLAYER,
        }
    )
    return state, calls, directory


def track_page(tracks, args):
    start = args["offset"]
    return {"total": len(tracks), "tracks": tracks[start : start + args["limit"]]}


async def test_library_report(core, music_helper):
    _, calls, _ = music_helper
    result = await core.call("codex", "music_library_report", {})
    assert result["tracks"] == 4 and result["hours"] == 2 and result["plays"] == 13
    assert result["never_played"] == 1 and result["unavailable"] == 3
    assert result["duplicate_groups"] == result["loved"] == result["disliked"] == 1
    assert result["rated"] == 2 and "missing_artwork" not in result
    assert result["top_artists_by_plays"][0] == {"name": "The Comets", "count": 8}
    assert result["top_artists_by_tracks"] == [
        {"name": "Another Band", "count": 2},
        {"name": "The Comets", "count": 2},
    ]
    assert result["top_genres_by_tracks"][0] == {"name": "Rock", "count": 3}
    assert result["top_genres_by_plays"][0] == {"name": "Rock", "count": 11}
    assert result["added_per_year"] == [
        {"year": None, "tracks": 1},
        {"year": 2024, "tracks": 1},
        {"year": 2026, "tracks": 2},
    ]
    assert result["decades"] == [{"year": y, "tracks": 1} for y in (None, 1990, 2000, 2010)]
    assert result["playlists_by_kind"] == [
        {"name": "folder", "count": 1},
        {"name": "user", "count": 1},
    ]
    assert result["by_kind"] == [{"name": "AAC audio", "count": 4}]
    assert {row["name"]: row["count"] for row in result["by_cloud_status"]} == {
        "ineligible": 1,
        "no longer available": 1,
        "purchased": 1,
        "removed": 1,
    }
    assert [call["method"] for call in calls] == ["music.tracks", "music.playlists"]
    assert (await core.call("codex", "music_library_report", {"include_artwork": True}))[
        "missing_artwork"
    ] == 2
    assert [call["method"] for call in calls].count("music.tracks") == 1
    assert [call["method"] for call in calls].count("music.artwork_missing") == 1


@pytest.mark.parametrize(
    ("filter_name", "expected"),
    [
        ("all", [ONE, TWO, THREE, FOUR]),
        ("never_played", [ONE]),
        ("unavailable", [ONE, THREE, FOUR]),
        ("duplicates", [ONE, TWO]),
        ("missing_artwork", [ONE, THREE]),
        ("loved", [TWO]),
        ("disliked", [THREE]),
        ("rated", [TWO, FOUR]),
        ("unrated", [ONE, THREE]),
        ("top_played", [TWO, FOUR, THREE]),
        ("most_skipped", [THREE, ONE, TWO]),
        ("recently_added", [ONE, TWO, FOUR]),
        ("recently_played", [THREE, TWO]),
    ],
)
async def test_filters(core, music_helper, filter_name, expected):
    result = await core.call("codex", "music_tracks_find", {"filter": filter_name})
    assert result["total"] == len(expected) and result["limit"] == 50
    assert [track["id"] for track in result["tracks"]] == expected
    if filter_name == "duplicates":
        one, two = result["tracks"]
        assert one["group_key"] == two["group_key"]
        assert two["rating"] == 4 and two["loved"]


async def test_snapshot_pages_and_search_pages(core, music_helper):
    state, calls, _ = music_helper
    catalog = TRACKS + [{**TRACK, "id": f"{n:016X}"} for n in range(100, 1099)]
    state["music.tracks"] = lambda args: track_page(catalog, args)
    args = {
        "query": "SMALL sky comets",
        "artist": "the comets",
        "genre": "ROCK",
        "year_from": 1999,
        "year_to": 2001,
        "limit": 2,
    }
    first = await core.call("codex", "music_tracks_find", args)
    second = await core.call("codex", "music_tracks_find", {**args, "offset": first["next_offset"]})
    assert first["total"] == second["total"] == 1001
    assert first["truncated"] and first["next_offset"] == 2
    assert [row["id"] for row in first["tracks"]] == [ONE, TWO]
    assert second["tracks"][0]["id"] == f"{100:016X}"
    assert [call["args"] for call in calls] == [{"limit": 1000, "offset": x} for x in (0, 1000)]
    empty = await core.call("codex", "music_tracks_find", {**args, "offset": 1001})
    assert empty["tracks"] == [] and empty["next_offset"] is None


async def test_cache_expiry_and_invalidation_even_after_failed_write(core, music_helper):
    state, calls, _ = music_helper
    backend = core.backends.music
    snapshot = await backend.snapshot()
    missing = await backend.artwork_missing()
    snapshot_expiry, _ = backend._snapshot
    artwork_expiry, _ = backend._missing
    assert artwork_expiry - snapshot_expiry == pytest.approx(3300, abs=2)
    backend._snapshot = (0, snapshot)
    backend._missing = (0, missing)
    await backend.snapshot()
    await backend.artwork_missing()
    assert [c["method"] for c in calls] == ["music.tracks", "music.artwork_missing"] * 2
    state["music.track_update"] = {"ok": False, "error": {"code": "timeout", "message": "private"}}
    result = await core.call("codex", "music_tracks_update", {"track_ids": [ONE], "rating": 2})
    assert result["error"]["code"] == "music_timeout" and "private" not in json.dumps(result)
    await backend.snapshot()
    await backend.artwork_missing()
    assert [c["method"] for c in calls[-3:]] == [
        "music.track_update",
        "music.tracks",
        "music.artwork_missing",
    ]


async def test_playlists_and_membership(core, music_helper):
    state, calls, _ = music_helper
    listing = await core.call("codex", "music_playlists", {})
    assert listing["playlists"] == [
        {**FOLDER_ROW, "folder_path": []},
        {**PLAYLIST, "folder_path": ["Mixes"]},
    ]
    result = await core.call(
        "codex", "music_playlist_tracks", {"playlist_id": LIST, "limit": 3, "offset": 1}
    )
    assert result["tracks"][0] == {"id": OTHER}
    assert [track["id"] for track in result["tracks"]] == [OTHER, TWO, ONE]
    assert result["total"] == 4 and result["next_offset"] is None
    created = await core.call(
        "codex",
        "music_playlist_create",
        {"name": "A Mix", "parent_id": FOLDER, "track_ids": [TWO, ONE]},
    )
    assert created["playlist"]["name"] == "A Mix" and created["added"] == 2
    assert calls[-2:] == [
        {"method": "music.playlist_create", "args": {"name": "A Mix", "parent_id": FOLDER}},
        {"method": "music.playlist_add", "args": {"playlist_id": LIST, "track_ids": [TWO, ONE]}},
    ]
    assert (await core.call("codex", "music_playlist_create", {"name": "Empty"}))["playlist"][
        "parent_id"
    ] is None
    assert (
        await core.call(
            "codex", "music_playlist_add", {"playlist_id": LIST, "track_ids": [ONE, TWO]}
        )
    )["added"] == 2
    assert (
        await core.call("codex", "music_playlist_remove", {"playlist_id": LIST, "track_ids": [ONE]})
    )["removed"] == 2
    renamed = await core.call(
        "codex", "music_playlist_rename", {"playlist_id": LIST, "name": "Later"}
    )
    assert renamed["playlist"]["name"] == "Later"
    state["music.playlist_add"] = {
        "ok": False,
        "error": {"code": "backend_error", "message": "private"},
    }
    result = await core.call(
        "codex", "music_playlist_create", {"name": "Retry Later", "track_ids": [ONE]}
    )
    assert result["playlist"]["id"] == LIST and result["add_error"]["code"] == "music_backend_error"
    assert "private" not in json.dumps(result)


async def test_playlist_add_can_copy_tracks_that_exist_only_in_the_source(core, music_helper):
    state, calls, _ = music_helper
    source_id = "000000000000000B"
    playlist_tracks = {FOUR, OTHER}
    library_tracks = {track["id"] for track in TRACKS}

    def add_tracks(args):
        if "source_playlist_id" in args:
            assert args["source_playlist_id"] == source_id
            available = playlist_tracks
        else:
            available = library_tracks
        missing = [track_id for track_id in args["track_ids"] if track_id not in available]
        return {"added": len(args["track_ids"]) - len(missing), "missing": missing}

    state["music.playlist_add"] = add_tracks
    args = {"playlist_id": LIST, "track_ids": [OTHER, ONE, FOUR]}
    result = await core.call("codex", "music_playlist_add", args)
    assert result["added"] == 2 and result["missing"] == [OTHER]

    from_playlist = {**args, "source_playlist_id": source_id}
    result = await core.call("codex", "music_playlist_add", from_playlist)
    assert result["added"] == 2 and result["missing"] == [ONE]
    assert calls == [
        {"method": "music.playlist_add", "args": args},
        {"method": "music.playlist_add", "args": from_playlist},
    ]
    audit = core.storage.db.execute(
        "SELECT args_json FROM audit_log ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    source = json.loads(audit["args_json"])["source_playlist_id"]
    assert source["len"] == 16 and source["sha256"]


@pytest.mark.parametrize("code", ["not_found", "resource_denied"])
async def test_playlist_add_reports_unavailable_source_without_fallback(core, music_helper, code):
    state, calls, _ = music_helper
    state["music.playlist_add"] = {"ok": False, "error": {"code": code}}
    args = {"playlist_id": LIST, "track_ids": [ONE], "source_playlist_id": FOLDER}
    result = await core.call("codex", "music_playlist_add", args)
    assert result["error"]["code"] == f"music_{code}"
    assert calls == [{"method": "music.playlist_add", "args": args}]


def test_smart_playlist_criteria_bytes():
    playlist = plistlib.loads(music.smart_playlist_xml("Live mix", "all", [SMART_RULE]))
    criteria = playlist["Playlists"][0]["Smart Criteria"]
    assert criteria == (
        b"SLst\x00\x01\x00\x01\x00\x00\x00\x01\x00\x00\x00\x00"
        + bytes(120)
        + b"\x00\x00\x00\x04\x01\x00\x00\x02"
        + bytes(44)
        + b"\x00\x00\x00\x2e"
        + b"\x00P\x00e\x00t\x00e\x00r\x00 \x00C\x00a\x00t\x00 "
        b"\x00R\x00e\x00c\x00o\x00r\x00d\x00i\x00n\x00g\x00 \x00C\x00o\x00."
    )


@pytest.mark.parametrize(("match", "flag"), [("all", 0), ("any", 1)])
def test_smart_playlist_multiple_rules(match, flag):
    second = {"field": "genre", "operator": "is_not", "value": "é🎵"}
    single = plistlib.loads(music.smart_playlist_xml("Mix", "all", [SMART_RULE]))
    playlist = plistlib.loads(music.smart_playlist_xml("Mix", match, [SMART_RULE, second]))
    criteria = playlist["Playlists"][0]["Smart Criteria"]
    assert criteria[8:16] == b"\x00\x00\x00\x02\x00\x00\x00" + bytes([flag])
    assert criteria[136:] == (
        single["Playlists"][0]["Smart Criteria"][136:]
        + b"\x00\x00\x00\x08\x03\x00\x00\x01"
        + bytes(44)
        + b"\x00\x00\x00\x06\x00\xe9\xd8\x3c\xdf\xb5"
    )


@pytest.mark.parametrize("outcome", ["created", "helper_error", "wrong_kind"])
async def test_smart_playlist_import_and_cleanup(core, music_helper, outcome):
    state, calls, directory = music_helper
    name = "Live & <Mix>"
    args = {"name": name, "rules": [SMART_RULE]}
    if outcome != "helper_error":
        args.update(match="any", parent_id=FOLDER)
    expected = {
        **PLAYLIST,
        "name": name,
        "kind": "user" if outcome == "wrong_kind" else "smart",
        "parent_id": args.get("parent_id"),
    }
    staged = []

    def import_playlist(helper_args):
        path = Path(helper_args["path"])
        staged.append((path, stat.S_IMODE(path.stat().st_mode), plistlib.loads(path.read_bytes())))
        if outcome == "helper_error":
            return {"ok": False, "error": {"code": "resource_denied"}}
        return {"playlist": expected}

    state["music.playlist_import"] = import_playlist
    result = await core.call("codex", "music_smart_playlist_create", args)
    if outcome == "created":
        assert result["status"] == "ok" and result["playlist"] == expected
    else:
        code = "music_resource_denied" if outcome == "helper_error" else "backend_invalid"
        assert result["error"]["code"] == code
    [(path, mode, document)] = staged
    helper_args = {"path": str(path)}
    if "parent_id" in args:
        helper_args["parent_id"] = FOLDER
    assert calls == [{"method": "music.playlist_import", "args": helper_args}]
    assert path.parent == directory / "import" and path.suffix == ".xml"
    assert mode == 0o600
    assert document["Tracks"] == {}
    assert document["Major Version"] == document["Minor Version"] == 1
    [playlist] = document["Playlists"]
    assert playlist["Name"] == name and playlist["Playlist Items"] == []
    assert playlist["Smart Info"] == b"\x01\x01\x00\x01" + bytes(108)
    assert playlist["Smart Criteria"][12:16] == bytes([0, 0, 0, "match" in args])
    assert not list(path.parent.iterdir())
    audit = core.storage.db.execute(
        "SELECT * FROM audit_log ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    assert SMART_RULE["value"] not in json.dumps(dict(audit))


async def test_smart_playlist_denied_without_write_scope(config, core, music_helper):
    change_policy(config, lambda p: p["clients"]["codex"]["scopes"].remove("music:write"))
    result = await core.call(
        "codex", "music_smart_playlist_create", {"name": "Live mix", "rules": [SMART_RULE]}
    )
    assert result["error"]["code"] == "scope_denied"
    assert not music_helper[1]
    assert not list((music_helper[2] / "import").iterdir())


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "a" * 201},
        {"name": " "},
        {"name": "bad\x01name"},
        {"match": "either"},
        {"parent_id": "not-a-folder-id"},
        {"rules": []},
        {"rules": [SMART_RULE] * 11},
        {"rules": [None]},
        {"rules": [{**SMART_RULE, "field": "year"}]},
        {"rules": [{**SMART_RULE, "operator": "regex"}]},
        {"rules": [{**SMART_RULE, "value": ""}]},
        {"rules": [{**SMART_RULE, "value": "a" * 256}]},
        {"rules": [{"field": "artist", "operator": "contains"}]},
        {"rules": [{**SMART_RULE, "extra": True}]},
        {"path": "/tmp/playlist.xml"},
    ],
)
async def test_invalid_smart_playlist_requests(core, music_helper, changes):
    result = await core.call(
        "codex",
        "music_smart_playlist_create",
        {"name": "Live mix", "rules": [SMART_RULE], **changes},
    )
    assert result["error"]["code"] == "invalid_arguments"
    assert not music_helper[1]
    assert not list((music_helper[2] / "import").iterdir())


async def test_updates_and_playback(core, music_helper):
    _, calls, _ = music_helper
    args = {"track_ids": [ONE, OTHER], "rating": 5, "loved": False, "disliked": True}
    result = await core.call("codex", "music_tracks_update", args)
    assert result["updated"] == 1 and result["missing"] == [OTHER]
    assert calls[-1]["args"] == {
        "track_ids": [ONE, OTHER],
        "rating": 100,
        "favorited": False,
        "disliked": True,
    }
    now = await core.call("codex", "music_now_playing", {})
    assert now["track"]["id"] == ONE and now["volume"] == 50 and now["playlist_id"] == LIST
    result = await core.call(
        "codex", "music_control", {"action": "play", "track_id": ONE, "shuffle": True}
    )
    assert result["state"] == "playing" and calls[-1]["args"]["shuffle"] is True


@pytest.mark.parametrize(
    ("tool", "args", "modified"),
    [
        ("music_playlist_delete", {"playlist_id": LIST}, {"playlist_id": FOLDER}),
        ("music_tracks_remove", {"track_ids": [ONE]}, {"track_ids": [TWO]}),
    ],
)
async def test_approval_is_exact_and_single_use(core, music_helper, tool, args, modified):
    _, calls, _ = music_helper
    request = await core.call("codex", tool, args)
    assert request["status"] == "approval_required" and calls == []
    approval_id = request["approval_id"]
    core.approvals.resolve(approval_id, actor="owner")
    assert (await core.call("codex", tool, {**modified, "approval_id": approval_id}))[
        "status"
    ] == "error"
    assert not calls
    granted = {**args, "approval_id": approval_id}
    assert (await core.call("codex", tool, granted))["deleted"] == 1
    assert (await core.call("codex", tool, granted))["status"] == "error"
    assert len(calls) == 1


async def test_privacy_and_denial(core, music_helper):
    _, calls, _ = music_helper
    registry = {
        name: cap for name, cap in core.registry.capabilities.items() if name.startswith("music_")
    }
    assert len(registry) == 16
    for name, cap in registry.items():
        assert (await core.call("dot", name, {}))["error"]["code"] == "scope_denied"
        assert cap.memory is None and cap.memory_optout and cap.max_result_chars
        subject, description = cap.description.split(" Use when ", 1)
        assert len(subject) <= 120 and len(cap.description) <= 400
        assert " Requires " in description and " Returns " in description
    assert not any(tool["name"] in registry for tool in core.tools("dot"))
    assert not calls
    args = {"query": "PRIVATE QUERY", "artist": "PRIVATE ARTIST", "genre": "PRIVATE GENRE"}
    assert (await core.call("codex", "music_tracks_find", args))["status"] == "ok"
    records = core.storage.db.execute(
        "SELECT * FROM audit_log ORDER BY rowid DESC LIMIT 1"
    ).fetchall()
    audit = json.dumps([dict(row) for row in records])
    assert "sha256" in audit and all(v not in audit for v in args.values())


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("music_playlist_add", {"playlist_id": LIST, "track_ids": [ONE, ONE]}),
        (
            "music_playlist_add",
            {"playlist_id": LIST, "track_ids": [ONE, ONE], "source_playlist_id": FOUR},
        ),
        (
            "music_playlist_add",
            {"playlist_id": LIST, "track_ids": [ONE], "source_playlist_id": "bad"},
        ),
        (
            "music_playlist_remove",
            {"playlist_id": LIST, "track_ids": [ONE], "source_playlist_id": FOUR},
        ),
        ("music_tracks_remove", {"track_ids": [ONE, ONE]}),
        ("music_tracks_update", {"track_ids": [ONE]}),
        ("music_tracks_update", {"track_ids": [ONE], "rating": True}),
        ("music_tracks_update", {"track_ids": [ONE], "rating": 6}),
        ("music_tracks_find", {"limit": 201}),
        ("music_tracks_find", {"year_from": 2004, "year_to": 2000}),
        ("music_control", {"action": "pause", "playlist_id": LIST}),
        ("music_control", {"action": "play", "playlist_id": LIST, "track_id": ONE}),
        ("music_artwork_set", {"track_ids": [ONE], "lookup": False}),
        ("music_artwork_set", {"track_ids": [ONE], "lookup": True, "image_path": "/tmp/a"}),
        ("music_playlist_delete", {"playlist_id": "000000000000000a"}),
    ],
)
async def test_invalid_requests_never_reach_helper(core, music_helper, tool, args):
    assert (await core.call("codex", tool, args))["error"]["code"] == "invalid_arguments"
    assert not music_helper[1]


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "w" * 16},
        {"name": "a" * 301},
        {"added": "2025-02-04T12:00:00"},
        {"plays": True},
        {"skips": -1},
        {"rating": 55},
        {"favorited": "true"},
        {"duration_s": -1},
    ],
)
async def test_reject_bad_rows(core, music_helper, changes):
    music_helper[0]["music.tracks"] = {"total": 1, "tracks": [{**TRACK, **changes}]}
    result = await core.call("codex", "music_tracks_find", {})
    assert result["error"]["code"] == "backend_invalid"


async def test_invalid_bounds_and_projection(core, music_helper):
    state, _, _ = music_helper
    for value in (
        {"total": 2, "tracks": [TRACK]},
        {"total": 2, "tracks": [TRACK, TRACK]},
        {"total": 1000, "tracks": [TRACK] * 1001},
    ):
        state["music.tracks"] = value
        assert (await core.call("codex", "music_tracks_find", {}))["error"][
            "code"
        ] == "backend_invalid"
    state["music.now_playing"]["track"] = {**TRACK, "backend_private": "DO NOT RETURN"}
    assert "backend_private" not in (await core.call("codex", "music_now_playing", {}))["track"]
    state["music.playlists"] = {"playlists": [{**PLAYLIST, "parent_id": LIST}]}
    assert (await core.call("codex", "music_playlists", {}))["error"]["code"] == "backend_invalid"
    state["music.playlist_add"] = {"added": 1, "missing": [OTHER]}
    args = {"playlist_id": LIST, "track_ids": [ONE]}
    assert (await core.call("codex", "music_playlist_add", args))["error"][
        "code"
    ] == "backend_invalid"


async def test_owner_cli_and_doctor(config, core, music_helper):
    state, calls, _ = music_helper
    with pytest.raises(CapabilityError, match="Local owner"):
        await cli.execute(
            cli.parser().parse_args(["--client", "codex", "music", "request-access"]), config
        )
    with pytest.raises(CapabilityError, match="Unknown Apple Music"):
        await core.backends.music.call("music.request_access")
    assert not calls
    for action in ("status", "request-access"):
        result = await cli.execute(
            cli.parser().parse_args(["--client", "owner", "music", action]), config
        )
        assert result["status"] == "ok" and result["automation"] == "authorized"
    assert [c["method"] for c in calls] == ["music.status", "music.request_access"]
    assert (await core.backends.status())["music"]["status"] == "ok"
    state["music.status"] = {"running": False, "automation": "unavailable"}
    assert (await core.backends.probe("music"))["status"] == "ok"
    state["music.status"] = {"running": True, "automation": "denied"}
    assert (await core.backends.probe("music"))["status"] == "degraded"
    state["music.status"] = {"running": 1, "automation": "authorized"}
    assert (await core.backends.probe("music"))["status"] == "down"
    config.backends["music"]["enabled"] = False
    assert (await core.backends.probe("music"))["status"] == "disabled"
    assert (await core.call("codex", "music_tracks_find", {}))["error"][
        "code"
    ] == "backend_disabled"


async def test_artwork_paths_and_export(core, music_helper, tmp_path):
    state, calls, directory = music_helper
    good = directory / "import" / "cover.jpg"
    good.write_bytes(JPEG)
    outside = tmp_path / "cover.jpg"
    outside.write_bytes(JPEG)
    symlink = good.with_name("linked.jpg")
    symlink.symlink_to(good)
    bad = good.with_name("bad.png")
    bad.write_bytes(b"not image data")
    large = good.with_name("too-large.jpg")
    with large.open("wb") as image:
        image.write(JPEG)
        image.truncate(music.MAX_IMAGE + 1)
    pipe = good.with_name("fifo")
    os.mkfifo(pipe)
    nested = good.parent / "nested"
    nested.mkdir()
    nested_file = nested / "inner.jpg"
    nested_file.write_bytes(JPEG)
    for path in (outside, symlink, bad, large, pipe, nested_file, nested / ".." / good.name):
        result = await core.call(
            "codex", "music_artwork_set", {"track_ids": [ONE], "image_path": str(path)}
        )
        assert result["error"]["code"] == "invalid_arguments"
    assert not calls
    result = await core.call(
        "codex", "music_artwork_set", {"track_ids": [ONE], "image_path": str(good)}
    )
    assert result["updated"] == 1 and good.exists()
    result = await core.call("codex", "music_artwork_export", {"track_id": ONE})
    assert result["format"] == "jpeg" and Path(result["path"]).parent == directory / "export"
    state["music.artwork_export"]["format"] = "png"
    wrong_format = await core.call("codex", "music_artwork_export", {"track_id": ONE})
    assert wrong_format["error"]["code"] == "backend_invalid"
    state["music.artwork_export"]["path"] = str(good)
    assert (await core.call("codex", "music_artwork_export", {"track_id": ONE}))["error"][
        "code"
    ] == "backend_invalid"


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("match", None),
        ("helper_failure", "music_unsupported"),
        ("absent", "not_found"),
        ("size", "backend_invalid"),
        ("stream_size", "backend_invalid"),
        ("content", "backend_invalid"),
        ("wrong_host", "backend_invalid"),
        ("redirect", "backend_error"),
    ],
)
async def test_fake_itunes_lookup(core, music_helper, monkeypatch, scenario, error):
    state, calls, directory = music_helper
    app = web.Application()
    requests = []
    cover = "https://is1-ssl.mzstatic.com/image/thumb/Music/100x100bb.jpg"
    seen_paths = []

    def set_artwork(args):
        path = Path(args["path"])
        assert path.parent == directory / "import"
        assert path.read_bytes() == JPEG
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        seen_paths.append(path)
        if scenario == "helper_failure":
            return {"ok": False, "error": {"code": "unsupported", "message": "private"}}
        return {"updated": 1, "missing": [], "failed": []}

    async def search(request):
        requests.append(request.path)
        assert dict(request.query) == {
            "entity": "album",
            "limit": "5",
            "term": "The Comets Night Sky",
        }
        rows = [
            {"artistName": "Another Band", "collectionName": "Night Sky", "artworkUrl100": cover}
        ]
        if scenario != "absent":
            rows.append(
                {
                    "artistName": "THE COMETS!",
                    "collectionName": "Night-Sky",
                    "artworkUrl100": cover + "?x=1"
                    if scenario != "wrong_host"
                    else cover.replace("mzstatic.com", "example.com"),
                }
            )
        return web.json_response({"results": rows})

    async def artwork(request):
        requests.append(request.path)
        assert request.query["x"] == "1"
        if scenario == "redirect":
            raise web.HTTPFound("/unapproved")
        if scenario == "size":
            return web.Response(body=b"x" * 65)
        if scenario == "stream_size":
            stream = web.StreamResponse()
            await stream.prepare(request)
            await stream.write(b"x" * 65)
            return stream
        return web.Response(body=b"<html>" if scenario == "content" else JPEG)

    app.router.add_get("/search", search)
    artwork_path = "/image/thumb/Music/1200x1200bb.jpg"
    app.router.add_get(artwork_path, artwork)
    state["music.artwork_set"] = set_artwork
    monkeypatch.setattr(music, "MAX_IMAGE", 64)
    async with running_app(app) as endpoint:
        original = aiohttp.ClientSession

        async def route(request, handler):
            # Assert the production origin before redirecting the request to the fake server.
            assert request.url.host in {"itunes.apple.com", "is1-ssl.mzstatic.com"}
            request.url = URL(endpoint).with_path(request.url.path).with_query(request.url.query)
            return await handler(request)

        def session(**kwargs):
            return original(middlewares=[route], **kwargs)

        monkeypatch.setattr(music.aiohttp, "ClientSession", session)
        result = await core.call("codex", "music_artwork_set", {"track_ids": [ONE], "lookup": True})
    if error:
        assert result["error"]["code"] == error
    else:
        assert result["updated"] == 1
    assert requests == (
        ["/search"] if scenario in {"absent", "wrong_host"} else ["/search", artwork_path]
    )
    assert bool(seen_paths) == (scenario in {"match", "helper_failure"})
    assert (calls[-1]["method"] == "music.artwork_set") == bool(seen_paths)
    assert not list((directory / "import").iterdir())


def test_config_example_and_stdio_deadlines(config, core):
    path = config.config_dir / "config.yaml"
    assert Config.load().backends["music"] == {"enabled": False}
    path.write_text("backends: {music: {enabled: true}}")
    assert Config.load().backends["music"] == {"enabled": True}
    path.write_text("backends: {music: {socket: /tmp/other}}")
    with pytest.raises(ValueError):
        Config.load()
    root = Path(__file__).resolve().parents[1]
    policy = yaml.safe_load((root / "config/policy.example.yaml").read_text())
    for scope in ("music:read", "music:write"):
        assert [name for name, entry in policy["clients"].items() if scope in entry["scopes"]] == [
            "owner",
            "claude",
            "codex",
        ]
    for name, cap in core.registry.capabilities.items():
        if name.startswith("music_"):
            assert (
                _mcp_timeout_s({"method": "tools/call", "params": {"name": name}}) > cap.timeout_s
            )
    subprocess.run(["/bin/bash", "-n", str(root / "scripts/owner-enable-music.sh")], check=True)
