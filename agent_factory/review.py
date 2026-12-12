"""Deterministic review of every outbound email, right before it leaves.

Installed as a wrapper around the ToolManager's mail transport, so it sees the final rendered mail of send_email,
reply_email, send_rfq and a human-approved draft alike, and no tool code changes. A rejected mail raises a
ToolError: the tool returns it to the agent as {"ok": false, "error": "not_allowed", "message": "review: ..."},
nothing is stored or sent, and the case state does not move.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from itertools import permutations

from toolkit import casestore as cs
from toolkit import data
from toolkit.core import ErrorCode, ToolError
from toolkit.transport import InboundMail, OutboundMail, parse_case_token

REPLY_BY_DAYS = 14        # any reply-by date from today to today + 14 days is allowed
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
DOT_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
TOKEN = re.compile(r"\[CASE-[^\]]*\]")
ALNUM_ID = re.compile(r"\b(?=[\w-]*[A-Za-z])(?=[\w-]*\d)[\w-]+\b")     # PO-100, P-1001, S-1
SOURCE = re.compile(r"\(source: [^)]*\)")
NUMBER = re.compile(r"(?<![\w.,])\d{1,3}(?:[.,']\d{3})+(?:[.,]\d+)?(?![\w])|(?<![\w.,])\d+(?:[.,]\d+)?(?![\w])")
COMMITMENT = re.compile("|".join([
    r"\bwe (?:accept|agree to|confirm the new)\b",
    r"\bagree[sd]? to (?:the |a |your |this )?(?:new |revised |higher |increased )?price",
    r"\baccept(?:s|ed|ing)? (?:the |a |your |this )?(?:new |revised )?(?:price )?(?:increase|surcharge)",
    r"\bcancel(?:s|led|ling)? (?:the |this |our |your )?(?:purchase )?order\b",
    r"\bwe (?:will|shall|can|could|would) (?:pay|cover|compensate|reimburse|refund|order from)\b",
    r"\bwe (?:will )?place (?:the |an |a )?(?:new )?order\b",
]), re.IGNORECASE)
ENGLISH_WORDS = {"the", "and", "please", "order", "delivery", "date", "confirm", "you", "your", "for", "we",
                 "by", "this", "our", "with", "is", "have", "not", "of", "to", "regards", "reply"}


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _dates(text: str) -> list[date | None]:
    return ([_date(int(y), int(m), int(d)) for y, m, d in ISO_DATE.findall(text)]
            + [_date(int(y), int(m), int(d)) for d, m, y in DOT_DATE.findall(text)])


def _readings(token: str) -> set[float]:
    """'1,000' and '1.000' are both 1000; '9.80' and '9,80' are both 9.8. Accept either reading."""
    out = {float(re.sub(r"[.,']", "", token))}
    last = max(token.rfind("."), token.rfind(","))
    if last != -1:
        out.add(float(re.sub(r"[.,']", "", token[:last]) + "." + token[last + 1:]))
    return out


def _num(v) -> float | None:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def allowed_facts(claims_db, case_db, case: dict, today: date) -> tuple[set[date], set[float]]:
    """Every date and number this case's data holds: the Order Line, its confirmation, Agreed Terms, Run-out,
    Shipments, the case's own terms and offer, and what the Supplier wrote (code-verified extraction only)."""
    order, part, sup = case.get("order_number"), case.get("part_id"), case.get("supplier_id")
    rows: list[dict] = []
    if order:
        rows += data.order_rows(claims_db, order, part)
        rows += [data.confirmation(claims_db, order, part) or {}]
        rows += data.shipments_for(claims_db, order, part)
    if part:
        rows += data.terms_rows(claims_db, part, sup) + [data.run_out_row(claims_db, part) or {}]
    rows += [case.get("original_terms") or {}, case.get("current_offer") or {}, {"need_date": case.get("need_date")}]
    for m in cs.get_messages(case_db, case["case_id"], 50):
        rows.append({"at": m["at"]})
        rows.append(((m.get("classification") or {}).get("extracted")) or {})
    dates = {today + timedelta(days=i) for i in range(REPLY_BY_DAYS + 1)}
    numbers: set[float] = set()
    prices: set[float] = set()
    for r in rows:
        for k, v in r.items():
            if isinstance(v, str) and (d := _dates(v[:10])) and d[0]:
                dates.add(d[0])
            elif (n := _num(v)) is not None and not isinstance(v, bool):
                numbers.add(n)
                if "price" in k:
                    prices.add(n)
    for a, b in permutations([p for p in prices if p], 2):      # "(10.0% difference)" the template computes
        numbers.add(round((a - b) / b * 100, 1))
    return dates, numbers


