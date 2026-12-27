"""Small MCP client for servers the owner adds: a local command (stdio) or a URL (HTTP).

It only lists and calls tools. Errors are fixed sentences: server output, stderr and
credentials never reach an exception or a log line.
"""

import asyncio
import contextlib
import itertools
import os
import signal
from pathlib import Path

import aiohttp

from ..auth import read_private
from ..errors import CapabilityError
from ..wire import load_json

MAX_RESPONSE = 2 * 1024 * 1024
MAX_TOOLS = 500
MAX_PAGES = 20
CONNECT_TIMEOUT_S = 45  # A first `npx` run downloads its package.
LEGACY_VERSION = "2025-11-25"
# Answers to `initialize` that mean the server only speaks the stateless revision.
MODERN_ONLY = {-32601, -32602, -32022}
PATHS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")


def down(why="is not answering"):
    return CapabilityError("upstream_unavailable", f"The MCP server {why}; run sb doctor")


class RpcError(Exception):
    """A JSON-RPC error from the server. Only its code is kept."""

    def __init__(self, code):
        super().__init__("MCP server returned an error")
        self.code = code


class Client:
    """Handshake, tool listing and calls. Subclasses only move messages."""

    def __init__(self, settings):
        self.settings = settings
        self.ids = itertools.count(1)
        self.lock = asyncio.Lock()
        self.ready = False
        self.modern = False
        self.version = LEGACY_VERSION
        self.changed = asyncio.Event()  # The server announced a new tool list.

    async def exchange(self, message):
        raise NotImplementedError

    async def notify(self, method, params=None):
        raise NotImplementedError

    async def open(self):
        pass

    async def close(self):
        self.ready = False

    def message(self, method, params):
        from ..protocol import CAPABILITIES_KEY, MODERN_VERSION, VERSION_KEY

        if self.modern:
            params = {**params, "_meta": {VERSION_KEY: MODERN_VERSION, CAPABILITIES_KEY: {}}}
        return {"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params}

    async def request(self, method, params):
        envelope = await self.exchange(self.message(method, params))
        if isinstance(error := envelope.get("error"), dict):
            raise RpcError(error.get("code") if type(error.get("code")) is int else 0)
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise down("sent an invalid answer")
        return result

    async def connect(self):
        async with self.lock:
            if self.ready:
                return
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_S):
                    await self.open()
                    await self.handshake()
                self.ready = True
            except RpcError:
                raise down("refused the connection") from None
            except TimeoutError:
                raise down() from None
            finally:
                if not self.ready:
                    await self.close()

    async def handshake(self):
        self.modern, self.version = False, LEGACY_VERSION
        hello = {
            "protocolVersion": LEGACY_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "switchboard", "version": "1"},
        }
        try:
            result = await self.request("initialize", hello)
        except RpcError as exc:
            if exc.code not in MODERN_ONLY:
                raise
            self.modern = True
            return
        if isinstance(result.get("protocolVersion"), str):
            self.version = result["protocolVersion"]
        await self.notify("notifications/initialized")

    async def tools(self):
        """Every tool definition, exactly as the server sent it."""
        await self.connect()
        self.changed.clear()
        found, cursor = [], None
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                for _ in range(MAX_PAGES):
                    result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
                    page = result.get("tools")
                    if not isinstance(page, list) or not all(isinstance(t, dict) for t in page):
                        raise down("sent an invalid tool list")
                    found.extend(page)
                    cursor = result.get("nextCursor")
                    if len(found) > MAX_TOOLS:
                        break
                    if not cursor:
                        return found
        except RpcError:
            raise down("refused to list its tools") from None
        except TimeoutError:
            await self.close()
            raise down() from None
        raise down(f"lists more than {MAX_TOOLS} tools")

    async def call(self, name, arguments):
        await self.connect()
        try:
            result = await self.request("tools/call", {"name": name, "arguments": arguments})
        except RpcError as exc:
            raise CapabilityError(
                "upstream_error", f"The MCP server rejected the call (code {exc.code})"
            ) from None
        if result.get("resultType", "complete") != "complete":
            raise CapabilityError(
                "upstream_error", "The MCP server asked a question Switchboard can't forward"
            )
        return result


