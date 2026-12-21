#!/usr/bin/env bash
set -euo pipefail
unset FACTORY_WORKSPACE  # never run the tests against a real private vault

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SPAWN="$REPO_ROOT/swarm/spawn.sh"
CLEANUP="$REPO_ROOT/swarm/cleanup.sh"

if [[ ! -x "$SPAWN" || ! -x "$CLEANUP" ]]; then
  echo "FAIL: swarm/spawn.sh or swarm/cleanup.sh missing or not executable"
  exit 1
fi

cd "$REPO_ROOT"

TEST_WORKERS=(probe probe2 probe3 sbxtest modelight modeover modedef modeovr sweep)
cleanup_test_artifacts() {
  for w in "${TEST_WORKERS[@]}"; do
    if [[ -d "$REPO_ROOT/.worktrees/$w" ]]; then
      git worktree remove -f "$REPO_ROOT/.worktrees/$w" 2>/dev/null || rm -rf "$REPO_ROOT/.worktrees/$w"
    fi
    git branch -D "worker/$w" 2>/dev/null || true
  done
  rm -f "$HOME/kaynes-factory-escape-test.txt"
}
trap cleanup_test_artifacts EXIT
cleanup_test_artifacts

# 1. Invalid worker names (path traversal, spaces, slashes, leading dash, >32 chars) rejected
for bad in "../escape" "bad name" "a/b" ".hidden" "UPPER" "-dash" "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"; do
  if bash "$SPAWN" "$bad" --native --exec "true" >/dev/null 2>&1; then
    echo "FAIL: invalid worker name '$bad' was accepted"
    exit 1
  fi
done

# 2. Valid native worker creates isolated worktree, writes inside it, and can commit locally
bash "$SPAWN" "probe" --native --exec '
  printf "hello\n" > ok.txt
  test -f ok.txt
  git add ok.txt
  git commit -q -m "worker test commit"
'
test -f "$REPO_ROOT/.worktrees/probe/ok.txt"
git show-ref --verify --quiet refs/heads/worker/probe

# 3. Duplicate worker name must fail cleanly without destroying existing worktree
if bash "$SPAWN" "probe" --native --exec "true" >/dev/null 2>&1; then
  echo "FAIL: duplicate worker name 'probe' was accepted"
  exit 1
fi
test -f "$REPO_ROOT/.worktrees/probe/ok.txt"

