"""API over a made-up claims.sqlite (tests/toolkit/fixtures.py) and cases.sqlite (toolkit.casestore). Synthetic data only."""
import importlib
import os
import sqlite3
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.toolkit.fixtures import NOW, build_fixture_db
from toolkit import casestore as cs

TERMS = {"quantity": 1000, "unit_price": 10.0, "currency": "EUR", "requested_date": "2026-03-06"}


def build(tmp: Path) -> dict:
    claims = tmp / "claims.sqlite"
    mem = build_fixture_db()
    mem.execute("create table needs_a_look (src_file, src_row, object, reason)")
    mem.execute("insert into needs_a_look values ('erp/stock.csv', 7, 'stock', 'quantity \"n/a\" is not a number')")
    mem.execute("update conflicts set claims=? where 1", ('["5.50 (erp/orders.csv row 3)", "5.00 (terms.csv row 1)"]',))
    mem.commit()
    disk = sqlite3.connect(claims)
    mem.backup(disk)
    disk.close()

    root = tmp / "portal"
    (root / "suppliers" / "S-1").mkdir(parents=True)
    (root / "suppliers" / "S-1" / "profile.csv").write_text("supplier_id,name,city,lat,lon\nS-1,Alpha GmbH,Testheim,48.1,11.5\n")
    (root / "sites.csv").write_text("site_id,name,type,city,lat,lon\nPL-1,Test Plant,plant,Testburg,53.5,10.0\n")
    (root / "erp").mkdir()
    (root / "erp" / "orders.csv").write_text("order_number,part_id\nPO-100,P-1001\n")

    con = cs.connect(str(tmp / "cases.sqlite"))
    stopper = cs.case_open(con, trigger_type="line_stopper", supplier_id="S-1", bundle="confirmation_chase",
                           order_number="PO-100", line_number="1", part_id="P-1001", original_terms=TERMS,
                           need_date="2026-03-09", now=NOW)
    mid = cs.add_message(con, case_id=stopper["case_id"], direction="out", supplier_id="S-1", status="draft",
                         subject="PO-100 confirmation", body="Please confirm PO-100.", thread_id="T-1", now=NOW, commit=True)
    cs.transition(con, stopper["case_id"], "awaiting_human", actor="agent:a1", human_reason="approval",
                  pending_action={"draft_message_id": mid}, note="draft late_confirmation", now=NOW)
    q = cs.add_question(con, stopper["case_id"], "Is the 450 partial delivery acceptable?", now=NOW)
    other = cs.case_open(con, trigger_type="late_confirmation", supplier_id="S-2", bundle="confirmation_chase",
                         order_number="PO-103", line_number="1", part_id="P-1005", original_terms=TERMS, now=NOW)
    con.close()
    return {"claims": claims, "root": root, "stopper": stopper["case_id"], "other": other["case_id"], "qid": q["qid"]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    b = build(tmp_path)
    monkeypatch.setenv("CLAIMS_DB", str(b["claims"]))
    monkeypatch.setenv("CASE_DB", str(tmp_path / "cases.sqlite"))
    monkeypatch.setenv("DATA_ROOT", str(b["root"]))
    monkeypatch.setenv("SESSION_LOG", str(tmp_path / "sessions.jsonl"))
    monkeypatch.setenv("SUPERPOWER_TODAY", "2026-03-02")
    import app.main as m
    m = importlib.reload(m)
    m.coordinates.cache_clear()
    return TestClient(m.app), b, m


def test_cases_by_chase_priority(env):
    c, b, _ = env
    rows = c.get("/api/cases").json()
    first = rows[0]
    assert first["case_id"] == b["stopper"] and first["pending_draft"] and first["line_stopper"]
    assert first["run_out_day"] == "2026-03-09" and first["supplier_name"] == "Alpha GmbH" and first["part_name"] == "Impeller"
    assert first["open_questions"] == 1
    assert c.get("/api/cases?state=closed").json() == []


def test_case_detail_keeps_sources(env):
    c, b, _ = env
    d = c.get(f"/api/cases/{b['stopper']}").json()
    assert d["order"]["src"] == {"file": "erp_orders.csv", "row": 2}
    assert d["draft"]["subject"] == "PO-100 confirmation"
    assert d["line_stopper"]["expected_arrival"] == "2026-03-13"
    assert [t["tool"] for t in d["trace"]] == ["case_open", "case_update"]
    assert d["questions"][0]["status"] == "open"
    assert c.get("/api/cases/C-0").status_code == 404


def test_parts_data_plant_doc(env):
    c, b, _ = env
    parts = c.get("/api/parts").json()["parts"]
    assert parts[0]["part_id"] == "P-1005" and parts[-1]["run_out_day"] is None
    assert [s["order_number"] for s in next(p for p in parts if p["part_id"] == "P-1001")["line_stoppers"]] == ["PO-100"]
    data = c.get("/api/data").json()
    assert data["conflicts"][0]["claims"][0] == {"value": "5.50", "file": "erp/orders.csv", "row": "3"}
    assert data["needs_a_look"][0]["src"] == {"file": "erp/stock.csv", "row": 7}
    p = c.get("/api/plant").json()
    assert p["plant"]["name"] == "Test Plant"
    s1 = next(s for s in p["suppliers"] if s["supplier_id"] == "S-1")
    assert s1["lat"] == 48.1 and s1["risk"] == "high"
    assert next(s for s in p["suppliers"] if s["supplier_id"] == "S-2")["lat"] is None
    assert p["shipments"][0]["supplier_id"] == "S-1"
    assert c.get("/api/doc?path=erp/orders.csv [Sheet1]").text.startswith("order_number")
    assert c.get("/api/doc?path=../claims.sqlite").status_code == 404


def test_missing_claims_says_what_to_run(env, tmp_path, monkeypatch):
    c, b, m = env
    monkeypatch.setattr(m, "CLAIMS_DB", tmp_path / "nope.sqlite")
    assert "data_factory.pipeline" in c.get("/api/parts").json()["hint"]
    assert "data_factory.sync" in c.get("/api/meta").json()["hints"][0]
    assert c.get("/api/cases").json()[0]["run_out_day"] is None


def test_human_answer_close_and_approve(env, monkeypatch):
    c, b, _ = env
    r = c.post(f"/api/cases/{b['stopper']}/questions/{b['qid']}", json={"answer": "yes", "by": "j.doe"})
    assert r.json()["status"] == "answered"
    r = c.post(f"/api/cases/{b['other']}/close", json={"note": "handled by phone", "by": "j.doe"})
    assert r.status_code == 200 and r.json()["outcome"] == "resolved_by_human"
    assert c.post(f"/api/cases/{b['other']}/close", json={}).status_code == 409

    from toolkit.manager import build_manager
    from toolkit.transport import DryRunTransport
    tr = DryRunTransport()
    fake = types.ModuleType("agent_factory.runner")
    fake.make_manager = lambda: build_manager(build_fixture_db(), cs.connect(os.environ["CASE_DB"]), tr,
                                              {"mail": {"sender": "buyer@test.example"}}, clock=lambda: NOW)
    monkeypatch.setitem(sys.modules, "agent_factory.runner", fake)
    r = c.post(f"/api/cases/{b['stopper']}/approve", json={"by": "j.doe"})
    assert r.status_code == 200, r.text
    assert len(tr.sent) == 1 and tr.sent[0].to == "sales@alpha.example"
    d = c.get(f"/api/cases/{b['stopper']}").json()
    assert d["case"]["state"] == "awaiting_reply" and d["draft"] is None
    assert d["trace"][-1]["actor"] == "human:j.doe"


def test_plant_shows_suppliers_ports_and_positions_from_the_portal_before_the_pipeline_has_run(env, tmp_path, monkeypatch):
    c, b, m = env
    monkeypatch.setattr(m, "CLAIMS_DB", tmp_path / "nope.sqlite")
    root = m.DATA_ROOT
    (root / "acme" / "master").mkdir(parents=True)
    (root / "acme" / "erp").mkdir(parents=True)
    (root / "acme" / "master" / "ports.csv").write_text("locode,name,country,lat,lon,mode\nDEHAM,Hamburg,DE,53.54,9.98,sea\n")
    (root / "acme" / "erp" / "open_shipments.csv").write_text(
        "shipment_id,reference,supplier_id,po_numbers,material_ids,origin,destination,eta,status,last_lat,last_lon\n"
        "SHP-1,REF1,S-1,PO-100,P-1001,KRPUS,DEHAM,2026-12-20,in_transit,50.1,8.2\n")
    p = c.get("/api/plant").json()
    assert [s["supplier_id"] for s in p["suppliers"]] == ["S-1"] and p["suppliers"][0]["lat"] == 48.1
    assert p["shipments"][0]["last_lat"] == 50.1 and p["shipments"][0]["supplier_id"] == "S-1"
    assert [x["code"] for x in p["ports"]] == ["DEHAM"]               # KRPUS has no coordinates, so it is not drawn


def test_a_supplier_the_claims_know_only_by_id_gets_the_name_from_its_profile(env):
    c, b, m = env
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("create table supplier (supplier_id, name, country, email, language, src_file, src_row, src_time)")
    con.execute("insert into supplier values ('S-1', null, null, null, null, 'x.csv', 2, '2026-01-01')")
    assert m.suppliers(con)["S-1"]["name"] == "Alpha GmbH"          # from suppliers/S-1/profile.csv


def test_inbox_lists_what_waits_for_the_human_and_what_the_agent_did(env):
    c, b, m = env
    r = c.get("/api/inbox")
    assert r.status_code == 200
    body = r.json()
    need = next(n for n in body["needs"] if n["case_id"] == b["stopper"])
    assert need["kind"] == "approval" and need["draft"]["subject"] == "PO-100 confirmation"
    assert need["supplier_name"] and need["line_stopper"] is not None
    assert all("ts" in u and u["kind"] in ("action", "say") for u in body["updates"])
    assert body["updates"], "the fixture's transitions are in the audit log"


def test_app_loads_dotenv_from_the_repo(monkeypatch, tmp_path):
    """The agents read OPENAI_API_KEY from os.environ, so importing the app must load the repo's .env."""
    import importlib
    import app.main as m
    calls = []
    monkeypatch.setattr("dotenv.load_dotenv", lambda path=None, *a, **k: calls.append(path))
    importlib.reload(m)
    assert calls and calls[0] == m.ROOT / ".env"


def test_ui_files_are_revalidated(env):
    client, _, _ = env
    r = client.get("/")
    assert r.headers.get("cache-control") == "no-cache"
