# Roadmap

Phase 2 provides the skeleton and nine read capabilities, with persistent
approval/job machinery and three adapters. Phase 3 media/Home writes are implemented
and fake-backend tested. No real client registration, launchd installation,
secret provisioning, tunnel switch or backend mutation is part of this build.

## Wake what was cut off (2026-12-28)

Measured over two months of agent transcripts and 7 days of the audit log.

- [x] The Stop hook reports how a turn ended, so `agents_list` shows idle and waiting sessions
  truthfully. Until now every session stayed "working" for good.
- [x] Sessions cut off by a usage limit or by the app or Mac closing are handed once to the
  next app session at work, which wakes them. Nothing runs on a timer and no permission
  changes. The usage-limit wording was scored on 7,042 past turn endings: 54 of 55 found,
  none wrong.
- [x] `git_pr_create` returns the branch's open PR when Gitea answers late or says it exists.
- [x] Apple Notes search no longer fails on emoji, which AppleScript and Python count
  differently.
- [x] `agents_send` accepts a bare agent or session ID.
- [x] `git_ci_runs` finds a pull request's runs by its branch.
- [x] A root step where `mdutil` could not find the disk is reported as failed, though it
  exits 0.
- [x] Hourly audit housekeeping finds its cut-off row through the time index: 2 s of blocked
  service at 3 million rows is now instant.
- [ ] Wake cut-off sessions with nobody at the keyboard. That needs a scheduled run in the
  Claude app, which is the owner's choice.

## Lists for hosted chat (2026-12-28)

- [x] `duet_todos` returns the items inside Duet lists, and `duet_list_edit` adds, ticks and
  unticks them. Duet on the Mac applies the edit within seconds.
- [x] A sign-in question whose code has expired closes itself, so old ones no longer use up a
  card's five open questions and block the next sign-in.

## Add your own (2026-12-27)

- [x] Any MCP server, local or over HTTPS, can be added from `config.yaml`. Its tools get
  the same names, scopes, approvals and audit as the built-in ones.
- [x] `sb mcp list|show|share|unshare`: nothing reaches an agent until the owner shares it,
  and a tool whose definition changes is switched off until it is shared again.
- [x] Agents can have any name, not only the ones Switchboard shipped with.
- [ ] Browser sign-in (OAuth) for remote servers, and per-agent accounts.

## Tune-up from real agent use (2026-12-24)

Measured over 14 days of agent transcripts and the audit log.

- [x] Argument errors name the field and the rule; unknown probes, services and hosts
  list the closest names and accept a different spelling.
- [x] An undeclared output field is dropped and logged once instead of failing the call.
  `tools/list` no longer carries output schemas: clients cached them across deploys and
  rejected good answers, and they were 80% of the listing. The manifest still has them.
- [x] `sb wait land|ci|job|ask` blocks until the end with a truthful exit code, and
  `jobs_get` takes `wait_s`. MCP `git_ci_wait` answers within the client's cutoff.
- [x] `GET /v1/changes` lets local dashboards wait for a change instead of polling.
  Topics: `home_variables`, `duet`, `services`, `vacuum` and `board`.
- [x] `git_pr_update` edits a PR's title or body. CI waits and release tags accept a
  branch, a tag or a shortened SHA.
- [x] Phone pushes leave the alert outbox before email. Finished audit days are gzipped.
- [x] When half the health checks time out together, those services are asked again a few at
  a time, so an overloaded Mac no longer reads as an outage. Drive cards say what is wrong.
- [x] A disk missing from one slow scan keeps its open alert, a capped backup volume never
  stands in for its drive, and Host Pressure recovers only after 30 calm minutes.
- [x] `home_state_delete` removes a State that no routine or house rule names. Landing accepts
  fast-forward-only repositories, and the memory backlog note is weekly.
- [x] The dead-man heartbeat keeps its own time, so a slow health cycle no longer reads as a
  dead Mac. It still falls silent when no cycle finishes for five intervals.
- [ ] A change-feed topic for media, once media-api can report changes.
- [x] An outage that alerts can open one Slate card (`monitor.alert_cards`): reminders and
  recovery land on the same card, which closes itself unless an agent claimed it.
- [x] `storage_breakdown` finds the biggest folders and files as a cancellable job, skipping
  protected folders. Connecting clients see firing alerts and only the guidance for their tools.

## Home interruptions (2026-12-22)

- [x] Choose immediate delivery, the daily digest, or silence for each home
  notice kind. Temperature and door-during-sleep notices always have a lane.
- [x] Send home notices to an optional loopback webhook, with ntfy fallback.

## Answer history (2026-12-21)

