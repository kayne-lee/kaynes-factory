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
CONTEXT_TOKENS = int(os.environ.get("FACTORY_CONTEXT_TOKENS", "8192") or "8192")
MAX_REPLY_CHARS = 400_000  # shortcut: a longer reply loses its start; save replies in parts if runs ever write this much
MAX_CONCURRENT_WORKERS = int(os.environ.get("FACTORY_MAX_WORKERS", "0") or "0")
MAX_WORKER_DEPTH = 2
MAX_CHILDREN_PER_WORKER = 3


def _budget_pct(name: str, default: float) -> float:
    """Read a percentage env var, clamped to 5..100 with a safe default."""
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(5.0, min(100.0, value))


MODE_BUDGET_PCT = {
    "light": _budget_pct("FACTORY_LIGHT_BUDGET", 40.0),
    "overnight": _budget_pct("FACTORY_OVERNIGHT_BUDGET", 85.0),
}
BOARD_MAX_LINES = 80

# Workers run this file alone in their sandbox, so shared helpers live there and are loaded from here.
_spec = importlib.util.spec_from_file_location("factory_worker", os.path.join(FRAMEWORK_ROOT, "swarm", "worker.py"))
worker_tools = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker_tools)

LM_STUDIO_URL = worker_tools.lm_studio_url(os.environ.get("LM_STUDIO_HOST", ""))
USED_MODELS: set[str] = set()  # LM Studio ids this server has used, so it never unloads another app's model
DEFAULT_LIGHT_MODEL = "huihui-qwen3.5-9b-abliterated"
DEFAULT_OVERNIGHT_MODEL = "gpt-oss-20b-abliterated"
DEFAULT_MODELS = {"light": DEFAULT_LIGHT_MODEL, "overnight": DEFAULT_OVERNIGHT_MODEL}
DEFAULT_MODEL = DEFAULT_LIGHT_MODEL


def use_model(name: str) -> str:
    """Record that this server is about to use a model."""
    USED_MODELS.add(name)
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


def repair_session_files_dir(session_id: str) -> dict[str, Any]:
    """Repair sessions/<id>/files into a directory, preserving any colliding file as recovered.md."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return {"ok": False, "repaired": False, "error": "Invalid session id"}
    return worker_tools.repair_session_files_dir(REPO_ROOT, session_id)


def ensure_session_files_dir(session_id: str) -> dict[str, Any]:
    """Create or repair sessions/<id>/files/ so a later write never lands as a regular file named files."""
    return repair_session_files_dir(session_id)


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
    fdir = session_files_dir(session_id)
    shown_files = f"sessions/{session_id}/files"
    if os.path.lexists(fdir) and (os.path.islink(fdir) or not os.path.isdir(fdir)):
        report = repair_session_files_dir(session_id)
        if not report.get("ok"):
            raise HTTPException(
                status_code=409,
                detail=report.get("error") or f"Could not repair `{shown_files}`; move it aside and retry",
            )
    stripped = rel.rstrip("/")
    if stripped in (shown_files, "files"):
        kind = "file, not a directory" if os.path.isfile(fdir) else "directory, not a file"
        raise HTTPException(status_code=400, detail=f"`{shown_files}` is a {kind}; write to `{shown_files}/<name>.md`")
    prefix = f"sessions/{session_id}/files/"
    if rel.startswith(prefix):
        rel = rel[len(prefix) :]
    elif rel.startswith("files/"):
        rel = rel[len("files/") :]
    if not rel:
        raise HTTPException(status_code=400, detail="Invalid file path")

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
    shown = f"{shown_files}/{rel_canonical}"
    parent = os.path.dirname(target_real)
    while parent and parent != REPO_ROOT and parent.startswith(REPO_ROOT + os.sep):
        if os.path.exists(parent) and not os.path.isdir(parent):
            parent_shown = os.path.relpath(parent, REPO_ROOT).replace(os.sep, "/")
            raise HTTPException(
                status_code=400,
                detail=f"`{parent_shown}` is a file, not a directory; write to `{parent_shown}/<name>.md`",
            )
        parent = os.path.dirname(parent)
    if os.path.isdir(target_real):
        raise HTTPException(status_code=400, detail=f"`{shown}` is a directory, not a file; write to `{shown}/<name>.md`")
    if must_exist and not os.path.isfile(target_real):
        raise HTTPException(status_code=404, detail="File not found")
    return target_real


_INSTALLED_CACHE: tuple[float, str, list[str] | None] = (0.0, "", None)


def installed_models() -> list[str] | None:
    """Model ids LM Studio has installed, or None when it can't be reached. Cached briefly because the UI polls this."""
    global _INSTALLED_CACHE
    checked, url, names = _INSTALLED_CACHE
    if url != LM_STUDIO_URL or time.monotonic() - checked > 5:
        try:
            resp = httpx.get(f"{LM_STUDIO_URL}/api/v0/models", timeout=1.0)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("models response is not an object")
            data = payload.get("data")
            if not isinstance(data, list):
                raise ValueError("models response data is not a list")
            names = []
            for m in data:
                if not isinstance(m, dict):
                    continue
                caps = m.get("capabilities")
                mid = m.get("id")
                if not isinstance(mid, str) or not mid:
                    continue
                if isinstance(caps, list) and caps:
                    if "tool_use" not in caps:
                        continue
                elif m.get("type") not in ("llm", "vlm"):
                    continue  # embeddings and other non-chat models lack capabilities
                names.append(mid)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            names = None
        _INSTALLED_CACHE = (time.monotonic(), LM_STUDIO_URL, names)
    return names


