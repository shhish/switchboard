---
name: switchboard-duet
description: Read open to-dos and projects or queue additions, completions and moves in the owner's Duet app. Use when the owner names Duet or a Duet project. Use Things 3 for general task requests.
---

Use `duet_*` when the owner names Duet, their own iPhone to-do app, or a Duet
project. For a general request to add a to-do, follow `switchboard-tasks` for
Things 3. Use your client's Switchboard credential and scopes.

- `duet_projects {}` lists projects and their open to-do counts. Use a project
  ID when names overlap. Archived projects are readable.
- `duet_todos` accepts `project` (name or ID), `when` (`today`, `inbox`,
  `upcoming`, `later`, `waiting`, `lists`, `all`), a case-insensitive `query`
  across title and note, and `limit` (1–200, default 50). Today includes items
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
  item. Tell the owner it is queued for the next time Duet opens on their phone.
- `duet_complete {"id": "..."}` queues a completion for an ID from `duet_todos`.
  A repeat request returns the existing queued item while the todo is still in
  the mirror. Tell the owner the completion is queued for the next phone sync.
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
applies the moves.
