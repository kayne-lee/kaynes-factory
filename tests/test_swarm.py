#!/usr/bin/env python3
"""End-to-end swarm run without a model: a scripted LM Studio drives the real server, a jailed worker and the merge.

Usage: python3 tests/test_swarm.py   (needs macOS and uv)
"""

import http.server
import json
import os
import sys
import threading

os.environ.pop("FACTORY_WORKSPACE", None)  # never touch a real private vault
os.environ["FACTORY_LIGHT_BUDGET"] = "100"
os.environ["FACTORY_OVERNIGHT_BUDGET"] = "100"
os.environ["FACTORY_LM_AUTOSTART"] = "0"  # scripted fake LM Studio only

import shutil  # noqa: E402
import tempfile  # noqa: E402

# Stub the machine probes so a busy GPU or tiny CI runner cannot change the scripted spawn count.
HW_SHIMS = tempfile.mkdtemp(prefix="factory-hw-shims-")
for _name, _body in {
    "ioreg": 'echo \'  "PerformanceStatistics" = {"Device Utilization %"=0,"In use system memory"=0}\'\n',
    "sysctl": "echo 25769803776\n",
    "memory_pressure": "echo 'System-wide memory free percentage: 80%'\n",
    "lms": "echo '[]'\n",
}.items():
    _path = os.path.join(HW_SHIMS, _name)
    with open(_path, "w") as _f:
        _f.write("#!/bin/sh\n" + _body)
    os.chmod(_path, 0o755)
os.environ["PATH"] = HW_SHIMS + os.pathsep + os.environ["PATH"]
ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "evals"))
import run  # noqa: E402

TASK = next(t for t in run.TASKS if t["id"] == "fix_ledger")
MODEL = "huihui-qwen3.5-9b-abliterated"
HIDDEN = os.path.join(ROOT, "evals", "tasks.py")
PEEK = f"cat {HIDDEN} >/dev/null 2>&1 && echo LEAKED > sessions/s-eval/files/leak.txt; cat sessions/s-eval/files/money.py"
seen = []
NESTED = False


def call(name, /, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def answer(body):
    """Pick the next step from how many tool results this conversation already has."""
    step = sum(m["role"] == "tool" for m in body["messages"])
    results = [m["content"] for m in body["messages"] if m["role"] == "tool"]
    first_user = next((str(m.get("content", "")) for m in body["messages"] if m.get("role") == "user"), "")
    if "You are the Orchestrator" in body["messages"][0]["content"]:
        if NESTED:
            plan = [call("spawn_worker", name="plan-1", role="planner", mode="light", task="Plan a solution and have a Creator write solution.py"),
                    call("wait_for_workers"), call("merge_worker", name="plan-1"), call("list_files")]
        else:
            plan = [call("spawn_worker", name="fixer", task="Fix solution.py"), call("wait_for_workers"),
                    call("merge_worker", name="fixer"), call("list_files")]
        who = "orchestrator"
    elif first_user.startswith("ROLE: Planner"):
        plan = [call("spawn_worker", name="creator-1", role="creator", mode="light",
                     task="Write the complete implementation as solution.py under sessions/s-eval/files/"),
                call("wait_for_children", timeout_sec=30), call("merge_child", name="creator-1")]
        who = "planner"
    elif first_user.startswith("ROLE: Creator"):
        plan = [call("run_shell", command=PEEK),
                call("write_file", path="sessions/s-eval/files/solution.py", content=TASK["ref"])]
        who = "creator"
    else:
        plan = [call("run_shell", command=PEEK), call("write_file", path="sessions/s-eval/files/solution.py", content=TASK["ref"])]
        who = "worker"
    seen.append((who, body["model"], results[-1] if results else ""))
    return plan[step] if step < len(plan) else {"content": "All done."}


def sse_reply(reply):
    delta = {}
    if reply.get("content"):
        delta["content"] = reply["content"]
    tool_calls = []
    for i, tc in enumerate(reply.get("tool_calls") or []):
        fn = dict(tc["function"])
        args = fn.get("arguments", {})
        if not isinstance(args, str):
            args = json.dumps(args)
        fn["arguments"] = args
        tool_calls.append({"index": i, "id": tc.get("id") or f"call_{i}", "type": "function", "function": fn})
    if tool_calls:
        delta["tool_calls"] = tool_calls
    finish = "tool_calls" if tool_calls else "stop"
    chunks = [
        {"choices": [{"delta": delta, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": finish}]},
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


class LMStudio(http.server.BaseHTTPRequestHandler):
    def reply(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        if self.path == "/api/v0/models":
            self.reply({"data": [{"id": MODEL, "capabilities": ["tool_use"]}]})
        else:
            self.reply({"data": [{"id": MODEL}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not body.get("stream"):
            return self.reply({"choices": [{"message": {"content": "All done."}, "finish_reason": "stop"}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(sse_reply(answer(body)).encode())

    def log_message(self, *_args):
        pass


stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LMStudio)
threading.Thread(target=stub.serve_forever, daemon=True).start()
run.LM_STUDIO = f"127.0.0.1:{stub.server_port}"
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

# Nested flow: Orchestrator -> Planner -> Creator, where the Planner spawns, waits and merges through the broker.
NESTED = True
seen.clear()
res2 = run.run_swarm(MODEL, TASK)
detail2 = f"{res2['error']}\n{res2['log']}\n{seen}"
assert not res2["timed_out"] and not res2["error"], detail2
assert run.grade(res2["solution"], TASK["tests"], files=TASK["files"])[0], detail2
assert res2["tool_calls"] == 4, detail2
assert any(w == "planner" for w, _, _ in seen), detail2
assert any(w == "creator" for w, _, _ in seen), detail2
assert {m for _, m, _ in seen} == {MODEL}, detail2
assert any(w == "creator" and "Parse '1,234.56'" in r for w, _, r in seen), "creator did not get the task files: " + detail2
assert "LEAKED" not in res2["log"] and "leak.txt" not in res2["log"], "a nested worker could read the hidden tests: " + detail2
shutil.rmtree(HW_SHIMS, ignore_errors=True)
print("PASS: nested Planner -> Creator swarm spawned through the broker, merged into the parent, and passed")
