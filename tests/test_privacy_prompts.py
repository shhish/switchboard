"""Functional privacy detection uses fake filesystems, processes and log text."""

import asyncio
import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from switchboard import _privacy_volume, hostcmd, privacy_prompts
from switchboard.alert_config import monitor_settings
from switchboard.monitor import PRIVACY_PROMPTS_PROBE

from .conftest import running_app
from .test_monitor import setup_monitor

LINE = (
    "2026-11-23 03:34:20.944 Df kernel[0:3508087] (Sandbox) watchdog expired for approval "
    "entry {n} (kTCCService{service}, pid {pid})"
)


def log_text(*entries):
    return "\n".join(
        ["Timestamp               Ty Process[PID:TID]"]
        + [LINE.format(n=i, service=s, pid=p) for i, (s, p) in enumerate(entries)]
        + ["2026-11-23 03:34:23.795 Df log[99003:3904372] log run noninteractively"]
    )


def test_reading_counts_waits_services_and_processes():
    text = log_text(
        ("Photos", 1),
        ("Photos", 1),
        ("SystemPolicyRemovableVolumes", 2),
        ("SystemPolicyAllFiles", 3),
    )
    assert privacy_prompts.reading(text) == {
        "waits": 4,
        "processes": 3,
        "services": {"Photos": 2, "SystemPolicyRemovableVolumes": 1, "SystemPolicyAllFiles": 1},
    }
    assert privacy_prompts.reading("") == {"waits": 0, "processes": 0, "services": {}}
    many = log_text(*[(f"Service{chr(65 + i)}", i) for i in range(10)])
    assert len(privacy_prompts.reading(many)["services"]) == privacy_prompts.MAX_SERVICES
    assert privacy_prompts.describe(privacy_prompts.reading(text)) == (
        "Photos (2), external drives (1), Full Disk Access (1)"
    )


def test_only_the_fixed_log_query_is_allowed():
    assert hostcmd.valid_argv(list(hostcmd.PRIVACY_PROMPT_ARGV))
    for argv in (
        [hostcmd.LOG, "show", "--last", "1d"],
        [hostcmd.LOG, "stream"],
        [*hostcmd.PRIVACY_PROMPT_ARGV[:-1], 'eventMessage CONTAINS "password"'],
        [*hostcmd.PRIVACY_PROMPT_ARGV, "--info"],
    ):
        assert not hostcmd.valid_argv(argv)


async def test_sample_returns_none_when_log_unreadable(monkeypatch):
    async def run(argv, timeout_s=10):
        assert argv == hostcmd.PRIVACY_PROMPT_ARGV
        return -1, "", "PRIVATE"

    monkeypatch.setattr(hostcmd, "run", run)
    assert await privacy_prompts.sample_log() is None


async def test_privacy_probe_can_be_silenced(core):
    from .conftest import change_policy

    change_policy(core.config, lambda p: p["clients"]["codex"]["scopes"].append("ops:silence"))
    result = await core.call(
        "codex",
        "ops_alerts_silence",
        {"probe": PRIVACY_PROMPTS_PROBE, "minutes": 30, "reason": "Owner away"},
    )
    assert result["status"] == "ok", result


@pytest.mark.parametrize(
    "error,expected",
    [
        (None, "unknown"),
        (errno.EINTR, "wedged"),
        (errno.EPERM, "denied"),
        (errno.EACCES, "denied"),
        (errno.ENOENT, "not_mounted"),
        (errno.EIO, "unknown"),
    ],
)
def test_child_classifies_filesystem_errors(monkeypatch, error, expected):
    stats = iter([SimpleNamespace(st_dev=2), SimpleNamespace(st_dev=1)])
    monkeypatch.setattr(_privacy_volume.os, "stat", lambda *a, **kw: next(stats))
    scan = Mock()
    if error:
        scan.side_effect = OSError(error, "PRIVATE")
    else:
        scan.return_value.__enter__ = Mock(return_value=iter([]))
        scan.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(_privacy_volume.os, "scandir", scan)
    assert _privacy_volume.RESULTS[_privacy_volume.check("/fake/volume")] == expected
    scan.assert_called_once_with("/fake/volume")


