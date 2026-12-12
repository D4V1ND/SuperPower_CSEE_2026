// Case board, case detail, top bar. Every number on screen comes from /api.
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const MAX_ATTEMPTS = 5;

const REASON = { missing_confirmation: "No confirmation", date_slip: "Date slip", no_shipment: "No Shipment",
  past_due: "Past due", doc_mismatch: "Confirmation differs" };
const STATE = { open: "Open", review: "In review", contacted: "Chased", follow_up: "Follow-up", parsed: "Reply read",
  escalated: "Escalated", resolved: "Resolved" };
const VIEWS = {
  drafts: { title: "Drafts to approve", short: "Drafts", test: (c) => c.pending_draft },
  escalated: { title: "Escalated to a person", short: "Escalated", test: (c) => c.state === "escalated" },
  critical: { title: "Cover under 5 days", short: "Under 5 d", test: (c) => c.state !== "resolved" && c.days_of_cover != null && c.days_of_cover < 5 },
  active: { title: "Active cases", short: "Active", test: (c) => c.state !== "resolved" },
  resolved: { title: "Resolved", short: "Resolved", test: (c) => c.state === "resolved" },
};

const ui = { cases: null, error: null, view: "active", selected: null, cursor: null, supplier: null, today: null,
  plantLoaded: false, justSent: false, editing: false };

export async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || `${r.status} ${r.statusText}`);
  return body;
}

function toast(text, err = false) {
  const t = $("#toast");
  t.textContent = text; t.className = "toast" + (err ? " err" : ""); t.hidden = false;
  clearTimeout(toast.h); toast.h = setTimeout(() => (t.hidden = true), err ? 6000 : 3200);
}

const fmtDate = (iso) => iso ? new Date(iso.length === 10 ? iso + "T12:00:00" : iso)
  .toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "–";
