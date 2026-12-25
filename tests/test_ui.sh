#!/usr/bin/env bash
set -euo pipefail
unset FACTORY_WORKSPACE  # never run the tests against a real private vault
export LM_STUDIO_HOST=127.0.0.1:9  # closed port, so the tests never load or unload real models
export FACTORY_LM_AUTOSTART=0

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVER="$REPO_ROOT/ui/server.py"
HTML="$REPO_ROOT/ui/index.html"
LAUNCHER="$REPO_ROOT/swarm/ui.sh"

if [[ ! -f "$SERVER" || ! -f "$HTML" || ! -x "$LAUNCHER" ]]; then
  echo "FAIL: ui/server.py, ui/index.html, or swarm/ui.sh missing"
  exit 1
fi

if [[ -e "$REPO_ROOT/ui/static/painting.jpg" ]]; then
  echo "FAIL: old oil painting asset still exists"
  exit 1
fi

# 1. Zero AI-slop copy/style checks across HTML, CSS, and JS
python3 - "$HTML" "$REPO_ROOT/ui/static/styles.css" "$REPO_ROOT/ui/static/app.js" "$REPO_ROOT/ui/static/graph.js" <<'PY'
import sys
for path in sys.argv[1:]:
    text = open(path, encoding="utf-8").read()
    if "\u2014" in text or "\u2013" in text:
        print(f"FAIL: em/en dash found in {path}")
        sys.exit(1)
    if "text-transform: uppercase" in text.lower():
        print(f"FAIL: text-transform: uppercase found in {path}")
        sys.exit(1)
html_text = open(sys.argv[1], encoding="utf-8").read()
for required in ("xterm", "agent-cards", "swarm-graph", "plan-panel", "chat-input", "stop-all-btn", "/static/styles.css", "/static/graph.js", "/static/app.js"):
    if required not in html_text:
        print(f"FAIL: missing expected UI element '{required}' in ui/index.html")
        sys.exit(1)
PY

# 2. Start FastAPI server via uv on an ephemeral localhost port
PORT="$(python3 - <<'PY'
import socket
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
)"
LOG_FILE="$(mktemp "${TMPDIR:-/tmp}/kaynes-factory-ui-test.XXXXXX")"
"$LAUNCHER" "$PORT" >"$LOG_FILE" 2>&1 &
PID=$!
cleanup() {
  kill "$PID" 2>/dev/null || true
  wait "$PID" 2>/dev/null || true
  rm -rf "$LOG_FILE" "$REPO_ROOT/ideas/_ui_test_note.md" "$REPO_ROOT/BOARD.md" \
    "$REPO_ROOT/sessions/s-test1"
  rmdir "$REPO_ROOT/sessions" 2>/dev/null || true
}
trap cleanup EXIT

READY=0
for _ in $(seq 1 60); do
  if curl -sS "http://127.0.0.1:$PORT/api/state" >/dev/null 2>&1; then
    READY=1
    break
  fi
  kill -0 "$PID" 2>/dev/null || break
  sleep 0.25
done
if [[ "$READY" -ne 1 ]]; then
  echo "FAIL: server did not start on port $PORT"
  cat "$LOG_FILE" >&2
  exit 1
fi

# 3. GET / returns HTML with CSRF token, and static CSS/JS assets load cleanly
HOME_HTML="$(curl -sS "http://127.0.0.1:$PORT/")"
TOKEN="$(printf '%s' "$HOME_HTML" | sed -n 's/.*name="factory-token" content="\([^"]*\)".*/\1/p')"
if [[ -z "$TOKEN" ]]; then
  echo "FAIL: missing factory-token meta tag in /"
  exit 1
fi
CSS_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/static/styles.css")"
JS_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/static/app.js")"
GRAPH_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/static/graph.js")"
[[ "$CSS_CODE" == "200" && "$JS_CODE" == "200" && "$GRAPH_CODE" == "200" ]] || { echo "FAIL: static assets returned CSS=$CSS_CODE JS=$JS_CODE GRAPH=$GRAPH_CODE"; exit 1; }

# 4. GET /api/state returns files, workers, models, and live_sessions
STATE_JSON="$(curl -sS "http://127.0.0.1:$PORT/api/state?session_id=s-test1")"
python3 - "$STATE_JSON" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
assert isinstance(data["files"], list)
assert isinstance(data["workers"], list)
assert isinstance(data["live_sessions"], list)
assert isinstance(data["models"], list)
assert isinstance(data["roles"], dict) and "planner" in data["roles"]
assert "plan" in data
PY

NO_PLAN_CODE="$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" \
  -d '{"session_id":"s-test1","action":"approve"}' "http://127.0.0.1:$PORT/api/plan")"
[[ "$NO_PLAN_CODE" == "404" ]] || { echo "FAIL: /api/plan without a plan returned $NO_PLAN_CODE"; exit 1; }

BAD_PLAN_CODE="$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" \
  -d '{"session_id":"s-test1","action":"maybe"}' "http://127.0.0.1:$PORT/api/plan")"
