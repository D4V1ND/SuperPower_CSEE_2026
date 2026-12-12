"""API over a made-up claims.sqlite (tests/toolkit/fixtures.py) and cases.sqlite (toolkit.casestore). Synthetic data only."""
import importlib
import json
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


def test_money_costs_a_stopped_line_rates_suppliers_and_tracks_prices(env):
    c, b, m = env
    (b["root"] / "products.csv").write_text("product_id,name,assembly_line,std_cost_eur\nPR-1,Pump One,L1,12.5\n")
    m.std_costs.cache_clear()
    d = c.get("/api/money").json()
    pr1, pr2 = d["lines"]
    assert (pr1["per_day"], pr1["currency"], pr1["line"]) == (250.0, "EUR", "L1")
    assert pr1["first_out"] == {"part_id": "P-1005", "name": "Cable", "run_out_day": "2026-03-04", "line_stopper": True}
    assert pr2["per_day"] is None and pr2["first_out"]["part_id"] == "P-1002"   # PR-2's Cable left its BOM in 2025
    s1 = next(s for s in d["suppliers"] if s["supplier_id"] == "S-1")
    assert (s1["delivered"], s1["on_time"], s1["slipping"], s1["avg_slip_days"]) == (1, 1, 3, 4.3)
    housing = next(p for p in d["parts"] if p["part_id"] == "P-1002")
    assert [s["supplier_id"] for s in housing["suppliers"]] == ["S-1", "S-4"]
    assert housing["suppliers"][0]["change_pct"] == 10.0 and housing["suppliers"][0]["lead_days"] == 17


def test_a_person_decides_an_escalation_by_picking_an_option(env):
    c, b, _ = env
    con, cid = cs.connect(os.environ["CASE_DB"]), b["other"]
    opts = json.dumps([{"key": "approve_close", "label": "Accept and close", "consequence": "Date accepted."},
                       {"key": "ask_more", "label": "Ask for air freight", "consequence": "Agent asks again."}])

    def escalate(eid):
        con.execute("insert into escalation(escalation_id, case_id, reason, brief, options, recommended, created_at) "
                    "values (?, ?, 'policy_block', 'Date moved.', ?, 'approve_close', '2026-03-02T00:00:00Z')", (eid, cid, opts))
        cs.transition(con, cid, "awaiting_human", actor="agent:a1", human_reason="escalation", note="needs a person",
                      pending_action={"escalation_id": eid})

    escalate("E-1")
    assert c.post(f"/api/cases/{cid}/decide", json={"option": "nope"}).status_code == 400
    assert c.post(f"/api/cases/{cid}/decide", json={"option": "ask_more"}).json()["state"] == "reply_received"
    assert cs.list_questions(con, cid)[-1]["answer"].startswith("Ask for air freight")   # the agent sees the choice
    assert cs.get_case(con, cid)["bundle"] == "confirmation_chase"
    con.execute("update escalation set options=? where escalation_id='E-1'", (json.dumps(
        [{"key": "assess_alternate", "label": "Authorize alternate sourcing assessment", "consequence": "RFQs go out."}]),))
    cs.transition(con, cid, "awaiting_human", actor="agent:a1", human_reason="escalation", note="again",
                  pending_action={"escalation_id": "E-1"})
    con.execute("update escalation set status='open' where escalation_id='E-1'")
    con.commit()
    c.post(f"/api/cases/{cid}/decide", json={"option": "assess_alternate"})
    assert cs.get_case(con, cid)["bundle"] == "supplier_fallback"   # the agent that can look for other Suppliers
    escalate("E-2")
    done = c.post(f"/api/cases/{cid}/decide", json={"option": "approve_close"}).json()
    assert (done["state"], done["outcome"]) == ("closed", "resolved_by_human")
    assert c.post(f"/api/cases/{cid}/decide", json={"option": "approve_close"}).status_code == 409


def test_auto_run_is_switched_per_case(env):
    c, b, _ = env
    cid = b["other"]
    assert c.post(f"/api/cases/{cid}/auto", json={"on": True}).json() == {"case_id": cid, "auto_run": True}
    assert next(x for x in c.get("/api/cases").json() if x["case_id"] == cid)["auto_run"] is True
    assert c.get(f"/api/cases/{b['stopper']}").json()["case"]["auto_run"] is False
    c.post(f"/api/cases/{cid}/auto", json={"on": False})
    assert c.get(f"/api/cases/{cid}").json()["case"]["auto_run"] is False


