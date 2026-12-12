"""Shortage Radar: the Run-out Day of every Part, from the Claims in data/claims.sqlite (run pipeline.py first).

    python -m data_factory.radar

Plain code, the same for every Customer. When sources disagree the newest Claim wins, on a tie the most cautious
(ADR 0002). A Part in the Bill of Materials that is never ordered or received is checked as a possible Built-in Part:
accepted when the evidence proves it, otherwise a person decides (ADR 0003). Results go to the run_out table, next to
the resolved tables the Supplier Chaser's tools read (docs/toolkit/01-state-tools.md section 1): one row per fact,
Cancellation Lines netted out, every Conflict in the conflicts table.
"""
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from itertools import islice

from pydantic import BaseModel

from data_factory import pipeline

WORKDAYS = 5  # ponytail: Mon-Fri production, no holidays; read both from the Production Plan once one states them
HORIZON = 180  # production days to look ahead
OPEN_LINE = ["order_number", "part_id", "supplier_id", "quantity", "order_date", "requested_date", "promised_date",
             "shipment", "expected", "arrives", "evidence"]


class BuiltIn(BaseModel):
    built_into: str | None  # part_id it arrives inside, or null when it is bought on its own
    proven: bool
    evidence: str
    question: str


def load(con, table):
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(f"select * from {table}")]


def when(c):
    """How new a Claim is (ADR 0002): when its Source File last changed, then the row's own time (updated_at, as_of).
    The file comes first: our download time is later than any time written in a row, so comparing the two directly
    would make every undated file look newest."""
    src = datetime.fromisoformat(c["src_time"])
    src = src if src.tzinfo else src.astimezone()
    own = c.get("updated_at") or c.get("as_of") or c.get("received_at")
    if not own:
        return src, False, src
    t = datetime.fromisoformat(own)
    return src, True, t if t.tzinfo else t.replace(tzinfo=src.tzinfo)  # ponytail: no zone written = our sync clock's


def keystr(k):
    return "|".join(map(str, k)) if isinstance(k, tuple) else str(k)


def pick(claims, key, field, cautious, conflicts, obj=None):
    """One value per fact: the newest Claim wins, on a tie the most cautious one."""
    facts = {}
    for c in claims:
        if c.get(field) is not None:
            facts.setdefault(key(c), []).append(c)
    out = {}
    for k, cs in facts.items():
        top = max(map(when, cs))
        out[k] = cautious([c[field] for c in cs if when(c) == top])
        if len({c[field] for c in cs}) > 1:
            conflicts.append({"fact": f"{field} of {k}", "used": out[k], "object": obj, "key": keystr(k), "field": field,
                              "claims": sorted({f"{c[field]} ({c['src_file']} row {c['src_row']})" for c in cs})})
    return out


def newest(claims, key):
    """The newest Claim per key: the evidence a resolved row cites."""
    out = {}
    for c in claims:
        if key(c) not in out or when(c) > when(out[key(c)]):
            out[key(c)] = c
    return out


def resolve(claims, key, obj, cautious, conflicts):
    """One row per key: each field from its newest Claim that states it, the evidence from the newest Claim."""
    fields = [f for f in (claims[0] if claims else {}) if not f.startswith("src_")]
    picked = {f: pick(claims, key, f, cautious, conflicts, obj) for f in fields}
    return {k: {**c, **{f: picked[f].get(k) for f in fields}} for k, c in newest(claims, key).items()}


def receipts(claims):
    """Goods Receipts without repeats: the same receipt in two exports is one receipt; inside one file each row counts."""
    files = {}
    for c in claims:
        same = (c["order_number"], c["part_id"], c["quantity"], c["receipt_date"], c["delivery_note"])
        files.setdefault(same, {}).setdefault(c["src_file"], []).append(c)
    return [c for fs in files.values() for c in max(fs.values(), key=lambda cs: (len(cs), max(map(when, cs))))]


