#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${1:-8787}"
exec python3 "$REPO_ROOT/ui/server.py" --port "$PORT"
