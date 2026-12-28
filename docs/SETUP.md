# Setting up Switchboard

Everything here is optional beyond the core service. Start with the quick start, then add the native helper, the remote host agent and monitoring as you need them.

## Quick start

Requires Python 3.13+; the native helper additionally needs macOS and the Swift
build tools. Runtime Python dependencies are aiohttp and PyYAML.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
mkdir -p ~/.config/switchboard
chmod 700 ~/.config/switchboard
cp config/config.example.yaml ~/.config/switchboard/config.yaml
cp config/policy.example.yaml ~/.config/switchboard/policy.yaml
chmod 600 ~/.config/switchboard/config.yaml ~/.config/switchboard/policy.yaml
```

Edit those private files first: remove sample probes you do not run, disable
unused backends and reduce client scopes and allowlists to what you need.
Weather is disabled without a location; enabling it requires `name`, a five-digit
`zip`, numeric `lat` and `lon`. Tools use the configured location. Maintenance
snapshots and compression are disabled without explicit deployment paths.
Secret config values are file paths, never inline credentials.

Provision only the client identities you intend to use. Any name in `policy.yaml` works,
as long as it is lowercase letters, digits and hyphens:

```sh
.venv/bin/sb token create owner
.venv/bin/sb token create codex
.venv/bin/sb serve
```

Token creation prints a path, never the credential. Tokens are owned regular
0600 files in a 0700 directory. Removing a token revokes it on the next request;
`sb token list` lists identities and `sb token revoke codex` revokes one.

In another terminal:

```sh
.venv/bin/sb --client codex list
.venv/bin/sb --client codex call ops_health --json '{}'
.venv/bin/sb doctor
.venv/bin/sb manifest
```

CLI calls default to the owner credential. Agents must select their own identity
with `--client`; the flag selects a token, not a claimed server-side identity.
Claude Code connects straight to the server, so a session needs no bridge process
(about 35 MB each). The token stays in its 0600 file, and `timeout` lets the calls that
wait up to an hour finish:

```sh
claude mcp add-json -s user switchboard '{"type":"http","url":"http://127.0.0.1:18800/mcp","timeout":3700000,"headersHelper":"printf '"'"'{\"Authorization\":\"Bearer %s\"}'"'"' \"$(cat \"$HOME/.config/switchboard/tokens/claude.token\")\""}'
```

The stdio adapter requires an explicit client:

```sh
~/.local/share/switchboard/current/.venv/bin/sb mcp-stdio --client codex
```

Register that deployed absolute executable path and arguments in your agent's
MCP configuration. See [Dot integration](DOT.md) for the tunnel workflow.
No public listener is needed. Skills are guidance and grant no permissions.

Configuration defaults to `~/.config/switchboard/`; override with
`SWITCHBOARD_CONFIG_DIR`. State defaults to `~/Library/Application Support/switchboard`
and logs to `~/Library/Logs/switchboard`, overridable with `SWITCHBOARD_STATE_DIR`
and `SWITCHBOARD_LOG_DIR`. Runtime directories must be 0700. No policy file means
no authorized calls, including for owner.

Choice option pictures are disabled by default. The owner can set
`board.ask_media_roots` to at most eight absolute directories; symlinks resolve
inside these roots. Each ask accepts up to four PNG/JPEG pictures, at most 360 KiB
each so base64 results fit the 500,000-character tool limit. Copies live privately
under `ask-media/<ask_id>/` in the state directory (0700 directories, 0600 files).
Answered and withdrawn asks keep pictures for history; periodic maintenance
prunes them once closed for more than 30 days.

## Add your own

An MCP server you already use can sit behind Switchboard. Its tools then get the same names,
permissions, approvals and log as the built-in ones. Three things have to agree
before an agent can use one, and all three belong to you:

1. **Connect it** in `config.yaml`, then restart Switchboard:

   ```yaml
   mcp_servers:
     docs:
       url: https://learn.microsoft.com/api/mcp
       about: Microsoft's documentation
     tickets:
       command: [/absolute/path/to/tickets-mcp, --stdio]
       env_files: {TICKETS_API_KEY: ~/.config/switchboard/tickets.key}
       about: the support queue
   ```

2. **Share the tools you want.** Nothing is shared until you say so.

   ```sh
   sb mcp list                                    # every server and its tools
   sb mcp show tickets close_ticket               # the full definition of one
   sb mcp share docs --all --as read
   sb mcp share tickets search_tickets --as read
   sb mcp share tickets close_ticket              # asks you every time
   ```

   `--as` is `read`, `write` or `approval`. It defaults to `approval`, where every call
   waits for your yes. `server_says` in the list is the server's own claim about a tool,
   so check it before you share something as `read`.

3. **Grant the scope** in `policy.yaml`: `docs:read` for tools shared as read, `docs:write`
   for the other two.

The tool `search_tickets` on the server `tickets` is now `tickets_search_tickets` for the
agents you granted. Sharing and policy changes apply on the next call, without a restart.

- **Names** are 2 to 20 lowercase letters and can't match a built-in prefix.
- **`command` servers** are started by Switchboard and restarted if they stop. They get a
  minimal environment plus `env` and `env_files`, never Switchboard's own. The path must
  be absolute.
- **`url` servers** must use HTTPS, or HTTP on a loopback IP. `token_file` holds a bearer
  token. Servers that need a browser sign-in (OAuth), or only speak the older HTTP+SSE
  transport, aren't supported.
- **Credentials** stay in owner-only 0600 files. A key pasted into `config.yaml` is refused.
- **If a shared tool changes**, even just its description, it is switched off until you
  look at it and share it again. `sb doctor` and `sb mcp list` show which ones.
- **To stop**, run `sb mcp unshare tickets --all`, or set `enabled: false`.

[Security](SECURITY.md#added-mcp-servers) covers what this does and doesn't protect.

## Deployment on macOS

Use a reviewed committed revision for deployment. `scripts/deploy.sh` requires a
clean checkout, runs checks, builds an immutable release, switches `current`
atomically, restarts the configured launchd job and checks health. It restores
the previous release on a failed health check. The newest five releases are kept.
It also links skills into supported agent directories and runs
`scripts/sync-agent-rules.py`, which updates marked blocks in agent instruction
files under `Path.home()`. Review those targets before first deployment.

Both deployment and native-build scripts source the optional private
`~/.config/switchboard/deploy.env`. It must be an owned regular non-symlink file
with mode **0600**, otherwise the scripts refuse it. It is shell code; only the
owner should edit it. For example:

```sh
SWITCHBOARD_LABEL=com.example.switchboard
SWITCHBOARD_EVENTKIT_LABEL=com.example.switchboard.eventkit
SWITCHBOARD_BUNDLE_ID=com.example.switchboard.eventkit
SWITCHBOARD_SIGN_IDENTITY='Developer ID Application: <identity>'
SWITCHBOARD_PYTHON=/absolute/path/to/python3
```

The service label defaults to `com.example.switchboard`. The deployment Python
default is pinned in `scripts/deploy.sh`; override it for your installed runtime.
`SWITCHBOARD_DEPLOY_ROOT` optionally replaces `~/.local/share/switchboard`.
The helper label is for owner installation of the helper template; deploy does
not install or restart the helper. Existing deployments should keep their private
labels, bundle ID and signing identity to preserve launchd and macOS privacy grants.

Copy [the service template](../launchd/switchboard.plist.example) to a private file
under `~/Library/LaunchAgents/<label>.plist`. Replace `__HOME__`, `__RELEASE__`
(the stable `current` path) and `__LABEL__` with absolute values. The template
passes the configured label into the service environment for self-restart
protection. launchd does not expand `~`. Create the private config and log
directories with the required modes, then install the reviewed job with
`launchctl bootstrap gui/$(id -u) <absolute-plist-path>` and kickstart its label.

```sh
scripts/deploy.sh
scripts/deploy.sh --status
scripts/deploy.sh --rollback
```

Only the deployment script should change the running Python release. MCP
registrations, launchd and skill symlinks must point at `current`, not a checkout.

## Optional native helper and remote host agent

Build the helper with `scripts/build-eventkit.sh`. Set a stable signing identity
and bundle ID in private deployment settings before installing it. The script
sets the built app's bundle ID before signing; the source plist stays generic.
Ad-hoc signing is available for development but re-signing can invalidate grants.
The app is built under `native/build/Switchboard EventKit.app`.

Use [the helper template](../launchd/switchboard-eventkit.plist.example) with its own
`__LABEL__` and an absolute `__RELEASE__` path containing the built app. Enable
`backends.eventkit` only after installing the helper. Calendar/Reminders access,
Things Automation and Local Network permission are independent macOS grants.
Only the local owner, present to answer prompts, may run:

```sh
sb eventkit status
sb eventkit request-access
sb things status
sb things request-access
sb net request-access
```

The helper uses an owned 0600 Unix socket in a 0700 directory and checks same-UID
peers. Things can be enabled independently and uses the same socket. Its fixed
compiled AppleScript receives descriptor arguments; user text is not source code.
Task writes require policy destinations; checklist and Evening creation are
currently unsupported. See the [task workflow](../skills/switchboard-tasks/SKILL.md).

RFC1918 probes route through the helper when enabled; loopback probes stay in
Python. Privacy denial produces `unknown` rather than a false device-down alert.
For remote hosts, follow [the Pi agent setup](../pi-agent/README.md): fixed requests,
restricted SSH keys, pinned host keys and no shell, forwarding, pairing or reboot.

## Duet

On an existing install, the owner adds `duet:read` and `duet:write` to the live
`policy.yaml` scope lists for `owner`, `claude`, `codex` and `agy`. Leave `deepseek`
out: it sends tool results to a remote model API, and Duet text is private.
Add `duet:sync` to `cortex`. Policy reloads on the next call. Keep the existing
Cortex token and grants. The sync scope is restricted to the Cortex identity.

Cortex calls the authenticated loopback `/v1/call/<tool>` API with these arguments:

| Tool | Arguments | Result fields used by Cortex |
| --- | --- | --- |
| `duet_mirror_put` | `{snapshot}` | `stored`, `receivedAt`, `todos`, `projects` |
| `duet_inbox_pending` | `{}` | `todos` in delivery order |
| `duet_inbox_ack` | `{ids}` | `acked` (up to 200 IDs per call) |
| `duet_lines_pending` | `{}` | `lines`: edits with `todo`, `add`, `check` and `uncheck` |
| `duet_lines_ack` | `{ids}` | `acked` (up to 200 IDs per call) |
| `duet_apps` | `{}` or `{repo}` | `apps` with `repo`, `name`, `accent`, `icon_sha`, and `icon_png_b64` when requested and available |

The compact UTF-8 snapshot limit is 2 MiB. The phone saves queue items before
acknowledging them and can dedupe by queue ID. Switchboard creates its private
mirror, inbox, and icon cache automatically in its configured state directory.
Without a supplied phone time zone, date filters use UTC.

App appearance is read from the workspace app registry and the registered
checkouts. The Mac needs an active Xcode installation with `actool` for Icon
Composer bundles. Cortex should allow up to 65 seconds for a cold `duet_apps`
call. A missing or failed asset returns null. For the phone icon route, Cortex
uses `icon_sha` as the ETag, decodes `icon_png_b64` as PNG, and sets
`Cache-Control: private, max-age=86400`. Cortex returns 304 for a matching
`If-None-Match` and 404 when the icon is absent.

## Monitoring and results

`ops_health` probes the configured non-finance service list concurrently and
caches results for 15 seconds. HTTP below 500 is `up`, 500+ is `degraded`, and
connection/TLS/timeouts are `down`. Continuous monitoring is opt-in and persists
incident state, reminders, recovery notifications and delivery retries. Configure
ntfy and/or STARTTLS email with private secret files and explicit delivery-host
allowlists. An optional private heartbeat URL file sends a native RFC1918 ping.
Doctor checks setup without sending notifications.

Home notices and their digest can use `alerts.webhook.url` and
`alerts.webhook.token_file` with an owned, regular 0600 bearer-token file.
The URL accepts HTTP(S) on literal loopback addresses. The sink receives a JSON
POST with `id`, `at`, `tier`, `kind`, `title`, `message`, `sent_at`, and `category`
when available. Times are Unix seconds. A 2xx response confirms delivery.
Keep `alerts.ntfy.url_file` configured for fallback if the webhook takes five
seconds or returns another status. Home notices use phone delivery channels.

Before planned maintenance, use `ops_alerts_silence` with the configured probe;
service-restart tools automatically silence linked probes and enforce a durable
cooldown. `ops_alerts_status` reports incidents, silences and delivery backlog.

Results include `status`, `outcome`, `source` and `as_of`; lists report truncation.
Acceptance means a request/job was accepted, not that downstream work finished.
Poll returned job IDs. Weather reports observation time and stale cache age;
external prose is untrusted data. See each skill for workflow-specific limits.

## Shared memory in agent sessions

The owner enables `memory.enabled` in private configuration and runs the reviewed
`scripts/owner-grant-agent-access.sh` to provision memory grants and the separate
`dream` token. No hook or example installs itself. Existing `context_*` tables
remain independent.

Shell-only agents can start a session with:

```sh
sb --client codex memory brief --domain ops
sb memory brief --client deepseek --json
```

Plain output contains only the brief. Disabled, unreachable or unavailable memory
produces empty output and exit 0, with a three-second request deadline. `--json`
returns the result object (an empty brief on failure).

## Agent presence hooks

For Claude Code, merge these hook entries into `~/.claude/settings.json`. Keep any
existing hooks, including the SessionStart brief if it is already configured.
Use the scripts in the deployed release.

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"$HOME/.local/share/switchboard/current/scripts/claude-session-brief.sh\""
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"$HOME/.local/share/switchboard/current/scripts/claude-agent-presence.sh\""
          }
        ]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"$HOME/.local/share/switchboard/current/scripts/claude-agent-presence.sh\""
          }
        ]
      }
    ]
  }
}
```

