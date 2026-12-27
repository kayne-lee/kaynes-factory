# Eval Fast Runner and QA Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `evals/run.py` faster, correctly report timeouts/errors, refuse mixed-config resumes, and stop the swarm condition from touching the shared LM Studio lifecycle.

**Architecture:** Keep the existing sequential path as `--jobs 1`, add a thread-pool execution path over independent `(task, condition, repeat)` attempts with locked JSONL appends, add CLI timeout/jobs flags and a start heartbeat, and guard resume/output files against config mismatches. Extract a small swarm env helper that disables LM Studio auto-management. Document the fast-pass workflow in README.

**Tech Stack:** Python 3.12 stdlib (`argparse`, `concurrent.futures`, `threading`, `urllib`), existing `tests/test_evals.py` script-style checks.

**Spec:** GitHub issues #118, #119, #120, #121, #122 (QA findings from partial 9B run).

## Global Constraints
- No new dependencies.
- Existing default behavior and row fields stay backward compatible (`load_done` legacy `run` key, baseline/retry/factory/swarm names).
- Default timeout remains 1200s; default jobs remains 1.
- All JSONL writes must be safe under `--jobs > 1` and resume must skip completed `(task, condition, repeat)` rows.
- Do not modify LM Studio server state from `run_swarm` once `FACTORY_LM_AUTOSTART=0`.

## Review Focus
- Concurrent JSONL appends and duplicate log filenames: two workers finishing together must not interleave a row or overwrite each other's log.
- Resume when a row exists for baseline (time_budget None) and timeout changes: baseline rows have no budget, retry/factory/swarm must match timeout.
- A condition that raises an unexpected exception under `--jobs` still writes one failed row and does not abort other attempts.
- `--timeout` smaller than retry attempts: `run_retry` must respect deadline and record `timed_out`; progress heartbeat must still print start line.
- Swarm env must set both `FACTORY_LM_AUTOSTART=0` and preserve caller `FACTORY_LM_IDLE_SECONDS` if explicitly set.

---

### Task 1: Baseline timeout and retry connection-error accounting (#119)

**Files:**
- Modify: `evals/run.py`
- Test: `tests/test_evals.py`

**Interfaces:**
- Produces: `run_baseline()` returns dict with `timed_out` and `error` accurately set; `run_retry()` returns dict with `error` key.

- [ ] **Step 1: Write failing test** in `tests/test_evals.py` `check_error_accounting()`: mock `run.ask` to raise `TimeoutError` -> `run_baseline` returns `timed_out is True` and error contains timeout; mock to raise `urllib.error.URLError("refused")` -> baseline `timed_out is False` and error contains "refused"; retry with URLError returns `timed_out is False`, `error` contains "refused".
- [ ] **Step 2: Run `python3 tests/test_evals.py`** -> FAIL.
- [ ] **Step 3: Implement** in `run_baseline`: import `urllib.error`; catch `TimeoutError` return `{"solution":"", "tool_calls":0, "timed_out":True, "error":"timeout", "log":""}`; catch `urllib.error.URLError` return error text, `timed_out:False`. In `run_retry`, catch `urllib.error.URLError`/`OSError` and return `{"solution": code, ..., "timed_out": False, "error": str(exc), ...}` (use last code if any).
- [ ] **Step 4: Run `python3 tests/test_evals.py`** -> PASS.
- [ ] **Step 5: Commit** `fix: report baseline and retry eval errors accurately`.

### Task 2: `--jobs`, `--timeout`, heartbeat and thread-safe row writing (#118)

**Files:**
- Modify: `evals/run.py`
- Test: `tests/test_evals.py`

**Interfaces:**
- CLI: `--jobs N` (default 1, must be >= 1), `--timeout SECONDS` (default `WORKER_TIMEOUT`=1200, must be >= 1).
- `main()` sets `WORKER_TIMEOUT` to the chosen timeout for the run and restores it after (use try/finally).
- Row `time_budget` reflects chosen timeout for retry/factory/swarm; baseline remains None.
- Heartbeat line printed at attempt start: includes task, condition, repeat and timestamp, flushed.
- JSONL append synchronized with a `threading.Lock`; each attempt uses unique log path `<out-dir>/../logs/<out-stem>/<task>-<cond>-<repeat>.log`.
- Unexpected exceptions become failed rows with `error` set; `--jobs` does not abort siblings.