def test_a_case_whose_agent_is_running_shows_running_and_refuses_a_second_run(env):
    from agent_factory import runner
    c, b, _ = env
    cid = b["other"]
    assert not next(x for x in c.get("/api/cases").json() if x["case_id"] == cid)["running"]
    runner.RUNNING.add(cid)
    try:
        assert next(x for x in c.get("/api/cases").json() if x["case_id"] == cid)["running"]
        assert c.get(f"/api/cases/{cid}").json()["case"]["running"]
        assert c.post(f"/api/cases/{cid}/run").status_code == 409
        assert runner._run(None, {"case_id": cid, "state": "opened", "human_reason": None}, "manual", None)["running"]
    finally:
        runner.RUNNING.discard(cid)


def test_a_person_can_answer_an_escalation_in_their_own_words(env):
    c, b, _ = env
    con, cid = cs.connect(os.environ["CASE_DB"]), b["other"]
    con.execute("insert into escalation(escalation_id, case_id, reason, brief, options, recommended, created_at) "
                "values ('E-9', ?, 'policy_block', 'Date moved.', ?, 'approve_close', '2026-03-02T00:00:00Z')",
                (cid, json.dumps([{"key": "approve_close", "label": "Accept and close", "consequence": "Date accepted."}])))
    cs.transition(con, cid, "awaiting_human", actor="agent:a1", human_reason="escalation", note="needs a person",
                  pending_action={"escalation_id": "E-9"})
    assert c.post(f"/api/cases/{cid}/decide", json={"answer": "   "}).status_code == 400   # blank is not an answer
    r = c.post(f"/api/cases/{cid}/decide", json={"answer": "Call the plant manager first, then split the order."})
    assert r.json()["state"] == "reply_received"          # back to the agent, not closed
    assert cs.list_questions(con, cid)[-1]["answer"] == "The buyer's own instruction: Call the plant manager first, then split the order."


def test_escalations_are_emailed_to_the_right_colleague_and_their_reply_decides(env):
    c, b, m = env
    from app import colleagues as col
    from toolkit.transport import InMemoryTransport
    root = b["root"]
    (root / "context").mkdir()
    (root / "context" / "contacts.csv").write_text("name,role,email\nDr. Ann Head,Head of Procurement,ann@x.test\n"
                                                   "Bo Buyer,Senior Buyer (Cables),bo@x.test\nCy Quiet,Buyer (Seals),cy@x.test\n")
    (root / "context" / "profile.md").write_text("# Acme\n\n## Who answers\n\n- Dr. Ann Head, Head of Procurement\n- Bo Buyer, Senior Buyer\n\n## Data\n")
    (root / "parts.csv").write_text("part_id,category\nP-1005,Cables\nP-1003,Seals\n")
    for f in (col.contacts, col.responders, col.categories):
        f.cache_clear()
    assert col.pick(root, "P-1005", "senior_buyer")["name"] == "Bo Buyer"
    assert col.pick(root, "P-1003", "senior_buyer")["name"] == "Dr. Ann Head"   # the Seals buyer does not answer email
    assert col.pick(root, "P-1005", "head_of_procurement")["name"] == "Dr. Ann Head"
    two = [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}]
    assert col.choice("Option 2 please", two) == "b" and col.choice("2027-01-12 works for us", two) is None
    assert col.choice("hi. 2. start the assessment now, we lose 4 days otherwise", two) == "b"

    con, cid = cs.connect(os.environ["CASE_DB"]), b["other"]
    con.execute("insert into escalation(escalation_id, case_id, reason, brief, options, recommended, owner, created_at) "
                "values ('E-1', ?, 'policy_block', 'Date moved.', ?, 'approve_close', 'senior_buyer', '2026-03-02T00:00:00Z')",
                (cid, json.dumps([{"key": "approve_close", "label": "Accept and close", "consequence": "Date accepted."},
                                  {"key": "ask_more", "label": "Ask for air freight", "consequence": "Agent asks again."}])))
    cs.transition(con, cid, "awaiting_human", actor="agent:a1", human_reason="escalation", note="needs a person",
                  pending_action={"escalation_id": "E-1"})
    mail, sid = InMemoryTransport(), b["stopper"]
    apply = lambda *a: m.apply_reply(None, *a)
    draft = col.pending(con, cs.get_case(con, sid))["key"]       # the fixture's stopper holds a draft for approval
    assert col.ask_open(con, mail, "agent@acme.test", root) == [draft, "E-1"]
    sent = next(x for x in mail.sent if x.to == "bo@x.test")
    assert f"[CASE-{cid}]" in sent.subject and "(E-1)" in sent.subject and "1. Accept and close (recommended)" in sent.body
    assert "Please confirm PO-100." in next(x for x in mail.sent if x.to == "ann@x.test").body   # the draft itself
    assert col.ask_open(con, mail, "agent@acme.test", root) == []   # asked once
    card = next(n for n in c.get("/api/inbox").json()["needs"] if n["case_id"] == cid)
    assert card["asked"] == "Bo Buyer, Senior Buyer (Cables)"

    def reply(to, body, n=[0]):
        n[0] += 1
        return {"message_id": f"<r{n[0]}>", "sender": f"Someone <{to.to}>", "subject": "Re: " + to.subject, "body": body}
    r1 = reply(sent, "1, fine by me.\n\nOn Mon, Supplier Chaser wrote:\n> 2. Ask for air freight")
    stranger = {**r1, "message_id": "<x>", "sender": "eve@evil.test"}
    assert col.read_answers(con, [r1, stranger, r1], root, apply) == [
        {"case_id": cid, "from": "Bo Buyer", "key": "E-1", "did": "approve_close"}]
    assert cs.get_case(con, cid)["state"] == "closed"
    thread = c.get(f"/api/cases/{cid}").json()["messages"]
    assert [(x["direction"], x["contact"]["name"]) for x in thread if x["contact"]] == [("out", "Bo Buyer"), ("in", "Bo Buyer")]

    # a draft: "2" plus words sends it back to the agent to rewrite
    ask_draft = mail.sent[0]
    assert col.read_answers(con, [reply(ask_draft, "2. mention the partial delivery")], root, apply)[0]["did"] == "rewrite"
    assert cs.get_case(con, sid)["state"] == "reply_received"
    # the fixture's open question is asked next; the words answer it and hand the case back
    cs.transition(con, sid, "awaiting_human", actor="agent:a1", human_reason="question", note="asks", pending_action={})
    [qid] = col.ask_open(con, mail, "agent@acme.test", root)
    assert col.read_answers(con, [reply(mail.sent[-1], "Yes, 450 is fine for now.")], root, apply)[0]["did"] == "answered"
    assert cs.list_questions(con, sid)[0]["answer"] == "Yes, 450 is fine for now." and cs.get_case(con, sid)["state"] == "reply_received"
    # a pause with no options: a stale reply to the old question does nothing, free words are directions
    cs.transition(con, sid, "awaiting_human", actor="system", human_reason="escalation", note="stuck",
                  pending_action={"escalation": "made no progress: all quotes declined"})
    [pause] = col.ask_open(con, mail, "agent@acme.test", root)
    assert pause.startswith("P") and "all quotes declined" in mail.sent[-1].body
    old = {**reply(mail.sent[-2], "also 2"), "subject": "Re: " + mail.sent[-2].subject}
    assert col.read_answers(con, [old], root, apply)[0]["did"] is None and cs.get_case(con, sid)["state"] == "awaiting_human"
    assert col.read_answers(con, [reply(mail.sent[-1], "Ask Pune Diecast for a quote.")], root, apply)[0]["did"] == "continue"
    assert cs.get_case(con, sid)["state"] == "reply_received"
    assert cs.list_questions(con, sid)[-1]["answer"] == "Ask Pune Diecast for a quote."

