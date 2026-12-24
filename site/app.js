const STAGES = {
  intake: {
    activeDot: false,
    center: `
      <div class="demo-msg-user">Research multi-agent swarm topologies (hub-and-spoke, wave pipelines, and peer mesh) for local open-source models. Benchmark token overhead, failure modes, and merge reliability.</div>
      <div class="demo-intake">
        <div class="demo-intake-title">Clarifying questions before starting</div>
        <div class="demo-q">
          1. What concrete deliverable do you want at the end?
          <div class="demo-pills">
            <span class="demo-pill picked">Architecture memo + benchmark table</span>
            <span class="demo-pill">Working Python harness</span>
            <span class="demo-pill">Literature survey only</span>
          </div>
        </div>
        <div class="demo-q">
          2. Which failure modes should subagents stress-test first?
          <div class="demo-pills">
            <span class="demo-pill picked">Context bloat and circular chatter</span>
            <span class="demo-pill">Git merge conflicts</span>
            <span class="demo-pill">Tool-call hallucinations</span>
          </div>
        </div>
      </div>
    `,
    right: `
      <div class="demo-sec-label">Swarm</div>
      <div class="demo-agent-line" style="color:var(--dim);">Waiting for intake answers before spawning sandboxed subagents.</div>
    `
  },
  running: {
    activeDot: true,
    center: `
      <div class="demo-feed">
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Saved <code>swarm-topology-plan.md</code>.</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Spawned worker <code>topo-hub</code> (overnight mode).</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Spawned worker <code>topo-wave</code> (overnight mode).</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Spawned worker <code>topo-mesh</code> (overnight mode).</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Waiting for 3 running subagents to finish...</span></div>
      </div>
      <div class="demo-banner">
        <span style="display:flex;align-items:center;gap:8px;"><span class="signal-dot"></span>Orchestrator active | 3 subagents running</span>
        <span class="demo-stop">Stop all</span>
      </div>
    `,
    right: `
      <div class="demo-sec-label">Running (3)</div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>topo-hub</span><span class="demo-agent-sub">overnight 54s</span></div>
        <div class="demo-agent-line">Searching web: "orchestrator worker LLM latency"</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>topo-wave</span><span class="demo-agent-sub">overnight 52s</span></div>
        <div class="demo-agent-line">Writing wave-pipeline-eval.md</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>topo-mesh</span><span class="demo-agent-sub">overnight 49s</span></div>
        <div class="demo-agent-line">Benchmarking peer chatter token overhead</div>
      </div>
    `
  },
  done: {
    activeDot: false,
    center: `
      <div class="demo-feed">
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Merged <code>topo-hub</code>, <code>topo-wave</code>, <code>topo-mesh</code> into main.</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Saved <code>swarm-topology-benchmark.md</code> to session workspace.</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Synced to private GitHub repo and unloaded LM Studio RAM.</span></div>
      </div>
      <div style="color:var(--ink);font-size:13px;">
        <strong>Sample summary:</strong> This is where the Orchestrator reports what its subagents found. Full memo saved in <code>swarm-topology-benchmark.md</code>.
      </div>
    `,
    right: `
      <div class="demo-sec-label">Completed (3)</div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>topo-hub</span><span class="demo-agent-sub">merged 94s</span></div>
        <div class="demo-agent-line">Wrote hub-spoke-bench.md</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>topo-wave</span><span class="demo-agent-sub">merged 88s</span></div>
        <div class="demo-agent-line">Wrote wave-pipeline-eval.md</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>topo-mesh</span><span class="demo-agent-sub">merged 102s</span></div>
        <div class="demo-agent-line">Wrote peer-mesh-failure-modes.md</div>
      </div>
    `
  }
};

function renderStage(key) {
  const s = STAGES[key] || STAGES.intake;
  document.getElementById("demo-center").innerHTML = s.center;
  document.getElementById("demo-right").innerHTML = s.right;
  document.getElementById("demo-sess-dot").classList.toggle("idle", !s.activeDot);
  document.querySelectorAll(".demo-tab").forEach(btn => {
    const active = btn.dataset.stage === key;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
}

document.querySelectorAll(".demo-tab").forEach(btn => {
  btn.addEventListener("click", () => renderStage(btn.dataset.stage));
});

const copyBtn = document.getElementById("copy-quickstart");
if (copyBtn) {
  copyBtn.addEventListener("click", async () => {
    const text = document.getElementById("quickstart-code").textContent;
    try {
      await navigator.clipboard.writeText(text);
      copyBtn.textContent = "Copied";
      setTimeout(() => { copyBtn.textContent = "Copy commands"; }, 1800);
    } catch {
      copyBtn.textContent = "Select to copy";
    }
  });
}

if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
  document.querySelector(".teaser-video").play().catch(() => {});
}

renderStage("intake");
