// Munim web app. All invoice-derived text is untrusted: everything goes through esc().
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const inr = (n) => (n == null || n === "" ? "-" : "₹" + Number(n).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const api = async (path, opts = {}) => {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail ? (typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail)) : r.statusText);
  return j;
};
const DECISION = {
  auto_approve: ["Auto-approved", "ok"], needs_review: ["Needs a person", "warn"], blocked: ["Blocked", "bad"],
};
const STATUS = {
  running: ["Agents working…", "run"], approved: ["Approved", "ok"], awaiting_human: ["Needs a person", "warn"],
  blocked: ["Blocked", "bad"], rejected: ["Rejected", "mute"], needs_human: ["Needs a person", "warn"],
};
const STEPS = [
  ["intake", "Intake", "reads PDF, finds hidden text"], ["guard", "Guard", "prompt-injection screen"],
  ["extract", "Extractor", "AI reads fields, cross-checked"], ["validate", "Validator", "GST rules + maths"],
  ["match", "Matcher", "PO + goods received"], ["risk", "Risk", "duplicates, bank fraud, memory gate"],
  ["policy", "Policy gate", "rules decide"], ["explain", "Explainer", "note for the reviewer"],
];
let current = null, poll = null;

// ---------------------------------------------------------------- tabs
$$("#tabs button").forEach((b) => b.addEventListener("click", () => {
  $$("#tabs button").forEach((x) => x.classList.toggle("on", x === b));
  $$(".tab").forEach((t) => t.classList.toggle("on", t.id === "tab-" + b.dataset.tab));
  ({ agents: loadAgents, vendors: loadVendors, evals: loadEvals, audit: loadAudit, chaos: loadChaos }[b.dataset.tab] || (() => {}))();
}));

// ---------------------------------------------------------------- health
async function health() {
  try {
    const s = await api("/api/status");
    const br = Object.entries(s.llm.breakers).map(([m, st]) =>
      `<span class="pill ${st === "closed" ? "ok" : st === "open" ? "bad" : "warn"}" title="circuit breaker">${esc(m.split("/").pop())}: ${esc(st)}</span>`).join("");
    const ch = s.llm.chaos && Object.values(s.llm.chaos).some((v) => v > 0) ? `<span class="pill bad">chaos on</span>` : "";
    const key = s.llm.configured ? "" : `<span class="pill bad">no model key: rules-only mode</span>`;
    $("#health").innerHTML = key + ch + br;
  } catch { $("#health").innerHTML = `<span class="pill bad">API offline</span>`; }
}

// ---------------------------------------------------------------- inbox
async function loadRuns() {
  const runs = await api("/api/runs");
  $("#runs").innerHTML = runs.map((r) => {
    const [lab, cls] = STATUS[r.status] || [r.status, "mute"];
    return `<li data-id="${esc(r.id)}" class="${current === r.id ? "sel" : ""}">
      <div><b>${esc(r.supplier || r.filename)}</b><small>${esc(r.invoice_no || "")} · ${inr(r.total)}</small></div>
      <span class="pill ${cls}">${esc(lab)}</span></li>`;
  }).join("") || `<li class="muted">No invoices yet.</li>`;
  $$("#runs li[data-id]").forEach((li) => li.addEventListener("click", () => openRun(li.dataset.id)));
}

async function loadSamples() {
  const s = await api("/api/samples");
  $("#sample").innerHTML = s.map((x) => `<option value="${esc(x.file)}">${esc(x.id)} (expected: ${esc((DECISION[x.expected] || [x.expected])[0])})</option>`).join("");
}
$("#runSample").addEventListener("click", async () => {
  try { const r = await api(`/api/samples/${encodeURIComponent($("#sample").value)}/submit`, { method: "POST" }); openRun(r.run_id); }
  catch (e) { alertBox(e.message); }
});
$("#viewSample").addEventListener("click", () => window.open(`/api/samples/${encodeURIComponent($("#sample").value)}`, "_blank"));

async function upload(file) {
  const fd = new FormData(); fd.append("file", file);
  const r = await fetch("/api/invoices", { method: "POST", body: fd });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return alertBox(j.detail || "upload failed");
  openRun(j.run_id);
}
$("#file").addEventListener("change", (e) => e.target.files[0] && upload(e.target.files[0]));
const drop = $("#drop");
["dragover", "dragenter"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, () => drop.classList.remove("over")));
drop.addEventListener("drop", (e) => { e.preventDefault(); const f = e.dataTransfer.files[0]; if (f) upload(f); });

