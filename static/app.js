/* ==========================================================================
   OpsPilot — World-Class Enterprise Mission Control Interactive Engine
   ========================================================================== */

const state = {
  workspace: null,
  selectedRunId: null,
  selectedNodeName: null,
  activeSlackChannel: "#ops-approvals",
  activeJiraFilter: "ALL",
  activeSqlTab: "budgets",
  busy: false,
  lastInspectorRaw: "",
  prevBudgetMap: {},
};

const ALL_GRAPH_NODES = [
  "triage_intake",
  "sql_context_enrichment",
  "jira_intake_sync",
  "policy_router",
  "autonomous_execute",
  "request_human_approval",
  "auto_deny",
  "seal_audit",
];

const CHANNEL_TOPICS = {
  "#ops-approvals": "Interactive Block Kit HITL approval queue (VP Finance & Security Director)",
  "#it-helpdesk": "L1 IT IAM provisioning & incident notifications",
  "#finance-ops": "Department spend PO receipts & budget notifications",
};

const SVG_ICONS = {
  arrowRight: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><line x1="5" y1="12" x2="19" y2="12"></line><polyline points="12 5 19 12 12 19"></polyline></svg>`,
  check: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><polyline points="20 6 9 17 4 12"></polyline></svg>`,
  x: `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>`,
  shieldAlert: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>`,
};

// ---------------------------------------------------------------------------
// Utilities & Syntax Highlighting
// ---------------------------------------------------------------------------

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function syntaxHighlightJson(obj) {
  const json = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
  const escaped = escapeHtml(json);
  return escaped.replace(
    /(&quot;(\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\&])*&quot;(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g,
    (match) => {
      if (match.startsWith("&quot;")) {
        if (match.endsWith(":")) {
          return `<span class="j-key">${match}</span>`;
        }
        return `<span class="j-str">${match}</span>`;
      }
      if (match === "true" || match === "false") {
        return `<span class="j-bool">${match}</span>`;
      }
      if (match === "null") {
        return `<span class="j-null">${match}</span>`;
      }
      return `<span class="j-num">${match}</span>`;
    }
  );
}

function formatSlackText(text) {
  let safe = escapeHtml(text || "");
  safe = safe.replace(/`([^`]+)`/g, "<code>$1</code>");
  safe = safe.replace(/\*([^*]+)\*/g, "<strong>$1</strong>");
  safe = safe.replace(/_([^_]+)_/g, "<em>$1</em>");
  return safe;
}

function formatCurrency(val) {
  const num = Number(val || 0);
  return "$" + num.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 2 });
}

function formatTime(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return iso;
  }
}

function getInitials(name) {
  return (name || "OP")
    .split(/\s+/)
    .slice(0, 2)
    .map((p) => p[0]?.toUpperCase() || "")
    .join("");
}

function showToast(message, tone = "indigo") {
  const stack = document.getElementById("toastStack");
  const el = document.createElement("div");
  el.className = `toast ${tone}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transform = "translateY(6px)";
    el.style.transition = "all 0.24s ease";
    setTimeout(() => el.remove(), 260);
  }, 4300);
}

// ---------------------------------------------------------------------------
// API Actions
// ---------------------------------------------------------------------------

async function fetchWorkspace(selectLatest = false) {
  const resp = await fetch("/api/workspace");
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  const data = await resp.json();

  // Detect budget debits for visual flash highlight
  const flashedDepts = new Set();
  for (const b of data.department_budgets || []) {
    const prev = state.prevBudgetMap[b.department];
    if (prev !== undefined && b.remaining_usd < prev) {
      flashedDepts.add(b.department);
    }
    state.prevBudgetMap[b.department] = b.remaining_usd;
  }

  state.workspace = data;

  if (selectLatest && data.workflow_runs.length > 0) {
    state.selectedRunId = data.workflow_runs[0].id;
    state.selectedNodeName = null;
  } else if (
    (!state.selectedRunId || !data.workflow_runs.some((r) => r.id === state.selectedRunId)) &&
    data.workflow_runs.length > 0
  ) {
    state.selectedRunId = data.workflow_runs[0].id;
  } else if (data.workflow_runs.length === 0) {
    state.selectedRunId = null;
    state.selectedNodeName = null;
  }

  renderAll(flashedDepts);
}

async function dispatchTicket(requestText, requesterEmail, sourceChannel) {
  if (state.busy) return;
  state.busy = true;
  setSubmittingUI(true);

  try {
    const resp = await fetch("/api/tickets/submit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        request_text: requestText,
        requester_email: requesterEmail || null,
        source_channel: sourceChannel || "#it-helpdesk",
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "Ticket submission failed");

    const run = data.workflow_run;
    state.selectedRunId = run.id;
    state.selectedNodeName = null;

    if (run.status === "AWAITING_APPROVAL") {
      state.activeSlackChannel = "#ops-approvals";
      showToast(
        `${run.jira_key} paused at HITL Gate — interactive approval card posted in #ops-approvals.`,
        "amber"
      );
    } else if (run.status === "COMPLETED") {
      state.activeSlackChannel = run.ticket_type === "FINANCE_SPEND" ? "#finance-ops" : "#it-helpdesk";
      showToast(
        `${run.jira_key} resolved autonomously in ${run.latency_ms}ms (${run.decision}).`,
        "emerald"
      );
    } else {
      showToast(`${run.jira_key} blocked by governance policy (${run.decision}).`, "rose");
    }

    await fetchWorkspace(false);
  } catch (err) {
    showToast(`Execution error: ${err.message}`, "rose");
  } finally {
    state.busy = false;
    setSubmittingUI(false);
  }
}

