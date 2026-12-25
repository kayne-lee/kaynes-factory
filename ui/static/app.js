const TOKEN = document.querySelector('meta[name="factory-token"]')?.content || "";
const SESSIONS_STORAGE_KEY = "kaynes_factory_sessions_v1";
const LEGACY_CHAT_KEY = "kaynes_factory_chat_v1";

let state = { files: [], workers: [], live_sessions: [], models: [], default_models: {}, worker_estimates: {}, mode_budgets: {}, hardware: null, active_coordinator: null, roles: {}, plan: null };
let mode = "light";
let activeInsp = "swarm";
let swarmView = "graph";
let planDraft = null;
let planDraftKey = "";
const INSPECTOR_WIDTH_KEY = "kaynes_factory_inspector_width_v1";
const INSPECTOR_MIN_WIDTH = 280;
const INSPECTOR_MAX_WIDTH = 760;
const INSPECTOR_DEFAULT_WIDTH = 344;
let inspectorWidth = INSPECTOR_DEFAULT_WIDTH;
let inspectorPreferredWidth = INSPECTOR_DEFAULT_WIDTH;
let inspectorRenderRaf = null;
let sessions = [];
let currentSessionId = null;
let chatHistory = [];
let attachedFile = null;
let chatStreaming = false;
let intakePending = false;
let chatAbort = null;
let autoScrollChat = true;
let autoResumeCount = 0;

let drawerWorker = null;
let drawerView = "info";
let drawerFile = null;
let fileEditing = false;
let openMenuSessionId = null;

let term = null;
let fitAddon = null;
let termWs = null;

const chatScroller = document.getElementById("chat-messages");
chatScroller.addEventListener("scroll", () => {
  autoScrollChat = (chatScroller.scrollHeight - chatScroller.scrollTop - chatScroller.clientHeight) < 48;
}, { passive: true });
function maybeScrollChat() {
  if (autoScrollChat) chatScroller.scrollTop = chatScroller.scrollHeight;
}

const toastEl = document.getElementById("toast");
let toastTimer = null;
function notify(msg) {
  toastEl.textContent = msg;
  toastEl.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove("show"), 2500);
}

async function apiPost(url, payload) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Factory-Token": TOKEN },
    body: JSON.stringify(payload)
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.error || `Request failed (${res.status})`);
  return data;
}

// Keep the chat body under the server's 8MB request cap without dropping the goal or newest messages.
const MAX_CHAT_MESSAGES = 500;
const MAX_CHAT_REQUEST_BYTES = 6 * 1024 * 1024;

function utf8Length(s) {
  let n = 0;
  for (const ch of s) {
    const c = ch.codePointAt(0);
    n += c < 0x80 ? 1 : c < 0x800 ? 2 : c < 0x10000 ? 3 : 4;
  }
  return n;
}

function truncateUtf8(s, maxBytes) {
  let n = 0, out = "";
  for (const ch of s) {
    const c = ch.codePointAt(0);
    const b = c < 0x80 ? 1 : c < 0x800 ? 2 : c < 0x10000 ? 3 : 4;
    if (n + b > maxBytes) break;
    out += ch;
    n += b;
  }
  return out;
}

function fitChat(messages, maxMessages = MAX_CHAT_MESSAGES, maxBytes = MAX_CHAT_REQUEST_BYTES) {
  if (!messages.length) return messages;
  const sizes = messages.map(m => utf8Length(String(m.content ?? "")));
  if (messages.length <= maxMessages && sizes.reduce((a, b) => a + b, 0) <= maxBytes) return messages;
  const lastSize = sizes[sizes.length - 1];
  let room = maxBytes - lastSize;
  if (room < 0 || messages.length === 1) return [messages[messages.length - 1]];
  const firstContent = truncateUtf8(String(messages[0].content ?? ""), room);
  room -= utf8Length(firstContent);
  let start = messages.length - 1;
  while (start > 1 && messages.length - start < maxMessages - 1 && sizes[start - 1] <= room) {
    start--;
    room -= sizes[start];
  }
  return [{ ...messages[0], content: firstContent }, ...messages.slice(start)];
}

function renderMarkdownInto(el, raw) {
  if (window.marked && window.DOMPurify) {
    el.className = "md-body";
    el.innerHTML = DOMPurify.sanitize(marked.parse(raw || "", { gfm: true, breaks: true }));
  } else {
    el.className = "msg-body";
    el.textContent = raw || "";
  }
}

// Rebuild an element only when its data changed, keeping keyboard focus on the same item.
function rebuild(box, data, build) {
  const sig = JSON.stringify(data);
  if (box.dataSig === sig) return;
  box.dataSig = sig;
  const key = box.contains(document.activeElement) && document.activeElement.dataset.key;
  box.innerHTML = "";
  build();
  if (key) (findKey(key, box) || box.querySelector("[data-key]"))?.focus({ preventScroll: true });
}

function findKey(key, root = document) {
  return [...root.querySelectorAll("[data-key]")].find(el => el.dataset.key === key);
}

function setMode(next) {
  mode = next;
  document.getElementById("mode-light").classList.toggle("active", mode === "light");
  document.getElementById("mode-overnight").classList.toggle("active", mode === "overnight");
  selectModel(state.default_models[mode]);
  renderHardwarePill();
}

function renderHardwarePill() {
  const el = document.getElementById("hardware-pill");
  if (!el) return;
  const est = state.worker_estimates?.[mode];
  if (!est) {
    el.textContent = "";
    el.title = "";
    return;
  }
  const label = mode === "light" ? "Light" : "Overnight";
  const gpu = est.gpu_util_pct == null ? "GPU ?" : `GPU ${Math.round(est.gpu_util_pct)}%`;
  const ram = est.ram_free_pct == null ? "RAM ?" : `RAM ${Math.round(est.ram_free_pct)}% free`;
  const running = est.running_workers ?? 0;
  const queued = est.queued_workers ?? 0;
  const limit = est.limiting_factor ? ` | limit: ${String(est.limiting_factor).replace(/_/g, " ")}` : "";
  const counts = queued > 0 ? `${running}/${est.max_workers} running, ${queued} queued` : `${running}/${est.max_workers} workers`;
  el.textContent = `${label} ${Math.round(est.budget_pct)}% | ${counts}${limit} | ${gpu} | ${ram}`;
  let title = `${label} mode allows up to ${Math.round(est.budget_pct)}% of GPU/RAM budget (max ${est.max_workers} workers; LM Studio parallel ${est.parallel_slots}).`;
  if (est.limiting_detail) title += ` Limiting factor: ${est.limiting_factor} (${est.limiting_detail}).`;
  if (Array.isArray(est.active_workers) && est.active_workers.length) title += ` Active: ${est.active_workers.join(", ")}.`;
  if (Array.isArray(est.queued_worker_names) && est.queued_worker_names.length) title += ` Queued: ${est.queued_worker_names.join(", ")}.`;
  title += " Set FACTORY_LIGHT_BUDGET or FACTORY_OVERNIGHT_BUDGET to change.";
  el.title = title;
}

function selectModel(id) {
  const sel = document.getElementById("model-select");
  if ([...sel.options].some(o => o.value === id)) sel.value = id;
}

function switchInsp(insp) {
  activeInsp = insp;
  document.querySelectorAll(".tab[data-insp]").forEach(b => b.classList.toggle("active", b.dataset.insp === insp));
  ["swarm", "files", "board"].forEach(k => {
    document.getElementById(`insp-${k}`).classList.toggle("hidden", k !== insp);
  });
  if (insp === "swarm") renderSwarm();
  if (insp === "board") loadBoard();
}

function setSwarmView(view) {
  swarmView = view === "list" ? "list" : "graph";
  const graphBtn = document.getElementById("swarm-view-graph");
  const listBtn = document.getElementById("swarm-view-list");
  if (graphBtn) {
    graphBtn.classList.toggle("active", swarmView === "graph");
    graphBtn.setAttribute("aria-pressed", String(swarmView === "graph"));
  }
  if (listBtn) {
    listBtn.classList.toggle("active", swarmView === "list");
    listBtn.setAttribute("aria-pressed", String(swarmView === "list"));
  }
  document.getElementById("swarm-graph-wrap")?.classList.toggle("hidden", swarmView !== "graph");
  document.getElementById("swarm-list-wrap")?.classList.toggle("hidden", swarmView !== "list");
  renderSwarm();
}

// Sessions (1 session = 1 Coordinator)
function makeSession(title = "New orchestrator", messages = []) {
  return { id: "s-" + Math.random().toString(36).slice(2, 9), title, messages, workers: [], completed_workers: [], worker_meta: {}, plan: null, intake_done: messages.length > 0 };
}

function currentSession() {
  return sessions.find(s => s.id === currentSessionId) || sessions[0];
}

function requestAutoTitle(sessionId, promptText) {
  apiPost("/api/sessions/title", {
    session_id: sessionId,
    prompt: promptText,
    model: document.getElementById("model-select").value
  }).then(data => {
    if (!data || !data.title) return;
    const target = sessions.find(x => x.id === sessionId);
    if (!target) return;
    target.title = data.title;
    if (currentSessionId === sessionId) {
      document.getElementById("session-crumb").textContent = target.title;
    }
    try { localStorage.setItem(SESSIONS_STORAGE_KEY, JSON.stringify({ currentSessionId, sessions })); } catch {}
    renderSessions();
  }).catch(() => {});
}