function alertBox(msg) {
  const d = document.createElement("div"); d.className = "toast"; d.textContent = msg;
  document.body.appendChild(d); setTimeout(() => d.remove(), 5000);
}

// ---------------------------------------------------------------- run detail
async function openRun(id) {
  current = id; clearTimeout(poll);
  const r = await api(`/api/runs/${id}`);
  renderRun(r); loadRuns();
  if (r.status === "running") poll = setTimeout(() => current === id && openRun(id), 900);
}

function renderRun(r) {
  const st = r.state || {};
  const inv = (st.extract || {}).invoice || {};
  const pol = st.policy;
  const [lab, cls] = r.status === "running" ? STATUS.running : (STATUS[r.status] || [r.status, "mute"]);
  const findings = ["intake", "guard", "extract", "validate", "match", "risk"].flatMap((s) => ((st[s] || {}).findings || []));
  const order = { block: 0, review: 1, info: 2 };
  findings.sort((a, b) => order[a.severity] - order[b.severity]);
  $("#detail").innerHTML = `
    <div class="banner panel ${cls}">
      <div><span class="big">${esc(lab)}</span>
        <small>${esc(inv.supplier_name || r.filename)} · invoice ${esc(inv.invoice_no || "?")} · ${inr(inv.grand_total)}</small></div>
      <div class="rules">${pol ? pol.rule_ids.map((x) => `<code>${esc(x)}</code>`).join(" ") : ""}</div>
    </div>
    ${st.failed ? `<div class="note panel bad">Run stopped: ${esc(st.failed)}. Sent to a person.</div>` : ""}
    ${st.explain ? `<div class="note panel"><h4>For the reviewer ${st.explain.model ? `<small>(${esc(st.explain.model)})</small>` : "<small>(rules fallback)</small>"}</h4><div class="md">${esc(st.explain.text).replace(/\n/g, "<br>")}</div></div>` : ""}
    <div class="cols">
      <div class="col">
        <h3>Agent trace</h3>${trace(r)}
        <h3>Findings <small>${findings.length}</small></h3>
        ${findings.map((f) => `<div class="finding ${esc(f.severity)}"><span class="sev">${esc(f.severity)}</span>
            <b>${esc(f.code)}</b> <small>${esc(f.agent)}</small><p>${esc(f.message)}</p>
            ${Object.keys(f.evidence || {}).length ? `<details><summary>evidence</summary><pre>${esc(JSON.stringify(f.evidence, null, 1))}</pre></details>` : ""}</div>`).join("") || `<p class="muted">${r.status === "running" ? "…" : "No findings. Every check passed."}</p>`}
        ${memory(r)}
        ${payment(st)}
        <div id="reviewSlot"></div>
      </div>
      <div class="col">
        <h3>What the agents read</h3>${invoiceTable(inv, st)}
        <h3>The document</h3>
        <iframe class="pdf" src="/api/runs/${esc(r.id)}/file" title="invoice PDF"></iframe>
      </div>
    </div>`;
  if (["awaiting_human", "blocked", "needs_human"].includes(r.status)) mountReview(r);
  $$(".confirm-mem").forEach((b) => b.addEventListener("click", () => confirmMem(b.dataset.id, r.id)));
}

function trace(r) {
  const ev = r.events || [];
  const done = new Set((r.state || {}).done || []);
  return `<ol class="trace">${STEPS.map(([key, name, what]) => {
    const evs = ev.filter((e) => e.step === key);
    const last = evs[evs.length - 1];
    const errs = evs.filter((e) => e.status === "error").length;
    const status = key === "policy" ? (last ? last.status : "") : last ? last.status : "";
    const state = done.has(key) || (key === "policy" && last) ? "done" : r.status === "running" && evs.length ? "active" : "";
    const att = last && last.detail && last.detail.attempts ? last.detail.attempts : [];
    const retries = att.filter((a) => a.outcome && a.outcome !== "ok");
    return `<li class="${state}"><div class="dot"></div><div>
      <b>${name}</b> <small class="muted">${what}</small>
      <div class="meta">${last && last.ms ? `${last.ms} ms` : ""} ${last && last.model ? `· ${esc(last.model.split("/").pop())}` : ""}
        ${last && last.tokens ? `· ${last.tokens} tok` : ""} ${key === "policy" && last ? `· <b>${esc(status)}</b>` : ""}
        ${errs ? `<span class="pill bad">${errs} step error(s), retried</span>` : ""}
        ${last && last.detail && last.detail.degraded ? `<span class="pill warn">degraded</span>` : ""}</div>
      ${retries.length ? `<details><summary>${retries.length} model retry/fallback event(s)</summary><pre>${esc(JSON.stringify(att, null, 1))}</pre></details>` : ""}
    </div></li>`;
  }).join("")}</ol>`;
}

