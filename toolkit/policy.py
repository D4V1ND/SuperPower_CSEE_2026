"""Policy gates for ToolManager.call (doc 06 section 5).

Each gate is a plain function `gate(g: GateCtx) -> Verdict` and is testable alone.
Fixed order (GATES): membership, side_effect, known_supplier, registered_sender, financial,
idempotency. Gate 7 (audit) is written by the manager around the pipeline.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

SIDE_EFFECT_ORDER = {"read": 0, "write": 1, "external_send": 2, "commit": 3}

MAIL_TOOLS = {"send_email", "reply_email", "draft_email"}
SUPPLIER_TOOLS = {"send_email", "draft_email", "send_rfq", "reply_email"}
IDEMPOTENT_TOOLS = {"send_email", "reply_email", "send_rfq", "escalate_to_human"}
FINANCIAL_TEMPLATES = {"accept", "counter"}
# Keys in EmailFacts.values that would offer or change a number. Restating uses
# ordered_price / contract_price / agreed_* / qty, which stay allowed.
FINANCIAL_VALUE_KEYS = {
    "new_price", "counter_price", "offered_price", "target_price", "proposed_price", "price_offer",
    "new_quantity", "counter_quantity", "payment_terms", "new_payment_terms", "discount", "new_supplier",
}
FINANCIAL_CASE_OUTCOMES = {"conditions_accepted", "alternative_supplier_committed"}
FINANCIAL_TEXT = re.compile(
    r"\b(we accept|we agree to|accept(ed)? your (price|offer|terms)|we (can )?offer|counter[- ]?offer|"
    r"our counter|we propose a (new )?price|place (the |an )?order|switch(ing)? (to )?(another )?supplier|"
    r"payment terms? (of|to)|akzeptieren|wir nehmen .{0,20}an|gegenangebot)\b", re.I)


# ---- verdicts ------------------------------------------------------------------------------
@dataclass(frozen=True)
class Verdict:
    kind: str                         # allow | block | approval | dedup
    gate: str = ""
    code: str = ""                    # ErrorCode value for block / approval
    message: str = ""
    hint: str = ""
    stored: Any = None                # dedup: stored result

    @property
    def final(self) -> bool:
        return self.kind != "allow"

    def to_error(self) -> dict:
        return {"ok": False, "error": self.code, "message": self.message,
                "retryable": False, "hint": self.hint, "gate": self.gate}


ALLOW = Verdict("allow")


def Block(gate: str, code: str, message: str, hint: str = "") -> Verdict:
    return Verdict("block", gate, code, message, hint)


def Approval(gate: str, message: str, hint: str = "Call escalate_to_human; a person decides.") -> Verdict:
    return Verdict("approval", gate, "needs_approval", message, hint)


@dataclass
class GateCtx:
    bundle: Any                       # needs .names() and .policy
    tool: Any                         # needs .name and .side_effect
    args: dict
    case_id: str
    agent_id: str
    claims_db: Any = None
    case_db: Any = None
    config: dict = field(default_factory=dict)
    key: str | None = None
    round: int = 1
    sender: str | None = None         # set by gate_registered_sender
    approval: int | None = None       # set by gate_financial when a person's approval lets this email through


# ---- small db helpers ----------------------------------------------------------------------
def _one(db, sql: str, params: tuple = ()):
    if db is None:
        return None
    try:
        return db.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None


def supplier_known(claims_db, supplier_id: Any) -> bool:
    return bool(supplier_id) and _one(claims_db, "SELECT 1 FROM supplier WHERE supplier_id=?", (supplier_id,)) is not None


def case_candidates(case_db, case_id: str) -> set[str]:
    if case_db is None:
        return set()
    try:
        return {r[0] for r in case_db.execute("SELECT supplier_id FROM case_candidate WHERE case_id=?", (case_id,))}
    except sqlite3.Error:
        return set()


def sent_count(case_db, case_id: str) -> int:
    r = _one(case_db, "SELECT COUNT(*) FROM message WHERE case_id=? AND direction='out' AND status='sent'", (case_id,))
    return int(r[0]) if r else 0


def rfqs_sent_count(case_db, case_id: str) -> int:
    r = _one(case_db, "SELECT COUNT(*) FROM case_candidate WHERE case_id=? AND status<>'proposed'", (case_id,))
    return int(r[0]) if r else 0


def followup_round(case_db, case_id: str) -> int:
    """round = followup_attempts + 1: a real follow-up (schedule_followup bumps attempts) is a new key,
    a retry of the same call is not."""
    r = _one(case_db, 'SELECT followup_attempts FROM "case" WHERE case_id=?', (case_id,))
    return (int(r[0]) if r and r[0] is not None else 0) + 1


def registered_senders(config: dict) -> list[str]:
    out = []
    for s in (config or {}).get("registered_senders") or []:
        if isinstance(s, dict):
            s = s.get("address") or s.get("email")
        if isinstance(s, str) and "@" in s:
            out.append(s)
    return out


# ---- financial guard (pure) ----------------------------------------------------------------
def financial_violation(tool: str, args: dict) -> str | None:
    """Return a reason if the call accepts, counters or changes price, spend, payment terms or
    supplier; None if it only restates the Agreed Terms or chases dates."""
    if tool in ("reply_email", "send_email", "draft_email"):
        tpl = str(args.get("template") or "").lower()
        if tpl in FINANCIAL_TEMPLATES:
            return f"template '{tpl}' accepts or counters terms"
        facts = args.get("facts") or {}
        values = facts.get("values") if isinstance(facts, dict) else getattr(facts, "values", None)
        for k in (values or {}):
            if str(k).lower() in FINANCIAL_VALUE_KEYS:
                return f"facts.values['{k}'] offers or changes a financial term"
        texts = [args.get("note"), args.get("body_override")]
        if isinstance(facts, dict):
            texts += [facts.get("ask")]
        for t in texts:
            if isinstance(t, str) and FINANCIAL_TEXT.search(t):
                return "text contains accept or counter language"
    if tool == "case_update":
        oc = str(args.get("outcome") or "")
        if oc in FINANCIAL_CASE_OUTCOMES:
            return f"closing with outcome '{oc}' commits money"
    return None


# ---- gates ---------------------------------------------------------------------------------
def gate_membership(g: GateCtx) -> Verdict:
    """1. Tool must be in the bundle; case_id in args must match the connection."""
    if g.tool.name not in g.bundle.names():
        return Block("bundle_membership", "not_allowed", f"{g.tool.name} is not in bundle {g.bundle.name}",
                     "Use only the tools listed for your bundle, or call escalate_to_human.")
    if g.args.get("case_id") not in (None, g.case_id) or g.args.get("agent_id") not in (None, g.agent_id):
        return Block("bundle_membership", "not_allowed", "case_id does not match this connection",
                     "You can only act on your own case.")
    return ALLOW


def gate_side_effect(g: GateCtx) -> Verdict:
    """2. Tool side effect must be at or below the bundle ceiling; commits never run."""
    se = g.tool.side_effect
    ceiling = g.bundle.policy.get("max_side_effect", "read")
    if se == "commit" or SIDE_EFFECT_ORDER[se] > SIDE_EFFECT_ORDER[ceiling]:
        return Block("side_effect", "not_allowed", f"{g.tool.name} ({se}) exceeds the ceiling '{ceiling}'",
                     "Use escalate_to_human for anything beyond your ceiling.")
    if g.tool.name == "case_update" and g.args.get("outcome") == "alternative_supplier_committed":
        return Block("side_effect", "not_allowed", "a supplier switch is a commit, only a human closes it",
                     "Use escalate_to_human.")
    return ALLOW


def gate_known_supplier(g: GateCtx) -> Verdict:
    """3. Only known suppliers (rows of the supplier table); RFQ only to case candidates."""
    name = g.tool.name
    if name not in SUPPLIER_TOOLS:
        return ALLOW
    hint = "Only suppliers in the supplier table can be contacted. Escalate instead."
    if name in ("send_email", "draft_email"):
        sid = g.args.get("supplier_id")
        if not sid:
            return Block("known_supplier", "invalid_input", "supplier_id is required", "Pass a supplier_id.")
        if not supplier_known(g.claims_db, sid):
            return Block("known_supplier", "unknown_supplier", f"{sid} is not a known supplier", hint)
    elif name == "send_rfq":
        ids = list(g.args.get("candidate_supplier_ids") or [])
        if not ids:
            return Block("known_supplier", "invalid_input", "candidate_supplier_ids is required", "Pass candidates.")
        cands = case_candidates(g.case_db, g.case_id)
        for sid in ids:
            if not supplier_known(g.claims_db, sid):
                return Block("known_supplier", "unknown_supplier", f"{sid} is not a known supplier", hint)
            if sid not in cands:
                return Block("known_supplier", "unknown_supplier", f"{sid} is not on this case's candidate list",
                             "Attach candidates with case_attach_candidates first.")
    elif name == "reply_email":
        ref = g.args.get("in_reply_to")
        row = _one(g.case_db, "SELECT supplier_id, direction FROM message WHERE case_id=? AND "
                              "(message_id=? OR channel_msg_id=?)", (g.case_id, ref, ref))
        if row is None or row[1] != "in" or not supplier_known(g.claims_db, row[0]):
            return Block("known_supplier", "unknown_supplier",
                         "in_reply_to is not an inbound message from a known supplier in this case", hint)
    return ALLOW


def gate_registered_sender(g: GateCtx) -> Verdict:
    """4. external_send tools need a registered sender, chosen here, never by the agent."""
    if g.tool.side_effect != "external_send":
        return ALLOW
    senders = registered_senders(g.config)
    if not senders:
        return Block("registered_sender", "not_allowed", "no registered sender configured",
                     "Escalate; mail cannot go out. (audit alert)")
    g.sender = senders[0]
    return ALLOW


SAFE_OPTION = re.compile(r"\b(hold|keep|reject|decline|close|rewrite|don.?t send|do not send|no change|stay)\b|^no\b", re.I)
RISKY_OPTION = re.compile(r"\baccept|\bapprov|\bpay|\bspend|\bplace (an |the )?order|\bnew order|\bair\b|freight|expedit|"
                          r"premium|\bswitch|alternat|\brfq|\bquot|\bcost|\bbudget|\bcommit|\bnew\b|\bbuy|purchas|"
                          r"\border|\bsend|supplier|distributor|\bspot\b", re.I)


def safe_default(options: list | None) -> dict | None:
    """The option a person gets when they do not reply to the last question: keep the current terms or close. Never
    one with figures (terms) or money words: silence approves nothing financial.
    ponytail: read from the option's key and label; give options an explicit safe flag if this misfires."""
    for o in options or []:
        o = o if isinstance(o, dict) else o.model_dump()
        text = f"{o.get('key', '')} {o.get('label', '')}"
        if not o.get("terms") and SAFE_OPTION.search(text) and not RISKY_OPTION.search(text):
            return o
    return None


