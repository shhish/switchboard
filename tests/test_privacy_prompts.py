"""Functional privacy detection uses fake filesystems, processes and log text."""

import asyncio
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from switchboard import _privacy_volume, hostcmd, privacy_prompts
from switchboard.alert_config import monitor_settings
from switchboard.monitor import PRIVACY_PROMPTS_PROBE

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
        (None, "readable"),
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
        return process.returncode

    def kill():
        process.returncode = -9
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
        assert await asyncio.wait_for(task, 1) == "wedged"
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
        {"privacy_reset": {"client": "invented"}},
        {"privacy_reset": {"card": "invalid"}},
        {"privacy_reset": {"shell": "bad"}},
    ],
)
def test_invalid_privacy_configuration(settings):
    with pytest.raises(ValueError):
        monitor_settings(settings)


async def test_child_that_will_not_die_cannot_stall_later_samples(monkeypatch):
    process = SimpleNamespace(returncode=None, kill=Mock())

    async def wait():
        await asyncio.Event().wait()  # Stuck in the kernel: kill never lands.

    process.wait = wait
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(privacy_prompts, "VOLUME_TIMEOUT_S", 0.01)
    monkeypatch.setattr(privacy_prompts, "REAP_TIMEOUT_S", 0.01)
    assert await asyncio.wait_for(privacy_prompts.sample_volume("/fake/volume"), 1) == "wedged"
    process.kill.assert_called_once()
