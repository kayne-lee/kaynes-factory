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
from contextlib import asynccontextmanager
import datetime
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

FRAMEWORK_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.realpath(os.environ.get("FACTORY_WORKSPACE") or FRAMEWORK_ROOT)
UI_DIR = os.path.join(FRAMEWORK_ROOT, "ui")
ALLOWED_ROOMS = ("ideas", "research", "experiments", "projects")
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
FORBIDDEN_FILE_RE = re.compile(
    r"(^|/)\.env(\.|$)|\.pem$|\.key$|\.p12$|\.p8$|(^|/)id_(rsa|ed25519)",
    re.IGNORECASE,
)
MAX_FILE_BYTES = 512 * 1024
MAX_CHAT_MESSAGES = 100
MAX_CHAT_BYTES = 128 * 1024
MAX_CONCURRENT_WORKERS = 4
BOARD_MAX_LINES = 80
OLLAMA_URL = "http://127.0.0.1:11434"
BOARD_LOCK = threading.Lock()
SYNC_LOCK = threading.Lock()


def sessions_dir() -> str:
    return os.path.join(REPO_ROOT, "sessions")


def is_private_vault() -> bool:
    if REPO_ROOT == FRAMEWORK_ROOT:
        return False
    rem = run_git("remote", "get-url", "origin")
    if rem.returncode != 0:
        return False
    url = rem.stdout.strip().lower()
    if "kaynes-factory" in url:
        return False
    return True


def list_disk_sessions() -> list[dict[str, Any]]:
    sdir = sessions_dir()
    if not os.path.isdir(sdir):
        return []
    out: list[dict[str, Any]] = []
    for name in sorted(os.listdir(sdir)):
        if not name.endswith(".json"):
            continue
        full = os.path.join(sdir, name)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        try:
            with open(full, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("id"), str):
                out.append(data)
        except Exception:
            continue
    out.sort(key=lambda s: float(s.get("updated_at", 0)), reverse=True)
    return out


SESSION_FILE_LOCK = threading.Lock()


def _heuristic_title(prompt: str) -> str:
    text = re.sub(r"\s+", " ", (prompt or "").strip())
    text = re.sub(
        r"^(you are (the )?(coordinator|an? [^.,:]+)[.,:\s]*|act as [^.,:]+[.,:\s]*|please\s+)",
        "",
        text,
        flags=re.I,
    ).strip()
    words = [w for w in re.split(r"[\s/`*_#]+", text) if w]
    title = " ".join(words[:5]).strip(" .,:;-\"'")
    return (title[:44] if title else "Coordinator")


