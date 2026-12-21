# Session-Scoped Orchestrator & Swarm UX Design

## Intent & Why
Make every session feel like one self-contained, understandable **Orchestrator** run: the right panel belongs strictly to the active session, live subagent activity reads as clean status messages instead of raw token-per-line terminal dumps, one **Stop all** control halts the Orchestrator and every running subagent together, and the Orchestrator automatically wakes up and continues when its subagents finish instead of silently stopping.

## Approaches Considered
- **Approach A — Full Session Isolation (Selected):** Drop the SVG graph; scope the right panel (`Swarm`, `Files`, `Board`) strictly to the active session, persist a `Completed` agent history in the session JSON even after merged branches are cleaned up, and give each session its own `sessions/<id>.board.md` deleted with the session.
- **Approach B — Session Swarm + Shared Global Board:** Same Running/Completed Swarm list, but keeps a single global `BOARD.md` across sessions. Rejected because unrelated sessions pollute each other's board.

## Design

### 1. Rename Coordinator -> Orchestrator
- Update all user-facing UI labels (`New orchestrator`, `Orchestrator 1`, composer placeholder, status text, toasts) and backend system prompt terminology from `Coordinator` to `Orchestrator`.

### 2. Right Panel: Full Session Isolation (Approach A)
- **Swarm tab (no SVG graph):**
  - Strictly filtered to workers belonging to the active session (`session.workers` + `session.completed_workers`).
  - Two clean sections: **Running (N)** and **Completed (N)**.
  - Each Running card shows name, mode/elapsed time, assigned task snippet, and its latest clean status message (not raw JSON/fragments).
  - Each Completed card is persisted in `<WORKSPACE_ROOT>/sessions/<id>.json` (`completed_workers`) when a worker exits or merges, keeping name, status (`merged` / `finished` / `failed`), duration, task snippet, files produced, and final summary even after its git branch is auto-cleaned.
- **Board tab:**
  - Per-session board stored at `<WORKSPACE_ROOT>/sessions/<id>.board.md`.
  - Passed to spawned workers via `FACTORY_BOARD` so workers in a session only read/write their own session's board.
  - Automatically deleted when the session is deleted.
- **Files tab:**
  - Keeps the `This session (N)` / `All vault (M)` toggle (defaulting to `This session`).

### 3. Clean Subagent Progress Messages (Fixing Token-Per-Line Dump)
- In `WorkerSession._read_loop`, properly line-buffer PTY output (accumulate bytes until `\n`) instead of splitting every streamed token chunk onto its own line.
- Maintain two clean views per worker:
  - `events`: structured plain-English activity lines parsed from `[Tool]`, `[Result]`, `[Checkpointed]`, `[Worker finished]`, `[Ollama error]` (e.g. `Searching web: "freight logistics"`, `Writing research/yc-freight.md`, `Running shell: git commit...`, `Finished work`).
  - `final_output` and `reasoning`: cleanly accumulated complete paragraphs (no word-per-line breaks), with `Reasoning` collapsed by default in the drawer.
- Worker cards and the Subagent Drawer's **Progress** tab render `events` + `final_output` + collapsible `Reasoning`, while **Terminal** still shows the full raw PTY if needed.

### 4. Unified "Stop All" & Active Run Status UX
- New endpoint `POST /api/sessions/stop_all`: stops the active Orchestrator (if running) AND every running subagent belonging to that session in one click.
- In the UI: whenever either the Orchestrator OR any subagent in the current session is running, show a clear status bar right above the composer (e.g. `Orchestrator waiting · 2 subagents running` with a red **Stop all** button) so it is always obvious what is running and how to halt everything at once.

### 5. Auto-Continue When Subagents Finish
- Inside `chat_stream` (`ui/server.py`), if the Orchestrator ends a model round with no tool calls **while this session still has running subagents**, do NOT terminate the stream:
  - Emit a `status_update` (`"Waiting for N running subagents to finish..."`).
  - Poll until each active subagent exits, emitting a `status_update` as each one finishes (`"Subagent scout-health finished."`) and recording its completed summary in the session JSON.
  - Once all active subagents in the wave finish, inject a tool/system continuation message into `convo` summarizing the finished workers and prompting the Orchestrator to merge their work, update the user, and continue to the next step until the overall goal is complete (or stop cleanly if the user clicked **Stop all** or the Orchestrator has no remaining work and no running subagents).

## Non-Goals
- No peer-to-peer subagent mesh or sub-subagent spawning (keeps local 24 GB Ollama fast and predictable).
- No changes to the macOS Seatbelt sandbox or public/private repo split.
