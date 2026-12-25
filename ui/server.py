#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "fastapi>=0.115.0",
#   "uvicorn[standard]>=0.32.0",
#   "httpx>=0.27.0",
# ]
# ///
"""Local-only command center server for Kayne's Factory (FastAPI + PTY + LM Studio)."""

import argparse
import asyncio
import codecs
from contextlib import asynccontextmanager
import json
import os
import secrets
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import (
    DEFAULT_LIGHT_MODEL,
    DEFAULT_MODELS,
    FRAMEWORK_ROOT,
    MAX_FILE_BYTES,
    MODE_BUDGET_PCT,
    REPO_ROOT,
    SESSION_ID_RE,
    UI_DIR,
    WORKER_RE,
    is_private_vault,
    list_session_files,
    load_models,
    read_json_object,
    resolve_model,
    run_git,
    safe_session_file_path,
    tokens_match,
)
from orchestrator import attach_run, compact_chat_messages, generate_intake_questions, resolve_plan, start_run
from roles import public_roles
from sessions import (
    append_board_entry,
    compact_board_sync,
    generate_session_title,
    list_disk_sessions,
    read_board_text,
    read_plan,
    read_session,
    reconcile_workspace,
    save_disk_session,
    sync_private_vault,
)
import hardware
import lm_studio
import workers as wk


@asynccontextmanager
async def lifespan(_app: FastAPI):
    lm_studio.start_watcher()
    try:
        await asyncio.to_thread(reconcile_workspace)
        yield
    finally:
        lm_studio.stop_watcher()
        run = wk.ACTIVE_RUN
        if run is not None:
            run.stopping.set()  # release a plan waiter or wait loop before cancelling
            run.task.cancel()
            await asyncio.wait([run.task], timeout=5)
        with wk.SESSIONS_LOCK:
            active = [s for s in wk.SESSIONS.values() if s is not None and hasattr(s, "stop")]
            wk.SESSIONS.clear()
            wk.SPAWN_QUEUE.clear()
        for sess in active:
            sess.stop(wait_timeout=1.5)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.state.allowed_hosts = set()
app.state.allowed_origins = set()
app.state.csrf_token = secrets.token_urlsafe(32)

static_dir = os.path.join(UI_DIR, "static")
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    host = (request.headers.get("host") or "").strip().lower()
    if host not in app.state.allowed_hosts:
        return JSONResponse({"error": "Forbidden host"}, status_code=403)

    if request.method == "POST":
        origin = (request.headers.get("origin") or "").strip().lower()
        if origin and origin not in app.state.allowed_origins:
            return JSONResponse({"error": "Forbidden origin"}, status_code=403)
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return JSONResponse({"error": "Forbidden cross-site request"}, status_code=403)
        ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
        token = request.headers.get("x-factory-token") or ""
        if not tokens_match(token, app.state.csrf_token):
            return JSONResponse({"error": "Missing or invalid studio token"}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
        "frame-ancestors 'none'"
    )
    return response


@app.get("/", response_class=HTMLResponse)
def get_index():
    index_path = os.path.join(UI_DIR, "index.html")
    with open(index_path, encoding="utf-8") as f:
        html = f.read().replace("__FACTORY_TOKEN__", app.state.csrf_token)
    return HTMLResponse(html)


