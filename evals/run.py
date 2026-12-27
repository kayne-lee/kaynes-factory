#!/usr/bin/env python3
"""Hidden-test benchmark: the Factory worker loop vs. the same local model without it.

  python3 evals/run.py --check                 # self-check: reference solutions pass their hidden tests
  python3 evals/run.py --model huihui-qwen3.5-9b-abliterated
  python3 evals/run.py --conditions baseline,retry,factory --repeat 3
  python3 evals/run.py --summary evals/results/<file>.jsonl

`baseline`: one LM Studio chat completion, no tools; the code block in the reply becomes solution.py.
`retry`:    the same calls with the worker's time budget (WORKER_TIMEOUT, 1200s) and up to
            RETRY_TRIES (6) tries, fed the errors from the example printed in the prompt.
            Shows whether tools help beyond extra attempts.
`factory`:  swarm/worker.py (the real Factory worker, tool loop with run_shell/write_file)
            in a fresh git repo under a Seatbelt jail that cannot read $HOME or this repo (so no
            peeking at evals/tasks.py) and can write only its own temp dir.
`swarm`:    the whole product: ui/server.py on a throwaway workspace, where the Orchestrator plans,
            spawns jailed workers and merges their branches. Default models only.
Hidden tests are then run, also inside the jail, against solution.py. Each task and condition is
repeated --repeat times (default 3); rows carry a `repeat` index and resume respects it.
"""

import argparse
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "evals"))
from tasks import PRELUDE, TASKS  # noqa: E402

WORKER = os.path.join(ROOT, "swarm", "worker.py")
_spec = importlib.util.spec_from_file_location("factory_worker", WORKER)
worker_tools = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker_tools)
PY = "/usr/bin/python3"  # system python lives outside $HOME, so it still runs inside the jail
LM_STUDIO = os.environ.get("LM_STUDIO_HOST") or "127.0.0.1:1234"


def lm_studio_base() -> str:
    return worker_tools.lm_studio_url(LM_STUDIO)


SUFFIX = "\n\nWrite the complete implementation to `solution.py` in the current directory. Python 3.9, standard library only."
WORKER_TIMEOUT = 1200  # seconds per factory attempt; whatever solution.py exists then is still graded
RETRY_TRIES = 6  # maximum retry-baseline attempts inside the same WORKER_TIMEOUT budget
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
        "FACTORY_WORKER": "eval", "LM_STUDIO_HOST": LM_STUDIO,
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


def write_files(folder: str, files: dict) -> None:
    for name, text in files.items():
        with open(os.path.join(folder, name), "w") as f:
            f.write(text)


def grade(solution_src: str, tests: str, timeout: int = 30, files: dict = {}) -> tuple:
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="factory-grade-"))
    try:
        write_files(tmp, {**files, "solution.py": solution_src, "test_hidden.py":
                          "from solution import *\n" + PRELUDE + tests + "\nprint('HIDDEN-TESTS-DONE')\n"})
        code, out = run_jailed(tmp, [PY, "-B", "test_hidden.py"], timeout)
        if code is None:
            return False, "timeout"
        # The marker stops a solution that calls exit(0) on import from passing.
        return code == 0 and "HIDDEN-TESTS-DONE" in out, out[-400:]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ask(model: str, messages: list, timeout: float) -> tuple:
    """One chat call. Returns (code from the reply, reply text, raw reply)."""
    payload = json.dumps({"model": model, "stream": False, "messages": messages}).encode()
    req = urllib.request.Request(f"{lm_studio_base()}/v1/chat/completions", data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        reply = json.loads(resp.read())
    text = ((reply["choices"][0].get("message") or {}).get("content") or "")
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text, re.S)
    return max(blocks, key=len) if blocks else text, text, reply


def first_messages(task: dict) -> list:
    existing = "".join(f"\n\n`{n}`:\n```python\n{t}```" for n, t in task.get("files", {}).items())
    return [{"role": "system", "content": BASELINE_SYSTEM},
            {"role": "user", "content": task["prompt"] + SUFFIX + existing}]