def confirmations(claims, lines, parts):
    """Order Confirmation Claims with the Part each one is for, matched only by proof: the Customer's number written on
    it, a Supplier Part Number that is exactly one of the Customer's part numbers, or the order line it names. The
    rest keep part_id null with their Supplier Part Number."""
    norm = lambda n: str(n).lstrip("0") or "0"
    by_line, by_order = {}, {}
    for c in lines:
        by_order.setdefault(c["order_number"], set()).add(c["part_id"])
        if c["line_number"]:
            by_line.setdefault((c["order_number"], norm(c["line_number"])), set()).add(c["part_id"])
    for c in claims:
        if c["part_id"] is None:
            hit = ({c["supplier_part_number"]} & parts or by_line.get((c["order_number"], norm(c["line_number"] or ""))) or
                   (by_order.get(c["order_number"]) if not c["line_number"] else None) or set())
            c["part_id"] = next(iter(hit)) if len(hit) == 1 else None
    return claims


def write(con, table, cols, rows):
    con.execute(f"drop table if exists {table}")
    con.execute(f"create table {table} ({', '.join(cols)})")
    con.executemany(f"insert into {table} values ({', '.join('?' * len(cols))})", [[r.get(c) for c in cols] for r in rows])


def workdays(start):
    d = start
    while True:
        if d.weekday() < WORKDAYS:
            yield d
        d += timedelta(days=1)


def built_in_parts(con, out, candidates, parts, bom, gaps):
    """Decide each candidate once; decisions are saved in out/decisions.json and reused. While order or receipt data
    is left out (gaps), "never ordered" is not a fact: earlier decisions stand, nothing new is judged."""
    path = out / "decisions.json"
    decisions = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    receipts = con.execute("select min(receipt_date), max(receipt_date), count(distinct part_id) from claim_goods_receipt").fetchone()
    for p in candidates:
        key = f"built_in:{p}"
        if gaps and decisions.get(key, {}).get("answer") is None:
            continue  # shown as "not checked" below; a stored AI judgment stays on disk for a run without gaps
        if key not in decisions or decisions[key].get("answer") is None and "ai" not in decisions[key]:
            mentions = []
            for o in pipeline.OBJECTS:  # the facts only: no file names reach the AI
                mentions += [{"object": o, **{k: v for k, v in c.items() if v is not None and not k.startswith("src_")}}
                             for c in load(con, f"claim_{o}") if c.get("part_id") == p or p in json.loads(c.get("part_ids") or "[]")]
            facts = (f"Part {p} is in the Bill of Materials of products the Production Plan makes, but there are no "
                     f"order lines and no goods receipts for it. Goods receipts from {receipts[0]} to {receipts[1]} "
                     f"cover {receipts[2]} other parts. Other parts: {sorted(set(parts) - {p})}.\n"
                     f"Every Claim that mentions {p}:\n{json.dumps(mentions, default=str)}")
            d = pipeline.ai("You check whether a part arrives already fitted inside another part (a Built-in Part), "
                            "so the customer never orders, receives or stocks it on its own. Say proven only when the "
                            "evidence proves it (a supplier's or the customer's written statement, together with no "
                            "orders and no receipts). Otherwise ask one short yes/no question.", facts, BuiltIn)
            answer = d.built_into if d.proven and d.built_into in parts else None
            decisions[key] = {"answer": answer, "by": "ai (evidence)" if answer else None, "evidence": d.evidence,
                              "question": d.question, "ai": d.model_dump()}
        dec = decisions[key]
        if dec["answer"] is None and "ai" in dec:  # a person picks: the AI's guess first, then every part of the same products
            guess = dec["ai"]["built_into"]
            products = {pr for pr, pt, *_ in bom if pt == p}
            hosts = sorted({pt for pr, pt, *_ in bom if pr in products} - {p, guess})
            q = pipeline.Question(object="part", field="built_into", raw=p, question=dec["question"],
                                  options=[*([guess] if guess in parts else []), *hosts, "bought on its own"])
            dec["options"] = q.options  # so the Needs-a-Look List can ask it too
            if a := pipeline.ask_person(q, p):
                dec["answer"], dec["by"] = a, "person"
        if "ai" in dec:
            path.write_text(json.dumps(decisions, indent=1, ensure_ascii=False), encoding="utf-8")
    waiting = {"answer": None, "by": None, "evidence": "",
               "question": f"not checked while order or receipt data is left out ({', '.join(gaps[:3])})"}
    return {p: decisions[f"built_in:{p}"] if decisions.get(f"built_in:{p}", {}).get("answer") or not gaps else waiting
            for p in candidates}