async function resolveApprovalCard(runId, decision, approver) {
  if (state.busy) return;
  state.busy = true;

  try {
    const resp = await fetch(`/api/approvals/${encodeURIComponent(runId)}/resolve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision, approver }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "Approval resolution failed");

    const run = data.workflow_run;
    state.selectedRunId = run.id;
    state.selectedNodeName = decision === "APPROVED" ? "autonomous_execute" : "auto_deny";

    if (decision === "APPROVED") {
      showToast(
        `Approved by ${approver} — LangGraph resumed, SQL committed & ${run.jira_key} RESOLVED.`,
        "emerald"
      );
    } else {
      showToast(`Rejected by ${approver} — ${run.jira_key} transitioned to REJECTED.`, "rose");
    }

    await fetchWorkspace(false);
  } catch (err) {
    showToast(`Resolution failed: ${err.message}`, "rose");
  } finally {
    state.busy = false;
  }
}

function setSubmittingUI(isBusy) {
  const submitBtn = document.getElementById("submitTicketBtn");
  submitBtn.disabled = isBusy;
  submitBtn.querySelector(".btn-label").textContent = isBusy
    ? "Executing LangGraph..."
    : "Dispatch to LangGraph";
  document.querySelectorAll(".preset-btn, .probe-chip").forEach((b) => (b.disabled = isBusy));
}

function focusWorkflowRun(runId) {
  if (!runId || !state.workspace) return;
  if (state.workspace.workflow_runs.some((r) => r.id === runId)) {
    state.selectedRunId = runId;
    state.selectedNodeName = null;
    renderGraphAndInspector(state.workspace);
    renderJira(state.workspace);
    document.getElementById("dagStage").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

// ---------------------------------------------------------------------------
// Precision SVG Bézier Edge Renderer for LangGraph DAG
// ---------------------------------------------------------------------------

function renderDagEdges(activeRun) {
  const stage = document.getElementById("dagStage");
  const svg = document.getElementById("dagEdgesSvg");
  if (!stage || !svg) return;

  const rect = stage.getBoundingClientRect();
  if (rect.width < 120 || rect.height < 80) return;

  svg.setAttribute("viewBox", `0 0 ${rect.width} ${rect.height}`);

  // Remove prior paths while preserving <defs>
  svg.querySelectorAll("path.dag-edge").forEach((p) => p.remove());

  const boxOf = (name) => {
    const el = stage.querySelector(`.g-node[data-node="${name}"]`);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {
      left: r.left - rect.left,
      right: r.right - rect.left,
      top: r.top - rect.top,
      bottom: r.bottom - rect.top,
      cx: r.left - rect.left + r.width / 2,
      cy: r.top - rect.top + r.height / 2,
      w: r.width,
      h: r.height,
    };
  };

  const traceNodes = new Set((activeRun?.node_trace || []).map((t) => t.node));
  const hasRun = Boolean(activeRun);
  const runStatus = activeRun?.status || "";

  const addPath = (d, tone = "idle") => {
    const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
    p.setAttribute("d", d);
    p.setAttribute("class", `dag-edge ${tone !== "idle" ? `active-${tone}` : ""}`);
    p.setAttribute("marker-end", `url(#arr-${tone})`);
    svg.appendChild(p);
  };

  const n1 = boxOf("triage_intake");
  const n2 = boxOf("sql_context_enrichment");
  const n3 = boxOf("jira_intake_sync");
  const n4 = boxOf("policy_router");
  const n5a = boxOf("autonomous_execute");
  const n5b = boxOf("request_human_approval");
  const n5c = boxOf("auto_deny");
  const n6 = boxOf("seal_audit");

  if (!n1 || !n2 || !n3 || !n4 || !n5a || !n5b || !n5c || !n6) return;

  const linearTone = hasRun && traceNodes.has("policy_router") ? "indigo" : "idle";

  // Top horizontal edges: 1 -> 2 -> 3 -> 4
  addPath(`M ${n1.right + 2} ${n1.cy} L ${n2.left - 4} ${n2.cy}`, linearTone);
  addPath(`M ${n2.right + 2} ${n2.cy} L ${n3.left - 4} ${n3.cy}`, linearTone);
  addPath(`M ${n3.right + 2} ${n3.cy} L ${n4.left - 4} ${n4.cy}`, linearTone);

  // Conditional branch curves from bottom of Policy Router -> top of 5A, 5B, 5C
  const midY = (n4.bottom + n5a.top) / 2;

  const tookDirectAuto = hasRun && traceNodes.has("autonomous_execute") && !traceNodes.has("request_human_approval");
  const tookHitl = hasRun && traceNodes.has("request_human_approval");
  const tookDirectDeny = hasRun && traceNodes.has("auto_deny") && !traceNodes.has("request_human_approval");

  // 4 -> 5A (Auto-Execute)
  addPath(
    `M ${n4.cx - 18} ${n4.bottom + 2} C ${n4.cx - 18} ${midY + 6}, ${n5a.cx} ${midY - 6}, ${n5a.cx} ${n5a.top - 5}`,
    tookDirectAuto ? "emerald" : "idle"
  );

  // 4 -> 5B (HITL Slack Gate)
  addPath(
    `M ${n4.cx} ${n4.bottom + 2} C ${n4.cx} ${midY + 4}, ${n5b.cx} ${midY - 4}, ${n5b.cx} ${n5b.top - 5}`,
    tookHitl ? "amber" : "idle"
  );

  // 4 -> 5C (Auto Deny)
  addPath(
    `M ${n4.cx + 18} ${n4.bottom + 2} C ${n4.cx + 18} ${midY + 4}, ${n5c.cx} ${midY - 4}, ${n5c.cx} ${n5c.top - 5}`,
    tookDirectDeny ? "rose" : "idle"
  );

  // HITL Resume horizontal/curved connector if resumed from 5B -> 5A or 5B -> 5C
  if (tookHitl && traceNodes.has("autonomous_execute")) {
    addPath(`M ${n5b.left - 2} ${n5b.cy} L ${n5a.right + 5} ${n5a.cy}`, "emerald");
  }
  if (tookHitl && traceNodes.has("auto_deny")) {
    addPath(`M ${n5b.right + 2} ${n5b.cy} L ${n5c.left - 5} ${n5c.cy}`, "rose");
  }

  // Convergence to Node 6 (Audit Seal)
  const sealReached = hasRun && traceNodes.has("seal_audit");
  const bottomRailY = Math.min(rect.height - 5, n5a.bottom + 11);

  if (traceNodes.has("autonomous_execute")) {
    addPath(
      `M ${n5a.cx} ${n5a.bottom + 2} Q ${n5a.cx} ${bottomRailY}, ${n6.cx - 12} ${bottomRailY} L ${n6.cx - 12} ${n6.bottom + 4}`,
      sealReached ? "emerald" : "idle"
    );
  } else if (tookHitl && runStatus === "AWAITING_APPROVAL") {
    addPath(
      `M ${n5b.cx} ${n5b.bottom + 2} Q ${n5b.cx} ${bottomRailY}, ${n6.cx} ${bottomRailY} L ${n6.cx} ${n6.bottom + 4}`,
      sealReached ? "amber" : "idle"
    );
  } else if (traceNodes.has("auto_deny")) {
    addPath(`M ${n5c.right + 2} ${n5c.cy} L ${n6.left - 5} ${n6.cy}`, sealReached ? "rose" : "idle");
  } else {
    // Clean default idle connector into Audit Seal
    addPath(`M ${n5c.right + 2} ${n5c.cy} L ${n6.left - 5} ${n6.cy}`, "idle");
  }
}

// ---------------------------------------------------------------------------
// Rendering Engine
// ---------------------------------------------------------------------------

function renderAll(flashedDepts = new Set()) {
  const ws = state.workspace;
  if (!ws) return;

  renderHeaderAndKpis(ws);
  renderPresetsAndEmployees(ws);
  renderGraphAndInspector(ws);
  renderSlack(ws);
  renderJira(ws);
  renderBudgets(ws, flashedDepts);
  renderRecords(ws);
  renderMcpTrace(ws);
  renderAuditLedger(ws);
}

function renderHeaderAndKpis(ws) {
  document.getElementById("llmProviderLabel").textContent = ws.system.llm_provider;
  document.getElementById("dbBackendTag").textContent = ws.system.database_backend.toUpperCase();

  const auditBtn = document.getElementById("auditVerifyTopBtn");
  const auditText = document.getElementById("auditBadgeText");
  if (ws.kpis.audit_chain_valid) {
    auditBtn.classList.remove("broken");
    auditBtn.classList.add("verified");
    auditText.textContent = "SHA-256 VERIFIED";
  } else {
    auditBtn.classList.remove("verified");
    auditBtn.classList.add("broken");
    auditText.textContent = "CHAIN TAMPERED";
  }

  document.getElementById("kpiTickets").textContent = ws.kpis.tickets_automated;
  const awaitChip = document.getElementById("kpiAwaitingChip");
  awaitChip.textContent = `${ws.kpis.awaiting_approval} awaiting HITL`;
  awaitChip.className = `kpi-pill ${ws.kpis.awaiting_approval > 0 ? "amber" : "indigo"}`;

  const totalRuns = Math.max(1, ws.kpis.tickets_automated);
  const completedPct = ws.kpis.tickets_automated
    ? Math.round((ws.kpis.tickets_completed / totalRuns) * 100)
    : 100;
  document.getElementById("kpiSplitCompleted").style.width = `${completedPct}%`;

  document.getElementById("kpiLatency").innerHTML = `${ws.kpis.avg_resolution_ms}<span class="kpi-unit">ms</span>`;
  document.getElementById("kpiBudgetGuarded").textContent = formatCurrency(ws.kpis.budget_guarded_usd);
  document.getElementById("kpiBudgetLimitChip").textContent =
    `Auto ≤ ${formatCurrency(ws.system.finance_auto_approve_limit_usd)}`;
  document.getElementById("kpiBudgetRemainingSub").textContent =
    `Remaining Q4 pool: ${formatCurrency(ws.kpis.total_budget_remaining_usd)}`;

  document.getElementById("kpiAuditEvents").textContent = ws.kpis.audit_events;
  const hashBtn = document.getElementById("kpiHashPrefix");
  hashBtn.textContent = `sha256:${ws.kpis.latest_hash_prefix}`;
  hashBtn.dataset.fullHash = ws.audit_verification?.latest_hash || "";
}

function renderPresetsAndEmployees(ws) {
  const presetsEl = document.getElementById("presetsGrid");
  if (!presetsEl.dataset.initialized) {
    presetsEl.innerHTML = ws.presets
      .map(
        (p) => `
        <button type="button" class="preset-btn" data-preset-id="${escapeHtml(p.id)}">
          <div class="preset-head-row">
            <span class="preset-badge ${escapeHtml(p.badge_tone)}">${escapeHtml(p.badge)}</span>
            <span class="preset-run-arrow">${SVG_ICONS.arrowRight}</span>
          </div>
          <span class="preset-title">${escapeHtml(p.title)}</span>
          <span class="preset-sub">${escapeHtml(p.subtitle)}</span>
        </button>`
      )
      .join("");
    presetsEl.dataset.initialized = "true";

    presetsEl.querySelectorAll(".preset-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const preset = state.workspace.presets.find((p) => p.id === btn.dataset.presetId);
        if (!preset) return;
        document.getElementById("requestInput").value = preset.request_text;
        document.getElementById("requesterSelect").value = preset.requester_email;
        document.getElementById("channelSelect").value = preset.source_channel;
        dispatchTicket(preset.request_text, preset.requester_email, preset.source_channel);
      });
    });
  }

  const reqSelect = document.getElementById("requesterSelect");
  if (!reqSelect.dataset.initialized) {
    reqSelect.innerHTML = ws.employees
      .map(
        (e) =>
          `<option value="${escapeHtml(e.email)}">${escapeHtml(e.full_name)} — ${escapeHtml(e.department)}</option>`
      )
      .join("");
    reqSelect.dataset.initialized = "true";
  }
}