def run_baseline(model: str, task: dict) -> dict:
    try:
        code, _, reply = ask(model, first_messages(task), WORKER_TIMEOUT)
    except TimeoutError:
        return {"solution": "", "tool_calls": 0, "timed_out": True, "error": "timeout", "log": ""}
    except (urllib.error.URLError, OSError) as exc:
        return {"solution": "", "tool_calls": 0, "timed_out": False, "error": str(exc), "log": ""}
    return {"solution": code, "tool_calls": 0, "timed_out": False, "error": "", "log": json.dumps(reply, indent=1)}


def example_test(task: dict) -> str:
    """The examples printed in the prompt, as asserts. Nothing hidden is used."""
    examples = re.search(r"\nExamples?: (.*)", task["prompt"])[1]
    if "; " in examples:  # a sequence of statements ending in a comparison
        *setup, last = examples.split("; ")
        return "\n".join([*setup, f"assert {last}\n"])
    found = re.findall(r"[a-zA-Z_]+\(.*?\)+(?:\.\w+\(.*?\))? (?:==|is) .+?(?=, [a-z_]+\(|$)", examples)
    imports = "".join(f"import {n[:-3]}\n" for n in task.get("files", {}) if n != "solution.py")
    return imports + "".join(f"assert {e}\n" for e in found)


def run_retry(model: str, task: dict) -> dict:
    """Same time budget as the worker, no tools: run the prompt's own example and feed errors back."""
    deadline = time.monotonic() + WORKER_TIMEOUT
    messages, log, code, tries, timed_out = first_messages(task), [], "", 0, False
    while tries < RETRY_TRIES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        tries += 1
        try:
            code, text, reply = ask(model, messages, remaining)
        except TimeoutError:
            timed_out = True
            break
        except (urllib.error.URLError, OSError) as exc:
            return {"solution": code, "tool_calls": tries, "timed_out": False, "log": "\n\n".join(log),
                    "time_budget": WORKER_TIMEOUT, "max_attempts": RETRY_TRIES, "error": str(exc)}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        ok, err = grade(code, example_test(task), files=task.get("files", {}),
                        timeout=min(30, remaining))
        log.append(json.dumps(reply, indent=1) + f"\nexample {'passed' if ok else 'failed: ' + err}")
        if ok:
            break
        messages = first_messages(task) + [{"role": "assistant", "content": text},
                                           {"role": "user", "content": f"The example fails:\n{err}\nReply with the corrected solution.py."}]
    return {"solution": code, "tool_calls": tries, "timed_out": timed_out, "log": "\n\n".join(log),
            "time_budget": WORKER_TIMEOUT, "max_attempts": RETRY_TRIES, "error": ""}


def run_factory(model: str, task: dict) -> dict:
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="factory-eval-"))
    try:
        subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
        write_files(tmp, task.get("files", {}))
        code, out = run_jailed(tmp, [PY, "-u", WORKER, model, task["prompt"] + SUFFIX], WORKER_TIMEOUT)
        path = os.path.join(tmp, "solution.py")
        src = open(path).read() if os.path.exists(path) else ""
        return {"solution": src, "tool_calls": out.count("\n[Tool] "), "timed_out": code is None,
                "log": out, "time_budget": WORKER_TIMEOUT}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# The Orchestrator gives its workers the default model of its mode, so another model would be mixed with it.
SWARM_MODES = {"huihui-qwen3.5-9b-abliterated": "light", "gpt-oss-20b-abliterated": "overnight"}
SWARM_SUFFIX = "\n\nSave the complete implementation as `solution.py` in this session's workspace. Python 3.9, standard library only."


def swarm_server_env(workspace: str, base_env: dict | None = None) -> dict:
    """Env for the eval's own Command Center server: never manage/unload the shared LM Studio server."""
    env = dict(os.environ if base_env is None else base_env)
    env["FACTORY_WORKSPACE"] = workspace
    env["LM_STUDIO_HOST"] = LM_STUDIO
    env["FACTORY_LM_AUTOSTART"] = "0"
    env.setdefault("FACTORY_LM_IDLE_SECONDS", "86400")
    return env