async function deleteSessionById(id) {
  const target = sessions.find(s => s.id === id);
  if (!target) return;
  if (chatStreaming && id === currentSessionId) {
    notify("Stop the active Orchestrator before deleting this session");
    return;
  }
  if (!confirm(`Delete "${target.title}" along with its chat history, workers, and session files?`)) return;
  try {
    const res = await apiPost("/api/sessions/delete", { id });
    sessions = sessions.filter(s => s.id !== id);
    if (currentSessionId === id) {
      if (!sessions.length) sessions = [makeSession("New orchestrator", [])];
      const cur = sessions[0];
      currentSessionId = cur.id;
      chatHistory = [...(cur.messages || [])];
      document.getElementById("session-crumb").textContent = cur.title;
      renderChatMessages();
      attachRun();
    }
    try { localStorage.setItem(SESSIONS_STORAGE_KEY, JSON.stringify({ currentSessionId, sessions })); } catch {}
    renderSessions();
    fetchState();
    const extra = (res.removed_artifacts?.length || 0) + (res.removed_workers?.length || 0);
    notify(extra ? `Deleted session and ${extra} tied items` : "Deleted session");
  } catch (err) {
    notify(err.message);
  }
}

function renameSessionById(id) {
  const target = sessions.find(s => s.id === id);
  if (!target) return;
  const next = prompt("Rename session", target.title);
  if (!next || !next.trim()) return;
  target.title = next.trim().slice(0, 60);
  if (currentSessionId === id) document.getElementById("session-crumb").textContent = target.title;
  apiPost("/api/sessions", { id: target.id, title: target.title }).catch(() => {});
  try { localStorage.setItem(SESSIONS_STORAGE_KEY, JSON.stringify({ currentSessionId, sessions })); } catch {}
  renderSessions();
}

function persistChat() {
  const s = currentSession();
  if (s) {
    s.messages = [...chatHistory];
    const needsAutoTitle = (s.title === "New orchestrator" || s.title === "Orchestrator 1" || s.title === "New coordinator" || s.title === "Coordinator 1") && chatHistory.length;
    if (needsAutoTitle) {
      const firstUser = chatHistory.find(m => m.role === "user");
      if (firstUser) {
        s.title = firstUser.content.trim().slice(0, 30) || "Orchestrator";
        requestAutoTitle(s.id, firstUser.content);
      }
    }
    document.getElementById("session-crumb").textContent = s.title;
    apiPost("/api/sessions", { id: s.id, title: s.title, messages: fitChat(s.messages), intake_done: Boolean(s.intake_done) })
      .then(res => {
        if (res?.session) {
          s.workers = res.session.workers || s.workers || [];
          s.completed_workers = res.session.completed_workers || s.completed_workers || [];
          renderFilesList();
        }
      })
      .catch(() => {});
  }
  try {
    localStorage.setItem(SESSIONS_STORAGE_KEY, JSON.stringify({ currentSessionId, sessions }));
  } catch {}
  renderSessions();
}

function renderSessions() {
  const list = document.getElementById("sessions-list");
  const isRunning = (s) => (chatStreaming && s.id === currentSessionId) || state.active_coordinator === s.id;
  const data = [currentSessionId, openMenuSessionId, sessions.map(s => [s.id, s.title, isRunning(s)])];
  rebuild(list, data, () => sessions.forEach(s => {
    const row = document.createElement("div");
    row.className = "session-row" + (s.id === currentSessionId ? " active" : "");

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "session-item";
    btn.dataset.key = `session:${s.id}`;
    const title = document.createElement("span");
    title.className = "truncate";
    title.textContent = s.title;
    btn.appendChild(title);
    if (isRunning(s)) {
      const dot = document.createElement("span");
      dot.className = "dot pulsing";
      btn.appendChild(dot);
    }
    btn.onclick = () => { openMenuSessionId = null; switchSession(s.id); };

    const menuBtn = document.createElement("button");
    menuBtn.type = "button";
    menuBtn.className = "session-menu-btn";
    menuBtn.title = "Session options";
    menuBtn.dataset.key = `menu:${s.id}`;
    menuBtn.setAttribute("aria-label", `Options for ${s.title}`);
    menuBtn.setAttribute("aria-expanded", String(openMenuSessionId === s.id));
    menuBtn.textContent = "...";
    menuBtn.onclick = (e) => {
      e.stopPropagation();
      openMenuSessionId = openMenuSessionId === s.id ? null : s.id;
      renderSessions();
    };

    row.append(btn, menuBtn);

    if (openMenuSessionId === s.id) {
      const pop = document.createElement("div");
      pop.className = "session-popover";
      pop.onclick = (e) => e.stopPropagation();

      const renBtn = document.createElement("button");
      renBtn.type = "button";
      renBtn.dataset.key = `rename:${s.id}`;
      renBtn.textContent = "Rename";
      renBtn.onclick = () => { closeSessionMenu(); renameSessionById(s.id); };

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "danger";
      delBtn.dataset.key = `delete:${s.id}`;
      delBtn.textContent = "Delete";
      delBtn.onclick = () => { closeSessionMenu(); deleteSessionById(s.id); };

      pop.append(renBtn, delBtn);
      row.appendChild(pop);
    }

    list.appendChild(row);
  }));
}

function closeSessionMenu() {
  const key = `menu:${openMenuSessionId}`;
  openMenuSessionId = null;
  renderSessions();
  findKey(key)?.focus();
}

function switchSession(id) {
  const target = sessions.find(s => s.id === id);
  if (!target) return;
  detachRun();
  intakePending = false;
  attachedFile = null;
  document.getElementById("context-pill").textContent = "No file attached";
  closeAgentDrawer();
  closeFileDrawer();
  currentSessionId = target.id;
  chatHistory = [...(target.messages || [])];
  document.getElementById("session-crumb").textContent = target.title;
  try { localStorage.setItem(SESSIONS_STORAGE_KEY, JSON.stringify({ currentSessionId, sessions })); } catch {}
  renderSessions();
  renderChatMessages();
  attachRun();
  fetchState();
  if (activeInsp === "board") loadBoard();
}

async function restoreChat() {
  try {
    const res = await fetch("/api/sessions");
    if (res.ok) {
      const data = await res.json();
      if (Array.isArray(data.sessions) && data.sessions.length) {
        sessions = data.sessions;
        currentSessionId = sessions[0].id;
        const last = JSON.parse(localStorage.getItem(SESSIONS_STORAGE_KEY) || "{}").currentSessionId;
        if (sessions.some(s => s.id === last)) currentSessionId = last;
      }
    }
  } catch {}

  if (!sessions.length) {
    try {
      const raw = localStorage.getItem(SESSIONS_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed.sessions) && parsed.sessions.length) {
          sessions = parsed.sessions;
          currentSessionId = parsed.currentSessionId || sessions[0].id;
        }
      }
      if (!sessions.length) {
        let legacy = [];
        const oldRaw = localStorage.getItem(LEGACY_CHAT_KEY);
        if (oldRaw) {
          const old = JSON.parse(oldRaw);
          if (Array.isArray(old)) legacy = old.filter(m => m && (m.role === "user" || m.role === "assistant") && typeof m.content === "string");
        }
        const s = makeSession(legacy.length ? legacy[0].content.trim().slice(0, 30) : "Orchestrator 1", legacy);
        sessions = [s];
        currentSessionId = s.id;
      }
      // Migrate browser sessions to disk immediately
      for (const s of sessions) {
        apiPost("/api/sessions", { id: s.id, title: s.title, messages: fitChat(s.messages || []) }).catch(() => {});
      }
    } catch {
      const s = makeSession("Orchestrator 1", []);
      sessions = [s];
      currentSessionId = s.id;
    }
  }
  const cur = currentSession();
  document.getElementById("session-crumb").textContent = cur.title;
  chatHistory = [...(cur.messages || [])];
  renderSessions();
  renderChatMessages();
}

function renderChatMessages() {
  const col = document.getElementById("chat-col");
  col.querySelectorAll(".msg, .intake-card").forEach(m => m.remove());
  const empty = document.getElementById("chat-empty");
  if (!chatHistory.length) { empty.classList.remove("hidden"); return; }
  empty.classList.add("hidden");
  for (const m of chatHistory) {
    if (m.role === "user") {
      appendChatBubble("user", m.content);
    } else {
      const slot = appendChatBubble("assistant", m.content);
      slot.dot.classList.remove("pulsing");
      slot.statusText.textContent = "Saved";
      if (Array.isArray(m.updates)) m.updates.forEach(u => addUpdate(slot, u));
      renderMarkdownInto(slot.body, m.content);
    }
  }
}

function appendChatBubble(role, text) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  const body = document.createElement("div");
  body.className = "msg-body";
  body.textContent = text;
  const col = document.getElementById("chat-col");

  if (role === "assistant") {
    const meta = document.createElement("div");
    meta.className = "msg-meta";
    const pill = document.createElement("span");
    pill.className = "live-pill";
    const dot = document.createElement("span");
    dot.className = "dot pulsing";
    const label = document.createElement("span");
    label.textContent = document.getElementById("model-select").selectedOptions[0]?.textContent || "Orchestrator";
    const statusText = document.createElement("span");
    statusText.style.color = "var(--ink-3)";
    statusText.textContent = "Starting (0.0s)";
    pill.append(dot, label, statusText);
    meta.appendChild(pill);

    const activityBox = document.createElement("details");
    activityBox.className = "activity-box hidden";
    activityBox.open = false;
    const activitySummary = document.createElement("summary");
    activitySummary.textContent = "Activity (0 actions)";
    const toolsBox = document.createElement("div");
    toolsBox.className = "tool-chips";
    activityBox.append(activitySummary, toolsBox);

    const thinkBox = document.createElement("details");
    thinkBox.className = "thinking-box hidden";
    thinkBox.open = false;
    const summary = document.createElement("summary");
    summary.textContent = "Reasoning";
    const thinkBody = document.createElement("div");
    thinkBody.className = "thinking-body";
    thinkBox.append(summary, thinkBody);

    const statusFeed = document.createElement("div");
    statusFeed.className = "status-feed hidden";

    wrap.append(meta, activityBox, thinkBox, statusFeed, body);
    col.appendChild(wrap);
    maybeScrollChat();
    return { body, dot, statusText, activityBox, activitySummary, toolsBox, thinkBox, thinkBody, statusFeed, lastChip: null, toolCount: 0, updates: [] };
  }

  wrap.appendChild(body);
  col.appendChild(wrap);
  maybeScrollChat();
  return body;
}

