"""State tools (doc 01): read-only lookups over the resolved tables.

Deviation from doc 01: toolkit.core requires every tool to return a Pydantic model, so list and Optional results are
wrapped (`items` + `truncated`, or `found`). Unknown ids give an empty wrapper, never an error.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from toolkit import data
from toolkit.core import ToolContext, tool

CAP = 50


class Source(BaseModel):
    src_file: str
    src_row: int | None = None
    src_time: str = ""


class DataGap(BaseModel):
    src_file: str
    object: str | None = None
    reason: str


def _src(r: dict) -> list[Source]:
    return [Source(src_file=r["src_file"], src_row=r.get("src_row"), src_time=str(r.get("src_time") or ""))] if r.get("src_file") else []


def _today(ctx: ToolContext) -> date:
    return ctx.now().date()


def _gaps(ctx, obj) -> list[DataGap]:
    return [DataGap(src_file=g["src_file"], object=g.get("object"), reason=g["reason"]) for g in data.data_gaps(ctx.claims_db, obj)]


# ---------- order lines ----------

class OrderLine(BaseModel):
    order_number: str
    part_id: str
    supplier_id: str | None = None
    line_numbers: list[str] = []
    ordered_qty: float
    received_qty: float
    open_qty: float
    unit_price: float | None = None
    currency: str | None = None
    order_date: str | None = None
    requested_date: str | None = None
    promised_date: str | None = None
    confirmed_qty: float | None = None
    confirmed_price: float | None = None
    due_date: str | None = None
    due_basis: Literal["confirmed", "promised", "requested", "none"] = "none"
    status: Literal["open", "awaiting_approval", "delivered", "cancelled"]
    days_overdue: int | None = None
    has_conflict: bool = False
    confirmation_source: str = data.DEGRADED_SOURCE
    missing: list[str] = []
    sources: list[Source] = []


def order_line_from_row(con, r: dict, today: date) -> OrderLine:
    full = data.has_table(con, "order_confirmation")  # degraded mode: confirmed_* always None
    conf = data.confirmation(con, r["order_number"], r["part_id"]) if full else None
    cdate = ((conf or {}).get("confirmed_date") or r.get("confirmed_date")) if full else None
    cqty = ((conf or {}).get("confirmed_qty") if conf else r.get("confirmed_qty")) if full else None
    cprice = ((conf or {}).get("confirmed_price") if conf else r.get("confirmed_price")) if full else None
    due = cdate or r.get("due_date") or r.get("promised_date") or r.get("requested_date")
    basis = "confirmed" if cdate else (r.get("due_basis") if r.get("due_basis") in ("promised", "requested", "none") else None)
    if basis is None:
        basis = "promised" if r.get("promised_date") else ("requested" if r.get("requested_date") else "none")
    dd = data.parse_date(due)
    overdue = (today - dd).days if (dd and r["status"] == "open" and dd < today and r["open_qty"] > 0) else None
    missing = [f for f in ("supplier_id", "unit_price", "requested_date", "promised_date") if r.get(f) is None]
    return OrderLine(
        order_number=r["order_number"], part_id=r["part_id"], supplier_id=r.get("supplier_id"),
        line_numbers=[str(x) for x in data.jlist(r.get("line_numbers"))],
        ordered_qty=r["ordered_qty"] or 0, received_qty=r["received_qty"] or 0, open_qty=r["open_qty"] or 0,
        unit_price=r.get("unit_price"), currency=r.get("currency"), order_date=r.get("order_date"),
        requested_date=r.get("requested_date"), promised_date=r.get("promised_date"),
        confirmed_qty=cqty, confirmed_price=cprice, due_date=due, due_basis=basis, status=r["status"],
        days_overdue=overdue, has_conflict=bool(r.get("has_conflict")),
        confirmation_source=data.confirmation_source(con), missing=missing, sources=_src(r))


class OrderLines(BaseModel):
    items: list[OrderLine]
    truncated: bool = False
    confirmation_source: str = data.DEGRADED_SOURCE


@tool(layer="state", side_effect="read")
def get_order_line(ctx: ToolContext,
                   order_number: Annotated[str, Field(description="Purchase order number")],
                   part_id: Annotated[str | None, Field(description="Part id to narrow to one line")] = None) -> OrderLines:
    """Look up purchase order positions by order number (and Part).
    Returns net ordered, received and open quantity, price, the date we requested, the date the Supplier confirmed
    (null = not confirmed) and the date we are counting on (due_date, with due_basis). Use it first in any case that
    starts from an order. Missing facts are null and listed in `missing`, never 0. confirmation_source tells how weak
    the confirmation signal is. Do not chase cancelled or delivered lines. Empty items = unknown order."""
    con, today = ctx.claims_db, _today(ctx)
    items = [order_line_from_row(con, r, today) for r in data.order_rows(con, order_number, part_id)]
    return OrderLines(items=items[:CAP], truncated=len(items) > CAP, confirmation_source=data.confirmation_source(con))


class ChaseCandidate(BaseModel):
    line: OrderLine
    run_out_day: str | None = None
    run_out_note: str = ""
    line_stopper: bool = False
    priority_rank: int


class ChaseCandidates(BaseModel):
    items: list[ChaseCandidate]
    truncated: bool = False


@tool(layer="state", side_effect="read")
def list_open_order_lines(ctx: ToolContext,
                          supplier_id: Annotated[str | None, Field(description="Only this Supplier")] = None,
                          part_id: Annotated[str | None, Field(description="Only this Part")] = None,
                          unconfirmed_only: Annotated[bool, Field(description="Only lines without a Supplier confirmation")] = False,
                          overdue_only: Annotated[bool, Field(description="Only lines past their due date")] = False,
                          line_stopper: Annotated[bool, Field(description="Only late lines arriving after the Run-out Day")] = False,
                          limit: Annotated[int, Field(description="Max rows, at most 50")] = 50) -> ChaseCandidates:
    """List open Order Lines, most urgent first (earliest Run-out Day of the Part).
    Use it to find what to chase. line_stopper=true keeps lines whose arrival falls after the Run-out Day.
    A null Run-out Day is not safe (Built-in Part, left-out file): those sort last, read run_out_note."""
    con, today = ctx.claims_db, _today(ctx)
    rows = data.query(con, "select * from order_state where status='open'")
    out = []
    for r in rows:
        if (supplier_id and r["supplier_id"] != supplier_id) or (part_id and r["part_id"] != part_id):
            continue
        line = order_line_from_row(con, r, today)
        if unconfirmed_only and line.due_basis == "confirmed":
            continue
        if unconfirmed_only and not data.has_table(con, "order_confirmation") and r.get("promised_date") is not None:
            continue
        if overdue_only and line.days_overdue is None:
            continue
        ro = data.run_out_row(con, r["part_id"]) or {}
        ships = [s for s in data.shipments_for(con, r["order_number"], r["part_id"]) if s.get("eta")]
        arrival = max((s["eta"] for s in ships), default=None) or line.due_date
        stopper = bool(ro.get("run_out_day") and arrival and arrival > ro["run_out_day"])
        if line_stopper and not stopper:
            continue
        out.append((ro.get("run_out_day") or "9999-12-31", r["order_number"], r["part_id"],
                    ChaseCandidate(line=line, run_out_day=ro.get("run_out_day"), run_out_note=ro.get("note") or "",
                                   line_stopper=stopper, priority_rank=0)))
    out.sort(key=lambda t: t[:3])
    lim = max(1, min(limit, CAP))
    items = []
    for i, t in enumerate(out[:lim], 1):
        t[3].priority_rank = i
        items.append(t[3])
    return ChaseCandidates(items=items, truncated=len(out) > lim)


# ---------- terms, suppliers ----------

class AgreedTerms(BaseModel):
    part_id: str
    supplier_id: str | None = None
    unit_price: float | None = None
    currency: str | None = None
    lead_time_days: float | None = None
    min_order_qty: float | None = None
    note: str | None = None
    supplier_known: bool
    has_conflict: bool = False
    sources: list[Source] = []


def _terms(r: dict, supplier_id: str | None) -> AgreedTerms:
    return AgreedTerms(part_id=r["part_id"], supplier_id=r["supplier_id"], unit_price=r.get("unit_price"),
                       currency=r.get("currency"), lead_time_days=r.get("lead_time_days"),
                       min_order_qty=r.get("min_order_qty"), note=r.get("note"),
                       supplier_known=r["supplier_id"] is not None and (supplier_id is None or r["supplier_id"] == supplier_id),
                       has_conflict=bool(r.get("has_conflict")), sources=_src(r))


class TermsList(BaseModel):
    items: list[AgreedTerms]
    truncated: bool = False


@tool(layer="state", side_effect="read")
def get_agreed_terms(ctx: ToolContext,
                     part_id: Annotated[str, Field(description="Part id")],
                     supplier_id: Annotated[str | None, Field(description="Supplier id; omit for all Suppliers")] = None) -> TermsList:
    """Agreed Terms for a Part with a Supplier: price, currency, lead time, minimum order, free-text note.
    The reference when an order or confirmation looks off. Exact Supplier match first, then rows without a Supplier
    (supplier_known=false, not binding). No row means no known contract: do not invent a price. Never compare
    prices across currencies; the tolerance is not in the terms, it is customer config."""
    rows = data.terms_rows(ctx.claims_db, part_id, supplier_id)
    return TermsList(items=[_terms(r, supplier_id) for r in rows][:CAP], truncated=len(rows) > CAP)


class Supplier(BaseModel):
    supplier_id: str
    name: str | None = None
    country: str | None = None
    email: str | None = None
    language: str | None = None
    open_lines: int = 0
    late_lines: int = 0
    missing: list[str] = []


def _supplier(con, r: dict, today: date) -> Supplier:
    o, l = data.supplier_counts(con, r["supplier_id"], today)
    miss = [f for f in ("name", "country", "email", "language") if not r.get(f)]
    return Supplier(supplier_id=r["supplier_id"], name=r.get("name"), country=r.get("country"), email=r.get("email"),
                    language=r.get("language"), open_lines=o, late_lines=l, missing=miss)


class SupplierResult(BaseModel):
    supplier: Supplier | None = None
    found: bool = False


@tool(layer="state", side_effect="read")
def get_supplier(ctx: ToolContext,
                 supplier_id: Annotated[str, Field(description="Supplier id")]) -> SupplierResult:
    """Contact data of a known Supplier (name, country, email, language to write in) and counts of open and late lines.
    Agents may only contact Suppliers that exist here. found=false: not a known Supplier, do not contact.
    Email null: missing lists "email"; escalate to a human instead of writing."""
    r = data.supplier_row(ctx.claims_db, supplier_id)
    if r is None:
        return SupplierResult()
    return SupplierResult(supplier=_supplier(ctx.claims_db, r, _today(ctx)), found=True)


class SupplierList(BaseModel):
    items: list[Supplier]
    truncated: bool = False


@tool(layer="state", side_effect="read")
def list_known_suppliers(ctx: ToolContext,
                         part_id: Annotated[str | None, Field(description="Only Suppliers already supplying this Part")] = None) -> SupplierList:
    """All Suppliers we hold in memory, optionally those that already deliver a Part (in terms or orders).
    The only pool allowed for RFQs."""
    con = ctx.claims_db
    rows = data.query(con, "select * from supplier order by supplier_id")
    if part_id:
        ids = {r["supplier_id"] for r in data.terms_rows(con, part_id)} | {
            r["supplier_id"] for r in data.query(con, "select supplier_id from order_state where part_id=?", (part_id,))}
        rows = [r for r in rows if r["supplier_id"] in ids]
    return SupplierList(items=[_supplier(con, r, _today(ctx)) for r in rows[:CAP]], truncated=len(rows) > CAP)


class Candidate(BaseModel):
    supplier: Supplier
    basis: Literal["terms_for_part", "past_orders_for_part", "similar_parts", "same_product_parts"]
    evidence_parts: list[str] = []
    last_order_date: str | None = None
    terms: AgreedTerms | None = None
    open_lines: int = 0
    late_lines: int = 0


class Candidates(BaseModel):
    items: list[Candidate]
    unreachable: list[str] = []


@tool(layer="state", side_effect="read")
def find_alternative_suppliers(ctx: ToolContext,
                               part_id: Annotated[str, Field(description="Part that needs another source")],
                               exclude_supplier_ids: Annotated[list[str], Field(description="Suppliers to leave out, e.g. the failing one")] = [],
                               limit: Annotated[int, Field(description="Max candidates")] = 5) -> Candidates:
    """Known Suppliers that could cover a Part when the current one cannot.
    Ranked by evidence: terms or past orders for this Part, then Suppliers of similar Parts (sharing words of the
    name, e.g. "die-cast aluminium"), then Suppliers of Parts used in the same products (weak).
    Excludes the failing Supplier and Suppliers without an email (listed in `unreachable`). Returns candidates only;
    contacting one is an action, placing the order is a commit for a human. Empty list: escalate."""
    con, today = ctx.claims_db, _today(ctx)
    excl = set(exclude_supplier_ids)
    known = {r["supplier_id"]: r for r in data.query(con, "select * from supplier")}
    found: dict[str, tuple[int, list[str], AgreedTerms | None]] = {}
    for r in data.terms_rows(con, part_id):
        if r["supplier_id"] in known and r["supplier_id"] not in excl:
            found[r["supplier_id"]] = (1, [part_id], _terms(r, r["supplier_id"]))
    for r in data.query(con, "select distinct supplier_id from order_state where part_id=? and (status='delivered' or received_qty>0)", (part_id,)):
        s = r["supplier_id"]
        if s in known and s not in excl and s not in found:
            found[s] = (2, [part_id], None)
    # ponytail: name words stand in for a part category the data does not carry; map a category field if one appears.
    words = lambda n: set(re.findall(r"[a-z]{4,}", (n or "").lower())) - {"with", "part", "assembly", "unit"}
    mine = words(next(iter(data.query(con, "select name from part where part_id=?", (part_id,))), {}).get("name"))
    for r in data.query(con, "select distinct o.supplier_id, o.part_id, p.name from order_state o join part p using (part_id) "
                             "where o.part_id<>?", (part_id,)):
        s = r["supplier_id"]
        if mine & words(r["name"]) and s in known and s not in excl and s not in found:
            found[s] = (3, [r["part_id"]], None)
        elif found.get(s, (0,))[0] == 3 and mine & words(r["name"]) and r["part_id"] not in found[s][1]:
            found[s][1].append(r["part_id"])
    prods = [r["product_id"] for r in data.query(con, "select distinct product_id from bom where part_id=?", (part_id,))]
    for p in prods:
        for b in data.query(con, "select part_id from bom where product_id=? and part_id<>?", (p, part_id)):
            for r in data.query(con, "select distinct supplier_id from order_state where part_id=?", (b["part_id"],)):
                s = r["supplier_id"]
                if s in known and s not in excl:
                    cur = found.get(s)
                    if cur is None:
                        found[s] = (4, [b["part_id"]], None)
                    elif cur[0] == 4 and b["part_id"] not in cur[1]:
                        cur[1].append(b["part_id"])
    cands, unreachable = [], []
    for s, (rank, ev, terms) in found.items():
        if not known[s].get("email"):
            unreachable.append(s)
            continue
        last = data.query(con, "select max(order_date) d from order_state where supplier_id=? and part_id in (%s)" %
                          ",".join("?" * len(ev)), (s, *ev))
        sup = _supplier(con, known[s], today)
        cands.append((rank, sup.late_lines, s, Candidate(
            supplier=sup, basis=("terms_for_part", "past_orders_for_part", "similar_parts", "same_product_parts")[rank - 1],
            evidence_parts=ev, last_order_date=last[0]["d"] if last else None, terms=terms,
            open_lines=sup.open_lines, late_lines=sup.late_lines)))
    cands.sort(key=lambda t: t[:3])
    return Candidates(items=[c[3] for c in cands[:max(1, limit)]], unreachable=sorted(unreachable))


# ---------- shipments, receipts ----------

class Shipment(BaseModel):
    reference: str
    shipment_id: str | None = None
    order_numbers: list[str] = []
    part_ids: list[str] = []
    quantity: float | None = None
    eta: str | None = None
    eta_prev: str | None = None
    eta_slipped_days: int | None = None
    status: str | None = None
    updated_at: str | None = None
    split_unknown: bool = False
    has_conflict: bool = False
    sources: list[Source] = []


class Shipments(BaseModel):
    items: list[Shipment]
    truncated: bool = False


@tool(layer="state", side_effect="read")
def get_shipments(ctx: ToolContext,
                  order_number: Annotated[str | None, Field(description="Order number")] = None,
                  part_id: Annotated[str | None, Field(description="Part id")] = None) -> Shipments:
    """Shipments (left the Supplier, not yet arrived) carrying an order or Part, with expected arrival, status and slip.
    An empty list means nothing known on the way, not nothing on the way. split_unknown=true: the order is also on
    other shipments and the arrival may over-alarm. Status delivered without a receipt is a data-mismatch signal."""
    out = []
    for r in data.shipments_for(ctx.claims_db, order_number, part_id):
        eta, prev = data.parse_date(r.get("eta")), data.parse_date(r.get("eta_prev"))
        out.append(Shipment(
            reference=r["reference"], shipment_id=r.get("shipment_id"),
            order_numbers=sorted({o for o, _ in r["_carries"]}), part_ids=sorted({p for _, p in r["_carries"] if p != "*"}),
            quantity=r.get("quantity"), eta=r.get("eta"), eta_prev=r.get("eta_prev"),
            eta_slipped_days=(eta - prev).days if eta and prev else None, status=r.get("status"),
            updated_at=r.get("updated_at"), split_unknown=bool(r.get("split_unknown")),
            has_conflict=bool(r.get("has_conflict")), sources=_src(r)))
    return Shipments(items=out[:CAP], truncated=len(out) > CAP)


class Receipt(BaseModel):
    order_number: str
    part_id: str
    quantity: float
    receipt_date: str | None = None
    delivery_note: str | None = None
    source: Source | None = None


class Receipts(BaseModel):
    receipts: list[Receipt]
    total_qty: float
    after_stock_count_qty: float
    truncated: bool = False


@tool(layer="state", side_effect="read")
def get_receipts(ctx: ToolContext,
                 order_number: Annotated[str | None, Field(description="Order number")] = None,
                 part_id: Annotated[str | None, Field(description="Part id")] = None) -> Receipts:
    """Goods Receipts booked for an order or Part: what actually arrived and when.
    after_stock_count_qty is the part booked after the stock count date (not yet in Stock). Negative quantities
    (returns) are kept."""
    con = ctx.claims_db
    sql, p = "select * from receipt_state where 1=1", []
    if order_number:
        sql += " and order_number=?"; p.append(order_number)
    if part_id:
        sql += " and part_id=?"; p.append(part_id)
    rows = data.query(con, sql + " order by receipt_date desc", tuple(p))
    after = 0.0
    for r in rows:
        st = data.stock_row(con, r["part_id"])
        if st and st.get("as_of") and r.get("receipt_date") and r["receipt_date"] > st["as_of"]:
            after += r["quantity"]
    return Receipts(
        receipts=[Receipt(order_number=r["order_number"], part_id=r["part_id"], quantity=r["quantity"],
                          receipt_date=r.get("receipt_date"), delivery_note=r.get("delivery_note"),
                          source=(_src(r) or [None])[0]) for r in rows[:CAP]],
        total_qty=sum(r["quantity"] for r in rows), after_stock_count_qty=after, truncated=len(rows) > CAP)


# ---------- stock, run-out, bom ----------

class StockLevel(BaseModel):
    part_id: str
    quantity: float | None = None
    as_of: str | None = None
    data_gaps: list[DataGap] = []
    has_conflict: bool = False
    sources: list[Source] = []


class StockResult(BaseModel):
    stock: StockLevel | None = None
    found: bool = False


@tool(layer="state", side_effect="read")
def get_stock(ctx: ToolContext,
              part_id: Annotated[str, Field(description="Part id")]) -> StockResult:
    """Quantity of a Part held and the day of the count.
    Quantity is null (not 0) when a stock file was left out; see data_gaps. found=false: no stock row for this Part."""
    r = data.stock_row(ctx.claims_db, part_id)
    gaps = _gaps(ctx, "stock")
    if r is None:
        return StockResult(stock=StockLevel(part_id=part_id, data_gaps=gaps) if gaps else None, found=False)
    return StockResult(found=True, stock=StockLevel(part_id=part_id, quantity=r.get("quantity"), as_of=r.get("as_of"),
                                                    data_gaps=gaps, has_conflict=bool(r.get("has_conflict")), sources=_src(r)))


class RunOut(BaseModel):
    part_id: str
    name: str | None = None
    stock: float | None = None
    daily_use: float = 0
    run_out_day: str | None = None
    days_left: int | None = None
    next_arrival_date: str | None = None
    next_arrival_qty: float | None = None
    next_arrival_basis: str | None = None
    note: str = ""
    built_in_into: str | None = None
    data_gaps: list[DataGap] = []


class RunOutResult(BaseModel):
    run_out: RunOut | None = None
    found: bool = False


@tool(layer="state", side_effect="read")
def get_run_out(ctx: ToolContext,
                part_id: Annotated[str, Field(description="Part id")]) -> RunOutResult:
    """Run-out Day of a Part (first production day stock plus arrivals no longer cover use), daily use, next arrival
    and what to trust less. A null run_out_day is not "safe": read `note`. days_left counts production days (Mon-Fri).
    Built-in Part: follow built_in_into for urgency."""
    r = data.run_out_row(ctx.claims_db, part_id)
    if r is None:
        return RunOutResult()
    d = data.parse_date(r.get("run_out_day"))
    left = max(data.workdays_between(_today(ctx), d), 0) if d else None
    gaps = _gaps(ctx, "stock") if r.get("stock") is None else []
    return RunOutResult(found=True, run_out=RunOut(
        part_id=part_id, name=r.get("name"), stock=r.get("stock"), daily_use=r.get("daily_use") or 0,
        run_out_day=r.get("run_out_day"), days_left=left, next_arrival_date=r.get("next_arrival_date"),
        next_arrival_qty=r.get("next_arrival_qty"), next_arrival_basis=r.get("next_arrival_basis"),
        note=r.get("note") or "", built_in_into=r.get("built_in_into"), data_gaps=gaps))


class PartUse(BaseModel):
    product_id: str
    qty_per: float
    valid_from: str | None = None
    valid_to: str | None = None
    units_per_day: float | None = None
    daily_need: float | None = None


class BomAndPlan(BaseModel):
    part_id: str
    uses: list[PartUse]
    built_in_into: str | None = None


@tool(layer="state", side_effect="read")
def get_bom_and_plan(ctx: ToolContext,
                     part_id: Annotated[str, Field(description="Part id")]) -> BomAndPlan:
    """Which products a Part goes into, quantity per product, validity, and planned units per day.
    Shows what production a Supplier failure hits. Lines whose validity ended are dropped. For a Built-in Part the
    host Part's uses are reported (built_in_into names it)."""
    con, today = ctx.claims_db, _today(ctx)
    ro = data.run_out_row(con, part_id) or {}
    host = ro.get("built_in_into")
    rows = data.plan_use(con, host or part_id, today)
    uses = [PartUse(product_id=r["product_id"], qty_per=r["qty_per"], valid_from=r["valid_from"], valid_to=r["valid_to"],
                    units_per_day=r["units_per_day"],
                    daily_need=r["qty_per"] * r["units_per_day"] if r["units_per_day"] is not None else None) for r in rows]
    return BomAndPlan(part_id=part_id, uses=uses, built_in_into=host)


