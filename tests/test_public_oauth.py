"""Public transport and OAuth security contracts. Temporary stores and fake backends only."""

# ruff: noqa: F811
import asyncio
import json
import re
import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from switchboard.ask_actions import apply_action, validate_action
from switchboard.auth import read_token
from switchboard.cli import execute, parser
from switchboard.config import Config
from switchboard.errors import CapabilityError
from switchboard.oauth import OAuth, OAuthError, challenge, doctor
from switchboard.public import Limits, create_app
from switchboard.public_config import CIMD, REDIRECTS, settings
from switchboard.runtime import application

from .conftest import change_policy
from .test_board import (  # noqa: F401
    FORMATTER,
    board_api,
    board_brief_data,
    call,
    grouped,
    issue,
    writes,
)

HOST = "mcp.example.test"
RESOURCE = f"https://{HOST}/mcp"
VERIFIER = "v" * 64
ACCEPT = "application/json, text/event-stream"


def enable(core, **kwargs):
    core.config.public = settings({"enabled": True, "hostname": HOST, **kwargs})
    core.oauth = OAuth(core)
    return core.oauth


def args(client_id, **kwargs):
    return {
        "client_id": client_id,
        "redirect_uri": REDIRECTS[0],
        "response_type": "code",
        "code_challenge_method": "S256",
        "code_challenge": challenge(VERIFIER),
        "resource": RESOURCE,
        "state": "base64+state== +",
        **kwargs,
    }


def registration(oauth):
    return oauth.register({"client_name": "Example", "redirect_uris": [REDIRECTS[0]]})["client_id"]


def approved(oauth):
    client = registration(oauth)
    row = oauth.authorize(args(client))
    grant = oauth.approve(row["id"])
    redirect = oauth.status(row["id"])["redirect_url"]
    code = parse_qs(urlsplit(redirect).query)["code"][0]
    return client, row, grant, code


def exchange(client, code):
    return {
        "grant_type": "authorization_code",
        "client_id": client,
        "resource": RESOURCE,
        "code": code,
        "code_verifier": VERIFIER,
        "redirect_uri": REDIRECTS[0],
    }


def refresh(client, token):
    return {
        "grant_type": "refresh_token",
        "client_id": client,
        "resource": RESOURCE,
        "refresh_token": token,
    }


@pytest.fixture
async def public(core):
    oauth = enable(core)
    now = [time.time()]
    oauth.clock = lambda: now[0]
    change_policy(core.config, lambda p: p["clients"]["remote"].update(scopes=["weather:read"]))
    async with TestClient(TestServer(create_app(core)), headers={"Host": HOST}) as client:
        yield core, oauth, now, client


async def test_discovery_and_boundary(public):
    core, oauth, _, client = public
    for suffix in ("", "/mcp"):
        response = await client.get("/.well-known/oauth-protected-resource" + suffix)
        assert response.status == 200
        assert await response.json() == {
            "resource": RESOURCE,
            "authorization_servers": [oauth.issuer],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        }
        response = await client.get("/.well-known/oauth-authorization-server" + suffix)
        data = await response.json()
        assert data["issuer"] == oauth.issuer
        assert data["token_endpoint_auth_methods_supported"] == ["none"]
        assert data["code_challenge_methods_supported"] == ["S256"]
        assert data["client_id_metadata_document_supported"] is True
        assert data["authorization_response_iss_parameter_supported"] is True
        assert response.headers["Cache-Control"] == "no-store"
    response = await client.post("/mcp", json={})
    assert response.status == 401
    assert response.headers["WWW-Authenticate"] == (
        f'Bearer resource_metadata="https://{HOST}/.well-known/oauth-protected-resource/mcp"'
    )
    for host in ("other.example.test", HOST + ":443", "127.0.0.1", HOST + "."):
        assert (
            await client.get("/.well-known/oauth-protected-resource", headers={"Host": host})
        ).status == 421
    assert (
        await client.get("/.well-known/oauth-protected-resource", headers={"Host": HOST.upper()})
    ).status == 200
    for origin in ("null", "https://evil.example", "https://claude.ai/"):
        assert (await client.get("/authorize", headers={"Origin": origin})).status == 403
    assert (
        await client.get(
            "/.well-known/oauth-protected-resource",
            headers={"Origin": "https://claude.ai", "X-Forwarded-Host": "evil.example"},
        )
    ).status == 200
    for key, value in (
        ("Host", HOST),
        ("Origin", "https://claude.ai"),
        ("Authorization", "Bearer invalid"),
        ("Mcp-Method", "tools/list"),
        ("CF-Connecting-IP", "127.0.0.1"),
    ):
        headers = [("Host", HOST)] if key != "Host" else []
        headers.extend([(key, value), (key, value)])
        # aiohttp's client normalizes Host; send duplicates verbatim on this fake socket.
        reader, writer = await asyncio.open_connection("127.0.0.1", client.server.port)
        wire = "GET /authorize HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
        writer.write((wire + "Connection: close\r\n\r\n").encode())
        await writer.drain()
        status = await reader.readline()
        writer.close()
        await writer.wait_closed()
        # aiohttp may reject duplicate Host at its parser, before middleware.
        assert status.split()[1] in (b"400", b"403"), (key, status)
    assert (
        await client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer " + read_token(core.config.token_dir / "remote.token")
            },
            json={},
        )
    ).status == 401


