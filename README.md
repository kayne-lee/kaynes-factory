# Kayne's Factory

[![CI](https://github.com/kayne-lee/kaynes-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/kayne-lee/kaynes-factory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A local-first, sandboxed multi-agent **Orchestrator & Swarm** command center for Apple Silicon. Run autonomous multi-wave research, ideation, and coding swarms on local Ollama models with zero API costs, kernel-enforced macOS Seatbelt isolation, and strict public/private repo separation.

## Why Kayne's Factory

- **Zero API cost, 100% local Ollama:** Switch between **Light mode** (`9B`, ~6.6 GB RAM, `nice -n 10` so your laptop stays snappy) and **Overnight mode** (`30B`, ~18 GB RAM, `caffeinate -i`). Idle Ollama models auto-unload (`keep_alive: 0`) when a run finishes or when you click **Stop all**.
- **Clarify upfront, then run autonomously:** New sessions start with an interactive **Clarifying Questions** card (clickable options + custom input + `Skip and run`) so the Orchestrator gathers constraints once, then spawns parallel subagents, waits, merges branches, reads outputs, and loops across waves on its own.
- **Runs outlive the browser tab:** A run belongs to the server. Close or reload the page and it keeps going; reopen it to pick up the live view. It ends when the goal is done, when you click **Stop all**, or after 8 hours.
- **Session-isolated workspaces:** Every session owns one self-contained directory (`sessions/<id>/{session.json, board.md, files/}`). Deleting a session cleanly removes its chat history, tied workers/branches, board, and files.
- **Hardened macOS Seatbelt + Git worktrees:** Every subagent runs in its own `git worktree` (`worker/<name>`) inside a `sandbox-exec` jail that blocks `$HOME` reads, `.git/hooks` / `.git/config` writes, and env leaks.
- **Public framework, private vault:** Point `FACTORY_WORKSPACE` at your own private GitHub repo. Sessions auto-commit and push only when GitHub confirms the vault is private (checked with `gh`), and refuse (`403`) otherwise.

## Quick Start

### Prerequisites
- macOS Apple Silicon (any unified memory size; scales to your hardware, with optional `FACTORY_MAX_WORKERS` cap)
- [Ollama](https://ollama.com), running, with the default models pulled:
  - Light mode: `ollama pull huihui_ai/qwen3.5-abliterated:9b`
  - Overnight mode (optional): `ollama pull huihui_ai/qwen3-coder-abliterated:30b`

  Any other tool-calling model you have pulled also shows up in the model list for the Orchestrator. Set `OLLAMA_HOST` if Ollama isn't on its default port.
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
| `ui/workers.py` | Sandboxed PTY `WorkerSession`, line-buffered progress parser, git merge/cleanup, Ollama unload |
| `ui/sessions.py` | Disk-backed `sessions/<id>/` storage, auto-naming, per-session boards, private GitHub sync |
| `ui/config.py` | Workspace paths, validators, Ollama address (`OLLAMA_HOST`), model loader, symlink/traversal guards |
| `ui/index.html`, `ui/static/` | Frosted dark-glass 3-pane UI (zero build step) |
| `swarm/spawn.sh` | Isolated git worktree + macOS Seatbelt (`--native`) or Docker `sbx` launcher |
| `swarm/worker.py` | Zero-dependency Python stdlib headless worker with DuckDuckGo web search, URL fetch, file/shell tools, crash checkpointing |
| `site/` | Static marketing landing page deployed to Vercel |
| `tests/` | Automated UI/API/security (`test_ui.sh`), secret guard (`test_pre_commit.sh`), and Seatbelt sandbox (`test_sandbox.sh`) suites |

## Security Model

- **Filesystem isolation:** Seatbelt denies `$HOME` reads and sibling worktrees by default, allowing writes only inside the worker's own worktree, its session board, and per-worker `TMPDIR`.
- **Network isolation:** On localhost, `--task` and `--exec` workers can reach only the Ollama port (11434, or the port in a localhost `OLLAMA_HOST`), so they can't call the Command Center or a server they start themselves. Interactive OpenCode workers need their own local server, so they can still reach every localhost port. All workers can reach the internet on ports 80 and 443.
- **Git RCE protection:** Writes to `.git/hooks`, `.git/config*`, `HEAD`, `refs/heads/main`, and `refs/remotes` are explicitly blocked at the kernel level.
- **Localhost-only Web UI:** Bound strictly to `127.0.0.1`, protected with Host allowlisting (DNS rebinding), Origin + `Sec-Fetch-Site` + per-startup `X-Factory-Token` (CSRF), and strict CSP.
- **Private-only sync:** Before every push, `gh repo view` must report the workspace remote as private. Public, internal, and framework repos are always refused. If visibility can't be checked (no `gh`, offline, not GitHub), sync is refused unless you set `FACTORY_ALLOW_UNVERIFIED_SYNC=1`.
- **Pre-commit secret guard:** Blocks staged `.env` files, private keys, and API tokens before a commit can land in any repo where you installed it. Install it in your workspace repo, where worker output is committed; `ui.sh` warns if it is missing.

## Running Tests

```bash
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

Each task and condition runs `--repeat N` times, default 3; use `--repeat 1` for a quick smoke run (`--runs` is accepted as an alias). Results JSONL rows carry a per-repeat index, and rerunning the same command resumes by `(task, condition, repeat)` so a single repeat never marks the others done. `--summary` reports per-condition sample size, pass rate, per-repeat spread and per-task min/mean/max pass fractions, mean seconds, timeouts and time budget.

```bash
# 9B model, all four conditions, 3 repeats per task. Takes many hours; rerun the same command to resume.
python3 evals/run.py --model huihui_ai/qwen3.5-abliterated:9b \
  --conditions baseline,retry,factory,swarm --repeat 3 \
  --out evals/results/qwen3.5-abliterated-9b.jsonl
python3 evals/run.py --summary evals/results/qwen3.5-abliterated-9b.jsonl

# 30B overnight model, same conditions and repeats
python3 evals/run.py --model huihui_ai/qwen3-coder-abliterated:30b \
  --conditions baseline,retry,factory,swarm --repeat 3 \
  --out evals/results/qwen3-coder-abliterated-30b.jsonl
python3 evals/run.py --summary evals/results/qwen3-coder-abliterated-30b.jsonl
```

### Results

No model-run results are recorded yet: Ollama was not running locally and the model transport is being migrated to LM Studio. Only the model-free self-checks (`bash tests/test_evals.sh`) have been run. Fill rows only from actual `--summary` output of the commands above.

| Model | Condition | Sample size (tasks x repeats) | Pass rate | Spread | Mean seconds |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 9B (`huihui_ai/qwen3.5-abliterated:9b`) | `baseline` | pending (28 x 3) | pending | pending | pending |
| 9B (`huihui_ai/qwen3.5-abliterated:9b`) | `retry` (1200s budget, up to 6 tries) | pending (28 x 3) | pending | pending | pending |
| 9B (`huihui_ai/qwen3.5-abliterated:9b`) | `factory` | pending (28 x 3) | pending | pending | pending |
| 9B (`huihui_ai/qwen3.5-abliterated:9b`) | `swarm` | pending (28 x 3) | pending | pending | pending |
| 30B (`huihui_ai/qwen3-coder-abliterated:30b`) | `baseline` | pending (28 x 3) | pending | pending | pending |
| 30B (`huihui_ai/qwen3-coder-abliterated:30b`) | `retry` (1200s budget, up to 6 tries) | pending (28 x 3) | pending | pending | pending |
| 30B (`huihui_ai/qwen3-coder-abliterated:30b`) | `factory` | pending (28 x 3) | pending | pending | pending |
| 30B (`huihui_ai/qwen3-coder-abliterated:30b`) | `swarm` | pending (28 x 3) | pending | pending | pending |

Still needed: real 9B and 30B runs for all four conditions with `--repeat 3` (84 samples per model/condition pair) to replace the pending cells with measured pass rates, spread and mean seconds.

## License

[MIT](LICENSE)
