"""Validation of `mcp_servers`. Loaded by every stdio bridge, so it imports nothing heavy."""

import os
import re
from urllib.parse import urlsplit

from .auth import loopback_host
from .secretscan import PATTERNS, looks_secret

MAX_SERVERS = 20
MAX_TIMEOUT_S = 50  # MCP clients drop a call after about a minute.
FIELDS = {"command", "url", "token_file", "env", "env_files", "about", "timeout_s", "enabled"}


def credential(text):
    """True for a pasted key. A long file path is not one, so its parts are judged apart."""
    return bool(PATTERNS.search(text)) or any(looks_secret(part) for part in text.split("/"))


def settings(value):
    """Validate `mcp_servers`. Secrets are file paths; a pasted credential is refused."""
    if not isinstance(value, dict) or len(value) > MAX_SERVERS:
        raise ValueError(f"mcp_servers must map at most {MAX_SERVERS} names to settings")
    return {name: server_settings(name, entry) for name, entry in value.items()}


def server_settings(name, entry):
    def bad(why):
        # The name is checked first, so it is safe to repeat.
        raise ValueError(f"mcp_servers.{name}: {why}")

    if not isinstance(name, str) or not re.fullmatch(r"[a-z]{2,20}", name):
        raise ValueError("mcp_servers names must be 2 to 20 lowercase letters")
    if not isinstance(entry, dict) or set(entry) - FIELDS:
        bad(f"allowed fields are {', '.join(sorted(FIELDS))}")
    if ("command" in entry) == ("url" in entry):
        bad("set either command or url")
    command, url = entry.get("command"), entry.get("url")
    if command is not None:
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part and "\x00" not in part for part in command)
        ):
            bad("command must be a list of strings")
        command = [os.path.expanduser(command[0]), *command[1:]]
        if not os.path.isabs(command[0]):
            bad("command must start with an absolute path")
        if any(credential(part) for part in command):
            bad("put credentials in a file and name it in env_files")
        if "token_file" in entry:
            bad("token_file is for url servers; use env_files")
    else:
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (
            parsed is None
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not (
                parsed.scheme == "https"
                or (parsed.scheme == "http" and loopback_host(parsed.netloc))
            )
        ):
            bad("url must be https, or http on a loopback IP, without credentials or a query")
        if "env" in entry or "env_files" in entry:
            bad("env is for command servers; use token_file")
    env, env_files = entry.get("env", {}), entry.get("env_files", {})
    for mapping in (env, env_files):
        if not isinstance(mapping, dict) or not all(
            isinstance(k, str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
            and isinstance(v, str)
            and v.strip()
            and "\x00" not in v
            for k, v in mapping.items()
        ):
            bad("env and env_files must map variable names to strings")
    if any(credential(v) for v in env.values()):
        bad("put credentials in a file and name it in env_files")
    token_file = entry.get("token_file")
    if token_file is not None and (not isinstance(token_file, str) or not token_file.strip()):
        bad("token_file must be a path")
    about = entry.get("about", f"tools from the {name} MCP server")
    if not isinstance(about, str) or not about.strip():
        bad("about must be text")
    timeout_s = entry.get("timeout_s", 30)
    if type(timeout_s) is not int or not 1 <= timeout_s <= MAX_TIMEOUT_S:
        bad(f"timeout_s must be 1 to {MAX_TIMEOUT_S}")
    enabled = entry.get("enabled", True)
    if type(enabled) is not bool:
        bad("enabled must be true or false")
    return {
        "command": command,
        "url": url,
        "token_file": os.path.expanduser(token_file) if token_file else None,
        "env": dict(env),
        "env_files": {key: os.path.expanduser(path) for key, path in env_files.items()},
        "about": " ".join(about.split())[:100],
        "timeout_s": timeout_s,
        "enabled": enabled,
    }
