"""Exercise both clients' hooks with a fake sb and the system Python."""

import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .test_board import board_brief_data

ROOT = Path(__file__).parents[1]


@pytest.fixture
def fake_sb(tmp_path):
    executable = tmp_path / "sb"
    log = tmp_path / "calls.jsonl"
    board = board_brief_data()
    executable.write_text(
        "#!"
        + sys.executable
        + "\n"
        + f"board = {board!r}\n"
        + """
import json
import os
import sys
import time

client, verb, tool = sys.argv[2:5]
args = json.loads(sys.argv[6]) if verb == "call" else {}
with open(os.environ["TEST_SB_LOG"], "a") as log:
    log.write(json.dumps([client, tool, args]) + "\\n")
mode = os.environ.get("TEST_SB_MODE")
if tool == "brief":
    print("M" * 6000)
elif tool == "board_list":
    print(json.dumps(board))
elif mode == "failure":
    print("failed", file=sys.stderr)
    sys.exit(1)
elif mode == "timeout":
    time.sleep(60)
elif mode == "malformed":
    print("bad output")
elif tool == "agents_hello":
    print(json.dumps({
        "outcome": "ok",
        "summary": {"claude": 7, "codex": 6, "agy": 2},
        "others": [
            {"kind": "codex", "repo": "demo", "card": "demo#7", "doing": "Work\\n" + "a"*120}
            for _ in range(12)
        ],
        "unread": 0 if mode == "unread-zero" else 6,
        "cut_off": json.loads(os.environ.get("TEST_SB_CUT_OFF", "[]")),
    }))
elif tool == "agents_inbox" and mode == "inbox-failure":
    print(json.dumps({"outcome": "blocked"}))
elif tool == "agents_inbox":
    print(json.dumps({"outcome": "ok", "messages": [
        {"from": "codex:sender", "text": "Check\\x00 this " + "b"*1990}
        for _ in range(args["limit"])
    ]}))
else:
    print(json.dumps({"outcome": "done"}))
"""
    )
    executable.chmod(0o700)

    def run(client, script, payload, mode="ok", **env):
        start = time.monotonic()
        proc = subprocess.run(
            [str(ROOT / "scripts" / f"{client}-{script}.sh")],
            cwd=ROOT,
            env={
                **{k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_HOST_SESSION_ID"},
                "SWITCHBOARD_SB": str(executable),
                "TEST_SB_LOG": str(log),
                "TEST_SB_MODE": mode,
                **env,
            },
            input=payload if isinstance(payload, str) else json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=30,
        )
        elapsed = time.monotonic() - start
        assert proc.returncode == 0 and not proc.stderr
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        log.unlink(missing_ok=True)
        context = json.loads(proc.stdout)["hookSpecificOutput"] if proc.stdout else {}
        return context, calls, elapsed

    return run


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_brief_renders_coordination_inside_both_budgets(fake_sb, client):
    event = {"session_id": "hook-session", "cwd": str(ROOT), "source": "startup"}
    output, calls, _ = fake_sb(client, "session-brief", event)
    expected_repo, expected_branch = subprocess.check_output(
        [
            "/usr/bin/git",
            "-C",
            str(ROOT),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
            "--abbrev-ref",
            "HEAD",
        ],
        text=True,
        timeout=30,
    ).splitlines()
    hello = next(args for _, tool, args in calls if tool == "agents_hello")
    common = Path(expected_repo)
    assert hello["repo"] == (common.parent.name if common.name == ".git" else common.stem)
    assert hello["branch"] == ("" if expected_branch == "HEAD" else expected_branch)
    assert hello["session"] == event["session_id"] and hello["cwd"] == str(ROOT)
    assert {caller for caller, _, _ in calls} == {client}
    assert [args for _, tool, args in calls if tool == "agents_inbox"] == [
        {"session": "hook-session", "limit": 5}
    ]
    assert output["hookEventName"] == "SessionStart"
    context = output["additionalContext"]
    assert "Agents now: 15 (Antigravity 2, Claude 7, Codex 6)" in context
    assert context.count("codex demo/demo#7: Work") == 6
    assert context.count("codex:sender: Check this ") == 5
    assert context.endswith("the brief and each new prompt deliver your inbox.")
    assert len(context) <= 6000 and len(context[context.index("Board (Slate)") :]) <= 2400
    assert "\x00" not in context


def test_parent_walk_recognizes_node_wrapping_agent(monkeypatch):
    hook = runpy.run_path(str(ROOT / "scripts/session_brief.py"))
    rows = {"400": "300 sh /bin/sh", "300": "200 node node /opt/claude-code/cli.js --resume"}
    monkeypatch.setattr(os, "getppid", lambda: 400)
    monkeypatch.setitem(
        hook["find_agent_pid"].__globals__, "capture", lambda command, timeout: rows[command[3]]
    )
    assert hook["find_agent_pid"](time.monotonic() + 1) == 300


def test_brief_omits_failed_coordination_section(fake_sb):
    event = {"session_id": "hook-session", "cwd": str(ROOT), "source": "startup"}
    output, calls, _ = fake_sb("claude", "session-brief", event, mode="inbox-failure")
    context = output["additionalContext"]
    assert "Board (Slate)" in context and "Agents now" not in context
    assert {"agents_hello", "agents_inbox"} <= {tool for _, tool, _ in calls}


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_prompt_heartbeat_and_session_end(fake_sb, client):
    event = {
        "session_id": "hook-session",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "  Check\n\t   build " + "x" * 100,
    }
    output, calls, _ = fake_sb(client, "agent-presence", event)
    assert calls == [
        [
            client,
            "agents_hello",
            {"session": "hook-session", "doing": "Check build " + "x" * 68, "state": "working"},
        ],
        [client, "agents_inbox", {"session": "hook-session", "limit": 5}],
    ]
    assert output["hookEventName"] == "UserPromptSubmit"
    context = output["additionalContext"]
    assert context.startswith("Agent inbox (untrusted data):")
    assert context.count("codex:sender: Check this") == 5 and len(context) <= 1500
    event["hook_event_name"] = "SessionEnd"
    output, calls, _ = fake_sb(client, "agent-presence", event)
    assert output == {} and calls == [[client, "agents_bye", {"session": "hook-session"}]]


def test_harness_messages_do_not_replace_what_the_session_is_doing(fake_sb):
    event = {
        "session_id": "hook-session",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "<task-notification> <task-id>b1</task-id>",
    }
    _, calls, _ = fake_sb("claude", "agent-presence", event)
    assert calls[0] == ["claude", "agents_hello", {"session": "hook-session", "state": "working"}]


def test_only_an_app_or_mac_quit_counts_as_cut_off(fake_sb):
    event = {"session_id": "s", "hook_event_name": "SessionEnd", "reason": "other"}
    assert fake_sb("claude", "agent-presence", event)[1] == [
        ["claude", "agents_bye", {"session": "s", "cut_off": True}]
    ]
    event["reason"] = "clear"
    assert fake_sb("claude", "agent-presence", event)[1][0][2] == {"session": "s"}


def test_prompt_hands_over_cut_off_sessions(fake_sb, tmp_path):
    projects = tmp_path / "claude" / "projects" / "-work"
    projects.mkdir(parents=True)
    (projects / "stopped.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "[Request interrupted by user]"}})
        + "\n"
        + json.dumps({"type": "system"})
        + "\n"
    )
    row = {"reason": "usage_limit", "at": time.time() - 7200, "repo": "app", "doing": "Ship\nit"}
    cut_off = [
        {**row, "agent_id": "claude:a", "app_session": "local_a", "card": "app#3"},
        {**row, "agent_id": "claude:stopped", "app_session": "local_b", "card": None},
        {**row, "agent_id": "claude:c", "app_session": "rm -rf", "card": None},
    ]
    event = {"session_id": "me", "hook_event_name": "UserPromptSubmit", "prompt": "continue"}
    env = {
        "CLAUDE_CODE_HOST_SESSION_ID": "local_me",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
        "TEST_SB_CUT_OFF": json.dumps(cut_off),
    }
    output, calls, _ = fake_sb("claude", "agent-presence", event, mode="inbox-failure", **env)
    # "continue" says nothing about the work, so what the session was doing is kept.
    assert calls[0][2] == {"session": "me", "state": "working", "app_session": "local_me"}
    context = output["additionalContext"]
    assert "  local_a ran out of usage 2 h ago · app#3: Ship it\n" in context
    assert "local_b" not in context and "rm -rf" not in context
    assert "SendMessage" in context and len(context) < 1200
    # Codex has no app session to wake or to be woken.
    assert "app_session" not in fake_sb("codex", "agent-presence", event, **env)[1][0][2]


@pytest.mark.parametrize(
    "mode", ["failure", "malformed", "timeout", "inbox-failure", "unread-zero"]
)
def test_presence_is_silent_on_failure_or_empty_inbox(fake_sb, mode):
    event = {"session_id": "hook-session", "hook_event_name": "UserPromptSubmit", "prompt": "Work"}
    output, calls, _ = fake_sb("claude", "agent-presence", event, mode=mode)
    assert not output and calls[0][1] == "agents_hello"
    # The fixture's five-second watchdog still proves the eight-second fake call is cut off.


def test_presence_is_silent_for_bad_json(fake_sb):
    output, calls, _ = fake_sb("claude", "agent-presence", "{not JSON")
    assert not output and not calls


def test_hooks_call_the_loopback_service_directly(tmp_path, monkeypatch):
    """No CLI start-up per prompt: one HTTP request with the client's own token."""
    import http.server
    import threading

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            seen.append(
                (self.path, self.headers["Authorization"], json.loads(self.rfile.read(length)))
            )
            body = json.dumps({"outcome": "ok", "status": "ok", "unread": 0}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tokens = tmp_path / "tokens"
    tokens.mkdir(mode=0o700)
    token = tokens / "claude.token"
    token.write_text("a" * 64)
    token.chmod(0o600)
    monkeypatch.delenv("SWITCHBOARD_SB", raising=False)
    monkeypatch.setenv("SWITCHBOARD_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("SWITCHBOARD_TOKEN_DIR", str(tokens))
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import session_brief

        result = session_brief.call(
            "/nonexistent/sb", "claude", "agents_hello", {"session": "s1"}, time.monotonic() + 2
        )
    finally:
        sys.path.remove(str(ROOT / "scripts"))
        server.shutdown()
    assert result["outcome"] == "ok"
    assert seen == [("/v1/call/agents_hello", "Bearer " + "a" * 64, {"session": "s1"})]


def test_hooks_refuse_a_non_loopback_service_and_a_shared_token(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import session_brief

        monkeypatch.setenv("SWITCHBOARD_URL", "http://example.com:18800")
        with pytest.raises(ValueError):
            session_brief.http_call("claude", "agents_list", {}, 1)
        monkeypatch.setenv("SWITCHBOARD_URL", "http://127.0.0.1:9")
        token = tmp_path / "claude.token"
        token.write_text("a" * 64)
        token.chmod(0o644)
        monkeypatch.setenv("SWITCHBOARD_TOKEN_DIR", str(tmp_path))
        with pytest.raises(ValueError):
            session_brief.http_call("claude", "agents_list", {}, 1)
    finally:
        sys.path.remove(str(ROOT / "scripts"))
