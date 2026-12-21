#!/usr/bin/env python3
"""Lightweight headless swarm worker running inside Kayne's Factory Seatbelt jail."""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
WORKTREE_ROOT = os.path.realpath(os.getcwd())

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
]


def safe_path(rel: str) -> str:
    rel = rel.lstrip("/")
    target = os.path.realpath(os.path.join(WORKTREE_ROOT, rel))
    if target != WORKTREE_ROOT and not target.startswith(WORKTREE_ROOT + os.sep):
        raise ValueError("Path escapes worktree")
    return target


def run_tool(name: str, args: dict) -> dict:
    try:
        if name == "write_file":
            p = safe_path(str(args.get("path", "")))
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
        return {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        return {"error": str(exc)}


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
                "Use write_file, read_file, list_files, and run_shell to complete the task in this git worktree. "
                "Never run git push. When finished writing files, commit them with git add and git commit, then summarize what you did."
            ),
        },
        {"role": "user", "content": task},
    ]

    for turn in range(1, 9):
        payload = json.dumps({
            "model": model,
            "messages": messages,
            "tools": TOOLS,
            "stream": True,
            "options": {"num_ctx": 16384},
        }).encode("utf-8")
        req = urllib.request.Request(OLLAMA_CHAT_URL, data=payload, headers={"Content-Type": "application/json"})

        content_buf = ""
        tool_calls = []
        in_thinking = False
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                for raw in resp:
                    if not raw.strip():
                        continue
                    chunk = json.loads(raw.decode("utf-8", errors="replace"))
                    msg = chunk.get("message") or {}
                    think = msg.get("thinking") or ""
                    if think:
                        if not in_thinking:
                            print("\n[Reasoning]", flush=True)
                            in_thinking = True
                        print(think, end="", flush=True)
                    text = msg.get("content") or ""
                    if text:
                        if in_thinking:
                            print("\n\n[Output]", flush=True)
                            in_thinking = False
                        print(text, end="", flush=True)
                        content_buf += text
                    if msg.get("tool_calls"):
                        tool_calls.extend(msg["tool_calls"])
        except (urllib.error.URLError, OSError) as exc:
            print(f"\n[Error contacting Ollama: {exc}]", flush=True)
            return 1

        if in_thinking or content_buf:
            print("", flush=True)

        if not tool_calls:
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

    print("\n[Worker reached max turns]", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
