"""Self-contained per-session storage (sessions/<id>/session.json, board.md, files/) and private GitHub sync."""

import asyncio
import datetime
import fcntl
import json
import os
import re
import shutil
import threading
import time
from typing import Any

import httpx
from fastapi import HTTPException

import lm_studio
from config import (
    BOARD_MAX_LINES,
    DEFAULT_MODEL,
    MAX_FILE_BYTES,
    LM_STUDIO_URL,
    REPO_ROOT,
    SESSION_ID_RE,
    WORKER_RE,
    atomic_write,
    resolve_model,
    run_git,
    ensure_session_files_dir,
    repair_session_files_dir,
    session_dir,
    sessions_root,
    use_model,
    vault_refusal,
)

SESSION_FILE_LOCK = threading.Lock()
BOARD_LOCK = threading.Lock()
SYNC_LOCK = threading.Lock()
RECONCILE_LOCK = threading.Lock()
RECONCILE_SUMMARY: dict[str, Any] = {"repaired": [], "errors": [], "cleanup_candidates": [], "unmerged": []}
RECONCILE_REPAIRS: dict[str, dict[str, Any]] = {}


def reconcile_summary() -> dict[str, Any]:
    with RECONCILE_LOCK:
        return json.loads(json.dumps(RECONCILE_SUMMARY))


def _worktree_map() -> dict[str, str]:
    out = run_git("worktree", "list", "--porcelain").stdout
    mapping: dict[str, str] = {}
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip()
        elif line.startswith("branch refs/heads/") and path:
            mapping[line[len("branch refs/heads/") :].strip()] = path
    return mapping


def reconcile_workspace(session_id: str = "") -> dict[str, Any]:
    """Repair broken session files dirs and report merged/unmerged worker branches. Never deletes work."""
    repaired: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    cleanup: list[dict[str, Any]] = []
    unmerged: list[dict[str, Any]] = []
    sroot = sessions_root()
    live_sessions: set[str] = set()
    if os.path.isdir(sroot):
        for sid in sorted(os.listdir(sroot)):
            sdir = os.path.join(sroot, sid)
            if not SESSION_ID_RE.match(sid) or not os.path.isdir(sdir) or os.path.islink(sdir):
                continue
            live_sessions.add(sid)
            report = repair_session_files_dir(sid)
            if not report.get("ok"):
                errors.append({"session_id": sid, "error": report.get("error") or "Could not repair session files directory"})
            elif report.get("repaired"):
                entry = {
                    "session_id": sid,
                    "action": "recovered",
                    "recovered": report.get("recovered"),
                    "message": report.get("message") or f"repaired sessions/{sid}/files",
                }
                repaired.append(entry)
                RECONCILE_REPAIRS[sid] = entry
            elif report.get("created"):
                entry = {
                    "session_id": sid,
                    "action": "created",
                    "recovered": None,
                    "message": report.get("message") or f"created sessions/{sid}/files/",
                }
                repaired.append(entry)
                RECONCILE_REPAIRS[sid] = entry
    with RECONCILE_LOCK:
        for sid in list(RECONCILE_REPAIRS):
            if sid not in live_sessions:
                RECONCILE_REPAIRS.pop(sid, None)
        reported = {item["session_id"] for item in repaired}
        for sid, entry in RECONCILE_REPAIRS.items():
            if sid not in reported:
                repaired.append(dict(entry))
    if run_git("rev-parse", "--verify", "--quiet", "main").returncode == 0:
        wts = _worktree_map()
        refs = run_git("for-each-ref", "--format=%(refname:short)", "refs/heads/worker/*").stdout.splitlines()
        for name in sorted(r.strip() for r in refs if r.strip()):
            worktree = wts.get(name)
            if run_git("merge-base", "--is-ancestor", name, "main").returncode == 0:
                message = f"worker branch {name} is fully merged into main and is a cleanup candidate"
                if worktree:
                    message += f"; remove stale worktree {worktree} and branch {name} to clean up"
                cleanup.append({"branch": name, "merged": True, "worktree": worktree, "message": message})
                continue
            ahead = int(run_git("rev-list", "--count", f"main..{name}").stdout.strip() or 0)
            commits = [ln.strip() for ln in run_git("log", "--oneline", f"main..{name}").stdout.splitlines() if ln.strip()]
            files = [ln.strip() for ln in run_git("diff", "--name-only", f"main...{name}").stdout.splitlines() if ln.strip()]
            unmerged.append({
                "branch": name,
                "merged": False,
                "ahead": ahead,
                "commits": commits,
                "files": files,
                "worktree": worktree,
            })
    summary = {"repaired": repaired, "errors": errors, "cleanup_candidates": cleanup, "unmerged": unmerged}
    with RECONCILE_LOCK:
        RECONCILE_SUMMARY.clear()
        RECONCILE_SUMMARY.update(summary)
    return summary


