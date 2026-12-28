# Hosted MCP connections

Switchboard can accept hosted Claude and ChatGPT connections through an
owner-operated HTTPS tunnel. This is a separate OAuth listener, **disabled by
default**. Local agents keep their existing loopback listener and file tokens.
Nothing in Switchboard starts, installs or edits cloudflared.

## Owner setup

1. Review the commented `public` block in `config/config.example.yaml`. Set
   `public.enabled: true`, a dedicated DNS `hostname` (no scheme or port), and
   `port: 18801`. Only the owner may enable this listener or extend its redirect
   and Client ID Metadata Document (CIMD) allowlists.
2. Add `remote` explicitly to your private policy, using the read-only example
   in `config/policy.example.yaml`. Missing policy fails closed. OAuth scope
   `mcp` permits the MCP connection; Switchboard policy decides which tools the
   approved identity can discover and call, on every request.
3. To approve from the Server iPhone app, set `public.signin_card` to an open
   Slate card, for example `switchboard#123`. The Gitea backend must be enabled,
   that card's repository must already be in `allowlists.git.write_repos`, and
   the owner's Server identity needs `board:read` and `board:answer`. This
   feature does not grant those permissions. Leave the card unset for CLI only.
   A finished card works too: a sign-in reopens it for the question, then closes it again.
   A question nobody answers closes itself once its sign-in expires.
4. Arrange the tunnel ingress yourself: your chosen HTTPS hostname forwards
   to **`http://127.0.0.1:18801`**, preserving the original Host exactly. Do not
   configure a Host override or forward this hostname to port 18800. Ensure
   cloudflared overwrites `CF-Connecting-IP`; it is used only for rate limiting.
   Disable proxy caching for this hostname and avoid logging authorization
   query strings, pairing request IDs or token bodies at the edge.
5. Deploy the reviewed revision using the normal `scripts/deploy.sh` workflow.
   `sb doctor` reports whether the public listener is configured, whether its
   hostname is set, and counts of active grants and pending requests.

No token or secret goes into the public configuration. CIMD entries contain a
name and redirect URIs; Switchboard never fetches the metadata URL. If replacing
`redirect_uris`, update `cimd_clients` to match (use `{}` to disable CIMD).

## Connect and approve

In claude.ai, use **Settings → Connectors → Add custom connector**, with URL
`https://<host>/mcp`. In ChatGPT, add a custom MCP server with that same URL and
choose **OAuth**. Connector labels and availability can vary by app version.
DCR clients register without a secret. Claude's allowlisted CIMD ID also works.
Claude Code can register an HTTP loopback `/callback` redirect with its own port;
authorization and token exchange must use that exact registered URI.

The browser shows the app's self-reported name, callback host and a six-digit
pairing code. On the Server phone, compare the code and callback host, check
that the identity is `remote`, and choose **Allow sign-in**. Do not approve an
unexpected request. App names are unverified labels, not proof of origin.
Every sign-in needs approval, including repeat connections from trusted apps.
A refusal, withdrawal or five minutes without approval grants nothing.

The browser polls for approval, then returns to the app with a single-use code
bound to its S256 PKCE challenge, callback and MCP resource. Browser state is
returned without changing literal `+` characters. Access tokens last fifteen
minutes; refresh tokens rotate with a sliding thirty-day lifetime.

## Local owner CLI

These commands verify the local owner's file credential and policy. They are
not agent tools and are unavailable on the public listener:

```sh
sb signins list
sb signins approve 123456 --as remote
sb signins deny 123456
sb signins revoke <grant-id>
```

Approve/deny also accept the full pending request ID from `list`. A code that
matches multiple pending requests is rejected; use the full ID. `--as` may
select an existing non-owner Switchboard identity; review that identity's
permissions before using it. The default is the configured `default_identity`.
Revocation immediately invalidates all of that grant's access and refresh
tokens. List and revoke remain available when the listener is disabled.

## Boundaries and failure behavior

Only the public listener accepts the configured external Host. It still binds
127.0.0.1 and requires a loopback peer. It checks exact allowed Origins when
present, rejects duplicate security headers, and ignores forwarded authority.
The tunnel terminates TLS; its operator and the hosted app can see traffic and
results. The local machine, private policy, state directory and phone answer
surface remain trust roots. Pairing codes confirm a particular request, not the
identity claimed by an app name. A compromised hosted app can use its approved
grant until revoked, within the identity's current policy.

Public endpoints have bounded per-IP and global limits, a 64-registration cap,
four pending requests in total and two per app (each pending request is a phone
question, so a stranger who finds the URL can't flood the Server app). Authenticated
MCP has the local adapter's limits of 600 requests/minute and 32 concurrent requests
per grant. Registrations nobody approved are dropped after an hour, so a registration
flood delays new sign-ins by at most that long; it never grants anything.
There is no metadata fetching, client secret, generic HTTP proxy, SSE session
listener or public owner/admin endpoint. MCP supports POST only.

SQLite retains only SHA-256 hashes of codes and tokens in the existing private
state directory. A duplicate refresh within sixty seconds receives the same
replacement pair from memory. After that grace period, using a rotated refresh
revokes the entire grant. A restart loses cached code/status and refresh retry
replies: an already issued code remains redeemable until its two-minute expiry,
but cannot be retrieved again; a duplicate refresh during grace fails without
revoking the replacement. Restart the sign-in if necessary. Each tool audit row
records the policy identity and server-observed grant ID in `_oauth_grant`.
