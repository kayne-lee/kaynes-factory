"""Orchestrator tool schema, execution, start-of-session intake questions, streaming auto-continue loop, and compaction."""

import asyncio
import importlib.util
import json
import os
import re
import threading
import time
from typing import Any

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from config import (
    DEFAULT_LIGHT_MODEL,
    DEFAULT_OLLAMA_MODEL,
    FRAMEWORK_ROOT,
    MAX_CHAT_BYTES,
    MAX_CHAT_MESSAGES,
    MAX_FILE_BYTES,
    OLLAMA_URL,
    SESSION_ID_RE,
    list_session_files,
    load_models,
    safe_session_file_path,
)
from sessions import append_board_entry, read_board_text, record_session_worker
import workers as wk

ORCHESTRATOR_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "spawn_worker",
            "description": "Spawn a sandboxed subagent worker in an isolated git worktree to execute a task in parallel (scales to your local hardware).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Lowercase worker name (letters, numbers, hyphens, max 32 chars)."},
                    "task": {"type": "string", "description": "Clear, self-contained task prompt for the worker."},
                    "mode": {"type": "string", "enum": ["light", "overnight"]},
                },
                "required": ["name", "task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workers",
            "description": "List all swarm workers, their running/exited status, changed file counts, and latest output.",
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
            "description": "Read a file from this session's workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative file path inside this session (e.g. tracker.md)."}},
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

    models = {m["id"]: m["ollama_name"] for m in load_models()}
    ollama_model = models.get(model_id, DEFAULT_OLLAMA_MODEL)
    questions: list[dict[str, Any]] = []

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": ollama_model,
                    "stream": False,
                    "think": False,
                    "format": "json",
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
                    "options": {"num_ctx": 4096, "num_predict": 512},
                },
            )
            if resp.status_code == 200:
                raw = ((resp.json().get("message") or {}).get("content") or "").strip()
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
        nm = t_args.get("name", "worker")
        md = t_args.get("mode") or chat_mode
        return f"Spawned worker `{nm}` ({md} mode)."
    if tool == "wait_for_workers":
        ws = res.get("workers") or []
        running = [w["name"] for w in ws if (w.get("session") or {}).get("status") == "running"]
        if running:
            return f"Workers update: {len(running)} still running ({', '.join(running)})."
        return "All active workers have finished."
    if tool == "merge_worker":
        return f"Merged `{t_args.get('name', 'worker')}` into main and cleaned up its branch."
    if tool == "write_file":
        return f"Saved `{str(t_args.get('path', '')).lstrip('/')}`."
    if tool == "post_board":
        return "Posted a progress update to the Board."
    if tool == "web_search":
        return f"Searched the web for \"{str(t_args.get('query', ''))[:80]}\"."
    return None


def _execute_tool(name: str, args: dict[str, Any], session_id: str, chat_mode: str) -> dict[str, Any]:
    try:
        if name == "spawn_worker":
            w_name = str(args.get("name", "")).strip().lower()
            w_task = str(args.get("task", "")).strip()
            w_mode = str(args.get("mode") or chat_mode).strip().lower()
            if w_mode not in ("light", "overnight"):
                w_mode = chat_mode
            if not w_task:
                return {"error": "task is required"}
            full_task = (
                f"{w_task}\n\n"
                f"Save all output files inside `sessions/{session_id}/files/` in this git worktree, then git add and git commit."
            )
            res = wk.start_worker_session(w_name, w_mode, "", full_task, session_id=session_id)
            record_session_worker(session_id, w_name)
            return res
        if name == "list_workers":
            return {"workers": wk.list_workers()}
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
            with open(target, "rb") as f:
                return {"content": f.read(32 * 1024).decode("utf-8", errors="replace")}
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
            spec = importlib.util.spec_from_file_location("factory_worker", os.path.join(FRAMEWORK_ROOT, "swarm", "worker.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.web_search(str(args.get("query", "")))
        if name == "wait_for_workers":
            timeout_s = max(5, min(int(args.get("timeout_sec", 90) or 90), 120))
            deadline = time.time() + timeout_s
            with wk.SESSIONS_LOCK:
                initial_running = {k for k, s in wk.SESSIONS.items() if s is not None and s.status == "running"}
            if not initial_running:
                return {"status": "no_running_workers", "workers": wk.list_workers()}
            while time.time() < deadline:
                time.sleep(2)
                with wk.SESSIONS_LOCK:
                    now_running = {k for k, s in wk.SESSIONS.items() if s is not None and s.status == "running"}
                if len(now_running) < len(initial_running):
                    break
            return {"status": "updated", "workers": wk.list_workers()}
        if name == "merge_worker":
            w_name = str(args.get("name", "")).strip().lower()
            _code, payload = wk.merge_worker_branch(w_name, session_id=session_id, auto_commit_dirty=True)
            return payload
        if name == "read_board":
            return {"board": read_board_text(session_id) or "(empty)"}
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
    models = {m["id"]: m["ollama_name"] for m in load_models()}
    if not isinstance(model_id, str) or model_id not in models:
        raise HTTPException(status_code=400, detail="Unknown local model")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or len(raw_messages) < 3:
        raise HTTPException(status_code=400, detail="Need at least 3 messages to compact")
    keep_recent = raw_messages[-4:]
    older = raw_messages[:-4] if len(raw_messages) > 4 else raw_messages[:-1]
    transcript = "\n\n".join(
        f"{m.get('role', 'user')}: {str(m.get('content', ''))[:3000]}"
        for m in older
        if isinstance(m, dict)
    )
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": models[model_id],
                    "stream": False,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Compact this chat session into a concise Markdown summary capturing the user's goal, intake answers, decisions made, files created, and current swarm status so the conversation can continue seamlessly.",
                        },
                        {"role": "user", "content": transcript[:24000]},
                    ],
                    "options": {"num_ctx": 8192},
                },
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Ollama error ({resp.status_code})")
            summary = (resp.json().get("message") or {}).get("content", "").strip()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach Ollama: {exc}")
    compacted_messages = [
        {"role": "assistant", "content": f"### Session Summary (Compacted)\n\n{summary}"},
        *[{"role": m["role"], "content": str(m["content"])} for m in keep_recent if isinstance(m, dict) and m.get("role") in ("user", "assistant")],
    ]
    return {"message": f"Compacted {len(raw_messages)} messages to {len(compacted_messages)}", "messages": compacted_messages}


