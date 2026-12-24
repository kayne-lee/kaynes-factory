#!/usr/bin/env python3
"""Model-free checks for eval repeat/resume/summary and the retry baseline."""

import contextlib
import io
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "evals"))
import run  # noqa: E402


def quiet(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args)
    return result, out.getvalue()


def check_new_tasks_have_starter_files():
    harder = ["fix_pricing", "fix_ttl_cache", "fix_router", "fix_config_migration", "fix_dijkstra"]
    tasks = {t["id"]: t for t in run.TASKS}
    for tid in harder:
        files = tasks[tid].get("files", {})
        assert "solution.py" in files and len(files) >= 2, tid


def check_repeat_resume_and_defaults():
    calls = []
    original_conditions, original_grade = run.CONDITIONS.copy(), run.grade
    task = next(t for t in run.TASKS if t["id"] == "int_to_roman")

    def fake_baseline(model, t):
        calls.append((model, t["id"]))
        return {"solution": t["ref"], "tool_calls": 0, "timed_out": False, "log": ""}

    run.CONDITIONS["baseline"] = fake_baseline
    run.grade = lambda code, tests, timeout=30, files={}: (True, "")
    tmp = tempfile.mkdtemp(prefix="eval-repeat-test-")
    out = os.path.join(tmp, "results.jsonl")
    try:
        argv = sys.argv
        sys.argv = ["run.py", "--tasks", task["id"], "--conditions", "baseline", "--out", out]
        try:
            _, _ = quiet(run.main)
        finally:
            sys.argv = argv
        rows = [json.loads(line) for line in open(out)]
        assert len(calls) == 3 and len(rows) == 3, "default --repeat should be 3"
        assert [r["repeat"] for r in rows] == [1, 2, 3]
        assert all(r["time_budget"] is None for r in rows)

        calls.clear()
        sys.argv = ["run.py", "--tasks", task["id"], "--conditions", "baseline", "--out", out]
        try:
            quiet(run.main)
        finally:
            sys.argv = argv
        assert calls == [], "completed repeats were not skipped"

        with open(out) as f:
            first = f.readline()
        with open(out, "w") as f:
            f.write(first)
        calls.clear()
        sys.argv = ["run.py", "--tasks", task["id"], "--conditions", "baseline", "--repeat", "3", "--out", out]
        try:
            quiet(run.main)
        finally:
            sys.argv = argv
        rows = [json.loads(line) for line in open(out)]
        assert len(calls) == 2, "resume treated task+condition as done after one repeat"
        assert [r["repeat"] for r in rows] == [1, 2, 3]

        quick = os.path.join(tmp, "quick.jsonl")
        calls.clear()
        sys.argv = ["run.py", "--tasks", task["id"], "--conditions", "baseline", "--repeat", "1", "--out", quick]
        try:
            quiet(run.main)
        finally:
            sys.argv = argv
        assert len(calls) == 1 and len(open(quick).readlines()) == 1
    finally:
        run.CONDITIONS.clear()
        run.CONDITIONS.update(original_conditions)
        run.grade = original_grade


def check_resume_keys_and_summary():
    tmp = tempfile.mkdtemp(prefix="eval-summary-test-")
    path = os.path.join(tmp, "results.jsonl")
    rows = [
        {"task": "b", "condition": "retry", "repeat": 1, "passed": True, "seconds": 10, "tool_calls": 1,
         "timed_out": False, "time_budget": 1200, "max_attempts": 6},
        {"task": "b", "condition": "retry", "repeat": 2, "passed": True, "seconds": 20, "tool_calls": 3,
         "timed_out": False, "time_budget": 1200, "max_attempts": 6},
        {"task": "a", "condition": "retry", "repeat": 1, "passed": True, "seconds": 30, "tool_calls": 2,
         "timed_out": False, "time_budget": 1200, "max_attempts": 6},
        {"task": "a", "condition": "retry", "repeat": 2, "passed": False, "seconds": 40, "tool_calls": 4,
         "timed_out": False, "time_budget": 1200, "max_attempts": 6},
        {"task": "a", "condition": "baseline", "run": 1, "passed": False, "seconds": 5, "tool_calls": 0,
         "timed_out": False},
    ]
    with open(path, "w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")

    done = run.load_done(path)
    assert done == {("a", "retry", 1), ("a", "retry", 2), ("b", "retry", 1),
                    ("b", "retry", 2), ("a", "baseline", 1)}
    assert run.load_done(os.path.join(tmp, "missing.jsonl")) == set()

    _, text = quiet(run.summarize, path)
    assert "2 tasks, 2 repeat(s), 5 rows" in text, text
    assert "3/4" in text and "75%" in text, text
    assert "50%-100%" in text, text
    assert "0.5/0.8/1.0" in text, text
    assert "1200s" in text and "up to 6 attempt(s)" in text, text
    lines = text.splitlines()
    assert any(line.strip().startswith("a ") and "baseline 0/1" in line and "retry 1/2" in line
               for line in lines), text
    assert any(line.strip().startswith("b ") and "retry 2/2" in line for line in lines), text
    _, second = quiet(run.summarize, path)
    assert text == second, "summary output is not deterministic"


