# Kayne's Factory

A local-first, sandboxed multi-agent **Orchestrator & Swarm** command center for macOS Apple Silicon (Ollama + macOS Seatbelt / Docker `sbx`). Run long-horizon research, ideation, and coding swarms locally without letting agents escape to host files or leak secrets into public commits.

## Architecture

- **`ui/`** — Localhost-only FastAPI command center (`http://127.0.0.1:8787`, zero build step):
  - `ui/server.py` — FastAPI app, Host/Origin/CSRF/CSP security middleware, HTTP & WebSocket routes
  - `ui/config.py` — workspace paths, regex validators, git/room/model helpers
  - `ui/sessions.py` — disk-backed sessions (`sessions/<id>.json`), auto-naming, per-session boards (`sessions/<id>.board.md`), private GitHub sync
  - `ui/workers.py` — sandboxed PTY `WorkerSession`, structured progress parser, git merge/cleanup, Ollama memory auto-unload
  - `ui/orchestrator.py` — Orchestrator tool suite, streaming auto-continue loop, retries, and session compaction
  - `ui/index.html`, `ui/static/styles.css`, `ui/static/app.js` — frosted dark-glass UI with session-scoped **Swarm** (Running/Completed), **Files**, and **Board** panels plus unified **Stop all**
- **`swarm/`** — Sandboxed worker execution:
  - `swarm/spawn.sh` — isolated git worktree + macOS Seatbelt (`--native`) or Docker `sbx` jail with `light` (9B, `nice -n 10`) and `overnight` (30B, `caffeinate -i`) modes
  - `swarm/worker.py` — zero-dependency Python stdlib headless worker with web search (DuckDuckGo Lite), URL fetch, file/shell tools, session board, retries, and crash checkpointing
  - `swarm/cleanup.sh`, `swarm/pre-commit`, `swarm/install-hooks.sh`, `swarm/ui.sh`
- **`tests/`** — `test_ui.sh`, `test_pre_commit.sh`, `test_sandbox.sh`

## Public Framework + Private Vault Setup

Keep `kaynes-factory` 100% public while storing all real ideas, research, sessions, and worker branches in a separate private git repo:

```bash
# 1. Install the secret-scanning pre-commit hook (once per repo)
./swarm/install-hooks.sh

# 2. Launch the Command Center pointed at your private vault repo
FACTORY_WORKSPACE=/path/to/your-private-vault ./swarm/ui.sh
# Opens at http://127.0.0.1:8787
```

- **Auto-sync guard:** `Sync` and post-turn auto-commits push only to your private `FACTORY_WORKSPACE` repo and refuse (`403`) to push to the public `kaynes-factory` repo.
- **Session isolation:** Each session is one Orchestrator with its own Running/Completed subagents, owned artifacts, and isolated message board. Deleting a session removes its chat history, tied workers/branches, board, and exclusively-owned artifacts.
- **Memory cleanup:** Idle Ollama models are automatically unloaded (`keep_alive: 0`) when a run finishes or when you click **Stop all**.

## CLI Usage (Optional)

```bash
# Spawn an isolated worker manually
./swarm/spawn.sh scout-1 --native --mode light
./swarm/spawn.sh coder-1 --native --mode overnight

# Review, merge, and clean up
git diff main..worker/coder-1
git merge worker/coder-1
./swarm/cleanup.sh coder-1
```
