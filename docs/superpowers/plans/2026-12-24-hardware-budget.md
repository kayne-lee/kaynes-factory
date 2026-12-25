# Hardware-Aware Worker Budget Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Estimate and enforce how many sandboxed workers Light/Overnight mode may run concurrently from live GPU, RAM, CPU and LM Studio data, with configurable mode percentages.

**Architecture:** A new pure-parser/probe/estimator module `ui/hardware.py` feeds `/api/state`, the Orchestrator system prompt, and `start_worker_session` enforcement. Mode percentages live in `ui/config.py`; the UI shows the live estimate in a top-bar pill.

**Tech Stack:** Python 3.12/FastAPI, stdlib `subprocess`/`json`/`math`, vanilla JS/CSS, unittest via `uv run --script`, Node test harness.

**Spec:** `docs/superpowers/specs/2026-12-24-hardware-budget-design.md`

## Global Constraints

- Light default budget `40` percent; Overnight default `85` percent; env names `FACTORY_LIGHT_BUDGET` and `FACTORY_OVERNIGHT_BUDGET`, clamped to `5..100`.
- `FACTORY_MAX_WORKERS` > 0 is an absolute cap combined with `min()`, never an increase.
- No hard-coded 4-worker cap; estimates scale with LM Studio `parallel` slots.
- GPU telemetry is macOS Apple Silicon `ioreg`; every probe failure returns a safe fallback and never raises.
- No em/en dashes in `ui/index.html`, `ui/static/styles.css`, `ui/static/app.js` (enforced by `tests/test_ui.sh`).
- Tests must not depend on real LM Studio, GPU load, or network; stub probes/data.
- Stay in `.worktrees/hardware-budget`; commit cleanly on `feat/hardware-budget`; never push.

## Review Focus

- `ioreg` output missing `PerformanceStatistics`/keys, or non-macOS output: probe returns `None`s and the estimator falls back without crashing.
- `memory_pressure`/`lms ps --json` returning malformed or partial text: parsers return `None`/`[]`, no uncaught exceptions.
- `max_workers == 0` (heavy GPU load or tight RAM): UI shows `0/N`, spawn rejects 429 with useful detail instead of crashing or starting a worker.
- `lms ps` reporting multiple models / a different model than the mode default / parallel 8: estimator picks the mode model or max parallel and scales.
- Concurrent starting workers (`SESSIONS[name] is None`) count toward the cap; existing `FACTORY_MAX_WORKERS` behavior still caps.

---

### Task 1: Hardware probe, config budgets, and estimator

**Files:**
- Modify: `ui/config.py`
- Create: `ui/hardware.py`
- Test: `tests/test_core.py`

**Interfaces:**
- Produces:
  - `config.MODE_BUDGET_PCT: dict[str, float]` (light/overnight percentages)
  - `hardware.parse_gpu_stats(text: str) -> dict[str, int | None]`
  - `hardware.parse_memory_free_pct(text: str) -> float | None`
  - `hardware.parse_lms_ps(text: str) -> list[dict[str, Any]]`
  - `hardware.probe_hardware(force: bool = False) -> dict[str, Any]`
  - `hardware.estimate_workers(mode: str, hw: dict[str, Any] | None = None) -> dict[str, Any]`

- [ ] **Step 1: Write failing hardware tests in `tests/test_core.py`**

Add `import hardware` near the other UI imports and a `HardwareBudget(Base)` class covering:
- `parse_gpu_stats` on a sample containing `"PerformanceStatistics" = {"In use system memory (driver)"=0,"Alloc system memory"=13340672000,"Tiler Utilization %"=10,"Renderer Utilization %"=52,"In use system memory"=582156288,"Device Utilization %"=64}` equals `{"gpu_util_pct": 64, "renderer_util_pct": 52, "gpu_memory_used_bytes": 582156288, "gpu_memory_alloc_bytes": 13340672000}`; garbage text returns all `None`.
- `parse_memory_free_pct("System-wide memory free percentage: 60%") == 60.0`; garbage is `None`.
- `parse_lms_ps('[{"modelKey":"m","parallel":4,"contextLength":8192,"sizeBytes":123,"status":"idle"}]') == [{"id":"m","parallel":4,"context_length":8192,"size_bytes":123,"status":"idle"}]`; invalid JSON/list entries return `[]`.
- Estimator fixture `HW = {"gpu_util_pct": 0, "gpu_memory_used_bytes": 0, "ram_total_bytes": 24 * 1024**3, "ram_free_pct": 60.0, "cpu_cores": 10, "loaded_models": [{"id": config.DEFAULT_LIGHT_MODEL, "parallel": 4, "context_length": 8192, "size_bytes": 6 * 1024**3, "status": "idle"}]}`:
  - `estimate_workers("light", HW)["max_workers"] == 1`, `estimate_workers("overnight", HW)["max_workers"] == 3`; result carries `budget_pct`, `parallel_slots == 4`, `limits`.
  - `parallel: 8` gives light 3 / overnight 6.
  - `gpu_util_pct: 60` gives light 0 / overnight 1.
  - `gpu_util_pct: None` behaves like 0.
  - `ram_free_pct: 2.0` gives 0 (RAM limit).
  - `cpu_cores: 3`, parallel 10 gives light 1 / overnight 2 (CPU limit).
  - `hw={}` falls back to light 1 / overnight 3.
  - patching `config.MAX_CONCURRENT_WORKERS = 1` caps overnight at 1; reset via `addCleanup`.
  - `FACTORY_LIGHT_BUDGET=40` / `FACTORY_OVERNIGHT_BUDGET=85` load into `config.MODE_BUDGET_PCT`; clamp test with `importlib.reload` or parse helper for `1 -> 5`, `200 -> 100`.
