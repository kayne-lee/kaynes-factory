#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${1:-8787}"
UV_BIN="$(command -v uv || echo "$HOME/.local/bin/uv")"
if [[ ! -x "$UV_BIN" ]]; then
  echo "ERROR: uv not found. Install uv to run Kayne's Factory Command Center." >&2
  exit 1
fi
exec "$UV_BIN" run --script "$REPO_ROOT/ui/server.py" --port "$PORT"