def record_session_ownership(sid: str, worker: str | None = None, artifacts: list[str] | None = None) -> None:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return
    with SESSION_FILE_LOCK:
        sdir = sessions_dir()
        os.makedirs(sdir, exist_ok=True)
        target = os.path.join(sdir, f"{sid}.json")
        data: dict[str, Any] = {"id": sid, "title": "Coordinator", "updated_at": time.time(), "messages": [], "workers": [], "artifacts": []}
        if os.path.isfile(target) and not os.path.islink(target):
            try:
                with open(target, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception:
                pass
        w_list = [str(w) for w in (data.get("workers") or []) if isinstance(w, str)]
        a_list = [str(a) for a in (data.get("artifacts") or []) if isinstance(a, str)]
        if worker and WORKER_RE.match(worker) and worker not in w_list:
            w_list.append(worker)
        for art in (artifacts or []):
            clean = art.lstrip("/")
            if "/" in clean and clean.split("/", 1)[0] in ALLOWED_ROOMS and clean not in a_list:
                a_list.append(clean)
        data["workers"] = w_list
        data["artifacts"] = a_list
        data["updated_at"] = time.time()
        with open(target, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)


def save_disk_session(session: dict[str, Any]) -> dict[str, Any]:
    sid = session.get("id")
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session id")
    title = str(session.get("title", "Coordinator"))[:80]
    raw_msgs = session.get("messages", [])
    if not isinstance(raw_msgs, list):
        raise HTTPException(status_code=400, detail="messages must be a list")
    clean_msgs = []
    for m in raw_msgs[-60:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            entry: dict[str, Any] = {"role": m["role"], "content": str(m["content"])}
            if isinstance(m.get("updates"), list):
                entry["updates"] = [str(u)[:300] for u in m["updates"][-50:]]
            clean_msgs.append(entry)
    with SESSION_FILE_LOCK:
        sdir = sessions_dir()
        os.makedirs(sdir, exist_ok=True)
        target = os.path.join(sdir, f"{sid}.json")
        existing_workers: list[str] = []
        existing_artifacts: list[str] = []
        existing_completed: list[dict[str, Any]] = []
        if os.path.isfile(target) and not os.path.islink(target):
            try:
                with open(target, encoding="utf-8") as f:
                    prev = json.load(f)
                if isinstance(prev, dict):
                    existing_workers = [str(w) for w in (prev.get("workers") or []) if isinstance(w, str)]
                    existing_artifacts = [str(a) for a in (prev.get("artifacts") or []) if isinstance(a, str)]
                    existing_completed = [c for c in (prev.get("completed_workers") or []) if isinstance(c, dict)]
            except Exception:
                pass
        for w in (session.get("workers") or []):
            if isinstance(w, str) and WORKER_RE.match(w) and w not in existing_workers:
                existing_workers.append(w)
        for a in (session.get("artifacts") or []):
            if isinstance(a, str) and "/" in a and a.split("/", 1)[0] in ALLOWED_ROOMS and a not in existing_artifacts:
                existing_artifacts.append(a)
        record = {
            "id": sid,
            "title": title,
            "updated_at": time.time(),
            "messages": clean_msgs,
            "workers": existing_workers,
            "artifacts": existing_artifacts,
            "completed_workers": existing_completed[-40:],
        }
        with open(target, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)
    return record


def record_completed_worker(sid: str, summary: dict[str, Any]) -> None:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return
    w_name = str(summary.get("name", ""))
    if not WORKER_RE.match(w_name):
        return
    with SESSION_FILE_LOCK:
        sdir = sessions_dir()
        os.makedirs(sdir, exist_ok=True)
        target = os.path.join(sdir, f"{sid}.json")
        data: dict[str, Any] = {
            "id": sid, "title": "Orchestrator", "updated_at": time.time(),
            "messages": [], "workers": [], "artifacts": [], "completed_workers": [],
        }
        if os.path.isfile(target) and not os.path.islink(target):
            try:
                with open(target, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception:
                pass
        w_list = [str(w) for w in (data.get("workers") or []) if isinstance(w, str)]
        if w_name not in w_list:
            w_list.append(w_name)
        completed = [c for c in (data.get("completed_workers") or []) if isinstance(c, dict) and c.get("name") != w_name]
        completed.append(summary)
        data["workers"] = w_list
        data["completed_workers"] = completed[-40:]
        data["updated_at"] = time.time()
        with open(target, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)


def delete_disk_session(sid: str) -> dict[str, Any]:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session id")
    with COORDINATOR_LOCK:
        if ACTIVE_COORDINATOR == sid:
            raise HTTPException(status_code=409, detail="Stop the active Coordinator before deleting this session")

    removed_workers: list[str] = []
    removed_artifacts: list[str] = []
    with SESSION_FILE_LOCK:
        target = os.path.join(sessions_dir(), f"{sid}.json")
        workers: list[str] = []
        artifacts: list[str] = []
        if os.path.isfile(target) and not os.path.islink(target):
            try:
                with open(target, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    workers = [str(w) for w in (data.get("workers") or []) if isinstance(w, str) and WORKER_RE.match(w)]
                    artifacts = [str(a) for a in (data.get("artifacts") or []) if isinstance(a, str)]
            except Exception:
                pass
            os.remove(target)
        sboard = os.path.join(sessions_dir(), f"{sid}.board.md")
        if os.path.isfile(sboard) and not os.path.islink(sboard):
            try:
                os.remove(sboard)
            except OSError:
                pass

        # Check which artifacts are still referenced by any remaining session
        other_artifacts: set[str] = set()
        for other in list_disk_sessions():
            for a in (other.get("artifacts") or []):
                if isinstance(a, str):
                    other_artifacts.add(a)

    for w in workers:
        with SESSIONS_LOCK:
            sess = SESSIONS.get(w)
        if sess is not None:
            with sess._lock:
                sess.session_id = ""
            if sess.status == "running":
                sess.stop(wait_timeout=1.5)
        wt_path = os.path.join(REPO_ROOT, ".worktrees", w)
        if os.path.isdir(wt_path):
            clean_env = os.environ.copy()
            clean_env["FACTORY_WORKSPACE"] = REPO_ROOT
            subprocess.run(
                [os.path.join(FRAMEWORK_ROOT, "swarm", "cleanup.sh"), w, "--force"],
                cwd=REPO_ROOT,
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
        if run_git("show-ref", "--verify", "--quiet", f"refs/heads/worker/{w}").returncode == 0:
            run_git("branch", "-D", f"worker/{w}")
        with SESSIONS_LOCK:
            SESSIONS.pop(w, None)
        removed_workers.append(w)

    for art in artifacts:
        if art in other_artifacts or "/" not in art:
            continue
        room, rel = art.split("/", 1)
        try:
            real_target = safe_room_path(room, rel, must_exist=True)
            os.remove(real_target)
            removed_artifacts.append(art)
        except (HTTPException, OSError):
            pass

    return {"deleted": sid, "removed_workers": removed_workers, "removed_artifacts": removed_artifacts}


def sync_private_vault(reason: str = "update sessions") -> dict[str, Any]:
    if not is_private_vault():
        raise HTTPException(status_code=403, detail="Auto-push disabled for public framework repo (set FACTORY_WORKSPACE to a private repo)")
    with SYNC_LOCK:
        paths = [p for p in ("sessions", "BOARD.md", "ideas", "research", "experiments", "projects") if os.path.exists(os.path.join(REPO_ROOT, p)) or run_git("ls-files", "--", p).stdout.strip()]
        if not paths:
            return {"message": "Nothing to sync", "pushed": False}
        run_git("add", "-A", "--", *paths)
        st = run_git("diff", "--cached", "--name-only")
        if st.stdout.strip():
            safe_reason = re.sub(r"[^a-zA-Z0-9 _.:/-]", "", reason)[:72] or "update sessions"
            cm = run_git("-c", "commit.gpgsign=false", "commit", "-m", f"chore(session): {safe_reason}")
            if cm.returncode != 0:
                raise HTTPException(status_code=409, detail=cm.stderr.strip() or cm.stdout.strip())
        push = run_git("push", "origin", "main", timeout=45)
        if push.returncode != 0:
            raise HTTPException(status_code=502, detail=push.stderr.strip() or push.stdout.strip())
        return {"message": "Synced to private GitHub", "pushed": True}


def board_path(session_id: str = "") -> str:
    if isinstance(session_id, str) and SESSION_ID_RE.match(session_id):
        sdir = sessions_dir()
        os.makedirs(sdir, exist_ok=True)
        return os.path.join(sdir, f"{session_id}.board.md")
    return os.path.join(REPO_ROOT, "BOARD.md")


def read_board_text(session_id: str = "") -> str:
    p = board_path(session_id)
    try:
        with open(p, "rb") as f:
            return f.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


def append_board_entry(sender: str, message: str, session_id: str = "") -> str:
    clean = " ".join(message.strip().splitlines())[:600]
    if not clean:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    ts = datetime.datetime.now().strftime("%H:%M")
    line = f"- [{ts}] **{sender}**: {clean}\n"
    with BOARD_LOCK:
        p = board_path(session_id)
        if not os.path.isfile(p):
            with open(p, "w", encoding="utf-8") as f:
                f.write("# Swarm Message Board\n\n")
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
        text = read_board_text(session_id)
    lines = text.splitlines()
    if len(lines) > BOARD_MAX_LINES:
        compact_board_sync(session_id=session_id)
    return line.strip()


def compact_board_sync(model_name: str = "huihui_ai/qwen3.5-abliterated:9b", session_id: str = "") -> str:
    with BOARD_LOCK:
        text = read_board_text(session_id)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if len(lines) <= 24:
            return text
        older = "\n".join(lines[:-20])
        recent = "\n".join(lines[-20:])
        summary = ""
        try:
            resp = httpx.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": model_name,
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": "Summarize these older swarm board messages into 5-8 crisp bullet points preserving key findings, file paths, and decisions."},
                        {"role": "user", "content": older[:16000]},
                    ],
                    "options": {"num_ctx": 8192},
                },
                timeout=45.0,
            )
            if resp.status_code == 200:
                summary = (resp.json().get("message") or {}).get("content", "").strip()
        except Exception:
            summary = ""
        if not summary:
            summary = f"- Compacted {len(lines) - 20} earlier board entries."
        compacted = f"# Swarm Message Board\n\n## Compacted Summary\n{summary}\n\n## Recent Messages\n{recent}\n"
        with open(board_path(session_id), "w", encoding="utf-8") as f:
            f.write(compacted)
        return compacted

COORDINATOR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "spawn_worker",
            "description": "Spawn a sandboxed OpenCode worker in its own isolated git worktree to execute a research, ideation, or coding task autonomously.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Short lowercase slug matching ^[a-z0-9][a-z0-9_-]{0,31}$ (e.g. scout-health, coder-mvp).",
                    },
                    "task": {
                        "type": "string",
                        "description": "Clear, self-contained task prompt for the worker, including which room file to write its output to.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["light", "overnight"],
                        "description": "light (9B, fast, default) or overnight (30B, max quality).",
                    },
                },
                "required": ["name", "task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workers",
            "description": "Check live status, elapsed seconds, changed file counts, and latest output line of all swarm workers.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_room_file",
            "description": "Read a file from one of the workspace rooms (ideas, research, experiments, projects).",
            "parameters": {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "enum": ["ideas", "research", "experiments", "projects"]},
                    "path": {"type": "string", "description": "Relative file path inside the room."},
                },
                "required": ["room", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_room_file",
            "description": "Write or update a Markdown or text file inside one of the workspace rooms (ideas, research, experiments, projects).",
            "parameters": {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "enum": ["ideas", "research", "experiments", "projects"]},
                    "path": {"type": "string", "description": "Relative file path inside the room (e.g. yc-top-5.md)."},
                    "content": {"type": "string", "description": "Full text content to write."},
                },
                "required": ["room", "path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the live web via DuckDuckGo (free, no API key) and return top titles, URLs, and snippets.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_for_workers",
            "description": "Wait until at least one running worker finishes (or timeout seconds elapse, max 120s), then return updated worker statuses. Use this between waves instead of polling list_workers repeatedly.",
            "parameters": {
                "type": "object",
                "properties": {
                    "timeout_sec": {"type": "integer", "description": "Max seconds to wait (default 90, max 120)."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "merge_worker",
            "description": "Merge a finished worker branch (worker/<name>) into main and remove its worktree so the next wave can read its committed files.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_board",
            "description": "Read the shared swarm message board (BOARD.md) to see updates from workers.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "post_board",
            "description": "Post a coordination update or instruction to the shared swarm message board (BOARD.md).",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        },
    },
]


def run_git(*args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", REPO_ROOT, *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def tokens_match(provided: str, expected: str) -> bool:
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


async def read_json_object(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return body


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
    for base in (REPO_ROOT, FRAMEWORK_ROOT):
        cfg_path = os.path.join(base, "opencode.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                ollama_models = cfg.get("provider", {}).get("ollama", {}).get("models", {})
                return [
                    {"id": f"ollama/{mid}", "ollama_name": mid, "name": meta.get("name", mid)}
                    for mid, meta in ollama_models.items()
                ]
            except Exception:
                continue
    return []


def read_tasks() -> str:
    for rel in ("TASKS.md", os.path.join("swarm", "TASKS.md")):
        tasks_path = os.path.join(REPO_ROOT, rel)
        if os.path.isfile(tasks_path):
            try:
                with open(tasks_path, "rb") as f:
                    return f.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
            except OSError:
                return ""
    return ""


def safe_room_path(room: str, rel: str, must_exist: bool = True) -> str:
    if room not in ALLOWED_ROOMS or not rel or "\x00" in rel:
        raise HTTPException(status_code=400, detail="Invalid room or path")
    rel = rel.lstrip("/")
    if rel.startswith(f"{room}/"):
        rel = rel[len(room) + 1 :]
    if not rel:
        raise HTTPException(status_code=400, detail="Invalid room or path")
    room_real = os.path.realpath(os.path.join(REPO_ROOT, room))
    joined = os.path.join(room_real, rel)
    if os.path.islink(joined):
        raise HTTPException(status_code=403, detail="Symlinks are not allowed")
    target_real = os.path.realpath(joined)
    if not target_real.startswith(room_real + os.sep):
        raise HTTPException(status_code=403, detail="Path escapes room")
    rel_canonical = os.path.relpath(target_real, room_real).replace(os.sep, "/")
    if FORBIDDEN_FILE_RE.search(rel) or FORBIDDEN_FILE_RE.search(rel_canonical):
        raise HTTPException(status_code=403, detail="Forbidden filename in public repo")
    if os.path.isdir(target_real):
        raise HTTPException(status_code=400, detail="Path is a directory")
    if must_exist and not os.path.isfile(target_real):
        raise HTTPException(status_code=404, detail="File not found")
    return target_real


def _format_worker_tool_line(raw_line: str) -> str:
    m = re.match(r"^\[Tool\]\s+([a-z_]+)\((.*?)\)?$", raw_line)
    if not m:
        return raw_line[:160]
    t_name, raw_args = m.group(1), m.group(2)
    args: dict[str, Any] = {}
    try:
        parsed = json.loads(raw_args)
        if isinstance(parsed, dict):
            args = parsed
    except Exception:
        for key in ("path", "command", "query", "url"):
            km = re.search(rf'"{key}"\s*:\s*"([^"]+)', raw_args)
            if km:
                args[key] = km.group(1)
    if t_name == "web_search":
        q = str(args.get("query", "")).strip()
        return f'Searching web: "{q[:80]}"' if q else "Searching the web"
    if t_name == "fetch_url":
        u = str(args.get("url", "")).strip()
        return f"Reading page: {u[:80]}" if u else "Reading webpage"
    if t_name == "write_file":
        return f"Writing {args.get('path', 'file')}"
    if t_name == "read_file":
        return f"Reading {args.get('path', 'file')}"
    if t_name == "list_files":
        return f"Listing files in {args.get('path', '.')}"
    if t_name == "run_shell":
        cmd = str(args.get("command", "")).strip()
        return f"Running command: {cmd[:72]}" if cmd else "Running shell command"
    if t_name == "post_board":
        return "Posted update to Board"
    if t_name == "read_board":
        return "Checked session Board"
    return f"Ran {t_name}"


class WorkerSession:
    """Manages one sandboxed PTY worker process and its live terminal buffer."""

    def __init__(self, name: str, mode: str, model: str, proc: subprocess.Popen[bytes], fd: int, task: str = "", session_id: str = ""):
        self.name = name
        self.mode = mode
        self.model = model
        self.task = task
        self.session_id = session_id
        self.proc = proc
        self.fd = fd
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.status = "running"
        self.exit_code: int | None = None
        self.last_line = "Starting sandboxed worker..."
        self.last_event = "Starting sandboxed worker..."
        self.events: deque[str] = deque(maxlen=60)
        self.reasoning_lines: list[str] = []
        self.output_lines: list[str] = []
        self.recent_lines: deque[str] = deque(maxlen=400)
        self.buffer: deque[bytes] = deque(maxlen=1024)
        self._partial = ""
        self._section = "log"
        self.subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[bytes | None]]] = set()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _ingest_line(self, raw_ln: str) -> None:
        ln = raw_ln.strip()
        if not ln:
            return
        self.recent_lines.append(ln[:240])
        if ln == "[Reasoning]":
            self._section = "reasoning"
            return
        if ln == "[Output]":
            self._section = "output"
            return
        if ln.startswith("[Tool] "):
            self._section = "log"
            ev = _format_worker_tool_line(ln)
            self.events.append(ev)
            self.last_event = ev
            self.last_line = ev
            return
        if ln.startswith("[Result] "):
            self._section = "log"
            if '"error"' in ln:
                ev = f"Tool error: {ln[9:120]}"
                self.events.append(ev)
                self.last_event = ev
                self.last_line = ev
            return
        if ln.startswith("[Checkpointed") or ln.startswith("[Ollama error") or ln.startswith("[Worker "):
            self._section = "log"
            clean = ln.strip("[]")
            self.events.append(clean[:160])
            self.last_event = clean[:140]
            self.last_line = clean[:140]
            return
        if ln.startswith("Launching worker "):
            self.events.append("Launched inside macOS Seatbelt sandbox")
            self.last_event = "Launched inside macOS Seatbelt sandbox"
            self.last_line = self.last_event
            return
        if self._section == "reasoning":
            self.reasoning_lines.append(ln)
            if len(self.reasoning_lines) > 300:
                self.reasoning_lines = self.reasoning_lines[-300:]
            return
        if self._section == "output":
            self.output_lines.append(ln)
            if len(self.output_lines) > 200:
                self.output_lines = self.output_lines[-200:]
            self.last_line = ln[:140]
            return
        self.last_line = ln[:140]

    def _notify_subs(self, payload: bytes | None) -> None:
        with self._lock:
            subs = list(self.subscribers)
        dead: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[bytes | None]]] = []
        for item in subs:
            loop, q = item
            try:
                loop.call_soon_threadsafe(q.put_nowait, payload)
            except RuntimeError:
                dead.append(item)
        if dead:
            with self._lock:
                for item in dead:
                    self.subscribers.discard(item)

    def _read_loop(self) -> None:
        try:
            while True:
                with self._lock:
                    fd = self.fd
                if fd < 0:
                    break
                data = os.read(fd, 4096)
                if not data:
                    break
                text = ANSI_RE.sub("", data.decode("utf-8", errors="replace")).replace("\r\n", "\n").replace("\r", "\n")
                with self._lock:
                    self.buffer.append(data)
                    combined = self._partial + text
                    parts = combined.split("\n")
                    self._partial = parts.pop()
                    for ln in parts:
                        self._ingest_line(ln)
                self._notify_subs(data)
        except OSError:
            pass
        finally:
            code = self.proc.wait()
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass
            completed_rec: dict[str, Any] | None = None
            with self._lock:
                if self._partial:
                    self._ingest_line(self._partial)
                    self._partial = ""
                self.exit_code = code
                self.status = "exited"
                self.finished_at = time.time()
                fd = self.fd
                self.fd = -1
                if self.session_id:
                    completed_rec = {
                        "name": self.name,
                        "mode": self.mode,
                        "status": "finished" if code == 0 else "failed",
                        "exit_code": code,
                        "elapsed_sec": int(self.finished_at - self.started_at),
                        "task": self.task[:400],
                        "summary": "\n".join(self.output_lines)[-1200:] or self.last_event,
                        "events": list(self.events)[-30:],
                        "reasoning": "\n".join(self.reasoning_lines)[-4000:],
                        "files": [],
                        "finished_at": self.finished_at,
                    }
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if completed_rec is not None:
                try:
                    record_completed_worker(self.session_id, completed_rec)
                except Exception:
                    pass
            self._notify_subs(None)
            threading.Thread(target=unload_idle_ollama_models, daemon=True).start()

    def write(self, data: str) -> None:
        with self._lock:
            if self.status != "running" or self.fd < 0:
                return
            fd = self.fd
        try:
            os.write(fd, data.encode("utf-8"))
        except OSError:
            pass

    def resize(self, cols: int, rows: int) -> None:
        cols = max(20, min(cols, 400))
        rows = max(5, min(rows, 200))
        with self._lock:
            if self.status != "running" or self.fd < 0:
                return
            fd = self.fd
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def stop(self, wait_timeout: float = 2.0) -> None:
        with self._lock:
            if self.status != "running":
                return
            pid = self.proc.pid
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                self.proc.terminate()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                try:
                    self.proc.kill()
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
            end_t = self.finished_at or time.time()
            return {
                "name": self.name,
                "session_id": self.session_id,
                "mode": self.mode,
                "model": self.model,
                "task": self.task,
                "status": self.status,
                "exit_code": self.exit_code,
                "elapsed_sec": int(end_t - self.started_at),
                "last_line": self.last_event or self.last_line,
                "last_event": self.last_event,
                "events": list(self.events),
                "final_output": "\n".join(self.output_lines)[-12000:],
                "reasoning": "\n".join(self.reasoning_lines)[-12000:],
                "recent_output": "\n".join(self.recent_lines),
            }