- `probe_hardware` test patches `hardware._run` to return fixture strings for each command, resets `hardware._PROBE_CACHE = (0.0, None)`, asserts parsed snapshot keys; second call within TTL does not call `_run` again; `force=True` re-reads.

- [ ] **Step 2: Run `uv run --script tests/test_core.py` and confirm new tests fail (module/attribute missing).**

- [ ] **Step 3: Implement**

`ui/config.py`:
```python
def _budget_pct(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(5.0, min(100.0, value))

MODE_BUDGET_PCT = {
    "light": _budget_pct("FACTORY_LIGHT_BUDGET", 40.0),
    "overnight": _budget_pct("FACTORY_OVERNIGHT_BUDGET", 85.0),
}
```

`ui/hardware.py` implements the spec's parsers, `_run(cmd: list[str], timeout: float = 3.0) -> str | None` using `subprocess.run(..., capture_output=True, text=True, check=False, timeout=timeout)` catching `(OSError, subprocess.SubprocessError)`, `_lms_bin()` (same `shutil.which("lms")` then `~/.lmstudio/bin/lms` lookup), `probe_hardware(force=False)` with a 5s module cache `_PROBE_CACHE`, and `estimate_workers(mode, hw=None)` exactly per spec (use `import config` and read `config.MODE_BUDGET_PCT`, `config.DEFAULT_MODELS`, `config.CONTEXT_TOKENS`, `config.MAX_CONCURRENT_WORKERS` dynamically). Invalid mode raises `ValueError("Mode must be light or overnight")`.

- [ ] **Step 4: Run `uv run --script tests/test_core.py` -> all pass.**
- [ ] **Step 5: Commit** `git add ui/config.py ui/hardware.py tests/test_core.py && git commit -m "feat: add hardware probe and mode worker-budget estimator (#90)"`.

---

### Task 2: Enforce budget, expose state, and tell the Orchestrator

**Files:**
- Modify: `ui/workers.py`, `ui/orchestrator.py`, `ui/server.py`
- Test: `tests/test_core.py`, `tests/test_swarm.py`

**Interfaces:**
- Consumes: `config.MODE_BUDGET_PCT`, `hardware.estimate_workers(mode, hw=None)`.
- Produces: `server.get_state()` keys `hardware`, `mode_budgets`, `worker_estimates` (each estimate gains `running_workers`); 429 detail from `start_worker_session`; `HARDWARE BUDGET:` system prompt line.

- [ ] **Step 1: Write failing tests in `tests/test_core.py`**
  - In `SessionWorkers` (or new `HardwareEnforcement(Base)`): patch `hardware.estimate_workers` to return `{"mode":"light","budget_pct":40.0,"max_workers":1,"parallel_slots":4,"gpu_util_pct":50.0,"ram_free_pct":60.0,"limits":{"gpu":1,"ram":10,"cpu":4,"env":None}}`; patch `workers.require_model`, `workers.run_git`, `workers.subprocess.Popen`, `workers.pty` as needed, put one `fake_worker("busy","s-1",status="running")`, call `workers.start_worker_session("next","light",task="t")` and assert `HTTPException` 429 with `"light"`, `"1/1"`/budget wording and GPU/RAM guidance. Also assert a starting placeholder `workers.SESSIONS["starting"] = None` counts.
  - `UiServer` test: patch `hardware.probe_hardware` returning `HW` from Task 1; `state = server.get_state()` has `state["hardware"]["ram_total_bytes"]`, `state["mode_budgets"] == config.MODE_BUDGET_PCT`, `state["worker_estimates"]["light"]["max_workers"] == 1`, keys include `running_workers`.
  - `RunBase`-style test: patch `hardware.probe_hardware` to `HW`, start a run, inspect captured `FakeLMStudio` `/v1/chat/completions` request system message contains `"HARDWARE BUDGET"`, `"light"`, `"40%"`, `"1 concurrent"` (or exact wording from implementation) — assert on stable substrings `"HARDWARE BUDGET"` and `"1"`.
  - Ensure `tests/test_swarm.py` environment sets `FACTORY_LIGHT_BUDGET=100` and `FACTORY_OVERNIGHT_BUDGET=100` for the stub server/worker env so the scripted spawn is not blocked on CI hardware.