- [x] `board_answers` counts owner answers and signed root requests per local
  day for the Server app, with the ten newest signed requests and their results.
- [x] Asks follow their card through a repo rename, so they can still be
  answered or withdrawn and root results still reach the card.

## Self-healing services (2026-12-19)

- [x] Opt-in `monitor.auto_restart`: a confirmed outage of a `restart: true`
  service gets up to three restarts, 15 minutes apart, through the audited
  `ops_service_restart` path as a delegated client. Budgets follow the outage,
  not the incident id (each restart's silence opens a new incident).
- [x] The tunnel check probes Switchboard's own OAuth listener at its discovery
  document with its public Host, instead of reporting "unknown" for `/`.

## Roborock robot vacuum (2026-12-19)

- [x] Read status, room names, maintenance, run history, and room geometry
  through an opt-in loopback bridge. Start, pause, stop, dock, locate, or clean
  named rooms with the existing Home control scope.
- [x] A watcher mirrors "vacuum running" into a HomeRelay State and turns
  robot errors, dock faults, an empty tank, finished runs and worn parts into
  home notifications.

## Duet 1.4 mirror and delivery (2026-12-13)

- [x] Cortex can replace the Duet mirror, fetch queued to-dos, acknowledge
  delivery, and look up registered app colors and icons for building projects.
- [x] Authorized agents can read projects and open to-dos and queue additions.
- [ ] Apply the owner policy grants and deploy with Cortex’s Duet 1.4 routes.
  See [Duet setup](SETUP.md#duet) for scopes and tool arguments.

## HomePod and Apple TV now playing (2026-12-13)

- [x] `media_airplay_now_playing` reads what each HomePod and Apple TV plays,
  by room, from media-api's AirPlay watcher (pyatv push updates, no pairing
  for HomePods).
- [ ] Pair the Apple TVs so they report too, and an event stream so routines
  can react to playback changes without polling.

## Apple Music library and playback (2026-12-12)

- [x] Python `music_*` tools for reports, search, playlists, track updates, artwork
  and playback over the signed helper. Library and artwork scans are cached in
  memory. Playlist and library deletion use one-time approval; audit hashes
  private search terms, smart playlist rules, IDs, names and paths.
- [x] Create live-updating Apple Music smart playlists with all or any text
  rules. The native helper validates the playlist XML before importing it.
- [x] Copy tracks from a user or smart playlist, including streamed tracks
  saved only to that playlist.
- [ ] Deploy the matching native helper and verify Automation and library reads
  after the owner enables the backend and its separate Music scopes.

## Dog walks and window advice (2026-12-09)

- [x] Log likely walks from the lock and foyer timeline, with manual entries
  and confidence feedback. Summarize completed walks in the daily digest.
- [x] Send overdue and rain reminders in Home mode and a daily missed-sitter
  alert in Vacation mode. Walks leave presence and house mode unchanged.
- [x] Offer opt-in window advice from indoor temperature and NWS conditions.
  Use sustained cooling, a warm close threshold and daily limits.
- [x] Require a provenance-bearing lock report and continuous coverage for sitter
  alerts, and observed indoor reports for window advice. Start window close dwell
  at confirmed open delivery and record walk IDs in each digest.
- [x] Run advisor checks and walk storage in the background. Decide notice
  eligibility at creation and queue notices through routine notifications.
  Omit expired notices when building the digest.

## Workflow language, home notifications and vacation replay (2026-12-08)

- [x] Workflows support device toggles and relative levels, ordered branches,
  clock and sun waits, bounded conditional loops, cleanup and runtime limits.
  Re-enable keeps the disabled version and uses the current activation policy.
- [x] Home notifications support urgent delivery, quiet hours, cooldowns
  and a daily digest with a 30-day notification history.
- [x] Vacation mode replays lighting sessions from a typical evening. Preview
  the schedule and follow its decisions in the journal. Replay preserves
  session order, skips missed writes after a restart and leaves newer light
  changes alone.
- [x] Relative and toggle writes save absolute targets before execution. Cleanup
  has a separate deadline and yields to newer runs. A circuit breaker disable
  requires a one-tap approval against the exact version.
- [ ] Add Homeyy controls for the new workflow steps, notification history and
  replay preview.

## Room occupancy evidence and person presence (2026-12-08)

- [x] Opt-in room occupancy combines weekday and weekend rhythms, sensor reports,
  and manual light or switch changes. A stuck detection opens a Home issue.
- [x] A configurable person-home variable gates motion while away and journals
  dog activity. Manual room holds survive restarts and end when the person leaves.

## Home journal playback (2026-12-22)

- `home_day` reconstructs a local day's lamp levels, room visits and timeline
  moments with elapsed minutes that distinguish repeated times on DST days.
- `home_timing_replay` compares occupancy off delays against recorded visits
  and reports where the historical delay had to be assumed.

## Home journal, rhythms and learning (2026-12-07)

- [x] The home journal records attributed HomeRelay changes, occupancy sessions,
  house events and variables, routine outcomes, overrides and issue transitions.
  Switchboard keeps detail for 24 months and compacts older rows into monthly totals.
- [x] An unattributed device report can confirm one accepted routine write to the
  same accessory, characteristic and value within 60 seconds. Inferred writes
  are excluded from manual learning, presence and adaptive-scene hand changes.
- [x] Nightly statistics compute weekday and weekend occupancy rhythms, typical
  routine times and suggestions with journal evidence. Silent occupancy sensors
  appear in Home issues. Suggested changes use the existing policy and approval paths.
- [ ] Surface activity, room rhythms and suggestion feedback in Homeyy.

## Home routine activation and issues (2026-12-07)

- [x] Pending routine and house model versions can be approved with one Server
  app tap. Owner-level routine proposals file a Slate ask automatically.
- [x] The owner can grant `routines:activate` for low-risk versions. Switchboard
  records who activated each version, notifies the owner and checks write targets
  again at runtime.
- [x] The Home issues list tracks batteries, reachability, missing state and
  routine failures alongside manual reports. Automatic issues resolve on
  recovery and battery notifications are limited to one per week per accessory.

## Agent presence and coordination (2026-12-06)

- [x] Claude Code and Codex session hooks register and refresh presence, show
  inbox previews, and release claims at exit. Local tools also support helper
  sessions, overlapping claims and direct, card, repo, or broadcast messages.
  Process start times detect reused PIDs, and stale sessions lose their claims.
- [x] `ops_capacity` reads simulator leases, jobs, waiters and governor pressure
  from file snapshots. Coordination uses existing board scopes. Capacity uses
  the existing ops read scope.

## Functional privacy wedge detection (2026-11-29)

- [x] `privacy-prompts` scans configured external volume roots in fresh children
  every five minutes, with a 20-second timeout and cancellation cleanup. Timeout
  and EINTR signal a wedge; denials are unknown and unmounted volumes are skipped.
  Three consecutive fresh wedged samples page; working reads send one recovery.
  Unified-log watchdog counts are optional context only.
- [x] Opt-in `monitor.privacy_reset` creates a deduplicated Slate confirm action
  for `privacy-reset` through Core policy/audit. No ask while the helper is
  unavailable; root execution still needs the owner's phone signature. Disabled
  by default: the owner must configure a volume list, client and card, ensure that
  client has `board:write` / `elevate:request` and allowlist the card's repo.
  Fake filesystem/process/helper/Gitea coverage; no live configuration changes.

## MCP skills extension (2026-11-28)

- [x] Switchboard's skills are also served through the MCP skills extension (`io.modelcontextprotocol/skills` beta):
  `skills/list`, `skills/get` (`skill://<name>/SKILL.md`), and `resources/read`, with sha256 digests and sizes, beside the
  existing prompts and `switchboard://` resources.

## Weekly papercuts (2026-11-26)

- [x] Plex sessions add `episode_title` (the bare episode name) beside the unchanged
  "Show - Episode" `title`, rating keys, episode numbers, bandwidth and LAN/WAN state.
- [x] PR landing forwards explicit `allow_no_checks` to the existing merge gate;
  absent checks still require a base branch without PR workflows. Fake-Gitea
  tests cover opt-in, default denial and workflow/check refusal.

## Phone-approved root commands

- [x] Signed native helper relay: recipe/custom asks, exact signing bytes, file-hash
  updates, public-key pairing, durable running receipts and restart recovery.
  Four `elevate_*` tools, scoped owner answering, informational doctor check and
  fake Unix-socket/Gitea coverage. No deployment or live policy/config changes.
  The Server app must sign decoded `sign_payload` bytes with its paired Secure
  Enclave key and send the DER signature in `board_answer.answer.signature`.
- [x] Live since 2026-11-26: one-step setup (the app pairs, macOS's own password box
  installs the helper pinned to that key), 29 recipes, `grant_scopes` asks; the first
  approved command (privacy-reset) cleared a stalled tccd from the phone.

## Secret hand-over

- [x] `kind: "secret"` asks: the owner's answer is written straight to an allowlisted
  login Keychain item (`homelab.*`) or 0600 file under `secrets/handover/`, verified,
  and recorded only as provided. Never in Gitea, SQLite, audit (secret-named keys are
  redacted before hashing), outputs (no `secret` in output schemas) or argv. The
  allowlist (`handover.yaml`) is re-read on every use; `add_secret_destination` confirm
  actions add to it. Design and threat model: [SECRET_HANDOVER.md](SECRET_HANDOVER.md).
- [ ] Server app secure field for secret asks (Cortex passes `secret` through).
- [ ] Optional end-to-end encryption to a per-ask key, so Cortex and the tunnel edge
  only see ciphertext.

## Slate board

- [x] Shared Gitea user-project board: bounded grouped reads, card discussions,
  duplicate-guarded adds, claims, owner asks and Done/issue-state reconciliation.
  Board scopes and Git repo allowlists gate writes; local SQLite keeps actor notes.
  Five-minute discovery cache, workflow skill and bounded Claude session context;
  fake-Gitea coverage, with no live writes or private policy changes.
- [x] Keeping the board moving (2026-11-26): claims clear when a card leaves In
  progress, the session brief shows every column with idle ages (Codex too), and
  `scripts/card-wrapup.sh` is a Claude/Codex Stop hook that stops an agent once when
  a card it claimed has no later comment or move. homelab-ops `slate.steward` resumes
  answered asks, releases 48 h claims, closes merged cards and starts two Up next
  cards a night.

- [x] Structured Slate asks: confirm, choice, text and typed forms; local waits,
  withdrawal, bounded open/recent-answer reads and session briefs. Owner-surface
  answers use the separate `board:answer` scope and never grant permissions.
  Fake-Gitea tests only; enabling the Server app surface and private scope remains
  owner work, outside this change.

- [x] Optional Siri/Things project capture into Ideas: 20-item batches, durable
  receipts before completion, native-client reads and policy-checked completions.
  Monitor interval gating survives restarts; system audit and on-demand
  `board_import_things` cover retries. Existing view reads are bounded at 200 rows
  each; a future project-filtered backend endpoint would avoid view-limit starvation.

## Phase 3: everyday writes

- [x] `media_request_movie` / `media_request_show` via Overseerr; preflight details,
  durable duplicate protection by kind/TMDB ID, scope and explicit TMDB allowlists.
  Search/disambiguation workflow documented; live writes remain owner verification.
- [x] `home_run_scene` / `home_set` through HomeRelay with separate control token,
  stable IDs, allow_all_safe plus deny lists; secure variants require explicit
  secure IDs and approval. Thermostats use safe control scope. Opaque scene contents
  cannot be classified; owner scene review and live write verification remain.
- [x] Engine-owned room scenes with variants, dusk curves and settings, coverage
  issues, journal snapshots and undo. Workflows run scenes through policy-checked
  device writes. HomeRelay projects current looks into Apple Home, and
  `home_list` supports filtered pages over the complete inventory. Existing
  Apple Home scenes require low-risk, allowlisted actions and receive a backup
  before their first edit. Restoring the backup suspends sync for that model.
- [ ] HomeRelay identifies scenes it runs through its API. Verify direct Home app
  and Siri scene attribution when HomeKit exposes enough information to identify
  those runs.
- [x] Native Swift 6 EventKit app, private same-UID socket, build/sign script and
  uninstalled GUI LaunchAgent template. Calendar/list discovery, 31-day native
  reads with IDs/due dates; allowlisted
  `calendar_create_event`, `reminders_add`, `reminders_complete`; local owner
  access CLI and doctor TCC reporting. Fake-socket and native validation tests.
- [ ] Owner deployment with stable signing identity, GUI LaunchAgent installation,
  TCC grants, policy allowlist selection and real-client write verification.
  Existing-event editing and deletion remain outside this phase.
- [x] Federate the seven existing `orb_*` tools and MCP event methods through
  Switchboard, with per-client token mappings, `orb:use`, action allowlists,
  private catalog caching, redacted audit and doctor diagnostics. Orb hub retains
  webhook delivery and subscription ownership; local tools survive hub outages.
- [x] Document the stable-release Dot tunnel switch, verification, plugin Refresh
  and rollback in [DOT.md](DOT.md). Fake-upstream HTTP/stdio tests cover both eras.
- [ ] Owner deploys the release, provisions/merges private config and policy,
  repoints the existing tunnel, refreshes ChatGPT and verifies real Orb events.
- [x] Things 3 task reads, project/area discovery, standard adds and single-to-do
  completion in the existing helper (bundle identity retained). Fixed compiled
  AppleScript handlers use descriptor parameters; task policy deny lists and
  current project/area checks gate writes. Separate disabled Things backend,
  local owner Automation access CLI, doctor, task skill and fake-socket/native tests.
- [ ] Native checklist and Evening adds: installed Things AppleScript dictionary
  exposes neither. These inputs fail `things_unsupported` before creation; a
  documented add-only URL bridge would require a separate implementation decision.
- [ ] Owner enables Things, merges task scopes/allowlists, rebuilds with the same
  signing identity, grants Automation and verifies real reads/writes. No live
  Things operation or access prompt was performed during development.
- Verify each real client registration, Dot's confirmation UI and Dot-started
  local Codex MCP visibility. Dedicated hub identity for Switchboard notifications.

## Owner context and weather

- [x] `context_get` derives a shared owner profile from existing read backends,
  system timezone, config and policy; per-section provenance/unavailability,
  five-minute discovery cache, live policy/defaults and SQLite aliases/preferences.
- [x] Read-only `context_resolve`: aliases, exact names, room/category groups and
  conservative fuzzy candidates; bounded results, ambiguity and discovery limits.
  Fresh alias target validation, shared storage caps, scopes and fake-backend tests.
  Preferences explicitly never change permissions, scopes, allowlists or approvals.
- [x] NWS home observations, daily/hourly forecasts and bounded active alerts;
  dedicated credential-free HTTPS client, fixed allowlisted origin, bounded redirects,
  timeout/body limits, per-endpoint caches and stale fallback with age. Fake NWS
  tests cover redirects, oversized responses, cache recovery and alert truncation.
- [ ] Owner merges intended private weather/context scopes and config and deploys
  through the reviewed release flow. No private config changes, deployment or live
  backend mutations were performed in the context/weather worktree.

## Phase 4: long jobs and events

- [x] `media_compress` (approval), `media_compress_status` and local
  `media_compress_list` implemented behind the disabled `backends.media_compress`
  flag against the media-ctrl owner's agreed `compress_request.py` contract.
  Fixed argv, scrubbed environment, bounded output/timeout, private durable receipts,
  per-client status/list ownership and policy library roots are fake-script tested.
  Doctor checks files only and never invokes admission. Managed lanes own eligibility,
  VMAF testing and installation; skipped with a reason is normal.
- [ ] Enable only after media-ctrl's `compress_request.py` merges. Owner reviews
  interpreter/script/state paths, `compress_roots` and private client scopes, then
  deploys a reviewed release and enables the backend in private config. No live
  admission or downstream lane/installer behavior has been verified by this build.
  The CLI is idempotent for open requests; status/list use its receipt IDs rather
  than Switchboard job handles. Cancellation and events remain future contracts.
- Resume-aware job handlers and upstream cancellation contracts, consistent
  interrupted-job recovery and progress. No current handler promises resume.
- Reuse `orb_mcp` events, signed webhook and outbox code as a shared package for
  Switchboard's own events (Orb's existing events are already federated);
  do not independently rewrite it. It was inspected for style, not ported in Phase 2.