SESSIONS: dict[str, WorkerSession | None] = {}
SESSIONS_LOCK = threading.Lock()
COORDINATOR_LOCK = threading.Lock()
ACTIVE_COORDINATOR: str | None = None
STOP_EVENTS: dict[str, threading.Event] = {}


def unload_idle_ollama_models(force: bool = False) -> list[str]:
    """Unload Ollama models from RAM once no Orchestrator or subagents are running."""
    if not force:
        with COORDINATOR_LOCK:
            if ACTIVE_COORDINATOR is not None:
                return []
        with SESSIONS_LOCK:
            if any(s is not None and s.status == "running" for s in SESSIONS.values()):
                return []
    unloaded: list[str] = []
    try:
        resp = httpx.get(f"{OLLAMA_URL}/api/ps", timeout=3.0)
        if resp.status_code != 200:
            return []
        models = resp.json().get("models") or []
        for m in models:
            name = m.get("name") or m.get("model")
            if not isinstance(name, str) or not name:
                continue
            r = httpx.post(f"{OLLAMA_URL}/api/generate", json={"model": name, "keep_alive": 0}, timeout=5.0)
            if r.status_code == 200:
                unloaded.append(name)
    except Exception:
        pass
    return unloaded


def list_workers() -> list[dict[str, Any]]:
    res = run_git("for-each-ref", "--format=%(refname:short)|%(objectname:short)|%(subject)", "refs/heads/worker")
    workers: list[dict[str, Any]] = []
    with SESSIONS_LOCK:
        live = {k: v.to_dict() for k, v in SESSIONS.items() if v is not None}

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
            st = subprocess.run(["git", "-C", wt_path, "status", "--porcelain"], capture_output=True, text=True, check=False, timeout=10)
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        yield
    finally:
        with SESSIONS_LOCK:
            active = [s for s in SESSIONS.values() if s is not None]
            SESSIONS.clear()
        for sess in active:
            sess.stop(wait_timeout=1.5)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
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
        if not tokens_match(token, app.state.csrf_token):
            return JSONResponse({"error": "Missing or invalid studio token"}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
        "font-src 'self' https://fonts.gstatic.com; "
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
def get_state():
    with SESSIONS_LOCK:
        live = [s.to_dict() for s in SESSIONS.values() if s is not None]
    with COORDINATOR_LOCK:
        active_coord = ACTIVE_COORDINATOR
    return {
        "repo": os.path.basename(REPO_ROOT),
        "rooms": {r: list_room_files(r) for r in ALLOWED_ROOMS},
        "workers": list_workers(),
        "live_sessions": live,
        "active_coordinator": active_coord,
        "tasks": read_tasks(),
        "models": load_models(),
    }


@app.get("/api/file")
def get_file(room: str = "", path: str = ""):
    target = safe_room_path(room, path, must_exist=True)
    try:
        with open(target, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise HTTPException(status_code=500, detail="Unable to read file")
    truncated = len(raw) > MAX_FILE_BYTES
    content = raw[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    return {"room": room, "path": path, "content": content, "truncated": truncated}


@app.post("/api/file")
async def save_file(request: Request):
    body = await read_json_object(request)
    room = body.get("room")
    rel = body.get("path")
    content = body.get("content")
    if not isinstance(room, str) or not isinstance(rel, str) or not isinstance(content, str):
        raise HTTPException(status_code=400, detail="room, path, and content must be strings")
    rel = rel.lstrip("/")
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File too large")
    target = safe_room_path(room, rel, must_exist=False)

    def _write():
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)

    await asyncio.to_thread(_write)
    sid = body.get("session_id")
    if isinstance(sid, str) and SESSION_ID_RE.match(sid):
        await asyncio.to_thread(record_session_ownership, sid, None, [f"{room}/{rel}"])
    return {"message": f"Saved {room}/{rel}", "room": room, "path": rel}


@app.get("/api/sessions")
def get_sessions_api():
    return {"sessions": list_disk_sessions(), "can_sync": is_private_vault()}


@app.post("/api/sessions")
async def save_session_api(request: Request):
    body = await read_json_object(request)
    rec = await asyncio.to_thread(save_disk_session, body)
    return {"session": rec}


@app.post("/api/sessions/title")
async def title_session_api(request: Request):
    body = await read_json_object(request)
    sid = body.get("session_id", "")
    prompt = str(body.get("prompt", "")).strip()
    model_id = body.get("model", "ollama/huihui_ai/qwen3.5-abliterated:9b")
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session id")
    title = _heuristic_title(prompt)
    models = {m["id"]: m["ollama_name"] for m in load_models()}
    ollama_model = models.get(model_id, "huihui_ai/qwen3.5-abliterated:9b")
    if prompt:
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    f"{OLLAMA_URL}/api/chat",
                    json={
                        "model": ollama_model,
                        "stream": False,
                        "think": False,
                        "messages": [
                            {
                                "role": "system",
                                "content": "Generate a concise 3 to 5 word title summarizing the user's goal. Return ONLY the title with no quotes, no markdown, and no trailing punctuation.",
                            },
                            {"role": "user", "content": prompt[:1200]},
                        ],
                        "options": {"num_ctx": 2048, "num_predict": 24},
                    },
                )
                if resp.status_code == 200:
                    raw_t = ((resp.json().get("message") or {}).get("content") or "").strip()
                    first_line = raw_t.splitlines()[0] if raw_t else ""
                    cleaned = re.sub(r"^[\"'`*#:\-\s]+|[\"'`*#.,:;!\s]+$", "", first_line).strip()
                    if 2 <= len(cleaned) <= 48:
                        title = cleaned
        except Exception:
            pass

    def _update_title() -> None:
        with SESSION_FILE_LOCK:
            target = os.path.join(sessions_dir(), f"{sid}.json")
            if os.path.isfile(target) and not os.path.islink(target):
                try:
                    with open(target, encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        data["title"] = title
                        with open(target, "w", encoding="utf-8") as f:
                            json.dump(data, f, indent=2)
                except Exception:
                    pass

    await asyncio.to_thread(_update_title)
    return {"session_id": sid, "title": title}


@app.post("/api/sessions/delete")
async def delete_session_api(request: Request):
    body = await read_json_object(request)
    sid = body.get("id")
    res = await asyncio.to_thread(delete_disk_session, sid)
    if is_private_vault():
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
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session_id")

    with COORDINATOR_LOCK:
        ev = STOP_EVENTS.get(sid)
        if ev is not None:
            ev.set()

    owned_names: set[str] = set()
    target = os.path.join(sessions_dir(), f"{sid}.json")
    if os.path.isfile(target) and not os.path.islink(target):
        try:
            with open(target, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                owned_names.update(str(w) for w in (data.get("workers") or []) if isinstance(w, str))
        except Exception:
            pass

    to_stop: list[WorkerSession] = []
    with SESSIONS_LOCK:
        for w_name, sess in SESSIONS.items():
            if sess is not None and sess.status == "running" and (sess.session_id == sid or w_name in owned_names):
                to_stop.append(sess)

    stopped: list[str] = []
    for sess in to_stop:
        await asyncio.to_thread(sess.stop, 1.5)
        stopped.append(sess.name)

    unloaded = await asyncio.to_thread(unload_idle_ollama_models, True)
    msg = f"Stopped Orchestrator and {len(stopped)} subagent(s)" if stopped else "Stopped Orchestrator"
    if unloaded:
        msg += " (unloaded Ollama memory)"
    return {"session_id": sid, "stopped_workers": stopped, "unloaded_models": unloaded, "message": msg}


@app.post("/api/sessions/sync")
async def sync_sessions_api(request: Request):
    body = await read_json_object(request)
    reason = str(body.get("reason", "update sessions"))
    res = await asyncio.to_thread(sync_private_vault, reason)
    return res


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
    model_id = body.get("model", "ollama/huihui_ai/qwen3.5-abliterated:9b")
    sid = str(body.get("session_id", ""))
    models = {m["id"]: m["ollama_name"] for m in load_models()}
    ollama_model = models.get(model_id, "huihui_ai/qwen3.5-abliterated:9b")
    compacted = await asyncio.to_thread(compact_board_sync, ollama_model, sid)
    return {"message": "Board compacted", "content": compacted, "lines": len(compacted.splitlines())}


@app.post("/api/chat/compact")
async def compact_chat_api(request: Request):
    body = await read_json_object(request)
    model_id = body.get("model", "ollama/huihui_ai/qwen3.5-abliterated:9b")
    models = {m["id"]: m["ollama_name"] for m in load_models()}
    if not isinstance(model_id, str) or model_id not in models:
        raise HTTPException(status_code=400, detail="Unknown local model")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or len(raw_messages) < 3:
        raise HTTPException(status_code=400, detail="Need at least 3 messages to compact")
    keep_recent = raw_messages[-4:]
    older = raw_messages[:-4] if len(raw_messages) > 4 else raw_messages[:-1]
    transcript = "\n\n".join(
        f"{m.get('role', 'user')}: {str(m.get('content', ''))[:3000]}"
        for m in older
        if isinstance(m, dict)
    )
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": models[model_id],
                    "stream": False,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Compact this chat session into a concise Markdown summary capturing the user's goal, decisions made, files created, and current swarm status so the conversation can continue seamlessly.",
                        },
                        {"role": "user", "content": transcript[:24000]},
                    ],
                    "options": {"num_ctx": 8192},
                },
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Ollama error ({resp.status_code})")
            summary = (resp.json().get("message") or {}).get("content", "").strip()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach Ollama: {exc}")
    compacted_messages = [
        {"role": "assistant", "content": f"### Session Summary (Compacted)\n\n{summary}"},
        *[{"role": m["role"], "content": str(m["content"])} for m in keep_recent if isinstance(m, dict) and m.get("role") in ("user", "assistant")],
    ]
    return {"message": f"Compacted {len(raw_messages)} messages to {len(compacted_messages)}", "messages": compacted_messages}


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


