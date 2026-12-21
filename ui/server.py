#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "fastapi>=0.115.0",
#   "uvicorn[standard]>=0.32.0",
#   "httpx>=0.27.0",
# ]
# ///
"""Local-only command center server for Kayne's Factory (FastAPI + PTY + Ollama)."""

import argparse
import asyncio
import fcntl
import hmac
import json
import os
import pty
import re
import secrets
import signal
import struct
import subprocess
import termios
import threading
import time
from collections import deque
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
UI_DIR = os.path.join(REPO_ROOT, "ui")
ALLOWED_ROOMS = ("ideas", "research", "experiments", "projects")
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
FORBIDDEN_FILE_RE = re.compile(
    r"(^|/)\.env(\.|$)|\.pem$|\.key$|\.p12$|\.p8$|(^|/)id_(rsa|ed25519)",
    re.IGNORECASE,
)
MAX_FILE_BYTES = 512 * 1024
OLLAMA_URL = "http://127.0.0.1:11434"


def run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", REPO_ROOT, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def list_room_files(room: str) -> list[str]:
    room_dir = os.path.join(REPO_ROOT, room)
    if not os.path.isdir(room_dir):
        return []
    room_real = os.path.realpath(room_dir)
    files: list[str] = []
    for root, dirs, filenames in os.walk(room_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            full = os.path.join(root, name)
            if os.path.islink(full):
                continue
            real = os.path.realpath(full)
            if not real.startswith(room_real + os.sep) or not os.path.isfile(real):
                continue
            files.append(os.path.relpath(full, room_dir).replace(os.sep, "/"))
    return files


def load_models() -> list[dict[str, str]]:
    cfg_path = os.path.join(REPO_ROOT, "opencode.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        ollama_models = cfg.get("provider", {}).get("ollama", {}).get("models", {})
        return [
            {"id": f"ollama/{mid}", "ollama_name": mid, "name": meta.get("name", mid)}
            for mid, meta in ollama_models.items()
        ]
    except Exception:
        return []


def read_tasks() -> str:
    tasks_path = os.path.join(REPO_ROOT, "swarm", "TASKS.md")
    try:
        with open(tasks_path, "rb") as f:
            return f.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


def safe_room_path(room: str, rel: str, must_exist: bool = True) -> str:
    if room not in ALLOWED_ROOMS or not rel or "\x00" in rel:
        raise HTTPException(status_code=400, detail="Invalid room or path")
    if FORBIDDEN_FILE_RE.search(rel):
        raise HTTPException(status_code=403, detail="Forbidden filename in public repo")
    room_real = os.path.realpath(os.path.join(REPO_ROOT, room))
    target_real = os.path.realpath(os.path.join(room_real, rel))
    if not target_real.startswith(room_real + os.sep):
        raise HTTPException(status_code=403, detail="Path escapes room")
    if must_exist and not os.path.isfile(target_real):
        raise HTTPException(status_code=404, detail="File not found")
    return target_real


class WorkerSession:
    """Manages one sandboxed PTY worker process and its live terminal buffer."""

    def __init__(self, name: str, mode: str, model: str, pid: int, fd: int):
        self.name = name
        self.mode = mode
        self.model = model
        self.pid = pid
        self.fd = fd
        self.started_at = time.time()
        self.status = "running"
        self.exit_code: int | None = None
        self.last_line = "Starting sandboxed worker..."
        self.buffer: deque[bytes] = deque(maxlen=256)
        self.subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[bytes | None]]] = set()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _read_loop(self) -> None:
        try:
            while True:
                data = os.read(self.fd, 4096)
                if not data:
                    break
                text = ANSI_RE.sub("", data.decode("utf-8", errors="replace"))
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                with self._lock:
                    self.buffer.append(data)
                    if lines:
                        self.last_line = lines[-1][:140]
                    subs = list(self.subscribers)
                for loop, q in subs:
                    loop.call_soon_threadsafe(q.put_nowait, data)
        except OSError:
            pass
        finally:
            try:
                _, st = os.waitpid(self.pid, 0)
                self.exit_code = os.waitstatus_to_exitcode(st)
            except ChildProcessError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            with self._lock:
                self.status = "exited"
                subs = list(self.subscribers)
            for loop, q in subs:
                loop.call_soon_threadsafe(q.put_nowait, None)

    def write(self, data: str) -> None:
        if self.status != "running":
            return
        try:
            os.write(self.fd, data.encode("utf-8"))
        except OSError:
            pass

    def resize(self, cols: int, rows: int) -> None:
        if self.status != "running":
            return
        cols = max(20, min(cols, 400))
        rows = max(5, min(rows, 200))
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def stop(self) -> None:
        if self.status != "running":
            return
        try:
            os.killpg(self.pid, signal.SIGTERM)
        except OSError:
            try:
                os.kill(self.pid, signal.SIGTERM)
            except OSError:
                pass

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> tuple[bytes, asyncio.Queue[bytes | None]]:
        q: asyncio.Queue[bytes | None] = asyncio.Queue()
        with self._lock:
            snapshot = b"".join(self.buffer)
            if self.status == "running":
                self.subscribers.add((loop, q))
            else:
                q.put_nowait(None)
        return snapshot, q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue[bytes | None]) -> None:
        with self._lock:
            self.subscribers.discard((loop, q))

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "mode": self.mode,
                "model": self.model,
                "status": self.status,
                "exit_code": self.exit_code,
                "elapsed_sec": int(time.time() - self.started_at),
                "last_line": self.last_line,
            }