@app.get("/api/state")
def get_state(session_id: str = ""):
    with wk.SESSIONS_LOCK:
        live = [s.to_dict() for s in wk.SESSIONS.values() if s is not None]
        running_names = sorted(n for n, s in wk.SESSIONS.items() if s is not None and s.status == "running")
        starting_names = sorted(n for n, s in wk.SESSIONS.items() if s is None)
        queued_names = sorted(n for n, s in wk.SESSIONS.items() if s is not None and s.status == "queued")
    with wk.ORCHESTRATOR_LOCK:
        active_orch = wk.ACTIVE_RUN.session_id if wk.ACTIVE_RUN else None
    hw = hardware.probe_hardware()
    estimates = {}
    for mode_name in ("light", "overnight"):
        estimate = hardware.estimate_workers(mode_name, hw)
        estimate["running_workers"] = len(running_names)
        estimate["starting_workers"] = len(starting_names)
        estimate["active_workers"] = [*running_names, *starting_names]
        estimate["queued_workers"] = len(queued_names)
        estimate["queued_worker_names"] = queued_names
        estimates[mode_name] = estimate
    completed_workers = []
    if session_id and SESSION_ID_RE.match(session_id):
        try:
            completed_workers = read_session(session_id).get("completed_workers") or []
        except HTTPException:
            pass
    return {
        "repo": os.path.basename(REPO_ROOT),
        "files": list_session_files(session_id),
        "workers": wk.list_workers(),
        "completed_workers": completed_workers,
        "live_sessions": live,
        "active_coordinator": active_orch,
        "active_orchestrator": active_orch,
        "models": load_models(),
        "default_models": DEFAULT_MODELS,
        "roles": public_roles(),
        "plan": read_plan(session_id) if session_id else None,
        "reconcile": reconcile_workspace(session_id),
        "hardware": hw,
        "mode_budgets": MODE_BUDGET_PCT,
        "worker_estimates": estimates,
    }


@app.get("/api/file")
def get_file(session_id: str = "", path: str = ""):
    target = safe_session_file_path(session_id, path, must_exist=True)
    try:
        with open(target, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise HTTPException(status_code=500, detail="Unable to read file")
    truncated = len(raw) > MAX_FILE_BYTES
    raw = raw[:MAX_FILE_BYTES]
    content = raw.decode("utf-8", errors="replace")
    lossy = content.encode("utf-8") != raw
    return {"session_id": session_id, "path": path, "content": content, "truncated": truncated, "lossy": lossy}


@app.post("/api/file")
async def save_file(request: Request):
    body = await read_json_object(request)
    sid = body.get("session_id")
    rel = body.get("path")
    content = body.get("content")
    if not isinstance(sid, str) or not isinstance(rel, str) or not isinstance(content, str):
        raise HTTPException(status_code=400, detail="session_id, path, and content must be strings")
    rel = rel.lstrip("/")
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File too large")
    target = safe_session_file_path(sid, rel, must_exist=False)

    def _write():
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)

    await asyncio.to_thread(_write)
    return {"message": f"Saved {rel}", "session_id": sid, "path": rel}


@app.get("/api/sessions")
def get_sessions_api(session_id: str = ""):
    sessions = list_disk_sessions()
    if session_id:
        # The UI polls this for one session's workers, so leave the chat history out.
        sessions = [{k: v for k, v in s.items() if k != "messages"} for s in sessions if s["id"] == session_id]
    return {"sessions": sessions, "can_sync": is_private_vault()}


@app.post("/api/sessions")
async def save_session_api(request: Request):
    body = await read_json_object(request)
    if wk.ACTIVE_RUN is not None and wk.ACTIVE_RUN.session_id == body.get("id"):
        body.pop("messages", None)  # the run saves this chat itself, and a page may be behind it
    rec = await asyncio.to_thread(save_disk_session, body)
    return {"session": rec}


@app.post("/api/plan")
async def plan_api(request: Request):
    body = await read_json_object(request)
    sid = body.get("session_id")
    action = body.get("action")
    if not isinstance(sid, str) or not isinstance(action, str):
        raise HTTPException(status_code=400, detail="session_id and action are required")
    res = await asyncio.to_thread(resolve_plan, sid, action, body.get("steps"), body.get("reason"))
    return res


@app.post("/api/sessions/title")
async def title_session_api(request: Request):
    body = await read_json_object(request)
    sid = body.get("session_id", "")
    prompt = str(body.get("prompt", "")).strip()
    model_id = body.get("model", DEFAULT_LIGHT_MODEL)
    title = await generate_session_title(sid, prompt, model_id)
    return {"session_id": sid, "title": title}


