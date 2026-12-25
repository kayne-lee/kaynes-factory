# Hardware-aware worker budget — design

**Issue:** #90  
**Status:** approved (Approach 1)

## Intent and why

Light and Overnight mode currently only choose a default model. Nothing measures
the Mac's GPU or memory load, and the only concurrency control is the optional
static `FACTORY_MAX_WORKERS` env var. The Orchestrator can therefore spawn more
workers than the machine can serve, and there is no way to keep Light mode
within a share of the hardware.

## Goals

- Read live GPU utilization/memory, RAM, CPU cores and LM Studio model metadata.
- Light mode defaults to **40%** of the hardware budget; Overnight defaults to
  **85%**. Both are configurable with env vars.
- Estimate a safe concurrent worker count from those readings, show it in the
  UI and Orchestrator prompt, and reject spawns above it with a clear 429.
- Fall back safely when hardware or LM Studio data is unavailable (CI, Linux,
  missing `lms`).

## Non-goals

- No adaptive scheduler that pauses/stops running workers mid-run.
- No OS-level resource enforcement or hard VRAM isolation.
- No Windows/Linux GPU telemetry; on those platforms the estimator uses RAM,
  CPU and LM Studio data only.

## Approaches considered

1. **Mode-budget estimator with enforcement** — chosen. Mode percentage scales
   the GPU/RAM/CPU budget, `start_worker_session` enforces the estimate, and the
   UI/prompt show it. Predictable and cheap.
2. **Advisory only** — rejected: the model could ignore it and oversubscribe.
3. **Dynamic adaptive scheduler** — rejected for now: needs polling/queueing
   and risks stalling or stopping useful work mid-run.

## Design

### Probe (`ui/hardware.py`)

- `ioreg -l -w0 -r -c IOAccelerator` -> `PerformanceStatistics`:
  `Device Utilization %`, `Renderer Utilization %`, `In use system memory`,
  `Alloc system memory`.
- `sysctl -n hw.memsize` -> total RAM; `memory_pressure` -> free percentage;
  `os.cpu_count()` -> CPU cores.
- `lms ps --json` -> loaded models (`modelKey`/`identifier`, `parallel`,
  `contextLength`, `sizeBytes`, `status`).
- Pure parsers for each source; 5-second cache; every failure degrades to
  `None`/empty lists rather than raising.

### Mode budgets (`ui/config.py`)

- `FACTORY_LIGHT_BUDGET` default `40`; `FACTORY_OVERNIGHT_BUDGET` default `85`;
  values are percentages clamped to `5..100`.
- `MODE_BUDGET_PCT = {"light": 40.0, "overnight": 85.0}`.
- `FACTORY_MAX_WORKERS` stays an optional absolute cap applied with `min()`.

### Estimator (`ui/hardware.py:estimate_workers`)

Inputs: `mode`, optional hardware snapshot (probed if omitted).

- `parallel_slots`: parallel count of the loaded default model for the mode,
  else the maximum parallel among loaded models, else
  `max(3, min(8, cpu_cores // 2))` (4 when cores are unknown).
- `context_tokens`: that model's `context_length`, else `config.CONTEXT_TOKENS`.
- **GPU limit** = `max(0, floor(((budget_pct - max(0, gpu_util - 20)) / 100) * parallel_slots))`
  where the 20-point baseline covers normal compositor/browser GPU use and missing
  `gpu_util` is treated as `0`.
- **RAM limit** = `floor(min(ram_total * budget, ram_total * free_pct/100) /
  max(0.5 GiB, context_tokens * 64_000))`; ignored (set to `parallel_slots`)
  when RAM data is missing.
- **CPU limit** = `max(1, floor(cpu_cores * budget))`; ignored
  (`parallel_slots`) when cores are missing.
- **Env limit** = `config.MAX_CONCURRENT_WORKERS` when `> 0`, else `None`.
- `max_workers = max(0, min(gpu_limit, ram_limit, cpu_limit, env_limit))`.

The result includes the readings and per-factor limits so the UI and error
messages can explain the number. On a 24 GB M5 with 4 LM Studio parallel slots
and idle GPU this gives Light = 1 worker and Overnight = 3; with parallel 8 it
gives 3 and 6.

### Enforcement (`ui/workers.py`)

`start_worker_session` counts both `None` (starting) and `running` sessions,
then computes `estimate_workers(mode)` before taking the lock. If the count is
at/above `max_workers`, raise 429 with the mode, budget, GPU/RAM/parallel
readings, and suggestions: when `max_workers == 0`, wait for GPU/RAM, raise the
mode budget env, switch mode, or raise LM Studio `--parallel`; otherwise wait
for a worker to finish. The `FACTORY_MAX_WORKERS` cap is folded into the estimate.

### Orchestrator prompt (`ui/orchestrator.py`)

`start_run` appends a `HARDWARE BUDGET:` line to the system prompt with the
active mode, budget percent, current max concurrent workers, GPU%, RAM free%
and LM Studio parallel slots, instructing the model to stay within it.

### Server and UI

- `/api/state` adds `hardware`, `mode_budgets`, and `worker_estimates` for both
  modes (each estimate includes `running_workers`). Existing state fields stay.
- The top bar gets a compact `#hardware-pill` showing
  `Light 40% | 0/1 workers | GPU 12% | RAM 60% free`, updating on state polls
  and mode switches. No em/en dashes in UI copy.

### Docs and tests

- README documents defaults, env overrides, `FACTORY_MAX_WORKERS`, how to raise
  LM Studio `--parallel`, and platform fallbacks.
- `tests/test_core.py` covers parsers, estimator cases, enforcement, state and
  prompt. `tests/test_ui_logic.mjs` covers the pill and mode switch. Existing
  model-free suites keep passing.
