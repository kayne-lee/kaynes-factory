"""File-based control broker for nested worker spawning.

Workers cannot reach the Command Center HTTP API from inside Seatbelt.  Each
session worker gets its own control directory under
sessions/<sid>/.control/<worker>/; it writes req-<id>.json and polls for
res-<id>.json.  This broker validates the request against the worker's role,
parent chain, and hardware budget, then calls the same workers.py primitives
the Orchestrator uses.
"""

import json
import os
import re
import tempfile
import threading
import time
from typing import Any

from fastapi import HTTPException

import sessions as store
from config import (
    DEFAULT_MODELS,
    MAX_CHILDREN_PER_WORKER,
    MAX_WORKER_DEPTH,
    SESSION_ID_RE,
    WORKER_RE,
    require_model,
    session_dir,
    sessions_root,
)
from roles import GENERAL_ROLE, compose_role_task, role_config

POLL_SECONDS = 0.1
MIN_WAIT_SECONDS = 5
MAX_WAIT_SECONDS = 120
MAX_TASK_CHARS = 4000
_REQ_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")

_BROKER_LOCK = threading.Lock()
_BROKER_STARTED = False
_PENDING: dict[str, dict[str, Any]] = {}


class BrokerError(Exception):
    pass


def control_dir(sid: str, worker: str) -> str:
    return os.path.join(session_dir(sid), ".control", worker)


def ensure_started() -> None:
    global _BROKER_STARTED
    with _BROKER_LOCK:
        if _BROKER_STARTED:
            return
        _BROKER_STARTED = True
        thread = threading.Thread(target=_loop, name="worker-broker", daemon=True)
        thread.start()


def _loop() -> None:
    while True:
        try:
            _scan_once()
        except Exception:
            pass
        time.sleep(POLL_SECONDS)


def _scan_once() -> None:
    root = sessions_root()
    try:
        sids = sorted(os.listdir(root))
    except OSError:
        sids = []
    for sid in sids:
        if not SESSION_ID_RE.match(sid):
            continue
        croot = os.path.join(root, sid, ".control")
        if not os.path.isdir(croot) or os.path.islink(croot):
            continue
        try:
            workers = sorted(os.listdir(croot))
        except OSError:
            continue
        for worker in workers:
            if not WORKER_RE.match(worker):
                continue
            wdir = os.path.join(croot, worker)
            if not os.path.isdir(wdir) or os.path.islink(wdir):
                continue
            try:
                files = sorted(os.listdir(wdir))
            except OSError:
                continue
            for fname in files:
                if not fname.startswith("req-") or not fname.endswith(".json"):
                    continue
                path = os.path.join(wdir, fname)
                if os.path.islink(path) or not os.path.isfile(path):
                    continue
                _process_request_file(sid, worker, path)
    _check_pending()