const fmtTime = (iso) => iso ? new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "–";
const ago = (iso) => {
  const s = (Date.now() - new Date(iso)) / 1000;
  return s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)}m ago` : s < 86400 ? `${Math.round(s / 3600)}h ago` : fmtDate(iso);
};
const num = (v) => v == null ? "–" : Number(v).toLocaleString("en-GB", { maximumFractionDigits: 2 });
const label = (s) => String(s).replaceAll("_", " ");
const sentence = (s) => label(s).replace(/^./, (c) => c.toUpperCase());
export const coverRisk = (d) => (d == null ? "none" : d < 5 ? "high" : d < 10 ? "medium" : "low");
const coverPill = (c) => {
  if (c.run_out_day) return `<span class="pill ${c.line_stopper ? "high" : coverRisk(c.days_of_cover)}" title="Run-out Day">${fmtDate(c.run_out_day)}</span>`;
  return c.days_of_cover == null ? `<span class="pill none" title="The Production Plan needs none of this Part">–</span>`
    : `<span class="pill ${coverRisk(c.days_of_cover)}" title="Days of cover at today's Stock">${c.days_of_cover.toFixed(1)} d</span>`;
};
const tries = (n) => `<span class="tries" title="${n} of ${MAX_ATTEMPTS} attempts">${Array.from({ length: MAX_ATTEMPTS },
  (_, i) => `<i class="${i < n ? "on" : ""}"></i>`).join("")}<b>${n}/${MAX_ATTEMPTS}</b></span>`;
const stateTag = (s) => `<span class="state ${esc(s)}">${esc(STATE[s] || label(s))}</span>`;
const reasonChip = (r) => `<span class="chip">${esc(REASON[r] || label(r))}</span>`;

function nextAction(c) {
  if (c.pending_draft) return `<span class="next accent">Approve draft</span>`;
  if (c.state === "escalated") return `<span class="next">With ${esc((c.owner_email || "a buyer").split("@")[0].replace(/\.acme$/, ""))}</span>`;
  if (c.state === "resolved") return `<span class="next dim">–</span>`;
  if (c.state === "review") return `<span class="next">Reviewing draft</span>`;
  if (c.next_action_at) return `<span class="next">Follow up ${fmtDate(c.next_action_at)}</span>`;
  return `<span class="next">${c.attempts ? "Chase again" : "First chase"}</span>`;
}

// ---- board ---------------------------------------------------------------
async function loadCases() {
  try { ui.cases = await api("/api/cases"); ui.error = null; } catch (e) { ui.error = e.message; }
  renderAttention();
  renderBoard();
}

function renderAttention() {
  const all = ui.cases || [];
  const n = Object.fromEntries(Object.entries(VIEWS).map(([k, v]) => [k, all.filter(v.test).length]));
  const tile = (k, sub, tone = "") => `<button class="tile ${tone} ${ui.view === k ? "on" : ""} ${n[k] ? "" : "zero"}" data-view="${k}" title="${VIEWS[k].title}">
      <span class="n">${ui.cases ? n[k] : "–"}</span><span class="l">${VIEWS[k].title}</span><span class="ls">${VIEWS[k].short}</span><span class="s">${sub}</span></button>`;
  $("#attention").innerHTML =
    tile("drafts", "Waiting for your OK to send", n.drafts ? "accent" : "") +
    tile("escalated", "A person owns these now", n.escalated ? "warn" : "") +
    tile("critical", "Parts that run short first", n.critical ? "high" : "") +
    tile("active", `${n.resolved} resolved`);
}

function visibleRows() {
  let rows = (ui.cases || []).filter(VIEWS[ui.view].test);
  if (ui.supplier) rows = rows.filter((c) => c.supplier_id === ui.supplier.id);
  return rows;
}

function renderBoard() {
  $("#board-title").textContent = VIEWS[ui.view].title;
  const f = $("#filter");
  f.hidden = !ui.supplier;
  if (ui.supplier) f.innerHTML = `${esc(ui.supplier.name)} <span aria-hidden="true">×</span>`;
  const box = $("#cases");
  if (ui.error) {
    box.innerHTML = `<div class="state-msg"><b>Could not load cases</b><span>${esc(ui.error)}</span><button class="btn" data-retry>Try again</button></div>`;
    return;
  }
  if (!ui.cases) { box.innerHTML = Array.from({ length: 12 }, () => `<div class="row skel"><i></i><i></i><i></i><i></i></div>`).join(""); return; }
  const rows = visibleRows();
  if (!rows.length) {
    box.innerHTML = `<div class="state-msg">${ui.cases.length
      ? `<b>Nothing here</b><span>${ui.supplier ? `No ${esc(VIEWS[ui.view].title.toLowerCase())} for ${esc(ui.supplier.name)}.` : "No case matches this view."}</span>`
      : `<b>No cases yet</b><span>Sync Acme's data to find the Order Lines that need chasing.</span><button class="btn primary" data-sync>Sync data</button>`}</div>`;
    return;
  }
  const rank = new Map(ui.cases.filter((c) => c.state !== "resolved").map((c, i) => [c.case_id, i + 1]));
  if (!rows.some((c) => c.case_id === ui.cursor)) ui.cursor = rows[0].case_id;
  box.innerHTML = rows.map((c) => `
    <div class="row ${c.case_id === ui.selected ? "sel" : ""} ${c.case_id === ui.cursor ? "cur" : ""} ${c.pending_draft ? "draft" : ""}" data-id="${esc(c.case_id)}">
      <span class="rank">${rank.get(c.case_id) ?? ""}</span>
      ${reasonChip(c.reason)}
      <span class="cell strong">${esc(c.supplier_name)}</span>
      <span class="cell"><span class="part">${esc(c.material_description || c.material_id)}</span><span class="sub">PO ${esc(c.po_number)}/${esc(c.po_line)} · ${esc(c.material_id)}</span></span>
      <span class="r">${coverPill(c)}</span>
      ${tries(c.attempts)}
      ${nextAction(c)}
      ${stateTag(c.state)}
    </div>`).join("");
}

$("#cases").addEventListener("click", (e) => {
  if (e.target.closest("[data-retry]")) return refresh();
  if (e.target.closest("[data-sync]")) return $("#sync").click();
  const row = e.target.closest(".row[data-id]");
  if (row) openCase(row.dataset.id);
});
$("#attention").addEventListener("click", (e) => {
  const t = e.target.closest("[data-view]");
  if (!t) return;
  ui.view = t.dataset.view;
  renderAttention(); renderBoard();
});
$("#filter").addEventListener("click", () => { ui.supplier = null; renderBoard(); });

export function filterSupplier(id, name) {
  ui.supplier = { id, name };
  if (ui.view === "resolved") ui.view = "active";
  renderAttention(); renderBoard();
}

function moveCursor(step) {
  const rows = visibleRows();
  if (!rows.length) return;
  const i = rows.findIndex((c) => c.case_id === ui.cursor);
  ui.cursor = rows[Math.max(0, Math.min(rows.length - 1, i + step))].case_id;
  document.querySelectorAll("#cases .row").forEach((r) => r.classList.toggle("cur", r.dataset.id === ui.cursor));
  document.querySelector(`#cases .row.cur`)?.scrollIntoView({ block: "nearest" });
}

