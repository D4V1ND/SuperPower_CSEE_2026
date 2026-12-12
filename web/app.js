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
  closed: { title: "Solved cases", short: "Solved", test: (c) => !open(c) },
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
// Run agent only where the agent can work: not on a closed case, not while a person has to act, not while it is already running
const runWhy = (c) => c.state === "closed" ? "This case is closed." : c.state === "awaiting_human" ? "Waiting for a person: decide or answer first." : c.running ? "The agent is running on this case." : "";
function syncRunning(list) {   // Run agent is not pressable while the agent already works on the open case, whoever started it
  const c = ui.selected && list.find((x) => x.case_id === ui.selected);
  const b = document.querySelector('#detail [data-act="run"]');
  if (!c || !b || b.dataset.busy) return;
  const why = runWhy(c);
  b.disabled = !!why;
  if (why) b.parentElement.dataset.tip = why; else delete b.parentElement.dataset.tip;
  b.textContent = c.running ? "Running…" : "Run agent";
}
async function loadCases() {
  try { ui.cases = await api("/api/cases"); ui.error = null; announceNewCases(ui.cases); syncRunning(ui.cases); } catch (e) { ui.error = e.message; }
  renderAttention();
  renderBoard();
}

function renderAttention() {
  const all = ui.cases || [];
  const n = Object.fromEntries(Object.entries(VIEWS).map(([k, v]) => [k, all.filter(v.test).length]));
  const tile = (k, sub, tone = "") => `<button class="tile ${tone} ${ui.view === k ? "on" : ""} ${n[k] ? "" : "zero"}" data-view="${k}" title="${VIEWS[k].title}">
      <span class="n">${ui.cases ? n[k] : "–"}</span><span class="l">${VIEWS[k].title}</span><span class="ls">${VIEWS[k].short}</span><span class="s">${sub}</span></button>`;
  $("#attention").innerHTML =
    tile("active", "Still being chased") +
    tile("stoppers", "Arrive after the Run-out Day", n.stoppers ? "high" : "") +
    tile("drafts", "Waiting for your OK to send", n.drafts ? "accent" : "") +
    tile("human", "Questions and escalations", n.human ? "warn" : "") +
    tile("closed", "Closed with an outcome", n.closed ? "ok" : "");
}

function visibleRows() {
  let rows = (ui.cases || []).filter(VIEWS[ui.view].test);
  if (ui.supplier) rows = rows.filter((c) => c.supplier_id === ui.supplier.id);
  return rows;
}

