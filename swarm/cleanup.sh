#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <worker-name> [--force]" >&2
  exit 1
}

[[ $# -lt 1 || $# -gt 2 ]] && usage
WORKER="$1"
FORCE=0
if [[ $# -eq 2 ]]; then
  [[ "$2" == "--force" ]] || usage
  FORCE=1
fi

if ! LC_ALL=C bash -c '[[ "$1" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]' _ "$WORKER"; then
  echo "ERROR: invalid worker name '$WORKER'" >&2
  exit 1
fi

FRAMEWORK_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET_DIR="${FACTORY_WORKSPACE:-$FRAMEWORK_ROOT}"
COMMON_DIR="$(git -C "$TARGET_DIR" rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(dirname "$COMMON_DIR")"
WORKTREE_DIR="$MAIN_ROOT/.worktrees/$WORKER"
BRANCH="worker/$WORKER"

if [[ ! -d "$WORKTREE_DIR" ]]; then
  if ! git -C "$MAIN_ROOT" show-ref --verify --quiet "refs/heads/$BRANCH"; then
    echo "ERROR: no worktree or branch found for worker '$WORKER'" >&2
    exit 1
  fi
  # The folder is gone but git may still have it registered, which blocks deleting the branch.
  git -C "$MAIN_ROOT" worktree prune
elif [[ "$FORCE" -eq 1 ]]; then
  git -C "$MAIN_ROOT" worktree remove --force "$WORKTREE_DIR"
else
  git -C "$MAIN_ROOT" worktree remove "$WORKTREE_DIR"
fi

echo "Removed worktree $WORKTREE_DIR."
if git -C "$MAIN_ROOT" show-ref --verify --quiet "refs/heads/$BRANCH"; then
  echo "Branch '$BRANCH' is preserved for review (merge with: git merge $BRANCH, or delete with: git branch -D $BRANCH)."
fi
