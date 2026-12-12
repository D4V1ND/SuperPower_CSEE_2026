"""pytest tests/data_factory/test_pipeline.py: a made-up second Customer (German Layouts) through pipeline.build and radar.radar, no AI."""
import json
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

import openpyxl

from data_factory import pipeline, radar


def no_ai(*a):
    raise AssertionError("the test must not call the AI")


def field(f, column, **kw):
    return {"field": f, "column": column, "date_format": None, "decimal": None, "thousands": None,
            "id_template": None, "split": None, "values": None, **kw}


def recipe(header, header_row, objects, questions=(), answers=None):
    return {"header": header, "example_source": "test", "proven": [], "questions": list(questions), "answers": answers or {},
            "recipe": {"header_row": header_row, "notes": "", "objects": [{"object": o, "fields": fs} for o, fs in objects]}}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def demo():
    pipeline.ai = no_ai
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        src = out / "portal"
        write(src / "einkauf" / "Bestellungen.csv",
              "Bestell-Nr.;Pos.;Lieferant;Artikel;Menge;Preis;Liefertermin;Status\n"
              "4711;10;7;P-ROT;1.200;3,50;20.01.2027;offen\n"
              "4712;20;7;P-ROT;-500;3,50;05.01.2027;storniert\n"
              "4713;10;7;P-IMP;300;1,25;13/02/2027;offen\n"  # date written the other way: rejected, never guessed
              "4714;10;7;P-HOU;800;2,00;20.01.2027;offen\n"  # on shipment C3, which arrives earlier
              "4715;10;7;P-HOU;400;2,00;21.12.2026;offen\n"
              "4715;51;7;P-HOU;-400;2,00;21.12.2026;storniert\n"  # Cancellation Line: 4715 is not coming
              "4716;10;7;P-HOU;600;2,00;10.12.2026;geliefert\n"  # received on 15 Dec, after the stock date
              "4717;10;7;P-HOU;200;2,00;12.12.2026;offen\n"  # due Saturday after a Friday stock date: not overdue
              "4719;10;7;P-HOU;1.000;2,00;01.03.2027;offen\n"  # C4 carries 4719 and P-HOU, but not together
              "Hinweis: Preise netto;;;;;;;\n")
        write(src / "einkauf" / "Wareneingang.csv", "Bestellung;Artikel;Menge;Datum\n4716;P-HOU;600;15.12.2026\n")
        write(src / "logistik" / "Sendungen.csv",  # one row per part; order 4711 travels on two containers
              "Referenz;Bestellung;Artikel;ETA\nC1;4711;P-ROT;08.01.2027\nC2;4711;P-ROT;15.01.2027\n"
              "C3;4713;P-IMP;16.12.2026\nC3;4714;P-HOU;16.12.2026\nC4;4719;P-ROT;18.12.2026\nC4;4720;P-HOU;18.12.2026\n")
        write(src / "stueckliste.csv", "Produkt,Teil,Menge,Gültig ab,Gültig bis\nP1,P-ROT,1,,\nP1,P-IMP,2,,\nP1,M-1,4,,\n"
              "P1,P-HOU,1,,\nP1,P-LBL,1,,31.12.2026\nP1,P-LBL2,1,01.01.2027,\nP1,P-NEU,1,,\nP1,P-NEU2,1,04.01.2027,\n")
        write(src / "stueckliste_alt.csv", "Produkt,Teil,Menge,Gültig ab,Gültig bis\nP1,P-ROT,1,01.01.2020,\n")  # same line again
        write(src / "plan.csv", "Produkt,Stueck pro Woche\nP1,500\n")
        write(src / "bestand_alt.csv", "Artikel;Lager A;Lager B\nP-ROT;600;400\n")  # undated: loses to the dated count
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Bestand"
        d = datetime(2026, 12, 11)
        for r in [["Lagerbestand"], [], ["Artikel", "Bezeichnung", "Menge", "Stand"], ["P-ROT", "Rotor", "2.000", "11.12.2026"],
                  ["P-IMP", "Impeller", 500, d], ["M-1", "Magnet", 0, d], ["P-HOU", "Gehäuse", 100, d],
                  ["P-LBL", "Etikett alt", 10000, d], ["P-LBL2", "Etikett neu", 0, d], ["P-NEU", "Neu", 50000, d],
                  ["Stand laut ERP, nicht gezählt"]]:
            ws.append(r)
        wb.save(src / "lager.xlsx")
        (src / "kaputt.xlsx").write_bytes(b"not a spreadsheet")
        with (out / "portal-changes.jsonl").open("w", encoding="utf-8") as log:  # one sync brought every file
            for p in src.rglob("*.*"):
                log.write(json.dumps({"time": "2026-12-11T23:00:00+01:00", "path": p.relative_to(src).as_posix(), "kind": "new"}) + "\n")

        rec = out / "recipes"
        rec.mkdir()
        de_date = {"date_format": "%d.%m.%Y"}
        recipes = [
            recipe(["Bestell-Nr.", "Pos.", "Lieferant", "Artikel", "Menge", "Preis", "Liefertermin", "Status"], 1, [("order_line", [
                field("order_number", "Bestell-Nr."), field("line_number", "Pos."), field("supplier_id", "Lieferant", id_template="L-{:03d}"),
                field("part_id", "Artikel"), field("quantity", "Menge", decimal=",", thousands="."),
                field("unit_price", "Preis", decimal=","), field("promised_date", "Liefertermin", **de_date),
                field("status", "Status", values=[{"raw": "offen", "value": "open"}, {"raw": "storniert", "value": "open"},
                                                  {"raw": "geliefert", "value": "delivered"}])])],
                questions=[{"object": "order_line", "field": "status", "raw": "storniert", "question": "storniert: cancelled?",
                            "options": ["cancelled", "open"]},
                           {"object": "order_line", "field": "status", "raw": "unbekannt", "question": "?", "options": ["x"]}],
                answers={"order_line.status=storniert": "cancelled",
                         "order_line.status=unbekannt": "irgendwas"}),  # not one of ours: ignored, the file still read
            recipe(["Bestellung", "Artikel", "Menge", "Datum"], 1, [("goods_receipt", [
                field("order_number", "Bestellung"), field("part_id", "Artikel"), field("quantity", "Menge"),
                field("receipt_date", "Datum", **de_date)])]),
            recipe(["Referenz", "Bestellung", "Artikel", "ETA"], 1, [("shipment", [
                field("reference", "Referenz"), field("order_numbers", "Bestellung", split=","),
                field("part_ids", "Artikel", split=","), field("eta", "ETA", **de_date)])]),
            recipe(["Produkt", "Teil", "Menge", "Gültig ab", "Gültig bis"], 1, [("bom", [
                field("product_id", "Produkt"), field("part_id", "Teil"), field("qty_per", "Menge"),
                field("valid_from", "Gültig ab", **de_date), field("valid_to", "Gültig bis", **de_date)])]),
            recipe(["Produkt", "Stueck pro Woche"], 1, [("production_plan", [field("product_id", "Produkt"), field("units_per_week", "Stueck pro Woche")])]),
            recipe(["Artikel", "Lager A", "Lager B"], 1, [  # two maps feed one object: each row counted once per map
                ("stock", [field("part_id", "Artikel"), field("quantity", "Lager A")]),
                ("stock", [field("part_id", "Artikel"), field("quantity", "Lager B")])]),
            recipe(["Artikel", "Bezeichnung", "Menge", "Stand"], 3, [
                ("stock", [field("part_id", "Artikel"), field("quantity", "Menge", thousands="."), field("as_of", "Stand", **de_date)]),
                ("part", [field("part_id", "Artikel"), field("name", "Bezeichnung")])]),
        ]
        for n, r in enumerate(recipes):
            (rec / f"{n}.json").write_text(json.dumps(r), encoding="utf-8")
        own = {"answer": "bought on its own", "by": "person", "evidence": "", "question": "built in?"}
        (out / "decisions.json").write_text(json.dumps({
            "built_in:M-1": {"answer": "P-ROT", "by": "person", "evidence": "supplier note", "question": "M-1 inside P-ROT?"},
            "built_in:P-IMP": own, "built_in:P-LBL": own, "built_in:P-LBL2": own}), encoding="utf-8")

        con = sqlite3.connect(pipeline.build(src, out))
        lines = con.execute("select order_number, supplier_id, quantity, unit_price, promised_date, status from claim_order_line "
                            "where order_number in ('4711', '4712') order by 1").fetchall()
        assert lines == [("4711", "L-007", 1200.0, 3.5, "2027-01-20", "open"),  # "1.200" = 1,200; "3,50" = 3.5; German date
                         ("4712", "L-007", -500.0, 3.5, "2027-01-05", "cancelled")], lines  # answered question applied
        look = sorted((f, o or "", w) for f, o, w in con.execute("select src_file, object, reason from needs_a_look"))
        reasons = " | ".join(w for _, _, w in look)
        assert "does not fit date format" in reasons and reasons.count("looks like a note") == 3, look  # orders, stock, part
        assert any(f == "kaputt.xlsx" and "cannot be read" in w for f, _, w in look), look  # one bad file, the rest read
        assert con.execute("select count(*) from claim_part where part_id like 'Stand%'").fetchone() == (0,)
        stock = dict(con.execute("select part_id, quantity from claim_stock where src_file = 'lager.xlsx [Bestand]'"))
        assert stock["P-ROT"] == 2000.0 and stock["P-IMP"] == 500.0, stock
        assert con.execute("select count(*) from claim_stock where src_file = 'bestand_alt.csv'").fetchone() == (2,)
        con.close()

        f = pipeline.Field(**field("quantity", "x", thousands="."))
        assert pipeline.parse("number", "2.000", f) == 2000.0
        try:
            pipeline.parse("number", "2.5", f)  # a decimal point under thousands "." is not 25
            raise AssertionError("2.5 read as a number")
        except ValueError:
            pass
        assert pipeline.read_csv(b"Bestellungen Stand 11.12.2026\nA;B;C\n1;2;3\n")[-1] == (3, ["1", "2", "3"])  # title line
        cp850 = pipeline.read_csv("Name;Menge\nMüller à la carte;5\n".encode("cp850"))  # 'à' is 0x85: no line break
        assert cp850 == [(1, ["Name", "Menge"]), (2, ["M\ufffdller \u2026 la carte", "5"])], cp850
        assert pipeline.valid(pipeline.Recipe(header_row=1, notes="", objects=[pipeline.ObjectMap(object="stock", fields=[
            pipeline.Field(**field("quantity", "Menge", decimal=",", thousands=","))])]), cp850)
        saved = [json.loads(p.read_text(encoding="utf-8")) for p in rec.glob("????????????.json")]
        assert saved and all("order_line.status=unbekannt" not in s["answers"] for s in saved)  # a bad answer is asked again

        as_of, start, results, _ = radar.radar(out)
        got = {r["part_id"]: r for r in results}
        assert str(start) == "2026-12-14", start  # stock of Friday 11 Dec, production resumes Monday
        assert (got["P-IMP"]["run_out_day"], got["P-IMP"]["daily_use"]) == ("2026-12-16", 200)  # its only order was rejected
        assert got["P-ROT"]["stock"] == 2000 and got["P-ROT"]["run_out_day"] == "2027-01-11"  # 4711 comes 15 Jan: too late
        assert "split unknown" in got["P-ROT"]["note"] and "shipment C2" in got["P-ROT"]["next_arrival"]
        # P-HOU: 100 + 200 Mon (4717) + 600 Tue (received) + 800 Wed (C3); 4715 cancelled; 100 a day.
        assert got["P-HOU"]["run_out_day"] == "2027-01-06", got["P-HOU"]
        assert got["P-LBL"]["run_out_day"] is None and got["P-LBL2"]["run_out_day"] == "2027-01-01"  # BOM change on 1 Jan
        assert got["M-1"]["run_out_day"] is None and "Built-in Part" in got["M-1"]["note"]
        assert "not checked while" in got["P-NEU"]["note"], got["P-NEU"]  # kaputt.xlsx may hold its orders
        assert (got["P-NEU2"]["run_out_day"], got["P-NEU2"]["daily_use"]) == (None, 100)  # kaputt.xlsx may hold its stock
        assert "stock data is left out" in got["P-NEU2"]["note"] and "kaputt.xlsx" in got["P-NEU2"]["note"] and "kaputt.xlsx left out" in got["P-ROT"]["note"]
    unproven()
    radar_cases()
    print("test_pipeline: all checks passed")


