/* Live Control Plane Frontend for AI-Native SDLC Orchestrator */

const NODE_LAYOUT = {
  human_intent:    { x: 255, y: 12,  w: 310, h: 64 },
  main_session:    { x: 225, y: 116, w: 370, h: 66 },
  explore:         { x: 40,  y: 236, w: 230, h: 66 },
  plan_md:         { x: 540, y: 236, w: 240, h: 66 },
  worktree_a:      { x: 180, y: 350, w: 215, h: 64 },
  worktree_b:      { x: 425, y: 350, w: 215, h: 64 },
  verifier:        { x: 245, y: 454, w: 330, h: 64 },
  code_review:     { x: 105, y: 558, w: 255, h: 64 },
  security_scan:   { x: 460, y: 558, w: 255, h: 64 },
  production_gate: { x: 240, y: 656, w: 340, h: 64 },
  monitor_script:  { x: 75,  y: 748, w: 245, h: 64 },
  claude_headless: { x: 475, y: 748, w: 255, h: 64 },
};

const EDGES = [
  { from: "human_intent", to: "main_session", d: "M 410 76 L 410 116" },
  { from: "main_session", to: "explore", d: "M 225 149 L 155 149 L 155 236" },
  { from: "main_session", to: "plan_md", d: "M 595 149 L 660 149 L 660 236" },
  { from: "explore", to: "plan_md", d: "M 270 269 L 540 269" },
  { from: "main_session", to: "worktree_a", d: "M 360 182 L 360 326 L 288 326 L 288 350" },
  { from: "main_session", to: "worktree_b", d: "M 460 182 L 460 326 L 532 326 L 532 350" },
  { from: "plan_md", to: "worktree_b", d: "M 660 302 L 660 326 L 532 326 L 532 350" },
  { from: "worktree_a", to: "verifier", d: "M 288 414 L 288 434 L 365 434 L 365 454" },
  { from: "worktree_b", to: "verifier", d: "M 532 414 L 532 434 L 455 434 L 455 454" },
  { from: "verifier", to: "code_review", d: "M 365 518 L 365 538 L 232 538 L 232 558" },
  { from: "verifier", to: "security_scan", d: "M 455 518 L 455 538 L 588 538 L 588 558" },
  { from: "code_review", to: "security_scan", d: "M 360 590 L 460 590" },
  { from: "code_review", to: "production_gate", d: "M 232 622 L 232 639 L 365 639 L 365 656" },
  { from: "security_scan", to: "production_gate", d: "M 588 622 L 588 639 L 455 639 L 455 656" },
  { from: "production_gate", to: "monitor_script", d: "M 365 720 L 365 734 L 198 734 L 198 748" },
  { from: "monitor_script", to: "claude_headless", d: "M 320 780 L 475 780" },
  { from: "claude_headless", to: "human_intent", d: "M 730 780 L 798 780 L 798 44 L 565 44" },
];

const MODEL_COLORS = {
  opus: "#a78bfa",
  sonnet: "#d9a066",
  haiku: "#58a6ff",
  mythos: "#f472b6",
  claude: "#e58c5a",
  human: "#4ade80",
  none: "#8b949e",
};

const state = {
  workflow: null,
  health: null,
  providers: {},
  selectedProvider: "claude",
  runs: [],
  currentRun: null,
  events: [],
  selectedNodeId: "main_session",
  pendingGate: null,
  sse: null,
};

async function api(path, opts = {}) {
  const token = document.querySelector('meta[name="orchestrator-token"]').content;
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", "X-Orchestrator-Token": token },
    ...opts,
  });
  return res.json();
}