def start_worker_session(worker: str, mode: str = "light", model: str = "", task: str = "", session_id: str = "") -> dict[str, Any]:
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    if not isinstance(mode, str) or mode not in ("light", "overnight"):
        raise HTTPException(status_code=400, detail="Mode must be light or overnight")
    if not isinstance(model, str):
        raise HTTPException(status_code=400, detail="Invalid model")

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
        if existing is not None and existing.status == "running":
            return {"message": f"Worker '{worker}' is already running", "session": existing.to_dict()}
        if worker in SESSIONS and existing is None:
            raise HTTPException(status_code=409, detail=f"Worker '{worker}' is already starting")
        running_count = sum(1 for s in SESSIONS.values() if s is not None and s.status == "running")
        if running_count >= MAX_CONCURRENT_WORKERS:
            raise HTTPException(
                status_code=429,
                detail=f"Max concurrent workers ({MAX_CONCURRENT_WORKERS}) reached; wait for one to finish or stop one first",
            )
        SESSIONS[worker] = None  # Reserve slot to prevent concurrent spawn TOCTOU

    spawn_script = os.path.join(FRAMEWORK_ROOT, "swarm", "spawn.sh")
    argv = [spawn_script, worker, "--native", "--mode", mode, "--model", model]
    if task:
        argv.extend(["--task", task])

    spawn_env = os.environ.copy()
    spawn_env["FACTORY_WORKSPACE"] = REPO_ROOT
    if session_id and SESSION_ID_RE.match(session_id):
        spawn_env["FACTORY_SESSION_ID"] = session_id

    master_fd = -1
    slave_fd = -1
    try:
        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            argv,
            cwd=REPO_ROOT,
            env=spawn_env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1
        session = WorkerSession(worker, mode, model, proc, master_fd, task=task, session_id=session_id)
        master_fd = -1
        with SESSIONS_LOCK:
            SESSIONS[worker] = session
        return {"message": f"Spawned sandboxed worker '{worker}'", "session": session.to_dict()}
    except OSError as exc:
        with SESSIONS_LOCK:
            SESSIONS.pop(worker, None)
        if slave_fd >= 0:
            os.close(slave_fd)
        if master_fd >= 0:
            os.close(master_fd)
        raise HTTPException(status_code=500, detail=f"Failed to spawn worker: {exc}")


