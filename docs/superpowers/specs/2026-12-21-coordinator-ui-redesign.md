# Kayne's Factory — Clean Coordinator UI Redesign (Short Design)

**Goal:** Simplify Kayne's Factory into a calm, Codex / Claude / Antigravity-style 3-pane interface built specifically for long-running research and ideation swarms.

## Core Mental Model
- **One Session = One Coordinator:** Each session in the left sidebar is an independent Coordinator with its own persisted chat history. Only **one** Coordinator can run at a time (server-enforced lock).
- **Runs until done:** A Coordinator loops continuously (with auto-compaction + manual **Compact** button) until its goal is complete or you click **Stop**.
- **Mode-driven swarms:** The active top-bar mode (`Light` = 9B, laptop-friendly; `Overnight` = 30B + `caffeinate -i`) is passed straight to the Coordinator and every sandboxed worker it spawns.

## Layout (Frosted Dark Glass, Zero Clutter)
- **Top bar (48px):** `Kayne's Factory` + active session title on left; `Light | Overnight` switch + local model picker on right. (Removes `New worker` button and center `Chat / Terminal / Document` tab strip.)
- **Left sidebar (220px):** **Sessions only** (`+ New session` button + list of Coordinator sessions with pulsing green dot on the active one). Removes Rooms tree and Swarm list from the left.
- **Center pane (flex):** Pure centered chat column (like Claude / Codex / AGY) with rendered Markdown, collapsible live `Reasoning`, clickable inline tool chips, and a clean bottom composer (`Compact`, `Clear`, `Send` / `Stop`).
- **Right panel (340px) — 3 tabs (`Swarm` | `Files` | `Board`):**
  - **Swarm:** Live SVG topology graph (`Coordinator` → subagents) + clickable worker cards. Clicking any subagent opens a frosted slide-over drawer with its **Assigned task**, **Full live reasoning/progress**, **Terminal** toggle, and **Diff / Merge / Stop**.
  - **Files:** Flat list of files touched/created across `ideas/`, `research/`, `experiments/`, `projects/`. Clicking any file opens a frosted Markdown reader/editor drawer.
  - **Board:** Shared `BOARD.md` where subagents talk to each other, with auto-compact (>80 lines), manual **Compact**, and quick post box.

## Approaches Considered
1. **Refactor `ui/index.html` in place (Picked):** Keeps the already-hardened FastAPI + Seatbelt + `worker.py` + private `kaynes-vault` backend untouched (just passes `mode` into `POST /api/chat` so the Coordinator respects `Light` vs `Overnight` when spawning workers), while cutting ~300 lines of UI chrome from `ui/index.html`.
2. **Rewrite frontend in React/Vite:** Unnecessary build step and `node_modules` bloat for a single-page local app.

## Non-Goals
- No standalone terminal-first workflow (terminal lives inside the subagent drawer when you click a worker).
- No Rooms folder tree or Swarm list in the left sidebar.
