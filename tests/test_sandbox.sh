#!/usr/bin/env bash
set -euo pipefail
unset FACTORY_WORKSPACE LM_STUDIO_HOST  # never run the tests against a real private vault or LM Studio

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MAIN_ROOT="$(dirname "$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir)")"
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
    if [[ -d "$MAIN_ROOT/.worktrees/$w" ]]; then
      git worktree remove -f "$MAIN_ROOT/.worktrees/$w" 2>/dev/null || rm -rf "$MAIN_ROOT/.worktrees/$w"
    fi
    git branch -D "worker/$w" 2>/dev/null || true
  done
  rm -f "$HOME/kaynes-factory-escape-test.txt"
  [[ -z "${SERVERS_PID:-}" ]] || kill "$SERVERS_PID" 2>/dev/null || true
  [[ -z "${FAKE_HOME:-}" ]] || rm -rf "$FAKE_HOME"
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
  git -c user.name=Test -c user.email=test@example.com commit -q -m "worker test commit"
'
test -f "$MAIN_ROOT/.worktrees/probe/ok.txt"
git show-ref --verify --quiet refs/heads/worker/probe

# 3. Duplicate worker name must fail cleanly without destroying existing worktree
if bash "$SPAWN" "probe" --native --exec "true" >/dev/null 2>&1; then
  echo "FAIL: duplicate worker name 'probe' was accepted"
  exit 1
fi
test -f "$MAIN_ROOT/.worktrees/probe/ok.txt"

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
    if cat \"$MAIN_ROOT/.worktrees/probe/ok.txt\" 2>/dev/null; then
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
printf "uncommitted\n" > "$MAIN_ROOT/.worktrees/probe/dirty.txt"
if bash "$CLEANUP" "probe" >/dev/null 2>&1; then
  echo "FAIL: cleanup.sh wiped dirty worktree without --force"
  exit 1
fi
test -f "$MAIN_ROOT/.worktrees/probe/dirty.txt"
bash "$CLEANUP" "probe" --force >/dev/null
if [[ -d "$MAIN_ROOT/.worktrees/probe" ]]; then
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
if [[ "$DEF_OUT" != "light|huihui-qwen3.5-9b-abliterated" ]]; then
  echo "FAIL: default mode/model mismatch: got '$DEF_OUT'"
  exit 1
fi
LIGHT_OUT="$(bash "$SPAWN" "modelight" --mode light --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$LIGHT_OUT" != "light|huihui-qwen3.5-9b-abliterated" ]]; then
  echo "FAIL: --mode light mismatch: got '$LIGHT_OUT'"
  exit 1
fi
OVER_OUT="$(bash "$SPAWN" "modeover" --mode overnight --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$OVER_OUT" != "overnight|gpt-oss-20b-abliterated" ]]; then
  echo "FAIL: --mode overnight mismatch: got '$OVER_OUT'"
  exit 1
fi
OVR_OUT="$(bash "$SPAWN" "modeovr" --mode overnight --model gemma-4-26b --native --exec 'printf "%s|%s" "$FACTORY_MODE" "$FACTORY_MODEL"')"
if [[ "$OVR_OUT" != "overnight|gemma-4-26b" ]]; then
  echo "FAIL: --model override mismatch: got '$OVR_OUT'"
  exit 1
fi
if bash "$SPAWN" "sbxtest" --model gemma-4-26b >/dev/null 2>&1; then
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

# 10. Network and hook rules, with the framework and a separate workspace inside a throwaway $HOME.
#    stub worker.py and opencode run the same probe, so all three launch modes are checked without a model.
FAKE_HOME="$(mktemp -d "${TMPDIR:-/tmp}/kaynes-factory-home.XXXXXX")"
FW="$FAKE_HOME/framework"
VAULT="$FAKE_HOME/vault"
mkdir -p "$FAKE_HOME/.opencode/bin" "$FW/ui"
cp -R "$REPO_ROOT/swarm" "$FW/swarm"
cp "$REPO_ROOT/ui/config.py" "$FW/ui/config.py"
git init -q -b main "$FW"
git init -q -b main "$VAULT"
git -C "$VAULT" config user.name "Test"
git -C "$VAULT" config user.email "test@example.com"
git -C "$VAULT" config commit.gpgsign false
printf '.worktrees/\nBOARD.md\n' > "$VAULT/.gitignore"
git -C "$VAULT" add .gitignore
git -C "$VAULT" commit -q -m init
bash "$FW/swarm/install-hooks.sh" "$VAULT" >/dev/null

python3 - "$FAKE_HOME/ports" <<'EOF' &
import http.server, os, socketserver, sys, threading

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass

class Server(http.server.ThreadingHTTPServer):
    # HTTPServer.server_bind calls socket.getfqdn(), which stalls on some CI runners.
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

servers = [Server(("127.0.0.1", 0), Handler) for _ in range(2)]
with open(sys.argv[1] + ".tmp", "w") as f:
    f.write(" ".join(str(s.server_port) for s in servers) + "\n")
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
threading.Thread(target=servers[0].serve_forever, daemon=True).start()
servers[1].serve_forever()
EOF
SERVERS_PID=$!
disown
for _ in $(seq 100); do [[ -f "$FAKE_HOME/ports" ]] && break; sleep 0.1; done
if [[ ! -f "$FAKE_HOME/ports" ]]; then
  echo "FAIL: test HTTP server did not write its ports file" >&2
  exit 1
