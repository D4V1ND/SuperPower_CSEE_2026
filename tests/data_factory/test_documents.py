"""pytest tests/data_factory/test_documents.py: a made-up third Customer with PDFs, through pipeline.build and radar.radar
with a fake AI, then the toolkit's state tools on the claims.sqlite it built."""
import io
import json
import sqlite3
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import pypdf

from data_factory import documents, pipeline, radar
from tests.data_factory.test_pipeline import field, no_ai, recipe, write


def pdf(pages):
    """A text PDF with one page per string, lines split on \\n."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = "BT /F1 10 Tf 40 800 Td 12 TL " + " ".join(f"({ln}) Tj T*" for ln in text.split("\n")) + " ET"
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {len(objs)} 0 R >>")
        kids.append(len(objs))
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def scan():
    w, buf = pypdf.PdfWriter(), io.BytesIO()
    w.add_blank_page(595, 842)
    w.write(buf)
    return buf.getvalue()


L = documents.Line
OC = documents.Document(kind="order_confirmation", language="en", document_date=date(2026, 12, 9), lines=[
    L(order_number="7001", line_number="00010", part_number="KX-9", customers_part_number=False,  # matched by its line
      confirmed_date=date(2027, 1, 11), confirmed_qty=100, confirmed_price=2.5, currency="EUR", drawing_rev="B", page=1),
    L(order_number="7001", line_number="00020", part_number="T-200", customers_part_number=True,
      confirmed_date=date(2027, 1, 8), confirmed_qty=45, confirmed_price=3.1, currency="EUR", drawing_rev=None, page=2),
    L(order_number="7009", line_number="1", part_number="ZZ-1", customers_part_number=False,  # no such order: no proof
      confirmed_date=None, confirmed_qty=5, confirmed_price=None, currency=None, drawing_rev=None, page=2),
    L(order_number=None, line_number="3", part_number="ZZ-2", customers_part_number=False,
      confirmed_date=None, confirmed_qty=1, confirmed_price=None, currency=None, drawing_rev=None, page=2)])


def fake_ai(calls):
    def ai(instructions, content, schema):
        assert schema is documents.Document and "order_confirmation" in instructions
        if isinstance(content, list):  # no text layer: the PDF itself is sent
            assert content[0]["content"][0]["type"] == "input_file", content
            calls.append("scan")
            return documents.Document(kind="contract", language=None, document_date=None, lines=[])
        assert "--- page 2 ---" in content and ".pdf" not in content, content  # pages marked, no file name
        if "BROKEN" in content:
            calls.append("broken")
            raise RuntimeError("proxy 403")
        calls.append("oc")
        return OC
    return ai


def customer(src):
    iso = {"date_format": "%Y-%m-%d"}
    write(src / "orders.csv", "Order,Line,Supplier,Part,Qty,Price,Promised,Status\n"
          "7001,10,S-1,T-100,100,2.40,2027-01-04,open\n7001,20,S-1,T-200,50,3.00,2027-01-04,open\n"
          "7002,10,S-1,T-300,40,1.00,2027-01-04,open\n7002,51,S-1,T-300,-40,1.00,2027-01-04,cancelled\n"  # Cancellation Line
          "7003,10,S-2,T-100,30,2.60,2026-12-20,open\n")
    receipt = "Order,Part,Qty,Date\n7001,T-100,20,2026-12-15\n"
    write(src / "receipts.csv", receipt)
    write(src / "old" / "receipts_copy.csv", receipt)  # the same receipt exported twice: counted once
    write(src / "shipments.csv", "Ref,Order,ETA\nZ1,7003,2026-12-16\nZ2,7003,2027-01-05\n")
    write(src / "old" / "tracker.csv", "Ref,Order,ETA\nZ1,7003,2026-12-14\n")  # older file: Z1 slipped two days
    write(src / "stock.csv", "Part,Qty,As of\nT-100,500,2026-12-11\nT-200,100,2026-12-11\nT-300,10,2026-12-11\n")
    write(src / "old" / "suppliers.csv", "Supplier,Name,Email\nS-1,Kappa Works,old@kappa.example\nS-2,Lambda Ltd,l@lambda.example\n")
    write(src / "suppliers.csv", "Supplier,Name,Email\nS-1,Kappa Works,new@kappa.example\n")
    write(src / "terms.csv", "Part,Supplier,Price,Currency\nT-100,S-1,2.40,EUR\nT-100,S-2,2.70,EUR\n")
    write(src / "bom.csv", "Product,Part,Per\nP9,T-100,1\nP9,T-200,1\n")
    write(src / "plan.csv", "Product,Per week\nP9,250\n")
    (src / "docs").mkdir()
    (src / "docs" / "oc_kappa.pdf").write_bytes(pdf(["Order confirmation\nYour order 7001\n00010 KX-9 100 2.50 EUR",
                                                     "00020 T-200 45 3.10 EUR"]))
    (src / "docs" / "agreement_scan.pdf").write_bytes(scan())
    (src / "docs" / "broken.pdf").write_bytes(pdf(["BROKEN", "page two"]))
    with (src.parent / "portal-changes.jsonl").open("w", encoding="utf-8") as log:
        for p in src.rglob("*.*"):
            rel = p.relative_to(src).as_posix()
            time = "2026-12-01T08:00:00+01:00" if rel.startswith("old/") else "2026-12-11T08:00:00+01:00"
            log.write(json.dumps({"time": time, "path": rel, "kind": "new"}) + "\n")
    rec = src.parent / "recipes"
    rec.mkdir()
    status = [{"raw": "open", "value": "open"}, {"raw": "cancelled", "value": "cancelled"}]
    for n, r in enumerate([
        recipe(["Order", "Line", "Supplier", "Part", "Qty", "Price", "Promised", "Status"], 1, [("order_line", [
            field("order_number", "Order"), field("line_number", "Line"), field("supplier_id", "Supplier"), field("part_id", "Part"),
            field("quantity", "Qty"), field("unit_price", "Price"), field("promised_date", "Promised", **iso), field("status", "Status", values=status)])]),
        recipe(["Order", "Part", "Qty", "Date"], 1, [("goods_receipt", [
            field("order_number", "Order"), field("part_id", "Part"), field("quantity", "Qty"), field("receipt_date", "Date", **iso)])]),
        recipe(["Ref", "Order", "ETA"], 1, [("shipment", [
            field("reference", "Ref"), field("order_numbers", "Order", split=","), field("eta", "ETA", **iso)])]),
        recipe(["Part", "Qty", "As of"], 1, [("stock", [field("part_id", "Part"), field("quantity", "Qty"), field("as_of", "As of", **iso)])]),
        recipe(["Supplier", "Name", "Email"], 1, [("supplier", [
            field("supplier_id", "Supplier"), field("name", "Name"), field("email", "Email")])]),
        recipe(["Part", "Supplier", "Price", "Currency"], 1, [("agreed_terms", [
            field("part_id", "Part"), field("supplier_id", "Supplier"), field("unit_price", "Price"), field("currency", "Currency")])]),
        recipe(["Product", "Part", "Per"], 1, [("bom", [field("product_id", "Product"), field("part_id", "Part"), field("qty_per", "Per")])]),
        recipe(["Product", "Per week"], 1, [("production_plan", [field("product_id", "Product"), field("units_per_week", "Per week")])]),
    ]):
        (rec / f"{n}.json").write_text(json.dumps(r), encoding="utf-8")


def rows(con, sql):
    cur = con.execute(sql)
    return [dict(zip([d[0] for d in cur.description], r)) for r in cur]


def test_documents_and_resolved_tables():
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        src = out / "portal"
        customer(src)
        calls = []
        pipeline.ai = fake_ai(calls)
        try:
            db = pipeline.build(src, out)
            assert sorted(calls) == ["broken", "oc", "scan"], calls  # each PDF read once, at the same time
            con = sqlite3.connect(db)
            docs = dict(con.execute("select src_file, kind from document"))
            assert docs == {"docs/oc_kappa.pdf": "order_confirmation", "docs/agreement_scan.pdf": "contract"}, docs
            oc = rows(con, "select * from claim_order_confirmation order by src_row, line_number")
            assert [(c["src_row"], c["part_id"], c["supplier_part_number"]) for c in oc] == [
                (1, None, "KX-9"), (2, "T-200", None), (2, None, "ZZ-1")], oc  # raw until radar finds proof
            assert oc[0]["confirmed_date"] == "2027-01-11" and oc[0]["received_at"] == "2026-12-09" and oc[0]["drawing_rev"] == "B"
            look = con.execute("select src_file, src_row, reason from needs_a_look where object = 'order_confirmation'").fetchall()
            assert ("docs/oc_kappa.pdf", 2, "confirmed line names no order number") in look, look
            assert any(f == "docs/broken.pdf" and r is None and "proxy 403" in w for f, r, w in look), look
            con.close()

            calls.clear()
            (src / "docs" / "oc_kappa.pdf").rename(src / "docs" / "renamed.pdf")  # same fingerprint: not read again
            con = sqlite3.connect(pipeline.build(src, out))
            assert calls == ["broken"], calls  # only the document that failed is tried again
            assert con.execute("select count(*) from claim_order_confirmation").fetchone() == (3,)
            con.close()
        finally:
            pipeline.ai = no_ai

        as_of, start, results, conflicts = radar.radar(out)
        con = sqlite3.connect(db)
        state = {(r["order_number"], r["part_id"]): r for r in rows(con, "select * from order_state")}
        t100 = state["7001", "T-100"]
        assert (t100["due_date"], t100["due_basis"], t100["promised_date"]) == ("2027-01-11", "confirmed", "2027-01-04"), t100
        assert (t100["ordered_qty"], t100["received_qty"], t100["open_qty"]) == (100, 20, 80), t100  # receipt counted once
        assert (t100["confirmed_qty"], t100["confirmed_price"], t100["has_conflict"], t100["supplier_id"]) == (100, 2.5, 1, "S-1"), t100
        assert json.loads(t100["line_numbers"]) == ["10"] and t100["src_file"] == "orders.csv" and t100["src_row"] == 2
        assert state["7001", "T-200"]["confirmed_date"] == "2027-01-08" and state["7001", "T-200"]["confirmed_qty"] == 45
        t300 = state["7002", "T-300"]
        assert (t300["status"], t300["ordered_qty"], json.loads(t300["line_numbers"])) == ("cancelled", 0, ["10", "51"]), t300
        assert state["7003", "T-100"]["due_basis"] == "promised" and state["7003", "T-100"]["status"] == "open"
        assert len(rows(con, "select * from receipt_state")) == 1
        ships = {r["reference"]: r for r in rows(con, "select * from shipment_state")}
        assert (ships["Z1"]["eta"], ships["Z1"]["eta_prev"], ships["Z1"]["split_unknown"]) == ("2026-12-16", "2026-12-14", 1), ships
        assert json.loads(ships["Z1"]["carries"]) == [["7003", "*"]] and ships["Z1"]["src_file"] == "shipments.csv"
        conf = {r["supplier_part_number"] or r["part_id"]: r for r in rows(con, "select * from order_confirmation")}
        assert (conf["KX-9"]["part_id"], conf["KX-9"]["supplier_id"], conf["KX-9"]["source_row"]) == ("T-100", "S-1", 1), conf
        assert conf["ZZ-1"]["part_id"] is None, conf  # matched only by proof
        assert rows(con, "select email from supplier where supplier_id = 'S-1'") == [{"email": "new@kappa.example"}]
        assert {c["field"] for c in rows(con, "select * from conflicts")} >= {"email", "promised_date", "eta"}
        assert len(rows(con, "select * from stock")) == 3 and rows(con, "select units_per_day from production_plan") == [{"units_per_day": 50}]
        assert [g["src_file"] for g in rows(con, "select * from data_gaps")] == ["docs/broken.pdf"]
        ro = {r["part_id"]: r for r in rows(con, "select * from run_out")}
        assert (ro["T-100"]["next_arrival_date"], ro["T-100"]["next_arrival_qty"], ro["T-100"]["next_arrival_basis"]) == ("2026-12-15", 20, "receipt")
        con.close()
        toolkit_reads(db)


def toolkit_reads(db):
    """The Supplier Chaser's state tools on what pipeline + radar wrote."""
    from toolkit.core import ToolContext, build_registry
    reg = build_registry(["toolkit.tools.state", "toolkit.tools.judgment"], strict=True)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    config = {"price": {"tolerance_pct": 2, "tolerance_abs": {"EUR": 0.01}, "fx": {}},
              "quantity": {"tolerance_pct": 5, "tolerance_abs_units": 0, "tolerance_mode": "either"},
              "runway": {"critical_days": 5, "short_days": 10, "watch_days": 20, "max_stock_age_days": 3}}
    ctx = ToolContext("t", claims_db=con, config=config, now=lambda: datetime(2026, 12, 14, 8, tzinfo=timezone.utc))

    def call(name, **args):
        r = reg.get(name).call(ctx, args)
        assert r["ok"], r
        return r["result"]

    line = call("get_order_line", order_number="7001", part_id="T-100")["items"][0]
    assert (line["due_basis"], line["confirmed_price"], line["open_qty"], line["has_conflict"]) == ("confirmed", 2.5, 80, True), line
    assert line["confirmation_source"] == "order_confirmation" and line["sources"][0]["src_file"] == "orders.csv"
    assert call("get_order_line", order_number="7002")["items"][0]["status"] == "cancelled"
    open_lines = {(c["line"]["order_number"], c["line"]["part_id"]) for c in call("list_open_order_lines")["items"]}
    assert open_lines == {("7001", "T-100"), ("7001", "T-200"), ("7003", "T-100")}, open_lines
    ships = call("get_shipments", order_number="7003")["items"]
    assert {s["reference"] for s in ships} == {"Z1", "Z2"} and ships[0]["eta_slipped_days"] == 2 and ships[0]["split_unknown"]
    assert call("get_receipts", order_number="7001")["total_qty"] == 20
    assert call("get_stock", part_id="T-100")["stock"]["quantity"] == 500
    assert call("get_supplier", supplier_id="S-1")["supplier"]["email"] == "new@kappa.example"
    assert call("get_agreed_terms", part_id="T-100", supplier_id="S-1")["items"][0]["unit_price"] == 2.4
    assert call("get_run_out", part_id="T-100")["run_out"]["next_arrival_basis"] == "receipt"
    assert call("get_bom_and_plan", part_id="T-100")["uses"][0]["daily_need"] == 50
    assert any("promised_date" == c["field"] for c in call("get_conflicts", order_number="7001")["items"])
    assert [p["unit_price"] for p in call("get_price_history", part_id="T-100")["items"]] == [2.4, 2.6]
    alt = call("find_alternative_suppliers", part_id="T-100", exclude_supplier_ids=["S-1"])["items"]
    assert [(a["supplier"]["supplier_id"], a["basis"]) for a in alt] == [("S-2", "terms_for_part")], alt
    price = call("check_price", supplier_id="S-1", part_id="T-100", order_number="7001", line_number="10")
    assert (price["checked_price"], price["contract_price"], price["verdict"]) == (2.5, 2.4, "ABOVE_TOLERANCE"), price
    qty = call("check_quantity", order_number="7001", line_number="10")  # found by its line number in line_numbers
    assert (qty["confirmed"], qty["received"], qty["verdict"]) == (100, 20, "PARTIALLY_RECEIVED"), qty
    assert call("compute_shortage_runway", part_ids=["T-100"])["parts"][0]["run_out_day"] == "2026-12-28"
    con.close()


if __name__ == "__main__":
    test_documents_and_resolved_tables()
    print("test_documents: all checks passed")
