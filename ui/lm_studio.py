"""On-demand LM Studio server/model lifecycle: start and load on a prompt, stop after idle."""

import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any

import httpx
from fastapi import HTTPException

import config


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, str(default)) or str(default)))
    except ValueError:
        return default


ENABLED = os.environ.get("FACTORY_LM_AUTOSTART", "1") != "0"
IDLE_SECONDS = _env_float("FACTORY_LM_IDLE_SECONDS", 300.0)  # stop LM Studio after 5 min with no work
CHECK_INTERVAL = max(0.05, _env_float("FACTORY_LM_CHECK_SECONDS", 5.0))
PARALLEL = max(1, int(_env_float("FACTORY_LM_PARALLEL", 4)))
SERVER_START_TIMEOUT = 30.0
MODEL_LOAD_TIMEOUT = 180.0

_LOCK = threading.RLock()
_LAST_ACTIVITY: float | None = None
_WATCHER: threading.Thread | None = None
_STOP = threading.Event()


def _lms_bin() -> str | None:
    found = shutil.which("lms")
    if found:
        return found
    local = os.path.expanduser("~/.lmstudio/bin/lms")
    return local if os.access(local, os.X_OK) else None


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _error_text(res: subprocess.CompletedProcess[str] | None) -> str:
    if res is None:
        return "command failed or timed out"
    text = (res.stderr or res.stdout or "").strip()
    return text[-500:] or f"exit code {res.returncode}"


def _server_reachable() -> bool:
    try:
        return httpx.get(f"{config.LM_STUDIO_URL}/api/v0/models", timeout=1.0).status_code == 200
    except httpx.HTTPError:
        return False


def _wait_reachable(seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if _server_reachable():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _lms_loaded() -> list[str] | None:
    lms = _lms_bin()
    if not lms:
        return None
    res = _run([lms, "ps", "--json"], timeout=5.0)
    if res is None or res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    names: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = item.get("modelKey") or item.get("identifier")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _work_active() -> bool:
    import workers as wk

    if getattr(wk, "ACTIVE_RUN", None) is not None:
        return True
    with wk.SESSIONS_LOCK:
        return any(s is None or getattr(s, "status", "") in ("running", "waiting") for s in wk.SESSIONS.values())


def ensure_model(model: str) -> dict[str, Any]:
    """Start LM Studio if needed and load model when it isn't loaded yet. Reuses a healthy server."""
    global _LAST_ACTIVITY
    if not ENABLED:
        return {"enabled": False, "model": model}
    with _LOCK:
        _LAST_ACTIVITY = time.monotonic()
        _ensure_watcher()
        lms = _lms_bin()
        started = False
        if not _server_reachable():
            if not lms:
                raise HTTPException(
                    status_code=503,
                    detail="LM Studio is not running and the `lms` CLI was not found. Start LM Studio's local server and try again.",
                )
            res = _run([lms, "server", "start"], timeout=SERVER_START_TIMEOUT)
            if res is None or res.returncode != 0:
                raise HTTPException(status_code=503, detail=f"Could not start LM Studio server: {_error_text(res)}")
            if not _wait_reachable(30.0):
                raise HTTPException(status_code=503, detail="Started LM Studio server but it did not become reachable.")
            started = True
        config.use_model(model)
        loaded = _lms_loaded() if lms else None
        if loaded is not None and model not in loaded:
            res = _run(
                [lms, "load", model, "--context-length", str(config.CONTEXT_TOKENS), "--parallel", str(PARALLEL)],
                timeout=MODEL_LOAD_TIMEOUT,
            )
            if res is None or res.returncode != 0:
                raise HTTPException(
                    status_code=503,
                    detail=f"Could not load model '{model}' in LM Studio: {_error_text(res)}",
                )
        config.clear_model_cache()
        _LAST_ACTIVITY = time.monotonic()
        return {"enabled": True, "model": model, "started_server": started}


def _shutdown_locked() -> bool:
    lms = _lms_bin()
    if not lms or not _server_reachable():
        return False
    loaded = _lms_loaded()
    if loaded is None:
        return False
    did = False
    for name in sorted(set(loaded) & set(config.USED_MODELS)):
        res = _run([lms, "unload", name], timeout=10.0)
        did = did or (res is not None and res.returncode == 0)
    remaining = _lms_loaded()
    if remaining is None:
        return did
    if not remaining:
        _run([lms, "server", "stop"], timeout=15.0)
        return True
    return did


def check_idle(now: float | None = None) -> bool:
    """Unload models this app used, then stop LM Studio when nothing is loaded and work is done."""
    global _LAST_ACTIVITY
    if not ENABLED:
        return False
    now = time.monotonic() if now is None else now
    with _LOCK:
        if _work_active():
            _LAST_ACTIVITY = now
            return False
        if _LAST_ACTIVITY is None or now - _LAST_ACTIVITY < IDLE_SECONDS:
            return False
        _LAST_ACTIVITY = now
        return _shutdown_locked()


def _watch() -> None:
    while not _STOP.wait(CHECK_INTERVAL):
        try:
            check_idle()
        except Exception:
            pass


def _ensure_watcher() -> None:
    global _WATCHER
    if not ENABLED:
        return
    if _WATCHER is not None and _WATCHER.is_alive():
        return
    _STOP.clear()
    _WATCHER = threading.Thread(target=_watch, name="lm-studio-idle", daemon=True)
    _WATCHER.start()


def start_watcher() -> None:
    _ensure_watcher()


def stop_watcher() -> None:
    _STOP.set()
    watcher = _WATCHER
    if watcher is not None and watcher is not threading.current_thread():
        watcher.join(timeout=1.0)