@app.post("/api/sessions/delete")
async def delete_session_api(request: Request):
    body = await read_json_object(request)
    sid = body.get("id")
    res = await asyncio.to_thread(wk.delete_session_and_resources, sid)
    if await asyncio.to_thread(is_private_vault):
        try:
            await asyncio.to_thread(sync_private_vault, f"delete session {sid}")
            res["synced"] = True
        except Exception:
            res["synced"] = False
    return res


@app.post("/api/sessions/stop_all")
async def stop_all_session_api(request: Request):
    body = await read_json_object(request)
    sid = body.get("session_id")
    return await asyncio.to_thread(wk.stop_all_for_session, sid)


@app.post("/api/sessions/sync")
async def sync_sessions_api(request: Request):
    body = await read_json_object(request)
    reason = str(body.get("reason", "update sessions"))
    return await asyncio.to_thread(sync_private_vault, reason)


@app.get("/api/board")
def get_board(session_id: str = ""):
    text = read_board_text(session_id)
    return {"content": text, "lines": len(text.splitlines())}


@app.post("/api/board")
async def post_board_api(request: Request):
    body = await read_json_object(request)
    msg = body.get("message")
    sender = body.get("sender", "kayne")
    sid = str(body.get("session_id", ""))
    if not isinstance(msg, str) or not isinstance(sender, str):
        raise HTTPException(status_code=400, detail="message and sender must be strings")
    entry = await asyncio.to_thread(append_board_entry, sender[:32] or "kayne", msg, sid)
    return {"message": "Posted to board", "entry": entry, "content": read_board_text(sid)}


@app.post("/api/board/compact")
async def compact_board_api(request: Request):
    body = await read_json_object(request)
    model_id = body.get("model", DEFAULT_LIGHT_MODEL)
    sid = str(body.get("session_id", ""))
    model = resolve_model(model_id)
    before = read_board_text(sid)
    compacted = await asyncio.to_thread(compact_board_sync, model, sid)
    return {"message": "Board unchanged" if compacted == before else "Board compacted", "content": compacted, "lines": len(compacted.splitlines())}


@app.post("/api/chat/intake")
async def intake_questions_api(request: Request):
    body = await read_json_object(request)
    return await generate_intake_questions(body)


@app.post("/api/chat/compact")
async def compact_chat_api(request: Request):
    body = await read_json_object(request)
    return await compact_chat_messages(body)


@app.post("/api/chat")
async def chat_stream(request: Request):
    body = await read_json_object(request)
    return await start_run(body)


@app.get("/api/chat/stream")
async def attach_chat_stream(session_id: str = ""):
    return await attach_run(session_id)


@app.get("/api/diff")
def get_diff(worker: str = ""):
    if not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    branch = f"worker/{worker}"
    if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        raise HTTPException(status_code=404, detail=f"Branch {branch} not found")
    diff = run_git("diff", "--no-color", f"main...{branch}").stdout[:MAX_FILE_BYTES]
    log = run_git("log", "--oneline", f"main..{branch}").stdout[:MAX_FILE_BYTES]
    return {"worker": worker, "branch": branch, "log": log, "diff": diff}


@app.post("/api/workers/spawn")
async def spawn_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    mode = body.get("mode", "light")
    model = body.get("model", "")
    task = body.get("task", "")
    sid = str(body.get("session_id", ""))
    if not isinstance(task, str):
        raise HTTPException(status_code=400, detail="task must be a string")
    start_args = (worker, mode, model, task)
    start_kwargs = {"session_id": sid}
    if body.get("output_files") is not None:
        start_kwargs["output_files"] = body.get("output_files")
    return await asyncio.to_thread(wk.start_worker_session, *start_args, **start_kwargs)