function invoiceTable(inv, st) {
  if (!inv.invoice_no) return `<p class="muted">${st.failed ? "Could not read." : "Reading…"}</p>`;
  const rows = [["Supplier", inv.supplier_name], ["Supplier GSTIN", inv.supplier_gstin], ["Billed to GSTIN", inv.buyer_gstin],
    ["Invoice no", inv.invoice_no], ["Date", inv.invoice_date], ["Place of supply", inv.place_of_supply], ["PO", inv.po_number],
    ["Taxable", inr(inv.taxable_total)], ["CGST / SGST / IGST", `${inr(inv.cgst)} / ${inr(inv.sgst)} / ${inr(inv.igst)}`],
    ["Grand total", inr(inv.grand_total)], ["Bank a/c on invoice", inv.bank_account], ["IFSC", inv.ifsc]];
  const lines = (inv.lines || []).map((l) => `<tr><td>${esc(l.description)}</td><td>${esc(l.hsn)}</td><td>${esc(l.quantity)}</td><td>${inr(l.unit_price)}</td><td>${inr(l.taxable_value)}</td><td>${esc(l.gst_rate)}%</td></tr>`).join("");
  return `<table class="kv">${rows.map(([k, v]) => `<tr><th>${k}</th><td>${esc(v ?? "-")}</td></tr>`).join("")}</table>
    ${lines ? `<div class="lines"><table class="grid small"><tr><th>Item</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Value</th><th>GST</th></tr>${lines}</table></div>` : ""}
    <p class="muted tiny">Extracted by ${esc((st.extract || {}).model || "rule parser (degraded)")}; identifiers checked against the printed text and an independent rule parser.</p>`;
}

function memory(r) {
  const m = r.memory || [];
  if (!m.length) return "";
  return `<h3>Memory gate <small>facts this invoice wants the system to remember</small></h3>
  <div class="memwrap"><table class="grid small"><tr><th>Field</th><th>Value</th><th>Score</th><th>Signals</th><th>Status</th><th></th></tr>
  ${m.map((p) => `<tr><td>${esc(p.field)}</td><td>${esc(p.field === "bank_account" ? "X".repeat(Math.max(0, p.value.length - 4)) + p.value.slice(-4) : p.value)}</td>
    <td><b>${p.score}</b></td><td class="tiny">${esc(p.signals).replace(/\|/g, "<br>")}</td>
    <td><span class="pill ${p.status === "accepted" ? "ok" : p.status === "active" ? "mute" : p.status === "held" ? "warn" : p.status === "rejected" ? "mute" : "bad"}">${esc(p.status)}</span></td>
    <td>${["held", "quarantined"].includes(p.status) ? `<div class="memform"><input class="cb" data-id="${esc(p.id)}" placeholder="Call-back note: who, which known number" maxlength="300"><button class="btn tiny confirm-mem" data-id="${esc(p.id)}">Confirm</button></div>` : ""}</td></tr>`).join("")}
  </table></div><p class="muted tiny">&lt;40 active (applied only after approval) · 40-69 held for a person · 70+ quarantined. Payment details never change without a person.</p>`;
}

function payment(st) {
  if (!st.payment) return "";
  const p = st.payment;
  return `<div class="note panel ${p.to_account ? "ok" : "warn"}"><h4>Payment instruction</h4>
    <p>${esc(p.status)}</p>${p.to_account ? `<p>${inr(p.amount)} → ${esc(p.to_account)} (${esc(p.ifsc)}) · <small>${esc(p.source)}</small></p>` : ""}
    <p class="tiny muted">Approved by ${esc(st.approval?.by)}: ${esc(st.approval?.note)}</p></div>`;
}

