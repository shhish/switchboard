<div align="center">

# Switchboard

**One place to connect my AI agents to things, and decide what each one may do.**

[![MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.13+-3776AB?style=flat-square&logo=python&logoColor=white)
![macOS](https://img.shields.io/badge/macOS-host-000000?style=flat-square&logo=apple&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-server-8A2BE2?style=flat-square)
![256 tools](https://img.shields.io/badge/tools-256-success?style=flat-square)

[Permissions](#permissions) · [Add your own](#add-your-own) · [What I've connected](#what-ive-connected) · [All 256 tools](docs/CAPABILITIES.md)

</div>

I use Claude, Codex, ChatGPT and a couple of others, and I want all of them to be able to do things for me. The usual way is to connect each app to each AI, and do it all again when the next one comes out.

Switchboard sits between the agents and the things you want them to use. Connect something once, decide what each agent may do with it, and see what they did.

What you connect is up to you. Mine runs my house, media server, to-dos and code, because that's what I have. Yours could be a work database or a ticket queue.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/how-it-fits-dark.svg">
    <img src="docs/readme/how-it-fits-light.svg" alt="Claude Code, Codex, ChatGPT, any other MCP client and your own scripts call Switchboard on your Mac, which applies policy and approvals, runs 256 typed tools, keeps an audit log and shared names, and reaches any MCP server you add plus Plex, Apple Home, Things 3, Gitea, and the Mac mini and Raspberry Pi." width="100%">
  </picture>
</p>

## Permissions

- **One token per agent.** Name them what you like. A read-only reviewer can't change anything. My phone assistant can dim the lights but can't unlock the door by itself.
- **Three levels.** A tool is `read`, `write` or `approval`. Approval means it stops and asks me first.
- **Approvals are exact.** A yes covers one agent, one tool and one set of arguments, once, then expires.
- **The policy is a file you own.** Anything it doesn't mention is refused.
- **Every call is logged**, with which agent made it and what led to it.
- **Credentials stay in owner-only files.** The agents never see them.
- **The built-in tools have no `exec`.** No shell, no raw HTTP passthrough, no Docker socket, no reboot, and nothing to do with money. A server you add can do whatever its tools do, so share only the ones you want.

More in the [security model](docs/SECURITY.md).

## Add your own

You can add an [MCP](https://modelcontextprotocol.io) server that runs on your machine or at an HTTPS address. The ones that need a browser sign-in don't work yet. This sets up Switchboard with one of them, Microsoft's public docs server, which needs no account.

```sh
git clone https://github.com/shhish/switchboard && cd switchboard
python3 -m venv .venv && .venv/bin/pip install -e .
mkdir -m 700 -p ~/.config/switchboard
```

Say what to connect, in `~/.config/switchboard/config.yaml`:

```yaml
mcp_servers:
  docs:
    url: https://learn.microsoft.com/api/mcp
    about: Microsoft's documentation
```

Say who may use it, in `~/.config/switchboard/policy.yaml`:

```yaml
clients:
  owner:
    scopes: [ops:read]
  claude:
    scopes: [docs:read]
```

Then look at what the server offers, share it, and try it as that agent:

```sh
chmod 600 ~/.config/switchboard/*.yaml
.venv/bin/sb token create owner
.venv/bin/sb token create claude
.venv/bin/sb mcp list docs
.venv/bin/sb mcp share docs --all --as read
.venv/bin/sb serve &
.venv/bin/sb --client claude call docs_microsoft_docs_search --json '{"query": "hello world"}'
```

- **Nothing is shared until you share it.** Leave out `--as` and every call to that tool waits for your yes (`sb approve <id>`).
- **If a tool changes after you shared it**, even just its description, it is switched off until you've looked again.
- **A local server** takes `command: [/path/to/server]` instead of `url`, and its keys go in files, never in the config.

To connect an agent, add `sb mcp-stdio --client <agent>` to it as an MCP server. [Setup](docs/SETUP.md) has the rest: credentials, running it in the background, the built-in tools, monitoring and rollback.

## What I've connected

These are the ones I built for my own setup, and they come with it. My agents all get the same 256 tools. Turn on the ones you use, or none of them. There's more about each one [further down](#more-about-each-one).

| Area | What it does |
| --- | --- |
| **Servers**<br/><sub>`ops_*` · 22 tools</sub> | Health checks every minute, alerts, logs, restarts and Homebrew updates for a Mac and a Raspberry Pi. |
| **Disks**<br/><sub>`storage_*` · 3 tools</sub> | Free space, what fills a disk, days until full, and SMART warnings. |
| **Movies and TV**<br/><sub>`media_*` · 18 tools</sub> | Plex, Seerr and Tautulli: find, request, continue, and see what is playing where. |
| **Home**<br/><sub>`home_*` `routines_*` · 56 tools</sub> | Apple Home lights, scenes and locks, plus routines an agent drafts and you approve. |
| **Vacuum**<br/><sub>`vacuum_*` · 6 tools</sub> | A Roborock by room name: start, pause, dock, map, history and worn parts. |
| **PlayStation**<br/><sub>`console_*` · 6 tools</sub> | PS5 on, off, temperature and storage; launch or close a game. |
| **Music**<br/><sub>`music_*` · 16 tools</sub> | Apple Music library reports, playlists, smart playlists, artwork and playback. |
| **To-dos and calendar**<br/><sub>`tasks_*` `reminders_*` `calendar_*` · 20 tools</sub> | Things 3, Apple Reminders and Calendar: read, add, edit, complete. |
| **Notes, recipes and books**<br/><sub>`notes_*` `recipes_*` `books_*` `context_*` · 15 tools</sub> | Apple Notes, an Obsidian vault, recipes and books, and your own names for things. |
| **Network**<br/><sub>`dns_*` · 9 tools</sub> | AdGuard Home: what it blocked and for whom, allow or block a domain, pause it. |
| **Weather**<br/><sub>`weather_*` · 4 tools</sub> | Now, hourly, 7-day and alerts from the US National Weather Service. |
| **Code**<br/><sub>`git_*` · 14 tools</sub> | Gitea pull requests, CI logs and release tags; one call rebases, waits for CI and merges. |
| **A shared board**<br/><sub>`board_*` `agents_*` · 20 tools</sub> | One board for me and the agents, so two of them don't edit the same thing at once. |
| **Memory**<br/><sub>`memory_*` · 11 tools</sub> | Things one of them learned that the others should know. |
| **What the agents did**<br/><sub>`audit_*` `alerts_*` `jobs_*` · 9 tools</sub> | A log of every call, and what led to it. |

> [!NOTE]
> I also use two iPhone apps of mine with it that aren't public: Server, for approving things with Face ID, and Duet, for to-dos. Without them, approve with `sb approve <id>` on the Mac, and leave `duet_*` and `elevate_*` out of your policy.

**What using it looks like**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/chat-dark.svg">
    <img src="docs/readme/chat-light.svg" alt="A real Claude Code chat using Switchboard: all 26 services up, the PS5 in rest mode, and three new Plex arrivals." width="760">
  </picture>
</p>
<p align="center"><sub>A real conversation through Switchboard on 6 November 2026, lightly trimmed.</sub></p>

Other things I can ask:

| You say… | …the agent calls | What happens |
| --- | --- | --- |
| *"Turn on the PS5 and start Astro Bot"* | `console_wake` → `console_launch` | The console wakes from rest and the game boots |
| *"What should we watch tonight?"* | `media_find_unwatched` | Unwatched picks from your Plex library |
| *"Tell me when Dune: Part Two is ready"* | `alerts_watch_add` | One notification on your phone when it lands in Plex |
| *"Movie mode in the living room"* | `home_run_scene` | Your Apple Home scene runs |
| *"Unlock the front door"* | `home_set_secure` | Waits for your approval, then runs once |
| *"Vacuum the kitchen"* | `vacuum_rooms` → `vacuum_clean` | The Roborock cleans that room and goes back to its dock |
| *"Pause the ad blocker for 15 minutes"* | `dns_pause` | AdGuard stops blocking, then turns itself back on |
| *"Push the dentist to-do to Friday"* | `tasks_search` → `tasks_update` | The Things 3 to-do moves |
| *"Who else is editing this repo?"* | `agents_list` | The other agent sessions, and the files each has claimed |
| *"Why did Sonarr restart at 3am?"* | `audit_trace` | The chain from the restart back to the agent that caused it |

**Works with**

![Claude Code](https://img.shields.io/badge/Claude_Code-D97757?style=flat-square&logo=claude&logoColor=white)
![Codex](https://img.shields.io/badge/Codex-10A37F?style=flat-square)
![Antigravity](https://img.shields.io/badge/Antigravity-8E75B2?style=flat-square&logo=googlegemini&logoColor=white)
![ChatGPT](https://img.shields.io/badge/ChatGPT_Dot-74AA9C?style=flat-square)
<br/>
![Plex](https://img.shields.io/badge/Plex-EBAF00?style=flat-square&logo=plex&logoColor=white)
![Seerr](https://img.shields.io/badge/Seerr-6366F1?style=flat-square)
![Gitea](https://img.shields.io/badge/Gitea-609926?style=flat-square&logo=gitea&logoColor=white)
![Tautulli](https://img.shields.io/badge/Tautulli-E5A00D?style=flat-square)
![Apple Home](https://img.shields.io/badge/Apple_Home-000000?style=flat-square&logo=apple&logoColor=white)
![PlayStation 5](https://img.shields.io/badge/PlayStation_5-0070D1?style=flat-square&logo=playstation&logoColor=white)
![Things 3](https://img.shields.io/badge/Things_3-2473E7?style=flat-square&logo=things&logoColor=white)
![Obsidian](https://img.shields.io/badge/Obsidian-7C3AED?style=flat-square&logo=obsidian&logoColor=white)
![Roborock](https://img.shields.io/badge/Roborock-C8102E?style=flat-square)
![Raspberry Pi](https://img.shields.io/badge/Raspberry_Pi-A22846?style=flat-square&logo=raspberrypi&logoColor=white)
![AdGuard Home](https://img.shields.io/badge/AdGuard_Home-68BC71?style=flat-square&logo=adguard&logoColor=white)
![ntfy](https://img.shields.io/badge/ntfy-317F6F?style=flat-square&logo=ntfy&logoColor=white)

Hosted Claude and ChatGPT can connect through an optional [OAuth front door](docs/REMOTE.md), with each sign-in approved on your phone. It is off by default.

They also share what they know. If I explain once what I mean by "the bedroom lights", every one of them knows. Deploying links the [skills](skills/) and one [rules block](docs/agent-rules.md) into Claude Code, Codex and Antigravity, so a new agent gets the tools and the house rules in one step.

## More about each one

<details>
<summary><b>Servers</b> · <code>ops_*</code></summary>

- **Health checks** every minute, with alerts to your phone (ntfy) and email. Each check has its own timeout and threshold, so a slow USB-disk service doesn't page you at 2am. A service that refuses connections pages within minutes; one that only answers slowly (a busy Mac) has to stay stuck for 10 minutes first. Disk warnings repeat once a day, not every few hours. Silences end by themselves when the service recovers.
- **A dead-man heartbeat** to a second machine, so you still hear about it when the whole server dies.
- **Logs, status, CPU, memory, swap and disk** for launchd jobs, Docker containers and apps, with secrets stripped from log lines.
- **Disk health:** shared APFS container space, hourly fill charts and seven-day forecasts. Optional free-space floors keep a 90%-full 14 TB disk with a terabyte left from paging you, and a warning that turns critical sends a fresh alert. SMART warnings cover failing health, new bad sectors, NVMe wear and hot HDDs; sleeping drives stay asleep during SMART reads.
- **Restarts** of allowlisted services, which silence their own alerts and respect a cooldown. Optionally the monitor restarts a hung service by itself (three tries per outage, 15 minutes apart), so a process that is alive but not answering doesn't stay down until someone notices.
- **Mac pressure alerts** when the kernel reports critical memory pressure or load per core passes 10 for ten minutes (a busy Mac shows in status without paging you), with recovery notices and maintenance silences. Check pressure before builds or QA; swap usage is informational.
- **Stuck macOS privacy checks** page you when fresh processes find external drives wedged on three consecutive five-minute checks. An optional Slate ask lets you approve a reset in the Server app with Face ID, without a reboot.
- **A Raspberry Pi as a second host** over SSH, with a key that can only run a fixed set of commands: status, logs, DNS / Tailscale / uptime checks, allowlisted restarts. No shell, no reboot.
</details>

<details>
<summary><b>Movies and TV</b> · <code>media_*</code></summary>

- Search and request movies and shows through Seerr, so your quality profiles and routing are kept.
- Unwatched picks, continue watching, what's playing now, who watched what (Tautulli), what just arrived.
- Knows the difference between a season that has started airing and one that's only announced.
- Downloads, library and storage health, and watched-state fixes.
- Per-title compression requests, handed to a separate worker that owns the encoder.
- Media Doctor queues, repairs, space freed and estimated savings still waiting in the queue.
</details>

<details>
<summary><b>PlayStation</b> · <code>console_*</code></summary>

- Is the PS5 on, resting or off? How hot is it, how full is the SSD, what's running?
- Wake it and put it to rest with Sony's own Remote Play protocol, from the Pi on the same network.
- List installed games, then launch or close one through PS5Upload. Only real store titles can be launched; its shell and file routes are never exposed.
</details>

<details>
<summary><b>Network</b> · <code>dns_*</code></summary>

- What AdGuard Home on the Pi answered and blocked: totals, a per-day series, answer time, the most-blocked domains and the busiest devices.
- Pause blocking for 1 to 120 minutes when a site is wrongly blocked; AdGuard turns it back on by itself. Resume early anytime.
- The Pi agent signs in to AdGuard's local API with a login kept only on the Pi; Switchboard never sees it.
</details>

<details>
<summary><b>Home</b> · <code>home_*</code></summary>

- Lights, accessories and scenes through a HomeKit relay such as [HomeRelay](https://github.com/shhish/HomeRelay).
- **Adaptive scenes** apply a look room by room, flag missing lights, and save the prior state for undo. Sync the current look to Apple Home for the Home app or Siri, with a backup before replacing an eligible Apple Home scene.
- Locks, garage doors and other sensitive accessories sit on a separate allowlist, and every change needs an exact, single-use approval.
- **Routines:** agents draft them in checked YAML. Grant low-risk activation once, or approve a specific version in the Server app. Triggers: a device change or crossing, "held open for 15 minutes", offline, a time, an interval, sunrise or sunset with an offset, or a manual run. Conditions: device values, time windows, day or night, recent history ("motion in the last 10 minutes"), the weather and whether you're in a meeting. Switchboard's own outage alerts can start a routine too. Steps: set devices, run scenes, notify, wait, wait until, if/else, repeat, and any tool the routine's approved scopes allow.
  A return-home signal can start a routine while Home Presence is off. Use `scene.run` with `rooms` to select rooms and `only_on: true` to adjust devices already on. Scene runs and restores report which devices were applied, skipped or interrupted.
- **Dog walks and window advice.** Log walks from Apple Home lock and foyer activity, get a vacation sitter reminder, and use NWS forecasts for rain and window advice.
- **Home journal and learning:** See attributed device changes, room occupancy and routine outcomes. Play back a day of lighting or compare occupancy off delays using recorded visits. Switchboard computes room rhythms and proposes changes based on repeated patterns. You decide whether to accept them.
  Delayed reports that match an accepted routine write are attributed to that routine, keeping them out of manual override and presence evidence.
- **House variables and events:** routines can share house modes and settings, track room occupancy with motion sensors, follow day and night schedules, and react to named events like Bedtime.
- A routine follows HomeRelay's event stream from where it left off, so a restart misses nothing; its runs and waits survive restarts too. It never re-triggers itself on its own writes, and five failures in a row turn it off.
</details>

<details>
<summary><b>A shared board, and code</b> · <code>board_*</code> <code>agents_*</code> <code>git_*</code></summary>

- **One board** in Gitea for your ideas and the agents' work. Each card has a one-line summary, a checklist and links to pull requests, designs and builds. A merged pull request closes its card.
- **Questions for you:** yes/no, choice, text, form or plan, with pictures and evidence. The agent can wait for the answer or read it in its next session.
- **Handing over a key:** your answer goes straight into an allowlisted Keychain item or 0600 file. The board, the log and the agent only ever see "provided".
- **Sessions that know about each other:** Claude Code and Codex announce what they're doing, claim files, worktrees and cards, and leave each other messages. When a usage limit or a restart cuts several off mid-work, saying "continue" in one wakes the rest. `ops_capacity` says whether the Mac has room for another build.
- **Gitea:** pull requests, CI logs with secrets removed, and local checkout status. Landing a pull request rebases, waits for CI, retries flaky runs and merges the exact commit CI checked. A failed landing names the checks and steps that failed. `sb wait land`, `ci`, `job` or `ask` blocks until the end, so an agent runs one background command instead of polling. See [switchboard-git](skills/switchboard-git/SKILL.md).
</details>

<details>
<summary><b>Asking me first</b> · approvals and <code>elevate_*</code></summary>

- **Allow once:** a risky call returns `approval_required` with an ID. Approve it, and the agent repeats the same call; any other arguments are refused.
- **Root commands:** a small native helper runs saved recipes or one exact command, only when your iPhone's Secure Enclave has signed that request after Face ID.
- **Permission changes** an agent asks for are described by Switchboard itself, applied after your yes, and backed up.
</details>

<details>
<summary><b>Vacuum</b> · <code>vacuum_*</code></summary>

- Start a Roborock in named rooms or the whole home, pause, resume, or send it to the dock.
- Status, cleaning history, the room map, and hours left on brushes, filter and sensors.
- Tells you when it gets stuck, the tank is empty or a run is done, and can show "vacuum running" in Apple Home.
- Talks to the robot through [roborock-bridge](https://github.com/shhish/roborock-bridge), running on the same Mac.
</details>

<details>
<summary><b>To-dos and calendar</b> · <code>tasks_*</code> <code>duet_*</code> <code>reminders_*</code> <code>calendar_*</code></summary>

- **Things 3:** Today, Inbox, Upcoming, Anytime and search; add, edit (title, notes, when, deadline, project, area, tags) and complete; create projects headlessly, including while locked.
- **Duet:** read mirrored projects, open to-dos and the items inside lists. Duet on the Mac or iPhone picks up queued additions, completions, moves and list edits. Building projects can use their app’s accent and icon.
- **Reminders:** due and overdue, add (timed or all-day), edit and complete.
- **Calendar:** upcoming events and conflicts; create and edit, one occurrence of a recurring event at a time. Events with other attendees stay in the Calendar app.
- Writes only go to the lists and projects your policy allows.
</details>

<details>
<summary><b>Music</b> · <code>music_*</code></summary>

- **Apple Music:** library reports and track search, playlist edits and merges (including songs saved only to a playlist), live-updating smart playlists, ratings, artwork and playback. Deleting tracks from the library or deleting a playlist requires a one-time approval.
- **Owner setup:** deploy the signed helper, then run `scripts/owner-enable-music.sh` locally to grant Music Automation access.
</details>

<details>
<summary><b>Notes, recipes and books</b> · <code>notes_*</code> <code>recipes_*</code> <code>books_*</code> <code>context_*</code></summary>

- **Apple Notes:** read-only plaintext search and reads with separate permissions; locked and Recently Deleted notes stay excluded.
- **Notes vault:** read-only search over an Obsidian-style vault, even one in iCloud Drive. Folders you exclude (a journal, say) stay invisible.
- **Recipes:** search by ingredient, cuisine, tag or total time; read servings, ingredients and steps.
- **Books:** search and request ebooks and audiobooks through LazyLibrarian.
- **Context:** your names for things ("the bedroom TV"), stored once and used by every agent.
</details>

<details>
<summary><b>What the agents did</b> · <code>audit_*</code> <code>alerts_*</code> <code>jobs_*</code> <code>switchboard_*</code></summary>

- **A hash-chained log** of every call. `audit_trace` walks back from any action to the call, approval or routine that caused it; `audit_digest` sums up a night.
- **"Tell me when":** one-off watches that ping you once when a download lands or gets stuck.
- **Jobs** for long-running work, and approvals bound to the exact agent, tool and arguments.
- **An issue queue** where agents report broken or missing tools, and review the queue by age with filters and cursor pagination.
</details>

<details>
<summary><b>What a call looks like</b></summary>

```console
$ sb --client codex call console_status --json '{}'
{
  "outcome": "ok",
  "source": "ps5",
  "as_of": "2026-11-06T07:32:06Z",
  "console": { "found": true, "power": "awake", "firmware": "13.60", "running_title": null },
  "details": { "model": "CFI-1215A", "cpu_temp_c": 38, "ssd_temp_c": 36,
               "storage_free_bytes": 93938515968, "uptime_s": 7051 }
}
```

Every result carries `outcome`, `source` and `as_of`. `needs_approval`, `unavailable` (with `retryable`), `blocked` and `not_found` mean the same thing in every tool, so an agent learns them once.
</details>

<details>
<summary><b>Development</b></summary>

```sh
PYTHONPATH=src .venv/bin/python -m pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
PYTHONPATH=src .venv/bin/sb manifest --markdown > docs/CAPABILITIES.md
(cd native/SwitchboardEventKit && swift test --cache-path ../build/cache --disable-sandbox)
```

Tests use fake backends and temporary files, never live services. [AGENTS.md](AGENTS.md) has the rules for adding a tool and the [roadmap](docs/ROADMAP.md) has what's next. Nothing personal belongs in this repo: deployment values live in private config.
</details>

## Related projects

- **[HomeRelay](https://github.com/shhish/HomeRelay)**: how it gets to Apple Home.
- **[roborock-bridge](https://github.com/shhish/roborock-bridge)**: how it gets to the vacuum.
- **[Orb](https://github.com/shhish/orb)**: the round screen on my desk. The agents can ask me things on it.

MIT licensed, see [LICENSE](LICENSE).
