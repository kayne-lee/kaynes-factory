"""Sandboxed PTY worker lifecycle, structured progress parsing, git merge/cleanup, and LM Studio memory unload."""

import asyncio
import codecs
from collections import deque
import fcntl
import json
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from typing import Any

from fastapi import HTTPException

import hardware
import lm_studio
from config import (
    ANSI_RE,
    DEFAULT_MODELS,
    FRAMEWORK_ROOT,
    LM_STUDIO_URL,
    MAX_CHILDREN_PER_WORKER,
    MAX_WORKER_DEPTH,
    REPO_ROOT,
    SESSION_ID_RE,
    USED_MODELS,
    WORKER_RE,
    ensure_session_files_dir,
    require_model,
    run_git,
    safe_session_file_path,
    session_dir,
    use_model,
)
from sessions import (
    SESSION_FILE_LOCK,
    list_disk_sessions,
    read_session,
    record_completed_worker,
    record_session_worker,
    recorded_workers,
    worker_meta as session_worker_meta,
)
from roles import GENERAL_ROLE, role_config

SESSIONS: dict[str, "WorkerSession | QueuedWorker | None"] = {}
SESSIONS_LOCK = threading.Lock()
_DRAIN_LOCK = threading.Lock()
SPAWN_QUEUE: deque["QueuedWorker"] = deque()
ORCHESTRATOR_LOCK = threading.Lock()
ACTIVE_RUN: Any = None  # the one orchestrator.OrchestratorRun, if any


class _QueueDeferred(Exception):
    """Internal signal that a queued spawn still has no free slot."""


class _QueueCancelled(Exception):
    """Internal signal that a queued spawn was cancelled before it could start."""


def _refresh_queue_positions_locked() -> None:
    for idx, entry in enumerate(SPAWN_QUEUE, start=1):
        entry.queue_position = idx


def clear_spawn_queue() -> None:
    with SESSIONS_LOCK:
        for name, sess in list(SESSIONS.items()):
            if isinstance(sess, QueuedWorker):
                SESSIONS.pop(name, None)
        SPAWN_QUEUE.clear()


def _remove_queued_locked(entry: "QueuedWorker") -> bool:
    removed = False
    try:
        SPAWN_QUEUE.remove(entry)
        removed = True
    except ValueError:
        pass
    if SESSIONS.get(entry.name) is entry:
        SESSIONS.pop(entry.name, None)
        removed = True
    _refresh_queue_positions_locked()
    return removed


def cancel_queued_worker(worker: str) -> bool:
    with SESSIONS_LOCK:
        sess = SESSIONS.get(worker)
        if not isinstance(sess, QueuedWorker):
            return False
        return _remove_queued_locked(sess)


def _limiting_factor(estimate: dict[str, Any]) -> tuple[str, str]:
    factor = str(estimate.get("limiting_factor") or "")
    detail = str(estimate.get("limiting_detail") or "")
    if not factor:
        limits = estimate.get("limits") if isinstance(estimate.get("limits"), dict) else {}
        candidates = {k: v for k, v in limits.items() if isinstance(v, int) and not isinstance(v, bool)}
        if candidates:
            key, _val = min(candidates.items(), key=lambda kv: kv[1])
            gpu_util = estimate.get("gpu_util_pct")
            gpu_busy = isinstance(gpu_util, (int, float)) and not isinstance(gpu_util, bool) and gpu_util > hardware.GPU_BASELINE_PCT
            factor = ("gpu" if gpu_busy else "parallel_slots") if key == "gpu" else key
        else:
            factor = "gpu"
    return factor, detail


def _limiting_text(estimate: dict[str, Any]) -> str:
    factor, detail = _limiting_factor(estimate)
    return f"limiting factor: {factor}" + (f" ({detail})" if detail else "")


def _budget_prefix(estimate: dict[str, Any], running_count: int, cap: int, running_names: list[str], mode: str) -> str:
    budget_env = "FACTORY_LIGHT_BUDGET" if mode == "light" else "FACTORY_OVERNIGHT_BUDGET"
    gpu = estimate.get("gpu_util_pct")
    ram = estimate.get("ram_free_pct")
    gpu_text = f"{gpu:g}%" if isinstance(gpu, (int, float)) and not isinstance(gpu, bool) else "unknown"
    ram_text = f"{ram:g}% free" if isinstance(ram, (int, float)) and not isinstance(ram, bool) else "unknown"
    numbers = (
        f"budget {estimate.get('budget_pct', 0):g}%, GPU {gpu_text}, RAM {ram_text}, "
        f"LM Studio parallel {estimate.get('parallel_slots', 0)}; {_limiting_text(estimate)}"
    )
    if cap == 0:
        return (
            f"Worker budget allows 0 concurrent workers for {mode} mode right now ({numbers}). "
            f"Wait for GPU/RAM to free up, raise {budget_env}, switch to overnight mode, "
            "or raise LM Studio --parallel."
        )
    holders = ", ".join(running_names) if running_names else "no workers running"
    return (
        f"Worker budget reached for {mode} mode: {running_count}/{cap} slots in use "
        f"(held by {holders}; {numbers})."
    )


def _mark_queued_failed(entry: "QueuedWorker", reason: str) -> None:
    if entry.session_id and SESSION_ID_RE.match(entry.session_id):
        try:
            record_completed_worker(entry.session_id, {
                "name": entry.name,
                "role": entry.role,
                "parent": entry.parent,
                "model": entry.model,
                "mode": entry.mode,
                "status": "failed",
                "exit_code": None,
                "elapsed_sec": int(time.time() - entry.created_at),
                "task": entry.task[:400],
                "summary": f"Queued spawn failed: {reason}"[:1200],
                "events": [],
                "reasoning": "",
                "files": [],
                "finished_at": time.time(),
            })
        except Exception:
            pass


class QueuedWorker:
    """A spawn request waiting for a free hardware slot; drains FIFO in the same SESSIONS map."""

    def __init__(
        self,
        name: str,
        mode: str,
        model: str,
        task: str = "",
        session_id: str = "",
        role: str = GENERAL_ROLE,
        parent: str = "orchestrator",
        output_files: list[str] | None = None,
    ):
        self.name = name
        self.mode = mode
        self.model = model
        self.task = task
        self.session_id = session_id
        self.role = role
        self.parent = parent
        self.output_files = list(output_files or [])
        self.status = "queued"
        self.exit_code: int | None = None
        self.created_at = time.time()
        self.finished_at: float | None = None
        self.last_line = "Queued for a free worker slot"
        self.last_event = "Queued for a free worker slot"
        self.events: deque[str] = deque(maxlen=60)
        self.output_lines: list[str] = []
        self.reasoning_lines: list[str] = []
        self.queue_position = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "session_id": self.session_id,
            "role": self.role,
            "parent": self.parent,
            "mode": self.mode,
            "model": self.model,
            "task": self.task,
            "status": "queued",
            "exit_code": None,
            "elapsed_sec": int(time.time() - self.created_at),
            "last_line": self.last_event,
            "last_event": self.last_event,
            "events": [],
            "final_output": "",
            "reasoning": "",
            "recent_output": "",
            "output_files": list(self.output_files),
            "queue_position": self.queue_position,
        }


def format_worker_tool_line(raw_line: str) -> str:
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