def clear_model_cache() -> None:
    """Forget the installed-model cache so a just-started or just-loaded model is visible immediately."""
    global _INSTALLED_CACHE
    _INSTALLED_CACHE = (0.0, "", None)


def load_models() -> list[dict[str, Any]]:
    """The models in opencode.json and the two defaults, then anything else LM Studio has installed."""
    named: dict[str, str] = {}
    for base in (REPO_ROOT, FRAMEWORK_ROOT):
        cfg_path = os.path.join(base, "opencode.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                named = {
                    mid: meta.get("name", mid)
                    for mid, meta in cfg.get("provider", {}).get("lmstudio", {}).get("models", {}).items()
                }
                break
            except Exception:
                continue
    for mid in DEFAULT_MODELS.values():
        named.setdefault(mid, mid)
    installed = installed_models()
    for name in installed or []:
        named.setdefault(name, name)
    return [
        {"id": n, "name": label, "installed": None if installed is None else n in installed}
        for n, label in named.items()
    ]


def resolve_model(model_id: Any) -> str:
    """Return the LM Studio model id for a picker id, or the default when unknown."""
    return next((m["id"] for m in load_models() if m["id"] == model_id), DEFAULT_MODEL)


def require_model(model_id: Any) -> str:
    """Return the LM Studio model id for a model ID, or fail with a message that says how to fix it."""
    models = load_models()
    model = next((m for m in models if m["id"] == model_id), None)
    if model is None:
        valid = [m["id"] for m in models]
        installed = [m["id"] for m in models if m["installed"]]
        defaults = list(dict.fromkeys(DEFAULT_MODELS.values()))

        def fmt(ids: list[str]) -> str:
            return ", ".join(ids) if ids else "(none detected)"

        requested = str(model_id)[:120]
        detail = (
            f"Unknown local model '{requested}'. "
            f"Valid model ids: {fmt(valid)}. "
            f"Installed in LM Studio: {fmt(installed)}. "
            f"Defaults: {fmt(defaults)}"
        )
        raise HTTPException(status_code=400, detail=detail)
    if model["installed"] is False:
        raise HTTPException(status_code=400, detail=f"This model is not installed in LM Studio. Run: lms load {model['id']}")
    return model["id"]
