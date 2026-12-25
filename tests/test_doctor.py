#!/usr/bin/env python3
"""Tests for swarm/doctor.py: session dir and worktree/branch inspection & repair."""

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
DOCTOR = os.path.join(ROOT, "swarm", "doctor.py")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


class DoctorTests(unittest.TestCase):
    def make_ws(self):
        ws = tempfile.mkdtemp(prefix="factory-doctor-test-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", ws]))
        git(ws, "init", "-qb", "main")
        git(ws, "config", "user.name", "t")
        git(ws, "config", "user.email", "t@localhost")
        write(os.path.join(ws, ".gitignore"), ".worktrees/\n")
        # Broken session: files is a regular file.
        write(os.path.join(ws, "sessions/s-broken/session.json"), "{}")
        write(os.path.join(ws, "sessions/s-broken/board.md"), "")
        write(os.path.join(ws, "sessions/s-broken/files"), "recovered autopsy\n")
        # Missing files dir.
        write(os.path.join(ws, "sessions/s-missing/session.json"), "{}")
        write(os.path.join(ws, "sessions/s-missing/board.md"), "")
        # Healthy session with a directory.
        write(os.path.join(ws, "sessions/s-ok/session.json"), "{}")
        write(os.path.join(ws, "sessions/s-ok/board.md"), "")
        write(os.path.join(ws, "sessions/s-ok/files/keep.md"), "ok")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "init")

        # Unmerged worker branch with a real artifact.
        git(ws, "worktree", "add", "-q", ".worktrees/scout", "-b", "worker/scout")
        wt = os.path.join(ws, ".worktrees/scout")
        write(os.path.join(wt, "sessions/s-ok/files/structural.md"), "# structure")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "add structure")
        # Merged dead branch/worktree.
        git(ws, "worktree", "add", "-q", ".worktrees/dead", "-b", "worker/dead")
        wt2 = os.path.join(ws, ".worktrees/dead")
        write(os.path.join(wt2, "sessions/s-ok/files/dead.md"), "dead")
        git(wt2, "add", "-A")
        git(wt2, "commit", "-qm", "dead work")
        git(ws, "merge", "-q", "--no-edit", "worker/dead")
        # Poisoned branch: replaces the files dir with a regular file.
        git(ws, "worktree", "add", "-q", ".worktrees/poison", "-b", "worker/poison", "HEAD~1")
        wt3 = os.path.join(ws, ".worktrees/poison")
        subprocess.run(["git", "rm", "-rq", "sessions/s-ok/files"], cwd=wt3, check=True)
        write(os.path.join(wt3, "sessions/s-ok/files"), "not a dir")
        git(wt3, "add", "-A")
        git(wt3, "commit", "-qm", "poison files path")
        return ws

    def run_doctor(self, ws, *args):
        return subprocess.run(
            [sys.executable, DOCTOR, "--workspace", ws, *args],
            capture_output=True, text=True,
        )

    def test_reports_broken_missing_poisoned_and_unmerged(self):
        ws = self.make_ws()
        r = self.run_doctor(ws)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("s-broken", out)
        self.assertIn("is a file, expected a directory", out)
        self.assertIn("s-missing", out)
        self.assertIn("missing", out)
        self.assertIn("worker/scout", out)
        self.assertIn("structural.md", out)
        self.assertIn("worker/poison", out)
        self.assertIn("regular file", out)
        self.assertIn("worker/dead", out)
        # Dry run must not touch the workspace.
        with open(os.path.join(ws, "sessions/s-broken/files"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "recovered autopsy\n")
        self.assertFalse(os.path.isdir(os.path.join(ws, "sessions/s-broken/files")))
        self.assertFalse(os.path.exists(os.path.join(ws, "sessions/s-missing/files")))

    def test_fix_repairs_session_dirs_and_preserves_content(self):
        ws = self.make_ws()
        r = self.run_doctor(ws, "--fix")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        files = os.path.join(ws, "sessions/s-broken/files")
        self.assertTrue(os.path.isdir(files))
        self.assertTrue(os.path.isfile(os.path.join(files, "recovered.md")))
        with open(os.path.join(files, "recovered.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "recovered autopsy\n")
        self.assertTrue(os.path.isdir(os.path.join(ws, "sessions/s-missing/files")))
        # Existing contents in a healthy session are untouched.
        self.assertTrue(os.path.isfile(os.path.join(ws, "sessions/s-ok/files/keep.md")))

    def test_json_output_is_machine_readable(self):
        ws = self.make_ws()
        r = self.run_doctor(ws, "--json")
        import json
        data = json.loads(r.stdout)
        self.assertIn("sessions", data)
        self.assertIn("branches", data)
        ids = {s["id"]: s for s in data["sessions"]}
        self.assertTrue(ids["s-broken"]["problems"])
        self.assertTrue(ids["s-missing"]["problems"])
        self.assertEqual(ids["s-ok"]["problems"], [])
        branches = {b["name"]: b for b in data["branches"]}
        self.assertFalse(branches["worker/scout"]["merged"])
        self.assertTrue(branches["worker/poison"]["poisoned"])
        self.assertTrue(branches["worker/dead"]["merged"])


if __name__ == "__main__":
    unittest.main()