def _session_json_path(sid: str) -> str:
    return os.path.join(session_dir(sid), "session.json")


def _migrate_legacy_sessions_unlocked() -> None:
    """One-time migration of legacy flat sessions/<id>.json + <id>.board.md into sessions/<id>/."""
    sroot = sessions_root()
    if not os.path.isdir(sroot):
        return
    for name in list(os.listdir(sroot)):
        if not name.endswith(".json"):
            continue
        sid = name[:-5]
        if not SESSION_ID_RE.match(sid):
            continue
        old_json = os.path.join(sroot, name)
        if os.path.islink(old_json) or not os.path.isfile(old_json):
            continue
        sdir = os.path.join(sroot, sid)
        os.makedirs(sdir, exist_ok=True)
        new_json = os.path.join(sdir, "session.json")
        if not os.path.exists(new_json):
            shutil.move(old_json, new_json)
        else:
            os.remove(old_json)
        old_board = os.path.join(sroot, f"{sid}.board.md")
        new_board = os.path.join(sdir, "board.md")
        if os.path.isfile(old_board) and not os.path.islink(old_board) and not os.path.exists(new_board):
            shutil.move(old_board, new_board)


def heuristic_title(prompt: str) -> str:
    text = re.sub(r"\s+", " ", (prompt or "").strip())
    text = re.sub(
        r"^(you are (the )?(orchestrator|coordinator)(\s+of(\s+(a|an|the))?)?(\s+[^.,:]+?)?[.,:\s]+|act as [^.,:]+[.,:\s]*|please\s+)",
        "",
        text,
        flags=re.I,
    ).strip()
    text = re.sub(r"^(of\s+(a|an|the)\s+|of\s+|a\s+|an\s+|the\s+)", "", text, flags=re.I).strip()
    words = [w for w in re.split(r"[\s/`*_#]+", text) if w]
    title = " ".join(words[:5]).strip(" .,:;-\"'")
    return title[:44] if title else "Orchestrator"


def list_disk_sessions() -> list[dict[str, Any]]:
    with SESSION_FILE_LOCK:
        _migrate_legacy_sessions_unlocked()
        sroot = sessions_root()
        if not os.path.isdir(sroot):
            return []
        out: list[dict[str, Any]] = []
        for entry in sorted(os.listdir(sroot)):
            if not SESSION_ID_RE.match(entry):
                continue
            full = os.path.join(sroot, entry, "session.json")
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