async def test_registration(public):
    _, oauth, _, client = public
    response = await client.post(
        "/register", json={"client_name": "Test\n<script>☃", "redirect_uris": [REDIRECTS[0]]}
    )
    assert response.status == 201
    registered = await response.json()
    assert registered["token_endpoint_auth_method"] == "none"
    assert "\n" not in registered["client_name"] and "☃" not in registered["client_name"]
    assert oauth.db.execute("SELECT trusted FROM oauth_clients").fetchone()[0] == 0
    assert (
        oauth.register(
            {"client_name": "x" * 100, "redirect_uris": ["http://localhost:51423/callback"]}
        )["client_name"]
        == "x" * 64
    )
    for index, extra in enumerate(
        (
            {"redirect_uris": ["https://evil.example/callback"]},
            {"redirect_uris": ["http://localhost:12/other"]},
            {"redirect_uris": ["https://localhost/callback"]},
            {"redirect_uris": [REDIRECTS[0]] * 5},
            {"redirect_uris": []},
            {"token_endpoint_auth_method": "client_secret_post"},
            {"grant_types": ["client_credentials"]},
            {"response_types": ["token"]},
            {"client_name": 123},
        )
    ):
        response = await client.post(
            "/register",
            json={"redirect_uris": [REDIRECTS[0]], **extra},
            headers={"CF-Connecting-IP": f"192.0.2.{index + 5}"},
        )
        assert response.status == 400
    # Registration cap applies independently of HTTP per-IP limits.
    while oauth.db.execute("SELECT count(*) FROM oauth_clients").fetchone()[0] < 64:
        registration(oauth)
    with pytest.raises(OAuthError) as exc:
        registration(oauth)
    assert exc.value.status == 429


async def test_cimd_is_local_only(public, monkeypatch):
    _, oauth, _, client = public
    # Any outbound metadata fetch would require an await; this resolution is local.
    canonical = next(iter(CIMD))
    assert oauth.authorize(args(canonical))["name"] == "Claude"
    response = await client.get("/authorize?" + urlencode(args("https://evil.example/metadata")))
    assert response.status == 400
    assert (await response.json())["error"] == "invalid_client"
    response = await client.get("/authorize?" + urlencode(args(canonical)))
    assert response.status == 200


@pytest.mark.parametrize(
    "change",
    [
        {"resource": None},
        {"resource": "https://evil.example/mcp"},
        {"code_challenge_method": "plain"},
        {"code_challenge": "short"},
        {"redirect_uri": "https://evil.example/callback"},
        {"scope": "ops:read"},
        {"response_type": "token"},
    ],
)
async def test_authorize_validation(public, change):
    _, oauth, _, client = public
    data = args(registration(oauth))
    for key, value in change.items():
        if value is None:
            data.pop(key)
        else:
            data[key] = value
    assert (await client.get("/authorize?" + urlencode(data))).status == 400
    assert not oauth.listing()["pending"]


