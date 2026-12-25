/* Live swarm graph: model builder, deterministic layered layout, and DOM renderer. */
(function (root) {
  "use strict";

  const FALLBACK_ROLE = { label: "Worker", color: "#94a3b8" };
  const NODE_W = 112;
  const NODE_H = 60;
  const GAP_X = 8;
  const GAP_Y = 26;

  function roleInfo(roles, role) {
    const key = role || "general";
    const info = (roles && roles[key]) || {};
    return {
      role: key,
      roleLabel: info.label || (key === "general" ? FALLBACK_ROLE.label : key),
      color: info.color || FALLBACK_ROLE.color
    };
  }

  function statusLabel(status) {
    return status || "idle";
  }

  function buildModel(state, session) {
    state = state || {};
    session = session || {};
    const roles = state.roles || {};
    const meta = (session.worker_meta && typeof session.worker_meta === "object") ? session.worker_meta : {};
    const owned = new Set(Array.isArray(session.workers) ? session.workers : []);
    const live = new Map();
    for (const s of state.live_sessions || []) {
      if (s && s.name && (s.session_id === session.id || owned.has(s.name))) live.set(s.name, s);
    }
    for (const name of live.keys()) owned.add(name);
    const completed = new Map();
    for (const c of session.completed_workers || []) {
      if (c && c.name) completed.set(c.name, c);
    }
    const branches = new Map();
    for (const w of state.workers || []) {
      if (w && w.name && owned.has(w.name)) branches.set(w.name, w);
    }
    const names = new Set([...owned, ...live.keys(), ...completed.keys(), ...branches.keys()]);

    const nodes = [];
    for (const name of [...names].sort()) {
      const l = live.get(name) || null;
      const c = completed.get(name) || null;
      const w = branches.get(name) || null;
      const info = meta[name] || {};
      const role = (l && l.role) || (c && c.role) || info.role || "general";
      let status;
      if (l) {
        if (l.status === "running") status = "running";
        else if (l.status === "waiting") status = "waiting";
        else status = l.exit_code ? "failed" : "finished";
      } else if (c) {
        if (c.status === "merged") status = "merged";
        else if (c.status === "failed") status = "failed";
        else status = "finished";
      } else {
        status = "finished";
      }
      // A completed merged/failed record wins over a stale live copy after the server pops it.
      if (c && c.status === "merged") status = "merged";
      else if (c && c.status === "failed" && status !== "running" && status !== "waiting") status = "failed";
      const r = roleInfo(roles, role);
      nodes.push({
        id: name,
        label: name,
        role: r.role,
        roleLabel: r.roleLabel,
        color: r.color,
        status,
        parent: (l && l.parent) || (c && c.parent) || info.parent || "orchestrator",
        model: (l && l.model) || (c && c.model) || info.model || "",
        mode: (l && l.mode) || (c && c.mode) || "",
        elapsed: (l && typeof l.elapsed_sec === "number") ? l.elapsed_sec : ((c && c.elapsed_sec) || 0),
        task: (l && l.task) || (c && c.task) || "",
        summary: (l && (l.last_event || l.last_line)) || ((c && c.summary) ? String(c.summary).split("\n")[0] : "") || (w && w.subject) || "",
        isRoot: false
      });
    }

    const plan = session.plan || state.plan || null;
    if (plan && Array.isArray(plan.steps) && (plan.status === "proposed" || plan.status === "approved")) {
      for (const step of plan.steps) {
        if (!step || !step.name || names.has(step.name)) continue;
        const r = roleInfo(roles, step.role || "general");
        nodes.push({
          id: step.name,
          label: step.name,
          role: r.role,
          roleLabel: r.roleLabel,
          color: r.color,
          status: "planned",
          parent: "orchestrator",
          model: step.model || "",
          mode: step.mode || "",
          elapsed: 0,
          task: step.task || "",
          summary: step.task || "",
          isRoot: false
        });
      }
    }

    const ids = new Set(nodes.map(n => n.id));
    for (const n of nodes) {
      if (!n.parent || n.parent === n.id || !ids.has(n.parent)) n.parent = "orchestrator";
    }
    // Drop cycles from malformed metadata.
    const byId = new Map(nodes.map(n => [n.id, n]));
    for (const n of nodes) {
      const seen = new Set([n.id]);
      let p = n.parent;
      while (p && p !== "orchestrator") {
        if (seen.has(p) || !byId.has(p)) { n.parent = "orchestrator"; break; }
        seen.add(p);
        p = byId.get(p).parent;
      }
    }

    const active = Boolean(state.active_coordinator && state.active_coordinator === session.id);
    const rootNode = {
      id: "orchestrator",
      label: "Orchestrator",
      role: "orchestrator",
      roleLabel: "Orchestrator",
      color: "#e2e8f0",
      status: active ? "running" : "idle",
      parent: null,
      model: "",
      mode: "",
      elapsed: 0,
      task: "",
      summary: "",
      isRoot: true
    };
    const edges = nodes.map(n => ({ from: n.parent, to: n.id }));
    return { nodes: [rootNode, ...nodes], edges, hasWorkers: nodes.length > 0 };
  }

  function layoutGraph(nodes, width) {
    const W = Math.max(280, Number(width) || 320);
    const byId = new Map(nodes.map(n => [n.id, n]));
    const depths = new Map();
    function depthOf(node) {
      if (depths.has(node.id)) return depths.get(node.id);
      let depth = 0;
      if (!node.isRoot && node.parent && node.parent !== "orchestrator") {
        depth = 1;
        let cur = byId.get(node.parent);
        const seen = new Set([node.id]);
        while (cur && cur.parent && cur.parent !== "orchestrator" && byId.has(cur.parent) && !seen.has(cur.id)) {
          seen.add(cur.id);
          cur = byId.get(cur.parent);
          depth += 1;
        }
      } else if (!node.isRoot) {
        depth = 1;
      }
      depths.set(node.id, depth);
      return depth;
    }
    const layers = new Map();
    for (const node of nodes) {
      const d = depthOf(node);
      if (!layers.has(d)) layers.set(d, []);
      layers.get(d).push(node);
    }
    const positions = {};
    const cols = Math.max(1, Math.floor((W - 8) / (NODE_W + GAP_X)));
    let y = 8;
    const maxDepth = Math.max(0, ...layers.keys());
    for (let d = 0; d <= maxDepth; d++) {
      const layer = (layers.get(d) || []).slice().sort((a, b) => {
        if (a.isRoot !== b.isRoot) return a.isRoot ? -1 : 1;
        if (a.parent !== b.parent) return String(a.parent).localeCompare(String(b.parent));
        return a.label.localeCompare(b.label);
      });
      if (!layer.length) continue;
      if (d === 0) {
        const root = layer[0];
        positions[root.id] = { x: Math.round((W - NODE_W) / 2), y, w: NODE_W, h: NODE_H };
        y += NODE_H + GAP_Y;
        continue;
      }
      for (let i = 0; i < layer.length; i += cols) {
        const row = layer.slice(i, i + cols);
        const rowW = row.length * NODE_W + (row.length - 1) * GAP_X;
        const startX = Math.max(4, Math.round((W - rowW) / 2));
        row.forEach((node, idx) => {
          positions[node.id] = { x: startX + idx * (NODE_W + GAP_X), y, w: NODE_W, h: NODE_H };
        });
        y += NODE_H + GAP_Y;
      }
    }
    return { positions, width: W, height: Math.max(80, y - GAP_Y + 12) };
  }

  function cssVar(el, name, value) {
    if (el.style && typeof el.style.setProperty === "function") el.style.setProperty(name, value);
  }

  function render(container, model, options) {
    options = options || {};
    container.innerHTML = "";
    if (!model || !model.hasWorkers) {
      const p = document.createElement("div");
      p.className = "swarm-empty";
      p.textContent = "Subagents spawned by this Orchestrator session appear here as a live tree.";
      container.appendChild(p);
      return;
    }
    const width = container.clientWidth || 320;
    const layout = layoutGraph(model.nodes, width);
    const pos = layout.positions;
    const inner = document.createElement("div");
    inner.className = "swarm-graph-inner";
    inner.style.position = "relative";
    inner.style.height = layout.height + "px";

    const byId = new Map(model.nodes.map(n => [n.id, n]));
    for (const edge of (model.edges || [])) {
      const from = pos[edge.from];
      const to = pos[edge.to];
      const child = byId.get(edge.to);
      if (!from || !to || !child) continue;
      const x1 = from.x + from.w / 2;
      const y1 = from.y + from.h;
      const x2 = to.x + to.w / 2;
      const y2 = to.y;
      const dx = x2 - x1;
      const dy = y2 - y1;
      const length = Math.sqrt(dx * dx + dy * dy);
      const angle = Math.atan2(dy, dx) * 180 / Math.PI;
      const line = document.createElement("div");
      line.className = "swarm-edge edge-" + child.status;
      line.dataset.key = "edge:" + edge.to;
      line.style.position = "absolute";
      line.style.left = x1 + "px";
      line.style.top = y1 + "px";
      line.style.width = length + "px";
      line.style.transform = "rotate(" + angle.toFixed(2) + "deg)";
      line.style.transformOrigin = "0 0";
      cssVar(line, "--edge-color", child.color);
      inner.appendChild(line);
    }

    for (const node of model.nodes) {
      const p = pos[node.id];
      if (!p) continue;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "swarm-node node-" + node.status + (node.isRoot ? " node-root" : "");
      btn.dataset.key = "graph:" + node.id;
      btn.dataset.node = node.id;
      btn.dataset.status = node.status;
      btn.dataset.role = node.role;
      btn.style.position = "absolute";
      btn.style.left = p.x + "px";
      btn.style.top = p.y + "px";
      btn.style.width = p.w + "px";
      btn.style.minHeight = p.h + "px";
      cssVar(btn, "--role-color", node.color);
      const label = `${node.label}: ${node.roleLabel}, ${statusLabel(node.status)}` + (node.model ? `, model ${node.model}` : "");
      btn.title = label + (node.task ? `\n${node.task}` : "") + (node.summary && !node.isRoot ? `\n${node.summary}` : "");
      btn.setAttribute("aria-label", label);

      const role = document.createElement("span");
      role.className = "node-role";
      role.textContent = node.roleLabel;
      const name = document.createElement("span");
      name.className = "node-name";
      name.textContent = node.label;
      const state = document.createElement("span");
      state.className = "node-state";
      state.textContent = statusLabel(node.status);
      btn.append(role, name, state);
      if (!node.isRoot && node.status !== "planned" && typeof options.onOpen === "function") {
        btn.onclick = () => options.onOpen(node.id);
      } else if (node.status === "planned") {
        btn.disabled = true;
      }
      inner.appendChild(btn);
    }
    container.appendChild(inner);
  }

  const api = { buildModel, layoutGraph, render, statusLabel, roleInfo, NODE_W, NODE_H };
  if (root) root.SwarmGraph = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