def _read_session_unlocked(sid: str) -> dict[str, Any]:
    ensure_session_files_dir(sid)
    target = _session_json_path(sid)
    data: dict[str, Any] = {
        "id": sid,
        "title": "Orchestrator",
        "updated_at": time.time(),
        "intake_done": False,
        "messages": [],
        "workers": [],
        "completed_workers": [],
        "worker_meta": {},
        "plan": None,
    }
    if os.path.isfile(target) and not os.path.islink(target):
        try:
            with open(target, encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError("session.json is not an object")
            data.update(loaded)
        except ValueError:
            # The next write would replace the damaged file for good, so keep a copy to recover from.
            os.replace(target, f"{target}.corrupt-{int(time.time())}")
    return data


def _write_session_unlocked(sid: str, data: dict[str, Any]) -> None:
    sdir = session_dir(sid)
    os.makedirs(sdir, exist_ok=True)
    ensure_session_files_dir(sid)
    target = os.path.join(sdir, "session.json")
    atomic_write(target, json.dumps(data, indent=2))


def recorded_workers(sid: str) -> list[str]:
    with SESSION_FILE_LOCK:
        return [w for w in (_read_session_unlocked(sid).get("workers") or []) if isinstance(w, str)]


def _clean_meta(meta: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(meta, dict):
        for key in ("role", "parent", "model"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                out[key] = value.strip()[:80]
    return out


def worker_meta(sid: str) -> dict[str, dict[str, str]]:
    """Per-worker role/parent/model metadata for a session, keyed by worker name."""
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return {}
    with SESSION_FILE_LOCK:
        raw = _read_session_unlocked(sid).get("worker_meta")
    if not isinstance(raw, dict):
        return {}
    return {str(k): _clean_meta(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}


def record_session_worker(sid: str, worker: str, meta: dict[str, Any] | None = None) -> None:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid) or not WORKER_RE.match(worker):
        return
    with SESSION_FILE_LOCK:
        data = _read_session_unlocked(sid)
        w_list = [str(w) for w in (data.get("workers") or []) if isinstance(w, str)]
        if worker not in w_list:
            w_list.append(worker)
        all_meta = data.get("worker_meta") if isinstance(data.get("worker_meta"), dict) else {}
        current = _clean_meta(all_meta.get(worker) if isinstance(all_meta.get(worker), dict) else None)
        incoming = _clean_meta(meta)
        merged = {**current, **incoming}
        if not merged:
            merged = {"role": "general", "parent": "orchestrator"}
        all_meta[worker] = merged
        data["workers"] = w_list
        data["worker_meta"] = all_meta
        data["updated_at"] = time.time()
        _write_session_unlocked(sid, data)


def record_plan(sid: str, plan: dict[str, Any] | None) -> None:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return
    with SESSION_FILE_LOCK:
        data = _read_session_unlocked(sid)
        data["plan"] = plan
        data["updated_at"] = time.time()
        _write_session_unlocked(sid, data)


def read_plan(sid: str) -> dict[str, Any] | None:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return None
    with SESSION_FILE_LOCK:
        plan = _read_session_unlocked(sid).get("plan")
    return plan if isinstance(plan, dict) else None


def record_completed_worker(sid: str, summary: dict[str, Any]) -> None:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return
    w_name = str(summary.get("name", ""))
    if not WORKER_RE.match(w_name):
        return
    with SESSION_FILE_LOCK:
        data = _read_session_unlocked(sid)
        w_list = [str(w) for w in (data.get("workers") or []) if isinstance(w, str)]
        if w_name not in w_list:
            w_list.append(w_name)
        completed = [c for c in (data.get("completed_workers") or []) if isinstance(c, dict) and c.get("name") != w_name]
        completed.append(summary)
        data["workers"] = w_list
        data["completed_workers"] = completed[-40:]
        data["updated_at"] = time.time()
        _write_session_unlocked(sid, data)


def clean_chat(raw: list[Any]) -> list[dict[str, Any]]:
    clean = []
    if len(raw) > 500:
        raw = [raw[0], *raw[-499:]]  # the first message holds the goal
    for m in raw:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            entry: dict[str, Any] = {"role": m["role"], "content": m["content"]}
            if isinstance(m.get("updates"), list):
                entry["updates"] = [str(u)[:300] for u in m["updates"][-50:]]
            clean.append(entry)
    return clean


def read_session(sid: str) -> dict[str, Any]:
    if not os.path.isfile(_session_json_path(sid)):
        raise HTTPException(status_code=404, detail="Session not found")
    reconcile_workspace(sid)
    with SESSION_FILE_LOCK:
        return _read_session_unlocked(sid)


def save_run(sid: str, messages: list[dict[str, Any]], running: bool) -> None:
    """Save a run's chat. `running` stays set if the server dies, which shows that the run was cut off."""
    with SESSION_FILE_LOCK:
        data = _read_session_unlocked(sid)
        data.update(messages=clean_chat(messages), running=running, intake_done=True, updated_at=time.time())
        _write_session_unlocked(sid, data)


def save_disk_session(session: dict[str, Any]) -> dict[str, Any]:
    sid = session.get("id")
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session id")
    title = str(session.get("title", "Orchestrator"))[:80]
    raw_msgs = session.get("messages")
    if raw_msgs is not None and not isinstance(raw_msgs, list):
        raise HTTPException(status_code=400, detail="messages must be a list")
    with SESSION_FILE_LOCK:
        prev = _read_session_unlocked(sid)
        clean_msgs = prev["messages"] if raw_msgs is None else clean_chat(raw_msgs)
        workers = [str(w) for w in (prev.get("workers") or []) if isinstance(w, str)]
        completed = [c for c in (prev.get("completed_workers") or []) if isinstance(c, dict)]
        for w in (session.get("workers") or []):
            if isinstance(w, str) and WORKER_RE.match(w) and w not in workers:
                workers.append(w)
        intake_done = bool(session.get("intake_done", prev.get("intake_done", False))) or bool(clean_msgs)
        worker_meta_prev = prev.get("worker_meta") if isinstance(prev.get("worker_meta"), dict) else {}
        record = {
            "id": sid,
            "title": title,
            "updated_at": time.time(),
            "intake_done": intake_done,
            # A save without messages comes from the active run, so keep a crash's running flag only then.
            "running": bool(prev.get("running")) and raw_msgs is None,
            "messages": clean_msgs,
            "workers": workers,
            "worker_meta": worker_meta_prev,
            "completed_workers": completed[-40:],
            "plan": prev.get("plan"),
        }
        _write_session_unlocked(sid, record)
    return record


async def generate_session_title(sid: str, prompt: str, model_id: str) -> str:
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session id")
    title = heuristic_title(prompt)
    model = resolve_model(model_id)
    if prompt:
        ensured = await asyncio.to_thread(lm_studio.ensure_model, model)
        if isinstance(ensured, dict) and ensured.get("model"):
            model = str(ensured["model"])
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    f"{LM_STUDIO_URL}/v1/chat/completions",
                    json={
                        "model": use_model(model),
                        "stream": False,
                        "messages": [
                            {
                                "role": "system",
                                "content": "Generate a concise 3 to 5 word title summarizing the user's goal. Return ONLY the title with no quotes, no markdown, and no trailing punctuation.",
                            },
                            {"role": "user", "content": prompt[:1200]},
                        ],
                        "max_tokens": 128,
                    },
                )
                if resp.status_code == 200:
                    choices = resp.json().get("choices") or []
                    raw_t = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                    first_line = raw_t.splitlines()[0] if raw_t else ""
                    cleaned = re.sub(r"^[\"'`*#:\-\s]+|[\"'`*#.,:;!\s]+$", "", first_line).strip()
                    if 2 <= len(cleaned) <= 48:
                        title = cleaned
        except Exception:
            pass
    with SESSION_FILE_LOCK:
        target = _session_json_path(sid)
        if os.path.isfile(target) and not os.path.islink(target):
            data = _read_session_unlocked(sid)
            data["title"] = title
            _write_session_unlocked(sid, data)
    return title


def sync_private_vault(reason: str = "update sessions") -> dict[str, Any]:
    with SYNC_LOCK:
        refusal = vault_refusal(fresh=True)
        if refusal:
            raise HTTPException(status_code=403, detail=refusal)
        paths = [
            p
            for p in ("sessions", "BOARD.md")
            if os.path.exists(os.path.join(REPO_ROOT, p)) or run_git("ls-files", "--", p).stdout.strip()
        ]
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
        sdir = session_dir(session_id)
        os.makedirs(sdir, exist_ok=True)
        return os.path.join(sdir, "board.md")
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
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(line)
        text = read_board_text(session_id)
    if len(text.splitlines()) > BOARD_MAX_LINES:
        compact_board_sync(session_id=session_id)
    return line.strip()


def summarize(model_name: str, instruction: str, entries: list[str], timeout: float = 60.0) -> str:
    """Summarize every entry, in chunks that fit the context window. Raises if the model returns nothing."""
    ensured = lm_studio.ensure_model(model_name)
    if isinstance(ensured, dict) and ensured.get("model"):
        model_name = str(ensured["model"])
    chunks = [""]
    for entry in entries:
        if chunks[-1] and len(chunks[-1]) + len(entry) > 12000:
            chunks.append("")
        chunks[-1] += entry + "\n\n"
    summary = ""
    for chunk in chunks:
        content = f"Summary so far:\n{summary}\n\nAdd these newer entries to it:\n{chunk}" if summary else chunk
        resp = httpx.post(
            f"{LM_STUDIO_URL}/v1/chat/completions",
            json={
                "model": use_model(model_name),
                "stream": False,
                "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": content}],
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or []
        summary = ((choices[0].get("message") or {}).get("content", "") if choices else "").strip()
        if not summary:
            raise ValueError("The model returned an empty summary")
    return summary


def compact_board_sync(model_name: str = DEFAULT_MODEL, session_id: str = "") -> str:
    p = board_path(session_id)
    if not os.path.isfile(p):
        return ""
    with open(p, encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) <= 24:
        return text
    try:
        summary = summarize(
            model_name,
            "Summarize these older swarm board messages into 5-8 crisp bullet points preserving key findings, file paths, and decisions.",
            lines[:-20],
            timeout=45.0,
        )
    except Exception:
        return text  # a long board is better than a lost one
    recent = "\n".join(lines[-20:])
    compacted = f"# Swarm Message Board\n\n## Compacted Summary\n{summary}\n\n## Recent Messages\n{recent}\n"
    # Workers append from their own processes, so lock the file itself and keep notes that arrived meanwhile.
    with open(p, "r+", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        current = f.read()
        if not current.startswith(text):
            return current  # another compaction finished first
        compacted += current[len(text):]
        f.seek(0)
        f.write(compacted)
        f.truncate()
    return compacted
