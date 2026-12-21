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
   # Light mode (default): 9B model (6.6 GB) + nice -n 10 (lowers client/tool CPU priority)
   ./swarm/spawn.sh research-1 --native --mode light

   # Overnight / away mode: 30B model (18 GB) + caffeinate -i (prevents idle sleep)
   ./swarm/spawn.sh coder-1 --native --mode overnight

   # Override model in either mode (e.g. Gemma 4 26B overnight)
   ./swarm/spawn.sh idea-1 --native --mode overnight --model ollama/huihui_ai/gemma-4-abliterated:26b

   # Docker Sandboxes (sbx) microVM (--mode applies host nice/caffeinate; pick model via /models inside OpenCode)
   ./swarm/spawn.sh exp-1 --mode overnight
   ```

3. **Optional local web command center (Chat + live worker terminals + swarm graph, localhost only):**
   ```bash
   ./swarm/ui.sh
   # Opens at http://127.0.0.1:8787 (0 MB RAM when not running)

   # Keep your work in a separate private git repo while keeping this framework public:
   FACTORY_WORKSPACE=/path/to/your-private-vault ./swarm/ui.sh
   ```

4. **Review and merge worker output:**
   ```bash
   git diff main..worker/coder-1
   git merge worker/coder-1
   ./swarm/cleanup.sh coder-1
   ```
