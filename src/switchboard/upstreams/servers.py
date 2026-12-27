"""MCP servers the owner adds in config, served as ordinary Switchboard capabilities.

A shared tool goes through the same policy, approvals and audit as a built-in one. Three
things have to agree before an agent can call it: the server is in config.yaml, the owner
shared that tool (`sb mcp share`), and policy.yaml grants the client `<server>:read` or
`<server>:write`. Sharing stores a fingerprint of the definition the owner saw. If the
server changes the definition later, the tool is withdrawn until it is shared again.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..auth import read_private
from ..domains.common import array, output, result_schema, sanitize_text
from ..errors import CapabilityError
from ..mcp_config import credential
from ..registry import Capability
from ..schema import obj, string, validate
from . import mcp_client

log = logging.getLogger(__name__)

TIERS = ("read", "write", "approval")
RELIST_S = 300
STALE_S = 60
MAX_DESCRIPTION = 4000
SHARED_FILE = "mcp-tools.yaml"
# Likely message bodies: the audit log keeps their length and hash, not their text.
PROSE = frozenset(
    {"text", "body", "content", "message", "comment", "description", "notes", "prompt", "query"}
)
OUTPUT = result_schema(
    output(
        text={"type": "string"},
        data={},
        images=array(obj({"data": {"type": "string"}, "mimeType": {"type": "string"}})),
    )
)


def fingerprint(tool):
    """Everything an agent or client could act on, so any change needs a new look."""
    canonical = json.dumps(tool, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def exposed_name(server, tool):
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        return None
    full = f"{server}_{re.sub(r'[^A-Za-z0-9_-]', '_', name)}"
    return full if len(full) <= 64 else None


class SharedTools:
    """The owner's choices: {server: {tool: {as: tier, sha256: fingerprint}}}."""

    def __init__(self, config_dir):
        self.path = Path(config_dir) / SHARED_FILE
        self.key = ()
        self.data = {}
        self.valid = True

    def load(self):
        """The current choices, re-read when the file changes. Invalid means none."""
        try:
            info = os.lstat(self.path)
            key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        except OSError:
            key = None
        if key != self.key:
            self.key, self.data, self.valid = key, {}, True
            if key is not None:
                try:
                    self.data = self.check(yaml.safe_load(read_private(self.path)))
                except (OSError, ValueError, TypeError, yaml.YAMLError):
                    self.valid = False
        return self.data

    @staticmethod
    def check(data):
        data = {} if data is None else data
        for name, tools in data.items() if isinstance(data, dict) else [(None, None)]:
            if not isinstance(name, str) or not isinstance(tools, dict):
                raise ValueError("Invalid shared tools")
            for tool, entry in tools.items():
                if (
                    not isinstance(tool, str)
                    or not isinstance(entry, dict)
                    or set(entry) != {"as", "sha256"}
                    or entry["as"] not in TIERS
                    or not isinstance(entry["sha256"], str)
                ):
                    raise ValueError("Invalid shared tools")
        return data

    def save(self, data):
        self.check(data)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=f".{SHARED_FILE}.")
        try:
            with os.fdopen(fd, "w") as file:
                file.write("# Written by `sb mcp share`. Delete an entry to stop sharing it.\n")
                yaml.safe_dump(data, file, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)  # mkstemp already made it 0600.
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise


@dataclass(frozen=True)
class SharedCapability(Capability):
    """An added server's tool. The server owns the schema, so it is served unchanged and
    the server checks the arguments; policy, approvals and audit stay the same."""

    def __post_init__(self):
        if self.tier not in TIERS:
            raise ValueError("Invalid tier")

    @property
    def annotations(self):
        return {**super().annotations, "openWorldHint": True}

    def check_arguments(self, arguments, *, wire=True):
        known = {"approval_id": string(128)} if wire and self.tier == "approval" else {}
        required = self.input_schema.get("required", [])
        validate(arguments, {"type": "object", "properties": known, "required": required})


