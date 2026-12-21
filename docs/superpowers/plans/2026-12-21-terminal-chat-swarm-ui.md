# Kayne's Factory Command Center UI Implementation Plan

**Goal:** Replace the oil-painting page with a YC/a16z-grade (Linear / Vercel / Emdash style) local web workspace featuring direct streaming chat with local Ollama models, room-level browsing into specific items (`ideas/`, `research/`, `experiments/`, `projects/`), live interactive sandboxed worker terminals (`xterm.js` PTY), and a real-time subagent visualization panel.

**Architecture:** Single self-contained FastAPI + Uvicorn server (`ui/server.py`, PEP 723 inline deps launched via `uv run`) bound strictly to `127.0.0.1:8787` with `Host`, `Origin`, `Sec-Fetch-Site`, `Content-Type`, and `X-Factory-Token` security checks. Manages three live subsystems: (1) local Ollama streaming chat (`POST /api/chat`) with room-item context and 1-click save-to-room (`POST /api/file`), (2) sandboxed PTY worker manager (`pty.fork` wrapping `./swarm/spawn.sh --native`, WebSocket `/ws/terminal/{worker}`, ring buffer replay, and live status/activity snapshots), and (3) room/item tree + git diff/merge/cleanup endpoints.

**Tech Stack:** Python (`uv run`, `fastapi`, `uvicorn[standard]`, `httpx`), vanilla HTML/CSS/JS, `xterm.js` + `xterm-addon-fit`, SVG live swarm graph, `Inter` + `JetBrains Mono`.

## Layout & Visual Tokens (Linear / Vercel / Emdash)
- Ground `#09090B`, sidebar/inspector `#111113`, elevated surface `#18181B`, `1px` borders `#27272A`, primary ink `#FAFAFA`, muted ink `#A1A1AA`, primary CTA `#FAFAFA` on `#09090B`, status accents `#22C55E` (running), `#F59E0B` (dirty/working), `#71717A` (idle).
- Zero em/en dashes, zero ALL-CAPS eyebrows, zero decorative gradients or shadows.
- 3-pane workspace:
  - **Left Rail (240px):** Rooms (`Ideas`, `Research`, `Experiments`, `Projects`) expanding into specific files/folders you are working on, plus active Swarm workers.
  - **Center Pane (flex):** Mode tabs (`Chat` | `Terminal` | `Document`), streaming chat with local Ollama + prompt composer (`Light` / `Overnight` + model selector + **Send** or **Dispatch worker**), or live `xterm.js` PTY terminal for the selected worker.
  - **Right Inspector (340px):** `Swarm` tab (live SVG topology graph connecting Coordinator to each worker node + live status, model, elapsed time, and latest activity line) and `Diff` tab (live `git diff main..worker/<name>` + **Merge** / **Clean up**).

## Tasks
1. **Remove painting asset & write failing tests (`tests/test_ui.sh`)** — verify `/`, `/api/state`, `/api/file` (GET + POST save + path-traversal block), `/api/workers` spawn/stop, WebSocket auth rejection without valid token, CSRF/DNS-rebinding guards, and zero AI-slop check.
2. **Build `ui/server.py` + `swarm/ui.sh`** — `uv run` FastAPI server with Ollama streaming chat proxy, room file read/write, PTY worker manager with WebSocket bridge, and live subagent status telemetry.
3. **Build `ui/index.html`** — 3-pane YC/a16z dark workspace with expandable room items, streaming chat composer, `xterm.js` live terminal tab, and live SVG subagent visualization + diff inspector.
4. **Verify, visually inspect via screenshot, open PR #5, run fresh `pro` review, fix findings, and merge into `main`.**
