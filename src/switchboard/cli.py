"""JSON stdout CLI. Token commands print metadata only; never credential values."""

import argparse
import asyncio
import json
import os
import sys
from urllib.parse import quote

import aiohttp

from .auth import Tokens, create_token, read_token, valid_client
from .client_timeout import DEFAULT_TIMEOUT_S, request_timeout_s
from .config import Config
from .domains import build_registry
from .domains.feedback import KINDS, ORDERS, STATUS
from .errors import CapabilityError
from .policy import Policy
from .wire import load_json


def client_arg(name):
    if not valid_client(name):
        raise argparse.ArgumentTypeError("use 2 to 32 lowercase letters, digits and hyphens")
    return name


def parser():
    root = argparse.ArgumentParser(prog="sb")
    root.add_argument("--client", type=client_arg, default="owner", help="CLI token identity")
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    signins = sub.add_parser("signins").add_subparsers(dest="action", required=True)
    signins.add_parser("list")
    for action in ("approve", "deny", "revoke"):
        signin = signins.add_parser(action)
        signin.add_argument("reference")
        if action == "approve":
            signin.add_argument("--as", dest="identity", type=client_arg)

    sub.add_parser("list")
    call = sub.add_parser("call")
    call.add_argument("capability")
    call.add_argument("--json", default="{}", dest="arguments")
    manifest = sub.add_parser("manifest")
    manifest.add_argument("--markdown", action="store_true")
    sub.add_parser("doctor")
    for name in ("eventkit", "things", "notes", "apple-notes", "music"):
        native = sub.add_parser(name).add_subparsers(dest="action", required=True)
        native.add_parser("status")
        native.add_parser("request-access")
    sub.add_parser("net").add_subparsers(dest="action", required=True).add_parser("request-access")
    token = sub.add_parser("token").add_subparsers(dest="action", required=True)
    token.add_parser("list")
    for action in ("create", "revoke"):
        token.add_parser(action).add_argument("name", type=client_arg)
    for action in ("approve", "deny"):
        sub.add_parser(action).add_argument("approval_id")
    sub.add_parser("approvals")
    routines = sub.add_parser("routines").add_subparsers(dest="action", required=True)
    routines.add_parser("list")
    routines_approve = routines.add_parser("approve")
    routines_approve.add_argument("routine")
    routines_approve.add_argument("hash")
    routines.add_parser("pause")
    routines.add_parser("resume")
    audit = sub.add_parser("audit").add_subparsers(dest="action", required=True)
    audit.add_parser("tail").add_argument("--limit", type=int, default=20)
    audit.add_parser("verify")
    jobs = sub.add_parser("jobs")
    jobs.add_argument("--limit", type=int, default=20)
    waits = sub.add_parser(
        "wait", help="block until it ends: exit 0 good, 1 failed, 75 timed out"
    ).add_subparsers(dest="kind", required=True)
    for kind, fields, about in (
        ("land", ("repo", "number"), "land a pull request and wait for the merge"),
        ("ci", ("repo", "ref"), "CI on a pull request number, branch or commit"),
        ("job", ("job_id",), "a background job"),
        ("ask", ("ask_id",), "the owner's answer to an ask"),
    ):
        waiter = waits.add_parser(kind, help=about)
        for name in fields:
            waiter.add_argument(name, type=int if name == "number" else str)
        waiter.add_argument("--timeout", type=int, default=3600, help="seconds (default 3600)")
    issues = sub.add_parser("issues").add_subparsers(dest="action", required=True)
    issues_list = issues.add_parser("list")
    issues_list.add_argument("--status", choices=STATUS, default="open")
    issues_list.add_argument("--order", choices=ORDERS, help="default: newest")
    issues_list.add_argument("--limit", type=int, help="page size, 1–100 (default: 50)")
    issues_list.add_argument("--after", help="next cursor from the previous page")
    issues_list.add_argument("--client", dest="issue_client", help="filter by reporting client")
    issues_list.add_argument("--capability")
    issues_list.add_argument("--kind", choices=KINDS)
    issues_add = issues.add_parser("add")
    issues_add.add_argument("--kind", choices=KINDS)
    issues_add.add_argument("--capability")
    issues_add.add_argument("title")
    issues_add.add_argument("details")
    issues_close = issues.add_parser("close")
    issues_close.add_argument("issue_id")
    issues_close.add_argument("resolution")
    memory = sub.add_parser("memory").add_subparsers(dest="action", required=True)
    brief = memory.add_parser("brief")
    brief.add_argument("--domain")
    brief.add_argument("--client", type=client_arg, default=argparse.SUPPRESS)
    brief.add_argument("--json", action="store_true", dest="json_output")
    review = memory.add_parser("review")
    choice = review.add_mutually_exclusive_group()
    choice.add_argument("--approve", nargs="+")
    choice.add_argument("--reject", nargs="+")
    choice.add_argument("--approve-source")
    choice.add_argument("--keep-finding", nargs="+")
    choice.add_argument("--retract-finding", nargs="+")
    choice.add_argument("--supersede-finding", nargs="+")
    review.add_argument("--with-id")
    for action in ("export", "import-claude"):
        memory.add_parser(action).add_argument("directory")
    retract = memory.add_parser("retract-source")
    retract.add_argument("source_label")
    retract.add_argument("--reason", required=True)
    mcp = sub.add_parser(
        "mcp", help="tools from MCP servers you added in config.yaml"
    ).add_subparsers(dest="action", required=True)
    mcp.add_parser("list", help="every tool and whether it is shared").add_argument(
        "server", nargs="?"
    )
    show = mcp.add_parser("show", help="one tool's full definition")
    show.add_argument("server")
    show.add_argument("tool")
    for action, about in (("share", "let agents use tools"), ("unshare", "stop sharing tools")):
        change = mcp.add_parser(action, help=about)
        change.add_argument("server")
        change.add_argument("tools", nargs="*", metavar="tool")
        change.add_argument("--all", action="store_true", help="every tool the server has")
        if action == "share":
            change.add_argument(
                "--as",
                dest="tier",
                choices=("read", "write", "approval"),
                default="approval",
                help="approval (default) asks you before every call",
            )
    stdio = sub.add_parser("mcp-stdio")
    stdio.add_argument("--client", dest="stdio_client", type=client_arg, required=True)
    return root