# ---------- conflicts, price history ----------

class Conflict(BaseModel):
    fact: str
    field: str = ""
    used: str
    claims: list[str] = []


class Conflicts(BaseModel):
    items: list[Conflict]
    truncated: bool = False


@tool(layer="state", side_effect="read")
def get_conflicts(ctx: ToolContext,
                  order_number: Annotated[str | None, Field(description="Order number")] = None,
                  part_id: Annotated[str | None, Field(description="Part id")] = None,
                  reference: Annotated[str | None, Field(description="Shipment reference")] = None) -> Conflicts:
    """Claims that disagree about a fact on an order, Part or shipment: the value in use and every disagreeing Claim
    with file and row. Cite them; do not pick a side."""
    rows = data.query(ctx.claims_db, "select * from conflicts")
    keys = [k for k in (order_number, part_id, reference) if k]
    out = []
    for r in rows:
        hay = f"{r.get('key') or ''} {r.get('fact') or ''}"
        if keys and not all(k in hay for k in keys):
            continue
        claims = r.get("claims")
        cl = data.jlist(claims) if isinstance(claims, str) and claims.startswith("[") else ([claims] if claims else [])
        out.append(Conflict(fact=r["fact"], field=r.get("field") or "", used=str(r.get("used")), claims=[str(c) for c in cl]))
    return Conflicts(items=out[:CAP], truncated=len(out) > CAP)


