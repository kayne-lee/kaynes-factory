#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi>=0.115.0", "uvicorn[standard]>=0.32.0", "httpx>=0.27.0"]
# ///
"""Core logic tests. Uses a throwaway workspace repo and never contacts a real Ollama."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
WS = os.path.realpath(tempfile.mkdtemp(prefix="factory-core-test-"))
os.environ["FACTORY_WORKSPACE"] = WS
os.environ.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@localhost",
                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@localhost")
sys.dont_write_bytecode = True
sys.path[:0] = [os.path.join(ROOT, "ui"), os.path.join(ROOT, "swarm")]

import httpx  # noqa: E402
import config  # noqa: E402
import orchestrator  # noqa: E402
import server  # noqa: E402
import sessions  # noqa: E402
import worker  # noqa: E402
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


def reply(content, status=200):
    """A canned Ollama /api/chat response."""
    return httpx.Response(status, json={"message": {"content": content}}, request=httpx.Request("POST", "http://x"))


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
        self.assertEqual(os.listdir(os.path.join(WS, "sessions/s-1")), ["session.json"])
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
        sessions.compact_board_sync(session_id="s-1")  # Ollama is unreachable
        self.assertEqual(read("sessions/s-1/board.md"), before)

    def test_workers_see_the_newest_notes(self):
        self.long_board()
        self.assertIn("line78. ", worker.run_tool("read_board", {})["board"])


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(WS, ignore_errors=True)
