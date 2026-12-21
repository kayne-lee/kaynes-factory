# Kayne's Factory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and publish the public GitHub repository `kayne-lee/kaynes-factory`, a sandboxed multi-agent swarm workspace for local Ollama models via OpenCode.

**Architecture:** Each swarm worker runs in its own `git worktree` (`.worktrees/<name>` on branch `worker/<name>`) launched by `swarm/spawn.sh`, jailed either in a Docker `sbx` Apple-Hypervisor microVM (default) or a zero-RAM macOS `sandbox-exec` Seatbelt profile (`--native`). A local `pre-commit` hook blocks accidental secret/token commits before anything can be pushed publicly.

**Tech Stack:** Bash/POSIX shell, Git worktrees & hooks, macOS `sandbox-exec` (Seatbelt), Docker Sandboxes (`sbx`), OpenCode (`opencode.json`), GitHub CLI (`gh`).

**Spec:** `docs/superpowers/specs/2026-12-20-kaynes-factory-design.md`

## Global Constraints
- Repo path: `/Users/kaynelee/.gemini/antigravity/scratch/kaynes-factory`; GitHub repo: `kayne-lee/kaynes-factory` (public).
- Platform: macOS Apple Silicon (M5, 24 GB unified memory); no Docker Desktop required.
- Ollama local models in `opencode.json`: `huihui_ai/qwen3-coder-abliterated:30b`, `huihui_ai/qwen3.5-abliterated:9b`, `huihui_ai/gemma-4-abliterated:26b`, `huihui_ai/gpt-oss-abliterated:20b` at `http://localhost:11434/v1`.
- Worker names MUST match `^[a-z0-9][a-z0-9_-]{0,31}$`.
- Agents never run `git push` directly; human reviews and merges worker branches into `main`.

## Review Focus
- **Path traversal in worker name** (`../escape`, `a/b`, spaces): `swarm/spawn.sh` exits non-zero before touching git or the filesystem.
- **Seatbelt escape attempt**: a process inside the `--native` Seatbelt profile can write inside its worktree and `/tmp`, but is denied reading `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/Library/Keychains`, or writing outside its worktree.
- **Secret leak in staged commit**: `swarm/pre-commit` blocks private key headers (`-----BEGIN ... PRIVATE KEY-----`) and common API key patterns (`sk-...`, `ghp_...`, `AKIA...`) while allowing clean commits.
- **Duplicate worker name**: `swarm/spawn.sh` fails cleanly with an actionable message if `.worktrees/<name>` or branch `worker/<name>` already exists, without corrupting existing worktrees.
- **Missing `sbx` CLI**: running `swarm/spawn.sh <name>` without `--native` when `sbx` is not installed prints clear install instructions (`brew install docker/tap/sbx && sbx login`) and suggests `--native`, exiting non-zero.

---

### Task 1: Repo Scaffold, Rooms, `AGENTS.md`, `opencode.json`, and `README.md`

**Files:**
- Create: `.gitignore`
- Create: `README.md`
- Create: `AGENTS.md`
- Create: `opencode.json`
- Create: `ideas/.gitkeep`, `research/.gitkeep`, `experiments/.gitkeep`, `projects/.gitkeep`
- Create: `swarm/TASKS.md`

**Interfaces:**
- Produces: Git repo on `main`, room directories, `opencode.json` with the 4 `ollama` models, and `AGENTS.md` house rules.

- [ ] **Step 1: Initialize git repo on `main` and create room directories**
  Run `git init -b main` in `/Users/kaynelee/.gemini/antigravity/scratch/kaynes-factory` and create `ideas/.gitkeep`, `research/.gitkeep`, `experiments/.gitkeep`, `projects/.gitkeep`, `swarm/TASKS.md`.