async def test_full_flow_cli_policy_audit_rotation(public):
    core, oauth, now, client = public
    registered = registration(oauth)
    # A literal plus must survive the browser -> approval -> redirect round trip.
    query = urlencode(args(registered)).replace("%2B", "+")
    response = await client.get(URL("/authorize?" + query, encoded=True))
    assert response.status == 200
    page = await response.text()
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]
    assert "Approve this on your phone" in page
    request_id = re.search(r"request=([0-9a-f]{64})", page)[1]
    pairing = oauth.request(request_id)["pairing"]
    assert pairing in page and len(pairing) == 6
    assert await (await client.get("/authorize/status?request=" + request_id)).json() == {
        "status": "pending"
    }
    # Real owner CLI implementation, with a separate Core/SQLite connection.
    result = await execute(
        parser().parse_args(["signins", "approve", pairing, "--as", "remote"]), core.config
    )
    assert result["identity"] == "remote"
    assert (
        oauth.db.execute("SELECT trusted FROM oauth_clients WHERE id=?", (registered,)).fetchone()[
            0
        ]
        == 1
    )
    response = await client.get("/authorize/status?request=" + request_id)
    callback = (await response.json())["redirect_url"]
    params = parse_qs(urlsplit(callback).query)
    assert params["state"] == [
        "base64+state==++"
    ]  # raw '+' (including form-style spaces) preserved
    assert params["iss"] == [oauth.issuer]
    code = params["code"][0]
    response = await client.post("/token", data=exchange(registered, code))
    assert response.status == 200
    tokens = await response.json()
    assert tokens["iss"] == oauth.issuer
    assert len(tokens["access_token"]) >= 43
    assert (await client.post("/token", data=exchange(registered, code))).status == 400
    headers = {"Authorization": "Bearer " + tokens["access_token"], "Accept": ACCEPT}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = await client.post("/mcp", json=message, headers=headers)
    assert response.status == 200
    names = {t["name"] for t in (await response.json())["result"]["tools"]}
    assert "weather_now" in names
    assert "home_set" not in names and "ops_health" not in names
    denied = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "ops_health", "arguments": {"_oauth_grant": "forged"}},
    }
    await client.post("/mcp", json=denied, headers=headers)
    records = core.audit.tail(100)
    record = next(r for r in records if r["client"] == "remote")
    assert record["args"]["_oauth_grant"] == result["id"]
    logged = json.dumps(records) + (core.config.log_dir / "audit.jsonl").read_text()
    assert tokens["access_token"] not in logged and tokens["refresh_token"] not in logged
    for value in tokens["access_token"], tokens["refresh_token"], code:
        assert value not in " ".join(
            str(tuple(r)) for r in oauth.db.execute("SELECT * FROM oauth_tokens")
        )
    for method in (client.get, client.delete):
        assert (await method("/mcp", headers=headers)).status == 405
    now[0] += 901
    assert (await client.post("/mcp", json=message, headers=headers)).status == 401
    response = await client.post("/token", data=refresh(registered, tokens["refresh_token"]))
    newer = await response.json()
    assert response.status == 200 and newer["refresh_token"] != tokens["refresh_token"]
    retry = await client.post("/token", data=refresh(registered, tokens["refresh_token"]))
    assert await retry.json() == newer
    now[0] += 61
    assert (
        await client.post("/token", data=refresh(registered, tokens["refresh_token"]))
    ).status == 400
    assert oauth.authenticate("Bearer " + newer["access_token"]) is None
    assert (
        await client.post("/token", data=refresh(registered, newer["refresh_token"]))
    ).status == 400


async def test_token_binding_and_expiry(public):
    _, oauth, now, _ = public
    client, _, grant, code = approved(oauth)
    for change in (
        {"resource": "wrong"},
        {"resource": None},
        {"redirect_uri": "wrong"},
        {"client_id": "wrong"},
        {"code_verifier": "a" * 64},
        {"code_verifier": "short"},
    ):
        data = {**exchange(client, code), **change}
        with pytest.raises(OAuthError):
            oauth.token(data)
    tokens = oauth.token(exchange(client, code))
    for data in (
        {**refresh(client, tokens["refresh_token"]), "client_id": "wrong"},
        {**refresh(client, tokens["refresh_token"]), "resource": "wrong"},
    ):
        with pytest.raises(OAuthError):
            oauth.token(data)
    oauth.revoke(grant["id"])
    assert oauth.authenticate("Bearer " + tokens["access_token"]) is None
    with pytest.raises(OAuthError):
        oauth.token(refresh(client, tokens["refresh_token"]))
    client, _, _, code = approved(oauth)
    now[0] += 121
    with pytest.raises(OAuthError):
        oauth.token(exchange(client, code))


