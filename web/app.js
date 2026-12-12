// Case board, case detail, Data view, top bar. Every value on screen comes from /api and keeps its Claim source.
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const TRIGGER = { line_stopper: "Line Stopper", late_confirmation: "No confirmation", shipment_delay: "Shipment late",
  price_diff: "Price differs", qty_diff: "Quantity differs", data_mismatch: "Data mismatch" };
const STATE = { opened: "Opened", awaiting_reply: "Waiting for reply", reply_received: "Reply in", sourcing: "Sourcing",
  awaiting_human: "With a person", closed: "Closed" };
const HUMAN = { approval: "Approve draft", question: "Answer question", escalation: "Escalated" };
const OUTCOME = { confirmed_as_agreed: "Confirmed as agreed", conditions_accepted: "Conditions accepted",
  alternative_supplier_committed: "Other Supplier", resolved_by_human: "Resolved by a person", superseded: "Superseded", abandoned: "Abandoned" };
const open = (c) => c.state !== "closed";
const VIEWS = {
  drafts: { title: "Drafts to approve", short: "Drafts", test: (c) => c.pending_draft },
  human: { title: "Waiting for a person", short: "With you", test: (c) => c.state === "awaiting_human" && !c.pending_draft },
  stoppers: { title: "Line Stoppers", short: "Stoppers", test: (c) => open(c) && c.line_stopper },
  active: { title: "Open cases", short: "Open", test: open },
  closed: { title: "Closed", short: "Closed", test: (c) => !open(c) },
};

const ui = { cases: null, error: null, view: "active", selected: null, cursor: null, supplier: null,
  meta: { today: null, hints: [], max_attempts: null }, justSent: false, fresh: false, tab: "cases", backTo: "cases" };

export async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || `${r.status} ${r.statusText}`);
  return body;
}

// A notification, like macOS: top right, slides in, waits while the pointer is on it, click opens the case.
export function notify({ title, body = "", tone = "ok", caseId = null, ms = 7000 }) {
  const box = $("#notes");
  const n = document.createElement("div");
  n.className = `note ${tone}`; n.setAttribute("role", "status");
  n.innerHTML = `<span class="n-ic" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 18 18" fill="none"><circle cx="9" cy="9" r="6.5" stroke="currentColor" stroke-width="1.5"/><path d="M2.5 9h13M9 2.5c-2.2 2-3.2 4.2-3.2 6.5s1 4.5 3.2 6.5M9 2.5c2.2 2 3.2 4.2 3.2 6.5s-1 4.5-3.2 6.5" stroke="currentColor" stroke-width="1.5"/></svg></span>
    <div class="n-body"><div class="n-top"><b>${esc(title)}</b><time>now</time></div>${body ? `<div class="n-sub">${esc(body)}</div>` : ""}</div>
    <button class="n-x" aria-label="Dismiss"><svg width="10" height="10" viewBox="0 0 10 10" fill="none" aria-hidden="true"><path d="M2 2l6 6M8 2l-6 6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg></button>`;
  let timer;
  const close = () => { clearTimeout(timer); n.classList.add("out"); setTimeout(() => n.remove(), 240); };
  const arm = () => { clearTimeout(timer); timer = setTimeout(close, ms); };
  n.addEventListener("pointerenter", () => clearTimeout(timer));
  n.addEventListener("pointerleave", arm);
  n.addEventListener("click", (e) => { if (e.target.closest(".n-x")) return close(); close(); if (caseId) openCase(caseId); });
  box.prepend(n);
  while (box.children.length > 3) { const old = [...box.children].reverse().find((x) => !x.classList.contains("ask")); if (!old) break; old.remove(); }   // never drop an open question
  arm();
}
// A question the person must answer, shown as a notification with buttons instead of a browser dialog. Resolves true or false.
function confirmNote({ title, body = "", yes = "Confirm", no = "Cancel" }) {
  return new Promise((resolve) => {
    const n = document.createElement("div");
    n.className = "note ask accent"; n.setAttribute("role", "alertdialog"); n.setAttribute("aria-label", title);
    n.innerHTML = `<span class="n-ic" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 18 18" fill="none"><circle cx="9" cy="9" r="6.5" stroke="currentColor" stroke-width="1.5"/><path d="M9 5.5v4.2M9 12.2v.1" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg></span>
      <div class="n-body"><div class="n-top"><b>${esc(title)}</b></div>${body ? `<div class="n-sub">${esc(body)}</div>` : ""}
        <div class="n-btns"><button class="btn" data-no>${esc(no)}</button><button class="btn primary" data-yes>${esc(yes)}</button></div></div>`;
    const done = (v) => { document.removeEventListener("keydown", key, true); n.classList.add("out"); setTimeout(() => n.remove(), 240); resolve(v); };
    const key = (e) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); done(false); } };
    n.querySelector("[data-yes]").addEventListener("click", () => done(true));
    n.querySelector("[data-no]").addEventListener("click", () => done(false));
    document.addEventListener("keydown", key, true);
    $("#notes").prepend(n);
    n.querySelector("[data-yes]").focus({ preventScroll: true });
  });
}
const caseName = (id) => { const c = (ui.cases || []).find((x) => x.case_id === id); return c ? [c.supplier_name, c.part_name].filter(Boolean).join(" / ") : id; };
const afterRun = (r) => {   // what a finished agent run means for the person
  if (r.error) return { title: "Agent stopped", body: r.error, tone: "err" };
  if (r.skipped) return { title: "Nothing to run", body: r.state === "awaiting_human" ? "This case is waiting for a person." : "This case is closed.", tone: "ok" };
  const w = { approval: "A draft is ready for your approval.", question: "The agent has a question for you.", escalation: "The agent needs your decision." };
  const text = r.state === "awaiting_human" ? w[r.human_reason] || "The agent needs you."
    : r.state === "awaiting_reply" ? "Waiting for the supplier's reply."
    : r.state === "closed" ? `Closed: ${label(r.outcome || "done")}.` : `State: ${label(r.state)}.`;
  return { title: "Agent finished", body: text, tone: r.state === "awaiting_human" ? "accent" : "ok" };
};