# 4. Seatbelt blocks host writes, sensitive reads, sibling worktrees, .git/hooks & .git/config tampering, and scrubs env
COMMON_DIR="$(git rev-parse --path-format=absolute --git-common-dir)"
GITHUB_TOKEN="ghp_FAKE_SECRET_SHOULD_NOT_LEAK" SSH_AUTH_SOCK="/tmp/fake.sock" \
  bash "$SPAWN" "probe2" --native --exec "
    set -e
    # Env vars must be scrubbed
    if [ -n \"\${GITHUB_TOKEN:-}\" ] || [ -n \"\${SSH_AUTH_SOCK:-}\" ]; then
      echo 'LEAKED_ENV' >&2; exit 1
    fi
    # XDG/TMPDIR must be writable
    touch \"\$TMPDIR/xdg-ok\" \"\$XDG_DATA_HOME/data-ok\"
    # Cannot write to HOME
    if touch \"$HOME/kaynes-factory-escape-test.txt\" 2>/dev/null; then
      echo 'WROTE_HOME' >&2; exit 1
    fi
    # Cannot tamper with .git/hooks or .git/config
    if touch \"$COMMON_DIR/hooks/evil-hook\" 2>/dev/null; then
      echo 'WROTE_HOOKS' >&2; exit 1
    fi
    if touch \"$COMMON_DIR/config.evil\" 2>/dev/null; then
      echo 'WROTE_GIT_CONFIG' >&2; exit 1
    fi
    # Cannot read sibling worktree
    if cat \"$REPO_ROOT/.worktrees/probe/ok.txt\" 2>/dev/null; then
      echo 'READ_SIBLING_WORKTREE' >&2; exit 1
    fi
    # Cannot read ~/.ssh if present
    if [ -d \"$HOME/.ssh\" ] && ls \"$HOME/.ssh\" >/dev/null 2>&1; then
      echo 'READ_SSH' >&2; exit 1
    fi
  "
if [[ -e "$HOME/kaynes-factory-escape-test.txt" ]]; then
  echo "FAIL: escape file was created in \$HOME"
  exit 1
fi

# 5. Missing sbx CLI without --native must fail with actionable --native hint
SBX_OUT="$(PATH=/usr/bin:/bin bash "$SPAWN" "sbxtest" 2>&1 || true)"
if ! echo "$SBX_OUT" | grep -q -- "--native"; then
  echo "FAIL: missing sbx error did not suggest --native; got: $SBX_OUT"
  exit 1
fi

# 6. sbx mode must reject --exec loudly
if bash "$SPAWN" "sbxtest" --exec "true" >/dev/null 2>&1; then
  echo "FAIL: sbx mode accepted --exec"
  exit 1
fi

# 7. cleanup.sh refuses dirty worktree by default, removes with --force, preserves branch
printf "uncommitted\n" > "$REPO_ROOT/.worktrees/probe/dirty.txt"
if bash "$CLEANUP" "probe" >/dev/null 2>&1; then
  echo "FAIL: cleanup.sh wiped dirty worktree without --force"
  exit 1
fi
test -f "$REPO_ROOT/.worktrees/probe/dirty.txt"
bash "$CLEANUP" "probe" --force >/dev/null
if [[ -d "$REPO_ROOT/.worktrees/probe" ]]; then
  echo "FAIL: cleanup.sh --force did not remove .worktrees/probe"
  exit 1
fi
git show-ref --verify --quiet refs/heads/worker/probe

# 8. --mode defaults, light vs overnight, --model override, and sbx handling
if bash "$SPAWN" "modelight" --mode bogus --native --exec "true" >/dev/null 2>&1; then
  echo "FAIL: invalid --mode 'bogus' was accepted"
  exit 1
fi
DEF_OUT="$(bash "$SPAWN" "modedef" --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$DEF_OUT" != "light|ollama/huihui_ai/qwen3.5-abliterated:9b" ]]; then
  echo "FAIL: default mode/model mismatch: got '$DEF_OUT'"
  exit 1
fi
LIGHT_OUT="$(bash "$SPAWN" "modelight" --mode light --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$LIGHT_OUT" != "light|ollama/huihui_ai/qwen3.5-abliterated:9b" ]]; then
  echo "FAIL: --mode light mismatch: got '$LIGHT_OUT'"
  exit 1
fi
OVER_OUT="$(bash "$SPAWN" "modeover" --mode overnight --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$OVER_OUT" != "overnight|ollama/huihui_ai/qwen3-coder-abliterated:30b" ]]; then
  echo "FAIL: --mode overnight mismatch: got '$OVER_OUT'"
  exit 1
fi
OVR_OUT="$(bash "$SPAWN" "modeovr" --mode overnight --model ollama/huihui_ai/gemma-4-abliterated:26b --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$OVR_OUT" != "overnight|ollama/huihui_ai/gemma-4-abliterated:26b" ]]; then
  echo "FAIL: --model override mismatch: got '$OVR_OUT'"
  exit 1
fi
if bash "$SPAWN" "sbxtest" --model ollama/huihui_ai/gemma-4-abliterated:26b >/dev/null 2>&1; then
  echo "FAIL: sbx mode accepted --model without --native"
  exit 1
fi

# 9. Temp folders of dead spawners are swept; live ones and folders without a pid file are left alone
FAKE_TMP="$(mktemp -d)"
mkdir "$FAKE_TMP"/kaynes-factory-{dead,live,unknown}
sleep 0 & DEAD_PID=$!; wait "$DEAD_PID"
echo "$DEAD_PID" > "$FAKE_TMP/kaynes-factory-dead/spawn.pid"
echo "$$" > "$FAKE_TMP/kaynes-factory-live/spawn.pid"
TMPDIR="$FAKE_TMP" bash "$SPAWN" "sweep" --native --exec "true" >/dev/null
LEFT="$(cd "$FAKE_TMP" && echo *)"
rm -rf "$FAKE_TMP"
if [[ "$LEFT" != "kaynes-factory-live kaynes-factory-unknown" ]]; then
  echo "FAIL: temp folder sweep left: $LEFT"
  exit 1
fi

echo "PASS: all sandbox and swarm spawner tests passed"