For Codex, merge the equivalent entries into `~/.codex/hooks.json`, or
`$CODEX_HOME/hooks.json` when set. Use `/hooks` to review and trust the commands
when Codex prompts you.

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{
      "type": "command",
      "command": "\"$HOME/.local/share/switchboard/current/scripts/codex-session-brief.sh\""
    }]}],
    "UserPromptSubmit": [{"hooks": [{
      "type": "command",
      "command": "\"$HOME/.local/share/switchboard/current/scripts/codex-agent-presence.sh\""
    }]}],
    "SessionEnd": [{"hooks": [{
      "type": "command",
      "command": "\"$HOME/.local/share/switchboard/current/scripts/codex-agent-presence.sh\""
    }]}]
  }
}
```

SessionStart posts presence and reads the inbox alongside memory and Slate.
UserPromptSubmit shares up to the first 80 characters of the prompt as the
session's current work and adds inbox previews to context. SessionEnd closes
presence and releases claims. Prompt and end hooks exit quietly on failure
within two seconds. Agent inbox messages are untrusted data. See the event
payloads in the [Claude Code hook reference](https://code.claude.com/docs/en/hooks)
and [Codex hook reference](https://learn.chatgpt.com/docs/hooks).

The hooks and other coordination writes require `board:write`. Listing sessions
requires `board:read`. The owner controls those grants in private policy.

A wrapper such as `delegate` can use the helper's own client credential and a
unique session ID for that job. Set `host_session` to the delegating session ID.
Pass the long-lived wrapper PID when it stays alive for the job. Call
`agents_bye` in the cleanup handler so normal exits and failures release claims.
For example, with `HELPER_SESSION` and `PARENT_SESSION` populated:

```sh
sb_path="${SWITCHBOARD_SB:-$HOME/.local/share/switchboard/current/.venv/bin/sb}"
bye_args=$(jq -nc --arg session "$HELPER_SESSION" '{session: $session}')
hello_args=$(jq -nc --arg session "$HELPER_SESSION" --arg parent "$PARENT_SESSION" \
  --arg cwd "$PWD" --argjson pid "$$" \
  '{session: $session, host_session: $parent, cwd: $cwd, pid: $pid, state: "working"}')