def _process_request_file(sid: str, worker: str, path: str) -> None:
    req = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, encoding="utf-8") as f:
            req = json.load(f)
    except (OSError, ValueError):
        req = None
    finally:
        # Remove the request file before doing any work so the next scan cannot process it twice.
        try:
            os.remove(path)
        except OSError:
            pass
    if not isinstance(req, dict):
        return
    req_id = str(req.get("id") or "")
    action = str(req.get("action") or "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    if not _REQ_ID_RE.match(req_id):
        return
    if os.path.basename(path) != f"req-{req_id}.json":
        _write_response(sid, worker, req_id, {"ok": False, "error": "Request id does not match file name"})
        return
    if action == "wait_for_children":
        _begin_wait(sid, worker, req_id, params)
        return
    # Spawn/merge/list run in their own threads so one slow git merge cannot stall other workers' requests.
    threading.Thread(target=_run_action, args=(sid, worker, req_id, action, params), daemon=True).start()


def _run_action(sid: str, worker: str, req_id: str, action: str, params: dict[str, Any]) -> None:
    try:
        data = _dispatch(sid, worker, action, params)
        _write_response(sid, worker, req_id, {"ok": True, "data": data})
    except (BrokerError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        _write_response(sid, worker, req_id, {"ok": False, "error": str(detail)})
    except Exception as exc:
        _write_response(sid, worker, req_id, {"ok": False, "error": f"Broker error: {exc}"})


def _write_response(sid: str, worker: str, req_id: str, payload: dict[str, Any]) -> None:
    if not _REQ_ID_RE.match(req_id):
        return
    cdir = control_dir(sid, worker)
    if not os.path.isdir(cdir) or os.path.islink(cdir):
        return
    target = os.path.join(cdir, f"res-{req_id}.json")
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(prefix=".res-", dir=cdir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, target)
    except OSError:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _live_session(sid: str, worker: str):
    import workers as wk
    with wk.SESSIONS_LOCK:
        sess = wk.SESSIONS.get(worker)
    if sess is None or (sess.session_id and sess.session_id != sid):
        return None
    return sess


def _set_status(sid: str, worker: str, status: str, only_from: tuple[str, ...] = ("running", "waiting")) -> None:
    import workers as wk
    with wk.SESSIONS_LOCK:
        sess = wk.SESSIONS.get(worker)
    if sess is None or (sess.session_id and sess.session_id != sid):
        return
    with sess._lock:
        if sess.status in only_from:
            sess.status = status


def _depth(meta: dict[str, dict[str, str]], name: str) -> int:
    depth = 1
    seen = {name}
    cur = meta.get(name, {}).get("parent", "orchestrator")
    while cur and cur != "orchestrator" and cur not in seen:
        seen.add(cur)
        depth += 1
        cur = meta.get(cur, {}).get("parent", "orchestrator")
    return depth


def _require_caller(sid: str, worker: str) -> tuple[dict[str, Any], int, Any]:
    if not WORKER_RE.match(worker or ""):
        raise BrokerError("Invalid worker")
    sess = _live_session(sid, worker)
    if sess is None or sess.status not in ("running", "waiting"):
        raise BrokerError("Calling worker is not live")
    meta = store.worker_meta(sid)
    info = meta.get(worker, {})
    role = info.get("role") or getattr(sess, "role", GENERAL_ROLE) or GENERAL_ROLE
    try:
        cfg = role_config(role)
    except ValueError as exc:
        raise BrokerError(str(exc))
    return cfg, _depth(meta, worker), sess


def _children_of(sid: str, parent: str) -> list[str]:
    meta = store.worker_meta(sid)
    return sorted(n for n, info in meta.items() if info.get("parent") == parent)


def _is_child_active(sid: str, child: str) -> bool:
    sess = _live_session(sid, child)
    return sess is not None and sess.status in ("running", "waiting", "queued")


def _children_briefs(sid: str, parent: str) -> list[dict[str, Any]]:
    import workers as wk
    names = _children_of(sid, parent)
    if not names:
        return []
    by_name = {b["name"]: b for b in wk.worker_briefs(sid)}
    out = []
    for name in names:
        brief = by_name.get(name)
        if brief is None:
            meta = store.worker_meta(sid).get(name, {})
            brief = {"name": name, "role": meta.get("role", GENERAL_ROLE), "parent": parent, "model": meta.get("model", ""),
                     "status": "exited", "exit_code": 0, "elapsed_sec": 0, "summary": ""}
        out.append(brief)
    return out


def _dispatch(sid: str, worker: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
    import workers as wk
    if action == "list_children":
        _require_caller(sid, worker)
        return {"children": _children_briefs(sid, worker)}
    if action == "spawn_worker":
        return _spawn(sid, worker, params)
    if action == "merge_child":
        return _merge(sid, worker, params)
    if action == "wait_for_children":
        # Only the async broker loop handles waits; a synchronous caller gets an immediate snapshot.
        _require_caller(sid, worker)
        return {"children": _children_briefs(sid, worker)}
    raise BrokerError(f"Unknown control action: {action}")


def _spawn(sid: str, worker: str, params: dict[str, Any]) -> dict[str, Any]:
    import workers as wk
    cfg, depth, _sess = _require_caller(sid, worker)
    allowed = list(cfg.get("can_spawn") or [])
    if not allowed:
        raise BrokerError("This role cannot spawn helpers")
    if depth >= MAX_WORKER_DEPTH:
        raise BrokerError(f"Nesting depth limit reached (max depth {MAX_WORKER_DEPTH})")
    existing_children = _children_of(sid, worker)
    if len(existing_children) >= MAX_CHILDREN_PER_WORKER:
        raise BrokerError(f"Child limit reached ({MAX_CHILDREN_PER_WORKER} helpers per worker)")
    name = str(params.get("name") or "").strip().lower()
    role = str(params.get("role") or "").strip().lower()
    task = str(params.get("task") or "").strip()
    if not WORKER_RE.match(name):
        raise BrokerError("Invalid worker name")
    if role not in allowed:
        raise BrokerError(f"Role '{role}' cannot be spawned by a {cfg['label']} (allowed: {', '.join(allowed)})")
    try:
        child_cfg = role_config(role)
    except ValueError as exc:
        raise BrokerError(str(exc))
    if not task:
        raise BrokerError("task is required")
    if len(task) > MAX_TASK_CHARS:
        raise BrokerError(f"task is too long (max {MAX_TASK_CHARS} chars)")
    raw_mode = params.get("mode")
    if raw_mode is not None and not isinstance(raw_mode, str):
        raise BrokerError("mode must be a string")
    mode = (raw_mode or child_cfg["default_mode"]).strip().lower()
    if mode not in ("light", "overnight"):
        raise BrokerError("Mode must be light or overnight")
    raw_model = params.get("model")
    if raw_model is not None and not isinstance(raw_model, str):
        raise BrokerError("model must be a string")
    model = (raw_model or "").strip() or DEFAULT_MODELS[mode]
    model = require_model(model)
    output_files = None
    if params.get("output_files") is not None:
        try:
            output_files = wk.clean_output_files(params.get("output_files"))
        except ValueError as exc:
            raise BrokerError(str(exc))
    with wk.SESSIONS_LOCK:
        live = wk.SESSIONS.get(name)
        if name in wk.SESSIONS and (live is None or live.status in ("running", "waiting")):
            raise BrokerError(f"Worker name '{name}' is already running in this session")

    brief = compose_role_task(role, task)
    full_task = (
        f"{brief}\n\n"
        f"Save all output files inside `sessions/{sid}/files/` in this git worktree, then git add and git commit."
    )
    wk.checkpoint_worktree(worker, f"checkpoint {worker} before spawning {name}")
    _set_status(sid, worker, "waiting")
    try:
        spawn_kwargs = {"session_id": sid, "role": role, "parent": worker}
        if output_files is not None:
            spawn_kwargs["output_files"] = output_files
        res = wk.start_worker_session(name, mode, model, full_task, **spawn_kwargs)
    finally:
        _set_status(sid, worker, "running", only_from=("waiting",))
    actual_name = str(res.get("name") or (res.get("session") or {}).get("name") or name)
    parent_now = _live_session(sid, worker)
    if parent_now is None or parent_now.status not in ("running", "waiting"):
        wk.stop_worker(actual_name, sid)
        raise BrokerError("Parent stopped while spawning child; child was stopped")
    return {
        "name": actual_name,
        "role": role,
        "parent": worker,
        "mode": mode,
        "model": model,
        "depth": depth + 1,
        "status": res.get("status", "running"),
        "queue_position": res.get("queue_position"),
        "message": res.get("message", ""),
    }


def _merge(sid: str, worker: str, params: dict[str, Any]) -> dict[str, Any]:
    import workers as wk
    _require_caller(sid, worker)
    name = str(params.get("name") or "").strip().lower()
    if not WORKER_RE.match(name):
        raise BrokerError("Invalid child worker name")
    meta = store.worker_meta(sid)
    if meta.get(name, {}).get("parent") != worker:
        raise BrokerError(f"'{name}' is not a child of '{worker}'")
    code, payload = wk.merge_child_into_parent(name, worker, sid)
    if code != 200:
        raise BrokerError(payload.get("error", "Merge failed"))
    return payload


def _begin_wait(sid: str, worker: str, req_id: str, params: dict[str, Any]) -> None:
    try:
        _require_caller(sid, worker)
        raw_timeout = params.get("timeout_sec", 120)
        try:
            timeout = int(raw_timeout)
        except (TypeError, ValueError):
            timeout = 120
        timeout = max(MIN_WAIT_SECONDS, min(timeout, MAX_WAIT_SECONDS))
    except (BrokerError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        _write_response(sid, worker, req_id, {"ok": False, "error": str(detail)})
        return
    children = _children_of(sid, worker)
    if not children or not any(_is_child_active(sid, c) for c in children):
        _write_response(sid, worker, req_id, {"ok": True, "data": {"status": "updated", "children": _children_briefs(sid, worker)}})
        return
    _set_status(sid, worker, "waiting")
    _PENDING[f"{sid}/{worker}/{req_id}"] = {
        "sid": sid, "worker": worker, "req_id": req_id,
        "deadline": time.time() + timeout,
    }


def _check_pending() -> None:
    now = time.time()
    for key, item in list(_PENDING.items()):
        sid, worker, req_id = item["sid"], item["worker"], item["req_id"]
        sess = _live_session(sid, worker)
        if sess is None or sess.status not in ("running", "waiting"):
            _PENDING.pop(key, None)
            continue
        children = _children_of(sid, worker)
        all_done = not any(_is_child_active(sid, c) for c in children)
        timed_out = now >= item["deadline"]
        if not all_done and not timed_out:
            continue
        _PENDING.pop(key, None)
        _set_status(sid, worker, "running", only_from=("waiting",))
        _write_response(sid, worker, req_id, {
            "ok": True,
            "data": {"status": "updated" if all_done else "timeout", "children": _children_briefs(sid, worker)},
        })
