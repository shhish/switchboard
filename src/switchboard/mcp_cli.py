"""Owner-only: look at the tools of added MCP servers and choose which ones to share."""

from .domains import build_registry
from .domains.common import sanitize_text
from .errors import CapabilityError
from .memory_cli import owner
from .names import known_name
from .upstreams.servers import Servers, fingerprint


def hint(tool):
    """The server's own claim about a tool. It is only a claim."""
    notes = tool.get("annotations")
    return "read" if isinstance(notes, dict) and notes.get("readOnlyHint") is True else "write"


def describe(name, tool, choice):
    shared = "no"
    if choice:
        shared = choice["as"] if choice["sha256"] == fingerprint(tool) else "changed, switched off"
    return {
        "tool": tool["name"],
        "agents_see": name,
        "shared": shared,
        "server_says": hint(tool),
        "about": sanitize_text(str(tool.get("description") or ""), 160),
    }


async def execute(args, config):
    owner(config, args.client)
    wanted = getattr(args, "server", None)
    if not config.mcp_servers:
        raise CapabilityError("not_found", "No mcp_servers in config.yaml")
    names = [known_name(wanted, list(config.mcp_servers), "server")] if wanted else None
    servers = Servers(config, build_registry())
    try:
        if names is None:
            return {"status": "ok", "servers": await overview(servers)}
        server = servers.servers.get(names[0])
        if server is None:
            raise CapabilityError("not_found", f"{names[0]} is switched off in config.yaml")
        if server.blocked:
            raise CapabilityError("invalid_arguments", f"{server.name}: {server.error}")
        choices = load(servers)
        if args.action == "unshare":
            # Needs no connection, so sharing can be stopped while the server is down.
            return unshare(args, servers, server, choices)
        await servers.refresh(server)
        if args.action == "list":
            return {"status": "ok", **listing(server, choices)}
        by_name = {tool["name"]: tool for tool in server.tools.values()}
        if args.action == "show":
            tool = by_name[known_name(args.tool, list(by_name), "tool")]
            return {"status": "ok", "definition": tool}
        return share(args, servers, server, choices, by_name)
    finally:
        await servers.close()


def load(servers):
    choices = servers.choices.load()
    if not servers.choices.valid:
        raise CapabilityError("invalid_arguments", f"{servers.choices.path.name} is invalid")
    return {name: dict(tools) for name, tools in choices.items()}


async def overview(servers):
    import asyncio

    choices = load(servers)
    await asyncio.gather(
        *(servers.refresh(s) for s in servers.servers.values() if not s.blocked),
        return_exceptions=True,
    )
    return {
        name: {"error": server.error} if server.error else listing(server, choices)
        for name, server in servers.servers.items()
    }


def listing(server, choices):
    mine = choices.get(server.name, {})
    offered = {tool["name"] for tool in server.tools.values()}
    result = {
        "tools": [
            describe(name, tool, mine.get(tool["name"]))
            for name, tool in sorted(server.tools.items())
        ]
    }
    if gone := sorted(set(mine) - offered):
        result["shared_but_gone"] = gone
    if server.skipped:
        result["skipped"] = f"{server.skipped} tools with a name or schema that can't be served"
    return result


def picked(args, names):
    if bool(args.tools) == args.all:
        raise CapabilityError("invalid_arguments", "Name the tools, or use --all")
    if args.all:
        return sorted(names)
    return [known_name(tool, list(names), "tool") for tool in args.tools]


def share(args, servers, server, choices, by_name):
    chosen = picked(args, by_name)
    choices.setdefault(server.name, {}).update(
        {name: {"as": args.tier, "sha256": fingerprint(by_name[name])} for name in chosen}
    )
    servers.choices.save(choices)
    scope = f"{server.name}:{'read' if args.tier == 'read' else 'write'}"
    return {
        "status": "ok",
        "shared": chosen,
        "as": args.tier,
        "next": f"Add {scope} to the agents that may use them, in policy.yaml",
    }


def unshare(args, servers, server, choices):
    mine = choices.get(server.name, {})
    chosen = picked(args, mine)
    for name in chosen:
        del mine[name]
    if not mine:
        choices.pop(server.name, None)
    servers.choices.save(choices)
    return {"status": "ok", "unshared": chosen}
