# Switchboard

One loopback Python service gives every agent the same typed local capabilities.
The core owns logic, identity, policy, approvals, jobs and audit. MCP, HTTP and
JSON CLI are thin adapters. Skills describe workflow, never grant permission.
Status and next steps: `docs/ROADMAP.md`.

If AGENTS.local.md exists, read it too; it holds this deployment's private notes.

## This is meant to keep evolving

Nothing here is set in stone. If you use Switchboard and something is wrong,
slow, awkward, missing or badly described, **improve it**. Good changes include:

- fixing bugs;
- sharpening tool descriptions;
- adding a missing capability;
- making outputs smaller;
- adding tests or doctor checks;
- improving skills or docs.

Also fix ops problems (crash loops, noisy logs, stale config) when you find them.

- **Can't fix it now?** Record it with `switchboard_report_issue` (any client,
  including Dot and OpenClaw), or `sb issues add`. Coding agents should check
  `sb issues list` when they start work here and close what they fix.
- **Shipping a change:** use a reviewed branch and passing CI. Deploy reviewed
  revisions only through `scripts/deploy.sh`; it health-checks and rolls back.
- **What still needs the owner:**
  - weakening a hard rule below;
  - widening a client's scopes;
  - adding a `secure_*` allowlist entry;
  - anything touching another project's ownership boundary.

  Propose those in the PR description, or with `report_issue`, and don't merge
  them yourself.
- **Keep this file true.** When you learn something that would have saved you
  time, add it to this file, the relevant skill, or `docs/ROADMAP.md`.

## Hard rules

- Python >=3.13; use `.venv` (Homebrew Python is `/opt/homebrew/bin/python3`).
  Runtime dependencies are aiohttp and PyYAML; dev tools pytest, pytest-asyncio, ruff.
  In linked worktrees sharing `.venv`, set `PYTHONPATH="$PWD/src"` for tests and manifests
  so the editable install cannot silently import the main checkout.
- Bind **127.0.0.1 only**, port 18800 by default. Never bind 0.0.0.0.
- The public listener is the only path for non-loopback clients: OAuth-only, off by default;
  enabling it or adding redirect/CIMD allowlist entries is owner-only.
- Never add generic shell/exec or raw HTTP passthrough tools.
- `mcp_servers` is the owner's choice of outside servers. Agents never add one, share its
  tools or touch `mcp-tools.yaml`; propose it instead. The rules here still bind built-in tools.
- Root commands go only through `native/elevate`, which runs only what a paired phone signed.
- **No finance/trading capabilities ever**, including read-only finance status:
  All finance integrations are out of scope. `ops_health`
  uses a positive list of non-finance services and discards aggregator finance data.
- Never expose credentials, the Docker socket, device pairing, OTA or reboot.
- Never print or commit secrets. Config contains secret FILE PATHS only. Code
  reads them at runtime; owned regular 0600 files, no symlinks. Identity is derived
  from the bearer token, never from a body, query parameter or claimed client name.
- Enforce policy on EVERY call, including calls to tools hidden from discovery.
  Unknown/missing policy fails closed. Permission annotations are hints only.
- Every capability call is audited in SQLite and redacted JSONL. Do not log
  request headers, backend bodies, arbitrary exception text or credential values.
- Tests use fake aiohttp servers or fakes, never live services. Read-only live
  GETs may be used for contract discovery; never call a live mutating endpoint.
- Only `scripts/deploy.sh` changes what is running. Never point the LaunchAgent,
  an MCP registration or a skill symlink at a development checkout or worktree.
- Live config, policy and tokens are in `~/.config/switchboard/` (0700/0600) and
  belong to the owner. Change policy only as described above.

## Ownership

Use backend public interfaces and respect each backend's ownership boundary.
Agree interface changes with its maintainer before implementing them.

## Layout and changes

- `src/switchboard/`: core and typed registry, policy/auth, SQLite stores,
  backend clients, doctor; `domains/` has one declaration/handler module per domain.
  `upstreams/servers.py` turns an added MCP server's shared tools into ordinary
  capabilities; `mcp_config.py` checks its settings and stays import-light, because every
  stdio bridge loads it.
- `protocol.py`, `server.py`, `stdio.py`, `cli.py`: adapters only.
- `tests/`: contract, security, state, HTTP and subprocess tests.
- `config/`: examples only; `skills/`: canonical workflow text;
  `docs/CAPABILITIES.md`: generated catalog; `docs/ROADMAP.md`: remaining phases.

