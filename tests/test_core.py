#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi>=0.115.0", "uvicorn[standard]>=0.32.0", "httpx>=0.27.0"]
# ///
"""Core logic tests. Uses a throwaway workspace repo and never contacts a real Ollama."""

import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
WS = os.path.realpath(tempfile.mkdtemp(prefix="factory-core-test-"))
os.environ["FACTORY_WORKSPACE"] = WS
os.environ.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@localhost",
                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@localhost")
sys.dont_write_bytecode = True
sys.path[:0] = [os.path.join(ROOT, "ui"), os.path.join(ROOT, "swarm")]

import config  # noqa: E402
import orchestrator  # noqa: E402
import server  # noqa: E402
import sessions  # noqa: E402
import workers  # noqa: E402
from fastapi import HTTPException  # noqa: E402

for _m in (config, orchestrator, sessions, workers):
    _m.OLLAMA_URL = "http://127.0.0.1:9"  # closed port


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


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(WS, ignore_errors=True)
        os.makedirs(WS)
        git("init", "-qb", "main")
        write(".gitignore", ".worktrees/\n")
        git("add", "-A")
        git("commit", "-qm", "init")
        workers.SESSIONS.clear()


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

    def test_respawning_an_existing_name_is_refused(self):
        add_worker("dup")
        old = types.SimpleNamespace(status="exited")
        workers.SESSIONS["dup"] = old
        with self.assertRaises(HTTPException) as ctx:
            workers.start_worker_session("dup", task="t")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIs(workers.SESSIONS["dup"], old)

    def test_merge_works_when_the_worktree_folder_is_gone(self):
        shutil.rmtree(add_worker("gone"))
        code, _ = workers.merge_worker_branch("gone")
        self.assertEqual(code, 200)
        self.assertFalse(branch_exists("gone"))

    def test_cleanup_works_when_the_worktree_folder_is_gone(self):
        shutil.rmtree(add_worker("gone"))
        script = os.path.join(ROOT, "swarm", "cleanup.sh")
        self.assertEqual(subprocess.run([script, "gone"], capture_output=True).returncode, 0)
        git("branch", "-D", "worker/gone")  # fails if git still thinks the branch is checked out
        self.assertEqual(subprocess.run([script, "gone"], capture_output=True).returncode, 1)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(WS, ignore_errors=True)