PRICE_KEYS = {"new_price", "new_unit_price", "offered_price", "proposed_price", "price_offer", "accepted_price", "unit_price"}
QTY_KEYS = {"new_quantity", "accepted_quantity"}
NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ][\d:]+Z?)?\b")
CURRENCY = re.compile(r"\b(?:EUR|USD|CNY|RMB|GBP|JPY|CHF|PLN|KRW|INR|CZK|HUF|SEK)\b|[€$£¥₹₩]", re.I)
CUR_SIGN = {"EUR": ("€",), "USD": ("$",), "GBP": ("£",), "CNY": ("¥", "RMB"), "JPY": ("¥",), "INR": ("₹",), "KRW": ("₩",)}


def _nums(text: str) -> list[set]:
    """Each number in the text with its readings: 37,500 as 37500 and as 37.5 (1,234.5 or 1.234,5)."""
    out = []
    for t in NUMBER.findall(text or ""):
        out.append(set())
        for s in (t.replace(",", ""), t.replace(".", "").replace(",", "."), t.replace(",", ".")):
            try:
                out[-1].add(Decimal(s))
            except InvalidOperation:
                pass
    return out


def approval_for(case_db, case_id: str, values: dict, texts: list) -> int | None:
    """The case's unspent approval when this email carries exactly its figures: every price or quantity in
    facts.values equals the approved one (at least one is there), no other financial key, and the free text names
    no number that is not approved or already on the case. None otherwise."""
    r = _one(case_db, "SELECT approval_id, terms FROM approval WHERE case_id=? AND used_message_id IS NULL "
                      "ORDER BY approval_id DESC LIMIT 1", (case_id,))
    if not r:
        return None
    ok = json.loads(r[1] or "{}")
    try:
        want = {**{k: Decimal(str(ok["unit_price"])) for k in PRICE_KEYS if ok.get("unit_price")},
                **{k: Decimal(str(ok["quantity"])) for k in QTY_KEYS if ok.get("quantity")}}
        got = {str(k).lower(): Decimal(str(v).replace(",", "")) for k, v in (values or {}).items()
               if str(k).lower() in PRICE_KEYS | QTY_KEYS}
    except (InvalidOperation, ValueError):
        return None
    if not got or any(want.get(k) != v for k, v in got.items()):
        return None
    if any(str(k).lower() in (FINANCIAL_VALUE_KEYS | {"spend", "total"}) - PRICE_KEYS - QTY_KEYS for k in values or {}):
        return None   # payment terms, discount or a new supplier are never covered
    case = _one(case_db, 'SELECT order_number, part_id, original_terms FROM "case" WHERE case_id=?', (case_id,)) or ("", "", "{}")
    agreed = json.loads(case[2] or "{}")
    cur = str(ok.get("currency") or agreed.get("currency") or "").upper()
    if str((values or {}).get("currency") or cur).upper() != cur:
        return None
    text = " ".join(t for t in texts if isinstance(t, str))
    # ponytail: the usual ISO codes and symbols; a currency named another way is not checked
    if any(c.upper() not in {cur, *CUR_SIGN.get(cur, ())} for c in CURRENCY.findall(text)):
        return None
    for x in (case[0], case[1]):   # the order number and part are not figures
        text = text.replace(str(x), " ") if x else text
    text = DATE.sub(" ", text)
    known = set()
    for v in (ok.get("unit_price"), ok.get("quantity"), agreed.get("unit_price"), agreed.get("quantity")):
        try:
            known.add(Decimal(str(v)))
        except (InvalidOperation, ValueError):
            pass
    return r[0] if all(n & known for n in _nums(text)) else None