def run_swarm(model: str, task: dict) -> dict:
    mode = SWARM_MODES[model]
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="factory-eval-"))
    files = os.path.join(tmp, "sessions", "s-eval", "files")
    os.makedirs(files)
    write_files(tmp, {".gitignore": ".worktrees/\nBOARD.md\n"})
    write_files(files, task.get("files", {}))
    git = ["git", "-c", "user.name=eval", "-c", "user.email=eval@localhost", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "start"]):
        subprocess.run([*git, *args], cwd=tmp, check=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{s.getsockname()[1]}"
    server = subprocess.Popen(
        ["uv", "run", "-q", "--script", os.path.join(ROOT, "ui", "server.py"), "--port", base.rsplit(":", 1)[1]],
        env=swarm_server_env(tmp, os.environ), stdout=subprocess.DEVNULL, start_new_session=True)
    timed_out = threading.Event()
    timer = None
    try:
        for _ in range(120):  # the first start may install packages
            try:
                page = urllib.request.urlopen(base, timeout=5).read().decode()
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("the Factory server did not start")
        token = re.search(r'name="factory-token" content="([^"]+)"', page)[1]

        def post(path: str, body: dict, timeout: float):
            headers = {"Content-Type": "application/json", "X-Factory-Token": token}
            return urllib.request.urlopen(urllib.request.Request(base + path, json.dumps(body).encode(), headers), timeout=timeout)

        def stop() -> None:
            timed_out.set()
            post("/api/sessions/stop_all", {"session_id": "s-eval"}, 60).close()

        timer = threading.Timer(WORKER_TIMEOUT, stop)
        timer.start()
        chat = {"session_id": "s-eval", "mode": mode, "model": model,
                "messages": [{"role": "user", "content": task["prompt"] + SWARM_SUFFIX}]}
        with post("/api/chat", chat, WORKER_TIMEOUT + 120) as resp:
            events = [json.loads(line) for line in resp]
        path = os.path.join(files, "solution.py")
        src = open(path).read() if os.path.exists(path) else ""
        text = "".join((e.get("message") or {}).get("content") or "" for e in events)
        steps = [json.dumps(e) for e in events if "message" not in e]
        error = next((str(e["error"]) for e in events if "error" in e), "")
        return {"solution": src, "tool_calls": sum("tool_call" in e for e in events), "timed_out": timed_out.is_set(),
                "error": error, "time_budget": WORKER_TIMEOUT, "log": "\n".join(steps) + "\n\n" + text}
    finally:
        if timer:
            timer.cancel()
        server.terminate()  # lets the server stop its workers
        try:
            server.wait(20)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(server.pid, signal.SIGKILL)
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


CONDITIONS = {"baseline": run_baseline, "retry": run_retry, "factory": run_factory, "swarm": run_swarm}


def repeat_of(row: dict) -> int:
    """Repeat index for new rows (`repeat`) and older rows (`run`)."""
    return row.get("repeat", row.get("run", 1))


def load_done(path: str) -> set:
    """Completed (task, condition, repeat) keys. A single repeat does not mark the others done."""
    if not os.path.exists(path):
        return set()
    return {(r["task"], r["condition"], repeat_of(r)) for r in map(json.loads, open(path))}


def resume_config_error(path: str, model: str, timeout: int) -> str | None:
    """Refuse to resume an output file that mixes models or timeouts."""
    if not os.path.exists(path):
        return None
    rows = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if isinstance(row, dict):
                    rows.append(row)
    except (OSError, ValueError) as exc:
        return f"Could not read existing output {path}: {exc}"
    for row in rows:
        row_model = row.get("model")
        if row_model and row_model != model:
            return (f"{path} already contains rows for model '{row_model}', not '{model}'. "
                    "Use a separate --out file.")
        if row.get("condition") in ("retry", "factory", "swarm"):
            budget = row.get("time_budget")
            if budget is not None and int(budget) != int(timeout):
                return (f"{path} already contains rows with timeout {budget}s, not {timeout}s. "
                        "Use a separate --out file for a different timeout.")
    return None


def _run_attempt(model, cond, task, repeat, out, log_dir, write_lock, emit_lock):
    with emit_lock:
        print(f"[{time.strftime('%H:%M:%S')}] START {task['id']} {cond} r{repeat}", flush=True)
    t0 = time.monotonic()
    try:
        res = CONDITIONS[cond](model, task)
    except Exception as exc:  # a crashed attempt counts as a fail, not an aborted run
        res = {"solution": "", "tool_calls": 0, "error": str(exc)}
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, f"{task['id']}-{cond}-{repeat}.log"), "w") as f:
        f.write(res.get("log", "") + "\n\n=== solution.py ===\n" + res["solution"])
    seconds = round(time.monotonic() - t0, 1)
    passed, err = grade(res["solution"], task["tests"], files=task.get("files", {}))
    row = {"task": task["id"], "condition": cond, "repeat": repeat, "run": repeat,
           "model": model, "passed": passed, "seconds": seconds,
           "tool_calls": res.get("tool_calls", 0),
           "timed_out": res.get("timed_out", False),
           "time_budget": res.get("time_budget", WORKER_TIMEOUT if cond in ("retry", "factory", "swarm") else None),
           "max_attempts": res.get("max_attempts", RETRY_TRIES if cond == "retry" else None),
           "error": res.get("error") or ("" if passed else err)}
    with write_lock:
        with open(out, "a") as f:
            f.write(json.dumps(row) + "\n")
    with emit_lock:
        print(f"{task['id']:<18} {cond:<9} r{repeat} {'PASS' if passed else 'fail'}  "
              f"{seconds}s  tools={row['tool_calls']}", flush=True)
    return row