async function startIntakeFlow(initialPrompt) {
  const cur = currentSession();
  if (!cur || intakePending || chatStreaming) return;
  // Clearing, switching or starting a session resets this, so late questions can't land in another chat.
  const mine = intakePending = {};
  document.getElementById("chat-empty").classList.add("hidden");
  const col = document.getElementById("chat-col");

  const previewUser = appendChatBubble("user", initialPrompt);
  const card = document.createElement("div");
  card.className = "intake-card";
  card.innerHTML = `<div class="intake-head"><span class="intake-title">Clarifying questions before starting</span><span class="intake-sub">Gathering details...</span></div>`;
  col.appendChild(card);
  maybeScrollChat();

  let questions = [];
  try {
    const res = await apiPost("/api/chat/intake", {
      session_id: cur.id,
      prompt: initialPrompt,
      model: document.getElementById("model-select").value
    });
    questions = Array.isArray(res.questions) ? res.questions : [];
  } catch {
    questions = [];
  }
  if (intakePending !== mine) return;

  if (!questions.length) {
    card.remove();
    previewUser.parentElement.remove();
    cur.intake_done = true;
    intakePending = false;
    sendChat(initialPrompt, false, true);
    return;
  }

  card.innerHTML = "";
  const head = document.createElement("div");
  head.className = "intake-head";
  const titleEl = document.createElement("span");
  titleEl.className = "intake-title";
  titleEl.textContent = "Clarifying questions before starting";
  const subEl = document.createElement("span");
  subEl.className = "intake-sub";
  subEl.textContent = "Asked once at the start of each session";
  head.append(titleEl, subEl);
  card.appendChild(head);

  const answers = questions.map(() => ({ selected: "", custom: "" }));
  questions.forEach((q, idx) => {
    const qBox = document.createElement("div");
    qBox.className = "intake-q";
    const lbl = document.createElement("div");
    lbl.className = "intake-q-label";
    lbl.textContent = `${idx + 1}. ${q.question}`;
    const optsRow = document.createElement("div");
    optsRow.className = "intake-opts";
    const inp = document.createElement("input");
    inp.type = "text";
    inp.className = "intake-input";
    inp.placeholder = "Or type a custom answer...";

    const optBtns = [];
    for (const opt of (q.options || [])) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "intake-opt";
      b.textContent = opt;
      b.onclick = () => {
        const already = answers[idx].selected === opt;
        answers[idx].selected = already ? "" : opt;
        optBtns.forEach(x => x.classList.toggle("selected", x.textContent === answers[idx].selected));
        if (answers[idx].selected) { inp.value = ""; answers[idx].custom = ""; }
      };
      optBtns.push(b);
      optsRow.appendChild(b);
    }
    inp.addEventListener("input", () => {
      answers[idx].custom = inp.value.trim();
      if (answers[idx].custom) {
        answers[idx].selected = "";
        optBtns.forEach(x => x.classList.remove("selected"));
      }
    });
    qBox.append(lbl, optsRow, inp);
    card.appendChild(qBox);
  });

  const foot = document.createElement("div");
  foot.className = "intake-foot";
  const skipBtn = document.createElement("button");
  skipBtn.type = "button";
  skipBtn.className = "btn ghost sm";
  skipBtn.textContent = "Skip and run";
  const goBtn = document.createElement("button");
  goBtn.type = "button";
  goBtn.className = "btn primary sm";
  goBtn.textContent = "Submit and start Orchestrator";

  const launch = (withAnswers) => {
    card.remove();
    previewUser.parentElement.remove();
    cur.intake_done = true;
    intakePending = false;
    let finalPrompt = initialPrompt;
    if (withAnswers) {
      const lines = [];
      questions.forEach((q, idx) => {
        const val = answers[idx].custom || answers[idx].selected;
        if (val) lines.push(`- ${q.question} -> ${val}`);
      });
      if (lines.length) {
        finalPrompt = `${initialPrompt}\n\nClarifications:\n${lines.join("\n")}`;
      }
    }
    sendChat(finalPrompt, false, true);
  };

  skipBtn.onclick = () => launch(false);
  goBtn.onclick = () => launch(true);
  foot.append(skipBtn, goBtn);
  card.appendChild(foot);
  maybeScrollChat();
}

async function sendChat(overrideText = null, isAutoResume = false, skipIntake = false) {
  const hasOverride = typeof overrideText === "string";
  if (chatStreaming && !hasOverride) { notify("The Orchestrator is still running. Use Stop all to stop it."); return; }
  if (intakePending) { notify("Answer or skip the clarifying questions first"); return; }
  if (state.active_coordinator && state.active_coordinator !== currentSessionId) {
    notify("Another Orchestrator session is already running");
    return;
  }
  const input = document.getElementById("chat-input");
  const text = hasOverride ? overrideText : input.value.trim();
  if (!text || chatStreaming) return;

  const cur = currentSession();
  if (!skipIntake && !isAutoResume && cur && !cur.intake_done && chatHistory.length === 0) {
    input.value = "";
    startIntakeFlow(text);
    return;
  }
  if (cur) cur.intake_done = true;

  if (!isAutoResume) {
    input.value = "";
    autoResumeCount = 0;
  }
  autoScrollChat = true;
  document.getElementById("chat-empty").classList.add("hidden");
  chatHistory.push({ role: "user", content: text });
  persistChat();
  appendChatBubble("user", text);
  const body = JSON.stringify({
    session_id: currentSessionId,
    mode,
    model: document.getElementById("model-select").value,
    messages: fitChat(chatHistory),
    context: attachedFile
  });
  await followRun(text, signal => fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Factory-Token": TOKEN },
    signal,
    body
  }));
}

function addUpdate(slot, text) {
  slot.updates.push(text);
  slot.statusFeed.classList.remove("hidden");
  const row = document.createElement("div");
  row.className = "status-item";
  row.textContent = text;
  slot.statusFeed.appendChild(row);
}

// Stop watching. The run goes on in the server.
function detachRun() {
  chatAbort?.abort();
  chatAbort = null;
  chatStreaming = false;
}

// Load the current session's saved chat and follow its run if it has one
function attachRun() {
  return followRun(null);
}

// Show a run until it ends, reconnecting when the connection drops. The server owns the run and saves the chat.
async function followRun(sentText, open = null) {
  detachRun();
  const abort = chatAbort = new AbortController();
  const sid = currentSessionId;
  const mine = () => chatAbort === abort;
  const attach = signal => fetch(`/api/chat/stream?session_id=${encodeURIComponent(sid)}`, { signal });
  let slot = null, full = "", thinking = "", phase = "", t0 = 0, resume = false;

  const begin = elapsedSec => {
    chatStreaming = true;
    slot = appendChatBubble("assistant", "");
    full = thinking = "";
    phase = "Loading model";
    t0 = performance.now() - elapsedSec * 1000;
    updateRunBanner();
  };
  const secs = () => ((performance.now() - t0) / 1000).toFixed(1);
  const tick = setInterval(() => { if (slot) slot.statusText.textContent = `${phase} (${secs()}s)`; }, 150);
  const unsent = message => {
    chatHistory.pop();
    persistChat();
    renderChatMessages();
    document.getElementById("chat-input").value ||= sentText;
    notify(message);
  };

  // Returns true when there is nothing more to follow
  const handle = ev => {
    if (ev.history) {
      if (!ev.active && intakePending) return true;
      const started = ev.interrupted || ev.active || ev.history.at(-1)?.role === "assistant";
      if (sentText && !started) { unsent("The message was not sent. Try again."); return true; }
      chatHistory = ev.history;
      const s = currentSession();
      if (s) s.messages = [...chatHistory];
      slot = null;
      renderChatMessages();
      if (ev.active) begin(ev.elapsed_sec);
      else if (ev.interrupted && sentText) resume = true;
      else if (ev.interrupted) notify("The server stopped during this run. Send 'continue' to resume.");
      return !ev.active;
    }
    if (ev.tool_call) {
      if (thinking) slot.thinkBox.open = false;
      phase = `Running ${ev.tool_call.name}`;
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "tool-chip";
      const target = ev.tool_call.args?.name || ev.tool_call.args?.path || "";
      chip.textContent = target ? `${ev.tool_call.name}: ${target}` : ev.tool_call.name;
      if (ev.tool_call.name === "spawn_worker" && target) {
        chip.onclick = () => openAgentDrawer(target);
      } else if ((ev.tool_call.name === "write_file" || ev.tool_call.name === "read_file") && ev.tool_call.args?.path) {
        const p = ev.tool_call.args.path.replace(/^\/+/, "");
        chip.onclick = () => openFileDrawer(p);
      }
      slot.toolCount += 1;
      slot.activitySummary.textContent = `Activity (${slot.toolCount} ${slot.toolCount === 1 ? "action" : "actions"})`;
      slot.activityBox.classList.remove("hidden");
      slot.toolsBox.appendChild(chip);
      slot.lastChip = chip;
    }
    if (ev.tool_result?.result?.error && slot.lastChip) {
      slot.lastChip.classList.add("err");
      slot.lastChip.title = ev.tool_result.result.error;
    }
    if (ev.status_update) addUpdate(slot, ev.status_update);
    if (ev.message?.thinking) {
      phase = "Thinking";
      thinking += ev.message.thinking;
      slot.thinkBox.classList.remove("hidden");
      const near = (slot.thinkBody.scrollHeight - slot.thinkBody.scrollTop - slot.thinkBody.clientHeight) < 32;
      slot.thinkBody.textContent = thinking;
      if (near) slot.thinkBody.scrollTop = slot.thinkBody.scrollHeight;
    }
    if (ev.message?.content) {
      if (!full && thinking) slot.thinkBox.open = false;
      phase = "Streaming";
      full += ev.message.content;
      renderMarkdownInto(slot.body, full);
    }
    if (!ev.done && !ev.error) return false;

    clearInterval(tick);
    const labels = { stopped: "Stopped", time_limit: "Time limit reached", length: "Truncated" };
    const tps = ev.eval_count && ev.eval_duration ? ` (${(ev.eval_count / (ev.eval_duration / 1e9)).toFixed(1)} tok/s)` : "";
    slot.statusText.textContent = ev.error ? "Error" : `${labels[ev.done_reason] || "Done"} after ${secs()}s${tps}`;
    slot.dot.classList.remove("pulsing");
    if (ev.error && !full) slot.body.textContent = ev.error;
    chatHistory.push({ role: "assistant", content: full, updates: slot.updates.slice(-50) });
    const s = currentSession();
    if (s) s.messages = [...chatHistory];
    return true;
  };

  if (sentText) begin(0);
  try {
    while (mine()) {
      try {
        const res = await (open || attach)(abort.signal);
        if (!mine()) return;
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          if (sentText) unsent(err.detail || err.error || `Request failed (${res.status})`);
          return;
        }
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        while (true) {
          const { done, value } = await reader.read();
          if (!mine()) return;
          if (done) break;
          const lines = (buf + dec.decode(value, { stream: true })).split("\n");
          buf = lines.pop();
          let refresh = false;
          for (const ln of lines) {
            if (!ln) continue;
            const ev = JSON.parse(ln);
            if (handle(ev)) return;
            refresh ||= Boolean(ev.tool_call || ev.tool_result);
          }
          if (refresh) fetchState();
          maybeScrollChat();
        }
      } catch (err) {
        if (!mine()) return;
        console.warn("Run connection lost", err);
      }
      open = null;
      phase = "Reconnecting";
      await new Promise(r => setTimeout(r, 2500));
    }
  } finally {
    clearInterval(tick);
    if (mine()) {
      maybeScrollChat();
      chatAbort = null;
      chatStreaming = false;
      renderSessions();
      updateRunBanner();
      fetchState();
      if (resume && autoResumeCount < 3) {
        autoResumeCount += 1;
        sendChat("Connection was briefly interrupted. Check list_workers and read_board first so you do not duplicate work, then pick up right where you left off and continue until finished.", true);
      }
    }
  }
}

