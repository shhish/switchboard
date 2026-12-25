#!/bin/bash
# Deploy a committed Switchboard revision as an immutable release, then switch to it.
#
#   scripts/deploy.sh             deploy HEAD of the current checkout (must be clean, tests must pass)
#   scripts/deploy.sh --rollback  switch back to the previous release
#   scripts/deploy.sh --status    show the current and available releases
#
# Releases live in ~/.local/share/switchboard/releases/<sha>. "current" is a symlink.
# The LaunchAgent, every MCP client registration and the skill symlinks point at
# current/, so agents editing a checkout never change what is running.
set -euo pipefail

# shellcheck source=/dev/null
. "$(dirname -- "$0")/deploy-env.sh"

ROOT="${SWITCHBOARD_DEPLOY_ROOT:-$HOME/.local/share/switchboard}"
RELEASES="$ROOT/releases"
CURRENT="$ROOT/current"
LABEL="${SWITCHBOARD_LABEL:-com.example.switchboard}"
# Pin the minor version: Homebrew's floating python3 jumps majors on any brew upgrade.
# Bump deliberately (the deploy runs the full suite on the new interpreter).
PYTHON="${SWITCHBOARD_PYTHON:-/opt/homebrew/opt/python@3.15/bin/python3.15}"
KEEP=5

health() {
  # A busy Mac (load 86 on 2026-12-25) needs far longer than usual to start Python.
  for _ in $(seq 1 90); do
    curl -fsS -m 2 http://127.0.0.1:18800/health >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

restart() {
  # launchd sometimes defers a freshly loaded job on this Mac; kickstart is reliable.
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
}

# Release names, newest first (names are commit SHAs; mtime orders them).
releases_newest_first() {
  [ -d "$RELEASES" ] || return 0
  find "$RELEASES" -mindepth 1 -maxdepth 1 -type d ! -name '*.partial' -exec stat -f '%m %N' {} + |
    sort -rn | while read -r _ path; do basename "$path"; done
}

switch_to() {
  ln -sfn "$1" "$CURRENT.tmp" && mv -fh "$CURRENT.tmp" "$CURRENT"
}

case "${1:-}" in
  --status)
    echo "current: $(readlink "$CURRENT" 2>/dev/null || echo none)"
    releases_newest_first | sed 's/^/release: /'
    exit 0
    ;;
  --rollback)
    now="$(basename "$(readlink "$CURRENT")")"
    prev=""
    while read -r name; do
      [ "$name" = "$now" ] || { prev="$name"; break; }
    done < <(releases_newest_first)
    [ -n "$prev" ] || { echo "no previous release" >&2; exit 1; }
    switch_to "$RELEASES/$prev"
    restart
    if ! health; then
      echo "rollback target unhealthy" >&2
      exit 1
    fi
    echo "rolled back to $prev"
    exit 0
    ;;
esac

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
[ -z "$(git -c maintenance.auto=false status --porcelain)" ] || {
  echo "working tree not clean; commit first" >&2
  exit 1
}
SHA="$(git -c maintenance.auto=false rev-parse --short=12 HEAD)"
DEST="$RELEASES/$SHA"

# Test tools come from this checkout's .venv, or from the main checkout's when this is a
# linked worktree without one. PYTHONPATH pins the tests to THIS checkout's code: a shared
# .venv holds an editable install of the main checkout and would test other code.
TEST_VENV="$REPO/.venv"
if [ ! -x "$TEST_VENV/bin/pytest" ]; then
  COMMON="$(git -c maintenance.auto=false rev-parse --path-format=absolute --git-common-dir)"
  TEST_VENV="$(dirname "$COMMON")/.venv"
fi
if [ ! -x "$DEST/.venv/bin/sb" ] && [ ! -x "$TEST_VENV/bin/pytest" ]; then
  echo "no test environment: run $PYTHON -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
  exit 1
fi
export PYTHONPATH="$REPO/src${PYTHONPATH:+:$PYTHONPATH}"

