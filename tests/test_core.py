#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi>=0.115.0", "uvicorn[standard]>=0.32.0", "httpx>=0.27.0"]
# ///
"""Core logic tests. Uses a throwaway workspace repo and never contacts a real LM Studio."""

import asyncio
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
WS = os.path.realpath(tempfile.mkdtemp(prefix="factory-core-test-"))
os.environ["FACTORY_WORKSPACE"] = WS
for _budget_env in ("FACTORY_LIGHT_BUDGET", "FACTORY_OVERNIGHT_BUDGET", "FACTORY_MAX_WORKERS"):
    os.environ.pop(_budget_env, None)
os.environ.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@localhost",
                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@localhost")
os.environ["FACTORY_LM_AUTOSTART"] = "0"  # tests use stub/fake LM Studio, never the real LM Studio server
sys.dont_write_bytecode = True
sys.path[:0] = [os.path.join(ROOT, "ui"), os.path.join(ROOT, "swarm")]

import httpx  # noqa: E402
import config  # noqa: E402
import orchestrator  # noqa: E402
import server  # noqa: E402
import sessions  # noqa: E402
import worker  # noqa: E402
import workers  # noqa: E402
import hardware  # noqa: E402
import lm_studio  # noqa: E402
import broker  # noqa: E402
from fastapi import HTTPException  # noqa: E402

for _m in (config, orchestrator, sessions, workers):
    _m.LM_STUDIO_URL = "http://127.0.0.1:9"  # closed port


def git(*args, cwd=WS):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def write(rel, text):
    path = os.path.join(WS, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def read(rel):
    with open(os.path.join(WS, rel), encoding="utf-8") as f:
        return f.read()


def add_worker(name, filename="mine.txt"):
    """Create worker/<name> with one committed file in its own worktree."""
    git("worktree", "add", "-q", f".worktrees/{name}", "-b", f"worker/{name}")
    write(f".worktrees/{name}/{filename}", name)
    wt = os.path.join(WS, ".worktrees", name)
    git("add", "-A", cwd=wt)
    git("commit", "-qm", f"work from {name}", cwd=wt)
    return wt


def branch_exists(name):
    return bool(git("branch", "--list", f"worker/{name}").strip())


def sse(chunks):
    """Turn canned chunk dicts into an LM Studio /v1/chat/completions SSE stream."""
    if isinstance(chunks, dict):
        chunks = [chunks]
    out = []
    for chunk in chunks:
        msg = chunk.get("message") or {}
        delta = {}
        if msg.get("content"):
            delta["content"] = msg["content"]
        if msg.get("tool_calls"):
            delta["tool_calls"] = []
            for i, tc in enumerate(msg["tool_calls"]):
                fn = dict(tc.get("function") or {})
                args = fn.get("arguments", {})
                if not isinstance(args, str):
                    args = json.dumps(args)
                fn["arguments"] = args
                delta["tool_calls"].append({
                    "index": i, "id": tc.get("id") or f"call_{i}", "type": "function", "function": fn,
                })
        finish = chunk.get("done_reason") or ("stop" if chunk.get("done") else None)
        if delta or finish:
            out.append("data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]}) + "\n\n")
    out.append("data: [DONE]\n\n")
    return "".join(out).encode()


def raw_sse(*chunks):
    """Build an SSE payload from raw top-level chunk dicts (already in OpenAI streaming shape)."""
    out = []
    for chunk in chunks:
        if chunk == "[DONE]":
            out.append("data: [DONE]\n\n")
        else:
            out.append("data: " + json.dumps(chunk) + "\n\n")
    return "".join(out).encode()


def reply(content, status=200):
    """A canned LM Studio non-streaming response."""
    return httpx.Response(
        status,
        json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        request=httpx.Request("POST", "http://x"),
    )


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(WS, ignore_errors=True)
        os.makedirs(WS)
        git("init", "-qb", "main")
        write(".gitignore", ".worktrees/\n")
        git("add", "-A")
        git("commit", "-qm", "init")
        workers.SESSIONS.clear()
        workers.clear_spawn_queue()


class WorkerBranches(Base):
    def test_running_worker_is_not_merged(self):
        wt = add_worker("live")
        workers.SESSIONS["live"] = types.SimpleNamespace(status="running")
        code, _ = workers.merge_worker_branch("live")
        self.assertEqual(code, 409)
        self.assertTrue(os.path.isdir(wt))
        self.assertIn("live", workers.SESSIONS)

    def test_only_the_workers_own_files_are_reported(self):
        add_worker("one")
        write("other.txt", "from main")
        git("add", "other.txt")
        git("commit", "-qm", "main moved on")
        self.assertNotIn("other.txt", server.get_diff("one")["diff"])
        code, payload = workers.merge_worker_branch("one", "s-1")
        self.assertEqual((code, payload["files"]), (200, ["mine.txt"]))
        self.assertFalse(os.path.exists(os.path.join(WS, "sessions/s-1/files/other.txt")))
        self.assertFalse(branch_exists("one"))

    def fake_spawn(self, name, session_id=""):
        """Call start_worker_session with fake PTY/proc/session so only name + slots are exercised."""
        def fake_session(worker, mode, model, proc, fd, task="", session_id="", role="general", parent="orchestrator"):
            s = types.SimpleNamespace(name=worker, status="running", session_id=session_id)
            s.to_dict = lambda: {"name": worker, "status": "running"}
            return s
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 4, "parallel_slots": 4,
                    "gpu_util_pct": 0.0, "ram_free_pct": 60.0,
                    "limits": {"gpu": 2, "ram": 10, "cpu": 4, "env": None}}
        with mock.patch.object(workers, "require_model", return_value="m"), \
             mock.patch.object(hardware, "estimate_workers", return_value=estimate), \
             mock.patch.object(workers.lm_studio, "ensure_model", return_value=None), \
             mock.patch.object(workers.pty, "openpty", side_effect=lambda: (os.open(os.devnull, os.O_RDONLY), os.open(os.devnull, os.O_RDWR))), \
             mock.patch.object(workers, "subprocess", types.SimpleNamespace(Popen=lambda *a, **k: types.SimpleNamespace(pid=12345))), \
             mock.patch.object(workers, "WorkerSession", side_effect=fake_session):
            return workers.start_worker_session(name, "light", "m", "t", session_id=session_id, role="general")

    def test_respawning_an_existing_name_gets_next_free_suffix(self):
        add_worker("dup")
        old = types.SimpleNamespace(status="exited")
        workers.SESSIONS["dup"] = old
        res = self.fake_spawn("dup")
        self.assertEqual(res["name"], "dup-2")
        self.assertEqual(res["session"]["name"], "dup-2")
        self.assertIs(workers.SESSIONS["dup"], old)
        self.assertEqual(workers.SESSIONS["dup-2"].name, "dup-2")

    def test_suffix_skips_used_names_and_respects_length_limit(self):
        long_name = "a" * 32
        add_worker(long_name)
        add_worker(f"{'a' * 30}-2")
        sessions.record_session_worker("s-1", f"{'a' * 30}-3", {"role": "general", "parent": "orchestrator"})
        res = self.fake_spawn(long_name, session_id="s-1")
        self.assertEqual(res["name"], f"{'a' * 30}-4")
        self.assertRegex(res["name"], config.WORKER_RE)

    def test_spawn_ensures_and_repairs_session_files_dir(self):
        os.makedirs(os.path.join(WS, "sessions/s-1"), exist_ok=True)
        write("sessions/s-1/files", "keep me\n")
        res = self.fake_spawn("fresh", "s-1")
        self.assertEqual(res["name"], "fresh")
        fdir = os.path.join(WS, "sessions/s-1/files")
        self.assertTrue(os.path.isdir(fdir))
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "keep me\n")
        # Spawning again when the dir already exists is a no-op that keeps files.
        res = self.fake_spawn("fresh2", "s-1")
        self.assertEqual(res["name"], "fresh2")
        self.assertTrue(os.path.isfile(os.path.join(fdir, "recovered.md")))

    def test_checkpoint_skips_empty_files_and_poisoned_session_files_path(self):
        wt = add_worker("cp")
        os.makedirs(os.path.join(wt, "sessions/s-1/files"), exist_ok=True)
        with open(os.path.join(wt, "sessions/s-1/files/real.md"), "w") as f:
            f.write("keep\n")
        open(os.path.join(wt, "empty.txt"), "w").close()
        os.makedirs(os.path.join(wt, "sessions/s-2"), exist_ok=True)
        with open(os.path.join(wt, "sessions/s-2/files"), "w") as f:
            f.write("poison\n")
        self.assertTrue(workers.checkpoint_worktree("cp", "test save"))
        committed = git("show", "--name-only", "--pretty=format:", "HEAD", cwd=wt).splitlines()
        self.assertIn("sessions/s-1/files/real.md", committed)
        self.assertNotIn("empty.txt", committed)
        self.assertNotIn("sessions/s-2/files", committed)
        status = subprocess.run(["git", "-C", wt, "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True).stdout
        self.assertIn("?? empty.txt", status)
        self.assertIn("?? sessions/s-2/files", status)

    def test_checkpoint_does_not_commit_only_junk(self):
        wt = add_worker("junk")
        open(os.path.join(wt, "stray.tmp"), "w").close()
        before = git("rev-parse", "HEAD", cwd=wt).strip()
        self.assertFalse(workers.checkpoint_worktree("junk", "test"))
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt).strip(), before)

    def test_merge_refuses_poisoned_session_files_file_in_branch(self):
        wt = add_worker("poison")
        os.makedirs(os.path.join(wt, "sessions/s-1"), exist_ok=True)
        with open(os.path.join(wt, "sessions/s-1/files"), "w") as f:
            f.write("not a directory\n")
        git("add", "-A", cwd=wt); git("commit", "-qm", "poison", cwd=wt)
        before = git("rev-parse", "HEAD").strip()
        code, payload = workers.merge_worker_branch("poison", "s-1")
        self.assertEqual(code, 409)
        self.assertIn("sessions/s-1/files", payload["error"])
        self.assertTrue(branch_exists("poison"))
        self.assertTrue(os.path.isdir(wt))
        self.assertEqual(git("rev-parse", "HEAD").strip(), before)
        self.assertEqual(git("status", "--porcelain").strip(), "")
        self.assertFalse(os.path.exists(os.path.join(WS, "sessions/s-1/files")))

    def test_merge_refuses_dirty_poisoned_session_files_file(self):
        wt = add_worker("dirty-poison")
        wt_before = git("rev-parse", "HEAD", cwd=wt).strip()
        os.makedirs(os.path.join(wt, "sessions/s-1"), exist_ok=True)
        with open(os.path.join(wt, "sessions/s-1/files"), "w") as f:
            f.write("not a directory\n")
        before = git("rev-parse", "HEAD").strip()
        code, payload = workers.merge_worker_branch("dirty-poison", "s-1")
        self.assertEqual(code, 409)
        self.assertIn("sessions/s-1/files", payload["error"])
        self.assertEqual(git("rev-parse", "HEAD").strip(), before)
        self.assertEqual(git("status", "--porcelain").strip(), "")
        # dirty worktree was not auto-committed
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt).strip(), wt_before)

    def test_merge_refuses_parent_directory_poison(self):
        wt = add_worker("poison-parent")
        os.makedirs(os.path.join(wt, "sessions"), exist_ok=True)
        with open(os.path.join(wt, "sessions/s-1"), "w") as f:
            f.write("not a directory\n")
        git("add", "-A", cwd=wt); git("commit", "-qm", "poison parent", cwd=wt)
        code, payload = workers.merge_worker_branch("poison-parent", "s-1")
        self.assertEqual(code, 409)
        self.assertIn("sessions/s-1", payload["error"])

    def test_merge_mirror_repairs_poisoned_session_files_before_copy(self):
        wt = add_worker("mirror")
        os.makedirs(os.path.join(wt, "sessions/s-1"), exist_ok=True)
        # valid branch file outside session folder; main has a colliding regular file where files/ must be
        with open(os.path.join(wt, "outside.txt"), "w") as f:
            f.write("outside\n")
        git("add", "-A", cwd=wt); git("commit", "-qm", "outside", cwd=wt)
        os.makedirs(os.path.join(WS, "sessions/s-1"), exist_ok=True)
        with open(os.path.join(WS, "sessions/s-1/files"), "w") as f:
            f.write("existing poison\n")
        git("add", "-A"); git("commit", "-qm", "pre-existing poison")
        code, payload = workers.merge_worker_branch("mirror", "s-1")
        self.assertEqual(code, 200, payload)
        self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files")))
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "existing poison\n")
        self.assertEqual(read("sessions/s-1/files/outside.txt"), "outside\n")

    def test_child_merge_refuses_poisoned_child_branch(self):
        wt = add_worker("planner-1")
        git("worktree", "add", "-q", ".worktrees/poison-child", "-b", "worker/poison-child", "worker/planner-1")
        cwt = os.path.join(WS, ".worktrees/poison-child")
        os.makedirs(os.path.join(cwt, "sessions/s-1"), exist_ok=True)
        with open(os.path.join(cwt, "sessions/s-1/files"), "w") as f:
            f.write("not a directory\n")
        git("add", "-A", cwd=cwt); git("commit", "-qm", "poison child", cwd=cwt)
        parent = fake_worker("planner-1", "s-1", status="running")
        parent.role = "planner"; parent.parent = "orchestrator"
        sessions.record_session_worker("s-1", "planner-1", {"role": "planner", "parent": "orchestrator"})
        code, payload = workers.merge_child_into_parent("poison-child", "planner-1", "s-1")
        self.assertEqual(code, 409)
        self.assertIn("sessions/s-1/files", payload["error"])
        self.assertTrue(branch_exists("poison-child"))
        self.assertTrue(os.path.isdir(cwt))
        self.assertEqual(os.path.exists(os.path.join(wt, "sessions/s-1/files")), False)

    def test_merge_works_when_the_worktree_folder_is_gone(self):
        shutil.rmtree(add_worker("gone"))
        code, _ = workers.merge_worker_branch("gone")
        self.assertEqual(code, 200)
        self.assertFalse(branch_exists("gone"))

    def test_merging_again_reports_already_merged_into_main(self):
        add_worker("again")
        code, _ = workers.merge_worker_branch("again", "s-1")
        self.assertEqual(code, 200)
        code, payload = workers.merge_worker_branch("again", "s-1")
        self.assertEqual(code, 200)
        self.assertIn("already merged into main", payload["message"])
        self.assertFalse(branch_exists("again"))

    def test_missing_branch_merged_into_parent_tells_caller_to_merge_parent(self):
        sessions.record_completed_worker("s-1", {
            "name": "kid", "parent": "boss", "status": "merged", "summary": "Merged into boss",
        })
        code, payload = workers.merge_worker_branch("kid", "s-1")
        self.assertNotEqual(code, 200)
        self.assertIn("boss", payload["error"])
        self.assertIn("parent", payload["error"])
        self.assertIn("Merge 'boss'", payload["error"])

    def test_missing_branch_never_spawned_suggests_list_workers(self):
        code, payload = workers.merge_worker_branch("ghost", "s-1")
        self.assertEqual(code, 404)
        self.assertIn("never spawned or failed to spawn", payload["error"])
        self.assertIn("list_workers", payload["error"])

    def test_legacy_merged_record_without_merged_into_says_already_merged(self):
        sessions.record_completed_worker("s-1", {
            "name": "old", "parent": "orchestrator", "status": "merged", "summary": "Merged into main",
        })
        code, payload = workers.merge_worker_branch("old", "s-1")
        self.assertEqual(code, 200)
        self.assertIn("already merged into main", payload["message"])

    def test_cleanup_works_when_the_worktree_folder_is_gone(self):
        shutil.rmtree(add_worker("gone"))
        script = os.path.join(ROOT, "swarm", "cleanup.sh")
        self.assertEqual(subprocess.run([script, "gone"], capture_output=True).returncode, 0)
        git("branch", "-D", "worker/gone")  # fails if git still thinks the branch is checked out
        self.assertEqual(subprocess.run([script, "gone"], capture_output=True).returncode, 1)


