# Roles, models, nested delegation, and swarm graph implementation plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement issue #92: fixed role templates with per-spawn model overrides, a live role-coloured swarm graph, Planner-led nested delegation, and a plan preview gate.

**Architecture:** Roles are configuration in `ui/roles.py`; workers stay one-shot sandboxed processes. Metadata (`role`, `parent`, `model`, `plan`) lives in session records. The graph is a vanilla-JS view over `/api/state` + session data. Nested spawning uses a per-worker file control directory and broker thread, with child branches based on the parent branch and merged back into it. The plan gate blocks the Orchestrator tool thread on an event until the UI approves/rejects.

**Spec:** https://github.com/kayne-lee/kaynes-factory/issues/92 (body copied in session notes)

## Global Constraints

- No new dependencies; vanilla JS with strict CSP; no em/en dashes in UI copy.
- Do not publish (`git push`), do not commit secrets; stay on `worker/roles-graph`.
- Backward compatibility: legacy session records without metadata render as `general`/`orchestrator`.
- Existing test suites (`tests/test_core.py`, `test_ui.sh`, `test_ui_logic.mjs`, `test_sandbox.sh`, `test_evals.sh`, `test_swarm.py`, `test_pre_commit.sh`) must keep passing.
- Hardware budget math unchanged; waiting parents excluded from active count only.

## Review Focus

- Model override validation must reject unknown/uninstalled/embedding models and never let a bad id reach `spawn.sh`.
- Legacy `/api/state` consumers and the fake DOM in `tests/test_ui_logic.mjs` must keep working when new fields are absent.
- Graph must not rely on colour alone, must keep focus when re-rendering, and must avoid innerHTML injection of worker/task text.
- Control-dir broker must not allow cross-worker or arbitrary-path access; sandbox test must prove the server API stays unreachable.
- Plan waiter must release on stop, timeout, reject, and server shutdown; never hang the Orchestrator run.

---

### Task 1: Role templates and model metadata (Phase 0)

**Files:**
- Create: `ui/roles.py`
- Modify: `ui/sessions.py`, `ui/workers.py`, `ui/orchestrator.py`, `ui/server.py`, `ui/static/app.js`, `ui/static/styles.css`
- Tests: `tests/test_core.py`, `tests/test_ui_logic.mjs`

**Interfaces:**
- `ROLES: dict[str, dict]` with `label`, `color`, `default_mode`, `can_spawn`, `prompt`; `GENERAL_ROLE = "general"`; `role_config(role)`, `public_roles()`, `compose_role_task(role, brief)`.
- `sessions.record_session_worker(sid, worker, meta=None)` stores `worker_meta[worker]`, `worker_meta(sid)` reads it.
- `workers.start_worker_session(worker, mode="light", model="", task="", session_id="", role="general", parent="orchestrator")`; `WorkerSession` records role/parent/model; `to_dict()` exposes them; completed records include them.
- `orchestrator` `spawn_worker` schema gains `role`/`model`; `_execute_tool` validates/resolves/composes; system prompt lists roles + installed chat models + model-diversity guidance.
- `/api/state` adds `roles`, `plan` (null until Phase 3), and live sessions already carry role/parent/model.

Steps:
- [ ] Write failing tests for `roles` schema/composition, metadata persistence, model resolution/rejection.
- [ ] Implement `ui/roles.py` with six roles + general, prompts following creativity guidance.
- [ ] Update sessions/workers/orchestrator/server/app cards; run tests.
- [ ] Commit Phase 0.

### Task 2: Live swarm graph (Phase 1)

**Files:**
- Create: `ui/static/graph.js`
- Modify: `ui/index.html`, `ui/static/app.js`, `ui/static/styles.css`, `ui/server.py` (`roles` in state)
- Tests: `tests/test_ui_logic.mjs`, `tests/test_ui.sh`

**Interfaces:**
- `window.SwarmGraph.buildModel(state, session) -> {nodes, edges}`; `render(container, model, opts)` builds accessible buttons/edges; callbacks `onOpenNode(name)`.
- Swarm tab has `#swarm-view-graph` / `#swarm-view-list` toggle, `#swarm-graph`, existing `#agent-cards`.

Steps:
- [ ] Extend fake DOM / write failing tests for graph model statuses, roles, edges, toggle, drawer click.
- [ ] Implement graph.js + app integration + styles (glow, pulse, waiting, dashed planned, reduced-motion, focus preservation).
- [ ] Run `node tests/test_ui_logic.mjs` and `bash tests/test_ui.sh`; commit Phase 1.

### Task 3: Planner-led nested delegation (Phase 2)

**Files:**
- Create: `ui/broker.py`
- Modify: `swarm/spawn.sh`, `swarm/worker.py`, `ui/workers.py`, `ui/sessions.py`, `ui/orchestrator.py`, `ui/server.py`, `.gitignore`
- Tests: `tests/test_core.py`, `tests/test_sandbox.sh`, `tests/test_swarm.py`

**Interfaces:**
- `spawn.sh --base <HEAD|worker/name>`, control dir `sessions/<sid>/.control/<worker>/`, env `FACTORY_CONTROL_DIR`, `FACTORY_CAN_SPAWN`, `FACTORY_ROLE`, `FACTORY_PARENT`, `FACTORY_DEPTH`.
- `workers.start_worker_session(..., parent=...)`; worker tools `spawn_worker`/`list_children`/`wait_for_children`/`merge_child`; `broker` handles request files.
- `WorkerSession.status` adds `waiting`; active count = `None` + `running`; wait helpers include waiting; stop cascades; `merge_child` merges into parent worktree with abort on conflict.

Steps:
- [ ] Write failing tests for broker validation, depth/child limits, waiting budget exclusion, parent merge/conflict, sandbox isolation.
- [ ] Implement spawn.sh control dir/base + broker + worker tools + merge/stop/wait changes.
- [ ] Extend scripted `test_swarm.py` end-to-end nested flow; run all suites; commit Phase 2.

### Task 4: Plan preview gate (Phase 3)

**Files:**
- Modify: `ui/orchestrator.py`, `ui/sessions.py`, `ui/server.py`, `ui/static/app.js`, `ui/static/graph.js`, `ui/static/styles.css`, `ui/index.html`
- Tests: `tests/test_core.py`, `tests/test_ui.sh`, `tests/test_ui_logic.mjs`

**Interfaces:**
- Orchestrator tool `propose_plan({steps:[{name, role, task, mode?, model?}]})`; session `plan`; `worker_briefs` etc.
- `POST /api/plan {session_id, action: approve|reject, steps?}`; waiter event released by approve/reject/timeout/stop.
- UI plan editor in Swarm tab with approve/edit/reject and dashed planned nodes.

Steps:
- [ ] Write failing tests for validation, approve/edit/reject/timeout/stop, endpoint auth, UI plan panel.
- [ ] Implement waiter/persistence/endpoints/UI; run suites; commit Phase 3.

### Task 5: Docs and final verification (Phase 4)

- [ ] Update `README.md` (roles, modes/models, override rules, nested limits, plan timeout env, graph legend, creativity section, unsupported).
- [ ] Update CI compile list for new modules; run all suites; independent subagent review; fix findings; commit.

## Self-Review

- Spec coverage: sections 1, 1b, 2, 3, 4, 5, 6 each map to Tasks 1–4; docs/process to Task 5.
- Types: roles/public roles and metadata keys (`role`, `parent`, `model`, `plan.status`) are consistent across backend, UI, tests.
- Review focus tests assigned: model validation Task 1; legacy/state UI Task 1/2; graph accessibility Task 2; broker isolation Task 3; plan release Task 4.