@app.post("/api/workers/stop")
async def stop_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    if not await asyncio.to_thread(wk.stop_worker, worker):
        raise HTTPException(status_code=404, detail=f"No live session for '{worker}'")
    return {"message": f"Stopped worker '{worker}'"}


@app.post("/api/cleanup")
async def cleanup_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    force = body.get("force", False)
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    if not isinstance(force, bool):
        raise HTTPException(status_code=400, detail="force must be a boolean")

    wt_path = os.path.join(REPO_ROOT, ".worktrees", worker)
    if not force and os.path.isdir(wt_path):
        st = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", wt_path, "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if st.stdout.strip():
            raise HTTPException(status_code=409, detail="Worktree has uncommitted changes (pass force=true to discard)")

    with wk.SESSIONS_LOCK:
        session = wk.SESSIONS.get(worker)
    if session is not None and session.status in ("running", "waiting", "queued"):
        await asyncio.to_thread(wk.stop_worker, worker)

    cmd = [os.path.join(FRAMEWORK_ROOT, "swarm", "cleanup.sh"), worker]
    if force:
        cmd.append("--force")
    clean_env = os.environ.copy()
    clean_env["FACTORY_WORKSPACE"] = REPO_ROOT
    res = await asyncio.to_thread(
        subprocess.run, cmd, cwd=REPO_ROOT, env=clean_env, capture_output=True, text=True, check=False, timeout=30
    )
    if res.returncode != 0:
        raise HTTPException(status_code=409, detail=res.stderr.strip() or res.stdout.strip())
    run_git("branch", "-d", f"worker/{worker}")
    with wk.SESSIONS_LOCK:
        wk.SESSIONS.pop(worker, None)
    if session is not None and session.session_id:
        wk.cleanup_worker_control(session.session_id, worker)
    return {"message": res.stdout.strip()}


@app.post("/api/merge")
async def merge_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    sid = str(body.get("session_id", ""))
    code, payload = await asyncio.to_thread(wk.merge_worker_branch, worker, sid, False)
    if code != 200:
        raise HTTPException(status_code=code, detail=payload.get("error", "Merge failed"))
    return payload


@app.websocket("/ws/terminal/{worker}")
async def ws_terminal(websocket: WebSocket, worker: str):
    host = (websocket.headers.get("host") or "").strip().lower()
    origin = (websocket.headers.get("origin") or "").strip().lower()
    token = websocket.query_params.get("token", "")
    if (
        host not in app.state.allowed_hosts
        or (origin and origin not in app.state.allowed_origins)
        or not tokens_match(token, app.state.csrf_token)
        or not WORKER_RE.match(worker)
    ):
        await websocket.close(code=1008)
        return

    with wk.SESSIONS_LOCK:
        session = wk.SESSIONS.get(worker)
    if session is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    snapshot, queue = session.subscribe(loop)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    if snapshot:
        await websocket.send_text(json.dumps({"type": "output", "data": decoder.decode(snapshot)}))

    async def pump_out():
        while True:
            chunk = await queue.get()
            if chunk is None:
                await websocket.send_text(json.dumps({"type": "exit", "code": session.exit_code}))
                break
            await websocket.send_text(json.dumps({"type": "output", "data": decoder.decode(chunk)}))

    out_task = asyncio.create_task(pump_out())
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "input" and isinstance(msg.get("data"), str):
                session.write(msg["data"])
            elif mtype == "resize":
                try:
                    cols = int(msg.get("cols", 100))
                    rows = int(msg.get("rows", 30))
                except (TypeError, ValueError):
                    continue
                session.resize(cols, rows)
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        out_task.cancel()
        session.unsubscribe(loop, queue)


def main():
    parser = argparse.ArgumentParser(description="Kayne's Factory command center")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    app.state.allowed_hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    app.state.allowed_origins = {f"http://127.0.0.1:{args.port}", f"http://localhost:{args.port}"}
    print(f"Kayne's Factory Command Center running at http://127.0.0.1:{args.port}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