def clean_output_files(raw: Any) -> list[str]:
    """Validate a declared list of expected worker output paths (relative to worktree or session files)."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("output_files must be a list of paths")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("output_files must be a list of paths")
        p = item.strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if not p or p.startswith("/") or "\0" in p or any(part in ("", ".", "..") for part in p.split("/")):
            raise ValueError(f"Invalid output path: {item!r}")
        if len(p) > 200:
            raise ValueError("Output path is too long")
        if p not in out:
            out.append(p)
    return out[:50]


_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_OUTPUT_TOKEN_RE = re.compile(r"^(?:sessions/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/files|files)/[A-Za-z0-9._/-]+$")


def infer_output_files(task: Any, session_id: str = "") -> list[str]:
    """Conservative inference: only explicit backticked file paths under files/ or sessions/<sid>/files/."""
    if not isinstance(task, str) or not task:
        return []
    prefix = f"sessions/{session_id}/files/" if isinstance(session_id, str) and SESSION_ID_RE.match(session_id) else ""
    out: list[str] = []
    for token in _BACKTICK_RE.findall(task):
        tok = token.strip()
        if not tok or tok.endswith("/") or not _OUTPUT_TOKEN_RE.match(tok):
            continue
        try:
            cleaned = clean_output_files([tok])[0]
        except ValueError:
            continue
        if cleaned.startswith("files/") and prefix:
            cleaned = prefix + cleaned[len("files/"):]
        if cleaned.startswith("sessions/") and prefix and not cleaned.startswith(prefix):
            continue
        if cleaned not in out:
            out.append(cleaned)
    return out[:20]


def _output_candidates(path: str, session_id: str = "") -> list[str]:
    cands = [path]
    sid = session_id if isinstance(session_id, str) and SESSION_ID_RE.match(session_id) else ""
    if path.startswith("files/") and sid:
        cands.insert(0, f"sessions/{sid}/files/{path[len('files/'):]}")
    elif path and not path.startswith("sessions/") and sid:
        cands.append(f"sessions/{sid}/files/{path}")
    out: list[str] = []
    for c in cands:
        if c not in out:
            out.append(c)
    return out


def _file_state(path: str) -> str:
    try:
        if os.path.islink(path):
            return "missing"
        if os.path.isfile(path):
            return "ok" if os.path.getsize(path) > 0 else "empty"
    except OSError:
        pass
    return "missing"


def _branch_blob_state(branch: str, path: str) -> str:
    res = subprocess.run(
        ["git", "-C", REPO_ROOT, "cat-file", "-s", f"{branch}:{path}"],
        capture_output=True, text=True, check=False, timeout=10,
    )
    if res.returncode != 0:
        return "missing"
    try:
        size = int(res.stdout.strip())
    except ValueError:
        return "missing"
    return "ok" if size > 0 else "empty"


def validate_worker_outputs(worker: str, expected: list[str], session_id: str = "") -> dict[str, Any]:
    """Check expected output files exist and are non-empty in the worker branch or its dirty worktree."""
    expected = [p for p in (expected or []) if isinstance(p, str) and p]
    missing: list[str] = []
    empty: list[str] = []
    wt = os.path.join(REPO_ROOT, ".worktrees", worker)
    branch = f"worker/{worker}"
    has_wt = os.path.isdir(wt)
    for item in expected:
        try:
            clean = clean_output_files([item])
        except ValueError:
            missing.append(item)
            continue
        best = "missing"
        for item_path in clean:
            for cand in _output_candidates(item_path, session_id):
                st = _file_state(os.path.join(wt, cand)) if has_wt else "missing"
                if st != "ok":
                    bst = _branch_blob_state(branch, cand)
                    if bst == "ok" or (bst == "empty" and st == "missing"):
                        st = bst
                if st == "ok":
                    best = "ok"
                    break
                if st == "empty":
                    best = "empty"
            if best == "ok":
                break
        if best == "missing":
            missing.append(item)
        elif best == "empty":
            empty.append(item)
    return {
        "expected_outputs": expected,
        "missing_outputs": missing,
        "empty_outputs": empty,
        "outputs_ok": not missing and not empty,
    }


def _branch_activity(worker: str) -> dict[str, Any]:
    branch = f"worker/{worker}"
    has_branch = run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    commit = run_git("rev-parse", "--short", branch).stdout.strip() if has_branch else ""
    commits = 0
    files: list[str] = []
    dirty = False
    if has_branch:
        count = run_git("rev-list", "--count", f"main..{branch}").stdout.strip()
        if count.isdigit():
            commits = int(count)
        for ln in run_git("diff", "--name-only", f"main...{branch}").stdout.splitlines():
            p = ln.strip()
            if p and p not in files:
                files.append(p)
    wt = os.path.join(REPO_ROOT, ".worktrees", worker)
    if os.path.isdir(wt):
        entries = _git_status_entries(wt)
        dirty = bool(entries)
        for _, p in entries:
            if p and p not in files:
                files.append(p)
    return {"has_branch": has_branch, "commits": commits, "commit": commit, "files": files, "dirty": dirty}


def _lms_bin() -> str | None:
    """Find the LM Studio CLI, or None when it is not installed."""
    found = shutil.which("lms")
    if found:
        return found
    local = os.path.expanduser("~/.lmstudio/bin/lms")
    return local if os.access(local, os.X_OK) else None


def loaded_lm_studio_models() -> list[str]:
    """Model ids LM Studio reports as loaded right now."""
    lms = _lms_bin()
    if not lms:
        return []
    try:
        res = subprocess.run([lms, "ps", "--json"], capture_output=True, text=True, check=False, timeout=5)
        if res.returncode != 0:
            return []
        data = json.loads(res.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    return [
        str(m.get("modelKey") or m.get("identifier") or "")
        for m in data if isinstance(m, dict)
    ]


def unload_idle_lm_studio_models(stopped_sid: str = "", stopped_workers: tuple[str, ...] = ()) -> list[str]:
    """Unload the models this server used, once no other Orchestrator or subagent needs them."""
    with ORCHESTRATOR_LOCK:
        if ACTIVE_RUN is not None and ACTIVE_RUN.session_id != stopped_sid:
            return []
    with SESSIONS_LOCK:
        # None marks a worker that is still starting; waiting workers still need the model.
        if any(s is None or s.status in ("running", "waiting", "queued") for n, s in SESSIONS.items() if n not in stopped_workers):
            return []
    lms = _lms_bin()
    if not lms:
        return []
    unloaded: list[str] = []
    try:
        for name in loaded_lm_studio_models():
            if not name or name not in USED_MODELS:
                continue
            r = subprocess.run([lms, "unload", name], capture_output=True, text=True, check=False, timeout=10)
            if r.returncode == 0:
                unloaded.append(name)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return unloaded


class WorkerSession:
    """Manages one sandboxed PTY worker process and its structured activity stream."""

    def __init__(
        self,
        name: str,
        mode: str,
        model: str,
        proc: subprocess.Popen[bytes],
        fd: int,
        task: str = "",
        session_id: str = "",
        role: str = GENERAL_ROLE,
        parent: str = "orchestrator",
        output_files: Any = None,
    ):
        self.name = name
        self.mode = mode
        self.model = model
        self.task = task
        self.session_id = session_id
        self.role = role
        self.parent = parent
        self.output_files: list[str] = []
        self.proc = proc
        self.fd = fd
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.status = "running"
        self.exit_code: int | None = None
        self.exit_reason = ""
        self.completion_status = "running"
        try:
            self.expected_outputs = clean_output_files(output_files) if output_files is not None else infer_output_files(task, session_id)
        except ValueError:
            self.expected_outputs = []
        self.output_files = list(self.expected_outputs)
        self.missing_outputs: list[str] = []
        self.empty_outputs: list[str] = []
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
            ev = format_worker_tool_line(ln)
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
        if ln.startswith("[Checkpointed") or ln.startswith("[Model error") or ln.startswith("[Worker "):
            self._section = "log"
            clean = ln.strip("[]")
            self.events.append(clean[:160])
            self.last_event = clean[:140]
            self.last_line = clean[:140]
            return
        if ln.startswith("Launching worker "):
            ev = "Launched inside macOS Seatbelt sandbox"
            self.events.append(ev)
            self.last_event = ev
            self.last_line = ev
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
        decoder = codecs.getincrementaldecoder("utf-8")("replace")  # a character can span two reads
        try:
            while True:
                with self._lock:
                    fd = self.fd
                if fd < 0:
                    break
                data = os.read(fd, 4096)
                if not data:
                    break
                text = ANSI_RE.sub("", decoder.decode(data)).replace("\r\n", "\n").replace("\r", "\n")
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
            owner_sid = ""
            with self._lock:
                if self._partial:
                    self._ingest_line(self._partial)
                    self._partial = ""
                self.exit_code = code
                self.status = "exited"
                self.finished_at = time.time()
                fd = self.fd
                self.fd = -1
                owner_sid = self.session_id
                if owner_sid:
                    expected = list(getattr(self, "expected_outputs", []) or [])
                    check = validate_worker_outputs(self.name, expected, owner_sid) if expected else {
                        "expected_outputs": [], "missing_outputs": [], "empty_outputs": [], "outputs_ok": True,
                    }
                    missing = check["missing_outputs"]
                    empty = check["empty_outputs"]
                    failed_outputs = bool(missing or empty)
                    comp_status = "failed" if (code != 0 or failed_outputs) else "finished"
                    if failed_outputs:
                        reason = "missing_outputs" if missing else "empty_outputs"
                    elif code != 0:
                        reason = f"exit_{code}"
                    else:
                        reason = "completed"
                    self.missing_outputs = missing
                    self.empty_outputs = empty
                    self.completion_status = comp_status
                    self.exit_reason = reason
                    activity = _branch_activity(self.name)
                    rel_files = _relative_session_files(owner_sid, activity["files"])
                    failed = comp_status == "failed"
                    state = "failed" if failed else ("no_op" if activity["commits"] == 0 and not activity["files"] else "unmerged")
                    completed_rec = {
                        "name": self.name,
                        "role": getattr(self, "role", GENERAL_ROLE),
                        "parent": getattr(self, "parent", "orchestrator"),
                        "model": self.model,
                        "mode": self.mode,
                        "status": comp_status,
                        "merge_status": "failed" if failed else "unmerged",
                        "state": state,
                        "stranded": not failed,
                        "exit_code": code,
                        "exit_reason": reason,
                        "elapsed_sec": int(self.finished_at - self.started_at),
                        "task": self.task[:400],
                        "summary": "\n".join(self.output_lines)[-1200:] or self.last_event,
                        "events": list(self.events)[-30:],
                        "reasoning": "\n".join(self.reasoning_lines)[-4000:],
                        "files": rel_files,
                        "commits": activity["commits"],
                        "commit": activity["commit"],
                        "expected_outputs": expected,
                        "missing_outputs": missing,
                        "empty_outputs": empty,
                        "finished_at": self.finished_at,
                    }
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if completed_rec is not None and owner_sid:
                try:
                    record_completed_worker(owner_sid, completed_rec)
                except Exception:
                    pass
            if owner_sid and SESSION_ID_RE.match(owner_sid):
                shutil.rmtree(os.path.join(session_dir(owner_sid), ".control", self.name), ignore_errors=True)
            self._notify_subs(None)
            try:
                drain_queue()
            except Exception:
                pass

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
            if self.status not in ("running", "waiting"):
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
                "role": getattr(self, "role", GENERAL_ROLE),
                "parent": getattr(self, "parent", "orchestrator"),
                "mode": self.mode,
                "model": self.model,
                "task": self.task,
                "status": self.status,
                "completion_status": getattr(self, "completion_status", self.status),
                "exit_code": self.exit_code,
                "exit_reason": getattr(self, "exit_reason", ""),
                "expected_outputs": list(getattr(self, "expected_outputs", []) or []),
                "missing_outputs": list(getattr(self, "missing_outputs", []) or []),
                "empty_outputs": list(getattr(self, "empty_outputs", []) or []),
                "elapsed_sec": int(end_t - self.started_at),
                "last_line": self.last_event or self.last_line,
                "last_event": self.last_event,
                "events": list(self.events),
                "final_output": "\n".join(self.output_lines)[-12000:],
                "reasoning": "\n".join(self.reasoning_lines)[-12000:],
                "recent_output": "\n".join(self.recent_lines),
                "output_files": list(getattr(self, "output_files", [])),
            }


def _session_worker_index() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Worker metadata and completed records from disk sessions, by worker name."""
    meta_by: dict[str, dict[str, Any]] = {}
    comp_by: dict[str, dict[str, Any]] = {}
    try:
        datasets = list_disk_sessions()
    except Exception:
        datasets = []
    for data in datasets:
        raw_meta = data.get("worker_meta")
        if isinstance(raw_meta, dict):
            for name, info in raw_meta.items():
                if isinstance(name, str) and isinstance(info, dict) and name not in meta_by:
                    meta_by[name] = info
        completed = data.get("completed_workers")
        if isinstance(completed, list):
            for rec in completed:
                if isinstance(rec, dict) and isinstance(rec.get("name"), str):
                    comp_by[rec["name"]] = {**comp_by.get(rec["name"], {}), **rec}
    return meta_by, comp_by