// every message to the person is a notification at the top right: results, confirmations and errors alike
const toast = (text, err = false) => notify({ title: text, tone: err ? "err" : "ok", ms: err ? 9000 : 5000 });
const DONE = { takeover: "Case taken over", close: "Case closed", approve: "Sent to the supplier" };

export const fmtDate = (iso) => iso ? new Date(String(iso).length === 10 ? iso + "T12:00:00" : iso)
  .toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "–";
const fmtTime = (iso) => iso ? new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "–";
const ago = (iso) => {
  const s = (Date.now() - new Date(iso)) / 1000;
  return s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)}m ago` : s < 86400 ? `${Math.round(s / 3600)}h ago` : fmtDate(iso);
};
const num = (v) => v == null ? "–" : Number(v).toLocaleString("en-GB", { maximumFractionDigits: 2 });
const label = (s) => String(s ?? "").replaceAll("_", " ");
const sentence = (s) => label(s).replace(/^./, (c) => c.toUpperCase());
export const daysTo = (iso) => iso && ui.meta.today ? Math.round((new Date(iso.slice(0, 10)) - new Date(ui.meta.today)) / 864e5) : null;
// Line Stopper first, then how soon the Part runs out
export const runOutRisk = (day, stopper) => stopper ? "high" : day == null ? "none" : daysTo(day) < 14 ? "medium" : "low";
const runOutPill = (c) => c.run_out_day
  ? `<span class="pill ${runOutRisk(c.run_out_day, c.line_stopper)}" title="Run-out Day${c.line_stopper ? " · Line Stopper" : ""}">${fmtDate(c.run_out_day)}</span>`
  : `<span class="pill none" title="No Run-out Day: read the note on the Part">–</span>`;
const tries = (n) => {
  const max = ui.meta.max_attempts;
  if (!max) return `<span class="tries"><b>${n}</b></span>`;
  return `<span class="tries" title="${n} of ${max} follow-ups">${Array.from({ length: max },
    (_, i) => `<i class="${i < n ? "on" : ""}"></i>`).join("")}<b>${n}/${max}</b></span>`;
};
const stateTag = (c) => `<span class="state ${esc(c.state)} ${esc(c.human_reason || "")}">${esc(c.state === "awaiting_human"
  ? HUMAN[c.human_reason] || STATE.awaiting_human : c.state === "closed" ? OUTCOME[c.outcome] || "Closed" : STATE[c.state] || label(c.state))}</span>`;
const triggerChip = (c) => `<span class="chip ${c.trigger_type === "line_stopper" ? "stop" : ""}">${esc(TRIGGER[c.trigger_type] || label(c.trigger_type))}</span>`;
// a Claim's source: file and row, opened through /api/doc
export const srcLink = (s, text) => s?.file
  ? `<a class="src" href="/api/doc?path=${encodeURIComponent(s.file)}" target="_blank" rel="noopener" title="Open the Source File">${esc(text || `${s.file}${s.row != null ? ` · row ${s.row}` : ""}`)}</a>`
  : "";

function nextAction(c) {
  if (c.pending_draft) return `<span class="next accent">Approve draft</span>`;
  if (c.state === "awaiting_human") return `<span class="next accent">${esc(c.open_questions ? "Answer question" : "Your call")}</span>`;
  if (c.state === "closed") return `<span class="next dim">–</span>`;
  if (c.next_check_at) return `<span class="next">Check ${fmtDate(c.next_check_at)}</span>`;
  if (c.state === "reply_received") return `<span class="next">Read reply</span>`;
  return `<span class="next">${c.followup_attempts ? "Chase again" : "First chase"}</span>`;
}

// ---- board ---------------------------------------------------------------
let seenCases = null;
function announceNewCases(list) {   // a case that was not there on the last look: detection or the agent opened it
  if (seenCases) {
    const fresh = list.filter((c) => !seenCases.has(c.case_id));
    for (const c of fresh.slice(0, 2)) notify({ title: "New case opened", body: [c.supplier_name, c.part_name].filter(Boolean).join(" / "), caseId: c.case_id });
    if (fresh.length > 2) notify({ title: `${fresh.length - 2} more cases opened` });
  }
  seenCases = new Set(list.map((c) => c.case_id));
}
async function loadCases() {
  try { ui.cases = await api("/api/cases"); ui.error = null; announceNewCases(ui.cases); } catch (e) { ui.error = e.message; }
  renderAttention();
  renderBoard();
}

function renderAttention() {
  const all = ui.cases || [];
  const n = Object.fromEntries(Object.entries(VIEWS).map(([k, v]) => [k, all.filter(v.test).length]));
  const tile = (k, sub, tone = "") => `<button class="tile ${tone} ${ui.view === k ? "on" : ""} ${n[k] ? "" : "zero"}" data-view="${k}" title="${VIEWS[k].title}">
      <span class="n">${ui.cases ? n[k] : "–"}</span><span class="l">${VIEWS[k].title}</span><span class="ls">${VIEWS[k].short}</span><span class="s">${sub}</span></button>`;
  $("#attention").innerHTML =
    tile("active", `${n.closed} closed`) +
    tile("stoppers", "Arrive after the Run-out Day", n.stoppers ? "high" : "") +
    tile("drafts", "Waiting for your OK to send", n.drafts ? "accent" : "") +
    tile("human", "Questions and escalations", n.human ? "warn" : "");
}

function visibleRows() {
  let rows = (ui.cases || []).filter(VIEWS[ui.view].test);
  if (ui.supplier) rows = rows.filter((c) => c.supplier_id === ui.supplier.id);
  return rows;
}

const hintHtml = (h) => esc(h).replace(/`([^`]+)`/g, "<code>$1</code>");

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
      : `<b>No cases yet</b>${ui.meta.hints.length ? ui.meta.hints.map((h) => `<span>${hintHtml(h)}</span>`).join("")
        : `<span>Run a cycle: the Supplier Chaser opens a case for every Order Line that needs chasing.</span><button class="btn primary" data-run>Run cycle</button>`}`}</div>`;
    return;
  }
  const rank = new Map(ui.cases.filter(open).map((c, i) => [c.case_id, i + 1]));
  if (!rows.some((c) => c.case_id === ui.cursor)) ui.cursor = rows[0].case_id;
  box.innerHTML = rows.map((c) => `
    <div class="row ${c.case_id === ui.selected ? "sel" : ""} ${c.case_id === ui.cursor ? "cur" : ""} ${c.pending_draft ? "draft" : ""}" data-id="${esc(c.case_id)}">
      <span class="rank">${rank.get(c.case_id) ?? ""}</span>
      ${triggerChip(c)}
      <span class="cell strong">${esc(c.supplier_name)}</span>
      <span class="cell"><span class="part">${esc(c.part_name || c.part_id || "–")}</span><span class="sub">${c.order_number ? `Order ${esc(c.order_number)}${c.line_number ? `/${esc(c.line_number)}` : ""} · ` : ""}${esc(c.part_id || "")}</span></span>
      <span class="r">${runOutPill(c)}</span>
      ${tries(c.followup_attempts)}
      ${nextAction(c)}
      ${stateTag(c)}
    </div>`).join("");
}

$("#cases").addEventListener("click", (e) => {
  if (e.target.closest("[data-retry]")) return refresh();
  if (e.target.closest("[data-run]")) return $("#run").click();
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
  if (ui.view === "closed") ui.view = "active";
  renderAttention(); renderBoard();
  showTab("cases");
}
export const getCases = () => ui.cases || [];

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
  const listing = dashOpen() && ui.tab === "cases";
  if (listing && (e.key === "j" || e.key === "ArrowDown")) { e.preventDefault(); moveCursor(1); }
  else if (listing && (e.key === "k" || e.key === "ArrowUp")) { e.preventDefault(); moveCursor(-1); }
  else if (listing && e.key === "Enter" && ui.cursor && !e.target.closest("button, a")) { e.preventDefault(); openCase(ui.cursor); }
  else if (e.key === "Escape" && !e.defaultPrevented) {   // plant.js takes Esc first when a location is zoomed in
    if (ui.supplier && listing) { ui.supplier = null; renderBoard(); }
    else if (dashOpen() && ui.tab === "detail") showTab(ui.backTo || "cases");
    else if (dashOpen()) setDash(false);
  }
});

// ---- detail --------------------------------------------------------------
const fact = (l, v, cls = "") => `<div class="fact ${cls}"><div class="l">${esc(l)}</div><div class="v">${v}</div></div>`;
const section = (title, count, body, extra = "") => `<section class="sec"><div class="sec-head">${title}${count != null ? ` <span class="muted">${count}</span>` : ""}${extra ? `<span class="sec-src">${extra}</span>` : ""}</div>${body}</section>`;
const empty = (t) => `<div class="note">${t}</div>`;

function splitBody(body) {
  const [native, english] = String(body ?? "").split(/\n?-{2,}\s*English version\s*-{2,}\n?/i);
  return english == null ? { native, english: null } : { native: native.trim(), english: english.trim() };
}
const bodyHtml = (body) => {
  const { native, english } = splitBody(body);
  if (!english) return `<div class="body">${esc(native)}</div>`;
  return `<div class="body">${esc(native)}</div><div class="body en"><span class="tag">English copy</span>${esc(english)}</div>`;
};
const lang = (l) => l ? `<span class="lang">${esc(l)}</span>` : "";

function ask(c, s) {
  const order = c.order_number ? `Order ${c.order_number}${c.line_number ? `/${c.line_number}` : ""}` : "the order";
  const who = esc(s?.name || c.supplier_id);
  return {
    line_stopper: `${who} brings ${order} forward so it arrives before the Run-out Day${c.run_out_day ? ` (${fmtDate(c.run_out_day)})` : ""}, or names a firm earlier date.`,
    late_confirmation: `${who} confirms ${order} in writing: date, quantity and price.`,
    shipment_delay: `${who} gives a firm new arrival date for the Shipment on ${order}.`,
    price_diff: `${who} corrects the price on ${order} to the Agreed Terms.`,
    qty_diff: `${who} confirms the full quantity on ${order}, or says when the rest follows.`,
    data_mismatch: `Find out which source is right for ${order}.`,
  }[c.trigger_type] || "";
}

function traceLine(e) {
  if (e.kind === "say") return { k: "Agent said", d: esc(e.note) };
  const bits = [];
  if (e.state_before !== e.state_after && e.state_after) bits.push(`${esc(STATE[e.state_before] || e.state_before || "new")} → ${esc(STATE[e.state_after] || e.state_after)}`);
  if (e.decision && !["transition", "allowed"].includes(e.decision)) bits.push(esc(label(e.decision)));
  if (e.note) bits.push(`“${esc(e.note)}”`);
  if (e.error) bits.push(`<span class="err">${esc(e.error)}</span>`);
  bits.push(`<span class="who">${esc(e.actor)}</span>`);
  return { k: sentence(e.tool || "event"), d: bits.join(" · ") };
}

function detailSkeleton() {
  return `<div class="detail"><div class="skel-block w40"></div><div class="skel-block w70 tall"></div><div class="skel-block w100"></div><div class="skel-block w100 tall2"></div></div>`;
}

export async function openCase(id) {
  const first = ui.selected !== id;
  ui.selected = id; ui.cursor = id;
  if (ui.tab !== "detail") ui.backTo = dashOpen() ? ui.tab : "cases";   // the back arrow returns to where the case was opened from
  if (first) ui.fresh = true; // the detail card animates in only when a different case opens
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
  const { case: c, order: o, supplier: s, run_out: ro, line_stopper: ls, shipments, confirmations, messages, questions,
    candidates, draft, trace } = d;
  const rank = (ui.cases || []).filter(open).findIndex((x) => x.case_id === c.case_id) + 1;
  const closed = c.state === "closed";
  const newestOut = [...messages].reverse().find((m) => m.direction === "out" && m.status !== "draft")?.message_id;
  const openQs = questions.filter((q) => q.status === "open");

  $("#detail").innerHTML = `<div class="detail ${ui.fresh ? "enter" : ""}">
    <header class="d-head">
      <button class="icon-btn small back-btn" data-back aria-label="Back" title="Back"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M13 8H3M7.5 3.5L3 8l4.5 4.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
      <div class="crumbs">${c.order_number ? `Order ${esc(c.order_number)}${c.line_number ? `/${esc(c.line_number)}` : ""} · ` : ""}${rank ? `Chase Priority #${rank} · ` : ""}${esc(c.case_id)} · ${esc(label(c.bundle))}</div>
      <h2>${esc(s?.name || c.supplier_id)}<span class="sep">/</span><span class="part">${esc(c.part_name || c.part_id || "")}</span></h2>
      <div class="meta">${triggerChip(c)}${stateTag(c)}${tries(c.followup_attempts)}
        ${c.next_check_at ? `<span class="muted">next check ${fmtTime(c.next_check_at)}</span>` : ""}
        ${c.need_date ? `<span class="muted">needed by ${fmtDate(c.need_date)}</span>` : ""}</div>
      <div class="controls">
        <button class="btn primary" data-act="run" ${closed ? "disabled" : ""}>Run agent</button>
        <button class="btn" data-act="takeover" ${closed || c.state === "awaiting_human" ? "disabled" : ""}>Take over</button>
        <button class="btn ghost" data-act="close" ${closed ? "disabled" : ""}>Close case</button>
      </div>
    </header>

    ${d.hint ? `<div class="alert soft">${hintHtml(d.hint)}</div>` : ""}
    ${ls ? `<div class="alert"><b>Line Stopper.</b> Expected ${fmtDate(ls.expected_arrival)} (${esc(label(ls.expected_basis || "due date"))}), after the Run-out Day ${fmtDate(ls.run_out_day)}. ${srcLink(ls.src)}</div>` : ""}
    ${closed ? `<div class="alert ok"><b>${esc(OUTCOME[c.outcome] || "Closed")}.</b> ${esc(c.outcome_note || "")}</div>` : ""}

    ${section("The ask", null, `<p class="ask">${ask(c, s)}</p>`)}

    ${openQs.length ? section("Questions for you", openQs.length, openQs.map((q) => `
      <form class="question" data-qid="${esc(q.qid)}"><p>${esc(q.text)}</p><div class="answer-row">
        <input name="answer" placeholder="Your answer" aria-label="Answer" autocomplete="off"><button class="btn primary">Answer</button></div>
        <span class="muted small">asked ${fmtTime(q.asked_at)}</span></form>`).join("")) : ""}

    ${draft ? section("Draft waiting for approval", null, `
      <div class="draft-card">
        <div class="mhead"><span class="dir out">Draft</span><span class="subj">${esc(draft.subject)}</span><span class="addr">to ${esc(s?.email || c.supplier_id)}</span></div>
        ${bodyHtml(draft.body_text)}
        <div class="mfoot"><span class="muted">Written by the agent. Send-time checks run again when you approve.</span>
          <button class="btn primary" data-act="approve">Approve and send</button></div>
      </div>`) : ""}

    ${section("Order Line", null, o ? `<div class="facts">
      ${fact("Ordered", num(o.ordered_qty ?? o.quantity)) + fact("Open", num(o.open_qty)) + fact("Received", num(o.received_qty))
        + fact("Unit price", o.unit_price != null ? `${num(o.unit_price)} <span class="muted">${esc(o.currency || "")}</span>` : "–")
        + fact("Requested", fmtDate(o.requested_date)) + fact("Promised", fmtDate(o.promised_date), ls && o.due_basis === "promised" ? "bad" : "")
        + (o.confirmed_date ? fact("Confirmed", fmtDate(o.confirmed_date)) : "")
        + fact("Counted on", `${fmtDate(o.due_date)}${o.due_basis ? ` <span class="muted">${esc(label(o.due_basis))}</span>` : ""}`)
        + fact("Status", esc(label(o.status)))}
    </div>` : empty("This Order Line is not in the Claims."), srcLink(o?.src))}

    ${section("Run-out", null, ro ? `<div class="facts">
      ${fact("Run-out Day", ro.run_out_day ? `${runOutPill({ run_out_day: ro.run_out_day, line_stopper: !!ls })}${daysTo(ro.run_out_day) != null ? ` <span class="muted">${daysTo(ro.run_out_day)} d</span>` : ""}` : "–")
        + fact("Stock", num(ro.stock)) + fact("Daily use", num(ro.daily_use))
        + fact("Next arrival", ro.next_arrival_date ? `${fmtDate(ro.next_arrival_date)}${ro.next_arrival_qty != null ? ` <span class="muted">${num(ro.next_arrival_qty)}</span>` : ""}` : esc(ro.next_arrival || "none"))}
    </div>${ro.note ? `<div class="note">${esc(ro.note)}</div>` : ""}` : empty("No Run-out Day for this Part yet."), ro ? `<span class="muted">Shortage Radar</span>` : "")}

    ${shipments.length || confirmations.length ? section("Shipments and confirmations", shipments.length + confirmations.length, `<table class="ev"><tbody>
      ${shipments.map((x) => `<tr><td class="k">Shipment</td><td class="v">${esc(x.reference)} <span class="muted">${esc(label(x.status))}</span></td>
        <td>ETA ${fmtDate(x.eta)}${x.eta_prev && x.eta_prev !== x.eta ? ` <span class="muted">was ${fmtDate(x.eta_prev)}</span>` : ""}</td><td class="s">${srcLink(x.src)}</td></tr>`).join("")}
      ${confirmations.map((x) => `<tr><td class="k">Confirmation</td><td class="v">${fmtDate(x.confirmed_date)} · ${num(x.confirmed_qty)}</td>
        <td>${x.confirmed_price != null ? `${num(x.confirmed_price)} ${esc(x.currency || "")}` : ""}</td><td class="s">${srcLink(x.src)}</td></tr>`).join("")}
    </tbody></table>`) : ""}

    ${section("Supplier", null, s ? `<div class="facts">${fact("Email", s.email ? `<span class="ell" title="${esc(s.email)}">${esc(s.email)}</span>` : `<span class="risk-high">none: cannot be chased</span>`)
      + fact("Language", lang(s.language) || "–") + fact("Country", esc(s.country || "–"))}</div>`
      : empty("This Supplier is not in the Claims."), srcLink(s?.src))}

    ${candidates.length ? section("Other Suppliers", candidates.length, `<table class="ev"><tbody>${candidates.map((x) => `<tr>
      <td class="k">${esc(x.supplier_id)}</td><td class="v">${esc(label(x.status))}</td><td>${x.offer ? esc(JSON.stringify(x.offer)) : ""}</td></tr>`).join("")}</tbody></table>`) : ""}

    ${section("Thread", messages.filter((m) => m.status !== "draft").length, messages.some((m) => m.status !== "draft") ? `<div class="thread">${messages.filter((m) => m.status !== "draft").map((m) => `
      <article class="msg ${esc(m.direction)} ${ui.justSent && m.message_id === newestOut ? "sent-in" : ""}" id="msg-${esc(m.message_id)}">
        <div class="mhead"><span class="dir ${esc(m.direction)}">${m.direction === "out" ? "Sent" : "Reply"}</span>
          <span class="subj">${esc(m.subject)}</span><span class="muted">${fmtTime(m.at)}</span>
          <span class="addr">${esc(m.direction === "out" ? `to ${s?.email || m.supplier_id}${m.approved_by ? ` · approved by ${m.approved_by}` : ""}` : `from ${s?.name || m.supplier_id}`)}</span></div>
        ${bodyHtml(m.body_text)}
        ${m.classification ? `<div class="read"><span class="tag">Agent read</span><span>${esc(label(m.classification.category))}</span>${Object.entries(m.classification.extracted || {})
          .filter(([, v]) => v != null && v !== false && typeof v !== "object").map(([k, v]) => `<span>${esc(label(k))} <b>${esc(v === true ? "yes" : v)}</b></span>`).join("")}</div>` : ""}
      </article>`).join("")}</div>` : empty(closed ? "No emails on this case." : "No emails yet. Run the agent to write the first chase."))}

    ${section("Agent trace", trace.length, trace.length ? `<ol class="trace">${trace.map((e) => {
      const t = traceLine(e);
      return `<li class="tr-${esc(e.kind)} ${e.actor?.startsWith("human") ? "tr-human" : ""} ${e.error ? "tr-err" : ""}"><span class="t">${fmtTime(e.ts)}</span><span class="k">${esc(t.k)}</span><span class="d">${t.d}</span></li>`;
    }).join("")}</ol>` : empty("The agent has not worked on this case yet."))}
  </div>`;
  ui.justSent = ui.fresh = false;
}

$("#detail").addEventListener("submit", async (e) => {
  const f = e.target.closest("form.question");
  if (!f) return;
  e.preventDefault();
  const answer = f.answer.value.trim();
  if (!answer) return f.answer.focus();
  const ok = await busy(f.querySelector("button"), () => api(`/api/cases/${encodeURIComponent(ui.selected)}/questions/${encodeURIComponent(f.dataset.qid)}`,
    { method: "POST", body: JSON.stringify({ answer }) }));
  if (ok) { notify({ title: "Answer saved", body: `${caseName(ui.selected)}: run the agent to act on it.`, caseId: ui.selected }); await refresh(); openCase(ui.selected); }
});

$("#detail").addEventListener("click", async (e) => {
  if (e.target.closest("[data-back]")) return showTab(ui.backTo || "cases");
  if (e.target.closest("[data-reopen]")) return openCase(ui.selected);
  const b = e.target.closest("[data-act]");
  if (!b) return;
  const act = b.dataset.act;
  if (act === "close" && !(await confirmNote({ title: "Close this case?", body: `${caseName(ui.selected)}. The agent stops chasing it.`, yes: "Close case" }))) return;
  const id = encodeURIComponent(ui.selected);
  const ok = await busy(b, async () => {
    const r = await api(`/api/cases/${id}/${act}`, { method: "POST", body: "{}" });
    if (act === "run") notify({ ...afterRun(r), body: `${caseName(ui.selected)}: ${afterRun(r).body}`, caseId: ui.selected });
    else notify({ title: DONE[act], body: caseName(ui.selected), caseId: ui.selected });
  });
  if (ok && act === "approve") ui.justSent = true;
  await refresh();
  openCase(ui.selected);
});

async function busy(btn, fn) {
  btn.disabled = true;
  const t = btn.textContent;
  if (btn.dataset.act === "run" || btn.id === "run") btn.textContent = "Running…";
  if (btn.dataset.act === "approve") btn.textContent = "Sending…";
  try { await fn(); return true; } catch (e) { toast(e.message, true); return false; } finally { btn.disabled = false; btn.textContent = t; }
}

// ---- data view: the Customer's data health check --------------------------
async function loadData() {
  const box = $("#data");
  box.innerHTML = detailSkeleton();
  let d;
  try { d = await api("/api/data"); } catch (e) {
    box.innerHTML = `<div class="state-msg"><b>Could not load the data check</b><span>${esc(e.message)}</span></div>`; return;
  }
  const tables = Object.entries(d.tables);
  const claimCell = (x) => x.file ? srcLink(x, `${x.value} · ${x.file} row ${x.row}`) : `<span>${esc(x.value)}</span>`;
  box.innerHTML = `<div class="detail">
    <header class="d-head"><div class="crumbs">Data Sources</div><h2>Data health check</h2>
      <div class="meta muted">What we read from the Customer's Source Files, where sources disagree, and what waits for a person.</div></header>
    ${d.hint ? `<div class="alert soft">${hintHtml(d.hint)}</div>` : ""}
    ${tables.length ? section("Claims", null, `<div class="facts">${tables.map(([k, v]) => fact(sentence(k), num(v), v ? "" : "bad")).join("")}</div>`) : ""}
    ${section("Conflicts", d.conflicts.length, d.conflicts.length ? `<table class="ev"><tbody>${d.conflicts.map((c) => `<tr>
      <td class="k">${esc(c.fact)}</td><td class="v">${esc(c.used)} <span class="muted">used</span></td><td class="s">${c.claims.map(claimCell).join("")}</td></tr>`).join("")}</tbody></table>`
      : empty(tables.length ? "No Conflicts: every source agrees." : "Nothing read yet."), `<span class="muted">The newest Claim is used</span>`)}
    ${section("Needs-a-Look List", d.needs_a_look.length, d.needs_a_look.length ? `<table class="ev"><tbody>${d.needs_a_look.map((r) => `<tr>
      <td class="k">${r.src_row == null ? `<span class="pill high">whole file</span>` : `row ${esc(r.src_row)}`}</td>
      <td class="v">${esc(r.reason)}${r.object ? ` <span class="muted">${esc(label(r.object))}</span>` : ""}</td><td class="s">${srcLink(r.src, r.src.file)}</td></tr>`).join("")}</tbody></table>`
      : empty(tables.length ? "Nothing waiting: every row was read." : "Nothing read yet."), `<span class="muted">Not used until a person decides</span>`)}
  </div>`;
}

// ---- top bar -------------------------------------------------------------
async function loadEvents() {
  const ev = await api("/api/events?limit=12");
  const e = ev[0];
  $("#ticker").innerHTML = e ? `<i class="pulse"></i><span class="k">${esc(sentence(e.tool || e.decision))}</span>
    ${e.case_id ? `<span>${esc(e.case_id)}</span>` : ""}<span class="muted">${esc(String(e.actor).split(":")[0])} · ${ago(e.ts)}</span>`
    : `<span class="muted">No agent activity yet</span>`;
  $("#ticker").title = ev.map((x) => `${fmtTime(x.ts)}  ${label(x.tool)} ${x.case_id || ""} (${x.actor})`).join("\n");
}

$("#run").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/run", { method: "POST" });
  const runs = r.runs || [], held = runs.filter((x) => x.state === "awaiting_human").length;
  notify({ title: "Cycle finished", tone: held ? "accent" : "ok",
    body: `${runs.length} ${runs.length === 1 ? "case" : "cases"} run${r.opened?.length ? `, ${r.opened.length} new` : ""}${held ? `, ${held} waiting for you` : ""}.` });
  await refresh();
}));

// ---- dashboard -----------------------------------------------------------
// The globe is the home screen. The button at top left swaps it for a fullscreen dashboard: the globe spins and falls
// back while the dashboard fades in, and the same move runs in reverse. Locations, Cases and Data sit in the sidebar on
// the left; Overview is where the agent says what it needs from the person and what it has done.
const dash = $("#dash"), seg = $("#seg");
export const dashOpen = () => document.body.classList.contains("dashing");

export function setDash(open) {
  if (open === dashOpen()) return;
  document.body.classList.toggle("dashing", open);
  dash.inert = !open;
  $("#menu").setAttribute("aria-expanded", String(open));
  $("#menu").setAttribute("aria-label", open ? "Close dashboard" : "Open dashboard");
  plant().then((m) => (open ? m.enterDash() : m.leaveDash())).catch(() => {});
}
export function showTab(name) {
  ui.tab = name;
  const section = name === "detail" ? ui.backTo || "cases" : name;
  const tabs = [...document.querySelectorAll(".view")];
  tabs.forEach((t) => t.classList.toggle("active", t.dataset.tab === section));
  for (const p of ["overview", "places", "cases-pane", "detail", "data"]) $("#" + p).hidden = p !== (name === "cases" ? "cases-pane" : name);
  if (name === "data") loadData();
  setDash(true);
}
$("#menu").addEventListener("click", () => (dashOpen() ? setDash(false) : showTab(ui.tab)));
$("#dash-close").addEventListener("click", () => setDash(false));
$("#home").addEventListener("click", async () => {   // home: back to the globe; already there, a fresh page
  const zoomed = await plant().then((m) => m.isZoomed()).catch(() => false);
  if (!dashOpen() && !zoomed) return location.reload();
  setDash(false); plant().then((m) => m.home()).catch(() => {});
});
$("#needs-pill").addEventListener("click", () => showTab("overview"));
document.querySelectorAll(".view").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

// ---- inbox: what the agent needs from the person, and what it did --------
let inbox = { needs: [], updates: [] };
const KIND = {
  approval: { title: "Confirm before it is sent", tone: "accent" },
  decision: { title: "Your decision is needed", tone: "high" },
  question: { title: "Your answer is needed", tone: "warn" },
  escalation: { title: "Your decision is needed", tone: "high" },
};
let seenNeeds = null;
async function loadInbox() {
  try { inbox = await api("/api/inbox"); } catch { return; }
  const ids = new Set(inbox.needs.map((n) => n.case_id));
  if (seenNeeds) {   // the agent paused a case for the person since the last look
    const fresh = inbox.needs.filter((n) => !seenNeeds.has(n.case_id));
    for (const n of fresh.slice(0, 2)) notify({ title: (KIND[n.kind === "approval" && !n.draft ? "decision" : n.kind] || KIND.escalation).title,
      body: [n.supplier_name, n.part_name].filter(Boolean).join(" / "), tone: "accent", caseId: n.case_id });
    if (fresh.length > 2) notify({ title: `${fresh.length - 2} more need you`, tone: "accent" });
  }
  seenNeeds = ids;
  renderInbox();
}
const orderRef = (n) => n.order_number ? `Order ${esc(n.order_number)}${n.line_number ? `/${esc(n.line_number)}` : ""}` : "";
const clamp = (t, n = 420) => { t = String(t ?? "").trim(); return t.length > n ? t.slice(0, n).trimEnd() + "…" : t; };

function needCard(n) {
  const kind = n.kind === "approval" && !n.draft ? "decision" : n.kind;
  const k = KIND[kind] || KIND.escalation, e = n.escalation;
  const d = daysTo(n.run_out_day);
  const facts = [orderRef(n), n.line_stopper ? `<span class="risk-high">Line Stopper</span>` : "",
    n.run_out_day ? `Run-out ${fmtDate(n.run_out_day)}${d != null ? ` (${d} d)` : ""}` : ""].filter(Boolean).join(" · ");
  let body = "", foot = "";
  if (kind === "approval") {
    body = `<div class="draft"><b>${esc(n.draft.subject || "(no subject)")}</b><p>${esc(clamp(splitBody(n.draft.body).english || splitBody(n.draft.body).native))}</p></div>`;
    foot = `<button class="btn primary" data-do="approve">Approve and send</button>`;
  } else if (kind === "question") {
    body = (n.questions || []).map((q) => `<form class="question" data-qid="${esc(q.qid)}"><label>${esc(q.text)}</label>
      <div class="qrow"><input name="answer" placeholder="Your answer" autocomplete="off"><button class="btn primary">Send answer</button></div></form>`).join("")
      || `<p class="dnote">The agent is waiting on you. Open the case to see why.</p>`;
  } else {
    body = `${e?.brief ? `<p class="brief">${esc(clamp(e.brief, 520))}</p>` : ""}
      ${(e?.options || []).map((o) => `<div class="opt ${o.key === e.recommended ? "rec" : ""}"><b>${esc(o.label)}</b>${o.key === e.recommended ? `<span class="tagr">Agent recommends</span>` : ""}<span>${esc(o.consequence)}</span></div>`).join("")}
      ${e?.owner ? `<div class="muted owner">Needs ${esc(label(e.owner))}${e.reason ? ` · ${esc(label(e.reason))}` : ""}</div>` : ""}`;
    foot = `<button class="btn" data-do="takeover">Take over</button>`;
  }
  return `<article class="need ${k.tone}" data-case="${esc(n.case_id)}">
    <header><span class="kind">${k.title}</span><span class="when">${n.since ? ago(n.since) : ""}</span></header>
    <h3>${esc(n.supplier_name || n.supplier_id)}<span class="sep">/</span><span class="part">${esc(n.part_name || "")}</span></h3>
    ${facts ? `<div class="nfacts">${facts}</div>` : ""}${body}
    <footer>${foot}<button class="btn ghost" data-do="open">Open case</button></footer></article>`;
}

function updateLine(u) {
  const who = String(u.actor || "").startsWith("agent") ? "Agent" : String(u.actor || "").split(":")[0] === "system" ? "System" : "You";
  const what = [u.supplier_name, u.part_name].filter(Boolean).join(" / ");
  if (u.kind === "say") return `<li class="say" ${u.case_id ? `data-case="${esc(u.case_id)}"` : ""}><time>${ago(u.ts)}</time><div><b>Agent</b>${what ? `<small>${esc(what)}</small>` : ""}<p>${esc(clamp(u.text, 220))}</p></div></li>`;
  const act = sentence(u.tool || u.decision || "update");
  const to = u.state_after ? ` → ${esc(STATE[u.state_after] || label(u.state_after))}` : "";
  return `<li class="act ${u.error ? "bad" : ""}" ${u.case_id ? `data-case="${esc(u.case_id)}"` : ""}><time>${ago(u.ts)}</time>
    <div><b>${esc(act)}</b><small>${esc(who)}${what ? ` · ${esc(what)}` : u.case_id ? ` · ${esc(u.case_id)}` : ""}${to}</small>${u.error ? `<p class="err">${esc(u.error)}</p>` : ""}</div></li>`;
}

function renderInbox() {
  const n = inbox.needs.length;
  const typing = [...document.querySelectorAll("#needs input")].some((i) => i.value || i === document.activeElement);   // never wipe an answer being typed
  if (!typing) $("#needs").innerHTML = n ? inbox.needs.map(needCard).join("")
    : `<div class="all-clear"><b>Nothing is waiting for you</b><span>When the agent needs a confirmation, an answer or a decision, it appears here first.</span></div>`;
  $("#needs-sub").textContent = n ? `${n} ${n === 1 ? "case" : "cases"} paused until you respond. Line Stoppers come first.` : "";
  const badge = $("#needs-n");
  badge.textContent = n || ""; badge.hidden = !n;
  const pill = $("#needs-pill");
  pill.hidden = !n;
  pill.textContent = `${n} need${n === 1 ? "s" : ""} you`;
  $("#feed").innerHTML = inbox.updates.length ? inbox.updates.map(updateLine).join("")
    : `<li class="empty-feed">No agent activity yet. Run a cycle to start.</li>`;
  $("#agent-state").textContent = inbox.updates[0] ? `Last action ${ago(inbox.updates[0].ts)}` : "Idle";
}

$("#needs").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-do]");
  if (!b) return;
  const id = b.closest(".need").dataset.case, act = b.dataset.do;
  if (act === "open") return openCase(id);
  const ok = await busy(b, async () => {
    await api(`/api/cases/${encodeURIComponent(id)}/${act}`, { method: "POST", body: "{}" });
    notify({ title: DONE[act], body: caseName(id), caseId: id });
  });
  if (ok) await refresh();
});
$("#needs").addEventListener("submit", async (e) => {
  const f = e.target.closest("form.question");
  if (!f) return;
  e.preventDefault();
  const answer = f.answer.value.trim();
  if (!answer) return f.answer.focus();
  const id = f.closest(".need").dataset.case;
  const ok = await busy(f.querySelector("button"), () => api(`/api/cases/${encodeURIComponent(id)}/questions/${encodeURIComponent(f.dataset.qid)}`,
    { method: "POST", body: JSON.stringify({ answer }) }));
  if (ok) { notify({ title: "Answer saved", body: `${caseName(id)}: run the agent to act on it.`, caseId: id }); await refresh(); }
});
$("#feed").addEventListener("click", (e) => { const li = e.target.closest("[data-case]"); if (li) openCase(li.dataset.case); });

const plant = () => import("./plant.js");

async function refresh() {
  await Promise.all([loadCases(), loadEvents().catch(() => {}), loadInbox()]);
  plant().then((m) => m.show()).catch((e) => toast(`Globe: ${e.message}`, true));
}

api("/api/meta").then((m) => {
  ui.meta = m;
  if (m.customer) { $("#customer").textContent = sentence(m.customer); $("#customer").hidden = false; }
}).catch(() => {}).then(refresh);
setInterval(() => { loadEvents().catch(() => {}); loadInbox(); api("/api/cases").then(announceNewCases).catch(() => {}); }, 8000);
