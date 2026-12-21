#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${1:-8787}"
UV_BIN="$(command -v uv || echo "$HOME/.local/bin/uv")"
if [[ ! -x "$UV_BIN" ]]; then
  echo "ERROR: uv not found. Install uv to run Kayne's Factory Command Center." >&2
  exit 1
fi
WORKSPACE="${FACTORY_WORKSPACE:-$REPO_ROOT}"
HOOK="$(git -C "$WORKSPACE" rev-parse --path-format=absolute --git-path hooks/pre-commit 2>/dev/null || true)"
# A custom hook that calls ours is fine too.
if [[ ! -x "$HOOK" ]] || { ! cmp -s "$HOOK" "$REPO_ROOT/swarm/pre-commit" && ! grep -q 'swarm/pre-commit' "$HOOK"; }; then
  echo "WARNING: $WORKSPACE has no secret-scanning pre-commit hook. Install it with:" >&2
  echo "  \"$REPO_ROOT/swarm/install-hooks.sh\" \"$WORKSPACE\"" >&2
fi
exec "$UV_BIN" run --script "$REPO_ROOT/ui/server.py" --port "$PORT"