def radar_cases():
    """Claims straight into the Radar: change notices, shipment lists without parts, Cancellation Lines, blank sheets."""
    T1, T2 = "2026-12-01T10:00:00+01:00", "2026-12-10T10:00:00+01:00"
    ol = lambda f, t, **c: ("order_line", {"status": "open", **c}, f, t)
    rows = [("production_plan", {"product_id": "P1", "units_per_day": 100}, "plan.csv", T2),
            *[("bom", {"product_id": "P1", "part_id": p, "qty_per": 1}, "bom.csv", T1) for p in "ABCDEF"],
            ("bom", {"product_id": "P1", "part_id": "A", "qty_per": 2, "valid_from": "2027-02-01"}, "aenderung.csv", T2),
            *[("stock", {"part_id": p, "quantity": 1000, "as_of": "2026-12-11"}, "stock.csv", T2) for p in "ABCDE"],
            ol("orders.csv", T2, order_number="4711", part_id="B", quantity=500, promised_date="2027-01-20"),
            ol("orders.csv", T2, order_number="4711", part_id="C", quantity=1000, promised_date="2027-03-01"),
            ol("orders.csv", T2, order_number="9001", line_number="10", part_id="D", quantity=4000, promised_date="2026-12-15"),
            ol("orders.csv", T2, order_number="9001", line_number="20", part_id="D", quantity=300, requested_date="2027-03-01"),
            ol("orders.csv", T2, order_number="9001", line_number="51", part_id="D", quantity=-300, requested_date="2027-03-01",
               status="cancelled"),
            ol("orders.csv", T2, order_number="4800", part_id="E", quantity=1000, promised_date="2026-12-01"),
            ol("orders_old.csv", T1, order_number="4800", part_id="E", quantity=1000, requested_date="2026-12-21"),
            ("shipment", {"reference": "C1", "order_numbers": '["4711"]', "part_ids": '["B"]', "eta": "2026-12-18"}, "tracker.csv", T1),
            ("shipment", {"reference": "C1", "order_numbers": '["4711"]', "eta": "2026-12-18"}, "erp.csv", T2)]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        con = sqlite3.connect(out / "claims.sqlite")
        for o, fs in pipeline.OBJECTS.items():
            con.execute(f"create table claim_{o} ({', '.join([*fs, 'src_file', 'src_row', 'src_time'])})")
        con.execute("create table needs_a_look (src_file, src_row, object, reason)")
        for o, c, f, t in rows:
            cols = list(pipeline.OBJECTS[o])
            con.execute(f"insert into claim_{o} values ({','.join('?' * (len(cols) + 3))})", [c.get(k) for k in cols] + [f, 2, t])
        con.execute("insert into needs_a_look values ('lager.xlsx [Tabelle2]', null, null, 'empty: nothing to read')")
        con.commit()
        (out / "decisions.json").write_text(json.dumps({f"built_in:{p}": {"answer": "bought on its own", "by": "person",
                                                        "evidence": "", "question": ""} for p in "AF"}), encoding="utf-8")
        got = {r["part_id"]: r for r in radar.radar(out)[2]}
        assert (got["A"]["run_out_day"], got["A"]["daily_use"]) == ("2026-12-28", 100), got["A"]  # change notice starts in Feb
        assert got["B"]["next_arrival"] == "2026-12-18 500 order 4711 (shipment C1)", got["B"]
        assert got["C"]["next_arrival"] == "2027-03-01 1000 order 4711 (promised date)", got["C"]  # not on C1
        assert got["D"]["next_arrival"] == "2026-12-15 4000 order 9001 (promised date)", got["D"]  # line 20 was cancelled
        assert "order 4800: 1000 overdue" in got["E"]["note"], got["E"]  # the older file's request does not count
        assert got["F"]["run_out_day"] == "2026-12-14" and "counted as 0" in got["F"]["note"], got["F"]
        assert "incomplete" not in got["A"]["note"], got["A"]  # a blank sheet holds no orders
        con.execute("insert into needs_a_look values ('stock2.csv', null, 'stock', '2 of 2 rows failed: file left out')")
        con.commit()
        con.close()
        got = {r["part_id"]: r for r in radar.radar(out)[2]}
        assert got["F"]["run_out_day"] is None and "stock data is left out (stock2.csv)" in got["F"]["note"], got["F"]
    r = pipeline.Recipe(header_row=1, notes="", objects=[pipeline.ObjectMap(object="part", fields=[
        pipeline.Field(**field("part_id", "Artikel")), pipeline.Field(**field("name", "Bezeichnung"))])])
    claims, bad = pipeline.apply(r, [(1, ["Artikel", "Bezeichnung", "Einheit"]), (2, ["P-1", "", ""]), (3, ["Summe:", "", ""])], 1)
    assert [c["part_id"] for c in claims] == ["P-1"] and [b[0] for b in bad] == [3], (claims, bad)


def unproven():
    """A Recipe the AI's check cannot make usable is not used: the table waits, nothing is guessed."""
    def fake(instructions, content, schema):
        r = pipeline.Recipe(header_row=1, notes="", objects=[pipeline.ObjectMap(object="stock", fields=[
            pipeline.Field(**field("part_id", "a")), pipeline.Field(**field("quantity", "b"))])])
        if schema is pipeline.Recipe:
            return r
        r.objects[0].fields[1].column = "no such column"
        return pipeline.Checked(recipe=r, proven=[], questions=[])
    pipeline.ai = fake
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write(out / "portal" / "t.csv", "a,b,c\nX,5,1\n")
            con = sqlite3.connect(pipeline.build(out / "portal", out))
            assert con.execute("select count(*) from claim_stock").fetchone() == (0,)
            assert con.execute("select reason from needs_a_look").fetchall() == [("no Recipe yet: not read",)]
            assert not list((out / "recipes").glob("*.json"))
            con.close()
    finally:
        pipeline.ai = no_ai


def test_pipeline():
    demo()


if __name__ == "__main__":
    demo()