def approval_detail(core, arguments):
    """What the owner sees before saying yes. Anything cut or left out says so."""
    from ..audit import SENSITIVE

    def show(key, value):
        if SENSITIVE.search(key):
            return "[hidden: looks like a credential]"
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if credential(text):
            return "[hidden: looks like a credential]"
        text = " ".join(text.split())
        return text if len(text) <= 80 else text[:79] + "…"

    items = [(sanitize_text(str(key), 80), value) for key, value in arguments.items()]
    shown = items if len(items) <= 4 else items[:3]
    rows = [{"label": key, "value": show(key, value)} for key, value in shown]
    if len(items) > 4:
        names = ", ".join(key for key, _ in items[3:])
        rows.append(
            {
                "label": f"Not shown ({len(items) - 3})",
                "value": names if len(names) <= 80 else names[:79] + "…",
            }
        )
    return rows


def convert(result):
    """An MCP tool result as a Switchboard result. The caller treats all of it as data."""
    text, images = [], []
    content = result.get("content", [])
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        resource = block.get("resource")
        if kind == "text" and isinstance(block.get("text"), str):
            text.append(block["text"])
        elif kind == "image" and all(isinstance(block.get(k), str) for k in ("data", "mimeType")):
            images.append({"data": block["data"], "mimeType": block["mimeType"]})
        elif kind == "resource_link" and isinstance(block.get("uri"), str):
            text.append(f"[link] {block['uri']}")
        elif kind == "resource" and isinstance(resource, dict):
            body = resource.get("text")
            text.append(body if isinstance(body, str) else "[binary resource left out]")
        else:
            text.append("[unsupported content left out]")
    value = {"status": "failed" if result.get("isError") is True else "ok", "truncated": False}
    data = result.get("structuredContent")
    joined = "\n".join(text)
    if data is not None:
        value["data"] = data
        with contextlib.suppress(ValueError, RecursionError):
            if json.loads(joined) == data:
                joined = ""  # Servers repeat structured results as text for old clients.
    if joined:
        value["text"] = joined
    if images:
        value["images"] = images
    return value