- Add `approval.requested`, `media.available`, `compression.completed` and
  `download.stalled`, plus authenticated Orb answer resolution that verifies the
  originating grant and treats dismissal, expiry and silence as denial.

## Phase 5: watch capabilities and consolidation

- [x] Switchboard-owned `ops_health` probes replace the retiring :8050 aggregator:
  validated literal loopback/RFC1918 targets, credential-free concurrent GETs,
  3-second deadlines, 15-second single-flight cache, compact status/count/latency
  output and configured probe count in doctor. Legacy `backends.health` is accepted
  but unused. Cortex dashboard identity is limited to `ops:read` in example policy.
  Owner deployment and adding the probe list to private config remain outstanding.

- [x] Plex On Deck, recently added and bounded unwatched candidate pools; Tautulli
  multi-user history and privacy-filtered playback. All require `media:read`.
- [x] Explicit-request Plex watched/unwatched writes with numeric rating-key
  validation, `media:watch_state`, independent `allowlists.plex.rating_keys`,
  deny precedence, policy recheck and metadata readback. Concurrent duplicates
  are serialized and already-matching states do not scrobble again.
- [x] Read only the owner-published Media Doctor version-1 maintenance snapshot;
  compact queue/work-lane/install/attention fields, private-file validation,
  timestamp/age and 15-minute stale reporting. No planner/internal access.
