# Security model


- Authentication derives identity from the bearer token. Every call, even to a
  tool hidden from discovery, validates a closed schema and current policy.
  Unknown or missing policy fails closed. Scopes and resource rules both apply.
- Approval grants bind the exact client, capability and canonical arguments,
  expire, and are atomically consumed before execution, including failures.
  Notification answers alone grant nothing. Owner CLI resolution, the owner's
  `board:answer` surface, or an explicitly trusted client's confirmation path
  resolves a grant.
- Every capability call is audited in SQLite and redacted JSONL. Credentials,
  request headers, backend bodies and arbitrary exception text must not be logged.
- The local listener rejects non-loopback peers/Host and Origin headers. Local backend
  URLs use HTTP literal loopback addresses. Probes accept loopback and RFC1918;
  remote hosts additionally accept RFC 6598 shared space. No broader private-IP
  classification is used. Backend redirects and environment proxies are disabled;
  NWS has a separate fixed HTTPS origin and bounded same-origin redirects.
- No generic shell/exec, raw HTTP passthrough, finance/trading, credential exposure,
  Docker socket, device pairing, OTA or reboot capabilities are permitted.
- The owner controls policy, tokens and deployed binaries. A process with that
  user's filesystem access can bypass this boundary. Routine clients should get
  only their own credential and the public adapters.

## Added MCP servers

`mcp_servers` puts other people's MCP servers behind the same policy, approvals and
audit. The limits above on shell, HTTP passthrough, Docker and money describe the built-in
tools. What an added server can do is decided by that server and by which of its tools
the owner shares, so choose them with the same care as installing software.

- **Off until shared.** `sb mcp share` needs the owner's token and defaults to
  approval on every call. Agents can neither add a server nor share a tool. A
  server's own `readOnlyHint` is shown to the owner and never sets the permission.
- **Pinned.** Sharing stores a SHA-256 of the whole tool definition in
  `mcp-tools.yaml` (0600). If the name, description, schema or annotations change, the
  tool is withdrawn and the change audited until the owner shares it again. This catches
  a changed definition. It can't see changed behaviour behind the same definition.
- **A `command` server runs as you**, with your access to files and the network. It gets a
  minimal environment, without Switchboard's tokens, but it is not sandboxed.
- **A `url` server sees the arguments** agents send to it. HTTPS is required beyond
  loopback, and redirects are not followed.
- **One account per server.** Every agent you grant uses the same connection and
  credential, so the server can't tell them apart. Switchboard's log can.
- **Results are untrusted data**, like every backend's. Answers are capped at 2 MB, and
  a server's requests to sample a model or read folders are declined. Its error text is
  replaced with fixed sentences so it can't reach the log.

## Owner activity

`activity:read` exposes an owner timeline of every agent's successful writes,
owner answers and service incidents. Grant it only to the owner's own clients
(the example grants it to `cortex`). It does not grant `audit:read` or expose raw
audit arguments. `ops_pulse` and `ops_service_history` share `ops:read`; service
history includes restart attribution but no board work. No live policy is changed.

## Slate answers

`board:read` reads cards and asks; `board:write` creates and withdraws asks.
`board:answer` is a separate write scope intended only for the owner's own surface,
such as the Server app's `cortex` client. Never grant `board:answer` to an agent
client. The repository write allowlist still applies. A client cannot answer
its own ask except for adding a phone key: that requires `elevate:pair` and a
signature from a key already trusted by the root helper. No live policy is changed by declaring this scope.

An answer records the owner's decision on that question only. An attached
confirm action can apply the specific change described below. Ordinary Slate
answers and Orb notification answers leave capability grants untouched.

`approvals_pending` and `approvals_answer` let `board:answer` holders list and
answer other clients' pending one-time approvals on the owner's behalf, never
their own. Each answer audits the answering client and approval ID. Safe detail
rows come only from explicit capability adapters; other tools retain the summary.
The Server app handles Face ID; Switchboard trusts the authenticated scope and
does not independently verify biometrics. Owner CLI and trusted confirmation
rules are unchanged.

Ask and answer text is stored in SQLite and posted to the card as comments: never
ask for secrets, passwords, tokens or keys. Audit arguments hash entire `answer`,
`options` and `fields` objects/arrays as well as prompts, details and custom labels;
their nested text is not copied to SQLite audit arguments or JSONL in clear.

### Slate ask actions

Clients with `board:write` and the repository allowlist can propose a confirm
action. Only a different client with the owner's `board:answer` scope can trigger
it by answering yes. Switchboard generates the action summary and forces
`destructive: true`, which requests Face ID in the Server app. The server trusts
the answering client's authenticated scope; it does not independently verify Face ID.

With Gitea enabled and the default board repository allowlisted for writes,
Switchboard creates capability approval asks on the standing **Approvals waiting**
card. The server-only `approve_capability` action accepts an approval ID and
uses the pending record's client, registered capability title, safe detail rows
and expiry to render the question. Switchboard binds the displayed action to the
record's client, capability and canonical argument hash. It checks that binding
and pending status again on yes or no and uses the same audited resolver as the
owner CLI. Only the authenticated `board:answer` surface can answer, and clients
cannot answer their own asks. A yes grants one exact retry and a no denies it.
The grant expires on its original schedule and is atomically consumed before
execution. Slate retires expired or externally resolved asks in housekeeping.
Slate and Orb delivery run independently and delivery failure leaves the pending
grant available for owner resolution.