def check_retry_baseline():
    task = next(t for t in run.TASKS if t["id"] == "int_to_roman")
    original_ask, original_grade = run.ask, run.grade
    try:
        # Succeeds on the second attempt, after the example error is fed back.
        seen = []

        def ask_then_pass(model, messages, timeout):
            seen.append((messages, timeout))
            return ("bad", "bad reply", {}) if len(seen) == 1 else ("good", "good reply", {})

        run.ask = ask_then_pass
        run.grade = lambda code, tests, timeout=30, files={}: (
            code == "good", "" if code == "good" else "example error")
        res = run.run_retry("m", task)
        assert len(seen) == 2, seen
        assert res["tool_calls"] == 2 and res["solution"] == "good"
        assert res["time_budget"] == run.WORKER_TIMEOUT == 1200
        assert res["max_attempts"] == run.RETRY_TRIES == 6
        assert res["timed_out"] is False
        assert "example error" in seen[1][0][-1]["content"]
        assert seen[0][1] <= run.WORKER_TIMEOUT

        # Gives up after RETRY_TRIES bad attempts.
        attempts = []

        def always_bad(model, messages, timeout):
            attempts.append(timeout)
            return "bad", "bad reply", {}

        run.ask = always_bad
        run.grade = lambda code, tests, timeout=30, files={}: (False, "still bad")
        res = run.run_retry("m", task)
        assert len(attempts) == run.RETRY_TRIES == 6
        assert res["tool_calls"] == 6 and res["solution"] == "bad"

        # A timed-out call ends the retry loop and is marked explicitly.
        run.ask = lambda *a: (_ for _ in ()).throw(TimeoutError())
        res = run.run_retry("m", task)
        assert res["timed_out"] is True and res["tool_calls"] == 1
        assert res["time_budget"] == run.WORKER_TIMEOUT
    finally:
        run.ask, run.grade = original_ask, original_grade


def check_legacy_retry_summary():
    tmp = tempfile.mkdtemp(prefix="eval-legacy-summary-test-")
    path = os.path.join(tmp, "results.jsonl")
    row = {"task": "a", "condition": "retry", "run": 1, "passed": False, "seconds": 7,
           "tool_calls": 2, "timed_out": False}
    with open(path, "w") as f:
        f.write(json.dumps(row) + "\n")
    _, text = quiet(run.summarize, path)
    assert "1200s" in text and "up to 6 attempt(s)" in text, text
    assert "up to 0 attempt(s)" not in text, text


def check_retry_budget():
    task = next(t for t in run.TASKS if t["id"] == "int_to_roman")
    original_ask, original_grade = run.ask, run.grade
    original_time, original_timeout = run.time, run.WORKER_TIMEOUT

    class FakeTime:
        t = 0.0

        def monotonic(self):
            return self.t

    fake, calls, grade_timeouts = FakeTime(), [], []
    try:
        run.time = fake
        run.WORKER_TIMEOUT = 10

        def ask(model, messages, timeout):
            calls.append(timeout)
            fake.t += 4
            return "bad", "bad", {}

        def grade(code, tests, timeout=30, files={}):
            grade_timeouts.append(timeout)
            return False, "still bad"

        run.ask, run.grade = ask, grade
        res = run.run_retry("m", task)
        assert calls == [10, 6, 2], calls
        assert grade_timeouts == [6, 2], grade_timeouts
        assert res["timed_out"] is True and res["tool_calls"] == 3
        assert res["time_budget"] == 10 and res["max_attempts"] == run.RETRY_TRIES
    finally:
        run.ask, run.grade = original_ask, original_grade
        run.time, run.WORKER_TIMEOUT = original_time, original_timeout


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("check_"):
            fn()
            print(f"PASS: {name}")
    print("PASS: eval repeat, resume, summary and retry checks passed")
