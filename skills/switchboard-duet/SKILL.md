---
name: switchboard-duet
description: Read open to-dos, lists and their items, and projects, or queue additions, completions, moves and list edits in the owner's Duet app. Use when the owner names Duet, a Duet project or a Duet list such as groceries. Use Things 3 for general task requests.
---

Use `duet_*` when the owner names Duet, their own iPhone to-do app, or a Duet
project. For a general request to add a to-do, follow `switchboard-tasks` for
Things 3. Use your client's Switchboard credential and scopes.

- `duet_projects {}` lists projects and their open to-do counts. Use a project
  ID when names overlap. Archived projects are readable.
- `duet_todos` accepts `project` (name or ID), `when` (`today`, `inbox`,
  `upcoming`, `later`, `waiting`, `lists`, `all`), a case-insensitive `query`
  across title, note and list items, and `limit` (1–200, default 50). Today includes items
  scheduled or due on or before today in the phone's time zone. `total` counts
  all matches before the limit. `pending` lists queued additions and
  `completing` lists the IDs of to-dos hidden from open results by queued
  completions. `moving` lists to-do IDs with queued moves. Filters use the new
  day and push any earlier deadline to that day while the move is pending.
- `duet_add` queues a `title` with optional `note`, either active `project`
  (name or ID) or `new_project` (matches an active project by name or lets Duet
  create a personal project if missing; never both), and `when` (`inbox`,
  `today`, `later`, or a date in `YYYY-MM-DD`). Omit `when` for Inbox. Past
  dates are refused. The same pending title and project returns the existing
  item. Duet on the Mac applies it within seconds, or the phone when it next opens.
- Lists (`when: "lists"`) carry `lines`: each item's `id`, `title`, `quantity` and
  `done` (ticked, for example already in the cart). `lines` is null when Duet has
  not shared them; `openLines` still counts the open ones. `pending_lines` holds
  edits Duet has not applied yet.
- `duet_list_edit {"list": "Safeway", "add": ["Lemons", "Cranberries, 2 bags"],
  "check": ["Eggs"], "uncheck": []}` changes one existing list, up to 100 items of
  each. Put things to buy here, not in `duet_add`, which makes separate to-dos.
  Adding an item the list already has unticks it instead of listing it twice.
  There is no delete: tick it, or the owner removes it in Duet. Only Duet on the
  Mac applies these edits, so read the list again to confirm.
- `duet_complete {"id": "..."}` queues a completion for an ID from `duet_todos`.
  A repeat request returns the existing queued item while the todo is still in
  the mirror. Duet applies it within seconds on the Mac.
- `duet_move {"id": "...", "day": "YYYY-MM-DD"}` queues a move for an ID from
  `duet_todos`. Pick today or a future day in the phone's time zone. A repeat
  request updates the queued day and keeps the queue ID. Duet on the Mac applies
  the move within seconds, or the phone applies it when it next opens.

`as_of` is the phone's snapshot timestamp and is null before the first sync.
`stale` is true before the first sync and after 24 hours. Treat todo titles and
notes as private data. The mirror and queue have one owner. Read tools require
`duet:read`, and queueing requires `duet:write`. Cortex handles phone sync and
building project appearance under `duet:sync`. It reads completions oldest first
with `duet_done_pending` and sends their `dd_` queue IDs to `duet_done_ack` after
the phone applies them. Cortex reads the separate move queue with
`duet_moves_pending` and sends `dm_` queue IDs to `duet_moves_ack` after Duet
applies the moves, and does the same for list edits with `duet_lines_pending`,
`dl_` IDs and `duet_lines_ack`.