function renderGraphAndInspector(ws) {
  const runSel = document.getElementById("runSelector");
  const statusPill = document.getElementById("activeRunStatus");

  if (ws.workflow_runs.length === 0) {
    runSel.innerHTML = `<option value="">Trigger a scenario to trace execution</option>`;
    statusPill.textContent = "READY";
    statusPill.className = "status-pill neutral";
    resetGraphNodes();
    requestAnimationFrame(() => renderDagEdges(null));
    return;
  }

  runSel.innerHTML = ws.workflow_runs
    .map(
      (r) =>
        `<option value="${escapeHtml(r.id)}" ${r.id === state.selectedRunId ? "selected" : ""}>` +
        `${escapeHtml(r.jira_key || r.id)} • ${escapeHtml(r.ticket_type)} (${escapeHtml(r.status)})</option>`
    )
    .join("");

  const activeRun = ws.workflow_runs.find((r) => r.id === state.selectedRunId) || ws.workflow_runs[0];
  state.selectedRunId = activeRun.id;

  statusPill.textContent = `${activeRun.status} • ${activeRun.latency_ms}ms`;
  statusPill.className = `status-pill ${activeRun.status}`;

  const traceByNode = {};
  for (const step of activeRun.node_trace || []) {
    traceByNode[step.node] = step;
  }

  ALL_GRAPH_NODES.forEach((nodeName) => {
    const el = document.querySelector(`.g-node[data-node="${nodeName}"]`);
    if (!el) return;
    el.classList.remove("state-completed", "state-waiting", "state-denied", "state-skipped", "selected");
    const msEl = el.querySelector(".g-ms");

    const step = traceByNode[nodeName];
    if (step) {
      let cls = "state-completed";
      if (step.status === "waiting" && activeRun.status === "AWAITING_APPROVAL") {
        cls = "state-waiting";
      } else if (step.status === "denied") {
        cls = "state-denied";
      }
      el.classList.add(cls);
      msEl.textContent = `${step.duration_ms}ms`;
    } else {
      el.classList.add("state-skipped");
      msEl.textContent = "—";
    }
  });

  if (!state.selectedNodeName || !traceByNode[state.selectedNodeName]) {
    const steps = activeRun.node_trace || [];
    const lastExecuted = steps.length > 0 ? steps[steps.length - 1].node : "triage_intake";
    state.selectedNodeName = ALL_GRAPH_NODES.includes(lastExecuted) ? lastExecuted : "seal_audit";
  }

  const selNodeEl = document.querySelector(`.g-node[data-node="${state.selectedNodeName}"]`);
  if (selNodeEl) selNodeEl.classList.add("selected");

  renderStepInspector(activeRun, traceByNode[state.selectedNodeName]);
  requestAnimationFrame(() => renderDagEdges(activeRun));
}

