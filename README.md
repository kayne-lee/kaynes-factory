# Kayne's Factory

A sandboxed public "agent house" for running local AI agent swarms (OpenCode + Ollama) on macOS Apple Silicon without letting agents escape to sensitive host files or leak secrets into public commits.

## Rooms
- `ideas/` — brainstorms, specs, and pitches
- `research/` — research notes and comparisons
- `experiments/` — quick spikes and prototypes
- `projects/` — small apps, tools, and features
- `swarm/` — task board (`TASKS.md`), worker launcher (`spawn.sh`), cleanup (`cleanup.sh`), and pre-commit secret guard

## Quick Start

1. **Install the local secret-scanning pre-commit hook** (once per clone):
   ```bash
   ./swarm/install-hooks.sh
   ```

2. **Spawn an isolated swarm worker** (creates `.worktrees/<name>` on branch `worker/<name>`):
   ```bash
   # Default: Docker Sandboxes (sbx) Apple Hypervisor microVM (requires `brew install docker/tap/sbx && sbx login`)
   ./swarm/spawn.sh research-1

   # Zero-RAM fallback: macOS native Seatbelt sandbox (`sandbox-exec`)
   ./swarm/spawn.sh coder-1 --native --model ollama/huihui_ai/qwen3-coder-abliterated:30b
   ```

3. **Review and merge worker output:**
   ```bash
   git diff main..worker/coder-1
   git merge worker/coder-1
   ./swarm/cleanup.sh coder-1
   ```