def build_chat_stream(request: Request, body: dict[str, Any]) -> StreamingResponse:
    session_id = body.get("session_id", "default")
    if not isinstance(session_id, str) or not session_id.strip() or not SESSION_ID_RE.match(session_id.strip()):
        session_id = "default"
    else:
        session_id = session_id.strip()

    model_id = body.get("model", DEFAULT_LIGHT_MODEL)
    chat_mode = body.get("mode", "light")
    if not isinstance(chat_mode, str) or chat_mode not in ("light", "overnight"):
        chat_mode = "light"
    if not isinstance(model_id, str):
        raise HTTPException(status_code=400, detail="Invalid model")

    models = {m["id"]: m["ollama_name"] for m in load_models()}
    if model_id not in models:
        raise HTTPException(status_code=400, detail="Unknown local model")
    ollama_model = models[model_id]

    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages or len(raw_messages) > MAX_CHAT_MESSAGES:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list (max 100)")

    clean_messages: list[dict[str, str]] = []
    total_bytes = 0
    for item in raw_messages:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Each message must be an object")
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise HTTPException(status_code=400, detail="Messages must have role user|assistant and string content")
        total_bytes += len(content.encode("utf-8"))
        if total_bytes > MAX_CHAT_BYTES:
            raise HTTPException(status_code=413, detail="Chat history too large")
        clean_messages.append({"role": role, "content": content})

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

    stop_ev = threading.Event()
    with wk.ORCHESTRATOR_LOCK:
        if wk.ACTIVE_ORCHESTRATOR is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Orchestrator '{wk.ACTIVE_ORCHESTRATOR}' is already running. Stop it before starting another session.",
            )
        wk.ACTIVE_ORCHESTRATOR = session_id
        wk.STOP_EVENTS[session_id] = stop_ev

    async def gen():
        length_recoveries = 0
        try:
            timeout = httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                while True:
                    if stop_ev.is_set() or await request.is_disconnected():
                        return
                    if len(convo) > 30:
                        convo[:] = [convo[0], convo[1], *convo[-24:]]
                    payload = {
                        "model": ollama_model,
                        "messages": convo,
                        "tools": ORCHESTRATOR_TOOLS,
                        "stream": True,
                        "options": {"num_ctx": 32768},
                    }
                    round_content = ""
                    round_tool_calls: list[dict[str, Any]] = []
                    last_done_line = ""
                    last_done_reason = ""
                    round_ok = False
                    last_ollama_err = ""
                    for attempt in range(4):
                        if stop_ev.is_set() or await request.is_disconnected():
                            return
                        round_content = ""
                        round_tool_calls = []
                        last_done_line = ""
                        last_done_reason = ""
                        try:
                            async with client.stream("POST", f"{OLLAMA_URL}/api/chat", json=payload) as resp:
                                if resp.status_code != 200:
                                    err = await resp.aread()
                                    last_ollama_err = f"Ollama error ({resp.status_code}): {err.decode('utf-8', 'replace')[:200]}"
                                    raise httpx.HTTPError(last_ollama_err)
                                async for line in resp.aiter_lines():
                                    if stop_ev.is_set():
                                        return
                                    if not line:
                                        continue
                                    try:
                                        chunk = json.loads(line)
                                    except json.JSONDecodeError:
                                        continue
                                    msg = chunk.get("message") or {}
                                    if msg.get("content"):
                                        round_content += msg["content"]
                                    if msg.get("tool_calls"):
                                        round_tool_calls.extend(msg["tool_calls"])
                                    if chunk.get("done"):
                                        last_done_line = line
                                        last_done_reason = str(chunk.get("done_reason") or "")
                                        continue
                                    yield line + "\n"
                            round_ok = True
                            break
                        except httpx.HTTPError as exc:
                            last_ollama_err = str(exc)
                            wait_s = 3 * (2 ** attempt)
                            yield json.dumps({"status_update": f"Ollama hiccup ({attempt + 1}/4). Retrying in {wait_s}s..."}) + "\n"
                            await asyncio.sleep(wait_s)

                    if not round_ok:
                        yield json.dumps({"error": f"Cannot reach local Ollama after 4 retries: {last_ollama_err}"}) + "\n"
                        return

                    if not round_tool_calls:
                        if last_done_reason == "length" and length_recoveries < 3:
                            length_recoveries += 1
                            if round_content:
                                convo.append({"role": "assistant", "content": round_content})
                            if len(convo) > 10:
                                convo[:] = [convo[0], convo[1], *convo[-8:]]
                            yield json.dumps({"status_update": f"Hit token limit mid-turn. Compacting context and continuing ({length_recoveries}/3)..."}) + "\n"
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
                                if s is not None and s.session_id == session_id and s.status == "running"
                            }
                        if not active_now:
                            yield (last_done_line or json.dumps({"done": True})) + "\n"
                            return
                        if round_content:
                            convo.append({"role": "assistant", "content": round_content})
                            yield json.dumps({"message": {"content": "\n\n"}}) + "\n"
                        yield json.dumps({"status_update": f"Waiting for {len(active_now)} running subagent(s) to finish ({', '.join(sorted(active_now))})..."}) + "\n"
                        tracked = set(active_now.keys())
                        finished_notes: list[str] = []
                        while tracked:
                            if stop_ev.is_set() or await request.is_disconnected():
                                return
                            await asyncio.sleep(2)
                            done_now: list[str] = []
                            with wk.SESSIONS_LOCK:
                                for w_name in list(tracked):
                                    sess = wk.SESSIONS.get(w_name)
                                    if sess is None or sess.status != "running":
                                        code = sess.exit_code if sess is not None else 0
                                        done_now.append(w_name)
                                        status_lbl = "finished" if code == 0 else f"exited with error ({code})"
                                        finished_notes.append(f"{w_name} ({status_lbl})")
                            for w_name in done_now:
                                tracked.discard(w_name)
                                yield json.dumps({"status_update": f"Subagent `{w_name}` finished."}) + "\n"
                        convo.append({
                            "role": "user",
                            "content": (
                                f"[System] All active subagents in this wave finished: {', '.join(finished_notes)}. "
                                "Merge their branches with merge_worker, write a brief incremental progress update for the user summarizing what they found, "
                                "and automatically continue to the next wave until the overall goal is complete."
                            ),
                        })
                        continue

                    length_recoveries = 0
                    convo.append({"role": "assistant", "content": round_content, "tool_calls": round_tool_calls})
                    for tc in round_tool_calls:
                        if stop_ev.is_set() or await request.is_disconnected():
                            return
                        fn = tc.get("function") or {}
                        t_name = str(fn.get("name", ""))
                        t_args = fn.get("arguments") or {}
                        if isinstance(t_args, str):
                            try:
                                t_args = json.loads(t_args)
                            except json.JSONDecodeError:
                                t_args = {}
                        yield json.dumps({"tool_call": {"name": t_name, "args": t_args}}) + "\n"
                        result = await asyncio.to_thread(_execute_tool, t_name, t_args, session_id, chat_mode)
                        yield json.dumps({"tool_result": {"name": t_name, "result": result}}) + "\n"
                        status_msg = _status_line(t_name, t_args, result, chat_mode)
                        if status_msg:
                            yield json.dumps({"status_update": status_msg}) + "\n"
                        convo.append({"role": "tool", "name": t_name, "content": json.dumps(result)})
        except httpx.HTTPError as exc:
            yield json.dumps({"error": f"Cannot reach local Ollama at {OLLAMA_URL}: {exc}"}) + "\n"
        finally:
            with wk.ORCHESTRATOR_LOCK:
                if wk.ACTIVE_ORCHESTRATOR == session_id:
                    wk.ACTIVE_ORCHESTRATOR = None
                wk.STOP_EVENTS.pop(session_id, None)
            threading.Thread(target=wk.unload_idle_ollama_models, daemon=True).start()

    return StreamingResponse(gen(), media_type="application/x-ndjson")
