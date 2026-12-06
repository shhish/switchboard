#!/bin/sh
# Owner-installed Claude Code UserPromptSubmit and SessionEnd hook.
exec /usr/bin/python3 "$(dirname "$0")/agent_presence.py" claude "${SWITCHBOARD_SB:-$HOME/.local/share/switchboard/current/.venv/bin/sb}"