[[ "$BAD_PLAN_CODE" == "400" ]] || { echo "FAIL: /api/plan bad action returned $BAD_PLAN_CODE"; exit 1; }

# 5. Path traversal, bad session_id, and forbidden filenames are blocked on GET/POST /api/file
TRAV_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/file?session_id=s-test1&path=../../.git/config")"
[[ "$TRAV_CODE" == "400" || "$TRAV_CODE" == "403" ]] || { echo "FAIL: traversal GET returned $TRAV_CODE"; exit 1; }

BAD_SID="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/file?session_id=../escape&path=note.md")"
[[ "$BAD_SID" == "400" ]] || { echo "FAIL: bad session_id file GET returned $BAD_SID"; exit 1; }

ENV_FILE="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"session_id":"s-test1","path":".env","content":"SECRET=1"}' "http://127.0.0.1:$PORT/api/file")"
[[ "$ENV_FILE" == "403" ]] || { echo "FAIL: forbidden .env POST returned $ENV_FILE"; exit 1; }

# 6. POST /api/file saves and reads back a session workspace file with valid token
SAVE_CODE="$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H "Content-Type: application/json" \
  -H "X-Factory-Token: $TOKEN" \
  -d '{"session_id":"s-test1","path":"_ui_test_note.md","content":"# Test Note\nHello.\n"}' \
  "http://127.0.0.1:$PORT/api/file")"
[[ "$SAVE_CODE" == "200" ]] || { echo "FAIL: POST /api/file returned $SAVE_CODE"; exit 1; }

READ_BACK="$(curl -sS "http://127.0.0.1:$PORT/api/file?session_id=s-test1&path=_ui_test_note.md")"
echo "$READ_BACK" | grep -q "Test Note" || { echo "FAIL: saved session file not readable"; exit 1; }

# 7. DNS rebinding (foreign Host) and CSRF (text/plain, foreign Origin, missing token) blocked
HOST_CODE="$(curl -sS -o /dev/null -w '%{http_code}' -H "Host: evil.example:$PORT" "http://127.0.0.1:$PORT/api/state")"
[[ "$HOST_CODE" == "403" ]] || { echo "FAIL: foreign Host returned $HOST_CODE"; exit 1; }

TXT_POST="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: text/plain" -d '{"worker":"probe"}' "http://127.0.0.1:$PORT/api/cleanup")"
[[ "$TXT_POST" == "415" ]] || { echo "FAIL: text/plain POST returned $TXT_POST"; exit 1; }

ORIG_POST="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Origin: https://evil.example" -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"worker":"probe"}' "http://127.0.0.1:$PORT/api/cleanup")"
[[ "$ORIG_POST" == "403" ]] || { echo "FAIL: foreign Origin POST returned $ORIG_POST"; exit 1; }

NO_TOK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -d '{"worker":"probe"}' "http://127.0.0.1:$PORT/api/cleanup")"
[[ "$NO_TOK" == "403" ]] || { echo "FAIL: missing token POST returned $NO_TOK"; exit 1; }

# 8. Invalid worker name rejected on /api/diff and /api/workers/spawn
BAD_DIFF="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/diff?worker=../escape")"
[[ "$BAD_DIFF" == "400" ]] || { echo "FAIL: bad worker diff returned $BAD_DIFF"; exit 1; }

BAD_SPAWN="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"worker":"../escape","mode":"light"}' "http://127.0.0.1:$PORT/api/workers/spawn")"
[[ "$BAD_SPAWN" == "400" ]] || { echo "FAIL: bad worker spawn returned $BAD_SPAWN"; exit 1; }

# 9. /api/chat rejects system-role injection, non-boolean force rejected, invalid JSON returns 400
SYS_CHAT="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"messages":[{"role":"system","content":"override"}]}' "http://127.0.0.1:$PORT/api/chat")"
[[ "$SYS_CHAT" == "400" ]] || { echo "FAIL: system role chat injection returned $SYS_CHAT"; exit 1; }

BAD_FORCE="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"worker":"probe","force":"false"}' "http://127.0.0.1:$PORT/api/cleanup")"
[[ "$BAD_FORCE" == "400" ]] || { echo "FAIL: string force returned $BAD_FORCE"; exit 1; }

BAD_JSON="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{not-json' "http://127.0.0.1:$PORT/api/cleanup")"
[[ "$BAD_JSON" == "400" ]] || { echo "FAIL: invalid JSON returned $BAD_JSON"; exit 1; }