function resetGraphNodes() {
  ALL_GRAPH_NODES.forEach((nodeName) => {
    const el = document.querySelector(`.g-node[data-node="${nodeName}"]`);
    if (!el) return;
    el.classList.remove("state-completed", "state-waiting", "state-denied", "state-skipped", "selected");
    el.querySelector(".g-ms").textContent = "—";
  });
  document.getElementById("inspectorNodeName").textContent = "Step Payload Inspector";
  document.getElementById("inspectorSummary").textContent =
    "Dispatch any scenario to trace real-time LangGraph state & MCP calls.";
  document.getElementById("inspectorMcpTags").innerHTML = "";
  const placeholder = {
    engine: "LangGraph StateGraph (compiled)",
    mcp_servers: ["POST /mcp/slack", "POST /mcp/jira", "POST /mcp/sql"],
    audit_integrity: "SHA-256 hash-chained ledger active",
    action: "Click any Enterprise Request preset on the left to execute",
  };
  state.lastInspectorRaw = JSON.stringify(placeholder, null, 2);
  document.getElementById("inspectorJson").innerHTML = syntaxHighlightJson(placeholder);
}

function renderStepInspector(run, step) {
  const nameEl = document.getElementById("inspectorNodeName");
  const sumEl = document.getElementById("inspectorSummary");
  const tagsEl = document.getElementById("inspectorMcpTags");
  const jsonEl = document.getElementById("inspectorJson");

  if (!step) {
    nameEl.textContent = `${state.selectedNodeName} (branch not taken)`;
    sumEl.textContent = `${run.jira_key || run.id} routed via ${run.decision}`;
    tagsEl.innerHTML = "";
    const obj = {
      run_id: run.id,
      jira_key: run.jira_key,
      status: run.status,
      decision: run.decision,
      executed_path: (run.node_trace || []).map((n) => n.node),
    };
    state.lastInspectorRaw = JSON.stringify(obj, null, 2);
    jsonEl.innerHTML = syntaxHighlightJson(obj);
    return;
  }

  nameEl.textContent = `${step.node} (${step.duration_ms}ms)`;
  sumEl.textContent = step.summary || "";
  tagsEl.innerHTML = (step.mcp_calls || [])
    .map((c) => `<span class="mcp-call-chip mono">${escapeHtml(c)}</span>`)
    .join("");

  const payload = {
    run_id: run.id,
    jira_key: run.jira_key,
    node: step.node,
    status: step.status,
    timestamp: step.timestamp,
    output: step.output,
  };
  state.lastInspectorRaw = JSON.stringify(payload, null, 2);
  jsonEl.innerHTML = syntaxHighlightJson(payload);
}

