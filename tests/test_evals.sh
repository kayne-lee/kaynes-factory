#!/usr/bin/env bash
# Eval harness self-check: no model needed. Verifies every reference solution passes its hidden
# tests, empty solutions fail, timeouts kill children, and the jail cannot read the answers.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 evals/run.py --check
echo "PASS: eval harness self-check passed"
