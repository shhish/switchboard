"""OAuth-only HTTPS front door behind an owner-operated loopback tunnel."""

import html
import ipaddress
import re
import secrets
from collections import OrderedDict, deque
from time import monotonic
from urllib.parse import unquote, urlsplit

from aiohttp import web

from .errors import CapabilityError
from .execution import PUBLIC_GRANT
from .http_mcp import mcp_response
from .oauth import SCOPES, OAuthError
from .server import CLIENT_KEY
from .wire import MAX_REQUEST, load_json


class Limits:
    """Bounded buckets: new keys fail closed at capacity; stale keys age out."""

    def __init__(self):
        self.buckets = OrderedDict()
        self.inflight = {}

    def take(self, key, maximum):
        now = monotonic()
        while self.buckets and next(iter(self.buckets.values()))[-1] <= now - 60:
            self.buckets.popitem(last=False)
        bucket = self.buckets.get(key)
        if bucket is None:
            if len(self.buckets) >= 4096:
                return False
            bucket = self.buckets[key] = deque()
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= maximum:
            return False
        bucket.append(now)
        self.buckets.move_to_end(key)
        return True


def parameters(raw, *, query=False):
    """Reject duplicate fields; query '+' is literal, form '+' is a space.

    Hosted clients have sent bare base64 '+' in state. Preserve it as well as
    properly percent-encoded plus; never decode state a second time.
    """
    result = {}
    for pair in raw.split("&"):
        if not pair:
            continue
        key, sep, value = pair.partition("=")
        if not sep:
            raise OAuthError()
        if not query:
            key, value = key.replace("+", " "), value.replace("+", " ")
        try:
            key, value = unquote(key, errors="strict"), unquote(value, errors="strict")
        except UnicodeError:
            raise OAuthError() from None
        if key in result:
            raise OAuthError()
        result[key] = value
    return result