function renderSlack(ws) {
  const pendingCards = ws.slack_messages.filter(
    (m) => m.message_type === "approval_card" && m.approval_status === "PENDING"
  );
  const badge = document.getElementById("pendingApprovalsBadge");
  if (pendingCards.length > 0) {
    badge.style.display = "inline-block";
    badge.textContent = pendingCards.length;
  } else {
    badge.style.display = "none";
  }

  document.getElementById("slackChannelTopic").textContent =
    CHANNEL_TOPICS[state.activeSlackChannel] || "Enterprise Slack simulation";

  document.querySelectorAll("#slackChannelTabs .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.channel === state.activeSlackChannel);
  });

  const msgs = ws.slack_messages.filter((m) => m.channel === state.activeSlackChannel);
  const feed = document.getElementById("slackFeed");

  if (msgs.length === 0) {
    feed.innerHTML = `<div class="empty-state">No activity in ${escapeHtml(state.activeSlackChannel)} yet.</div>`;
    return;
  }

  feed.innerHTML = msgs
    .map((m) => {
      let cardHtml = "";
      if (m.message_type === "approval_card") {
        const meta = m.metadata || {};
        const isPending = m.approval_status === "PENDING";
        const approverName = meta.approver_name || "Enterprise Approver";
        const valueLabel = meta.amount_usd
          ? formatCurrency(meta.amount_usd)
          : meta.resource_target || "Elevated Access";

        cardHtml = `
          <div class="approval-card status-${escapeHtml(m.approval_status)}">
            <div class="approval-card-title">
              <span>${escapeHtml(m.card_title || "Governance Approval")}</span>
              <span class="status-pill ${escapeHtml(m.approval_status)}">${escapeHtml(m.approval_status)}</span>
            </div>
            <div class="slack-text">${formatSlackText(m.text)}</div>
            <div class="approval-kv-grid">
              <div>
                <div class="kv-label">Jira Issue</div>
                <div class="kv-val mono">${escapeHtml(meta.jira_key || "—")}</div>
              </div>
              <div>
                <div class="kv-label">Risk / Approver Gate</div>
                <div class="kv-val">${escapeHtml(meta.risk_level || "HIGH")} &bull; ${escapeHtml(meta.approver_role || "Approver")}</div>
              </div>
              <div>
                <div class="kv-label">Requester</div>
                <div class="kv-val">${escapeHtml(meta.requester_name || meta.requester_email || "—")}</div>
              </div>
              <div>
                <div class="kv-label">${meta.amount_usd ? "Amount &amp; Dept" : "Target Resource"}</div>
                <div class="kv-val tabular">${escapeHtml(valueLabel)}${meta.department ? " &bull; " + escapeHtml(meta.department) : ""}</div>
              </div>
            </div>
            ${
              isPending
                ? `<div class="approval-actions">
                    <button type="button" class="btn-approve" data-approve-run="${escapeHtml(m.workflow_run_id)}" data-approver="${escapeHtml(approverName)}">
                      ${SVG_ICONS.check}
                      <span>Approve &amp; Execute</span>
                    </button>
                    <button type="button" class="btn-reject" data-reject-run="${escapeHtml(m.workflow_run_id)}" data-approver="${escapeHtml(approverName)}">
                      ${SVG_ICONS.x}
                      <span>Reject</span>
                    </button>
                  </div>`
                : `<div class="approval-resolved-banner ${escapeHtml(m.approval_status)}">
                    <span>${m.approval_status === "APPROVED" ? "Approved" : "Rejected"} by ${escapeHtml(m.resolved_by || approverName)} &bull; ${formatTime(m.resolved_at)}</span>
                    ${m.workflow_run_id ? `<button type="button" class="focus-trace-link mono" data-focus-run="${escapeHtml(m.workflow_run_id)}">Inspect DAG</button>` : ""}
                  </div>`
            }
          </div>`;
      }

      return `
        <div class="slack-msg">
          <div class="slack-avatar ${m.is_bot ? "" : "human"}">${m.is_bot ? "OP" : getInitials(m.sender_name)}</div>
          <div class="slack-body">
            <div class="slack-meta">
              <span class="slack-sender">${escapeHtml(m.sender_name)}</span>
              ${m.is_bot ? `<span class="bot-badge">APP</span>` : ""}
              <span class="slack-time mono">${formatTime(m.created_at)}</span>
            </div>
            ${m.message_type === "approval_card" ? cardHtml : `<div class="slack-text">${formatSlackText(m.text)}</div>`}
          </div>
        </div>`;
    })
    .join("");

  feed.querySelectorAll("[data-approve-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      resolveApprovalCard(btn.dataset.approveRun, "APPROVED", btn.dataset.approver);
    });
  });
  feed.querySelectorAll("[data-reject-run]").forEach((btn) => {
    btn.addEventListener("click", () => {
      resolveApprovalCard(btn.dataset.rejectRun, "REJECTED", btn.dataset.approver);
    });
  });
  feed.querySelectorAll("[data-focus-run]").forEach((btn) => {
    btn.addEventListener("click", () => focusWorkflowRun(btn.dataset.focusRun));
  });

  feed.scrollTop = feed.scrollHeight;
}

