#!/usr/bin/env bash
set -euo pipefail

CUSTOM_HOOKS="$(git config --get core.hooksPath || true)"
if [[ -n "$CUSTOM_HOOKS" ]]; then
  echo "ERROR: core.hooksPath is set to '$CUSTOM_HOOKS'; git ignores .git/hooks." >&2
  echo "Unset it or link swarm/pre-commit into '$CUSTOM_HOOKS/pre-commit'." >&2
  exit 1
fi

COMMON_DIR="$(git rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(dirname "$COMMON_DIR")"
HOOK_SRC="$MAIN_ROOT/swarm/pre-commit"
HOOK_DIR="$COMMON_DIR/hooks"

if [[ ! -f "$HOOK_SRC" ]]; then
  echo "ERROR: expected $HOOK_SRC in main worktree." >&2
  exit 1
fi

chmod +x "$HOOK_SRC"
mkdir -p "$HOOK_DIR"
ln -sf "$HOOK_SRC" "$HOOK_DIR/pre-commit"
echo "Installed pre-commit secret guard at $HOOK_DIR/pre-commit -> $HOOK_SRC"
