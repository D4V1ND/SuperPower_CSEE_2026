"""Shared data shapes. This is the contract between data_factory, tools, agent_factory and app.

Change a field only by team agreement: every package imports from here.
"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    source_doc: str  # path relative to the data root, or "email:<message_id>"
    field: str
    value: str
    observed_at: datetime


class Supplier(BaseModel):
    supplier_id: str
    name: str
    country: str
    language: str  # ISO 639-1, e.g. "ko", "zh", "pl", "en"
    contact_name: str
    contact_email: str
    lead_time_days: Optional[int] = None
    currency: Optional[str] = None
    incoterm: Optional[str] = None
    payment_terms: Optional[str] = None


class OrderLine(BaseModel):
    po_number: str
    po_line: int
    supplier_id: str
    material_id: str
    quantity: float
    unit_price: Optional[float] = None
    currency: Optional[str] = None
    order_date: Optional[date] = None
    requested_date: Optional[date] = None
    promised_date: Optional[date] = None
    actual_delivery_date: Optional[date] = None
    status: str  # open | awaiting_approval | delivered | cancelled
    buyer: Optional[str] = None
    source_doc: str

    @property
    def key(self) -> str:
        return f"{self.po_number}-{self.po_line}"


class Confirmation(BaseModel):
    po_number: str
    po_line: int
    confirmed_date: Optional[date] = None
    confirmed_qty: Optional[float] = None
    confirmed_price: Optional[float] = None
    currency: Optional[str] = None
    drawing_rev: Optional[str] = None
    source_doc: str
    language: Optional[str] = None

    @property
    def key(self) -> str:
        return f"{self.po_number}-{self.po_line}"


class Shipment(BaseModel):
    shipment_id: str
    supplier_id: Optional[str] = None
    po_numbers: list[str] = Field(default_factory=list)
    material_ids: list[str] = Field(default_factory=list)
    mode: str
    origin: Optional[str] = None
    destination: Optional[str] = None
    etd: Optional[date] = None
    eta: Optional[date] = None
    status: str
    last_lat: Optional[float] = None
    last_lon: Optional[float] = None
    updated_at: Optional[datetime] = None
    source_doc: str


class StockCover(BaseModel):
    material_id: str
    description: Optional[str] = None
    book_qty: float
    usable_qty: float
    daily_need: float
    days_of_cover: Optional[float]  # None when the plan needs none of it
    inbound: list[str] = Field(default_factory=list)  # shipment_ids
    source_doc: str


class CaseReason(str, Enum):
    missing_confirmation = "missing_confirmation"
    date_slip = "date_slip"
    no_shipment = "no_shipment"
    past_due = "past_due"
    doc_mismatch = "doc_mismatch"


class CaseState(str, Enum):
    open = "open"
    review = "review"
    contacted = "contacted"
    follow_up = "follow_up"
    parsed = "parsed"
    resolved = "resolved"
    escalated = "escalated"


# Allowed transitions. update_case rejects anything else.
TRANSITIONS: dict[CaseState, set[CaseState]] = {
    CaseState.open: {CaseState.review, CaseState.escalated, CaseState.resolved},
    CaseState.review: {CaseState.open, CaseState.contacted, CaseState.escalated},
    CaseState.contacted: {CaseState.parsed, CaseState.follow_up, CaseState.escalated, CaseState.resolved},
    CaseState.follow_up: {CaseState.review, CaseState.escalated, CaseState.resolved},
    CaseState.parsed: {CaseState.resolved, CaseState.follow_up, CaseState.escalated},
    CaseState.resolved: set(),
    CaseState.escalated: {CaseState.open, CaseState.resolved},
}


class ChaseCase(BaseModel):
    case_id: str  # "<po_number>-<po_line>-<reason>", stable across syncs
    po_number: str
    po_line: int
    supplier_id: str
    material_id: str
    reason: CaseReason
    priority: float  # higher = more urgent
    state: CaseState = CaseState.open
    attempts: int = 0
    next_action_at: Optional[datetime] = None
    owner_email: Optional[str] = None
    summary: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ParsedReply(BaseModel):
    date: Optional[str] = None  # ISO date the supplier now commits to
    qty: Optional[float] = None
    price: Optional[float] = None
    reason: Optional[str] = None


class Message(BaseModel):
    message_id: str
    case_id: Optional[str] = None
    direction: str  # out | in
    to: str
    sender: Optional[str] = None
    subject: str
    body: str
    language: Optional[str] = None
    sent_at: datetime
    parsed: Optional[ParsedReply] = None
    thread_ref: Optional[str] = None  # In-Reply-To / Message-ID used to match replies


class Person(BaseModel):
    name: str
    role: str
    email: Optional[str] = None


RECORD_TYPES: dict[str, type[BaseModel]] = {
    "supplier": Supplier,
    "order_line": OrderLine,
    "confirmation": Confirmation,
    "shipment": Shipment,
    "stock_cover": StockCover,
    "person": Person,
}