SESSIONS: dict[str, WorkerSession] = {}
SESSIONS_LOCK = threading.Lock()


def list_workers() -> list[dict[str, Any]]:
    res = run_git("for-each-ref", "--format=%(refname:short)|%(objectname:short)|%(subject)", "refs/heads/worker")
    workers: list[dict[str, Any]] = []
    with SESSIONS_LOCK:
        live = {k: v.to_dict() for k, v in SESSIONS.items()}

    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 2)
        branch = parts[0]
        if not branch.startswith("worker/"):
            continue
        name = branch[len("worker/"):]
        if not WORKER_RE.match(name):
            continue
        wt_path = os.path.join(REPO_ROOT, ".worktrees", name)
        active = os.path.isdir(wt_path)
        dirty = False
        changed_files = 0
        if active:
            st = subprocess.run(["git", "-C", wt_path, "status", "--porcelain"], capture_output=True, text=True, check=False)
            if st.returncode == 0:
                lines = [l for l in st.stdout.splitlines() if l.strip()]
                dirty = bool(lines)
                changed_files = len(lines)
        workers.append({
            "name": name,
            "branch": branch,
            "commit": parts[1] if len(parts) > 1 else "",
            "subject": parts[2] if len(parts) > 2 else "",
            "active_worktree": active,
            "dirty": dirty,
            "changed_files": changed_files,
            "session": live.get(name),
        })
    return workers


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.state.allowed_hosts = set()
app.state.allowed_origins = set()
app.state.csrf_token = secrets.token_urlsafe(32)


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
        if not hmac.compare_digest(token, app.state.csrf_token):
            return JSONResponse({"error": "Missing or invalid studio token"}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/", response_class=HTMLResponse)
def get_index():
    index_path = os.path.join(UI_DIR, "index.html")
    with open(index_path, encoding="utf-8") as f:
        html = f.read().replace("__FACTORY_TOKEN__", app.state.csrf_token)
    return HTMLResponse(html)


@app.get("/api/state")
def get_state():
    with SESSIONS_LOCK:
        live = [s.to_dict() for s in SESSIONS.values()]
    return {
        "repo": os.path.basename(REPO_ROOT),
        "rooms": {r: list_room_files(r) for r in ALLOWED_ROOMS},
        "workers": list_workers(),
        "live_sessions": live,
        "tasks": read_tasks(),
        "models": load_models(),
    }


@app.get("/api/file")
def get_file(room: str = "", path: str = ""):
    target = safe_room_path(room, path, must_exist=True)
    try:
        with open(target, "rb") as f:
            content = f.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
    except OSError:
        raise HTTPException(status_code=500, detail="Unable to read file")
    return {"room": room, "path": path, "content": content}


@app.post("/api/file")
async def save_file(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    room = str(body.get("room", ""))
    rel = str(body.get("path", "")).lstrip("/")
    content = str(body.get("content", ""))
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File too large")
    target = safe_room_path(room, rel, must_exist=False)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        f.write(content)
    return {"message": f"Saved {room}/{rel}", "room": room, "path": rel}


@app.get("/api/diff")
def get_diff(worker: str = ""):
    if not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    branch = f"worker/{worker}"
    if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        raise HTTPException(status_code=404, detail=f"Branch {branch} not found")
    diff = run_git("diff", "--no-color", f"main..{branch}").stdout[:MAX_FILE_BYTES]
    log = run_git("log", "--oneline", f"main..{branch}").stdout[:MAX_FILE_BYTES]
    return {"worker": worker, "branch": branch, "log": log, "diff": diff}


@app.post("/api/workers/spawn")
async def spawn_worker(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    worker = str(body.get("worker", ""))
    mode = str(body.get("mode", "light"))
    model = str(body.get("model", ""))
    if not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    if mode not in ("light", "overnight"):
        raise HTTPException(status_code=400, detail="Mode must be light or overnight")

    valid_models = {m["id"] for m in load_models()}
    if not model:
        model = (
            "ollama/huihui_ai/qwen3.5-abliterated:9b"
            if mode == "light"
            else "ollama/huihui_ai/qwen3-coder-abliterated:30b"
        )
    elif model not in valid_models:
        raise HTTPException(status_code=400, detail="Unknown model")

    with SESSIONS_LOCK:
        existing = SESSIONS.get(worker)
        if existing and existing.status == "running":
            return {"message": f"Worker '{worker}' is already running", "session": existing.to_dict()}

    spawn_script = os.path.join(REPO_ROOT, "swarm", "spawn.sh")
    argv = [spawn_script, worker, "--native", "--mode", mode, "--model", model]

    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(REPO_ROOT)
        os.execv(spawn_script, argv)
    else:
        session = WorkerSession(worker, mode, model, pid, fd)
        with SESSIONS_LOCK:
            SESSIONS[worker] = session
        return {"message": f"Spawned sandboxed worker '{worker}'", "session": session.to_dict()}


@app.post("/api/workers/stop")
async def stop_worker(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    worker = str(body.get("worker", ""))
    if not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    with SESSIONS_LOCK:
        session = SESSIONS.get(worker)
    if not session:
        raise HTTPException(status_code=404, detail=f"No live session for '{worker}'")
    session.stop()
    return {"message": f"Stopped worker '{worker}'"}


@app.post("/api/cleanup")
async def cleanup_worker(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    worker = str(body.get("worker", ""))
    force = bool(body.get("force", False))
    if not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    with SESSIONS_LOCK:
        session = SESSIONS.pop(worker, None)
    if session and session.status == "running":
        session.stop()
    cmd = [os.path.join(REPO_ROOT, "swarm", "cleanup.sh"), worker]
    if force:
        cmd.append("--force")
    res = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise HTTPException(status_code=409, detail=res.stderr.strip() or res.stdout.strip())
    return {"message": res.stdout.strip()}


@app.post("/api/merge")
async def merge_worker(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    worker = str(body.get("worker", ""))
    if not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    branch = f"worker/{worker}"
    if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        raise HTTPException(status_code=404, detail=f"Branch {branch} not found")
    cur = run_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if cur != "main":
        raise HTTPException(status_code=409, detail=f"Checkout main first (currently on {cur})")
    if run_git("status", "--porcelain").stdout.strip():
        raise HTTPException(status_code=409, detail="Main working tree has uncommitted changes")
    res = run_git("merge", "--no-edit", branch)
    if res.returncode != 0:
        if run_git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
            run_git("merge", "--abort")
        raise HTTPException(status_code=409, detail=res.stderr.strip() or res.stdout.strip())
    return {"message": f"Merged {branch} into main"}


@app.post("/api/chat")
async def chat_stream(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    model_id = str(body.get("model", "ollama/huihui_ai/qwen3.5-abliterated:9b"))
    models = {m["id"]: m["ollama_name"] for m in load_models()}
    if model_id not in models:
        raise HTTPException(status_code=400, detail="Unknown local model")
    ollama_model = models[model_id]

    messages = body.get("messages", [])
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list")

    system_parts = [
        "You are an assistant inside Kayne's Factory, a local-first workspace with rooms: ideas/, research/, experiments/, and projects/. Be concise, direct, and practical."
    ]
    ctx = body.get("context")
    if isinstance(ctx, dict) and ctx.get("room") and ctx.get("path"):
        target = safe_room_path(str(ctx["room"]), str(ctx["path"]), must_exist=True)
        with open(target, "rb") as f:
            file_text = f.read(32 * 1024).decode("utf-8", errors="replace")
        system_parts.append(f"Active workspace file ({ctx['room']}/{ctx['path']}):\n\n{file_text}")

    payload = {
        "model": ollama_model,
        "messages": [{"role": "system", "content": "\n\n".join(system_parts)}, *messages],
        "stream": True,
    }

    async def gen():
        try:
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as resp:
                    if resp.status_code != 200:
                        err = await resp.aread()
                        yield json.dumps({"error": f"Ollama error ({resp.status_code}): {err.decode('utf-8', 'replace')}"}) + "\n"
                        return
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        yield line + "\n"
        except httpx.HTTPError as exc:
            yield json.dumps({"error": f"Cannot reach local Ollama at {OLLAMA_URL}: {exc}"}) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.websocket("/ws/terminal/{worker}")
async def ws_terminal(websocket: WebSocket, worker: str):
    host = (websocket.headers.get("host") or "").strip().lower()
    origin = (websocket.headers.get("origin") or "").strip().lower()
    token = websocket.query_params.get("token", "")
    if (
        host not in app.state.allowed_hosts
        or (origin and origin not in app.state.allowed_origins)
        or not hmac.compare_digest(token, app.state.csrf_token)
        or not WORKER_RE.match(worker)
    ):
        await websocket.close(code=1008)
        return

    with SESSIONS_LOCK:
        session = SESSIONS.get(worker)
    if not session:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    snapshot, queue = session.subscribe(loop)
    if snapshot:
        await websocket.send_text(json.dumps({"type": "output", "data": snapshot.decode("utf-8", errors="replace")}))

    async def pump_out():
        while True:
            chunk = await queue.get()
            if chunk is None:
                await websocket.send_text(json.dumps({"type": "exit", "code": session.exit_code}))
                break
            await websocket.send_text(json.dumps({"type": "output", "data": chunk.decode("utf-8", errors="replace")}))

    out_task = asyncio.create_task(pump_out())
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype == "input":
                session.write(str(msg.get("data", "")))
            elif mtype == "resize":
                session.resize(int(msg.get("cols", 100)), int(msg.get("rows", 30)))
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
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