class PricePoint(BaseModel):
    order_number: str
    order_date: str | None = None
    unit_price: float
    currency: str | None = None
    supplier_id: str | None = None


class PriceHistory(BaseModel):
    items: list[PricePoint]


@tool(layer="state", side_effect="read")
def get_price_history(ctx: ToolContext,
                      part_id: Annotated[str, Field(description="Part id")],
                      supplier_id: Annotated[str | None, Field(description="Only this Supplier")] = None,
                      limit: Annotated[int, Field(description="Max rows")] = 10) -> PriceHistory:
    """Prices paid for a Part (optionally one Supplier) on earlier orders, newest first.
    Shows whether a price change is new or a repeat. Cancelled lines and lines without price are left out.
    Compare only within one currency."""
    sql, p = "select * from order_state where part_id=? and status<>'cancelled' and unit_price is not null", [part_id]
    if supplier_id:
        sql += " and supplier_id=?"; p.append(supplier_id)
    rows = data.query(ctx.claims_db, sql + " order by order_date desc limit ?", (*p, max(1, min(limit, CAP))))
    return PriceHistory(items=[PricePoint(order_number=r["order_number"], order_date=r.get("order_date"),
                                          unit_price=r["unit_price"], currency=r.get("currency"),
                                          supplier_id=r.get("supplier_id")) for r in rows])
