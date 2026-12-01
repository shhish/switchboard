"""Owner-controlled public listener settings. No network discovery or metadata fetches."""

import re
from urllib.parse import urlsplit

from .auth import CLIENTS

REDIRECTS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "http://localhost/callback",
    "http://127.0.0.1/callback",
]
CIMD = {
    "https://claude.ai/oauth/mcp-oauth-client-metadata": {
        "client_name": "Claude",
        "redirect_uris": [REDIRECTS[0]],
    }
}


def url(value, *, loopback=False):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 2048
        or any(ord(c) <= 32 or ord(c) >= 127 for c in value)
        or "\\" in value
        or "#" in value
    ):
        raise ValueError("public URLs must be printable absolute URLs")
    parsed = urlsplit(value)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (parsed.port is not None and not 1 <= parsed.port <= 65535)
        or not (
            parsed.scheme == "https"
            or loopback
            and parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1"}
            and parsed.path == "/callback"
            and not parsed.query
        )
    ):
        raise ValueError("public URLs require HTTPS (HTTP loopback /callback is allowed)")
    return parsed


def redirects(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 32:
        raise ValueError("public.redirect_uris must contain 1-32 URLs")
    for value in values:
        url(value, loopback=True)
    if len(set(values)) != len(values):
        raise ValueError("public.redirect_uris must be unique")
    return list(values)


def allowed_redirect(value, allowlist):
    try:
        parsed = url(value, loopback=True)
    except ValueError:
        return False
    if value in allowlist:
        return True
    return parsed.scheme == "http" and parsed._replace(netloc=parsed.hostname).geturl() in allowlist


def client_name(value):
    if not isinstance(value, str):
        raise ValueError("client_name must be text")
    return " ".join("".join(c if 32 <= ord(c) < 127 else " " for c in value).split())[:64] or (
        "Remote MCP app"
    )


def settings(raw):
    if not isinstance(raw, dict) or set(raw) - {
        "enabled",
        "hostname",
        "port",
        "origins",
        "redirect_uris",
        "cimd_clients",
        "signin_card",
        "default_identity",
    }:
        raise ValueError("Invalid public configuration fields")
    result = {
        "enabled": False,
        "hostname": "",
        "port": 18801,
        "origins": ["https://claude.ai", "https://chatgpt.com"],
        "redirect_uris": list(REDIRECTS),
        "cimd_clients": {k: dict(v) for k, v in CIMD.items()},
        "signin_card": None,
        "default_identity": "remote",
        **raw,
    }
    host = result["hostname"]
    if type(result["enabled"]) is not bool:
        raise ValueError("public.enabled must be a boolean")
    if (
        not isinstance(host, str)
        or (
            host
            and (
                len(host) > 253
                or "." not in host
                or not all(
                    re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                    for label in host.split(".")
                )
            )
        )
        or result["enabled"]
        and not host
    ):
        raise ValueError("public.hostname must be a DNS hostname without scheme or port")
    result["hostname"] = host.lower()
    if type(result["port"]) is not int or not 1 <= result["port"] <= 65535:
        raise ValueError("public.port must be 1-65535")
    origins = result["origins"]
    if not isinstance(origins, list) or len(origins) > 32:
        raise ValueError("public.origins must be a list of at most 32 HTTPS origins")
    for value in origins:
        parsed = url(value)
        if parsed.path or parsed.query or value != f"https://{parsed.netloc}":
            raise ValueError("public.origins must be exact HTTPS origins without paths")
    result["redirect_uris"] = redirects(result["redirect_uris"])
    clients = result["cimd_clients"]
    if not isinstance(clients, dict) or len(clients) > 32:
        raise ValueError("public.cimd_clients must be a mapping of at most 32 entries")
    clean = {}
    for key, entry in clients.items():
        url(key)
        if not isinstance(entry, dict) or set(entry) != {"client_name", "redirect_uris"}:
            raise ValueError("public.cimd_clients entries need client_name and redirect_uris")
        uris = redirects(entry["redirect_uris"])
        if len(uris) > 4 or not all(allowed_redirect(u, result["redirect_uris"]) for u in uris):
            raise ValueError("public.cimd_clients redirects must be in public.redirect_uris (1-4)")
        clean[key] = {"client_name": client_name(entry["client_name"]), "redirect_uris": uris}
    result["cimd_clients"] = clean
    if not isinstance(result["default_identity"], str) or result["default_identity"] not in set(
        CLIENTS
    ) - {"owner"}:
        raise ValueError("public.default_identity must be a non-owner Switchboard client")
    card = result["signin_card"]
    if card is not None and (
        not isinstance(card, str)
        or not re.fullmatch(r"(?:[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+#[1-9][0-9]*", card)
    ):
        raise ValueError("public.signin_card must be a Slate repo#number or null")
    return result
