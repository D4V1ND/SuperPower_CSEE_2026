"""Agents SDK tool definitions. Schema comes from the signature and docstring; the body only calls tools.impl.

Each tool returns a JSON string `{"ok": true, "data": ...}` or `{"ok": false, "error": "..."}`
(the SDK would otherwise str() a dict into a Python repr).
"""
from __future__ import annotations

import json
from typing import Literal, Optional

from agents import RunContextWrapper, function_tool
from pydantic import BaseModel

from tools import impl
from tools.context import ToolContext

State = Literal["open", "review", "contacted", "follow_up", "parsed", "resolved", "escalated"]


class EvidenceIn(BaseModel):
    source_doc: str
    field: str
    value: str


def _out(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)


@function_tool
def get_case(ctx: RunContextWrapper[ToolContext], case_id: str) -> str:
    """Get a chase case with its order line, supplier, evidence and message history.

    Args:
        case_id: Case id, "<po_number>-<po_line>-<reason>".
    """
    return _out(impl.get_case(ctx.context, case_id))


@function_tool
def get_order_line(ctx: RunContextWrapper[ToolContext], po_number: str, po_line: int) -> str:
    """Get the facts of one purchase order line (quantity, dates, status, buyer) and its source document.

    Args:
        po_number: 10-digit purchase order number, e.g. "4500318774".
        po_line: Line number within the order.
    """
    return _out(impl.get_order_line(ctx.context, po_number, po_line))


@function_tool
def get_stock_cover(ctx: RunContextWrapper[ToolContext], material_id: str) -> str:
    """Get usable stock, daily need and days of cover for a material.

    Args:
        material_id: Material id, e.g. "CMP-ECP-002".
    """
    return _out(impl.get_stock_cover(ctx.context, material_id))


@function_tool
def get_supplier(ctx: RunContextWrapper[ToolContext], supplier_id: str) -> str:
    """Get a supplier's contact, language, lead time and contract terms.

    Args:
        supplier_id: Supplier id, e.g. "SUP-0011".
    """
    return _out(impl.get_supplier(ctx.context, supplier_id))


@function_tool
def find_documents(ctx: RunContextWrapper[ToolContext], po_number: str) -> str:
    """Find confirmations, shipments, delivery notes and document files for a purchase order.

    Args:
        po_number: 10-digit purchase order number.
    """
    return _out(impl.find_documents(ctx.context, po_number))


@function_tool
def send_email(ctx: RunContextWrapper[ToolContext], case_id: str, to: str, subject: str, body: str,
               language: Optional[str] = None) -> str:
    """Send an email for a case. Refused unless the reviewer approved this exact to/subject/body.

    Args:
        case_id: The case this email belongs to.
        to: Recipient; must be the supplier contact or an Acme contact.
        subject: Subject line.
        body: Plain-text body.
        language: ISO 639-1 language of the body, e.g. "ko".
    """
    return _out(impl.send_email(ctx.context, case_id, to, subject, body, language))


@function_tool
def read_inbox(ctx: RunContextWrapper[ToolContext], since: Optional[str] = None) -> str:
    """Fetch new inbound emails, matched to cases by thread or by order number and sender.

    Args:
        since: Only mails at or after this ISO datetime.
    """
    return _out(impl.read_inbox(ctx.context, since))


@function_tool
def update_case(ctx: RunContextWrapper[ToolContext], case_id: str, state: State,
                summary: Optional[str] = None, next_action_at: Optional[str] = None,
                attempts: Optional[int] = None, owner_email: Optional[str] = None,
                priority: Optional[float] = None, evidence: Optional[list[EvidenceIn]] = None) -> str:
    """Record a case outcome. The state change is validated against the case state machine.

    Args:
        case_id: The case to update.
        state: New state; pass the current state to only change fields.
        summary: One-paragraph case summary.
        next_action_at: ISO datetime of the next follow-up.
        attempts: Number of contact attempts so far.
        owner_email: Acme person who owns the case.
        priority: Urgency, higher is more urgent.
        evidence: Facts to append, each with the document or "email:<message_id>" it came from.
    """
    fields = {k: v for k, v in dict(summary=summary, next_action_at=next_action_at, attempts=attempts,
                                    owner_email=owner_email, priority=priority).items() if v is not None}
    ev = [e.model_dump() for e in evidence or []]
    return _out(impl.update_case(ctx.context, case_id, state, fields, ev))


@function_tool
def escalate(ctx: RunContextWrapper[ToolContext], case_id: str, brief_subject: str, brief_body: str) -> str:
    """Send an escalation brief to the case owner (or buyer, or Head of Procurement) and mark the case escalated.

    Args:
        case_id: The case to escalate.
        brief_subject: Subject of the internal brief.
        brief_body: The brief: situation, impact on stock cover, what was tried, decision needed.
    """
    return _out(impl.escalate(ctx.context, case_id, brief_subject, brief_body))
