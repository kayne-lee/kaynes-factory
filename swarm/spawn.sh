#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <worker-name> [--model <model>] [--native] [--exec \"<cmd>\"]" >&2
  exit 1
}

[[ $# -lt 1 ]] && usage
WORKER="$1"
shift

MODEL="ollama/huihui_ai/qwen3-coder-abliterated:30b"
NATIVE=0
EXEC_CMD=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model)
      [[ $# -lt 2 ]] && usage
      MODEL="$2"
      shift 2
      ;;
    --native)
      NATIVE=1
      shift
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

if [[ ! "$WORKER" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]; then
  echo "ERROR: worker name must match ^[a-z0-9][a-z0-9_-]{0,31}$ (got '$WORKER')" >&2
  exit 1
fi

if [[ "$NATIVE" -eq 0 ]] && ! command -v sbx >/dev/null 2>&1; then
  echo "ERROR: Docker Sandboxes ('sbx') not found." >&2
  echo "Install it with: brew trust docker/tap && brew install docker/tap/sbx && sbx login" >&2
  echo "Or run immediately with zero extra RAM using macOS Seatbelt: $0 $WORKER --native" >&2
  exit 1
fi

COMMON_DIR="$(git rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(dirname "$COMMON_DIR")"
WORKTREE_DIR="$MAIN_ROOT/.worktrees/$WORKER"
BRANCH="worker/$WORKER"

if [[ -e "$WORKTREE_DIR" ]] || git -C "$MAIN_ROOT" show-ref --verify --quiet "refs/heads/$BRANCH"; then
  echo "ERROR: worker '$WORKER' already exists ($WORKTREE_DIR or branch $BRANCH)." >&2
  echo "Clean it up first or pick a new worker name." >&2
  exit 1
fi

mkdir -p "$MAIN_ROOT/.worktrees"
git -C "$MAIN_ROOT" worktree add -q "$WORKTREE_DIR" -b "$BRANCH"

if [[ "$NATIVE" -eq 0 ]]; then
  echo "Launching worker '$WORKER' in Docker sbx microVM ($WORKTREE_DIR)..."
  cd "$WORKTREE_DIR"
  exec sbx run sbx/opencode:latest
fi

# --native: macOS Seatbelt (sandbox-exec) zero-RAM jail
# shortcut: macOS Seatbelt is deprecated by Apple; switch to sbx microVM if Apple removes sandbox-exec.
PROFILE="$(mktemp "${TMPDIR:-/tmp}/kaynes-factory-${WORKER}.XXXXXX.sb")"
trap 'rm -f "$PROFILE"' EXIT

cat > "$PROFILE" <<EOF
(version 1)
(allow default)

; Deny all writes everywhere by default
(deny file-write*)

; Allow writes strictly inside this worker's worktree, repo .git dir, and temp/tty
(allow file-write*
  (subpath "$WORKTREE_DIR")
  (subpath "$COMMON_DIR")
  (subpath "/tmp")
  (subpath "/private/tmp")
  (subpath "/private/var/folders")
  (literal "/dev/null")
  (literal "/dev/tty")
  (regex #"^/dev/ttys[0-9]+$"))

; Explicitly block sensitive host locations (last rule wins in Seatbelt)
(deny file-read* file-write*
  (subpath "$HOME/.ssh")
  (subpath "$HOME/.aws")
  (subpath "$HOME/.gnupg")
  (subpath "$HOME/.kube")
  (subpath "$HOME/.config/gh")
  (literal "$HOME/.netrc")
  (literal "$HOME/.npmrc")
  (literal "$HOME/.pypirc")
  (subpath "$HOME/Library/Keychains")
  (subpath "$HOME/Library/Mail")
  (subpath "$HOME/Library/Messages")
  (subpath "$HOME/Library/Safari")
  (subpath "$HOME/Library/Application Support/Google/Chrome")
  (subpath "$HOME/Desktop")
  (subpath "$HOME/Documents")
  (subpath "$HOME/Downloads")
  (subpath "$HOME/Pictures")
  (subpath "$HOME/Movies")
  (subpath "$HOME/Music"))
EOF

cd "$WORKTREE_DIR"
if [[ -n "$EXEC_CMD" ]]; then
  sandbox-exec -f "$PROFILE" /bin/bash -c "$EXEC_CMD"
else
  OPENCODE_BIN="$(command -v opencode || echo "$HOME/.opencode/bin/opencode")"
  echo "Launching worker '$WORKER' in macOS Seatbelt ($WORKTREE_DIR, model: $MODEL)..."
  sandbox-exec -f "$PROFILE" "$OPENCODE_BIN" -m "$MODEL"
fi