def test_child_reads_file_bytes_and_ignores_links(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    stat = _privacy_volume.os.stat

    def stat_mount(path, *args, **kwargs):
        if Path(path) == root:
            return SimpleNamespace(st_dev=-1)
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_privacy_volume.os, "stat", stat_mount)
        assert _privacy_volume.check(str(root)) == 13
        (root / "films").mkdir()
        (root / "films" / "empty").touch()
        assert _privacy_volume.check(str(root)) == 13
        (root / "films" / "film.mp4").write_bytes(b"frame")
        real_read = _privacy_volume.os.read
        read = Mock(side_effect=real_read)
        patch.setattr(_privacy_volume.os, "read", read)
        assert _privacy_volume.check(str(root)) == 0
        assert read.call_args.args[1] == 1


@pytest.mark.parametrize("missing", [True, False])
def test_child_skips_unmounted_without_scandir(monkeypatch, missing):
    def stat(*args, **kwargs):
        if missing:
            raise FileNotFoundError(errno.ENOENT, "PRIVATE")
        return SimpleNamespace(st_dev=1)

    scan = Mock(side_effect=AssertionError("Unmounted path must not be scanned"))
    monkeypatch.setattr(_privacy_volume.os, "stat", stat)
    monkeypatch.setattr(_privacy_volume.os, "scandir", scan)
    assert _privacy_volume.RESULTS[_privacy_volume.check("/fake/volume")] == "not_mounted"
    scan.assert_not_called()


@pytest.mark.parametrize("code,expected", list(_privacy_volume.RESULTS.items()) + [(99, "unknown")])
async def test_fresh_child_contract(monkeypatch, code, expected):
    processes = []

    async def spawn(*argv, **kwargs):
        assert argv[1] == "-I" and argv[2].endswith("/_privacy_volume.py")
        assert argv[3] in {"/fake/one", "/fake/two"}
        assert kwargs["stdout"] == kwargs["stderr"] == asyncio.subprocess.DEVNULL
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin"}
        process = SimpleNamespace(returncode=code, wait=AsyncMock(return_value=code))
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await privacy_prompts.sample_volume("/fake/one") == expected
    assert await privacy_prompts.sample_volume("/fake/two") == expected
    assert len(processes) == 2 and processes[0] is not processes[1]


@pytest.mark.parametrize("cancel", [False, True])
async def test_child_timeout_or_cancellation_kills_and_reaps(monkeypatch, cancel):
    started = asyncio.Event()
    killed = asyncio.Event()
    process = SimpleNamespace(returncode=None)

    async def wait():
        started.set()
        await killed.wait()
        process.returncode = -9
        return process.returncode

    def kill():
        killed.set()

    process.wait = AsyncMock(side_effect=wait)
    process.kill = Mock(side_effect=kill)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(privacy_prompts, "VOLUME_TIMEOUT_S", 1 if cancel else 0.01)
    task = asyncio.create_task(privacy_prompts.sample_volume("/fake/volume"))
    await started.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await asyncio.wait_for(task, 1) == "unknown"
    process.kill.assert_called_once()
    assert process.wait.await_count == 2
    assert process.returncode == -9


async def test_failed_spawn_is_unknown(monkeypatch):
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("PRIVATE"))
    )
    assert await privacy_prompts.sample_volume("/fake/volume") == "unknown"