def _worker_state(worker: str, live: dict[str, Any] | None, comp: dict[str, Any] | None,
                  info: dict[str, Any], has_branch: bool, commits: int, files: list[str],
                  has_wt: bool) -> tuple[str, str]:
    """Return (state, merge_status) for a worker trace record."""
    if live and live.get("status") in ("running", "waiting"):
        return str(live["status"]), "unmerged" if (has_branch or has_wt) else "none"
    c = comp or {}
    if c.get("status") == "merged" or c.get("merge_status") == "merged":
        return "merged", "merged"
    missing = c.get("missing_outputs") or []
    empty = c.get("empty_outputs") or []
    exit_code = live.get("exit_code") if live and live.get("exit_code") is not None else c.get("exit_code")
    if c.get("status") == "failed" or c.get("merge_status") == "failed" or missing or empty or (exit_code not in (None, 0)):
        return "failed", "failed"
    if has_branch or has_wt:
        if commits == 0 and not files:
            return "no_op", "unmerged"
        return "unmerged", "unmerged"
    return "failed_spawn", "failed"


def list_workers() -> list[dict[str, Any]]:
    res = run_git("for-each-ref", "--format=%(refname:short)|%(objectname:short)|%(subject)", "refs/heads/worker")
    workers: list[dict[str, Any]] = []
    with SESSIONS_LOCK:
        live = {k: v.to_dict() for k, v in SESSIONS.items() if v is not None}
    meta_by, comp_by = _session_worker_index()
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
        activity = _branch_activity(name)
        l = live.get(name)
        c = comp_by.get(name)
        info = meta_by.get(name, {})
        role = (l or {}).get("role") or (c or {}).get("role") or info.get("role") or "general"
        parent = (l or {}).get("parent") or (c or {}).get("parent") or info.get("parent") or "orchestrator"
        model = (l or {}).get("model") or (c or {}).get("model") or info.get("model") or ""
        mode = (l or {}).get("mode") or (c or {}).get("mode") or info.get("mode") or "light"
        state, merge_status = _worker_state(
            name, l, c, info, activity["has_branch"], activity["commits"], activity["files"], active,
        )
        expected = list((c or {}).get("expected_outputs") or info.get("output_files") or [])
        missing = list((c or {}).get("missing_outputs") or [])
        empty = list((c or {}).get("empty_outputs") or [])
        exit_code = (l or {}).get("exit_code") if (l or {}).get("exit_code") is not None else (c or {}).get("exit_code")
        if exit_code is None and activity["has_branch"]:
            exit_code = 0 if ((c or {}).get("status") in ("finished", "merged") and not missing and not empty) else None
        exit_reason = (c or {}).get("exit_reason") or (l or {}).get("exit_reason") or ""
        if not exit_reason:
            if state in ("failed",) and (missing or empty):
                exit_reason = "missing_outputs" if missing else "empty_outputs"
            elif state == "failed" and exit_code not in (None, 0):
                exit_reason = f"exit_{exit_code}"
            elif state == "merged":
                exit_reason = "merged"
            else:
                exit_reason = state
        workers.append({
            "name": name,
            "branch": branch,
            "commit": activity["commit"] or (parts[1] if len(parts) > 1 else ""),
            "subject": parts[2] if len(parts) > 2 else "",
            "active_worktree": active,
            "dirty": activity["dirty"],
            "changed_files": len(activity["files"]),
            "files": activity["files"],
            "commits": activity["commits"],
            "role": role,
            "parent": parent,
            "model": model,
            "mode": mode,
            "state": state,
            "merge_status": merge_status,
            "stranded": merge_status == "unmerged",
            "exit_code": exit_code,
            "exit_reason": exit_reason,
            "expected_outputs": expected,
            "missing_outputs": missing,
            "empty_outputs": empty,
            "session": l,
        })
    with SESSIONS_LOCK:
        queued = [s.to_dict() for s in SESSIONS.values() if isinstance(s, QueuedWorker)]
    seen = {w["name"] for w in workers}
    for sess in queued:
        if sess["name"] in seen:
            continue
        workers.append({
            "name": sess["name"],
            "branch": "",
            "commit": "",
            "subject": f"Queued ({sess['mode']} mode)",
            "active_worktree": False,
            "dirty": False,
            "changed_files": 0,
            "role": sess.get("role", "general"),
            "parent": sess.get("parent", "orchestrator"),
            "model": sess.get("model", ""),
            "session": sess,
        })
    return workers