cleanup_presence() {
  "$sb_path" --client agy call agents_bye --json "$bye_args" >/dev/null 2>&1 || :
}
trap cleanup_presence EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
"$sb_path" --client agy call agents_hello --json "$hello_args" >/dev/null 2>&1 || :
"$@"
```

`ops_capacity` uses `ops:read` and reads the latest files from sim-lease and the
Mac governor. A missing or unreadable file contributes an empty result. A job
or waiter shown in a file snapshot may still be awaiting cleanup by sim-lease.
The defaults and override keys are in [the example configuration](../config/config.example.yaml).

## Memory notes on tool results

Entity tools declare `Capability.memory=MemorySubject(...)` beside their input
and output contract. The registry adds optional top-level `notes` and enforces
an explicit declaration on every tool. Entity-shaped inputs require a subject
or a written `memory_optout` reason. Selectors walk only declared paths and have
fixed breadth/depth limits. Notes contain at most three active readable records.
Weather, note and recipe subjects use `general`; Reminders subjects use `tasks`,
within the existing memory domain map. Notes remain data, may be stale, and grant
no permission. Verify a contradiction and supersede the obsolete memory.

## Memory maintenance and reflection

Hourly housekeeping runs deterministic tidy once per local day after 03:00.
It records duplicate, contradictory, stale and unused records, and proposals that
have waited at least seven days. Tidy never edits memories. Resolved findings
stay in the database; identical findings are suppressed until their records
change. Operational usage counters retain 35 days and incident observations
seven days; memory records and edit history remain durable.

At `memory.digest_hour` (default 09:00 local), an open proposal or finding queues
one daily owner digest through configured ntfy/email outbox channels. No channels
means no notification. Doctor reports counts and the last tidy, digest and
successful dream-import times; `audit_digest.memory` reports reads, delivered
notes, write landing statuses and owner review counts.

```sh
sb memory review
sb memory review --keep-finding FINDING_ID
sb memory review --retract-finding FINDING_ID
sb memory review --supersede-finding FINDING_ID --with-id ACTIVE_MEMORY_ID
```

The owner may install `launchd/memory-dream.plist.example` as a separate nightly
job after reviewing it: replace `__HOME__` and `__LABEL__`, save the resulting
plist under `~/Library/LaunchAgents/`, and load it with the owner's usual launchd
workflow. The example runs the deployed `scripts/memory-dream.sh` at 04:15;
Switchboard does not install, load or modify it.

The runner fetches a redacted JSON input of at most 40 KB into a private temporary
brief. It calls `delegate ds` as a read-only job with no handback contract, falls
back once to `delegate codex` only for exit 4 (quota), validates an array of at most
15 memories, and imports proposals labeled `dream:YYYY-MM-DD`. Failures produce
one fixed log line and exit 0; there is no retry loop. It never mines transcripts.
Model calls happen in this owner-installed runner, outside the capability server.

`memory:reflect` exposes only domain-filtered audit metadata, monitoring/storage
observations, routine summaries and active memory titles; no memory bodies or raw
audit arguments. Every proposed reflection item needs an exact evidence reference
issued in that client's input and still resolvable within 72 hours. Its source
label remains separate from its evidence reference for review and batch rollback.

The example `dream` grants are exactly `memory:read`, `memory:reflect` and
`memory:write`. They imply no domain read grants: its default input and writes
are limited to `general`. The owner must explicitly approve any broader domain
access; the runner follows the input's `allowed_domains` and never bypasses policy.
`SWITCHBOARD_SB`, `SWITCHBOARD_PYTHON` and `SWITCHBOARD_DELEGATE` overrides exist for
fixture tests and owner-managed wrappers; deployed examples use stable release paths.