document.addEventListener("keydown", (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey || e.target.closest("input, textarea, select")) return;
  if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); moveCursor(1); }
  else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); moveCursor(-1); }
  else if (e.key === "Enter" && ui.cursor && !e.target.closest("button, a")) { e.preventDefault(); openCase(ui.cursor); }
  else if (e.key === "Escape" && ui.supplier) { ui.supplier = null; renderBoard(); }
});

// ---- detail --------------------------------------------------------------
const docLinks = (src) => String(src).split(/,\s*/).map((s) => s.startsWith("email:")
  ? `<a class="src" href="#" data-msg="${esc(s.slice(6))}">email ${esc(s.slice(6))}</a>`
  : `<a class="src" href="/api/doc?path=${encodeURIComponent(s)}" target="_blank" rel="noopener">${esc(s)}</a>`).join("");
const fact = (l, v, cls = "") => `<div class="fact ${cls}"><div class="l">${esc(l)}</div><div class="v">${v}</div></div>`;
const section = (title, count, body) => `<section class="sec"><div class="sec-head">${title}${count != null ? ` <span class="muted">${count}</span>` : ""}</div>${body}</section>`;
const empty = (t) => `<div class="note">${t}</div>`;

function splitBody(body) {
  const [native, english] = String(body).split(/\n?-{2,}\s*English version\s*-{2,}\n?/i);
  return english == null ? { native, english: null } : { native: native.trim(), english: english.trim() };
}
const bodyHtml = (body, lang) => {
  const { native, english } = splitBody(body);
  if (!english) return `<div class="body">${esc(native)}</div>`;
  return `<div class="body">${esc(native)}</div><div class="body en"><span class="tag">English copy</span>${esc(english)}</div>`;
};
const lang = (l) => l ? `<span class="lang">${esc(l)}</span>` : "";

function ask(c, ol, s) {
  const po = `PO ${c.po_number}/${c.po_line}`;
  const who = esc(s?.name || c.supplier_id);
  return {
    missing_confirmation: `${who} confirms ${po} in writing: delivery date, quantity and price.`,
    date_slip: `${who} pulls the promised date for ${po}${ol?.promised_date ? ` (${fmtDate(ol.promised_date)})` : ""} back to the requested ${ol?.requested_date ? fmtDate(ol.requested_date) : "date"}, or commits to a firm date.`,
    no_shipment: `${who} books the Shipment for ${po} and sends its departure and arrival dates.`,
    past_due: `${who} delivers ${po}, which is past due, and says when it ships.`,
    doc_mismatch: `${who} corrects the Order Confirmation for ${po} so it matches the order.`,
  }[c.reason] || esc(c.summary);
}

function eventLine(e) {
  const { ts, case_id, kind, ...r } = e;
  const bits = [];
  if (r.to) bits.push(`to ${esc(r.to)}`);
  if (r.subject) bits.push(`“${esc(r.subject)}”`);
  if (r.state) bits.push(`state ${esc(STATE[r.state] || r.state)}`);
  if (r.spec) bits.push(`${esc(r.spec)} agent`);
  if (r.owner_email) bits.push(`owner ${esc(r.owner_email)}`);
  if (r.error) bits.push(`<span class="err">${esc(r.error)}</span>`);
  if (r.fields && Object.keys(r.fields).length) bits.push(esc(Object.entries(r.fields).map(([k, v]) => `${k} ${v}`).join(", ")));
  if (r.edited_by) bits.push(`edited by ${esc(r.edited_by)}`);
  if (r.by) bits.push(`by ${esc(r.by)}`);
  return bits.join(" · ");
}

