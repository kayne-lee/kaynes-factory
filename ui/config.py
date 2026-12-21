"""Shared constants, per-session workspace path helpers, and request utilities for Kayne's Factory."""

import hmac
import json
import os
import re
import subprocess
import threading
from typing import Any

from fastapi import HTTPException, Request

FRAMEWORK_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.realpath(os.environ.get("FACTORY_WORKSPACE") or FRAMEWORK_ROOT)
UI_DIR = os.path.join(FRAMEWORK_ROOT, "ui")

WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
FORBIDDEN_FILE_RE = re.compile(
    r"(^|/)\.env(\.|$)|\.pem$|\.key$|\.p12$|\.p8$|(^|/)id_(rsa|ed25519)",
    re.IGNORECASE,
)

MAX_FILE_BYTES = 512 * 1024
MAX_CHAT_MESSAGES = 100
MAX_CHAT_BYTES = 128 * 1024
MAX_CONCURRENT_WORKERS = int(os.environ.get("FACTORY_MAX_WORKERS", "0") or "0")
BOARD_MAX_LINES = 80
OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_LIGHT_MODEL = "ollama/huihui_ai/qwen3.5-abliterated:9b"
DEFAULT_OVERNIGHT_MODEL = "ollama/huihui_ai/qwen3-coder-abliterated:30b"
DEFAULT_OLLAMA_MODEL = "huihui_ai/qwen3.5-abliterated:9b"


def run_git(*args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", REPO_ROOT, *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def tokens_match(provided: str, expected: str) -> bool:
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


async def read_json_object(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return body


def is_private_vault() -> bool:
    """Return True only when FACTORY_WORKSPACE points at a separate non-public repo."""
    if REPO_ROOT == FRAMEWORK_ROOT:
        return False
    rem = run_git("remote", "get-url", "origin")
    if rem.returncode != 0:
        return False
    url = rem.stdout.strip().lower()
    if "kaynes-factory" in url:
        return False
    return True


def atomic_write(path: str, text: str) -> None:
    """Replace a file in one step so a crash or full disk can't leave it half written."""
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def sessions_root() -> str:
    return os.path.join(REPO_ROOT, "sessions")


def session_dir(session_id: str) -> str:
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    return os.path.join(sessions_root(), session_id)


def session_files_dir(session_id: str) -> str:
    return os.path.join(session_dir(session_id), "files")


def list_session_files(session_id: str) -> list[str]:
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return []
    fdir = session_files_dir(session_id)
    if not os.path.isdir(fdir):
        return []
    fdir_real = os.path.realpath(fdir)
    files: list[str] = []
    for root, dirs, filenames in os.walk(fdir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            full = os.path.join(root, name)
            if os.path.islink(full):
                continue
            real = os.path.realpath(full)
            if not real.startswith(fdir_real + os.sep) or not os.path.isfile(real):
                continue
            files.append(os.path.relpath(full, fdir).replace(os.sep, "/"))
    return files


def safe_session_file_path(session_id: str, rel: str, must_exist: bool = True) -> str:
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise HTTPException(status_code=400, detail="Invalid file path")
    rel = rel.lstrip("/")
    prefix = f"sessions/{session_id}/files/"
    if rel.startswith(prefix):
        rel = rel[len(prefix) :]
    elif rel.startswith("files/"):
        rel = rel[len("files/") :]
    if not rel:
        raise HTTPException(status_code=400, detail="Invalid file path")

    fdir = session_files_dir(session_id)
    fdir_real = os.path.realpath(fdir)
    joined = os.path.join(fdir_real, rel)
    if os.path.islink(joined):
        raise HTTPException(status_code=403, detail="Symlinks are not allowed")
    target_real = os.path.realpath(joined)
    if not target_real.startswith(fdir_real + os.sep):
        raise HTTPException(status_code=403, detail="Path escapes session workspace")
    rel_canonical = os.path.relpath(target_real, fdir_real).replace(os.sep, "/")
    if FORBIDDEN_FILE_RE.search(rel) or FORBIDDEN_FILE_RE.search(rel_canonical):
        raise HTTPException(status_code=403, detail="Forbidden filename")
    if os.path.isdir(target_real):
        raise HTTPException(status_code=400, detail="Path is a directory")
    if must_exist and not os.path.isfile(target_real):
        raise HTTPException(status_code=404, detail="File not found")
    return target_real


def load_models() -> list[dict[str, str]]:
    for base in (REPO_ROOT, FRAMEWORK_ROOT):
        cfg_path = os.path.join(base, "opencode.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                ollama_models = cfg.get("provider", {}).get("ollama", {}).get("models", {})
                return [
                    {"id": f"ollama/{mid}", "ollama_name": mid, "name": meta.get("name", mid)}
                    for mid, meta in ollama_models.items()
                ]
            except Exception:
                continue
    return []