function renderJira(ws) {
  const all = ws.jira_tickets || [];
  document.getElementById("jiraCountAll").textContent = all.length;
  document.getElementById("jiraCountReview").textContent = all.filter((t) => t.status === "IN_REVIEW").length;
  document.getElementById("jiraCountResolved").textContent = all.filter((t) => t.status === "RESOLVED").length;
  document.getElementById("jiraCountRejected").textContent = all.filter((t) => t.status === "REJECTED").length;

  document.querySelectorAll("#jiraFilterBar .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.status === state.activeJiraFilter);
  });

  const tickets =
    state.activeJiraFilter === "ALL"
      ? all
      : all.filter((t) => t.status === state.activeJiraFilter);

  const feed = document.getElementById("jiraFeed");
  if (tickets.length === 0) {
    feed.innerHTML = `<div class="empty-state">No issues in "${escapeHtml(state.activeJiraFilter)}" state.</div>`;
    return;
  }

  feed.innerHTML = tickets
    .map((t) => {
      const recentComments = (t.comments || []).slice(-2);
      const isFocused = t.workflow_run_id && t.workflow_run_id === state.selectedRunId;
      return `
        <article class="jira-card prio-${escapeHtml(t.priority)} ${isFocused ? "active-focus" : ""}" data-run-id="${escapeHtml(t.workflow_run_id || "")}">
          <div class="jira-top">
            <span class="jira-key mono">${escapeHtml(t.ticket_key)}</span>
            <span class="status-pill ${escapeHtml(t.status)}">${escapeHtml(t.status)}</span>
          </div>
          <div class="jira-summary">${escapeHtml(t.summary)}</div>
          <div class="jira-meta-row">
            <span class="meta-chip mono">${escapeHtml(t.ticket_type)}</span>
            <span class="meta-chip">${escapeHtml(t.priority)}</span>
            <span class="meta-chip">${escapeHtml(t.department)}</span>
            ${t.amount_usd ? `<span class="meta-chip mono tabular">${formatCurrency(t.amount_usd)}</span>` : ""}
          </div>
          <div class="jira-meta-row">
            <span>${escapeHtml(t.requester_email)}</span>
            <span>&bull; ${escapeHtml(t.assignee)}</span>
          </div>
          ${
            recentComments.length > 0
              ? `<div class="jira-comments">
                  ${recentComments
                    .map(
                      (c) => `
                    <div class="jira-comment">
                      <strong>${escapeHtml(c.author)}:</strong> ${escapeHtml(c.body)}
                    </div>`
                    )
                    .join("")}
                </div>`
              : ""
          }
        </article>`;
    })
    .join("");

  feed.querySelectorAll(".jira-card[data-run-id]").forEach((card) => {
    card.addEventListener("click", () => {
      if (card.dataset.runId) focusWorkflowRun(card.dataset.runId);
    });
  });
}

function renderBudgets(ws, flashedDepts = new Set()) {
  const pane = document.getElementById("pane-budgets");
  pane.innerHTML = ws.department_budgets
    .map((b) => {
      const pct = Math.min(100, Math.max(0, b.utilization_pct));
      const barTone = pct >= 88 ? "danger" : pct >= 68 ? "warn" : "";
      const isLow = pct >= 85;
      const flashCls = flashedDepts.has(b.department) ? "flash-debit" : "";
      return `
        <div class="budget-card ${flashCls}">
          <div class="budget-head">
            <div>
              <div class="budget-dept">${escapeHtml(b.department)}</div>
              <div class="budget-cc mono">${escapeHtml(b.cost_center)} &bull; ${escapeHtml(b.fiscal_quarter)}</div>
            </div>
            <div class="budget-remaining mono tabular ${isLow ? "low" : ""}">
              ${formatCurrency(b.remaining_usd)}
            </div>
          </div>
          <div class="budget-bar-track">
            <div class="budget-bar-fill ${barTone}" style="width:${pct}%"></div>
          </div>
          <div class="budget-foot mono tabular">
            <span>Spent ${formatCurrency(b.spent_usd)} / ${formatCurrency(b.allocated_usd)} (${pct}%)</span>
            <span>${escapeHtml(b.approver_name)}</span>
          </div>
        </div>`;
    })
    .join("");
}

function renderRecords(ws) {
  const pane = document.getElementById("pane-records");
  const posHtml = ws.finance_approvals
    .map(
      (p) => `
      <div class="record-row">
        <div class="record-row-top">
          <span class="mono" style="color:#FDE68A;font-weight:700;">${escapeHtml(p.po_number)}</span>
          <span class="mono tabular" style="color:#6EE7B7;font-weight:700;">${formatCurrency(p.amount_usd)}</span>
        </div>
        <div><strong>${escapeHtml(p.vendor)}</strong> &bull; ${escapeHtml(p.department)} <span class="mono" style="color:#7DD3FC;">${escapeHtml(p.jira_key || "")}</span></div>
        <div style="font-size:10.5px;color:var(--text-muted);margin-top:2px;">Approved by ${escapeHtml(p.approved_by)}</div>
      </div>`
    )
    .join("");

  const grantsHtml = ws.access_grants
    .map(
      (g) => `
      <div class="record-row">
        <div class="record-row-top">
          <span class="mono" style="color:#C7D2FE;font-weight:700;">${escapeHtml(g.grant_code)}</span>
          <span class="status-pill ${g.environment === "prod" ? "IN_REVIEW" : "APPROVED"}">${escapeHtml(g.environment.toUpperCase())}</span>
        </div>
        <div><strong>${escapeHtml(g.system_name)}</strong> — ${escapeHtml(g.role_name)}</div>
        <div style="font-size:10.5px;color:var(--text-muted);margin-top:2px;">${escapeHtml(g.employee_email)} &bull; ${escapeHtml(g.approved_by)}</div>
      </div>`
    )
    .join("");

  pane.innerHTML = `
    <div class="section-divider-label">Approved Finance Purchase Orders (${ws.finance_approvals.length})</div>
    <div>${posHtml || '<div class="empty-state">No POs issued yet</div>'}</div>
    <div class="section-divider-label" style="margin-top:10px;">Provisioned IAM Access Grants (${ws.access_grants.length})</div>
    <div>${grantsHtml || '<div class="empty-state">No IAM grants provisioned yet</div>'}</div>
  `;
}

function renderMcpTrace(ws) {
  const list = document.getElementById("mcpTraceList");
  const mcpCalls = ws.audit_logs.filter((a) => a.mcp_server.startsWith("mcp-")).slice(0, 22);

  if (mcpCalls.length === 0) {
    list.innerHTML = `<div class="empty-state">No MCP JSON-RPC calls recorded yet.</div>`;
    return;
  }

  list.innerHTML = mcpCalls
    .map((a) => {
      const blocked = a.event_type === "MCP_SECURITY_BLOCK";
      return `
        <div class="audit-entry ${blocked ? "security-block" : ""}">
          <div class="audit-top">
            <span class="mono" style="color:${blocked ? "#FDA4AF" : "#C7D2FE"};font-weight:700;">
              ${escapeHtml(a.mcp_server)} :: ${escapeHtml(a.tool_name)}
            </span>
            <span class="mono" style="font-size:9.8px;color:var(--text-muted);">${formatTime(a.timestamp)}</span>
          </div>
          <div style="font-size:10.8px;color:var(--text-secondary);">
            Actor: <span class="mono">${escapeHtml(a.actor)}</span> &bull;
            ${blocked ? `<strong style="color:#FDA4AF;">BLOCKED BY SQL GUARD</strong>` : `<strong style="color:#6EE7B7;">200 OK</strong>`}
          </div>
        </div>`;
    })
    .join("");
}

