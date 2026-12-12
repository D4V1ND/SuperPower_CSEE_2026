// Case board, case detail, top bar. Every number comes from /api.
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const MAX_ATTEMPTS = 5;
const STATES = ["open", "review", "contacted", "follow_up", "parsed", "escalated", "resolved"];

const ui = { cases: [], selected: null, supplier: null, plantLoaded: false };

export async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || `${r.status} ${r.statusText}`);
  return body;
}

function toast(text, err = false) {
  const t = $("#toast");
  t.textContent = text; t.className = "toast" + (err ? " err" : ""); t.hidden = false;
  clearTimeout(toast.h); toast.h = setTimeout(() => (t.hidden = true), err ? 6000 : 3000);
}

const fmtTime = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
};
const coverClass = (d) => (d == null ? "" : d < 5 ? "bad" : d < 10 ? "warn" : "");
const fmtDays = (d) => (d == null ? "—" : `${d.toFixed(1)}d`);
const label = (s) => s.replaceAll("_", " ");

// ---- board ---------------------------------------------------------------
async function loadCases() {
  const all = await api("/api/cases");
  ui.cases = all;
  const counts = Object.fromEntries(STATES.map((s) => [s, 0]));
  all.forEach((c) => counts[c.state]++);
  $("#counts").innerHTML = STATES.filter((s) => counts[s]).map((s) => `<span>${label(s)}<b>${counts[s]}</b></span>`).join("")
    || `<span>no cases</span>`;
  renderBoard();
}

function renderBoard() {
  const st = $("#state-filter").value;
  let rows = ui.cases.filter((c) => (st ? c.state === st : c.state !== "resolved"));
  if (ui.supplier) rows = rows.filter((c) => c.supplier_id === ui.supplier.id);
  const f = $("#filter");
  f.hidden = !ui.supplier;
  if (ui.supplier) f.textContent = `${ui.supplier.name}  ×`;
  if (!rows.length) {
    $("#cases").innerHTML = `<div class="empty">${ui.cases.length ? "No cases match this filter." : "No cases yet. Press Sync to load Acme data and detect cases."}</div>`;
    return;
  }
  $("#cases").innerHTML = rows.map((c) => `
    <div class="case ${c.case_id === ui.selected ? "sel" : ""}" data-id="${esc(c.case_id)}">
      <span class="chip ${esc(c.reason)}">${esc(label(c.reason))}</span>
      <div class="who">
        <div>${esc(c.supplier_name)}${c.pending_draft ? ' <span class="draft-dot" title="draft awaiting approval">●</span>' : ""}</div>
        <div class="sub">${esc(c.material_description || c.material_id)} · PO ${esc(c.po_number)}/${esc(c.po_line)}</div>
      </div>
      <span class="pill ${coverClass(c.days_of_cover)}" title="days of cover">${fmtDays(c.days_of_cover)}</span>
      <span class="num" title="attempts">${c.attempts}/${MAX_ATTEMPTS}</span>
      <span class="num" title="next action">${fmtTime(c.next_action_at)}</span>
      <span class="state ${esc(c.state)}">${esc(label(c.state))}</span>
    </div>`).join("");
}

$("#cases").addEventListener("click", (e) => {
  const row = e.target.closest(".case");
  if (row) openCase(row.dataset.id);
});
$("#state-filter").addEventListener("change", renderBoard);
$("#filter").addEventListener("click", () => { ui.supplier = null; renderBoard(); });

export function filterSupplier(id, name) {
  ui.supplier = { id, name };
  $("#state-filter").value = "";
  renderBoard();
}

// ---- detail --------------------------------------------------------------
const docLink = (src) => String(src).split(/,\s*/).map(docLink1).join("<br>");
const docLink1 = (src) => src.startsWith("email:")
  ? `<a class="src" href="#" data-msg="${esc(src.slice(6))}">${esc(src)}</a>`
  : `<a class="src" href="/api/doc?path=${encodeURIComponent(src)}" target="_blank">${esc(src)}</a>`;

function fact(l, v) { return `<div class="fact"><div class="l">${esc(l)}</div><div class="v">${v}</div></div>`; }