async def test_pending_deny_expiry_and_caps(public):
    _, oauth, now, client = public
    registered = registration(oauth)
    row = oauth.authorize(args(registered))
    oauth.deny(row["id"])
    assert oauth.status(row["id"]) == {"status": "denied"}
    with pytest.raises(OAuthError):
        oauth.approve(row["id"])
    expired = oauth.authorize(args(registered))
    now[0] += 301
    assert await (await client.get("/authorize/status?request=" + expired["id"])).json() == {
        "status": "expired"
    }
    with pytest.raises(OAuthError):
        oauth.approve(expired["id"])
    oauth.authorize(args(registered))
    oauth.authorize(args(registered))
    with pytest.raises(OAuthError) as exc:
        oauth.authorize(args(registered))
    assert exc.value.status == 429
    cid = registration(oauth)
    oauth.authorize(args(cid))
    oauth.authorize(args(cid))
    assert len(oauth.listing()["pending"]) == 4
    with pytest.raises(OAuthError) as exc:
        oauth.authorize(args(registration(oauth)))
    assert exc.value.status == 429


async def test_unapproved_registrations_age_out(public):
    _, oauth, now, _ = public
    stale = [registration(oauth) for _ in range(64)]
    with pytest.raises(OAuthError) as exc:
        registration(oauth)
    assert exc.value.status == 429
    oauth.authorize(args(stale[0]))  # A client with a live request is kept.
    now[0] += 3601
    fresh = registration(oauth)
    assert oauth.client(fresh)
    with pytest.raises(OAuthError):
        oauth.client(stale[1])


async def test_signin_action_and_phone_denial(board_api):
    core = board_api[0]
    oauth = enable(core, signin_card="project#1")
    change_policy(
        core.config,
        lambda p: p["clients"]["cortex"]["scopes"].extend(["board:read", "board:answer"]),
    )
    row = oauth.authorize(args(registration(oauth)))
    action = {"type": "approve_signin", "request": row["id"], "identity": "remote"}
    with pytest.raises(CapabilityError):
        await core.board.ask(
            "codex", {"card": "project#1", "kind": "confirm", "prompt": "fake", "action": action}
        )
    await oauth.ask(row)
    stored = oauth.request(row["id"])
    ask = core.board.ask_row(stored["ask_id"])
    spec = json.loads(ask["spec"])
    assert spec["prompt"] == f"Allow the sign-in with code {row['pairing']}?"
    for value in (row["pairing"], "Example", "claude.ai", "remote"):
        assert value in spec["action"]["summary"]
    result = await core.call(
        "cortex", "board_answer", {"ask_id": ask["ask_id"], "answer": {"choice": ["yes"]}}
    )
    assert result["status"] == "ok", result
    assert oauth.request(row["id"])["status"] == "approved"
    # Replaying or editing the action cannot approve a second grant.
    assert (await apply_action(core, ask["ask_id"], spec["action"]))["result"] == "failed"
    row = oauth.authorize(args(registration(oauth)))
    await oauth.ask(row)
    ask_id = oauth.request(row["id"])["ask_id"]
    result = await core.call(
        "cortex", "board_answer", {"ask_id": ask_id, "answer": {"choice": ["no"]}}
    )
    assert result["status"] == "ok", result
    assert oauth.status(row["id"]) == {"status": "denied"}


@pytest.mark.parametrize("choice,status", [("yes", "approved"), ("no", "denied")])
@pytest.mark.parametrize("column", ["Done", "Needs you"])
async def test_signin_borrows_a_finished_card(board_api, column, choice, status):
    core, state = board_api[0], board_api[1]
    oauth = enable(core, signin_card="project#1")
    change_policy(
        core.config,
        lambda p: p["clients"]["cortex"]["scopes"].extend(["board:read", "board:answer"]),
    )
    state["issues"][1]["state"] = "closed"
    state["members"][1001] = column
    row = oauth.authorize(args(registration(oauth)))
    await oauth.ask(row)
    row = oauth.request(row["id"])
    assert row["status"] == "pending"
    assert (state["issues"][1]["state"], state["members"][1001]) == ("open", "Needs you")
    result = await core.call(
        "cortex", "board_answer", {"ask_id": row["ask_id"], "answer": {"choice": [choice]}}
    )
    assert result["status"] == "ok", result
    assert oauth.request(row["id"])["status"] == status
    assert (state["issues"][1]["state"], state["members"][1001]) == ("closed", "Done")


