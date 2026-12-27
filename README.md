# Kayne's Factory

[![CI](https://github.com/kayne-lee/kaynes-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/kayne-lee/kaynes-factory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A local-first, sandboxed multi-agent **Orchestrator & Swarm** command center for Apple Silicon. Run autonomous multi-wave research, ideation, and coding swarms on local LM Studio models with zero API costs, kernel-enforced macOS Seatbelt isolation, and strict public/private repo separation.

## Why Kayne's Factory

- **Role templates and a live swarm graph:** Spawn workers as **Scout**, **Deep-Dive Analyst**, **Planner**, **Creator**, **Critic**, or **Synthesizer** (or an un-roled general worker). The Swarm tab opens on a colour-coded graph of the Orchestrator and its helpers with pulsing running nodes, waiting Planners, dashed planned steps, merged/failed states, and click-through to each worker's drawer. List view is still one click away.
- **Per-spawn model overrides:** Roles pick a default mode; each `spawn_worker` call (and plan step) may override `model` with any installed chat model so parallel Creators or a Critic can use a different family. Keep `mode` matched to model size because `mode` drives the hardware budget.
- **Planner-led helpers:** A Planner can spawn up to 3 leaf helpers (`scout`, `analyst`, `creator`) through a private file control directory, wait for them without consuming hardware budget, and merge their branches into its own branch. Depth is capped at 2 (Orchestrator -> Planner -> leaf). The Orchestrator remains the only merger into `main`.
- **Plan preview gate:** For multi-wave work the Orchestrator can call `propose_plan`; the Swarm tab shows editable dashed planned nodes where you can add/remove/edit steps, change modes or models, approve, or reject before any worker spawns. Timeout auto-approves (`FACTORY_PLAN_TIMEOUT_SEC`, default 300s).
- **Hardware-aware worker budget:** Each mode uses a share of your Mac's GPU/RAM budget: **Light 40%** and **Overnight 85%** by default. Factory reads live GPU usage (`ioreg`), memory pressure, CPU cores and LM Studio's loaded model parallel slots, shows the estimated worker count in the top bar, and rejects spawns above it. Override with `FACTORY_LIGHT_BUDGET` / `FACTORY_OVERNIGHT_BUDGET` (percent, 5-100); `FACTORY_MAX_WORKERS` remains an optional absolute cap.
- **Zero API cost, 100% local LM Studio:** Switch between **Light mode** (`huihui-qwen3.5-9b-abliterated`, ~6.5 GB RAM, `nice -n 10` so your laptop stays snappy) and **Overnight mode** (`gpt-oss-20b-abliterated`, ~13 GB RAM, `caffeinate -i`). Models loaded by Factory auto-unload via `lms unload` when a run finishes or when you click **Stop all**.
- **Clarify upfront, then run autonomously:** New sessions start with an interactive **Clarifying Questions** card (clickable options + custom input + `Skip and run`) so the Orchestrator gathers constraints once, then spawns parallel subagents, waits, merges branches, reads outputs, and loops across waves on its own.
- **Runs outlive the browser tab:** A run belongs to the server. Close or reload the page and it keeps going; reopen it to pick up the live view. It ends when the goal is done, when you click **Stop all**, or after 8 hours.
- **Session-isolated workspaces:** Every session owns one self-contained directory (`sessions/<id>/{session.json, board.md, files/}`). Deleting a session cleanly removes its chat history, tied workers/branches, board, and files.
- **Hardened macOS Seatbelt + Git worktrees:** Every subagent runs in its own `git worktree` (`worker/<name>`) inside a `sandbox-exec` jail that blocks `$HOME` reads, `.git/hooks` / `.git/config` writes, and env leaks.
- **Public framework, private vault:** Point `FACTORY_WORKSPACE` at your own private GitHub repo. Sessions auto-commit and push only when GitHub confirms the vault is private (checked with `gh`), and refuse (`403`) otherwise.

## Quick Start

### Prerequisites
- macOS Apple Silicon (any unified memory size; scales to your hardware, with optional `FACTORY_MAX_WORKERS` cap)
- [LM Studio](https://lmstudio.ai), running the local server on `127.0.0.1:1234`, with the default models downloaded:
  - Light mode: `huihui-qwen3.5-9b-abliterated`
  - Overnight mode (optional): `gpt-oss-20b-abliterated`

  Install the `lms` CLI from LM Studio (usually `~/.lmstudio/bin/lms`) and add it to your `PATH` so the app can start/stop LM Studio and unload models. Any other tool-calling model you have installed in LM Studio also shows up in the model list for the Orchestrator. Set `LM_STUDIO_HOST` if LM Studio isn't on its default host/port.

  The app manages LM Studio automatically: when you send a prompt it starts the local server if needed, reuses the selected model when it is already loaded (or an already-loaded chat/tool model if the selected one isn't loaded), otherwise loads the selected model, and after all runs and workers finish waits 5 minutes before unloading the models it used and stopping the server when no other models remain loaded. Set `FACTORY_LM_IDLE_SECONDS` (default `300`) to change the idle window, `FACTORY_LM_PARALLEL` (default `4`) for auto-load slots, or `FACTORY_LM_AUTOSTART=0` to manage LM Studio yourself.

  LM Studio's default JIT-loaded context is 8192 tokens, which is what the Orchestrator and worker budgets assume. Auto-load uses `FACTORY_CONTEXT_TOKENS` (default `8192`) as its context length; for longer chats or larger tasks start the app with e.g. `FACTORY_CONTEXT_TOKENS=32768` so both compaction budgets and the auto-loaded model match, or preload with `lms load huihui-qwen3.5-9b-abliterated --context-length 32768`.

  The worker estimate scales with LM Studio's `parallel` slots for the loaded model. To allow more concurrent workers, reload the model with a higher slot count, for example `lms load huihui-qwen3.5-9b-abliterated --context-length 8192 --parallel 8`. GPU readings use macOS Apple Silicon `ioreg` with a 20% baseline for normal compositor/browser use; on other platforms or when readings are unavailable, the estimate falls back to RAM/CPU/LM Studio data instead of failing.
- [uv](https://docs.astral.sh/uv/) (`brew install uv`)
- [GitHub CLI](https://cli.github.com) logged in with `gh auth login`, for syncing to a private GitHub vault

### Run locally

```bash
# 1. Clone the public framework
git clone https://github.com/kayne-lee/kaynes-factory.git
cd kaynes-factory

# 2. Install the secret-scanning pre-commit hook in your private workspace repo
./swarm/install-hooks.sh /path/to/your-private-vault

# 3. Launch the Command Center pointed at your private workspace repo
FACTORY_WORKSPACE=/path/to/your-private-vault ./swarm/ui.sh
# Open http://127.0.0.1:8787
```

## Architecture

| Path | Responsibility |
| :--- | :--- |
| `ui/server.py` | Localhost-only FastAPI app, Host/Origin/CSRF/CSP middleware, HTTP & WebSocket routes |
| `ui/orchestrator.py` | Orchestrator tools, start-of-session intake questions, detachable runs with an auto-continue loop, retries |
| `ui/workers.py` | Sandboxed PTY `WorkerSession`, line-buffered progress parser, git merge/cleanup, LM Studio unload via `lms` |
| `ui/sessions.py` | Disk-backed `sessions/<id>/` storage, auto-naming, per-session boards, private GitHub sync |
| `ui/config.py` | Workspace paths, validators, LM Studio address (`LM_STUDIO_HOST`), mode budgets, model loader, symlink/traversal guards |
| `ui/roles.py` | Fixed role templates (prompt, colour, default mode, allowed child roles) |
| `ui/broker.py` | Per-worker control-directory broker for Planner -> leaf spawning, waiting, and parent-branch merges |
| `ui/hardware.py` | GPU/RAM/CPU/LM Studio probes and the mode worker-budget estimator |
| `ui/index.html`, `ui/static/` | Frosted dark-glass 3-pane UI (zero build step); `graph.js` renders the live swarm graph |
| `swarm/spawn.sh` | Isolated git worktree + macOS Seatbelt (`--native`) or Docker `sbx` launcher; optional `--base` for nested branches |
| `swarm/worker.py` | Zero-dependency Python stdlib headless worker with DuckDuckGo web search, URL fetch, file/shell tools, crash checkpointing, and optional helper tools for spawning roles |
| `site/` | Static marketing landing page deployed to Vercel |
| `tests/` | Automated UI/API/security (`test_ui.sh`), secret guard (`test_pre_commit.sh`), Seatbelt sandbox (`test_sandbox.sh`), core, UI-logic, eval, and scripted-swarm suites |

## Roles, models, and nested helpers

Every `spawn_worker` call (from the Orchestrator) and every `propose_plan` step can take a role. The roster is fixed, but the Orchestrator chooses which roles run and in what waves from what it found:

| Role | Default mode | Can spawn | Purpose |
| :--- | :--- | :--- | :--- |
| `scout` | light | none | Breadth-first research; captures contrarian and anomalous sources too |
| `analyst` | light | none | One-thread deep dive; verification, contradictions, open questions |
| `planner` | overnight | `scout`, `analyst`, `creator` | Turns findings into a plan or directions; may spawn, wait for, and merge up to 3 leaf helpers |
| `creator` | overnight | none | Concrete artifacts, or 3-6 labelled divergent concepts (incremental / stretch / moonshot) |
| `critic` | overnight | none | Steelmans ideas, separates fatal flaws from what-would-need-to-be-true, proposes ambitious rewrites |
| `synthesizer` | overnight | none | Merges inputs into the final deliverable, ranking novelty x feasibility |

Omit `role` for an ad-hoc general worker (the existing behaviour). The Orchestrator prompt lists the roles, tells it to give each worker a focused brief with an explicit output path, and encourages a plan first for multi-wave requests.

**Models.** Roles do not own dedicated models. A role's default `mode` picks `ui/config.py`'s `DEFAULT_MODELS` (`huihui-qwen3.5-9b-abliterated` for light, `gpt-oss-20b-abliterated` for overnight). Pass `model` on `spawn_worker`, a plan step, or a Planner's child spawn to override with any installed tool-capable LM Studio chat model; embedding models are rejected. `mode` still selects the hardware budget and niceness, so when overriding with a larger or smaller model pass the matching `mode` (for example `mode: "overnight", model: "hermes-4-14b-abliterated-mlx"`). For ideation, give parallel Creators or the Critic a different model family when the budget allows so the swarm does not share one model's blind spots.

**Nested delegation.** A Planner runs `spawn_worker`, `wait_for_children`, and `merge_child` through its private control directory under `sessions/<sid>/.control/<worker>/`; it cannot reach the Command Center API. Limits: only roles with `can_spawn` can spawn, depth is capped at 2, and each worker may have at most 3 direct children. A child branches from its parent's branch and merges back into the parent's worktree; conflicts abort the merge and are reported to the Planner for the Orchestrator to resolve, never force-overwritten. Stopping a worker stops its descendants first; a parent that exits naturally leaves its running children to finish under the Orchestrator. Waiting Planners are excluded from the hardware budget (they are not calling the model), while the Orchestrator still waits for active descendants. A spawn-time cap check can be briefly exceeded when a waiting Planner wakes while its child holds the last slot; LM Studio queues the extra request.

**Plan preview.** For multi-wave research or ideation the Orchestrator calls `propose_plan` with top-level steps (name, role, task, optional mode/model). The run waits while the Swarm tab shows dashed planned nodes and an edit form: add or remove steps, change name/role/mode/model/task, then **Approve**, **Save & Approve**, or **Reject**. With no action the plan auto-approves after `FACTORY_PLAN_TIMEOUT_SEC` (default 300, clamped 5-7200); stopping the run releases the waiter. After approval the Orchestrator still issues the `spawn_worker` calls itself.

**Swarm graph.** The Swarm tab defaults to **Graph** (toggle to **List** for the card stack). It is an Obsidian-style dot graph on the plain app canvas: each node is a circle with its name underneath, and nodes sit in a loose circle around the Orchestrator using deterministic golden-angle spacing plus a little name-seeded jitter (stable across refreshes, not a structured grid). Drag the divider between the chat and the inspector (or focus it and use Left/Right/Home/End) to resize the inspector from 280px to 760px; the width is remembered. Colours and sizes carry meaning: dot hue is the role (matte while idle/waiting/planned/merged/finished/failed, bright neon with a pulsing glow while running), dot size grows with the node's number of connections, edge hue is the downstream child's role, and edge brightness plus animated dashes means that child is currently running. Legacy sessions without role metadata keep their colours through name-prefix inference (`scout-*`, `architect-*`, `red-team-*`/`review-*`, etc.) or a stable name hash. Edges curve cleanly or route around unrelated dots and labels. `prefers-reduced-motion` disables the pulse, edge dash animation, and glow transition. Hovering or keyboard-focusing a dot shows a tooltip with what it is doing right now (for example `Searching web: "cold chain market size"`), its role, status, model, and elapsed time. Clicking a live or completed dot opens the side panel with its task, activity history, output summary, reasoning, terminal, and diff.

**Creativity by design.** For ideation the Orchestrator is told to diverge before converging: independent Creators do a blind first pass (no shared conclusions or preferred thesis), produce several labelled concepts with varied mechanisms and one counterintuitive option, and only then pass the pool to the Critic and Synthesizer. The honest limit: local 9B/20B models can still be convergent; this raises the ceiling through diversity, blind passes, and structured divergence, not a guarantee of novelty.

**Not supported:** resuming a dead worker (spawn a new named helper and point it at the old files), trees deeper than Planner -> leaf, persistent agent inboxes, and nested spawning in interactive or `sbx` workers.

## Security Model

- **Filesystem isolation:** Seatbelt denies `$HOME` reads and sibling worktrees by default, allowing writes only inside the worker's own worktree, its session board, per-worker `TMPDIR`, and (for session workers) that worker's own control directory under `sessions/<sid>/.control/<worker>/`. Other workers' control directories stay blocked.
- **Network isolation:** On localhost, `--task` and `--exec` workers can reach only the LM Studio port (1234, or the port in a localhost `LM_STUDIO_HOST`), so they can't call the Command Center or a server they start themselves. Interactive OpenCode workers need their own local server, so they can still reach every localhost port. All workers can reach the internet on ports 80 and 443.
- **Git RCE protection:** Writes to `.git/hooks`, `.git/config*`, `HEAD`, `refs/heads/main`, and `refs/remotes` are explicitly blocked at the kernel level.
- **Localhost-only Web UI:** Bound strictly to `127.0.0.1`, protected with Host allowlisting (DNS rebinding), Origin + `Sec-Fetch-Site` + per-startup `X-Factory-Token` (CSRF), and strict CSP.
- **Private-only sync:** Before every push, `gh repo view` must report the workspace remote as private. Public, internal, and framework repos are always refused. If visibility can't be checked (no `gh`, offline, not GitHub), sync is refused unless you set `FACTORY_ALLOW_UNVERIFIED_SYNC=1`.
- **Pre-commit secret guard:** Blocks staged `.env` files, private keys, and API tokens before a commit can land in any repo where you installed it. Install it in your workspace repo, where worker output is committed; `ui.sh` warns if it is missing.

## Running Tests

```bash
bash tests/test_static.sh   # fast parse check of all shell, Python, and JS sources
bash tests/test_pre_commit.sh
bash tests/test_ui.sh
bash tests/test_sandbox.sh
bash tests/test_evals.sh
uv run --script tests/test_core.py
node tests/test_ui_logic.mjs
python3 tests/test_swarm.py
```

## Evals

`evals/` runs 28 coding tasks graded by hidden tests. Some tasks edit existing `solution.py` starter code in multi-module starter projects (helper modules are read-only and `solution.py` is the graded output). Four conditions are compared:

- `baseline`: one local-model chat call with no tools.
- `retry`: the same one-shot call, retried up to 6 times within the same 1200s `WORKER_TIMEOUT` budget as a Factory worker, feeding back errors from the example printed in the prompt. This shows whether tools help beyond extra attempts. Rows record `time_budget`/`max_attempts`, and `--summary` prints the retry budget explicitly.
- `factory`: one Factory worker (`swarm/worker.py`) in a jailed temp repo.
- `swarm`: the whole product (Orchestrator, jailed workers and merge) on a throwaway workspace; default models only.

Each task and condition runs `--repeat N` times, default 3; use `--repeat 1` for a quick smoke run (`--runs` is accepted as an alias). Results JSONL rows carry a per-repeat index, and rerunning the same command resumes by `(task, condition, repeat)` so a single repeat never marks the others done. `--jobs N` runs up to N attempts concurrently against LM Studio's `--parallel` slots (default 1), and `--timeout SECONDS` overrides the 1200s per-attempt budget. Resuming an output file with a different model or timeout is refused: use a separate `--out` file for a fast pass. `--summary` reports per-condition sample size, pass rate, per-repeat spread and per-task min/mean/max pass fractions, mean seconds, timeouts and time budget.

Preload LM Studio before any sweep; `run_swarm` sets `FACTORY_LM_AUTOSTART=0` so its eval server does not unload or restart the shared server:

```bash
lms server start
lms load huihui-qwen3.5-9b-abliterated --context-length 8192 --parallel 4 -y
```

```bash
# Fast directional pass: 1 repeat, 300s cap, 3 concurrent attempts (separate file, not comparable to 1200s rows)
python3 evals/run.py --model huihui-qwen3.5-9b-abliterated \
  --conditions baseline,retry,factory,swarm --repeat 1 --timeout 300 --jobs 3 \
  --out evals/results/qwen3.5-9b-fast.jsonl

# 9B model, all four conditions, 3 repeats per task. Takes many hours; rerun the same command to resume.
python3 evals/run.py --model huihui-qwen3.5-9b-abliterated \
  --conditions baseline,retry,factory,swarm --repeat 3 \
  --out evals/results/qwen3.5-9b-abliterated.jsonl
python3 evals/run.py --summary evals/results/qwen3.5-9b-abliterated.jsonl

# 20B overnight model, same conditions and repeats. (Issue #71 calls this the 30B slot; the installed
# and documented overnight model is gpt-oss-20b-abliterated.)
python3 evals/run.py --model gpt-oss-20b-abliterated \
  --conditions baseline,retry,factory,swarm --repeat 3 \
  --out evals/results/gpt-oss-20b-abliterated.jsonl
python3 evals/run.py --summary evals/results/gpt-oss-20b-abliterated.jsonl
```

`--jobs > 1` is best for `baseline`/`retry`/`factory`; concurrent `swarm` attempts compete for GPU slots and the hardware worker budget, so run `swarm` with `--jobs 1` (or its own command) for clean comparison.

### Results

No model-run results are recorded yet: LM Studio was not running with these models during development. Only the model-free self-checks (`bash tests/test_evals.sh`) have been run. Fill rows only from actual `--summary` output of the commands above.

| Model | Condition | Sample size (tasks x repeats) | Pass rate | Spread | Mean seconds |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 9B (`huihui-qwen3.5-9b-abliterated`) | `baseline` | pending (28 x 3) | pending | pending | pending |
| 9B (`huihui-qwen3.5-9b-abliterated`) | `retry` (1200s budget, up to 6 tries) | pending (28 x 3) | pending | pending | pending |
| 9B (`huihui-qwen3.5-9b-abliterated`) | `factory` | pending (28 x 3) | pending | pending | pending |
| 9B (`huihui-qwen3.5-9b-abliterated`) | `swarm` | pending (28 x 3) | pending | pending | pending |
| 20B (`gpt-oss-20b-abliterated`) | `baseline` | pending (28 x 3) | pending | pending | pending |
| 20B (`gpt-oss-20b-abliterated`) | `retry` (1200s budget, up to 6 tries) | pending (28 x 3) | pending | pending | pending |
| 20B (`gpt-oss-20b-abliterated`) | `factory` | pending (28 x 3) | pending | pending | pending |
| 20B (`gpt-oss-20b-abliterated`) | `swarm` | pending (28 x 3) | pending | pending | pending |

Still needed: real 9B and 20B runs for all four conditions with `--repeat 3` (84 samples per model/condition pair) to replace the pending cells with measured pass rates, spread and mean seconds.

## License

[MIT](LICENSE)