async function openCase(id) {
  ui.selected = id;
  showTab("detail");
  renderBoard();
  let d;
  try { d = await api(`/api/cases/${encodeURIComponent(id)}`); } catch (e) { return toast(e.message, true); }
  if (ui.selected !== id) return;
  const { case: c, order_line: ol, supplier: s, stock_cover: sc, messages, events, pending_draft: draft } = d;
  const parsedFacts = messages.filter((m) => m.parsed).flatMap((m) =>
    Object.entries(m.parsed).filter(([, v]) => v != null).map(([k, v]) => ({ field: k, value: v, source_doc: `email:${m.message_id}`, observed_at: m.sent_at })));

  $("#detail").innerHTML = `<div class="detail">
    <h2>${esc(s?.name || c.supplier_id)} · ${esc(d.material_description || c.material_id)}</h2>
    <div class="meta">
      <span class="chip ${esc(c.reason)}">${esc(label(c.reason))}</span>
      <span class="state ${esc(c.state)}">${esc(label(c.state))}</span>
      <span>PO ${esc(c.po_number)}/${esc(c.po_line)}</span>
      <span>priority ${c.priority.toFixed(2)}</span>
      <span>attempt ${c.attempts}/${MAX_ATTEMPTS}</span>
      <span>next ${fmtTime(c.next_action_at)}</span>
      ${c.owner_email ? `<span>owner ${esc(c.owner_email)}</span>` : ""}
    </div>
    <div class="controls">
      <button class="btn primary" data-act="run">Run agent on this case</button>
      <button class="btn" data-act="takeover">Take over</button>
      <button class="btn danger" data-act="close">Close</button>
    </div>
    ${c.summary ? `<div class="summary">${esc(c.summary)}</div>` : ""}

    <h3>Order</h3>
    <div class="facts">
      ${ol ? [
        fact("Quantity", esc(ol.quantity)), fact("Unit price", ol.unit_price != null ? `${esc(ol.unit_price)} ${esc(ol.currency || "")}` : "—"),
        fact("Requested", esc(ol.requested_date || "—")), fact("Promised", esc(ol.promised_date || "—")),
        fact("Status", esc(ol.status)), fact("Buyer", esc(ol.buyer || "—")),
      ].join("") : fact("Order line", "not in store")}
      ${sc ? [
        fact("Days of cover", `<span class="pill ${coverClass(sc.days_of_cover)}">${fmtDays(sc.days_of_cover)}</span>`),
        fact("Usable stock", esc(sc.usable_qty)), fact("Daily need", esc(sc.daily_need)),
      ].join("") : ""}
      ${s ? [fact("Contact", `${esc(s.contact_name)}<br><span class="muted">${esc(s.contact_email)}</span>`),
             fact("Language", `<span class="lang">${esc(s.language)}</span>`)].join("") : ""}
    </div>

    ${draft ? `<h3>Draft awaiting approval</h3>
      <div class="msg draft">
        <div class="row"><input id="d-subj" value="${esc(draft.subject)}"></div>
        <div class="row"><textarea id="d-body">${esc(draft.body)}</textarea></div>
        <div class="row"><span class="muted" style="flex:1">to ${esc(draft.to)}</span>
          <button class="btn" data-act="edit">Save edit</button>
          <button class="btn primary" data-act="approve">Approve and send</button></div>
      </div>` : ""}

    <h3>Thread <span class="muted">${messages.length}</span></h3>
    ${messages.length ? messages.map((m) => `
      <div class="msg ${esc(m.direction)}" id="msg-${esc(m.message_id)}">
        <div class="msg-head"><span>${m.direction === "out" ? "→" : "←"}</span>
          <span class="subj">${esc(m.subject)}</span>
          ${m.language ? `<span class="lang">${esc(m.language)}</span>` : ""}
          <span>${esc(m.direction === "out" ? m.to : m.sender || "")}</span><span>${fmtTime(m.sent_at)}</span></div>
        <div class="msg-body">${esc(m.body)}</div>
        ${m.parsed ? `<div class="parsed">${Object.entries(m.parsed).filter(([, v]) => v != null)
          .map(([k, v]) => `<span>${esc(k)} <b>${esc(v)}</b></span>`).join("") || "nothing parsed"}</div>` : ""}
      </div>`).join("") : `<div class="empty" style="padding:16px">No emails yet.</div>`}

    <h3>Evidence <span class="muted">${c.evidence.length + parsedFacts.length}</span></h3>
    ${c.evidence.length + parsedFacts.length ? `<table><tr><th>Field</th><th>Value</th><th>Source</th><th>Observed</th></tr>
      ${[...parsedFacts, ...c.evidence].map((e) => `<tr><td>${esc(e.field)}</td><td>${esc(e.value)}</td>
        <td>${docLink(e.source_doc)}</td><td class="num">${fmtTime(e.observed_at)}</td></tr>`).join("")}</table>`
      : `<div class="empty" style="padding:16px">No evidence recorded.</div>`}

    <h3>Agent trace <span class="muted">${events.length}</span></h3>
    ${events.length ? `<table class="trace">${events.map((e) => {
      const { ts, case_id, kind, ...rest } = e;
      return `<tr><td>${fmtTime(ts)}</td><td class="k">${esc(kind)}</td><td class="d">${esc(JSON.stringify(rest))}</td></tr>`;
    }).join("")}</table>` : `<div class="empty" style="padding:16px">The agent has not worked on this case yet.</div>`}
  </div>`;
}

