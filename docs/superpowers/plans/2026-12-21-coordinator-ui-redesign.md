# Clean Coordinator UI Redesign Implementation Plan

**Spec:** `docs/superpowers/specs/2026-12-21-coordinator-ui-redesign.md`  
**Branch:** `refactor/clean-coordinator-ui` (PR #26)

## Tasks
1. **Backend (`ui/server.py`):** Accept `mode` (`light|overnight`) in `POST /api/chat`, default Coordinator `spawn_worker` calls to that active `mode`, and instruct the Coordinator to send a clear progress update to the user every time it hears back from workers and to use `post_board`/`read_board`.
2. **Frontend (`ui/index.html`):** Simplify to a calm Claude/Codex/AGY frosted-glass 3-pane layout:
   - Left sidebar (`220px`): **Sessions only** (`+ New` + Coordinator sessions with pulsing green active indicator).
   - Center pane: Pure centered chat column (no `Chat | Terminal | Document` tab strip, no `New worker` modal), rendered Markdown, collapsible live `Reasoning`, inline tool chips, bottom composer (`Compact`, `Clear`, `Send` / `Stop`).
   - Right panel (`340px`): `Swarm` | `Files` | `Board` tabs. Clicking a subagent opens the slide-over Subagent Drawer (Status, Assigned task, full Live progress, embedded Terminal toggle, Diff/Merge/Stop). Clicking a file in `Files` opens a frosted Markdown reader/editor drawer.
3. **Verify:** Run all 3 test suites (`test_ui.sh`, `test_pre_commit.sh`, `test_sandbox.sh`), merge PR #26, restart `http://127.0.0.1:8787` on `kaynes-vault`, and visually verify via browser screenshot.