async def test_expired_signin_questions_close_and_never_fill_the_card(board_api):
    core, state = board_api[0], board_api[1]
    oauth = enable(core, signin_card="project#1")
    now = [time.time()]
    oauth.clock = lambda: now[0]
    column = state["members"].get(1001)
    asks = []
    for _ in range(7):  # Two more than a card's open questions.
        row = oauth.authorize(args(registration(oauth)))
        await oauth.ask(row)
        asks.append(oauth.request(row["id"])["ask_id"])
        now[0] += 301
    assert [core.board.ask_row(a)["state"] for a in asks] == ["withdrawn"] * 6 + ["open"]
    await core.board.prune_signin_asks()
    assert core.board.ask_row(asks[-1])["state"] == "withdrawn"
    assert state["members"].get(1001) == column
    live = oauth.authorize(args(registration(oauth)))
    await oauth.ask(live)
    await core.board.prune_signin_asks()
    live = oauth.request(live["id"])
    assert live["status"] == "pending"
    assert core.board.ask_row(live["ask_id"])["state"] == "open"
    now[0] += 90000  # The request row itself is deleted after a day.
    await core.board.prune_signin_asks()
    assert core.board.ask_row(live["ask_id"])["state"] == "withdrawn"
    assert not oauth.listing()["grants"]


async def test_action_expiry_and_withdrawal(board_api):
    core = board_api[0]
    oauth = enable(core, signin_card="project#1")
    now = [time.time()]
    oauth.clock = lambda: now[0]
    row = oauth.authorize(args(registration(oauth)))
    await oauth.ask(row)
    ask_id = oauth.request(row["id"])["ask_id"]
    action = json.loads(core.board.ask_row(ask_id)["spec"])["action"]
    now[0] += 301
    assert (await apply_action(core, ask_id, action))["result"] == "failed"
    assert not oauth.listing()["grants"]
    row = oauth.authorize(args(registration(oauth)))
    await oauth.ask(row)
    ask_id = oauth.request(row["id"])["ask_id"]
    await core.board.ask_withdraw("public-signin", {"ask_id": ask_id})
    assert oauth.status(row["id"]) == {"status": "denied"}
    with pytest.raises(CapabilityError):
        validate_action(
            core, {"type": "approve_signin", "request": "missing", "identity": "remote"}
        )


async def test_cli_owner_only_and_missing_policy(public):
    core, oauth, _, _ = public
    row = oauth.authorize(args(registration(oauth)))
    for client in ("remote", "codex"):
        with pytest.raises(CapabilityError):
            await execute(
                parser().parse_args(["--client", client, "signins", "approve", row["id"]]),
                core.config,
            )
    result = await execute(parser().parse_args(["signins", "list"]), core.config)
    assert result["pending"][0]["pairing"] == row["pairing"]
    change_policy(core.config, lambda p: p["clients"].pop("remote"))
    with pytest.raises(CapabilityError):
        oauth.approve(row["id"])
    assert not oauth.db.in_transaction
    assert not oauth.listing()["grants"]


async def test_restart_retries_fail_closed(public):
    core, oauth, now, _ = public
    client, row, _, code = approved(oauth)
    restarted = OAuth(core, clock=lambda: now[0])
    assert restarted.status(row["id"]) == {"status": "expired"}
    tokens = restarted.token(exchange(client, code))
    new = restarted.token(refresh(client, tokens["refresh_token"]))
    again = OAuth(core, clock=lambda: now[0])
    with pytest.raises(OAuthError):
        again.token(refresh(client, tokens["refresh_token"]))
    assert again.authenticate("Bearer " + new["access_token"])
    now[0] += 61
    with pytest.raises(OAuthError):
        again.token(refresh(client, tokens["refresh_token"]))
    assert again.authenticate("Bearer " + new["access_token"]) is None


