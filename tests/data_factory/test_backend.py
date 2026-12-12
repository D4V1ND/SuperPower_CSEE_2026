"""pytest tests/data_factory/test_backend.py: the chase list, the served copy and a person's answers, on made-up Claims (no AI, no portal)."""
import json
import sqlite3
import tempfile
from pathlib import Path

from fastapi import HTTPException

import app.main as app
from data_factory import backend, pipeline, radar
from tests.data_factory.test_pipeline import no_ai

T1, T2 = "2026-12-01T10:00:00+01:00", "2026-12-10T10:00:00+01:00"


def ol(order, part, **c):
    return "order_line", {"order_number": order, "part_id": part, "status": "open", "supplier_id": "S1", **c}, "orders.csv", T2


ROWS = [("production_plan", {"product_id": "P1", "units_per_day": 100}, "plan.csv", T2),
        *[("bom", {"product_id": "P1", "part_id": p, "qty_per": 1}, "bom.csv", T2) for p in "AB"],
        ("stock", {"part_id": "A", "quantity": 1000, "as_of": "2026-12-11"}, "stock.csv", T2),  # runs out Mon 28 Dec
        ("stock", {"part_id": "B", "quantity": 300, "as_of": "2026-12-11"}, "stock.csv", T2),  # runs out Thu 17 Dec
        ("supplier", {"supplier_id": "S1", "name": "Alpha", "email": "a@example.test", "language": "de"}, "s.csv", T2),
        ("supplier", {"supplier_id": "S2", "name": "Beta", "email": "b@example.test", "language": "en"}, "s.csv", T2),
        ol("1", "A", quantity=500, requested_date="2026-12-21", promised_date="2026-12-30"),  # late, due before run-out: Line Stopper
        ol("2", "A", quantity=500, requested_date="2027-02-01", promised_date="2027-02-05"),  # late, but never due before run-out
        ol("3", "A", quantity=200, promised_date="2026-12-01"),  # overdue, no new date
        ol("4", "A", quantity=300, requested_date="2027-01-20"),  # unconfirmed
        ol("5", "A", quantity=100, requested_date="2027-01-10", promised_date="2027-01-10"),  # on time: not chased
        ol("6", "A", quantity=100, requested_date="2026-12-15", status="awaiting_approval"),  # not sent yet: not chased
        ol("7", "B", quantity=100, requested_date="2026-12-15", promised_date="2026-12-20", supplier_id="S2"),  # on C1
        ("shipment", {"reference": "C1", "order_numbers": '["7"]', "part_ids": '["B"]', "eta": "2026-12-22"}, "tracker.csv", T1),
        ("shipment", {"reference": "C1", "order_numbers": '["7"]', "part_ids": '["B"]', "eta": "2026-12-18"}, "erp.csv", T2)]


def demo():
    pipeline.ai = no_ai
    with tempfile.TemporaryDirectory() as tmp:
        out = backend.DATA = Path(tmp)
        con = sqlite3.connect(out / "claims.sqlite")
        for o, fs in pipeline.OBJECTS.items():
            con.execute(f"create table claim_{o} ({', '.join([*fs, 'src_file', 'src_row', 'src_time'])})")
        con.execute("create table needs_a_look (src_file, src_row, object, reason)")
        for o, c, f, t in ROWS:
            cols = list(pipeline.OBJECTS[o])
            con.execute(f"insert into claim_{o} values ({','.join('?' * (len(cols) + 3))})", [c.get(k) for k in cols] + [f, 2, t])
        con.commit()
        con.close()
        (out / "recipes").mkdir()
        (out / "recipes" / "0123456789ab.json").write_text(json.dumps({
            "header": ["Status"], "example_source": "orders.csv", "proven": [], "answers": {}, "accepted_by": "ai",
            "questions": [{"object": "order_line", "field": "status", "raw": "LO", "question": "LO?", "options": ["cancelled", "open"]}],
            "recipe": {"header_row": 1, "notes": "", "objects": []}}), encoding="utf-8")
        (out / "decisions.json").write_text(json.dumps({"built_in:M": {
            "answer": None, "by": None, "evidence": "", "question": "M inside A?", "options": ["A", "bought on its own"]}}))
        radar.radar(out)
        backend.publish()

        assert [r["part_id"] for r in backend.run_out_days()] == ["B", "A"]
        chase = backend.chase_list()
        got = [(c["order_number"], c["line_stopper"], c["reasons"]) for c in chase]
        assert got == [("7", True, ["late"]), ("1", True, ["late"]), ("3", False, ["overdue"]),
                       ("4", False, ["unconfirmed"]), ("2", False, ["late"])], got
        b = chase[0]
        assert (b["run_out_day"], b["arrives"], b["shipment"], b["supplier"]["email"]) == ("2026-12-17", "2026-12-18", "C1", "b@example.test"), b
        assert [c["fact"] for c in b["conflicts"]] == ["eta of C1"] and b["evidence"] == ["orders.csv row 2"], b
        assert chase[2]["arrives"] is None and chase[2]["expected"] == "2026-12-01", chase[2]

        qs = {q["id"]: q for q in backend.needs_a_look()["questions"]}
        assert qs["0123456789ab:order_line.status=LO"]["options"] == ["cancelled", "open", pipeline.NONE], qs
        assert qs["built_in:M"]["options"] == ["A", "bought on its own"], qs
        for bad in [("0123456789ab:order_line.status=XX", "open"), ("../x:order_line.status=LO", "open"),
                    ("0123456789ab:order_line.status=LO", "delivered"), ("built_in:M", "B")]:
            try:
                backend.answer_question(*bad)
                raise AssertionError(f"accepted {bad}")
            except ValueError:
                pass
        backend.answer_question("0123456789ab:order_line.status=LO", "cancelled")
        backend.answer_question("built_in:M", "A")
        assert backend.WAKE.is_set()
        saved = json.loads((out / "recipes" / "0123456789ab.json").read_text(encoding="utf-8"))
        assert saved["answers"] == {"order_line.status=LO": "cancelled"}, saved
        assert json.loads((out / "decisions.json").read_text())["built_in:M"]["by"] == "person"
        assert len(backend.needs_a_look()["questions"]) == 2  # still the served copy: answers count from the next run
        backend.publish()
        assert backend.needs_a_look()["questions"] == [] and backend.data_sources()[0]["layout"] == "0123456789ab"

        assert {"/api/radar", "/api/chase", "/api/conflicts", "/api/needs-a-look", "/api/data-sources", "/api/answers"} <= {r.path for r in app.app.routes}
        try:
            app.answer(app.Answer(id="nope", answer="x"))
            raise AssertionError("a bad answer was accepted")
        except HTTPException as e:
            assert e.status_code == 400
    print("test_backend: all checks passed")


def test_backend():
    demo()


if __name__ == "__main__":
    demo()