const hintHtml = (h) => esc(h).replace(/`([^`]+)`/g, "<code>$1</code>");

function renderBoard() {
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
        : `<span>Sync: the Supplier Chaser reads the latest data and opens a case for every Order Line that needs chasing.</span><button class="btn primary" data-run>Sync</button>`}`}</div>`;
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
    else if (dashOpen() && ui.tab === "detail") showTab(ui.backTo || "cases");   // out of a case first, then out of the dashboard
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

// the trace a person reads: plain words, one row per action, lookups grouped, the gate's routine pre-checks left out
const TOOL_WORDS = { case_open: "Opened the case", case_append_inbound: "Reply received", send_email: "Sent email", reply_email: "Replied",
  send_rfq: "Asked for a quote", schedule_followup: "Scheduled a follow-up", cancel_followup: "Cancelled the follow-up",
  audit_note: "Note", review: "Review", escalate_to_human: "Handed to a person", case_update: "Updated the case",
  runner: "Runner", auto_run: "Auto-run", colleague_answer: "Colleague answered", ask_colleague: "Asked a colleague",
  decide: "Decision", draft_email: "Drafted email", followup_tick: "Follow-up due" };
const LOOKUP = /^(get_|list_|check_|compute_|evaluate_|find_)|^case_get$|^audit_log_read$|^get_case_history$/;
function whoSaid(actor = "") {
  if (actor.startsWith("agent:")) return `Agent · ${sentence(actor.slice(6).split("+").map(label).join(" + "))}`;
  if (actor.startsWith("human:")) return actor === "human:buyer" ? "You" : actor.slice(6);
  return { mail_poller: "Inbox", review: "Review", scheduler: "Scheduler" }[actor] || (actor.split(":")[0] === "system" ? "System" : sentence(actor));
}
function noteText(n) {
  if (!n) return "";
  if (/^inbound </.test(n)) return "";                    // a raw Message-ID says nothing to a person
  return n.length > 220 ? n.slice(0, 217) + "…" : n;
}
function traceRows(trace) {
  const rows = [];
  for (const e of trace) {
    if (e.kind === "say") { rows.push({ ts: e.ts, k: "Agent said", d: [esc(e.note)], who: whoSaid(e.actor), cls: "tr-say" }); continue; }
    if (/^allowed:/.test(e.decision || "") && !e.error) continue;   // the gate's pre-check; the call itself follows
    const tool = e.tool || "event", last = rows[rows.length - 1];
    const near = last && Math.abs(Date.parse(e.ts) - Date.parse(last.ts)) < 15000 && last.actor === e.actor;
    if (LOOKUP.test(tool) && !e.error) {
      const what = label(tool.replace(/^(get_|list_|check_|compute_|evaluate_|find_)/, "").replace(/^case_get$/, "case"));
      if (near && last.lookup) { if (!last.what.includes(what)) last.what.push(what); continue; }
      rows.push({ ts: e.ts, actor: e.actor, lookup: true, what: [what], who: whoSaid(e.actor) }); continue;
    }
    const bits = [];
    if (e.state_before !== e.state_after && e.state_after) bits.push(`${esc(STATE[e.state_before] || e.state_before || "new")} → <b>${esc(STATE[e.state_after] || e.state_after)}</b>`);
    if (e.decision && !["transition", "allowed", "error"].includes(e.decision)) bits.push(esc(e.decision.length > 40 ? e.decision : label(e.decision)));
    const n = noteText(e.note); if (n) bits.push(`“${esc(n)}”`);
    if (e.error) bits.push(`<span class="err">${esc(label(e.error))}</span>`);
    if (near && last.tool === tool && !last.err && !e.error) {   // the same action logged twice: keep one row with what is new
      for (const b of bits) if (!last.d.includes(b)) last.d.push(b);
      continue;
    }
    rows.push({ ts: e.ts, actor: e.actor, tool, k: TOOL_WORDS[tool] || sentence(label(tool)), d: bits, who: whoSaid(e.actor),
      err: !!e.error, cls: `${e.actor?.startsWith("human") ? "tr-human" : ""} ${e.error ? "tr-err" : ""}` });
  }
  return rows.map((r) => r.lookup ? { ...r, k: "Looked up", d: [esc(r.what.join(", "))], cls: "tr-look" } : r);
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
      <button type="button" class="back-link" data-back aria-label="Back to where this case was opened from"><svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true"><path d="M8.5 3L4.5 7l4 4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>${ui.backTo === "overview" ? "Your tasks" : ui.backTo === "places" ? "Locations" : ui.backTo === "money" ? "Money" : ui.backTo === "data" ? "Data" : "All cases"}</button>
      <div class="crumbs">${c.order_number ? `Order ${esc(c.order_number)}${c.line_number ? `/${esc(c.line_number)}` : ""} · ` : ""}${rank ? `Chase Priority #${rank} · ` : ""}${esc(c.case_id)} · ${esc(label(c.bundle))}</div>
      <h2>${esc(s?.name || c.supplier_id)}<span class="sep">/</span><span class="part">${esc(c.part_name || c.part_id || "")}</span></h2>
      <div class="meta">${triggerChip(c)}${stateTag(c)}${tries(c.followup_attempts)}
        ${c.next_check_at ? `<span class="muted">next check ${fmtTime(c.next_check_at)}</span>` : ""}
        ${c.need_date ? `<span class="muted">needed by ${fmtDate(c.need_date)}</span>` : ""}</div>
      <div class="controls">
        <span class="tipwrap" ${runWhy(c) ? `data-tip="${esc(runWhy(c))}"` : ""}><button class="btn primary" data-act="run" ${runWhy(c) ? "disabled" : ""}>${c.running ? "Running…" : "Run agent"}</button></span>
        <button class="btn" data-act="takeover" ${closed || c.state === "awaiting_human" ? "disabled" : ""}>Take over</button>
        <button class="btn ghost" data-act="close" ${closed ? "disabled" : ""}>Close case</button>
        <label class="auto" title="On: the agent runs this case by itself whenever it has something to do (new case or a Supplier reply). It still stops for your approval or decision.">
          <input type="checkbox" role="switch" data-auto ${c.auto_run ? "checked" : ""} ${closed ? "disabled" : ""}>
          <span class="sw" aria-hidden="true"></span><span>Auto-run</span>
        </label>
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

    ${section("Thread", messages.filter((m) => m.status !== "draft").length, messages.some((m) => m.status !== "draft") ? `<div class="thread">${messages.filter((m) => m.status !== "draft").map((m) => `
      <article class="msg ${esc(m.direction)} ${ui.justSent && m.message_id === newestOut ? "sent-in" : ""}" id="msg-${esc(m.message_id)}">
        <div class="mhead"><span class="dir ${esc(m.direction)}">${m.contact ? (m.direction === "out" ? "Asked colleague" : "Colleague answer") : m.direction === "out" ? "Sent" : "Reply"}</span>
          <span class="subj">${esc(m.subject)}</span><span class="muted">${fmtTime(m.at)}</span>
          <span class="addr">${esc(m.contact ? `${m.direction === "out" ? "to" : "from"} ${m.contact.name}, ${m.contact.role}`
            : m.direction === "out" ? `to ${s?.email || m.supplier_id}${m.approved_by ? ` · approved by ${m.approved_by}` : ""}` : `from ${s?.name || m.supplier_id}`)}</span></div>
        ${bodyHtml(m.body_text)}
        ${m.classification ? `<div class="read"><span class="tag">Agent read</span><span>${esc(label(m.classification.category))}</span>${Object.entries(m.classification.extracted || {})
          .filter(([, v]) => v != null && v !== false && typeof v !== "object").map(([k, v]) => `<span>${esc(label(k))} <b>${esc(v === true ? "yes" : v)}</b></span>`).join("")}</div>` : ""}
      </article>`).join("")}</div>` : empty(closed ? "No emails on this case." : "No emails yet. Run the agent to write the first chase."))}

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

    ${(() => { const rows = traceRows(trace); return section("Agent trace", rows.length, rows.length ? `<ol class="trace">${rows.map((r) =>
      `<li class="${r.cls || ""}"><span class="t">${fmtTime(r.ts)}</span><span class="k">${esc(r.k)}</span><span class="d">${r.d.join(" · ")}${r.d.length ? " · " : ""}<span class="who">${esc(r.who)}</span></span></li>`).join("")}</ol>`
      : empty("The agent has not worked on this case yet.")); })()}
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

