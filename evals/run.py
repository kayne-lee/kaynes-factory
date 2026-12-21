#!/usr/bin/env python3
"""Hidden-test benchmark: one-shot model vs. the Factory worker loop, same local model.

  python3 evals/run.py --check                 # self-check: reference solutions pass their hidden tests
  python3 evals/run.py --model huihui_ai/qwen3.5-abliterated:9b
  python3 evals/run.py --summary evals/results/<file>.jsonl

`baseline`: one Ollama chat call, no tools; the code block in the reply becomes solution.py.
`factory`:  swarm/worker.py (the real Factory worker, tool loop with run_shell/write_file)
            in a fresh git repo under a Seatbelt jail that cannot read $HOME or this repo (so no
            peeking at evals/tasks.py) and can write only its own temp dir.
Hidden tests are then run, also inside the jail, against solution.py.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "evals"))
from tasks import PRELUDE, TASKS  # noqa: E402

WORKER = os.path.join(ROOT, "swarm", "worker.py")
PY = "/usr/bin/python3"  # system python lives outside $HOME, so it still runs inside the jail
SUFFIX = "\n\nWrite the complete implementation to `solution.py` in the current directory. Python 3.9, standard library only."
WORKER_TIMEOUT = 1200  # seconds per factory attempt; whatever solution.py exists then is still graded
BASELINE_SYSTEM = "You are an expert Python programmer. Reply with the complete contents of solution.py in a single ```python code block."


def jail(tmp: str) -> str:
    home = os.path.realpath(os.path.expanduser("~"))
    return f"""(version 1)