@pytest.mark.parametrize(
    "volumes,status",
    [
        ([], "unknown"),
        (["denied"], "unknown"),
        (["not_mounted"], "unknown"),
        (["unknown", "denied"], "unknown"),
        (["readable", "denied"], "up"),
        (["readable", "not_mounted"], "up"),
        (["wedged", "denied"], "degraded"),
        (["readable", "wedged"], "degraded"),
    ],
)
@pytest.mark.parametrize("waits", [0, 2, None])
async def test_functional_status_is_independent_of_log(monkeypatch, volumes, status, waits):
    log = None if waits is None else privacy_prompts.reading(log_text(*[("Photos", 1)] * waits))
    monkeypatch.setattr(privacy_prompts, "sample_volume", AsyncMock(side_effect=volumes))
    monkeypatch.setattr(privacy_prompts, "sample_log", AsyncMock(return_value=log))
    result = await privacy_prompts.sample(
        [f"/fake/{i}" for i in range(len(volumes))], log_detail=True
    )
    assert result["status"] == status
    assert result["log"] == log


async def test_log_is_optional_and_errors_do_not_hide_wedges(monkeypatch):
    monkeypatch.setattr(privacy_prompts, "sample_volume", AsyncMock(return_value="wedged"))
    log = AsyncMock(side_effect=OSError("PRIVATE"))
    monkeypatch.setattr(privacy_prompts, "sample_log", log)
    assert (await privacy_prompts.sample(["/fake/volume"]))["status"] == "degraded"
    log.assert_not_called()
    assert (await privacy_prompts.sample(["/fake/volume"], log_detail=True))["status"] == "degraded"


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ([206], "readable"),
        ([404], "unknown"),
        ([401], "unknown"),
        ([404, 404, 404], "wedged"),
        ([404, 404, 206], "readable"),
    ],
)
async def test_p1_3_plex_requires_distinct_confirmed_failures(tmp_path, codes, expected):
    token = tmp_path / "plex.token"
    token.write_text("test-value")
    token.chmod(0o600)
    calls = []

    async def handle(request):
        assert request.headers["X-Plex-Token"] == "test-value"
        calls.append(request.path)
        if request.path == "/library/sections":
            return web.json_response(
                {"MediaContainer": {"Directory": [{"key": "1", "type": "movie"}]}}
            )
        if request.path == "/library/sections/1/all":
            parts = [
                {"key": "/library/parts/11/file.mp4", "file": "/elsewhere/movie.mp4"},
                *[
                    {
                        "key": f"/library/parts/{22 + i}/100/file.mp4",
                        "file": f"/fake/volume/movie{i}.mp4",
                    }
                    for i in range(len(codes))
                ],
            ]
            return web.json_response(
                {"MediaContainer": {"Metadata": [{"Media": [{"Part": parts}]}]}}
            )
        part = int(request.path.split("/")[3]) - 22
        assert request.headers["Range"] == "bytes=0-0"
        return web.Response(status=codes[part], body=b"x")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    async with running_app(app) as url:
        assert (
            await privacy_prompts.probe_plex(
                {"url": url, "token_file": str(token)}, ["/fake/volume"]
            )
            == expected
        )
    assert len(calls) == 2 + len(codes)


@pytest.mark.parametrize("plex_error", [False, True])
async def test_p1_3_plex_worker_timeout_is_inconclusive(monkeypatch, plex_error):
    monkeypatch.setattr(privacy_prompts, "sample_volume", AsyncMock(return_value="readable"))
    worker = AsyncMock(side_effect=TimeoutError if plex_error else None, return_value="wedged")
    monkeypatch.setattr(privacy_prompts._monitor_probe, "run", worker)
    result = await privacy_prompts.sample(["/fake/volume"], plex={"url": "http://127.0.0.1:32400"})
    assert result["status"] == ("up" if plex_error else "degraded")
    assert result["volumes"] == {"readable": 1}
    worker.assert_awaited_once()


async def test_p1_3_plex_discovery_timeout_stays_unknown(monkeypatch):
    discover = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(privacy_prompts.Backends, "get", discover)
    assert (
        await privacy_prompts.probe_plex({"url": "http://127.0.0.1:32400"}, ["/fake/volume"])
        == "unknown"
    )
    discover.assert_awaited_once()


