#!/usr/bin/env python3
"""Local-only web studio for Kayne's Factory (Python stdlib, zero dependencies)."""

import argparse
import hmac
import json
import os
import re
import secrets
import subprocess
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
UI_DIR = os.path.join(REPO_ROOT, "ui")
ALLOWED_ROOMS = ("ideas", "research", "experiments", "projects")
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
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
    room_real = os.path.realpath(room_dir)
    files = []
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
            rel = os.path.relpath(full, room_dir)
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
            dirty = st.returncode == 0 and bool(st.stdout.strip())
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
    try:
        with open(tasks_path, "rb") as f:
            return f.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


class FactoryHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")

    def check_host(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts:
            self.send_json(403, {"error": "Forbidden host"})
            return False
        return True

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, data, content_type):
        self.send_response(200)
        self.send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.check_host():
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            index_path = os.path.join(UI_DIR, "index.html")
            try:
                with open(index_path, encoding="utf-8") as f:
                    html = f.read().replace("__FACTORY_TOKEN__", self.server.csrf_token)
            except OSError:
                return self.send_json(500, {"error": "UI template missing"})
            return self.send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")

        if path == "/static/painting.jpg":
            img_path = os.path.join(UI_DIR, "static", "painting.jpg")
            try:
                with open(img_path, "rb") as f:
                    return self.send_bytes(f.read(), "image/jpeg")
            except OSError:
                return self.send_json(404, {"error": "Painting not found"})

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
            if room not in ALLOWED_ROOMS or not rel or "\x00" in rel:
                return self.send_json(400, {"error": "Invalid room or path"})
            room_real = os.path.realpath(os.path.join(REPO_ROOT, room))
            target_real = os.path.realpath(os.path.join(room_real, rel))
            if not target_real.startswith(room_real + os.sep):
                return self.send_json(403, {"error": "Path escapes room"})
            if not os.path.isfile(target_real):
                return self.send_json(404, {"error": "File not found"})
            try:
                with open(target_real, "rb") as f:
                    content = f.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
            except OSError:
                return self.send_json(500, {"error": "Unable to read file"})
            return self.send_json(200, {"room": room, "path": rel, "content": content})

        if path == "/api/diff":
            worker = qs.get("worker", [""])[0]
            if not WORKER_RE.match(worker):
                return self.send_json(400, {"error": "Invalid worker name"})
            branch = f"worker/{worker}"
            chk = run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
            if chk.returncode != 0:
                return self.send_json(404, {"error": f"Branch {branch} not found"})
            diff = run_git("diff", "--no-color", f"main..{branch}").stdout[:MAX_FILE_BYTES]
            log = run_git("log", "--oneline", f"main..{branch}").stdout[:MAX_FILE_BYTES]
            return self.send_json(200, {"worker": worker, "branch": branch, "log": log, "diff": diff})

        return self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        if not self.check_host():
            return

        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/api/cleanup", "/api/merge"):
            return self.send_json(404, {"error": "Not found"})

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in self.server.allowed_origins:
            return self.send_json(403, {"error": "Forbidden origin"})

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return self.send_json(403, {"error": "Forbidden cross-site request"})

        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return self.send_json(415, {"error": "Content-Type must be application/json"})

        token = self.headers.get("X-Factory-Token") or ""
        if not hmac.compare_digest(token, self.server.csrf_token):
            return self.send_json(403, {"error": "Missing or invalid studio token"})

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return self.send_json(400, {"error": "Invalid Content-Length"})
        if length < 0:
            return self.send_json(400, {"error": "Negative Content-Length"})
        if length > 64 * 1024:
            return self.send_json(413, {"error": "Payload too large"})

        try:
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self.send_json(400, {"error": "Invalid JSON"})
        if not isinstance(body, dict):
            return self.send_json(400, {"error": "JSON body must be an object"})

        if parsed.path == "/api/cleanup":
            worker = str(body.get("worker", ""))
            force = bool(body.get("force", False))
            if not WORKER_RE.match(worker):
                return self.send_json(400, {"error": "Invalid worker name"})
            cmd = [os.path.join(REPO_ROOT, "swarm", "cleanup.sh"), worker]
            if force:
                cmd.append("--force")
            try:
                res = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
            except OSError as exc:
                return self.send_json(500, {"error": str(exc)})
            if res.returncode != 0:
                return self.send_json(409, {"error": res.stderr.strip() or res.stdout.strip()})
            return self.send_json(200, {"message": res.stdout.strip()})

        if parsed.path == "/api/merge":
            worker = str(body.get("worker", ""))
            if not WORKER_RE.match(worker):
                return self.send_json(400, {"error": "Invalid worker name"})
            branch = f"worker/{worker}"
            if run_git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
                return self.send_json(404, {"error": f"Branch {branch} not found"})
            cur = run_git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            if cur != "main":
                return self.send_json(409, {"error": f"Checkout main first (currently on {cur})"})
            if run_git("status", "--porcelain").stdout.strip():
                return self.send_json(409, {"error": "Main working tree has uncommitted changes"})
            res = run_git("merge", "--no-edit", branch)
            if res.returncode != 0:
                if run_git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                    run_git("merge", "--abort")
                return self.send_json(409, {"error": res.stderr.strip() or res.stdout.strip()})
            return self.send_json(200, {"message": f"Merged {branch} into main"})


def main():
    parser = argparse.ArgumentParser(description="Kayne's Factory local web studio")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), FactoryHandler)
    server.allowed_hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    server.allowed_origins = {f"http://127.0.0.1:{args.port}", f"http://localhost:{args.port}"}
    server.csrf_token = secrets.token_urlsafe(32)
    print(f"Kayne's Factory Studio running at http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