- [ ] **Step 2: Write `.gitignore`, `opencode.json`, `AGENTS.md`, and `README.md`**
  - `.gitignore`: ignore `.worktrees/`, `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `.DS_Store`, `node_modules/`, `__pycache__/`, `.venv/`.
  - `opencode.json`: OpenAI-compatible `ollama` provider at `http://localhost:11434/v1` listing all 4 abliterated models (default model `ollama/huihui_ai/qwen3-coder-abliterated:30b`).
  - `AGENTS.md`: house rules—stay inside assigned worktree/room, never run `git push` or `git checkout main`, never write secrets/credentials, leave a short summary in the commit message when finishing a task.
  - `README.md`: short overview of Kayne's Factory, rooms, how to spawn/clean up workers (`--native` and `sbx`), and how to review & merge branches.

- [ ] **Step 3: Verify JSON syntax and git status**
  Run: `python3 -m json.tool opencode.json > /dev/null && git status --short`
  Expected: exit 0, valid JSON, all scaffold files present.

- [ ] **Step 4: Commit**
  ```bash
  git add .gitignore README.md AGENTS.md opencode.json ideas/.gitkeep research/.gitkeep experiments/.gitkeep projects/.gitkeep swarm/TASKS.md docs/
  git commit -m "feat: scaffold Kayne's Factory rooms, rules, and OpenCode config"
  ```

---

### Task 2: Pre-Commit Secret Guard (`swarm/pre-commit`) and Hook Installer

**Files:**
- Create: `swarm/pre-commit`
- Create: `swarm/install-hooks.sh`
- Test: `tests/test_pre_commit.sh`

**Interfaces:**
- Produces: executable `swarm/pre-commit` (exits 0 on clean staged diff, exits 1 with matched filename/rule on secret patterns) and `swarm/install-hooks.sh` (installs hook into `.git/hooks/pre-commit` and works across worktrees via `git rev-parse --git-common-dir`).

- [ ] **Step 1: Write the failing test `tests/test_pre_commit.sh`**
  Creates a temp git repo in `/tmp`, installs `swarm/pre-commit`:
  - Asserts committing a clean markdown file succeeds (exit 0).
  - Asserts committing a file containing `-----BEGIN OPENSSH PRIVATE KEY-----` fails (exit 1).
  - Asserts committing a file containing a fake GitHub token (`ghp_1234567890abcdef1234567890abcdef1234`) fails (exit 1).
  - Asserts committing a file containing an AWS access key (`AKIAIOSFODNN7EXAMPLE`) fails (exit 1).
  - Cleans up the temp repo on exit.

- [ ] **Step 2: Run test to verify it fails**
  Run: `bash tests/test_pre_commit.sh`
  Expected: FAIL (`swarm/pre-commit` not found).

- [ ] **Step 3: Implement `swarm/pre-commit` and `swarm/install-hooks.sh`**
  - `swarm/pre-commit`: inspects `git diff --cached -U0` added lines (`^+`) against regexes for private key headers (`BEGIN [A-Z ]*PRIVATE KEY`), `ghp_[A-Za-z0-9]{36}`, `github_pat_`, `AKIA[0-9A-Z]{16}`, `sk-[A-Za-z0-9]{20,}`, and `.env` filenames in `git diff --cached --name-only`. Prints the offending file/pattern and exits 1 on match.
  - `swarm/install-hooks.sh`: symlinks/copies `swarm/pre-commit` into `$(git rev-parse --git-common-dir)/hooks/pre-commit` and `chmod +x`.

- [ ] **Step 4: Run test and install hook**
  Run: `bash tests/test_pre_commit.sh && bash swarm/install-hooks.sh`
  Expected: PASS (all 4 assertions pass) and hook installed.

- [ ] **Step 5: Commit**
  ```bash
  git add swarm/pre-commit swarm/install-hooks.sh tests/test_pre_commit.sh
  git commit -m "feat: add pre-commit secret guard and hook installer"
  ```

---

### Task 3: Sandboxed Swarm Worker Launcher (`swarm/spawn.sh`, `swarm/cleanup.sh`)

**Files:**
- Create: `swarm/spawn.sh`
- Create: `swarm/cleanup.sh`
- Test: `tests/test_sandbox.sh`

