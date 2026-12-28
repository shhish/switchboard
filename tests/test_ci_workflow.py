"""Checks workflow contracts without starting CI or taking a capacity lease."""

import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from switchboard.domains import build_registry

ROOT = Path(__file__).resolve().parents[1]


def validate_step(name):
    with (ROOT / ".gitea/workflows/validate.yml").open() as file:
        workflow = yaml.load(file, Loader=yaml.BaseLoader)
    return next(
        step["run"] for step in workflow["jobs"]["validate"]["steps"] if step.get("name") == name
    )


def test_ci_sim_lease_run_flags_exist_in_real_help():
    executable = Path(
        os.environ.get("SIM_LEASE") or Path.home() / "workspace/projects/tools/sim-lease"
    )
    if not os.access(executable, os.X_OK):
        pytest.skip("sim-lease is unavailable on this host")
    help_text = subprocess.check_output([str(executable), "run", "--help"], text=True, timeout=10)
    valid = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*\b", help_text))
    command = next(line for line in validate_step("Tests").splitlines() if '"$lease" run ' in line)
    args = shlex.split(command)
    flags = {arg for arg in args[2 : args.index("--")] if arg.startswith("--")}
    assert flags <= valid, f"Invalid sim-lease run flags: {sorted(flags - valid)}"


def test_ci_dependency_cache_keys_on_pyproject_and_python(tmp_path, monkeypatch):
    env_file = tmp_path / "github-env"
    cache = tmp_path / ".cache" / "switchboard-ci"
    (cache / ".staging-canceled" / "venv").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_ENV", str(env_file))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    project_file = tmp_path / "pyproject.toml"
    project_file.write_bytes((ROOT / project_file.name).read_bytes())
    project = tomllib.loads(project_file.read_text())["project"]
    requirements = project["dependencies"] + project["optional-dependencies"]["dev"]
    installs = []

    def fake_run(args, *, check):
        assert check
        if args[1:3] == ["-m", "venv"]:
            (args[3] / "bin").mkdir(parents=True)
        else:
            assert args[1:] == ["-m", "pip", "install", "-q", *requirements]
            args[0].touch()
            installs.append(args[0])

    monkeypatch.setattr(subprocess, "run", fake_run)
    _, *script, end = validate_step("Install").splitlines()
    assert end == "PY"
    install = compile("\n".join(script), "validate.yml Install", "exec")

    def run_install():
        env_file.write_text("")
        exec(install, {})
        env = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
        assert Path(env["PYTHONPATH"]).resolve() == tmp_path.resolve() / "src"
        python = Path(env["SWITCHBOARD_CI_PYTHON"])
        assert python.is_file()
        return python.parents[1]

    first = run_install()
    assert run_install() == first
    assert len(installs) == 1

    with project_file.open("a") as file:
        file.write("\n# A pyproject-only change invalidates the cache.\n")
    second = run_install()
    monkeypatch.setattr(sys, "version", f"{sys.version} (another version)")
    third = run_install()
    os.utime(first, (1, 1))
    monkeypatch.setattr(sys, "version", f"{sys.version} (one more version)")
    fourth = run_install()

    assert len({first, second, third, fourth}) == len(installs) == 4
    assert set(cache.iterdir()) == {second, third, fourth}


def test_ci_runs_four_pytest_workers_under_lease(tmp_path):
    command = validate_step("Tests").replace("${{ github.event_name }}", "offline")
    lease = tmp_path / "sim-lease"
    lease.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    lease.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", "-e"],
        input=command,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=True,
        env={**os.environ, "SIM_LEASE": str(lease), "SWITCHBOARD_CI_PYTHON": sys.executable},
        timeout=30,
    )
    args = result.stdout.splitlines()
    assert args[:3] == ["run", "--class", "test"]
    pytest_args = args[args.index("--") + 1 :]
    test_tmp = pytest_args[pytest_args.index("--basetemp") + 1]
    assert pytest_args == [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--basetemp",
        test_tmp,
        "-n",
        "4",
        "--maxschedchunk=24",
    ]
    assert Path(test_tmp).name.startswith("switchboard-ci-pytest.")
    assert not Path(test_tmp).exists()


def test_p1_1_catalog_matches_reviewed_registry():
    assert (ROOT / "docs/CAPABILITIES.md").read_text() == build_registry().markdown()


def test_p2_4_skills_cover_changed_tool_contracts():
    git = (ROOT / "skills/switchboard-git/SKILL.md").read_text()
    ops = (ROOT / "skills/switchboard/SKILL.md").read_text()
    assert all(term in git for term in ("next_page", "include_ci", "closing_refs", "summary: true"))
    assert all(
        term in ops
        for term in (
            "ops_alerts_status.probes",
            "cycle_stale",
            "monitor-cycle",
            "trash_bytes",
            "Range request",
            "Plex 404s",
        )
    )


def test_p2_5_configured_lease_must_be_an_executable_path(tmp_path):
    command = validate_step("Tests").replace("${{ github.event_name }}", "offline")
    result = subprocess.run(
        ["/bin/bash", "-e"],
        input=command,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        env={**os.environ, "SIM_LEASE": str(tmp_path / "sim-lease --force")},
        timeout=30,
    )
    assert result.returncode == 1
    assert "SIM_LEASE must name an executable file" in result.stderr