// State polling & Right Inspector
async function fetchState() {
  const sid = currentSessionId;
  const q = `?session_id=${encodeURIComponent(sid || "")}`;
  try {
    const res = await fetch(`/api/state${q}`);
    if (!res.ok) return;
    const next = await res.json();
    if (sid !== currentSessionId) return;
    state = next;
  } catch { return; }
  renderHardwarePill();

  const sel = document.getElementById("model-select");
  const picked = sel.value || state.default_models[mode];
  rebuild(sel, state.models, () => {
    for (const m of state.models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.name.replace(" (Local)", "") + (m.installed === false ? " (not installed)" : "");
      sel.appendChild(opt);
    }
    selectModel(picked);
  });

  try {
    const sRes = await fetch(`/api/sessions${q}`);
    if (sRes.ok) {
      const sData = await sRes.json();
      const disk = sData.sessions?.[0];
      const s = sessions.find(x => x.id === sid);
      if (disk && s) {
        s.workers = disk.workers || [];
        s.completed_workers = disk.completed_workers || [];
        s.worker_meta = disk.worker_meta || s.worker_meta || {};
        s.plan = disk.plan ?? s.plan ?? null;
        s.intake_done = Boolean(disk.intake_done);
      }
    }
  } catch {}

  renderSessions();
  renderSwarm();
  renderFilesList();
  updateRunBanner();
  if (state.active_coordinator === currentSessionId && currentSessionId && !chatAbort) attachRun();
  if (drawerWorker) renderAgentDrawer(drawerWorker);
  if (activeInsp === "board") loadBoard();
}

function renderSwarm() {
  renderAgentCards();
  renderPlanPanel();
  if (swarmView === "graph") renderSwarmGraph();
}

function renderPlanPanel() {
  const panel = document.getElementById("plan-panel");
  if (!panel) return;
  const cur = currentSession();
  const plan = cur && cur.plan;
  if (!plan || plan.status !== "proposed" || !Array.isArray(plan.steps) || !plan.steps.length) {
    planDraft = null;
    planDraftKey = "";
    panel.classList.add("hidden");
    panel.innerHTML = "";
    return;
  }
  const key = `${cur.id}:${plan.updated_at || 0}:${JSON.stringify(plan.steps)}`;
  if (key !== planDraftKey) {
    planDraftKey = key;
    planDraft = plan.steps.map(s => ({
      name: s.name || "",
      role: s.role || "general",
      task: s.task || "",
      mode: s.mode || "",
      model: s.model || "",
    }));
  }
  panel.classList.remove("hidden");
  rebuild(panel, [key, planDraft.length], () => buildPlanPanel(panel));
}

function buildPlanPanel(panel) {
  const head = document.createElement("div");
  head.className = "plan-head";
  const title = document.createElement("strong");
  title.textContent = "Proposed plan";
  const sub = document.createElement("span");
  sub.className = "plan-sub";
  sub.textContent = "Approve, edit a step, or reject before the Orchestrator spawns.";
  head.append(title, sub);
  panel.appendChild(head);

  planDraft.forEach((step, i) => {
    const row = document.createElement("div");
    row.className = "plan-step";
    const top = document.createElement("div");
    top.className = "plan-row";
    const name = document.createElement("input");
    name.className = "plan-input plan-name";
    name.value = step.name;
    name.placeholder = "worker-name";
    name.setAttribute("aria-label", `Step ${i + 1} name`);
    name.dataset.key = `plan:${i}:name`;
    name.oninput = (e) => { step.name = e.target.value; };

    const roleSel = document.createElement("select");
    roleSel.className = "plan-input plan-role";
    roleSel.setAttribute("aria-label", `Step ${i + 1} role`);
    roleSel.dataset.key = `plan:${i}:role`;
    for (const [rid, info] of Object.entries(state.roles || {})) {
      if (rid === "orchestrator") continue;
      const opt = document.createElement("option");
      opt.value = rid;
      opt.textContent = info.label || rid;
      roleSel.appendChild(opt);
    }
    roleSel.value = step.role || "general";
    roleSel.onchange = (e) => { step.role = e.target.value; };

    const modeSel = document.createElement("select");
    modeSel.className = "plan-input plan-mode";
    modeSel.setAttribute("aria-label", `Step ${i + 1} mode`);
    modeSel.dataset.key = `plan:${i}:mode`;
    for (const m of ["light", "overnight"]) {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      modeSel.appendChild(opt);
    }
    modeSel.value = step.mode || "light";
    modeSel.onchange = (e) => { step.mode = e.target.value; };

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn ghost sm plan-remove";
    remove.textContent = "Remove";
    remove.dataset.key = `plan:${i}:remove`;
    remove.setAttribute("aria-label", `Remove step ${i + 1}`);
    remove.onclick = () => {
      planDraft.splice(i, 1);
      renderPlanPanel();
    };
    top.append(name, roleSel, modeSel, remove);
    row.appendChild(top);

    const task = document.createElement("textarea");
    task.className = "plan-input plan-task";
    task.rows = 2;
    task.value = step.task;
    task.placeholder = "Focused task brief with output path";
    task.setAttribute("aria-label", `Step ${i + 1} task`);
    task.dataset.key = `plan:${i}:task`;
    task.oninput = (e) => { step.task = e.target.value; };
    row.appendChild(task);

    const model = document.createElement("select");
    model.className = "plan-input plan-model";
    model.setAttribute("aria-label", `Step ${i + 1} model`);
    model.dataset.key = `plan:${i}:model`;
    const auto = document.createElement("option");
    auto.value = "";
    auto.textContent = "Auto (mode default)";
    model.appendChild(auto);
    for (const m of state.models || []) {
      if (m.installed === false) continue;
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = (m.name || m.id).replace(" (Local)", "");
      model.appendChild(opt);
    }
    model.value = step.model || "";
    model.onchange = (e) => { step.model = e.target.value; };
    row.appendChild(model);
    panel.appendChild(row);
  });

  const actions = document.createElement("div");
  actions.className = "plan-actions";
  const add = document.createElement("button");
  add.type = "button";
  add.className = "btn ghost sm";
  add.textContent = "+ Step";
  add.dataset.key = "plan:add";
  add.onclick = () => {
    planDraft.push({ name: `step-${planDraft.length + 1}`, role: "general", task: "", mode: "", model: "" });
    renderPlanPanel();
  };
  const reject = document.createElement("button");
  reject.type = "button";
  reject.className = "btn danger sm";
  reject.textContent = "Reject";
  reject.dataset.key = "plan:reject";
  reject.onclick = () => submitPlan("reject");
  const approve = document.createElement("button");
  approve.type = "button";
  approve.className = "btn sm";
  approve.textContent = "Approve";
  approve.dataset.key = "plan:approve";
  approve.onclick = () => submitPlan("approve");
  const save = document.createElement("button");
  save.type = "button";
  save.className = "btn primary sm";
  save.textContent = "Save & Approve";
  save.dataset.key = "plan:save-approve";
  save.onclick = () => submitPlan("approve", planDraft);
  actions.append(add, reject, approve, save);
  panel.appendChild(actions);
}