def use_approval(case_db, approval_id: int, message_id: str | None) -> None:
    case_db.execute("UPDATE approval SET used_message_id=? WHERE approval_id=?", (message_id or "sent", approval_id))
    case_db.commit()


def gate_financial(g: GateCtx) -> Verdict:
    """5. Financial rule plus chase and RFQ caps. A person's approval of exact figures lets one email with them
    through (send_email or reply_email only: a draft would need a second approval at send time)."""
    why = financial_violation(g.tool.name, g.args)
    if g.tool.name in ("send_email", "reply_email"):   # also when only the in-tool guard would stop it: then it is spent too
        f = g.args.get("facts") or {}
        g.approval = approval_for(g.case_db, g.case_id, f.get("values") if isinstance(f, dict) else None,
                                  [g.args.get("note"), g.args.get("body_override"), f.get("ask") if isinstance(f, dict) else None])
        why = None if g.approval else why
    if why:
        return Approval("financial", f"Financial rule: {why}.",
                        "Anything financial needs a human. Restate the Agreed Terms or call escalate_to_human.")
    pol = g.bundle.policy
    if g.tool.name == "send_email" and "max_chases_per_case" in pol:
        if sent_count(g.case_db, g.case_id) >= pol["max_chases_per_case"]:
            return Block("chase_cap", "not_allowed", f"chase cap {pol['max_chases_per_case']} reached",
                         "escalate: call escalate_to_human with reason no_reply.")
    if g.tool.name == "send_rfq" and "max_rfqs_per_case" in pol:
        n = rfqs_sent_count(g.case_db, g.case_id) + len(g.args.get("candidate_supplier_ids") or [])
        if n > pol["max_rfqs_per_case"]:
            return Block("rfq_cap", "not_allowed", f"RFQ cap {pol['max_rfqs_per_case']} would be exceeded",
                         "escalate: call escalate_to_human.")
    return ALLOW


