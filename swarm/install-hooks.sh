#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
HOOK_DIR="$(git rev-parse --git-common-dir)/hooks"
mkdir -p "$HOOK_DIR"
ln -sf "$REPO_ROOT/swarm/pre-commit" "$HOOK_DIR/pre-commit"
chmod +x "$REPO_ROOT/swarm/pre-commit"
echo "Installed pre-commit secret guard at $HOOK_DIR/pre-commit"