class StdioClient(Client):
    """One child process with a minimal environment, restarted on the next use if it exits."""

    def __init__(self, settings, directory):
        super().__init__(settings)
        self.directory = Path(directory)
        self.process = None
        self.reader = None
        self.pending = {}

    def environment(self):
        command = Path(self.settings["command"][0])
        env = {key: os.environ[key] for key in ("HOME", "USER", "TMPDIR") if key in os.environ}
        env |= {"PATH": ":".join((str(command.parent), *PATHS)), "LANG": "en_US.UTF-8"}
        env |= self.settings["env"]
        for key, path in self.settings["env_files"].items():
            env[key] = read_private(Path(path))
        return env

    async def open(self):
        await self.stop()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.settings["command"],
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self.environment(),
                cwd=self.directory,
                limit=MAX_RESPONSE,
                start_new_session=True,  # npx and uvx start children; stop them together.
            )
        except (OSError, ValueError):
            raise down("could not start; check its command and secret files") from None
        self.reader = asyncio.create_task(self.read(self.process))

    async def read(self, process):
        reason = "stopped"
        try:
            while line := await process.stdout.readline():
                try:
                    message = load_json(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue  # Some servers print a banner on stdout.
                if isinstance(message, dict):
                    await self.receive(message)
        except ValueError:
            reason = "sent an answer over 2 MB"
        except OSError:
            pass
        finally:
            if self.process is process:
                self.ready = False
            self.fail_pending(reason)

    async def receive(self, message):
        if "method" in message:
            if message["method"] == "notifications/tools/list_changed":
                self.changed.set()
            elif "id" in message:
                # Offer nothing back: no sampling, no roots, no questions to the user.
                reply = (
                    {"result": {}}
                    if message["method"] == "ping"
                    else {"error": {"code": -32601, "message": "Not supported"}}
                )
                await self.write({"jsonrpc": "2.0", "id": message["id"], **reply})
            return
        key = message.get("id")
        waiter = self.pending.get(key) if type(key) is int else None
        if waiter and not waiter.done():
            waiter.set_result(message)

    def fail_pending(self, reason):
        for waiter in self.pending.values():
            if not waiter.done():
                waiter.set_exception(down(reason))

    async def write(self, message):
        import json

        if self.process is None or self.process.returncode is not None:
            raise down("stopped")
        try:
            self.process.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
            await self.process.stdin.drain()
        except (OSError, RuntimeError):
            raise down("stopped") from None

    async def notify(self, method, params=None):
        await self.write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def exchange(self, message):
        waiter = asyncio.get_running_loop().create_future()
        self.pending[message["id"]] = waiter
        try:
            await self.write(message)
            if self.reader is None or self.reader.done():
                raise down("stopped")
            return await waiter
        except asyncio.CancelledError:
            if message["method"] == "tools/call":
                with contextlib.suppress(CapabilityError):
                    await self.notify("notifications/cancelled", {"requestId": message["id"]})
            raise
        finally:
            self.pending.pop(message["id"], None)
            if waiter.done() and not waiter.cancelled():
                waiter.exception()  # Mark it read; the caller may already be gone.

    def signal(self, number):
        # The child leads its own process group, so this never reaches Switchboard itself.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.process.pid, number)

    async def stop(self):
        self.ready = False
        if self.process is not None:
            self.signal(signal.SIGTERM)
            try:
                async with asyncio.timeout(3):
                    await self.process.wait()
            except TimeoutError:
                pass
            self.signal(signal.SIGKILL)
            await self.process.wait()
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        self.process = self.reader = None

    async def close(self):
        await self.stop()


class HttpClient(Client):
    """Streamable HTTP. A credential goes only to the configured URL, never a redirect."""

    def __init__(self, settings):
        super().__init__(settings)
        self.session = None
        self.session_id = None

    async def open(self):
        self.session_id = None
        if self.session is None:
            self.session = aiohttp.ClientSession(trust_env=False)

    async def close(self):
        self.ready = False
        if self.session is not None:
            await self.session.close()
        self.session = None

    def headers(self, message):
        from ..protocol import MODERN_VERSION, request_headers

        headers = {
            **request_headers(message, MODERN_VERSION if self.modern else self.version),
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if path := self.settings["token_file"]:
            try:
                headers["Authorization"] = "Bearer " + read_private(Path(path))
            except (OSError, ValueError, UnicodeError):
                raise down("has no usable token file") from None
        return headers

    async def notify(self, method, params=None):
        await self.post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def exchange(self, message):
        return await self.post(message)

    async def post(self, message):
        if self.session is None:
            raise down("stopped")
        try:
            async with self.session.post(
                self.settings["url"],
                json=message,
                headers=self.headers(message),
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
            ) as response:
                if response.status in (401, 403):
                    raise down("refused the credential")
                if response.status == 404 and self.session_id:
                    self.ready = False  # The session expired; the next use signs in again.
                    raise down("ended the session")
                if "id" not in message:
                    return None
                if message["method"] == "initialize":
                    self.session_id = response.headers.get("Mcp-Session-Id")
                if response.content_type == "text/event-stream" and response.status == 200:
                    return await self.stream(response, message["id"])
                if response.content_type != "application/json":
                    raise down("sent an invalid answer")
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE:
                        raise down("sent an answer over 2 MB")
                envelope = load_json(body)
                if not isinstance(envelope, dict) or (
                    response.status != 200 and "error" not in envelope
                ):
                    raise down("sent an invalid answer")
                return envelope
        except (OSError, ValueError, RecursionError, aiohttp.ClientError):
            raise down() from None

    async def stream(self, response, request_id):
        """The answer to one request from a server-sent event stream."""
        buffer, size = b"", 0
        data = []
        async for chunk in response.content.iter_chunked(65536):
            size += len(chunk)
            if size > MAX_RESPONSE:
                raise down("sent an answer over 2 MB")
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in lines:
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    data.append(line[5:].removeprefix(b" "))
                elif not line and data:
                    message = load_json(b"\n".join(data))
                    data = []
                    if isinstance(message, dict) and message.get("id") == request_id:
                        if "method" not in message:
                            return message
                    elif isinstance(message, dict) and (
                        message.get("method") == "notifications/tools/list_changed"
                    ):
                        self.changed.set()
        raise down("ended without an answer")


def create(name, settings, state_dir):
    if settings["command"]:
        return StdioClient(settings, Path(state_dir) / "mcp" / name)
    return HttpClient(settings)