function fmtTokens(n) {
  if (!n) return "0";
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function fmtCost(c) {
  return `≈$${Number(c || 0).toFixed(4)}`;
}

/* ---------- Topology Rendering ---------- */

function renderEdges() {
  const svg = document.getElementById("edgesSvg");
  svg.innerHTML = EDGES.map(
    (e, idx) => `<path id="edge-${idx}" data-from="${e.from}" data-to="${e.to}" class="edge-path" d="${e.d}" />`
  ).join("");
}

function pulseEdge(fromId, toId) {
  const svg = document.getElementById("edgesSvg");
  const idx = EDGES.findIndex((e) => e.from === fromId && e.to === toId);
  if (idx < 0) return;
  const pathEl = document.getElementById(`edge-${idx}`);
  if (!pathEl) return;

  pathEl.classList.add("active");
  setTimeout(() => pathEl.classList.remove("active"), 1600);

  const length = pathEl.getTotalLength();
  const dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  dot.setAttribute("r", "4.5");
  dot.setAttribute("fill", "#fbbf24");
  dot.setAttribute("class", "edge-pulse-dot");
  svg.appendChild(dot);

  const duration = 700;
  const start = performance.now();
  function frame(now) {
    const t = Math.min(1, (now - start) / duration);
    const pt = pathEl.getPointAtLength(t * length);
    dot.setAttribute("cx", pt.x);
    dot.setAttribute("cy", pt.y);
    if (t < 1) {
      requestAnimationFrame(frame);
    } else {
      dot.remove();
    }
  }
  requestAnimationFrame(frame);
}

// What actually does (or will do) this node's work. The labels in workflow.json describe the
// Claude playbook, so they are only used for the steps no model runs.
function nodeLabel(wfNode, ns) {
  const grey = "#8b949e";
  if (wfNode.id === "verifier") return { badge: "exit code", color: grey };
  if (!wfNode.tier) return { badge: wfNode.badge || wfNode.model || "none", color: grey };

  const run = state.currentRun;
  if (!run) return { badge: wfNode.tier, color: grey };
  if (run.mode === "simulation") return { badge: "mô phỏng · không gọi model", color: grey };

  const override = (run.node_overrides || {})[wfNode.id] || {};
  const started = Boolean(ns.status && ns.status !== "idle");
  const provider = (started && ns.provider) || override.provider || run.provider || "claude";
  const planned =
    override.model || (provider === run.provider ? (run.tier_models || {})[wfNode.tier] : "") || "auto";
  const model = (started && ns.model) || planned;
  const family = model.split("@")[0].replace(/^claude-/, "").split("-")[0];
  const color = provider === "antigravity" ? "#4ade80" : MODEL_COLORS[family] || MODEL_COLORS.claude || grey;
  return { badge: `${provider === "antigravity" ? "agy" : provider} · ${model}`, color };
}

function renderNodes() {
  const container = document.getElementById("nodesLayer");
  if (!state.workflow) return;

  const runNodes = state.currentRun ? state.currentRun.nodes || {} : {};
  container.innerHTML = "";

  for (const wfNode of state.workflow.nodes) {
    const pos = NODE_LAYOUT[wfNode.id];
    if (!pos) continue;
    const ns = runNodes[wfNode.id] || {};
    const status = ns.status || "idle";
    const { badge, color } = nodeLabel(wfNode, ns);

    const card = document.createElement("div");
    card.className = `node-card status-${status}` + (state.selectedNodeId === wfNode.id ? " selected" : "");
    card.style.left = `${pos.x}px`;
    card.style.top = `${pos.y}px`;
    card.style.width = `${pos.w}px`;
    card.style.minHeight = `${pos.h}px`;
    card.dataset.nodeId = wfNode.id;

    let floatPill = "";
    if (status === "approved") floatPill = `<span class="node-pill-float">✓ approved</span>`;
    else if (status === "passed" && wfNode.id === "verifier") floatPill = `<span class="node-pill-float">✓ pass</span>`;
    else if (status === "waiting_approval") floatPill = `<span class="node-pill-float waiting">⏸ awaiting approval</span>`;
    else if (status === "running") floatPill = `<span class="node-pill-float running">● running</span>`;
    else if (status === "blocked" || status === "failed" || status === "rejected") {
      floatPill = `<span class="node-pill-float failed">✕ ${status}</span>`;
    }

    card.innerHTML = `
      ${floatPill}
      <div class="node-top">
        <span class="node-title">${wfNode.title}</span>
        <span class="node-badge" style="color:${color}">${badge}</span>
      </div>
      <div class="node-sub">${ns.summary || wfNode.subtitle}</div>
    `;

    card.addEventListener("click", () => {
      state.selectedNodeId = wfNode.id;
      renderNodes();
      renderInspector();
      renderEventLog();
    });
    container.appendChild(card);
  }
}

/* ---------- Inspector & Gate Banner ---------- */

function renderInspector() {
  if (!state.workflow) return;
  const wfNode = state.workflow.nodes.find((n) => n.id === state.selectedNodeId) || state.workflow.nodes[0];
  const ns = (state.currentRun && state.currentRun.nodes && state.currentRun.nodes[wfNode.id]) || {};

  document.getElementById("inspKicker").textContent = `NODE · ${wfNode.id.toUpperCase()}`;
  document.getElementById("inspTitle").textContent = wfNode.title;

  const status = ns.status || "idle";
  const statusEl = document.getElementById("inspStatus");
  statusEl.textContent = status.replace("_", " ");
  statusEl.className = `status-chip status-${status}`;

  document.getElementById("inspModel").textContent = nodeLabel(wfNode, ns).badge;
  const totalTok = (ns.input_tokens || 0) + (ns.output_tokens || 0);
  document.getElementById("inspTokens").textContent = fmtTokens(totalTok);
  document.getElementById("inspCost").textContent = fmtCost(ns.cost_usd || 0);

  let summaryText = ns.summary || wfNode.subtitle;
  if (ns.worktree_path) {
    summaryText += ` · worktree: ${ns.worktree_path}`;
  }
  document.getElementById("inspSummary").textContent = summaryText;
}

function renderGateBanner() {
  const banner = document.getElementById("gateBanner");
  const gates = (state.currentRun && state.currentRun.gates) || [];
  const pending = gates.find((g) => g.status === "pending");
  state.pendingGate = pending || null;

  if (!pending) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  document.getElementById("gateBannerText").textContent = `[${pending.node_id}] ${pending.prompt}`;
  const gateSel = document.getElementById("gateProviderSelect");
  if (gateSel && state.currentRun && state.currentRun.provider) {
    gateSel.value = state.currentRun.provider;
  }
}

function renderMetrics() {
  const run = state.currentRun;
  const tok = run ? (run.total_input_tokens || 0) + (run.total_output_tokens || 0) : 0;
  const cost = run ? run.total_cost_usd || 0 : 0;
  document.getElementById("metricTokens").textContent = `${fmtTokens(tok)} tok`;
  document.getElementById("metricCost").textContent = fmtCost(cost);

  const killBtn = document.getElementById("btnKillRun");
  killBtn.disabled = !run || !["running", "waiting_approval"].includes(run.status);

  if (run) {
    document.getElementById("windowTitle").textContent = `${run.repo_path} — ${run.mode} · ${run.status}`;
  }
}

function renderEventLog() {
  const container = document.getElementById("eventLog");
  const filterNode = document.getElementById("chkFilterNode").checked;
  const items = filterNode
    ? state.events.filter((e) => e.node_id === state.selectedNodeId)
    : state.events;

  if (!items.length) {
    container.innerHTML = `<div class="event-item"><div class="event-msg" style="color:var(--text-muted)">No events recorded yet. Click <strong>+ New Run</strong> or <strong>⚡ Test Hook</strong>.</div></div>`;
    return;
  }

  container.innerHTML = items
    .slice(-120)
    .reverse()
    .map((ev) => {
      let cls = "ev-info";
      if (ev.event_type.includes("GATE") || ev.event_type.includes("CHALLENGED")) cls = "ev-warn";
      else if (ev.event_type.includes("DENY") || ev.event_type.includes("ERROR") || ev.event_type.includes("ABORT")) cls = "ev-danger";
      else if (ev.event_type.includes("PASS") || ev.event_type.includes("DECISION") || ev.event_type.includes("DONE")) cls = "ev-ok";

      const ts = (ev.created_at || "").split("T")[1]?.replace("Z", "") || "";
      return `
        <div class="event-item ${cls}">
          <div class="event-head">
            <span class="event-node">${ev.node_id} · ${ev.event_type}</span>
            <span>${ts}</span>
          </div>
          <div class="event-msg">${escapeHtml(ev.message)}</div>
        </div>
      `;
    })
    .join("");
}

function renderArtifacts() {
  const sel = document.getElementById("artifactSelector");
  const editor = document.getElementById("artifactEditor");
  const arts = (state.currentRun && state.currentRun.artifacts) || {};
  const names = Object.keys(arts);

  const prev = sel.value;
  sel.innerHTML = names.length
    ? names.map((n) => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join("")
    : `<option value="">No artifacts yet</option>`;

  if (names.includes(prev)) sel.value = prev;
  const active = arts[sel.value];
  editor.value = active ? active.content : "";
}

function renderRunSelector() {
  const sel = document.getElementById("runSelector");
  if (!state.runs.length) {
    sel.innerHTML = `<option value="">No runs yet — click + New Run</option>`;
    return;
  }
  sel.innerHTML = state.runs
    .map((r) => `<option value="${r.id}">${r.title} (${r.status})</option>`)
    .join("");
  if (state.currentRun) {
    sel.value = state.currentRun.id;
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/* ---------- Data Loading & SSE ---------- */

async function loadRun(runId) {
  if (!runId) return;
  const [run, evData] = await Promise.all([
    api(`/api/runs/${runId}`),
    api(`/api/runs/${runId}/events`),
  ]);
  state.currentRun = run;
  state.events = evData.events || [];
  renderRunSelector();
  renderNodes();
  renderInspector();
  renderGateBanner();
  renderMetrics();
  renderEventLog();
  renderArtifacts();
}

async function refreshRunsList(selectLatest = false) {
  const data = await api("/api/runs");
  state.runs = data.runs || [];
  renderRunSelector();
  if (selectLatest && state.runs.length > 0) {
    await loadRun(state.runs[0].id);
  }
}

function connectSSE() {
  const pill = document.getElementById("sseStatus");
  const es = new EventSource("/api/events/stream");
  state.sse = es;

  es.addEventListener("connected", () => {
    pill.textContent = "● connected";
    pill.classList.add("live");
  });

  es.onerror = () => {
    pill.textContent = "● RECONNECTING";
    pill.classList.remove("live");
  };

  es.addEventListener("run_created", async (e) => {
    const run = JSON.parse(e.data);
    await refreshRunsList(false);
    await loadRun(run.id);
  });

  es.addEventListener("run_updated", async (e) => {
    const run = JSON.parse(e.data);
    await refreshRunsList(false);
    if (state.currentRun && state.currentRun.id === run.id) {
      await loadRun(run.id);
    }
  });

  es.addEventListener("node_updated", (e) => {
    const ns = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== ns.run_id) return;
    state.currentRun.nodes = state.currentRun.nodes || {};
    state.currentRun.nodes[ns.node_id] = ns;
    renderNodes();
    renderInspector();
    if (ns.summary) {
      document.getElementById("canvasSubtitle").textContent = `${ns.node_id} · ${ns.summary}`;
    }
  });

  es.addEventListener("run_metrics", (e) => {
    const m = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== m.run_id) return;
    state.currentRun.total_input_tokens = m.total_input_tokens;
    state.currentRun.total_output_tokens = m.total_output_tokens;
    state.currentRun.total_cost_usd = m.total_cost_usd;
    state.currentRun.status = m.status;
    renderMetrics();
  });

  es.addEventListener("event", (e) => {
    const ev = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== ev.run_id) return;
    state.events.push(ev);
    renderEventLog();
  });

  es.addEventListener("edge_pulse", (e) => {
    const p = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== p.run_id) return;
    pulseEdge(p.from, p.to);
  });

  es.addEventListener("gate_created", async (e) => {
    const g = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== g.run_id) return;
    state.currentRun.gates = [g, ...(state.currentRun.gates || [])];
    renderGateBanner();
  });

  es.addEventListener("gate_resolved", (e) => {
    const g = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== g.run_id) return;
    state.currentRun.gates = (state.currentRun.gates || []).map((x) => (x.id === g.id ? g : x));
    renderGateBanner();
  });

  es.addEventListener("artifact_updated", (e) => {
    const art = JSON.parse(e.data);
    if (!state.currentRun || state.currentRun.id !== art.run_id) return;
    state.currentRun.artifacts = state.currentRun.artifacts || {};
    state.currentRun.artifacts[art.name] = art;
    renderArtifacts();
  });
}