def summarize(path: str) -> None:
    rows = [json.loads(line) for line in open(path)]
    tasks = sorted({r["task"] for r in rows})
    repeats = sorted({repeat_of(r) for r in rows})
    print(f"\n{path}  ({len(tasks)} tasks, {len(repeats)} repeat(s), {len(rows)} rows)")
    print(f"{'condition':<10} {'sample':>6} {'pass rate':>10} {'repeat spread':>15} "
          f"{'tasks min/mean/max':>19} {'mean s':>7} {'tools':>6} {'timeouts':>8} {'budget':>8}")
    for cond in CONDITIONS:
        rs = [r for r in rows if r["condition"] == cond]
        if not rs:
            continue
        n = len(rs)
        passed = sum(bool(r["passed"]) for r in rs)
        by_repeat = {}
        for r in rs:
            by_repeat.setdefault(repeat_of(r), []).append(bool(r["passed"]))
        if len(by_repeat) > 1:
            rates = [100 * sum(v) / len(v) for _, v in sorted(by_repeat.items())]
            spread = f"{min(rates):.0f}%-{max(rates):.0f}%"
        else:
            spread = "-"
        per_task = []
        for t in tasks:
            trs = [r for r in rs if r["task"] == t]
            if trs:
                per_task.append(sum(bool(r["passed"]) for r in trs) / len(trs))
        task_spread = f"{min(per_task):.1f}/{sum(per_task)/len(per_task):.1f}/{max(per_task):.1f}"
        budgets = sorted({r["time_budget"] if r.get("time_budget") is not None
                          else (WORKER_TIMEOUT if cond in ("retry", "factory") else None)
                          for r in rs} - {None})
        budget = ",".join(f"{b:.0f}s" for b in budgets) if budgets else "-"
        print(f"{cond:<10} {n:>6} {passed:>3}/{n:<3}{100*passed/n:>4.0f}% {spread:>15} "
              f"{task_spread:>19} {sum(r['seconds'] for r in rs)/n:>7.0f} "
              f"{sum(r['tool_calls'] for r in rs)/n:>6.1f} "
              f"{sum(r.get('timed_out', False) for r in rs):>8} {budget:>8}")
        if cond == "retry":
            attempts = max(r.get("max_attempts") if r.get("max_attempts") is not None else RETRY_TRIES
                           for r in rs)
            print(f"{'':<10} retry: budget {budget} wall clock, up to {attempts} attempt(s)")
    by = {}
    for r in rows:
        by.setdefault(r["task"], {}).setdefault(r["condition"], []).append(bool(r["passed"]))
    for t in tasks:
        parts = []
        for cond in CONDITIONS:
            if cond in by.get(t, {}):
                vals = by[t][cond]
                parts.append(f"{cond} {sum(vals)}/{len(vals)}")
        print(f"  {t:<22} " + "  ".join(parts))


