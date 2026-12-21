#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVER="$REPO_ROOT/ui/server.py"
HTML="$REPO_ROOT/ui/index.html"
LAUNCHER="$REPO_ROOT/swarm/ui.sh"

if [[ ! -f "$SERVER" || ! -f "$HTML" || ! -x "$LAUNCHER" ]]; then
  echo "FAIL: ui/server.py, ui/index.html, or swarm/ui.sh missing"
  exit 1
fi

# 1. Zero AI-slop copy/style checks (no em/en dashes, no ALL-CAPS eyebrows)
python3 - "$HTML" <<'PY'
import sys
text = open(sys.argv[1], encoding="utf-8").read()
if "\u2014" in text or "\u2013" in text:
    print("FAIL: em/en dash found in ui/index.html")
    sys.exit(1)
if "text-transform: uppercase" in text.lower():
    print("FAIL: text-transform: uppercase found in ui/index.html")
    sys.exit(1)
PY

# 2. Start server on an ephemeral localhost port
PORT=18787
python3 "$SERVER" --port "$PORT" >/tmp/kaynes-factory-ui-test.log 2>&1 &
PID=$!
trap 'kill "$PID" 2>/dev/null || true; rm -f /tmp/kaynes-factory-ui-test.log' EXIT

for _ in $(seq 1 30); do
  if curl -sS "http://127.0.0.1:$PORT/api/state" >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

# 3. GET / returns HTML
HOME_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/")"
if [[ "$HOME_CODE" != "200" ]]; then
  echo "FAIL: GET / returned $HOME_CODE"
  exit 1
fi

# 4. GET /api/state returns valid JSON with expected top-level keys
STATE_JSON="$(curl -sS "http://127.0.0.1:$PORT/api/state")"
python3 - "$STATE_JSON" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
assert set(["ideas", "research", "experiments", "projects"]).issubset(data["rooms"].keys()), data["rooms"].keys()
assert isinstance(data["workers"], list)
assert isinstance(data["tasks"], str)
PY

# 5. Path traversal and disallowed rooms are blocked
TRAV_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/file?room=ideas&path=../../.git/config")"
if [[ "$TRAV_CODE" != "400" && "$TRAV_CODE" != "403" ]]; then
  echo "FAIL: path traversal returned $TRAV_CODE"
  exit 1
fi

BAD_ROOM_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/file?room=swarm&path=spawn.sh")"
if [[ "$BAD_ROOM_CODE" != "400" ]]; then
  echo "FAIL: disallowed room returned $BAD_ROOM_CODE"
  exit 1
fi

# 6. Invalid worker name rejected on /api/diff
BAD_DIFF_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/diff?worker=../escape")"
if [[ "$BAD_DIFF_CODE" != "400" ]]; then
  echo "FAIL: invalid worker diff returned $BAD_DIFF_CODE"
  exit 1
fi

echo "PASS: all web studio UI and security tests passed"