(allow default)
(deny file-write*)
(allow file-write* (subpath "{tmp}") (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/ttys[0-9]+$"))
(deny file-read-data (subpath "{home}") (subpath "{ROOT}"))
(allow file-read-data (subpath "{tmp}") (literal "{os.path.realpath(WORKER)}"))
"""


def run_jailed(tmp: str, argv: list, timeout: int) -> tuple:
    """Return (exit code or None on timeout, combined output)."""
    profile = os.path.join(tmp, ".jail.sb")
    with open(profile, "w") as f:
        f.write(jail(tmp))
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": tmp, "TMPDIR": tmp, "LANG": "en_US.UTF-8",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "eval", "GIT_AUTHOR_EMAIL": "eval@localhost",
        "GIT_COMMITTER_NAME": "eval", "GIT_COMMITTER_EMAIL": "eval@localhost",
        "FACTORY_WORKER": "eval",
    }
    # Output goes to a file and the whole process group is killed: with pipes, a surviving
    # grandchild keeps the pipe open and the timeout never returns.
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(["sandbox-exec", "-f", profile, *argv], cwd=tmp, env=env,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            p.wait()
        out.seek(0)
        return code, out.read().decode("utf-8", errors="replace").replace(tmp, "<tmp>")


def grade(solution_src: str, tests: str, timeout: int = 30) -> tuple:
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="factory-grade-"))
    try:
        with open(os.path.join(tmp, "solution.py"), "w") as f:
            f.write(solution_src)
        with open(os.path.join(tmp, "test_hidden.py"), "w") as f:
            f.write("from solution import *\n" + PRELUDE + tests + "\nprint('HIDDEN-TESTS-DONE')\n")
        code, out = run_jailed(tmp, [PY, "-B", "test_hidden.py"], timeout)
        if code is None:
            return False, "timeout"
        # The marker stops a solution that calls exit(0) on import from passing.
        return code == 0 and "HIDDEN-TESTS-DONE" in out, out[-400:]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_baseline(model: str, task: dict) -> dict:
    payload = json.dumps({
        "model": model, "stream": False, "keep_alive": "5m", "options": {"num_ctx": 16384},
        "messages": [{"role": "system", "content": BASELINE_SYSTEM},
                     {"role": "user", "content": task["prompt"] + SUFFIX}],
    }).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as resp:
        reply = json.loads(resp.read())
    text = reply["message"]["content"]
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text, re.S)
    return {"solution": max(blocks, key=len) if blocks else text, "tool_calls": 0,
            "timed_out": False, "log": json.dumps(reply, indent=1)}


def run_factory(model: str, task: dict) -> dict:
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="factory-eval-"))
    try:
        subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
        code, out = run_jailed(tmp, [PY, "-u", WORKER, model, task["prompt"] + SUFFIX], WORKER_TIMEOUT)
        path = os.path.join(tmp, "solution.py")
        src = open(path).read() if os.path.exists(path) else ""
        return {"solution": src, "tool_calls": out.count("\n[Tool] "), "timed_out": code is None, "log": out}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def summarize(path: str) -> None:
    rows = [json.loads(line) for line in open(path)]
    print(f"\n{path}  ({len({r['task'] for r in rows})} tasks)")
    print(f"{'condition':<10} {'pass@1':>12} {'mean s':>8} {'mean tools':>11} {'timeouts':>9}")
    for cond in ("baseline", "factory"):
        rs = [r for r in rows if r["condition"] == cond]
        if rs:
            p = sum(r["passed"] for r in rs)
            print(f"{cond:<10} {p:>3}/{len(rs):<3}{100*p/len(rs):>5.0f}% "
                  f"{sum(r['seconds'] for r in rs)/len(rs):>8.0f} {sum(r['tool_calls'] for r in rs)/len(rs):>11.1f} "
                  f"{sum(r.get('timed_out', False) for r in rs):>9}")
    by = {}
    for r in rows:
        by.setdefault(r["task"], {})[r["condition"]] = "PASS" if r["passed"] else "fail"
    for t, c in by.items():
        print(f"  {t:<18} baseline={c.get('baseline', '-'):<5} factory={c.get('factory', '-')}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="huihui_ai/qwen3.5-abliterated:9b")
    ap.add_argument("--conditions", default="baseline,factory")
    ap.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    ap.add_argument("--out", default="")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--summary", default="")
    a = ap.parse_args()

    if a.summary:
        summarize(a.summary)
        return 0
    if a.check:
        bad = [t["id"] for t in TASKS if not grade(t["ref"], t["tests"])[0]]
        bad += [t["id"] + " (empty solution passed)" for t in TASKS if grade("", t["tests"])[0]]
        if grade("raise SystemExit(0)", TASKS[0]["tests"])[0]:
            bad.append("early exit(0) passed")
        t0 = time.monotonic()
        grade("import os\nos.system('sleep 20; true')", TASKS[0]["tests"], timeout=2)
        if time.monotonic() - t0 > 10:
            bad.append("timeout did not kill child processes")
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="factory-jail-"))
        if run_jailed(tmp, ["/bin/cat", os.path.join(ROOT, "evals", "tasks.py")], 10)[0] == 0:
            bad.append("jail can read the hidden tests")
        shutil.rmtree(tmp)
        print(f"{len(TASKS)} tasks and 3 harness guards checked; failures: {bad or 'none'}")
        return 1 if bad else 0

    tasks = [t for t in TASKS if not a.tasks or t["id"] in a.tasks.split(",")]
    out = a.out or os.path.join(ROOT, "evals", "results",
                                f"{a.model.replace('/', '_').replace(':', '-')}-{time.strftime('%Y%m%d-%H%M')}.jsonl")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    done = set()
    if os.path.exists(out):  # resume an interrupted run
        done = {(r["task"], r["condition"]) for r in map(json.loads, open(out))}
    for t in tasks:
        for cond in a.conditions.split(","):
            if (t["id"], cond) in done:
                continue
            t0 = time.monotonic()
            try:
                res = (run_baseline if cond == "baseline" else run_factory)(a.model, t)
            except Exception as exc:  # a crashed attempt counts as a fail, not an aborted run
                res = {"solution": "", "tool_calls": 0, "error": str(exc)}
            log_dir = os.path.join(ROOT, "evals", "logs", os.path.basename(out).removesuffix(".jsonl"))
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, f"{t['id']}-{cond}.log"), "w") as f:
                f.write(res.get("log", "") + "\n\n=== solution.py ===\n" + res["solution"])
            seconds = round(time.monotonic() - t0, 1)
            passed, err = grade(res["solution"], t["tests"])
            row = {"task": t["id"], "condition": cond, "model": a.model, "passed": passed,
                   "seconds": seconds, "tool_calls": res["tool_calls"],
                   "timed_out": res.get("timed_out", False),
                   "error": res.get("error") or ("" if passed else err)}
            with open(out, "a") as f:
                f.write(json.dumps(row) + "\n")
            print(f"{t['id']:<18} {cond:<9} {'PASS' if passed else 'fail'}  {row['seconds']}s  tools={row['tool_calls']}", flush=True)
    summarize(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
