# Kayne's Factory — Short Design

**Repo:** Public GitHub repository `kayne-lee/kaynes-factory`  
**Local path:** `/Users/kaynelee/.gemini/antigravity/scratch/kaynes-factory`

## Intent
A public "agent house" where autonomous AI swarms ideate, research, run experiments, and ship small projects in parallel using local Ollama models via OpenCode—while being strictly isolated so agents cannot escape to read sensitive files on the host Mac or leak secrets into public commits.

## Goals
- Organized rooms for swarm work: `ideas/`, `research/`, `experiments/`, `projects/`, plus a shared task board at `swarm/TASKS.md`.
- Safe parallel execution: 1 worker = 1 branch (`worker/<name>`) = 1 isolated `git worktree` (`.worktrees/<name>`).
- Hard filesystem isolation with two modes:
  - **Default (`sbx`):** Docker Sandboxes (`docker/tap/sbx`) microVM backed by Apple `Hypervisor.framework` (`sbx/opencode:latest`), mounting only the worker's worktree.
  - **Zero-RAM fallback (`--native`):** macOS `sandbox-exec` Seatbelt profile restricting writes to the worker worktree + `/tmp`, explicitly denying reads/writes to sensitive host locations (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/Library/Keychains`, `~/Desktop`, `~/Documents`, `~/Downloads`, other repos), while allowing loopback `127.0.0.1:11434` (Ollama) and outbound HTTPS for research.
- Public-repo guardrails: `.gitignore` for `.env*`, keys, and `.worktrees/`; local `pre-commit` secret scanner; `AGENTS.md` forbidding agents from running `git push` directly (human reviews & merges worker branches).
- Project-local `opencode.json` wired to the 4 local abliterated Ollama models (`qwen3-coder-abliterated:30b`, `qwen3.5-abliterated:9b`, `gemma-4-abliterated:26b`, `gpt-oss-abliterated:20b`).

## Non-Goals
- No AWS cloud infrastructure or paid inference APIs.
- No Docker Desktop requirement.
- No autonomous `git push` by agents to GitHub.

## Approaches Considered
1. **`sbx` microVM + `--native` macOS Seatbelt fallback (Picked):** Gives AWS-Firecracker-grade hardware VM isolation on Apple Silicon via `sbx`, while keeping an instant zero-RAM `--native` option for 24 GB M5 sessions running 26B–30B models or before `sbx login`.
2. **Cloud AWS Firecracker (Bedrock AgentCore / E2B):** Strong cloud isolation, but costs cloud compute/API fees and can't use local M5 Ollama models.
3. **Seatbelt-only (`sandbox-exec`):** 0 MB RAM and zero dependencies, but shares the macOS kernel (softer boundary than a microVM).

## Constraints
- Host machine: Apple M5, 24 GB unified memory, macOS.
- All commits pushed to GitHub are permanently public.
- Worker names must be safe path/branch slugs (`^[a-z0-9][a-z0-9_-]{0,31}$`).
