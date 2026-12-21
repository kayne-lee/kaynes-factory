// Runs ui/static/app.js against a small fake DOM and fetch. Usage: node tests/test_ui_logic.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const ui = new URL("../ui/", import.meta.url);
const html = readFileSync(new URL("index.html", ui), "utf8");
const source = readFileSync(new URL("static/app.js", ui), "utf8");

function makePage({ files = {}, chat }) {
  const document = { listeners: {}, hidden: false, body: null };
  class El {
    constructor(id = "") {
      Object.assign(this, { id, children: [], parentElement: null, dataset: {}, style: {}, value: "", textContent: "", inert: false, disabled: false, options: [], selectedOptions: [], listeners: {} });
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
    setAttribute() {}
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
  document.body = document.activeElement = new El("body");
  Object.assign(document, {
    getElementById: id => { assert.ok(byId[id], `no #${id} in index.html`); return byId[id]; },
    createElement: () => new El(),
    querySelector: () => ({ content: "token" }),
    querySelectorAll: sel => Object.values(byId).flatMap(e => e.querySelectorAll(sel)),
    addEventListener: (type, fn) => { (document.listeners[type] ||= []).push(fn); }
  });

  const page = { calls: [], document, $: id => byId[id], timers: [], server: { sessions: [], files: ["a.md"], workers: [], live: [], active: null, models: [] } };
  const json = (data, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => structuredClone(data) });
  const fetch = async (url, opts = {}) => {
    const body = opts.body && JSON.parse(opts.body);
    page.calls.push({ url, body });
    const { server } = page;
    if (url === "/api/chat") return chat(page, opts);
    if (url === "/api/chat/intake") return new Promise(r => { page.answerIntake = () => r(json({ questions: [] })); });

    if (url.startsWith("/api/state")) return json({ files: server.files, workers: server.workers, live_sessions: server.live, models: server.models, default_models: { light: "m-light", overnight: "m-night" }, active_coordinator: server.active });
    if (url.startsWith("/api/sessions?")) return json({ sessions: [] });
    if (url === "/api/sessions" && body) { server.saved = body; return json({ session: {} }); }
    if (url === "/api/sessions") return json({ sessions: server.sessions });
    if (url.startsWith("/api/file")) { const f = files[new URLSearchParams(url.split("?")[1]).get("path")]; return json(f.data, f.ok); }
    return json({});
  };
  const ctx = vm.createContext({
    document, fetch, console, AbortController, TextDecoder, performance, structuredClone,
    window: {}, localStorage: { getItem: () => null, setItem() {} }, confirm: () => true, prompt: () => null,
    setInterval: fn => page.timers.push(fn), clearInterval() {}, clearTimeout() {},
    setTimeout: (fn, ms) => { if (ms === 2500) page.wake = fn; }
  });
  page.run = code => vm.runInContext(code, ctx);
  page.server.sessions = ["s-1", "s-2"].map(id => ({ id, title: id, messages: [], intake_done: true, workers: [], completed_workers: [] }));
  vm.runInContext(source, ctx);
  return page;
}

const settle = () => new Promise(r => setTimeout(r, 20));
const encode = obj => new TextEncoder().encode(JSON.stringify(obj) + "\n");
const chatCalls = page => page.calls.filter(c => c.url === "/api/chat").length;

// Sends some text, then stays open until aborted
const hangingChat = text => async (_page, { signal }) => {
  let sent = !text;
  return { ok: true, body: { getReader: () => ({ read: () => sent
    ? new Promise((_, reject) => signal.addEventListener("abort", () => reject(new DOMException("stopped", "AbortError"))))
    : (sent = true, Promise.resolve({ value: encode({ message: { content: text } }) })) }) } };
};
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

  async "the model list follows Ollama and keeps the user's choice (#56)"() {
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
    assert.equal(page.server.saved.messages.at(-1).content, "partial reply");
    assert.ok(page.calls.some(c => c.url === "/api/sessions/stop_all" && c.body.session_id === "s-1"));
    assert.ok(!page.$("send-chat-btn").classList.contains("hidden"));
    assert.ok(page.$("run-banner").classList.contains("hidden"));
  },
  async "auto-resume only continues the chat that lost its connection (#62)"() {
    for (const [action, expected] of [["", 2], ["switchSession('s-2')", 1], ["document.getElementById('clear-chat-btn').onclick()", 1]]) {
      const page = makePage({ chat: droppedChat });
      await start(page);
      page.run(action);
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
    assert.equal(page.server.saved.messages.at(-1).content, "partial reply");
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
  }
};

for (const [name, fn] of Object.entries(tests)) {
  await fn();
  console.log(`ok - ${name}`);
}
