#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <worker-name> [--mode light|overnight] [--model <model>] [--native] [--base <HEAD|worker/name>] [--task \"<prompt>\"] [--exec \"<cmd>\"]" >&2
  exit 1
}

[[ $# -lt 1 ]] && usage
WORKER="$1"
shift

MODE="light"
MODEL=""
NATIVE=0
EXEC_CMD=""
TASK_PROMPT=""
BASE_REF="HEAD"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      [[ $# -lt 2 ]] && usage
      MODE="$2"
      shift 2
      ;;
    --model)
      [[ $# -lt 2 || -z "$2" ]] && { echo "ERROR: --model requires a non-empty value" >&2; exit 1; }
      MODEL="$2"
      shift 2
      ;;
    --native)
      NATIVE=1
      shift
      ;;
    --base)
      [[ $# -lt 2 || -z "$2" ]] && { echo "ERROR: --base requires a ref" >&2; exit 1; }
      BASE_REF="$2"
      shift 2
      ;;
    --task)
      [[ $# -lt 2 || -z "$2" ]] && { echo "ERROR: --task requires a non-empty prompt" >&2; exit 1; }
      TASK_PROMPT="$2"
      shift 2
      ;;
    --exec)
      [[ $# -lt 2 ]] && usage
      EXEC_CMD="$2"
      shift 2
      ;;
    -h|--help)
      usage
      ;;
    *)
      echo "ERROR: unknown option '$1'" >&2
      usage
      ;;
  esac
done

FRAMEWORK_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

repair_session_files_dir() {
  # Self-contained so spawn.sh does not depend on framework worker.py (tests stub worker.py).
  python3 - "$1" "$2" <<'PY'
import os, sys, time
root, sid = sys.argv[1], sys.argv[2]
sdir = os.path.join(root, "sessions", sid)
fdir = os.path.join(sdir, "files")
if os.path.isdir(fdir) and not os.path.islink(fdir):
    raise SystemExit(0)
if os.path.islink(fdir):
    print(f"ERROR: sessions/{sid}/files is a symlink; replace it with a directory and retry", file=sys.stderr)
    raise SystemExit(1)
try:
    os.makedirs(sdir, exist_ok=True)
    if not os.path.lexists(fdir):
        os.makedirs(fdir, exist_ok=True)
        raise SystemExit(0)
    if not os.path.isfile(fdir):
        print(f"ERROR: sessions/{sid}/files exists but is not a regular file or directory", file=sys.stderr)
        raise SystemExit(1)
    temp = os.path.join(sdir, f".files-recovering-{os.getpid()}-{time.time_ns()}")
    os.replace(fdir, temp)
    os.makedirs(fdir)
    content = open(temp, "rb").read()
    if content.strip():
        name = "recovered.md"
        n = 2
        while os.path.lexists(os.path.join(fdir, name)):
            name = f"recovered-{n}.md"
            n += 1
        open(os.path.join(fdir, name), "wb").write(content)
    os.remove(temp)
except OSError as exc:
    print(f"ERROR: could not repair sessions/{sid}/files: {exc}", file=sys.stderr)
    raise SystemExit(1)
PY
}

default_model() {
  python3 - "$FRAMEWORK_ROOT/ui/config.py" "$1" <<'PY'
import ast, sys
path, key = sys.argv[1], sys.argv[2]
try:
    tree = ast.parse(open(path, encoding="utf-8").read())
except OSError:
    raise SystemExit(1)
consts = {}
for node in tree.body:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        try:
            consts[node.targets[0].id] = ast.literal_eval(node.value)
        except ValueError:
            pass
for node in tree.body:
    if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "DEFAULT_MODELS" for t in node.targets):
        value = node.value
        if isinstance(value, ast.Name):
            value = consts.get(value.id)
        elif isinstance(value, ast.Dict):
            value = {ast.literal_eval(k): (ast.literal_eval(v) if isinstance(v, ast.Constant) else consts.get(getattr(v, "id", ""))) for k, v in zip(value.keys, value.values)}
        print(value[key])
        raise SystemExit(0)
raise SystemExit(1)
PY
}

case "$MODE" in
  light|overnight)
    DEFAULT_MODEL="$(default_model "$MODE")" || { echo "ERROR: could not read DEFAULT_MODELS from $FRAMEWORK_ROOT/ui/config.py" >&2; exit 1; }
    ;;
  *)
    echo "ERROR: --mode must be 'light' or 'overnight' (got '$MODE')" >&2
    exit 1
    ;;
esac
if ! LC_ALL=C bash -c '[[ "$1" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]' _ "$WORKER"; then
  echo "ERROR: worker name must match ^[a-z0-9][a-z0-9_-]{0,31}$ (got '$WORKER')" >&2
  exit 1
fi
if [[ "$BASE_REF" != "HEAD" ]] && ! LC_ALL=C bash -c '[[ "$1" =~ ^worker/[a-z0-9][a-z0-9_-]{0,31}$ ]]' _ "$BASE_REF"; then
  echo "ERROR: --base must be HEAD or worker/<worker-name> (got '$BASE_REF')" >&2
  exit 1
fi

if [[ "$NATIVE" -eq 0 ]]; then
  if [[ -n "$EXEC_CMD" || -n "$TASK_PROMPT" ]]; then
    echo "ERROR: --exec and --task are only supported with --native." >&2
    exit 1
  fi
  if [[ -n "$MODEL" ]]; then
    echo "ERROR: --model is only forwarded in --native mode (in sbx, pick the model inside OpenCode with /models)." >&2
    exit 1
  fi
  if ! command -v sbx >/dev/null 2>&1; then
    echo "ERROR: Docker Sandboxes ('sbx') not found." >&2
    echo "Install it with: brew trust docker/tap && brew install docker/tap/sbx && sbx login" >&2
    echo "Or run immediately with zero extra RAM using macOS Seatbelt: $0 $WORKER --native" >&2
    exit 1
  fi
fi

MODEL="${MODEL:-$DEFAULT_MODEL}"

TARGET_DIR="${FACTORY_WORKSPACE:-$FRAMEWORK_ROOT}"
COMMON_DIR="$(git -C "$TARGET_DIR" rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(dirname "$COMMON_DIR")"
WORKTREE_DIR="$MAIN_ROOT/.worktrees/$WORKER"
BRANCH="worker/$WORKER"

if [[ -e "$WORKTREE_DIR" ]] || git -C "$MAIN_ROOT" show-ref --verify --quiet "refs/heads/$BRANCH"; then
  echo "ERROR: worker '$WORKER' already exists ($WORKTREE_DIR or branch $BRANCH)." >&2
  echo "Clean it up first or pick a new worker name." >&2
  exit 1
fi

mkdir -p "$MAIN_ROOT/.worktrees"
git -C "$MAIN_ROOT" worktree add -q "$WORKTREE_DIR" -b "$BRANCH" "$BASE_REF"

if [[ -n "${FACTORY_SESSION_ID:-}" ]] && LC_ALL=C bash -c '[[ "$1" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$ ]]' _ "$FACTORY_SESSION_ID"; then
  repair_session_files_dir "$WORKTREE_DIR" "$FACTORY_SESSION_ID"
  mkdir -p "$WORKTREE_DIR/sessions/$FACTORY_SESSION_ID/files"
fi

if [[ "$NATIVE" -eq 0 ]]; then
  SBX_CMD=(sbx run --name "$WORKER" sbx/opencode:latest "$WORKTREE_DIR")
  if [[ "$MODE" == "light" ]]; then
    SBX_CMD=(nice -n 10 "${SBX_CMD[@]}")
  elif [[ "$MODE" == "overnight" ]] && command -v caffeinate >/dev/null 2>&1; then
    SBX_CMD=(caffeinate -i "${SBX_CMD[@]}")
  fi
  echo "Launching worker '$WORKER' in Docker sbx microVM ($WORKTREE_DIR, mode: $MODE)..."
  cd "$WORKTREE_DIR"
  exec "${SBX_CMD[@]}"
fi

# --native: macOS Seatbelt (sandbox-exec) zero-RAM jail
# shortcut: Seatbelt shares the macOS kernel/Mach IPC and is deprecated by Apple; use sbx microVM for untrusted code.
# A force-killed worker can't clean up after itself, so remove folders whose spawn.sh is gone.
for stale in "${TMPDIR:-/tmp}"/kaynes-factory-*; do
  if [[ -f "$stale/spawn.pid" ]] && ! kill -0 -- "$(tr -cd 0-9 < "$stale/spawn.pid")" 2>/dev/null; then
    rm -rf "$stale"
  fi
done
WORKER_TMP="$(mktemp -d "${TMPDIR:-/tmp}/kaynes-factory-${WORKER}.XXXXXX")"
trap 'rm -rf "$WORKER_TMP"' EXIT INT TERM
echo "$$" > "$WORKER_TMP/spawn.pid"
mkdir -p "$WORKER_TMP/xdg-data" "$WORKER_TMP/xdg-state" "$WORKER_TMP/xdg-cache"
if [[ -z "$TASK_PROMPT$EXEC_CMD" && -d "$HOME/.cache/opencode" ]]; then
  # APFS copy-on-write clone gives workers installed plugins (ponytail/superpowers) without exposing host opencode.db
  cp -cR "$HOME/.cache/opencode" "$WORKER_TMP/xdg-cache/opencode" 2>/dev/null || cp -R "$HOME/.cache/opencode" "$WORKER_TMP/xdg-cache/opencode"
fi

realpath_sbpl() {
  python3 -c 'import os,sys; p=os.path.realpath(sys.argv[1]); print(p.replace("\\","\\\\").replace("\"","\\\""))' "$1"
}

HOME_REAL="$(realpath_sbpl "$HOME")"
FRAMEWORK_REAL="$(realpath_sbpl "$FRAMEWORK_ROOT")"
MAIN_REAL="$(realpath_sbpl "$MAIN_ROOT")"
WORKTREE_REAL="$(realpath_sbpl "$WORKTREE_DIR")"
COMMON_REAL="$(realpath_sbpl "$COMMON_DIR")"
WORKER_TMP_REAL="$(realpath_sbpl "$WORKER_TMP")"

mkdir -p "$COMMON_DIR/refs/heads/worker" "$COMMON_DIR/logs/refs/heads/worker"

BOARD_FILE="$MAIN_REAL/BOARD.md"
CONTROL_DIR=""
CONTROL_ALLOW=""
if [[ -n "${FACTORY_SESSION_ID:-}" ]] && LC_ALL=C bash -c '[[ "$1" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$ ]]' _ "$FACTORY_SESSION_ID"; then
  repair_session_files_dir "$MAIN_REAL" "$FACTORY_SESSION_ID"
  mkdir -p "$MAIN_REAL/sessions/$FACTORY_SESSION_ID/files"
  BOARD_FILE="$MAIN_REAL/sessions/$FACTORY_SESSION_ID/board.md"
  CONTROL_DIR="$MAIN_REAL/sessions/$FACTORY_SESSION_ID/.control/$WORKER"
  mkdir -p "$CONTROL_DIR"
  CONTROL_DIR_REAL="$(realpath_sbpl "$CONTROL_DIR")"
  CONTROL_ALLOW="  (subpath \"$CONTROL_DIR_REAL\")"
fi
touch "$BOARD_FILE"

# Only a localhost LM Studio is reachable from the jail, so take just the port from LM_STUDIO_HOST.
LM_STUDIO_PORT=1234
LM_STUDIO_RE='^(https?://)?(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\])?(:([0-9]{1,5}))?(/.*)?$'
if [[ "${LM_STUDIO_HOST:-}" =~ $LM_STUDIO_RE ]]; then
  LM_STUDIO_PORT="${BASH_REMATCH[4]:-$LM_STUDIO_PORT}"
else
  echo "WARNING: LM_STUDIO_HOST '$LM_STUDIO_HOST' is not a localhost address; the sandbox may block it." >&2
fi
if [[ -n "$EXEC_CMD" || -n "$TASK_PROMPT" ]]; then
  # Keeps workers away from the Command Center API and any other local server, including ones they start themselves.
  LOCAL_PORT="$LM_STUDIO_PORT"
else
  # Interactive OpenCode talks to its own private server on a random localhost port.
  LOCAL_PORT="*"
fi

PROFILE="$WORKER_TMP/seatbelt.sb"
cat > "$PROFILE" <<EOF
(version 1)
(allow default)

; Allow writes strictly inside this worker's worktree, session board, worker tmp, and scoped git dirs
(deny file-write*)
(allow file-write*
  (subpath "$WORKTREE_REAL")
  (literal "$BOARD_FILE")
$CONTROL_ALLOW
  (subpath "$WORKER_TMP_REAL")
  (subpath "$COMMON_REAL/worktrees/$WORKER")
  (subpath "$COMMON_REAL/objects")
  (subpath "$COMMON_REAL/refs/heads/worker")
  (subpath "$COMMON_REAL/logs/refs/heads/worker")
  (literal "/dev/null")
  (literal "/dev/tty")
  (regex #"^/dev/ttys[0-9]+$"))

; Explicitly block writing to git hooks, config, main ref, or remotes (prevents host RCE via git)
(deny file-write*
  (subpath "$COMMON_REAL/hooks")
  (subpath "$COMMON_REAL/info")
  (literal "$COMMON_REAL/HEAD")
  (literal "$COMMON_REAL/packed-refs")
  (subpath "$COMMON_REAL/refs/heads/main")
  (subpath "$COMMON_REAL/refs/remotes")
  (regex #"^$COMMON_REAL/config"))

; 2. Deny reading all of \$HOME, the workspace and the framework (wherever they are), then allow only this worktree and minimal runtime files
(deny file-read-data
  (subpath "$HOME_REAL")
  (subpath "$MAIN_REAL")
  (subpath "$FRAMEWORK_REAL"))
(allow file-read-data
  (subpath "$WORKTREE_REAL")
  (subpath "$COMMON_REAL")
  (literal "$BOARD_FILE")
$CONTROL_ALLOW
  (literal "$MAIN_REAL/swarm/pre-commit")
  (literal "$FRAMEWORK_REAL/swarm/pre-commit")
  (literal "$FRAMEWORK_REAL/swarm/worker.py")
  (subpath "$WORKER_TMP_REAL")
  (subpath "$HOME_REAL/.opencode")
  (subpath "$HOME_REAL/.config/opencode")
  (literal "$HOME_REAL/.gitconfig"))

; 3. Restrict outbound network to localhost (LM Studio only, or any port for interactive OpenCode), HTTP/HTTPS, and DNS
(deny network-outbound)
(allow network-bind (local ip "localhost:*"))
(allow network-inbound (local ip "localhost:*"))
(allow network-outbound
  (remote ip "localhost:$LOCAL_PORT")
  (remote tcp "*:80")
  (remote tcp "*:443")
  (remote udp "*:53")
  (remote tcp "*:53")
  (remote unix-socket (literal "/private/var/run/mDNSResponder")))
EOF

OC_MODEL="$MODEL"
[[ "$OC_MODEL" == lmstudio/* ]] || OC_MODEL="lmstudio/$OC_MODEL"
if [[ -n "$TASK_PROMPT" ]]; then
  OC_CONFIG="{\"model\":\"$OC_MODEL\",\"plugins\":[]}"
else
  OC_CONFIG="{\"model\":\"$OC_MODEL\"}"
fi

CLEAN_ENV=(
  "PATH=$PATH"
  "HOME=$HOME"
  "USER=${USER:-$(id -un)}"
  "TERM=${TERM:-xterm-256color}"
  "LANG=${LANG:-en_US.UTF-8}"
  "TMPDIR=$WORKER_TMP_REAL"
  "XDG_DATA_HOME=$WORKER_TMP_REAL/xdg-data"
  "XDG_STATE_HOME=$WORKER_TMP_REAL/xdg-state"
  "XDG_CACHE_HOME=$WORKER_TMP_REAL/xdg-cache"
  "npm_config_cache=$WORKER_TMP_REAL/npm-cache"
  "GIT_CONFIG_COUNT=1"
  "GIT_CONFIG_KEY_0=commit.gpgsign"
  "GIT_CONFIG_VALUE_0=false"
  "OPENCODE_CONFIG_CONTENT=$OC_CONFIG"
  "LM_STUDIO_HOST=${LM_STUDIO_HOST:-127.0.0.1:$LM_STUDIO_PORT}"
  "FACTORY_MODE=$MODE"
  "FACTORY_MODEL=$MODEL"
  "FACTORY_WORKER=$WORKER"
  "FACTORY_CONTEXT_TOKENS=${FACTORY_CONTEXT_TOKENS:-8192}"
  "FACTORY_BOARD=$BOARD_FILE"
  "FACTORY_SESSION_ID=${FACTORY_SESSION_ID:-}"
  "FACTORY_CONTROL_DIR=${CONTROL_DIR_REAL:-}"
  "FACTORY_CAN_SPAWN=${FACTORY_CAN_SPAWN:-0}"
  "FACTORY_ALLOWED_ROLES=${FACTORY_ALLOWED_ROLES:-}"
  "FACTORY_ROLE=${FACTORY_ROLE:-general}"
  "FACTORY_PARENT=${FACTORY_PARENT:-orchestrator}"
  "FACTORY_DEPTH=${FACTORY_DEPTH:-1}"
)

RUN_CMD=(env -i "${CLEAN_ENV[@]}")
if [[ "$MODE" == "light" ]]; then
  RUN_CMD=(nice -n 10 "${RUN_CMD[@]}")
elif [[ "$MODE" == "overnight" ]] && command -v caffeinate >/dev/null 2>&1; then
  RUN_CMD=(caffeinate -i "${RUN_CMD[@]}")
fi

cd "$WORKTREE_DIR"
if [[ -n "$EXEC_CMD" ]]; then
  "${RUN_CMD[@]}" sandbox-exec -f "$PROFILE" /bin/bash -c "$EXEC_CMD"
elif [[ -n "$TASK_PROMPT" ]]; then
  echo "Launching worker '$WORKER' in macOS Seatbelt ($WORKTREE_DIR, mode: $MODE, model: $MODEL)..."
  "${RUN_CMD[@]}" sandbox-exec -f "$PROFILE" /usr/bin/python3 -u "$FRAMEWORK_REAL/swarm/worker.py" "$MODEL" "$TASK_PROMPT"
else
  OPENCODE_BIN="$(command -v opencode || echo "$HOME/.opencode/bin/opencode")"
  if [[ ! -x "$OPENCODE_BIN" ]]; then
    echo "ERROR: opencode binary not found or not executable at '$OPENCODE_BIN'" >&2
    exit 1
  fi
  echo "Launching worker '$WORKER' in macOS Seatbelt ($WORKTREE_DIR, mode: $MODE, model: $MODEL)..."
  "${RUN_CMD[@]}" sandbox-exec -f "$PROFILE" "$OPENCODE_BIN" --standalone
fi