@app.post("/api/workers/spawn")
async def spawn_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    mode = body.get("mode", "light")
    model = body.get("model", "")
    task = body.get("task", "")
    if not isinstance(task, str):
        raise HTTPException(status_code=400, detail="task must be a string")
    return start_worker_session(worker, mode, model, task)


@app.post("/api/workers/stop")
async def stop_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    with SESSIONS_LOCK:
        session = SESSIONS.get(worker)
    if session is None:
        raise HTTPException(status_code=404, detail=f"No live session for '{worker}'")
    await asyncio.to_thread(session.stop)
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

    with SESSIONS_LOCK:
        session = SESSIONS.get(worker)
    if session is not None and session.status == "running":
        await asyncio.to_thread(session.stop)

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
    with SESSIONS_LOCK:
        SESSIONS.pop(worker, None)
    return {"message": res.stdout.strip()}


@app.post("/api/merge")
async def merge_worker(request: Request):
    body = await read_json_object(request)
    worker = body.get("worker")
    sid = str(body.get("session_id", ""))
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    branch = f"worker/{worker}"

    def _merge() -> tuple[int, str]:
        if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
            return 404, f"Branch {branch} not found"
        cur = run_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur != "main":
            return 409, f"Checkout main first (currently on {cur})"
        if run_git("status", "--porcelain").stdout.strip():
            return 409, "Main working tree has uncommitted changes"
        touched_out = run_git("diff", "--name-only", f"HEAD..{branch}").stdout.splitlines()
        touched_arts = [
            ln.strip()
            for ln in touched_out
            if "/" in ln.strip() and ln.strip().split("/", 1)[0] in ALLOWED_ROOMS
        ]
        res = run_git("merge", "--no-edit", branch)
        if res.returncode != 0:
            if run_git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                run_git("merge", "--abort")
            return 409, res.stderr.strip() or res.stdout.strip()
        wt_path = os.path.join(REPO_ROOT, ".worktrees", worker)
        if os.path.isdir(wt_path):
            clean_env = os.environ.copy()
            clean_env["FACTORY_WORKSPACE"] = REPO_ROOT
            subprocess.run([os.path.join(FRAMEWORK_ROOT, "swarm", "cleanup.sh"), worker, "--force"], cwd=REPO_ROOT, env=clean_env, capture_output=True, text=True, check=False, timeout=20)
        run_git("branch", "-d", branch)
        with SESSIONS_LOCK:
            prev_sess = SESSIONS.pop(worker, None)
        owner_sid = sid or (prev_sess.session_id if prev_sess else "")
        if owner_sid and SESSION_ID_RE.match(owner_sid):
            record_session_ownership(owner_sid, worker=worker, artifacts=touched_arts)
            record_completed_worker(owner_sid, {
                "name": worker,
                "mode": prev_sess.mode if prev_sess else "light",
                "status": "merged",
                "exit_code": prev_sess.exit_code if prev_sess else 0,
                "elapsed_sec": int((prev_sess.finished_at or time.time()) - prev_sess.started_at) if prev_sess else 0,
                "task": (prev_sess.task if prev_sess else "")[:400],
                "summary": ("\n".join(prev_sess.output_lines)[-1200:] if prev_sess else "") or f"Merged into main ({len(touched_arts)} file(s))",
                "events": list(prev_sess.events)[-30:] if prev_sess else [],
                "reasoning": ("\n".join(prev_sess.reasoning_lines)[-4000:] if prev_sess else ""),
                "files": touched_arts,
                "finished_at": time.time(),
            })
        return 200, f"Merged {branch} into main and cleaned up"

    code, msg = await asyncio.to_thread(_merge)
    if code != 200:
        raise HTTPException(status_code=code, detail=msg)
    return {"message": msg}