$("#detail").addEventListener("click", async (e) => {
  const m = e.target.closest("[data-msg]");
  if (m) {
    e.preventDefault();
    const el = document.getElementById("msg-" + m.dataset.msg);
    el?.scrollIntoView({ behavior: "smooth", block: "center" });
    el?.classList.add("flash"); setTimeout(() => el?.classList.remove("flash"), 1200);
    return;
  }
  const b = e.target.closest("[data-act]");
  if (!b) return;
  const id = encodeURIComponent(ui.selected);
  const act = b.dataset.act;
  const body = act === "edit" ? JSON.stringify({ subject: $("#d-subj").value, body: $("#d-body").value }) : "{}";
  await busy(b, async () => {
    await api(`/api/cases/${id}/${act}`, { method: "POST", body });
    toast({ run: "Agent run finished", takeover: "You own this case now", close: "Case closed", edit: "Draft saved", approve: "Draft sent" }[act]);
  });
  await refresh();
  openCase(ui.selected);
});

async function busy(btn, fn) {
  btn.disabled = true;
  const t = btn.textContent;
  if (btn.dataset.act === "run" || btn.id === "run") btn.textContent = "Running…";
  try { await fn(); } catch (e) { toast(e.message, true); } finally { btn.disabled = false; btn.textContent = t; }
}

// ---- top bar -------------------------------------------------------------
async function loadEvents() {
  const ev = await api("/api/events?limit=12");
  $("#ticker").innerHTML = ev.length ? ev.map((e) =>
    `<span>${fmtTime(e.ts)} <span class="k">${esc(e.kind)}</span> ${esc(e.case_id || "")}</span>`).join("")
    : `<span>No agent activity yet.</span>`;
}

$("#sync").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/sync", { method: "POST" });
  toast(`Synced: ${Object.values(r.loaded || {}).reduce((a, b) => a + b, 0)} records changed, ${r.cases} cases`);
  await refresh();
}));
$("#run").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/run", { method: "POST" });
  toast(`Cycle done: ${JSON.stringify(r).slice(0, 160)}`);
  await refresh();
}));

// ---- tabs ----------------------------------------------------------------
function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  $("#detail").hidden = name !== "detail";
  $("#plant").hidden = name !== "plant";
  document.querySelector("main").classList.toggle("plant-mode", name === "plant");
  if (name === "plant") import("./plant.js").then((m) => m.show()).then(() => (ui.plantLoaded = true))
    .catch((e) => toast(`Plant view: ${e.message}`, true));
}
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

async function refresh() {
  await Promise.all([loadCases(), loadEvents()]).catch((e) => toast(e.message, true));
  if (ui.plantLoaded) import("./plant.js").then((m) => m.show());
}

$("#detail").innerHTML = `<div class="empty">Select a case to see its thread, evidence and agent trace.</div>`;
refresh();
setInterval(() => loadEvents().catch(() => {}), 8000);