To add a capability: declare its name/title/description, closed input schema,
output schema, scope, tier, timeout, idempotency and backend in its domain;
write a handler entering through Core; add fake-backend and denial tests;
regenerate `docs/CAPABILITIES.md` with `.venv/bin/sb manifest --markdown` and
update the relevant skill. Descriptions lead with a searchable subject (first
clause at most 120 characters), then `Use when ...`, `Requires ...`, and
`Returns ...`; keep all requirements/limits and stay within 400 characters.
Input schemas must be single flat objects with all properties at the top level:
no top-level `oneOf`, `anyOf` or `allOf` (ChatGPT drops union properties).
Validate alternative argument combinations in the handler, and in preflight
when needed before approval creation, without changing canonical grant binding.
Declare `always_load` sparingly and `max_result_chars` from bounded output sizes
(at most 500000); approval-tier tools automatically require user interaction.
The manifest emits all metadata as JSON; `tools/list` leaves output schemas out so
clients cannot cache them. An undeclared output field fails the tests and is dropped
with one log line in production. A dashboard that polls a tool belongs on the change
feed (`changes.py`): add a topic and call `core.changes.bump(topic)` where it changes.
Our schema
validator deliberately implements a small documented JSON Schema subset; new
keywords must be implemented/tested rather than silently ignored.

Approval tools must never bypass exact client/capability/canonical-args binding,
expiry or atomic single use. Consumption happens before execution, even if the
handler fails. `approvals_confirm` is a special approval-tier resolver with no
second grant: policy trust and matching creator are mandatory. Notification
answers alone grant nothing. Long work should use `core.jobs.submit`; handlers
must cooperate with cancellation. No current handler supports restart resume.

Run:

```sh
/opt/homebrew/bin/python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/sb manifest --markdown > docs/CAPABILITIES.md
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

## Operations

- Run `sb doctor` for health and `scripts/deploy.sh --status` for releases.
- The full suite runs once per change, in PR CI. Don't rerun it locally before pushing:
  run the tests your change touches, then let CI do the rest. A PR that only changes
  `native/` skips pytest in CI (it can't exercise the helper); test those changes with
  `swift test` and a live check instead. `deploy.sh` skips pytest
  when `SWITCHBOARD_CI_STATUS_CMD` (private deploy.env) reports that CI passed on the
  exact tree being deployed.
- The signed native helper (`native/SwitchboardEventKit`) is a separate app. `deploy.sh`
  rebuilds and swaps it when its source tree differs from the installed one
  (`Contents/Resources/source-tree`), keeping the previous app as `.old`. A new helper
  method that answers "invalid request" means the installed helper is stale.
- Merging publishes nothing to the open-source mirror: a pushed `v*` tag does. Release
  merged user-visible work in the same task (privacy check, README features and counts,
  a `docs/ROADMAP.md` entry, annotated tag). `tests/test_readme_counts.py` fails when the
  README's tool counts drift from the registry; fix the README, never the test.
  The tag message becomes the public commit, so write it for readers:
  `git tag -a v0.13.0 -m "v0.13.0: Apple Notes" -m "<what a user gets>"`.
- Commit subjects and PR titles use Conventional Commits, because they are listed in the
  public commit: `type(scope): what changed`, at most 72 characters, no final period
  (`feat(notes): read-only Apple Notes search`, `fix(storage): answer from the last sample`).
  Types: feat, fix, perf, refactor, docs, test, build, ci, chore, style, revert. CI checks
  the PR title (edit it and CI reruns); `~/.local/bin/oss-publish lint-title "<title>"` checks one locally.
- Logs live in `~/Library/Logs/switchboard/` (0700).
- MCP registrations and skill symlinks must reference the deployed release under
  `~/.local/share/switchboard/current`, never a development checkout.
- Deployment settings belong in private `~/.config/switchboard/deploy.env` (0600).
  See docs/SETUP.md for launchd templates and stable native signing.

Policy, tokens and deployed binaries are owner-controlled trust roots.
Agents with filesystem access to them can bypass a capability server; routine
clients should receive only their own token and the public adapters.

Nothing personal belongs in this repository. Keep deployment notes in
`AGENTS.local.md`, and use `.oss-export-exclude` for private snapshot-only files.

- **README:** it is the front page, written for people, not agents. Lead with what it does (a picture, a "you say → what happens" table, the real integrations by name), keep it short, and fold setup and development detail into `<details>` or `docs/`. Add each user-visible feature to it in the same change.