/* ---------- UI Event Bindings ---------- */

function bindEvents() {
  document.getElementById("runSelector").addEventListener("change", (e) => {
    if (e.target.value) loadRun(e.target.value);
  });

  document.getElementById("chkFilterNode").addEventListener("change", renderEventLog);

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      const target = btn.dataset.tab === "stream" ? "panelStream" : "panelArtifacts";
      document.getElementById(target).classList.add("active");
    });
  });

  document.getElementById("artifactSelector").addEventListener("change", (e) => {
    const arts = (state.currentRun && state.currentRun.artifacts) || {};
    const art = arts[e.target.value];
    document.getElementById("artifactEditor").value = art ? art.content : "";
  });

  document.getElementById("btnSaveArtifact").addEventListener("click", async () => {
    if (!state.currentRun) return;
    const name = document.getElementById("artifactSelector").value;
    if (!name) return;
    const content = document.getElementById("artifactEditor").value;
    await api(`/api/runs/${state.currentRun.id}/artifacts`, {
      method: "POST",
      body: JSON.stringify({ name, content }),
    });
  });

  // Gate Approve / Reject / Switch Provider
  async function decideGate(decision) {
    if (!state.pendingGate) return;
    const note = document.getElementById("gateBannerNote").value.trim();
    await api(`/api/gates/${state.pendingGate.id}/decide`, {
      method: "POST",
      body: JSON.stringify({ decision, note, decided_by: "engineer" }),
    });
    document.getElementById("gateBannerNote").value = "";
  }
  document.getElementById("btnBannerApprove").addEventListener("click", () => decideGate("approved"));
  document.getElementById("btnBannerReject").addEventListener("click", () => decideGate("rejected"));
  document.getElementById("btnSwitchProvider").addEventListener("click", async () => {
    if (!state.currentRun) return;
    const provider = document.getElementById("gateProviderSelect").value;
    const res = await api(`/api/runs/${state.currentRun.id}/provider`, {
      method: "POST",
      body: JSON.stringify({ provider }),
    });
    if (res.error) alert(res.error);
    else await loadRun(state.currentRun.id);
  });

  // Kill Run
  document.getElementById("btnKillRun").addEventListener("click", async () => {
    if (!state.currentRun) return;
    await api(`/api/runs/${state.currentRun.id}/abort`, { method: "POST" });
  });

  // Modal Open/Close
  document.getElementById("btnNewRun").addEventListener("click", () => {
    document.getElementById("modalNewRun").classList.remove("hidden");
  });

  document.getElementById("btnHooksModal").addEventListener("click", async () => {
    document.getElementById("modalHooks").classList.remove("hidden");
    const cfg = await api("/api/hooks/config");
    document.getElementById("hooksJsonPreview").textContent = JSON.stringify(cfg, null, 2);
  });

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById(btn.dataset.close).classList.add("hidden");
    });
  });

  // Confirm New Run
  document.getElementById("btnConfirmNewRun").addEventListener("click", async () => {
    const title = document.getElementById("inputRunTitle").value.trim();
    const repo_path = document.getElementById("inputRepoPath").value.trim();
    const mode = document.getElementById("inputRunMode").value;
    const provider = state.selectedProvider;
    const withEffort = (model, effort) => (effort ? `${model}@${effort}` : model);
    const tier_models = {};
    for (const tier of ["Plan", "Code", "Explore", "Review"]) {
      tier_models[tier.toLowerCase()] = withEffort(
        document.getElementById(`tierModel${tier}`).value,
        document.getElementById(`tierEffort${tier}`).value,
      );
    }
    const node_overrides = {};
    document.querySelectorAll(".override-row").forEach((row) => {
      const nid = row.dataset.nodeId;
      const p = row.querySelector(".ov-provider").value;
      const m = row.querySelector(".ov-model").value;
      const model = withEffort(m, row.querySelector(".ov-effort").value);
      if (p) node_overrides[nid] = { provider: p, ...(model ? { model } : {}) };
    });
    const intent_text = document.getElementById("inputIntent").value.trim();
    const simulate_anomaly = document.getElementById("inputSimAnomaly").checked;
    const test_command = document.getElementById("inputTestCommand").value.trim();
    const budget_usd = Number(document.getElementById("inputBudget").value);

    const run = await api("/api/runs", {
      method: "POST",
      body: JSON.stringify({
        title, repo_path, mode, provider, tier_models, node_overrides,
        intent_text, simulate_anomaly, test_command, budget_usd,
      }),
    });
    if (run.error) {
      alert(run.error);
      return;
    }
    document.getElementById("modalNewRun").classList.add("hidden");
    await refreshRunsList(false);
    await loadRun(run.id);
  });

  // Install Hooks
  document.getElementById("btnInstallHooks").addEventListener("click", async () => {
    const repo_path = document.getElementById("inputHookRepoPath").value.trim();
    const res = await api("/api/hooks/install", {
      method: "POST",
      body: JSON.stringify({ repo_path }),
    });
    const out = document.getElementById("installHooksResult");
    out.classList.remove("hidden");
    out.textContent = res.error
      ? `✕ ${res.error}`
      : `✓ Installed hooks into ${res.settings_path} -> ${res.hook_url}`;
  });

  document.getElementById("btnCopyHooks").addEventListener("click", () => {
    const txt = document.getElementById("hooksJsonPreview").textContent;
    navigator.clipboard.writeText(txt);
  });

  // Test Hook Button: fires a realistic PreToolUse production-gate hook (non-blocking demo)
  document.getElementById("btnTestHook").addEventListener("click", async () => {
    const payload = {
      hook_event_name: "PreToolUse",
      tool_name: "Bash",
      tool_input: { command: "git push origin main --force-with-lease" },
      cwd: state.health ? state.health.project_root : ".",
      non_blocking: true,
    };
    await api("/api/hooks/claude", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (state.currentRun) await loadRun(state.currentRun.id);
    else await refreshRunsList(true);
  });
}

const CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"];

// Group by family so long lists stay readable ("Gemini Neon (High)" -> group "Gemini Neon").
function fillModelSelect(sel, models, autoLabel) {
  const groups = new Map();
  for (const m of models) {
    const label = m.label || m.id;
    const family = label.replace(/\s*\(.*\)$/, "").replace(/\s+[\d.]+$/, "");
    if (!groups.has(family)) groups.set(family, []);
    groups.get(family).push(`<option value="${escapeHtml(m.id)}">${escapeHtml(label)}</option>`);
  }
  sel.innerHTML =
    `<option value="">${escapeHtml(autoLabel)}</option>` +
    [...groups].map(([name, opts]) => `<optgroup label="${escapeHtml(name)}">${opts.join("")}</optgroup>`).join("");
}

function fillEffortSelect(sel, efforts) {
  const previous = sel.value;
  sel.innerHTML = `<option value="">Effort: auto</option>` + efforts.map((e) => `<option value="${e}">${e}</option>`).join("");
  sel.value = efforts.includes(previous) ? previous : "";
  sel.disabled = efforts.length === 0;
}

function renderProviderUI() {
  const cards = document.getElementById("providerCards");
  const defs = [
    { key: "claude", title: "Claude Code" },
    { key: "antigravity", title: "Gemini (Antigravity)" },
  ];
  if (!state.providers[state.selectedProvider]?.ready) {
    const firstReady = defs.find((d) => state.providers[d.key]?.ready);
    if (firstReady) state.selectedProvider = firstReady.key;
  }
  cards.innerHTML = "";
  for (const d of defs) {
    const info = state.providers[d.key] || { ready: false, reason: "Unavailable", models: [] };
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "provider-card" + (state.selectedProvider === d.key ? " selected" : "") + (!info.ready ? " disabled" : "");
    btn.disabled = !info.ready;
    btn.innerHTML = `<span class="p-name">${d.title}</span><span class="p-meta">${info.ready ? (info.version || "Ready") : escapeHtml(info.reason || "Not ready")}</span>`;
    btn.addEventListener("click", () => {
      state.selectedProvider = d.key;
      renderProviderUI();
    });
    cards.appendChild(btn);
  }

  const activeModels = (state.providers[state.selectedProvider] || {}).models || [];
  const tierIds = { plan: "tierModelPlan", code: "tierModelCode", explore: "tierModelExplore", review: "tierModelReview" };
  for (const [tier, elId] of Object.entries(tierIds)) {
    const sel = document.getElementById(elId);
    fillModelSelect(sel, activeModels, `Auto (${tier})`);
    const effortSel = document.getElementById(elId.replace("Model", "Effort"));
    // "Auto" model still takes an effort on Claude: every tier default supports it.
    const autoEfforts = state.selectedProvider === "claude" ? CLAUDE_EFFORTS : [];
    fillEffortSelect(effortSel, autoEfforts);
    sel.onchange = () => {
      const picked = activeModels.find((m) => m.id === sel.value);
      fillEffortSelect(effortSel, picked ? picked.efforts || [] : autoEfforts);
    };
  }

  const ovGrid = document.getElementById("nodeOverridesGrid");
  const ovNodes = ["main_session", "explore", "worktree_a", "worktree_b", "code_review", "security_scan"];
  ovGrid.innerHTML = ovNodes.map((nid) => `
    <div class="override-row" data-node-id="${nid}">
      <span>${nid}</span>
      <div>
        <select class="ov-provider"><option value="">Default</option><option value="claude">Claude</option><option value="antigravity">Gemini</option></select>
        <select class="ov-model"><option value="">Auto</option></select>
        <select class="ov-effort" disabled><option value="">Effort: auto</option></select>
      </div>
    </div>
  `).join("");
  ovGrid.querySelectorAll(".ov-provider").forEach((sel) => {
    sel.addEventListener("change", (e) => {
      const mSel = e.target.parentElement.querySelector(".ov-model");
      const ms = (state.providers[e.target.value] || {}).models || [];
      const eSel = e.target.parentElement.querySelector(".ov-effort");
      const autoEfforts = e.target.value === "claude" ? CLAUDE_EFFORTS : [];
      fillModelSelect(mSel, ms, "Auto");
      fillEffortSelect(eSel, autoEfforts);
      mSel.onchange = () => {
        const picked = ms.find((m) => m.id === mSel.value);
        fillEffortSelect(eSel, picked ? picked.efforts || [] : autoEfforts);
      };
    });
  });

  const readyNames = defs.filter((d) => state.providers[d.key]?.ready).map((d) => d.title);
  document.getElementById("claudeCliHint").textContent = readyNames.length
    ? `✓ Ready providers: ${readyNames.join(", ")}`
    : "No live CLI ready — Simulation & Hooks modes work immediately.";
}