`grant_scope` adds one registered capability scope to an existing policy client.
`approvals:*` and `board:answer` are never grantable. No action changes repository,
resource or secure allowlists, confirmation trust, tokens or arbitrary settings.
`add_ask_media_root` adds an existing resolved directory (maximum eight roots),
excluding `/`, home, private config/state/token trees, `.config`, `.ssh`, and
directories containing those trees. Validation runs at creation and application,
including symlink resolution; redirected approved paths fail closed.

Changes validate a same-directory staged file using the policy loader or board
config validator, preserve exact old bytes in `<file>.before-ask-<ask_id>` (0600),
then fsync and atomically replace the target with a 0600 file. Existing backups
are never overwritten. Already-applied actions succeed without another write.
The policy reloads on its next check; picture roots also update live config.
Action results are saved with the answer, audited, and included in the card
comment. Failures save a safe failure result while still recording the answer.
For configuration actions, no and withdrawal leave configuration as it was. A
later card-comment failure does not undo a saved answer or file change. Action
arguments are hashed in audit logs.


## Root commands

Switchboard never executes root commands. `elevate_request` (`elevate:request`)
creates a destructive confirm ask; `elevate_status` (`elevate:read`) lists the
root helper's recipes and paired public-key fingerprints. Prefer a recipe;
custom requests contain 1–5 explicit argv steps, with no implicit shell.
All root actions, including direct `board_ask` proposals, require their elevate
scope and the existing Git repository allowlist.

The Server iPhone app shows the generated summary and asks Face ID to sign the
exact decoded `action.sign_payload` bytes with its Secure Enclave key. The bytes
bind version, machine, nonce, seven-day expiry, kind, argv, recipe/arguments or
management file hash, ask ID, authenticated asker and reason. Switchboard stores
those bytes once and relays the payload and base64 DER signature to
`native/elevate` at `elevate.socket` (default
`/var/run/com.switchboard.elevate.sock`). It holds no signing key and cannot forge
an approval. A yes without a signature fails with a Server app instruction; no
and withdrawal execute nothing. The helper independently checks signatures,
machine, expiry and replay, and re-renders recipes from its root-owned catalog.

`elevate_pair` is for the owner's surface only. A `grant_scope` action may grant
`elevate:pair` only to a client already holding `board:answer`. Before installation
or when keyless, pairing writes only an atomic public pending-key file under
`~/.local/state/switchboard-elevate/` (0700 directory, 0600 file) and returns the
one-time installer path in the deployed release. With keys present, adding a key
requires an already-paired phone's signature. The owner's pairing client may
answer its own add-key ask; the helper's existing-key verification remains the
trust boundary. Other self-answers remain forbidden.

`elevate_update` proposes recipe or helper updates with the SHA256 of the local
file's bytes. Recipe updates show added, removed and changed recipe IDs. Only
the helper installs those signed bytes and rejects a changed file. No live
policy/configuration or helper trust roots are edited by these relay tools.

Answers stay `answered` while their action may be `running`. Job nonces and
poll deadlines are durable; startup and running-action reads query the helper,
never replay a run. Polling every two seconds stops on a terminal result or the
execution timeout plus 120 seconds. Lost/unknown jobs fail closed. The action
keeps the last 4000 output characters and its exit code; one marked card receipt
includes at most 1500 output characters in a fenced block. Comment retries check
the marker to avoid duplicate receipts. Output and signatures never enter audit;
root receipts audit only ask ID, kind, recipe ID, result and exit code.
Doctor reports helper availability as information, never a degraded service.

## Optional public OAuth listener

The public front door is disabled by default and still binds **127.0.0.1 only**
on its own port (18801). An owner-configured HTTPS tunnel is the only external
path. The local listener's Host, peer, Origin and file-token checks are unchanged.
Enabling the public listener and extending redirect/CIMD allowlists are owner
operations. See [REMOTE.md](REMOTE.md) for setup and trust boundaries.

Public requests require an exact configured Host and an absent or exactly
allowlisted Origin; duplicate guarded headers are rejected. Issuer and resource
URLs come from configuration, never forwarded headers. Public clients use S256
PKCE, exact registered redirects and required resource binding. CIMD is a local
allowlist lookup and never triggers a metadata fetch. Each sign-in requires an
owner-approved pairing request before a grant is created or registration trusted.
Agents cannot create the internal `approve_signin` Slate action. Phone answers
recheck pending state, expiry and policy before approval; no/withdrawal deny it.

Opaque access/refresh tokens and authorization codes are stored only as hashes
in private SQLite. Tokens resolve to a revocable grant and ordinary policy identity;
missing/changed policy takes effect immediately. The owner identity cannot be
selected. Rotated refresh reuse after sixty seconds revokes the grant. Retry
replies are memory-only, with a fail-closed restart behavior documented in REMOTE.
Authenticated audit entries include the server-derived `_oauth_grant`, overriding
caller hints. Discovery, registration and authorization are bounded by global and
per-IP limits; registration and pending counts are capped. Public responses are
uncacheable and the pairing page uses a nonce-limited script, same-origin polling,
no external assets, no referrers, and no embedding. Public MCP shares the local
adapter's body, Accept, JSON and metadata validation and exposes no owner routes.
