#!/usr/bin/env bash
set -euo pipefail

# Usage: install-hooks.sh [target-repo]   (default: the current repo)
TARGET="${1:-.}"

CUSTOM_HOOKS="$(git -C "$TARGET" config --get core.hooksPath || true)"
if [[ -n "$CUSTOM_HOOKS" ]]; then
  echo "ERROR: core.hooksPath is set to '$CUSTOM_HOOKS'; git ignores .git/hooks." >&2
  echo "Unset it or link swarm/pre-commit into '$CUSTOM_HOOKS/pre-commit'." >&2
  exit 1
fi

# Link to the framework's main worktree, because a linked worktree is disposable.
FRAMEWORK_COMMON="$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir)"
HOOK_SRC="$(dirname "$FRAMEWORK_COMMON")/swarm/pre-commit"
HOOK="$(git -C "$TARGET" rev-parse --path-format=absolute --git-common-dir)/hooks/pre-commit"

if [[ ! -f "$HOOK_SRC" ]]; then
  echo "ERROR: expected $HOOK_SRC in main worktree." >&2
  exit 1
fi
if [[ -e "$HOOK" ]] && ! cmp -s "$HOOK_SRC" "$HOOK"; then
  echo "ERROR: $HOOK already exists and is a different hook; not overwriting it." >&2
  echo "Remove it, or call '$HOOK_SRC' from it." >&2
  exit 1
fi

chmod +x "$HOOK_SRC"
mkdir -p "$(dirname "$HOOK")"
ln -sf "$HOOK_SRC" "$HOOK"
echo "Installed pre-commit secret guard at $HOOK -> $HOOK_SRC"