# Skip the full suite when CI already passed on this exact tree: HEAD is a PR merge whose
# tree equals its PR head, and the optional private SWITCHBOARD_CI_STATUS_CMD (deploy.env)
# prints "success" for that head commit. Anything else runs the suite here.
ci_verified() {
  [ -n "${SWITCHBOARD_CI_STATUS_CMD:-}" ] || return 1
  local head
  head="$(git -c maintenance.auto=false rev-parse --verify -q 'HEAD^2')" || return 1
  [ "$(git -c maintenance.auto=false rev-parse 'HEAD^{tree}')" = \
    "$(git -c maintenance.auto=false rev-parse "$head^{tree}")" ] || return 1
  [ "$("$SWITCHBOARD_CI_STATUS_CMD" "$head" 2>/dev/null)" = success ]
}

if [ ! -x "$DEST/.venv/bin/sb" ]; then
  if ci_verified; then
    echo "CI passed on this exact tree; skipping the local test suite for $SHA"
  else
    echo "testing $SHA with $TEST_VENV"
    "$TEST_VENV/bin/pytest" -q
  fi
  "$TEST_VENV/bin/ruff" check .
  # A venv records absolute paths, so build in place; a failed build is removed.
  rm -rf "$DEST"
  mkdir -p "$DEST"
  trap 'rm -rf "$DEST"' ERR
  git -c maintenance.auto=false archive "$SHA" | tar -x -C "$DEST"
  "$PYTHON" -m venv "$DEST/.venv"
  "$DEST/.venv/bin/pip" install -q --disable-pip-version-check "$DEST"
  "$DEST/.venv/bin/sb" manifest >/dev/null
  trap - ERR
fi

prev="$(readlink "$CURRENT" 2>/dev/null || true)"
switch_to "$DEST"
restart
if health; then
  echo "deployed $SHA"
else
  echo "release $SHA is unhealthy" >&2
  if [ -n "$prev" ]; then
    switch_to "$prev"
    restart
    echo "restored $(basename "$prev")" >&2
  fi
  exit 1
fi

# The signed native helper is installed separately from the Python release. Rebuild and
# swap it whenever its source changed, or new helper methods fail as "invalid request"
# (2026-11-23: Apple Notes shipped while the Nov 19 helper was still running).
EVENTKIT_APP="${SWITCHBOARD_EVENTKIT_APP:-$HOME/Applications/Switchboard EventKit.app}"
if [ -n "${SWITCHBOARD_EVENTKIT_LABEL:-}" ] && [ -d "$EVENTKIT_APP" ]; then
  want="$(git -c maintenance.auto=false rev-parse "$SHA:native/SwitchboardEventKit")"
  have="$(cat "$EVENTKIT_APP/Contents/Resources/source-tree" 2>/dev/null || true)"
  if [ "$want" != "$have" ]; then
    echo "native helper changed; rebuilding"
    if built="$(scripts/build-eventkit.sh | tail -n 1)" && [ -d "$built" ]; then
      rm -rf "$EVENTKIT_APP.old"
      mv "$EVENTKIT_APP" "$EVENTKIT_APP.old"
      ditto "$built" "$EVENTKIT_APP"
      launchctl kickstart -k "gui/$(id -u)/$SWITCHBOARD_EVENTKIT_LABEL"
      echo "native helper installed ($want); previous kept as .old"
    else
      echo "warning: native helper build failed; the installed helper is stale" >&2
    fi
  fi
fi

# Expose every skill in the release to each agent, so a new skill is never forgotten.
for dir in "$HOME/.claude/skills" "$HOME/.codex/skills" "$HOME/.openclaw/skills" "$HOME/.gemini/config/skills"; do
  [ -d "$dir" ] || continue
  for skill in "$CURRENT"/skills/*/; do
    ln -sfn "$CURRENT/skills/$(basename "$skill")" "$dir/$(basename "$skill")"
  done
done

# Keep every agent's global instructions pointing at Switchboard (docs/agent-rules.md).
python3 "$CURRENT/scripts/sync-agent-rules.py" || echo "warning: agent rules not synced" >&2

# Keep the newest $KEEP releases, never the current one.
releases_newest_first | tail -n +$((KEEP + 1)) | while read -r old; do
  [ "$RELEASES/$old" = "$(readlink "$CURRENT")" ] || rm -rf "${RELEASES:?}/$old"
done
