"""Synthetic resolved tables (doc 01 section 1) in an in-memory SQLite. Synthetic data only.

    from tests.toolkit.fixtures import build_fixture_db, TODAY, JUDGMENT_CONFIG

Cases (TODAY = 2026-03-02, a Monday):
- PO-100 / P-1001 (S-1): Line Stopper. Promised 2026-03-13, Run-out Day 2026-03-09. No Order Confirmation row.
- PO-101 / P-1002 (S-1): price increase (confirmed 5.50 vs terms 5.00), confirmed qty 450 of 500.
- PO-102 / P-1003 (S-2): cancelled line.
- PO-103 / P-1005 (S-2): missing confirmation (promised_date NULL), requested 2026-03-10.
- PO-090 / P-1002 (S-1): delivered earlier at 5.00. PO-091 / P-1002 (S-4): delivered, S-4 can cover P-1002.
- S-2 has Agreed Terms for P-1001, so it can cover P-1001. S-3 has no email (unreachable).
- P-1004 is a Built-in Part (into P-1001).
"""
import json
import sqlite3
from datetime import datetime, timezone

TODAY = "2026-03-02"
NOW = datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc)

JUDGMENT_CONFIG = {
    "deadline": {"buffer_workdays": 3, "late_grace_days": 2},
    "quantity": {"tolerance_pct": 5, "tolerance_abs_units": 0, "tolerance_mode": "either"},
    "price": {"tolerance_pct": 2, "tolerance_abs": {"EUR": 0.01}, "fx": {"USD_EUR": 0.92}},
    "runway": {"critical_days": 5, "short_days": 10, "watch_days": 20, "max_stock_age_days": 3},
    "offer": {"time": {"tolerance_days": 3}, "price": {"tolerance_pct_alt": 15},
              "negotiable": ["price", "time"], "counter_other_supplier": False,
              "valid_until_warn_days": 2, "weights": {"time": 0.5, "quantity": 0.2, "price": 0.3}},
}

SCHEMA = """
create table order_state (order_number, part_id, supplier_id, line_numbers, ordered_qty, received_qty, open_qty,
  unit_price, currency, order_date, requested_date, promised_date, due_date, due_basis, status, has_conflict,
  confirmed_date, confirmed_qty, confirmed_price, src_file, src_row, src_time);
create table shipment_state (reference, shipment_id, eta, eta_prev, status, updated_at, carries, quantity,
  split_unknown, has_conflict, src_file, src_row, src_time);
create table order_confirmation (order_number, line_number, part_id, supplier_id, confirmed_date, confirmed_qty,
  confirmed_price, currency, received_at, source_file, source_row);
create table run_out (part_id, name, stock, daily_use, run_out_day, next_arrival_date, next_arrival_qty,
  next_arrival_basis, note, built_in_into);
create table conflicts (fact, used, claims, object, key, field);
create table supplier (supplier_id, name, country, email, language);
create table part (part_id, name, unit);
create table agreed_terms (part_id, supplier_id, unit_price, currency, lead_time_days, min_order_qty, note,
  has_conflict, src_file, src_row, src_time);
create table stock (part_id, quantity, as_of, has_conflict, src_file, src_row, src_time);
create table receipt_state (order_number, part_id, quantity, receipt_date, delivery_note, src_file, src_row, src_time);
create table bom (product_id, part_id, qty_per, valid_from, valid_to, src_file, src_row, src_time);
create table production_plan (product_id, units_per_day, units_per_week, src_file, src_row, src_time);
create table data_gaps (src_file, object, reason);
"""


