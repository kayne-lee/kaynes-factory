#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <worker-name>" >&2
  exit 1
fi

WORKER="$1"
if [[ ! "$WORKER" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]; then
  echo "ERROR: invalid worker name '$WORKER'" >&2
  exit 1
fi

COMMON_DIR="$(git rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(dirname "$COMMON_DIR")"
WORKTREE_DIR="$MAIN_ROOT/.worktrees/$WORKER"
BRANCH="worker/$WORKER"

if [[ ! -d "$WORKTREE_DIR" ]]; then
  echo "ERROR: worktree not found at $WORKTREE_DIR" >&2
  exit 1
fi

git -C "$MAIN_ROOT" worktree remove --force "$WORKTREE_DIR"
echo "Removed worktree $WORKTREE_DIR."
echo "Branch '$BRANCH' is preserved for review (merge with: git merge $BRANCH, or delete with: git branch -D $BRANCH)."