async def test_slow_child_never_blocks_cycles_or_counts_cached_samples(config, monkeypatch):
    storage, _, monitor = setup_monitor(config)
    release = asyncio.Event()
    result = {"status": "degraded", "volumes": {"wedged": 1}, "log": None}

    async def slow(*args, **kwargs):
        await release.wait()
        return result

    sample = AsyncMock(side_effect=slow)
    monkeypatch.setattr(privacy_prompts, "sample", sample)
    try:
        assert await asyncio.wait_for(monitor.privacy_sample(1000), 1) is None
        first = monitor.privacy_task
        assert await asyncio.wait_for(monitor.privacy_sample(1001), 1) is None
        assert monitor.privacy_task is first
        release.set()
        await first
        assert await monitor.privacy_sample(1002) == result
        assert await monitor.privacy_sample(1003) is None
        sample.assert_awaited_once()
    finally:
        await monitor.close()
        storage.close()


async def test_slow_sample_keeps_services_and_heartbeat_running(config, monkeypatch):
    storage, _, monitor = setup_monitor(config)
    release = asyncio.Event()

    async def slow(*args, **kwargs):
        await release.wait()

    monkeypatch.setattr(privacy_prompts, "sample", slow)
    monitor.probes = SimpleNamespace(run=AsyncMock(return_value={"services": []}))
    monitor.heartbeat = AsyncMock()
    try:
        for _ in range(2):
            await asyncio.wait_for(monitor.cycle(), 1)
        assert monitor.probes.run.await_count == monitor.heartbeat.await_count == 2
        assert monitor.privacy_task is not None
    finally:
        await monitor.close()
        storage.close()


def test_volume_roots_normalize_trailing_slash_and_copy_defaults():
    assert monitor_settings({"privacy_volumes": ["/fake/volume/"]})["privacy_volumes"] == [
        "/fake/volume"
    ]
    first, second = monitor_settings({}), monitor_settings({})
    first["privacy_volumes"].append("/fake/volume")
    first["privacy_reset"]["enabled"] = True
    assert second["privacy_volumes"] == [] and second["privacy_reset"] == {"enabled": False}


@pytest.mark.parametrize(
    "settings",
    [
        {"privacy_volumes": "bad"},
        {"privacy_volumes": ["relative"]},
        {"privacy_volumes": ["/"]},
        {"privacy_volumes": ["/fake/../volume"]},
        {"privacy_volumes": ["/fake/volume"] * 2},
        {"privacy_volumes": [1]},
        {"privacy_volumes": [f"/fake/{i}" for i in range(17)]},
        {"privacy_volumes": ["/fake/\0volume"]},
        {"privacy_log_detail": 1},
        {"privacy_reset": True},
        {"privacy_reset": {"enabled": 1}},
        {"privacy_reset": {"enabled": True}},
        {"privacy_reset": {"client": "owner"}},
        {"privacy_reset": {"client": "Not a name"}},
        {"privacy_reset": {"card": "invalid"}},
        {"privacy_reset": {"shell": "bad"}},
    ],
)
def test_invalid_privacy_configuration(settings):
    with pytest.raises(ValueError):
        monitor_settings(settings)


async def test_p1_4_stuck_volume_worker_closes_transport_and_backs_off(monkeypatch):
    worker = privacy_prompts._monitor_probe
    monkeypatch.setattr(worker, "children", worker.ChildCleanup())
    process = SimpleNamespace(returncode=None, kill=Mock(), _transport=Mock())

    async def wait():
        await asyncio.Event().wait()  # Stuck in the kernel: kill never lands.

    process.wait = wait
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(privacy_prompts, "VOLUME_TIMEOUT_S", 0.01)
    monkeypatch.setattr(worker, "REAP_TIMEOUT_S", 0.01)
    for _ in range(3):
        assert await asyncio.wait_for(privacy_prompts.sample_volume("/fake/volume"), 1) == "unknown"
    spawn.assert_awaited_once()
    process.kill.assert_called_once()
    process._transport.close.assert_called_once()
    process.returncode = -9
    process.wait = AsyncMock(return_value=0)
    assert await privacy_prompts.sample_volume("/fake/volume") == "readable"
    assert spawn.await_count == 2