def test_settings_save_sign_off_and_keep_the_token_secret(env, tmp_path, monkeypatch):
    c, b, m = env
    from data_factory import sync
    from toolkit.core import ToolContext
    from toolkit.tools import actions
    monkeypatch.setattr(sync, "SETTINGS", tmp_path / "settings.json")
    assert c.put("/api/settings", json={"DATA_API_URL": "ftp://x"}).status_code == 400
    r = c.put("/api/settings", json={"agent_name": "Ava", "signature": "Ava\nProcurement", "DATA_API_URL": "https://data.test",
                                      "LIO_TOKEN": "secret-1"}).json()
    assert r["LIO_TOKEN_set"] and "secret-1" not in json.dumps(r) and r["DATA_API_URL"] == "https://data.test"
    c.put("/api/settings", json={"agent_name": "Ava", "signature": "", "DATA_API_URL": "https://data.test", "LIO_TOKEN": ""})
    assert sync.env("LIO_TOKEN") == "secret-1" and sync.settings()["signature"] == ""   # empty token keeps the saved one
    ctx = ToolContext("c1", config={"mail": {"sender": "a@x.test", "signature": "Ava\nProcurement"}})
    assert actions._signoff(ctx) == "Ava\nProcurement"
    assert actions._signoff(ToolContext("c1", config={"mail": {"sender": "a@x.test"}})) == "a@x.test"


def test_sync_rebuilds_data_and_opens_cases_without_mail(env, monkeypatch):
    c, _, m = env
    from agent_factory import detect as d
    calls = []
    monkeypatch.setattr(m.backend, "refresh", lambda: calls.append("refresh"))
    monkeypatch.setattr(d, "detect", lambda tm: calls.append("detect") or [{"case_id": "C-1"}])
    assert c.post("/api/sync").json() == {"opened": 1, "cases": ["C-1"]}
    assert calls == ["refresh", "detect"]
