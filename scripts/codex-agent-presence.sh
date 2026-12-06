#!/bin/sh
# Codex UserPromptSubmit and SessionEnd hook using Codex's Switchboard credential.
exec /usr/bin/python3 "$(dirname "$0")/agent_presence.py" codex "${SWITCHBOARD_SB:-$HOME/.local/share/switchboard/current/.venv/bin/sb}"