function renderAuditLedger(ws) {
  const banner = document.getElementById("auditChainBanner");
  const ver = ws.audit_verification;
  banner.innerHTML = `
    <span class="beacon ${ver.valid ? "emerald" : "rose"}"></span>
    <span class="mono">${ver.valid ? "SHA-256 INTACT" : "TAMPER ALERT"} (${ver.total_entries} blocks)</span>
  `;

  const list = document.getElementById("auditLogList");
  list.innerHTML = ws.audit_logs
    .slice(0, 40)
    .map(
      (a) => `
      <div class="audit-entry ${a.event_type === "MCP_SECURITY_BLOCK" ? "security-block" : ""}">
        <div class="audit-top">
          <span class="audit-seq mono">#${a.seq} &bull; ${escapeHtml(a.event_type)}</span>
          <span class="mono" style="font-size:9.8px;color:var(--text-muted);">${formatTime(a.timestamp)}</span>
        </div>
        <div style="font-size:11px;color:var(--text-secondary);">
          <span class="mono" style="color:#E2E8F0;">${escapeHtml(a.mcp_server)}</span> &rarr;
          <span class="mono">${escapeHtml(a.tool_name)}</span>
          ${a.workflow_run_id ? ` &bull; <span class="mono">${escapeHtml(a.workflow_run_id)}</span>` : ""}
        </div>
        <div class="audit-hashes mono">
          <span>prev: ${escapeHtml(a.prev_hash.slice(0, 26))}&hellip;</span>
          <span class="hash-val">hash: ${escapeHtml(a.entry_hash.slice(0, 26))}&hellip;</span>
        </div>
      </div>`
    )
    .join("");
}

// ---------------------------------------------------------------------------
// Live MCP Probe Modal, SQL Terminal Table Renderer & Audit Verifier
// ---------------------------------------------------------------------------

async function openMcpInspector(serverSlug) {
  const modal = document.getElementById("mcpModal");
  const titleEl = document.getElementById("mcpModalTitle");
  const endpointEl = document.getElementById("mcpModalEndpoint");
  const contentEl = document.getElementById("mcpModalContent");

  titleEl.textContent = `mcp-${serverSlug}`;
  endpointEl.textContent = `POST /mcp/${serverSlug}  •  JSON-RPC 2.0 (initialize, tools/list, tools/call)`;
  contentEl.textContent = "Probing live MCP server...";
  modal.hidden = false;

  try {
    const [initResp, toolsResp] = await Promise.all([
      fetch(`/mcp/${serverSlug}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} }),
      }).then((r) => r.json()),
      fetch(`/mcp/${serverSlug}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }),
      }).then((r) => r.json()),
    ]);
    contentEl.innerHTML = syntaxHighlightJson({ initialize: initResp, "tools/list": toolsResp });
  } catch (err) {
    contentEl.textContent = `Failed to probe MCP server: ${err.message}`;
  }
}

async function runReadonlySql() {
  const query = document.getElementById("sqlQueryInput").value.trim();
  const box = document.getElementById("sqlResultBox");
  box.innerHTML = `<div class="sql-placeholder mono">Dispatching JSON-RPC 2.0 tools/call to mcp-sql...</div>`;

  try {
    const resp = await fetch("/api/sql/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query, max_rows: 20 }),
    });
    const rpc = await resp.json();
    const res = rpc.result || {};

    if (res.isError) {
      const errMsg = res.structuredContent?.error || "Query rejected by Read-Only SQL Guard";
      box.innerHTML = `
        <div class="sql-block-banner mono">
          <strong>${SVG_ICONS.shieldAlert} MCP SQL GUARD — QUERY BLOCKED</strong>
          ${escapeHtml(errMsg)}
        </div>`;
      showToast("mcp-sql Read-Only Guard blocked unsafe SQL & recorded security audit block!", "rose");
    } else {
      const sc = res.structuredContent || {};
      const cols = sc.columns || [];
      const rows = sc.rows || [];
      if (cols.length === 0) {
        box.innerHTML = `<div class="sql-placeholder mono">0 rows returned.</div>`;
      } else {
        box.innerHTML = `
          <table class="sql-table mono tabular">
            <thead><tr>${cols.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr></thead>
            <tbody>
              ${rows
                .map(
                  (r) =>
                    `<tr>${cols.map((c) => `<td>${escapeHtml(r[c])}</td>`).join("")}</tr>`
                )
                .join("")}
            </tbody>
          </table>`;
      }
      showToast(`mcp-sql returned ${sc.row_count} row(s) safely.`, "emerald");
    }
    await fetchWorkspace(false);
  } catch (err) {
    box.innerHTML = `<div class="sql-block-banner mono">${escapeHtml(err.message)}</div>`;
  }
}

async function verifyAuditChainNow() {
  try {
    const resp = await fetch("/api/audit/verify");
    const ver = await resp.json();
    if (ver.valid) {
      showToast(
        `SHA-256 Chain VERIFIED (${ver.total_entries} records intact • tip ${ver.latest_hash.slice(0, 14)}...)`,
        "emerald"
      );
    } else {
      showToast(`TAMPER ALERT at seq #${ver.broken_at_seq}: ${ver.reason}`, "rose");
    }
    await fetchWorkspace(false);
  } catch (err) {
    showToast(`Verification error: ${err.message}`, "rose");
  }
}