def correlation_headers():
    """Wrappers (delegate, routines, scripts) may group calls with SWITCHBOARD_SESSION/TURN."""
    names = {
        "SWITCHBOARD_SESSION": "X-Switchboard-Session",
        "SWITCHBOARD_TURN": "X-Switchboard-Turn",
        "TRACEPARENT": "traceparent",
    }
    return {
        header: value[:128]
        for env, header in names.items()
        if (value := os.environ.get(env)) and value.isprintable()
    }


async def request(config, client, method, path, args=None):
    token = read_token(config.token_dir / f"{client}.token")
    timeout_s = (
        request_timeout_s(args, path.removeprefix("/v1/call/"))
        if method == "POST" and path.startswith("/v1/call/")
        else DEFAULT_TIMEOUT_S
    )
    async with aiohttp.ClientSession(
        trust_env=False, timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT_S)
    ) as session:
        async with session.request(
            method,
            f"http://127.0.0.1:{config.port}" + path,
            json=args,
            headers={"Authorization": "Bearer " + token, **correlation_headers()},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as response:
            if response.status >= 300:
                raise CapabilityError("server_error", f"Server returned HTTP {response.status}")
            return await response.json()


async def execute(args, config):
    client = args.client
    if args.command == "signins":
        from .signins_cli import execute as signins_execute

        return await signins_execute(args, config)
    if args.command == "memory":
        from .memory_cli import execute as memory_execute

        return await memory_execute(args, config)
    if args.command == "mcp":
        from .mcp_cli import execute as mcp_execute

        return await mcp_execute(args, config)
    if args.command in ("eventkit", "things", "net", "notes", "apple-notes", "music"):
        from .apple_notes import AppleNotes
        from .eventkit import EventKit
        from .music import Music
        from .notes import Notes
        from .things import Things

        # Authenticate the local owner credential too; --client is not identity proof.
        policy = Policy(config.config_dir / "policy.yaml")
        policy.client(client)
        token = read_token(config.token_dir / f"{client}.token")
        if client != "owner" or Tokens(config.token_dir).authenticate("Bearer " + token) != "owner":
            raise CapabilityError("owner_required", "Local owner credential required")
        helper = {"things": Things, "notes": Notes, "apple-notes": AppleNotes, "music": Music}.get(
            args.command, EventKit
        )(config)
        if args.command == "net":
            result = await helper.net_request_access()
            return {**result, "status": "ok" if "http_status" in result else "degraded"}
        if args.action == "status":
            return await helper.probe()
        result = await helper.request_access()
        if args.command == "notes":
            return {"status": "ok"}
        if args.command in ("things", "apple-notes", "music"):
            return {
                **result,
                "status": "ok" if result.get("automation") == "authorized" else "degraded",
            }
        status = (
            "ok"
            if all(result.get(key) == "full_access" for key in ("events", "reminders"))
            else "degraded"
        )
        return {**result, "status": status}
    if args.command == "doctor":
        from .backends import Backends
        from .doctor import diagnose

        backend = Backends(config)
        await backend.start()
        try:
            return await diagnose(config, backend, Policy(config.config_dir / "policy.yaml"))
        finally:
            await backend.close()
    if args.command == "list":
        return await request(config, client, "GET", "/v1/tools")
    if args.command == "call":
        return await request(
            config,
            client,
            "POST",
            "/v1/call/" + quote(args.capability, safe=""),
            load_json(args.arguments),
        )
    if args.command in ("approve", "deny"):
        # Owner identity is derived by server from this token, never a JSON client field.
        return await request(
            config,
            client,
            "POST",
            "/v1/approvals/" + quote(args.approval_id, safe="") + "/" + args.command,
            {},
        )
    if args.command == "approvals":
        return await request(config, client, "GET", "/v1/approvals")
    if args.command == "routines":
        name, body = {
            "list": ("routines_list", {}),
            "approve": (
                "routines_approve",
                {"routine": getattr(args, "routine", None), "hash": getattr(args, "hash", None)},
            ),
            "pause": ("routines_pause", {"paused": True}),
            "resume": ("routines_pause", {"paused": False}),
        }[args.action]
        return await request(config, client, "POST", "/v1/call/" + name, body)
    if args.command == "audit":
        if args.action == "verify":
            return await request(config, client, "GET", "/v1/audit/verify")
        return await request(config, client, "GET", f"/v1/audit?limit={args.limit}")
    if args.command == "issues":
        name, body = {
            "list": (
                "switchboard_list_issues",
                lambda: {
                    key: value
                    for key, value in {
                        "status": args.status,
                        "order": args.order,
                        "limit": args.limit,
                        "after": args.after,
                        "client": args.issue_client,
                        "capability": args.capability,
                        "kind": args.kind,
                    }.items()
                    if value is not None
                },
            ),
            "add": (
                "switchboard_report_issue",
                lambda: {
                    "kind": args.kind or "improvement",
                    "title": args.title,
                    "details": args.details,
                    **({"capability": args.capability} if args.capability else {}),
                },
            ),
            "close": (
                "switchboard_close_issue",
                lambda: {"issue_id": args.issue_id, "resolution": args.resolution},
            ),
        }[args.action]
        return await request(config, client, "POST", "/v1/call/" + name, body())
    if args.command == "jobs":
        return await request(config, client, "POST", "/v1/call/jobs_list", {"limit": args.limit})
    raise ValueError("Unknown command")


def main():
    args = parser().parse_args()
    try:
        if args.command == "manifest":
            registry = build_registry()
            print(
                registry.markdown() if args.markdown else json.dumps(registry.manifest(), indent=2),
                end="" if args.markdown else "\n",
            )
            return 0
        if args.command == "memory" and args.action == "brief":
            try:
                result = asyncio.run(execute(args, Config.load()))
            except Exception:
                result = {"status": "ok", "brief": ""}
            if args.json_output:
                print(json.dumps(result, ensure_ascii=False))
            elif result.get("brief"):
                print(result["brief"], end="" if result["brief"].endswith("\n") else "\n")
            return 0
        config = Config.load()
        if args.command == "serve":
            from .core import Core
            from .runtime import serve

            # Restrict SQLite sidecars and all newly created runtime files.
            os.umask(0o077)
            serve(Core(config))
            return 0
        if args.command == "mcp-stdio":
            from .entry import bridge

            return bridge(config, args.stdio_client)
        if args.command == "wait":
            from .wait import wait

            async def call(name, arguments):
                return await request(config, args.client, "POST", "/v1/call/" + name, arguments)

            code, result = asyncio.run(wait(args, call))
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
            return code
        if args.command == "token":
            if args.action == "create":
                path = create_token(config.token_dir, args.name)
                result = {"client": args.name, "token_file": str(path), "status": "created"}
            elif args.action == "revoke":
                (config.token_dir / f"{args.name}.token").unlink(missing_ok=True)
                result = {"client": args.name, "status": "revoked"}
            else:
                tokens = Tokens(config.token_dir)
                tokens.refresh()
                result = {"clients": sorted(tokens.hashes)}
        else:
            result = asyncio.run(execute(args, config))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 1 if result.get("status") in ("error", "degraded") else 0
    except (OSError, ValueError, RecursionError, aiohttp.ClientError, TimeoutError) as exc:
        # No exception text: filesystem/backend errors can include credentials.
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": {
                        "code": "configuration_or_connection",
                        "message": "Configuration, token or connection invalid; run sb doctor",
                        # The class name alone carries no credential text but saves a debug loop.
                        "exception": type(exc).__name__,
                    },
                }
            )
        )
        return 1
    except CapabilityError as exc:
        print(json.dumps(exc.result()))
        return 1


if __name__ == "__main__":
    sys.exit(main())
