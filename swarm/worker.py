#!/usr/bin/env python3
"""Lightweight headless swarm worker running inside Kayne's Factory Seatbelt jail."""

import datetime
import fcntl
import html
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
WORKTREE_ROOT = os.path.realpath(os.getcwd())
BOARD_PATH = os.environ.get("FACTORY_BOARD", "")
WORKER_NAME = os.environ.get("FACTORY_WORKER", "worker")
SESSION_ID = os.environ.get("FACTORY_SESSION_ID", "")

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
            "description": "Read a UTF-8 file inside this worktree.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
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


def safe_path(rel: str, for_write: bool = False) -> str:
    rel = rel.lstrip("/")
    if SESSION_ID and re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z", SESSION_ID):
        prefix = f"sessions/{SESSION_ID}/files/"
        if not rel.startswith("sessions/") and not rel.startswith("."):
            scoped = os.path.realpath(os.path.join(WORKTREE_ROOT, prefix, rel))
            if scoped.startswith(WORKTREE_ROOT + os.sep) and (for_write or os.path.exists(scoped)):
                return scoped
    target = os.path.realpath(os.path.join(WORKTREE_ROOT, rel))
    if target != WORKTREE_ROOT and not target.startswith(WORKTREE_ROOT + os.sep):
        raise ValueError("Path escapes worktree")
    return target


def run_tool(name: str, args: dict) -> dict:
    try:
        if name == "write_file":
            p = safe_path(str(args.get("path", "")), for_write=True)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(str(args.get("content", "")))
            return {"ok": True, "path": os.path.relpath(p, WORKTREE_ROOT)}
        if name == "read_file":
            p = safe_path(str(args.get("path", "")))
            with open(p, "rb") as f:
                return {"content": f.read(64 * 1024).decode("utf-8", errors="replace")}
        if name == "list_files":
            p = safe_path(str(args.get("path", ".")))
            entries = sorted(os.listdir(p))[:100]
            return {"entries": entries}
        if name == "run_shell":
            cmd = str(args.get("command", ""))
            res = subprocess.run(cmd, shell=True, cwd=WORKTREE_ROOT, capture_output=True, text=True, timeout=60)
            return {"exit_code": res.returncode, "stdout": res.stdout[:4000], "stderr": res.stderr[:2000]}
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
        return {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        return {"error": str(exc)}


def checkpoint_worktree(reason: str) -> None:
    """Save any uncommitted files in the worktree and notify the board so work is never lost."""
    try:
        st = subprocess.run(["git", "status", "--porcelain"], cwd=WORKTREE_ROOT, capture_output=True, text=True, timeout=10)
        if st.returncode == 0 and st.stdout.strip():
            subprocess.run(["git", "add", "-A"], cwd=WORKTREE_ROOT, capture_output=True, text=True, timeout=15)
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
    model = sys.argv[1].removeprefix("ollama/")
    task = sys.argv[2]

    messages = [
        {
            "role": "system",
            "content": (
                "You are an autonomous sandboxed worker inside Kayne's Factory. "
                "Use write_file, read_file, list_files, web_search, fetch_url, read_board, post_board, and run_shell to complete the task in this git worktree. "
                "If a tool or command fails, adapt and try another approach instead of giving up. "
                "Never run git push. When finished writing files, commit them with git add and git commit, then summarize what you did."
            ),
        },
        {"role": "user", "content": task},
    ]

    for turn in range(1, 61):
        if len(messages) > 36:
            messages[:] = [messages[0], messages[1], *messages[-24:]]
        payload = json.dumps({
            "model": model,
            "messages": messages,
            "tools": TOOLS,
            "stream": True,
            "keep_alive": "2m",
            "options": {"num_ctx": 16384},
        }).encode("utf-8")

        content_buf = ""
        tool_calls = []
        in_thinking = False
        in_output = False
        succeeded = False
        last_err = ""
        for attempt in range(4):
            req = urllib.request.Request(OLLAMA_CHAT_URL, data=payload, headers={"Content-Type": "application/json"})
            content_buf = ""
            tool_calls = []
            in_thinking = False
            in_output = False
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    for raw in resp:
                        if not raw.strip():
                            continue
                        try:
                            chunk = json.loads(raw.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        msg = chunk.get("message") or {}
                        think = msg.get("thinking") or ""
                        if think:
                            if not in_thinking:
                                print("\n[Reasoning]", flush=True)
                                in_thinking = True
                                in_output = False
                            print(think, end="", flush=True)
                        text = msg.get("content") or ""
                        if text:
                            if not in_output:
                                print("\n\n[Output]" if in_thinking else "\n[Output]", flush=True)
                                in_thinking = False
                                in_output = True
                            print(text, end="", flush=True)
                            content_buf += text
                        if msg.get("tool_calls"):
                            tool_calls.extend(msg["tool_calls"])
                succeeded = True
                break
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_err = str(exc)
                wait_s = 3 * (2 ** attempt)
                print(f"\n[Ollama error ({attempt + 1}/4): {last_err}. Retrying in {wait_s}s...]", flush=True)
                time.sleep(wait_s)

        if not succeeded:
            print(f"\n[Worker aborted after 4 Ollama retries: {last_err}]", flush=True)
            checkpoint_worktree("ollama error")
            return 1

        if in_thinking or content_buf:
            print("", flush=True)

        if not tool_calls:
            checkpoint_worktree("final safety save")
            print("\n[Worker finished]", flush=True)
            return 0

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
            messages.append({"role": "tool", "name": t_name, "content": json.dumps(result)})

    checkpoint_worktree("reached max turns")
    print("\n[Worker reached max turns]", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