async function submitPlan(action, steps) {
  try {
    const body = { session_id: currentSessionId, action };
    if (Array.isArray(steps)) body.steps = steps;
    if (action === "reject") body.reason = "Rejected in Swarm tab";
    const res = await apiPost("/api/plan", body);
    notify(action === "approve" ? "Plan approved" : "Plan rejected");
    const cur = currentSession();
    if (cur && res && res.plan) cur.plan = res.plan;
    planDraft = null;
    planDraftKey = "";
    fetchState();
  } catch (err) {
    notify(err.message || "Plan action failed");
  }
}

function roleBadge(role, name) {
  const info = state.roles?.[role || "general"] || { label: role || "Worker", color: "#94a3b8" };
  let color = info.color || "#94a3b8";
  if ((!role || role === "general") && window.SwarmGraph) color = window.SwarmGraph.fallbackWorkerColor(name || "");
  const span = document.createElement("span");
  span.className = "role-badge";
  span.textContent = info.label || role || "Worker";
  span.style.color = color;
  span.style.borderColor = color + "66";
  return span;
}

function renderSwarmGraph() {
  const box = document.getElementById("swarm-graph");
  const legend = document.getElementById("swarm-legend");
  if (!box) return;
  if (!window.SwarmGraph) {
    box.textContent = "Graph unavailable.";
    return;
  }
  // Session data is already populated from disk; never borrow another session's state.plan here.
  const cur = currentSession();
  const model = window.SwarmGraph.buildModel(state, cur || {});
  rebuild(box, model, () => window.SwarmGraph.render(box, model, { onOpen: openAgentDrawer }));
  if (legend) {
    const roles = ["orchestrator", ...Object.keys(state.roles || {}).filter(r => r !== "general"), "general"];
    rebuild(legend, roles.map(r => [r, state.roles?.[r]?.label, state.roles?.[r]?.color]), () => {
      for (const role of roles) {
        const info = role === "orchestrator"
          ? { label: "Orchestrator", color: "#e2e8f0" }
          : (state.roles?.[role] || (role === "general" ? { label: "Worker", color: "#94a3b8" } : null));
        if (!info) continue;
        const chip = document.createElement("span");
        chip.className = "legend-chip";
        const dot = document.createElement("span");
        dot.className = "legend-dot";
        dot.style.background = info.color;
        const label = document.createElement("span");
        label.textContent = info.label;
        chip.append(dot, label);
        legend.appendChild(chip);
      }
    });
  }
}

function getSessionRunningWorkers() {
  const cur = currentSession();
  if (!cur) return [];
  const owned = new Set(cur.workers || []);
  return state.live_sessions.filter(s => (s.status === "running" || s.status === "waiting" || s.status === "queued") && (s.session_id === cur.id || owned.has(s.name)));
}

function updateRunBanner() {
  const banner = document.getElementById("run-banner");
  const text = document.getElementById("run-banner-text");
  const running = getSessionRunningWorkers();
  const orchActive = chatStreaming || (currentSessionId && state.active_coordinator === currentSessionId);
  // "Stop all" is the only stop control, so Send steps aside while the Orchestrator runs.
  document.getElementById("send-chat-btn").classList.toggle("hidden", Boolean(orchActive));
  banner.classList.toggle("hidden", !orchActive && !running.length);
  if (document.activeElement?.closest(".hidden")) document.getElementById("chat-input").focus();
  const parts = [];
  if (orchActive) parts.push("Orchestrator active");
  const queuedCount = running.filter(s => s.status === "queued").length;
  const liveCount = running.length - queuedCount;
  if (liveCount) parts.push(`${liveCount} subagent${liveCount === 1 ? "" : "s"} running`);
  if (queuedCount) parts.push(`${queuedCount} queued`);
  text.textContent = parts.join(" | ");
}

const WORKER_STATE_LABELS = {
  running: "running", waiting: "waiting", merged: "merged", unmerged: "unmerged", no_op: "no-op",
  failed: "failed", failed_spawn: "failed to spawn", finished: "finished", exited: "exited"
};

function workerStateLabel(state) {
  return WORKER_STATE_LABELS[state] || state || "unknown";
}

function workerTrace(name, cur = currentSession()) {
  cur = cur || {};
  const w = (state.workers || []).find(x => x && x.name === name) || null;
  const sess = (state.live_sessions || []).find(x => x && x.name === name) || (w && w.session) || null;
  const comp = ((cur.completed_workers) || []).find(x => x && x.name === name) || null;
  const meta = (cur.worker_meta && cur.worker_meta[name]) || {};
  const live = sess && (sess.status === "running" || sess.status === "waiting") ? sess : null;
  const owned = Array.isArray(cur.workers) && cur.workers.includes(name);
  const role = (live && live.role) || (comp && comp.role) || (w && w.role) || meta.role || "general";
  const model = (live && live.model) || (comp && comp.model) || (w && w.model) || meta.model || "";
  const mode = (live && live.mode) || (comp && comp.mode) || (w && w.mode) || meta.mode || "light";
  let workerState;
  if (live) workerState = live.status;
  else if (comp && (comp.status === "merged" || comp.merge_status === "merged")) workerState = "merged";
  else if (comp && comp.state === "failed_spawn") workerState = "failed_spawn";
  else if ((comp && (comp.status === "failed" || comp.merge_status === "failed" || (comp.missing_outputs || []).length || (comp.empty_outputs || []).length))
      || (w && (w.state === "failed" || w.merge_status === "failed"))) workerState = "failed";
  else if (w && w.state) workerState = w.state;
  else if (comp) workerState = comp.state || "unmerged";
  else if (owned) workerState = "failed_spawn";
  else workerState = "unknown";
  const mergeStatus = workerState === "merged" ? "merged"
    : ((workerState === "failed" || workerState === "failed_spawn") ? "failed"
      : ((w || comp) ? "unmerged" : "none"));
  const files = [];
  for (const list of [comp && comp.files, w && w.files]) {
    for (const f of (Array.isArray(list) ? list : [])) {
      if (typeof f === "string" && f && !files.includes(f)) files.push(f);
    }
  }
  const pickList = (key, fallback) => {
    if (comp && Array.isArray(comp[key]) && comp[key].length) return comp[key];
    if (w && Array.isArray(w[key]) && w[key].length) return w[key];
    return fallback;
  };
  const expectedOutputs = pickList("expected_outputs", Array.isArray(meta.output_files) ? meta.output_files : []);
  const missingOutputs = pickList("missing_outputs", []);
  const emptyOutputs = pickList("empty_outputs", []);
  const commits = Number((comp && comp.commits) ?? (w && w.commits) ?? 0) || 0;
  const commit = (comp && comp.commit) || (w && w.commit) || "";
  const exitCode = live ? live.exit_code
    : ((comp && comp.exit_code != null) ? comp.exit_code : (w ? w.exit_code : null));
  const exitReason = (comp && comp.exit_reason) || (w && w.exit_reason)
    || (live ? (live.status === "running" ? "running" : live.status) : workerState);
  const stranded = !live && mergeStatus === "unmerged" && Boolean(w || comp) && (workerState === "unmerged" || workerState === "no_op");
  return {
    name, role, model, mode, state: workerState, stateLabel: workerStateLabel(workerState), mergeStatus,
    commits, commit, files, expectedOutputs, missingOutputs, emptyOutputs,
    exitCode, exitReason, stranded, live: Boolean(live), hasBranch: Boolean(w),
    elapsedSec: live ? (live.elapsed_sec || 0) : ((comp && comp.elapsed_sec) || (w && w.elapsed_sec) || 0),
    task: (live && live.task) || (comp && comp.task) || (w && w.subject) || "",
    summary: (live && (live.last_event || live.last_line)) || (comp && comp.summary) || (w && w.subject) || ""
  };
}

function workerTraceLine(t) {
  const parts = [];
  if (t.commits) parts.push(`${t.commits} commit${t.commits === 1 ? "" : "s"}`);
  if (t.commit) parts.push(t.commit);
  if (t.mergeStatus === "merged") parts.push("merged");
  else if (t.mergeStatus === "failed") parts.push(t.state === "failed_spawn" ? "failed to spawn" : "failed");
  else if (t.mergeStatus === "unmerged") parts.push(t.stranded ? "stranded · unmerged" : "unmerged");
  if (t.exitReason && t.exitReason !== t.state && t.exitReason !== "merged") parts.push(t.exitReason);
  if (!parts.length) parts.push(t.stateLabel);
  return parts.join(" · ");
}

function renderAgentCards() {
  const box = document.getElementById("agent-cards");
  const cur = currentSession();
  const owned = new Set((cur && cur.workers) || []);
  const completedDisk = (cur && cur.completed_workers) || [];

  const runningMap = new Map();
  for (const s of state.live_sessions) {
    if ((s.status === "running" || s.status === "waiting" || s.status === "queued") && (s.session_id === cur?.id || owned.has(s.name))) {
      runningMap.set(s.name, { name: s.name, session: s });
    }
  }

  const completedMap = new Map();
  for (const c of completedDisk) {
    if (!runningMap.has(c.name)) completedMap.set(c.name, c);
  }
  for (const w of state.workers) {
    if (owned.has(w.name) && !runningMap.has(w.name) && !completedMap.has(w.name)) {
      const live = state.live_sessions.find(s => s.name === w.name) || w.session;
      const t = workerTrace(w.name, cur);
      completedMap.set(w.name, {
        name: w.name,
        role: t.role,
        model: t.model,
        mode: t.mode,
        status: t.state === "failed" ? "failed" : "finished",
        state: t.state,
        elapsed_sec: t.elapsedSec || live?.elapsed_sec || 0,
        task: live?.task || w.subject || "",
        summary: live?.last_event || live?.last_line || `${w.changed_files || 0} changed`,
        files: t.files,
        dirty: w.dirty
      });
    }
  }
  for (const name of owned) {
    if (runningMap.has(name) || completedMap.has(name)) continue;
    if (state.workers.some(w => w && w.name === name)) continue;
    const t = workerTrace(name, cur);
    completedMap.set(name, {
      name,
      role: t.role,
      model: t.model,
      mode: t.mode,
      status: "failed",
      state: "failed_spawn",
      elapsed_sec: 0,
      task: "",
      summary: "Failed to spawn (no branch or session record)",
      files: []
    });
  }

  const runningList = [...runningMap.values()].sort((a, b) => a.name.localeCompare(b.name));
  const completedList = [...completedMap.values()].sort((a, b) => (b.finished_at || 0) - (a.finished_at || 0));

  rebuild(box, [runningList, completedList], () => buildAgentCards(box, runningList, completedList));
}