- [ ] **Step 1: Write failing tests** in `tests/test_evals.py`: `check_cli_jobs_timeout_and_heartbeat()` monkeypatch `run.CONDITIONS` with a fake condition that sleeps 0.05s and records active concurrency; run `main()` with `--jobs 3 --repeat 3 --tasks <one> --conditions fake --timeout 7 --out tmp`; assert concurrency > 1, 3 rows, all `time_budget == 7`, heartbeat text appears, and `run.WORKER_TIMEOUT` restored to original. Also fake condition raising exception -> row written with error and siblings complete.
- [ ] **Step 2: Run `python3 tests/test_evals.py`** -> FAIL.
- [ ] **Step 3: Implement** helper `_run_one(t, cond, repeat, model, out, log_dir, write_lock, emit_lock)`; in `main`, validate flags, set global timeout in try/finally, compute pending attempts excluding `done`, use `ThreadPoolExecutor(max_workers=a.jobs)` or sequential loop if jobs==1; lock around `open(out,"a").write` and print; log heartbeat `[HH:MM:SS] START <task> <cond> r<repeat>` and finish line.
- [ ] **Step 4: Run `python3 tests/test_evals.py`** -> PASS.
- [ ] **Step 5: Commit** `feat: add eval --jobs, --timeout and heartbeat logging`.

### Task 3: Resume config guard (#120)

**Files:**
- Modify: `evals/run.py`
- Test: `tests/test_evals.py`

**Interfaces:**
- Produces: `resume_config_error(path: str, model: str, timeout: int) -> str | None` returns human-readable error or None.
- Default `--out` behavior unchanged; `main()` checks `resume_config_error` when `out` exists and returns exit code 2 after printing error to stderr, without appending rows.
- Any existing row with `model` different -> error; any row with condition in `("retry","factory","swarm")` and non-None `time_budget` != timeout -> error. Baseline rows (None budget) ignored for timeout comparison.

- [ ] **Step 1: Write failing test** `check_resume_config_guard()`: write rows for model `m1` and retry budget 300, assert `resume_config_error(path,"m2",300)` mentions model, `resume_config_error(path,"m1",1200)` mentions timeout, matching `("m1",300)` returns None; run `main()` via quiet with mismatched timeout on existing file and assert it does not append a row.
- [ ] **Step 2: Run `python3 tests/test_evals.py`** -> FAIL.
- [ ] **Step 3: Implement** `resume_config_error`; call before `done = load_done(out)` in `main`; return 2 on error with message suggesting a separate `--out`.
- [ ] **Step 4: Run `python3 tests/test_evals.py`** -> PASS.
- [ ] **Step 5: Commit** `fix: refuse mixed model or timeout rows when resuming eval output`.

### Task 4: Swarm LM Studio lifecycle isolation + README docs (#121, #122)

**Files:**
- Modify: `evals/run.py`
- Modify: `README.md`
- Test: `tests/test_evals.py`

**Interfaces:**
- Produces: `swarm_server_env(workspace: str, base_env: dict | None = None) -> dict` returns copy of env with `FACTORY_WORKSPACE=workspace`, `FACTORY_LM_AUTOSTART="0"`, `FACTORY_LM_IDLE_SECONDS` default `"86400"` (keeps caller value if already set).
- `run_swarm` passes `env=swarm_server_env(tmp, os.environ)` when launching `ui/server.py`.

- [ ] **Step 1: Write failing test** `check_swarm_env_isolation()`: assert `swarm_server_env("/tmp/x", {"FACTORY_LM_AUTOSTART":"1"})` has AUTOSTART "0", IDLE "86400", workspace; with existing IDLE preserves it.
- [ ] **Step 2: Run `python3 tests/test_evals.py`** -> FAIL.
- [ ] **Step 3: Implement** helper and use in `run_swarm`; update README Evals section: preflight LM Studio commands (`lms server start`, `lms load huihui-qwen3.5-9b-abliterated --context-length 8192 --parallel 4 -y`), fast-pass command using separate `evals/results/qwen3.5-9b-fast.jsonl` with `--repeat 1 --timeout 300 --jobs 3` (and note swarm concurrency caveat), and clarify 20B installed model vs 30B issue text.
- [ ] **Step 4: Run `python3 tests/test_evals.py` and `bash tests/test_evals.sh`** -> PASS.
- [ ] **Step 5: Commit** `feat: isolate eval swarm LM Studio lifecycle and document fast-pass workflow`.

### Task 5: Final verification

- [ ] Run `bash tests/test_evals.sh`, `bash tests/test_static.sh`, `uv run --script tests/test_core.py`, `git status --short`; all pass, clean worktree except ignored logs.
- [ ] Commit any doc/plan updates and report commit SHA + issue mapping.