@app.post("/api/chat")
async def chat_stream(request: Request):
    global ACTIVE_COORDINATOR
    body = await read_json_object(request)
    session_id = body.get("session_id", "default")
    if not isinstance(session_id, str) or not session_id.strip():
        session_id = "default"
    session_id = session_id.strip()[:64]

    model_id = body.get("model", "ollama/huihui_ai/qwen3.5-abliterated:9b")
    chat_mode = body.get("mode", "light")
    if not isinstance(chat_mode, str) or chat_mode not in ("light", "overnight"):
        chat_mode = "light"
    if not isinstance(model_id, str):
        raise HTTPException(status_code=400, detail="Invalid model")

    models = {m["id"]: m["ollama_name"] for m in load_models()}
    if model_id not in models:
        raise HTTPException(status_code=400, detail="Unknown local model")
    ollama_model = models[model_id]

    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages or len(raw_messages) > MAX_CHAT_MESSAGES:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list (max 100)")

    clean_messages: list[dict[str, str]] = []
    total_bytes = 0
    for item in raw_messages:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Each message must be an object")
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise HTTPException(status_code=400, detail="Messages must have role user|assistant and string content")
        total_bytes += len(content.encode("utf-8"))
        if total_bytes > MAX_CHAT_BYTES:
            raise HTTPException(status_code=413, detail="Chat history too large")
        clean_messages.append({"role": role, "content": content})

    system_parts = [
        f"You are the Orchestrator inside Kayne's Factory (active mode: {chat_mode}), a local-first research and ideation workspace with rooms: ideas/, research/, experiments/, and projects/. "
        "You have real tools: spawn_worker (launches sandboxed subagents in isolated git worktrees, max 4 concurrent on this 24GB Mac), "
        "wait_for_workers (waits until a running subagent finishes), merge_worker (merges a finished subagent branch into main and cleans its worktree and branch), "
        "list_workers, read_room_file, write_room_file, read_board, post_board, and web_search. "
        "INCREMENTAL UPDATES: After every wave or milestone, ALWAYS send a concise, plain-English progress update message to the user summarizing what just finished, key findings, and what you are launching next. "
        "KEEP GOING UNTIL DONE: After spawning subagents, wait for them, merge their work, review their outputs, and automatically proceed to the next wave until the entire goal is finished. "
        "ERROR RECOVERY: If any tool returns an error or any subagent exits with a non-zero exit_code, do NOT stop. Inspect the error, merge any partial checkpointed work if useful, respawn or adjust the task, and keep going. "
        "Post major milestones to this session's message board with post_board so subagents stay aligned."
    ]
    ctx = body.get("context")
    if ctx is not None:
        if not isinstance(ctx, dict) or not isinstance(ctx.get("room"), str) or not isinstance(ctx.get("path"), str):
            raise HTTPException(status_code=400, detail="Invalid context object")
        c_room = ctx["room"]
        c_path = ctx["path"].lstrip("/")
        target = safe_room_path(c_room, c_path, must_exist=True)
        with open(target, "rb") as f:
            file_text = f.read(32 * 1024).decode("utf-8", errors="replace")
        system_parts.append(f"Active workspace file ({c_room}/{c_path}):\n\n{file_text}")

    def execute_coordinator_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "spawn_worker":
                w_name = str(args.get("name", "")).strip().lower()
                w_task = str(args.get("task", "")).strip()
                w_mode = str(args.get("mode") or chat_mode).strip().lower()
                if w_mode not in ("light", "overnight"):
                    w_mode = chat_mode
                if not w_task:
                    return {"error": "task is required"}
                res = start_worker_session(w_name, w_mode, "", w_task, session_id=session_id)
                record_session_ownership(session_id, worker=w_name)
                return res
            if name == "list_workers":
                return {"workers": list_workers()}
            if name == "read_room_file":
                target = safe_room_path(str(args.get("room", "")), str(args.get("path", "")).lstrip("/"), must_exist=True)
                with open(target, "rb") as f:
                    return {"content": f.read(32 * 1024).decode("utf-8", errors="replace")}
            if name == "write_room_file":
                r = str(args.get("room", ""))
                p = str(args.get("path", "")).lstrip("/")
                c = str(args.get("content", ""))
                if len(c.encode("utf-8")) > MAX_FILE_BYTES:
                    return {"error": "File too large"}
                target = safe_room_path(r, p, must_exist=False)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8") as f:
                    f.write(c)
                record_session_ownership(session_id, artifacts=[f"{r}/{p}"])
                return {"message": f"Wrote {r}/{p}"}
            if name == "web_search":
                import importlib.util
                spec = importlib.util.spec_from_file_location("factory_worker", os.path.join(FRAMEWORK_ROOT, "swarm", "worker.py"))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod.web_search(str(args.get("query", "")))
            if name == "wait_for_workers":
                timeout_s = max(5, min(int(args.get("timeout_sec", 90) or 90), 120))
                deadline = time.time() + timeout_s
                with SESSIONS_LOCK:
                    initial_running = {k for k, s in SESSIONS.items() if s is not None and s.status == "running"}
                if not initial_running:
                    return {"status": "no_running_workers", "workers": list_workers()}
                while time.time() < deadline:
                    time.sleep(2)
                    with SESSIONS_LOCK:
                        now_running = {k for k, s in SESSIONS.items() if s is not None and s.status == "running"}
                    if len(now_running) < len(initial_running):
                        break
                return {"status": "updated", "workers": list_workers()}
            if name == "merge_worker":
                w_name = str(args.get("name", "")).strip().lower()
                if not WORKER_RE.match(w_name):
                    return {"error": "Invalid worker name"}
                branch = f"worker/{w_name}"
                if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
                    return {"error": f"Branch {branch} not found"}
                wt_path = os.path.join(REPO_ROOT, ".worktrees", w_name)
                if os.path.isdir(wt_path):
                    # Auto-commit any uncommitted work left by a worker before merging
                    st = subprocess.run(["git", "-C", wt_path, "status", "--porcelain"], capture_output=True, text=True, check=False, timeout=10)
                    if st.stdout.strip():
                        subprocess.run(["git", "-C", wt_path, "add", "-A"], capture_output=True, text=True, check=False, timeout=15)
                        subprocess.run(
                            ["git", "-C", wt_path, "-c", "commit.gpgsign=false", "commit", "-m", f"chore: save work from {w_name}"],
                            capture_output=True, text=True, check=False, timeout=15,
                        )
                touched_out = run_git("diff", "--name-only", f"HEAD..{branch}").stdout.splitlines()
                touched_arts = [
                    ln.strip()
                    for ln in touched_out
                    if "/" in ln.strip() and ln.strip().split("/", 1)[0] in ALLOWED_ROOMS
                ]
                res = run_git("merge", "--no-edit", branch)
                if res.returncode != 0:
                    if run_git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                        run_git("merge", "--abort")
                    return {"error": res.stderr.strip() or res.stdout.strip()}
                if os.path.isdir(wt_path):
                    clean_env = os.environ.copy()
                    clean_env["FACTORY_WORKSPACE"] = REPO_ROOT
                    subprocess.run([os.path.join(FRAMEWORK_ROOT, "swarm", "cleanup.sh"), w_name, "--force"], cwd=REPO_ROOT, env=clean_env, capture_output=True, text=True, check=False, timeout=20)
                run_git("branch", "-d", branch)
                prev_sess: WorkerSession | None = None
                with SESSIONS_LOCK:
                    prev_sess = SESSIONS.pop(w_name, None)
                record_session_ownership(session_id, worker=w_name, artifacts=touched_arts)
                record_completed_worker(session_id, {
                    "name": w_name,
                    "mode": prev_sess.mode if prev_sess else chat_mode,
                    "status": "merged",
                    "exit_code": prev_sess.exit_code if prev_sess else 0,
                    "elapsed_sec": int((prev_sess.finished_at or time.time()) - prev_sess.started_at) if prev_sess else 0,
                    "task": (prev_sess.task if prev_sess else "")[:400],
                    "summary": ("\n".join(prev_sess.output_lines)[-1200:] if prev_sess else "") or f"Merged into main ({len(touched_arts)} file(s))",
                    "events": list(prev_sess.events)[-30:] if prev_sess else [],
                    "reasoning": ("\n".join(prev_sess.reasoning_lines)[-4000:] if prev_sess else ""),
                    "files": touched_arts,
                    "finished_at": time.time(),
                })
                return {"message": f"Merged {branch} into main and cleaned up worktree and branch", "files": touched_arts}
            if name == "read_board":
                return {"board": read_board_text(session_id) or "(empty)"}
            if name == "post_board":
                entry = append_board_entry("orchestrator", str(args.get("message", "")), session_id)
                return {"ok": True, "entry": entry}
            return {"error": f"Unknown tool: {name}"}
        except HTTPException as exc:
            return {"error": str(exc.detail)}
        except Exception as exc:
            return {"error": str(exc)}

    convo: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system_parts)}, *clean_messages]

    stop_ev = threading.Event()
    with COORDINATOR_LOCK:
        if ACTIVE_COORDINATOR is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Orchestrator '{ACTIVE_COORDINATOR}' is already running. Stop it before starting another session.",
            )
        ACTIVE_COORDINATOR = session_id
        STOP_EVENTS[session_id] = stop_ev

    async def gen():
        global ACTIVE_COORDINATOR
        try:
            timeout = httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                while True:
                    if stop_ev.is_set() or await request.is_disconnected():
                        return
                    # Compact long overnight loops: keep system + initial goal + latest 24 turns
                    if len(convo) > 30:
                        convo[:] = [convo[0], convo[1], *convo[-24:]]
                    payload = {
                        "model": ollama_model,
                        "messages": convo,
                        "tools": COORDINATOR_TOOLS,
                        "stream": True,
                        "options": {"num_ctx": 16384},
                    }
                    round_content = ""
                    round_tool_calls: list[dict[str, Any]] = []
                    last_done_line = ""
                    round_ok = False
                    last_ollama_err = ""
                    for attempt in range(4):
                        if stop_ev.is_set() or await request.is_disconnected():
                            return
                        round_content = ""
                        round_tool_calls = []
                        last_done_line = ""
                        try:
                            async with client.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as resp:
                                if resp.status_code != 200:
                                    err = await resp.aread()
                                    last_ollama_err = f"Ollama error ({resp.status_code}): {err.decode('utf-8', 'replace')[:200]}"
                                    raise httpx.HTTPError(last_ollama_err)
                                async for line in resp.aiter_lines():
                                    if stop_ev.is_set():
                                        return
                                    if not line:
                                        continue
                                    try:
                                        chunk = json.loads(line)
                                    except json.JSONDecodeError:
                                        continue
                                    msg = chunk.get("message") or {}
                                    if msg.get("content"):
                                        round_content += msg["content"]
                                    if msg.get("tool_calls"):
                                        round_tool_calls.extend(msg["tool_calls"])
                                    if chunk.get("done"):
                                        last_done_line = line
                                        continue
                                    yield line + "\n"
                            round_ok = True
                            break
                        except httpx.HTTPError as exc:
                            last_ollama_err = str(exc)
                            wait_s = 3 * (2 ** attempt)
                            yield json.dumps({"status_update": f"Ollama hiccup ({attempt + 1}/4). Retrying in {wait_s}s..."}) + "\n"
                            await asyncio.sleep(wait_s)

                    if not round_ok:
                        yield json.dumps({"error": f"Cannot reach local Ollama after 4 retries: {last_ollama_err}"}) + "\n"
                        return

                    if not round_tool_calls:
                        # Auto-continue if this session still has active running subagents
                        with SESSIONS_LOCK:
                            active_now = {
                                k: s for k, s in SESSIONS.items()
                                if s is not None and s.session_id == session_id and s.status == "running"
                            }
                        if not active_now:
                            yield (last_done_line or json.dumps({"done": True})) + "\n"
                            return
                        if round_content:
                            convo.append({"role": "assistant", "content": round_content})
                            yield json.dumps({"message": {"content": "\n\n"}}) + "\n"
                        yield json.dumps({"status_update": f"Waiting for {len(active_now)} running subagent(s) to finish ({', '.join(sorted(active_now))})..."}) + "\n"
                        tracked = set(active_now.keys())
                        finished_notes: list[str] = []
                        while tracked:
                            if stop_ev.is_set() or await request.is_disconnected():
                                return
                            await asyncio.sleep(2)
                            done_now: list[str] = []
                            with SESSIONS_LOCK:
                                for w_name in list(tracked):
                                    sess = SESSIONS.get(w_name)
                                    if sess is None or sess.status != "running":
                                        code = sess.exit_code if sess is not None else 0
                                        done_now.append(w_name)
                                        status_lbl = "finished" if code == 0 else f"exited with error ({code})"
                                        finished_notes.append(f"{w_name} ({status_lbl})")
                            for w_name in done_now:
                                tracked.discard(w_name)
                                yield json.dumps({"status_update": f"Subagent `{w_name}` finished."}) + "\n"
                        convo.append({
                            "role": "user",
                            "content": (
                                f"[System] All active subagents in this wave finished: {', '.join(finished_notes)}. "
                                "Merge their branches with merge_worker, write a brief incremental progress update for the user summarizing what they found, "
                                "and automatically continue to the next wave until the overall goal is complete."
                            ),
                        })
                        continue

                    def _status_line(tool: str, t_args: dict[str, Any], res: dict[str, Any]) -> str | None:
                        if res.get("error"):
                            return f"Tool {tool} failed: {res['error']}"
                        if tool == "spawn_worker":
                            nm = t_args.get("name", "worker")
                            md = t_args.get("mode") or chat_mode
                            return f"Spawned worker `{nm}` ({md} mode)."
                        if tool == "wait_for_workers":
                            ws = res.get("workers") or []
                            running = [w["name"] for w in ws if (w.get("session") or {}).get("status") == "running"]
                            if running:
                                return f"Workers update: {len(running)} still running ({', '.join(running)})."
                            return "All active workers have finished."
                        if tool == "merge_worker":
                            return f"Merged `{t_args.get('name', 'worker')}` into main and cleaned up its branch."
                        if tool == "write_room_file":
                            return f"Saved `{t_args.get('room', '')}/{str(t_args.get('path', '')).lstrip('/')}`."
                        if tool == "post_board":
                            return "Posted a progress update to the Board."
                        if tool == "web_search":
                            return f"Searched the web for \"{str(t_args.get('query', ''))[:80]}\"."
                        return None

                    convo.append({"role": "assistant", "content": round_content, "tool_calls": round_tool_calls})
                    for tc in round_tool_calls:
                        if stop_ev.is_set() or await request.is_disconnected():
                            return
                        fn = tc.get("function") or {}
                        t_name = str(fn.get("name", ""))
                        t_args = fn.get("arguments") or {}
                        if isinstance(t_args, str):
                            try:
                                t_args = json.loads(t_args)
                            except json.JSONDecodeError:
                                t_args = {}
                        yield json.dumps({"tool_call": {"name": t_name, "args": t_args}}) + "\n"
                        result = await asyncio.to_thread(execute_coordinator_tool, t_name, t_args)
                        yield json.dumps({"tool_result": {"name": t_name, "result": result}}) + "\n"
                        status_msg = _status_line(t_name, t_args, result)
                        if status_msg:
                            yield json.dumps({"status_update": status_msg}) + "\n"
                        convo.append({"role": "tool", "name": t_name, "content": json.dumps(result)})
        except httpx.HTTPError as exc:
            yield json.dumps({"error": f"Cannot reach local Ollama at {OLLAMA_URL}: {exc}"}) + "\n"
        finally:
            with COORDINATOR_LOCK:
                if ACTIVE_COORDINATOR == session_id:
                    ACTIVE_COORDINATOR = None
                STOP_EVENTS.pop(session_id, None)
            threading.Thread(target=unload_idle_ollama_models, daemon=True).start()

    return StreamingResponse(gen(), media_type="application/x-ndjson")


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

    with SESSIONS_LOCK:
        session = SESSIONS.get(worker)
    if session is None:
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
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
