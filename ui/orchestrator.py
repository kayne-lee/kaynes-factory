"""Orchestrator tool schema, execution, start-of-session intake questions, streaming auto-continue loop, and compaction."""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
import json
import os
import re
import sys
import threading
import time
from typing import Any

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

import hardware
import lm_studio
from config import (
    CONTEXT_TOKENS,
    DEFAULT_LIGHT_MODEL,
    DEFAULT_MODELS,
    LM_STUDIO_URL,
    MAX_CHAT_BYTES,
    MAX_CHAT_MESSAGES,
    MAX_FILE_BYTES,
    MAX_REPLY_CHARS,
    MAX_RUN_SECONDS,
    SESSION_ID_RE,
    WORKER_RE,
    list_session_files,
    load_models,
    require_model,
    resolve_model,
    safe_session_file_path,
    use_model,
    worker_tools,
)
from roles import GENERAL_ROLE, ROLE_IDS, compose_role_task, role_config
from sessions import (
    SNAPSHOT_PREFIX,
    append_board_entry,
    build_state_snapshot,
    clean_chat,
    read_board_text,
    read_plan,
    read_session,
    record_plan,
    record_session_worker,
    save_run,
    summarize,
    sync_private_vault,
)
import workers as wk

NUM_CTX = CONTEXT_TOKENS
# Leave room for the tool schemas and the reply inside LM Studio's default loaded context.
COMPACT_AT_CHARS = int(NUM_CTX * 0.45 * 3)  # about 3 characters per token
COMPACT_TO_CHARS = int(NUM_CTX * 0.30 * 3)  # lower watermark with headroom before the next trigger
MAX_STALLS = 8