- [ ] **Step 2: Run `uv run --script tests/test_core.py` and confirm new tests fail.**

- [ ] **Step 3: Implement**

- `ui/workers.py`: `import hardware`; in `start_worker_session` under `SESSIONS_LOCK`, count `s is None or s.status == "running"`; call `est = hardware.estimate_workers(mode)`; replace the `MAX_CONCURRENT_WORKERS` block with a unified check `if running_count >= est["max_workers"]: raise HTTPException(429, detail=...)` where detail includes mode, `running_count/max_workers`, budget percent, GPU util / RAM free / parallel (use `?` for `None`), and the hint to wait, switch mode, or raise `--parallel`.
- `ui/orchestrator.py`: `import hardware`; in `start_run` build the estimate for `chat_mode` and append the `HARDWARE BUDGET:` system line described in the spec before joined `system_parts`. Keep all existing prompt lines unchanged.
- `ui/server.py`: `import hardware`; in `get_state` compute `hw = hardware.probe_hardware()`, running worker count under `SESSIONS_LOCK` (`s is None or s.status == "running"`), build `worker_estimates` for both modes with `running_workers`, and add `"hardware": hw`, `"mode_budgets": config.MODE_BUDGET_PCT`, `"worker_estimates": estimates` to returned dict (import `config` or `MODE_BUDGET_PCT`).

- [ ] **Step 4: Run `uv run --script tests/test_core.py` and `python3 tests/test_swarm.py` -> pass.**
- [ ] **Step 5: Commit** `git add ui/workers.py ui/orchestrator.py ui/server.py tests/test_core.py tests/test_swarm.py && git commit -m "feat: enforce hardware worker budget and expose it to the Orchestrator (#90)"`.

---

### Task 3: UI pill, README, full verification

**Files:**
- Modify: `ui/index.html`, `ui/static/app.js`, `ui/static/styles.css`, `README.md`, `tests/test_ui_logic.mjs`

**Interfaces:**
- Consumes: `/api/state` `worker_estimates` shape `{mode: {budget_pct, max_workers, running_workers, gpu_util_pct, ram_free_pct, parallel_slots}}`.

- [ ] **Step 1: Extend `tests/test_ui_logic.mjs`**
  - In `makePage`'s fake `/api/state` response add `worker_estimates: server.estimates || {}`, `mode_budgets: { light: 40, overnight: 85 }`, `hardware: server.hardware || {}`.
  - New test `"the hardware pill shows the mode budget and updates on mode switch"`: start page, set `page.server.estimates` with light `{mode:"light", budget_pct:40, max_workers:1, running_workers:0, gpu_util_pct:12, ram_free_pct:60, parallel_slots:4}` and overnight equivalent `{budget_pct:85, max_workers:3}`, `await page.run("fetchState()")`; assert `page.$("hardware-pill").textContent` contains `"Light 40%"`, `"0/1 workers"`, `"GPU 12%"`, `"RAM 60% free"`; click `page.$("mode-overnight").onclick()` and assert text contains `"Overnight 85%"` and `"0/3 workers"`.
  - Also assert empty estimates leave pill text empty (no crash).

- [ ] **Step 2: Run `node tests/test_ui_logic.mjs` -> new test fails.**

- [ ] **Step 3: Implement UI + README**
  - `ui/index.html`: add `<span id="hardware-pill" class="hardware-pill" role="status" aria-live="polite"></span>` in `.top-actions` next to the mode buttons/model select.
  - `ui/static/app.js`: extend initial `state` with `worker_estimates: {}, mode_budgets: {}, hardware: null`; add `renderHardwarePill()` matching the spec text format; call it after `state = next` in `fetchState()` and in `setMode(next)` after updating mode/model.
  - `ui/static/styles.css`: add a compact `.hardware-pill` style consistent with topbar muted text (no em/en dashes anywhere).
  - `README.md`: add a short "Hardware-aware worker budget" section (defaults 40/85, env names, `FACTORY_MAX_WORKERS` cap, raising LM Studio `--parallel`, Apple Silicon/macOS telemetry with fallback).

- [ ] **Step 4: Run full verification in the worktree**
  - `python3 -m py_compile ui/config.py ui/hardware.py ui/workers.py ui/orchestrator.py ui/server.py tests/test_core.py tests/test_swarm.py`
  - `bash tests/test_pre_commit.sh`
  - `bash tests/test_evals.sh`
  - `node tests/test_ui_logic.mjs`
  - `uv run --script tests/test_core.py`
  - `bash tests/test_ui.sh` (ensure port 18789 free)
  - `bash tests/test_sandbox.sh` (fresh clone/temp copy if linked worktree blocks git common dir)
  - `python3 tests/test_swarm.py`
  - `grep -rniE "ollama" --exclude-dir=.git --exclude-dir=__pycache__ .` -> none
- [ ] **Step 5: Commit** `git add ui/index.html ui/static/app.js ui/static/styles.css README.md tests/test_ui_logic.mjs && git commit -m "feat: show hardware worker budget in the UI and document it (#90)"`.