fi
read -r MODEL_PORT OTHER_PORT < "$FAKE_HOME/ports"
for port in "$MODEL_PORT" "$OTHER_PORT"; do
  curl -s --noproxy '*' -m 5 "http://127.0.0.1:$port/" || { echo "FAIL: test server on port $port is not up"; exit 1; }
done

reach() { echo "curl -s --noproxy '*' -m 5 http://127.0.0.1:$1/ && echo $2=open || echo $2=blocked"; }
PROBE="$(reach "$MODEL_PORT" lmstudio); $(reach "$OTHER_PORT" other); echo host=\$LM_STUDIO_HOST"
printf 'import os\nos.system("""%s""")\n' "$PROBE" > "$FW/swarm/worker.py"
printf '#!/bin/sh\n%s\n' "$PROBE" > "$FAKE_HOME/.opencode/bin/opencode"
chmod +x "$FAKE_HOME/.opencode/bin/opencode"

fake_spawn() {
  HOME="$FAKE_HOME" FACTORY_WORKSPACE="$VAULT" PATH="$FAKE_HOME/.opencode/bin:$PATH" bash "$FW/swarm/spawn.sh" "$@" 2>&1
}
expect() {
  if [[ "$2" != *"lmstudio=open"* || "$2" != *"other=$3"* || "$2" != *"host=$4"* ]]; then
    echo "FAIL: $1 worker network rules (wanted lmstudio=open other=$3 host=$4); got: $2"
    exit 1
  fi
}
HOST="127.0.0.1:$MODEL_PORT"
expect "--exec" "$(LM_STUDIO_HOST="$HOST" fake_spawn netexec --native --exec "$PROBE")" blocked "$HOST"
expect "--task" "$(LM_STUDIO_HOST="http://localhost:$MODEL_PORT" fake_spawn nettask --native --task "probe")" blocked "http://localhost:$MODEL_PORT"
expect "interactive" "$(LM_STUDIO_HOST="$HOST" fake_spawn netopen --native)" open "$HOST"
OUT="$(fake_spawn netdefault --native --exec "$PROBE")"
if [[ "$OUT" != *"lmstudio=blocked"*"other=blocked"*"host=127.0.0.1:1234"* ]]; then
  echo "FAIL: without LM_STUDIO_HOST only port 1234 may be reachable; got: $OUT"
  exit 1
fi
OUT="$(LM_STUDIO_HOST="example.com:$OTHER_PORT" fake_spawn netremote --native --exec "$PROBE")"
if [[ "$OUT" != *"WARNING: LM_STUDIO_HOST"*"other=blocked"* ]]; then
  echo "FAIL: a remote LM_STUDIO_HOST must warn and open no extra localhost port; got: $OUT"
  exit 1
fi

# 11. The workspace's hook runs inside the jail: clean commits land and a fake token is blocked
OUT="$(fake_spawn hook --native --exec '
  echo fine > ok.txt && git add ok.txt && git commit -q -m clean && echo CLEAN_OK
  printf "token=%s%s\n" ghp_ 1234567890abcdef1234567890abcdef1234 > leak.txt
  git add leak.txt; git commit -q -m leak || echo LEAK_BLOCKED
')"
if [[ "$OUT" != *CLEAN_OK*"BLOCKED: potential"*LEAK_BLOCKED* ]]; then
  echo "FAIL: pre-commit hook did not work inside the sandbox; got: $OUT"
  exit 1
fi

# 12. --base creates the child from the parent branch; control dir is private to its own worker
git -C "$VAULT" branch worker/parent
BASE_OUT="$(fake_spawn basekid --native --base worker/parent --exec 'echo BASE_OK')"
if [[ "$BASE_OUT" != *BASE_OK* ]]; then
  echo "FAIL: --base spawn did not run; got: $BASE_OUT"
  exit 1
fi
if [[ "$(git -C "$VAULT" rev-parse worker/basekid)" != "$(git -C "$VAULT" rev-parse worker/parent)" ]]; then
  echo "FAIL: --base child branch was not created from the parent ref"
  exit 1
fi
if fake_spawn badbase --native --base main --exec true >/dev/null 2>&1; then
  echo "FAIL: invalid --base ref was accepted"
  exit 1
fi

mkdir -p "$VAULT/sessions/s-ctl/.control/other"
CTL_OUT="$(FACTORY_SESSION_ID=s-ctl FACTORY_CAN_SPAWN=1 FACTORY_ROLE=planner fake_spawn ctltest --native --exec "
  set -e
  echo \"env=\$FACTORY_CAN_SPAWN|\$FACTORY_ROLE\"
  test -d \"\$FACTORY_CONTROL_DIR\"
  echo ok > \"\$FACTORY_CONTROL_DIR/probe.txt\"
  if echo bad > \"$VAULT/sessions/s-ctl/.control/other/probe.txt\" 2>/dev/null; then echo SIBLING_WRITE >&2; exit 1; fi
  if echo bad > \"$VAULT/outside.txt\" 2>/dev/null; then echo OUTSIDE_WRITE >&2; exit 1; fi
  echo CTL_OK
")"
if [[ "$CTL_OUT" != *"env=1|planner"* || "$CTL_OUT" != *CTL_OK* ]]; then
  echo "FAIL: control dir spawn did not work; got: $CTL_OUT"
  exit 1
fi
test -f "$VAULT/sessions/s-ctl/.control/ctltest/probe.txt"
if [[ -e "$VAULT/sessions/s-ctl/.control/other/probe.txt" || -e "$VAULT/outside.txt" ]]; then
  echo "FAIL: worker wrote outside its own control dir"
  exit 1
fi

echo "PASS: all sandbox and swarm spawner tests passed"
