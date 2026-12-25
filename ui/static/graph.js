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
    const labels = { no_op: "no-op", failed_spawn: "failed to spawn", unmerged: "unmerged" };
    return labels[status] || status || "idle";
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
    const mute = (c) => (c * 0.55 + lum * 0.45) * 0.82;
    return "#" + toHex(mute(rgb.r)) + toHex(mute(rgb.g)) + toHex(mute(rgb.b));
  }

  const PALETTE = ["#38bdf8", "#a78bfa", "#fbbf24", "#34d399", "#fb7185", "#e879f9"];
  const NAME_HINTS = [
    [/^scout/i, "#38bdf8"],
    [/^(architect|creator|builder)/i, "#34d399"],
    [/^(red-team|review|critic|audit)/i, "#fb7185"],
    [/^plan/i, "#fbbf24"],
    [/^(analy|deep)/i, "#a78bfa"],
    [/^synth/i, "#e879f9"],
  ];

  function hashString(text) {
    let h = 2166136261 >>> 0;
    for (let i = 0; i < text.length; i++) {
      h ^= text.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    h ^= h >>> 16;
    h = Math.imul(h, 2246822507);
    h ^= h >>> 13;
    h = Math.imul(h, 3266489909);
    h ^= h >>> 16;
    return h >>> 0;
  }

  function seeded(text) {
    return (hashString(String(text)) % 10000) / 10000;
  }

  // Legacy sessions have no role metadata. Keep them colourful: infer a stable tint from
  // the worker name prefix, or hash the name into the role palette.
  function fallbackWorkerColor(name) {
    const text = String(name || "");
    for (const [pattern, color] of NAME_HINTS) {
      if (pattern.test(text)) return color;
    }
    return PALETTE[hashString(text) % PALETTE.length];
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
    if (node.status === "queued") return summary || "Queued for a free slot";
    if (node.status === "running") {
      if (summary) return summary;
      return task ? `Working on: ${task}` : "Working";
    }
    if (node.status === "failed" || node.status === "failed_spawn") return summary || (node.status === "failed_spawn" ? "Failed to spawn" : "Exited with an error");
    if (node.status === "unmerged" || node.status === "no_op") {
      if (summary) return summary;
      return node.status === "no_op" ? "Finished with no changes" : "Finished, not merged";
    }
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

  function pointHitsObstacle(px, py, ob, ignoreIds) {
    const kind = ob.kind || (ob.w != null ? "rect" : "circle");
    if (kind === "rect") {
      if (ignoreIds && ob.id && ignoreIds.has(ob.id)) return false;
      return px >= ob.x - 3 && px <= ob.x + ob.w + 3 && py >= ob.y - 7 && py <= ob.y + ob.h + 7;
    }
    if (ignoreIds && ob.id && ignoreIds.has(ob.id)) return false;
    const r = (ob.r || 7) + 5;
    const dx = px - ob.x;
    const dy = py - ob.y;
    return dx * dx + dy * dy <= r * r;
  }

  function segmentClear(x1, y1, x2, y2, obstacles, ignoreIds) {
    const dist = Math.hypot(x2 - x1, y2 - y1);
    const steps = Math.max(1, Math.ceil(dist / 3));
    for (let i = 1; i <= steps; i++) {
      const t = i / steps;
      const px = x1 + (x2 - x1) * t;
      const py = y1 + (y2 - y1) * t;
      for (const ob of obstacles || []) {
        if (pointHitsObstacle(px, py, ob, ignoreIds)) return false;
      }
    }
    return true;
  }

  function curveClear(from, to, dx, width, obstacles, ignoreIds) {
    const bend = Math.max(18, Math.abs(to.y - from.y) * 0.38);
    const cp1x = from.x + dx;
    const cp1y = from.y + bend;
    const cp2x = to.x + dx;
    const cp2y = to.y - bend;
    if (cp1x < 4 || cp1x > width - 4 || cp2x < 4 || cp2x > width - 4) return false;
    for (let i = 1; i < 32; i++) {
      const t = i / 32;
      const mt = 1 - t;
      const px = mt * mt * mt * from.x + 3 * mt * mt * t * cp1x + 3 * mt * t * t * cp2x + t * t * t * to.x;
      const py = mt * mt * mt * from.y + 3 * mt * mt * t * cp1y + 3 * mt * t * t * cp2y + t * t * t * to.y;
      for (const ob of obstacles || []) {
        if (pointHitsObstacle(px, py, ob, ignoreIds)) return false;
      }
    }
    return true;
  }

  function curvePath(from, to, dx) {
    const bend = Math.max(18, Math.abs(to.y - from.y) * 0.38);
    return `M ${from.x.toFixed(1)} ${from.y.toFixed(1)} C ${(from.x + dx).toFixed(1)} ${(from.y + bend).toFixed(1)}, ${(to.x + dx).toFixed(1)} ${(to.y - bend).toFixed(1)}, ${to.x.toFixed(1)} ${to.y.toFixed(1)}`;
  }

  function simplifyPoints(points) {
    const out = [];
    for (const pt of points) {
      const last = out[out.length - 1];
      if (last && Math.abs(last.x - pt.x) < 0.5 && Math.abs(last.y - pt.y) < 0.5) continue;
      out.push(pt);
    }
    const cleaned = [];
    for (let i = 0; i < out.length; i++) {
      if (i > 0 && i < out.length - 1) {
        const a = out[i - 1];
        const b = out[i];
        const c = out[i + 1];
        if ((Math.abs(a.x - b.x) < 0.5 && Math.abs(b.x - c.x) < 0.5) || (Math.abs(a.y - b.y) < 0.5 && Math.abs(b.y - c.y) < 0.5)) continue;
      }
      cleaned.push(out[i]);
    }
    return cleaned;
  }

  function roundedOrthoPath(points) {
    const pts = simplifyPoints(points);
    if (pts.length < 2) return "";
    let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const prev = pts[i - 1];
      const cur = pts[i];
      const next = pts[i + 1];
      const inDx = cur.x - prev.x;
      const inDy = cur.y - prev.y;
      const outDx = next.x - cur.x;
      const outDy = next.y - cur.y;
      const inLen = Math.hypot(inDx, inDy);
      const outLen = Math.hypot(outDx, outDy);
      if (inLen < 0.5 || outLen < 0.5) {
        d += ` L ${cur.x.toFixed(1)} ${cur.y.toFixed(1)}`;
        continue;
      }
      const rad = Math.min(6, inLen / 2, outLen / 2);
      const bx = cur.x - (inDx / inLen) * rad;
      const by = cur.y - (inDy / inLen) * rad;
      const ax = cur.x + (outDx / outLen) * rad;
      const ay = cur.y + (outDy / outLen) * rad;
      d += ` L ${bx.toFixed(1)} ${by.toFixed(1)} Q ${cur.x.toFixed(1)} ${cur.y.toFixed(1)}, ${ax.toFixed(1)} ${ay.toFixed(1)}`;
    }
    const last = pts[pts.length - 1];
    d += ` L ${last.x.toFixed(1)} ${last.y.toFixed(1)}`;
    return d;
  }

  function gridRoute(from, to, obstacles, width, height, ignoreIds) {
    const H = height || Math.max(140, to.y + 80, from.y + 80);
    const cols = Math.min(48, Math.max(2, Math.ceil((width - 8) / 7) + 1));
    const rows = Math.min(90, Math.max(2, Math.ceil((H - 8) / 7) + 1));
    const xs = Array.from({ length: cols }, (_, i) => 4 + ((width - 8) * i) / (cols - 1));
    const ys = Array.from({ length: rows }, (_, i) => 4 + ((H - 8) * i) / (rows - 1));
    const cell = 24;
    const buckets = new Map();
    const put = (ix, iy, ob) => {
      const k = ix + "," + iy;
      const list = buckets.get(k);
      if (list) list.push(ob);
      else buckets.set(k, [ob]);
    };
    for (const ob of obstacles || []) {
      if (ob.id && ignoreIds.has(ob.id)) continue;
      let x0, y0, x1, y1;
      if (ob.kind === "rect") {
        x0 = ob.x - 3; y0 = ob.y - 7; x1 = ob.x + ob.w + 3; y1 = ob.y + ob.h + 7;
      } else {
        const r = (ob.r || 7) + 5;
        x0 = ob.x - r; y0 = ob.y - r; x1 = ob.x + r; y1 = ob.y + r;
      }
      for (let ix = Math.floor(x0 / cell); ix <= Math.floor(x1 / cell); ix++) {
        for (let iy = Math.floor(y0 / cell); iy <= Math.floor(y1 / cell); iy++) put(ix, iy, ob);
      }
    }
    const pointBlocked = (px, py) => {
      const list = buckets.get(Math.floor(px / cell) + "," + Math.floor(py / cell));
      if (!list) return false;
      for (const ob of list) {
        if (pointHitsObstacle(px, py, ob, null)) return true;
      }
      return false;
    };
    const blocked = new Uint8Array(cols * rows);
    for (let yi = 0; yi < rows; yi++) {
      for (let xi = 0; xi < cols; xi++) {
        if (pointBlocked(xs[xi], ys[yi])) blocked[yi * cols + xi] = 1;
      }
    }
    const nearestOpen = (px, py) => {
      let best = -1;
      let bestD = Infinity;
      for (let yi = 0; yi < rows; yi++) {
        for (let xi = 0; xi < cols; xi++) {
          const k = yi * cols + xi;
          if (blocked[k]) continue;
          const dx = xs[xi] - px;
          const dy = ys[yi] - py;
          const d = dx * dx + dy * dy;
          if (d < bestD) { bestD = d; best = k; }
        }
      }
      return best;
    };
    const startKey = nearestOpen(from.x, from.y);
    const goalKey = nearestOpen(to.x, to.y);
    if (startKey < 0 || goalKey < 0) return "";
    const prev = new Int32Array(cols * rows).fill(-1);
    const queue = new Int32Array(cols * rows);
    let head = 0;
    let tail = 0;
    prev[startKey] = startKey;
    queue[tail++] = startKey;
    while (head < tail && prev[goalKey] === -1) {
      const k = queue[head++];
      const xi = k % cols;
      const yi = Math.floor(k / cols);
      const cx = xs[xi];
      const cy = ys[yi];
      const dirs = [[1, 0], [-1, 0], [0, 1], [0, -1]];
      for (const [dx, dy] of dirs) {
        const nx2 = xi + dx;
        const ny2 = yi + dy;
        if (nx2 < 0 || nx2 >= cols || ny2 < 0 || ny2 >= rows) continue;
        const nk = ny2 * cols + nx2;
        if (prev[nk] !== -1 || blocked[nk]) continue;
        const mx = (cx + xs[nx2]) / 2;
        const my = (cy + ys[ny2]) / 2;
        if (pointBlocked(mx, my)) continue;
        prev[nk] = k;
        if (nk === goalKey) break;
        queue[tail++] = nk;
      }
    }
    if (prev[goalKey] === -1) return "";
    const pts = [];
    let cur = goalKey;
    while (cur !== startKey) {
      pts.push({ x: xs[cur % cols], y: ys[Math.floor(cur / cols)] });
      cur = prev[cur];
    }
    pts.push({ x: xs[startKey % cols], y: ys[Math.floor(startKey / cols)] });
    pts.reverse();
    return roundedOrthoPath([{ x: from.x, y: from.y }, ...pts, { x: to.x, y: to.y }]);
  }

  function routeEdge(from, to, obstacles, width, height, fromId, toId) {
    const ignoreIds = new Set([fromId, toId, fromId ? fromId + ":label" : "", toId ? toId + ":label" : ""].filter(Boolean));
    for (const dx of [0, 24, -24, 46, -46, 70, -70, 96, -96, 124, -124]) {
      if (curveClear(from, to, dx, width, obstacles, ignoreIds)) {
        return { d: curvePath(from, to, dx), dx, mode: "curve" };
      }
    }
    const routed = gridRoute(from, to, obstacles, width, height, ignoreIds);
    if (routed) return { d: routed, dx: 0, mode: "route" };
    return { d: curvePath(from, to, 0), dx: 0, mode: "fallback" };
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
        else if (l.status === "queued") status = "queued";
        else if ((l.missing_outputs || []).length || (l.empty_outputs || []).length || l.completion_status === "failed" || l.exit_code) status = "failed";
        else status = "finished";
      } else if (c) {
        if (c.status === "merged" || c.merge_status === "merged") status = "merged";
        else if (c.state === "failed_spawn") status = "failed_spawn";
        else if (c.status === "failed" || c.merge_status === "failed" || (c.missing_outputs || []).length || (c.empty_outputs || []).length) status = "failed";
        else if (c.state) status = c.state;
        else status = "finished";
      } else if (w) {
        status = w.state || "finished";
      } else if (owned.has(name)) {
        status = "failed_spawn";
      } else {
        status = "finished";
      }
      // A completed merged/failed record wins over a stale live copy after the server pops it.
      if (c && (c.status === "merged" || c.merge_status === "merged")) status = "merged";
      else if (c && c.state !== "failed_spawn" && (c.status === "failed" || c.merge_status === "failed" || (c.missing_outputs || []).length || (c.empty_outputs || []).length) && status !== "running" && status !== "waiting" && status !== "queued") status = "failed";
      const r = roleInfo(roles, role);
      const displayColor = (r.role === "general") ? fallbackWorkerColor(name) : r.color;
      nodes.push({
        id: name,
        label: name,
        role: r.role,
        roleLabel: r.roleLabel,
        color: displayColor,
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
        const displayColor = (r.role === "general") ? fallbackWorkerColor(step.name) : r.color;
        nodes.push({
          id: step.name,
          label: step.name,
          role: r.role,
          roleLabel: r.roleLabel,
          color: displayColor,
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
    const W = Math.max(180, Number(width) || 320);
    const root = nodes.find(n => n.isRoot) || nodes[0];
    const others = nodes.filter(n => n !== root).slice().sort((a, b) => String(a.id).localeCompare(String(b.id)));
    const count = others.length;
    const labelW = Math.max(48, Math.min(132, Math.round(W / (Math.sqrt(count + 2) + 0.8))));
    const rootW = root ? Math.min(132, Math.max(labelW, 78)) : labelW;
    const halfH = 21;
    const padX = 4;
    const rx = Math.max(18, W / 2 - Math.max(labelW, rootW) / 2 - 8);
    const areaNeeded = (count + 1) * (labelW + 8) * (2 * halfH);
    const ryNeeded = (areaNeeded / 0.48) / (Math.PI * Math.max(30, rx));
    const H = Math.max(300, Math.min(1800, Math.round(2 * (ryNeeded + 36))));
    const cx = W / 2;
    const cy = H / 2;
    const boxes = [];
    if (root) {
      boxes.push({ node: root, x: cx, y: cy, w: rootW, hw: rootW / 2 + padX, fixed: true });
    }
    const golden = Math.PI * (3 - Math.sqrt(5));
    others.forEach((node, i) => {
      const angle = i * golden + (seeded(node.id + ":angle") - 0.5) * 0.7 - Math.PI / 2;
      const frac = Math.sqrt((i + 1.2) / (count + 0.8));
      const jitter = 0.9 + seeded(node.id + ":r") * 0.18;
      const scale = Math.min(1, frac * jitter);
      boxes.push({
        node, x: cx + Math.cos(angle) * rx * scale, y: cy + Math.sin(angle) * (H / 2 - 40) * scale,
        w: labelW, hw: labelW / 2 + padX, fixed: false,
      });
    });
    const minX = m => m.w / 2 + padX;
    const maxX = m => W - m.w / 2 - padX;
    const minY = 24;
    const maxY = H - 34;
    const clampBox = (b) => {
      b.x = Math.max(minX(b), Math.min(maxX(b), b.x));
      b.y = Math.max(minY, Math.min(maxY, b.y));
    };
    boxes.forEach(clampBox);
    for (let iter = 0; iter < 180; iter++) {
      let moved = false;
      for (let i = 0; i < boxes.length; i++) {
        for (let j = i + 1; j < boxes.length; j++) {
          const a = boxes[i];
          const b = boxes[j];
          const dx = b.x - a.x;
          const dy = b.y - a.y;
          const reachX = a.hw + b.hw;
          const reachY = halfH * 2;
          if (Math.abs(dx) >= reachX || Math.abs(dy) >= reachY) continue;
          const ox = reachX - Math.abs(dx);
          const oy = reachY - Math.abs(dy);
          if (a.fixed && b.fixed) continue;
          if (ox < oy) {
            const dir = dx === 0 ? ((i + j) % 2 ? 1 : -1) : Math.sign(dx);
            const push = ox + 0.5;
            if (a.fixed) b.x += dir * push;
            else if (b.fixed) a.x -= dir * push;
            else { a.x -= dir * push / 2; b.x += dir * push / 2; }
          } else {
            const dir = dy === 0 ? (seeded(a.node.id + b.node.id) > 0.5 ? 1 : -1) : Math.sign(dy);
            const push = oy + 0.5;
            if (a.fixed) b.y += dir * push;
            else if (b.fixed) a.y -= dir * push;
            else { a.y -= dir * push / 2; b.y += dir * push / 2; }
          }
          moved = true;
          clampBox(a);
          clampBox(b);
        }
      }
      if (!moved) break;
    }
    const positions = {};
    for (const b of boxes) {
      positions[b.node.id] = { x: Math.round(b.x - b.w / 2), y: Math.round(b.y - DOT_Y), w: b.w, h: NODE_H };
    }
    return { positions, width: W, height: H };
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
    const width = Math.max(180, (container.clientWidth || 340) - 8);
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
    const obstacles = [];
    for (const [id, g] of geom) {
      const p = pos[id];
      if (!p) continue;
      obstacles.push({ id, kind: "circle", x: g.x, y: g.y, r: g.r });
      obstacles.push({
        id: id + ":label", kind: "rect",
        x: p.x + 2, y: p.y + DOT_Y + g.dot / 2 + 5, w: p.w - 4, h: 15,
      });
    }
    for (const edge of (model.edges || [])) {
      const from = geom.get(edge.from);
      const to = geom.get(edge.to);
      const child = byId.get(edge.to);
      if (!from || !to || !child) continue;
      const route = routeEdge(from, to, obstacles, W, layout.height, edge.from, edge.to);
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
    dotSize, routeEdge, isLive, fallbackWorkerColor, NODE_W, NODE_H
  };
  if (root) root.SwarmGraph = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
