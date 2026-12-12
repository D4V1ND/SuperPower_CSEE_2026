"""Gate for outbound drafts and parsed replies. Deterministic checks run first; the reviewer agent only sees
drafts that pass them."""
from __future__ import annotations

import re
from datetime import date
from typing import Optional

from agent_factory import config, factory
from agent_factory.specs import REVIEWER, EmailDraft, ReplyVerdict, ReviewDecision
from data_factory.models import ChaseCase, Confirmation, OrderLine, StockCover, Supplier
from tools.context import ToolContext

ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
DOT_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
ALNUM_ID = re.compile(r"\b(?=[\w-]*[A-Za-z])(?=[\w-]*\d)[\w-]+\b")  # CMP-ECP-001, SUP-0010, OA25168287
NUMBER = re.compile(r"(?<![\w.,])\d{1,3}(?:[.,']\d{3})+(?:[.,]\d+)?(?![\w])|(?<![\w.,])\d+(?:[.,]\d+)?(?![\w])")
COMMITMENT = re.compile("|".join([
    r"\bagree[sd]? to (?:the |a |your |this )?(?:new |revised |higher |increased )?price",
    r"\baccept(?:s|ed|ing)? (?:the |a |your |this )?(?:new |revised )?(?:price )?(?:increase|surcharge)",
    r"\bcancel(?:s|led|ling)? (?:the |this |our |your )?(?:purchase )?order\b",
    r"\bwe (?:will|shall|can|could|would) (?:pay|cover|compensate|reimburse|refund)\b",
    r"\bacme (?:will|shall|can) (?:pay|cover|compensate|reimburse)\b",
]), re.IGNORECASE)
ENGLISH_WORDS = {"the", "and", "please", "order", "delivery", "date", "confirm", "you", "your", "for", "line",
                 "of", "to", "we", "by", "this", "dear", "regards", "with", "is"}
LATIN_LANGS = {"en", "de", "pl", "fr", "es", "it", "pt", "nl", "cs", "sk", "tr", "sv", "da", "fi", "no", "hu", "ro"}


def _dates(text: str) -> list[Optional[date]]:
    out: list[Optional[date]] = []
    for y, m, d in ISO_DATE.findall(text):
        out.append(_date(int(y), int(m), int(d)))
    for d, m, y in DOT_DATE.findall(text):
        out.append(_date(int(y), int(m), int(d)))
    return out


def _date(y: int, m: int, d: int) -> Optional[date]:
    try:
        return date(y, m, d)
    except ValueError:
        return None  # an impossible date never matches the allowed set, so it is rejected


def _number_readings(token: str) -> set[float]:
    """'1,000' and '1.000' are both 1000; '9.80' and '9,80' are both 9.8. Accept either reading."""
    readings = {float(re.sub(r"[.,']", "", token))}
    last = max(token.rfind("."), token.rfind(","))
    if last != -1:
        readings.add(float(re.sub(r"[.,']", "", token[:last]) + "." + token[last + 1:]))
    return readings


def _parse_date(value) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _allowed_facts(ctx: ToolContext, case: ChaseCase, line: Optional[OrderLine]) -> tuple[set[date], set[float]]:
    cover = ctx.store.get(StockCover, case.material_id)
    days = cover.days_of_cover if cover else None
    dates = {ctx.today, config.reply_by(ctx.today, days)}
    numbers = {float(case.po_line), float(case.attempts), float(case.attempts + 1), float(ctx.today.year)}
    if days is not None:
        numbers |= {float(days), float(round(days))}
    if line:
        dates |= {d for d in (line.order_date, line.requested_date, line.promised_date) if d}
        numbers |= {float(v) for v in (line.quantity, line.unit_price) if v is not None}
    for c in ctx.store.all(Confirmation):
        if c.po_number == case.po_number and c.po_line == case.po_line:
            dates |= {c.confirmed_date} if c.confirmed_date else set()
            numbers |= {float(v) for v in (c.confirmed_qty, c.confirmed_price) if v is not None}
    for ev in case.evidence:
        if (d := _parse_date(ev.value)) is not None:
            dates.add(d)
        for tok in NUMBER.findall(ev.value):
            numbers |= _number_readings(tok)
    dates |= {m.sent_at.date() for m in ctx.store.messages(case.case_id)}
    return dates, numbers