def create_app(core):
    if not core.config.public["enabled"] or core.oauth is None:
        raise ValueError("Public listener is disabled")
    oauth = core.oauth
    limits = Limits()
    hostname = core.config.public["hostname"]

    def failure(code, status, **kwargs):
        return web.json_response({"error": code}, status=status, **kwargs)

    @web.middleware
    async def boundary(request, handler):
        # Never trust forwarding headers for authority, issuer or authorization.
        guarded = (
            "Host",
            "Origin",
            "Authorization",
            "MCP-Protocol-Version",
            "Mcp-Method",
            "Mcp-Name",
            "Content-Type",
            "CF-Connecting-IP",
        )
        if any(len(request.headers.getall(k, [])) > 1 for k in guarded):
            return failure("forbidden", 403)
        if request.headers.get("Host", "").lower() != hostname:
            return failure("misdirected_request", 421)
        origin = request.headers.get("Origin")
        if origin is not None and origin not in core.config.public["origins"]:
            return failure("forbidden", 403)
        try:
            if request.remote is None or not ipaddress.ip_address(request.remote).is_loopback:
                return failure("forbidden", 403)
        except ValueError:
            return failure("forbidden", 403)
        try:
            if request.path == "/mcp":
                grant = oauth.authenticate(request.headers.get("Authorization", ""))
                if not grant:
                    # Bound failed bearer attempts just like discovery/authorization traffic.
                    if not unauthenticated_limit(request):
                        return failure("temporarily_unavailable", 429)
                    return failure(
                        "invalid_token",
                        401,
                        headers={
                            "WWW-Authenticate": (
                                f'Bearer resource_metadata="{oauth.issuer}'
                                '/.well-known/oauth-protected-resource/mcp"'
                            )
                        },
                    )
                key = grant["id"]
                if not limits.take("grant:" + key, 600) or limits.inflight.get(key, 0) >= 32:
                    return failure("temporarily_unavailable", 429)
                request[CLIENT_KEY] = grant["identity"]
                limits.inflight[key] = limits.inflight.get(key, 0) + 1
                context = PUBLIC_GRANT.set(key)
                try:
                    return await handler(request)
                finally:
                    PUBLIC_GRANT.reset(context)
                    limits.inflight[key] -= 1
                    if not limits.inflight[key]:
                        del limits.inflight[key]
            if not unauthenticated_limit(request):
                return failure("temporarily_unavailable", 429)
            return await handler(request)
        except OAuthError as exc:
            return failure(exc.code, exc.status)
        except CapabilityError:
            return failure("access_denied", 403)

    def unauthenticated_limit(request):
        candidate = request.headers.get("CF-Connecting-IP", request.remote)
        try:
            peer = str(ipaddress.ip_address(candidate))
        except ValueError:
            peer = request.remote
        return (
            limits.take("global", 1200)
            and limits.take("ip:" + peer, 120)
            and (request.path != "/register" or limits.take("register:" + peer, 8))
        )

    @web.middleware
    async def no_cache(request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            }
        )
        if isinstance(response, web.HTTPException):
            raise response
        return response

    app = web.Application(middlewares=[no_cache, boundary], client_max_size=MAX_REQUEST)

    async def resource(_):
        return web.json_response(
            {
                "resource": oauth.resource,
                "authorization_servers": [oauth.issuer],
                "scopes_supported": SCOPES,
                "bearer_methods_supported": ["header"],
            }
        )

    async def discovery(_):
        return web.json_response(
            {
                "issuer": oauth.issuer,
                "authorization_endpoint": oauth.issuer + "/authorize",
                "token_endpoint": oauth.issuer + "/token",
                "registration_endpoint": oauth.issuer + "/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": SCOPES,
                "client_id_metadata_document_supported": True,
                "authorization_response_iss_parameter_supported": True,
            }
        )

    async def register(request):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = load_json(await request.read())
        except (ValueError, UnicodeError, RecursionError):
            raise OAuthError() from None
        return web.json_response(oauth.register(data), status=201)

    async def authorize(request):
        row = oauth.authorize(parameters(request.rel_url.raw_query_string, query=True))
        await oauth.ask(row)
        nonce = secrets.token_urlsafe(24)
        prompt = (
            f"<h1>{html.escape(row['name'])}</h1>"
            f"<p>Redirect: {html.escape(urlsplit(row['redirect']).hostname)}</p>"
            f"<h2>{row['pairing']}</h2>"
            "<p>Approve this on your phone — check the code matches.</p>"
            '<p id="status" role="status">Waiting for approval</p>'
        )
        # A nonce permits only this poller; default-src stays none. No external assets.
        script = """<script nonce="NONCE">
const poll = async () => {
  try {
    const r = await fetch('/authorize/status?request=REQUEST', {cache:'no-store'});
    if (!r.ok) throw new Error();
    const s = await r.json();
    if (s.status === 'approved') { window.location.replace(s.redirect_url); return; }
    if (s.status !== 'pending') {
      document.getElementById('status').textContent = s.status; return;
    }
  } catch { document.getElementById('status').textContent = 'Waiting for connection'; }
  setTimeout(poll, 2000);
}; poll();
</script>""".replace("NONCE", nonce).replace("REQUEST", row["id"])
        return web.Response(
            content_type="text/html",
            text=(
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width">'
                "<title>Switchboard sign-in</title>"
                "<style>body{font:1.1rem system-ui;max-width:34rem;margin:10vh auto;padding:1rem;"
                "color-scheme:light dark}h2{font-size:3rem;letter-spacing:.25em}</style>"
                "<main>" + prompt + "</main>" + script + "</html>"
            ),
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    f"script-src 'nonce-{nonce}'; connect-src 'self'; "
                    "frame-ancestors 'none'; base-uri 'none'"
                )
            },
        )

    async def status(request):
        args = parameters(request.rel_url.raw_query_string, query=True)
        if set(args) != {"request"} or not re.fullmatch(r"[0-9a-f]{64}", args["request"]):
            raise OAuthError()
        return web.json_response(oauth.status(args["request"]))

    async def token(request):
        if request.content_type != "application/x-www-form-urlencoded":
            raise web.HTTPUnsupportedMediaType()
        try:
            args = parameters((await request.read()).decode("utf-8"))
        except UnicodeError:
            raise OAuthError() from None
        if set(args) - {
            "grant_type",
            "client_id",
            "code",
            "redirect_uri",
            "resource",
            "code_verifier",
            "refresh_token",
        }:
            raise OAuthError()
        return web.json_response(oauth.token(args))

    async def mcp(request):
        return await mcp_response(core, request, request[CLIENT_KEY])

    for suffix in ("", "/mcp"):
        app.router.add_get("/.well-known/oauth-protected-resource" + suffix, resource)
        app.router.add_get("/.well-known/oauth-authorization-server" + suffix, discovery)
    app.router.add_post("/register", register)
    app.router.add_get("/authorize", authorize)
    app.router.add_get("/authorize/status", status)
    app.router.add_post("/token", token)
    app.router.add_post("/mcp", mcp)
    return app