async def test_mcp_transport_checks(public):
    _, oauth, _, client = public
    cid, _, _, code = approved(oauth)
    token = oauth.token(exchange(cid, code))["access_token"]
    headers = {"Authorization": "Bearer " + token, "Accept": ACCEPT}
    assert (
        await client.post("/mcp", json={}, headers={**headers, "Accept": "application/json"})
    ).status == 406
    assert (await client.post("/mcp", data="{}", headers=headers)).status == 415
    assert (
        await client.post(
            "/mcp", data='{"id":1,"id":2}', headers={**headers, "Content-Type": "application/json"}
        )
    ).status == 400
    assert (
        await client.post(
            "/mcp", data="x" * 66000, headers={**headers, "Content-Type": "application/json"}
        )
    ).status == 413
    assert (
        await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**headers, "Mcp-Method": "tools/call"},
        )
    ).status == 400


async def test_rate_limits_and_doctor(public, monkeypatch):
    core, oauth, _, client = public
    assert doctor(core.config, oauth.db)["pending"] == 0
    cid, _, grant, code = approved(oauth)
    tokens = oauth.token(exchange(cid, code))
    assert doctor(core.config, oauth.db)["active_grants"] == 1
    oauth.revoke(grant["id"])
    assert doctor(core.config, oauth.db)["active_grants"] == 0
    limit = Limits()
    assert all(limit.take("g", 600) for _ in range(600))
    assert not limit.take("g", 600)
    for _ in range(8):
        assert (
            await client.post("/register", json={"redirect_uris": [REDIRECTS[0]]})
        ).status == 201
    assert (await client.post("/register", json={"redirect_uris": [REDIRECTS[0]]})).status == 429
    # No networking: exercise the HTTP rate-limit branch by controlling the limiter.
    monkeypatch.setattr(Limits, "take", lambda *a: False)
    assert (await client.get("/.well-known/oauth-protected-resource")).status == 429
    assert (
        await client.post("/mcp", headers={"Authorization": "Bearer " + tokens["access_token"]})
    ).status == 429


async def test_disabled_default_and_composition(core, monkeypatch):
    assert core.config.public["enabled"] is False
    assert core.oauth is None
    assert doctor(core.config, None)["status"] == "disabled"
    assert len(application(core).cleanup_ctx) == 1
    with pytest.raises(ValueError, match="disabled"):
        create_app(core)
    enable(core)
    app = application(core)
    assert len(app.cleanup_ctx) == 2
    # Run only the public listener context with a fake runner/site: no service binding.
    runner = AsyncMock()
    site = AsyncMock()
    monkeypatch.setattr("switchboard.runtime.web.AppRunner", lambda *a, **k: runner)
    bound = []

    def fake_site(r, host, port):
        bound.append((host, port))
        return site

    monkeypatch.setattr("switchboard.runtime.web.TCPSite", fake_site)
    lifecycle = app.cleanup_ctx[-1](app)
    await anext(lifecycle)
    assert bound == [("127.0.0.1", 18801)]
    await lifecycle.aclose()
    runner.cleanup.assert_awaited_once()


@pytest.mark.parametrize(
    "raw",
    [
        {"enabled": "true"},
        {"enabled": True},
        {"hostname": "https://example.test"},
        {"hostname": "example.test:443"},
        {"hostname": "example.test."},
        {"port": 0},
        {"port": True},
        {"origins": ["*"]},
        {"origins": ["https://claude.ai/"]},
        {"redirect_uris": ["http://evil.example/callback"]},
        {"cimd_clients": {"http://example.test/id": CIMD[next(iter(CIMD))]}},
        {"signin_card": "bad"},
        {"default_identity": "owner"},
        {"default_identity": []},
        {"unknown": True},
    ],
)
def test_config_rejections(raw):
    with pytest.raises(ValueError):
        settings(raw)


def test_config_loading(config):
    path = config.config_dir / "config.yaml"
    path.write_text("public:\n  enabled: true\n  hostname: mcp.example.test\n")
    loaded = Config.load()
    assert loaded.public["enabled"] and loaded.public["port"] == 18801
    path.write_text("public:\n  enabled: true\n  hostname: mcp.example.test\n  port: 18800\n")
    with pytest.raises(ValueError, match="differ"):
        Config.load()