def main() -> int:
    global WORKER_TIMEOUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="huihui-qwen3.5-9b-abliterated")
    ap.add_argument("--conditions", default="baseline,factory", help="any of baseline, retry, factory, swarm")
    ap.add_argument("--repeat", "--runs", dest="repeat", type=int, default=3,
                    help="attempts per task and condition (default 3; use 1 for a quick run)")
    ap.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    ap.add_argument("--jobs", type=int, default=1, help="concurrent attempts (default 1)")
    ap.add_argument("--timeout", type=int, default=None,
                    help=f"per-attempt timeout in seconds (default {WORKER_TIMEOUT})")
    ap.add_argument("--out", default="")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--summary", default="")
    a = ap.parse_args()
    timeout = WORKER_TIMEOUT if a.timeout is None else a.timeout
    if a.jobs < 1:
        ap.error("--jobs must be at least 1")
    if timeout < 1:
        ap.error("--timeout must be at least 1")

    if a.summary:
        summarize(a.summary)
        return 0
    if a.check:

        def problems(t: dict) -> list:
            files = t.get("files", {})
            checks = [("reference solution failed", grade(t["ref"], t["tests"], files=files)[0]),
                      ("empty solution passed", not grade("", t["tests"], files=files)[0]),
                      ("example failed", grade(t["ref"], example_test(t), files=files)[0]),
                      ("starting code passed", not (files and grade(files["solution.py"], t["tests"], files=files)[0]))]
            return [f"{t['id']} ({name})" for name, ok in checks if not ok]

        with ThreadPoolExecutor(4) as pool:
            bad = [p for found in pool.map(problems, TASKS) for p in found]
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

    if "swarm" in a.conditions.split(",") and a.model not in SWARM_MODES:
        ap.error(f"swarm runs only with a default model: {', '.join(SWARM_MODES)}")
    tasks = [t for t in TASKS if not a.tasks or t["id"] in a.tasks.split(",")]
    out = a.out or os.path.join(ROOT, "evals", "results",
                                f"{a.model.replace('/', '_').replace(':', '-')}-{time.strftime('%Y%m%d-%H%M')}.jsonl")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if a.repeat < 1:
        ap.error("--repeat must be at least 1")
    config_error = resume_config_error(out, a.model, timeout)
    if config_error:
        print(config_error, file=sys.stderr)
        return 2
    done = load_done(out)  # resume an interrupted run, one (task, condition, repeat) at a time
    attempts = []
    for repeat in range(1, a.repeat + 1):
        for t in tasks:
            for cond in a.conditions.split(","):
                if (t["id"], cond, repeat) not in done:
                    attempts.append((cond, t, repeat))
    log_dir = os.path.join(ROOT, "evals", "logs", os.path.basename(out).removesuffix(".jsonl"))
    write_lock = threading.Lock()
    emit_lock = threading.Lock()
    original_timeout = WORKER_TIMEOUT
    WORKER_TIMEOUT = timeout
    try:
        if a.jobs == 1:
            for cond, t, repeat in attempts:
                _run_attempt(a.model, cond, t, repeat, out, log_dir, write_lock, emit_lock)
        else:
            with ThreadPoolExecutor(max_workers=a.jobs) as pool:
                futures = [pool.submit(_run_attempt, a.model, cond, t, repeat, out, log_dir,
                                       write_lock, emit_lock)
                           for cond, t, repeat in attempts]
                for future in futures:
                    future.result()
        summarize(out)
    finally:
        WORKER_TIMEOUT = original_timeout
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