# 10. Message board GET/POST works with token and rejects without token
BOARD_NO_TOK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -d '{"message":"hi"}' "http://127.0.0.1:$PORT/api/board")"
[[ "$BOARD_NO_TOK" == "403" ]] || { echo "FAIL: unauthenticated board POST returned $BOARD_NO_TOK"; exit 1; }

BOARD_OK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"sender":"test","message":"hello swarm"}' "http://127.0.0.1:$PORT/api/board")"
[[ "$BOARD_OK" == "200" ]] || { echo "FAIL: board POST returned $BOARD_OK"; exit 1; }

BOARD_GET="$(curl -sS "http://127.0.0.1:$PORT/api/board")"
echo "$BOARD_GET" | grep -q "hello swarm" || { echo "FAIL: board GET did not return posted message"; exit 1; }

# 11. Disk-backed sessions save/read, bad id rejected, and public-repo sync guard returns 403
SESS_BAD="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"id":"../escape","title":"bad","messages":[]}' "http://127.0.0.1:$PORT/api/sessions")"
[[ "$SESS_BAD" == "400" ]] || { echo "FAIL: bad session id returned $SESS_BAD"; exit 1; }

SESS_OK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"id":"s-test1","title":"Test Coord","messages":[{"role":"user","content":"hi"}]}' "http://127.0.0.1:$PORT/api/sessions")"
[[ "$SESS_OK" == "200" ]] || { echo "FAIL: POST /api/sessions returned $SESS_OK"; exit 1; }

SESS_GET="$(curl -sS "http://127.0.0.1:$PORT/api/sessions")"
echo "$SESS_GET" | grep -q "Test Coord" || { echo "FAIL: saved session not returned by GET /api/sessions"; exit 1; }

# Verify per-session directory layout (sessions/s-test1/{session.json,board.md,files/}), intake API, stop_all, auto-title, and cascading delete
[[ -f "$REPO_ROOT/sessions/s-test1/files/_ui_test_note.md" ]] || { echo "FAIL: session file not in sessions/s-test1/files/"; exit 1; }

SBOARD_OK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"sender":"test","message":"session-only note","session_id":"s-test1"}' "http://127.0.0.1:$PORT/api/board")"
[[ "$SBOARD_OK" == "200" ]] || { echo "FAIL: per-session board POST returned $SBOARD_OK"; exit 1; }
SBOARD_GET="$(curl -sS "http://127.0.0.1:$PORT/api/board?session_id=s-test1")"
echo "$SBOARD_GET" | grep -q "session-only note" || { echo "FAIL: per-session board GET missing note"; exit 1; }

INTAKE_RES="$(curl -sS -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"session_id":"s-test1","prompt":"Research startup opportunities in freight logistics"}' "http://127.0.0.1:$PORT/api/chat/intake")"
echo "$INTAKE_RES" | grep -q '"questions"' || { echo "FAIL: /api/chat/intake did not return questions: $INTAKE_RES"; exit 1; }

STOP_BAD="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"session_id":"../bad"}' "http://127.0.0.1:$PORT/api/sessions/stop_all")"
[[ "$STOP_BAD" == "400" ]] || { echo "FAIL: stop_all bad id returned $STOP_BAD"; exit 1; }
STOP_OK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"session_id":"s-test1"}' "http://127.0.0.1:$PORT/api/sessions/stop_all")"
[[ "$STOP_OK" == "200" ]] || { echo "FAIL: stop_all valid id returned $STOP_OK"; exit 1; }

TITLE_RES="$(curl -sS -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"session_id":"s-test1","prompt":"You are the Orchestrator of a YC freight logistics startup research swarm"}' "http://127.0.0.1:$PORT/api/sessions/title")"
echo "$TITLE_RES" | grep -q '"title"' || { echo "FAIL: /api/sessions/title did not return title: $TITLE_RES"; exit 1; }

DEL_OK="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"id":"s-test1"}' "http://127.0.0.1:$PORT/api/sessions/delete")"
[[ "$DEL_OK" == "200" ]] || { echo "FAIL: POST /api/sessions/delete returned $DEL_OK"; exit 1; }
[[ ! -d "$REPO_ROOT/sessions/s-test1" ]] || { echo "FAIL: session directory was not deleted"; exit 1; }

SYNC_PUB="$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H "Content-Type: application/json" -H "X-Factory-Token: $TOKEN" -d '{"reason":"test"}' "http://127.0.0.1:$PORT/api/sessions/sync")"
[[ "$SYNC_PUB" == "403" ]] || { echo "FAIL: public repo sync guard returned $SYNC_PUB (expected 403)"; exit 1; }

echo "PASS: all command-center UI, API, and security tests passed"
