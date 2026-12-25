// Runs ui/static/app.js against a small fake DOM and fetch. Usage: node tests/test_ui_logic.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const ui = new URL("../ui/", import.meta.url);
const html = readFileSync(new URL("index.html", ui), "utf8");
const source = readFileSync(new URL("static/app.js", ui), "utf8");
const graphSource = readFileSync(new URL("static/graph.js", ui), "utf8");

function makePage({ files = {}, chat, storage: initialStorage } = {}) {
  const document = { listeners: {}, hidden: false, body: null };
  class El {
    constructor(id = "") {
      Object.assign(this, { id, children: [], parentElement: null, dataset: {}, attrs: {}, style: {}, value: "", textContent: "", inert: false, disabled: false, options: [], selectedOptions: [], listeners: {} });
      this.classes = new Set();
      this.classList = {
        add: (...c) => c.forEach(x => this.classes.add(x)),
        remove: (...c) => c.forEach(x => this.classes.delete(x)),
        contains: c => this.classes.has(c),
        toggle: (c, on = !this.classes.has(c)) => { on ? this.classes.add(c) : this.classes.delete(c); }
      };
    }
    set className(v) { this.classes = new Set(v.split(" ").filter(Boolean)); }
    set innerHTML(_v) {
      if (this.contains(document.activeElement) && document.activeElement !== this) document.activeElement = document.body;
      this.children.forEach(c => { c.parentElement = null; });
      this.children = [];
    }
    get isConnected() { return Boolean(this.id) || Boolean(this.parentElement?.isConnected); }
    append(...els) { els.forEach(e => { e.parentElement = this; this.children.push(e); }); }
    appendChild(e) { this.append(e); }
    remove() { if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(c => c !== this); this.parentElement = null; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k] ?? null; }
    addEventListener(type, fn) { this.listeners[type] = fn; }
    all() { return this.children.flatMap(c => [c, ...c.all()]); }
    contains(el) { return el === this || this.all().includes(el); }
    querySelectorAll(sel) { return this.all().filter(e => sel === "[data-key]" ? e.dataset.key : sel.split(", ").some(s => e.classes.has(s.slice(1)))); }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    closest(sel) { return this.classes.has(sel.slice(1)) ? this : this.parentElement?.closest(sel) || null; }
    focus() { document.activeElement = this; }
  }
  const byId = {};
  for (const [, id] of html.matchAll(/\sid="([^"]+)"/g)) byId[id] = new El(id);
  byId["file-drawer"].append(byId["file-drawer-close"]);
  byId["agent-drawer"].append(byId["drawer-close"]);
  const docEl = new El("html");
  docEl.style.setProperty = (k, v) => { docEl.style[k] = v; };
  document.body = document.activeElement = new El("body");
  Object.assign(document, {
    documentElement: docEl,
    getElementById: id => { assert.ok(byId[id], `no #${id} in index.html`); return byId[id]; },
    createElement: () => new El(),
    createElementNS: () => {
      const el = new El();
      Object.defineProperty(el, "className", {
        get: () => [...el.classes].join(" "),
        set: () => { throw new TypeError("SVG className is read-only"); }
      });
      const setAttr = el.setAttribute.bind(el);
      el.setAttribute = (k, v) => {
        if (k === "class") el.classes = new Set(String(v).split(/\s+/).filter(Boolean));
        setAttr(k, v);
      };
      return el;
    },
    querySelector: () => ({ content: "token" }),
    querySelectorAll: sel => Object.values(byId).flatMap(e => e.querySelectorAll(sel)),
    addEventListener: (type, fn) => { (document.listeners[type] ||= []).push(fn); }
  });

  const page = { calls: [], document, $: id => byId[id], timers: [], server: { sessions: [], files: ["a.md"], workers: [], live: [], active: null, models: [], run: [] } };
  const json = (data, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => structuredClone(data) });
  const fetch = async (url, opts = {}) => {
    const body = opts.body && JSON.parse(opts.body);
    page.calls.push({ url, body });
    const { server } = page;
    if (url === "/api/chat") return chat(page, opts);
    if (url === "/api/chat/intake") return new Promise(r => { page.answerIntake = () => r(json({ questions: [] })); });

    if (url.startsWith("/api/chat/stream")) {
      const id = new URLSearchParams(url.split("?")[1]).get("session_id");
      if (server.active === id) return hanging(...server.run)(page, opts);
      const s = server.sessions.find(x => x.id === id);
      return s ? hanging({ history: s.messages, active: false, interrupted: Boolean(s.running) })(page, opts) : json({ detail: "Session not found" }, false);
    }
    if (url === "/api/sessions/stop_all") { server.active = null; page.push?.({ done: true, done_reason: "stopped" }); return json({ message: "Stopped" }); }
    if (url.startsWith("/api/state")) return json({ files: server.files, workers: server.workers, live_sessions: server.live, models: server.models, default_models: { light: "m-light", overnight: "m-night" }, active_coordinator: server.active, hardware: server.hardware || {}, mode_budgets: { light: 40, overnight: 85 }, worker_estimates: server.estimates || {}, roles: server.roles || {}, plan: server.plan || null });
    if (url.startsWith("/api/sessions?")) return json({ sessions: [] });
    if (url === "/api/plan" && body) {
      server.planCalls = [...(server.planCalls || []), body];
      const cur = server.sessions.find(s => s.id === body.session_id) || server.sessions[0];
      if (body.action === "approve") cur.plan = { status: "approved", steps: body.steps || cur.plan?.steps || [], updated_at: 2 };
      else cur.plan = { status: "rejected", steps: cur.plan?.steps || [], updated_at: 2 };
      return json({ plan: cur.plan });
    }
    if (url === "/api/sessions" && body) { server.saved = body; return json({ session: {} }); }
    if (url === "/api/sessions") return json({ sessions: server.sessions });
    if (url.startsWith("/api/file")) { const f = files[new URLSearchParams(url.split("?")[1]).get("path")]; return json(f.data, f.ok); }
    return json({});
  };
  const storage = initialStorage || new Map();
  const windowListeners = {};
  const win = { innerWidth: 1280, addEventListener: (type, fn) => { (windowListeners[type] ||= []).push(fn); } };
  page.storage = storage;
  page.window = win;
  page.windowListeners = windowListeners;
  const ctx = vm.createContext({
    document, fetch, console, AbortController, TextDecoder, performance, structuredClone,
    window: win, localStorage: { getItem: k => (storage.has(k) ? storage.get(k) : null), setItem: (k, v) => { storage.set(k, String(v)); } },
    confirm: () => true, prompt: () => null,
    setInterval: fn => page.timers.push(fn), clearInterval() {}, clearTimeout() {},
    setTimeout: (fn, ms) => { if (ms === 2500) page.wake = fn; }
  });
  page.run = code => vm.runInContext(code, ctx);
  page.server.sessions = ["s-1", "s-2"].map(id => ({ id, title: id, messages: [], intake_done: true, workers: [], completed_workers: [], worker_meta: {}, plan: null }));
  vm.runInContext(graphSource, ctx);
  vm.runInContext(source, ctx);
  return page;
}