class WorkerOutputsAndTrace(Base):
    def finish_worker(self, name, sid="s-1", exit_code=0, output_files=None, task="t"):
        r_fd, w_fd = os.pipe()

        class Proc:
            pid = 12345

            def wait(self):
                return exit_code

        with mock.patch.object(workers.os, "killpg", lambda *a: None):
            sess = workers.WorkerSession(
                name, "light", "m", Proc(), r_fd, task=task, session_id=sid,
                role="creator", parent="orchestrator", output_files=output_files,
            )
            os.close(w_fd)
            sess._thread.join(timeout=5)
        return sess

    def test_declared_output_present_in_branch_passes(self):
        wt = add_worker("out-ok")
        out = os.path.join(wt, "sessions/s-1/files/report.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write("# Report\n")
        git("add", "-A", cwd=wt)
        git("commit", "-qm", "add report", cwd=wt)
        sess = self.finish_worker("out-ok", output_files=["sessions/s-1/files/report.md"])
        self.assertEqual(sess.completion_status, "finished")
        rec = workers._completed_worker_record("out-ok", "s-1")
        self.assertEqual(rec["status"], "finished")
        self.assertEqual(rec["expected_outputs"], ["sessions/s-1/files/report.md"])
        self.assertEqual((rec["missing_outputs"], rec["empty_outputs"]), ([], []))
        self.assertEqual(rec["commits"], 2)
        self.assertIn("report.md", rec["files"])

    def test_dirty_untracked_output_also_counts(self):
        wt = add_worker("out-dirty")
        out = os.path.join(wt, "sessions/s-1/files/dirty.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write("written, not committed\n")
        self.finish_worker("out-dirty", output_files=["files/dirty.md"])
        rec = workers._completed_worker_record("out-dirty", "s-1")
        self.assertEqual(rec["status"], "finished")
        self.assertEqual(rec["missing_outputs"], [])

    def test_missing_output_marks_worker_failed_everywhere(self):
        add_worker("out-missing")
        sess = self.finish_worker("out-missing", output_files=["sessions/s-1/files/nope.md"])
        self.assertEqual(sess.status, "exited")
        self.assertEqual(sess.completion_status, "failed")
        rec = workers._completed_worker_record("out-missing", "s-1")
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["exit_reason"], "missing_outputs")
        self.assertIn("sessions/s-1/files/nope.md", rec["missing_outputs"])
        brief = [b for b in workers.worker_briefs("s-1") if b["name"] == "out-missing"][0]
        self.assertEqual(brief["status"], "failed")
        self.assertIn("sessions/s-1/files/nope.md", brief["missing_outputs"])
        state = [w for w in workers.list_workers() if w["name"] == "out-missing"][0]
        self.assertEqual((state["state"], state["merge_status"]), ("failed", "failed"))
        self.assertIn("sessions/s-1/files/nope.md", state["missing_outputs"])

    def test_zero_byte_output_marks_worker_failed(self):
        wt = add_worker("out-empty")
        out = os.path.join(wt, "sessions/s-1/files/empty.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        open(out, "w", encoding="utf-8").close()
        self.finish_worker("out-empty", output_files=["sessions/s-1/files/empty.md"])
        rec = workers._completed_worker_record("out-empty", "s-1")
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["missing_outputs"], [])
        self.assertIn("sessions/s-1/files/empty.md", rec["empty_outputs"])
        self.assertEqual(rec["exit_reason"], "empty_outputs")

    def test_task_inferred_output_path_is_validated(self):
        wt = add_worker("out-inferred")
        out = os.path.join(wt, "sessions/s-1/files/findings.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write("findings\n")
        task = "Save your notes to `sessions/s-1/files/findings.md` and commit. Ignore `sessions/s-1/files/` and `files/<name>.md`."
        self.assertEqual(workers.infer_output_files(task, "s-1"), ["sessions/s-1/files/findings.md"])
        self.finish_worker("out-inferred", task=task, output_files=workers.infer_output_files(task, "s-1"))
        rec = workers._completed_worker_record("out-inferred", "s-1")
        self.assertEqual(rec["status"], "finished")
        self.assertEqual(rec["expected_outputs"], ["sessions/s-1/files/findings.md"])

    def test_spawn_worker_passes_declared_output_files_and_plan_steps_keep_them(self):
        captured = {}

        def fake_start(worker, mode="light", model="", task="", session_id="", role="general", parent="orchestrator", output_files=None):
            captured.update(output_files=output_files)
            return {"message": "ok", "session": {"name": worker}, "name": worker}

        with mock.patch.object(orchestrator, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session", side_effect=fake_start):
            res = orchestrator._execute_tool(
                "spawn_worker",
                {"name": "declared", "role": "creator", "task": "make it", "output_files": ["files/declared.md"]},
                "s-1", "light",
            )
        self.assertNotIn("error", res)
        self.assertEqual(captured["output_files"], ["files/declared.md"])
        self.assertEqual(sessions.worker_meta("s-1")["declared"]["output_files"], ["files/declared.md"])
        step = orchestrator._normalize_plan_steps([{"name": "step-1", "role": "creator", "task": "make it", "output_files": ["files/out.md"]}])[0]
        self.assertEqual(step["output_files"], ["files/out.md"])
        schema = next(t for t in orchestrator.ORCHESTRATOR_TOOLS if t["function"]["name"] == "spawn_worker")
        self.assertIn("output_files", schema["function"]["parameters"]["properties"])

    def test_failed_spawn_is_recorded_for_session_trace(self):
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 4, "parallel_slots": 4,
                    "gpu_util_pct": 0.0, "ram_free_pct": 60.0,
                    "limits": {"gpu": 2, "ram": 10, "cpu": 4, "env": None}}
        with mock.patch.object(workers, "require_model", return_value="m"), \
             mock.patch.object(hardware, "estimate_workers", return_value=estimate), \
             mock.patch.object(workers.pty, "openpty", side_effect=OSError("no pty")):
            with self.assertRaises(HTTPException) as ctx:
                workers.start_worker_session("spawn-fail", "light", "m", "t", session_id="s-1", role="scout")
        self.assertEqual(ctx.exception.status_code, 500)
        rec = workers._completed_worker_record("spawn-fail", "s-1")
        self.assertEqual((rec["status"], rec["state"], rec["merge_status"], rec["exit_reason"]),
                         ("failed", "failed_spawn", "failed", "spawn_failed"))
        self.assertEqual(rec["role"], "scout")
        self.assertIn("spawn-fail", sessions.read_session("s-1")["workers"])
        self.assertEqual(sessions.worker_meta("s-1")["spawn-fail"]["role"], "scout")

    def test_branch_trace_fields_and_merge_record(self):
        wt = add_worker("trace-1")
        sessions.record_session_worker("s-1", "trace-1", {
            "role": "creator", "parent": "orchestrator", "model": "m-night", "mode": "overnight",
            "output_files": ["files/mine.txt"],
        })
        os.makedirs(os.path.join(wt, "sessions/s-1/files"), exist_ok=True)
        with open(os.path.join(wt, "sessions/s-1/files/artifact.md"), "w", encoding="utf-8") as f:
            f.write("artifact\n")
        with mock.patch.object(hardware, "probe_hardware", return_value={}), \
             mock.patch.object(server, "load_models", return_value=[]):
            state = server.get_state("s-1")
        entry = [w for w in state["workers"] if w["name"] == "trace-1"][0]
        self.assertEqual((entry["role"], entry["model"], entry["mode"]), ("creator", "m-night", "overnight"))
        self.assertEqual((entry["state"], entry["merge_status"], entry["stranded"]), ("unmerged", "unmerged", True))
        self.assertEqual(entry["commits"], 1)
        self.assertRegex(entry["commit"], r"^[0-9a-f]{7,}$")
        self.assertIn("mine.txt", entry["files"])
        self.assertIn("sessions/s-1/files/artifact.md", entry["files"])
        self.assertEqual(entry["expected_outputs"], ["files/mine.txt"])
        sha = entry["commit"]

        code, _ = workers.merge_worker_branch("trace-1", "s-1")
        self.assertEqual(code, 200)
        rec = sessions.read_session("s-1")["completed_workers"][-1]
        self.assertEqual(rec["status"], "merged")
        self.assertEqual((rec["merge_status"], rec["state"], rec["stranded"]), ("merged", "merged", False))
        # merge auto-committed the dirty artifact onto the branch and merged that tip.
        self.assertEqual(rec["commits"], 2)
        self.assertRegex(rec["commit"], r"^[0-9a-f]{7,}$")
        self.assertNotEqual(rec["commit"], sha)
        self.assertIn("mine.txt", rec["files"])
        api = server.get_sessions_api("s-1")
        stored = api["sessions"][0]["completed_workers"][0]
        self.assertEqual((stored["merge_status"], stored["state"]), ("merged", "merged"))


class NoDataLoss(Base):
    def test_damaged_session_file_is_kept(self):
        write("sessions/s-1/session.json", '{"id": "s-1", "messages": [{"content": "long hist')
        sessions.record_session_worker("s-1", "w")
        kept = [f for f in os.listdir(os.path.join(WS, "sessions/s-1")) if ".corrupt-" in f]
        self.assertEqual(len(kept), 1)
        self.assertIn("long hist", read(f"sessions/s-1/{kept[0]}"))
        self.assertEqual(json.loads(read("sessions/s-1/session.json"))["workers"], ["w"])

    def test_failed_save_keeps_the_old_file(self):
        write("sessions/s-1/session.json", '{"id": "s-1", "title": "old"}')
        with mock.patch("config.os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            sessions.record_session_worker("s-1", "w")
        entries = [f for f in os.listdir(os.path.join(WS, "sessions/s-1")) if f != "files"]
        self.assertEqual(entries, ["session.json"])
        self.assertIn("old", read("sessions/s-1/session.json"))

    def compact(self, post):
        body = {"model": config.load_models()[0]["id"],
                "messages": [{"role": "user", "content": f"MSG{i}. " + "x" * 2900} for i in range(20)]}
        with mock.patch("sessions.httpx.post", post):
            return asyncio.run(orchestrator.compact_chat_messages(body))

    def test_compaction_sends_every_older_message(self):
        post = mock.Mock(side_effect=lambda *a, **k: reply("short summary"))
        result = self.compact(post)
        sent = "".join(c.kwargs["json"]["messages"][1]["content"] for c in post.call_args_list)
        self.assertEqual([i for i in range(16) if f"MSG{i}. " not in sent], [])
        self.assertIn("short summary", result["messages"][0]["content"])

    def test_empty_summary_is_an_error(self):
        with self.assertRaises(HTTPException) as ctx:
            self.compact(mock.Mock(return_value=reply("")))
        self.assertEqual(ctx.exception.status_code, 502)

    def long_board(self):
        path = write("sessions/s-1/board.md", "".join(f"- line{i}. " + "y" * 500 + "\n" for i in range(79)))
        self.enterContext(mock.patch.object(worker, "BOARD_PATH", path))

    def test_note_posted_during_compaction_is_kept(self):
        self.long_board()

        def post(*_a, **_k):
            worker.run_tool("post_board", {"message": f"LATE NOTE {post_count.call_count}"})
            post_count()
            return reply("short summary")

        post_count = mock.Mock()
        with mock.patch("sessions.httpx.post", post):
            sessions.compact_board_sync(session_id="s-1")
        text = read("sessions/s-1/board.md")
        for n in range(post_count.call_count):
            self.assertIn(f"LATE NOTE {n}", text)
        self.assertIn("short summary", text)
        self.assertNotIn("line5. ", text)

    def test_failed_compaction_leaves_the_board_alone(self):
        self.long_board()
        before = read("sessions/s-1/board.md")
        sessions.compact_board_sync(session_id="s-1")  # LM Studio is unreachable
        self.assertEqual(read("sessions/s-1/board.md"), before)

    def test_workers_see_the_newest_notes(self):
        self.long_board()
        self.assertIn("line78. ", worker.run_tool("read_board", {})["board"])


class WorkerLoop(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(worker, WORKTREE_ROOT=WS, BOARD_PATH="", SHELL_TIMEOUT=1))

    def alive(self, marker):
        return subprocess.run(["pgrep", "-f", marker], capture_output=True).returncode == 0

    def wait_gone(self, marker, timeout=3.0):
        deadline = time.monotonic() + timeout
        while self.alive(marker) and time.monotonic() < deadline:
            time.sleep(0.02)
        return not self.alive(marker)

    def test_timeout_ends_child_processes(self):
        res = worker.run_tool("run_shell", {"command": "echo before; sleep 31.4159; true"})
        self.assertIn("timed out", res["error"])
        self.assertIn("before", res["stdout"])
        self.assertTrue(self.wait_gone("^sleep 31.4159"))

    def test_background_processes_end_with_the_worker(self):
        res = worker.run_tool("run_shell", {"command": "sleep 27.1828 >/dev/null 2>&1 &"})
        self.assertEqual(res["exit_code"], 0)
        self.assertTrue(self.alive("^sleep 27.1828"))
        worker.kill_commands()
        self.assertTrue(self.wait_gone("^sleep 27.1828"))

    def test_stop_ends_a_running_command(self):
        """SIGTERM to the real worker process must also end the command it is running."""
        code = ("import sys; sys.path.insert(0, sys.argv.pop(1)); import worker, io, json; "
                "call = {'function': {'name': 'run_shell', 'arguments': {'command': 'sleep 16.1803; true'}}}; "
                "sse = 'data: ' + json.dumps({'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'c1', 'function': {'name': 'run_shell', 'arguments': json.dumps({'command': 'sleep 16.1803; true'})}}]}}]}) + '\\n\\ndata: [DONE]\\n\\n'; "
                "worker.urllib.request.urlopen = lambda *a, **k: io.BytesIO(sse.encode()); "
                "worker.main()")
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, os.path.join(ROOT, "swarm"), "m", "t"], cwd=WS, stdout=subprocess.DEVNULL)
        for _ in range(50):
            if self.alive("^sleep 16.1803"):
                break
            time.sleep(0.1)
        else:
            self.fail("command never started")
        proc.terminate()
        self.assertEqual(proc.wait(5), 143)
        self.assertTrue(self.wait_gone("^sleep 16.1803"))

    def test_lm_studio_host_forms(self):
        for host, url in {
            "": "http://127.0.0.1:1234", ":5000": "http://127.0.0.1:5000", "localhost": "http://localhost:1234",
            "0.0.0.0:5000": "http://127.0.0.1:5000", "http://localhost:5000/": "http://localhost:5000",
            "[::1]:5000": "http://[::1]:5000", "https://lmstudio.example:8443": "https://lmstudio.example:8443",
        }.items():
            self.assertEqual(worker.lm_studio_url(host), url)

    def test_long_output_keeps_the_end(self):
        res = worker.run_tool("run_shell", {"command": "seq 1 5000; echo 3 failed"})
        self.assertTrue(res["stdout"].endswith("3 failed\n"))
        self.assertIn("characters cut", res["stdout"])
        self.assertLess(len(res["stdout"]), 4100)

    def test_long_files_can_be_read_in_parts(self):
        text = "a" + "\u00e9" * 20000
        path = write("big.txt", text)
        got, offset = "", 0
        while True:
            part = worker.run_tool("read_file", {"path": "big.txt", "offset": offset})
            got += part["content"]
            if not part.get("truncated"):
                break
            offset = part["next_offset"]
        self.assertEqual(got, text)
        self.assertEqual(worker.read_chunk(path, 10**9)["content"], "")

    def test_absolute_paths(self):
        self.assertIn("relative path", worker.run_tool("write_file", {"path": "/tmp/t.py", "content": "x"})["error"])
        self.assertFalse(os.path.exists(os.path.join(WS, "tmp")))
        self.assertEqual(worker.run_tool("write_file", {"path": f"{WS}/a.py", "content": "x"}), {"ok": True, "path": "a.py"})
        self.assertEqual(worker.run_tool("write_file", {"path": "/b.py", "content": "x"}), {"ok": True, "path": "b.py"})

    def test_missing_read_and_list_errors_use_relative_paths(self):
        res = worker.run_tool("read_file", {"path": "research/social-app-landscape.md"})
        self.assertIn("File not found: research/social-app-landscape.md", res["error"])
        self.assertIn("write_file", res["error"])
        self.assertIn("list_files", res["error"])
        self.assertNotIn(WS, res["error"])
        res = worker.run_tool("list_files", {"path": "missing-dir"})
        self.assertIn("Directory not found: missing-dir", res["error"])
        self.assertIn("list_files", res["error"])
        self.assertNotIn(WS, res["error"])
        res = worker.run_tool("read_file", {"path": f"{WS}/nope.md"})
        self.assertIn("File not found: nope.md", res["error"])
        self.assertNotIn(WS, res["error"])

    def test_wrong_file_type_errors_name_the_actual_path_and_next_tool(self):
        write("dir/inside.txt", "x")
        write("file.txt", "x")
        res = worker.run_tool("read_file", {"path": "dir"})
        self.assertIn("Not a file: dir", res["error"])
        self.assertIn("list_files", res["error"])
        self.assertNotIn(WS, res["error"])
        res = worker.run_tool("list_files", {"path": "file.txt"})
        self.assertIn("Not a directory: file.txt", res["error"])
        self.assertIn("read_file", res["error"])
        self.assertNotIn(WS, res["error"])

    def test_write_file_rejects_directories_and_file_parents_with_relative_hints(self):
        with mock.patch.multiple(worker, SESSION_ID="s-1"):
            os.makedirs(os.path.join(WS, "sessions/s-1/files/sub"), exist_ok=True)
            res = worker.run_tool("write_file", {"path": "sessions/s-1/files/sub", "content": "x"})
            self.assertIn("`sessions/s-1/files/sub`", res["error"])
            self.assertIn("directory", res["error"])
            self.assertIn("<name>.md", res["error"])
            self.assertNotIn(WS, res["error"])
            self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files/sub")))

            res = worker.run_tool("write_file", {"path": "sessions/s-1/files", "content": "x"})
            self.assertIn("`sessions/s-1/files`", res["error"])
            self.assertIn("directory", res["error"])
            self.assertNotIn(WS, res["error"])
            self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files")))

            # A poisoned required session files path is repaired automatically and its content kept.
            shutil.rmtree(os.path.join(WS, "sessions/s-1/files"))
            write("sessions/s-1/files", "keep")
            res = worker.run_tool("write_file", {"path": "sessions/s-1/files/note.md", "content": "x"})
            self.assertTrue(res["ok"], res)
            self.assertIn("recovered.md", res.get("repaired", ""))
            self.assertNotIn(WS, res.get("repaired", ""))
            self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files")))
            self.assertEqual(read("sessions/s-1/files/recovered.md"), "keep")
            self.assertEqual(read("sessions/s-1/files/note.md"), "x")

            # Writing to the files path itself is still rejected, after repairing the collision.
            for name in ("note.md", "recovered.md"):
                os.remove(os.path.join(WS, "sessions/s-1/files", name))
            os.rmdir(os.path.join(WS, "sessions/s-1/files"))
            write("sessions/s-1/files", "keep2")
            res = worker.run_tool("write_file", {"path": "sessions/s-1/files", "content": "x"})
            self.assertIn("`sessions/s-1/files` is a directory, not a file", res["error"])
            self.assertIn("sessions/s-1/files/<name>.md", res["error"])
            self.assertNotIn(WS, res["error"])
            self.assertEqual(read("sessions/s-1/files/recovered.md"), "keep2")

            # A non-session parent file collision is still rejected untouched.
            write("sessions/s-1/files/blocked", "keep3")
            res = worker.run_tool("write_file", {"path": "sessions/s-1/files/blocked/note.md", "content": "x"})
            self.assertIn("`sessions/s-1/files/blocked` is a file, not a directory", res["error"])
            self.assertEqual(read("sessions/s-1/files/blocked"), "keep3")

    def test_repair_session_files_dir_preserves_content_and_is_idempotent(self):
        fdir = os.path.join(WS, "sessions/s-1/files")
        write("sessions/s-1/files", "first\n")
        report = worker.repair_session_files_dir(WS, "s-1")
        self.assertTrue(report["ok"])
        self.assertTrue(report["repaired"])
        self.assertEqual(report["recovered"], "sessions/s-1/files/recovered.md")
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "first\n")
        self.assertTrue(os.path.isdir(fdir))
        again = worker.repair_session_files_dir(WS, "s-1")
        self.assertTrue(again["ok"])
        self.assertFalse(again["repaired"])
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "first\n")

    def test_full_worker_run_recovers_a_poisoned_session_files_file(self):
        os.makedirs(os.path.join(WS, "sessions/s-1"), exist_ok=True)
        write("sessions/s-1/files", "poisoned notes\n")
        tool = {"message": {"tool_calls": [{"function": {
            "name": "write_file", "arguments": {"path": "sessions/s-1/files/final.md", "content": "done\n"},
        }}]}}
        final = {"message": {"content": "all done"}, "done_reason": "stop"}
        with mock.patch.multiple(worker, SESSION_ID="s-1"):
            code, _ = self.run_main(tool, final)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files")))
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "poisoned notes\n")
        self.assertEqual(read("sessions/s-1/files/final.md"), "done\n")

    def test_worker_session_writes_cannot_escape_session_files(self):
        with mock.patch.multiple(worker, SESSION_ID="s-1"):
            res = worker.run_tool("write_file", {"path": "sessions/s-2/files/evil.md", "content": "x"})
            self.assertIn("sessions/s-1/files/", res["error"])
            self.assertNotIn(WS, res["error"])
            self.assertFalse(os.path.exists(os.path.join(WS, "sessions/s-2/files/evil.md")))
            for bad in ("sessions/s-1/session.json", "sessions/evil.md", "sessions"):
                res = worker.run_tool("write_file", {"path": bad, "content": "x"})
                self.assertIn("sessions/s-1/files/", res["error"])
                self.assertNotIn(WS, res["error"])
            self.assertFalse(os.path.exists(os.path.join(WS, "sessions/s-1/session.json")))
            res = worker.run_tool("write_file", {"path": "sessions/s-1/files/ok.md", "content": "hi"})
            self.assertTrue(res["ok"])
            self.assertEqual(read("sessions/s-1/files/ok.md"), "hi")
            write("sessions/s-2/files/other.txt", "readable")
            self.assertEqual(worker.run_tool("read_file", {"path": "sessions/s-2/files/other.txt"})["content"], "readable")

    def test_repeated_identical_tool_error_stops_the_worker(self):
        fail = {"message": {"tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "missing.md"}}}]}}
        with mock.patch.object(worker, "checkpoint_worktree") as checkpoint:
            code, sent = self.run_main(fail)
        self.assertEqual((code, len(sent)), (1, 3))
        checkpoint.assert_called_once()
        self.assertIn("missing.md", str(checkpoint.call_args))

    def test_session_files_are_consistent_for_read_and_list(self):
        with mock.patch.multiple(worker, SESSION_ID="s-1"):
            res = worker.run_tool("write_file", {"path": "research/note.md", "content": "hi"})
            self.assertTrue(res["ok"])
            self.assertTrue(os.path.isfile(os.path.join(WS, "sessions/s-1/files/research/note.md")))
            self.assertEqual(worker.run_tool("read_file", {"path": "research/note.md"})["content"], "hi")
            self.assertIn("research", worker.run_tool("list_files", {"path": "."})["entries"])
            self.assertIn("note.md", worker.run_tool("list_files", {"path": "research"})["entries"])
            write("repo.txt", "from repo")
            self.assertIn("repo.txt", worker.run_tool("list_files", {"path": "."})["entries"])
            self.assertEqual(worker.run_tool("read_file", {"path": "repo.txt"})["content"], "from repo")
            res = worker.run_tool("read_file", {"path": "missing.md"})
            self.assertIn("File not found: missing.md", res["error"])
            self.assertNotIn(WS, res["error"])

    def test_checkpoint_skips_junk_and_poisoned_session_files(self):
        os.makedirs(os.path.join(WS, "sessions/s-1/files"), exist_ok=True)
        write("sessions/s-1/files/real.md", "real\n")
        write("empty.txt", "")
        os.makedirs(os.path.join(WS, "sessions/s-2"), exist_ok=True)
        write("sessions/s-2/files", "poison\n")
        worker.checkpoint_worktree("test")
        committed = git("show", "--name-only", "--pretty=format:", "HEAD").splitlines()
        self.assertIn("sessions/s-1/files/real.md", committed)
        self.assertNotIn("empty.txt", committed)
        self.assertNotIn("sessions/s-2/files", committed)
        status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=WS, capture_output=True, text=True).stdout
        self.assertIn("?? empty.txt", status)
        self.assertIn("?? sessions/s-2/files", status)

    def test_context_stays_in_budget_and_keeps_the_task(self):
        call = [{"function": {"name": "read_file", "arguments": {"path": "x"}}}]
        msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "TASK"}]
        for i in range(40):
            msgs.append({"role": "assistant", "content": f"turn {i} " + "w" * 1500, "tool_calls": call})
            msgs += [{"role": "tool", "name": "read_file", "content": c * 24000} for c in "yz"]
            worker.fit_context(msgs)
            self.assertLessEqual(sum(map(worker._size, msgs)), worker.MAX_CONTEXT_CHARS)
        self.assertEqual([m["content"] for m in msgs[:2]], ["SYS", "TASK"])
        self.assertEqual(msgs[2]["role"], "assistant")
        self.assertTrue(msgs[-3]["content"].startswith("turn 39"))

    def run_main(self, *chunks):
        """Run the worker against canned replies; the last one repeats."""
        sent = []

        def urlopen(req, timeout=0):
            sent.append(json.loads(req.data))
            return io.BytesIO(sse(chunks[min(len(sent), len(chunks)) - 1]))

        with mock.patch.object(worker.urllib.request, "urlopen", urlopen), mock.patch.object(sys, "argv", ["w", "m", "TASK"]), \
                mock.patch.object(worker.signal, "signal"), mock.patch.object(worker.atexit, "register"), mock.patch("builtins.print"):
            return worker.main(), sent

    CUT = {"message": {"content": ""}, "done_reason": "length"}
    TOOL = {"message": {"tool_calls": [{"function": {"name": "list_files", "arguments": {}}}]}}

    def test_context_limit_400_is_not_retried(self):
        calls = []

        def urlopen(req, timeout=0):
            calls.append(req)
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {},
                io.BytesIO(b'{"error":"request (10010 tokens) exceeds the available context size (8192 tokens), try increasing it"}'),
            )

        with mock.patch.object(worker.urllib.request, "urlopen", urlopen), \
                mock.patch.object(sys, "argv", ["w", "m", "TASK"]), \
                mock.patch.object(worker.signal, "signal"), \
                mock.patch.object(worker.atexit, "register"), \
                mock.patch("builtins.print") as out:
            code = worker.main()
        self.assertEqual((code, len(calls)), (1, 1))
        printed = " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertIn("context", printed.lower())

    def test_fragmented_parallel_tool_calls_and_reasoning(self):
        raw = raw_sse(
            {"choices": [{"delta": {"reasoning_content": "thinking "}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "type": "function", "function": {"name": "list_files", "arguments": "{\"pa"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_b", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\""}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "th\": \".\"}"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"arguments": ": \"x\"}"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            "[DONE]",
        )
        final = sse([{"message": {"content": "done"}}, {"done": True}])
        bodies = []

        def urlopen(req, timeout=0):
            bodies.append(json.loads(req.data))
            return io.BytesIO(raw if len(bodies) == 1 else final)

        with mock.patch.object(worker.urllib.request, "urlopen", urlopen), \
                mock.patch.object(sys, "argv", ["w", "m", "TASK"]), \
                mock.patch.object(worker.signal, "signal"), \
                mock.patch.object(worker.atexit, "register"), \
                mock.patch("builtins.print") as out:
            code = worker.main()
        self.assertEqual(code, 0)
        self.assertEqual(len(bodies), 2)
        self.assertNotIn("options", bodies[0])
        self.assertNotIn("keep_alive", bodies[0])
        assistant = [m for m in bodies[1]["messages"] if m["role"] == "assistant"][-1]
        self.assertEqual([tc["function"]["name"] for tc in assistant["tool_calls"]], ["list_files", "read_file"])
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"path": "."})
        self.assertEqual(json.loads(assistant["tool_calls"][1]["function"]["arguments"]), {"path": "x"})
        tool_msgs = [m for m in bodies[1]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call_a", "call_b"])
        printed = " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertIn("[Reasoning]", printed)
        self.assertIn("thinking ", printed)

    def test_cut_off_reply_is_retried_then_fails(self):
        code, sent = self.run_main(self.CUT)
        self.assertEqual((code, len(sent)), (1, 4))
        code, sent = self.run_main(self.CUT, {"message": {"content": "all done"}, "done_reason": "stop"})
        self.assertEqual((code, len(sent)), (0, 2))

    def test_running_out_of_turns_is_a_failure(self):
        code, sent = self.run_main(self.TOOL)
        self.assertEqual((code, len(sent)), (1, 60))

    def test_characters_split_across_reads_survive(self):
        r, w = os.pipe()
        os.write(w, b"[Output]\n" + b"a" * 4086 + "\u00e9 ok\n".encode())
        os.close(w)
        sess = workers.WorkerSession("u", "light", "m", mock.Mock(pid=2**30, wait=lambda **_: 0), r)
        sess._thread.join(5)
        self.assertTrue(sess.output_lines[-1].endswith("a\u00e9 ok"))


class VaultPrivacy(Base):
    """Auto-sync only pushes to a remote that a fake `gh` reports as private."""

    def setUp(self):
        super().setUp()
        self.tmp = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory(prefix="vault-test-")))
        self.remote = os.path.join(self.tmp, "vault.git")
        git("init", "-q", "--bare", "-b", "main", self.remote)
        git("remote", "add", "origin", self.remote)
        write("sessions/s-1/session.json", "{}")
        self.enterContext(mock.patch.dict(os.environ, {"PATH": f"{self.tmp}{os.pathsep}{os.environ['PATH']}"}))
        os.environ.pop("FACTORY_ALLOW_UNVERIFIED_SYNC", None)
        config._VISIBILITY_CACHE.clear()

    def gh(self, visibility):
        """Install a fake gh that logs the repo it was asked about; None makes it fail."""
        answer = f"""echo '{{"visibility":"{visibility}"}}'""" if visibility else "exit 1"
        path = os.path.join(self.tmp, "gh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$3" >> "{self.tmp}/calls"\n{answer}\n')
        os.chmod(path, 0o755)

    def calls(self):
        with open(os.path.join(self.tmp, "calls"), encoding="utf-8") as f:
            return f.read().split()

    def pushed(self):
        return bool(git("branch", "--list", "main", cwd=self.remote).strip())

    def assert_refused(self, text):
        with self.assertRaises(HTTPException) as ctx:
            sessions.sync_private_vault()
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn(text, ctx.exception.detail)
        self.assertFalse(self.pushed())

    def test_private_remote_syncs(self):
        self.gh("PRIVATE")
        self.assertTrue(config.is_private_vault())
        self.assertTrue(sessions.sync_private_vault()["pushed"])
        self.assertTrue(self.pushed())

    def test_public_and_internal_remotes_are_refused_even_with_opt_in(self):
        os.environ["FACTORY_ALLOW_UNVERIFIED_SYNC"] = "1"
        for visibility in ("PUBLIC", "INTERNAL"):
            self.gh(visibility)
            self.assert_refused(visibility.lower())
            self.assertFalse(config.is_private_vault())

    def test_unknown_visibility_needs_opt_in(self):
        self.gh(None)
        self.assert_refused("FACTORY_ALLOW_UNVERIFIED_SYNC=1")
        os.environ["FACTORY_ALLOW_UNVERIFIED_SYNC"] = "1"
        self.assertTrue(sessions.sync_private_vault()["pushed"])

    def test_missing_gh_is_unknown(self):
        with mock.patch("config.subprocess.run", side_effect=FileNotFoundError):
            self.assertIn("could not confirm", config._check_visibility(self.remote))

    def test_polling_is_cached_but_a_push_checks_again(self):
        self.gh("PRIVATE")
        for _ in range(3):
            self.assertTrue(config.is_private_vault())
        self.assertEqual(len(self.calls()), 1)
        self.gh("PUBLIC")  # made public since the last poll
        self.assert_refused("public")

    def test_the_push_url_is_the_one_checked(self):
        self.gh("PRIVATE")
        git("remote", "set-url", "--push", "origin", "https://github.com/someone/elsewhere.git")
        self.assertTrue(config.is_private_vault())
        self.assertEqual(self.calls(), ["https://github.com/someone/elsewhere.git"])

    def test_framework_repo_is_always_refused(self):
        self.gh("PRIVATE")
        os.environ["FACTORY_ALLOW_UNVERIFIED_SYNC"] = "1"
        git("remote", "set-url", "origin", "git@github.com:someone/Kaynes-Factory.git")
        self.assert_refused("public framework repo")
        # A renamed fork is recognised by being the framework clone's own origin.
        fork = os.path.join(self.tmp, "clone")
        git("init", "-q", fork)
        git("remote", "add", "origin", "https://github.com/someone/renamed", cwd=fork)
        git("remote", "set-url", "origin", "git@github.com:someone/renamed.git")
        with mock.patch.object(config, "FRAMEWORK_ROOT", fork):
            self.assert_refused("public framework repo")


class SavedChats(Base):
    def test_saved_chat_keeps_the_goal(self):
        for total, kept in ((120, 120), (700, 500)):
            msgs = [{"role": "user", "content": f"m{i}"} for i in range(total)]
            saved = sessions.save_disk_session({"id": "s-1", "messages": msgs})["messages"]
            self.assertEqual((len(saved), saved[0]["content"], saved[-1]["content"]), (kept, "m0", f"m{total - 1}"))

    def test_session_files_dir_is_created_on_save_and_load(self):
        sessions.save_disk_session({"id": "s-1", "messages": [{"role": "user", "content": "hi"}]})
        fdir = os.path.join(WS, "sessions/s-1/files")
        self.assertTrue(os.path.isdir(fdir))
        shutil.rmtree(fdir)
        sessions.read_session("s-1")
        self.assertTrue(os.path.isdir(fdir))

    def test_spawn_script_creates_session_files_dir_in_main_and_worktrees(self):
        with open(os.path.join(ROOT, "swarm/spawn.sh"), encoding="utf-8") as f:
            script = f.read()
        self.assertIn('mkdir -p "$WORKTREE_DIR/sessions/$FACTORY_SESSION_ID/files"', script)
        self.assertIn('mkdir -p "$MAIN_REAL/sessions/$FACTORY_SESSION_ID/files"', script)

    def test_poisoned_session_files_is_repaired_on_save_and_load(self):
        for trigger in ("load", "save"):
            sid = f"s-{trigger}"
            os.makedirs(os.path.join(WS, "sessions", sid), exist_ok=True)
            write(f"sessions/{sid}/files", f"notes for {trigger}\n")
            if trigger == "load":
                write(f"sessions/{sid}/session.json", json.dumps({"id": sid, "messages": []}))
                sessions.read_session(sid)
            else:
                sessions.save_disk_session({"id": sid, "messages": [{"role": "user", "content": "hi"}]})
            fdir = os.path.join(WS, "sessions", sid, "files")
            self.assertTrue(os.path.isdir(fdir))
            self.assertEqual(read(f"sessions/{sid}/files/recovered.md"), f"notes for {trigger}\n")
        report = config.repair_session_files_dir("s-load")
        self.assertTrue(report["ok"])
        self.assertFalse(report["repaired"])
        self.assertEqual(read("sessions/s-load/files/recovered.md"), "notes for load\n")

    def test_orchestrator_write_repairs_poisoned_session_files(self):
        os.makedirs(os.path.join(WS, "sessions/s-1"), exist_ok=True)
        write("sessions/s-1/files", "important\n")
        res = orchestrator._execute_tool("write_file", {"path": "sessions/s-1/files/note.md", "content": "hi"}, "s-1", "light")
        self.assertIn("Wrote", res.get("message", ""), res)
        self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files")))
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "important\n")
        self.assertEqual(read("sessions/s-1/files/note.md"), "hi")

    def test_saving_messages_clears_a_stale_running_flag(self):
        sessions.save_disk_session({"id": "s-1", "messages": [{"role": "user", "content": "hi"}]})
        sessions.save_run("s-1", [{"role": "user", "content": "hi"}], True)
        self.assertTrue(sessions.save_disk_session({"id": "s-1"})["running"])
        self.assertFalse(sessions.save_disk_session({"id": "s-1", "messages": []})["running"])