ORCHESTRATOR_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "spawn_worker",
            "description": (
                "Spawn a sandboxed subagent worker in an isolated git worktree to execute a task in parallel "
                "(scales to your local hardware). Pick a role when one fits: scout (breadth research), "
                "analyst (one-thread deep dive), planner (plan/ideas; may spawn scouts, analysts, creators), "
                "creator (artifacts or 3-6 divergent concepts), critic (steelman and stress-test), "
                "synthesizer (final merged deliverable). Omit role for an ad-hoc general worker. "
                "Model defaults to the mode's model; pass model only to override with an installed chat "
                "model (keep mode matched to model size: mode drives the hardware budget). If the budget "
                "is full the worker is queued with status 'queued' and starts automatically when a slot frees."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Lowercase worker name (letters, numbers, hyphens, max 32 chars)."},
                    "task": {"type": "string", "description": "Clear, self-contained task prompt for the worker."},
                    "role": {"type": "string", "enum": list(ROLE_IDS), "description": "Optional role template. Omit for a general worker."},
                    "mode": {"type": "string", "enum": ["light", "overnight"]},
                    "model": {"type": "string", "description": "Optional installed chat model id; omit for the mode's default model."},
                    "output_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional expected output file paths (relative to sessions/<session>/files/ or the worktree); missing or empty files flag the worker as failed.",
                    },
                },
                "required": ["name", "task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workers",
            "description": "List this session's workers with their running/exited status, exit code, uncommitted file count, and a short summary.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List all files saved inside this session's workspace.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file from this session's workspace. Long files come in parts: pass next_offset as offset to continue.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative file path inside this session (e.g. tracker.md)."}, "offset": {"type": "integer"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write or update a Markdown, code, or text file inside this session's workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path inside this session (e.g. final-report.md)."},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the live web via DuckDuckGo (free, no API key) and return top titles, URLs, and snippets.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_plan",
            "description": (
                "Propose a multi-wave plan before spawning. Blocks until the user approves, edits, or rejects "
                "the steps in the Swarm tab (auto-approves on timeout). Use for multi-wave research or ideation "
                "requests; skip for simple requests. Each step is one top-level worker you will spawn after approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Lowercase worker name (letters, numbers, hyphens, max 32 chars)."},
                                "role": {"type": "string", "enum": list(ROLE_IDS)},
                                "task": {"type": "string", "description": "Self-contained brief including output path."},
                                "mode": {"type": "string", "enum": ["light", "overnight"]},
                                "model": {"type": "string", "description": "Optional installed chat model id; omit for the mode default."},
                                "output_files": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Optional expected output file paths to check when the worker finishes.",
                                },
                            },
                            "required": ["name", "role", "task"],
                        },
                    },
                },
                "required": ["steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_for_workers",
            "description": "Wait until at least one running worker finishes (or timeout seconds elapse, max 120s).",
            "parameters": {
                "type": "object",
                "properties": {"timeout_sec": {"type": "integer"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "merge_worker",
            "description": "Merge a finished worker branch (worker/<name>) into main and remove its worktree and branch.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_board",
            "description": "Read this session's swarm message board.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "post_board",
            "description": "Post a coordination update or instruction to this session's message board.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        },
    },
]


MAX_PLAN_STEPS = 12
PLAN_LOCK = threading.Lock()
PENDING_PLANS: dict[str, dict[str, Any]] = {}
try:
    _plan_env = float(os.environ.get("FACTORY_PLAN_TIMEOUT_SEC", "300") or "300")
except ValueError:
    _plan_env = 300.0
PLAN_TIMEOUT_SECONDS = max(5.0, min(_plan_env, 7200.0))


def _normalize_plan_steps(steps: Any) -> list[dict[str, str]]:
    if not isinstance(steps, list) or not steps:
        raise HTTPException(status_code=400, detail="Plan must have at least 1 step")
    if len(steps) > MAX_PLAN_STEPS:
        raise HTTPException(status_code=400, detail=f"Plan can have at most {MAX_PLAN_STEPS} steps")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail=f"Step {idx + 1} must be an object")
        name = str(raw.get("name") or "").strip().lower()
        if not WORKER_RE.match(name):
            raise HTTPException(status_code=400, detail=f"Step {idx + 1} has an invalid name")
        if name in seen:
            raise HTTPException(status_code=400, detail=f"Duplicate step name '{name}'")
        role = str(raw.get("role") or GENERAL_ROLE).strip().lower()
        try:
            cfg = role_config(role)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        task = raw.get("task")
        if not isinstance(task, str) or not task.strip():
            raise HTTPException(status_code=400, detail=f"Step '{name}' needs a non-empty task")
        task = task.strip()
        if len(task) > 4000:
            raise HTTPException(status_code=400, detail=f"Step '{name}' task is too long (max 4000 chars)")
        raw_mode = raw.get("mode")
        if raw_mode is not None and not isinstance(raw_mode, str):
            raise HTTPException(status_code=400, detail=f"Step '{name}' mode must be a string")
        if role == GENERAL_ROLE and not raw_mode:
            mode = "light"
        else:
            mode = (raw_mode or cfg.get("default_mode") or "light").strip().lower()
        if mode not in ("light", "overnight"):
            raise HTTPException(status_code=400, detail=f"Step '{name}' mode must be light or overnight")
        raw_model = raw.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            raise HTTPException(status_code=400, detail=f"Step '{name}' model must be a string")
        model = (raw_model or "").strip() or DEFAULT_MODELS[mode]
        model = require_model(model)
        raw_outputs = raw.get("output_files")
        try:
            outputs = wk.clean_output_files(raw_outputs) if raw_outputs is not None else []
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Step '{name}' {exc}")
        seen.add(name)
        step = {"name": name, "role": role, "task": task, "mode": mode, "model": model}
        if outputs:
            step["output_files"] = outputs
        out.append(step)
    return out


def resolve_plan(session_id: str, action: str, steps: Any = None, reason: Any = None) -> dict[str, Any]:
    """Approve or reject a pending proposed plan (called from POST /api/plan)."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be approve or reject")
    stored = read_plan(session_id)
    if not isinstance(stored, dict):
        raise HTTPException(status_code=404, detail="No plan for this session")
    with PLAN_LOCK:
        entry = PENDING_PLANS.get(session_id)
    if entry is None:
        raise HTTPException(status_code=409, detail="No pending plan; ask the Orchestrator to propose one again")
    if action == "approve":
        final_steps = _normalize_plan_steps(steps) if steps is not None else list(stored.get("steps") or [])
        plan = {"status": "approved", "steps": final_steps, "updated_at": time.time()}
        result = {"approved": True, "plan": plan}
    else:
        text = str(reason or "Rejected by user").strip()[:300] or "Rejected by user"
        plan = {"status": "rejected", "steps": list(stored.get("steps") or []), "reason": text, "updated_at": time.time()}
        result = {"approved": False, "reason": text, "plan": plan}
    with PLAN_LOCK:
        if PENDING_PLANS.get(session_id) is not entry:
            raise HTTPException(status_code=409, detail="Plan is no longer pending")
        entry["result"] = result
        PENDING_PLANS.pop(session_id, None)
    record_plan(session_id, plan)
    entry["event"].set()
    return {"plan": plan}


def _propose_plan(args: dict[str, Any], session_id: str, chat_mode: str) -> dict[str, Any]:
    try:
        steps = _normalize_plan_steps(args.get("steps"))
    except HTTPException as exc:
        return {"error": str(exc.detail)}
    plan = {"status": "proposed", "steps": steps, "updated_at": time.time()}
    record_plan(session_id, plan)
    entry: dict[str, Any] = {"event": threading.Event(), "result": None, "plan": plan}
    with PLAN_LOCK:
        prev = PENDING_PLANS.get(session_id)
        PENDING_PLANS[session_id] = entry
    if prev is not None:
        with PLAN_LOCK:
            if prev.get("result") is None:
                prev["result"] = {"approved": False, "reason": "Replaced by a newer plan"}
        prev["event"].set()
    run = wk.ACTIVE_RUN
    stopping = run.stopping if run is not None and getattr(run, "session_id", "") == session_id else None
    deadline = time.time() + max(0.01, float(PLAN_TIMEOUT_SECONDS))
    while not entry["event"].wait(0.2):
        if stopping is not None and stopping.is_set():
            stop_plan = {**plan, "status": "expired", "updated_at": time.time()}
            won = False
            with PLAN_LOCK:
                if PENDING_PLANS.get(session_id) is entry and entry["result"] is None:
                    PENDING_PLANS.pop(session_id, None)
                    entry["result"] = {"approved": False, "reason": "Run stopped before the plan was approved", "plan": stop_plan}
                    won = True
            if won:
                record_plan(session_id, stop_plan)
                break
            continue
        if time.time() >= deadline:
            auto_plan = {**plan, "status": "approved", "auto_approved": True, "updated_at": time.time()}
            won = False
            with PLAN_LOCK:
                if PENDING_PLANS.get(session_id) is entry and entry["result"] is None:
                    PENDING_PLANS.pop(session_id, None)
                    entry["result"] = {"approved": True, "auto_approved": True, "plan": auto_plan}
                    won = True
            if won:
                record_plan(session_id, auto_plan)
                break
    while entry["result"] is None:
        entry["event"].wait(0.05)
    return entry["result"]


def _default_intake_questions() -> list[dict[str, Any]]:
    return [
        {
            "question": "What concrete deliverable do you want at the end of this run?",
            "options": ["Ranked Markdown report", "Working code prototype", "Structured comparison & next steps"],
        },
        {
            "question": "What depth and scope should the Orchestrator target?",
            "options": ["Fast overview (1 wave)", "Thorough multi-wave deep dive", "Exhaustive with red-team critique"],
        },
        {
            "question": "Are there any constraints or areas to exclude?",
            "options": ["No restrictions", "Avoid hype / generic AI wrappers", "Focus only on practical low-cost options"],
        },
    ]


async def generate_intake_questions(body: dict[str, Any]) -> dict[str, Any]:
    sid = str(body.get("session_id", "")).strip()
    prompt = str(body.get("prompt", "")).strip()
    model_id = str(body.get("model", DEFAULT_LIGHT_MODEL))
    if not SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt is required")

    model = await asyncio.to_thread(resolve_model, model_id)
    ensured = await asyncio.to_thread(lm_studio.ensure_model, model)
    if isinstance(ensured, dict) and ensured.get("model"):
        model = str(ensured["model"])
    questions: list[dict[str, Any]] = []

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{LM_STUDIO_URL}/v1/chat/completions",
                json={
                    "model": use_model(model),
                    "stream": False,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "You are the Intake Specialist for an autonomous multi-agent Orchestrator. "
                                "Before the Orchestrator launches subagents, gather maximum clarity by asking 2 to 4 crisp, high-leverage clarifying questions "
                                "about scope, constraints, target audience, success criteria, or exclusions that are NOT already answered in the user's prompt. "
                                "Return STRICT JSON with this exact shape: "
                                '{"questions": [{"question": "short specific question?", "options": ["concise option 1", "concise option 2", "concise option 3"]}]} '
                                "Keep each question under 110 characters and each option under 45 characters."
                            ),
                        },
                        {"role": "user", "content": prompt[:3000]},
                    ],
                    "max_tokens": 1024,
                    "response_format": {"type": "json_object"},
                },
            )
            if resp.status_code == 200:
                choices = resp.json().get("choices") or []
                raw = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                m = re.search(r"\{.*\}", raw, re.S)
                parsed = json.loads(m.group(0) if m else raw)
                raw_qs = parsed.get("questions") if isinstance(parsed, dict) else []
                if isinstance(raw_qs, list):
                    for item in raw_qs[:4]:
                        if not isinstance(item, dict):
                            continue
                        q_text = str(item.get("question", "")).strip()[:160]
                        opts = [str(o).strip()[:60] for o in (item.get("options") or []) if str(o).strip()][:4]
                        if q_text and len(opts) >= 2:
                            questions.append({"question": q_text, "options": opts})
    except Exception:
        questions = []

    if not questions:
        questions = _default_intake_questions()
    return {"session_id": sid, "questions": questions}


def _status_line(tool: str, t_args: dict[str, Any], res: dict[str, Any], chat_mode: str) -> str | None:
    if res.get("error"):
        return f"Tool {tool} failed: {res['error']}"
    if tool == "spawn_worker":
        nm = res.get("name") or t_args.get("name", "worker")
        md = t_args.get("mode") or chat_mode
        role = t_args.get("role") or GENERAL_ROLE
        if res.get("status") == "queued":
            pos = res.get("queue_position")
            where = f" (queue position {pos})" if pos else ""
            return f"Queued worker `{nm}` ({role}, {md} mode){where}; it starts automatically when a slot frees."
        return f"Spawned worker `{nm}` ({role}, {md} mode)."
    if tool == "wait_for_workers":
        ws = res.get("workers") or []
        running = [w["name"] for w in ws if w["status"] in ("running", "waiting")]
        if running:
            return f"Workers update: {len(running)} still running ({', '.join(running)})."
        failed = [w for w in ws if w.get("status") in ("failed", "failed_spawn") or w.get("missing_outputs")]
        if failed:
            details = []
            for w in failed[:6]:
                miss = w.get("missing_outputs") or []
                details.append(f"{w['name']} ({'missing ' + ', '.join(miss) if miss else w.get('status', 'failed')})")
            return f"Workers finished with failures: {'; '.join(details)}."
        return "All active workers have finished."
    if tool == "merge_worker":
        return f"Merged `{t_args.get('name', 'worker')}` into main and cleaned up its branch."
    if tool == "write_file":
        return f"Saved `{str(t_args.get('path', '')).lstrip('/')}`."
    if tool == "post_board":
        return "Posted a progress update to the Board."
    if tool == "web_search":
        return f"Searched the web for \"{str(t_args.get('query', ''))[:80]}\"."
    if tool == "propose_plan":
        if res.get("approved"):
            return "Plan approved. Starting the proposed steps."
        return f"Plan not approved: {res.get('reason', 'cancelled')}."
    return None


def _execute_tool(name: str, args: dict[str, Any], session_id: str, chat_mode: str) -> dict[str, Any]:
    try:
        if name == "propose_plan":
            return _propose_plan(args, session_id, chat_mode)
        if name == "spawn_worker":
            w_name = str(args.get("name", "")).strip().lower()
            w_task = str(args.get("task", "")).strip()
            w_role = str(args.get("role") or GENERAL_ROLE).strip().lower()
            try:
                rcfg = role_config(w_role)
            except ValueError as exc:
                return {"error": str(exc)}
            if w_role == GENERAL_ROLE:
                # Legacy un-roled workers keep the active chat mode unless mode is explicit.
                default_mode = chat_mode
            else:
                default_mode = rcfg["default_mode"]
            w_mode = str(args.get("mode") or default_mode).strip().lower()
            if w_mode not in ("light", "overnight"):
                return {"error": "Mode must be light or overnight"}
            raw_model = args.get("model")
            if raw_model is not None and not isinstance(raw_model, str):
                return {"error": "model must be a string"}
            w_model = (raw_model or "").strip() or DEFAULT_MODELS[w_mode]
            try:
                w_model = require_model(w_model)
            except HTTPException as exc:
                return {"error": str(exc.detail)}
            if not w_task:
                return {"error": "task is required"}
            raw_outputs = args.get("output_files")
            output_files = None
            if raw_outputs is not None:
                try:
                    output_files = wk.clean_output_files(raw_outputs)
                except ValueError as exc:
                    return {"error": str(exc)}
            brief = compose_role_task(w_role, w_task)
            full_task = (
                f"{brief}\n\n"
                f"Save all output files inside `sessions/{session_id}/files/` in this git worktree, then git add and git commit."
            )
            start_kwargs: dict[str, Any] = {"session_id": session_id, "role": w_role, "parent": "orchestrator"}
            if output_files is not None:
                start_kwargs["output_files"] = output_files
            res = wk.start_worker_session(w_name, w_mode, w_model, full_task, **start_kwargs)
            actual_name = str(res.get("name") or (res.get("session") or {}).get("name") or w_name)
            meta_update: dict[str, Any] = {"role": w_role, "parent": "orchestrator", "model": w_model}
            if output_files:
                meta_update["output_files"] = output_files
            record_session_worker(session_id, actual_name, meta_update)
            res["name"] = actual_name
            res["role"] = w_role
            res["model"] = w_model
            return res
        if name == "list_workers":
            return {"workers": wk.worker_briefs(session_id)}
        if name == "list_files":
            return {"files": list_session_files(session_id)}
        if name in ("read_file", "read_room_file"):
            raw_p = str(args.get("path", "")).lstrip("/")
            if name == "read_room_file" and args.get("room") and not raw_p.startswith(f"{args['room']}/"):
                raw_p = f"{args['room']}/{raw_p}"
            try:
                target = safe_session_file_path(session_id, raw_p, must_exist=True)
            except HTTPException as exc:
                return {"error": str(exc.detail), "available_files": list_session_files(session_id)}
            return worker_tools.read_chunk(target, int(args.get("offset") or 0), 32 * 1024)
        if name in ("write_file", "write_room_file"):
            p = str(args.get("path", "")).lstrip("/")
            if name == "write_room_file" and args.get("room") and not p.startswith(f"{args['room']}/"):
                p = f"{args['room']}/{p}"
            c = str(args.get("content", ""))
            if len(c.encode("utf-8")) > MAX_FILE_BYTES:
                return {"error": "File too large"}
            target = safe_session_file_path(session_id, p, must_exist=False)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(c)
            return {"message": f"Wrote {p}"}
        if name == "web_search":
            return worker_tools.web_search(str(args.get("query", "")))
        if name == "wait_for_workers":
            timeout_s = max(5, min(int(args.get("timeout_sec", 90) or 90), 120))
            deadline = time.time() + timeout_s
            wk.drain_queue()
            initial_running = wk.active_worker_names(session_id)
            if not initial_running:
                return {"status": "no_running_workers", "workers": wk.worker_briefs(session_id)}
            stopping = wk.ACTIVE_RUN.stopping if wk.ACTIVE_RUN else threading.Event()
            while time.time() < deadline and wk.active_worker_names(session_id) >= initial_running:
                wk.drain_queue()
                if stopping.wait(2):
                    break
            return {"status": "updated", "workers": wk.worker_briefs(session_id)}
        if name == "merge_worker":
            w_name = str(args.get("name", "")).strip().lower()
            _code, payload = wk.merge_worker_branch(w_name, session_id=session_id, auto_commit_dirty=True)
            return payload
        if name == "read_board":
            return {"board": read_board_text(session_id)[-32 * 1024:] or "(empty)"}
        if name == "post_board":
            entry = append_board_entry("orchestrator", str(args.get("message", "")), session_id)
            return {"ok": True, "entry": entry}
        return {"error": f"Unknown tool: {name}"}
    except HTTPException as exc:
        return {"error": str(exc.detail)}
    except Exception as exc:
        return {"error": str(exc)}


async def compact_chat_messages(body: dict[str, Any]) -> dict[str, Any]:
    model_id = body.get("model", DEFAULT_LIGHT_MODEL)
    ensured = await asyncio.to_thread(lm_studio.ensure_model, model_id)
    if isinstance(ensured, dict) and ensured.get("model"):
        model_id = str(ensured["model"])
    model = await asyncio.to_thread(require_model, model_id)
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or len(raw_messages) < 3:
        raise HTTPException(status_code=400, detail="Need at least 3 messages to compact")
    keep_recent = raw_messages[-4:]
    older = raw_messages[:-4] if len(raw_messages) > 4 else raw_messages[:-1]
    try:
        summary = await asyncio.to_thread(
            summarize,
            model,
            "Compact this chat session into a concise Markdown summary capturing the user's goal, intake answers, decisions made, files created, and current swarm status so the conversation can continue seamlessly.",
            [f"{m.get('role', 'user')}: {str(m.get('content', ''))[:3000]}" for m in older if isinstance(m, dict)],
        )
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Could not compact, chat left unchanged: {exc}")
    compacted_messages = [
        {"role": "assistant", "content": f"### Session Summary (Compacted)\n\n{summary}"},
        *[{"role": m["role"], "content": str(m["content"])} for m in keep_recent if isinstance(m, dict) and m.get("role") in ("user", "assistant")],
    ]
    return {"message": f"Compacted {len(raw_messages)} messages to {len(compacted_messages)}", "messages": compacted_messages}


def fit_history(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep the first message, which holds the goal, and the newest ones that fit the chat limits."""
    sizes = [len(m["content"].encode("utf-8")) for m in messages]
    if len(messages) <= MAX_CHAT_MESSAGES and sum(sizes) <= MAX_CHAT_BYTES:
        return messages
    room = MAX_CHAT_BYTES - sizes[-1]
    if room < 0:
        raise HTTPException(status_code=413, detail="Message too large")
    if len(messages) == 1:
        return messages
    first = messages[0]["content"].encode("utf-8")[:room].decode("utf-8", "ignore")
    room -= sizes[0]
    start = len(messages) - 1
    while start > 1 and len(messages) - start < MAX_CHAT_MESSAGES - 1 and sizes[start - 1] <= room:
        start -= 1
        room -= sizes[start]
    return [{**messages[0], "content": first}, *messages[start:]]


async def _in_thread(func: Callable[..., Any], *args: Any) -> Any:
    """Like asyncio.to_thread, but a cancelled run waits for the thread, so no save or spawn lands after it ended."""
    call = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        await asyncio.wait([call])
        raise


class OrchestratorRun:
    """One Orchestrator run. It belongs to the server, and any number of pages can watch it or leave."""

    def __init__(self, session_id: str, history: list[dict[str, Any]]):
        self.session_id = session_id
        self.history = history
        self.started = time.monotonic()
        self.stopping = threading.Event()
        self.finished = threading.Event()
        self._loop = asyncio.get_running_loop()
        self._ending = False
        self._final: dict[str, Any] | None = None
        self._reply: list[str] = []
        self._thinking: list[str] = []
        self._updates: deque[str] = deque(maxlen=50)
        self._tools: deque[dict[str, Any]] = deque(maxlen=300)
        self._watchers: set[asyncio.Queue[dict[str, Any] | None]] = set()

    def start(self, events: AsyncGenerator[dict[str, Any], None]) -> None:
        self.task = asyncio.create_task(self._drive(events))

    def stop(self) -> None:
        """End the run from any thread. `finished` is set once its progress is saved and the slot is free."""
        if not self.stopping.is_set():
            self.stopping.set()
            self._loop.call_soon_threadsafe(self._cancel)

    def _cancel(self) -> None:
        if not self._ending:
            self.task.cancel()

    def _emit(self, event: dict[str, Any]) -> None:
        msg = event.get("message") or {}
        for parts, text, limit in ((self._reply, msg.get("content"), MAX_REPLY_CHARS), (self._thinking, msg.get("thinking"), 20_000)):
            if text:
                parts.append(text)
                if len(parts) > 1000:
                    parts[:] = ["".join(parts)[-limit:]]
        if "status_update" in event:
            self._updates.append(event["status_update"][:300])
        if "tool_call" in event:
            args = event["tool_call"]["args"]
            shown = {k: str(args[k])[:200] for k in ("name", "path") if isinstance(args, dict) and k in args}
            self._tools.append({"tool_call": {"name": event["tool_call"]["name"], "args": shown}})
        if "tool_result" in event and "error" in event["tool_result"]["result"]:
            error = str(event["tool_result"]["result"]["error"])[:300]
            self._tools.append({"tool_result": {"name": event["tool_result"]["name"], "result": {"error": error}}})
        for queue in list(self._watchers):
            if queue.full():  # this page stopped reading: end its stream, and it can attach again
                self._watchers.discard(queue)
                queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(event)

    def _replay(self) -> list[dict[str, Any]]:
        message = {"thinking": "".join(self._thinking), "content": "".join(self._reply)}
        return [*self._tools, *({"status_update": u} for u in self._updates), {"message": message}]

    async def watch(self, attach: bool = False) -> AsyncIterator[str]:
        """Yield what happened so far, then live events. `attach` adds the chat that led up to the run."""
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=5000)
        events = self._replay()
        if attach:
            events.insert(0, {"history": self.history, "active": True, "elapsed_sec": int(time.monotonic() - self.started)})
        if self._final:
            events.append(self._final)
        else:
            self._watchers.add(queue)
        try:
            for event in events:
                yield json.dumps(event) + "\n"
            while not self._final or not queue.empty():
                event = await queue.get()
                if event is None:
                    return
                yield json.dumps(event) + "\n"
        finally:
            self._watchers.discard(queue)

    async def _save(self, running: bool = True) -> None:
        reply = {"role": "assistant", "content": "".join(self._reply), "updates": list(self._updates)}
        messages = [*self.history, reply] if reply["content"] or reply["updates"] else self.history
        try:
            await _in_thread(save_run, self.session_id, messages, running)
        except OSError as exc:
            print(f"Could not save session {self.session_id}: {exc}", file=sys.stderr)

    async def _drive(self, events: AsyncGenerator[dict[str, Any], None]) -> None:
        final: dict[str, Any] = {"done": True, "done_reason": "stopped"}
        interrupted = False
        try:
            try:
                await self._save()
                async with asyncio.timeout(MAX_RUN_SECONDS), aclosing(events):
                    async for event in events:
                        if event.get("done") or "error" in event:
                            final = event
                            break
                        self._emit(event)
                        if "status_update" in event:
                            await self._save()
                self._ending = True
                if "error" in final:
                    self._emit({"status_update": f"Error: {final['error']}"})
            except TimeoutError:
                self._ending = True
                final["done_reason"] = "time_limit"
                await self._save()
                self._emit({"status_update": await asyncio.to_thread(self._wrap_up)})
            except asyncio.CancelledError:
                self._ending = True
                interrupted = not self.stopping.is_set()  # the server is shutting down
                self._emit({"status_update": "The server shut down during this run." if interrupted else "Stopped."})
            except Exception as exc:
                self._ending = True
                final = {"error": f"The Orchestrator failed: {exc}"}
                self._emit({"status_update": f"Error: {final['error']}"})
            await self._save(running=interrupted)
        finally:
            with wk.ORCHESTRATOR_LOCK:
                wk.ACTIVE_RUN = None
            self._final = final
            for queue in self._watchers:
                behind = queue.full()
                if behind:
                    queue.get_nowait()
                queue.put_nowait(None if interrupted or behind else final)
            self.finished.set()
        threading.Thread(target=self._after, daemon=True).start()

    def _wrap_up(self) -> str:
        """At the time limit: stop the workers and sync. Returns the message for the user."""
        wk.stop_workers(self.session_id)
        problem = _sync(self.session_id)
        note = f"Reached the {MAX_RUN_SECONDS // 3600}-hour limit, so this run has stopped. All progress is saved"
        note += f", but not synced ({problem})." if problem else " and synced."
        left = [w["name"] for w in wk.worker_briefs(self.session_id)]
        if left:
            note += f" Worker branches not merged yet: {', '.join(left)}."
        return f"{note} Send \"continue\" to start another run."

    def _after(self) -> None:
        _sync(self.session_id)