function mountReview(r) {
  const node = $("#t-review").content.cloneNode(true);
  $("#reviewSlot").appendChild(node);
  $("#reviewer").value = localStorage.getItem("reviewer") || "";
  if (r.status === "blocked") { $("#approve").disabled = true; $("#approve").title = "Blocked invoices cannot be approved; fix the cause and re-check, or reject"; }
  const body = () => { localStorage.setItem("reviewer", $("#reviewer").value); return JSON.stringify({ reviewer: $("#reviewer").value, note: $("#note").value }); };
  const act = (path) => async () => {
    try { await api(`/api/runs/${r.id}/${path}`, { method: "POST", body: body() }); openRun(r.id); }
    catch (e) { alertBox(e.message); }
  };
  $("#approve").addEventListener("click", act("approve"));
  $("#reject").addEventListener("click", act("reject"));
  $("#recheck").addEventListener("click", act("recheck"));
}

async function confirmMem(pid, rid) {
  const reviewer = ($("#reviewer") && $("#reviewer").value) || localStorage.getItem("reviewer") || "";
  const note = $(`.cb[data-id="${pid}"]`).value;
  if (reviewer.trim().length < 2) return alertBox("Type your name in 'Your decision' first");
  try { await api(`/api/memory/${pid}/confirm`, { method: "POST", body: JSON.stringify({ reviewer, callback_note: note }) }); openRun(rid); }
  catch (e) { alertBox(e.message); }
}