**Interfaces:**
- Produces:
  - `swarm/spawn.sh <worker-name> [--model <model>] [--native] [--exec "<cmd>"]`
    - Validates `<worker-name>` against `^[a-z0-9][a-z0-9_-]{0,31}$`.
    - Creates `git worktree add .worktrees/<name> -b worker/<name>` (fails cleanly if worktree or branch already exists).
    - Default mode checks for `sbx`; if missing, prints `brew install docker/tap/sbx && sbx login` + `--native` hint and exits 1. If present, launches `sbx run sbx/opencode:latest` scoped to `.worktrees/<name>`.
    - `--native` mode writes a Seatbelt `.sb` profile to `/tmp/kaynes-factory-<name>.sb` that allows default system libs/binaries, allows read/write strictly inside the worktree + `/tmp` + git common dir (for local commits only), explicitly denies reading/writing `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/Library/Keychains`, `~/Desktop`, `~/Documents`, `~/Downloads`, and allows network to `localhost:11434` and outbound HTTPS; runs `--exec "<cmd>"` (for testing) or `opencode -m <model>` inside `sandbox-exec -f <profile>`.
  - `swarm/cleanup.sh <worker-name>`: validates `<worker-name>`, removes `.worktrees/<name>` via `git worktree remove`, prints branch status so human can merge or delete `worker/<name>`.

- [ ] **Step 1: Write the failing test `tests/test_sandbox.sh`**
  - Asserts `swarm/spawn.sh "../escape" --native` exits non-zero.
  - Asserts `swarm/spawn.sh "bad name" --native` exits non-zero.
  - Asserts `swarm/spawn.sh "probe" --native --exec "touch ok.txt && test -f ok.txt"` exits 0 and creates `.worktrees/probe/ok.txt`.
  - Asserts Seatbelt blocks reading sensitive paths: `swarm/spawn.sh "probe2" --native --exec "ls $HOME/.ssh"` exits non-zero (Operation not permitted) when `$HOME/.ssh` exists, and writing to `$HOME/kaynes-factory-escape-test.txt` exits non-zero and file does not exist.
  - Asserts duplicate worker name (`swarm/spawn.sh "probe" --native --exec "true"`) exits non-zero with an existing-worker message.
  - Asserts missing `sbx` (`PATH=/usr/bin:/bin bash swarm/spawn.sh "sbxtest"`) exits non-zero and prints `--native`.
  - Cleans up test worktrees and branches via `swarm/cleanup.sh` and `git branch -D`.

- [ ] **Step 2: Run test to verify it fails**
  Run: `bash tests/test_sandbox.sh`
  Expected: FAIL (`swarm/spawn.sh` not found).

- [ ] **Step 3: Implement `swarm/spawn.sh` and `swarm/cleanup.sh`**
  Keep both scripts minimal, `set -euo pipefail`, `chmod +x`.

- [ ] **Step 4: Run test to verify it passes**
  Run: `bash tests/test_sandbox.sh`
  Expected: PASS (all assertions pass, zero leftover worktrees or branches).

- [ ] **Step 5: Commit**
  ```bash
  git add swarm/spawn.sh swarm/cleanup.sh tests/test_sandbox.sh
  git commit -m "feat: add sandboxed worktree worker spawner and cleanup scripts"
  ```

---

### Task 4: Publish Public GitHub Repo `kayne-lee/kaynes-factory` & Verify

**Files:**
- No new files (verifies and publishes repo).

**Interfaces:**
- Consumes: committed repo from Tasks 1–3 and `gh` CLI.
- Produces: live public GitHub repository `https://github.com/kayne-lee/kaynes-factory`.

- [ ] **Step 1: Run full test suite**
  Run: `bash tests/test_pre_commit.sh && bash tests/test_sandbox.sh`
  Expected: PASS (exit 0).

- [ ] **Step 2: Create and push public GitHub repo**
  Run: `gh repo create kayne-lee/kaynes-factory --public --description "Sandboxed local AI agent swarm house (OpenCode + Ollama + microVM/Seatbelt)" --source=. --remote=origin --push`
  Expected: repo created and `main` pushed.

- [ ] **Step 3: Verify remote repo visibility and clean working tree**
  Run: `gh repo view kayne-lee/kaynes-factory --json url,visibility && git status --short`
  Expected: `visibility: "PUBLIC"`, clean working tree.
