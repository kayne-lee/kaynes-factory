/* Live swarm graph: model builder, deterministic layered layout, and Obsidian-style renderer. */
(function (root) {
  "use strict";

  const FALLBACK_ROLE = { label: "Worker", color: "#94a3b8" };
  const NODE_W = 136;
  const NODE_H = 58;
  const GAP_X = 12;
  const GAP_Y = 26;
  const DOT_Y = 18;
  const SVG_NS = "http://www.w3.org/2000/svg";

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

  function parseHex(hex) {
    let h = String(hex || "").trim();
    if (!/^#([0-9a-f]{3}|[0-9a-f]{6})$/i.test(h)) return null;
    if (h.length === 4) h = "#" + h[1] + h[1] + h[2] + h[2] + h[3] + h[3];
    return { r: parseInt(h.slice(1, 3), 16), g: parseInt(h.slice(3, 5), 16), b: parseInt(h.slice(5, 7), 16) };
  }

  function toHex(n) {
    return Math.max(0, Math.min(255, Math.round(n))).toString(16).padStart(2, "0");
  }

  function matteColor(hex) {
    const rgb = parseHex(hex);
    if (!rgb) return hex;
    const lum = 0.299 * rgb.r + 0.587 * rgb.g + 0.114 * rgb.b;
    const mute = (c) => (c * 0.25 + lum * 0.75) * 0.80;
    return "#" + toHex(mute(rgb.r)) + toHex(mute(rgb.g)) + toHex(mute(rgb.b));
  }

  function isLive(node) {
    return Boolean(node && node.status === "running");
  }

  function nodeColor(node) {
    if (!node) return FALLBACK_ROLE.color;
    return isLive(node) ? node.color : matteColor(node.color);
  }

  function lighten(hex, amount) {
    const rgb = parseHex(hex);
    if (!rgb) return hex;
    const up = (c) => c + (255 - c) * amount;
    return "#" + toHex(up(rgb.r)) + toHex(up(rgb.g)) + toHex(up(rgb.b));
  }

  function nodeInk(node) {
    if (!node) return "#c7ccd8";
    return isLive(node) ? node.color : lighten(matteColor(node.color), 0.42);
  }

  function activityText(node) {
    if (!node) return "";
    if (node.isRoot) return isLive(node) ? "Coordinating the swarm" : "Idle, waiting for a goal";
    const task = String(node.task || "").replace(/\s+/g, " ").trim();
    const summary = String(node.summary || "").replace(/\s+/g, " ").trim();
    if (node.status === "planned") return task ? `Planned: ${task}` : "Planned step";
    if (node.status === "waiting") return summary || "Waiting on helpers";
    if (node.status === "running") {
      if (summary) return summary;
      return task ? `Working on: ${task}` : "Working";
    }
    if (node.status === "failed") return summary || "Exited with an error";
    if (summary) return summary;
    if (task) return task;
    return statusLabel(node.status);
  }

  function tooltipText(node) {
    if (!node) return "";
    const activity = activityText(node);
    const meta = [statusLabel(node.status)];
    if (node.model) meta.push(node.model);
    if (node.elapsed) meta.push(`${node.elapsed}s`);
    return `${node.roleLabel} · ${node.label}\n${activity}\n${meta.join(" · ")}`;
  }

  function dotSize(node, edges) {
    const id = node && node.id;
    let degree = 0;
    for (const e of (edges || [])) {
      if (e && (e.from === id || e.to === id)) degree += 1;
    }
    const px = 8 + Math.sqrt(Math.max(0, degree)) * 3.2;
    return Math.round(Math.max(9, Math.min(24, px)) * 10) / 10;
  }

  function routeEdge(from, to, obstacles, width) {
    const bend = Math.max(18, Math.abs(to.y - from.y) * 0.38);
    const fallbackD = `M ${from.x.toFixed(1)} ${from.y.toFixed(1)} C ${from.x.toFixed(1)} ${(from.y + bend).toFixed(1)}, ${to.x.toFixed(1)} ${(to.y - bend).toFixed(1)}, ${to.x.toFixed(1)} ${to.y.toFixed(1)}`;
    let fallback = null;
    for (const dx of [0, 24, -24, 46, -46, 70, -70, 96, -96, 124, -124]) {
      const cp1 = { x: from.x + dx, y: from.y + bend };
      const cp2 = { x: to.x + dx, y: to.y - bend };
      if (cp1.x < 4 || cp1.x > width - 4 || cp2.x < 4 || cp2.x > width - 4) continue;
      const d = `M ${from.x.toFixed(1)} ${from.y.toFixed(1)} C ${cp1.x.toFixed(1)} ${cp1.y.toFixed(1)}, ${cp2.x.toFixed(1)} ${cp2.y.toFixed(1)}, ${to.x.toFixed(1)} ${to.y.toFixed(1)}`;
      if (!fallback) fallback = { d, dx };
      let hit = false;
      for (let i = 1; i < 24 && !hit; i++) {
        const t = i / 24;
        const mt = 1 - t;
        const px = mt * mt * mt * from.x + 3 * mt * mt * t * cp1.x + 3 * mt * t * t * cp2.x + t * t * t * to.x;
        const py = mt * mt * mt * from.y + 3 * mt * mt * t * cp1.y + 3 * mt * t * t * cp2.y + t * t * t * to.y;
        for (const ob of obstacles || []) {
          const ox = px - ob.x;
          const oy = py - ob.y;
          const rr = (ob.r || 7) + 6;
          if (ox * ox + oy * oy < rr * rr) { hit = true; break; }
        }
      }
      if (!hit) return { d, dx };
    }
    return fallback || { d: fallbackD, dx: 0 };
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

    const plan = session.plan || null;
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
      p.textContent = "Subagents spawned by this Orchestrator session appear here as a live graph.";
      container.appendChild(p);
      return;
    }
    const width = Math.max(280, (container.clientWidth || 340) - 8);
    const layout = layoutGraph(model.nodes, width);
    const W = layout.width;
    const pos = layout.positions;
    const inner = document.createElement("div");
    inner.className = "swarm-graph-inner";
    inner.style.position = "relative";
    inner.style.height = layout.height + "px";

    const byId = new Map(model.nodes.map(n => [n.id, n]));
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "swarm-edges");
    svg.setAttribute("width", String(W));
    svg.setAttribute("height", String(layout.height));
    svg.setAttribute("viewBox", `0 0 ${W} ${layout.height}`);
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    inner.appendChild(svg);

    const geom = new Map();
    for (const node of model.nodes) {
      const p = pos[node.id];
      if (!p) continue;
      const px = dotSize(node, model.edges);
      geom.set(node.id, { x: p.x + p.w / 2, y: p.y + DOT_Y, r: px / 2, dot: px });
    }
    for (const edge of (model.edges || [])) {
      const from = geom.get(edge.from);
      const to = geom.get(edge.to);
      const child = byId.get(edge.to);
      if (!from || !to || !child) continue;
      const obstacles = [];
      for (const [id, g] of geom) {
        if (id !== edge.from && id !== edge.to) obstacles.push({ x: g.x, y: g.y, r: g.r });
      }
      const route = routeEdge(from, to, obstacles, W);
      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute("class", "swarm-edge edge-" + child.status + (isLive(child) ? " edge-live" : " edge-matte"));
      path.dataset.key = "edge:" + edge.to;
      path.setAttribute("d", route.d);
      path.setAttribute("fill", "none");
      cssVar(path, "--edge-color", child.color);
      svg.appendChild(path);
    }

    const tip = document.createElement("div");
    tip.className = "swarm-tooltip hidden";
    tip.id = "swarm-graph-tip";
    tip.setAttribute("role", "tooltip");

    let hoveredNode = null;
    let focusedNode = null;
    const showTipFor = (node) => {
      const p = pos[node.id];
      if (!p) return;
      tip.textContent = tooltipText(node);
      const tipW = Math.min(236, Math.max(186, W - 12));
      tip.style.width = tipW + "px";
      tip.classList.remove("hidden");
      const tipH = tip.offsetHeight || 72;
      let left = Math.round(p.x + p.w / 2 - tipW / 2);
      left = Math.max(6, Math.min(W - tipW - 6, left));
      let top = p.y + p.h + 8;
      if (top + tipH > layout.height) top = p.y - tipH - 8;
      top = Math.max(4, Math.min(Math.max(4, layout.height - tipH - 4), top));
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    };
    const hideTip = () => tip.classList.add("hidden");
    const refreshTip = () => {
      const current = hoveredNode || focusedNode;
      if (!current) {
        hideTip();
        return;
      }
      showTipFor(current);
    };

    for (const node of model.nodes) {
      const p = pos[node.id];
      if (!p) continue;
      const live = isLive(node);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "swarm-node node-" + node.status + (node.isRoot ? " node-root" : "") + (live ? " node-live" : " node-matte");
      btn.dataset.key = "graph:" + node.id;
      btn.dataset.node = node.id;
      btn.dataset.status = node.status;
      btn.dataset.role = node.role;
      btn.dataset.tone = live ? "neon" : "matte";
      btn.dataset.activity = activityText(node);
      btn.style.position = "absolute";
      btn.style.left = p.x + "px";
      btn.style.top = p.y + "px";
      btn.style.width = p.w + "px";
      btn.style.minHeight = p.h + "px";
      const dotPx = (geom.get(node.id) || { dot: dotSize(node, model.edges) }).dot;
      btn.style.paddingTop = Math.max(0, DOT_Y - dotPx / 2) + "px";
      cssVar(btn, "--role-color", nodeColor(node));
      btn.setAttribute("aria-label", `${node.label}: ${node.roleLabel}, ${statusLabel(node.status)}` + (node.model ? `, model ${node.model}` : ""));
      btn.setAttribute("aria-describedby", "swarm-graph-tip");
      if (node.status === "planned") btn.setAttribute("aria-disabled", "true");

      const dot = document.createElement("span");
      dot.className = "node-dot";
      dot.dataset.dot = String(dotPx);
      dot.style.width = dotPx + "px";
      dot.style.height = dotPx + "px";
      const name = document.createElement("span");
      name.className = "node-label";
      name.textContent = node.label;
      btn.append(dot, name);

      btn.onmouseenter = () => { hoveredNode = node; refreshTip(); };
      btn.onmouseleave = () => { if (hoveredNode === node) hoveredNode = null; refreshTip(); };
      btn.onfocus = () => { focusedNode = node; refreshTip(); };
      btn.onblur = () => { if (focusedNode === node) focusedNode = null; refreshTip(); };

      if (!node.isRoot && node.status !== "planned" && typeof options.onOpen === "function") {
        btn.onclick = () => options.onOpen(node.id);
      }
      inner.appendChild(btn);
    }
    inner.appendChild(tip);
    container.appendChild(inner);
  }

  const api = {
    buildModel, layoutGraph, render, statusLabel, roleInfo, matteColor, nodeColor, nodeInk, activityText, tooltipText,
    dotSize, routeEdge, isLive, NODE_W, NODE_H
  };
  if (root) root.SwarmGraph = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