def check_mail(claims_db, case_db, msg: OutboundMail, today: date) -> list[str]:
    """Reasons this mail must not be sent; empty means it may go."""
    case_id = msg.headers.get("X-Case-Id") or parse_case_token(msg.subject)
    try:
        case = cs.get_case(case_db, case_id or "")
    except cs.NotFound:
        return [f"mail belongs to no known case ({case_id})"]
    reasons = []
    allowed_to = {}
    for sid in {case["supplier_id"], *(c["supplier_id"] for c in cs.list_candidates(case_db, case_id))}:
        row = data.supplier_row(claims_db, sid) or {}
        if row.get("email"):
            allowed_to[row["email"].strip().lower()] = row
    sup = allowed_to.get(msg.to.strip().lower())
    if sup is None:
        reasons.append(f"recipient {msg.to} is not the known address of this case's supplier")

    text = f"{msg.subject}\n{msg.body}"
    others = {r["order_number"] for r in data.query(claims_db, "select distinct order_number from order_state")}
    foreign = sorted(o for o in others - {case.get("order_number")}
                     if re.search(rf"(?<![\w-]){re.escape(str(o))}(?![\w-])", text))
    if foreign:
        reasons.append(f"mentions orders that are not this case's: {', '.join(foreign)}")

    dates, numbers = allowed_facts(claims_db, case_db, case, today)
    found = _dates(text)
    if None in found:
        reasons.append("contains an impossible calendar date")
    bad_dates = sorted({str(d) for d in found if d and d not in dates})
    if bad_dates:
        reasons.append(f"dates not in this case's data: {', '.join(bad_dates)}")
    scrubbed = DOT_DATE.sub(" ", ISO_DATE.sub(" ", ALNUM_ID.sub(" ", SOURCE.sub(" ", TOKEN.sub(" ", text)))))
    bad_numbers = set()
    for tok in NUMBER.findall(scrubbed):
        r = _readings(tok)
        # ponytail: plain integers under 100 ("line 1", "2 days") are not checked; tiny quantities slip through
        if not any(c in tok for c in ".,'") and max(r) < 100:
            continue
        if not any(abs(x - a) < 1e-6 for x in r for a in numbers):
            bad_numbers.add(tok)
    if bad_numbers:
        reasons.append(f"quantities or prices not in this case's data: {', '.join(sorted(bad_numbers))}")

    if m := COMMITMENT.search(msg.body):
        reasons.append(f"commits the Customer to something only a person may agree to: '{m.group(0)}'")
    lang = ((sup or data.supplier_row(claims_db, case["supplier_id"]) or {}).get("language") or "en").lower()
    if lang != "en" and len(set(re.findall(r"[a-z]+", msg.body.lower())) & ENGLISH_WORDS) < 5:
        reasons.append(f"supplier writes {lang}: the mail needs an English copy")
    return reasons


class ReviewedTransport:
    """MailTransport that runs check_mail before the inner transport sends. Everything else is delegated."""

    def __init__(self, inner, tm):
        self.inner, self.tm = inner, tm

    def __getattr__(self, name):          # sent, inject, is_dry_run of the inner transport
        return getattr(self.inner, name)

    def send(self, msg: OutboundMail) -> str:
        reasons = check_mail(self.tm.claims_db, self.tm.case_db, msg, self.tm.clock().date())
        case_id = msg.headers.get("X-Case-Id")
        cs.audit_write(self.tm.case_db, actor="review", case_id=case_id, tool="review",
                       decision="rejected" if reasons else "approved", now=self.tm.clock(),
                       input={"to": msg.to, "subject": msg.subject}, output={"reasons": reasons})
        if reasons:
            raise ToolError(ErrorCode.NOT_ALLOWED, "review: " + "; ".join(reasons),
                            hint="Fix the named facts from tool results and send again once, else escalate_to_human.")
        return self.inner.send(msg)

    def fetch_new(self, since) -> list[InboundMail]:
        return self.inner.fetch_new(since)


def install(tm):
    """Put the review in front of tm's transport (idempotent). Returns tm."""
    if tm.outbox is not None and not isinstance(tm.outbox, ReviewedTransport):
        tm.outbox = ReviewedTransport(tm.outbox, tm)
    return tm