def check_draft(ctx: ToolContext, case: ChaseCase, draft: EmailDraft) -> list[str]:
    """Hard rules. Returns the reasons a draft must not be sent; empty means it may go to the reviewer agent."""
    reasons = []
    line = ctx.store.get(OrderLine, f"{case.po_number}-{case.po_line}")
    supplier = ctx.store.get(Supplier, case.supplier_id)
    text = f"{draft.subject}\n{draft.body}"

    if case.attempts >= config.MAX_ATTEMPTS:
        reasons.append(f"attempt limit reached ({case.attempts}/{config.MAX_ATTEMPTS}); escalate instead")
    if supplier is None:
        reasons.append(f"supplier {case.supplier_id} not found")
    elif draft.to.strip().lower() != supplier.contact_email.lower():
        reasons.append(f"recipient {draft.to} is not the supplier contact {supplier.contact_email}")

    po_shape = re.compile(r"\b" + re.sub(r"\d", r"\\d", re.escape(case.po_number)) + r"\b")
    foreign_pos = sorted({p for p in po_shape.findall(text) if p != case.po_number})
    if foreign_pos:
        reasons.append(f"mentions PO numbers not on this case: {', '.join(foreign_pos)}")
    if case.po_number not in text:
        reasons.append(f"does not cite PO {case.po_number}")

    allowed_dates, allowed_numbers = _allowed_facts(ctx, case, line)
    found = _dates(text)
    if None in found:
        reasons.append("contains an impossible calendar date")
    bad_dates = sorted({str(d) for d in found if d and d not in allowed_dates})
    if bad_dates:
        reasons.append(f"dates not backed by the order line or evidence: {', '.join(bad_dates)}")

    scrubbed = DOT_DATE.sub(" ", ISO_DATE.sub(" ", ALNUM_ID.sub(" ", po_shape.sub(" ", text))))
    bad_numbers = []
    for tok in NUMBER.findall(scrubbed):
        readings = _number_readings(tok)
        # ponytail: integers under 100 ("2 business days", "line 1") are not checked; quantities that small slip through
        if not any(c in tok for c in ".,'") and max(readings) < 100:
            continue
        if not any(abs(r - a) < 1e-6 for r in readings for a in allowed_numbers):
            bad_numbers.append(tok)
    if bad_numbers:
        reasons.append(f"quantities or prices not backed by the order line or evidence: {', '.join(sorted(set(bad_numbers)))}")

    if m := COMMITMENT.search(text):
        reasons.append(f"commits Acme to something only a human may agree to: '{m.group(0)}'")

    if supplier and supplier.language != "en":
        words = set(re.findall(r"[a-z]+", draft.body.lower()))
        if len(words & ENGLISH_WORDS) < 5:
            reasons.append("supplier language is not English: add an English copy below the supplier-language text")
        if draft.language != supplier.language:
            reasons.append(f"draft language {draft.language} is not the supplier's preferred {supplier.language}")
        elif supplier.language not in LATIN_LANGS and not re.search(r"[^\x00-\x7f]", draft.body):
            reasons.append(f"no {supplier.language} text found; write to the supplier in their language first")
    return reasons


def review_draft(ctx: ToolContext, case: ChaseCase, draft: EmailDraft) -> ReviewDecision:
    reasons = check_draft(ctx, case, draft)
    if reasons:
        decision = ReviewDecision(approved=False, reasons=reasons)
        ctx.store.log("review", case.case_id, target="draft", stage="deterministic", **decision.model_dump())
        return decision
    supplier = ctx.store.get(Supplier, case.supplier_id)
    context = {"case_id": case.case_id, "case": case.model_dump_json(exclude={"evidence"}),
               "supplier": supplier.model_dump_json() if supplier else "(unknown)", "draft": draft.model_dump_json()}
    decision = factory.run_spec(REVIEWER, ctx, context, "Review this draft.")
    ctx.store.log("review", case.case_id, target="draft", stage="agent", **decision.model_dump())
    return decision


def review_reply(ctx: ToolContext, case: ChaseCase, verdict: ReplyVerdict) -> ReviewDecision:
    """Checks a parsed reply before its facts are recorded. A rejected 'resolved' must not close the case."""
    reasons = []
    p = verdict.parsed
    line = ctx.store.get(OrderLine, f"{case.po_number}-{case.po_line}")
    committed = None
    if p.date is not None:
        committed = _parse_date(p.date)
        if committed is None or len(p.date) != 10:
            reasons.append(f"parsed date {p.date!r} is not an ISO date")
        elif abs((committed - ctx.today).days) > 730:
            reasons.append(f"parsed date {p.date} is implausibly far from today")
    if p.qty is not None and (p.qty <= 0 or (line and p.qty > line.quantity)):
        reasons.append(f"parsed qty {p.qty} is not between 0 and the ordered {line.quantity if line else '?'}")
    if p.price is not None and p.price <= 0:
        reasons.append(f"parsed price {p.price} is not positive")

    if verdict.outcome == "resolved":
        need = line and (line.requested_date or line.promised_date)
        if committed is None:
            reasons.append("resolved without a firm date")
        elif need and committed > need:
            reasons.append(f"resolved but {committed} is after the need date {need}")
        if line and p.qty is not None and p.qty < line.quantity:
            reasons.append(f"resolved but qty {p.qty} is short of {line.quantity}")
        if line and p.price is not None and line.unit_price is not None and abs(p.price - line.unit_price) > 1e-6:
            reasons.append(f"resolved but price {p.price} differs from ordered {line.unit_price}")

    decision = ReviewDecision(approved=not reasons, reasons=reasons)
    ctx.store.log("review", case.case_id, target="reply", stage="deterministic", **decision.model_dump())
    return decision
