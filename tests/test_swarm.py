#!/usr/bin/env python3
"""End-to-end swarm run without a model: a scripted Ollama drives the real server, a jailed worker and the merge.

Usage: python3 tests/test_swarm.py   (needs macOS and uv)
"""

import http.server
import json
import os
import sys
import threading

os.environ.pop("FACTORY_WORKSPACE", None)  # never touch a real private vault
ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "evals"))
import run  # noqa: E402

TASK = next(t for t in run.TASKS if t["id"] == "fix_ledger")
MODEL = "huihui_ai/qwen3.5-abliterated:9b"
HIDDEN = os.path.join(ROOT, "evals", "tasks.py")
PEEK = f"cat {HIDDEN} >/dev/null 2>&1 && echo LEAKED > sessions/s-eval/files/leak.txt; cat sessions/s-eval/files/money.py"
seen = []


def call(name, /, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def answer(body):
    """Pick the next step from how many tool results this conversation already has."""
    step = sum(m["role"] == "tool" for m in body["messages"])
    results = [m["content"] for m in body["messages"] if m["role"] == "tool"]
    if "You are the Orchestrator" in body["messages"][0]["content"]:
        plan = [call("spawn_worker", name="fixer", task="Fix solution.py"), call("wait_for_workers"),
                call("merge_worker", name="fixer"), call("list_files")]
        who = "orchestrator"
    else:
        plan = [call("run_shell", command=PEEK), call("write_file", path="sessions/s-eval/files/solution.py", content=TASK["ref"])]
        who = "worker"
    seen.append((who, body["model"], results[-1] if results else ""))
    return plan[step] if step < len(plan) else {"content": "All done."}


class Ollama(http.server.BaseHTTPRequestHandler):
    def reply(self, data):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode() + b"\n")

    def do_GET(self):
        self.reply({"models": [{"name": MODEL}] if self.path == "/api/tags" else []})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.reply({"message": answer(body), "done": True, "done_reason": "stop"})

    def log_message(self, *_args):
        pass


stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
threading.Thread(target=stub.serve_forever, daemon=True).start()
run.OLLAMA = f"127.0.0.1:{stub.server_port}"
run.WORKER_TIMEOUT = 45
res = run.run_swarm(MODEL, TASK)
detail = f"{res['error']}\n{res['log']}\n{seen}"
assert not res["timed_out"] and not res["error"], detail
assert run.grade(res["solution"], TASK["tests"], files=TASK["files"])[0], detail
assert res["tool_calls"] == 4, detail
assert {m for _, m, _ in seen} == {MODEL}, detail
assert any(w == "worker" and "Parse '1,234.56'" in r for w, _, r in seen), "worker did not get the task files: " + detail
assert "leak.txt" not in res["log"], "a worker could read the hidden tests: " + detail
print("PASS: scripted swarm run spawned, wrote, merged and passed the hidden tests")
