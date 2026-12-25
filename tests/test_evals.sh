#!/usr/bin/env bash
# Eval harness self-check: no model needed. Verifies every reference solution passes its hidden
# tests, empty solutions fail, timeouts kill children, the jail cannot read the answers, and
# repeat/resume/summary/retry baseline logic works.
set -euo pipefail
export FACTORY_LM_AUTOSTART=0
cd "$(dirname "$0")/.."
python3 evals/run.py --check
python3 tests/test_evals.py
echo "PASS: eval harness self-check passed"