def build_fixture_db(without_confirmations: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    if not without_confirmations:
        pass  # order_confirmation table always exists; degraded mode is chosen by the data layer if it is empty/missing
    ev = ("erp_orders.csv", None, "2026-03-01T06:00:00")

    def order(o, p, s, lines, ordered, received, price, cur, od, req, prom, status, conf=(None, None, None), row=1):
        open_q = max(ordered - received, 0)
        basis = "confirmed" if conf[0] else ("promised" if prom else ("requested" if req else "none"))
        due = conf[0] or prom or req
        con.execute("insert into order_state values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (o, p, s, json.dumps(lines), ordered, received, open_q, price, cur, od, req, prom, due,
                     basis, status, 0, conf[0], conf[1], conf[2], ev[0], row, ev[2]))

    order("PO-100", "P-1001", "S-1", ["1"], 1000, 0, 10.0, "EUR", "2026-02-10", "2026-03-06", "2026-03-13", "open", row=2)
    order("PO-101", "P-1002", "S-1", ["1"], 500, 0, 5.5, "EUR", "2026-02-12", "2026-03-16", "2026-03-20", "open",
          ("2026-03-20", 450.0, 5.5), row=3)
    order("PO-102", "P-1003", "S-2", ["1"], 0, 0, 3.0, "EUR", "2026-01-20", "2026-02-20", None, "cancelled", row=4)
    order("PO-103", "P-1005", "S-2", ["1"], 200, 0, 2.0, "EUR", "2026-02-20", "2026-03-10", None, "open", row=5)
    order("PO-090", "P-1002", "S-1", ["1"], 400, 400, 5.0, "EUR", "2025-12-01", "2025-12-20", "2025-12-18", "delivered", row=6)
    order("PO-091", "P-1002", "S-4", ["1"], 300, 300, 5.2, "EUR", "2025-11-01", "2025-11-20", "2025-11-18", "delivered", row=7)
    order("PO-092", "P-1003", "S-3", ["1"], 100, 100, 3.1, "EUR", "2025-10-01", "2025-10-20", "2025-10-18", "delivered", row=9)
    order("PO-110", "P-1003", "S-1", ["1"], 100, 40, 3.0, "EUR", "2026-02-01", "2026-02-25", "2026-02-27", "open", row=8)

    con.execute("insert into order_confirmation values ('PO-101','1','P-1002','S-1','2026-03-20',450,5.5,'EUR','2026-02-14','mail1.eml',1)")

    con.execute("insert into shipment_state values ('CONT-1','SH-1','2026-03-04','2026-03-02','at sea','2026-03-01T10:00:00',?,100,0,0,'track.csv',3,'2026-03-01T10:00:00')",
                (json.dumps([["PO-110", "P-1003"]]),))

    for r in [("S-1", "Alpha GmbH", "DE", "sales@alpha.example", "de"), ("S-2", "Beta Ltd", "UK", "orders@beta.example", "en"),
              ("S-3", "Gamma SA", "FR", None, "fr"), ("S-4", "Delta BV", "NL", "po@delta.example", "nl")]:
        con.execute("insert into supplier values (?,?,?,?,?)", r)
    for r in [("P-1001", "Impeller", "pcs"), ("P-1002", "Housing", "pcs"), ("P-1003", "Seal", "pcs"),
              ("P-1004", "Magnet", "pcs"), ("P-1005", "Cable", "pcs")]:
        con.execute("insert into part values (?,?,?)", r)
    for r in [("P-1001", "S-1", 10.0, "EUR", 14, 100, None, 0), ("P-1001", "S-2", 11.0, "EUR", 21, 200, "index clause", 0),
              ("P-1002", "S-1", 5.0, "EUR", 14, 50, None, 0), ("P-1003", "S-1", 3.0, "EUR", 10, None, None, 0),
              ("P-1005", "S-2", 2.0, "EUR", 7, None, None, 0), ("P-1005", None, 1.9, "EUR", None, None, "price list", 0)]:
        con.execute("insert into agreed_terms values (?,?,?,?,?,?,?,?,'terms.csv',1,'2026-01-01T00:00:00')", r)
    for p, q in [("P-1001", 100), ("P-1002", 800), ("P-1003", 60), ("P-1005", 50)]:
        con.execute("insert into stock values (?,?,?,0,'stock.csv',1,'2026-03-02T00:00:00')", (p, q, "2026-03-02"))
    for r in [("PR-1", "P-1001", 1, None, None), ("PR-1", "P-1002", 2, None, None), ("PR-1", "P-1003", 1, None, None),
              ("PR-1", "P-1005", 1, None, None), ("PR-1", "P-1004", 4, None, None), ("PR-2", "P-1002", 1, None, None),
              ("PR-2", "P-1005", 1, None, "2025-12-31")]:
        con.execute("insert into bom values (?,?,?,?,?,'bom.csv',1,'2026-01-01T00:00:00')", r)
    con.execute("insert into production_plan values ('PR-1',20,100,'plan.csv',1,'2026-01-01T00:00:00')")
    con.execute("insert into production_plan values ('PR-2',10,50,'plan.csv',2,'2026-01-01T00:00:00')")
    con.execute("insert into receipt_state values ('PO-110','P-1003',40,'2026-02-27','DN-1','gr.csv',1,'2026-02-27T00:00:00')")
    con.execute("insert into receipt_state values ('PO-090','P-1002',400,'2025-12-18','DN-0','gr.csv',2,'2025-12-18T00:00:00')")

    # run_out: P-1001 stock 100, use 20/day -> 5 days of cover, Run-out 2026-03-09 (stock + nothing before 03-13)
    for r in [("P-1001", "Impeller", 100, 20, "2026-03-09", "2026-03-13", 1000, "promised", "arrival counted at promised date", None),
              ("P-1002", "Housing", 800, 50, "2026-03-23", "2026-03-20", 500, "promised", "", None),
              ("P-1003", "Seal", 60, 20, "2026-03-05", "2026-03-04", 60, "shipment", "", None),
              ("P-1005", "Cable", 50, 20, "2026-03-04", "2026-03-10", 200, "requested", "arrival at requested date, not confirmed", None),
              ("P-1004", "Magnet", None, 80, None, None, None, None, "cannot work out a Run-out Day: Built-in Part", "P-1001")]:
        con.execute("insert into run_out values (?,?,?,?,?,?,?,?,?,?)", r)
    con.execute("insert into conflicts values ('unit_price of PO-101/P-1002','5.50','5.00 (terms.csv row 1)','order_line','PO-101|P-1002','unit_price')")
    con.commit()
    return con