def session_worker_names(sid: str) -> set[str]:
    """Names of the workers that belong to a session, including ones from before a server restart."""
    owned = set(recorded_workers(sid))
    with SESSIONS_LOCK:
        for name, sess in SESSIONS.items():
            if sess is not None and sess.session_id:
                (owned.add if sess.session_id == sid else owned.discard)(name)
    return owned


def running_workers(sid: str) -> set[str]:
    owned = session_worker_names(sid)
    with SESSIONS_LOCK:
        return {n for n, s in SESSIONS.items() if n in owned and s is not None and s.status == "running"}


def active_worker_names(sid: str) -> set[str]:
    """Owned workers still doing work or waiting on helpers (used by Orchestrator waits)."""
    owned = session_worker_names(sid)
    with SESSIONS_LOCK:
        return {n for n, s in SESSIONS.items() if n in owned and s is not None and s.status in ("running", "waiting", "queued")}


def worker_briefs(sid: str) -> list[dict[str, Any]]:
    """Short records for the Orchestrator's context window. The UI uses list_workers() for the full data."""
    owned = session_worker_names(sid)
    branches = {w["name"]: w for w in list_workers() if w["name"] in owned}
    with SESSIONS_LOCK:
        live = {n: s.to_dict() for n, s in SESSIONS.items() if n in owned and s is not None}
    names = sorted(branches.keys() | live.keys())
    meta = session_worker_meta(sid)
    completed: dict[str, dict[str, Any]] = {}
    if sid and SESSION_ID_RE.match(sid):
        try:
            for rec in read_session(sid).get("completed_workers") or []:
                if isinstance(rec, dict) and rec.get("name"):
                    completed[rec["name"]] = rec
        except HTTPException:
            pass
    briefs = []
    for name in names:
        sess = live.get(name) or {}
        branch = branches.get(name, {})
        comp = completed.get(name, {})
        text = (
            sess.get("final_output") or sess.get("last_event")
            or (comp.get("summary") if isinstance(comp.get("summary"), str) else "")
            or branch.get("subject", "")
        )
        info = meta.get(name, {}) if isinstance(meta, dict) else {}
        status = sess.get("status", "exited")
        if status not in ("running", "waiting"):
            status = comp.get("status") or branch.get("state") or status
            if comp.get("missing_outputs") or comp.get("empty_outputs") or branch.get("state") in ("failed", "failed_spawn"):
                status = "failed"
            elif status == "finished":
                status = "unmerged" if branch.get("state") in ("unmerged", "no_op") else status
        exit_code = sess.get("exit_code")
        if exit_code is None:
            exit_code = comp.get("exit_code")
        if exit_code is None:
            exit_code = branch.get("exit_code")
        missing = comp.get("missing_outputs") or sess.get("missing_outputs") or branch.get("missing_outputs") or []
        brief = {
            "name": name,
            "role": sess.get("role") or comp.get("role") or info.get("role") or GENERAL_ROLE,
            "parent": sess.get("parent") or comp.get("parent") or info.get("parent") or "orchestrator",
            "model": sess.get("model") or comp.get("model") or info.get("model") or "",
            "mode": sess.get("mode") or comp.get("mode") or info.get("mode") or "light",
            "status": status,
            "exit_code": exit_code,
            "elapsed_sec": sess.get("elapsed_sec", comp.get("elapsed_sec", 0)),
            "changed_files": branch.get("changed_files", 0),
            "commits": branch.get("commits", comp.get("commits", 0)),
            "summary": text[-max(40, min(400, 4000 // len(names))):],
        }
        if missing:
            brief["missing_outputs"] = list(missing)[:10]
        briefs.append(brief)
    return briefs


def poisoned_session_files_path(paths: Any) -> str | None:
    """First path that is a file where sessions/<sid>/files (or a parent of it) must be a directory."""
    for raw in paths:
        p = str(raw or "").replace("\\", "/").strip("/")
        if not p:
            continue
        parts = p.split("/")
        if parts[0] == "sessions" and (len(parts) <= 2 or (len(parts) == 3 and parts[2] == "files")):
            return p
    return None


def _git_status_entries(wt: str) -> list[tuple[str, str]]:
    res = subprocess.run(
        ["git", "-C", wt, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True, text=True, check=False, timeout=10,
    )
    if res.returncode != 0:
        return []
    parts = res.stdout.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        xy, path = item[:2], item[3:]
        entries.append((xy, path))
        if ("R" in xy or "C" in xy) and i < len(parts) and parts[i]:
            entries.append((xy, parts[i]))
            i += 1
    return entries


def _branch_poisoned_path(branch: str) -> str | None:
    res = subprocess.run(
        ["git", "-C", REPO_ROOT, "ls-tree", "-r", "--name-only", branch],
        capture_output=True, text=True, check=False, timeout=10,
    )
    return poisoned_session_files_path(res.stdout.splitlines()) if res.returncode == 0 else None


def _worktree_poisoned_path(wt: str) -> str | None:
    return poisoned_session_files_path(p for _, p in _git_status_entries(wt))


def _checkpoint_skip_paths(wt: str, entries: list[tuple[str, str]]) -> list[str]:
    skipped: list[str] = []
    for xy, p in entries:
        if poisoned_session_files_path([p]):
            skipped.append(p)
        elif xy == "??":
            full = os.path.join(wt, p)
            try:
                if os.path.isfile(full) and not os.path.islink(full) and os.path.getsize(full) == 0:
                    skipped.append(p)
            except OSError:
                pass
    return skipped


def _stage_and_commit(wt: str, message: str, skipped: list[str]) -> bool:
    args = ["git", "-C", wt, "add", "-A", "--", "."]
    args.extend(f":(exclude,literal){p}" for p in sorted(set(skipped)))
    staged = subprocess.run(args, capture_output=True, text=True, check=False, timeout=15)
    if staged.returncode != 0:
        return False
    diff = subprocess.run(
        ["git", "-C", wt, "diff", "--cached", "--name-only"],
        capture_output=True, text=True, check=False, timeout=10,
    )
    if diff.returncode != 0 or not diff.stdout.strip():
        return False
    res = subprocess.run(
        ["git", "-C", wt, "-c", "commit.gpgsign=false", "commit", "-m", message],
        capture_output=True, text=True, check=False, timeout=15,
    )
    return res.returncode == 0


def _record_failed_spawn(
    worker: str, session_id: str, role: str, parent: str, model: str, mode: str,
    error: Any, expected: list[str] | None = None,
) -> None:
    if not (isinstance(session_id, str) and SESSION_ID_RE.match(session_id)):
        return
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        return
    try:
        meta: dict[str, Any] = {
            "role": role or GENERAL_ROLE, "parent": parent or "orchestrator",
            "model": model or "", "mode": mode if mode in ("light", "overnight") else "light",
        }
        if expected:
            meta["output_files"] = list(expected)
        record_session_worker(session_id, worker, meta)
        record_completed_worker(session_id, {
            "name": worker, "role": meta["role"], "parent": meta["parent"],
            "model": meta["model"], "mode": meta["mode"],
            "status": "failed", "merge_status": "failed", "state": "failed_spawn", "stranded": False,
            "exit_code": None, "exit_reason": "spawn_failed", "error": str(error)[:300],
            "elapsed_sec": 0, "task": "", "summary": f"Failed to spawn: {str(error)[:200]}",
            "events": [], "reasoning": "", "files": [], "commits": 0, "commit": "",
            "expected_outputs": list(expected or []), "missing_outputs": [], "empty_outputs": [],
            "finished_at": time.time(),
        })
    except Exception:
        pass


def _worker_name_taken(name: str, session_id: str = "") -> bool:
    if name in SESSIONS:
        return True
    if os.path.exists(os.path.join(REPO_ROOT, ".worktrees", name)):
        return True
    if run_git("show-ref", "--verify", "--quiet", f"refs/heads/worker/{name}").returncode == 0:
        return True
    if session_id and SESSION_ID_RE.match(session_id):
        if name in session_worker_meta(session_id) or name in recorded_workers(session_id):
            return True
    return False


def _next_free_worker_name(name: str, session_id: str = "") -> str:
    n = 2
    while True:
        suffix = f"-{n}"
        candidate = name[:32 - len(suffix)] + suffix
        if WORKER_RE.match(candidate) and not _worker_name_taken(candidate, session_id):
            return candidate
        n += 1


def start_worker_session(
    worker: str,
    mode: str = "light",
    model: str = "",
    task: str = "",
    session_id: str = "",
    role: str = GENERAL_ROLE,
    parent: str = "orchestrator",
    output_files: Any = None,
    _queue_entry: "QueuedWorker | None" = None,
) -> dict[str, Any]:
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        raise HTTPException(status_code=400, detail="Invalid worker name")
    if output_files is None and session_id and SESSION_ID_RE.match(session_id):
        registered = session_worker_meta(session_id).get(worker, {}).get("output_files")
        if isinstance(registered, list):
            output_files = [str(p) for p in registered if isinstance(p, str) and p.strip()]
    try:
        expected_outputs = clean_output_files(output_files) if output_files is not None else infer_output_files(task, session_id)
    except ValueError as exc:
        _record_failed_spawn(worker, session_id, str(role or GENERAL_ROLE), str(parent or "orchestrator"), str(model or ""), str(mode or ""), exc, [])
        raise HTTPException(status_code=400, detail=str(exc))
    if not isinstance(mode, str) or mode not in ("light", "overnight"):
        _record_failed_spawn(worker, session_id, str(role or GENERAL_ROLE), str(parent or "orchestrator"), str(model or ""), str(mode or ""), "Mode must be light or overnight", expected_outputs)
        raise HTTPException(status_code=400, detail="Mode must be light or overnight")
    if not isinstance(model, str):
        _record_failed_spawn(worker, session_id, str(role or GENERAL_ROLE), str(parent or "orchestrator"), "", mode, "Invalid model", expected_outputs)
        raise HTTPException(status_code=400, detail="Invalid model")
    try:
        role_name = (role or GENERAL_ROLE).strip().lower()
        role_config(role_name)
    except ValueError as exc:
        _record_failed_spawn(worker, session_id, str(role or GENERAL_ROLE), str(parent or "orchestrator"), model, mode, exc, expected_outputs)
        raise HTTPException(status_code=400, detail=str(exc))
    parent_name = (parent or "orchestrator").strip().lower()
    if parent_name != "orchestrator" and not WORKER_RE.match(parent_name):
        _record_failed_spawn(worker, session_id, role_name, str(parent or ""), model, mode, "Invalid parent worker name", expected_outputs)
        raise HTTPException(status_code=400, detail="Invalid parent worker name")

    if session_id and SESSION_ID_RE.match(session_id):
        report = ensure_session_files_dir(session_id)
        if not report.get("ok"):
            raise HTTPException(status_code=409, detail=report.get("error") or "Could not prepare the session files directory")

    model = model or DEFAULT_MODELS[mode]
    ensured = lm_studio.ensure_model(model)
    if isinstance(ensured, dict) and ensured.get("model"):
        model = str(ensured["model"])
    try:
        require_model(model)
    except HTTPException as exc:
        _record_failed_spawn(worker, session_id, role_name, parent_name, model, mode, exc.detail, expected_outputs)
        raise
    estimate = hardware.estimate_workers(mode)
    cap = estimate["max_workers"]

    # Resolve every ref/env value before reserving a SESSIONS slot so a validation error cannot leak None there.
    parent_branch = ""
    if parent_name != "orchestrator":
        parent_branch = f"worker/{parent_name}"
        if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{parent_branch}").returncode != 0:
            _record_failed_spawn(worker, session_id, role_name, parent_name, model, mode, f"Parent branch {parent_branch} not found", expected_outputs)
            raise HTTPException(status_code=409, detail=f"Parent branch {parent_branch} not found")

    rcfg = role_config(role_name)
    depth = 1 if parent_name == "orchestrator" else 2
    if parent_name != "orchestrator":
        meta = session_worker_meta(session_id) if session_id and SESSION_ID_RE.match(session_id) else {}
        # Walk the stored parent chain so depth stays correct even after a restart.
        cur_parent = parent_name
        depth = 1
        seen = {worker}
        while cur_parent and cur_parent != "orchestrator" and cur_parent not in seen:
            seen.add(cur_parent)
            depth += 1
            cur_parent = meta.get(cur_parent, {}).get("parent", "orchestrator")
    can_spawn = bool(rcfg.get("can_spawn")) and depth < MAX_WORKER_DEPTH

    queued_result: dict[str, Any] | None = None
    with SESSIONS_LOCK:
        existing = SESSIONS.get(worker)
        if _queue_entry is not None and existing is not _queue_entry:
            raise _QueueCancelled()
        if _queue_entry is None or existing is not _queue_entry:
            if existing is not None and existing.status in ("running", "waiting"):
                return {"message": f"Worker '{worker}' is already running", "session": existing.to_dict()}
            if existing is not None and existing.status == "queued":
                return {"name": worker, "status": "queued", "queue_position": existing.queue_position,
                        "message": f"Worker '{worker}' is already queued", "session": existing.to_dict()}
            if worker in SESSIONS and existing is None:
                raise HTTPException(status_code=409, detail=f"Worker '{worker}' is already starting")
            if _worker_name_taken(worker, session_id):
                worker = _next_free_worker_name(worker, session_id)
        slot_holders = sorted(
            n for n, s in SESSIONS.items()
            if s is None or (s is not None and s.status == "running" and n != worker)
        )
        running_count = len(slot_holders)
        display_holders = [f"{n} (starting)" if SESSIONS.get(n) is None else n for n in slot_holders]
        if running_count >= cap:
            if _queue_entry is not None:
                raise _QueueDeferred()
            if cap <= 0:
                detail = _budget_prefix(estimate, running_count, cap, display_holders, mode)
                _record_failed_spawn(worker, session_id, role_name, parent_name, model, mode, detail, expected_outputs)
                raise HTTPException(status_code=429, detail=detail)
            qw = QueuedWorker(
                worker, mode, model, task, session_id=session_id, role=role_name,
                parent=parent_name, output_files=expected_outputs,
            )
            SPAWN_QUEUE.append(qw)
            _refresh_queue_positions_locked()
            SESSIONS[worker] = qw
            queued_names = sorted(n for n, s in SESSIONS.items() if isinstance(s, QueuedWorker))
            prefix = _budget_prefix(estimate, running_count, cap, display_holders, mode)
            queued_result = {
                "name": worker,
                "status": "queued",
                "queue_position": qw.queue_position,
                "message": (
                    f"{prefix} Queued '{worker}' (position {qw.queue_position}; "
                    f"{len(queued_names)} queued). It will start automatically when a slot frees."
                ),
                "role": role_name,
                "parent": parent_name,
                "model": model,
                "mode": mode,
                "depth": depth,
                "expected_outputs": expected_outputs,
                "session": qw.to_dict(),
            }
        else:
            if _queue_entry is not None:
                if _queue_entry not in SPAWN_QUEUE:
                    raise _QueueCancelled()
                SPAWN_QUEUE.remove(_queue_entry)
                _refresh_queue_positions_locked()
            SESSIONS[worker] = None
    if queued_result is not None:
        if session_id and SESSION_ID_RE.match(session_id):
            meta = {"role": role_name, "parent": parent_name, "model": model, "mode": mode}
            if expected_outputs:
                meta["output_files"] = expected_outputs
            record_session_worker(session_id, worker, meta)
        return queued_result

    spawn_script = os.path.join(FRAMEWORK_ROOT, "swarm", "spawn.sh")
    argv = [spawn_script, worker, "--native", "--mode", mode, "--model", model]
    if parent_branch:
        argv.extend(["--base", parent_branch])
    if task:
        argv.extend(["--task", task])

    spawn_env = os.environ.copy()
    spawn_env["FACTORY_WORKSPACE"] = REPO_ROOT
    spawn_env["LM_STUDIO_HOST"] = LM_STUDIO_URL
    spawn_env["FACTORY_ROLE"] = role_name
    spawn_env["FACTORY_PARENT"] = parent_name
    spawn_env["FACTORY_DEPTH"] = str(depth)
    spawn_env["FACTORY_CAN_SPAWN"] = "1" if can_spawn else "0"
    spawn_env["FACTORY_ALLOWED_ROLES"] = ",".join(rcfg.get("can_spawn") or [])
    if session_id and SESSION_ID_RE.match(session_id):
        spawn_env["FACTORY_SESSION_ID"] = session_id

    master_fd = -1
    slave_fd = -1
    try:
        master_fd, slave_fd = pty.openpty()
        use_model(model)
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
        session_kwargs: dict[str, Any] = {
            "task": task, "session_id": session_id, "role": role_name, "parent": parent_name,
        }
        if expected_outputs:
            session_kwargs["output_files"] = expected_outputs
        session = WorkerSession(worker, mode, model, proc, master_fd, **session_kwargs)
        master_fd = -1
        with SESSIONS_LOCK:
            SESSIONS[worker] = session
        if session_id and SESSION_ID_RE.match(session_id):
            meta: dict[str, Any] = {"role": role_name, "parent": parent_name, "model": model, "mode": mode}
            if expected_outputs:
                meta["output_files"] = expected_outputs
            record_session_worker(session_id, worker, meta)
        try:
            import broker
            broker.ensure_started()
        except Exception:
            pass
        return {
            "name": worker,
            "message": f"Spawned sandboxed worker '{worker}' ({role_name}, {mode}, {model})",
            "role": role_name,
            "parent": parent_name,
            "model": model,
            "mode": mode,
            "depth": depth,
            "expected_outputs": expected_outputs,
            "session": session.to_dict(),
        }
    except Exception as exc:
        with SESSIONS_LOCK:
            SESSIONS.pop(worker, None)
        if slave_fd >= 0:
            os.close(slave_fd)
        if master_fd >= 0:
            os.close(master_fd)
        _record_failed_spawn(worker, session_id, role_name, parent_name, model, mode, exc, expected_outputs)
        raise HTTPException(status_code=500, detail=f"Failed to spawn worker: {exc}")


def drain_queue() -> list[str]:
    """Start queued spawn requests in FIFO order while slots are free. Safe to call anytime."""
    started: list[str] = []
    with _DRAIN_LOCK:
        while True:
            with SESSIONS_LOCK:
                if not SPAWN_QUEUE:
                    return started
                entry = SPAWN_QUEUE[0]
                if entry.parent != "orchestrator":
                    parent = SESSIONS.get(entry.parent)
                    if parent is None or parent.status not in ("running", "waiting"):
                        _remove_queued_locked(entry)
                        _mark_queued_failed(entry, f"requester '{entry.parent}' is no longer running")
                        continue
            try:
                start_worker_session(
                    entry.name, entry.mode, entry.model, entry.task,
                    session_id=entry.session_id, role=entry.role, parent=entry.parent,
                    output_files=entry.output_files, _queue_entry=entry,
                )
            except _QueueDeferred:
                return started
            except _QueueCancelled:
                continue
            except HTTPException as exc:
                with SESSIONS_LOCK:
                    _remove_queued_locked(entry)
                _mark_queued_failed(entry, str(exc.detail))
                continue
            except Exception as exc:
                with SESSIONS_LOCK:
                    _remove_queued_locked(entry)
                _mark_queued_failed(entry, str(exc))
                continue
            started.append(entry.name)
        return started

def _completed_worker_record(worker: str, session_id: str = "") -> dict[str, Any] | None:
    if isinstance(session_id, str) and SESSION_ID_RE.match(session_id):
        try:
            datasets = [read_session(session_id)]
        except HTTPException:
            datasets = []
    else:
        datasets = list_disk_sessions()
    for data in datasets:
        completed = data.get("completed_workers")
        if not isinstance(completed, list):
            continue
        for rec in reversed(completed):
            if isinstance(rec, dict) and rec.get("name") == worker:
                return rec
    return None


def _missing_branch_message(worker: str, session_id: str = "") -> tuple[int, dict[str, Any]]:
    branch = f"worker/{worker}"
    rec = _completed_worker_record(worker, session_id)
    if isinstance(rec, dict):
        merged_into = rec.get("merged_into")
        if not merged_into and rec.get("status") == "merged":
            summary = str(rec.get("summary") or "")
            parent = str(rec.get("parent") or "orchestrator")
            if "Merged into main" in summary:
                merged_into = "main"
            elif parent and parent != "orchestrator":
                merged_into = parent
        if merged_into == "main":
            files = rec.get("files") if isinstance(rec.get("files"), list) else []
            return 200, {"message": f"Worker '{worker}' was already merged into main", "files": files}
        if merged_into:
            return 404, {
                "error": (
                    f"Worker '{worker}' was already merged into parent worker '{merged_into}'. "
                    f"Merge '{merged_into}' instead to bring its work into main"
                )
            }
    return 404, {
        "error": (
            f"Branch {branch} not found: worker '{worker}' was never spawned or failed to spawn. "
            "Call list_workers to see existing workers"
        )
    }


def merge_worker_branch(worker: str, session_id: str = "", auto_commit_dirty: bool = True) -> tuple[int, dict[str, Any]]:
    """Merge worker/<name> into main, clean its worktree + branch, and record session ownership."""
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        return 400, {"error": "Invalid worker name"}
    branch = f"worker/{worker}"
    with SESSIONS_LOCK:
        live = SESSIONS.get(worker)
        if worker in SESSIONS and (live is None or live.status in ("running", "waiting", "queued")):
            state = "queued" if live is not None and live.status == "queued" else "running"
            return 409, {"error": f"Worker '{worker}' is still {state}. Wait for it to finish or stop it before merging"}
    if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        return _missing_branch_message(worker, session_id)
    cur = run_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if cur != "main":
        return 409, {"error": f"Checkout main first (currently on {cur})"}
    if not auto_commit_dirty and run_git("status", "--porcelain").stdout.strip():
        return 409, {"error": "Main working tree has uncommitted changes"}

    poison = _branch_poisoned_path(branch)
    if poison:
        return 409, {"error": f"Refusing to merge {branch}: {poison} is a file, but a session files path must be a directory"}

    wt_path = os.path.join(REPO_ROOT, ".worktrees", worker)
    if auto_commit_dirty and os.path.isdir(wt_path):
        entries = _git_status_entries(wt_path)
        poison = poisoned_session_files_path(p for _, p in entries)
        if poison:
            return 409, {"error": f"Refusing to merge {branch}: {poison} is a file, but a session files path must be a directory"}
        if entries:
            _stage_and_commit(wt_path, f"chore: save work from {worker}", _checkpoint_skip_paths(wt_path, entries))

    touched_out = run_git("diff", "--name-only", f"HEAD...{branch}").stdout.splitlines()
    touched_files = [ln.strip() for ln in touched_out if ln.strip()]
    merge_trace = _branch_activity(worker)
    prior_rec = _completed_worker_record(worker, session_id) or {}
    res = run_git("merge", "--no-edit", branch)
    if res.returncode != 0:
        if run_git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
            run_git("merge", "--abort")
        return 409, {"error": res.stderr.strip() or res.stdout.strip()}

    if os.path.isdir(wt_path):
        clean_env = os.environ.copy()
        clean_env["FACTORY_WORKSPACE"] = REPO_ROOT
        subprocess.run(
            [os.path.join(FRAMEWORK_ROOT, "swarm", "cleanup.sh"), worker, "--force"],
            cwd=REPO_ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    run_git("worktree", "prune")
    deleted = run_git("branch", "-d", branch)
    with SESSIONS_LOCK:
        prev_sess = SESSIONS.pop(worker, None)

    owner_sid = session_id or (prev_sess.session_id if prev_sess else "")
    prefix = f"sessions/{owner_sid}/files/" if owner_sid else ""
    rel_files: list[str] = []
    for f in touched_files:
        if f in ("BOARD.md",) or f.startswith("."):
            continue
        if prefix and f.startswith(prefix):
            rel_files.append(f[len(prefix):])
        elif owner_sid and SESSION_ID_RE.match(owner_sid):
            # Mirror files written outside sessions/<sid>/files/ (e.g. via shell) into the session folder
            src = os.path.join(REPO_ROOT, f)
            if os.path.isfile(src) and not os.path.islink(src):
                try:
                    dst = safe_session_file_path(owner_sid, f, must_exist=False)
                    parent = os.path.dirname(dst)
                    if os.path.exists(parent) and not os.path.isdir(parent):
                        raise HTTPException(status_code=409, detail="Parent path is not a directory")
                    os.makedirs(parent, exist_ok=True)
                    if os.path.isdir(dst):
                        raise HTTPException(status_code=409, detail="Target path is a directory")
                    shutil.copy2(src, dst)
                    rel_files.append(f)
                except (HTTPException, OSError):
                    pass
        else:
            rel_files.append(f)
    if owner_sid and SESSION_ID_RE.match(owner_sid):
        info = session_worker_meta(owner_sid).get(worker, {})
        role_name = getattr(prev_sess, "role", None) or info.get("role") or GENERAL_ROLE
        parent_name = getattr(prev_sess, "parent", None) or info.get("parent") or "orchestrator"
        model_name = (getattr(prev_sess, "model", "") if prev_sess else "") or info.get("model") or ""
        record_session_worker(owner_sid, worker, {"role": role_name, "parent": parent_name, "model": model_name})
        expected_outputs = list(
            getattr(prev_sess, "expected_outputs", None) or prior_rec.get("expected_outputs") or info.get("output_files") or []
        )
        missing_outputs = list(
            getattr(prev_sess, "missing_outputs", None) or prior_rec.get("missing_outputs") or []
        )
        empty_outputs = list(
            getattr(prev_sess, "empty_outputs", None) or prior_rec.get("empty_outputs") or []
        )
        record_completed_worker(owner_sid, {
            "name": worker,
            "role": role_name,
            "parent": parent_name,
            "model": model_name,
            "mode": prev_sess.mode if prev_sess else (prior_rec.get("mode") or info.get("mode") or "light"),
            "status": "merged",
            "merge_status": "merged",
            "state": "merged",
            "stranded": False,
            "merged_into": "main",
            "exit_code": prev_sess.exit_code if prev_sess else (prior_rec.get("exit_code") if prior_rec.get("exit_code") is not None else 0),
            "exit_reason": "merged",
            "elapsed_sec": int((prev_sess.finished_at or time.time()) - prev_sess.started_at) if prev_sess else 0,
            "task": (prev_sess.task if prev_sess else (prior_rec.get("task") or ""))[:400],
            "summary": ("\n".join(prev_sess.output_lines)[-1200:] if prev_sess else "") or f"Merged into main ({len(rel_files)} file(s))",
            "events": list(prev_sess.events)[-30:] if prev_sess else list(prior_rec.get("events") or [])[-30:],
            "reasoning": ("\n".join(prev_sess.reasoning_lines)[-4000:] if prev_sess else (prior_rec.get("reasoning") or "")),
            "files": rel_files,
            "commits": merge_trace["commits"],
            "commit": merge_trace["commit"],
            "expected_outputs": expected_outputs,
            "missing_outputs": missing_outputs,
            "empty_outputs": empty_outputs,
            "finished_at": time.time(),
        })
    msg = f"Merged {branch} into main and cleaned up worktree and branch"
    if deleted.returncode != 0:
        msg = f"Merged {branch} into main, but could not delete the branch: {deleted.stderr.strip()}"
    return 200, {"message": msg, "files": rel_files}


def checkpoint_worktree(worker: str, reason: str) -> bool:
    """Commit any uncommitted files in a worker worktree before spawning a child or merging."""
    wt = os.path.join(REPO_ROOT, ".worktrees", worker)
    if not os.path.isdir(wt):
        return False
    entries = _git_status_entries(wt)
    if not entries:
        return False
    skipped = _checkpoint_skip_paths(wt, entries)
    return _stage_and_commit(wt, f"chore: {reason}", skipped)


def _relative_session_files(owner_sid: str, files: list[str]) -> list[str]:
    prefix = f"sessions/{owner_sid}/files/" if owner_sid else ""
    out: list[str] = []
    for f in files:
        if not f or f == "BOARD.md" or f.startswith("."):
            continue
        out.append(f[len(prefix):] if prefix and f.startswith(prefix) else f)
    return out


def _children_of(sid: str, parent: str) -> list[str]:
    meta = session_worker_meta(sid) if sid and SESSION_ID_RE.match(sid) else {}
    return sorted(n for n, info in meta.items() if info.get("parent") == parent)


def merge_child_into_parent(child: str, parent: str, session_id: str = "") -> tuple[int, dict[str, Any]]:
    """Merge a finished child branch into its parent's worktree, then clean up the child."""
    if not isinstance(child, str) or not WORKER_RE.match(child):
        return 400, {"error": "Invalid child worker name"}
    if not isinstance(parent, str) or not WORKER_RE.match(parent):
        return 400, {"error": "Invalid parent worker name"}
    owner_sid = session_id if isinstance(session_id, str) and SESSION_ID_RE.match(session_id) else ""
    with SESSIONS_LOCK:
        child_live = SESSIONS.get(child)
        parent_live = SESSIONS.get(parent)
    if child in SESSIONS and (child_live is None or child_live.status in ("running", "waiting", "queued")):
        state = "queued" if child_live is not None and child_live.status == "queued" else "running"
        return 409, {"error": f"Child '{child}' is still {state}. Wait for it to finish before merging"}
    if parent_live is None or parent_live.status not in ("running", "waiting"):
        return 409, {"error": f"Parent worker '{parent}' is not live"}
    child_branch = f"worker/{child}"
    if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{child_branch}").returncode != 0:
        return 404, {"error": f"Branch {child_branch} not found"}
    parent_wt = os.path.join(REPO_ROOT, ".worktrees", parent)
    if not os.path.isdir(parent_wt):
        return 409, {"error": f"Parent worktree for '{parent}' not found"}

    poison = _branch_poisoned_path(child_branch)
    if poison:
        return 409, {"error": f"Refusing to merge {child_branch}: {poison} is a file, but a session files path must be a directory"}
    child_wt = os.path.join(REPO_ROOT, ".worktrees", child)
    if os.path.isdir(child_wt):
        poison = _worktree_poisoned_path(child_wt)
        if poison:
            return 409, {"error": f"Refusing to merge {child_branch}: {poison} is a file, but a session files path must be a directory"}

    checkpoint_worktree(child, f"checkpoint {child} before merging into {parent}")
    checkpoint_worktree(parent, f"checkpoint {parent} before merging {child}")
    before = subprocess.run(["git", "-C", parent_wt, "rev-parse", "HEAD"], capture_output=True, text=True, check=False, timeout=10).stdout.strip()
    res = subprocess.run(
        ["git", "-C", parent_wt, "-c", "commit.gpgsign=false", "merge", "--no-edit", child_branch],
        capture_output=True, text=True, check=False, timeout=30,
    )
    if res.returncode != 0:
        unmerged = subprocess.run(
            ["git", "-C", parent_wt, "diff", "--name-only", "--diff-filter=U"],
            capture_output=True, text=True, check=False, timeout=10,
        ).stdout.splitlines()
        subprocess.run(["git", "-C", parent_wt, "merge", "--abort"], capture_output=True, text=True, check=False, timeout=15)
        files = ", ".join(f.strip() for f in unmerged if f.strip()) or "unknown files"
        return 409, {"error": f"Merging {child} into {parent} hit conflicts ({files}); resolve or report them to the Orchestrator"}

    after = subprocess.run(["git", "-C", parent_wt, "rev-parse", "HEAD"], capture_output=True, text=True, check=False, timeout=10).stdout.strip()
    touched: list[str] = []
    if before and after and before != after:
        touched = [ln.strip() for ln in subprocess.run(
            ["git", "-C", parent_wt, "diff", "--name-only", before, after],
            capture_output=True, text=True, check=False, timeout=10,
        ).stdout.splitlines() if ln.strip()]

    child_trace = _branch_activity(child)
    child_wt = os.path.join(REPO_ROOT, ".worktrees", child)
    warnings: list[str] = []
    if os.path.isdir(child_wt):
        clean_env = os.environ.copy()
        clean_env["FACTORY_WORKSPACE"] = REPO_ROOT
        clean = subprocess.run(
            [os.path.join(FRAMEWORK_ROOT, "swarm", "cleanup.sh"), child, "--force"],
            cwd=REPO_ROOT, env=clean_env, capture_output=True, text=True, check=False, timeout=20,
        )
        if clean.returncode != 0:
            warnings.append(f"child worktree cleanup failed: {(clean.stderr or clean.stdout).strip()[:200]}")
    run_git("worktree", "prune")
    deleted = run_git("branch", "-D", child_branch)
    if deleted.returncode != 0:
        warnings.append(f"child branch cleanup failed: {(deleted.stderr or deleted.stdout).strip()[:200]}")
    with SESSIONS_LOCK:
        prev_sess = SESSIONS.pop(child, None)

    info = session_worker_meta(owner_sid).get(child, {}) if owner_sid else {}
    role_name = getattr(prev_sess, "role", None) or info.get("role") or GENERAL_ROLE
    model_name = (getattr(prev_sess, "model", "") if prev_sess else "") or info.get("model") or ""
    rel_files = _relative_session_files(owner_sid, touched)
    if owner_sid:
        record_session_worker(owner_sid, child, {"role": role_name, "parent": parent, "model": model_name})
        record_completed_worker(owner_sid, {
            "name": child,
            "role": role_name,
            "parent": parent,
            "model": model_name,
            "mode": prev_sess.mode if prev_sess else (info.get("mode") or "light"),
            "status": "merged",
            "merge_status": "merged",
            "state": "merged",
            "stranded": False,
            "merged_into": parent,
            "exit_code": prev_sess.exit_code if prev_sess else 0,
            "exit_reason": "merged",
            "elapsed_sec": int((prev_sess.finished_at or time.time()) - prev_sess.started_at) if prev_sess else 0,
            "task": (prev_sess.task if prev_sess else "")[:400],
            "summary": ("\n".join(prev_sess.output_lines)[-1200:] if prev_sess else "") or f"Merged into {parent}",
            "events": list(prev_sess.events)[-30:] if prev_sess else [],
            "reasoning": ("\n".join(prev_sess.reasoning_lines)[-4000:] if prev_sess else ""),
            "files": rel_files,
            "commits": child_trace["commits"],
            "commit": child_trace["commit"],
            "expected_outputs": list(getattr(prev_sess, "expected_outputs", None) or info.get("output_files") or []),
            "missing_outputs": list(getattr(prev_sess, "missing_outputs", None) or []),
            "empty_outputs": list(getattr(prev_sess, "empty_outputs", None) or []),
            "finished_at": time.time(),
        })
        shutil.rmtree(os.path.join(session_dir(owner_sid), ".control", child), ignore_errors=True)
    result: dict[str, Any] = {"merged": True, "name": child, "parent": parent, "files": rel_files, "message": f"Merged {child} into {parent}"}
    if warnings:
        result["warning"] = "; ".join(warnings)
    return 200, result


def delete_session_and_resources(sid: str) -> dict[str, Any]:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session id")
    with ORCHESTRATOR_LOCK:
        if ACTIVE_RUN is not None and ACTIVE_RUN.session_id == sid:
            raise HTTPException(status_code=409, detail="Stop the active Orchestrator before deleting this session")

    sdir = session_dir(sid)
    workers = sorted(w for w in session_worker_names(sid) if WORKER_RE.match(w))
    with SESSIONS_LOCK:
        for entry in list(SPAWN_QUEUE):
            if entry.session_id == sid or entry.name in workers:
                _remove_queued_locked(entry)
    removed_workers: list[str] = []
    for w in workers:
        with SESSIONS_LOCK:
            sess = SESSIONS.get(w)
        if sess is not None:
            with sess._lock:
                sess.session_id = ""
            if sess.status in ("running", "waiting"):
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

    with SESSION_FILE_LOCK:
        if os.path.isdir(sdir) and not os.path.islink(sdir):
            shutil.rmtree(sdir, ignore_errors=True)
    drain_queue()

    return {"deleted": sid, "removed_workers": removed_workers}


def cleanup_worker_control(sid: str, worker: str) -> None:
    if isinstance(sid, str) and SESSION_ID_RE.match(sid) and isinstance(worker, str) and WORKER_RE.match(worker):
        shutil.rmtree(os.path.join(session_dir(sid), ".control", worker), ignore_errors=True)


def _descendants_postorder(sid: str, root: str) -> list[str]:
    """Direct and indirect descendants of root, deepest first (children before parents)."""
    meta = session_worker_meta(sid) if sid and SESSION_ID_RE.match(sid) else {}
    out: list[str] = []
    seen: set[str] = set()

    def walk(name: str) -> None:
        for child in sorted(n for n, info in meta.items() if info.get("parent") == name):
            if child in seen:
                continue
            seen.add(child)
            walk(child)
            out.append(child)

    walk(root)
    return out


def stop_worker(worker: str, session_id: str = "") -> bool:
    """Stop a worker (or cancel a queued one) and its live descendants. False if nothing is live."""
    if not isinstance(worker, str) or not WORKER_RE.match(worker):
        return False
    with SESSIONS_LOCK:
        sess = SESSIONS.get(worker)
    if sess is None:
        return False
    sid = session_id or getattr(sess, "session_id", "")
    for name in [*_descendants_postorder(sid, worker), worker]:
        with SESSIONS_LOCK:
            target = SESSIONS.get(name)
            if isinstance(target, QueuedWorker):
                _remove_queued_locked(target)
                continue
        if target is not None and target.status in ("running", "waiting"):
            target.stop(wait_timeout=1.5)
    drain_queue()
    return True


def stop_workers(sid: str) -> list[str]:
    names = active_worker_names(sid)
    with SESSIONS_LOCK:
        to_stop = [n for n, s in SESSIONS.items() if n in names and s is not None]
        cancelled = [n for n, s in SESSIONS.items() if n in names and isinstance(s, QueuedWorker)]
        for name in cancelled:
            _remove_queued_locked(SESSIONS[name])
    meta = session_worker_meta(sid)

    def depth(name: str) -> int:
        d = 1
        cur = name
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            cur = meta.get(cur, {}).get("parent", "orchestrator")
            if cur and cur != "orchestrator":
                d += 1
        return d

    stopped: list[str] = list(cancelled)
    for name in sorted([n for n in to_stop if n not in cancelled], key=depth, reverse=True):
        with SESSIONS_LOCK:
            sess = SESSIONS.get(name)
        if sess is not None and sess.status in ("running", "waiting"):
            sess.stop(wait_timeout=1.5)
            stopped.append(name)
    if stopped:
        drain_queue()
    return stopped

def stop_all_for_session(sid: str) -> dict[str, Any]:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session_id")

    with ORCHESTRATOR_LOCK:
        run = ACTIVE_RUN if ACTIVE_RUN is not None and ACTIVE_RUN.session_id == sid else None
    if run is not None:
        run.stop()
        run.finished.wait(10)
    stopped = stop_workers(sid)
    if run is not None and not run.finished.is_set():
        raise HTTPException(status_code=409, detail="Stopping: the Orchestrator is finishing its current step")
    unloaded = unload_idle_lm_studio_models(sid, tuple(stopped))
    msg = f"Stopped Orchestrator and {len(stopped)} subagent(s)" if stopped else "Stopped Orchestrator"
    if unloaded:
        msg += " (unloaded LM Studio memory)"
    return {"session_id": sid, "stopped_workers": stopped, "unloaded_models": unloaded, "message": msg}
