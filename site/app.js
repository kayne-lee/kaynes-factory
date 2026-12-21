const STAGES = {
  intake: {
    activeDot: false,
    center: `
      <div class="demo-msg-user">Research realistic B2B startup ideas grounded in YC RFS and messy manual workflows across healthcare, freight, trades, and insurance.</div>
      <div class="demo-intake">
        <div class="demo-intake-title">Clarifying questions before starting</div>
        <div class="demo-q">
          1. What concrete deliverable do you want at the end?
          <div class="demo-pills">
            <span class="demo-pill picked">Top-5 ranked memo + 7-day plan</span>
            <span class="demo-pill">Working code prototype</span>
            <span class="demo-pill">Market map only</span>
          </div>
        </div>
        <div class="demo-q">
          2. Which verticals should scouts prioritize?
          <div class="demo-pills">
            <span class="demo-pill picked">Focus on specific verticals</span>
            <span class="demo-pill">Broad horizontal tools</span>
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
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Saved <code>yc-swarm-tracker.md</code>.</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Spawned worker <code>scout-health</code> (light mode).</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Spawned worker <code>scout-freight</code> (light mode).</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Spawned worker <code>scout-trades</code> (light mode).</span></div>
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
        <div class="demo-agent-top"><span>scout-health</span><span class="demo-agent-sub">light 48s</span></div>
        <div class="demo-agent-line">Searching web: "ASC prior auth manual"</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>scout-freight</span><span class="demo-agent-sub">light 48s</span></div>
        <div class="demo-agent-line">Writing research/yc-freight.md</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>scout-trades</span><span class="demo-agent-sub">light 46s</span></div>
        <div class="demo-agent-line">Reading page: ycombinator.com/rfs</div>
      </div>
    `
  },
  done: {
    activeDot: false,
    center: `
      <div class="demo-feed">
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Merged <code>scout-health</code>, <code>scout-freight</code>, <code>scout-trades</code> into main.</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Saved <code>final-top-5.md</code> to session workspace.</span></div>
        <div class="demo-feed-row"><span class="signal-dot"></span><span>Synced to private GitHub repo and unloaded Ollama RAM.</span></div>
      </div>
      <div style="color:var(--ink);font-size:13px;">
        <strong>Top wedge ready:</strong> Mid-market ASC referral and chart reconciliation engine. Full ranked Top 5 memo and 7-day customer interview script saved in <code>final-top-5.md</code>.
      </div>
    `,
    right: `
      <div class="demo-sec-label">Completed (3)</div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>scout-health</span><span class="demo-agent-sub">merged 92s</span></div>
        <div class="demo-agent-line">Wrote research/yc-health.md</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>scout-freight</span><span class="demo-agent-sub">merged 85s</span></div>
        <div class="demo-agent-line">Wrote research/yc-freight.md</div>
      </div>
      <div class="demo-agent">
        <div class="demo-agent-top"><span>scout-trades</span><span class="demo-agent-sub">merged 78s</span></div>
        <div class="demo-agent-line">Wrote research/yc-trades.md</div>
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

renderStage("intake");
