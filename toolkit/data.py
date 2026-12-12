"""Read access over SQLite to the resolved tables (doc 01 section 1).

Pure reads, no writes. Tables not yet produced by the data factory (order_confirmation, shipment_state, ...) are
handled: a missing table reads as empty, and order lines then run in degraded mode (confirmation_source =
"order_line.promised_date", confirmed_qty / confirmed_price None).

Local equivalents of radar functions doc 02 assumes (radar.workdays, net_ordered, run_out_with): `workdays_between`,
`net_ordered` (reads order_state.ordered_qty, already netted) and `run_out_with` (simplified what-if walk).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

DEGRADED_SOURCE = "order_line.promised_date"
FULL_SOURCE = "order_confirmation"
HORIZON_DAYS = 400


def has_table(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("select 1 from sqlite_master where type in ('table','view') and name=?", (name,)).fetchone() is not None


def query(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    """Run a SELECT; returns dicts. A missing table gives []."""
    try:
        cur = con.execute(sql, params)
    except sqlite3.OperationalError as e:
        if "no such table" in str(e) or "no such column" in str(e):
            return []
        raise
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def confirmation_source(con) -> str:
    return FULL_SOURCE if has_table(con, "order_confirmation") else DEGRADED_SOURCE


def parse_date(v) -> date | None:
    if v in (None, ""):
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def jlist(v) -> list:
    if v in (None, ""):
        return []
    try:
        out = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return [v]
    return out if isinstance(out, list) else [out]


# ---------- workdays (local equivalent of radar.workdays) ----------

def is_workday(d: date) -> bool:
    return d.weekday() < 5


def next_workday(d: date) -> date:
    while not is_workday(d):
        d += timedelta(days=1)
    return d


def workdays_between(start: date, end: date) -> int:
    """Production days from start up to (not including) end. Negative if end is before start.
    Weekend dates count as the next production day."""
    start, end = next_workday(start), next_workday(end)
    sign = 1
    if end < start:
        start, end, sign = end, start, -1
    n, d = 0, start
    while d < end:
        if is_workday(d):
            n += 1
        d += timedelta(days=1)
    return sign * n


# ---------- order lines ----------

def order_rows(con, order_number: str, part_id: str | None = None) -> list[dict]:
    sql, p = "select * from order_state where order_number=?", [order_number]
    if part_id:
        sql += " and part_id=?"; p.append(part_id)
    return query(con, sql + " order by part_id", tuple(p))


def order_row_by_line(con, order_number: str, line_number: str) -> dict | None:
    for r in order_rows(con, order_number):
        if str(line_number) in [str(x) for x in jlist(r.get("line_numbers"))]:
            return r
    return None


def confirmation(con, order_number: str, part_id: str) -> dict | None:
    rows = query(con, "select * from order_confirmation where order_number=? and part_id=? order by received_at desc",
                 (order_number, part_id))
    return rows[0] if rows else None


def net_ordered(con, order_number: str, part_id: str) -> float:
    rows = order_rows(con, order_number, part_id)
    return float(rows[0]["ordered_qty"]) if rows else 0.0


def received_total(con, order_number: str, part_id: str) -> float:
    r = query(con, "select coalesce(sum(quantity),0) s from receipt_state where order_number=? and part_id=?",
              (order_number, part_id))
    return float(r[0]["s"]) if r else 0.0


# ---------- master data ----------

def supplier_row(con, supplier_id: str) -> dict | None:
    r = query(con, "select * from supplier where supplier_id=?", (supplier_id,))
    return r[0] if r else None


def supplier_counts(con, supplier_id: str, today: date) -> tuple[int, int]:
    rows = query(con, "select due_date from order_state where supplier_id=? and status='open'", (supplier_id,))
    late = sum(1 for r in rows if (d := parse_date(r["due_date"])) and d < today)
    return len(rows), late


def terms_rows(con, part_id: str, supplier_id: str | None = None) -> list[dict]:
    rows = query(con, "select * from agreed_terms where part_id=?", (part_id,))
    if supplier_id is None:
        return rows
    exact = [r for r in rows if r["supplier_id"] == supplier_id]
    return exact + [r for r in rows if r["supplier_id"] is None]


def stock_row(con, part_id: str) -> dict | None:
    r = query(con, "select * from stock where part_id=?", (part_id,))
    return r[0] if r else None


def run_out_row(con, part_id: str) -> dict | None:
    r = query(con, "select * from run_out where part_id=?", (part_id,))
    return r[0] if r else None


def shipments_for(con, order_number: str | None = None, part_id: str | None = None) -> list[dict]:
    out = []
    for r in query(con, "select * from shipment_state order by reference"):
        carries = [tuple(c) for c in jlist(r.get("carries"))]
        if order_number or part_id:
            ok = any((order_number is None or o == order_number) and (part_id is None or p in (part_id, "*"))
                     for o, p in carries)
            if not ok:
                continue
        r["_carries"] = carries
        out.append(r)
    return out


def data_gaps(con, obj: str | None = None) -> list[dict]:
    if obj is None:
        return query(con, "select * from data_gaps")
    return query(con, "select * from data_gaps where object=?", (obj,))


def plan_use(con, part_id: str, today: date) -> list[dict]:
    rows = query(con, """select b.product_id, b.qty_per, b.valid_from, b.valid_to, p.units_per_day
                         from bom b left join production_plan p on p.product_id=b.product_id
                         where b.part_id=? order by b.product_id""", (part_id,))
    return [r for r in rows if not (r["valid_to"] and parse_date(r["valid_to"]) < today)]


# ---------- what-if (local equivalent of radar.run_out_with) ----------

def run_out_with(con, part_id: str, arrivals: list[tuple[date, float]], today: date,
                 drop_order: str | None = None) -> date | None:
    """Re-walk the production days: stock + open lines of the Part (at due_date) except `drop_order`, plus `arrivals`.
    Simplified: ignores shipments and uses order_state.due_date. None when stock is unknown, use is 0 or no run-out
    inside the horizon."""
    ro, st = run_out_row(con, part_id), stock_row(con, part_id)
    stock = (st or {}).get("quantity")
    if stock is None and ro:
        stock = ro.get("stock")
    use = (ro or {}).get("daily_use") or 0
    if stock is None or use <= 0:
        return None
    arr = list(arrivals)
    for r in query(con, "select order_number, open_qty, due_date from order_state where part_id=? and status='open'", (part_id,)):
        if r["order_number"] != drop_order and r["due_date"] and r["open_qty"]:
            arr.append((parse_date(r["due_date"]), float(r["open_qty"])))
    arr = [(next_workday(d), q) for d, q in arr]
    bal, d = float(stock), next_workday(today)
    for _ in range(HORIZON_DAYS):
        if is_workday(d):
            bal += sum(q for a, q in arr if a == d)
            bal -= use
            if bal < 0:
                return d
        d += timedelta(days=1)
    return None
