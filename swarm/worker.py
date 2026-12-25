#!/usr/bin/env python3
"""Lightweight headless swarm worker running inside Kayne's Factory Seatbelt jail."""

import atexit
import codecs
import datetime
import fcntl
import html
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def lm_studio_url(host: str) -> str:
    """Turn any LM_STUDIO_HOST form (port only, host:port, URL) into a base URL to connect to."""
    parts = urllib.parse.urlsplit(host if "://" in host else f"http://{host}")
    name = parts.hostname or "127.0.0.1"
    if name in ("0.0.0.0", "::"):  # listen on every address, but connect to this machine
        name = "127.0.0.1"
    return f"{parts.scheme}://{f'[{name}]' if ':' in name else name}:{parts.port or 1234}"


LM_STUDIO_CHAT_URL = lm_studio_url(os.environ.get("LM_STUDIO_HOST", "")) + "/v1/chat/completions"
WORKTREE_ROOT = os.path.realpath(os.getcwd())
BOARD_PATH = os.environ.get("FACTORY_BOARD", "")
CONTROL_DIR = os.environ.get("FACTORY_CONTROL_DIR", "")
CAN_SPAWN = os.environ.get("FACTORY_CAN_SPAWN", "0") == "1"
ALLOWED_ROLES = [r.strip() for r in os.environ.get("FACTORY_ALLOWED_ROLES", "").split(",") if r.strip()]
WORKER_NAME = os.environ.get("FACTORY_WORKER", "worker")
SESSION_ID = os.environ.get("FACTORY_SESSION_ID", "")
CONTEXT_TOKENS = int(os.environ.get("FACTORY_CONTEXT_TOKENS", "8192") or "8192")
# shortcut: assumes 3 characters per token and leaves room for tool schemas and the reply inside LM Studio's default 8192 context.
MAX_CONTEXT_CHARS = int(CONTEXT_TOKENS * 0.45 * 3)
READ_LIMIT = 24 * 1024
SHELL_TIMEOUT = 60
COMMAND_GROUPS: set = set()

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write UTF-8 text to a relative file path inside this worktree (creates parent directories).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 file inside this worktree. Long files come in parts: pass next_offset as offset to continue.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files under a relative directory inside this worktree.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Run a shell command inside this sandboxed worktree (e.g. git add, git commit, pytest).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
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
            "name": "fetch_url",
            "description": "Fetch a public http/https webpage and return clean plain text for research.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_board",
            "description": "Read the shared swarm message board (BOARD.md) to see updates, discoveries, or coordination notes from other workers and the Coordinator.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "post_board",
            "description": "Post a short status update, discovery, or handoff note to the shared swarm message board (BOARD.md) so other workers can see it.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        },
    },
]