// Refill the New Run form from the latest run, so a reload doesn't lose the setup.
// Execution mode is deliberately not restored: it always starts on Live.
async function restoreLastRunForm() {
  const latest = ((await api("/api/runs")).runs || [])[0];
  if (!latest) return;
  const run = await api(`/api/runs/${latest.id}`);
  const set = (id, value) => {
    if (value) document.getElementById(id).value = value;
  };
  set("inputRunTitle", run.title);
  set("inputRepoPath", run.repo_path);
  set("inputTestCommand", run.test_command);
  set("inputBudget", run.budget_usd);
  set("inputIntent", run.intent_text);
  if (state.providers[run.provider]?.ready) {
    state.selectedProvider = run.provider;
    renderProviderUI();
  }
  // A model that is no longer listed leaves the select on Auto.
  const pick = (modelSel, effortSel, saved) => {
    const [model, effort = ""] = String(saved || "").split("@");
    if ([...modelSel.options].some((o) => o.value === model)) modelSel.value = model;
    modelSel.onchange?.();
    if ([...effortSel.options].some((o) => o.value === effort)) effortSel.value = effort;
  };
  for (const tier of ["Plan", "Code", "Explore", "Review"]) {
    pick(
      document.getElementById(`tierModel${tier}`),
      document.getElementById(`tierEffort${tier}`),
      (run.tier_models || {})[tier.toLowerCase()],
    );
  }
  for (const row of document.querySelectorAll(".override-row")) {
    const saved = (run.node_overrides || {})[row.dataset.nodeId];
    if (!saved) continue;
    const provSel = row.querySelector(".ov-provider");
    provSel.value = saved.provider || "";
    provSel.dispatchEvent(new Event("change"));
    pick(row.querySelector(".ov-model"), row.querySelector(".ov-effort"), saved.model);
    document.querySelector(".overrides-box").open = true;
  }
}

async function init() {
  renderEdges();
  bindEvents();

  const [health, wf, provData] = await Promise.all([
    api("/api/health"),
    api("/api/workflow"),
    api("/api/providers"),
  ]);
  state.health = health;
  state.workflow = wf;
  state.providers = provData.providers || {};

  document.getElementById("inputRepoPath").value = health.project_root || "";
  document.getElementById("inputHookRepoPath").value = health.project_root || "";
  renderProviderUI();
  await restoreLastRunForm();

  renderNodes();
  renderInspector();
  connectSSE();
  await refreshRunsList(true);
}

init();