- [x] Port library-grounded recommendations and authoritative owner corrections
  into `skills/switchboard-watch`, with tool-only evidence and explicit writes.
  Fake Plex/Tautulli and private-snapshot tests cover contracts, policy and errors.
- [ ] Owner provisions Plex/Tautulli files, merges private config and the new scope
  for intended clients, selects exact Plex rating-key allowlists, then deploys
  through the reviewed release flow and verifies account identity and behavior.
  No live Plex/Tautulli calls or maintenance writes were made in this worktree.

- One skill source linked to all clients; remove duplicates only after review.
- Tagged-release deployment, CI and drift auditing through the deployment control plane.
- Migrate clients to shared capabilities after parity checks.
- Knowledge/recipes keep their own authorities; register centrally without copying logic.
- Finance/trading and generic exec/raw HTTP remain excluded permanently.


## Continuous monitoring and alerts

- [x] RFC1918 GET probes through the existing native helper; app name/bundle ID
  retained, Local Network usage description, closed native URL validation,
  credential/cache/cookie-free URLSession, no redirects or response bodies.
  Owner-only `sb net request-access`; permission/unavailable-helper results are
  `unknown`, preserving incident counters. Loopback remains direct.
- [x] Server lifecycle monitoring with fresh cache-updating runs; persistent
  thresholds, incidents, reminders and recovery duration. Unknown freezes counters;
  all-fail cycles with a loopback witness use one host incident. Per-probe opt-out.