function buildAgentCards(box, runningList, completedList) {
  const cur = currentSession();
  if (!runningList.length && !completedList.length) {
    const p = document.createElement("div");
    p.style.color = "var(--ink-3)";
    p.style.fontSize = "12.5px";
    p.textContent = "Subagents spawned by this Orchestrator session appear here.";
    box.appendChild(p);
    return;
  }

  if (runningList.length) {
    const h = document.createElement("div");
    h.className = "swarm-sec-title";
    h.textContent = `Running (${runningList.length})`;
    box.appendChild(h);
    for (const item of runningList) {
      const sess = item.session;
      const card = document.createElement("button");
      card.type = "button";
      card.className = "agent-card";
      card.dataset.key = `agent:${item.name}`;
      card.dataset.state = sess.status;
      card.dataset.stranded = "false";
      card.onclick = () => openAgentDrawer(item.name);

      const top = document.createElement("div");
      top.className = "agent-row";
      const nameBox = document.createElement("div");
      nameBox.className = "agent-name";
      const dot = document.createElement("span");
      dot.className = "dot pulsing";
      const nSpan = document.createElement("span");
      nSpan.textContent = item.name;
      nameBox.append(dot, roleBadge(sess.role || "general", item.name), nSpan);
      const meta = document.createElement("span");
      meta.className = "agent-sub";
      meta.textContent = `${sess.status === "running" ? "" : `${sess.status} `}${sess.mode}${sess.model ? " · " + sess.model : ""} · ${sess.elapsed_sec}s`;
      top.append(nameBox, meta);
      card.appendChild(top);

      if (sess.task) {
        const tDiv = document.createElement("div");
        tDiv.className = "agent-task";
        tDiv.textContent = sess.task;
        card.appendChild(tDiv);
      }

      const log = document.createElement("div");
      log.className = "agent-log";
      log.textContent = sess.last_event || sess.last_line || "Working...";
      card.appendChild(log);
      box.appendChild(card);
    }
  }

  if (completedList.length) {
    const h = document.createElement("div");
    h.className = "swarm-sec-title";
    h.textContent = `Completed (${completedList.length})`;
    box.appendChild(h);
    for (const c of completedList) {
      const t = workerTrace(c.name, cur);
      const failed = t.state === "failed" || t.state === "failed_spawn";
      const card = document.createElement("button");
      card.type = "button";
      card.className = "agent-card";
      card.dataset.key = `agent:${c.name}`;
      card.dataset.state = t.state;
      card.dataset.stranded = t.stranded ? "true" : "false";
      card.onclick = () => openAgentDrawer(c.name);

      const top = document.createElement("div");
      top.className = "agent-row";
      const nameBox = document.createElement("div");
      nameBox.className = "agent-name";
      const dot = document.createElement("span");
      dot.className = "dot" + (failed ? " failed" : ((t.stranded || t.state === "no_op") ? " dirty" : ""));
      const nSpan = document.createElement("span");
      nSpan.textContent = c.name;
      nameBox.append(dot, roleBadge(t.role, c.name), nSpan);
      const meta = document.createElement("span");
      meta.className = "agent-sub";
      meta.textContent = `${t.stateLabel}${t.elapsedSec ? " · " + t.elapsedSec + "s" : ""} · ${t.mode}${t.model ? " · " + t.model : ""}`;
      top.append(nameBox, meta);
      card.appendChild(top);

      const detail = document.createElement("div");
      detail.className = "agent-task";
      const missing = [...t.missingOutputs, ...t.emptyOutputs];
      if (missing.length) {
        detail.textContent = `Missing outputs: ${missing.join(", ")}`;
      } else if (t.state === "failed_spawn" && t.expectedOutputs.length) {
        detail.textContent = `Never produced: ${t.expectedOutputs.join(", ")}`;
      } else if (t.files.length) {
        detail.textContent = `Files: ${t.files.join(", ")}`;
      } else {
        detail.textContent = (t.summary || c.summary || c.task || "Completed").split("\n")[0];
      }
      card.appendChild(detail);

      const traceLine = document.createElement("div");
      traceLine.className = "agent-trace";
      traceLine.textContent = workerTraceLine(t);
      card.appendChild(traceLine);
      box.appendChild(card);
    }
  }
}

function renderFilesList() {
  const box = document.getElementById("files-list");
  const files = Array.isArray(state.files) ? state.files : [];
  rebuild(box, files, () => buildFilesList(box, files));
}

function buildFilesList(box, files) {
  if (!files.length) {
    const p = document.createElement("div");
    p.style.color = "var(--ink-3)";
    p.style.fontSize = "12.5px";
    p.textContent = "Files created or merged by this session appear here.";
    box.appendChild(p);
    return;
  }
  for (const path of files) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "file-card";
    card.dataset.key = `file:${path}`;
    card.onclick = () => openFileDrawer(path);
    const top = document.createElement("div");
    top.className = "agent-row";
    const name = document.createElement("span");
    name.className = "truncate";
    name.style.fontFamily = "var(--font-mono)";
    name.style.fontSize = "12px";
    name.textContent = path;
    top.appendChild(name);
    card.appendChild(top);
    box.appendChild(card);
  }
}

async function loadBoard() {
  const box = document.getElementById("board-view");
  try {
    const q = currentSessionId ? `?session_id=${encodeURIComponent(currentSessionId)}` : "";
    const res = await fetch(`/api/board${q}`);
    const data = await res.json();
    const text = data.content || "No messages for this session yet. The Orchestrator and its subagents post updates here.";
    rebuild(box, text, () => renderMarkdownInto(box, text));
  } catch {
    rebuild(box, null, () => { box.textContent = "Unable to load message board."; });
  }
}

// Drawers: closed ones are inert, focus moves in on open and back to the opener on close
let drawerOpener = null;

function showDrawer(id, closeBtnId) {
  const el = document.getElementById(id);
  if (!el.contains(document.activeElement)) drawerOpener = document.activeElement;
  el.inert = false;
  el.classList.add("open");
  document.getElementById(closeBtnId).focus({ preventScroll: true });
}

function hideDrawer(id) {
  const el = document.getElementById(id);
  const hadFocus = el.contains(document.activeElement);
  el.classList.remove("open");
  el.inert = true;
  if (!hadFocus) return;
  // The opener may have been rebuilt or hidden since.
  const key = drawerOpener?.dataset.key;
  const back = drawerOpener?.isConnected ? drawerOpener : key && findKey(key);
  if (back) back.focus();
  if (!back || document.activeElement !== back) document.getElementById("chat-input").focus();
}

// Subagent Drawer
function setDrawerTab(tab) {
  drawerView = tab;
  ["info", "term", "diff"].forEach(t => {
    document.getElementById(`drawer-${t}-pane`).classList.toggle("hidden", t !== tab);
    const btn = document.getElementById(`drawer-tab-${t}`);
    btn.classList.toggle("ghost", t !== tab);
  });
  if (tab === "term" && drawerWorker) attachDrawerTerminal(drawerWorker);
  if (tab === "diff" && drawerWorker) loadDrawerDiff(drawerWorker);
}

function openAgentDrawer(name) {
  closeFileDrawer();
  drawerWorker = name;
  setDrawerTab("info");
  renderAgentDrawer(name);
  showDrawer("agent-drawer", "drawer-close");
}

function closeAgentDrawer() {
  drawerWorker = null;
  if (termWs) { try { termWs.close(); } catch {} termWs = null; }
  hideDrawer("agent-drawer");
}