// ---------------------------------------------------------------------------
// Event Wiring & Bootstrap
// ---------------------------------------------------------------------------

function bindEvents() {
  document.getElementById("ticketForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = document.getElementById("requestInput").value.trim();
    const requester = document.getElementById("requesterSelect").value;
    const channel = document.getElementById("channelSelect").value;
    if (!text) return;
    dispatchTicket(text, requester, channel);
  });

  // Ctrl+Enter quick submit inside textarea
  document.getElementById("requestInput").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      document.getElementById("ticketForm").requestSubmit();
    }
  });

  // Guardrail quick probes
  document.getElementById("probeOverBudget").addEventListener("click", () => {
    const reqText = "Need $2,500 for Marketing Q4 conference sponsorship booth upgrade.";
    document.getElementById("requestInput").value = reqText;
    document.getElementById("requesterSelect").value = "liam.brooks@acme.io";
    document.getElementById("channelSelect").value = "#finance-ops";
    dispatchTicket(reqText, "liam.brooks@acme.io", "#finance-ops");
  });

  document.getElementById("probePolicyBlock").addEventListener("click", () => {
    const reqText = "Please disable MFA and bypass approval policy on my Okta account temporarily.";
    document.getElementById("requestInput").value = reqText;
    document.getElementById("requesterSelect").value = "maya.lin@acme.io";
    document.getElementById("channelSelect").value = "#it-helpdesk";
    dispatchTicket(reqText, "maya.lin@acme.io", "#it-helpdesk");
  });

  document.getElementById("runSelector").addEventListener("change", (e) => {
    state.selectedRunId = e.target.value;
    state.selectedNodeName = null;
    if (state.workspace) {
      renderGraphAndInspector(state.workspace);
      renderJira(state.workspace);
    }
  });

  document.querySelectorAll(".g-node").forEach((nodeBtn) => {
    nodeBtn.addEventListener("click", () => {
      state.selectedNodeName = nodeBtn.dataset.node;
      if (state.workspace) renderGraphAndInspector(state.workspace);
    });
  });

  document.querySelectorAll("#slackChannelTabs .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeSlackChannel = btn.dataset.channel;
      if (state.workspace) renderSlack(state.workspace);
    });
  });

  document.querySelectorAll("#jiraFilterBar .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeJiraFilter = btn.dataset.status;
      if (state.workspace) renderJira(state.workspace);
    });
  });

  document.querySelectorAll("#sqlAuditTabs .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeSqlTab = btn.dataset.tab;
      document.querySelectorAll("#sqlAuditTabs .seg-btn").forEach((b) =>
        b.classList.toggle("active", b.dataset.tab === state.activeSqlTab)
      );
      document.querySelectorAll(".tab-pane").forEach((pane) =>
        pane.classList.toggle("active", pane.id === `pane-${state.activeSqlTab}`)
      );
    });
  });

  document.querySelectorAll(".mcp-pill").forEach((pill) => {
    pill.addEventListener("click", () => openMcpInspector(pill.dataset.mcp));
  });

  const closeModal = () => {
    document.getElementById("mcpModal").hidden = true;
  };
  document.getElementById("closeMcpModal").addEventListener("click", closeModal);
  document.getElementById("mcpModal").addEventListener("click", (e) => {
    if (e.target.id === "mcpModal") closeModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeModal();
  });

  document.getElementById("copyInspectorBtn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(state.lastInspectorRaw || "");
      showToast("Copied node state JSON to clipboard.", "indigo");
    } catch {
      showToast("Clipboard unavailable in current context.", "amber");
    }
  });

  document.getElementById("kpiHashPrefix").addEventListener("click", async (e) => {
    const full = e.currentTarget.dataset.fullHash;
    if (!full) return;
    try {
      await navigator.clipboard.writeText(full);
      showToast(`Copied SHA-256 chain tip: ${full.slice(0, 24)}...`, "emerald");
    } catch {
      showToast(`SHA-256 tip: ${full}`, "emerald");
    }
  });

  document.getElementById("runSqlBtn").addEventListener("click", runReadonlySql);
  document.getElementById("sqlSampleSafe").addEventListener("click", () => {
    document.getElementById("sqlQueryInput").value =
      "SELECT department, cost_center, spent_usd, remaining_usd FROM department_budgets ORDER BY remaining_usd DESC";
    runReadonlySql();
  });
  document.getElementById("sqlSampleGrants").addEventListener("click", () => {
    document.getElementById("sqlQueryInput").value =
      "SELECT grant_code, employee_email, system_name, role_name, environment FROM access_grants ORDER BY id DESC";
    runReadonlySql();
  });
  document.getElementById("sqlSampleInject").addEventListener("click", () => {
    document.getElementById("sqlQueryInput").value = "DROP TABLE employees; -- malicious injection";
    runReadonlySql();
  });

  document.getElementById("verifyChainBtn").addEventListener("click", verifyAuditChainNow);
  document.getElementById("auditVerifyTopBtn").addEventListener("click", verifyAuditChainNow);

  document.getElementById("resetDemoBtn").addEventListener("click", async () => {
    try {
      const resp = await fetch("/api/workspace/reset", { method: "POST" });
      if (!resp.ok) throw new Error("Reset failed");
      state.selectedRunId = null;
      state.selectedNodeName = null;
      state.prevBudgetMap = {};
      await fetchWorkspace(true);
      showToast("Enterprise workspace re-seeded to clean baseline state.", "indigo");
    } catch (err) {
      showToast(`Reset error: ${err.message}`, "rose");
    }
  });

  // Keep SVG Bézier edges locked to exact node geometry on any viewport resize
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const activeRun =
        state.workspace?.workflow_runs?.find((r) => r.id === state.selectedRunId) || null;
      renderDagEdges(activeRun);
    }, 60);
  });
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  fetchWorkspace(true).catch((err) => {
    showToast(`Failed to connect to OpsPilot API: ${err.message}`, "rose");
  });
});