- [x] Transactional SQLite outbox, incident/kind dedupe, restart persistence,
  bounded retry/backoff and 24-hour failure. HTTPS ntfy and verified STARTTLS SMTP
  async delivery with a cancellable 30-second total deadline; host allowlists, private file rechecks and redacted error codes.
  `ops_alerts_status`, owner example `ops:admin` for `ops_alerts_test`, doctor cycle
  age/channel checks, fake sockets/HTTPS/SMTP and native validation tests.
- [ ] Owner rebuilds native helper using the existing stable signing identity,
  grants Local Network permission, provisions 0600 channel files, enables monitoring
  and merges `ops:admin` for owner in private policy, then deploys through the
  release flow. Verify test notification delivery and LAN reachability afterward.
  Development used only fakes; no private configuration, live service mutations,
  commit or deployment occurred in this worktree. External dead-man monitoring of
  the Mac/service itself remains a separate operational concern.

## Tool contract standardization (2026-11-03)

- [x] Canonical underscore names across local adapters, catalog, audit, feedback
  and skills; dotted aliases retain policy and exact approval bindings, including
  grants persisted before migration. Scopes and Orb contracts stay unchanged.
- [x] Shared result envelope with existing status, normalized outcome, UTC as_of,
  source, list truncation/effective limits, and retryable structured errors.
  Closed advertised schemas cover initial approval replies and selected fields.
