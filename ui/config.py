"""Shared constants, per-session workspace path helpers, and request utilities for Kayne's Factory."""

import hmac
import importlib.util
import json
import os
import re
import subprocess
import threading
import time
from typing import Any

import httpx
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
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_RUN_SECONDS = 8 * 3600
MAX_REPLY_CHARS = 400_000  # shortcut: a longer reply loses its start; save replies in parts if runs ever write this much
MAX_CONCURRENT_WORKERS = int(os.environ.get("FACTORY_MAX_WORKERS", "0") or "0")
BOARD_MAX_LINES = 80

# Workers run this file alone in their sandbox, so shared helpers live there and are loaded from here.
_spec = importlib.util.spec_from_file_location("factory_worker", os.path.join(FRAMEWORK_ROOT, "swarm", "worker.py"))
worker_tools = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker_tools)

OLLAMA_URL = worker_tools.ollama_url(os.environ.get("OLLAMA_HOST", ""))
USED_MODELS: set[str] = set()  # Ollama names this server has loaded, so it never unloads another app's model
DEFAULT_LIGHT_MODEL = "ollama/huihui_ai/qwen3.5-abliterated:9b"
DEFAULT_OVERNIGHT_MODEL = "ollama/huihui_ai/qwen3-coder-abliterated:30b"
DEFAULT_MODELS = {"light": DEFAULT_LIGHT_MODEL, "overnight": DEFAULT_OVERNIGHT_MODEL}
DEFAULT_OLLAMA_MODEL = DEFAULT_LIGHT_MODEL.removeprefix("ollama/")


def tagged(name: str) -> str:
    """Ollama reports untagged names as :latest."""
    return name if ":" in name else f"{name}:latest"


def use_model(name: str) -> str:
    """Record that this server is about to load a model."""
    USED_MODELS.add(tagged(name))
    return name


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
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_REQUEST_BYTES:
            raise HTTPException(status_code=413, detail="Request too large")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return body


def _repo_slug(url: str) -> list[str]:
    return re.split(r"[/:]", url.strip().lower().rstrip("/").removesuffix(".git"))[-2:]


def _check_visibility(url: str) -> str:
    """Ask GitHub about one push URL. Returns "" when sync is allowed, else why it isn't."""
    try:
        res = subprocess.run(
            ["gh", "repo", "view", url, "--json", "visibility"],
            capture_output=True, text=True, check=False, timeout=10, stdin=subprocess.DEVNULL,
        )
        visibility = json.loads(res.stdout)["visibility"] if res.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        visibility = ""
    if visibility == "PRIVATE":
        return ""
    if visibility:
        return f"Auto-sync refused: the workspace remote is {visibility.lower()} on GitHub, not private"
    if os.environ.get("FACTORY_ALLOW_UNVERIFIED_SYNC") == "1":
        return ""
    return (
        "Auto-sync refused: could not confirm that the workspace remote is private. Install gh and run "
        "`gh auth login`, or set FACTORY_ALLOW_UNVERIFIED_SYNC=1 if you are sure the remote is private"
    )


VISIBILITY_TTL = 60
_VISIBILITY_CACHE: dict[str, tuple[float, str]] = {}


def vault_refusal(fresh: bool = False) -> str:
    """Return why the workspace must not be pushed, or "" when every push URL is confirmed private."""
    if REPO_ROOT == FRAMEWORK_ROOT:
        return "Auto-push disabled for public framework repo (set FACTORY_WORKSPACE to a private repo)"
    # --push --all: a remote can push somewhere other than its fetch URL.
    rem = run_git("remote", "get-url", "--push", "--all", "origin")
    urls = rem.stdout.split("\n")[:-1]
    if rem.returncode != 0 or not urls:
        return "Auto-sync refused: the workspace has no origin remote"
    framework = run_git("-C", FRAMEWORK_ROOT, "remote", "get-url", "origin").stdout
    for url in urls:
        if "kaynes-factory" in url.lower() or _repo_slug(url) == _repo_slug(framework):
            return "Auto-push disabled for public framework repo (set FACTORY_WORKSPACE to a private repo)"
        checked, reason = _VISIBILITY_CACHE.get(url, (0.0, ""))
        if fresh or not checked or time.monotonic() - checked > VISIBILITY_TTL:
            reason = _check_visibility(url)
            _VISIBILITY_CACHE[url] = (time.monotonic(), reason)
        if reason:
            return reason
    return ""


def is_private_vault() -> bool:
    """Return True only when FACTORY_WORKSPACE points at a separate repo confirmed private (briefly cached)."""
    return not vault_refusal()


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


_INSTALLED_CACHE: tuple[float, str, list[str] | None] = (0.0, "", None)


def installed_models() -> list[str] | None:
    """Names Ollama has pulled, or None when it can't be reached. Cached briefly because the UI polls this."""
    global _INSTALLED_CACHE
    checked, url, names = _INSTALLED_CACHE
    if url != OLLAMA_URL or time.monotonic() - checked > 5:
        try:
            resp = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=1.0)
            resp.raise_for_status()
            names = [m["name"] for m in resp.json()["models"]]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            names = None
        _INSTALLED_CACHE = (time.monotonic(), OLLAMA_URL, names)
    return names


def load_models() -> list[dict[str, Any]]:
    """The models in opencode.json and the two defaults, then anything else Ollama has installed."""
    named: dict[str, str] = {}
    for base in (REPO_ROOT, FRAMEWORK_ROOT):
        cfg_path = os.path.join(base, "opencode.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                named = {
                    mid: meta.get("name", mid)
                    for mid, meta in cfg.get("provider", {}).get("ollama", {}).get("models", {}).items()
                }
                break
            except Exception:
                continue
    for mid in DEFAULT_MODELS.values():
        name = mid.removeprefix("ollama/")
        named.setdefault(name, name)
    installed = installed_models()
    known = {tagged(n) for n in named}
    for name in installed or []:
        if name not in known:
            named[name] = name
    return [
        {"id": f"ollama/{n}", "ollama_name": n, "name": label, "installed": None if installed is None else tagged(n) in installed}
        for n, label in named.items()
    ]


def require_model(model_id: Any) -> str:
    """Return the Ollama name for a model ID, or fail with a message that says how to fix it."""
    model = next((m for m in load_models() if m["id"] == model_id), None)
    if model is None:
        raise HTTPException(status_code=400, detail="Unknown local model")
    if model["installed"] is False:
        raise HTTPException(status_code=400, detail=f"This model is not installed. Run: ollama pull {model['ollama_name']}")
    return model["ollama_name"]
