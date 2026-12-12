"""Finds what to chase, from the data, through the toolkit's state and judgment tools. No model calls.

One case per Order Line: all triggers found on the line go into one case whose bundle combines their bundles,
so the Supplier gets one thread per line. Idempotent: a line that already has a case for its trigger (open or
closed) is never opened again, and an existing case is never touched.
"""
from __future__ import annotations

from toolkit import casestore as cs
from toolkit import data
from toolkit.core import ToolContext

TRIGGER_ORDER = ("line_stopper", "price_diff", "qty_diff", "late_confirmation", "shipment_delay", "data_mismatch")
LATE_DEADLINE = {"AT_RISK", "LINE_STOPPER"}
PRICE_OFF = {"ABOVE_TOLERANCE", "CURRENCY_MISMATCH"}
QTY_OFF = {"SHORT_CONFIRMED", "OVER_CONFIRMED", "BELOW_MOQ"}


def _ctx(tm) -> ToolContext:
    return ToolContext(case_id="", claims_db=tm.claims_db, case_db=tm.case_db, config=tm.config, now=tm.clock)


def _tool(tm, ctx, name: str, **args) -> dict:
    """Run a toolkit tool as system code (no bundle: detection is not an agent). {} on a tool error."""
    out = tm.registry.get(name).call(ctx, args)
    return out["result"] if out.get("ok") else {}


def triggers(tm, ctx, cand: dict) -> tuple[list[str], dict]:
    """Trigger types for one chase candidate (from list_open_order_lines), most urgent first, plus the checks."""
    line = cand["line"]
    order, line_no, part, sup = line["order_number"], line["line_numbers"][0], line["part_id"], line["supplier_id"]
    risk = _tool(tm, ctx, "check_deadline_risk", order_number=order, line_number=line_no)
    price = _tool(tm, ctx, "check_price", supplier_id=sup, part_id=part, order_number=order, line_number=line_no)
    qty = _tool(tm, ctx, "check_quantity", order_number=order, line_number=line_no)
    found = set()
    if cand["line_stopper"]:
        found.add("line_stopper")
    if price.get("verdict") in PRICE_OFF:
        found.add("price_diff")
    if qty.get("verdict") in QTY_OFF:
        found.add("qty_diff")
    ordered = data.parse_date(line.get("order_date"))
    order_age = (ctx.now().date() - ordered).days if ordered else 0
    if not _confirmed(line) and order_age > int(tm.config["deadline"]["late_grace_days"]):
        found.add("late_confirmation")
    if _confirmed(line) and (risk.get("verdict") in LATE_DEADLINE or line.get("days_overdue")):
        found.add("shipment_delay")
    if line.get("has_conflict") and not found:  # data_check sends no mail: combined in, it would mute the chase
        found.add("data_mismatch")
    checks = {"deadline": risk.get("verdict"), "price": price.get("verdict"), "quantity": qty.get("verdict")}
    return [t for t in TRIGGER_ORDER if t in found], checks


def _confirmed(line: dict) -> bool:
    return line["due_basis"] == "confirmed" or line.get("promised_date") is not None


def _bundle(tm, found: list[str], line: dict) -> str:
    names = [tm.bundle_for_trigger(t, has_promised_date=_confirmed(line)) for t in found]
    return tm.get_bundle([n for n in names if n]).name


def _has_case(con, order: str, line_no: str, trigger: str) -> bool:
    return con.execute('SELECT 1 FROM "case" WHERE order_number=? AND line_number=? AND trigger_type=?',
                       (order, line_no, trigger)).fetchone() is not None


def _has_open_case(con, order: str, line_no: str) -> bool:
    return con.execute("""SELECT 1 FROM "case" WHERE order_number=? AND line_number=? AND state<>'closed'""",
                       (order, line_no)).fetchone() is not None


def detect(tm) -> list[dict]:
    """Open a case for every Order Line that needs chasing and has none yet. Returns the cases opened now,
    in Chase Priority order (list_open_order_lines already sorts by Run-out Day)."""
    ctx = _ctx(tm)
    # ponytail: list_open_order_lines caps at 50 lines; page by supplier_id when a Customer has more open lines
    cands = _tool(tm, ctx, "list_open_order_lines", limit=50).get("items", [])
    opened = []
    for cand in cands:
        line = cand["line"]
        if not line.get("supplier_id") or not line.get("line_numbers"):
            continue
        found, checks = triggers(tm, ctx, cand)
        if not found:
            continue
        order, line_no = line["order_number"], str(line["line_numbers"][0])
        # ponytail: a closed case blocks the same trigger on the line for good; reopen with parent_case_id if needed
        if _has_open_case(tm.case_db, order, line_no) or _has_case(tm.case_db, order, line_no, found[0]):
            continue
        terms = (_tool(tm, ctx, "get_agreed_terms", part_id=line["part_id"], supplier_id=line["supplier_id"])
                 .get("items") or [{}])[0]
        case = cs.case_open(
            tm.case_db, trigger_type=found[0], supplier_id=line["supplier_id"], bundle=_bundle(tm, found, line),
            order_number=order, line_number=line_no, part_id=line["part_id"],
            need_date=cand.get("run_out_day") or line.get("requested_date"),
            snapshot={"line": line, "run_out_day": cand.get("run_out_day"), "run_out_note": cand.get("run_out_note"),
                      "line_stopper": cand["line_stopper"], "triggers": found, "checks": checks},
            original_terms={"quantity": line["ordered_qty"], "currency": terms.get("currency") or line.get("currency"),
                            "unit_price": terms.get("unit_price") if terms.get("supplier_known") else line.get("unit_price"),
                            "requested_date": line.get("requested_date")},
            now=tm.clock(), actor="system:detect")
        opened.append(case)
    return opened