class WorkspaceReconcile(Base):
    def test_reconcile_repairs_poisoned_session_files_on_load(self):
        sessions.save_disk_session({"id": "s-poison", "messages": []})
        fdir = os.path.join(WS, "sessions/s-poison/files")
        shutil.rmtree(fdir)
        write("sessions/s-poison/files", "stranded notes\n")
        loaded = sessions.read_session("s-poison")
        self.assertEqual(loaded["id"], "s-poison")
        self.assertTrue(os.path.isdir(fdir))
        self.assertEqual(read("sessions/s-poison/files/recovered.md"), "stranded notes\n")
        state = server.get_state("s-poison")
        repaired = state["reconcile"]["repaired"]
        self.assertTrue(any(r["session_id"] == "s-poison" and "recovered.md" in r.get("message", "") for r in repaired), repaired)

    def test_reconcile_reports_unmerged_stranded_branch_without_deleting_it(self):
        sessions.save_disk_session({"id": "s-1", "messages": []})
        add_worker("scout-files", filename="sessions/s-1/files/landscape.md")
        sessions.reconcile_workspace()
        state = server.get_state("s-1")
        summary = state["reconcile"]
        entry = next(u for u in summary["unmerged"] if u["branch"] == "worker/scout-files")
        self.assertGreaterEqual(entry["ahead"], 1)
        self.assertTrue(entry["commits"])
        self.assertIn("sessions/s-1/files/landscape.md", entry["files"])
        self.assertTrue(branch_exists("scout-files"))
        self.assertTrue(os.path.isdir(os.path.join(WS, ".worktrees/scout-files")))

    def test_reconcile_marks_merged_branch_as_cleanup_candidate(self):
        wt = add_worker("done")
        git("merge", "-q", "--no-edit", "worker/done")
        before = git("rev-parse", "worker/done").strip()
        summary = sessions.reconcile_workspace()
        entry = next(c for c in summary["cleanup_candidates"] if c["branch"] == "worker/done")
        self.assertTrue(entry["merged"])
        self.assertTrue(entry["worktree"])
        self.assertIn("cleanup", entry["message"].lower())
        # Report only: merged branch and worktree are left in place for a human/orchestrator to clean up.
        self.assertEqual(git("rev-parse", "worker/done").strip(), before)
        self.assertTrue(os.path.isdir(wt))