- [x] Intent-based descriptions and bounded external display text sanitization.
  Prompt-injection regressions prove media/calendar/task reads create no writes
  or approvals; Orb federation preserves its upstream text/contracts.
- [x] Fixed integer Plex year/season/episode handling and legacy initialize
  advertising unserved events.
- [x] Preserve Seerr percent-encoded queries and status 4/5/6/7 regressions,
  successful-result schema validation and catalog list_changed coverage.
- [ ] Orb card approval replies remains separate: provisioning
  a hub identity and a verified resolver require owner-controlled setup.


## Review fixes and planned maintenance (2026-11-03)

- [x] Compression authorizes the target before admission. For a TMDB ID, Switchboard
  reads the movie's library folder from media-api (read-only) and checks it against
  `compress_roots` before `admit` runs; a movie not in the library returns not_found
  without calling media-ctrl. The receipt path is re-checked afterwards.
- [x] Calendar/reminder writes use one resource-policy snapshot, subtract explicit
  denials and reject an empty effective list before calling the native helper.
- [x] Recovery supersedes pending outage/reminder rows atomically; host recovery and
  reminders have correct Up/Still down messages. Terminal outbox rows retain 14 days
  of dedupe history, pruned at most hourly; monitor state stays bounded by probe names.
- [x] Native requests have 10-second execution deadlines (180 seconds for access
  prompts), disconnect cancellation, single-completion guards and one admission
  release. EventKit reminder fetch tokens and URLSession work cancel; synchronous
  AppleScript waits also carry a 10-second Apple Event timeout. Uncancellable OS
  permission dialogs may remain visible after the request ends.
- [x] SMTP uses asyncio streams, mandatory verified STARTTLS and authenticated
  delivery under one 30-second deadline; timeout/cancellation closes the transport.
- [x] Undeterminable legacy JSON-RPC error IDs are null across HTTP and stdio;
  modern 2026-07-28 errors retain omission behavior.
- [x] Persisted `ops_alerts_silence` / `ops_alerts_unsilence` planned maintenance
  controls (`ops:silence`, example clients except Cortex), active-silence status and
  audit attribution. State tracking continues, expiry alerts fresh, and previously
  delivered incidents still recover. Private policy/config remain owner-controlled.
- [x] Regression tests use fake backends/servers and never mutate live services.


## PlayStation 5 (2026-11-06)

