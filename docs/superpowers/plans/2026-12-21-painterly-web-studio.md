# Kayne's Factory Painterly Web Studio — Short Design & Plan

**Branch / PR:** `feat/painterly-web-studio` (PR #4)  
**Goal:** Optional, zero-dependency local web studio (`./swarm/ui.sh`, `http://127.0.0.1:8787`) with an original oil-painting backdrop, zero AI-slop copy/chrome, and live controls for rooms, worker diffs, and spawning sandboxed workers.

## Files
- `ui/static/painting.png` — original impasto oil painting backdrop
- `ui/index.html` — single-file painterly studio UI (HTML + CSS + vanilla JS, Fraunces + Plus Jakarta Sans + JetBrains Mono, zero em/en dashes, zero ALL-CAPS eyebrows)
- `ui/server.py` — Python 3 stdlib `ThreadingHTTPServer` bound strictly to `127.0.0.1`
  - `GET /` → serves `ui/index.html`
  - `GET /static/painting.png` → serves painting
  - `GET /api/state` → returns rooms (`ideas`, `research`, `experiments`, `projects`) with file lists, `swarm/TASKS.md`, active `.worktrees/*` workers, and `worker/*` branches
  - `GET /api/file?room=<room>&path=<relpath>` → safely reads a file inside the allowed room (rejects path traversal)
  - `GET /api/diff?worker=<name>` → validates worker slug and returns `git diff main..worker/<name>` + commit log
  - `POST /api/spawn` → validates worker slug/mode/model, creates worktree via `swarm/spawn.sh` (or `--native --exec` / non-interactive task runner) and returns status + launch command
  - `POST /api/cleanup` → validates worker slug and runs `swarm/cleanup.sh <name> [--force]`
- `swarm/ui.sh` — tiny launcher (`python3 ui/server.py --port 8787`)
- `tests/test_ui.sh` — TDD test suite verifying localhost binding, `/api/state`, path-traversal rejection on `/api/file`, worker-name validation on `/api/diff` & `/api/cleanup`, and zero em/en dashes in `ui/index.html`.