function renderAgentDrawer(name) {
  const cur = currentSession();
  const w = state.workers.find(x => x.name === name);
  const sess = state.live_sessions.find(x => x.name === name) || (w && w.session);
  const comp = (cur && cur.completed_workers || []).find(x => x.name === name);
  const t = workerTrace(name, cur);
  const isRun = sess && sess.status === "running";

  document.getElementById("drawer-name").textContent = name;
  document.getElementById("drawer-dot").className = "dot"
    + (isRun ? " pulsing" : ((t.state === "failed" || t.state === "failed_spawn") ? " failed" : ((t.stranded || (w && w.dirty)) ? " dirty" : "")));
  const roleId = t.role;
  const roleLabel = state.roles?.[roleId]?.label || (roleId === "general" ? "Worker" : roleId);
  const roleColor = (roleId === "general" && window.SwarmGraph)
    ? window.SwarmGraph.fallbackWorkerColor(name)
    : (state.roles?.[roleId]?.color || "#94a3b8");
  const drawerDot = document.getElementById("drawer-dot");
  if (drawerDot) drawerDot.style.background = roleColor;
  const metaParts = [
    `${roleLabel} | ${t.stateLabel}${t.exitReason && t.exitReason !== t.state && t.exitReason !== "merged" && t.exitReason !== t.stateLabel ? " (" + t.exitReason + ")" : ""} | mode: ${t.mode || "light"} | ${t.elapsedSec || 0}s`,
    `model: ${t.model || "unknown"}`,
    `merge: ${t.mergeStatus}${t.stranded ? " (stranded / unmerged)" : ""} | ${t.commits} commit${t.commits === 1 ? "" : "s"}${t.commit ? " (" + t.commit + ")" : ""}`,
    `branch: worker/${name} (${t.files.length} changed)`
  ];
  if (t.files.length) metaParts.push(`files: ${t.files.join(", ")}`);
  if (t.missingOutputs.length) metaParts.push(`missing outputs: ${t.missingOutputs.join(", ")}`);
  if (t.emptyOutputs.length) metaParts.push(`empty outputs: ${t.emptyOutputs.join(", ")}`);
  if (t.expectedOutputs.length) metaParts.push(`expected outputs: ${t.expectedOutputs.join(", ")}`);
  if (t.exitCode != null) metaParts.push(`exit code: ${t.exitCode}`);
  document.getElementById("drawer-meta").textContent = metaParts.join("\n");
  document.getElementById("drawer-task").textContent = t.task || "No task description recorded.";

  const evBox = document.getElementById("drawer-events");
  let events = (sess && sess.events && sess.events.length) ? sess.events : ((comp && comp.events) || []);
  if (!events.length) events = [(sess && sess.last_event) || (comp && comp.summary) || "Waiting for first activity update..."];
  rebuild(evBox, events, () => {
    for (const ev of events) {
      const item = document.createElement("div");
      item.className = "drawer-event";
      item.textContent = ev;
      evBox.appendChild(item);
    }
  });

  const outText = (sess && sess.final_output) || (comp && comp.summary) || "";
  const outSec = document.getElementById("drawer-output-sec");
  if (outText) {
    outSec.classList.remove("hidden");
    const outBox = document.getElementById("drawer-output");
    rebuild(outBox, outText, () => renderMarkdownInto(outBox, outText));
  } else {
    outSec.classList.add("hidden");
  }

  const rText = (sess && sess.reasoning) || (comp && comp.reasoning) || "";
  const rBox = document.getElementById("drawer-reason-box");
  if (rText) {
    rBox.classList.remove("hidden");
    document.getElementById("drawer-reason-body").textContent = rText;
  } else {
    rBox.classList.add("hidden");
  }

  const foot = document.getElementById("drawer-actions");
  rebuild(foot, [name, Boolean(isRun), Boolean(w)], () => buildDrawerActions(foot, name, isRun, w));
}

function buildDrawerActions(foot, name, isRun, w) {
  if (isRun) {
    const stopBtn = document.createElement("button");
    stopBtn.type = "button";
    stopBtn.className = "btn danger sm";
    stopBtn.dataset.key = "stop";
    stopBtn.textContent = "Stop";
    stopBtn.onclick = async () => {
      try { const d = await apiPost("/api/workers/stop", { worker: name }); notify(d.message); fetchState(); }
      catch (e) { notify(e.message); }
    };
    foot.appendChild(stopBtn);
  }
  if (w) {
    const mergeBtn = document.createElement("button");
    mergeBtn.type = "button";
    mergeBtn.className = "btn primary sm";
    mergeBtn.dataset.key = "merge";
    mergeBtn.textContent = "Merge into main";
    mergeBtn.onclick = async () => {
      try { const d = await apiPost("/api/merge", { worker: name, session_id: currentSessionId }); notify(d.message); fetchState(); }
      catch (e) { notify(e.message); }
    };
    const cleanBtn = document.createElement("button");
    cleanBtn.type = "button";
    cleanBtn.className = "btn sm";
    cleanBtn.dataset.key = "clean";
    cleanBtn.textContent = "Clean up";
    cleanBtn.onclick = async () => {
      try { const d = await apiPost("/api/cleanup", { worker: name, force: false }); notify(d.message); closeAgentDrawer(); fetchState(); }
      catch (e) { notify(e.message); }
    };
    if (!isRun) foot.appendChild(mergeBtn);
    foot.appendChild(cleanBtn);
  }
}

