# Session-Scoped Orchestrator & Swarm UX Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Isolate the right panel (Swarm, Files, Board) per session, replace the SVG graph with Running/Completed agent cards, fix raw token-per-line subagent progress output into clean messages, add a unified **Stop all** bar, rename Coordinator to Orchestrator, and auto-continue the Orchestrator with incremental chat updates when subagents finish.

**Architecture:** Extend `ui/server.py` with per-session boards (`sessions/<id>.board.md`), structured PTY line buffering & activity parsing in `WorkerSession`, persisted `completed_workers` metadata in session JSON, `POST /api/sessions/stop_all`, and an auto-continue wave loop inside `chat_stream`. Update `ui/index.html` to remove the SVG graph, render session-scoped Running/Completed cards + clean drawer progress + unified Stop all bar + Orchestrator copy.

**Tech Stack:** Python (FastAPI, Uvicorn, stdlib), Vanilla JS/HTML/CSS, Bash test suites.

**Spec:** `docs/superpowers/specs/2026-12-21-session-orchestrator-ux-design.md`

## Global Constraints
- Zero AI slop in UI (`ui/index.html`): no em dashes, no en dashes, no `text-transform: uppercase`.
- All commits on `kaynes-factory` must have NO `Co-Authored-By` trailers; incremental PRs merged to `main`.
- Strict public/private separation: never write or push private session/board/artifact data to `kaynes-factory`.
- All 3 existing test suites (`tests/test_ui.sh`, `tests/test_pre_commit.sh`, `tests/test_sandbox.sh`) must remain green.

## Review Focus
- PTY partial-token chunks split mid-word (e.g. `"Pl"` + `"aid"`) must buffer until `\n` before parsing/storing, never producing one-word-per-line output.
- Deleting a session must also delete its per-session board file (`sessions/<id>.board.md`).
- `POST /api/sessions/stop_all` must safely handle sessions with 0 running workers and reject invalid session IDs with `400`.
- Auto-continue loop in `chat_stream` must respect client disconnect / Stop all immediately and never spin infinitely if workers fail.
- Switching sessions in the UI must immediately switch Swarm, Files, and Board to that session's isolated data.

---

### Task 1: Per-session board, clean PTY message parser, completed worker history, and `stop_all` in `ui/server.py` & `swarm/spawn.sh`

**Files:**
- Modify: `ui/server.py`
- Modify: `swarm/spawn.sh` (pass `FACTORY_BOARD` env override if already set by `server.py`)
- Test: `tests/test_ui.sh`

**Interfaces:**
- Produces:
  - `board_path(session_id: str = "") -> str` (returns `sessions/<sid>.board.md` when valid `session_id` provided, else `BOARD.md`)
  - `WorkerSession.to_dict()` returning `events: list[str]`, `final_output: str`, `reasoning: str`, `last_event: str`, `status`, `exit_code`, `elapsed_sec`, `task`, `mode`, `model`
  - `record_completed_worker(sid: str, worker_summary: dict)` persisting into `<WORKSPACE_ROOT>/sessions/<sid>.json` under `completed_workers`
  - `GET /api/board?session_id=<sid>`, `POST /api/board` (with optional `session_id`), `POST /api/board/compact` (with optional `session_id`)
  - `POST /api/sessions/stop_all` stopping active Orchestrator + all running workers owned by `session_id`
  - `chat_stream` auto-continue loop waiting on active session workers and waking the Orchestrator with incremental `status_update` lines

- [ ] **Step 1:** Check `swarm/spawn.sh` to ensure `FACTORY_BOARD` respects an incoming env var from `ui/server.py` (defaulting to `$MAIN_ROOT/BOARD.md`).
- [ ] **Step 2:** Update `WorkerSession._read_loop` in `ui/server.py` to line-buffer PTY reads (`_partial`), parse `[Tool]`, `[Result]`, `[Reasoning]`, `[Output]`, `[Checkpointed]`, `[Worker finished]`, `[Ollama error]` into clean human-readable `events`, `reasoning`, and `final_output` (no token-per-line soup).
- [ ] **Step 3:** Add per-session `board_path(session_id)`, `record_completed_worker(sid, summary)`, delete `<sid>.board.md` in `delete_disk_session`, and add `POST /api/sessions/stop_all`.
- [ ] **Step 4:** Update `chat_stream` system prompt (Coordinator -> Orchestrator + incremental updates) and add auto-continue loop when the Orchestrator finishes a round while its session still has running subagents (emitting incremental `status_update` messages as each finishes and waking the Orchestrator to merge & continue).
- [ ] **Step 5:** Add tests to `tests/test_ui.sh` for per-session board isolation + deletion, `POST /api/sessions/stop_all` (400 on bad id, 200 on valid id), and a Python unit test verifying `WorkerSession` line buffering turns split token chunks (`"Pl"`, `"aid\n"`) into `"Plaid"` and parses `[Tool]` events cleanly.
- [ ] **Step 6:** Run `bash tests/test_ui.sh && bash tests/test_pre_commit.sh && bash tests/test_sandbox.sh` and confirm PASS.

### Task 2: Session-scoped Right Panel (no SVG graph), Clean Drawer Progress, Unified `Stop all` Bar, and Orchestrator Rename in `ui/index.html`

**Files:**
- Modify: `ui/index.html`
- Test: `tests/test_ui.sh`

**Interfaces:**
- Consumes: `GET /api/board?session_id=...`, `POST /api/sessions/stop_all`, `session.workers`, `session.completed_workers`, `worker.events`, `worker.final_output`, `worker.reasoning`, `worker.last_event`.

- [ ] **Step 1:** Remove the SVG swarm graph (`#swarm-graph` and `renderSwarmGraph`) and replace the Swarm tab body with session-scoped **Running (N)** and **Completed (N)** sections showing each agent's task snippet, status/duration, and latest clean event/files produced.
- [ ] **Step 2:** Update the Subagent Drawer **Progress** tab to show structured **Activity updates** (`events`), **Output** (`final_output`), and a collapsed-by-default **Reasoning** `<details>` (plus completed summary for already-merged workers).
- [ ] **Step 3:** Add a clear active-run status bar right above the composer whenever the Orchestrator OR any session subagent is running (e.g. `Orchestrator working · 2 subagents running` or `2 subagents running`) with a single red **Stop all** button calling `POST /api/sessions/stop_all` + aborting the chat stream.
- [ ] **Step 4:** Wire **Board** tab GET/POST/Compact to pass `session_id: currentSessionId` and reload on session switch; rename all UI strings from `Coordinator` to `Orchestrator`.
- [ ] **Step 5:** Run all 3 test suites (`tests/test_ui.sh`, `tests/test_pre_commit.sh`, `tests/test_sandbox.sh`), commit, merge PR #32, and restart `ui.sh 8787`.