if CAN_SPAWN:
    TOOLS.extend([
        {
            "type": "function",
            "function": {
                "name": "spawn_worker",
                "description": "Spawn a leaf helper worker (scout, analyst, or creator) in its own worktree. Give it a distinct scope and an explicit output path. Call wait_for_children and merge_child before finishing.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Lowercase worker name (letters, numbers, hyphens, max 32 chars)."},
                        "role": {"type": "string", "enum": ALLOWED_ROLES or ["scout", "analyst", "creator"]},
                        "task": {"type": "string", "description": "Self-contained task brief including the output path."},
                        "mode": {"type": "string", "enum": ["light", "overnight"], "description": "Optional; omit for the role default."},
                        "model": {"type": "string", "description": "Optional installed chat model id; omit for the role's default model."},
                        "output_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional expected output file paths to validate when you finish.",
                        },
                    },
                    "required": ["name", "role", "task"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_children",
                "description": "List your direct helper workers with their status and summaries.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "wait_for_children",
                "description": "Wait until your direct helper workers finish (or timeout seconds elapse, max 120s).",
                "parameters": {"type": "object", "properties": {"timeout_sec": {"type": "integer"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "merge_child",
                "description": "Merge a finished helper branch into your own branch and clean up its worktree so you can read its files.",
                "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            },
        },
    ])


def _control_request(action: str, params: dict, timeout: float = 15.0) -> dict:
    """Write one request into the worker control dir and poll for its response."""
    if not CONTROL_DIR or not os.path.isdir(CONTROL_DIR):
        return {"error": "Nested spawning is not available in this worker"}
    req_id = f"{os.getpid()}-{int(time.time() * 1000)}-{int(time.monotonic() * 1000) % 1000}"
    req_path = os.path.join(CONTROL_DIR, f"req-{req_id}.json")
    res_path = os.path.join(CONTROL_DIR, f"res-{req_id}.json")
    tmp_path = os.path.join(CONTROL_DIR, f".req-{req_id}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"id": req_id, "action": action, "params": params}, f)
        os.replace(tmp_path, req_path)
    except OSError as exc:
        return {"error": f"Could not reach the worker broker: {exc}"}
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            if os.path.isfile(res_path) and not os.path.islink(res_path):
                try:
                    with open(res_path, encoding="utf-8") as f:
                        payload = json.load(f)
                except (OSError, ValueError):
                    payload = {"ok": False, "error": "Unreadable broker response"}
                try:
                    os.remove(res_path)
                except OSError:
                    pass
                if payload.get("ok"):
                    return payload.get("data") if isinstance(payload.get("data"), dict) else {"ok": True}
                return {"error": str(payload.get("error") or "Worker broker failed")}
            time.sleep(0.1)
        return {"error": "Worker broker timed out"}
    finally:
        try:
            os.remove(req_path)
        except OSError:
            pass
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def worker_spawn_worker(args: dict) -> dict:
    outputs = args.get("output_files")
    return _control_request("spawn_worker", {
        "name": args.get("name", ""),
        "role": args.get("role", ""),
        "task": args.get("task", ""),
        **({"mode": args["mode"]} if args.get("mode") else {}),
        **({"model": args["model"]} if args.get("model") else {}),
        **({"output_files": outputs} if outputs is not None else {}),
    }, timeout=120)


def worker_list_children() -> dict:
    return _control_request("list_children", {}, timeout=60)


def worker_wait_for_children(args: dict) -> dict:
    try:
        timeout = int(args.get("timeout_sec", 120))
    except (TypeError, ValueError):
        timeout = 120
    timeout = max(5, min(timeout, 120))
    return _control_request("wait_for_children", {"timeout_sec": timeout}, timeout=timeout + 15)


def worker_merge_child(args: dict) -> dict:
    return _control_request("merge_child", {"name": args.get("name", "")}, timeout=180)


def _is_public_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return False
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
    except OSError:
        return False
    return True


def web_search(query: str) -> dict:
    q = query.strip()
    if not q:
        return {"error": "Empty query"}
    req = urllib.request.Request(
        "https://lite.duckduckgo.com/lite/",
        data=urllib.parse.urlencode({"q": q}).encode("utf-8"),
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    last_exc = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read(256 * 1024).decode("utf-8", errors="replace")
            break
        except (urllib.error.URLError, OSError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(2)
            else:
                return {"error": f"web_search failed after retry: {last_exc}"}
    results = []
    blocks = re.findall(r'<a[^>]+href="([^"]+)"[^>]*class=[\'"]result-link[\'"][^>]*>(.*?)</a>|<a[^>]+class=[\'"]result-link[\'"][^>]+href="([^"]+)"[^>]*>(.*?)</a>', body, re.S)
    snippets = re.findall(r'class=[\'"]result-snippet[\'"][^>]*>(.*?)</td>', body, re.S)
    for idx, match in enumerate(blocks[:6]):
        href = match[0] or match[2]
        raw_title = match[1] or match[3]
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        snip = html.unescape(re.sub(r"<[^>]+>", "", snippets[idx])).strip() if idx < len(snippets) else ""
        if "uddg=" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            href = qs.get("uddg", [href])[0]
        if href.startswith("//"):
            href = "https:" + href
        results.append({"title": title, "url": href, "snippet": snip})
    return {"query": query, "results": results}


def fetch_url(url: str) -> dict:
    if not _is_public_url(url):
        return {"error": "Only public http/https URLs are allowed"}
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
    )
    last_exc = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read(256 * 1024).decode("utf-8", errors="replace")
            break
        except (urllib.error.URLError, OSError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(2)
            else:
                return {"error": f"fetch_url failed after retry: {last_exc}"}
    cleaned = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    cleaned = html.unescape(re.sub(r"<[^>]+>", " ", cleaned))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return {"url": url, "text": cleaned[:12000]}


def read_chunk(path: str, offset: int = 0, limit: int = READ_LIMIT) -> dict:
    """Read part of a text file and say so when there is more."""
    size = os.path.getsize(path)
    offset = max(0, offset)
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(limit)
    end = offset + len(data)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    result = {"content": decoder.decode(data, final=end >= size)}
    if end < size:
        # Don't split a character between two reads
        result.update(truncated=True, next_offset=end - len(decoder.getstate()[0]), size=size)
    return result


def clip(text: str, limit: int) -> str:
    """Shorten text but keep the end, where commands print errors and totals."""
    if len(text) <= limit:
        return text
    head = limit // 4
    return f"{text[:head]}\n... [{len(text) - limit} characters cut] ...\n{text[head - limit:]}"


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def kill_commands() -> None:
    for pgid in list(COMMAND_GROUPS):
        _kill_group(pgid)
    COMMAND_GROUPS.clear()


def run_shell(cmd: str) -> dict:
    # Own process group, so a timeout or stop also ends whatever the command started.
    proc = subprocess.Popen(cmd, shell=True, cwd=WORKTREE_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
    COMMAND_GROUPS.add(proc.pid)
    result: dict = {}
    try:
        out, err = proc.communicate(timeout=SHELL_TIMEOUT)
        result["exit_code"] = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        out, err = proc.communicate()
        result["error"] = f"Command timed out after {SHELL_TIMEOUT}s and was stopped"
    try:
        os.killpg(proc.pid, 0)  # still alive: a background process such as a dev server, ended when the worker exits
    except OSError:
        COMMAND_GROUPS.discard(proc.pid)
    err = re.sub(r".*couldn't create cache file .*xcrun_db.*\n?", "", err)  # macOS noise inside the sandbox
    return {**result, "stdout": clip(out, 4000), "stderr": clip(err, 2000)}


def _size(msg: dict) -> int:
    return len(msg.get("content") or "") + (len(json.dumps(msg["tool_calls"])) if msg.get("tool_calls") else 0)


def fit_context(messages: list, budget: int = MAX_CONTEXT_CHARS) -> None:
    """Shrink the conversation in place. The system prompt and task (first two messages) always stay."""
    turns = [i for i, m in enumerate(messages) if i > 1 and m["role"] == "assistant"]
    latest = turns[-1] if turns else len(messages)
    total = sum(map(_size, messages))
    for m in messages[2:latest]:
        if total <= budget:
            return
        if m["role"] == "tool":
            before = _size(m)
            m["content"] = clip(m["content"], 400)
            total -= before - _size(m)
    # Still too big: drop whole turns, oldest first, so a tool result never loses its call.
    while total > budget and len(turns) > 1:
        cut = turns[1] - turns[0]
        total -= sum(map(_size, messages[turns[0]:turns[1]]))
        del messages[turns[0]:turns[1]]
        turns = [i - cut for i in turns[1:]]
    for m in messages[2:]:
        if total <= budget:
            return
        if m["role"] == "tool":
            before = _size(m)
            m["content"] = clip(m["content"], 4000)
            total -= before - _size(m)


SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")


def repair_session_files_dir(root: str, session_id: str) -> dict:
    """Ensure sessions/<sid>/files is a directory; preserve a colliding file as recovered.md."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return {"ok": False, "repaired": False, "error": "Invalid session id"}
    shown = f"sessions/{session_id}/files"
    sdir = os.path.join(root, "sessions", session_id)
    fdir = os.path.join(sdir, "files")
    if os.path.isdir(fdir) and not os.path.islink(fdir):
        return {"ok": True, "repaired": False, "created": False}
    if os.path.islink(fdir):
        return {"ok": False, "repaired": False, "error": f"`{shown}` is a symlink; replace it with a directory and retry"}
    if not os.path.lexists(fdir):
        try:
            os.makedirs(fdir, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "repaired": False, "error": f"Could not create `{shown}/`: {exc}"}
        return {"ok": True, "repaired": False, "created": True, "message": f"created `{shown}/`"}
    if not os.path.isfile(fdir):
        return {"ok": False, "repaired": False, "error": f"`{shown}` exists but is not a regular file or directory; move it aside and retry"}
    temp = os.path.join(sdir, f".files-recovering-{os.getpid()}-{time.time_ns()}")
    try:
        os.replace(fdir, temp)
    except OSError as exc:
        return {"ok": False, "repaired": False, "error": f"Could not move `{shown}` aside: {exc}"}
    try:
        os.makedirs(fdir)
    except OSError as exc:
        try:
            os.replace(temp, fdir)
        except OSError:
            pass
        return {"ok": False, "repaired": False, "error": f"Could not create `{shown}/` directory: {exc}. Content is in `{temp}`"}
    recovered = None
    try:
        with open(temp, "rb") as f:
            content = f.read()
        if content.strip():
            name = "recovered.md"
            n = 2
            while os.path.lexists(os.path.join(fdir, name)):
                name = f"recovered-{n}.md"
                n += 1
            target = os.path.join(fdir, name)
            try:
                with open(target, "wb") as f:
                    f.write(content)
            except OSError:
                try:
                    os.remove(target)
                except OSError:
                    pass
                raise
            recovered = f"{shown}/{name}"
    except OSError as exc:
        try:
            if os.path.isdir(fdir) and not os.listdir(fdir):
                os.rmdir(fdir)
                os.replace(temp, fdir)
        except OSError:
            pass
        note = f" Original content is preserved at `{temp}`." if os.path.lexists(temp) else ""
        return {"ok": False, "repaired": False, "error": f"Could not preserve `{shown}` as recovered.md: {exc}.{note}"}
    try:
        os.remove(temp)
    except OSError:
        pass  # leftover hidden temp is harmless; the content is already preserved in recovered.md
    message = f"repaired `{shown}`: replaced the file with a directory"
    if recovered:
        message += f"; preserved its content as `{recovered}`"
    return {"ok": True, "repaired": True, "created": False, "recovered": recovered, "message": message}


def _repair_required_session_files() -> dict:
    if not _session_files_prefix():
        return None
    return repair_session_files_dir(WORKTREE_ROOT, SESSION_ID)


def _session_files_prefix() -> str:
    if SESSION_ID and SESSION_ID_RE.match(SESSION_ID):
        return f"sessions/{SESSION_ID}/files/"
    return ""


def _worktree_display(path: str) -> str:
    try:
        rel = os.path.relpath(path, WORKTREE_ROOT)
    except ValueError:
        rel = path
    return "." if rel == "." else rel.replace(os.sep, "/")


def _check_write_target(target: str) -> None:
    if os.path.isdir(target):
        shown = _worktree_display(target)
        raise ValueError(f"`{shown}` is a directory, not a file; write to `{shown}/<name>.md`")
    parent = os.path.dirname(target)
    while parent and parent != WORKTREE_ROOT and parent.startswith(WORKTREE_ROOT + os.sep):
        if os.path.exists(parent) and not os.path.isdir(parent):
            shown = _worktree_display(parent)
            raise ValueError(f"`{shown}` is a file, not a directory; write to `{shown}/<name>.md`")
        parent = os.path.dirname(parent)


def _check_session_write(target: str) -> None:
    prefix = _session_files_prefix()
    if not prefix:
        return
    files_dir = os.path.realpath(os.path.join(WORKTREE_ROOT, prefix.rstrip("/")))
    sessions_dir = os.path.realpath(os.path.join(WORKTREE_ROOT, "sessions"))
    shown_files = f"sessions/{SESSION_ID}/files"
    if target == files_dir:
        kind = "file, not a directory" if os.path.isfile(files_dir) else "directory, not a file"
        raise ValueError(f"`{shown_files}` is a {kind}; write to `{shown_files}/<name>.md`")
    if (target == sessions_dir or target.startswith(sessions_dir + os.sep)) and not target.startswith(files_dir + os.sep):
        shown = _worktree_display(target)
        raise ValueError(
            f"Workers may only write under `{shown_files}/`. "
            f"Save the file there instead, e.g. `{shown_files}/<name>.md` (not `{shown}`)"
        )


def _relative_display(raw: str, resolved: str) -> str:
    raw = raw.strip()
    if raw.startswith("/"):
        try:
            rel = os.path.relpath(resolved, WORKTREE_ROOT)
        except ValueError:
            rel = os.path.basename(raw)
        return os.path.basename(raw) if rel.startswith("..") else rel
    return raw.lstrip("/") or "."


def safe_path(rel: str, for_write: bool = False) -> str:
    if rel.startswith("/"):
        full = os.path.realpath(rel)
        if full == WORKTREE_ROOT or full.startswith(WORKTREE_ROOT + os.sep):
            if for_write:
                _check_session_write(full)
                _check_write_target(full)
            return full
        # Quietly saving /tmp/x as ./tmp/x would hide it from run_shell, which sees the real /tmp.
        top = rel.lstrip("/").split("/", 1)[0]
        if not top or os.path.isdir(f"/{top}"):
            raise ValueError(f"{rel} is outside your worktree. Use a relative path such as {os.path.basename(rel) or '.'}")
    rel = rel.lstrip("/")
    prefix = _session_files_prefix()
    if prefix and not rel.startswith("sessions/") and rel != "sessions" and not rel.startswith("."):
        scoped = os.path.realpath(os.path.join(WORKTREE_ROOT, prefix, rel))
        if scoped.startswith(WORKTREE_ROOT + os.sep) and (for_write or os.path.exists(scoped)):
            if for_write:
                _check_session_write(scoped)
                _check_write_target(scoped)
            return scoped
    target = os.path.realpath(os.path.join(WORKTREE_ROOT, rel))
    if target != WORKTREE_ROOT and not target.startswith(WORKTREE_ROOT + os.sep):
        raise ValueError("Path escapes worktree")
    if for_write:
        _check_session_write(target)
        _check_write_target(target)
    return target


def run_tool(name: str, args: dict) -> dict:
    repair = None
    if name in ("write_file", "read_file", "list_files"):
        repair = _repair_required_session_files()
        if repair and not repair.get("ok"):
            return {"error": repair.get("error") or "Could not repair the session files directory"}
    repaired_msg = repair.get("message") if repair and repair.get("repaired") else ""
    try:
        if name == "write_file":
            p = safe_path(str(args.get("path", "")), for_write=True)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(str(args.get("content", "")))
            result = {"ok": True, "path": os.path.relpath(p, WORKTREE_ROOT)}
            if repaired_msg:
                result["repaired"] = repaired_msg
            return result
        if name == "read_file":
            raw = str(args.get("path", ""))
            p = safe_path(raw)
            try:
                result = read_chunk(p, int(args.get("offset") or 0))
                if repaired_msg:
                    result["repaired"] = repaired_msg
                return result
            except FileNotFoundError:
                shown = _relative_display(raw, p)
                return {"error": f"File not found: {shown}. Create it with write_file, or call list_files ."}
            except IsADirectoryError:
                shown = _relative_display(raw, p)
                return {"error": f"Not a file: {shown}. Call list_files {shown} to see its contents."}
            except PermissionError:
                shown = _relative_display(raw, p)
                return {"error": f"Cannot read {shown}: permission denied"}
            except OSError as exc:
                shown = _relative_display(raw, p)
                return {"error": f"Could not read {shown}: {exc.strerror or 'I/O error'}"}
        if name == "list_files":
            raw = str(args.get("path", "")).strip() or "."
            p = safe_path(raw)
            try:
                names = set(os.listdir(p))
            except FileNotFoundError:
                shown = _relative_display(raw, p)
                return {"error": f"Directory not found: {shown}. Call list_files . to see existing files."}
            except NotADirectoryError:
                shown = _relative_display(raw, p)
                return {"error": f"Not a directory: {shown}. Use read_file {shown} to read it."}
            except PermissionError:
                shown = _relative_display(raw, p)
                return {"error": f"Cannot list {shown}: permission denied"}
            except OSError as exc:
                shown = _relative_display(raw, p)
                return {"error": f"Could not list {shown}: {exc.strerror or 'I/O error'}"}
            prefix = _session_files_prefix()
            if raw in (".", "./") and prefix:
                scoped_dir = os.path.join(WORKTREE_ROOT, prefix)
                if os.path.isdir(scoped_dir):
                    try:
                        names.update(os.listdir(scoped_dir))
                    except OSError:
                        pass
            result = {"entries": sorted(names)[:100]}
            if repaired_msg:
                result["repaired"] = repaired_msg
            return result
        if name == "run_shell":
            return run_shell(str(args.get("command", "")))
        if name == "web_search":
            return web_search(str(args.get("query", "")))
        if name == "fetch_url":
            return fetch_url(str(args.get("url", "")))
        if name == "read_board":
            if not BOARD_PATH or not os.path.isfile(BOARD_PATH):
                return {"board": "(empty)"}
            with open(BOARD_PATH, "rb") as f:
                f.seek(max(0, os.path.getsize(BOARD_PATH) - 32 * 1024))  # newest notes are at the end
                return {"board": f.read().decode("utf-8", errors="replace")}
        if name == "post_board":
            if not BOARD_PATH:
                return {"error": "Message board not configured"}
            msg = str(args.get("message", "")).strip().replace("\n", " ")[:500]
            if not msg:
                return {"error": "Empty message"}
            ts = datetime.datetime.now().strftime("%H:%M")
            with open(BOARD_PATH, "a", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_EX)  # the server rewrites this file when compacting
                f.write(f"- [{ts}] **{WORKER_NAME}**: {msg}\n")
            return {"ok": True}
        if name == "spawn_worker" and CAN_SPAWN:
            return worker_spawn_worker(args)
        if name == "list_children" and CAN_SPAWN:
            return worker_list_children()
        if name == "wait_for_children" and CAN_SPAWN:
            return worker_wait_for_children(args)
        if name == "merge_child" and CAN_SPAWN:
            return worker_merge_child(args)
        return {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        error = str(exc)
        if repaired_msg:
            error += f" ({repaired_msg})"
        return {"error": error}


def _poisoned_session_files_path(path: str) -> bool:
    p = str(path or "").replace("\\", "/").strip("/")
    if not p:
        return False
    parts = p.split("/")
    return parts[0] == "sessions" and (len(parts) <= 2 or (len(parts) == 3 and parts[2] == "files"))


def _status_entries() -> list:
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=WORKTREE_ROOT, capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return []
    if st.returncode != 0:
        return []
    parts = st.stdout.split("\0")
    entries = []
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


def checkpoint_worktree(reason: str) -> None:
    """Save any uncommitted files in the worktree and notify the board so work is never lost."""
    try:
        entries = _status_entries()
        if entries:
            skipped = []
            for xy, p in entries:
                if _poisoned_session_files_path(p):
                    skipped.append(p)
                elif xy == "??":
                    full = os.path.join(WORKTREE_ROOT, p)
                    try:
                        if os.path.isfile(full) and not os.path.islink(full) and os.path.getsize(full) == 0:
                            skipped.append(p)
                    except OSError:
                        pass
            args = ["git", "add", "-A", "--", "."]
            args.extend(f":(exclude,literal){p}" for p in sorted(set(skipped)))
            subprocess.run(args, cwd=WORKTREE_ROOT, capture_output=True, text=True, timeout=15)
            diff = subprocess.run(
                ["git", "diff", "--cached", "--name-only"],
                cwd=WORKTREE_ROOT, capture_output=True, text=True, timeout=10,
            )
            if diff.returncode == 0 and diff.stdout.strip():
                subprocess.run(
                    ["git", "-c", "commit.gpgsign=false", "commit", "-m", f"chore: checkpoint {WORKER_NAME} ({reason})"],
                    cwd=WORKTREE_ROOT,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                print(f"\n[Checkpointed uncommitted work: {reason}]", flush=True)
    except Exception:
        pass
    if BOARD_PATH:
        try:
            ts = datetime.datetime.now().strftime("%H:%M")
            with open(BOARD_PATH, "a", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_EX)  # the server rewrites this file when compacting
                f.write(f"- [{ts}] **{WORKER_NAME}**: checkpointed ({reason})\n")
        except OSError:
            pass


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: worker.py <model> <task>", file=sys.stderr)
        return 2
    model = sys.argv[1]
    task = sys.argv[2]
    atexit.register(kill_commands)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so atexit also runs on Stop

    messages = [
        {
            "role": "system",
            "content": (
                "You are an autonomous sandboxed worker inside Kayne's Factory. "
                "Use write_file, read_file, list_files, web_search, fetch_url, read_board, post_board, and run_shell to complete the task in this git worktree. "
                "If a tool or command fails, adapt and try another approach instead of giving up. "
                f"Your working directory is {WORKTREE_ROOT}. Shell commands already start there and you cannot write outside it, so use relative paths, not /tmp. "
                "Never run git push. When finished writing files, commit them with git add and git commit, then summarize what you did."
                + (
                    " You may spawn helpers with spawn_worker(role, task, name) (optional mode and model), "
                    "wait with wait_for_children, and must merge_child each successful helper before finishing. "
                    "Keep helper scopes distinct and never spawn more than 3 direct helpers."
                    if CAN_SPAWN else ""
                )
            ),
        },
        {"role": "user", "content": task},
    ]

    cut_off = 0
    last_tool_error: tuple = (None, 0)
    for _turn in range(60):
        fit_context(messages)
        payload = json.dumps({
            "model": model,
            "messages": messages,
            "tools": TOOLS,
            "stream": True,
        }).encode("utf-8")

        content_buf = ""
        tool_calls = []
        done_reason = ""
        in_thinking = False
        in_output = False
        succeeded = False
        last_err = ""
        for attempt in range(4):
            req = urllib.request.Request(LM_STUDIO_CHAT_URL, data=payload, headers={"Content-Type": "application/json"})
            content_buf = ""
            tool_calls = []
            tool_by_index = {}
            done_reason = ""
            in_thinking = False
            in_output = False
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line or line.startswith(":"):
                            continue
                        if line.startswith("data:"):
                            line = line[5:].strip()
                        if line == "[DONE]":
                            break
                        try:
                            chunk = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0]
                        if choice.get("finish_reason"):
                            done_reason = str(choice["finish_reason"])
                        delta = choice.get("delta") or {}
                        think = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if think:
                            if not in_thinking:
                                print("\n[Reasoning]", flush=True)
                                in_thinking = True
                                in_output = False
                            print(think, end="", flush=True)
                        text = delta.get("content") or ""
                        if text:
                            if not in_output:
                                print("\n\n[Output]" if in_thinking else "\n[Output]", flush=True)
                                in_thinking = False
                                in_output = True
                            print(text, end="", flush=True)
                            content_buf += text
                        for tc in delta.get("tool_calls") or []:
                            idx = tc.get("index", len(tool_by_index))
                            entry = tool_by_index.setdefault(idx, {
                                "id": tc.get("id") or f"call_{idx}",
                                "type": tc.get("type") or "function",
                                "function": {"name": "", "arguments": ""},
                            })
                            if tc.get("id"):
                                entry["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                entry["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                entry["function"]["arguments"] += fn["arguments"]
                    tool_calls = [entry for _, entry in sorted(tool_by_index.items())]
                succeeded = True
                break
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read().decode("utf-8", "replace")[:400]
                except Exception:
                    detail = str(exc)
                if exc.code == 400 and "context" in detail.lower():
                    print(
                        f"\n[Worker error: LM Studio rejected the request: {detail} "
                        "Raise the loaded model's context length (for example with lms load) or shorten the task]",
                        flush=True,
                    )
                    checkpoint_worktree("context limit")
                    return 1
                last_err = f"HTTP {exc.code}: {detail or exc.reason}"
                wait_s = 3 * (2 ** attempt)
                print(f"\n[Model error ({attempt + 1}/4): {last_err}. Retrying in {wait_s}s...]", flush=True)
                time.sleep(wait_s)
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_err = str(exc)
                wait_s = 3 * (2 ** attempt)
                print(f"\n[Model error ({attempt + 1}/4): {last_err}. Retrying in {wait_s}s...]", flush=True)
                time.sleep(wait_s)

        if not succeeded:
            print(f"\n[Worker aborted after 4 model retries: {last_err}]", flush=True)
            checkpoint_worktree("model error")
            return 1

        if in_thinking or content_buf:
            print("", flush=True)

        if not tool_calls and done_reason == "length":
            cut_off += 1
            if cut_off > 3:
                checkpoint_worktree("reply cut off")
                print("\n[Worker stopped: replies kept hitting the token limit]", flush=True)
                return 1
            print(f"\n[Worker reply cut off by the token limit, continuing ({cut_off}/3)]", flush=True)
            if content_buf:
                messages.append({"role": "assistant", "content": clip(content_buf, 4000)})
            messages.append({"role": "user", "content": "Your last reply hit the token limit. Think briefly, call the next tool you need, and continue."})
            continue

        if not tool_calls:
            checkpoint_worktree("final safety save")
            print("\n[Worker finished]", flush=True)
            return 0

        cut_off = 0
        messages.append({"role": "assistant", "content": content_buf, "tool_calls": tool_calls})
        for tc in tool_calls:
            fn = tc.get("function") or {}
            t_name = str(fn.get("name", ""))
            t_args = fn.get("arguments") or {}
            if isinstance(t_args, str):
                try:
                    t_args = json.loads(t_args)
                except json.JSONDecodeError:
                    t_args = {}
            print(f"\n[Tool] {t_name}({json.dumps(t_args)[:160]})", flush=True)
            result = run_tool(t_name, t_args)
            print(f"[Result] {json.dumps(result)[:200]}", flush=True)
            messages.append({"role": "tool", "tool_call_id": tc.get("id", ""), "name": t_name, "content": json.dumps(result)})
            err = result.get("error") if isinstance(result, dict) else None
            if err:
                sig = (t_name, re.sub(r"\s+", " ", str(err)).strip())
                count = last_tool_error[1] + 1 if last_tool_error[0] == sig else 1
                last_tool_error = (sig, count)
                if count >= 3:
                    print(f"\n[Worker stopped: {t_name} returned the same error 3 times in a row: {err}]", flush=True)
                    checkpoint_worktree(f"repeated tool error: {str(err)[:160]}")
                    return 1
            else:
                last_tool_error = (None, 0)

    checkpoint_worktree("reached max turns")
    print("\n[Worker reached max turns]", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