@dataclass
class Server:
    name: str
    settings: dict
    client: object
    tools: dict = field(default_factory=dict)  # Exposed name -> definition from the server.
    skipped: int = 0
    listed_at: float | None = None
    error: str | None = None
    blocked: bool = False
    changed: set = field(default_factory=set)
    shared: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Servers:
    def __init__(self, config, registry, *, on_change=None, on_withdrawn=None):
        self.registry = registry
        self.on_change = on_change
        self.on_withdrawn = on_withdrawn
        self.choices = SharedTools(config.config_dir)
        self.published = {}
        self.reported = set()
        self.synced = None
        self.generation = 0
        self.tasks = []
        # Built-in tools and scopes own their first word; a server can't pose as one.
        reserved = {"mcp", "orb"} | {
            word
            for cap in registry.capabilities.values()
            for word in (cap.name.split("_")[0], cap.scope.split(":")[0])
        }
        self.servers = {}
        for name, entry in config.mcp_servers.items():
            if not entry["enabled"]:
                continue
            server = Server(name, entry, mcp_client.create(name, entry, config.state_dir))
            if name in reserved:
                server.blocked = True
                server.error = "this name belongs to a built-in area; pick another"
            self.servers[name] = server

    async def start(self):
        self.tasks = [
            asyncio.create_task(self.watch(server))
            for server in self.servers.values()
            if not server.blocked
        ]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.gather(
            *(server.client.close() for server in self.servers.values()), return_exceptions=True
        )

    async def watch(self, server):
        """Keep the tool list current. A server that is down never holds up the others."""
        delay = 5
        while True:
            try:
                await self.refresh(server)
                delay, pause = 5, RELIST_S
            except CapabilityError:
                pause, delay = delay, min(delay * 2, RELIST_S)
            except Exception:
                log.warning("MCP server %s could not be read", server.name)
                server.error = "could not be read"
                pause, delay = delay, min(delay * 2, RELIST_S)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(pause):
                    await server.client.changed.wait()

    async def refresh(self, server, *, max_age=0):
        async with server.lock:
            fresh = server.listed_at is not None and (
                time.monotonic() - server.listed_at < max_age and not server.client.changed.is_set()
            )
            if fresh:
                return
            try:
                listing = await server.client.tools()
            except CapabilityError as exc:
                server.error = str(exc)
                raise
            tools, skipped = {}, 0
            for tool in listing:
                name = exposed_name(server.name, tool)
                schema = tool.get("inputSchema")
                if (
                    name is None
                    or name in tools
                    or not isinstance(schema, dict)
                    or not isinstance(schema.get("properties", {}), dict)
                    or not isinstance(schema.get("required", []), list)
                    or "approval_id" in schema.get("properties", {})  # Switchboard's own field.
                ):
                    skipped += 1
                    continue
                tools[name] = tool
            server.tools, server.skipped = tools, skipped
            server.listed_at, server.error = time.monotonic(), None
            self.generation += 1
        self.sync()

    def sync(self):
        """Publish what the owner shared and the servers still offer unchanged.

        Runs before every listing and call, so an edit to the shared list applies at once.
        """
        if not self.servers:
            return
        choices = self.choices.load()
        state = (self.choices.key, self.generation)
        if state == self.synced:
            return
        self.synced = state
        wanted = {}
        for server in self.servers.values():
            server.changed, server.shared = set(), set()
            for name, tool in server.tools.items():
                choice = choices.get(server.name, {}).get(tool["name"])
                if choice is None:
                    continue
                if choice["sha256"] != fingerprint(tool):
                    server.changed.add(name)
                    if self.on_withdrawn and (name, choice["sha256"]) not in self.reported:
                        self.reported.add((name, choice["sha256"]))
                        self.on_withdrawn(name, choice["as"])
                    continue
                server.shared.add(name)
                wanted[name] = (choice["sha256"], choice["as"])
        if wanted == self.published:
            return
        for name in self.published:
            self.registry.capabilities.pop(name, None)
        for server in self.servers.values():
            for name in server.shared:
                self.registry.add(self.capability(server, name, *wanted[name]))
        self.published = wanted
        if self.on_change:
            self.on_change()

    def capability(self, server, name, pinned, tier):
        tool = server.tools[name]
        schema = {**tool["inputSchema"], "type": "object"}
        schema["properties"] = schema.get("properties", {})
        description = tool.get("description")
        title = tool.get("title")

        async def handler(core, client, arguments):
            await self.refresh(server, max_age=STALE_S)
            if name not in server.tools or fingerprint(server.tools[name]) != pinned:
                raise CapabilityError(
                    "upstream_changed", f"{name} changed; the owner must share it again"
                )
            async with asyncio.timeout(server.settings["timeout_s"]):
                return convert(await server.client.call(tool["name"], arguments))

        return SharedCapability(
            name,
            sanitize_text(title if isinstance(title, str) and title.strip() else tool["name"], 100),
            description[:MAX_DESCRIPTION]
            if isinstance(description, str) and description.strip()
            else f"{tool['name']} from the {server.name} MCP server.",
            schema,
            scope=f"{server.name}:{'read' if tier == 'read' else 'write'}",
            handler=handler,
            output_schema=OUTPUT,
            tier=tier,
            timeout_s=server.settings["timeout_s"] + 5,
            idempotent=tier == "read",
            service=f"mcp:{server.name}",
            approval_detail=approval_detail,
            audit_hash_fields=PROSE,
            result_verbatim_fields=frozenset({"text", "data", "images"}),
            memory=None,
            memory_optout="Tool from an added MCP server",
        )

    def about(self):
        """Search-prefix lines for the servers agents can use."""
        return {f"{name}_": server.settings["about"] for name, server in self.servers.items()}

    def status(self):
        """Doctor view: no commands, URLs, paths or server text."""
        self.sync()
        rows = {}
        for name, server in self.servers.items():
            row = {
                "status": "ok",
                "reason": f"{len(server.shared)} of {len(server.tools)} tools shared",
            }
            if server.error:
                row = {"status": "down", "reason": server.error}
            elif server.listed_at is None:
                row = {"status": "degraded", "reason": "still connecting"}
            elif server.changed:
                row = {
                    "status": "degraded",
                    "reason": "changed since you shared them, so switched off: "
                    + ", ".join(sorted(server.changed)[:10])
                    + f". Review with sb mcp list {name}",
                }
            rows[name] = row
        if not self.choices.valid:
            rows["shared_tools"] = {
                "status": "down",
                "reason": f"{SHARED_FILE} is invalid, so no added tool is served",
            }
        return rows


async def inspect(config):
    """Doctor view without a running Switchboard: connect once to each server."""
    from ..domains import build_registry

    servers = Servers(config, build_registry())
    try:
        await asyncio.gather(
            *(servers.refresh(s) for s in servers.servers.values() if not s.blocked),
            return_exceptions=True,
        )
        return servers.status()
    finally:
        await servers.close()