def _ensure_idem(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS tool_idem(k TEXT PRIMARY KEY, tool TEXT, result TEXT, ts TEXT)")


def gate_idempotency(g: GateCtx) -> Verdict:
    """6. A key already done returns the stored result and sends nothing."""
    if not g.key or g.case_db is None:
        return ALLOW
    try:
        _ensure_idem(g.case_db)
        row = g.case_db.execute("SELECT result FROM tool_idem WHERE k=?", (g.key,)).fetchone()
    except sqlite3.Error:
        return ALLOW
    if row is None:
        return ALLOW
    return Verdict("dedup", "idempotency", stored=json.loads(row[0]))


def store_idempotent(case_db, key: str, tool: str, result: Any, ts: str) -> None:
    _ensure_idem(case_db)
    case_db.execute("INSERT OR IGNORE INTO tool_idem(k, tool, result, ts) VALUES (?,?,?,?)",
                    (key, tool, json.dumps(result, default=str), ts))
    case_db.commit()


GATES: list[Callable[[GateCtx], Verdict]] = [
    gate_membership, gate_side_effect, gate_known_supplier,
    gate_registered_sender, gate_financial, gate_idempotency,
]


# ---- idempotency key -----------------------------------------------------------------------
def idempotency_key(case_id: str, tool: str, args: dict, *, target_line: str = "", round: int = 1) -> str | None:
    """sha256(case_id | tool | template | target | round). Facts are not hashed. Derived here, never
    supplied by the agent. None for tools that are not idempotent-guarded (reads, case memory)."""
    if tool not in IDEMPOTENT_TOOLS:
        return None
    template = str(args.get("template") or args.get("reason") or "")
    if tool == "send_rfq":
        target = ",".join(sorted(args.get("candidate_supplier_ids") or []))
    elif tool == "reply_email":
        target = str(args.get("in_reply_to") or "")
    elif tool == "escalate_to_human":
        target = target_line
    else:
        target = target_line or str(args.get("supplier_id") or "")
    raw = "|".join([case_id, tool, template, target, str(round)])
    return hashlib.sha256(raw.encode()).hexdigest()