class UiServer(Base):
    def get(self, path):
        async def call():
            transport = httpx.ASGITransport(app=server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:1") as client:
                return await client.get(path)

        with mock.patch.object(server.app.state, "allowed_hosts", {"127.0.0.1:1"}):
            return asyncio.run(call())

    def test_polling_one_session_leaves_out_messages(self):
        for sid in ("s-1", "s-2"):
            sessions.save_disk_session({"id": sid, "workers": ["w1"], "messages": [{"role": "user", "content": "hello"}]})
        polled = self.get("/api/sessions?session_id=s-1").json()["sessions"]
        self.assertEqual([(s["id"], s["workers"]) for s in polled], [("s-1", ["w1"])])
        self.assertNotIn("messages", polled[0])
        full = self.get("/api/sessions").json()["sessions"]
        self.assertEqual([len(s["messages"]) for s in full], [1, 1])

    def test_files_that_are_not_utf8_are_flagged(self):
        os.makedirs(os.path.join(WS, "sessions/s-1/files"))
        for name, data in {"ok.md": "caf\u00e9".encode(), "latin.txt": "caf\u00e9".encode("latin-1")}.items():
            with open(os.path.join(WS, "sessions/s-1/files", name), "wb") as f:
                f.write(data)
        lossy = {n: self.get(f"/api/file?session_id=s-1&path=files/{n}").json()["lossy"] for n in ("ok.md", "latin.txt")}
        self.assertEqual(lossy, {"ok.md": False, "latin.txt": True})

    def test_save_file_repairs_poisoned_session_files(self):
        os.makedirs(os.path.join(WS, "sessions/s-1"), exist_ok=True)
        write("sessions/s-1/files", "keep me\n")
        async def save():
            transport = httpx.ASGITransport(app=server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:1") as client:
                return await client.post(
                    "/api/file",
                    headers={"x-factory-token": server.app.state.csrf_token},
                    json={"session_id": "s-1", "path": "note.md", "content": "saved\n"},
                )
        with mock.patch.object(server.app.state, "allowed_hosts", {"127.0.0.1:1"}):
            res = asyncio.run(save())
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(read("sessions/s-1/files/recovered.md"), "keep me\n")
        self.assertEqual(read("sessions/s-1/files/note.md"), "saved\n")

    def test_page_loads_nothing_from_other_hosts(self):
        page = self.get("/")
        csp = page.headers["content-security-policy"]
        self.assertNotIn("https:", csp)
        self.assertIn("script-src 'self';", csp)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)|\son\w+=", page.text), "inline script")
        urls = re.findall(r'(?:src|href)="([^"]+)"', page.text)
        with open(os.path.join(ROOT, "ui/static/styles.css"), encoding="utf-8") as f:
            urls += [f"/static/{u}" for u in re.findall(r'url\("([^"]+)"\)', f.read())]
        self.assertGreater(len(urls), 7)
        for url in urls:
            self.assertEqual(self.get(url).status_code, 200, url)


    def test_state_includes_hardware_budget(self):
        with mock.patch.object(hardware, "probe_hardware", return_value=HardwareBudget.HW):
            state = server.get_state()
        self.assertEqual(state["hardware"]["ram_total_bytes"], 24 * 1024**3)
        self.assertEqual(state["mode_budgets"], config.MODE_BUDGET_PCT)
        self.assertEqual(state["worker_estimates"]["light"]["max_workers"], 1)
        self.assertEqual(state["worker_estimates"]["overnight"]["max_workers"], 3)
        self.assertIn("running_workers", state["worker_estimates"]["light"])
        self.assertIn("queued_workers", state["worker_estimates"]["light"])
        self.assertIn("active_workers", state["worker_estimates"]["light"])
        self.assertEqual(state["worker_estimates"]["light"]["limiting_factor"], "parallel_slots")
        self.assertIn("40%", state["worker_estimates"]["light"]["limiting_detail"])


REAL_WORKER_SESSION = workers.WorkerSession


def fake_worker(name, sid, status="exited", exit_code=0):
    """A WorkerSession with full buffers and no process behind it."""
    s = REAL_WORKER_SESSION.__new__(REAL_WORKER_SESSION)
    s.__dict__.update(
        name=name, session_id=sid, mode="light", model="m", task="t" * 2000, status=status, exit_code=exit_code,
        started_at=0, finished_at=5, last_event="event", last_line="line", events=["e" * 160] * 60,
        output_lines=["o" * 200] * 200, reasoning_lines=["r" * 200] * 300, recent_lines=["l" * 240] * 400,
        fd=-1, _lock=threading.Lock(), stop=lambda wait_timeout=0: setattr(s, "status", "exited"))
    workers.SESSIONS[name] = s
    return s


class SessionWorkers(Base):
    def test_model_gets_short_records_for_its_own_session(self):
        for i in range(8):
            fake_worker(f"mine{i}", "s-1", exit_code=i)
        fake_worker("other", "s-2")
        add_worker("before-restart")
        sessions.record_session_worker("s-1", "before-restart")
        sessions.record_session_worker("s-1", "other")  # an old worker of this session had the same name
        for tool in ("list_workers", "wait_for_workers"):
            res = orchestrator._execute_tool(tool, {}, "s-1", "light")
            self.assertEqual({w["name"] for w in res["workers"]}, {f"mine{i}" for i in range(8)} | {"before-restart"})
            self.assertLess(len(json.dumps(res)), 6000)
        self.assertEqual(res["workers"][4]["exit_code"], 3)

    def test_orchestrator_write_rejects_directory_and_file_parent_collisions(self):
        os.makedirs(os.path.join(WS, "sessions/s-1/files/room"), exist_ok=True)
        for tool, args in (
            ("write_file", {"path": "room", "content": "x"}),
            ("write_file", {"path": "files", "content": "x"}),
            ("write_file", {"path": "sessions/s-1/files", "content": "x"}),
            ("write_room_file", {"room": "room", "path": "room/", "content": "x"}),
        ):
            res = orchestrator._execute_tool(tool, args, "s-1", "light")
            self.assertIn("sessions/s-1/files", res["error"])
            self.assertIn("directory", res["error"])
            self.assertIn("<name>.md", res["error"])
            self.assertNotIn(WS, res["error"])
            self.assertTrue(os.path.isdir(os.path.join(WS, "sessions/s-1/files/room")))

        write("sessions/s-1/files/blocked", "keep")
        for tool, args in (
            ("write_file", {"path": "blocked/note.md", "content": "x"}),
            ("write_room_file", {"room": "blocked", "path": "note.md", "content": "x"}),
        ):
            res = orchestrator._execute_tool(tool, args, "s-1", "light")
            self.assertIn("`sessions/s-1/files/blocked` is a file, not a directory", res["error"])
            self.assertIn("sessions/s-1/files/blocked/<name>.md", res["error"])
            self.assertNotIn(WS, res["error"])
            self.assertEqual(read("sessions/s-1/files/blocked"), "keep")

    def test_wait_ignores_other_sessions(self):
        fake_worker("other", "s-2", status="running")
        res = orchestrator._execute_tool("wait_for_workers", {}, "s-1", "light")
        self.assertEqual(res["status"], "no_running_workers")

    def test_stop_all_leaves_a_reused_name_alone(self):
        other = fake_worker("same", "s-2", status="running")
        sessions.record_session_worker("s-1", "same")
        self.assertEqual(workers.stop_all_for_session("s-1")["stopped_workers"], [])
        workers.delete_session_and_resources("s-1")
        self.assertEqual(other.status, "running")
        self.assertIn("same", workers.SESSIONS)


_UNSET = object()


class RolesAndModels(Base):
    HW = {
        "gpu_util_pct": 0, "gpu_memory_used_bytes": 0, "ram_total_bytes": 24 * 1024**3,
        "ram_free_pct": 60.0, "cpu_cores": 10, "loaded_models": [],
    }

    def test_role_templates_and_public_metadata(self):
        import roles
        self.assertEqual(set(roles.ROLE_IDS), {"scout", "analyst", "planner", "creator", "critic", "synthesizer"})
        self.assertEqual(roles.ROLES["planner"]["can_spawn"], ["scout", "analyst", "creator"])
        self.assertEqual(roles.ROLES["scout"]["can_spawn"], [])
        self.assertEqual(roles.ROLES["planner"]["default_mode"], "overnight")
        self.assertEqual(roles.ROLES["scout"]["default_mode"], "light")
        for rid in roles.ROLE_IDS:
            cfg = roles.ROLES[rid]
            self.assertRegex(cfg["color"], r"^#[0-9a-f]{6}$")
            self.assertTrue(cfg["prompt"].strip())
        self.assertEqual(roles.compose_role_task("general", "do it"), "do it")
        for rid in roles.ROLE_IDS:
            text = roles.compose_role_task(rid, "the brief")
            self.assertIn("ROLE:", text)
            self.assertIn("TASK BRIEF:\nthe brief", text)
        with self.assertRaises(ValueError):
            roles.role_config("nope")
        pub = roles.public_roles()
        self.assertIn("planner", pub)
        self.assertIn("general", pub)
        self.assertNotIn("prompt", pub["scout"])

    def test_metadata_persistence_and_legacy_defaults(self):
        sessions.record_session_worker("s-1", "scout-1", {"role": "scout", "parent": "orchestrator", "model": "m-light"})
        self.assertEqual(sessions.worker_meta("s-1")["scout-1"], {"role": "scout", "parent": "orchestrator", "model": "m-light"})
        # a later legacy call must not wipe the richer metadata
        sessions.record_session_worker("s-1", "scout-1")
        self.assertEqual(sessions.worker_meta("s-1")["scout-1"]["role"], "scout")
        sessions.record_session_worker("s-1", "legacy")
        self.assertEqual(sessions.worker_meta("s-1")["legacy"], {"role": "general", "parent": "orchestrator"})
        sessions.record_plan("s-1", {"status": "proposed", "steps": []})
        sessions.save_disk_session({"id": "s-1", "title": "T", "messages": [{"role": "user", "content": "hi"}]})
        rec = json.loads(read("sessions/s-1/session.json"))
        self.assertEqual(rec["worker_meta"]["scout-1"]["role"], "scout")
        self.assertEqual(rec["plan"]["status"], "proposed")

    def spawn(self, args, chat_mode="light"):
        captured = {}
        def fake_start(worker, mode="light", model="", task="", session_id="", role="general", parent="orchestrator"):
            captured.update(worker=worker, mode=mode, model=model, task=task, session_id=session_id, role=role, parent=parent)
            return {"message": "ok", "session": {"name": worker, "role": role, "model": model}}
        with mock.patch.object(orchestrator, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session", side_effect=fake_start):
            res = orchestrator._execute_tool("spawn_worker", args, "s-roles", chat_mode)
        return res, captured

    def test_spawn_resolves_role_and_model(self):
        res, cap = self.spawn({"name": "scout-1", "role": "scout", "task": "map the market"}, "overnight")
        self.assertEqual((cap["role"], cap["mode"], cap["model"], cap["parent"]), ("scout", "light", config.DEFAULT_MODELS["light"], "orchestrator"))
        self.assertIn("ROLE: Scout", cap["task"])
        self.assertIn("map the market", cap["task"])
        self.assertEqual(sessions.worker_meta("s-roles")["scout-1"], {"role": "scout", "parent": "orchestrator", "model": config.DEFAULT_MODELS["light"]})
        res, cap = self.spawn({"name": "plan-1", "role": "planner", "task": "plan"})
        self.assertEqual((cap["role"], cap["mode"], cap["model"]), ("planner", "overnight", config.DEFAULT_MODELS["overnight"]))
        res, cap = self.spawn({"name": "unroled", "task": "plain"}, "overnight")
        self.assertEqual((cap["role"], cap["mode"], cap["model"], cap["task"][:5]), ("general", "overnight", config.DEFAULT_MODELS["overnight"], "plain"))
        self.assertNotIn("ROLE:", cap["task"])

    def test_spawn_uses_actual_suffixed_name_for_metadata_and_status(self):
        def fake_start(worker, mode="light", model="", task="", session_id="", role="general", parent="orchestrator"):
            return {"name": "scout-1-2", "message": "ok", "session": {"name": "scout-1-2"}}
        with mock.patch.object(orchestrator, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session", side_effect=fake_start) as start:
            res = orchestrator._execute_tool("spawn_worker", {"name": "scout-1", "role": "scout", "task": "t"}, "s-roles", "light")
        self.assertEqual(start.call_args.args[0], "scout-1")
        self.assertEqual(res["name"], "scout-1-2")
        self.assertEqual(list(sessions.worker_meta("s-roles").keys()), ["scout-1-2"])
        self.assertIn("scout-1-2", orchestrator._status_line("spawn_worker", {"name": "scout-1"}, res, "light"))

    def test_spawn_model_override_and_errors(self):
        res, cap = self.spawn({"name": "crit-1", "role": "critic", "task": "review", "mode": "overnight", "model": "hermes-4-14b-abliterated-mlx"})
        self.assertEqual(cap["model"], "hermes-4-14b-abliterated-mlx")
        self.assertEqual(res["model"], "hermes-4-14b-abliterated-mlx")
        res, cap = self.spawn({"name": "bad-role", "role": "wizard", "task": "x"})
        self.assertIn("Unknown role", res["error"])
        self.assertEqual(cap, {})
        with mock.patch.object(orchestrator, "require_model", side_effect=HTTPException(status_code=400, detail="This model is not installed in LM Studio")), \
             mock.patch.object(workers, "start_worker_session") as start:
            res = orchestrator._execute_tool("spawn_worker", {"name": "x", "role": "scout", "task": "t", "model": "nope"}, "s-roles", "light")
        self.assertIn("not installed", res["error"])
        start.assert_not_called()
        res, cap = self.spawn({"name": "x", "role": "scout", "task": "t", "mode": "turbo"})
        self.assertIn("Mode must be", res["error"])
        res, cap = self.spawn({"name": "x", "role": "scout", "task": "t", "model": 7})
        self.assertIn("model must be a string", res["error"])

    def test_state_exposes_roles_and_model_metadata(self):
        fake_worker("scout-1", "s-1")
        with mock.patch.object(hardware, "probe_hardware", return_value=self.HW), \
             mock.patch.object(server, "load_models", return_value=[]):
            state = server.get_state("s-1")
        self.assertIn("planner", state["roles"])
        self.assertEqual(state["roles"]["critic"]["label"], "Critic")
        live = state["live_sessions"][0]
        self.assertEqual((live["role"], live["parent"]), ("general", "orchestrator"))


class NestedDelegation(Base):
    def setUp(self):
        super().setUp()
        broker._PENDING.clear()
        self.parent = fake_worker("planner-1", "s-1", status="running")
        self.parent.role = "planner"
        self.parent.parent = "orchestrator"
        sessions.record_session_worker("s-1", "planner-1", {"role": "planner", "parent": "orchestrator", "model": "m-night"})

    def spawn_call(self, args):
        captured = {}
        def fake_start(worker, mode="light", model="", task="", session_id="", role="general", parent="orchestrator"):
            captured.update(worker=worker, mode=mode, model=model, task=task, session_id=session_id, role=role, parent=parent)
            s = fake_worker(worker, session_id, status="running")
            s.role = role
            s.parent = parent
            if session_id:
                sessions.record_session_worker(session_id, worker, {"role": role, "parent": parent, "model": model})
            return {"message": "ok", "session": {}}
        with mock.patch.object(broker, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session", side_effect=fake_start):
            res = broker._dispatch("s-1", "planner-1", "spawn_worker", args)
        return res, captured

    def test_planner_spawns_allowed_child_with_role_and_model(self):
        res, cap = self.spawn_call({"name": "scout-1", "role": "scout", "task": "map the market", "model": "light-alt"})
        self.assertEqual((cap["role"], cap["parent"], cap["mode"], cap["model"], cap["session_id"]),
                         ("scout", "planner-1", "light", "light-alt", "s-1"))
        self.assertIn("ROLE: Scout", cap["task"])
        self.assertEqual(res["parent"], "planner-1")
        self.assertEqual(res["depth"], 2)
        self.assertEqual(self.parent.status, "running")
        self.assertEqual(sessions.worker_meta("s-1")["scout-1"]["parent"], "planner-1")

    def test_broker_spawn_accepts_reused_name_and_returns_actual_name(self):
        add_worker("kid-reuse")
        sessions.record_session_worker("s-1", "kid-reuse", {"role": "scout", "parent": "planner-1"})
        captured = {}
        def fake_start(worker, mode="light", model="", task="", session_id="", role="general", parent="orchestrator"):
            captured["worker"] = worker
            actual = worker + "-2"
            s = fake_worker(actual, session_id, status="running")
            s.role = role; s.parent = parent
            sessions.record_session_worker(session_id, actual, {"role": role, "parent": parent, "model": model})
            return {"name": actual, "message": "ok", "session": {"name": actual}}
        with mock.patch.object(broker, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session", side_effect=fake_start):
            res = broker._dispatch("s-1", "planner-1", "spawn_worker", {"name": "kid-reuse", "role": "scout", "task": "t"})
        self.assertEqual(captured["worker"], "kid-reuse")
        self.assertEqual(res["name"], "kid-reuse-2")
        self.assertIn("kid-reuse-2", sessions.worker_meta("s-1"))

    def test_leaves_and_depth_two_cannot_spawn(self):
        scatter = fake_worker("scout-1", "s-1", status="running")
        scatter.role = "scout"; scatter.parent = "planner-1"
        sessions.record_session_worker("s-1", "scout-1", {"role": "scout", "parent": "planner-1"})
        with mock.patch.object(broker, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session") as start:
            with self.assertRaises(broker.BrokerError) as ctx:
                broker._dispatch("s-1", "scout-1", "spawn_worker", {"name": "c", "role": "creator", "task": "t"})
            self.assertIn("cannot spawn", str(ctx.exception))
            start.assert_not_called()
        # A depth-2 planner is blocked by depth even though its role can spawn.
        deep = fake_worker("plan-2", "s-1", status="running")
        deep.role = "planner"; deep.parent = "planner-1"
        sessions.record_session_worker("s-1", "plan-2", {"role": "planner", "parent": "planner-1"})
        with mock.patch.object(broker, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session") as start:
            with self.assertRaises(broker.BrokerError) as ctx:
                broker._dispatch("s-1", "plan-2", "spawn_worker", {"name": "c", "role": "creator", "task": "t"})
            self.assertIn("depth", str(ctx.exception).lower())
            start.assert_not_called()

    def test_child_cap_role_allowlist_and_validation(self):
        for i in range(3):
            sessions.record_session_worker("s-1", f"kid{i}", {"role": "scout", "parent": "planner-1"})
        with mock.patch.object(broker, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session") as start:
            with self.assertRaises(broker.BrokerError) as ctx:
                broker._dispatch("s-1", "planner-1", "spawn_worker", {"name": "kid3", "role": "scout", "task": "t"})
            self.assertIn("Child limit", str(ctx.exception))
        # fresh parent with no children
        s2 = fake_worker("plan-9", "s-2", status="running"); s2.role = "planner"; s2.parent = "orchestrator"
        sessions.record_session_worker("s-2", "plan-9", {"role": "planner", "parent": "orchestrator"})
        with mock.patch.object(broker, "require_model", side_effect=lambda m: m), \
             mock.patch.object(workers, "start_worker_session") as start:
            for args, needle in [
                ({"name": "critic-1", "role": "critic", "task": "t"}, "cannot be spawned"),
                ({"name": "Bad Name", "role": "scout", "task": "t"}, "Invalid worker name"),
                ({"name": "ok-1", "role": "scout", "task": "x" * 4001}, "too long"),
                ({"name": "ok-1", "role": "scout", "task": "t", "mode": "turbo"}, "Mode must be"),
            ]:
                with self.assertRaises(broker.BrokerError) as ctx:
                    broker._dispatch("s-2", "plan-9", "spawn_worker", args)
                self.assertIn(needle, str(ctx.exception), args)
            start.assert_not_called()
        with mock.patch.object(broker, "require_model", side_effect=HTTPException(status_code=400, detail="not installed")):
            with self.assertRaises(HTTPException):
                broker._dispatch("s-2", "plan-9", "spawn_worker", {"name": "ok-1", "role": "scout", "task": "t", "model": "bad"})

    def test_wait_marks_parent_waiting_and_resolves_when_child_exits(self):
        add_worker("creator-1")
        child = fake_worker("creator-1", "s-1", status="running")
        child.role = "creator"; child.parent = "planner-1"
        sessions.record_session_worker("s-1", "creator-1", {"role": "creator", "parent": "planner-1"})
        cdir = broker.control_dir("s-1", "planner-1")
        os.makedirs(cdir, exist_ok=True)
        broker._begin_wait("s-1", "planner-1", "req1", {"timeout_sec": 30})
        self.assertEqual(self.parent.status, "waiting")
        self.assertIn("planner-1", workers.active_worker_names("s-1"))
        self.assertNotIn("planner-1", workers.running_workers("s-1"))
        # waiting parent must not count against the hardware cap
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 2, "parallel_slots": 4,
                    "gpu_util_pct": 0.0, "ram_free_pct": 60.0, "limits": {"gpu": 2, "ram": 10, "cpu": 4, "env": None}}
        with mock.patch.object(workers, "require_model", return_value="m"), \
             mock.patch.object(hardware, "estimate_workers", return_value=estimate), \
             mock.patch.object(workers.pty, "openpty", side_effect=OSError("stop here")):
            with self.assertRaises(HTTPException) as ctx:
                workers.start_worker_session("next", "light", task="t")
            self.assertEqual(ctx.exception.status_code, 500)  # not 429: waiting did not consume the cap
        child.status = "exited"; child.exit_code = 0; child.finished_at = 2
        broker._check_pending()
        self.assertEqual(self.parent.status, "running")
        self.assertEqual(broker._PENDING, {})
        res_path = os.path.join(cdir, "res-req1.json")
        self.assertTrue(os.path.isfile(res_path))
        payload = json.loads(read("sessions/s-1/.control/planner-1/res-req1.json"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["status"], "updated")
        self.assertEqual(payload["data"]["children"][0]["name"], "creator-1")

    def test_merge_child_into_parent_branch_and_conflict(self):
        wt = add_worker("planner-1")
        parent = self.parent
        git("worktree", "add", "-q", ".worktrees/creator-1", "-b", "worker/creator-1", "worker/planner-1")
        cwt = os.path.join(WS, ".worktrees/creator-1")
        os.makedirs(os.path.join(cwt, "sessions/s-1/files"), exist_ok=True)
        with open(os.path.join(cwt, "sessions/s-1/files/idea.md"), "w") as f:
            f.write("child idea\n")
        git("add", "-A", cwd=cwt); git("commit", "-qm", "child idea", cwd=cwt)
        child = fake_worker("creator-1", "s-1", status="exited", exit_code=0)
        child.role = "creator"; child.parent = "planner-1"; child.model = "m2"; child.mode = "overnight"
        sessions.record_session_worker("s-1", "creator-1", {"role": "creator", "parent": "planner-1", "model": "m2"})
        code, payload = workers.merge_child_into_parent("creator-1", "planner-1", "s-1")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["merged"])
        self.assertIn("idea.md", payload["files"])
        self.assertTrue(os.path.isfile(os.path.join(wt, "sessions/s-1/files/idea.md")))
        self.assertFalse(os.path.exists(cwt))
        self.assertFalse(branch_exists("creator-1"))
        self.assertNotIn("creator-1", workers.SESSIONS)
        rec = json.loads(read("sessions/s-1/session.json"))
        merged = [c for c in rec["completed_workers"] if c["name"] == "creator-1"][0]
        self.assertEqual((merged["status"], merged["parent"], merged["role"], merged["model"]), ("merged", "planner-1", "creator", "m2"))

        # uncommitted child work is checkpointed into its branch before merging
        git("worktree", "add", "-q", ".worktrees/creator-dirty", "-b", "worker/creator-dirty", "worker/planner-1")
        dwt = os.path.join(WS, ".worktrees/creator-dirty")
        os.makedirs(os.path.join(dwt, "sessions/s-1/files"), exist_ok=True)
        with open(os.path.join(dwt, "sessions/s-1/files/dirty.md"), "w") as f:
            f.write("written but not committed\n")
        dirty = fake_worker("creator-dirty", "s-1", status="exited", exit_code=0)
        dirty.role = "creator"; dirty.parent = "planner-1"
        sessions.record_session_worker("s-1", "creator-dirty", {"role": "creator", "parent": "planner-1"})
        code, payload = workers.merge_child_into_parent("creator-dirty", "planner-1", "s-1")
        self.assertEqual(code, 200, payload)
        self.assertIn("dirty.md", payload["files"])
        self.assertTrue(os.path.isfile(os.path.join(wt, "sessions/s-1/files/dirty.md")))
        self.assertFalse(os.path.exists(dwt))

        # conflict: child and parent edit the same file differently
        git("worktree", "add", "-q", ".worktrees/creator-2", "-b", "worker/creator-2", "worker/planner-1")
        cwt2 = os.path.join(WS, ".worktrees/creator-2")
        os.makedirs(os.path.join(cwt2, "sessions/s-1/files"), exist_ok=True)
        with open(os.path.join(cwt2, "sessions/s-1/files/idea.md"), "w") as f:
            f.write("child branch version\n")
        git("add", "-A", cwd=cwt2); git("commit", "-qm", "conflicting", cwd=cwt2)
        child2 = fake_worker("creator-2", "s-1", status="exited")
        child2.role = "creator"; child2.parent = "planner-1"
        sessions.record_session_worker("s-1", "creator-2", {"role": "creator", "parent": "planner-1"})
        with open(os.path.join(wt, "sessions/s-1/files/idea.md"), "w") as f:
            f.write("parent version\n")
        code, payload = workers.merge_child_into_parent("creator-2", "planner-1", "s-1")
        self.assertEqual(code, 409)
        self.assertIn("conflict", payload["error"].lower())
        self.assertIn("idea.md", payload["error"])
        self.assertTrue(os.path.isdir(cwt2))
        self.assertTrue(branch_exists("creator-2"))
        self.assertIn("creator-2", workers.SESSIONS)
        # parent merge was aborted and its worktree is clean enough to continue
        st = subprocess.run(["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertNotIn("UU ", st)

    def test_missing_parent_branch_leaves_no_session_slot(self):
        with mock.patch.object(workers, "require_model", return_value="m"):
            with self.assertRaises(HTTPException) as ctx:
                workers.start_worker_session("child-x", "light", "m", "t", session_id="s-1", role="scout", parent="ghost-parent")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertNotIn("child-x", workers.SESSIONS)
        self.assertFalse(os.path.exists(os.path.join(WS, ".worktrees", "child-x")))

    def test_stop_worker_cascades_children_first(self):
        order = []
        def make(name, parent, role):
            s = fake_worker(name, "s-1", status="running")
            s.role = role; s.parent = parent
            s.stop = lambda wait_timeout=0, n=name: (order.append(n), setattr(s, "status", "exited"))
            sessions.record_session_worker("s-1", name, {"role": role, "parent": parent})
            return s
        parent = make("plan-x", "orchestrator", "planner")
        child = make("creator-x", "plan-x", "creator")
        self.assertTrue(workers.stop_worker("plan-x"))
        self.assertEqual(order, ["creator-x", "plan-x"])
        self.assertEqual((parent.status, child.status), ("exited", "exited"))


class PlanGate(Base):
    def setUp(self):
        super().setUp()
        orchestrator.PENDING_PLANS.clear()
        self.enterContext(mock.patch.object(orchestrator, "require_model", side_effect=lambda m: m))

    def start(self, steps, sid="s-plan"):
        out = {}
        def run():
            out["res"] = orchestrator._execute_tool("propose_plan", {"steps": steps}, sid, "light")
        t = threading.Thread(target=run, daemon=True)
        t.start()
        for _ in range(200):
            with orchestrator.PLAN_LOCK:
                if sid in orchestrator.PENDING_PLANS:
                    return t, out
            time.sleep(0.01)
        self.fail("propose_plan never registered a pending plan")

    def test_plan_step_validation(self):
        good = {"name": "scout-1", "role": "scout", "task": "map it"}
        steps = orchestrator._normalize_plan_steps([good])
        self.assertEqual(steps, [{"name": "scout-1", "role": "scout", "task": "map it", "mode": "light", "model": config.DEFAULT_MODELS["light"]}])
        self.assertEqual(orchestrator._normalize_plan_steps([{"name": "p-1", "role": "planner", "task": "plan"}])[0]["mode"], "overnight")
        for bad in [
            [], "nope", [None],
            [{"name": "Bad Name", "role": "scout", "task": "x"}],
            [good, dict(good)],
            [{"name": "a", "role": "wizard", "task": "x"}],
            [{"name": "a", "role": "scout", "task": "   "}],
            [{"name": "a", "role": "scout", "task": "x" * 4001}],
            [{"name": "a", "role": "scout", "task": "x", "mode": "turbo"}],
            [{"name": "a", "role": "scout", "task": "x", "model": 3}],
            [{"name": f"a{i}", "role": "scout", "task": "x"} for i in range(13)],
        ]:
            with self.assertRaises(HTTPException) as ctx:
                orchestrator._normalize_plan_steps(bad)
            self.assertEqual(ctx.exception.status_code, 400, bad)
        with mock.patch.object(orchestrator, "require_model", side_effect=HTTPException(400, "not installed")):
            with self.assertRaises(HTTPException) as ctx:
                orchestrator._normalize_plan_steps([{**good, "model": "nope"}])
            self.assertIn("not installed", ctx.exception.detail)

    def test_approve_with_edited_steps_unblocks_orchestrator(self):
        t, out = self.start([{"name": "scout-1", "role": "scout", "task": "map the market"}])
        stored = sessions.read_plan("s-plan")
        self.assertEqual(stored["status"], "proposed")
        edited = [{"name": "scout-2", "role": "scout", "task": "edited brief", "mode": "overnight", "model": "alt-light"}]
        res = orchestrator.resolve_plan("s-plan", "approve", edited)
        self.assertEqual(res["plan"]["status"], "approved")
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertTrue(out["res"]["approved"])
        self.assertEqual(out["res"]["plan"]["steps"][0]["name"], "scout-2")
        self.assertEqual(out["res"]["plan"]["steps"][0]["mode"], "overnight")
        self.assertEqual(out["res"]["plan"]["steps"][0]["model"], "alt-light")
        self.assertEqual(sessions.read_plan("s-plan")["status"], "approved")
        self.assertEqual(orchestrator.PENDING_PLANS, {})

    def test_reject_unblocks_with_reason(self):
        t, out = self.start([{"name": "scout-1", "role": "scout", "task": "map"}])
        res = orchestrator.resolve_plan("s-plan", "reject", reason="too narrow")
        self.assertEqual(res["plan"]["status"], "rejected")
        self.assertEqual(res["plan"]["reason"], "too narrow")
        t.join(5)
        self.assertEqual(out["res"]["approved"], False)
        self.assertIn("too narrow", out["res"]["reason"])
        self.assertEqual(sessions.read_plan("s-plan")["status"], "rejected")

    def test_timeout_auto_approves(self):
        with mock.patch.object(orchestrator, "PLAN_TIMEOUT_SECONDS", 0.05):
            t, out = self.start([{"name": "scout-1", "role": "scout", "task": "map"}])
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual((out["res"]["approved"], out["res"]["auto_approved"]), (True, True))
        stored = sessions.read_plan("s-plan")
        self.assertEqual((stored["status"], stored["auto_approved"]), ("approved", True))

    def test_run_stop_releases_waiter(self):
        fake_run = types.SimpleNamespace(session_id="s-plan", stopping=threading.Event())
        with mock.patch.object(workers, "ACTIVE_RUN", fake_run):
            t, out = self.start([{"name": "scout-1", "role": "scout", "task": "map"}])
            fake_run.stopping.set()
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(out["res"]["approved"], False)
        self.assertIn("stopped", out["res"]["reason"].lower())
        self.assertEqual(sessions.read_plan("s-plan")["status"], "expired")

    def test_resolve_errors_and_state_plan(self):
        with self.assertRaises(HTTPException) as ctx:
            orchestrator.resolve_plan("s-plan", "approve")
        self.assertEqual(ctx.exception.status_code, 404)
        sessions.record_plan("s-plan", {"status": "proposed", "steps": [{"name": "a", "role": "scout", "task": "x", "mode": "light", "model": "m"}]})
        with self.assertRaises(HTTPException) as ctx:
            orchestrator.resolve_plan("s-plan", "approve")
        self.assertEqual(ctx.exception.status_code, 409)
        with self.assertRaises(HTTPException) as ctx:
            orchestrator.resolve_plan("s-plan", "maybe")
        self.assertEqual(ctx.exception.status_code, 400)
        with mock.patch.object(hardware, "probe_hardware", return_value=RolesAndModels.HW), \
             mock.patch.object(server, "load_models", return_value=[]):
            state = server.get_state("s-plan")
        self.assertEqual(state["plan"]["status"], "proposed")


class FakeLMStudio:
    """A stub LM Studio on a random port. Queue /v1/chat/completions replies in `chats`: lists of chunks, or an int status."""

    def __init__(self, installed=(), models_payload=_UNSET):
        self.installed, self.models_payload, self.chats, self.requests = list(installed), models_payload, [], []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def send_json(self, data, status=200):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                if self.path == "/api/v0/models":
                    if stub.models_payload is not _UNSET:
                        return self.send_json(stub.models_payload)
                    models = [
                        m if isinstance(m, dict) else {"id": m, "type": "llm", "capabilities": ["tool_use"]}
                        for m in stub.installed
                    ]
                    self.send_json({"data": models})
                else:
                    self.send_json({"data": [{"id": n} for n in stub.installed if isinstance(n, str)]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append((self.path, body))
                if not body.get("stream"):
                    return self.send_json({"choices": [{"message": {"content": "a summary"}, "finish_reason": "stop"}]})
                chat = stub.chats.pop(0) if stub.chats else [{"message": {"content": "ok"}}, {"done": True}]
                chat = chat() if callable(chat) else chat
                if isinstance(chat, tuple):
                    status, message = chat
                    return self.send_json({"error": message}, status=status)
                if isinstance(chat, int):
                    return self.send_json({"error": "stub error"}, status=chat)
                if isinstance(chat, str):
                    payload = chat.encode()
                elif isinstance(chat, bytes):
                    payload = chat
                else:
                    payload = sse(chat)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(payload)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.patches = [mock.patch.object(m, "LM_STUDIO_URL", self.url) for m in (config, orchestrator, sessions, workers)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *_exc):
        for p in self.patches:
            p.stop()
        self.server.shutdown()
        self.server.server_close()


class ModelUnload(Base):
    def setUp(self):
        super().setUp()
        config.USED_MODELS.clear()
        self.model_name = config.DEFAULT_LIGHT_MODEL
        self.other_name = "other-app-model"
        config.use_model(self.model_name)
        self.state_path = os.path.join(WS, "loaded.json")
        self.lms_path = os.path.join(WS, "fake-lms")
        self.loaded = [self.model_name, self.other_name]
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(self.loaded, f)
        with open(self.lms_path, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"state = {self.state_path!r}\n"
                "loaded = json.load(open(state))\n"
                "if sys.argv[1] == 'ps':\n"
                "    print(json.dumps([{'modelKey': m, 'identifier': m} for m in loaded]))\n"
                "elif sys.argv[1] == 'unload':\n"
                "    if sys.argv[2] in loaded:\n"
                "        loaded.remove(sys.argv[2])\n"
                "        json.dump(loaded, open(state, 'w'))\n"
                "        sys.exit(0)\n"
                "    sys.exit(1)\n"
                "else:\n"
                "    sys.exit(2)\n"
            )
        os.chmod(self.lms_path, 0o755)
        self.enterContext(mock.patch.object(workers, "_lms_bin", return_value=self.lms_path))

    def loaded_now(self):
        with open(self.state_path, encoding="utf-8") as f:
            return json.load(f)

    def test_other_apps_models_stay_loaded(self):
        self.assertEqual(workers.stop_all_for_session("s-1")["unloaded_models"], [self.model_name])
        self.assertEqual(self.loaded_now(), [self.other_name])

    def test_missing_lms_cli_is_ignored(self):
        with mock.patch.object(workers, "_lms_bin", return_value=None):
            self.assertEqual(workers.stop_all_for_session("s-1")["unloaded_models"], [])
        self.assertEqual(self.loaded_now(), [self.model_name, self.other_name])

    def test_nothing_is_unloaded_while_other_work_runs(self):
        fake_worker("other", "s-2", status="running")
        self.assertEqual(workers.stop_all_for_session("s-1")["unloaded_models"], [])
        workers.SESSIONS.clear()
        with mock.patch.object(workers, "ACTIVE_RUN", types.SimpleNamespace(session_id="s-2")):
            self.assertEqual(workers.stop_all_for_session("s-1")["unloaded_models"], [])
        self.assertIn(self.model_name, self.loaded_now())


    def test_hardware_budget_queues_spawn_with_clear_message(self):
        fake_worker("busy", "s-1", status="running")
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 1, "parallel_slots": 4,
                    "gpu_util_pct": 50.0, "ram_free_pct": 60.0,
                    "limits": {"gpu": 1, "ram": 10, "cpu": 4, "env": None},
                    "limiting_factor": "gpu",
                    "limiting_detail": "GPU 50% leaves 1 of 4 slots"}
        with mock.patch.object(workers, "require_model", return_value="m"), \
                mock.patch.object(hardware, "estimate_workers", return_value=estimate):
            res = workers.start_worker_session("next", "light", task="t")
        self.assertEqual(res["status"], "queued")
        detail = res["message"]
        for part in ("light", "1/1", "40%", "GPU 50%", "RAM 60%", "parallel 4", "gpu", "busy", "queued"):
            self.assertIn(part, detail)

    def test_starting_worker_counts_against_hardware_budget(self):
        workers.SESSIONS["starting"] = None
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 1, "parallel_slots": 4,
                    "gpu_util_pct": 0.0, "ram_free_pct": 60.0,
                    "limits": {"gpu": 1, "ram": 10, "cpu": 4, "env": None}}
        with mock.patch.object(workers, "require_model", return_value="m"), \
                mock.patch.object(hardware, "estimate_workers", return_value=estimate):
            res = workers.start_worker_session("next", "light", task="t")
        self.assertEqual(res["status"], "queued")
        self.assertIn("starting", res["message"])

    def test_zero_budget_message_mentions_budget_env(self):
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 0, "parallel_slots": 4,
                    "gpu_util_pct": 65.0, "ram_free_pct": 60.0,
                    "limits": {"gpu": 0, "ram": 10, "cpu": 4, "env": None}}
        with mock.patch.object(workers, "require_model", return_value="m"), \
                mock.patch.object(hardware, "estimate_workers", return_value=estimate):
            with self.assertRaises(HTTPException) as ctx:
                workers.start_worker_session("next", "light", task="t")
        self.assertEqual(ctx.exception.status_code, 429)
        detail = ctx.exception.detail
        self.assertIn("0 concurrent workers", detail)
        self.assertIn("FACTORY_LIGHT_BUDGET", detail)
        self.assertIn("limiting factor: gpu", detail)
        self.assertIn("65%", detail)
        self.assertNotIn("Wait for one to finish", detail)

    def test_busy_gpu_from_inference_does_not_block_spawn_with_cap_zero(self):
        # #98: observed live snapshot while orchestrator runs; Light must admit one worker (500 from pty stub, not 429).
        observed = {
            "gpu_util_pct": 99, "gpu_memory_used_bytes": 0,
            "ram_total_bytes": 24 * 1024**3, "ram_free_pct": 42.0, "cpu_cores": 10,
            "loaded_models": [{"id": config.DEFAULT_LIGHT_MODEL, "parallel": 4, "context_length": 8192,
                               "size_bytes": 6 * 1024**3, "status": "idle"}],
        }
        with mock.patch.object(workers, "require_model", return_value="m"), \
                mock.patch.object(hardware, "probe_hardware", return_value=observed), \
                mock.patch.object(workers.pty, "openpty", side_effect=OSError("stop here")):
            with self.assertRaises(HTTPException) as ctx:
                workers.start_worker_session("budget-probe", "light", task="t")
        self.assertEqual(ctx.exception.status_code, 500)


class LMLifecycle(Base):
    def setUp(self):
        super().setUp()
        self.reachable = False
        self.loaded = []
        self.kinds = {}
        self.calls = []
        self.enterContext(mock.patch.object(lm_studio, "ENABLED", True))
        self.enterContext(mock.patch.object(lm_studio, "IDLE_SECONDS", 300.0))
        self.enterContext(mock.patch.object(lm_studio, "PARALLEL", 4))
        self.enterContext(mock.patch.object(lm_studio, "_ensure_watcher"))
        self.enterContext(mock.patch.object(lm_studio, "_lms_bin", return_value="/fake/lms"))
        self.enterContext(mock.patch.object(lm_studio, "_server_reachable", side_effect=lambda: self.reachable))
        self.enterContext(mock.patch.object(lm_studio, "_run", side_effect=self.fake_run))
        config.USED_MODELS.clear()
        lm_studio._LAST_ACTIVITY = None

    def fake_run(self, cmd, timeout):
        self.calls.append(cmd)
        args = cmd[1:]
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")
        if args[:2] == ["server", "start"]:
            self.reachable = True
            return ok()
        if args[:2] == ["ps", "--json"]:
            return ok(json.dumps([
                {"modelKey": name, "type": self.kinds.get(name, "llm"),
                 "trainedForToolUse": self.kinds.get(name, "llm") in ("llm", "vlm")}
                for name in self.loaded
            ]))
        if args[0] == "load":
            self.loaded.append(args[1])
            return ok()
        if args[0] == "unload":
            if args[1] in self.loaded:
                self.loaded.remove(args[1])
                return ok()
            return subprocess.CompletedProcess(cmd, 1, "", "not loaded")
        if args[:2] == ["server", "stop"]:
            self.reachable = False
            return ok()
        return subprocess.CompletedProcess(cmd, 2, "", "unexpected")

    def test_cold_prompt_starts_server_and_loads_model(self):
        res = lm_studio.ensure_model("model-a")
        self.assertEqual(res, {
            "enabled": True, "model": "model-a", "requested_model": "model-a",
            "started_server": True, "reused_loaded_model": False,
        })
        self.assertEqual(self.loaded, ["model-a"])
        self.assertEqual([cmd[1:] for cmd in self.calls], [
            ["server", "start"],
            ["ps", "--json"],
            ["load", "model-a", "--context-length", str(config.CONTEXT_TOKENS), "--parallel", "4"],
        ])
        self.assertIn("model-a", config.USED_MODELS)
        self.assertIsNotNone(lm_studio._LAST_ACTIVITY)

    def test_healthy_loaded_model_is_reused(self):
        self.reachable = True
        self.loaded = ["model-a"]
        res = lm_studio.ensure_model("model-a")
        self.assertFalse(res["started_server"])
        self.assertEqual([cmd[1:] for cmd in self.calls], [["ps", "--json"]])
        self.assertEqual(self.loaded, ["model-a"])

    def test_reachable_server_loads_selected_model_when_no_model_is_loaded(self):
        self.reachable = True
        res = lm_studio.ensure_model("model-a")
        self.assertEqual(self.loaded, ["model-a"])
        self.assertFalse(res["reused_loaded_model"])
        self.assertNotIn(["server", "start"], [cmd[1:] for cmd in self.calls])

    def test_reachable_server_reuses_already_loaded_tool_model(self):
        self.reachable = True
        self.loaded = ["other"]
        res = lm_studio.ensure_model("model-a")
        self.assertEqual(res["model"], "other")
        self.assertEqual(res["requested_model"], "model-a")
        self.assertTrue(res["reused_loaded_model"])
        self.assertEqual(self.loaded, ["other"])
        self.assertNotIn(["load", "model-a"], [cmd[1:3] for cmd in self.calls])
        self.assertNotIn(["server", "start"], [cmd[1:] for cmd in self.calls])
        self.assertIn("other", config.USED_MODELS)

    def test_loaded_embedding_model_is_not_reused(self):
        self.reachable = True
        self.loaded = ["embed"]
        self.kinds["embed"] = "embeddings"
        res = lm_studio.ensure_model("model-a")
        self.assertEqual(res["model"], "model-a")
        self.assertEqual(self.loaded, ["embed", "model-a"])

    def test_missing_lms_cli_and_server_down_is_actionable(self):
        with mock.patch.object(lm_studio, "_lms_bin", return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                lm_studio.ensure_model("model-a")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("lms", ctx.exception.detail)

    def test_load_failure_reports_engine_error(self):
        self.reachable = True
        def fail_load(cmd, timeout):
            self.calls.append(cmd)
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            return subprocess.CompletedProcess(cmd, 1, "", "Engine protocol startup was aborted")
        with mock.patch.object(lm_studio, "_run", side_effect=fail_load):
            with self.assertRaises(HTTPException) as ctx:
                lm_studio.ensure_model("model-a")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("Engine protocol startup was aborted", ctx.exception.detail)

    def test_idle_window_unloads_app_model_and_stops_server(self):
        self.reachable = True
        self.loaded = ["model-a", "other-app-model"]
        config.use_model("model-a")
        lm_studio._LAST_ACTIVITY = 0.0
        with mock.patch.object(lm_studio, "_work_active", return_value=False):
            self.assertTrue(lm_studio.check_idle(now=300.0))
        self.assertEqual(self.loaded, ["other-app-model"])
        self.assertTrue(self.reachable)
        self.assertNotIn(["server", "stop"], [cmd[1:] for cmd in self.calls])

    def test_idle_window_stops_server_when_only_app_model_was_loaded(self):
        self.reachable = True
        self.loaded = ["model-a"]
        config.use_model("model-a")
        lm_studio._LAST_ACTIVITY = 0.0
        with mock.patch.object(lm_studio, "_work_active", return_value=False):
            self.assertTrue(lm_studio.check_idle(now=300.0))
        self.assertEqual(self.loaded, [])
        self.assertFalse(self.reachable)
        self.assertIn(["server", "stop"], [cmd[1:] for cmd in self.calls])

    def test_idle_check_waits_for_interval_and_active_work(self):
        self.reachable = True
        self.loaded = ["model-a"]
        config.use_model("model-a")
        lm_studio._LAST_ACTIVITY = 100.0
        with mock.patch.object(lm_studio, "_work_active", return_value=False):
            self.assertFalse(lm_studio.check_idle(now=399.0))
        self.assertEqual(self.calls, [])
        with mock.patch.object(lm_studio, "_work_active", return_value=True):
            self.assertFalse(lm_studio.check_idle(now=999.0))
        self.assertEqual(lm_studio._LAST_ACTIVITY, 999.0)
        self.assertEqual(self.calls, [])

    def test_idle_check_does_nothing_before_first_prompt(self):
        self.reachable = True
        self.loaded = ["model-a"]
        with mock.patch.object(lm_studio, "_work_active", return_value=False):
            self.assertFalse(lm_studio.check_idle(now=10_000.0))
        self.assertEqual(self.calls, [])

    def test_worker_spawn_ensures_its_model(self):
        estimate = {"mode": "light", "budget_pct": 40.0, "max_workers": 1, "parallel_slots": 4,
                    "gpu_util_pct": 0.0, "ram_free_pct": 60.0,
                    "limits": {"gpu": 1, "ram": 10, "cpu": 4, "env": None}}
        with mock.patch.object(workers, "lm_studio") as lms, \
                mock.patch.object(workers, "require_model", return_value="m"), \
                mock.patch.object(workers.hardware, "estimate_workers", return_value=estimate), \
                mock.patch.object(workers.pty, "openpty", side_effect=OSError("stop here")):
            with self.assertRaises(HTTPException) as ctx:
                workers.start_worker_session("lms-probe", "light", "m", task="t")
        self.assertEqual(ctx.exception.status_code, 500)
        lms.ensure_model.assert_called_once_with("m")


class ModelList(Base):
    def test_installed_models_can_be_picked(self):
        with FakeLMStudio(installed=[
            config.DEFAULT_LIGHT_MODEL,
            "extra-model",
            {"id": "text-embedding-nomic", "type": "embeddings", "capabilities": []},
            {"id": "embed-without-caps", "type": "embeddings"},
            {"id": "chat-without-caps", "type": "llm"},
            {"id": "no-tool-use", "type": "llm", "capabilities": ["vision"]},
        ]):
            ids = {m["id"] for m in config.load_models()}
            self.assertIn("extra-model", ids)
            self.assertIn("chat-without-caps", ids)
            self.assertNotIn("text-embedding-nomic", ids)
            self.assertNotIn("embed-without-caps", ids)
            self.assertNotIn("no-tool-use", ids)
            models = {m["id"]: m for m in config.load_models()}
            self.assertTrue(models["extra-model"]["installed"])
            self.assertTrue(models[config.DEFAULT_LIGHT_MODEL]["installed"])
            self.assertEqual(config.require_model("extra-model"), "extra-model")
            for call in (lambda: asyncio.run(orchestrator.start_run({"model": config.DEFAULT_OVERNIGHT_MODEL})),
                         lambda: workers.start_worker_session("w", "overnight", task="t")):
                with self.assertRaises(HTTPException) as ctx:
                    call()
                self.assertIn(f"lms load {config.DEFAULT_OVERNIGHT_MODEL}", ctx.exception.detail)

    def test_unknown_model_error_names_request_and_available_models(self):
        with FakeLMStudio(installed=[config.DEFAULT_LIGHT_MODEL, "extra-model"]):
            with self.assertRaises(HTTPException) as ctx:
                config.require_model("missing-model-xyz")
        self.assertEqual(ctx.exception.status_code, 400)
        detail = ctx.exception.detail
        self.assertIn("missing-model-xyz", detail)
        self.assertIn("Valid model ids", detail)
        self.assertIn(config.DEFAULT_LIGHT_MODEL, detail)
        self.assertIn("extra-model", detail)
        self.assertIn(config.DEFAULT_OVERNIGHT_MODEL, detail)
        self.assertIn("Installed in LM Studio", detail)

    def test_malformed_models_payload_does_not_break_state(self):
        for payload in (None, [], "nope", {"data": None}, {"data": [None, 3, {"id": 7}]}):
            with FakeLMStudio(models_payload=payload):
                models = {m["id"]: m for m in config.load_models()}
                self.assertIn(config.DEFAULT_LIGHT_MODEL, models)
                if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                    self.assertTrue(all(m["installed"] is False for m in models.values()), payload)
                else:
                    self.assertTrue(all(m["installed"] is None for m in models.values()), payload)
                state = server.get_state()
                self.assertTrue(state["models"])

    def test_intake_and_title_send_token_limits(self):
        stub = FakeLMStudio(installed=[config.DEFAULT_LIGHT_MODEL])
        with stub:
            res = asyncio.run(orchestrator.generate_intake_questions({"session_id": "s-1", "prompt": "goal"}))
            self.assertIn("questions", res)
            asyncio.run(sessions.generate_session_title("s-1", "goal", config.DEFAULT_LIGHT_MODEL))
        bodies = [b for p, b in stub.requests if p == "/v1/chat/completions"]
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]["response_format"], {"type": "json_object"})
        self.assertEqual(bodies[0]["max_tokens"], 1024)
        self.assertEqual(bodies[1]["max_tokens"], 128)

    def test_lm_studio_down_is_not_reported_as_missing(self):
        with mock.patch("config.httpx.get", side_effect=httpx.ConnectError("down")) as get:
            config._INSTALLED_CACHE = (0.0, "", None)
            state = server.get_state()
            server.get_state()
        self.assertEqual(get.call_count, 1)
        self.assertEqual({m["installed"] for m in state["models"]}, {None})
        self.assertEqual(set(state["default_models"].values()) - {m["id"] for m in state["models"]}, set())


class SpawnQueue(Base):
    ESTIMATE = {
        "mode": "light", "budget_pct": 40.0, "max_workers": 1, "parallel_slots": 4,
        "gpu_util_pct": 0.0, "ram_free_pct": 60.0,
        "limits": {"gpu": 1, "ram": 19, "cpu": 4, "env": None},
        "limiting_factor": "parallel_slots",
        "limiting_detail": "40% of 4 parallel slots = 1",
    }

    def setUp(self):
        super().setUp()
        self.calls = []

        def make(worker, mode, model, proc, fd, task="", session_id="", role="general", parent="orchestrator", **kw):
            self.calls.append({"name": worker, "mode": mode, "model": model, "task": task,
                               "session_id": session_id, "role": role, "parent": parent, **kw})
            s = types.SimpleNamespace(name=worker, status="running", session_id=session_id, mode=mode,
                                      model=model, task=task, role=role, parent=parent, exit_code=None)
            s.to_dict = lambda: {"name": worker, "status": s.status, "session_id": session_id,
                                 "mode": mode, "model": model, "task": task, "role": role, "parent": parent}
            return s

        self.pty = mock.Mock(side_effect=lambda: (os.open(os.devnull, os.O_RDONLY), os.open(os.devnull, os.O_RDWR)))
        self.popen = mock.Mock(return_value=types.SimpleNamespace(pid=12345))
        self.enterContext(mock.patch.object(workers, "require_model", return_value="m"))
        self.enterContext(mock.patch.object(workers.lm_studio, "ensure_model", return_value=None))
        self.enterContext(mock.patch.object(hardware, "estimate_workers", return_value=self.ESTIMATE))
        self.enterContext(mock.patch.object(workers.pty, "openpty", self.pty))
        self.enterContext(mock.patch.object(workers, "subprocess", types.SimpleNamespace(Popen=self.popen)))
        self.enterContext(mock.patch.object(workers, "WorkerSession", side_effect=make))

    def spawn(self, name, *, mode="light", model="m", task="t", sid="s-1", role="general", parent="orchestrator", output_files=None):
        kwargs = {"output_files": output_files} if output_files else {}
        res = workers.start_worker_session(name, mode, model, task, session_id=sid, role=role, parent=parent, **kwargs)
        return res

    def test_at_cap_spawn_queues_visible_then_drains_in_order(self):
        busy = fake_worker("busy", "s-1", status="running")
        res1 = self.spawn("q1", task="first", role="scout", output_files=["files/a.md"])
        self.assertEqual((res1["status"], res1["name"], res1["queue_position"]), ("queued", "q1", 1))
        self.assertEqual(res1["session"]["status"], "queued")
        self.assertEqual(res1["session"]["output_files"], ["files/a.md"])
        self.assertEqual(res1["session"]["task"], "first")
        self.pty.assert_not_called()
        self.popen.assert_not_called()
        # starting placeholders also hold a slot
        workers.SESSIONS["starting"] = None
        res2 = self.spawn("q2", mode="overnight", task="second", role="analyst")
        self.assertEqual((res2["status"], res2["queue_position"]), ("queued", 2))
        self.pty.assert_not_called()
        del workers.SESSIONS["starting"]
        listed = {w["name"]: w for w in workers.list_workers()}
        self.assertEqual(listed["q1"]["session"]["status"], "queued")
        self.assertEqual(listed["q2"]["session"]["status"], "queued")
        self.assertEqual(listed["q1"]["role"], "scout")
        briefs = {b["name"]: b for b in workers.worker_briefs("s-1")}
        self.assertEqual((briefs["q1"]["status"], briefs["q2"]["status"]), ("queued", "queued"))

        # finish the busy worker; queue drains one at a time, FIFO
        busy.status = "exited"
        workers.drain_queue()
        self.assertEqual(workers.SESSIONS["q1"].status, "running")
        self.assertEqual(workers.SESSIONS["q2"].status, "queued")
        self.assertEqual([c["name"] for c in self.calls], ["q1"])
        self.assertEqual(self.calls[0]["task"], "first")
        self.assertEqual(self.calls[0]["role"], "scout")
        self.assertEqual(self.calls[0]["output_files"], ["files/a.md"])
        self.assertEqual(self.pty.call_count, 1)

        workers.SESSIONS["q1"].status = "exited"
        workers.drain_queue()
        self.assertEqual(workers.SESSIONS["q2"].status, "running")
        self.assertEqual([c["name"] for c in self.calls], ["q1", "q2"])
        self.assertEqual(len(workers.SPAWN_QUEUE), 0)

    def test_stop_worker_cancels_queued_entry(self):
        fake_worker("busy", "s-1", status="running")
        res = self.spawn("q1")
        self.assertEqual(res["status"], "queued")
        self.assertTrue(workers.stop_worker("q1", "s-1"))
        self.assertNotIn("q1", workers.SESSIONS)
        self.assertEqual(len(workers.SPAWN_QUEUE), 0)
        self.assertFalse(workers.stop_worker("q1", "s-1"))
        workers.SESSIONS["busy"].status = "exited"
        workers.drain_queue()
        self.assertEqual(self.calls, [])

    def test_drain_drops_queued_child_when_requester_disappears(self):
        add_worker("planner-1")
        busy = fake_worker("busy", "s-1", status="running")
        planner = fake_worker("planner-1", "s-1", status="running")
        planner.role = "planner"
        sessions.record_session_worker("s-1", "planner-1", {"role": "planner", "parent": "orchestrator"})
        res = self.spawn("q-child", role="scout", parent="planner-1")
        self.assertEqual(res["status"], "queued")
        planner.status = "exited"
        busy.status = "exited"
        workers.drain_queue()
        self.assertNotIn("q-child", workers.SESSIONS)
        self.assertEqual(len(workers.SPAWN_QUEUE), 0)
        self.assertEqual(self.calls, [])
        failed = [c for c in sessions.read_session("s-1")["completed_workers"] if c["name"] == "q-child"]
        self.assertTrue(failed)
        self.assertEqual(failed[-1]["status"], "failed")

    def test_wait_for_workers_drains_queue_and_state_reports_holders(self):
        busy = fake_worker("busy", "s-1", status="running")
        res = self.spawn("q1")
        self.assertEqual(res["status"], "queued")
        with mock.patch.object(hardware, "probe_hardware", return_value=HardwareBudget.HW), \
             mock.patch.object(server, "load_models", return_value=[]):
            state = server.get_state("s-1")
        est = state["worker_estimates"]["light"]
        self.assertEqual(est["running_workers"], 1)
        self.assertEqual(est["queued_workers"], 1)
        self.assertEqual(est["active_workers"], ["busy"])
        self.assertEqual(est["queued_worker_names"], ["q1"])
        self.assertEqual(est["limiting_factor"], "parallel_slots")
        self.assertIn("q1", [w["name"] for w in state["workers"] if w["session"]["status"] == "queued"])

        def free_busy():
            time.sleep(0.2)
            busy.status = "exited"
            workers.drain_queue()
        threading.Thread(target=free_busy, daemon=True).start()
        waited = orchestrator._execute_tool("wait_for_workers", {"timeout_sec": 5}, "s-1", "light")
        self.assertEqual(waited["status"], "updated")
        self.assertEqual(workers.SESSIONS["q1"].status, "running")
        self.assertEqual([c["name"] for c in self.calls], ["q1"])
        self.assertEqual(len(workers.SPAWN_QUEUE), 0)

    def test_spawn_status_line_reports_queued(self):
        res = {"name": "q1", "status": "queued", "message": "queued behind busy"}
        line = orchestrator._status_line("spawn_worker", {"name": "q1", "mode": "light"}, res, "light")
        self.assertIn("Queued", line)
        self.assertIn("q1", line)


class HardwareBudget(Base):
    HW = {
        "gpu_util_pct": 0,
        "gpu_memory_used_bytes": 0,
        "ram_total_bytes": 24 * 1024**3,
        "ram_free_pct": 60.0,
        "cpu_cores": 10,
        "loaded_models": [{
            "id": config.DEFAULT_LIGHT_MODEL, "parallel": 4, "context_length": 8192,
            "size_bytes": 6 * 1024**3, "status": "idle",
        }],
    }

    def hw(self, **overrides):
        return {**self.HW, **overrides}

    def test_parse_gpu_stats(self):
        text = '  |   "PerformanceStatistics" = {"In use system memory (driver)"=0,"Alloc system memory"=13340672000,"Tiler Utilization %"=10,"Renderer Utilization %"=52,"In use system memory"=582156288,"Device Utilization %"=64}\n'
        self.assertEqual(hardware.parse_gpu_stats(text), {
            "gpu_util_pct": 64, "renderer_util_pct": 52,
            "gpu_memory_used_bytes": 582156288, "gpu_memory_alloc_bytes": 13340672000,
        })
        self.assertEqual(hardware.parse_gpu_stats("no stats here"), {
            "gpu_util_pct": None, "renderer_util_pct": None,
            "gpu_memory_used_bytes": None, "gpu_memory_alloc_bytes": None,
        })

    def test_parse_memory_free_pct(self):
        self.assertEqual(hardware.parse_memory_free_pct("System-wide memory free percentage: 60%"), 60.0)
        self.assertIsNone(hardware.parse_memory_free_pct("nope"))

    def test_parse_lms_ps(self):
        text = '[{"modelKey":"m","parallel":4,"contextLength":8192,"sizeBytes":123,"status":"idle"}]'
        self.assertEqual(hardware.parse_lms_ps(text), [
            {"id": "m", "parallel": 4, "context_length": 8192, "size_bytes": 123, "status": "idle"},
        ])
        self.assertEqual(hardware.parse_lms_ps("not json"), [])
        self.assertEqual(hardware.parse_lms_ps('[null, 3, {"parallel": 4}]'), [])
        for bad in ("NaN", "Infinity", "1e400"):
            parsed = hardware.parse_lms_ps(f'[{{"modelKey":"m","parallel":{bad}}}]')
            self.assertEqual(parsed[0]["parallel"], None, bad)

    def test_mode_budget_defaults_and_clamping(self):
        self.assertEqual(config.MODE_BUDGET_PCT, {"light": 40.0, "overnight": 85.0})
        for name in ("FACTORY_LIGHT_BUDGET", "FACTORY_OVERNIGHT_BUDGET"):
            with mock.patch.dict(os.environ, {name: "55"}):
                self.assertEqual(config._budget_pct(name, 40), 55.0)
        with mock.patch.dict(os.environ, {"FACTORY_TEST_BUDGET": "1"}):
            self.assertEqual(config._budget_pct("FACTORY_TEST_BUDGET", 40), 5.0)
        with mock.patch.dict(os.environ, {"FACTORY_TEST_BUDGET": "200"}):
            self.assertEqual(config._budget_pct("FACTORY_TEST_BUDGET", 40), 100.0)
        with mock.patch.dict(os.environ, {"FACTORY_TEST_BUDGET": "abc"}):
            self.assertEqual(config._budget_pct("FACTORY_TEST_BUDGET", 40), 40.0)
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("FACTORY_TEST_BUDGET", None)
            self.assertEqual(config._budget_pct("FACTORY_TEST_BUDGET", 40), 40.0)

    def test_estimate_light_and_overnight(self):
        light = hardware.estimate_workers("light", self.hw())
        overnight = hardware.estimate_workers("overnight", self.hw())
        self.assertEqual((light["max_workers"], overnight["max_workers"]), (1, 3))
        self.assertEqual((light["budget_pct"], light["parallel_slots"], light["context_tokens"]), (40.0, 4, 8192))
        self.assertEqual(light["limits"], {"gpu": 1, "ram": 19, "cpu": 4, "env": None})
        self.assertEqual(overnight["limits"]["gpu"], 3)

    def test_estimate_scales_with_parallel_slots(self):
        loaded = [{**self.HW["loaded_models"][0], "parallel": 8}]
        self.assertEqual(hardware.estimate_workers("light", self.hw(loaded_models=loaded))["max_workers"], 3)
        self.assertEqual(hardware.estimate_workers("overnight", self.hw(loaded_models=loaded))["max_workers"], 6)

    def test_estimate_gpu_load_reduces_budget_but_keeps_one_slot(self):
        self.assertEqual(hardware.estimate_workers("light", self.hw(gpu_util_pct=60))["max_workers"], 1)
        self.assertEqual(hardware.estimate_workers("overnight", self.hw(gpu_util_pct=60))["max_workers"], 1)
        self.assertEqual(hardware.estimate_workers("light", self.hw(gpu_util_pct=None))["max_workers"], 1)

    def test_estimate_active_inference_gpu_99_does_not_zero_light_budget(self):
        # Regression for #98: orchestrator generation drives GPU to 99%, RAM 42% free.
        estimate = hardware.estimate_workers("light", self.hw(gpu_util_pct=99, ram_free_pct=42.0))
        self.assertGreaterEqual(estimate["max_workers"], 1)
        self.assertGreaterEqual(estimate["limits"]["gpu"], 1)
        # Genuinely RAM-starved configs still yield 0 even with the GPU floor.
        self.assertEqual(hardware.estimate_workers("light", self.hw(gpu_util_pct=99, ram_free_pct=2.0))["max_workers"], 0)

    def test_estimate_normal_baseline_gpu_still_allows_light(self):
        self.assertEqual(hardware.estimate_workers("light", self.hw(gpu_util_pct=25))["max_workers"], 1)
        self.assertEqual(hardware.estimate_workers("light", self.hw(gpu_util_pct=35))["max_workers"], 1)
        self.assertEqual(hardware.estimate_workers("overnight", self.hw(gpu_util_pct=35))["max_workers"], 2)
        loaded8 = [{**self.HW["loaded_models"][0], "parallel": 8}]
        self.assertEqual(hardware.estimate_workers("light", self.hw(gpu_util_pct=35, loaded_models=loaded8))["max_workers"], 2)
        self.assertEqual(hardware.estimate_workers("overnight", self.hw(gpu_util_pct=35, loaded_models=loaded8))["max_workers"], 5)

    def test_estimate_ram_cpu_and_fallback(self):
        self.assertEqual(hardware.estimate_workers("light", self.hw(ram_free_pct=2.0))["max_workers"], 0)
        self.assertEqual(hardware.estimate_workers("overnight", self.hw(ram_free_pct=2.0))["max_workers"], 0)
        loaded = [{**self.HW["loaded_models"][0], "parallel": 10}]
        self.assertEqual(hardware.estimate_workers("light", self.hw(cpu_cores=3, loaded_models=loaded))["max_workers"], 1)
        self.assertEqual(hardware.estimate_workers("overnight", self.hw(cpu_cores=3, loaded_models=loaded))["max_workers"], 2)
        self.assertEqual(hardware.estimate_workers("light", {})["max_workers"], 1)
        self.assertEqual(hardware.estimate_workers("overnight", {})["max_workers"], 3)
        with self.assertRaises(ValueError):
            hardware.estimate_workers("turbo", self.hw())

    def test_estimate_env_cap(self):
        old = config.MAX_CONCURRENT_WORKERS
        self.addCleanup(setattr, config, "MAX_CONCURRENT_WORKERS", old)
        config.MAX_CONCURRENT_WORKERS = 1
        result = hardware.estimate_workers("overnight", self.hw())
        self.assertEqual((result["max_workers"], result["limits"]["env"]), (1, 1))
        self.assertEqual(result["limiting_factor"], "env")
        self.assertIn("FACTORY_MAX_WORKERS", result["limiting_detail"])

    def test_estimate_exposes_limiting_factor_and_computed_numbers(self):
        light = hardware.estimate_workers("light", self.hw())
        self.assertEqual(light["limiting_factor"], "parallel_slots")
        self.assertIn("parallel_slots", light["limiting_factors"])
        self.assertIn("40%", light["limiting_detail"])
        self.assertIn("4", light["limiting_detail"])
        self.assertIn("= 1", light["limiting_detail"])
        ram = hardware.estimate_workers("light", self.hw(ram_free_pct=2.0))
        self.assertEqual(ram["max_workers"], 0)
        self.assertEqual(ram["limiting_factor"], "ram")
        self.assertIn("2%", ram["limiting_detail"])
        self.assertIn("GiB", ram["limiting_detail"])
        loaded10 = [{**self.HW["loaded_models"][0], "parallel": 10}]
        cpu = hardware.estimate_workers("light", self.hw(cpu_cores=3, loaded_models=loaded10))
        self.assertEqual(cpu["limiting_factor"], "cpu")
        self.assertIn("3 cores", cpu["limiting_detail"])
        gpu = hardware.estimate_workers("light", self.hw(gpu_util_pct=65))
        self.assertEqual(gpu["limiting_factor"], "gpu")
        self.assertIn("65%", gpu["limiting_detail"])
        self.assertIn("baseline", gpu["limiting_detail"])
        self.assertIn("1-slot", gpu["limiting_detail"])
        # #98 floor stays intact: high GPU from the orchestrator still allows one light worker.
        busy = hardware.estimate_workers("light", self.hw(gpu_util_pct=99, ram_free_pct=42.0))
        self.assertGreaterEqual(busy["max_workers"], 1)
        self.assertEqual(busy["limiting_factor"], "gpu")

    def test_probe_hardware_parses_and_caches(self):
        old_cache = hardware._PROBE_CACHE
        self.addCleanup(setattr, hardware, "_PROBE_CACHE", old_cache)
        hardware._PROBE_CACHE = (0.0, None)
        ioreg = '  |   "PerformanceStatistics" = {"In use system memory"=582156288,"Alloc system memory"=13340672000,"Device Utilization %"=64,"Renderer Utilization %"=52}\n'
        lms = '[{"modelKey":"m","parallel":4,"contextLength":8192,"sizeBytes":123,"status":"idle"}]'
        def fake_run(cmd, timeout=3.0):
            return {"ioreg": ioreg, "sysctl": str(24 * 1024**3), "memory_pressure": "System-wide memory free percentage: 60%", "lms": lms}.get(cmd[0] if cmd[0] != "/usr/local/bin/lms" else "lms")
        with mock.patch.object(hardware, "_run", side_effect=fake_run) as run, mock.patch.object(hardware, "_lms_bin", return_value="/usr/local/bin/lms"):
            snap = hardware.probe_hardware()
            self.assertEqual(snap["gpu_util_pct"], 64)
            self.assertEqual(snap["ram_total_bytes"], 24 * 1024**3)
            self.assertEqual(snap["ram_free_pct"], 60.0)
            self.assertEqual(snap["loaded_models"][0]["parallel"], 4)
            self.assertEqual(snap["cpu_cores"], os.cpu_count())
            calls = run.call_count
            hardware.probe_hardware()
            self.assertEqual(run.call_count, calls)
            hardware.probe_hardware(force=True)
            self.assertGreater(run.call_count, calls)


class LongChats(Base):
    def fit(self, *contents):
        out = orchestrator.fit_history([{"role": "user", "content": c} for c in contents])
        self.assertLessEqual(len(out), config.MAX_CHAT_MESSAGES)
        self.assertLessEqual(sum(len(m["content"].encode()) for m in out), config.MAX_CHAT_BYTES)
        return [m["content"] for m in out]

    def test_first_and_newest_messages_are_kept(self):
        many = [str(i) for i in range(250)]
        self.assertEqual(self.fit(*many), ["0", *many[-99:]])
        big = ["goal", *(f"{i}" + "\u00e9" * 15000 for i in range(10)), "newest"]
        kept = self.fit(*big)
        self.assertEqual(kept, ["goal", *big[-4 - 1:]])
        self.assertEqual(self.fit("a", "b"), ["a", "b"])

    def test_huge_messages(self):
        self.assertEqual(self.fit("\u00e9" * 65535, "middle", "newest")[1:], ["newest"])
        with self.assertRaises(HTTPException) as ctx:
            self.fit("goal", "x" * (config.MAX_CHAT_BYTES + 1))
        self.assertEqual(ctx.exception.status_code, 413)

    def test_request_size_is_capped(self):
        async def stream():
            for _ in range(20):
                yield b" " * 1024 * 1024

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(config.read_json_object(types.SimpleNamespace(stream=stream)))
        self.assertEqual(ctx.exception.status_code, 413)


class RunBase(Base, unittest.IsolatedAsyncioTestCase):
    """Helpers for running the Orchestrator loop against a stub LM Studio."""

    def setUp(self):
        super().setUp()
        self.stub = self.enterContext(FakeLMStudio(installed=[config.DEFAULT_MODEL]))
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        self.enterContext(mock.patch.object(orchestrator, "sync_private_vault"))

    def blocked(self, text):
        """A chat reply that arrives only once the test opens the gate."""
        def chat():
            self.gate.wait(10)
            return [{"message": {"content": text}}, {"done": True}]
        return chat

    async def start(self, text="goal", sid="s-1"):
        messages = [{"role": "user", "content": text}]
        return await orchestrator.start_run({"session_id": sid, "messages": messages})

    async def events(self, response, until=None):
        out = []
        async for line in response.body_iterator:
            out.append(json.loads(line))
            if until and until(out[-1]):
                break
        return out

    async def finish(self, run):
        self.assertTrue(await asyncio.to_thread(run.finished.wait, 10))

    def saved(self, sid="s-1"):
        return json.loads(read(f"sessions/{sid}/session.json"))

    def tool(self, name, **args):
        return [{"message": {"content": f"using {name}. ", "tool_calls": [{"function": {"name": name, "arguments": args}}]}}, {"done": True}]


class Runs(RunBase):
    async def test_unread_response_does_not_hold_the_slot(self):
        await self.start()
        await self.finish(workers.ACTIVE_RUN)
        self.assertEqual((await self.events(await self.start("again")))[-1], {"done": True, "done_reason": "stop"})

    async def test_system_prompt_includes_hardware_budget(self):
        with mock.patch.object(hardware, "probe_hardware", return_value=HardwareBudget.HW):
            await self.events(await self.start())
        system = self.stub.requests[0][1]["messages"][0]["content"]
        self.assertIn("HARDWARE BUDGET", system)
        self.assertIn("light", system.lower())
        self.assertIn("40%", system)
        self.assertIn("1 concurrent", system)

    async def test_start_run_ensures_lm_studio_model_first(self):
        with mock.patch.object(lm_studio, "ensure_model", return_value={"enabled": False}) as ensure:
            await self.events(await self.start())
        ensure.assert_called_once_with(config.DEFAULT_MODEL)

    async def test_start_run_uses_and_reports_the_reused_loaded_model(self):
        ensured = {"enabled": True, "model": "other-loaded", "requested_model": config.DEFAULT_MODEL,
                   "reused_loaded_model": True}
        with mock.patch.object(lm_studio, "ensure_model", return_value=ensured), \
                mock.patch.object(orchestrator, "require_model", side_effect=lambda m: m):
            events = await self.events(await self.start())
        self.assertEqual(self.stub.requests[0][1]["model"], "other-loaded")
        self.assertTrue(any(
            "reusing already-loaded model 'other-loaded'" in e.get("status_update", "")
            for e in events
        ))

    async def test_propose_plan_waits_for_approval_then_continues(self):
        step = {"name": "scout-1", "role": "scout", "task": "map the market"}
        self.stub.chats = [self.tool("propose_plan", steps=[step]), [{"message": {"content": "Plan done."}}, {"done": True}]]
        response = await self.start()

        async def approver():
            for _ in range(200):
                if orchestrator.PENDING_PLANS:
                    break
                await asyncio.sleep(0.02)
            edited = [{"name": "scout-1", "role": "scout", "task": "map the edited market"}]
            orchestrator.resolve_plan("s-1", "approve", edited)

        task = asyncio.create_task(approver())
        events = await self.events(response)
        await task
        tool_results = [e["tool_result"]["result"] for e in events if "tool_result" in e]
        self.assertTrue(tool_results and tool_results[0]["approved"])
        self.assertEqual(tool_results[0]["plan"]["steps"][0]["task"], "map the edited market")
        self.assertEqual(events[-1], {"done": True, "done_reason": "stop"})
        self.assertEqual(sessions.read_plan("s-1")["status"], "approved")

    async def test_cancelling_run_with_pending_plan_releases_waiter(self):
        step = {"name": "scout-1", "role": "scout", "task": "map the market"}
        self.stub.chats = [self.tool("propose_plan", steps=[step])]
        await self.start()
        run = workers.ACTIVE_RUN
        for _ in range(200):
            if orchestrator.PENDING_PLANS:
                break
            await asyncio.sleep(0.02)
        self.assertIn("s-1", orchestrator.PENDING_PLANS)
        t0 = time.monotonic()
        run.stopping.set()  # what server shutdown now does before cancelling
        run.task.cancel()
        await asyncio.wait([run.task], timeout=3)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertEqual(orchestrator.PENDING_PLANS, {})
        self.assertEqual(sessions.read_plan("s-1")["status"], "expired")

    async def test_context_limit_400_is_not_retried(self):
        self.stub.chats = [(400, "request (10010 tokens) exceeds the available context size (8192 tokens), try increasing it")]
        events = await self.events(await self.start())
        self.assertEqual(len(self.stub.requests), 1)
        self.assertFalse(any("hiccup" in (e.get("status_update") or "") for e in events))
        err = events[-1]["error"]
        self.assertIn("context", err.lower())
        self.assertIn("--context-length", err)

    async def test_fragmented_parallel_tool_calls_and_reasoning(self):
        raw = raw_sse(
            {"choices": [{"delta": {"reasoning_content": "plan"}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "type": "function", "function": {"name": "post_board", "arguments": "{\"mess"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_b", "type": "function", "function": {"name": "list_files", "arguments": "{"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "age\": \"hi\"}"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"arguments": "}"}}]}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            "[DONE]",
        )
        self.stub.chats = [raw]
        events = await self.events(await self.start())
        self.assertTrue(any((e.get("message") or {}).get("thinking") == "plan" for e in events))
        calls = [e["tool_call"] for e in events if "tool_call" in e]
        self.assertEqual([(c["name"], c["args"]) for c in calls], [("post_board", {"message": "hi"}), ("list_files", {})])
        self.assertTrue(events[-1]["done"])
        streamed = [b for p, b in self.stub.requests if p == "/v1/chat/completions" and b["stream"]]
        self.assertEqual(len(streamed), 2)
        body = streamed[1]
        self.assertNotIn("options", body)
        self.assertNotIn("keep_alive", body)
        assistant = [m for m in body["messages"] if m["role"] == "assistant"][-1]
        self.assertEqual([tc["function"]["name"] for tc in assistant["tool_calls"]], ["post_board", "list_files"])
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"message": "hi"})
        self.assertEqual(json.loads(assistant["tool_calls"][1]["function"]["arguments"]), {})
        tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call_a", "call_b"])

    async def test_run_continues_after_the_page_leaves(self):
        self.stub.chats = [self.tool("post_board", message="hi"), self.blocked("all done")]
        response = await self.start()
        run = workers.ACTIVE_RUN
        await self.events(response, until=lambda e: "status_update" in e)
        await response.body_iterator.aclose()
        self.assertEqual(run._watchers, set())

        with self.assertRaises(HTTPException) as ctx:
            await self.start(sid="s-2")
        self.assertEqual(ctx.exception.status_code, 409)
        while len(self.saved()["messages"]) < 2:
            await asyncio.sleep(0.02)
        self.assertTrue(self.saved()["running"])
        self.assertEqual(self.saved()["messages"][1]["content"], "using post_board. ")

        attached = await orchestrator.attach_run("s-1")
        self.gate.set()
        events = await self.events(attached)
        self.assertEqual(events[0]["history"], [{"role": "user", "content": "goal"}])
        self.assertEqual(events[1]["tool_call"]["name"], "post_board")
        self.assertIn({"status_update": "Posted a progress update to the Board."}, events)
        self.assertEqual("".join((e.get("message") or {}).get("content", "") for e in events), "using post_board. all done")
        self.assertTrue(events[-1]["done"])
        self.assertFalse(self.saved()["running"])
        self.assertEqual(self.saved()["messages"][1]["content"], "using post_board. all done")
        self.assertIsNone(workers.ACTIVE_RUN)

        done = (await self.events(await orchestrator.attach_run("s-1")))[0]
        self.assertEqual((done["active"], done["interrupted"], len(done["history"])), (False, False, 2))

    async def test_stop_all_ends_the_run_and_its_workers(self):
        self.stub.chats = [self.tool("wait_for_workers", timeout_sec=60)]
        w = fake_worker("busy", "s-1", status="running")
        response = await self.start()
        await self.events(response, until=lambda e: "tool_call" in e)
        t0 = time.monotonic()
        res = await asyncio.to_thread(workers.stop_all_for_session, "s-1")
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual((res["stopped_workers"], w.status), (["busy"], "exited"))
        self.assertIsNone(workers.ACTIVE_RUN)
        self.assertEqual(self.saved()["messages"][-1]["updates"][-1], "Stopped.")
        self.assertFalse(self.saved()["running"])

    async def test_stop_all_interrupts_a_silent_model(self):
        self.stub.chats = [self.blocked("late")]
        response = await self.start()
        while not self.stub.requests:
            await asyncio.sleep(0.02)
        await asyncio.to_thread(workers.stop_all_for_session, "s-1")
        self.assertEqual((await self.events(response))[-1]["done_reason"], "stopped")

    async def test_time_limit_saves_syncs_and_says_so(self):
        self.stub.chats = [self.tool("post_board", message="hi"), self.blocked("late")]
        w = fake_worker("busy", "s-1", status="running")
        with mock.patch.object(orchestrator, "MAX_RUN_SECONDS", 0.5):
            events = await self.events(await self.start())
        self.assertEqual(events[-1]["done_reason"], "time_limit")
        self.assertIn("limit", events[-2]["status_update"])
        self.assertIn("and synced", events[-2]["status_update"])
        self.assertEqual(w.status, "exited")
        self.assertIn(events[-2]["status_update"], self.saved()["messages"][-1]["updates"])
        orchestrator.sync_private_vault.assert_called()

    async def test_shutdown_marks_the_run_as_interrupted(self):
        self.stub.chats = [self.blocked("late")]
        await self.start()
        run = workers.ACTIVE_RUN
        await asyncio.sleep(0.1)
        run.task.cancel()
        await self.finish(run)
        self.assertTrue((await self.events(await orchestrator.attach_run("s-1")))[0]["interrupted"])

    async def test_a_page_cannot_overwrite_a_running_chat(self):
        self.stub.chats = [self.blocked("done")]
        await self.start()
        run = workers.ACTIVE_RUN
        await asyncio.sleep(0.1)
        body = {"id": "s-1", "title": "New title", "messages": []}
        with mock.patch.object(server, "read_json_object", mock.AsyncMock(return_value=body)):
            await server.save_session_api(None)
        self.assertEqual(len(self.saved()["messages"]), 1)
        self.gate.set()
        await self.finish(run)
        self.assertEqual((self.saved()["title"], len(self.saved()["messages"])), ("New title", 2))

    async def test_a_page_that_stops_reading_is_dropped(self):
        self.stub.chats = [[*[{"message": {"content": "x"}}] * 6000, {"done": True}]]
        response = await self.start()
        run = workers.ACTIVE_RUN
        await anext(response.body_iterator)
        await self.finish(run)
        self.assertNotIn("done", (await self.events(response))[-1])
        self.assertEqual(len(self.saved()["messages"][1]["content"]), 6000)


class LongRuns(RunBase):
    def limit(self, text="partial "):
        return [{"message": {"content": text}}, {"done": True, "done_reason": "length"}]

    def prompts(self):
        return [b["messages"] for p, b in self.stub.requests if p == "/v1/chat/completions" and b["stream"]]

    async def test_many_token_limits_do_not_end_a_run_that_makes_progress(self):
        self.stub.chats = [*[self.limit()] * 5, self.tool("post_board", message="wave 1"), *[self.limit()] * 8]
        events = await self.events(await self.start())
        self.assertEqual(len(self.prompts()), 15)
        self.assertEqual(events[-1], {"done": True, "done_reason": "stop"})

    async def test_endless_token_limits_end_the_run(self):
        self.stub.chats = [self.limit(), self.tool("no_such_tool")] * 50
        events = await self.events(await self.start())
        self.assertEqual(events[-1]["done_reason"], "length")
        self.assertIn("without completing a step", events[-2]["status_update"])
        self.assertLess(len(self.prompts()), 25)

    async def test_full_context_is_summarized_and_keeps_the_goal(self):
        write("sessions/s-1/files/big.txt", "x" * 30000)
        self.stub.chats = [self.tool("read_file", path="big.txt")] * 12
        messages = [{"role": "user", "content": "THE GOAL"}, {"role": "assistant", "content": "earlier"}, {"role": "user", "content": "THE REQUEST"}]
        await self.events(await orchestrator.start_run({"session_id": "s-1", "messages": messages}))
        self.assertEqual(len(self.prompts()), 13)
        for prompt in self.prompts():
            self.assertLess(orchestrator._chars(prompt), orchestrator.COMPACT_AT_CHARS)
            self.assertEqual([prompt[1]["content"], sum(m["content"] == "THE REQUEST" for m in prompt)], ["THE GOAL", 1])
            for i, m in enumerate(prompt):
                if m["role"] == "tool":
                    self.assertIn(prompt[i - 1]["role"], ("assistant", "tool"))
        self.assertIn("a summary", json.dumps(self.prompts()[-1]))
        summaries = [b for p, b in self.stub.requests if p == "/v1/chat/completions" and not b["stream"]]
        self.assertIn("big.txt", json.dumps(summaries))

    async def test_failed_summary_and_huge_messages_still_shrink(self):
        convo = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal " + "g" * 90000},
                 {"role": "assistant", "content": "old"}, {"role": "user", "content": "request"},
                 {"role": "assistant", "content": "z" * 90000}]
        with mock.patch.object(orchestrator, "summarize", side_effect=httpx.ConnectError("down")):
            await orchestrator._compact_context(convo, convo[3], "m")
        self.assertLess(orchestrator._chars(convo), orchestrator.COMPACT_AT_CHARS)
        self.assertTrue(convo[1]["content"].startswith("goal"))
        self.assertIn("No summary", convo[2]["content"])

    async def test_compaction_fits_with_attached_file_and_long_goal(self):
        convo = [
            {"role": "system", "content": "sys\nAttached session file (big.txt):\n\n" + "x" * 32000},
            {"role": "user", "content": "goal " + "g" * 20000},
            *[{"role": "assistant", "content": f"step {i} " + "z" * 10000} for i in range(3)],
            {"role": "user", "content": "request " + "r" * 20000},
        ]
        with mock.patch.object(orchestrator, "summarize", return_value="a summary"):
            await orchestrator._compact_context(convo, convo[-1], "m")
        self.assertLessEqual(orchestrator._chars(convo), orchestrator.COMPACT_AT_CHARS)
        self.assertIn("a summary", json.dumps(convo))

    async def test_compaction_without_older_history_still_shrinks_below_watermark(self):
        convo = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "THE GOAL"},
            {"role": "assistant", "content": "reading", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "z" * 30000},
            {"role": "user", "content": "THE REQUEST"},
        ]
        with mock.patch.object(orchestrator, "summarize") as summarize:
            await orchestrator._compact_context(convo, convo[-1], "m")
        summarize.assert_not_called()
        self.assertLess(orchestrator.COMPACT_TO_CHARS, orchestrator.COMPACT_AT_CHARS)
        self.assertLessEqual(orchestrator._chars(convo), orchestrator.COMPACT_TO_CHARS)
        self.assertEqual(convo[1]["content"], "THE GOAL")
        self.assertIn("THE REQUEST", [m["content"] for m in convo])
        convo.append({"role": "tool", "tool_call_id": "c1", "content": "x" * 1000})
        self.assertLess(orchestrator._chars(convo), orchestrator.COMPACT_AT_CHARS)

    async def test_pinned_messages_are_bounded_relative_to_the_target(self):
        convo = [
            {"role": "system", "content": "sys" + "s" * 30000},
            {"role": "user", "content": "THE GOAL " + "g" * 30000},
            {"role": "assistant", "content": "step " + "z" * 30000},
            {"role": "user", "content": "THE REQUEST " + "r" * 30000},
        ]
        with mock.patch.object(orchestrator, "summarize", return_value="a summary"):
            await orchestrator._compact_context(convo, convo[-1], "m")
        self.assertLessEqual(orchestrator._chars(convo), orchestrator.COMPACT_TO_CHARS)
        cap = max(400, orchestrator.COMPACT_TO_CHARS // 4)
        self.assertLessEqual(len(convo[0]["content"]), cap)
        self.assertTrue(convo[1]["content"].startswith("THE GOAL"))
        self.assertLessEqual(len(convo[1]["content"]), cap)
        self.assertTrue(convo[-1]["content"].startswith("THE REQUEST"))

    async def test_compaction_status_does_not_repeat_on_next_small_turn(self):
        write("sessions/s-1/files/big.txt", "x" * 20000)
        self.stub.chats = [
            self.tool("read_file", path="big.txt"),
            self.tool("post_board", message="next"),
            [{"message": {"content": "done"}}, {"done": True}],
        ]
        events = await self.events(await self.start())
        statuses = [e["status_update"] for e in events if "status_update" in e]
        self.assertEqual(sum("nearly full" in status for status in statuses), 1)
        self.assertEqual(events[-1], {"done": True, "done_reason": "stop"})


class StructuredState(RunBase):
    """#110/#115: structured session state survives compaction and rebuilds from disk/git."""

    def seed_session(self):
        sessions.record_session_worker("s-1", "dev", {"role": "creator", "parent": "orchestrator", "model": "m1"})
        sessions.record_completed_worker("s-1", {
            "name": "old", "role": "scout", "parent": "orchestrator", "model": "m2", "mode": "light",
            "status": "merged", "merged_into": "main", "files": ["notes.md"], "summary": "done",
        })
        sessions.record_plan("s-1", {"status": "approved", "steps": [
            {"name": "dev", "role": "creator", "task": "write report.md"},
        ]})
        sessions.save_disk_session({"id": "s-1", "title": "God File", "messages": [
            {"role": "user", "content": "Build the God File report; never delete it."},
        ]})
        add_worker("dev", "sessions/s-1/files/report.md")
        write("sessions/s-1/files/report.md", "real report content")
        write("sessions/s-1/files/sub/nested.md", "nested")
        write("sessions/s-1/board.md", "# Swarm Message Board\n\n- keep report.md\n")

    def snapshot(self):
        return sessions.build_state_snapshot("s-1")

    def test_snapshot_reports_goal_plan_workers_files_and_is_deterministic(self):
        self.seed_session()
        snap = self.snapshot()
        self.assertEqual(snap, self.snapshot())
        self.assertIn("Build the God File report", snap)
        self.assertIn("never delete it", snap)
        self.assertIn("approved", snap)
        self.assertIn("dev", snap)
        self.assertIn("role=creator", snap)
        self.assertIn("model=m1", snap)
        self.assertIn("merged=no", snap)
        self.assertIn("commits=1", snap)
        self.assertIn("work from dev", snap)
        self.assertIn("report.md", snap)
        self.assertIn("old", snap)
        self.assertIn("merged=yes", snap)
        self.assertIn("mode=light", snap)
        self.assertIn("notes.md", snap)
        self.assertIn("files/", snap)
        self.assertIn("sub/", snap)
        self.assertIn("nested.md", snap)
        self.assertIn("dir", snap.lower())
        self.assertIn("keep report.md", snap)
        self.assertLessEqual(len(sessions.build_state_snapshot("s-1", max_chars=300)), 300)

    def test_snapshot_flags_poisoned_files_regular_file(self):
        write("sessions/s-1/session.json", '{"id": "s-1", "messages": [{"role": "user", "content": "GOAL"}]}')
        fdir = os.path.join(WS, "sessions/s-1/files")
        if os.path.isdir(fdir):
            shutil.rmtree(fdir)
        with open(fdir, "w", encoding="utf-8") as f:
            f.write("not a directory")
        snap = self.snapshot()
        self.assertIn("Known problems", snap)
        self.assertIn("sessions/s-1/files", snap)
        self.assertIn("regular file", snap)
        self.assertIn("expected", snap)

    async def test_compaction_pins_structured_state_and_summary_cannot_erase_it(self):
        self.seed_session()
        convo = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "THE GOAL"},
            {"role": "assistant", "content": "old step " + "x" * 6000},
            {"role": "assistant", "content": "old step two " + "y" * 6000},
            {"role": "user", "content": "THE REQUEST"},
        ]
        with mock.patch.object(orchestrator, "summarize", return_value="The God File report.md vanished! No files exist."):
            await orchestrator._compact_context(convo, convo[-1], "m", session_id="s-1")
        snap_msgs = [m for m in convo if str(m.get("content", "")).startswith(sessions.SNAPSHOT_PREFIX)]
        self.assertEqual(len(snap_msgs), 1)
        text = snap_msgs[0]["content"]
        self.assertIn("report.md", text)
        self.assertIn("nested.md", text)
        self.assertIn("dev", text)
        self.assertLessEqual(orchestrator._chars(convo), orchestrator.COMPACT_TO_CHARS)
        # A later compaction replaces the snapshot with fresh state and still keeps just one copy.
        write("sessions/s-1/files/newer.md", "new")
        request = next(m for m in convo if m.get("content") == "THE REQUEST")
        with mock.patch.object(orchestrator, "summarize", return_value="another summary"):
            await orchestrator._compact_context(convo, request, "m", session_id="s-1")
        snap_msgs = [m for m in convo if str(m.get("content", "")).startswith(sessions.SNAPSHOT_PREFIX)]
        self.assertEqual(len(snap_msgs), 1)
        self.assertIn("newer.md", snap_msgs[0]["content"])
        self.assertIn("report.md", snap_msgs[0]["content"])
        self.assertLessEqual(orchestrator._chars(convo), orchestrator.COMPACT_TO_CHARS)

    async def test_compaction_with_poisoned_files_reports_problem_in_pinned_snapshot(self):
        write("sessions/s-1/session.json", '{"id": "s-1", "messages": [{"role": "user", "content": "GOAL"}]}')
        fdir = os.path.join(WS, "sessions/s-1/files")
        if os.path.isdir(fdir):
            shutil.rmtree(fdir)
        with open(fdir, "w", encoding="utf-8") as f:
            f.write("poison")
        convo = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "GOAL"},
            {"role": "assistant", "content": "old " + "x" * 8000},
            {"role": "user", "content": "REQUEST"},
        ]
        with mock.patch.object(orchestrator, "summarize", return_value="no files"):
            await orchestrator._compact_context(convo, convo[-1], "m", session_id="s-1")
        snap = [m for m in convo if str(m.get("content", "")).startswith(sessions.SNAPSHOT_PREFIX)]
        self.assertEqual(len(snap), 1)
        self.assertIn("regular file", snap[0]["content"])
        self.assertIn("sessions/s-1/files", snap[0]["content"])

    async def test_compaction_always_shrinks_even_with_many_tiny_messages(self):
        messages = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"short step {i} " + "x" * 120}
            for i in range(80)
        ]
        convo = [{"role": "system", "content": "sys"}, {"role": "user", "content": "GOAL"}, *messages,
                 {"role": "user", "content": "REQUEST"}]
        self.assertGreater(orchestrator._chars(convo), orchestrator.COMPACT_TO_CHARS)
        with mock.patch.object(orchestrator, "summarize", return_value="s"):
            await orchestrator._compact_context(convo, convo[-1], "m")
        self.assertLessEqual(orchestrator._chars(convo), orchestrator.COMPACT_TO_CHARS)

    async def test_state_survives_compaction_and_next_small_turn_does_not_repeat_status(self):
        write("sessions/s-1/files/god.md", "the god file")
        write("sessions/s-1/files/big.txt", "x" * 20000)
        sessions.record_session_worker("s-1", "dev", {"role": "creator", "model": "m1"})
        self.stub.chats = [
            self.tool("read_file", path="big.txt"),
            self.tool("post_board", message="next"),
            [{"message": {"content": "done"}}, {"done": True}],
        ]
        events = await self.events(await self.start())
        statuses = [e["status_update"] for e in events if "status_update" in e]
        self.assertEqual(sum("nearly full" in status for status in statuses), 1)
        self.assertEqual(events[-1], {"done": True, "done_reason": "stop"})
        prompts = [b["messages"] for p, b in self.stub.requests if p == "/v1/chat/completions" and b["stream"]]
        later = prompts[-1]
        snaps = [m for m in later if str(m.get("content", "")).startswith(sessions.SNAPSHOT_PREFIX)]
        self.assertEqual(len(snaps), 1)
        self.assertIn("god.md", snaps[0]["content"])
        self.assertIn("dev", snaps[0]["content"])
        self.assertEqual(later[1]["content"], "goal")


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(WS, ignore_errors=True)