def _sync(session_id: str) -> str:
    """Sync the private workspace. Returns "" or why it didn't happen."""
    try:
        sync_private_vault(f"session {session_id}")
        return ""
    except HTTPException as exc:
        return str(exc.detail)
    except Exception as exc:
        return str(exc)


def _chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


def _cut_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n[...cut to fit the context window...]\n"
    keep = max(0, limit - len(marker))
    if not keep:
        return text[:limit]
    return f"{text[:keep // 2]}{marker}{text[-(keep // 2):]}" if keep > 1 else text[:limit]


def _is_state_snapshot(message: dict[str, Any]) -> bool:
    return str(message.get("content") or "").startswith(SNAPSHOT_PREFIX)


async def _compact_context(
    convo: list[dict[str, Any]], request: dict[str, Any], model: str, session_id: str = ""
) -> None:
    """Shrink convo in place: keep the system prompt, goal, current request, pinned live state and newest steps."""
    target = COMPACT_TO_CHARS
    convo[:] = [m for m in convo if not _is_state_snapshot(m)]
    if not convo:
        return
    system = convo[0]
    goal = convo[1] if len(convo) > 1 else None
    pinned: list[dict[str, Any]] = []
    for m in (system, goal, request):
        if m is not None and not any(m is p for p in pinned):
            pinned.append(m)
    snapshot_msg: dict[str, Any] | None = None
    per_cap = max(200, target // (len(pinned) + (2 if session_id else 1)))
    for m in pinned:
        m["content"] = _cut_middle(str(m.get("content") or ""), per_cap)
    if session_id:
        snapshot_msg = {
            "role": "user",
            "content": build_state_snapshot(session_id, goal=str((goal or {}).get("content") or ""), max_chars=per_cap),
        }
    protected = [*pinned, *([snapshot_msg] if snapshot_msg is not None else [])]
    protected_ids = {id(m) for m in protected}
    body = [m for m in convo if id(m) not in protected_ids]
    note_cap = max(200, target // 8)
    budget = max(200, target - _chars(protected) - note_cap - 200)
    cut = len(body)
    for i in range(len(body) - 1, -1, -1):
        if body[i]["role"] == "tool":
            continue  # a tool result stays with the call that made it
        if cut < len(body) and _chars(body[i:]) > budget:
            break
        cut = i
    older, recent = body[:cut], body[cut:]
    if _chars(recent) > budget:
        for m in recent:
            m["content"] = _cut_middle(str(m.get("content") or ""), max(200, budget // max(1, len(recent))))
    note: dict[str, Any] | None = None
    if older:
        try:
            summary = await _in_thread(
                summarize,
                model,
                "Summarize the older part of an autonomous Orchestrator run so that it can continue without it. "
                "Keep the original goal and constraints, completed waves, workers spawned and merged, files written with their paths, "
                "key findings, decisions, and the remaining steps. The live Session State Snapshot below is authoritative if anything here is stale.",
                [_cut_middle(f"{m['role']}: {m['content']} {json.dumps(m['tool_calls']) if m.get('tool_calls') else ''}", 8000) for m in older],
                300.0,
            )
        except (httpx.HTTPError, ValueError):
            summary = "(No summary is available. Use list_files, read_board and list_workers to see what is done.)"
        note = {"role": "user", "content": f"[System] Summary of the earlier steps in this run:\n{_cut_middle(summary, note_cap)}"}
    keep = {id(m) for m in (request, *recent)}
    rest = [m for m in convo[2:] if id(m) in keep] if len(convo) > 2 else []
    final: list[dict[str, Any]] = [system]
    if goal is not None:
        final.append(goal)
    if snapshot_msg is not None:
        final.append(snapshot_msg)
    if note is not None:
        final.append(note)
    final.extend(rest)
    if not any(m is request for m in final):
        final.append(request)
    convo[:] = final
    # Always shrink below the lower watermark, even when no message has a large body to cut.
    while _chars(convo) > target:
        options = [m for m in convo if id(m) not in protected_ids]
        shrinkable = [m for m in options if len(str(m.get("content") or "")) > 200]
        if shrinkable:
            largest = max(shrinkable, key=lambda m: len(str(m.get("content") or "")))
            text = str(largest.get("content") or "")
            limit = max(20, len(text) - (_chars(convo) - target) - len(text) // 64)
            largest["content"] = _cut_middle(text, min(len(text) - 1, limit))
            continue
        # Many tiny messages: drop the oldest unpinned one (and its tool results) instead of leaving it over budget.
        drop_idx = next((i for i, m in enumerate(convo) if id(m) not in protected_ids), None)
        if drop_idx is None:
            break
        del convo[drop_idx]
        while drop_idx < len(convo) and convo[drop_idx].get("role") == "tool":
            del convo[drop_idx]

def _context_limit_error(status: int, text: str) -> bool:
    return status == 400 and "context" in text.lower()


async def _orchestrate(
    session_id: str, convo: list[dict[str, Any]], model: str, chat_mode: str
) -> AsyncIterator[dict[str, Any]]:
    """Yield the run's events. The last one is the model's final status or an error."""
    request = convo[-1]
    stalls = 0  # token-limit stops since the last step that worked
    compact_notified = False
    last_compact_chars = -1
    timeout = httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        while True:
            # Make room before the prompt gets too long for the model's context window.
            current_chars = _chars(convo)
            if current_chars > COMPACT_AT_CHARS and current_chars != last_compact_chars:
                if not compact_notified:
                    yield {"status_update": "Context is nearly full. Summarizing earlier steps and continuing..."}
                await _compact_context(convo, request, model, session_id=session_id)
                after_chars = _chars(convo)
                compact_notified = after_chars > COMPACT_AT_CHARS
                last_compact_chars = after_chars if after_chars >= current_chars else -1
            elif current_chars <= COMPACT_AT_CHARS:
                compact_notified = False
                last_compact_chars = -1
            payload = {
                "model": use_model(model),
                "messages": convo,
                "tools": ORCHESTRATOR_TOOLS,
                "stream": True,
            }
            round_content = ""
            round_tool_calls: list[dict[str, Any]] = []
            last_done = {"done": True, "done_reason": "stop"}
            last_done_reason = ""
            round_ok = False
            last_model_err = ""
            fatal_model_err = ""
            for attempt in range(4):
                round_content = ""
                round_tool_calls = []
                last_done = {"done": True, "done_reason": "stop"}
                last_done_reason = ""
                tool_by_index: dict[int, dict[str, Any]] = {}
                try:
                    async with client.stream("POST", f"{LM_STUDIO_URL}/v1/chat/completions", json=payload) as resp:
                        if resp.status_code != 200:
                            err = await resp.aread()
                            err_text = err.decode("utf-8", "replace")[:300]
                            if _context_limit_error(resp.status_code, err_text):
                                fatal_model_err = err_text
                                break
                            last_model_err = f"LM Studio error ({resp.status_code}): {err_text[:200]}"
                            raise httpx.HTTPError(last_model_err)
                        async for raw_line in resp.aiter_lines():
                            line = raw_line.strip()
                            if not line or line.startswith(":"):
                                continue
                            if line.startswith("data:"):
                                line = line[5:].strip()
                            if line == "[DONE]":
                                break
                            try:
                                chunk = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if chunk.get("error"):
                                raise httpx.HTTPError(f"LM Studio error: {chunk['error']}")
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            choice = choices[0]
                            if choice.get("finish_reason"):
                                last_done_reason = str(choice["finish_reason"])
                            delta = choice.get("delta") or {}
                            msg_delta: dict[str, Any] = {}
                            if delta.get("content"):
                                round_content += delta["content"]
                                msg_delta["content"] = delta["content"]
                            think = delta.get("reasoning_content") or delta.get("reasoning")
                            if think:
                                msg_delta["thinking"] = think
                            for tc in delta.get("tool_calls") or []:
                                idx = tc.get("index", len(tool_by_index))
                                entry = tool_by_index.setdefault(idx, {
                                    "id": tc.get("id") or f"call_{idx}",
                                    "type": tc.get("type") or "function",
                                    "function": {"name": "", "arguments": ""},
                                })
                                if tc.get("id"):
                                    entry["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    entry["function"]["name"] += fn["name"]
                                if fn.get("arguments"):
                                    entry["function"]["arguments"] += fn["arguments"]
                            if msg_delta:
                                yield {"message": msg_delta}
                    round_tool_calls = [entry for _, entry in sorted(tool_by_index.items())]
                    last_done_reason = last_done_reason or ("tool_calls" if round_tool_calls else "stop")
                    last_done = {"done": True, "done_reason": last_done_reason}
                    round_ok = True
                    break
                except httpx.HTTPError as exc:
                    last_model_err = str(exc)
                    wait_s = 3 * (2 ** attempt)
                    yield {"status_update": f"LM Studio hiccup ({attempt + 1}/4). Retrying in {wait_s}s..."}
                    await asyncio.sleep(wait_s)

            if fatal_model_err:
                yield {"error": (
                    f"LM Studio rejected the request: {fatal_model_err} "
                    f"Raise the loaded model's context length (for example: lms load {model} --context-length 32768) "
                    "or start a shorter chat."
                )}
                return
            if not round_ok:
                yield {"error": f"Cannot reach local LM Studio after 4 retries: {last_model_err}"}
                return

            if not round_tool_calls:
                if last_done_reason == "length" and stalls < MAX_STALLS:
                    stalls += 1
                    if round_content:
                        convo.append({"role": "assistant", "content": round_content})
                    yield {"status_update": "Hit the token limit mid-turn. Summarizing earlier steps and continuing..."}
                    await _compact_context(convo, request, model, session_id=session_id)
                    convo.append({
                        "role": "user",
                        "content": (
                            "[System] Your previous response hit the token limit before finishing. "
                            "Keep your reasoning very brief, call your next required tool directly (e.g. merge_worker, write_file, or spawn_worker), and continue."
                        ),
                    })
                    continue
                with wk.SESSIONS_LOCK:
                    active_now = {
                        k: s for k, s in wk.SESSIONS.items()
                        if s is not None and s.session_id == session_id and s.status in ("running", "waiting", "queued")
                    }
                if not active_now:
                    if last_done_reason == "length":
                        yield {"status_update": f"Stopped after hitting the token limit {stalls + 1} times without completing a step."}
                    yield last_done
                    return
                if round_content:
                    convo.append({"role": "assistant", "content": round_content})
                    yield {"message": {"content": "\n\n"}}
                yield {"status_update": f"Waiting for {len(active_now)} running subagent(s) to finish ({', '.join(sorted(active_now))})..."}
                tracked = set(active_now.keys())
                finished_notes: list[str] = []
                stalls = 0
                while tracked:
                    await asyncio.sleep(2)
                    done_now: list[str] = []
                    wk.drain_queue()
                    with wk.SESSIONS_LOCK:
                        for w_name in list(tracked):
                            sess = wk.SESSIONS.get(w_name)
                            if sess is not None and sess.status not in ("running", "waiting", "queued"):
                                code = sess.exit_code if sess is not None else 0
                                done_now.append(w_name)
                                status_lbl = "finished" if code == 0 else f"exited with error ({code})"
                                finished_notes.append(f"{w_name} ({status_lbl})")
                    for w_name in done_now:
                        tracked.discard(w_name)
                        yield {"status_update": f"Subagent `{w_name}` finished."}
                convo.append({
                    "role": "user",
                    "content": (
                        f"[System] All active subagents in this wave finished: {', '.join(finished_notes)}. "
                        "Merge their branches with merge_worker, write a brief incremental progress update for the user summarizing what they found, "
                        "and automatically continue to the next wave until the overall goal is complete."
                    ),
                })
                continue

            convo.append({"role": "assistant", "content": round_content, "tool_calls": round_tool_calls})
            for tc in round_tool_calls:
                fn = tc.get("function") or {}
                t_name = str(fn.get("name", ""))
                t_args = fn.get("arguments") or {}
                if isinstance(t_args, str):
                    try:
                        t_args = json.loads(t_args)
                    except json.JSONDecodeError:
                        t_args = {}
                yield {"tool_call": {"name": t_name, "args": t_args}}
                result = await _in_thread(_execute_tool, t_name, t_args, session_id, chat_mode)
                if not result.get("error"):
                    stalls = 0
                yield {"tool_result": {"name": t_name, "result": result}}
                status_msg = _status_line(t_name, t_args, result, chat_mode)
                if status_msg:
                    yield {"status_update": status_msg}
                convo.append({"role": "tool", "tool_call_id": tc.get("id", ""), "name": t_name, "content": json.dumps(result)})


async def start_run(body: dict[str, Any]) -> StreamingResponse:
    """Start the Orchestrator as a server task and stream it. The run goes on if the browser leaves."""
    session_id = body.get("session_id", "default")
    if not isinstance(session_id, str) or not session_id.strip() or not SESSION_ID_RE.match(session_id.strip()):
        session_id = "default"
    else:
        session_id = session_id.strip()

    requested_model_id = body.get("model", DEFAULT_LIGHT_MODEL)
    model_id = requested_model_id
    chat_mode = body.get("mode", "light")
    if not isinstance(chat_mode, str) or chat_mode not in ("light", "overnight"):
        chat_mode = "light"
    ensured = await asyncio.to_thread(lm_studio.ensure_model, model_id)
    if isinstance(ensured, dict) and ensured.get("model"):
        model_id = str(ensured["model"])
    model = await asyncio.to_thread(require_model, model_id)

    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list")

    clean_messages: list[dict[str, str]] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Each message must be an object")
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise HTTPException(status_code=400, detail="Messages must have role user|assistant and string content")
        if content.strip():
            clean_messages.append({"role": role, "content": content})
    if not clean_messages:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    clean_messages = fit_history(clean_messages)

    system_parts = [
        f"You are the Orchestrator inside Kayne's Factory (session: {session_id}, active mode: {chat_mode}), a local-first autonomous multi-agent workspace. "
        "All files for this session live directly in your session workspace via list_files, read_file(path), and write_file(path, content). "
        "You also have: spawn_worker (launches sandboxed subagents in isolated git worktrees, scaling to your local hardware), "
        "wait_for_workers, merge_worker (merges a finished subagent branch into main and cleans its worktree and branch), "
        "list_workers, read_board, post_board, and web_search. "
        "INTAKE COMPLETE: Clarifying questions were already gathered from the user upfront. Do NOT ask more clarifying questions—execute autonomously right away. "
        "INCREMENTAL UPDATES: After every wave or milestone, ALWAYS send a concise, plain-English progress update message to the user summarizing what just finished, key findings, and what you are launching next. "
        "KEEP GOING UNTIL DONE: After spawning subagents, wait for them, merge their work, review their outputs, and automatically proceed to the next wave until the entire goal is finished. "
        "ERROR RECOVERY: If any tool returns an error or any subagent exits with a non-zero exit_code, do NOT stop. Inspect the error, merge any partial checkpointed work if useful, respawn or adjust the task, and keep going. "
        "Post major milestones to this session's message board with post_board so subagents stay aligned."
    ]
    role_lines = [
        "ROLES: you can assign a fixed role to each spawn_worker call, or omit it for an ad-hoc general worker. "
        "scout = breadth research (light default); analyst = one-thread deep dive (light); "
        "planner = plan or directions; it may spawn scouts/analysts/creators (overnight); "
        "creator = artifacts or 3-6 divergent concepts (overnight); critic = steelman and stress-test (overnight); "
        "synthesizer = final merged deliverable (overnight). The roster is fixed but you choose which roles run, "
        "how many, and in what waves from the findings. Do not spawn all roles for a trivial question. "
        "Always give each worker an explicit output file path."
    ]
    try:
        installed_models = [m["id"] for m in load_models() if m.get("installed") is not False]
    except Exception:
        installed_models = []
    model_lines = [
        f"MODELS: installed chat models: {', '.join(installed_models) or 'unknown'}; "
        f"light default {DEFAULT_MODELS['light']}; overnight default {DEFAULT_MODELS['overnight']}. "
        "Pass model only to override the mode default, and keep mode matched to model size because mode "
        "drives the hardware budget. For ideation, diversify deliberately when the budget allows: run at "
        "least one Creator or the Critic on a different installed model family from the main Creator so the "
        "swarm does not share one model's blind spots. For ideation, keep the first Creator pass blind "
        "(do not paste one worker's conclusions or your preferred thesis into another worker's brief); "
        "pool ideas only after they exist, then critique and synthesize."
    ]
    plan_lines = [
        "PLANNING: For multi-wave research or ideation requests, call propose_plan first with the top-level steps "
        "you intend (name, role, focused task brief with an output path, optional mode/model), then spawn the "
        "approved steps. The user can edit or reject the plan in the Swarm tab. Skip propose_plan for simple "
        "requests. For ideation, a typical approved shape is Scouts/Analysts, then 2 or more independent Creators "
        "on different briefs (and different installed models when the budget allows), then Critic, then Synthesizer; "
        "for research, Scout then Analyst then Synthesizer."
    ]
    system_parts.extend(role_lines + model_lines + plan_lines)
    est = hardware.estimate_workers(chat_mode)
    gpu = est["gpu_util_pct"]
    ram = est["ram_free_pct"]
    gpu_text = f"{gpu:g}%" if isinstance(gpu, (int, float)) else "unknown"
    ram_text = f"{ram:g}% free" if isinstance(ram, (int, float)) else "unknown"
    system_parts.append(
        f"HARDWARE BUDGET: {chat_mode} mode allows up to {est['budget_pct']:g}% of this Mac's GPU/RAM budget, "
        f"so at most {est['max_workers']} concurrent subagent workers are allowed right now "
        f"(GPU {gpu_text}, RAM {ram_text}, LM Studio parallel slots {est['parallel_slots']}; "
        f"limiting factor: {est.get('limiting_factor', 'unknown')} - {est.get('limiting_detail', '')}). "
        "If you spawn more than that, extra workers are queued automatically and start as slots free; "
        "you can call wait_for_workers to wait for them."
    )
    ctx = body.get("context")
    if ctx is not None:
        if not isinstance(ctx, dict) or not isinstance(ctx.get("path"), str):
            raise HTTPException(status_code=400, detail="Invalid context object")
        c_path = ctx["path"].lstrip("/")
        target = safe_session_file_path(session_id, c_path, must_exist=True)
        with open(target, "rb") as f:
            file_text = f.read(32 * 1024).decode("utf-8", errors="replace")
        system_parts.append(f"Attached session file ({c_path}):\n\n{file_text}")

    convo: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system_parts)}, *clean_messages]

    run = OrchestratorRun(session_id, clean_chat(raw_messages))
    if isinstance(ensured, dict) and ensured.get("reused_loaded_model"):
        run._updates.append(
            f"Model '{requested_model_id}' wasn't loaded; reusing already-loaded model '{model_id}'."
        )
    with wk.ORCHESTRATOR_LOCK:
        if wk.ACTIVE_RUN is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Orchestrator '{wk.ACTIVE_RUN.session_id}' is already running. Stop it before starting another session.",
            )
        wk.ACTIVE_RUN = run
        run.start(_orchestrate(session_id, convo, model, chat_mode))
    return StreamingResponse(run.watch(), media_type="application/x-ndjson")


async def attach_run(session_id: str) -> StreamingResponse:
    """Stream the session's saved chat, then its active run if it has one."""
    with wk.ORCHESTRATOR_LOCK:
        run = wk.ACTIVE_RUN
    if run is not None and run.session_id == session_id:
        return StreamingResponse(run.watch(attach=True), media_type="application/x-ndjson")
    data = await asyncio.to_thread(read_session, session_id)
    line = {"history": data["messages"], "active": False, "interrupted": bool(data.get("running"))}
    return StreamingResponse(iter([json.dumps(line) + "\n"]), media_type="application/x-ndjson")