const settle = () => new Promise(r => setTimeout(r, 20));
const encode = obj => new TextEncoder().encode(JSON.stringify(obj) + "\n");
const chatCalls = page => page.calls.filter(c => c.url === "/api/chat").length;

// Sends some events, then stays open for page.push(event) or page.drop() until aborted
const hanging = (...events) => async (page, { signal }) => {
  const queue = [...events];
  let wake = () => {};
  let dropped = false;
  page.push = ev => { queue.push(ev); wake(); };
  page.drop = () => { dropped = true; wake(); };
  signal.addEventListener("abort", () => wake());
  return { ok: true, body: { getReader: () => ({ async read() {
    while (true) {
      if (signal.aborted) throw new DOMException("stopped", "AbortError");
      if (queue.length) return { value: encode(queue.shift()) };
      if (dropped) throw new TypeError("network lost");
      await new Promise(r => { wake = r; });
    }
  } }) } };
};
const hangingChat = text => hanging(...(text ? [{ message: { content: text } }] : []));
const droppedChat = async () => { throw new TypeError("network lost"); };

async function start(page, text = "go") {
  await settle();
  page.$("chat-input").value = text;
  page.$("send-chat-btn").onclick();
  await settle();
}

const tests = {
  async "clearing or switching during intake drops the late questions"() {
    for (const leave of ['document.getElementById("clear-chat-btn").onclick()', 'switchSession("s-2")']) {
      const page = makePage({ chat: hangingChat("hi") });
      await settle();
      page.run("sessions.forEach(s => { s.intake_done = false; })");
      await start(page);
      assert.ok(page.answerIntake, "intake did not start");
      page.run(leave);
      page.answerIntake();
      await settle();
      assert.equal(chatCalls(page), 0, "the old prompt was sent");
      page.run("sessions.forEach(s => { s.intake_done = true; })");
      await start(page, "next");
      assert.equal(chatCalls(page), 1, "sending is still blocked");
    }
  },

  async "the model list follows LM Studio and keeps the user's choice (#56)"() {
    const page = makePage({});
    await settle();
    const sel = page.$("model-select");
    Object.defineProperty(sel, "options", { get: () => sel.children });
    page.server.models = [{ id: "m-light", name: "Light", installed: false }, { id: "m-night", name: "Night", installed: true }];
    await page.run("fetchState()");
    assert.equal(sel.value, "m-light");
    assert.deepEqual(sel.children.map(o => o.textContent), ["Light (not installed)", "Night"]);
    page.$("mode-overnight").onclick();
    assert.equal(sel.value, "m-night");
    sel.value = "m-light";
    page.server.models = [...page.server.models, { id: "new", name: "New", installed: true }];
    await page.run("fetchState()");
    assert.equal(sel.children.length, 3);
    assert.equal(sel.value, "m-light");
  },
  async "clearing mid-run leaves an empty chat (#61)"() {
    for (const text of ["partial reply", ""]) {
      const page = makePage({ chat: hangingChat(text) });
      await start(page);
      page.$("clear-chat-btn").onclick();
      await settle();
      assert.deepEqual(page.server.saved.messages, []);
      assert.equal(page.run("chatHistory.length"), 0);
    }
  },
  async "stopping keeps the partial reply and stops the workers (#38)"() {
    const page = makePage({ chat: hangingChat("partial reply") });
    await start(page);
    assert.ok(page.$("send-chat-btn").classList.contains("hidden"));
    assert.ok(!page.$("run-banner").classList.contains("hidden"));
    page.run("sendChat()"); // Enter in the chat box
    assert.equal(page.run("chatAbort.signal.aborted"), false);
    await page.$("stop-all-btn").onclick();
    await settle();
    assert.equal(page.run("chatHistory.at(-1).content"), "partial reply");
    assert.ok(page.calls.some(c => c.url === "/api/sessions/stop_all" && c.body.session_id === "s-1"));
    assert.ok(!page.$("send-chat-btn").classList.contains("hidden"));
    assert.ok(page.$("run-banner").classList.contains("hidden"));
  },
  async "auto-resume only continues the chat that lost its connection (#62)"() {
    for (const [action, expected] of [["", 2], ["switchSession('s-2')", 1], ["document.getElementById('clear-chat-btn').onclick()", 1]]) {
      const page = makePage({ chat: droppedChat });
      await start(page);
      page.server.sessions[0].messages = [{ role: "user", content: "go" }];
      page.server.sessions[0].running = true; // the server restarted mid-run
      page.run(action);
      await settle();
      page.wake();
      await settle();
      assert.equal(chatCalls(page), expected, action || "same session");
    }
  },
  async "deleting another session leaves the running chat alone"() {
    const page = makePage({ chat: hangingChat("partial reply") });
    await start(page);
    await page.run("deleteSessionById('s-2')");
    await page.$("stop-all-btn").onclick();
    await settle();
    assert.equal(page.run("chatHistory.at(-1).content"), "partial reply");
  },
  async "a reloaded page follows the active run, and the server saves it (#67)"() {
    const page = makePage({});
    const history = [{ role: "user", content: "goal" }];
    page.server.active = "s-2"; // not the first session in the list
    page.server.sessions[1].messages = [...history, { role: "assistant", content: "old checkpoint" }];
    page.server.run = [{ history, active: true, elapsed_sec: 60 }, { status_update: "Spawned worker `a`" }, { message: { content: "so far" } }];
    await settle();
    assert.equal(page.run("currentSessionId"), "s-2");
    assert.equal(page.run("chatStreaming"), true);
    assert.equal(page.run("chatHistory.length"), 1, "the checkpoint is replaced by the live reply");
    page.server.active = null;
    page.push({ message: { content: ", done" } });
    page.push({ done: true });
    await settle();
    assert.deepEqual(JSON.parse(page.run("JSON.stringify(chatHistory.at(-1))")), { role: "assistant", content: "so far, done", updates: ["Spawned worker `a`"] });
    assert.equal(page.run("chatStreaming"), false);
    assert.equal(page.server.saved, undefined, "the page must not write the chat");
  },
  async "a dropped connection reattaches without repeating text (#67)"() {
    const page = makePage({ chat: hangingChat("one ") });
    await start(page);
    page.server.active = "s-1";
    page.server.run = [{ history: [{ role: "user", content: "go" }], active: true, elapsed_sec: 5 }, { message: { content: "one two" } }];
    page.drop();
    await settle();
    page.wake();
    await settle();
    page.server.active = null;
    page.push({ done: true });
    await settle();
    assert.equal(page.run("chatHistory.at(-1).content"), "one two");
    assert.equal(chatCalls(page), 1);
  },
  async "switching sessions leaves the run going and loads the saved chat (#67)"() {
    const page = makePage({ chat: hangingChat("partial") });
    await start(page);
    page.server.active = "s-1";
    page.server.sessions[1].messages = [{ role: "user", content: "newer on disk" }];
    page.server.saved = undefined;
    page.run("switchSession('s-2')");
    await settle();
    assert.equal(page.run("chatHistory[0].content"), "newer on disk");
    assert.equal(page.run("chatStreaming"), false);
    assert.equal(page.server.saved, undefined);
    assert.ok(!page.calls.some(c => c.url === "/api/sessions/stop_all"));
  },
  async "a message that never reached the server goes back in the box"() {
    const page = makePage({ chat: droppedChat });
    await start(page);
    page.wake();
    await settle();
    assert.equal(page.$("chat-input").value, "go");
    assert.equal(page.run("chatHistory.length"), 0);
  },
  async "a truncated or unreadable file cannot be edited (#60)"() {
    const files = {
      "ok.md": { ok: true, data: { content: "hi", truncated: false } },
      "big.md": { ok: true, data: { content: "start", truncated: true } },
      "bad.md": { ok: false, data: { detail: "Unable to read file" } }
    };
    const page = makePage({ files });
    await settle();
    for (const [path, disabled] of [["ok.md", false], ["big.md", true], ["bad.md", true]]) {
      page.run(`openFileDrawer("${path}")`);
      assert.equal(page.$("file-edit-toggle").disabled, true, "off while loading");
      await settle();
      assert.equal(page.$("file-edit-toggle").disabled, disabled, path);
      assert.equal(page.$("file-note").classList.contains("hidden"), !disabled, path);
    }
  },
  async "polling pauses when hidden, slows when idle, and skips message history (#72)"() {
    const page = makePage({});
    await settle();
    const polls = async ticks => {
      page.calls.length = 0;
      for (let i = 0; i < ticks; i++) { page.timers[0](); await settle(); }
      assert.ok(!page.calls.some(c => c.url === "/api/sessions"), "full session list fetched");
      return page.calls.filter(c => c.url.startsWith("/api/state")).length;
    };
    assert.equal(await polls(8), 2);
    page.server.active = "s-1";
    await page.run("fetchState()");
    assert.equal(await polls(8), 8);
    page.document.hidden = true;
    assert.equal(await polls(8), 0);
  },
  async "focus survives refreshes and returns when a drawer closes (#74)"() {
    const page = makePage({ files: { "a.md": { ok: true, data: { content: "hi" } } } });
    await settle();
    const { document, $ } = page;
    const card = () => $("files-list").children[0];
    const first = card();
    await page.run("fetchState()");
    assert.equal(card(), first, "unchanged list was rebuilt");
    first.focus();
    page.server.files = ["a.md", "b.md"];
    await page.run("fetchState()");
    assert.notEqual(card(), first);
    assert.equal(document.activeElement, card());

    card().onclick();
    await settle();
    assert.equal($("file-drawer").inert, false);
    assert.equal(document.activeElement, $("file-drawer-close"));
    page.server.files = ["a.md"];
    await page.run("fetchState()"); // rebuilds the opener
    document.listeners.keydown.forEach(fn => fn({ key: "Escape" }));
    assert.equal($("file-drawer").inert, true);
    assert.equal(document.activeElement, card());
  },
  async "a chat over 8MB is trimmed below the request cap (#63)"() {
    const page = makePage({ chat: hangingChat("ok") });
    await settle();
    const makeHistory = "chatHistory = Array.from({ length: 500 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', content: 'm' + i + 'x'.repeat(20000) }))";
    page.run(makeHistory);
    page.run("persistChat()");
    await settle();
    const saved = page.calls.filter(c => c.url === "/api/sessions").at(-1);
    assert.ok(JSON.stringify(saved.body).length < 8 * 1024 * 1024, "saved chat exceeds request cap");
    assert.equal(saved.body.messages[0].content.startsWith("m0"), true, "goal was lost");

    page.$("compact-chat-btn").onclick();
    await settle();
    const compact = page.calls.filter(c => c.url === "/api/chat/compact").at(-1);
    assert.ok(JSON.stringify(compact.body).length < 8 * 1024 * 1024, "compact exceeds request cap");
    assert.equal(compact.body.messages[0].content.startsWith("m0"), true, "compact lost the goal");

    page.run(makeHistory);
    page.$("chat-input").value = "next";
    page.$("send-chat-btn").onclick();
    await settle();
    const sent = page.calls.filter(c => c.url === "/api/chat").at(-1);
    assert.ok(JSON.stringify(sent.body).length < 8 * 1024 * 1024, "send exceeds request cap");
    assert.equal(sent.body.messages[0].content.startsWith("m0"), true, "send lost the goal");
  },
  async "the hardware pill shows the mode budget and updates on mode switch"() {
    const page = makePage({});
    await settle();
    assert.equal(page.$("hardware-pill").textContent, "");
    page.server.estimates = {
      light: { mode: "light", budget_pct: 40, max_workers: 1, running_workers: 0, gpu_util_pct: 12, ram_free_pct: 60, parallel_slots: 4 },
      overnight: { mode: "overnight", budget_pct: 85, max_workers: 3, running_workers: 0, gpu_util_pct: 12, ram_free_pct: 60, parallel_slots: 4 }
    };
    await page.run("fetchState()");
    const text = page.$("hardware-pill").textContent;
    for (const part of ["Light 40%", "0/1 workers", "GPU 12%", "RAM 60% free"]) assert.ok(text.includes(part), text);
    page.$("mode-overnight").onclick();
    const next = page.$("hardware-pill").textContent;
    for (const part of ["Overnight 85%", "0/3 workers"]) assert.ok(next.includes(part), next);
    assert.ok(page.$("hardware-pill").title.includes("FACTORY_LIGHT_BUDGET"));
    page.server.estimates.light = { mode: "light", budget_pct: 40, max_workers: 1, running_workers: 1, gpu_util_pct: null, ram_free_pct: null, parallel_slots: 4 };
    page.$("mode-light").onclick();
    await page.run("fetchState()");
    const missing = page.$("hardware-pill").textContent;
    for (const part of ["Light 40%", "1/1 workers", "GPU ?", "RAM ?"]) assert.ok(missing.includes(part), missing);
  },
  async "the hardware pill reports queued workers and the limiting factor"() {
    const page = makePage({});
    await settle();
    page.server.estimates = {
      light: {
        mode: "light", budget_pct: 40, max_workers: 1, running_workers: 1, queued_workers: 2,
        gpu_util_pct: 99, ram_free_pct: 35, parallel_slots: 4,
        limiting_factor: "gpu", limiting_detail: "GPU 99% leaves 1 of 4 slots",
        active_workers: ["busy"], queued_worker_names: ["q1", "q2"]
      }
    };
    await page.run("fetchState()");
    const text = page.$("hardware-pill").textContent;
    for (const part of ["Light 40%", "1/1 running, 2 queued", "limit: gpu", "GPU 99%", "RAM 35% free"]) {
      assert.ok(text.includes(part), text);
    }
    const title = page.$("hardware-pill").title;
    assert.ok(title.includes("GPU 99% leaves 1 of 4 slots"), title);
    assert.ok(title.includes("busy"), title);
    assert.ok(title.includes("q1"), title);
  },
  async "graph model maps roles, statuses, plans and parent edges"() {
    const page = makePage({});
    await settle();
    const raw = page.run(`JSON.stringify(window.SwarmGraph.buildModel({
      roles: {
        scout: { label: "Scout", color: "#38bdf8" },
        planner: { label: "Planner", color: "#fbbf24" },
        creator: { label: "Creator", color: "#34d399" },
        critic: { label: "Critic", color: "#fb7185" },
        general: { label: "Worker", color: "#94a3b8" }
      },
      workers: [{ name: "branch-only", changed_files: 2 }],
      live_sessions: [
        { name: "scout-1", session_id: "s-1", role: "scout", parent: "orchestrator", status: "running", model: "m-light", elapsed_sec: 4, task: "map" },
        { name: "plan-1", session_id: "s-1", role: "planner", parent: "orchestrator", status: "waiting", elapsed_sec: 9, task: "plan" }
      ],
      active_coordinator: "s-1"
    }, {
      id: "s-1",
      workers: ["scout-1", "plan-1", "creator-1", "critic-1", "branch-only"],
      worker_meta: { "critic-1": { role: "critic", parent: "plan-1", model: "m-night" } },
      completed_workers: [
        { name: "creator-1", role: "creator", parent: "plan-1", status: "merged", model: "m-night", elapsed_sec: 12 },
        { name: "critic-1", role: "critic", parent: "plan-1", status: "failed", model: "m-night", elapsed_sec: 3 }
      ],
      plan: { status: "proposed", steps: [{ name: "scout-planned", role: "scout", task: "new", mode: "light" }] }
    }))`);
    const model = JSON.parse(raw);
    const byId = Object.fromEntries(model.nodes.map(n => [n.id, n]));
    assert.equal(byId.orchestrator.status, "running");
    assert.equal(byId["scout-1"].status, "running");
    assert.equal(byId["scout-1"].roleLabel, "Scout");
    assert.equal(byId["scout-1"].color, "#38bdf8");
    assert.equal(byId["plan-1"].status, "waiting");
    assert.equal(byId["creator-1"].status, "merged");
    assert.equal(byId["critic-1"].status, "failed");
    assert.equal(byId["critic-1"].parent, "plan-1");
    assert.equal(byId["branch-only"].status, "finished");
    assert.equal(byId["scout-planned"].status, "planned");
    assert.equal(byId["scout-planned"].roleLabel, "Scout");
    assert.ok(model.edges.some(e => e.from === "plan-1" && e.to === "creator-1"));
    assert.ok(!model.nodes.some(n => n.id === "ghost"));
    assert.equal(page.run('window.SwarmGraph.fallbackWorkerColor("architect-cold")'), "#34d399");
    assert.equal(page.run('window.SwarmGraph.fallbackWorkerColor("scout-health")'), "#38bdf8");
    assert.equal(page.run('window.SwarmGraph.fallbackWorkerColor("red-team-saas")'), "#fb7185");
    assert.notEqual(byId["branch-only"].color, "#94a3b8");
    const layout1 = JSON.parse(page.run(`JSON.stringify(window.SwarmGraph.layoutGraph(${JSON.stringify(model.nodes)}, 332))`));
    const layout2 = JSON.parse(page.run(`JSON.stringify(window.SwarmGraph.layoutGraph(${JSON.stringify(model.nodes)}, 332))`));
    assert.deepEqual(layout1, layout2, "layout is stable across renders");
    const rootCenter = { x: layout1.positions.orchestrator.x + layout1.positions.orchestrator.w / 2, y: layout1.positions.orchestrator.y + 18 };
    assert.ok(Math.abs(rootCenter.x - layout1.width / 2) < 2, "orchestrator centered horizontally");
    const centers = Object.entries(layout1.positions).filter(([id]) => id !== "orchestrator")
      .map(([, p]) => ({ x: p.x + p.w / 2, y: p.y + 18 }));
    assert.ok(centers.some(c => c.x < rootCenter.x - 10), "some nodes orbit left of orchestrator");
    assert.ok(centers.some(c => c.x > rootCenter.x + 10), "some nodes orbit right of orchestrator");
    assert.ok(centers.some(c => c.y < rootCenter.y - 10), "some nodes orbit above orchestrator");
    assert.ok(centers.some(c => c.y > rootCenter.y + 10), "some nodes orbit below orchestrator");
    // A stale state.plan from another session must not add planned nodes.
    const stale = JSON.parse(page.run(`JSON.stringify(window.SwarmGraph.buildModel({
      roles: {}, workers: [], live_sessions: [], plan: { status: "proposed", steps: [{ name: "ghost-plan", role: "scout", task: "x" }] }
    }, { id: "s-2", workers: [], completed_workers: [], plan: null }))`));
    assert.ok(!stale.nodes.some(n => n.id === "ghost-plan"));
  },
  async "swarm graph renders glowing nodes, opens the drawer, and toggles to list"() {
    const page = makePage({});
    await settle();
    page.server.roles = {
      scout: { label: "Scout", color: "#38bdf8", default_mode: "light", can_spawn: [] },
      planner: { label: "Planner", color: "#fbbf24", default_mode: "overnight", can_spawn: ["scout"] },
      general: { label: "Worker", color: "#94a3b8", default_mode: "light", can_spawn: [] }
    };
    page.server.live = [{ name: "scout-1", session_id: "s-1", role: "scout", parent: "orchestrator", status: "running", mode: "light", model: "m-light", elapsed_sec: 3, task: "map", last_event: "searching" }];
    page.server.workers = [{ name: "scout-1", changed_files: 0, dirty: false, subject: "branch only" }];
    page.run('sessions[0].workers = ["scout-1"]');
    await page.run("fetchState()");
    const graph = page.$("swarm-graph");
    const inner = graph.children[0];
    const nodes = inner.children.filter(c => c.dataset.node);
    assert.deepEqual(nodes.map(n => n.dataset.node), ["orchestrator", "scout-1"]);
    const scoutNode = nodes.find(n => n.dataset.node === "scout-1");
    assert.equal(scoutNode.dataset.status, "running");
    assert.equal(scoutNode.dataset.role, "scout");
    assert.ok(scoutNode.classList.contains("node-running"));
    assert.equal(scoutNode.dataset.tone, "neon");
    assert.ok(scoutNode.classList.contains("node-live"));
    assert.equal(scoutNode.getAttribute("title"), null, "no duplicate native title tooltip");
    assert.ok(scoutNode.getAttribute("aria-label").includes("Scout"));
    const edges = inner.querySelectorAll(".swarm-edge");
    assert.ok(edges.length > 0);
    assert.ok(edges.some(e => e.classList.contains("edge-live")));
    const liveEdge = edges.find(e => e.dataset.key === "edge:scout-1");
    assert.ok(liveEdge && liveEdge.getAttribute("d").includes(" C "), "curved SVG path");
    scoutNode.onclick();
    assert.equal(page.run("drawerWorker"), "scout-1");
    assert.equal(page.$("agent-drawer").inert, false);

    page.$("swarm-view-list").onclick();
    assert.ok(page.$("swarm-graph-wrap").classList.contains("hidden"));
    assert.ok(!page.$("swarm-list-wrap").classList.contains("hidden"));
    assert.equal(page.$("swarm-view-list").classList.contains("active"), true);
    const cards = page.$("agent-cards").children;
    const card = cards.find(el => el.classList.contains("agent-card"));
    assert.ok(card);
    assert.ok(card.all().some(el => el.classList.contains("role-badge") && el.textContent === "Scout"));
    page.$("swarm-view-graph").onclick();
    assert.ok(!page.$("swarm-graph-wrap").classList.contains("hidden"));
    assert.ok(page.$("swarm-list-wrap").classList.contains("hidden"));
  },
  async "inspector sidebar resizes with min/max, keyboard and persistence"() {
    const page = makePage({});
    await settle();
    const handle = page.$("inspector-resizer");
    assert.equal(page.run("inspectorWidth"), 344);
    assert.equal(page.document.documentElement.style["--inspector-width"], "344px");
    handle.onkeydown({ key: "ArrowLeft", preventDefault() {} });
    assert.equal(page.run("inspectorWidth"), 360);
    assert.equal(page.document.documentElement.style["--inspector-width"], "360px");
    handle.onkeydown({ key: "ArrowRight", preventDefault() {} });
    assert.equal(page.run("inspectorWidth"), 344);
    for (let i = 0; i < 60; i++) handle.onkeydown({ key: "ArrowRight", preventDefault() {} });
    assert.equal(page.run("inspectorWidth"), 280);
    for (let i = 0; i < 80; i++) handle.onkeydown({ key: "ArrowLeft", preventDefault() {} });
    assert.equal(page.run("inspectorWidth"), 760);
    handle.onkeydown({ key: "Home", preventDefault() {} });
    assert.equal(page.run("inspectorWidth"), 280);
    handle.onkeydown({ key: "End", preventDefault() {} });
    assert.equal(page.run("inspectorWidth"), 760);
    assert.equal(page.storage.get("kaynes_factory_inspector_width_v1"), "760");
    handle.ondblclick();
    assert.equal(page.run("inspectorWidth"), 344);
    // pointer drag: resizer follows pointer and clamps at max
    handle.onpointerdown({ button: 0, clientX: 500, preventDefault() {} });
    assert.ok(handle.classList.contains("dragging"));
    page.document.listeners.pointermove.at(-1)({ clientX: 300 });
    assert.equal(page.run("inspectorWidth"), 544, "dragging the divider left widens the inspector");
    page.document.listeners.pointermove.at(-1)({ clientX: 5000 });
    assert.equal(page.run("inspectorWidth"), 280, "dragging right narrows to the min");
    page.document.listeners.pointermove.at(-1)({ clientX: -5000 });
    assert.equal(page.run("inspectorWidth"), 760, "dragging left widens to the max");
    page.document.listeners.pointerup.at(-1)({});
    assert.ok(!handle.classList.contains("dragging"));
    assert.equal(page.storage.get("kaynes_factory_inspector_width_v1"), "760");

    // width loads from storage, then re-clamps when the window shrinks
    const savedPage = makePage({ storage: new Map([["kaynes_factory_inspector_width_v1", "520"]]) });
    await settle();
    assert.equal(savedPage.run("inspectorWidth"), 520);
    assert.equal(savedPage.document.documentElement.style["--inspector-width"], "520px");
    savedPage.run("setInspectorPreferredWidth(760, false)");
    assert.equal(savedPage.storage.get("kaynes_factory_inspector_width_v1"), "760");
    savedPage.window.innerWidth = 981;
    savedPage.windowListeners.resize.forEach(fn => fn());
    assert.equal(savedPage.run("inspectorWidth"), 571);
    assert.equal(savedPage.storage.get("kaynes_factory_inspector_width_v1"), "760");
    assert.equal(savedPage.$("inspector-resizer").getAttribute("aria-valuemax"), "571");
    assert.ok(savedPage.$("inspector-resizer").title.includes("280-571px"));
    savedPage.window.innerWidth = 1280;
    savedPage.windowListeners.resize.forEach(fn => fn());
    assert.equal(savedPage.run("inspectorWidth"), 760, "preferred width restored when viewport grows again");
  },
  async "circular layout avoids overlaps and routes every edge"() {
    const page = makePage({});
    await settle();
    const geo = JSON.parse(page.run(`(() => {
      const nodes = [{ id: "orchestrator", isRoot: true, label: "Orchestrator", status: "idle", color: "#e2e8f0" }];
      for (let i = 0; i < 11; i++) nodes.push({ id: "worker-" + i, label: "worker-" + i, status: i % 3 ? "merged" : "running", color: "#38bdf8" });
      const edges = nodes.filter(n => !n.isRoot).map(n => ({ from: "orchestrator", to: n.id }));
      const L = window.SwarmGraph.layoutGraph(nodes, 332);
      const pts = nodes.map(n => { const p = L.positions[n.id]; return { id: n.id, x: p.x + p.w / 2, y: p.y + 18, w: p.w, p }; });
      let overlaps = 0, out = 0;
      for (const pt of pts) {
        if (pt.p.x < 0 || pt.p.x + pt.p.w > L.width || pt.p.y < 0 || pt.p.y + pt.p.h > L.height) out++;
      }
      for (let i = 0; i < pts.length; i++) for (let j = i + 1; j < pts.length; j++) {
        const a = pts[i], b = pts[j];
        if (Math.abs(a.x - b.x) < (a.w + b.w) / 2 + 6 && Math.abs(a.y - b.y) < 42) overlaps++;
      }
      const geom = new Map(pts.map(p => [p.id, { x: p.x, y: p.y, r: window.SwarmGraph.dotSize(nodes.find(n => n.id === p.id), edges) / 2 }]));
      const obs = [];
      for (const p of pts) {
        const g = geom.get(p.id);
        obs.push({ id: p.id, kind: "circle", x: p.x, y: p.y, r: g.r });
        obs.push({ id: p.id + ":label", kind: "rect", x: p.p.x + 2, y: p.p.y + 18 + g.r + 5, w: p.p.w - 4, h: 15 });
      }
      const modes = {};
      let fallback = 0;
      for (const e of edges) {
        const r = window.SwarmGraph.routeEdge(geom.get(e.from), geom.get(e.to), obs, L.width, L.height, e.from, e.to);
        modes[r.mode] = (modes[r.mode] || 0) + 1;
        if (r.mode === "fallback") fallback++;
      }
      return JSON.stringify({ overlaps, out, modes, fallback, W: L.width, H: L.height });
    })()`));
    assert.equal(geo.overlaps, 0, JSON.stringify(geo));
    assert.equal(geo.out, 0, JSON.stringify(geo));
    assert.equal(geo.fallback, 0, JSON.stringify(geo));
    assert.ok(geo.W <= 332 && geo.H >= 280, JSON.stringify(geo));
  },
  async "matte idle nodes, neon running nodes, hover activity and click-to-inspect work"() {
    const page = makePage({});
    await settle();
    page.server.roles = {
      scout: { label: "Scout", color: "#38bdf8", default_mode: "light", can_spawn: [] },
      creator: { label: "Creator", color: "#34d399", default_mode: "overnight", can_spawn: [] },
      general: { label: "Worker", color: "#94a3b8", default_mode: "light", can_spawn: [] }
    };
    page.server.live = [{
      name: "scout-1", session_id: "s-1", role: "scout", parent: "orchestrator", status: "running",
      mode: "light", model: "m-light", elapsed_sec: 12, task: "research the cold chain market",
      last_event: 'Searching web: "cold chain market size"'
    }];
    page.run(`sessions[0].workers = ["scout-1", "creator-1"];
      sessions[0].completed_workers = [{ name: "creator-1", role: "creator", parent: "orchestrator", status: "merged", model: "m-night", elapsed_sec: 31, summary: "Wrote 4 cold chain concepts" }];
      sessions[0].worker_meta = { "creator-1": { role: "creator", parent: "orchestrator", model: "m-night" } };
      sessions[0].plan = { status: "proposed", updated_at: 1, steps: [{ name: "plan-1", role: "scout", task: "explore pricing", mode: "light" }] };`);
    await page.run("fetchState()");
    const inner = page.$("swarm-graph").children[0];
    const nodes = inner.children.filter(c => c.dataset.node);
    const scout = nodes.find(n => n.dataset.node === "scout-1");
    const creator = nodes.find(n => n.dataset.node === "creator-1");
    const planned = nodes.find(n => n.dataset.node === "plan-1");
    const root = nodes.find(n => n.dataset.node === "orchestrator");
    for (const n of [root, scout, creator, planned]) {
      assert.ok(n.querySelectorAll(".node-dot").length === 1, `${n.dataset.node} renders one dot`);
      assert.ok(n.querySelectorAll(".node-label").length === 1, `${n.dataset.node} renders one label`);
    }
    assert.ok(Number(root.querySelectorAll(".node-dot")[0].dataset.dot) > Number(scout.querySelectorAll(".node-dot")[0].dataset.dot));
    assert.equal(root.querySelectorAll(".node-label")[0].textContent, "Orchestrator");
    assert.equal(page.run('window.SwarmGraph.dotSize({ id: "a" }, [{ from: "a", to: "b" }])'), 11.2);
    assert.ok(page.run('window.SwarmGraph.dotSize({ id: "hub" }, [{ from: "hub", to: "a" }, { from: "hub", to: "b" }, { from: "hub", to: "c" }])') > 11.2);
    const routeDirect = JSON.parse(page.run('JSON.stringify(window.SwarmGraph.routeEdge({ x: 82, y: 60 }, { x: 82, y: 240 }, [], 320))'));
    const routeDetour = JSON.parse(page.run('JSON.stringify(window.SwarmGraph.routeEdge({ x: 82, y: 60 }, { x: 82, y: 240 }, [{ x: 82, y: 150, r: 7 }], 320))'));
    assert.equal(routeDirect.dx, 0);
    assert.notEqual(routeDetour.dx, 0);
    assert.notEqual(routeDetour.d, routeDirect.d);
    assert.equal(scout.dataset.tone, "neon");
    assert.ok(scout.classList.contains("node-live"));
    assert.equal(creator.dataset.tone, "matte");
    assert.ok(creator.classList.contains("node-matte"));
    assert.ok(!creator.classList.contains("node-live"));
    assert.equal(page.run('window.SwarmGraph.nodeColor({ status: "running", color: "#38bdf8" })'), "#38bdf8");
    const matte = page.run('window.SwarmGraph.nodeColor({ status: "merged", color: "#38bdf8" })');
    assert.notEqual(matte, "#38bdf8");
    assert.match(matte, /^#[0-9a-f]{6}$/);
    assert.equal(page.run('window.SwarmGraph.activityText({ status: "running", summary: \'Searching web: "xyz"\', task: "map" })'), 'Searching web: "xyz"');

    const tip = inner.querySelectorAll(".swarm-tooltip")[0];
    assert.ok(tip.classList.contains("hidden"));
    scout.onmouseenter();
    assert.ok(!tip.classList.contains("hidden"));
    assert.ok(tip.textContent.includes("Scout"));
    assert.ok(tip.textContent.includes('Searching web: "cold chain market size"'));
    assert.ok(tip.textContent.includes("running"));
    scout.onmouseleave();
    assert.ok(tip.classList.contains("hidden"));
    scout.onfocus();
    assert.ok(!tip.classList.contains("hidden"));
    scout.onmouseenter();
    scout.onmouseleave();
    assert.ok(!tip.classList.contains("hidden"), "focus keeps tooltip while pointer leaves");
    scout.onblur();
    assert.ok(tip.classList.contains("hidden"));
    assert.equal(planned.getAttribute("aria-disabled"), "true");
    planned.onmouseenter();
    assert.ok(!tip.classList.contains("hidden"));
    assert.ok(tip.textContent.includes("Planned: explore pricing"));
    assert.equal(planned.onclick, undefined);
    planned.onmouseleave();
    assert.ok(tip.classList.contains("hidden"));
    creator.onmouseenter();
    assert.ok(tip.textContent.includes("Wrote 4 cold chain concepts"));
    assert.ok(!tip.classList.contains("hidden"));
    creator.onmouseleave();

    creator.onclick();
    assert.equal(page.run("drawerWorker"), "creator-1");
    assert.equal(page.$("agent-drawer").inert, false);
    assert.ok(page.$("drawer-meta").textContent.includes("Creator"));
    assert.ok(page.$("drawer-meta").textContent.includes("merged"));
    page.run("closeAgentDrawer()");

    scout.onclick();
    assert.equal(page.run("drawerWorker"), "scout-1");
    assert.equal(page.$("agent-drawer").inert, false);
    assert.ok(page.$("drawer-meta").textContent.includes("Scout"));
    assert.ok(page.$("drawer-task").textContent.includes("cold chain market"));
  },
  async "plan panel previews steps, saves edits, approves and rejects"() {
    const page = makePage({});
    await settle();
    page.run(`state.roles = { scout: { label: "Scout", color: "#38bdf8" }, general: { label: "Worker", color: "#94a3b8" } };
      state.models = [{ id: "m-light", name: "Light (Local)", installed: true }, { id: "m-night", name: "Night (Local)", installed: false }];
      sessions[0].plan = { status: "proposed", updated_at: 1, steps: [{ name: "scout-1", role: "scout", task: "map market", mode: "light", model: "m-light" }] };
      renderSwarm();`);
    const panel = page.$("plan-panel");
    assert.ok(!panel.classList.contains("hidden"));
    const all = () => panel.all();
    assert.ok(all().some(el => el.dataset.key === "plan:0:task" && el.value === "map market"));
    const graphInner = page.$("swarm-graph").children[0];
    assert.ok(graphInner.children.some(c => c.dataset.node === "scout-1" && c.dataset.status === "planned"));
    const task = all().find(el => el.dataset.key === "plan:0:task");
    task.value = "map market and adjacent niches";
    task.oninput({ target: task });
    // Add a step, then remove it: edits and the added/removed step must survive the rebuild.
    all().find(el => el.dataset.key === "plan:add").onclick();
    assert.equal(page.run("planDraft.length"), 2);
    const addedTask = all().find(el => el.dataset.key === "plan:1:task");
    assert.ok(addedTask, "added step row rendered");
    addedTask.value = "scratch";
    addedTask.oninput({ target: addedTask });
    all().find(el => el.dataset.key === "plan:1:remove").onclick();
    assert.equal(page.run("planDraft.length"), 1);
    assert.equal(page.run("planDraft[0].task"), "map market and adjacent niches");
    assert.equal(all().find(el => el.dataset.key === "plan:0:task").value, "map market and adjacent niches");
    all().find(el => el.dataset.key === "plan:save-approve").onclick();
    await settle();
    const approve = page.server.planCalls.at(-1);
    assert.equal(approve.action, "approve");
    assert.equal(approve.session_id, "s-1");
    assert.equal(approve.steps.length, 1);
    assert.equal(approve.steps[0].name, "scout-1");
    assert.equal(approve.steps[0].task, "map market and adjacent niches");
    assert.ok(panel.classList.contains("hidden"), "panel hides after approval");

    page.run(`sessions[0].plan = { status: "proposed", updated_at: 3, steps: [{ name: "critic-1", role: "general", task: "review it", mode: "light", model: "" }] };
      renderSwarm();`);
    assert.ok(!panel.classList.contains("hidden"));
    all().find(el => el.dataset.key === "plan:reject").onclick();
    await settle();
    assert.equal(page.server.planCalls.at(-1).action, "reject");
    assert.ok(panel.classList.contains("hidden"));
    assert.ok(!page.$("swarm-graph-wrap").classList.contains("hidden"));
  },
  async "worker trace surfaces model mode merge commits artifacts and failures (#108)"() {
    const page = makePage({});
    await settle();
    page.server.roles = {
      scout: { label: "Scout", color: "#38bdf8" },
      analyst: { label: "Analyst", color: "#a78bfa" },
      creator: { label: "Creator", color: "#34d399" },
      general: { label: "Worker", color: "#94a3b8" }
    };
    page.server.live = [{
      name: "live-1", session_id: "s-1", role: "creator", parent: "orchestrator", status: "running",
      mode: "overnight", model: "m-night", elapsed_sec: 4, task: "write report"
    }];
    page.server.workers = [
      {
        name: "unmerged-1", role: "analyst", parent: "orchestrator", model: "m-night", mode: "overnight",
        state: "unmerged", merge_status: "unmerged", stranded: true, commits: 2, commit: "abc1234",
        files: ["sessions/s-1/files/a.md"], changed_files: 1, dirty: true,
        expected_outputs: ["sessions/s-1/files/a.md"], missing_outputs: [], empty_outputs: []
      },
      {
        name: "noop-1", role: "scout", parent: "orchestrator", model: "m-light", mode: "light",
        state: "no_op", merge_status: "unmerged", stranded: true, commits: 0, commit: "",
        files: [], changed_files: 0, dirty: false
      }
    ];
    page.run(`sessions[0].workers = ["live-1", "unmerged-1", "noop-1", "ghost-1", "merged-1", "failed-1"];
      sessions[0].worker_meta = {
        "ghost-1": { role: "scout", parent: "orchestrator", model: "m-light", mode: "light", output_files: ["files/never.md"] },
        "merged-1": { role: "creator", parent: "orchestrator", model: "m-night", mode: "overnight" }
      };
      sessions[0].completed_workers = [
        { name: "merged-1", role: "creator", parent: "orchestrator", status: "merged", merge_status: "merged", state: "merged",
          model: "m-night", mode: "overnight", commits: 3, commit: "def5678", files: ["report.md"], exit_reason: "merged",
          stranded: false, elapsed_sec: 20 },
        { name: "failed-1", role: "analyst", parent: "orchestrator", status: "failed", merge_status: "failed", state: "failed",
          model: "m-night", mode: "overnight", commits: 1, commit: "aaa1111", files: [],
          expected_outputs: ["sessions/s-1/files/out.md"], missing_outputs: ["sessions/s-1/files/out.md"],
          exit_reason: "missing_outputs", stranded: false, elapsed_sec: 7, summary: "ended without output" }
      ];`);
    await page.run("fetchState()");
    const cards = page.$("agent-cards");
    const card = name => cards.all().find(el => el.dataset.key === `agent:${name}`);
    const merged = card("merged-1");
    assert.ok(merged);
    assert.equal(merged.dataset.state, "merged");
    const mergedText = merged.all().map(el => el.textContent).join(" ");
    for (const part of ["merged", "m-night", "overnight", "3 commits", "def5678"]) assert.ok(mergedText.includes(part), mergedText);

    const unmerged = card("unmerged-1");
    assert.ok(unmerged);
    assert.equal(unmerged.dataset.state, "unmerged");
    assert.equal(unmerged.dataset.stranded, "true");
    const unmergedText = unmerged.all().map(el => el.textContent).join(" ");
    for (const part of ["unmerged", "stranded", "overnight", "m-night", "2 commits", "abc1234", "sessions/s-1/files/a.md"]) {
      assert.ok(unmergedText.includes(part), unmergedText);
    }

    const noop = card("noop-1");
    assert.ok(noop);
    assert.equal(noop.dataset.state, "no_op");
    assert.ok(noop.all().map(el => el.textContent).join(" ").includes("no-op"));

    const ghost = card("ghost-1");
    assert.ok(ghost, "failed spawn is shown");
    assert.equal(ghost.dataset.state, "failed_spawn");
    const ghostText = ghost.all().map(el => el.textContent).join(" ");
    for (const part of ["failed to spawn", "Scout", "m-light", "files/never.md"]) assert.ok(ghostText.includes(part), ghostText);

    const failed = card("failed-1");
    assert.ok(failed);
    assert.equal(failed.dataset.state, "failed");
    assert.ok(failed.all().map(el => el.textContent).join(" ").includes("sessions/s-1/files/out.md"));

    page.run('openAgentDrawer("unmerged-1")');
    let meta = page.$("drawer-meta").textContent;
    for (const part of ["Analyst", "m-night", "overnight", "unmerged", "stranded", "2 commits", "abc1234", "a.md"]) {
      assert.ok(meta.includes(part), meta);
    }
    page.run('openAgentDrawer("failed-1")');
    meta = page.$("drawer-meta").textContent;
    for (const part of ["Analyst", "failed", "missing_outputs", "sessions/s-1/files/out.md"]) {
      assert.ok(meta.includes(part), meta);
    }
    page.run('openAgentDrawer("ghost-1")');
    meta = page.$("drawer-meta").textContent;
    assert.ok(meta.includes("failed to spawn") || meta.includes("failed_spawn"), meta);
    assert.ok(meta.includes("files/never.md"), meta);
    const trace = JSON.parse(page.run('JSON.stringify(workerTrace("unmerged-1"))'));
    assert.equal(trace.commit, "abc1234");
    assert.equal(trace.commits, 2);
    assert.equal(trace.mergeStatus, "unmerged");
    assert.equal(trace.stranded, true);
  }
};

for (const [name, fn] of Object.entries(tests)) {
  await fn();
  console.log(`ok - ${name}`);
}
