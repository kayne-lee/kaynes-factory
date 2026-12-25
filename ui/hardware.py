"""Live hardware readings (GPU, RAM, CPU, LM Studio) and the mode worker budget estimate."""

import json
import math
import os
import re
import shutil
import subprocess
import time
from typing import Any

import config

GIB = 1024 ** 3
KV_BYTES_PER_TOKEN = 64_000
GPU_BASELINE_PCT = 20.0  # normal compositor/browser GPU use that should not block Light mode
PROBE_TTL_SECONDS = 5.0
_PROBE_CACHE: tuple[float, dict[str, Any] | None] = (0.0, None)


def _parse_int_field(body: str, key: str) -> int | None:
    match = re.search(r'"' + re.escape(key) + r'"\s*=\s*(-?\d+)', body)
    return int(match.group(1)) if match else None


def parse_gpu_stats(text: str) -> dict[str, int | None]:
    """Parse the GPU numbers from `ioreg -l -w0 -r -c IOAccelerator` output."""
    match = re.search(r'"PerformanceStatistics"\s*=\s*\{([^}]*)\}', text or "")
    body = match.group(1) if match else ""
    return {
        "gpu_util_pct": _parse_int_field(body, "Device Utilization %"),
        "renderer_util_pct": _parse_int_field(body, "Renderer Utilization %"),
        "gpu_memory_used_bytes": _parse_int_field(body, "In use system memory"),
        "gpu_memory_alloc_bytes": _parse_int_field(body, "Alloc system memory"),
    }


def parse_memory_free_pct(text: str) -> float | None:
    match = re.search(r"System-wide memory free percentage:\s*(\d+(?:\.\d+)?)%", text or "")
    return float(match.group(1)) if match else None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            number = float(value)
        except (ValueError, OverflowError):
            return None
        return int(number) if math.isfinite(number) else None
    return None


def parse_lms_ps(text: str) -> list[dict[str, Any]]:
    """Parse `lms ps --json` into the subset of model metadata the estimator uses."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    models: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        mid = item.get("modelKey") or item.get("identifier")
        if not isinstance(mid, str) or not mid:
            continue
        models.append({
            "id": mid,
            "parallel": _as_int(item.get("parallel")),
            "context_length": _as_int(item.get("contextLength")),
            "size_bytes": _as_int(item.get("sizeBytes")),
            "status": str(item.get("status") or ""),
        })
    return models


def _run(cmd: list[str], timeout: float = 3.0) -> str | None:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        return res.stdout if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _lms_bin() -> str | None:
    found = shutil.which("lms")
    if found:
        return found
    local = os.path.expanduser("~/.lmstudio/bin/lms")
    return local if os.access(local, os.X_OK) else None


def probe_hardware(force: bool = False) -> dict[str, Any]:
    """Read the live hardware snapshot. Cached briefly; every failure becomes None/empty."""
    global _PROBE_CACHE
    checked, cached = _PROBE_CACHE
    if not force and cached is not None and time.monotonic() - checked < PROBE_TTL_SECONDS:
        return cached
    gpu = parse_gpu_stats(_run(["ioreg", "-l", "-w0", "-r", "-c", "IOAccelerator"]) or "")
    total_ram = _as_int((_run(["sysctl", "-n", "hw.memsize"]) or "").strip())
    free_pct = parse_memory_free_pct(_run(["memory_pressure"]) or "")
    lms = _lms_bin()
    loaded = parse_lms_ps(_run([lms, "ps", "--json"]) or "") if lms else []
    snapshot = {
        "gpu_util_pct": gpu["gpu_util_pct"],
        "gpu_memory_used_bytes": gpu["gpu_memory_used_bytes"],
        "ram_total_bytes": total_ram,
        "ram_free_pct": free_pct,
        "cpu_cores": os.cpu_count(),
        "loaded_models": loaded,
    }
    _PROBE_CACHE = (time.monotonic(), snapshot)
    return snapshot


def estimate_workers(mode: str, hw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Estimate how many concurrent workers the mode's hardware budget allows."""
    if mode not in config.MODE_BUDGET_PCT:
        raise ValueError("Mode must be light or overnight")
    hw = probe_hardware() if hw is None else hw
    budget_pct = float(config.MODE_BUDGET_PCT[mode])
    budget = budget_pct / 100.0
    loaded = [m for m in (hw.get("loaded_models") or []) if isinstance(m, dict)]
    model = next((m for m in loaded if m.get("id") == config.DEFAULT_MODELS.get(mode)), None)
    if model is None and loaded:
        model = max(loaded, key=lambda m: _as_int(m.get("parallel")) or 0)
    cores = _as_int(hw.get("cpu_cores"))
    parallel = (_as_int(model.get("parallel")) if model else None) or 0
    if parallel <= 0:
        parallel = max(3, min(8, cores // 2)) if cores else 4
    context = (_as_int(model.get("context_length")) if model else None) or config.CONTEXT_TOKENS
    gpu_util = hw.get("gpu_util_pct")
    gpu_util_pct = float(gpu_util) if isinstance(gpu_util, (int, float)) and not isinstance(gpu_util, bool) else 0.0
    effective_gpu = max(0.0, gpu_util_pct - GPU_BASELINE_PCT)
    # The orchestrator's own inference keeps the GPU near 100%; a busy GPU should queue a
    # worker, not collapse the budget to zero. Keep one slot; RAM/CPU/env still cap it to 0.
    gpu_slots = max(1, math.floor(((budget_pct - effective_gpu) / 100.0) * parallel + 1e-9))
    per_worker = max(int(0.5 * GIB), int(context) * KV_BYTES_PER_TOKEN)
    ram_total = _as_int(hw.get("ram_total_bytes"))
    free_pct = hw.get("ram_free_pct")
    if ram_total and ram_total > 0:
        allowed = ram_total * budget
        if isinstance(free_pct, (int, float)) and not isinstance(free_pct, bool):
            allowed = min(allowed, max(0.0, ram_total * float(free_pct) / 100.0))
        ram_slots = math.floor(allowed / per_worker)
    else:
        ram_slots = parallel
    cpu_slots = max(1, math.floor(cores * budget)) if cores else parallel
    env_cap = config.MAX_CONCURRENT_WORKERS
    limits = {
        "gpu": gpu_slots,
        "ram": ram_slots,
        "cpu": cpu_slots,
        "env": env_cap if env_cap > 0 else None,
    }
    choices = [gpu_slots, ram_slots, cpu_slots]
    if env_cap > 0:
        choices.append(env_cap)
    return {
        "mode": mode,
        "budget_pct": budget_pct,
        "max_workers": max(0, int(min(choices))),
        "gpu_util_pct": gpu_util if isinstance(gpu_util, (int, float)) and not isinstance(gpu_util, bool) else None,
        "gpu_memory_used_bytes": hw.get("gpu_memory_used_bytes"),
        "ram_free_pct": free_pct if isinstance(free_pct, (int, float)) and not isinstance(free_pct, bool) else None,
        "ram_total_bytes": ram_total,
        "parallel_slots": parallel,
        "context_tokens": context,
        "limits": limits,
    }
