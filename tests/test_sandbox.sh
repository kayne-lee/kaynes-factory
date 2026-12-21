#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SPAWN="$REPO_ROOT/swarm/spawn.sh"
CLEANUP="$REPO_ROOT/swarm/cleanup.sh"

if [[ ! -x "$SPAWN" || ! -x "$CLEANUP" ]]; then
  echo "FAIL: swarm/spawn.sh or swarm/cleanup.sh missing or not executable"
  exit 1
fi

cd "$REPO_ROOT"

cleanup_test_artifacts() {
  for w in probe probe2 sbxtest; do
    if [[ -d "$REPO_ROOT/.worktrees/$w" ]]; then
      git worktree remove -f "$REPO_ROOT/.worktrees/$w" 2>/dev/null || rm -rf "$REPO_ROOT/.worktrees/$w"
    fi
    git branch -D "worker/$w" 2>/dev/null || true
  done
  rm -f "$HOME/kaynes-factory-escape-test.txt"
}
trap cleanup_test_artifacts EXIT
cleanup_test_artifacts

# 1. Invalid worker names (path traversal, spaces, slashes) must be rejected
for bad in "../escape" "bad name" "a/b" ".hidden" "UPPER"; do
  if bash "$SPAWN" "$bad" --native --exec "true" >/dev/null 2>&1; then
    echo "FAIL: invalid worker name '$bad' was accepted"
    exit 1
  fi
done

# 2. Valid native worker creates isolated worktree and can write inside it
bash "$SPAWN" "probe" --native --exec "touch ok.txt && test -f ok.txt"
test -f "$REPO_ROOT/.worktrees/probe/ok.txt"
git show-ref --verify --quiet refs/heads/worker/probe

# 3. Duplicate worker name must fail cleanly without destroying existing worktree
if bash "$SPAWN" "probe" --native --exec "true" >/dev/null 2>&1; then
  echo "FAIL: duplicate worker name 'probe' was accepted"
  exit 1
fi
test -f "$REPO_ROOT/.worktrees/probe/ok.txt"

# 4. Native Seatbelt must block reading sensitive home dirs and writing outside worktree
if bash "$SPAWN" "probe2" --native --exec "touch \"$HOME/kaynes-factory-escape-test.txt\"" >/dev/null 2>&1; then
  echo "FAIL: Seatbelt allowed writing to \$HOME"
  exit 1
fi
if [[ -e "$HOME/kaynes-factory-escape-test.txt" ]]; then
  echo "FAIL: escape file was created in \$HOME"
  exit 1
fi

if [[ -d "$HOME/.ssh" ]]; then
  if bash "$SPAWN" "probe2-ssh" --native --exec "ls \"$HOME/.ssh\"" >/dev/null 2>&1; then
    echo "FAIL: Seatbelt allowed reading ~/.ssh"
    exit 1
  fi
  git worktree remove -f "$REPO_ROOT/.worktrees/probe2-ssh" 2>/dev/null || true
  git branch -D "worker/probe2-ssh" 2>/dev/null || true
fi

# 5. Missing sbx CLI without --native must fail with actionable --native hint
SBX_OUT="$(PATH=/usr/bin:/bin bash "$SPAWN" "sbxtest" 2>&1 || true)"
if ! echo "$SBX_OUT" | grep -q -- "--native"; then
  echo "FAIL: missing sbx error did not suggest --native; got: $SBX_OUT"
  exit 1
fi

# 6. cleanup.sh removes worktree while preserving branch for human review
bash "$CLEANUP" "probe"
if [[ -d "$REPO_ROOT/.worktrees/probe" ]]; then
  echo "FAIL: cleanup.sh did not remove .worktrees/probe"
  exit 1
fi
git show-ref --verify --quiet refs/heads/worker/probe

echo "PASS: all sandbox and swarm spawner tests passed"