function detailSkeleton() {
  return `<div class="detail"><div class="skel-block w40"></div><div class="skel-block w70 tall"></div><div class="skel-block w100"></div><div class="skel-block w100 tall2"></div></div>`;
}

async function openCase(id) {
  const first = ui.selected !== id;
  ui.selected = id; ui.cursor = id;
  if (first) ui.editing = false;
  showTab("detail");
  renderBoard();
  if (first) $("#detail").innerHTML = detailSkeleton();
  let d;
  try { d = await api(`/api/cases/${encodeURIComponent(id)}`); }
  catch (e) {
    if (ui.selected === id) $("#detail").innerHTML = `<div class="state-msg"><b>Could not open this case</b><span>${esc(e.message)}</span><button class="btn" data-reopen>Try again</button></div>`;
    return;
  }
  if (ui.selected !== id) return;
  renderDetail(d);
}

function renderDetail(d) {
  const { case: c, order_line: ol, supplier: s, stock_cover: sc, messages, events, pending_draft: draft } = d;
  const rank = (ui.cases || []).filter((x) => x.state !== "resolved").findIndex((x) => x.case_id === c.case_id) + 1;
  const closed = c.state === "resolved";
  const arrival = ol?.promised_date || ol?.requested_date;
  let lasts = null;
  if (sc?.days_of_cover != null && ui.today) {
    const t = new Date(ui.today + "T12:00:00"); t.setDate(t.getDate() + Math.floor(sc.days_of_cover));
    lasts = t.toISOString().slice(0, 10);
  }
  const late = lasts && arrival && arrival > lasts;
  const newestOut = [...messages].reverse().find((m) => m.direction === "out")?.message_id;

  $("#detail").innerHTML = `<div class="detail">
    <header class="d-head">
      <div class="crumbs">PO ${esc(c.po_number)}/${esc(c.po_line)}${rank ? ` · Chase Priority #${rank}` : ""} · score ${c.priority.toFixed(2)}</div>
      <h1>${esc(s?.name || c.supplier_id)}<span class="sep">/</span><span class="part">${esc(d.material_description || c.material_id)}</span></h1>
      <div class="meta">${reasonChip(c.reason)}${stateTag(c.state)}${tries(c.attempts)}
        ${c.next_action_at ? `<span class="muted">next ${fmtTime(c.next_action_at)}</span>` : ""}
        ${c.owner_email ? `<span class="muted">owner ${esc(c.owner_email)}</span>` : ""}</div>
      <div class="controls">
        <button class="btn primary" data-act="run" ${closed ? "disabled" : ""}>Run agent</button>
        <button class="btn" data-act="takeover" ${closed || c.state === "escalated" ? "disabled" : ""}>Take over</button>
        <button class="btn ghost" data-act="close" ${closed ? "disabled" : ""}>Close case</button>
      </div>
    </header>

    ${late ? `<div class="alert"><b>Arrives after the Stock runs out.</b> Today's Stock lasts until ${fmtDate(lasts)}; the order is due ${fmtDate(arrival)}.</div>` : ""}

    ${section("The ask", null, `<p class="ask">${ask(c, ol, s)}</p>${c.summary ? `<p class="why">${esc(c.summary)}</p>` : ""}`)}

    ${draft ? section(`Draft waiting for approval`, null, `
      <div class="draft-card">
        <div class="mhead"><span class="dir out">Draft</span><span class="subj">${esc(draft.subject)}</span>${lang(draft.language)}<span class="addr">to ${esc(draft.to)}</span></div>
        ${ui.editing ? `<div class="edit"><input id="d-subj" value="${esc(draft.subject)}" aria-label="Subject"><textarea id="d-body" aria-label="Body">${esc(draft.body)}</textarea></div>`
          : bodyHtml(draft.body, draft.language)}
        <div class="mfoot">${draft.edited_by ? `<span class="muted">edited by ${esc(draft.edited_by)}</span>` : `<span class="muted">Written by the agent, passed review</span>`}
          ${ui.editing ? `<button class="btn ghost" data-act="cancel-edit">Cancel</button><button class="btn" data-act="edit">Save draft</button>`
            : `<button class="btn ghost" data-act="start-edit">Edit</button><button class="btn primary" data-act="approve">Approve and send</button>`}</div>
      </div>`) : ""}

    ${section("Order Line and Stock", null, `<div class="facts">
      ${ol ? fact("Quantity", num(ol.quantity)) + fact("Unit price", ol.unit_price != null ? `${num(ol.unit_price)} <span class="muted">${esc(ol.currency || "")}</span>` : "–")
        + fact("Requested", fmtDate(ol.requested_date)) + fact("Promised", fmtDate(ol.promised_date), late ? "bad" : "")
        + fact("Ordered", fmtDate(ol.order_date)) + fact("Buyer", esc(ol.buyer || "–")) : fact("Order Line", "not in the store")}
      ${sc ? fact("Days of cover", coverPill(sc)) + fact("Usable Stock", num(sc.usable_qty)) + fact("Daily need", num(sc.daily_need))
        + fact("Inbound", sc.inbound.length ? sc.inbound.map(esc).join("<br>") : "none") : ""}
      ${s ? fact("Contact", `${esc(s.contact_name)}<div class="muted small ell" title="${esc(s.contact_email)}">${esc(s.contact_email)}</div>`) + fact("Language", lang(s.language))
        + fact("Lead time", s.lead_time_days != null ? `${s.lead_time_days} d` : "–") + fact("Incoterm", esc(s.incoterm || "–")) : ""}
    </div>`)}

    ${section("Thread", messages.length, messages.length ? `<div class="thread">${messages.map((m) => `
      <article class="msg ${esc(m.direction)} ${ui.justSent && m.message_id === newestOut ? "sent-in" : ""}" id="msg-${esc(m.message_id)}">
        <div class="mhead"><span class="dir ${esc(m.direction)}">${m.direction === "out" ? "Sent" : "Reply"}</span>
          <span class="subj">${esc(m.subject)}</span>${lang(m.language)}<span class="muted">${fmtTime(m.sent_at)}</span>
          <span class="addr">${esc(m.direction === "out" ? `to ${m.to}` : `from ${m.sender || ""}`)}</span></div>
        ${bodyHtml(m.body, m.language)}
        ${m.parsed && Object.values(m.parsed).some((v) => v != null) ? `<div class="read"><span class="tag">Agent read</span>${Object.entries(m.parsed)
          .filter(([, v]) => v != null).map(([k, v]) => `<span>${esc(k)} <b>${esc(k === "date" ? fmtDate(v) : v)}</b></span>`).join("")}</div>` : ""}
      </article>`).join("")}</div>` : empty(closed ? "No emails on this case." : "No emails yet. Run the agent to write the first chase.")) }


    ${section("Evidence", c.evidence.length, c.evidence.length ? `<table class="ev"><tbody>${c.evidence.map((e) => `<tr>
        <td class="k">${esc(label(e.field))}</td><td class="v">${esc(e.value)}</td><td class="s">${docLinks(e.source_doc)}</td><td class="t">${fmtTime(e.observed_at)}</td></tr>`).join("")}</tbody></table>`
      : empty("No evidence recorded."))}

    ${section("Agent trace", events.length, events.length ? `<ol class="trace">${events.map((e) => `
      <li class="ev-${esc(e.kind)}"><span class="t">${fmtTime(e.ts)}</span><span class="k">${esc(sentence(e.kind))}</span><span class="d">${eventLine(e)}</span></li>`).join("")}</ol>`
      : empty("The agent has not worked on this case yet."))}
  </div>`;
  ui.justSent = false;
}

$("#detail").addEventListener("click", async (e) => {
  if (e.target.closest("[data-reopen]")) return openCase(ui.selected);
  const m = e.target.closest("[data-msg]");
  if (m) {
    e.preventDefault();
    const el = document.getElementById("msg-" + m.dataset.msg);
    el?.scrollIntoView({ behavior: "smooth", block: "center" });
    el?.classList.add("flash"); setTimeout(() => el?.classList.remove("flash"), 1400);
    return;
  }
  const b = e.target.closest("[data-act]");
  if (!b) return;
  const act = b.dataset.act;
  if (act === "start-edit" || act === "cancel-edit") { ui.editing = act === "start-edit"; return openCase(ui.selected); }
  if (act === "close" && !confirm("Close this case? The agent stops chasing it.")) return;
  const id = encodeURIComponent(ui.selected);
  const body = act === "edit" ? JSON.stringify({ subject: $("#d-subj").value, body: $("#d-body").value }) : "{}";
  const ok = await busy(b, async () => {
    const r = await api(`/api/cases/${id}/${act}`, { method: "POST", body });
    if (act === "run") toast(r.action === "error" ? `Agent stopped: ${r.error}` : `Agent: ${label(r.action || "done")}`, r.action === "error");
    else toast({ takeover: "You own this case now", close: "Case closed", edit: "Draft saved", approve: `Sent to ${r.to || "the supplier"}` }[act]);
  });
  if (ok && act === "edit") ui.editing = false;
  if (ok && act === "approve") ui.justSent = true;
  await refresh();
  openCase(ui.selected);
});

async function busy(btn, fn) {
  btn.disabled = true;
  const t = btn.textContent;
  if (btn.dataset.act === "run" || btn.id === "run" || btn.id === "sync") btn.textContent = btn.id === "sync" ? "Syncing…" : "Running…";
  if (btn.dataset.act === "approve") btn.textContent = "Sending…";
  try { await fn(); return true; } catch (e) { toast(e.message, true); return false; } finally { btn.disabled = false; btn.textContent = t; }
}

// ---- top bar -------------------------------------------------------------
async function loadEvents() {
  const ev = await api("/api/events?limit=12");
  const e = ev[0];
  $("#ticker").innerHTML = e ? `<i class="pulse"></i><span class="k">${esc(sentence(e.kind))}</span>
    ${e.case_id ? `<span>${esc(e.case_id)}</span>` : e.cases != null ? `<span>${esc(e.cases)} cases</span>` : ""}<span class="muted">${ago(e.ts)}</span>`
    : `<span class="muted">No agent activity yet</span>`;
  $("#ticker").title = ev.map((x) => `${fmtTime(x.ts)}  ${label(x.kind)} ${x.case_id || ""}`).join("\n");
}

$("#sync").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/sync", { method: "POST" });
  toast(`Synced ${Object.values(r.loaded || {}).reduce((a, b) => a + b, 0)} records · ${r.cases ?? 0} cases`);
  await refresh();
}));
$("#run").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/run", { method: "POST" });
  const counts = Object.entries(r.counts || {}).map(([k, v]) => `${label(k)} ${v}`).join(" · ");
  toast(`Cycle done${counts ? ` · ${counts}` : " · nothing was due"}`);
  await refresh();
}));

// ---- views ---------------------------------------------------------------
function showTab(name) {
  document.querySelectorAll(".view").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  $("#detail").hidden = name !== "detail";
  $("#plant").hidden = name !== "plant";
  document.querySelector("main").classList.toggle("plant-mode", name === "plant");
  if (name === "plant") import("./plant.js").then((m) => m.show()).then(() => (ui.plantLoaded = true))
    .catch((e) => toast(`Plant view: ${e.message}`, true));
}
document.querySelectorAll(".view").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

async function refresh() {
  await Promise.all([loadCases(), loadEvents().catch(() => {}),
    ui.today ? null : api("/api/plant").then((p) => (ui.today = p.today)).catch(() => {})]);
  if (ui.plantLoaded && !$("#plant").hidden) import("./plant.js").then((m) => m.show());
}

$("#detail").innerHTML = detailSkeleton();
refresh().then(() => {
  const first = visibleRows()[0];
  if (first && !ui.selected) openCase(first.case_id);
  else if (!first) $("#detail").innerHTML = ui.error ? "" : `<div class="state-msg"><b>No case selected</b><span>Cases appear here once data is synced.</span></div>`;
});
setInterval(() => loadEvents().catch(() => {}), 8000);
