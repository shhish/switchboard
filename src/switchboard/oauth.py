"""Phone-approved OAuth grants. Synchronous transactions contain no awaits or network IO.

Only token hashes reach SQLite. Raw code/refresh retry replies live briefly in memory;
restarts invalidate those retry replies rather than persisting bearer credentials.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

from .auth import valid_client
from .public_config import allowed_redirect, client_name

SCOPES = ["mcp"]
ACCESS_TTL = 900
REFRESH_TTL = 30 * 86400
# Each pending sign-in becomes a phone question, and a Slate card holds five open asks.
MAX_PENDING = 4
MAX_PENDING_PER_CLIENT = 2
MAX_CLIENTS = 64
# Registrations nobody approved are dropped after an hour, so flooding /register
# delays new sign-ins at most that long instead of blocking them for good.
UNTRUSTED_CLIENT_TTL = 3600


class OAuthError(Exception):
    def __init__(self, code="invalid_request", status=400):
        self.code, self.status = code, status


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def challenge(value):
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).rstrip(b"=").decode()


class OAuth:
    def __init__(self, core, clock=time.time):
        self.core, self.db, self.clock = core, core.storage.db, clock
        self.config = core.config.public
        self.issuer = "https://" + self.config["hostname"]
        self.resource = self.issuer + "/mcp"
        self.codes, self.replies = {}, {}
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS oauth_clients (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, redirects TEXT NOT NULL,
                trusted INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_requests (
                id TEXT PRIMARY KEY, pairing TEXT NOT NULL, client_id TEXT NOT NULL,
                name TEXT NOT NULL, redirect TEXT NOT NULL, state TEXT, challenge TEXT NOT NULL,
                scope TEXT NOT NULL, resource TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, identity TEXT NOT NULL,
                grant_id TEXT, code_hash TEXT, code_expires REAL, code_used INTEGER DEFAULT 0,
                ask_id TEXT
            );
            CREATE TABLE IF NOT EXISTS oauth_grants (
                id TEXT PRIMARY KEY, client_id TEXT NOT NULL, name TEXT NOT NULL,
                identity TEXT NOT NULL, resource TEXT NOT NULL, scope TEXT NOT NULL,
                created REAL NOT NULL, last_used REAL, revoked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS oauth_tokens (
                hash TEXT PRIMARY KEY, kind TEXT NOT NULL, grant_id TEXT NOT NULL,
                expires REAL NOT NULL, rotated REAL
            );
            CREATE INDEX IF NOT EXISTS oauth_token_grant ON oauth_tokens(grant_id);
        """)

    def audit(self, outcome, record=None):
        self.core.audit.append(
            client="owner",
            capability="oauth.signin",
            decision="allowed",
            outcome=outcome,
            args=record,
        )

    def prune(self):
        now = self.clock()
        # Keep rotated refresh tombstones for as long as the grant has live tokens.
        # A sliding renewal may outlive an ancestor's original expiry.
        with self.db:
            self.db.execute(
                "UPDATE oauth_requests SET status='expired' WHERE status='pending' AND expires<=?",
                (now,),
            )
            self.db.execute("DELETE FROM oauth_tokens WHERE expires<=? AND rotated IS NULL", (now,))
            self.db.execute(
                "DELETE FROM oauth_tokens WHERE rotated IS NOT NULL AND grant_id NOT IN "
                "(SELECT grant_id FROM oauth_tokens WHERE rotated IS NULL AND expires>?)",
                (now,),
            )
            self.db.execute("DELETE FROM oauth_requests WHERE expires<?", (now - 86400,))
            self.db.execute(
                "DELETE FROM oauth_clients WHERE trusted=0 AND created<? AND id NOT IN "
                "(SELECT client_id FROM oauth_requests WHERE status IN ('pending','approved'))",
                (now - UNTRUSTED_CLIENT_TTL,),
            )
        self.codes = {k: v for k, v in self.codes.items() if v[0] > now}
        self.replies = {k: v for k, v in self.replies.items() if v[0] > now}

    def register(self, data):
        if not isinstance(data, dict) or set(data) - {
            "client_name",
            "redirect_uris",
            "token_endpoint_auth_method",
            "grant_types",
            "response_types",
        }:
            raise OAuthError("invalid_client_metadata")
        uris = data.get("redirect_uris")
        if (
            data.get("token_endpoint_auth_method", "none") != "none"
            or data.get("grant_types", ["authorization_code", "refresh_token"])
            != ["authorization_code", "refresh_token"]
            or data.get("response_types", ["code"]) != ["code"]
            or not isinstance(uris, list)
            or not 1 <= len(uris) <= 4
            or not all(allowed_redirect(u, self.config["redirect_uris"]) for u in uris)
            or len(set(uris)) != len(uris)
        ):
            raise OAuthError("invalid_client_metadata")
        try:
            name = client_name(data.get("client_name", "Remote MCP app"))
        except ValueError:
            raise OAuthError("invalid_client_metadata") from None
        self.prune()
        with self.db:
            if self.db.execute("SELECT count(*) FROM oauth_clients").fetchone()[0] >= MAX_CLIENTS:
                raise OAuthError("temporarily_unavailable", 429)
            client_id = secrets.token_urlsafe(32)
            self.db.execute(
                "INSERT INTO oauth_clients VALUES (?,?,?,0,?)",
                (
                    client_id,
                    name,
                    json.dumps(uris),
                    self.clock(),
                ),
            )
        return {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }

    def client(self, client_id):
        if client_id in self.config["cimd_clients"]:
            return self.config["cimd_clients"][client_id]
        row = self.db.execute("SELECT * FROM oauth_clients WHERE id=?", (client_id,)).fetchone()
        if row is None:
            raise OAuthError("invalid_client")
        return {"client_name": row["name"], "redirect_uris": json.loads(row["redirects"])}

    def authorize(self, args):
        self.prune()
        if set(args) - {
            "client_id",
            "redirect_uri",
            "response_type",
            "code_challenge",
            "code_challenge_method",
            "resource",
            "state",
            "scope",
        }:
            raise OAuthError()
        client_id = args.get("client_id", "")
        client = self.client(client_id)
        if (
            not self.config["enabled"]
            or args.get("redirect_uri") not in client["redirect_uris"]
            or args.get("resource") != self.resource
            or args.get("response_type") != "code"
            or args.get("code_challenge_method") != "S256"
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", args.get("code_challenge", ""))
            or len(args.get("state", "")) > 2048
        ):
            raise OAuthError()
        scope = args.get("scope", "mcp")
        if scope != "mcp":
            raise OAuthError("invalid_scope")
        identity = self.config["default_identity"]
        self.core.policy.client(identity)  # No policy, no sign-in, even before owner approval.
        with self.db:
            counts = self.db.execute(
                "SELECT count(*), sum(client_id=?) FROM oauth_requests WHERE status='pending'",
                (client_id,),
            ).fetchone()
            if counts[0] >= MAX_PENDING or (counts[1] or 0) >= MAX_PENDING_PER_CLIENT:
                raise OAuthError("temporarily_unavailable", 429)
            request_id = secrets.token_hex(32)
            pairing = f"{int(digest(request_id), 16) % 1000000:06d}"
            now = self.clock()
            self.db.execute(
                "INSERT INTO oauth_requests (id,pairing,client_id,name,redirect,state,challenge,"
                "scope,resource,status,created,expires,identity) "
                "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?,?)",
                (
                    request_id,
                    pairing,
                    client_id,
                    client["client_name"],
                    args["redirect_uri"],
                    args.get("state"),
                    args["code_challenge"],
                    scope,
                    self.resource,
                    now,
                    now + 300,
                    identity,
                ),
            )
        return self.request(request_id)

    def request(self, reference):
        rows = self.db.execute(
            "SELECT * FROM oauth_requests WHERE id=? OR (pairing=? AND status='pending')",
            (reference, reference),
        ).fetchall()
        if len(rows) != 1:
            raise OAuthError()
        return dict(rows[0])

    def pending(self, reference, identity=None):
        row = self.request(reference)
        if (
            row["status"] != "pending"
            or row["expires"] <= self.clock()
            or row["resource"] != self.resource
            or not self.config["enabled"]
        ):
            raise OAuthError("invalid_grant")
        identity = identity or row["identity"]
        if not valid_client(identity) or identity == "owner":
            raise OAuthError()
        self.core.policy.client(identity)
        return row, identity

    def approve(self, reference, identity=None):
        # BEGIN IMMEDIATE also serializes CLI approvals against the running HTTP server.
        self.prune()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row, identity = self.pending(reference, identity)
            grant = secrets.token_hex(16)
            now = self.clock()
            self.db.execute(
                "INSERT INTO oauth_grants VALUES (?,?,?,?,?,?,?,NULL,0)",
                (
                    grant,
                    row["client_id"],
                    row["name"],
                    identity,
                    row["resource"],
                    row["scope"],
                    now,
                ),
            )
            self.db.execute(
                "UPDATE oauth_requests SET status='approved', identity=?, grant_id=?, "
                "code_expires=? WHERE id=?",
                (identity, grant, now + 120, row["id"]),
            )
            self.db.execute("UPDATE oauth_clients SET trusted=1 WHERE id=?", (row["client_id"],))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        self.audit("approved", {"grant_id": grant, "identity": identity})
        return {"id": grant, "identity": identity, "status": "approved"}

    def deny(self, reference):
        row = self.request(reference)
        with self.db:
            self.db.execute(
                "UPDATE oauth_requests SET status='denied' WHERE id=? AND status='pending'",
                (row["id"],),
            )
        self.audit("denied")
        return {"status": "denied"}

    def revoke(self, grant):
        with self.db:
            if not self.db.execute("SELECT 1 FROM oauth_grants WHERE id=?", (grant,)).fetchone():
                raise OAuthError("invalid_grant")
            self.db.execute("UPDATE oauth_grants SET revoked=1 WHERE id=?", (grant,))
            self.db.execute("DELETE FROM oauth_tokens WHERE grant_id=?", (grant,))
        self.audit("revoked", {"grant_id": grant})
        return {"status": "revoked", "id": grant}

    def status(self, request_id):
        self.prune()
        row = self.request(request_id)
        if row["status"] != "approved":
            return {"status": row["status"]}
        if (
            row["code_used"]
            or row["code_expires"] <= self.clock()
            or not self.grant(row["grant_id"])
        ):
            return {"status": "expired"}
        cached = self.codes.get(row["id"])
        if not cached:
            if row["code_hash"]:  # Restart or expired reply: never revive a code.
                return {"status": "expired"}
            code = secrets.token_urlsafe(32)
            expires = row["code_expires"]
            with self.db:
                self.db.execute(
                    "UPDATE oauth_requests SET code_hash=?, code_expires=? WHERE id=?",
                    (digest(code), expires, row["id"]),
                )
            self.codes[row["id"]] = (expires, code)
        code = self.codes[row["id"]][1]
        params = {"code": code, "iss": self.issuer}
        if row["state"] is not None:
            params["state"] = row["state"]
        separator = "&" if "?" in row["redirect"] else "?"
        return {
            "status": "approved",
            "redirect_url": row["redirect"] + separator + urlencode(params),
        }

    def grant(self, grant_id):
        row = self.db.execute(
            "SELECT * FROM oauth_grants WHERE id=? AND revoked=0 AND resource=?",
            (grant_id, self.resource),
        ).fetchone()
        return dict(row) if row else None

    def pair(self, grant):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = self.clock()
        for value, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
            self.db.execute(
                "INSERT INTO oauth_tokens VALUES (?,?,?,?,NULL)",
                (
                    digest(value),
                    kind,
                    grant["id"],
                    now + ttl,
                ),
            )
        self.db.execute("UPDATE oauth_grants SET last_used=? WHERE id=?", (now, grant["id"]))
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL,
            "scope": grant["scope"],
            "iss": self.issuer,
        }

    def token(self, args):
        self.prune()
        if args.get("resource") != self.resource or not args.get("client_id"):
            raise OAuthError("invalid_grant")
        now = self.clock()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if args.get("grant_type") == "authorization_code":
                row = self.db.execute(
                    "SELECT * FROM oauth_requests WHERE code_hash=? AND status='approved'",
                    (digest(args.get("code", "")),),
                ).fetchone()
                verifier = args.get("code_verifier", "")
                if (
                    not row
                    or row["code_used"]
                    or row["code_expires"] <= now
                    or row["client_id"] != args["client_id"]
                    or row["redirect"] != args.get("redirect_uri")
                    or row["resource"] != args["resource"]
                    or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                    or not hmac.compare_digest(challenge(verifier), row["challenge"])
                ):
                    raise OAuthError("invalid_grant")
                grant = self.grant(row["grant_id"])
                if not grant:
                    raise OAuthError("invalid_grant")
                self.core.policy.client(grant["identity"])
                self.db.execute("UPDATE oauth_requests SET code_used=1 WHERE id=?", (row["id"],))
                result = self.pair(grant)
            elif args.get("grant_type") == "refresh_token":
                hashed = digest(args.get("refresh_token", ""))
                row = self.db.execute(
                    "SELECT * FROM oauth_tokens WHERE hash=? AND kind='refresh'",
                    (hashed,),
                ).fetchone()
                grant = self.grant(row["grant_id"]) if row else None
                if not grant or grant["client_id"] != args["client_id"]:
                    raise OAuthError("invalid_grant")
                self.core.policy.client(grant["identity"])
                if row["rotated"] is not None:
                    if now <= row["rotated"] + 60:
                        cached = self.replies.get(hashed)
                        if not cached:
                            raise OAuthError("invalid_grant")
                        result = cached[1]
                    else:
                        # Commit the revocation even though this exchange fails.
                        self.db.execute(
                            "UPDATE oauth_grants SET revoked=1 WHERE id=?", (grant["id"],)
                        )
                        self.db.execute("DELETE FROM oauth_tokens WHERE grant_id=?", (grant["id"],))
                        self.db.commit()
                        self.audit("refresh_reuse", {"grant_id": grant["id"]})
                        raise OAuthError("invalid_grant")
                else:
                    if row["expires"] <= now:
                        raise OAuthError("invalid_grant")
                    self.db.execute("UPDATE oauth_tokens SET rotated=? WHERE hash=?", (now, hashed))
                    result = self.pair(grant)
                    self.replies[hashed] = (now + 60, result)
            else:
                raise OAuthError("unsupported_grant_type")
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def authenticate(self, value):
        if not value.startswith("Bearer ") or len(value) > 256:
            return None
        row = self.db.execute(
            "SELECT grant_id FROM oauth_tokens WHERE hash=? AND kind='access' AND expires>?",
            (digest(value[7:]), self.clock()),
        ).fetchone()
        grant = self.grant(row["grant_id"]) if row else None
        if grant:
            self.core.policy.client(grant["identity"])
            with self.db:
                self.db.execute(
                    "UPDATE oauth_grants SET last_used=? WHERE id=?", (self.clock(), grant["id"])
                )
        return grant

    def listing(self):
        self.prune()
        return {
            "pending": [
                dict(r)
                for r in self.db.execute(
                    "SELECT id,pairing,name,redirect,identity,created,expires "
                    "FROM oauth_requests WHERE status='pending'"
                )
            ],
            "grants": [
                dict(r) for r in self.db.execute("SELECT * FROM oauth_grants ORDER BY created DESC")
            ],
        }

    def approval_action(self, action):
        if set(action) != {"type", "request", "identity"}:
            raise OAuthError()
        row, identity = self.pending(action["request"], action["identity"])
        if identity != row["identity"]:
            raise OAuthError()
        return {
            **action,
            "summary": (
                f"Allow {row['name']} via {urlsplit(row['redirect']).hostname}; "
                f"code {row['pairing']}; "
                f"acts as {identity}"
            ),
        }

    async def ask(self, row):
        card = self.config["signin_card"]
        if not card:
            return
        action = {"type": "approve_signin", "request": row["id"], "identity": row["identity"]}
        canonical = self.approval_action(action)
        try:
            # Expired questions would otherwise fill the card and refuse this one.
            await self.core.board.prune_signin_asks()
            result = await self.core.board.ask(
                "public-signin",
                {
                    "card": card,
                    "kind": "confirm",
                    "prompt": f"Allow the sign-in with code {row['pairing']}?",
                    "detail": canonical["summary"][:350] + ". Check the code matches.",
                    "action": action,
                    "yes_label": "Allow sign-in",
                    "no_label": "Deny",
                    "recommended": "no",
                },
                signin=True,
            )
            with self.db:
                self.db.execute(
                    "UPDATE oauth_requests SET ask_id=? WHERE id=?",
                    (result["ask"]["id"], row["id"]),
                )
        except Exception:
            # A failed phone request must not leave an approvable orphan. CLI can start anew.
            self.deny(row["id"])
            raise OAuthError("temporarily_unavailable", 503) from None


def doctor(config, db):
    result = {
        "status": "ok" if config.public["enabled"] else "disabled",
        "hostname_set": bool(config.public["hostname"]),
        "active_grants": 0,
        "pending": 0,
    }
    if (
        db is not None
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='oauth_grants'").fetchone()
    ):
        now = time.time()
        result["active_grants"] = db.execute(
            "SELECT count(*) FROM oauth_grants g WHERE revoked=0 AND (EXISTS "
            "(SELECT 1 FROM oauth_tokens t WHERE t.grant_id=g.id "
            "AND t.expires>? AND t.rotated IS NULL) "
            "OR EXISTS (SELECT 1 FROM oauth_requests r WHERE r.grant_id=g.id "
            "AND r.status='approved' AND r.code_used=0 AND r.code_expires>?))",
            (now, now),
        ).fetchone()[0]
        result["pending"] = db.execute(
            "SELECT count(*) FROM oauth_requests WHERE status='pending' AND expires>?", (now,)
        ).fetchone()[0]
    return result