function attachDrawerTerminal(worker) {
  if (termWs) { try { termWs.close(); } catch {} termWs = null; }
  const mount = document.getElementById("drawer-term-mount");
  if (!window.Terminal) { mount.textContent = "Terminal unavailable offline."; return; }
  if (!term) {
    term = new Terminal({
      cursorBlink: true,
      fontFamily: '"JetBrains Mono", ui-monospace, monospace',
      fontSize: 12,
      theme: { background: "#09090b", foreground: "#fafafa", cursor: "#fafafa" }
    });
    fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(mount);
    term.onData(data => {
      if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send(JSON.stringify({ type: "input", data }));
    });
  }
  term.reset();
  setTimeout(() => fitAddon.fit(), 30);
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/terminal/${encodeURIComponent(worker)}?token=${encodeURIComponent(TOKEN)}`);
  termWs = ws;
  ws.onopen = () => {
    if (termWs !== ws) return;
    fitAddon.fit();
    ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
  };
  ws.onmessage = (ev) => {
    if (termWs !== ws) return;
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "output") term.write(msg.data);
      if (msg.type === "exit") term.write(`\r\n[exited ${msg.code}]\r\n`);
    } catch {}
  };
}

async function loadDrawerDiff(worker) {
  const box = document.getElementById("drawer-diff-view");
  box.textContent = "Loading diff...";
  try {
    const res = await fetch(`/api/diff?worker=${encodeURIComponent(worker)}`);
    const data = await res.json();
    if (!res.ok) { box.textContent = data.detail || "No diff available."; return; }
    box.innerHTML = "";
    const raw = (data.log ? data.log + "\n" : "") + (data.diff || "No committed diff yet.");
    for (const line of raw.split("\n")) {
      const div = document.createElement("div");
      if (line.startsWith("+") && !line.startsWith("+++")) div.className = "diff-add";
      else if (line.startsWith("-") && !line.startsWith("---")) div.className = "diff-del";
      else if (line.startsWith("@@")) div.className = "diff-hunk";
      div.textContent = line;
      box.appendChild(div);
    }
  } catch {
    box.textContent = "Unable to load diff.";
  }
}

// File Drawer
async function openFileDrawer(path) {
  closeAgentDrawer();
  const file = drawerFile = { path, saved: "" };
  fileEditing = false;
  const preview = document.getElementById("file-preview");
  const note = document.getElementById("file-note");
  // Saving overwrites the whole file, so editing stays off until all of it has loaded.
  document.getElementById("file-edit-toggle").disabled = true;
  document.getElementById("file-editor").value = "";
  preview.textContent = "Loading...";
  note.classList.add("hidden");
  document.getElementById("file-drawer-title").textContent = path;
  document.getElementById("file-edit-toggle").textContent = "Edit";
  document.getElementById("file-save-btn").classList.add("hidden");
  document.getElementById("file-editor").classList.add("hidden");
  preview.classList.remove("hidden");
  showDrawer("file-drawer", "file-drawer-close");
  let problem = "";
  try {
    const res = await fetch(`/api/file?session_id=${encodeURIComponent(currentSessionId || "")}&path=${encodeURIComponent(path)}`);
    const data = await res.json();
    if (drawerFile !== file) return;
    if (!res.ok) throw new Error(data.detail);
    document.getElementById("file-editor").value = data.content;
    file.saved = document.getElementById("file-editor").value;
    renderMarkdownInto(preview, data.content);
    if (data.lossy) problem = "Editing is off: this file is not UTF-8 text, so saving would damage it.";
    if (data.truncated) problem = "Editing is off: this file is too large, so only the first part is shown.";
  } catch (err) {
    if (drawerFile !== file) return;
    preview.textContent = err.message || "Unable to read file.";
    problem = "Editing is off: this file did not load.";
  }
  document.getElementById("file-edit-toggle").disabled = Boolean(problem);
  note.textContent = problem;
  note.classList.toggle("hidden", !problem);
}

function closeFileDrawer() {
  drawerFile = null;
  hideDrawer("file-drawer");
}

function inspectorMaxWidth() {
  const vw = (typeof window !== "undefined" && window.innerWidth) || 1280;
  const viewportMax = Math.max(INSPECTOR_MIN_WIDTH, vw - 224 - 6 - 180);
  return Math.max(INSPECTOR_MIN_WIDTH, Math.min(INSPECTOR_MAX_WIDTH, viewportMax));
}

function clampInspectorWidth(width) {
  const max = inspectorMaxWidth();
  const n = Number(width);
  return Math.round(Math.max(INSPECTOR_MIN_WIDTH, Math.min(max, Number.isFinite(n) ? n : INSPECTOR_DEFAULT_WIDTH)));
}

function scheduleInspectorGraphRender() {
  const run = () => {
    inspectorRenderRaf = null;
    const box = document.getElementById("swarm-graph");
    if (box && activeInsp === "swarm" && swarmView === "graph") {
      box.dataSig = "";
      renderSwarmGraph();
    }
  };
  if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
    if (inspectorRenderRaf !== null) return;
    inspectorRenderRaf = window.requestAnimationFrame(run);
  } else {
    run();
  }
}

function applyInspectorWidth(width, rerender = false) {
  inspectorWidth = clampInspectorWidth(width);
  const rootEl = document.documentElement;
  if (rootEl && rootEl.style) {
    if (typeof rootEl.style.setProperty === "function") rootEl.style.setProperty("--inspector-width", `${inspectorWidth}px`);
    else rootEl.style["--inspector-width"] = `${inspectorWidth}px`;
  }
  const handle = document.getElementById("inspector-resizer");
  if (handle) {
    handle.setAttribute("aria-valuemin", String(INSPECTOR_MIN_WIDTH));
    handle.setAttribute("aria-valuemax", String(inspectorMaxWidth()));
    handle.setAttribute("aria-valuenow", String(inspectorWidth));
    handle.title = `Drag to resize the inspector sidebar (${INSPECTOR_MIN_WIDTH}-${inspectorMaxWidth()}px)`;
  }
  if (rerender) scheduleInspectorGraphRender();
  return inspectorWidth;
}

function saveInspectorWidth() {
  try { localStorage.setItem(INSPECTOR_WIDTH_KEY, String(inspectorPreferredWidth)); } catch {}
}

function setInspectorPreferredWidth(width, rerender = true) {
  const n = Number(width);
  inspectorPreferredWidth = Math.max(INSPECTOR_MIN_WIDTH, Math.min(INSPECTOR_MAX_WIDTH, Number.isFinite(n) ? n : INSPECTOR_DEFAULT_WIDTH));
  applyInspectorWidth(inspectorPreferredWidth, rerender);
  saveInspectorWidth();
}

function initInspectorResizer() {
  let saved = null;
  try { saved = localStorage.getItem(INSPECTOR_WIDTH_KEY); } catch {}
  if (saved != null && Number.isFinite(Number(saved))) {
    inspectorPreferredWidth = Math.max(INSPECTOR_MIN_WIDTH, Math.min(INSPECTOR_MAX_WIDTH, Number(saved)));
  }
  applyInspectorWidth(inspectorPreferredWidth, false);
  const handle = document.getElementById("inspector-resizer");
  if (!handle) return;
  handle.onpointerdown = (e) => {
    if (e.button != null && e.button !== 0) return;
    e.preventDefault?.();
    const startX = Number(e.clientX) || 0;
    const startWidth = inspectorWidth;
    handle.classList.add("dragging");
    document.body.classList.add("resizing-inspector");
    // The inspector is on the right edge: dragging the divider left widens it, dragging right narrows it.
    const move = (ev) => applyInspectorWidth(startWidth - ((Number(ev.clientX) || 0) - startX), true);
    const up = () => {
      handle.classList.remove("dragging");
      document.body.classList.remove("resizing-inspector");
      inspectorPreferredWidth = inspectorWidth;
      saveInspectorWidth();
      if (typeof document.removeEventListener === "function") {
        document.removeEventListener("pointermove", move);
        document.removeEventListener("pointerup", up);
        document.removeEventListener("pointercancel", up);
      }
    };
    document.addEventListener("pointermove", move);
    document.addEventListener("pointerup", up);
    document.addEventListener("pointercancel", up);
  };
  handle.onkeydown = (e) => {
    const key = e.key;
    if (key === "ArrowLeft") setInspectorPreferredWidth(inspectorWidth + 16);
    else if (key === "ArrowRight") setInspectorPreferredWidth(inspectorWidth - 16);
    else if (key === "Home") setInspectorPreferredWidth(INSPECTOR_MIN_WIDTH);
    else if (key === "End") setInspectorPreferredWidth(INSPECTOR_MAX_WIDTH);
    else return;
    e.preventDefault?.();
  };
  handle.ondblclick = () => setInspectorPreferredWidth(INSPECTOR_DEFAULT_WIDTH);
}

// Wire events
initInspectorResizer();
document.getElementById("mode-light").onclick = () => setMode("light");
document.getElementById("mode-overnight").onclick = () => setMode("overnight");
document.querySelectorAll(".tab[data-insp]").forEach(b => b.onclick = () => switchInsp(b.dataset.insp));
document.getElementById("refresh-btn").onclick = fetchState;
document.getElementById("swarm-view-graph").onclick = () => setSwarmView("graph");
document.getElementById("swarm-view-list").onclick = () => setSwarmView("list");
document.getElementById("send-chat-btn").onclick = () => sendChat();
document.getElementById("chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendChat(); }
});

document.getElementById("new-session-btn").onclick = () => {
  detachRun();
  intakePending = false;
  attachedFile = null;
  document.getElementById("context-pill").textContent = "No file attached";
  closeAgentDrawer();
  closeFileDrawer();
  const s = makeSession("New orchestrator", []);
  sessions.unshift(s);
  currentSessionId = s.id;
  chatHistory = [];
  persistChat();
  renderChatMessages();
  fetchState();
  if (activeInsp === "board") loadBoard();
  document.getElementById("chat-input").focus();
};

document.getElementById("stop-all-btn").onclick = async () => {
  try {
    const d = await apiPost("/api/sessions/stop_all", { session_id: currentSessionId });
    notify(d.message || "Stopped all");
    fetchState();
  } catch (err) {
    notify(err.message);
  }
};

document.getElementById("sync-btn").onclick = async () => {
  notify("Syncing to private GitHub...");
  try {
    const s = currentSession();
    if (s) await apiPost("/api/sessions", { id: s.id, title: s.title, messages: fitChat(chatHistory) });
    const d = await apiPost("/api/sessions/sync", { reason: s?.title || "manual sync" });
    notify(d.message || "Synced");
  } catch (err) {
    notify(err.message);
  }
};

document.getElementById("clear-chat-btn").onclick = async () => {
  if (chatStreaming) {
    // The run saves its chat when it ends, so it has to end first.
    const history = chatHistory;
    try { await apiPost("/api/sessions/stop_all", { session_id: currentSessionId }); }
    catch (err) { notify(err.message); return; }
    if (chatHistory !== history) return;
  }
  detachRun();
  intakePending = false;
  chatHistory = [];
  persistChat();
  renderChatMessages();
};

document.getElementById("compact-chat-btn").onclick = async () => {
  if (chatStreaming) { notify("Stop the active reply before compacting"); return; }
  if (chatHistory.length < 3) { notify("Need at least 3 messages to compact"); return; }
  notify("Compacting session...");
  try {
    const data = await apiPost("/api/chat/compact", {
      model: document.getElementById("model-select").value,
      messages: fitChat(chatHistory)
    });
    chatHistory = data.messages || [];
    persistChat();
    renderChatMessages();
    notify(data.message || "Session compacted");
  } catch (err) {
    notify(err.message);
  }
};

document.getElementById("board-post-btn").onclick = async () => {
  const inp = document.getElementById("board-input");
  const msg = inp.value.trim();
  if (!msg) return;
  inp.value = "";
  try { await apiPost("/api/board", { sender: "kayne", message: msg, session_id: currentSessionId }); loadBoard(); }
  catch (err) { notify(err.message); }
};
document.getElementById("board-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); document.getElementById("board-post-btn").click(); }
});
document.getElementById("board-compact-btn").onclick = async () => {
  notify("Compacting board...");
  try { const d = await apiPost("/api/board/compact", { model: document.getElementById("model-select").value, session_id: currentSessionId }); loadBoard(); notify(d.message); }
  catch (err) { notify(err.message); }
};

document.getElementById("drawer-tab-info").onclick = () => setDrawerTab("info");
document.getElementById("drawer-tab-term").onclick = () => setDrawerTab("term");
document.getElementById("drawer-tab-diff").onclick = () => setDrawerTab("diff");
document.getElementById("drawer-close").onclick = closeAgentDrawer;

document.getElementById("file-drawer-close").onclick = closeFileDrawer;
document.getElementById("file-attach-btn").onclick = () => {
  if (!drawerFile) return;
  attachedFile = { path: drawerFile.path };
  document.getElementById("context-pill").textContent = `Attached: ${drawerFile.path}`;
  notify(`Attached ${drawerFile.path} to Chat`);
};
document.getElementById("file-edit-toggle").onclick = () => {
  fileEditing = !fileEditing;
  document.getElementById("file-edit-toggle").textContent = fileEditing ? "Preview" : "Edit";
  document.getElementById("file-save-btn").classList.toggle("hidden", !fileEditing);
  document.getElementById("file-editor").classList.toggle("hidden", !fileEditing);
  document.getElementById("file-preview").classList.toggle("hidden", fileEditing);
  if (!fileEditing) renderMarkdownInto(document.getElementById("file-preview"), document.getElementById("file-editor").value);
};
document.getElementById("file-save-btn").onclick = async () => {
  if (!drawerFile) return;
  const file = drawerFile;
  const content = document.getElementById("file-editor").value;
  try {
    const d = await apiPost("/api/file", { session_id: currentSessionId, path: file.path, content });
    file.saved = content;
    notify(d.message || "Saved");
    fetchState();
  } catch (err) { notify(err.message); }
};

// Capture phase, so Escape also gets out of the terminal
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || e.isComposing) return;
  if (openMenuSessionId) return closeSessionMenu();
  if (drawerWorker) return closeAgentDrawer();
  if (!drawerFile) return;
  const unsaved = document.getElementById("file-editor").value !== drawerFile.saved;
  if (unsaved && !confirm("Discard unsaved changes?")) return;
  closeFileDrawer();
}, true);

document.addEventListener("click", () => {
  if (openMenuSessionId) { openMenuSessionId = null; renderSessions(); }
});

// Refresh every 4s while something runs, every 16s when idle, and not at all while the tab is hidden.
let idleTicks = 0;
function pollTick() {
  if (document.hidden) return;
  const busy = chatStreaming || state.active_coordinator || state.live_sessions.some(s => s.status === "running" || s.status === "waiting");
  idleTicks = busy ? 0 : idleTicks + 1;
  if (idleTicks % 4 === 0) fetchState();
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) fetchState(); });
if (window.addEventListener) window.addEventListener("resize", () => {
  applyInspectorWidth(inspectorPreferredWidth, false);
  const box = document.getElementById("swarm-graph");
  if (box) { box.dataSig = ""; renderSwarmGraph(); }
});

restoreChat().then(fetchState).then(() => {
  const active = state.active_coordinator;
  if (active !== currentSessionId && sessions.some(s => s.id === active)) switchSession(active);
});
setInterval(pollTick, 4000);
