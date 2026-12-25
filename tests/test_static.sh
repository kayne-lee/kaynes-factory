#!/usr/bin/env bash
# Fast local/CI gate: parse-check every shell, Python, and JS source before running slower suites.
set -euo pipefail
cd "$(dirname "$0")/.."
git ls-files -z '*.py' | xargs -0 python3 -m py_compile
for f in swarm/*.sh tests/*.sh; do
  bash -n "$f"
done
for f in ui/static/*.js tests/*.mjs; do
  node --check "$f"
done
echo "PASS: all shell, Python, and JS sources parse"
