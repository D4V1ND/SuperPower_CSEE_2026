"""Tool implementations. Plain functions: `name(ctx, ...) -> {"ok": True, "data": ...} | {"ok": False, "error": ...}`."""
from __future__ import annotations

import csv
import functools
import hashlib
import json
import re
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import Optional

from data_factory.models import (
    TRANSITIONS,
    CaseState,
    ChaseCase,
    Confirmation,
    Evidence,
    Message,
    OrderLine,
    Person,
    Shipment,
    StockCover,
    Supplier,
)
from tools.context import ToolContext

PO_RE = re.compile(r"\b45\d{8}\b")
CASE_FIELDS = {"summary", "next_action_at", "attempts", "owner_email", "priority"}


def draft_hash(to: str, subject: str, body: str) -> str:
    """The value the reviewer adds to ToolContext.approved_drafts to allow one send."""
    return hashlib.sha256(json.dumps([to, subject, body]).encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dump(obj):
    return obj.model_dump(mode="json") if obj is not None else None


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> dict:
        try:
            return {"ok": True, "data": fn(*args, **kwargs)}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return wrapper


def _case(ctx: ToolContext, case_id: str) -> ChaseCase:
    case = ctx.store.get_case(case_id)
    if case is None:
        raise LookupError(f"no case {case_id}")
    return case


def _check_transition(case: ChaseCase, new: CaseState) -> None:
    if new != case.state and new not in TRANSITIONS[case.state]:
        allowed = sorted(s.value for s in TRANSITIONS[case.state])
        raise ValueError(f"illegal transition {case.state.value} -> {new.value}; allowed: {allowed}")


@_safe
def get_case(ctx: ToolContext, case_id: str) -> dict:
    case = _case(ctx, case_id)
    return {
        "case": _dump(case),
        "order_line": _dump(ctx.store.get(OrderLine, f"{case.po_number}-{case.po_line}")),
        "supplier": _dump(ctx.store.get(Supplier, case.supplier_id)),
        "messages": [_dump(m) for m in ctx.store.messages(case_id)],
    }


@_safe
def get_order_line(ctx: ToolContext, po_number: str, po_line: int) -> dict:
    line = ctx.store.get(OrderLine, f"{po_number}-{po_line}")
    if line is None:
        raise LookupError(f"no order line {po_number}-{po_line}")
    return _dump(line)


@_safe
def get_stock_cover(ctx: ToolContext, material_id: str) -> dict:
    cover = ctx.store.get(StockCover, material_id)
    if cover is None:
        raise LookupError(f"no stock cover for {material_id}")
    return _dump(cover)


@_safe
def get_supplier(ctx: ToolContext, supplier_id: str) -> dict:
    sup = ctx.store.get(Supplier, supplier_id)
    if sup is None:
        raise LookupError(f"no supplier {supplier_id}")
    return _dump(sup)


@_safe
def find_documents(ctx: ToolContext, po_number: str) -> dict:
    # Delivery note scans are named by DN number, not PO, so map PO -> DN via the goods receipts.
    delivery_notes = set()
    for gr in ctx.data_root.rglob("goods_receipts.csv"):
        with gr.open(newline="", encoding="utf-8") as f:
            delivery_notes |= {r["delivery_note"] for r in csv.DictReader(f) if r.get("po_number") == po_number and r.get("delivery_note")}
    files = sorted(
        str(p.relative_to(ctx.data_root))
        for p in ctx.data_root.rglob("*")
        if p.is_file() and (po_number in p.name or any(dn in p.name for dn in delivery_notes))
    )
    return {
        "confirmations": [_dump(c) for c in ctx.store.all(Confirmation) if c.po_number == po_number],
        "shipments": [_dump(s) for s in ctx.store.all(Shipment) if po_number in s.po_numbers],
        "delivery_notes": sorted(delivery_notes),
        "files": files,
    }


@_safe
def send_email(ctx: ToolContext, case_id: str, to: str, subject: str, body: str, language: Optional[str] = None) -> dict:
    case = _case(ctx, case_id)
    h = draft_hash(to, subject, body)
    if h not in ctx.approved_drafts:
        raise PermissionError("draft not approved by the reviewer; exact to/subject/body must match the approved draft")
    supplier = ctx.store.get(Supplier, case.supplier_id)
    allowed = {p.email.lower() for p in ctx.store.all(Person) if p.email}
    if supplier:
        allowed.add(supplier.contact_email.lower())
    if to.lower() not in allowed:
        raise PermissionError(f"{to} is neither the case supplier contact nor an Acme contact")
    threaded = [m.thread_ref for m in ctx.store.messages(case_id) if m.thread_ref]
    in_reply_to = threaded[-1] if threaded else None
    mid = ctx.mailer.send(to, subject, body, in_reply_to=in_reply_to)
    ctx.approved_drafts.discard(h)  # one approval, one send
    msg = Message(message_id=mid, case_id=case_id, direction="out", to=to, subject=subject, body=body,
                  language=language, sent_at=_now(), thread_ref=mid)
    ctx.store.save_message(msg)
    ctx.store.log("email_sent", case_id, to=to, subject=subject, message_id=mid, in_reply_to=in_reply_to)
    return _dump(msg)


def _match_case(ctx: ToolContext, mail: dict, refs: dict[str, str]) -> Optional[str]:
    if mail.get("in_reply_to") in refs:
        return refs[mail["in_reply_to"]]
    pos = set(PO_RE.findall(f"{mail.get('subject', '')}\n{mail.get('body', '')}"))
    sender = parseaddr(mail.get("sender") or "")[1].lower()
    candidates = []
    for case in ctx.store.cases():  # priority desc
        sup = ctx.store.get(Supplier, case.supplier_id)
        if case.po_number in pos and sup and sup.contact_email.lower() == sender:
            candidates.append(case)
    # A reply most likely answers a case we chased; closed cases only catch it as a last resort.
    waiting = {CaseState.contacted, CaseState.follow_up, CaseState.parsed}
    closed = {CaseState.resolved, CaseState.escalated}
    ranked = ([c for c in candidates if c.state in waiting]
              or [c for c in candidates if c.state not in closed]
              or candidates)
    return ranked[0].case_id if ranked else None


@_safe
def read_inbox(ctx: ToolContext, since: Optional[str] = None) -> list[dict]:
    refs = {m.thread_ref: m.case_id for m in ctx.store.messages() if m.direction == "out" and m.thread_ref and m.case_id}
    new = []
    for mail in ctx.mailer.fetch(since):
        case_id = _match_case(ctx, mail, refs)
        sent_at = datetime.fromisoformat(mail["sent_at"]) if mail.get("sent_at") else _now()
        # thread_ref = this mail's own id, so a follow-up replies to the supplier's latest message.
        msg = Message(message_id=mail["message_id"], case_id=case_id, direction="in", to=mail.get("to") or "",
                      sender=mail.get("sender"), subject=mail.get("subject") or "", body=mail.get("body") or "",
                      sent_at=sent_at, thread_ref=mail["message_id"])
        if ctx.store.save_message(msg):
            ctx.store.log("email_received", case_id, message_id=msg.message_id, sender=msg.sender, subject=msg.subject)
            new.append({**_dump(msg), "attachments": [a.get("path") or a.get("filename") for a in mail.get("attachments") or []]})
    return new


def _update(ctx: ToolContext, case: ChaseCase, state: CaseState, fields: Optional[dict], evidence: Optional[list[dict]]) -> ChaseCase:
    _check_transition(case, state)
    fields = fields or {}
    unknown = set(fields) - CASE_FIELDS
    if unknown:
        raise ValueError(f"fields not allowed: {sorted(unknown)}; allowed: {sorted(CASE_FIELDS)}")
    now = _now()
    added = [Evidence.model_validate({"observed_at": now, **e}) for e in evidence or []]
    updated = ChaseCase.model_validate({
        **case.model_dump(), **fields, "state": state, "updated_at": now,
        "evidence": [*case.evidence, *added],
    })
    ctx.store.save_case(updated)
    ctx.store.log("case_updated", case.case_id, from_state=case.state.value, to_state=state.value,
                  fields=fields, evidence_added=len(added))
    return updated


@_safe
def update_case(ctx: ToolContext, case_id: str, state: str, fields: Optional[dict] = None,
                evidence: Optional[list[dict]] = None) -> dict:
    return _dump(_update(ctx, _case(ctx, case_id), CaseState(state), fields, evidence))


def _owner(ctx: ToolContext, case: ChaseCase) -> str:
    if case.owner_email:
        return case.owner_email
    people = ctx.store.all(Person)
    line = ctx.store.get(OrderLine, f"{case.po_number}-{case.po_line}")
    if line and line.buyer:
        hit = next((p for p in people if p.email and p.name.strip().lower() == line.buyer.strip().lower()), None)
        if hit:
            return hit.email
    head = next((p for p in people if p.email and "head of procurement" in p.role.lower()), None)
    if head is None:
        raise LookupError("no owner: case has no owner_email, buyer not found, no Head of Procurement contact")
    return head.email


@_safe
def escalate(ctx: ToolContext, case_id: str, brief_subject: str, brief_body: str) -> dict:
    case = _case(ctx, case_id)
    _check_transition(case, CaseState.escalated)  # before sending, so a rejected escalation sends nothing
    owner = _owner(ctx, case)
    mid = ctx.mailer.send(owner, brief_subject, brief_body)
    # thread_ref stays None: supplier follow-ups must not thread onto this internal mail.
    ctx.store.save_message(Message(message_id=mid, case_id=case_id, direction="out", to=owner,
                                   subject=brief_subject, body=brief_body, sent_at=_now()))
    ctx.store.log("escalation_sent", case_id, to=owner, subject=brief_subject, message_id=mid)
    updated = _update(ctx, case, CaseState.escalated, {"owner_email": owner}, None)
    return {"owner_email": owner, "message_id": mid, "case": _dump(updated)}