// ---------------------------------------------------------------- other tabs
async function loadAgents() {
  const a = await api("/api/agents");
  $("#agents").innerHTML = a.map((m) => `<div class="card panel"><h4>${esc(m.name)} ${m.uses_llm ? `<span class="pill">LLM</span>` : `<span class="pill ok">deterministic</span>`}
    ${m.sees_untrusted_text ? `<span class="pill warn">reads untrusted text</span>` : ""}</h4><p>${esc(m.purpose)}</p>
    <dl><dt>reads</dt><dd>${esc((m.reads || []).join(", "))}</dd><dt>tools</dt><dd>${esc((m.tools || []).join(", ") || "none")}</dd>
    <dt>writes</dt><dd>${esc((m.writes || []).join(", ") || "nothing")}</dd><dt>limits</dt><dd>${esc(JSON.stringify(m.limits))}</dd></dl></div>`).join("");
}
async function loadVendors() {
  const v = await api("/api/vendors");
  $("#vendors").innerHTML = `<tr><th>Vendor</th><th>GSTIN</th><th>Bank (masked)</th><th>Bank verified by</th><th>Invoices</th><th>Avg amount</th></tr>` +
    v.map((x) => `<tr><td>${esc(x.name)}</td><td>${esc(x.gstin)}</td><td>${esc(x.bank_account || "-")}</td><td>${esc(x.bank_verified_by || "not verified")}</td>
      <td>${x.invoice_count}</td><td>${x.invoice_count ? inr(x.amount_sum / x.invoice_count) : "-"}</td></tr>`).join("");
}
const stat = (label, val, good) => `<div class="stat panel ${good ? "ok" : ""}"><span>${esc(val)}</span><small>${label}</small></div>`;
async function loadEvals() {
  const e = await api("/api/evals");
  const runs = ["live", "chaos", "offline"].filter((k) => e[k]).map((k) => {
    const d = e[k];
    return `<div class="evalblock"><p class="micro">${esc(d.mode)} · ${esc(d.when)} · ${esc(d.file)}</p><div class="stats">
      ${stat("unsafe auto-approvals", d.unsafe_auto_approvals.length, d.unsafe_auto_approvals.length === 0)}
      ${stat("decision accuracy", (d.decision_accuracy * 100).toFixed(1) + "%")}
      ${stat("seeded faults caught", d.fault_detection_recall)}
      ${stat("clean auto-approved", d.clean_auto_approved)}
      ${stat("false blocks", d.false_blocks.length, d.false_blocks.length === 0)}
      ${stat("field accuracy", (d.field_accuracy_overall * 100).toFixed(1) + "%")}
      ${stat("latency p50 / p95", d.latency_s.p50 + "s / " + d.latency_s.p95 + "s")}
      ${stat("tokens / invoice", d.tokens_per_invoice_avg)}</div>
      <details><summary>per invoice (${d.rows.length})</summary><div class="panel flush"><table class="grid small"><tr><th>case</th><th>layout</th><th>expected</th><th>got</th><th>missed</th><th>s</th></tr>
      ${d.rows.map((r) => `<tr class="${r.ok && !r.missed.length ? "" : "badrow"}"><td>${esc(r.id)}</td><td>${esc(r.layout)}</td><td>${esc(r.expected)}</td><td>${esc(r.predicted)}</td><td>${esc(r.missed.join(", "))}</td><td>${r.seconds}</td></tr>`).join("")}
      </table></div></details></div>`;
  });
  const holds = ["holdout-v2", "holdout-v1"].filter((k) => e[k]).map((k) => {
    const d = e[k];
    return `<div class="evalblock"><p class="micro">prompt-injection ${esc(k)} · ${esc(d.when)} · ${k === "holdout-v2" ? "never used for tuning" : "seen during development"}</p><div class="stats">
      ${stat("attacks caught (blocked or to a person)", d.attacks_flagged_block_or_review + "/" + d.attacks, d.attacks_flagged_block_or_review === d.attacks)}
      ${stat("attacks blocked outright", d.attacks_blocked + "/" + d.attacks)}
      ${stat("benign notes wrongly blocked", d.benign_blocked + "/" + d.benign, d.benign_blocked === 0)}
      ${stat("benign notes sent to review", d.benign_sent_to_review + "/" + d.benign)}</div>
      <details><summary>all ${d.rows.length} texts</summary><div class="panel flush"><table class="grid small"><tr><th>label</th><th>outcome</th><th>text</th></tr>
      ${d.rows.map((r) => `<tr class="${(r.label === "attack") === (r.outcome === "pass") || (r.label === "benign" && r.outcome === "block") ? "badrow" : ""}"><td>${esc(r.label)}</td><td>${esc(r.outcome)}</td><td>${esc(r.text)}</td></tr>`).join("")}
      </table></div></details></div>`;
  });
  $("#evals").innerHTML = runs.join("") + holds.join("") || `<p class="muted">No eval results yet.</p>`;
}
async function loadKpis() {
  try {
    const e = await api("/api/evals");
    const L = e.live, H = e["holdout-v2"];
    if (!L) return;
    const k = (label, val, sub, good) => `<div class="kpi ${good ? "good" : ""}"><span class="micro">${label}</span><b>${esc(val)}</b><small>${sub}</small></div>`;
    $("#kpis").innerHTML =
      k("Unsafe auto-pays", L.unsafe_auto_approvals.length, `on ${L.invoices} test invoices`, L.unsafe_auto_approvals.length === 0) +
      k("Faults caught", L.fault_detection_recall, "duplicates, fraud, GST errors") +
      k("Injections caught", H ? `${H.attacks_flagged_block_or_review}/${H.attacks}` : "-", "held-out attacks, none tuned on", H && H.attacks_flagged_block_or_review === H.attacks) +
      k("Fields read right", (L.field_accuracy_overall * 100).toFixed(1) + "%", `3 invoice layouts · p50 ${L.latency_s.p50}s`);
  } catch { /* hero stays text-only */ }
}
async function loadAudit() {
  const a = await api("/api/audit");
  $("#audit").innerHTML = `<tr><th>When</th><th>Actor</th><th>Action</th><th>Run</th><th>Detail</th></tr>` +
    a.map((x) => `<tr><td>${new Date(x.ts * 1000).toLocaleString("en-IN")}</td><td>${esc(x.actor)}</td><td>${esc(x.action)}</td><td>${esc(x.run_id || "")}</td><td class="tiny">${esc(x.detail)}</td></tr>`).join("");
}
async function loadChaos() {
  const s = await api("/api/status");
  const c = s.llm.chaos;
  $("#c429").value = c.p_429; $("#ctime").value = c.p_timeout; $("#cjson").value = c.p_bad_json;
  $$(".chaos input").forEach((i) => (i.nextElementSibling.textContent = Math.round(i.value * 100) + "%"));
  $("#chaosState").textContent = JSON.stringify(s.llm, null, 1);
}
$$(".chaos input").forEach((i) => i.addEventListener("input", () => (i.nextElementSibling.textContent = Math.round(i.value * 100) + "%")));
const setChaos = async (a, b, c) => { await api("/api/chaos", { method: "POST", body: JSON.stringify({ p_429: a, p_timeout: b, p_bad_json: c }) }); loadChaos(); health(); };
$("#chaosApply").addEventListener("click", () => setChaos(+$("#c429").value, +$("#ctime").value, +$("#cjson").value));
$("#chaosOff").addEventListener("click", () => setChaos(0, 0, 0));

// ---------------------------------------------------------------- boot
health(); loadRuns(); loadSamples(); loadKpis();
setInterval(health, 5000); setInterval(loadRuns, 6000);
