#!/usr/bin/env python3
"""Local-only web studio for Kayne's Factory (Python stdlib, zero dependencies)."""

import argparse
import json
import os
import re
import subprocess
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
UI_DIR = os.path.join(REPO_ROOT, "ui")
ALLOWED_ROOMS = ("ideas", "research", "experiments", "projects")
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_FILE_BYTES = 512 * 1024


def run_git(*args):
    return subprocess.run(
        ["git", "-C", REPO_ROOT, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def list_room_files(room):
    room_dir = os.path.join(REPO_ROOT, room)
    if not os.path.isdir(room_dir):
        return []
    files = []
    for root, dirs, filenames in os.walk(room_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(root, name), room_dir)
            files.append(rel.replace(os.sep, "/"))
    return files


def list_workers():
    res = run_git("for-each-ref", "--format=%(refname:short)|%(objectname:short)|%(subject)", "refs/heads/worker")
    workers = []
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
        if active:
            st = subprocess.run(
                ["git", "-C", wt_path, "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=False,
            )
            dirty = bool(st.stdout.strip())
        workers.append({
            "name": name,
            "branch": branch,
            "commit": parts[1] if len(parts) > 1 else "",
            "subject": parts[2] if len(parts) > 2 else "",
            "active_worktree": active,
            "dirty": dirty,
        })
    return workers


def load_models():
    cfg_path = os.path.join(REPO_ROOT, "opencode.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        ollama_models = cfg.get("provider", {}).get("ollama", {}).get("models", {})
        return [
            {"id": f"ollama/{mid}", "name": meta.get("name", mid)}
            for mid, meta in ollama_models.items()
        ]
    except Exception:
        return []


def read_tasks():
    tasks_path = os.path.join(REPO_ROOT, "swarm", "TASKS.md")
    if not os.path.isfile(tasks_path):
        return ""
    with open(tasks_path, encoding="utf-8", errors="replace") as f:
        return f.read(MAX_FILE_BYTES)


class FactoryHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, content_type):
        if not os.path.isfile(path):
            self.send_json(404, {"error": "Not found"})
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            return self.send_file(os.path.join(UI_DIR, "index.html"), "text/html; charset=utf-8")
        if path == "/static/painting.jpg":
            return self.send_file(os.path.join(UI_DIR, "static", "painting.jpg"), "image/jpeg")

        if path == "/api/state":
            return self.send_json(200, {
                "repo": os.path.basename(REPO_ROOT),
                "rooms": {r: list_room_files(r) for r in ALLOWED_ROOMS},
                "workers": list_workers(),
                "tasks": read_tasks(),
                "models": load_models(),
            })

        if path == "/api/file":
            room = qs.get("room", [""])[0]
            rel = qs.get("path", [""])[0]
            if room not in ALLOWED_ROOMS or not rel:
                return self.send_json(400, {"error": "Invalid room or path"})
            room_real = os.path.realpath(os.path.join(REPO_ROOT, room))
            target_real = os.path.realpath(os.path.join(room_real, rel))
            if not target_real.startswith(room_real + os.sep):
                return self.send_json(403, {"error": "Path escapes room"})
            if not os.path.isfile(target_real):
                return self.send_json(404, {"error": "File not found"})
            with open(target_real, encoding="utf-8", errors="replace") as f:
                content = f.read(MAX_FILE_BYTES)
            return self.send_json(200, {"room": room, "path": rel, "content": content})

        if path == "/api/diff":
            worker = qs.get("worker", [""])[0]
            if not WORKER_RE.match(worker):
                return self.send_json(400, {"error": "Invalid worker name"})
            branch = f"worker/{worker}"
            chk = run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
            if chk.returncode != 0:
                return self.send_json(404, {"error": f"Branch {branch} not found"})
            diff = run_git("diff", "--no-color", f"main..{branch}").stdout
            log = run_git("log", "--oneline", f"main..{branch}").stdout
            return self.send_json(200, {"worker": worker, "branch": branch, "log": log, "diff": diff})

        return self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 64 * 1024:
            return self.send_json(413, {"error": "Payload too large"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return self.send_json(400, {"error": "Invalid JSON"})

        if parsed.path == "/api/cleanup":
            worker = str(body.get("worker", ""))
            force = bool(body.get("force", False))
            if not WORKER_RE.match(worker):
                return self.send_json(400, {"error": "Invalid worker name"})
            cmd = [os.path.join(REPO_ROOT, "swarm", "cleanup.sh"), worker]
            if force:
                cmd.append("--force")
            res = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
            if res.returncode != 0:
                return self.send_json(409, {"error": res.stderr.strip() or res.stdout.strip()})
            return self.send_json(200, {"message": res.stdout.strip()})

        if parsed.path == "/api/merge":
            worker = str(body.get("worker", ""))
            if not WORKER_RE.match(worker):
                return self.send_json(400, {"error": "Invalid worker name"})
            branch = f"worker/{worker}"
            cur = run_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            if cur != "main":
                return self.send_json(409, {"error": f"Checkout main first (currently on {cur})"})
            st = run_git("status", "--porcelain").stdout.strip()
            if st:
                return self.send_json(409, {"error": "Main working tree has uncommitted changes"})
            res = run_git("merge", "--no-edit", branch)
            if res.returncode != 0:
                return self.send_json(409, {"error": res.stderr.strip() or res.stdout.strip()})
            return self.send_json(200, {"message": f"Merged {branch} into main"})

        return self.send_json(404, {"error": "Not found"})


def main():
    parser = argparse.ArgumentParser(description="Kayne's Factory local web studio")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), FactoryHandler)
    print(f"Kayne's Factory Studio running at http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