async def test_concurrent_grant_limit(public, monkeypatch):
    _, oauth, _, client = public
    cid, _, _, code = approved(oauth)
    tokens = oauth.token(exchange(cid, code))
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    ready, release = asyncio.Event(), asyncio.Event()
    inflight = 0

    async def slow_mcp(*_):
        nonlocal inflight
        from aiohttp import web

        inflight += 1
        if inflight == 32:
            ready.set()
        await release.wait()
        return web.Response(status=202)

    monkeypatch.setattr("switchboard.public.mcp_response", slow_mcp)
    pending = [
        asyncio.create_task(client.post("/mcp", json={}, headers=headers)) for _ in range(32)
    ]
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert (await client.post("/mcp", json={}, headers=headers)).status == 429
    finally:
        release.set()
        results = await asyncio.gather(*pending)
        assert all(r.status == 202 for r in results)
    # A completed call releases the slot.
    assert (await client.post("/mcp", json={}, headers=headers)).status == 202


async def test_oauth_parser_and_html_escaping(public):
    _, oauth, _, client = public
    cid = oauth.register(
        {"client_name": '<script>alert("x")</script>', "redirect_uris": [REDIRECTS[0]]}
    )["client_id"]
    response = await client.get("/authorize?" + urlencode(args(cid, state="a+b %2B")))
    page = await response.text()
    assert "<h1>&lt;script&gt;" in page
    assert "<script>alert(" not in page
    row = oauth.listing()["pending"][0]
    oauth.approve(row["id"])
    callback = oauth.status(row["id"])["redirect_url"]
    assert parse_qs(urlsplit(callback).query)["state"] == ["a+b+%2B"]
    assert oauth.status(row["id"])["redirect_url"] == callback
    assert (
        await client.get("/authorize?" + urlencode(args(cid)) + "&resource=duplicate")
    ).status == 400
    for raw in (
        "grant_type=refresh_token&grant_type=authorization_code",
        "x=%ff",
        "missing_equals",
    ):
        response = await client.post(
            "/token", data=raw, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        assert response.status == 400
        assert response.headers["Cache-Control"] == "no-store"
    assert (
        await client.post(
            "/register",
            data='{"redirect_uris":[],"redirect_uris":[]} ',
            headers={"Content-Type": "application/json"},
        )
    ).status == 400


async def test_audit_large_arguments_keep_server_grant(public):
    core, oauth, _, client = public
    cid, _, grant, code = approved(oauth)
    tokens = oauth.token(exchange(cid, code))
    headers = {"Authorization": "Bearer " + tokens["access_token"], "Accept": ACCEPT}
    arguments = {str(i): {str(j): j for j in range(50)} for i in range(50)}
    arguments["_oauth_grant"] = "forged"
    await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "ops_health", "arguments": arguments},
        },
    )
    row = next(r for r in reversed(core.audit.tail(10)) if r["client"] == "remote")
    assert row["args"]["_oauth_grant"] == grant["id"]
    assert row["args"]["oversize"] > 8192


async def test_owner_deny_revoke_and_approval_single_use(public):
    core, oauth, _, _ = public
    row = oauth.authorize(args(registration(oauth)))
    await execute(parser().parse_args(["signins", "deny", row["id"]]), core.config)
    assert oauth.status(row["id"])["status"] == "denied"
    cid, _, grant, code = approved(oauth)
    tokens = oauth.token(exchange(cid, code))
    await execute(parser().parse_args(["signins", "revoke", grant["id"]]), core.config)
    assert oauth.authenticate("Bearer " + tokens["access_token"]) is None
    assert oauth.listing()["grants"][0]["revoked"] == 1
    request = oauth.authorize(args(registration(oauth)))
    other_connection = OAuth(core)
    oauth.approve(request["id"])
    with pytest.raises(OAuthError):
        other_connection.approve(request["id"])
    assert len(oauth.db.execute("SELECT * FROM oauth_grants WHERE revoked=0").fetchall()) == 1


async def test_ancestor_refresh_reuse_after_original_expiry(public):
    _, oauth, now, _ = public
    cid, _, grant, code = approved(oauth)
    tokens = oauth.token(exchange(cid, code))
    now[0] += 29 * 86400
    current = oauth.token(refresh(cid, tokens["refresh_token"]))
    now[0] += 2 * 86400
    assert oauth.grant(grant["id"])
    with pytest.raises(OAuthError):
        oauth.token(refresh(cid, tokens["refresh_token"]))
    assert oauth.grant(grant["id"]) is None
    assert oauth.authenticate("Bearer " + current["access_token"]) is None
