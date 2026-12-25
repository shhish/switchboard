"""Fail-open UserPromptSubmit and SessionEnd hooks for Claude Code and Codex."""

import signal
import sys
import time

from session_brief import call, clean, emit_context, format_inbox, hook_event


def time_expired(_signum, _frame):
    raise TimeoutError


def main():
    deadline = time.monotonic() + 2
    signal.signal(signal.SIGALRM, time_expired)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline - time.monotonic()))
    try:
        client, sb = sys.argv[1:]
        if client not in {"claude", "codex"}:
            return
        event = hook_event()
        name = event.get("hook_event_name")
        args = {"session": event["session_id"]}
        if name == "SessionEnd":
            call(sb, client, "agents_bye", args, deadline)
        elif name == "UserPromptSubmit" and isinstance(event.get("prompt"), str):
            # A harness message (<task-notification>, <system-reminder>) is not the task:
            # keep what the session said it was doing.
            doing = clean(event["prompt"], 80)
            hello = call(
                sb,
                client,
                "agents_hello",
                {
                    **args,
                    **({} if doing.startswith("<") else {"doing": doing}),
                    "state": "working",
                },
                deadline,
            )
            if hello["unread"]:
                inbox = call(sb, client, "agents_inbox", {**args, "limit": 5}, deadline)
                context = format_inbox(inbox["messages"][:5], 1500)
                emit_context(name, context)
    except Exception:
        pass  # A slow or broken coordination service never blocks a prompt or exit.
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    main()