def radar(out=pipeline.DATA):
    con = sqlite3.connect(out / "claims.sqlite")
    conflicts = []
    part_now = resolve(load(con, "claim_part"), lambda c: c["part_id"], "part", min, conflicts)
    names = {p: r["name"] for p, r in part_now.items()}
    missing = [m for m in load(con, "needs_a_look") if m["src_row"] is None]  # whole files the pipeline left out
    for m in missing:
        print(f"WARNING left out, so not in these Run-out Days: {m['src_file']} ({m['object'] or 'all'}: {m['reason']})")

    # Stock: total per part per Source File first (one file lists batches, another a total), then the newest file.
    per_file = {}
    for c in load(con, "claim_stock"):
        t = per_file.setdefault((c["part_id"], c["src_file"]), {**c, "quantity": 0})
        t["quantity"] += c["quantity"]
    stock_rows = list(per_file.values())
    stock = pick(stock_rows, lambda c: c["part_id"], "quantity", min, conflicts, "stock")
    stock_now = {p: {**c, "quantity": stock[p]} for p, c in newest(stock_rows, lambda c: c["part_id"]).items()}
    as_of = max((date.fromisoformat(c["as_of"]) for c in stock_rows if c.get("as_of")), default=date.today())
    start = next(workdays(as_of + timedelta(days=1)))
    days = list(islice(workdays(start), HORIZON))

    # Use per production day = units per day x quantity per product, from the Bill of Materials lines valid that day.
    plan = load(con, "claim_production_plan")
    for c in plan:
        if c["units_per_day"] is None and c["units_per_week"] is not None:
            c["units_per_day"] = c["units_per_week"] / WORKDAYS
    plan_now = resolve(plan, lambda c: c["product_id"], "production_plan", max, conflicts)
    per_day = {p: r["units_per_day"] for p, r in plan_now.items() if r["units_per_day"] is not None}
    groups = {}
    for c in load(con, "claim_bom"):
        groups.setdefault((c["product_id"], c["part_id"]), {}).setdefault(c["src_file"], []).append(c)
    bom, ranked = [], {}  # per (product, part): its files newest first, on a tie the larger quantity first
    for (product, part), files in groups.items():
        ranked[product, part] = sorted(files.values(), key=lambda cs: (max(map(when, cs)), max(c["qty_per"] for c in cs)), reverse=True)
        bom += [(product, part, c["valid_from"], c["valid_to"], c["qty_per"]) for cs in files.values() for c in cs]
        win = ranked[product, part][0]
        stated = {(c["qty_per"], c["valid_from"], c["valid_to"]) for cs in files.values() for c in cs}
        if len(files) > 1 and len(stated) > 1:
            conflicts.append({"fact": f"qty_per of {(product, part)}", "used": [c["qty_per"] for c in win],
                              "object": "bom", "key": keystr((product, part)), "field": "qty_per",
                              "claims": sorted(f"{c['qty_per']} {c['valid_from']}..{c['valid_to']} ({c['src_file']} row {c['src_row']})"
                                               for cs in files.values() for c in cs)})
    uses = []
    for day in days:
        u = {}
        for (product, part), files in ranked.items():  # that day: the newest file with a line valid that day
            valid = next((v for cs in files if (v := [c["qty_per"] for c in cs
                          if (c["valid_from"] or "0000") <= day.isoformat() <= (c["valid_to"] or "9999")])), [])
            u[part] = u.get(part, 0) + per_day.get(product, 0) * sum(valid)
        uses.append(u)
    used = {p for u in uses for p, v in u.items() if v > 0}

    # Incoming. A receipt after the stock date is not in the stock yet: it arrives on its receipt date.
    lines = load(con, "claim_order_line")
    pair = lambda c: (c["order_number"], c["part_id"])
    received, incoming, notes = {}, {}, {}
    receipt_rows = receipts(load(con, "claim_goods_receipt"))
    for c in receipt_rows:
        received[pair(c)] = received.get(pair(c), 0) + c["quantity"]
        if c["receipt_date"] and date.fromisoformat(c["receipt_date"]) > as_of:
            incoming.setdefault(c["part_id"], []).append((max(date.fromisoformat(c["receipt_date"]), start), c["quantity"],
                                                          f"order {c['order_number']} (received {c['receipt_date']})", "receipt"))
    merged = {}
    for c in load(con, "claim_shipment"):  # one shipment over several rows of one file (a row per part) is one Claim
        t = merged.setdefault((c["reference"], c["src_file"]), {**c, "carries": set(), "quantity": None})
        orders, parts = json.loads(c["order_numbers"] or "[]"), json.loads(c["part_ids"] or "[]") or ["*"]
        t["carries"] |= {(o, pt) for o in orders for pt in parts}  # a row pairs its orders with its parts ("*" = any)
        for f in ("eta", "updated_at"):
            t[f] = max(filter(None, [t[f], c[f]]), default=None)
        if c["quantity"] is not None:
            t["quantity"] = (t["quantity"] or 0) + c["quantity"]
    ships = [{**t, "carries": json.dumps(sorted(t["carries"])) if t["carries"] else None,
              "orders": json.dumps(sorted({o for o, _ in t["carries"]})) if t["carries"] else None} for t in merged.values()]
    ship = {f: pick(ships, lambda c: c["reference"], f, max if f == "eta" else (lambda v: v[0]),
                    [] if f in ("carries", "shipment_id") else conflicts, "shipment")
            for f in ("eta", "carries", "status", "orders", "quantity", "shipment_id")}  # a file that names no parts does not disagree about them
    for ref, picked in ship["carries"].items():  # an order "*" (parts not named) takes the exact pairs another file names
        exact = {pr for t in merged.values() if t["reference"] == ref for pr in t["carries"] if pr[1] != "*"}
        pairs = {tuple(pr) for pr in json.loads(picked)}
        ship["carries"][ref] = json.dumps(sorted({pr for pr in pairs if pr[1] != "*"} | {pr for pr in exact if (pr[0], "*") in pairs}
                                                 | {pr for pr in pairs if pr[1] == "*" and not any(e[0] == pr[0] for e in exact)}))
    on_board = {ref: {o for o, _ in json.loads(cs)} for ref, cs in ship["carries"].items()}
    shipment_rows = []
    for ref, c in newest(ships, lambda c: c["reference"]).items():
        eta = ship["eta"].get(ref)
        older = sorted((t for t in ships if t["reference"] == ref and t["eta"] and t["eta"] != eta), key=when, reverse=True)
        shipment_rows.append({**c, "eta": eta, "eta_prev": older[0]["eta"] if older else None,
                              **{f: ship[f].get(ref) for f in ("status", "quantity", "shipment_id", "carries")},
                              "updated_at": max(filter(None, (t["updated_at"] for t in ships if t["reference"] == ref)), default=None),
                              "split_unknown": int(any(on_board.get(ref, set()) & os for r, os in on_board.items() if r != ref))})

    # Order Confirmations: the newest one per (order, part) is the supplier's promise the Radar counts.
    known_parts = {c["part_id"] for o in ("order_line", "part", "stock", "bom") for c in load(con, f"claim_{o}")}
    conf_rows = confirmations(load(con, "claim_order_confirmation"), lines, known_parts)
    confirmed = {f: pick([c for c in conf_rows if c["part_id"]], pair, f, cautious, conflicts, "order_confirmation")
                 for f, cautious in (("confirmed_date", max), ("confirmed_qty", min), ("confirmed_price", max))}

    # Ordered quantity per (order, part): net of its lines per Source File (a Cancellation Line repeats a line with a
    # negative quantity; a cancelled line with a positive quantity counts 0), then the newest file wins.
    totals = {}
    for c in lines:
        t = totals.setdefault((*pair(c), c["src_file"]), {**c, "quantity": 0})
        t["quantity"] += 0 if c["status"] == "cancelled" and c["quantity"] > 0 else c["quantity"]
    ordered = pick(totals.values(), pair, "quantity", min, conflicts, "order_line")
    # State per (order, part), from the newest file that states one: open while any of its lines there is open.
    state = pick(lines, pair, "status", lambda v: "open" if "open" in v else sorted(v)[0], [])
    stated = {f: pick(lines, pair, f, min, conflicts, "order_line") for f in ("supplier_id", "unit_price", "currency", "order_date")}
    order_rows = []
    open_lines = []  # what the Supplier Chaser works from; arrives null + expected set = overdue with no new date
    for (order, part), total in ordered.items():
        same = [c for c in lines if pair(c) == (order, part)]
        top = max(when(c) for c in same)  # the newest file's lines; cancelled and netted-out lines carry no date
        live = [c for c in same if when(c) == top and c["quantity"] > 0 and c["status"] != "cancelled"]
        for neg in (c for c in same if when(c) == top and c["quantity"] < 0):  # a Cancellation Line undoes the line it repeats
            if hit := next((c for c in live if c["quantity"] == -neg["quantity"]), None):
                live.remove(hit)
        s = state.get((order, part)) or ("open" if not any(c["delivered_date"] for c in same) else "delivered")
        qty = total - received.get((order, part), 0)
        last = max((c for c in live if c["promised_date"] or c["requested_date"]),  # each line: its promise, else request
                   key=lambda c: c["promised_date"] or c["requested_date"], default=None)
        conf = confirmed["confirmed_date"].get((order, part))
        due = conf or (last and (last["promised_date"] or last["requested_date"]))
        basis = "confirmed" if conf else "none" if not last else "promised" if last["promised_date"] else "requested"
        if conf and last and last["promised_date"] and last["promised_date"] != conf:  # the order export was not updated
            oc = next(c for c in conf_rows if pair(c) == (order, part) and c["confirmed_date"] == conf)
            conflicts.append({"fact": f"promised_date of {(order, part)}", "used": conf, "object": "order_line",
                              "key": keystr((order, part)), "field": "promised_date",
                              "claims": [f"{last['promised_date']} ({last['src_file']} row {last['src_row']})", f"{conf} ({oc['src_file']} page {oc['src_row']})"]})
        evidence = (live or [c for c in same if when(c) == top])[0]
        order_rows.append({**{k: evidence[k] for k in ("src_file", "src_row", "src_time")}, "order_number": order, "part_id": part,
                           **{f: v.get((order, part)) for f, v in stated.items()},
                           "line_numbers": json.dumps(sorted({c["line_number"] for c in same if when(c) == top and c["line_number"]})),
                           "ordered_qty": total, "received_qty": received.get((order, part), 0), "open_qty": max(qty, 0),
                           "requested_date": max(filter(None, (c["requested_date"] for c in live)), default=None),
                           "promised_date": max(filter(None, (c["promised_date"] for c in live)), default=None),
                           "due_date": due, "due_basis": basis,
                           "status": "cancelled" if total <= 0 else "delivered" if s == "open" and qty <= 0 else s,
                           "confirmed_date": conf, "confirmed_qty": confirmed["confirmed_qty"].get((order, part)),
                           "confirmed_price": confirmed["confirmed_price"].get((order, part))})
        if qty <= 0 or s in ("delivered", "cancelled"):
            continue
        if s != "open":
            notes.setdefault(part, []).append(f"order {order}: {qty:g} {s.replace('_', ' ')}, not counted")
            continue
        last = max((c for c in live if c["promised_date"] or c["requested_date"]),  # each line: its promise, else request
                   key=lambda c: c["promised_date"] or c["requested_date"], default=None)
        on = sorted((date.fromisoformat(eta), ref) for ref, eta in ship["eta"].items()
                    if {(order, part), (order, "*")} & set(map(tuple, json.loads(ship["carries"].get(ref) or "[]"))))
        arrive = None
        if on:  # on several shipments in unknown parts: all on the last one, the cautious reading
            expected = on[-1][0]
            arrive, how, kind = max(expected, start), f"shipment {on[-1][1]}", "shipment"  # at the port or late: next production day
            if len(on) > 1:
                notes.setdefault(part, []).append(f"order {order} also on {', '.join(f'{r} ({d})' for d, r in on[:-1])}: "
                                                  f"split unknown, all counted on {on[-1][1]}")
        else:
            expected = date.fromisoformat(due) if due else None
            if not due or expected <= as_of:
                notes.setdefault(part, []).append(f"order {order}: {qty:g} overdue with no new date, not counted")
            else:
                arrive, kind = max(expected, start), basis
                how = {"confirmed": "Order Confirmation", "promised": "promised date",
                       "requested": "requested date, not confirmed by the supplier"}[basis]
        if arrive:
            incoming.setdefault(part, []).append((arrive, qty, f"order {order} ({how})", kind))
        line = last or next(iter(live), None)
        open_lines.append({"order_number": order, "part_id": part, "quantity": qty,
                           "supplier_id": next((c["supplier_id"] for c in live + same if c["supplier_id"]), None),
                           **{k: line and line[k] for k in ("order_date", "requested_date", "promised_date")},
                           "shipment": on[-1][1] if on else None, "expected": expected and expected.isoformat(),
                           "arrives": arrive and arrive.isoformat(),
                           "evidence": json.dumps([f"{c['src_file']} row {c['src_row']}" for c in live])})

    # Built-in Parts: used, never ordered or received. Not judged while order or receipt data is missing.
    bought = {c["part_id"] for c in lines} | {c["part_id"] for c in receipt_rows}
    candidates = sorted(used - bought)
    gaps = sorted({m["src_file"] for m in missing if m["object"] in (None, "order_line", "goods_receipt")
                   and not m["reason"].startswith("empty")})
    stock_gaps = sorted({m["src_file"] for m in load(con, "needs_a_look") if m["object"] in (None, "stock")
                         and not m["reason"].startswith("empty")})
    built_in = built_in_parts(con, out, candidates, sorted(used | set(names)), bom, gaps) if candidates else {}

    # Walk the production days: the Run-out Day is the first day the stock cannot cover that day's use.
    results = []
    for part in sorted(used | set(names) | set(stock)):
        need = [u.get(part, 0) for u in uses]
        row = {"part_id": part, "name": names.get(part), "stock": stock.get(part), "daily_use": next((n for n in need if n), 0),
               "run_out_day": None, "next_arrival": None, "note": "; ".join(notes.get(part, [])), "built_in_into": None}
        arrivals = sorted(incoming.get(part, []))
        if arrivals:
            row["next_arrival"] = f"{arrivals[0][0]} {arrivals[0][1]:g} {arrivals[0][2]}"
            row |= {"next_arrival_date": arrivals[0][0].isoformat(), "next_arrival_qty": arrivals[0][1], "next_arrival_basis": arrivals[0][3]}
        b = built_in.get(part)
        if b and b["answer"] and b["answer"] != "bought on its own":
            row["note"] = f"Built-in Part: arrives inside {b['answer']} ({b['by']}: {b['evidence']})"
            row["built_in_into"] = b["answer"]
        elif not any(need):
            row["note"] = row["note"] or "not used by the Production Plan"
        else:
            if row["stock"] is None and stock_gaps:  # its stock may be in what was refused: no guess
                row["note"] = "; ".join(filter(None, [f"no Stock found while stock data is left out ({', '.join(stock_gaps[:3])}): "
                                                      "cannot work out a Run-out Day", row["note"]]))
                results.append(row)
                continue
            if row["stock"] is None:
                row["note"] = "; ".join(filter(None, ["no Stock found: counted as 0", row["note"]]))
            level, added = row["stock"] or 0, 0
            for day, n in zip(days, need):
                while added < len(arrivals) and arrivals[added][0] <= day:
                    level += arrivals[added][1]
                    added += 1
                if level < n:
                    row["run_out_day"] = day.isoformat()
                    break
                level -= n
            if b and b["answer"] is None:
                row["note"] = "; ".join(filter(None, [row["note"], f"never ordered: Built-in Part? not settled ({b['question']})"]))
            if gaps:
                row["note"] = "; ".join(filter(None, [row["note"], f"order data incomplete: {', '.join(gaps[:3])} left out"]))
        results.append(row)

    # The resolved tables (docs/toolkit/01-state-tools.md section 1); claim_<object> stays the evidence behind them.
    supplier_now = resolve(load(con, "claim_supplier"), lambda c: c["supplier_id"], "supplier", min, conflicts)
    terms_key = lambda c: (c["part_id"], c["supplier_id"])
    terms_now = resolve(load(con, "claim_agreed_terms"), terms_key, "agreed_terms", min, conflicts)
    flagged = {(c["object"], c["key"]) for c in conflicts}
    flag = lambda obj, rows, key: [{**r, "has_conflict": int((obj, keystr(key(r))) in flagged)} for r in rows]
    src = ["src_file", "src_row", "src_time"]
    write(con, "run_out", ["part_id", "name", "stock", "daily_use", "run_out_day", "next_arrival", "next_arrival_date",
                           "next_arrival_qty", "next_arrival_basis", "note", "built_in_into"], results)
    write(con, "conflicts", ["fact", "used", "claims", "object", "key", "field"],
          [{**c, "used": str(c["used"]), "claims": json.dumps(c["claims"])} for c in conflicts])
    write(con, "order_state", ["order_number", "part_id", "supplier_id", "line_numbers", "ordered_qty", "received_qty",
                               "open_qty", "unit_price", "currency", "order_date", "requested_date", "promised_date",
                               "due_date", "due_basis", "status", "has_conflict", "confirmed_date", "confirmed_qty",
                               "confirmed_price", *src],
          [{**r, "has_conflict": int(("order_line", keystr(pair(r))) in flagged or ("order_confirmation", keystr(pair(r))) in flagged)}
           for r in order_rows])
    write(con, "receipt_state", [*pipeline.OBJECTS["goods_receipt"], *src], receipt_rows)
    write(con, "shipment_state", ["reference", "shipment_id", "eta", "eta_prev", "status", "updated_at", "carries", "quantity",
                                  "split_unknown", "has_conflict", *src], flag("shipment", shipment_rows, lambda r: r["reference"]))
    if conf_rows:  # no table without confirmations: the tools then know the signal is weak (degraded mode)
        supplier_of = {pair(r): r["supplier_id"] for r in order_rows}
        write(con, "order_confirmation", ["order_number", "line_number", "part_id", "supplier_id", "supplier_part_number",
                                          "confirmed_date", "confirmed_qty", "confirmed_price", "currency", "drawing_rev",
                                          "language", "received_at", "source_file", "source_row", "src_time"],
              [{**c, "supplier_id": supplier_of.get(pair(c)), "source_file": c["src_file"], "source_row": c["src_row"]} for c in conf_rows])
    write(con, "part", [*pipeline.OBJECTS["part"], *src], part_now.values())
    write(con, "supplier", [*pipeline.OBJECTS["supplier"], *src], supplier_now.values())
    write(con, "agreed_terms", [*pipeline.OBJECTS["agreed_terms"], "has_conflict", *src], flag("agreed_terms", terms_now.values(), terms_key))
    write(con, "stock", [*pipeline.OBJECTS["stock"], "has_conflict", *src], flag("stock", stock_now.values(), lambda r: r["part_id"]))
    write(con, "bom", [*pipeline.OBJECTS["bom"], *src], [c for files in ranked.values() for c in files[0]])
    write(con, "production_plan", ["product_id", "units_per_day", "units_per_week", *src], plan_now.values())
    write(con, "data_gaps", ["src_file", "object", "reason"], [m for m in missing if not m["reason"].startswith("empty")])
    write(con, "open_lines", OPEN_LINE, open_lines)
    con.commit()
    con.close()
    return as_of, start, results, conflicts


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    as_of, start, results, conflicts = radar()
    print(f"Stock as of {as_of}; first production day {start}; {len(conflicts)} conflicts between sources\n")
    for r in sorted(results, key=lambda r: r["run_out_day"] or "9999"):
        stock = "-" if r["stock"] is None else f"{r['stock']:,.0f}"
        print(f"{r['run_out_day'] or '—':<11} {r['part_id']:<12} stock {stock:>9}  use/day {r['daily_use']:>7,.0f}  "
              f"{(r['name'] or '')[:34]:<34} {r['next_arrival'] or ''}  {r['note']}")