- [x] `console_status` (home:read), `console_wake` / `console_standby` (new
  `console:control`), served by the Pi agent's `ps5` verb; helper and Python validate
  the closed `ps5 status|wake|standby` grammar.
- [ ] Owner runs `scripts/owner-setup-ps5.sh`: Pi agent v3, playactor, PSN + Link Device
  pairing, `console:control` grants (incl. Cortex).
- [x] Owner ran the setup; paired and granted (2026-11-06).
- [x] PS5Upload engine (loopback :19113, `backends.ps5upload`): hardware details and the
  open title in `console_status`, `console_games`, `console_launch`, `console_close`.
  Fixed routes only; never its shell, files, payloads, cheats, fan, reboot or raw call.
  Launch takes CUSA/PPSA IDs only (best effort: homebrew can reuse one).
- [ ] The engine only runs while the PS5Upload desktop app is open; a login item (owner's
  call) keeps details available. Doctor reports a closed app as `not_running` (optional),
  not as a Switchboard fault (switchboard#35).
- [ ] Later: expose the PS5 to Apple Home (homebridge-playstation) if the owner wants Siri.

## Next directions (design: agent-capability-layer/NEXT-DIRECTIONS.md)

Order: A audit v2 → B events → C routines, with D shared memory and E per-client tool
profiles alongside; light evals (F) follow E.

- [x] **A. Audit v2 (2026-11-06).**
  - **Rows and context:** typed `audit_log` rows replace one-JSON-per-row `audit` (migrated once on start).
    `Execution` context carries trace/span (from `_meta.traceparent`), the `switchboard/session` and
    `switchboard/turn` hints, MCP clientInfo, origin and causation.
  - **Arguments:** short scalars are stored verbatim, long text as `{len, sha256}`, secret-shaped
    values redacted in any field (`secretscan.py`), and `Capability.audit_hash_fields` forces hashing.
  - **Integrity:** a SHA-256 hash chain, with `sb audit verify`, `/v1/audit/verify` and the doctor's
    `audit_chain` check.
  - **Housekeeping:** hourly maintenance writes daily anchors, rotates the JSONL daily, and after 180
    days rolls rows up and prunes them behind a prune anchor.
  - **Tools:** `audit_query`, `audit_trace` and `audit_digest`. `audit:read` covers own calls,
    `audit:read_all` every client; grants are in `scripts/owner-grant-agent-access.sh`.
  - **Wrappers:** `sb` forwards `SWITCHBOARD_SESSION`/`SWITCHBOARD_TURN`/`TRACEPARENT` as headers.
- [ ] Off-box anchoring of daily audit heads, e.g. to the Pi or Gitea. The chain only catches edits
  from someone who cannot rewrite the whole database.
- [x] C1 routines for the home (2026-11-06): YAML language, validator, hash-bound owner
  approval, executor with journal and restart resume, HomeRelay event stream with resume,
  device/held/reachability/time/every/sun/manual triggers. Plan:
  `docs/home-automation/PLAN.md` in the owner's workspace.
- [x] House model (2026-12-07): hash-approved variables and named events, persisted values and
  history, sensor occupancy holds, and periods with cloud-aware light boundaries. Routines can trigger
  on and change these values or use setting references in waits and Home actions.
- [ ] B1 events (Switchboard's own event log for routines' `event:` triggers), C2 (`ask`
  on the Orb, `wait_for`, `classify`), E1 tool profiles: see the design doc.

## Phase 18: storage health

- [x] Opt-in `storage_status` / `storage_history` under `ops:read`, including cortex:
  physical NVMe/USB SMART with standby-safe six-hour cache, native mount discovery
  tied to physical-store APFS references, shared container fill, hourly SQLite
  history (35 days), seven-day least-squares forecast and monitor incidents/silences.
  Remote fill reuses snapshot; doctor, owner-only SMART enable script and fake fixtures.
- [x] Owner reviewed private config, enabled storage/monitor channels and deployed
  (live since 2026-11). APFS backup roles remain unknown with physical-only diskutil
  discovery; legacy Time Machine directories are detected. No live drive mutation.
## Git workflows

- [x] `git_*` tools for Gitea repositories, PRs, exact-commit CI and redacted job
  logs; allowlisted PR creation/comments/merge, CI reruns and annotated release
  tags. CI gates and SHA pinning prevent unchecked merges/tags. Local status uses
  fixed read-only Git commands and realpath-constrained roots/worktrees.
- [x] Gitea backend, local roots and write-repository allowlist provisioned by the
  owner and deployed (in daily use since 2026-11).
- [x] `git_pr_land` (2026-11-24): one job rebases, waits for CI, re-runs failed jobs
  only once host pressure is no longer critical, and merges through the same gates.
  `git_ci_rerun` re-runs the whole run when nothing failed and flags stale replays;
  `git_ci_runs` filters by event and commit.
- [ ] `git_ci_cancel` for runs stuck in progress (papercut iss_eb2f37d0e49c); orphaned
  runs from 2026-08 had to be cancelled by hand.

## Phase 19: shared agent memory

- [x] **D1:** opt-in SQLite memory, append-only history, Porter FTS5 and optional
  trigram search; provenance, domain read gating, trust-based proposals, duplicate
  checks, secret rejection and daily caps. Briefs include existing context preferences
  without migrating them. MCP resources and notes on service/home/media/console/storage
  tools use the same read boundaries. Owner review, retraction, supersession,
  90/180-day stale flags, 14-day proposal expiry and doctor counts are included.
- [x] **D2 import/export:** owner CLI review and rollback by source, deterministic
  active-record Markdown mirror, fixture-tested Claude note import with links and
  hash idempotency; bulk proposal import for Dot. No transcript mining.
- [x] **D2 maintenance:** deterministic nightly tidy records duplicates, preference/link
  contradictions, stale/unused facts and proposal backlog as owner-resolved findings;
  no automatic memory edits. One configured-hour daily digest uses the existing outbox.
- [x] **D2 reflection:** bounded, redacted, domain-gated `memory_reflect_input`, exact
  recent evidence validation for dream imports, a minimal `dream` identity and an
  owner-installed read-only delegate runner with quota fallback. No model calls in Core.
- [x] **Automatic delivery:** explicit registry subjects cover entity tools and future
  registrations are guarded; notes schemas are central. Shell briefs and the optional
  Claude SessionStart hook complement MCP briefs/resources. Usage stats and doctor
  include delivered notes, write landing statuses, findings and maintenance times.
- [x] Owner enabled memory and granted scopes (live; session briefs carry it).

## Mac, network and agent upkeep (2026-11-22 to 11-25)

- [x] Apple Notes read-only search and read through the signed native helper
  (`notes_apple_*`, scope `apple_notes:read`); one `whose` query per search.
- [x] The native helper records its source tree and `deploy.sh` rebuilds and swaps it
  when that changes, so a new helper method can't silently answer "invalid request".
- [x] Host-pressure monitor probe: kernel memory pressure and load per core; `busy`
  shows in status, `critical` pages after ten minutes.
- [x] Privacy-prompts monitor probe: macOS permission (TCC) checks timing out in the
  unified log, read in the background every five minutes; pages after fifteen minutes
  with what is blocked and the fix (a wedged `tccd` needs a restart, not an answer).
- [x] Homebrew tools: outdated inventory (majors, held and pinned marked, tap-qualified
  names), refresh, safe single-package upgrade, approval-tier held/major upgrade.
- [x] Cloudflare tunnel tools: per-route origin and public probes (path-limited routes
  probed at their path), approval-tier route add/remove with validation, backup and rollback.
- [x] AdGuard Home: query log (all/blocked, search), custom rules and filter lists,
  allow/block/remove a domain, filter refresh, through Pi agent v5.
- [x] Agent rules: file papercuts the moment a tool fights you; finish each task with
  one result comment on its card; read the owner's platform map before adding things.
- [x] Agent rules block cut from 8.3 to 4.9 KB (it loads in every session of every agent):
  limits the tools already state and ask details the board skill carries are gone, and
  the block syncs into global files only, not a workspace file on top of them.
- [x] README tool counts are tested against the registry, so they can't drift.
- [x] Reliability (2026-11-26): titles with an apostrophe (India's Got Latent) reach
  Seerr search percent-encoded, so `media_search` and `media_show_detail` stop failing
  on them; doctor reports the closed PS5Upload app as optional `not_running`.
- [ ] One weekly upkeep report (owner workspace, homelab-ops) for things that can't
  update themselves (held Homebrew packages, OpenClaw, Docker images, *arr apps, macOS,
  Pi reboots, drift audit), approved per item from the Server app.

## Remote front door (disabled by default)

- [x] Separate loopback OAuth listener, exact Host/Origin checks, discovery,
  allowlisted DCR/CIMD, S256 PKCE and resource-bound opaque tokens.
- [x] Owner CLI and phone pairing approval, policy-bound `remote` identity,
  refresh rotation/reuse revocation, grant audit context and doctor counts.
- [ ] Owner: review private policy and enable the public listener.
- [ ] Owner: route the HTTPS tunnel hostname to 127.0.0.1:18801.
- [ ] Owner: complete and verify the first hosted-app sign-in on the phone.

Setup, limits and restart behavior: [REMOTE.md](REMOTE.md).
