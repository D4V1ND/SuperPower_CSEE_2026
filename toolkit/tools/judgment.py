"""Judgment tools (doc 02): deterministic checks, no LLM. Verdict enums are stable strings.

Local equivalents of radar functions doc 02 assumes (not in radar.py): workdays_between, net_ordered and run_out_with
live in toolkit/data.py (run_out_with is a simplified what-if over order_state.due_date, not radar itself).
Tolerances come from ctx.config (keys deadline, quantity, price, runway, offer); a missing key is an error.
These tools return facts and a recommended action only; they never approve anything financial.
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from toolkit import data
from toolkit.core import ErrorCode, ToolContext, ToolError, tool
from toolkit.tools.state import order_line_from_row


class Evidence(BaseModel):
    table: str
    key: str
    field: str
    value: str | float | None = None
    src_file: str | None = None
    src_row: int | None = None


class Fit(str, Enum):
    BETTER_OR_EQUAL = "BETTER_OR_EQUAL"
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"
    OUTSIDE_TOLERANCE = "OUTSIDE_TOLERANCE"
    UNKNOWN = "UNKNOWN"


class DeadlineVerdict(str, Enum):
    ON_TRACK = "ON_TRACK"
    AT_RISK = "AT_RISK"
    LINE_STOPPER = "LINE_STOPPER"
    NO_RUNOUT = "NO_RUNOUT"
    UNKNOWN = "UNKNOWN"


class QuantityVerdict(str, Enum):
    MATCHES = "MATCHES"
    SHORT_CONFIRMED = "SHORT_CONFIRMED"
    OVER_CONFIRMED = "OVER_CONFIRMED"
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"
    OVER_RECEIVED = "OVER_RECEIVED"
    BELOW_MOQ = "BELOW_MOQ"
    UNCONFIRMED = "UNCONFIRMED"
    UNKNOWN = "UNKNOWN"


class PriceVerdict(str, Enum):
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"
    BELOW_CONTRACT = "BELOW_CONTRACT"
    ABOVE_TOLERANCE = "ABOVE_TOLERANCE"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    NO_TERMS = "NO_TERMS"
    UNKNOWN = "UNKNOWN"


class RunwayBand(str, Enum):
    CRITICAL = "CRITICAL"
    SHORT = "SHORT"
    WATCH = "WATCH"
    COMFORTABLE = "COMFORTABLE"
    NO_RUNOUT = "NO_RUNOUT"
    UNKNOWN = "UNKNOWN"


class OfferFit(str, Enum):
    FULL_MATCH = "FULL_MATCH"
    ACCEPTABLE = "ACCEPTABLE"
    NEGOTIABLE = "NEGOTIABLE"
    UNACCEPTABLE = "UNACCEPTABLE"
    UNKNOWN = "UNKNOWN"


class OfferAction(str, Enum):
    ACCEPT = "ACCEPT"
    COUNTER = "COUNTER"
    REJECT = "REJECT"
    ESCALATE = "ESCALATE"


# ---------- helpers ----------

def cfg(ctx: ToolContext, *path: str) -> Any:
    cur: Any = ctx.config or {}
    for i, k in enumerate(path):
        if not isinstance(cur, dict) or k not in cur:
            raise ToolError(ErrorCode.INTERNAL, f"ConfigMissing: {'.'.join(path[:i + 1])}",
                            hint="Add the key to the customer config.")
        cur = cur[k]
    return cur


def _today(ctx: ToolContext) -> date:
    return ctx.now().date()


def _line(ctx: ToolContext, order_number: str, line_number: str) -> dict:
    r = data.order_row_by_line(ctx.claims_db, order_number, line_number)
    if r is None:
        raise ToolError(ErrorCode.NOT_FOUND, f"no Order Line {order_number}/{line_number}",
                        hint="Check the ids in the case; do not guess.")
    return r


def _ev(table, key, field, value, r=None) -> Evidence:
    return Evidence(table=table, key=key, field=field, value=value,
                    src_file=(r or {}).get("src_file"), src_row=(r or {}).get("src_row"))


def _within(delta: float, base: float, pct: float, abs_units: float, mode: str) -> bool:
    p = abs(delta) * 100 <= pct * abs(base) if base else delta == 0
    a = abs(delta) <= abs_units
    return (p and a) if mode == "both" else (p or a)


# ---------- check_deadline_risk ----------

class DeadlineRisk(BaseModel):
    order_number: str
    line_number: str
    part_id: str
    requested_date: date | None = None
    promised_date: date | None = None
    effective_arrival: date | None = None
    arrival_basis: Literal["offered", "shipment", "promised", "requested", "none"] = "none"
    run_out_day: date | None = None
    slack_workdays: int | None = None
    delay_days_vs_request: int | None = None
    verdict: DeadlineVerdict
    reason: str
    evidence: list[Evidence] = []


def _deadline(ctx: ToolContext, order_number: str, line_number: str, offered_date: date | None) -> DeadlineRisk:
    con, today = ctx.claims_db, _today(ctx)
    buffer_days, grace_days = cfg(ctx, "deadline", "buffer_workdays"), cfg(ctx, "deadline", "late_grace_days")
    r = _line(ctx, order_number, line_number)
    ol = order_line_from_row(con, r, today)
    part = r["part_id"]
    req, prom = data.parse_date(r.get("requested_date")), data.parse_date(r.get("promised_date"))
    base = dict(order_number=order_number, line_number=line_number, part_id=part, requested_date=req, promised_date=prom)
    ev = [_ev("order_state", f"{order_number}/{part}", "due_date", ol.due_date, r)]
    if r["status"] in ("cancelled", "delivered") or r["open_qty"] <= 0:
        return DeadlineRisk(**base, verdict=DeadlineVerdict.UNKNOWN, reason="not open: never chased", evidence=ev)
    ships = [s for s in data.shipments_for(con, order_number, part) if s.get("eta")]
    if offered_date:
        eff, basis = offered_date, "offered"
    elif ships:
        eff, basis = data.parse_date(max(s["eta"] for s in ships)), "shipment"
    elif ol.due_basis in ("confirmed", "promised"):
        eff, basis = data.parse_date(ol.due_date), "promised"
    elif req:
        eff, basis = req, "requested"
    else:
        eff, basis = None, "none"
    base.update(effective_arrival=eff, arrival_basis=basis)
    delay = (eff - req).days if eff and req else None
    base["delay_days_vs_request"] = delay
    if eff is None:
        return DeadlineRisk(**base, verdict=DeadlineVerdict.UNKNOWN, reason="no arrival date known", evidence=ev)
    warn = " Arrival is only the requested date, not confirmed by the Supplier." if basis == "requested" else ""
    ro = data.run_out_row(con, part)
    if ro is None or "cannot work out" in (ro.get("note") or ""):
        return DeadlineRisk(**base, verdict=DeadlineVerdict.UNKNOWN,
                            reason="no trusted Run-out Day: " + ((ro or {}).get("note") or "no run_out row") + warn, evidence=ev)
    if offered_date:
        ro_day = data.run_out_with(con, part, [(offered_date, float(r["open_qty"]))], today, drop_order=order_number)
    else:
        ro_day = data.parse_date(ro.get("run_out_day"))
    base["run_out_day"] = ro_day
    ev.append(_ev("run_out", part, "run_out_day", ro_day.isoformat() if ro_day else None))
    if ro_day is None:
        return DeadlineRisk(**base, verdict=DeadlineVerdict.NO_RUNOUT,
                            reason="no Run-out Day inside the horizon; lateness is only a delay." + warn, evidence=ev)
    slack = data.workdays_between(eff, ro_day)
    base["slack_workdays"] = slack
    note = " Slack is per Part: radar nets all open lines of the Part."
    if data.next_workday(eff) >= ro_day:
        v, why = DeadlineVerdict.LINE_STOPPER, f"arrival {eff} is on or after the Run-out Day {ro_day}."
    elif slack < buffer_days:
        v, why = DeadlineVerdict.AT_RISK, f"arrives {slack} production days before the Run-out Day, inside the buffer."
    elif delay is not None and delay > grace_days:
        v, why = DeadlineVerdict.AT_RISK, f"arrives {delay} days after the requested date."
    else:
        v, why = DeadlineVerdict.ON_TRACK, f"arrives {slack} production days before the Run-out Day."
    return DeadlineRisk(**base, verdict=v, reason=why + note + warn, evidence=ev)


@tool(layer="judgment", side_effect="read")
def check_deadline_risk(ctx: ToolContext,
                        order_number: Annotated[str, Field(description="Order number")],
                        line_number: Annotated[str, Field(description="Line number within the order")],
                        offered_date: Annotated[date | None, Field(description="A date the Supplier proposes; re-simulates the Run-out Day")] = None) -> DeadlineRisk:
    """Is the date this Order Line will arrive still early enough?
    Compares the expected arrival (or an offered_date you pass) with the Part's Run-out Day. Use when a confirmation is
    late or missing, a Shipment slips, or a Supplier proposes a new date. Returns LINE_STOPPER when the arrival is on or
    after the Run-out Day, AT_RISK inside the buffer, UNKNOWN when the data is not trusted. Read-only; does not contact anyone."""
    return _deadline(ctx, order_number, line_number, offered_date)


# ---------- check_quantity ----------

class QuantityCheck(BaseModel):
    order_number: str
    line_number: str
    part_id: str
    unit: str | None = None
    ordered: float
    confirmed: float | None = None
    received: float
    open_qty: float
    min_order_qty: float | None = None
    delta_confirmed: float | None = None
    delta_confirmed_pct: float | None = None
    delta_received: float
    verdict: QuantityVerdict
    reason: str
    evidence: list[Evidence] = []


def _quantity(ctx: ToolContext, order_number: str, line_number: str, offered_qty: float | None) -> QuantityCheck:
    con = ctx.claims_db
    r = _line(ctx, order_number, line_number)
    part, sup = r["part_id"], r.get("supplier_id")
    ol = order_line_from_row(con, r, _today(ctx))
    ordered = float(r["ordered_qty"] or 0)
    rec_rows = data.query(con, "select 1 from receipt_state where order_number=? and part_id=?", (order_number, part))
    received = data.received_total(con, order_number, part) if rec_rows else float(r.get("received_qty") or 0)
    open_q = max(ordered - received, 0.0)
    confirmed = offered_qty if offered_qty is not None else ol.confirmed_qty
    terms = [t for t in data.terms_rows(con, part, sup) if t["supplier_id"] == sup]
    moq = terms[0].get("min_order_qty") if terms else None
    p = data.query(con, "select unit from part where part_id=?", (part,))
    base = dict(order_number=order_number, line_number=line_number, part_id=part, unit=p[0]["unit"] if p else None,
                ordered=ordered, confirmed=confirmed, received=received, open_qty=open_q, min_order_qty=moq,
                delta_received=received - ordered)
    ev = [_ev("order_state", f"{order_number}/{part}", "ordered_qty", ordered, r)]
    if confirmed is not None:
        base["delta_confirmed"] = confirmed - ordered
        base["delta_confirmed_pct"] = (confirmed - ordered) / ordered * 100 if ordered else None
        ev.append(_ev("order_confirmation", f"{order_number}/{part}", "confirmed_qty", confirmed))
    if ordered <= 0:
        return QuantityCheck(**base, verdict=QuantityVerdict.UNKNOWN, reason="ordered quantity is 0 after netting", evidence=ev)
    tp, ta, tm = (cfg(ctx, "quantity", k) for k in ("tolerance_pct", "tolerance_abs_units", "tolerance_mode"))
    V = QuantityVerdict
    if confirmed is None and r["status"] == "open" and received == 0:
        v, why = V.UNCONFIRMED, "no confirmed quantity on record"
    elif confirmed is not None and not _within(confirmed - ordered, ordered, tp, ta, tm):
        v = V.SHORT_CONFIRMED if confirmed < ordered else V.OVER_CONFIRMED
        why = f"confirmed {confirmed:g} vs ordered {ordered:g}"
    elif received > ordered and not _within(received - ordered, ordered, tp, ta, tm):
        v, why = V.OVER_RECEIVED, f"received {received:g} vs ordered {ordered:g}"
    elif 0 < received < ordered and r["status"] == "open":
        v, why = V.PARTIALLY_RECEIVED, f"received {received:g} of {ordered:g}, {open_q:g} open"
    elif moq is not None and ordered < moq:
        v, why = V.BELOW_MOQ, f"ordered {ordered:g} below minimum order {moq:g}"
    else:
        v, why = V.MATCHES, "ordered, confirmed and received quantities agree"
    return QuantityCheck(**base, verdict=v, reason=why, evidence=ev)


@tool(layer="judgment", side_effect="read")
def check_quantity(ctx: ToolContext,
                   order_number: Annotated[str, Field(description="Order number")],
                   line_number: Annotated[str, Field(description="Line number within the order")],
                   offered_qty: Annotated[float | None, Field(description="Quantity a Supplier proposes; replaces the confirmed quantity")] = None) -> QuantityCheck:
    """Compares ordered, confirmed and received quantity for one Order Line, and the minimum order from the Agreed Terms.
    Use when a confirmation or delivery shows a different quantity, or before you chase for the rest. Returns what is
    open and a verdict (MATCHES, SHORT_CONFIRMED, UNCONFIRMED, PARTIALLY_RECEIVED, ...). Read-only; tolerance from customer config."""
    return _quantity(ctx, order_number, line_number, offered_qty)


# ---------- check_price ----------

class PriceCheck(BaseModel):
    order_number: str | None = None
    line_number: str | None = None
    supplier_id: str
    part_id: str
    contract_price: float | None = None
    contract_currency: str | None = None
    checked_price: float | None = None
    checked_currency: str | None = None
    checked_source: Literal["order_line", "offered"] = "order_line"
    delta_abs: float | None = None
    delta_pct: float | None = None
    exposure: float | None = None
    terms_note: str | None = None
    verdict: PriceVerdict
    reason: str
    evidence: list[Evidence] = []


def _price(ctx: ToolContext, supplier_id: str, part_id: str, order_number, line_number, offered_price, offered_currency,
           tol_pct: float | None = None) -> PriceCheck:
    con = ctx.claims_db
    row = None
    if order_number and line_number:
        row = _line(ctx, order_number, line_number)
    elif order_number:
        rs = data.order_rows(con, order_number, part_id)
        row = rs[0] if rs else None
    base = dict(order_number=order_number, line_number=line_number, supplier_id=supplier_id, part_id=part_id)
    if offered_price is not None:
        cp, cc, src = float(offered_price), offered_currency or (row or {}).get("currency"), "offered"
    elif row is not None:
        ol = order_line_from_row(con, row, _today(ctx))
        cp, cc, src = (ol.confirmed_price if ol.confirmed_price is not None else ol.unit_price), ol.currency, "order_line"
    else:
        raise ToolError(ErrorCode.INVALID_INPUT, "pass offered_price or an order_number", hint="Nothing to check.")
    base.update(checked_price=cp, checked_currency=cc, checked_source=src)
    terms = [t for t in data.terms_rows(con, part_id, supplier_id) if t["supplier_id"] == supplier_id]
    V = PriceVerdict
    if not terms:
        return PriceCheck(**base, verdict=V.NO_TERMS, reason=f"no Agreed Terms for {supplier_id}/{part_id}")
    t = terms[0]
    base.update(contract_price=t.get("unit_price"), contract_currency=t.get("currency"), terms_note=t.get("note"))
    ev = [_ev("agreed_terms", f"{part_id}/{supplier_id}", "unit_price", t.get("unit_price"), t)]
    if t.get("has_conflict") or cp is None or not t.get("unit_price"):
        return PriceCheck(**base, verdict=V.UNKNOWN, reason="contract price missing or conflicting, or no price to check", evidence=ev)
    k, kc = float(t["unit_price"]), t.get("currency")
    c = cp
    if cc and kc and cc != kc:
        rate = (ctx.config or {}).get("price", {}).get("fx", {}).get(f"{cc}_{kc}")
        if rate is None:
            return PriceCheck(**base, verdict=V.CURRENCY_MISMATCH, reason=f"{cc} vs {kc} and no fx rate in config", evidence=ev)
        c = cp * rate
    d = c - k
    pct = d / k * 100
    tp = tol_pct if tol_pct is not None else cfg(ctx, "price", "tolerance_pct")
    ta = ((ctx.config or {}).get("price", {}).get("tolerance_abs") or {}).get(kc, 0)
    within = abs(pct) <= tp or abs(d) <= ta
    open_q = float(row["open_qty"]) if row else None
    base.update(delta_abs=d, delta_pct=pct, exposure=d * open_q if open_q is not None else None)
    if within:
        v = V.WITHIN_TOLERANCE
    else:
        v = V.BELOW_CONTRACT if d < 0 else V.ABOVE_TOLERANCE
    why = f"{c:g} vs contract {k:g} {kc} ({pct:+.2f}%)"
    if t.get("note"):
        why += f"; terms note: {t['note']}"
    return PriceCheck(**base, verdict=v, reason=why, evidence=ev)


@tool(layer="judgment", side_effect="read")
def check_price(ctx: ToolContext,
                supplier_id: Annotated[str, Field(description="Supplier id")],
                part_id: Annotated[str, Field(description="Part id")],
                order_number: Annotated[str | None, Field(description="Order number, to check the line's price and open quantity")] = None,
                line_number: Annotated[str | None, Field(description="Line number")] = None,
                offered_price: Annotated[float | None, Field(description="A price from a confirmation or notice")] = None,
                offered_currency: Annotated[str | None, Field(description="Currency of offered_price")] = None) -> PriceCheck:
    """Compares a unit price with the Agreed Terms for this Supplier and Part: the Order Line's price or an offered_price.
    Use when a price looks different. Returns contract price, difference in percent and money, exposure on the open
    quantity and a verdict. A price decrease (BELOW_CONTRACT) is reported but is no problem. Never compares across
    currencies without a configured rate. Read-only; a verdict is not an approval."""
    return _price(ctx, supplier_id, part_id, order_number, line_number, offered_price, offered_currency)


# ---------- compute_shortage_runway ----------

class Runway(BaseModel):
    part_id: str
    name: str | None = None
    stock: float | None = None
    daily_use: float = 0
    run_out_day: date | None = None
    next_arrival: date | None = None
    next_arrival_qty: float | None = None
    runway_workdays: int | None = None
    cover_days_no_incoming: float | None = None
    band: RunwayBand
    note: str = ""


class RunwayReport(BaseModel):
    as_of: date
    parts: list[Runway]


@tool(layer="judgment", side_effect="read")
def compute_shortage_runway(ctx: ToolContext,
                            part_ids: Annotated[list[str] | None, Field(description="Parts to report; omit for all")] = None,
                            within_workdays: Annotated[int | None, Field(description="Keep only Parts running out within this many production days")] = None) -> RunwayReport:
    """How long does the Stock of a Part last? Reads the Shortage Radar for one or several Parts and returns the Run-out
    Day, production days left and a band (CRITICAL, SHORT, WATCH, COMFORTABLE, NO_RUNOUT, UNKNOWN). Use to rank which
    Parts to chase first (Chase Priority) or to see how urgent a delay is. Days of cover without incoming is a separate
    field, never the Run-out Day. Built-in Parts and Parts with unknown stock are UNKNOWN, not safe."""
    con, today = ctx.claims_db, _today(ctx)
    crit, short, watch = (cfg(ctx, "runway", k) for k in ("critical_days", "short_days", "watch_days"))
    max_age = cfg(ctx, "runway", "max_stock_age_days")
    out: list[Runway] = []
    for r in data.query(con, "select * from run_out"):
        if part_ids is not None and r["part_id"] not in part_ids:
            continue
        note = r.get("note") or ""
        use = float(r.get("daily_use") or 0)
        d = data.parse_date(r.get("run_out_day"))
        stock = r.get("stock")
        st = data.stock_row(con, r["part_id"])
        if st and st.get("as_of") and (today - data.parse_date(st["as_of"])).days > max_age:
            note = (note + "; " if note else "") + f"stock count is from {st['as_of']}, older than {max_age} days"
        rw = data.workdays_between(today, d) if d else None
        if r.get("built_in_into"):
            band, note = RunwayBand.UNKNOWN, (note + "; " if note else "") + f"Built-in Part: look at {r['built_in_into']}"
        elif stock is None or "cannot work out" in note:
            band = RunwayBand.UNKNOWN
        elif d is None:
            band = RunwayBand.NO_RUNOUT
        elif rw <= crit:
            band = RunwayBand.CRITICAL
        elif rw <= short:
            band = RunwayBand.SHORT
        elif rw <= watch:
            band = RunwayBand.WATCH
        else:
            band = RunwayBand.COMFORTABLE
        out.append(Runway(part_id=r["part_id"], name=r.get("name"), stock=stock, daily_use=use, run_out_day=d,
                          next_arrival=data.parse_date(r.get("next_arrival_date")), next_arrival_qty=r.get("next_arrival_qty"),
                          runway_workdays=rw, cover_days_no_incoming=(stock / use if stock is not None and use > 0 else None),
                          band=band, note=note))
    if within_workdays is not None:
        out = [p for p in out if p.runway_workdays is not None and p.runway_workdays <= within_workdays]
    out.sort(key=lambda p: (p.run_out_day is None, p.run_out_day or date.max, p.part_id))
    return RunwayReport(as_of=today, parts=out)


# ---------- evaluate_offer ----------

class Offer(BaseModel):
    source: Literal["SAME_SUPPLIER_CHANGE", "OTHER_SUPPLIER_QUOTE"]
    supplier_id: str
    part_id: str
    quantity: float | None = None
    unit_price: float | None = None
    currency: str | None = None
    deliveries: list[tuple[date, float]] = []
    min_order_qty: float | None = None
    valid_until: date | None = None
    evidence_ref: str | None = None


class Baseline(BaseModel):
    order_number: str
    line_number: str
    part_id: str
    need_date: date | None = None
    need_qty: float
    ref_price: float | None = None
    ref_currency: str | None = None
    run_out_day: date | None = None
    daily_use: float = 0


class DimensionResult(BaseModel):
    fit: Fit
    original: str
    offered: str
    delta: str
    detail: dict = {}


class OfferEvaluation(BaseModel):
    baseline: Baseline
    offer: Offer
    time: DimensionResult
    quantity: DimensionResult
    price: DimensionResult
    protects_line: bool | None = None
    covered_workdays: float | None = None
    cost_impact: float | None = None
    fit: OfferFit
    action: OfferAction
    counter_points: list[str] = []
    score: int | None = None
    requires_human: bool = True
    reason: str
    evidence: list[Evidence] = []


def _pen(excess: float, tol: float) -> float:
    return max(0.0, min(1.0, excess / (2 * tol))) if tol > 0 else (1.0 if excess > 0 else 0.0)


def _evaluate(ctx: ToolContext, order_number: str, line_number: str, offer: Offer) -> OfferEvaluation:
    con, today = ctx.claims_db, _today(ctx)
    r = _line(ctx, order_number, line_number)
    part, sup = r["part_id"], r.get("supplier_id")
    if data.supplier_row(con, offer.supplier_id) is None:
        raise ToolError(ErrorCode.UNKNOWN_SUPPLIER, f"{offer.supplier_id} is not a known supplier", hint="Only known Suppliers can be evaluated.")
    if offer.part_id != part:
        raise ToolError(ErrorCode.INVALID_INPUT, f"offer is for {offer.part_id}, line is {part}")
    if (offer.source == "OTHER_SUPPLIER_QUOTE") == (offer.supplier_id == sup):
        raise ToolError(ErrorCode.INVALID_INPUT, "offer.source does not match the line's supplier",
                        hint="SAME_SUPPLIER_CHANGE needs the line's supplier, OTHER_SUPPLIER_QUOTE another one.")
    other = offer.source == "OTHER_SUPPLIER_QUOTE"
    ol = order_line_from_row(con, r, today)
    need_qty = float(r["open_qty"] or 0)
    terms = [t for t in data.terms_rows(con, part, sup) if t["supplier_id"] == sup]
    ref_price = terms[0]["unit_price"] if terms and terms[0].get("unit_price") else ol.unit_price
    ref_cur = terms[0].get("currency") if terms and terms[0].get("unit_price") else ol.currency
    ro = data.run_out_row(con, part) or {}
    ro_day = data.parse_date(ro.get("run_out_day"))
    daily = float(ro.get("daily_use") or 0)
    need_date = data.parse_date(r.get("requested_date"))
    bl = Baseline(order_number=order_number, line_number=line_number, part_id=part, need_date=need_date, need_qty=need_qty,
                  ref_price=ref_price, ref_currency=ref_cur, run_out_day=ro_day, daily_use=daily)
    current = _deadline(ctx, order_number, line_number, None)
    stopper = current.verdict == DeadlineVerdict.LINE_STOPPER
    F = Fit
    # time
    protects = None
    dl = sorted(offer.deliveries)
    if dl and need_date:
        last = dl[-1][0]
        risk = _deadline(ctx, order_number, line_number, last)
        late = (last - need_date).days
        tol_days = cfg(ctx, "offer", "time", "tolerance_days")
        if last <= need_date:
            tf = F.BETTER_OR_EQUAL
        elif late <= tol_days and risk.verdict != DeadlineVerdict.LINE_STOPPER:
            tf = F.WITHIN_TOLERANCE
        else:
            tf = F.OUTSIDE_TOLERANCE
        ro_wo = data.run_out_with(con, part, [], today, drop_order=order_number)
        protects = True if ro_wo is None else data.next_workday(dl[0][0]) < ro_wo
        time_res = DimensionResult(fit=tf, original=str(need_date), offered=", ".join(f"{d} x{q:g}" for d, q in dl),
                                   delta=f"{late:+d} days", detail={"late_days": late, "deadline_verdict": risk.verdict.value})
        time_pen = _pen(max(late - tol_days, 0), tol_days)
    elif dl:
        time_res = DimensionResult(fit=F.UNKNOWN, original="none", offered=str(dl[-1][0]), delta="n/a", detail={})
        time_pen = 0.0
    else:
        time_res = DimensionResult(fit=F.BETTER_OR_EQUAL, original=str(need_date), offered="not stated (unchanged)",
                                   delta="0 days", detail={"inherited": True})
        time_pen = 0.0
    # quantity
    tp, ta, tm = (cfg(ctx, "quantity", k) for k in ("tolerance_pct", "tolerance_abs_units", "tolerance_mode"))
    total = sum(q for _, q in dl) if dl else offer.quantity
    if need_qty <= 0:
        qty_res, qty_pen = DimensionResult(fit=F.UNKNOWN, original="0", offered=str(total), delta="n/a"), 0.0
    elif total is None:
        qty_res = DimensionResult(fit=F.BETTER_OR_EQUAL, original=f"{need_qty:g}", offered="not stated (unchanged)", delta="0", detail={"inherited": True})
        qty_pen = 0.0
    else:
        d = total - need_qty
        if d >= 0:
            qf = F.BETTER_OR_EQUAL
        elif _within(d, need_qty, tp, ta, tm):
            qf = F.WITHIN_TOLERANCE
        else:
            qf = F.OUTSIDE_TOLERANCE
        if offer.min_order_qty and offer.min_order_qty > need_qty * (1 + tp / 100):
            qf = F.OUTSIDE_TOLERANCE
        qty_res = DimensionResult(fit=qf, original=f"{need_qty:g}", offered=f"{total:g}", delta=f"{d:+g}",
                                  detail={"short_pct": max(-d, 0) / need_qty * 100, "min_order_qty": offer.min_order_qty})
        qty_pen = _pen(max(max(-d, 0) / need_qty * 100 - tp, 0), tp)
    covered = (total / daily) if (total is not None and daily > 0) else None
    # price
    cost, price_pen = None, 0.0
    tol = cfg(ctx, "offer", "price", "tolerance_pct_alt") if other else cfg(ctx, "price", "tolerance_pct")
    if offer.unit_price is None:
        price_res = DimensionResult(fit=F.UNKNOWN if ref_price is None and False else F.BETTER_OR_EQUAL,
                                    original=f"{ref_price}", offered="not stated (unchanged)", delta="0", detail={"inherited": True})
    elif not ref_price:
        price_res = DimensionResult(fit=F.UNKNOWN, original="none", offered=str(offer.unit_price), delta="n/a", detail={"reason": "no reference price"})
    else:
        c, rate = offer.unit_price, 1.0
        occ = offer.currency or ref_cur
        if occ and ref_cur and occ != ref_cur:
            rate = ((ctx.config or {}).get("price", {}).get("fx", {})).get(f"{occ}_{ref_cur}")
        if rate is None:
            price_res = DimensionResult(fit=F.UNKNOWN, original=f"{ref_price} {ref_cur}", offered=f"{c} {occ}", delta="n/a",
                                        detail={"reason": "no fx rate in config"})
        else:
            c = c * rate
            dp = (c - ref_price) / ref_price * 100
            ta_p = ((ctx.config or {}).get("price", {}).get("tolerance_abs") or {}).get(ref_cur, 0)
            pf = F.BETTER_OR_EQUAL if c <= ref_price else (F.WITHIN_TOLERANCE if (dp <= tol or c - ref_price <= ta_p) else F.OUTSIDE_TOLERANCE)
            cost = (c - ref_price) * (total if total is not None else need_qty)
            price_pen = _pen(max(dp - tol, 0), tol)
            detail = {"delta_pct": dp, "tolerance_pct": tol}
            if other:
                own = [t for t in data.terms_rows(con, part, offer.supplier_id) if t["supplier_id"] == offer.supplier_id]
                if own and own[0].get("unit_price"):
                    detail["own_terms_price"] = own[0]["unit_price"]
            price_res = DimensionResult(fit=pf, original=f"{ref_price} {ref_cur}", offered=f"{offer.unit_price} {occ}",
                                        delta=f"{dp:+.2f}%", detail=detail)
    # overall
    dims = {"time": time_res, "quantity": qty_res, "price": price_res}
    fits = [d.fit for d in dims.values()]
    outside = {k for k, d in dims.items() if d.fit == F.OUTSIDE_TOLERANCE}
    negotiable = set(cfg(ctx, "offer", "negotiable"))
    if stopper:
        negotiable.discard("quantity")
    if F.UNKNOWN in fits:
        fit = OfferFit.UNKNOWN
    elif stopper and protects is False:
        fit = OfferFit.UNACCEPTABLE
    elif all(f == F.BETTER_OR_EQUAL for f in fits):
        fit = OfferFit.FULL_MATCH
    elif not outside:
        fit = OfferFit.ACCEPTABLE
    elif outside <= negotiable:
        fit = OfferFit.NEGOTIABLE
    else:
        fit = OfferFit.UNACCEPTABLE
    # action (a recommendation only)
    A, why = OfferAction, ""
    counter: list[str] = []
    if offer.valid_until and offer.valid_until < today:
        action, why = A.REJECT, f"offer expired on {offer.valid_until}"
    else:
        if fit == OfferFit.NEGOTIABLE:
            if "price" in outside:
                counter.append(f"price: back to {ref_price} {ref_cur}")
            if "time" in outside:
                if dl and daily > 0 and ro_day:
                    counter.append(f"split: {daily:g} per production day until {ro_day}, rest by {need_date}")
                else:
                    counter.append(f"date: on or before {need_date}")
            if "quantity" in outside:
                counter.append(f"quantity: {need_qty:g}")
        if not other:
            action = {OfferFit.FULL_MATCH: A.ACCEPT, OfferFit.ACCEPTABLE: A.ACCEPT, OfferFit.NEGOTIABLE: A.COUNTER,
                      OfferFit.UNACCEPTABLE: A.ESCALATE if stopper else A.REJECT, OfferFit.UNKNOWN: A.ESCALATE}[fit]
        else:
            if fit == OfferFit.UNACCEPTABLE:
                action = A.REJECT
            elif fit == OfferFit.NEGOTIABLE and cfg(ctx, "offer", "counter_other_supplier"):
                action = A.COUNTER
            else:
                action = A.ESCALATE
            why = "switching or splitting an order to another Supplier is a commit for a human"
        if offer.valid_until and (offer.valid_until - today).days <= cfg(ctx, "offer", "valid_until_warn_days"):
            why += f" Decide by {offer.valid_until}."
    if not why:
        why = f"fit {fit.value}: time {time_res.fit.value}, quantity {qty_res.fit.value}, price {price_res.fit.value}"
    if other:
        assert action != A.ACCEPT
    score = None
    if fit != OfferFit.UNKNOWN:
        w = cfg(ctx, "offer", "weights")
        score = round(100 - 100 * (w["time"] * time_pen + w["quantity"] * qty_pen + w["price"] * price_pen))
    human = action == A.ESCALATE or other or (cost is not None and cost > 0)
    ev = [_ev("order_state", f"{order_number}/{part}", "requested_date", str(need_date), r)]
    if offer.evidence_ref:
        ev.append(_ev("offer", offer.evidence_ref, "offer", offer.supplier_id))
    return OfferEvaluation(baseline=bl, offer=offer, time=time_res, quantity=qty_res, price=price_res, protects_line=protects,
                           covered_workdays=covered, cost_impact=cost, fit=fit, action=action, counter_points=counter,
                           score=score, requires_human=human, reason=why, evidence=ev)


@tool(layer="judgment", side_effect="read")
def evaluate_offer(ctx: ToolContext,
                   order_number: Annotated[str, Field(description="Order number of the line the offer is about")],
                   line_number: Annotated[str, Field(description="Line number")],
                   offer: Annotated[Offer, Field(description="The offer read from the Supplier's reply; unstated fields stay null")]) -> OfferEvaluation:
    """Scores a Supplier's offer against the original conditions of an Order Line: time, quantity and price.
    Works for the current Supplier changing date, quantity or price (SAME_SUPPLIER_CHANGE) and for a quote from another
    known Supplier (OTHER_SUPPLIER_QUOTE). Returns a fit per dimension, an overall fit, facts (cost_impact,
    protects_line) and a RECOMMENDED action: ACCEPT, COUNTER, REJECT or ESCALATE. It never binds anything; anything
    financial still needs a human, and another Supplier's quote is never ACCEPT. Call once per offer."""
    return _evaluate(ctx, order_number, line_number, offer)
