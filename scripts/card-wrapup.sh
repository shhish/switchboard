#!/bin/sh
# Stop hook for Claude Code (~/.claude/settings.json) and Codex (~/.codex/hooks.json): before
# an agent stops, a card it claimed this session must have a comment or a move. Then it tells
# Switchboard how the turn ended (idle, waiting, out of usage). Never fails a stop.
exec /usr/bin/python3 "$(dirname "$0")/card_wrapup.py"