$("#detail").addEventListener("change", async (e) => {
  const t = e.target.closest("[data-auto]");
  if (!t) return;
  try {
    await api(`/api/cases/${encodeURIComponent(ui.selected)}/auto`, { method: "POST", body: JSON.stringify({ on: t.checked }) });
    toast(t.checked ? "Auto-run on: the agent takes it from here" : "Auto-run off: run the agent yourself");
    refresh();
  } catch (err) { t.checked = !t.checked; toast(err.message, true); }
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
  btn.disabled = true; btn.dataset.busy = "1";
  const t = btn.textContent;
  if (btn.id === "run") btn.textContent = "Syncing…";
  else if (btn.dataset.act === "run") btn.textContent = "Running…";
  if (btn.dataset.act === "approve") btn.textContent = "Sending…";
  try { await fn(); return true; } catch (e) { toast(e.message, true); return false; } finally { delete btn.dataset.busy; btn.disabled = false; btn.textContent = t; }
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

// ---- money: what a stopped line costs, how reliably Suppliers deliver, what Parts cost ------------------
const money = (v, cur, digits = 0) => v == null ? "–" : cur
  ? Number(v).toLocaleString("en-GB", { style: "currency", currency: cur, maximumFractionDigits: digits, minimumFractionDigits: digits })
  : Number(v).toLocaleString("en-GB", { maximumFractionDigits: digits });
const month = (iso) => iso ? new Date(iso.slice(0, 10) + "T12:00:00").toLocaleDateString("en-GB", { month: "short", year: "numeric" }) : "–";
const pct = (a, b) => b ? Math.round((100 * a) / b) : null;
const signed = (x) => x == null ? "" : `${x > 0 ? "+" : ""}${x}%`;

// one step line per Supplier, price over time; the title lists every step for hover and screen readers
function priceLine(steps, today) {
  const t = (d) => new Date(d).getTime(), x0 = t(steps[0].date), x1 = Math.max(t(today), x0 + 1);
  const ps = steps.map((s) => s.price), lo = Math.min(...ps), hi = Math.max(...ps), W = 120, H = 22;
  const X = (d) => 2 + ((t(d) - x0) / (x1 - x0)) * (W - 4), Y = (p) => hi === lo ? H / 2 : H - 3 - ((p - lo) / (hi - lo)) * (H - 6);
  const pts = steps.flatMap((s, i) => [...(i ? [[X(s.date), Y(steps[i - 1].price)]] : []), [X(s.date), Y(s.price)]]).concat([[W - 2, Y(ps.at(-1))]]);
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img"><title>${esc(steps.map((s) => `${fmtDate(s.date)}: ${s.price}`).join(", "))}</title>
    <polyline points="${pts.map((p) => p.map((v) => v.toFixed(1)).join(",")).join(" ")}"/></svg>`;
}

async function loadSettings() {
  const box = $("#settings");
  let s;
  try { s = await api("/api/settings"); } catch (e) {
    box.innerHTML = `<div class="state-msg"><b>Could not load the settings</b><span>${esc(e.message)}</span></div>`; return;
  }
  box.innerHTML = `<header class="d-head"><div class="crumbs">How the agent signs and where its data comes from</div><h2>Settings</h2></header>
    <form class="settings">
      <section class="mtile"><h3>Personal</h3>
        <label>Agent name<input name="agent_name" value="${esc(s.agent_name)}" placeholder="Supplier Chaser" autocomplete="off">
          <small>How the agent signs its emails to your colleagues.</small></label>
        <label>Signature<textarea name="signature" rows="4" placeholder="${esc(s.agent_name || s.sender || "Your name\nProcurement, Your Company")}">${esc(s.signature)}</textarea>
          <small>The lines under “Kind regards,” in every email to Suppliers. Empty: the agent name, else the sending address.</small></label>
        <div class="ro">Sends from <b>${esc(s.sender || "no address set")}</b></div>
      </section>
      <section class="mtile"><h3>Integrations</h3>
        <label>Data API address<input name="DATA_API_URL" type="url" value="${esc(s.DATA_API_URL)}" autocomplete="off" required>
          <small>Where your orders, stock and Supplier files come from. The app reads <code>/api/v1/files</code> there and refreshes every few minutes.</small></label>
        <label>API token<input name="LIO_TOKEN" type="password" placeholder="${s.LIO_TOKEN_set ? "Saved. Leave empty to keep it" : "Not set"}" autocomplete="new-password">
          <small>Sent as a Bearer token. It is stored on this computer and never shown again.</small></label>
        <div class="srow"><button type="button" class="btn" data-do="test">Test connection</button><span class="muted" id="test-out" role="status"></span></div>
      </section>
      <div class="srow"><button class="btn primary">Save settings</button></div>
    </form>`;
  const form = box.querySelector("form");
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try { await api("/api/settings", { method: "PUT", body: JSON.stringify(Object.fromEntries(new FormData(form))) }); }
    catch (e) { toast(e.message, true); return; }
    toast("Settings saved. The next email and data refresh use them."); loadSettings();
  });
  form.querySelector("[data-do=test]").addEventListener("click", async () => {
    const out = $("#test-out"); out.textContent = "Testing the saved settings…";
    const r = await api("/api/settings/test", { method: "POST" }).catch((e) => ({ ok: false, error: e.message }));
    out.textContent = r.ok ? `Connected: ${r.files} files` : `Failed: ${r.error}`;
  });
}

async function loadMoney() {
  const box = $("#money");
  box.innerHTML = detailSkeleton();
  let d;
  try { d = await api("/api/money"); } catch (e) {
    box.innerHTML = `<div class="state-msg"><b>Could not load the money view</b><span>${esc(e.message)}</span></div>`; return;
  }
  const lines = d.lines.filter((l) => l.per_day != null), cur = lines[0]?.currency;
  const total = lines.every((l) => l.currency === cur) ? lines.reduce((s, l) => s + l.per_day, 0) : null;
  const lineTile = (l) => {
    const o = l.first_out, r = o ? runOutRisk(o.run_out_day, o.line_stopper) : "none", dd = o ? daysTo(o.run_out_day) : null;
    return `<div class="mtile">
      <div class="ml">${esc(l.line || l.product_id)} <span class="muted">${esc(l.name || l.product_id)}</span></div>
      <div class="mv">${money(l.per_day, l.currency)}<small> / day</small></div>
      <div class="ms">${num(l.units_per_day)} pumps × ${money(l.unit_cost, l.currency, 2)}</div>
      ${o ? `<div class="mo risk-${r}">${o.line_stopper ? "Line Stopper: " : "First to run out: "}${esc(o.name || o.part_id)}, ${fmtDate(o.run_out_day)}${dd != null ? ` (${dd} d)` : ""}</div>` : ""}
    </div>`;
  };
  const supRow = (s) => {
    const p = pct(s.on_time, s.delivered);
    return `<div class="bar mrel" title="${esc(`${s.on_time} of ${s.delivered} delivered Order Lines arrived complete by the requested date`)}">
      <div class="t"><span class="name">${esc(s.name)}</span><span class="num"><b>${p == null ? "–" : p + "%"}</b> on time <span class="muted">${s.on_time} of ${s.delivered}</span></span></div>
      <div class="track">${p != null ? `<div class="fill" style="width:${Math.max(2, p)}%"></div>` : ""}</div>
      <div class="msub">${s.avg_days_late != null ? `Late ones averaged ${s.avg_days_late} d` : "Never late"}${s.slipping ? ` · <span class="risk-medium">${s.slipping} open line${s.slipping === 1 ? "" : "s"} promised ${s.avg_slip_days} d later than asked</span>` : ""} · since ${month(s.since)}</div>
    </div>`;
  };
  const partRow = (p) => {
    const r = runOutRisk(p.run_out_day, p.line_stopper), dd = daysTo(p.run_out_day);
    const sole = p.suppliers.length === 1;
    return `<div class="mpart">
      <div class="mph"><span class="name">${esc(p.name || p.part_id)}</span>
        <span class="num">${p.run_out_day ? `<b class="risk-${r}">${fmtDate(p.run_out_day)}</b> <span class="muted">${dd} d</span>` : `<span class="muted">covered</span>`}</span></div>
      ${p.suppliers.map((s) => {
        const late = s.lead_days != null && dd != null && s.lead_days > dd;
        return `<div class="msup">
          <span class="a">${esc(s.name)}</span>
          ${priceLine(s.steps, d.today)}
          <span class="b"><b>${money(s.price, s.currency, 2)}</b> ${s.change_pct ? `<span class="${s.change_pct > 0 ? "risk-medium" : ""}">${signed(s.change_pct)}</span>` : `<span class="muted">no change</span>`}<small>since ${month(s.since)}</small></span>
          <span class="c">${s.lead_days != null ? `${s.lead_days} d lead` : "–"}<small class="${late ? "risk-high" : ""}">${dd == null || s.lead_days == null ? "" : late ? "a new order lands after run-out" : "a new order lands in time"}</small></span>
        </div>`; }).join("")}
      ${sole ? `<div class="msub">Only one Supplier on record: no backup if it slips.</div>` : ""}
    </div>`;
  };
  const assumed = d.parts.some((p) => p.suppliers.some((s) => s.currency_assumed));
  box.innerHTML = `<div class="detail money">
    <header class="d-head"><div class="crumbs">From the Claims since ${month(d.suppliers.reduce((a, s) => !a || s.since < a ? s.since : a, null))}</div><h2>Money</h2>
      <div class="meta muted">What a stopped line costs, how reliably Suppliers deliver, and what each Part has cost.</div></header>
    ${d.hint ? `<div class="alert soft">${hintHtml(d.hint)}</div>` : ""}
    ${section("What a stopped line costs", null, lines.length ? `<div class="mtiles">${lines.map(lineTile).join("")}</div>
      ${total != null ? `<div class="msub">${money(total, cur)} a day if every line stops. Standard cost, the cost to build a pump; selling price and margin are not in the data.</div>` : ""}`
      : empty("No standard cost per product found in the data."))}
    ${section("How reliably Suppliers deliver", null, d.suppliers.length ? d.suppliers.map(supRow).join("")
      : empty("No delivered Order Lines yet."), `<span class="muted">On time: complete by the requested date</span>`)}
    ${section("What each Part costs, by Supplier", null, d.parts.length ? d.parts.map(partRow).join("")
      + (assumed ? `<div class="msub">Older order lines carry no currency; they are shown in the one currency the same Supplier uses for that Part.</div>` : "")
      : empty("No priced Order Lines yet."), `<span class="muted">Earliest Run-out Day first</span>`)}
  </div>`;
}

// ---- top bar -------------------------------------------------------------
// the top-right ticker rolls through the latest automated tasks, one line at a time
const tick = { items: [], i: 0, timer: null, paused: false };
const tickKey = (e) => `${e.ts}|${e.tool}|${e.case_id}`;
function tickHtml(e, n, total) {
  const what = TOOL_WORDS[e.tool] || sentence(label(e.tool || e.decision || "event"));
  return `<span class="k">${esc(what)}</span>${e.case_id ? `<span class="cid">${esc(e.case_id)}</span>` : ""}` +
    `<span class="muted">${esc(whoSaid(e.actor))} · ${ago(e.ts)}</span>${total > 1 ? `<span class="n">${n}/${total}</span>` : ""}`;
}
function showTick(i, animate) {
  const stage = $("#ticker .stage");
  if (!stage || !tick.items.length) return;
  tick.i = (i + tick.items.length) % tick.items.length;
  const e = tick.items[tick.i], line = document.createElement("span");
  line.className = "line"; line.dataset.case = e.case_id || ""; line.innerHTML = tickHtml(e, tick.i + 1, tick.items.length);
  const old = [...stage.children];
  stage.appendChild(line);
  if (!animate || matchMedia("(prefers-reduced-motion: reduce)").matches) { old.forEach((o) => o.remove()); return; }
  line.classList.add("in");
  old.forEach((o) => { o.classList.add("out"); o.addEventListener("animationend", () => o.remove(), { once: true }); });
}
async function loadEvents() {
  const ev = await api("/api/events?limit=20");
  const items = ev.filter((e) => !/^allowed:/.test(e.decision || "") && !LOOKUP.test(e.tool || "")).slice(0, 8);
  const t = $("#ticker");
  t.title = items.map((x) => `${fmtTime(x.ts)}  ${TOOL_WORDS[x.tool] || label(x.tool)}  ${x.case_id || ""}  (${whoSaid(x.actor)})`).join("\n");
  if (!items.length) { clearInterval(tick.timer); tick.timer = null; t.classList.remove("live"); t.innerHTML = `<span class="muted">No agent activity yet</span>`; return; }
  const same = items.length === tick.items.length && items.every((e, k) => tickKey(e) === tickKey(tick.items[k]));
  const fresh = tick.items.length && tickKey(items[0]) !== tickKey(tick.items[0]);
  tick.items = items;
  if (!t.querySelector(".stage")) { t.classList.add("live"); t.innerHTML = `<span class="stage"></span>`; showTick(0, false); }
  else if (fresh) showTick(0, true);                       // something new happened: show it now
  else if (!same) showTick(tick.i, false);                 // times moved on: refresh the line in place
  if (!tick.timer) tick.timer = setInterval(() => { if (!tick.paused && !document.hidden) showTick(tick.i + 1, true); }, 3600);
}

$("#run").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/sync", { method: "POST" });
  notify({ title: "Synced", tone: "ok", body: r.opened ? `${r.opened} new case${r.opened === 1 ? "" : "s"} opened from the latest data.` : "The data is up to date." });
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
  for (const p of ["overview", "places", "cases-pane", "detail", "money", "data", "settings"]) $("#" + p).hidden = p !== (name === "cases" ? "cases-pane" : name);
  if (name === "data") loadData();
  if (name === "money") loadMoney();
  if (name === "settings") loadSettings();
  setDash(true);
}
$("#menu").addEventListener("click", () => (dashOpen() ? setDash(false) : showTab(ui.tab)));
$("#dash-close").addEventListener("click", () => setDash(false));
$("#home").addEventListener("click", async () => {   // home: back to the globe; already there, refresh the page
  const zoomed = await plant().then((m) => m.isZoomed()).catch(() => false);
  if (!dashOpen() && !zoomed) return location.reload();   // on the globe: a real refresh (the header no longer animates in, so nothing jumps)
  setDash(false); plant().then((m) => m.home()).catch(() => {});
});
$("#needs-pill").addEventListener("click", () => showTab("overview"));
$("#ticker").addEventListener("mouseenter", () => (tick.paused = true));
$("#ticker").addEventListener("mouseleave", () => (tick.paused = false));
$("#ticker").addEventListener("click", (e) => { const id = e.target.closest(".line")?.dataset.case; if (id) openCase(id); });
document.querySelectorAll(".view").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

// ---- inbox: what the agent needs from the person, and what it did --------
let inbox = { needs: [], updates: [] };
const KIND = {
  approval: { title: "Confirm before it is sent", tone: "accent" },
  decision: { title: "Your decision is needed", tone: "high" },
  question: { title: "Your answer is needed", tone: "warn" },
  escalation: { title: "Your decision is needed", tone: "high" },
  handover: { title: "Handed to you", tone: "high" },
};
// One question form; options come as native suggestions on the answer field.
const qForm = (q) => `<form class="question" data-qid="${esc(q.qid)}"><label>${esc(q.text)}</label>
      <div class="qrow"><input name="answer" placeholder="Your answer" autocomplete="off" ${(q.options || []).length ? `list="o-${esc(q.qid)}"` : ""}><button class="btn primary">Send answer</button></div>
      ${(q.options || []).length ? `<datalist id="o-${esc(q.qid)}">${q.options.map((o) => `<option value="${esc(o)}">`).join("")}</datalist>` : ""}</form>`;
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
  const k = KIND[n.handover ? "handover" : kind] || KIND.escalation, e = n.escalation;
  const d = daysTo(n.run_out_day);
  const facts = [orderRef(n), n.line_stopper ? `<span class="risk-high">Line Stopper</span>` : "",
    n.run_out_day ? `Run-out ${fmtDate(n.run_out_day)}${d != null ? ` (${d} d)` : ""}` : ""].filter(Boolean).join(" · ");
  let body = "", foot = "";
  if (kind === "approval") {
    body = `<div class="draft"><b>${esc(n.draft.subject || "(no subject)")}</b><p>${esc(clamp(splitBody(n.draft.body).english || splitBody(n.draft.body).native))}</p></div>`;
    foot = `<button class="btn primary" data-do="approve">Approve and send</button>`;
  } else if (kind === "question" && (n.questions || []).length) {
    body = (n.questions || []).map(qForm).join("");
  } else if (!e) {
    const raw = String(n.note || "").trim(), why = raw.replace(/^agent \S+ made no progress:\s*/i, "").trim();   // drop the raw agent name; keep what it found
    body = `<p class="dnote">${why ? `${why !== raw ? "The agent paused: " : ""}${esc(clamp(why, 480))}` : "The agent is waiting on you. Open the case to see why."}</p>`
      + (n.pause_key ? qForm({ qid: n.pause_key, text: "Tell the agent what to do next (or reply 2 to close)" }) : "");
  } else {
    body = `${e?.brief ? `<p class="brief">${esc(clamp(e.brief, 520))}</p>` : ""}
      ${(e?.options || []).map((o) => `<button class="opt ${o.key === e.recommended ? "rec" : ""}" data-do="decide" data-opt="${esc(o.key)}"><b>${esc(o.label)}</b>${o.key === e.recommended ? `<span class="tagr">Agent recommends</span>` : ""}<span>${esc(o.consequence)}</span></button>`).join("")}
      <form class="own" data-own><label for="own-${esc(n.case_id)}">Or tell the agent what to do instead</label>
        <textarea id="own-${esc(n.case_id)}" name="answer" rows="3" placeholder="Write your own option" maxlength="1500"></textarea>
        <button class="btn primary">Send</button></form>
      ${!n.asked && e?.owner ? `<div class="muted owner">Needs ${esc(label(e.owner))}${e.reason ? ` · ${esc(label(e.reason))}` : ""}</div>` : ""}`;
  }
  if (kind !== "question" && (n.questions || []).length) body += n.questions.map(qForm).join("");   // everything open, on one card
  if (n.handover) {   // the headline stays visible; what is known so far folds away so the card stays short
    const [first, ...rest] = String(n.handover).split("\n");
    body = `<p class="dnote">${esc(first)}</p>`
      + (rest.length ? `<details class="known"><summary>What is known so far</summary><p class="dnote">${esc(rest.join("\n").trim())}</p></details>` : "") + body;
  }
  else if (n.round && n.round <= n.cap) body += `<div class="muted owner">Question ${n.round} of ${n.cap} to people${n.default ? ` · with no reply by ${esc(n.default.due)}: ${esc(n.default.label)}` : ""}</div>`;
  if (n.asked) body += `<div class="muted owner">Emailed to ${esc(n.asked)}: their reply acts on it, or act here</div>`;
  return `<article class="need ${k.tone}" data-case="${esc(n.case_id)}">
    <header><span class="kind">${k.title}</span><span class="when">${n.since ? ago(n.since) : ""}</span></header>
    <h3>${esc(n.supplier_name || n.supplier_id)}<span class="sep">/</span><span class="part">${esc(n.part_name || "")}</span></h3>
    ${facts ? `<div class="nfacts">${facts}</div>` : ""}${body}
    <footer>${foot}<button class="btn ghost" data-do="open">Open case</button></footer></article>`;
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
}

$("#needs").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-do]");
  if (!b) return;
  const id = b.closest(".need").dataset.case, act = b.dataset.do;
  if (act === "open") return openCase(id);
  const ok = await busy(b, async () => {
    const r = await api(`/api/cases/${encodeURIComponent(id)}/${act}`, { method: "POST", body: JSON.stringify({ option: b.dataset.opt }) });
    notify(act === "approve" ? { title: DONE.approve, body: caseName(id), caseId: id }
      : r.state === "closed" ? { title: "Decided: case closed", body: caseName(id), caseId: id }
      : { title: "Decision saved", body: `${caseName(id)}: back to the agent. Run it to act on your choice.`, caseId: id });
  });
  if (ok) await refresh();
});
$("#needs").addEventListener("submit", async (e) => {
  const own = e.target.closest("form.own");
  if (own) {
    e.preventDefault();
    const answer = own.answer.value.trim();
    if (!answer) return own.answer.focus();
    const id = own.closest(".need").dataset.case;
    const done = await busy(own.querySelector("button"), () => api(`/api/cases/${encodeURIComponent(id)}/decide`, { method: "POST", body: JSON.stringify({ answer }) }));
    if (done) { notify({ title: "Your instruction is saved", body: `${caseName(id)}: back to the agent. Run it to act on it.`, caseId: id }); await refresh(); }
    return;
  }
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

const plant = () => import("./plant.js");

async function refresh() {
  await Promise.all([loadCases(), loadEvents().catch(() => {}), loadInbox()]);
  plant().then((m) => m.show()).catch((e) => toast(`Globe: ${e.message}`, true));
}

api("/api/meta").then((m) => {
  ui.meta = m;
  if (m.customer) { $("#customer").textContent = sentence(m.customer); $("#customer").hidden = false; }
}).catch(() => {}).then(refresh);
setInterval(() => { loadEvents().catch(() => {}); loadInbox(); }, 8000);
setInterval(() => { api("/api/cases").then((l) => { announceNewCases(l); ui.cases = l; syncRunning(l); }).catch(() => {}); }, 3000);
