"""Finds order lines that need chasing. Pure rules over the store; no model calls."""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from agent_factory import config
from data_factory.models import (
    CaseReason,
    ChaseCase,
    Confirmation,
    Evidence,
    OrderLine,
    Person,
    Shipment,
    StockCover,
)
from data_factory.store import Store

OPEN_STATUSES = {"open", "awaiting_approval"}


def _owner_email(buyer: Optional[str], people: list[Person]) -> Optional[str]:
    """Buyer is a full name ("Mei Lin") or an ERP login ("MLIN": first initial + surname)."""
    if not buyer:
        return None
    key = re.sub(r"[^a-z]", "", buyer.lower())
    for p in people:
        parts = re.sub(r"[^a-z ]", "", p.name.lower()).split()
        if p.email and parts and key in {"".join(parts), parts[0][0] + parts[-1], p.email.lower()}:
            return p.email
    return None


def _priority(cover: Optional[StockCover], due: Optional[date], today: date) -> float:
    # Time first: low days of cover dominates, then how soon the line is due.
    days = cover.days_of_cover if cover else None
    cover_score = 0.0 if days is None else 100.0 / (1.0 + max(days, 0.0))
    due_score = 0.0 if due is None else 50.0 / (1.0 + max((due - today).days, 0))
    return round(cover_score + due_score, 2)


def _ev(source_doc: str, field: str, value, now: datetime) -> Evidence:
    return Evidence(source_doc=source_doc, field=field, value=str(value), observed_at=now)


def _findings(line: OrderLine, confs: list[Confirmation], shipped: bool, transit_days: int, today: date,
              now: datetime) -> dict[CaseReason, tuple[str, list[Evidence]]]:
    src = line.source_doc
    due = line.promised_date or line.requested_date
    out: dict[CaseReason, tuple[str, list[Evidence]]] = {}

    if not confs and (line.order_date is None or line.order_date < today - timedelta(days=config.CONFIRMATION_GRACE_DAYS)):
        out[CaseReason.missing_confirmation] = (
            f"No order confirmation on file; ordered {line.order_date or 'on an unknown date'}.",
            [_ev(src, "order_date", line.order_date, now)])

    slip_ev = []
    if line.promised_date and line.requested_date and line.promised_date > line.requested_date:
        slip_ev += [_ev(src, "requested_date", line.requested_date, now), _ev(src, "promised_date", line.promised_date, now)]
    for c in confs:
        if c.confirmed_date and ((line.requested_date and c.confirmed_date > line.requested_date)
                                 or (line.promised_date and c.confirmed_date != line.promised_date)):
            slip_ev.append(_ev(c.source_doc, "confirmed_date", c.confirmed_date, now))
    if slip_ev:
        if not any(e.field == "requested_date" for e in slip_ev):
            slip_ev.insert(0, _ev(src, "requested_date", line.requested_date, now))
        latest = max(e.value for e in slip_ev if e.field != "requested_date")
        out[CaseReason.date_slip] = (f"Requested {line.requested_date}, supplier dates up to {latest}.", slip_ev)

    if due and due < today and not line.actual_delivery_date:
        out[CaseReason.past_due] = (f"Due {due}, not delivered ({(today - due).days} days late).",
                                    [_ev(src, "promised_date" if line.promised_date else "requested_date", due, now)])

    # The booking must exist by the time goods have to leave; sea freight needs it weeks earlier than road.
    if due and not shipped and (due - timedelta(days=transit_days)) <= today + timedelta(days=config.DUE_WINDOW_DAYS):
        out[CaseReason.no_shipment] = (f"Due {due}, no shipment booked (typical transit {transit_days} days).",
                                       [_ev(src, "promised_date" if line.promised_date else "requested_date", due, now)])

    mismatch = []
    for c in confs:
        if c.confirmed_qty is not None and abs(c.confirmed_qty - line.quantity) > 1e-6:
            mismatch += [_ev(src, "quantity", line.quantity, now), _ev(c.source_doc, "confirmed_qty", c.confirmed_qty, now)]
        if c.confirmed_price is not None and line.unit_price is not None and abs(c.confirmed_price - line.unit_price) > 1e-6:
            mismatch += [_ev(src, "unit_price", line.unit_price, now), _ev(c.source_doc, "confirmed_price", c.confirmed_price, now)]
    if mismatch:
        diffs = ", ".join(f"{e.field} {e.value}" for e in mismatch)
        out[CaseReason.doc_mismatch] = (f"Confirmation disagrees with the order: {diffs}.", mismatch)
    return out


def detect_cases(store: Store, today: date) -> list[ChaseCase]:
    """Creates or refreshes one case per (order line, reason). Existing cases keep their state and attempts."""
    now = datetime.now(timezone.utc)
    people = store.all(Person)
    shipments = store.all(Shipment)
    shipped_pos = {po for s in shipments for po in s.po_numbers}
    modes: dict[str, Counter] = {}
    for s in shipments:
        if s.supplier_id:
            modes.setdefault(s.supplier_id, Counter())[s.mode.lower()] += 1
    confs: dict[str, list[Confirmation]] = {}
    for c in store.all(Confirmation):
        confs.setdefault(c.key, []).append(c)

    cases = []
    for line in store.all(OrderLine):
        if line.status not in OPEN_STATUSES:
            continue
        mode = modes[line.supplier_id].most_common(1)[0][0] if line.supplier_id in modes else None
        transit = config.MODE_TRANSIT_DAYS.get(mode, 0)
        cover = store.get(StockCover, line.material_id)
        due = line.promised_date or line.requested_date
        priority = _priority(cover, due, today)
        cover_ev = [_ev(cover.source_doc, "days_of_cover", cover.days_of_cover, now)] if cover else []
        found = _findings(line, confs.get(line.key, []), line.po_number in shipped_pos, transit, today, now)
        for reason, (summary, evidence) in found.items():
            case_id = f"{line.po_number}-{line.po_line}-{reason.value}"
            existing = store.get_case(case_id)
            fields = dict(priority=priority, summary=summary, owner_email=_owner_email(line.buyer, people),
                          updated_at=now)
            if existing:
                kept = [e for e in existing.evidence if e.source_doc.startswith("email:")]
                case = existing.model_copy(update={**fields, "evidence": [*evidence, *cover_ev, *kept],
                                                   "owner_email": existing.owner_email or fields["owner_email"]})
            else:
                case = ChaseCase(case_id=case_id, po_number=line.po_number, po_line=line.po_line,
                                 supplier_id=line.supplier_id, material_id=line.material_id, reason=reason,
                                 evidence=[*evidence, *cover_ev], created_at=now, **fields)
            store.save_case(case)
            cases.append(case)
    return sorted(cases, key=lambda c: -c.priority)
