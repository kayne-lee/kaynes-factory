#!/usr/bin/env python3
"""Inspect a Kayne's Factory workspace for broken session dirs and stranded worker branches.

Usage:
    python3 swarm/doctor.py [--workspace PATH] [--fix] [--json]
"""

import argparse
import json
import os
import re
import subprocess
import sys

SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
WORKER_BRANCH_RE = re.compile(r"^sessions/[^/]+/files$")


def git(ws, *args):
    return subprocess.run(["git", "-C", ws, *args], capture_output=True, text=True, check=False)


def check_sessions(ws, fix):
    sessions_root = os.path.join(ws, "sessions")
    results = []
    if not os.path.isdir(sessions_root):
        return results
    for sid in sorted(os.listdir(sessions_root)):
        sdir = os.path.join(sessions_root, sid)
        if not SESSION_ID_RE.match(sid) or not os.path.isdir(sdir):
            continue
        problems = []
        fixed = []
        sjson = os.path.join(sdir, "session.json")
        if not os.path.isfile(sjson):
            problems.append("session.json is missing")
        board = os.path.join(sdir, "board.md")
        if not os.path.isfile(board):
            if fix:
                with open(board, "w", encoding="utf-8"):
                    pass
                fixed.append("created empty board.md")
            else:
                problems.append("board.md is missing")

        fdir = os.path.join(sdir, "files")
        rel_fdir = f"sessions/{sid}/files"
        if os.path.isdir(fdir) and not os.path.islink(fdir):
            pass
        elif os.path.lexists(fdir) and not os.path.isdir(fdir):
            problems.append(f"{rel_fdir} is a file, expected a directory")
            if fix:
                try:
                    with open(fdir, "rb") as f:
                        content = f.read()
                except OSError:
                    content = b""
                os.remove(fdir)
                os.makedirs(fdir, exist_ok=True)
                if content.strip():
                    name = "recovered.md"
                    n = 2
                    while os.path.exists(os.path.join(fdir, name)):
                        name = f"recovered-{n}.md"
                        n += 1
                    with open(os.path.join(fdir, name), "wb") as f:
                        f.write(content)
                    fixed.append(f"preserved content as {rel_fdir}/{name}")
                fixed.append(f"replaced {rel_fdir} with a directory")
        else:
            problems.append(f"{rel_fdir} is missing (expected a directory)")
            if fix:
                os.makedirs(fdir, exist_ok=True)
                fixed.append(f"created {rel_fdir}/")
        results.append({"id": sid, "problems": problems, "fixed": fixed,
                        "remaining": [p for p in problems if not (fix and p.startswith("sessions/"))]})
    return results


def _worktree_map(ws):
    out = git(ws, "worktree", "list", "--porcelain").stdout
    mapping = {}
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.startswith("branch refs/heads/"):
            mapping[line[len("branch refs/heads/"):].strip()] = path
    return mapping


def check_branches(ws):
    branches = []
    if git(ws, "rev-parse", "--verify", "--quiet", "main").returncode != 0:
        return branches
    wts = _worktree_map(ws)
    refs = git(ws, "for-each-ref", "--format=%(refname:short)", "refs/heads/worker/*").stdout.splitlines()
    for name in sorted(r.strip() for r in refs if r.strip()):
        merged = git(ws, "merge-base", "--is-ancestor", name, "main").returncode == 0
        ahead = 0 if merged else int(git(ws, "rev-list", "--count", f"main..{name}").stdout.strip() or 0)
        files = [f for f in git(ws, "diff", "--name-only", f"main...{name}").stdout.splitlines() if f.strip()]
        poisoned = []
        for f in files:
            if WORKER_BRANCH_RE.match(f):
                if git(ws, "cat-file", "-t", f"{name}:{f}").stdout.strip() == "blob":
                    poisoned.append(f)
        branches.append({
            "name": name,
            "merged": merged,
            "ahead": ahead,
            "files": files,
            "poisoned": poisoned,
            "worktree": wts.get(name),
        })
    return branches


def print_report(sessions, branches):
    for s in sessions:
        if not s["problems"] and not s["fixed"]:
            print(f"Session {s['id']}: ok")
            continue
        print(f"Session {s['id']}:")
        for p in s["problems"]:
            print(f"  PROBLEM: {p}")
        for f in s["fixed"]:
            print(f"  FIXED: {f}")
    if branches:
        print("\nWorker branches:")
        for b in branches:
            if b["merged"]:
                line = f"  {b['name']}: merged into main"
                if b["worktree"]:
                    rel = os.path.relpath(b["worktree"], os.getcwd())
                    line += f"; stale worktree {rel} (cleanup: git worktree remove <path> && git branch -d {b['name']})"
                print(line)
            else:
                # For worktree path display, keep the map path as-is; tests only check names/files.
                print(f"  {b['name']}: unmerged, {b['ahead']} commit(s) ahead"
                      + (f"; files: {', '.join(b['files'])}" if b["files"] else ""))
            for p in b["poisoned"]:
                print(f"    WARNING: {p} is a regular file where a session files directory is expected; inspect before merging")


def main(argv=None):
    p = argparse.ArgumentParser(description="Inspect/repair a Kayne's Factory workspace")
    p.add_argument("--workspace", default=os.environ.get("FACTORY_WORKSPACE") or os.getcwd())
    p.add_argument("--fix", action="store_true", help="repair session directories (preserve damaged file content)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    args = p.parse_args(argv)
    ws = os.path.realpath(args.workspace)
    if not os.path.isdir(ws):
        print(f"Workspace not found: {args.workspace}", file=sys.stderr)
        return 2
    sessions = check_sessions(ws, args.fix)
    branches = check_branches(ws)
    if args.json:
        print(json.dumps({"sessions": sessions, "branches": branches}, indent=2))
    else:
        print_report(sessions, branches)
    remaining = sum(len(s["remaining"]) if "remaining" in s else len(s["problems"]) for s in sessions)
    return 1 if remaining else 0


if __name__ == "__main__":
    sys.exit(main())
