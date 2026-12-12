from datetime import datetime, timedelta, timezone

import pytest

from toolkit import casestore as cs
from toolkit.core import ToolContext
from toolkit.tools import cases as tc

NOW = datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc)   # a Monday
TERMS = {"quantity": 1000, "unit_price": 10.0, "currency": "EUR", "requested_date": "2026-03-06"}


@pytest.fixture
def con():
    return cs.connect(":memory:")


@pytest.fixture
def case(con):
    return cs.case_open(con, trigger_type="line_stopper", supplier_id="S-1", bundle="confirmation_chase",
                        order_number="PO-100", line_number="1", part_id="P-1001", original_terms=TERMS,
                        need_date="2026-03-09", snapshot={"x": 1}, now=NOW)


def ctx_for(con, case, now=NOW, **kw):
    return ToolContext(case_id=case["case_id"], case_db=con, now=lambda: now, config=kw.pop("config", {}), **kw)


def call(fn, ctx, **args):
    return fn.tool.call(ctx, args)


def to_awaiting(con, case):
    mid = cs.add_message(con, case_id=case["case_id"], direction="out", supplier_id="S-1", status="sent",
                         subject="s", body="b", channel_msg_id="out-1", now=NOW, commit=True)
    cs.transition(con, case["case_id"], "awaiting_reply", actor="agent", note="sent", now=NOW)
    return mid


def test_open_is_idempotent(con, case):
    again = cs.case_open(con, trigger_type="line_stopper", supplier_id="S-1", bundle="b", order_number="PO-100",
                         line_number="1", now=NOW)
    assert again["case_id"] == case["case_id"]
    assert con.execute('select count(*) from "case"').fetchone()[0] == 1


def test_legal_and_illegal_transitions(con, case):
    with pytest.raises(cs.IllegalTransition) as e:
        cs.transition(con, case["case_id"], "reply_received", actor="agent", now=NOW)
    assert "awaiting_reply" in e.value.extra["allowed"]
    to_awaiting(con, case)
    # agent can not set reply_received, the system can
    with pytest.raises(cs.IllegalTransition):
        cs.transition(con, case["case_id"], "reply_received", actor="agent", now=NOW)
    cs.transition(con, case["case_id"], "reply_received", actor="mail_poller", now=NOW)


def test_closing_needs_outcome_note_and_human_for_commits(con, case):
    cid = case["case_id"]
    with pytest.raises(cs.CaseError):
        cs.transition(con, cid, "closed", actor="agent", now=NOW)
    cs.transition(con, cid, "awaiting_human", actor="agent", human_reason="approval", now=NOW)
    with pytest.raises(cs.IllegalTransition):
        cs.transition(con, cid, "closed", actor="agent", outcome="alternative_supplier_committed", note="x", now=NOW)
    c = cs.transition(con, cid, "closed", actor="human:jv", outcome="alternative_supplier_committed", note="ok", now=NOW)
    assert c["state"] == "closed" and c["closed_at"]


def test_version_conflict(con, case):
    with pytest.raises(cs.VersionConflict):
        cs.transition(con, case["case_id"], "awaiting_reply", actor="agent", expected_version=99, now=NOW)


def test_audit_append_only_and_written_by_transition(con, case):
    to_awaiting(con, case)
    rows = cs.audit_read(con, case["case_id"])
    assert [r["state_after"] for r in rows if r["decision"] == "transition"] == ["awaiting_reply"]
    with pytest.raises(Exception):
        con.execute("update audit_log set actor='x'")
    with pytest.raises(Exception):
        con.execute("delete from audit_log")


# ---- classification

def raw(cat, **ex):
    return {"category": cat, "confidence": 0.95, "extracted": ex,
            "evidence": [{"field": k, "quote": q} for k, q in
                         (("confirmed_date", "14.03."), ("confirmed_quantity", "1000 pcs"), ("unit_price", "10.00 EUR"))]}


BODY = "Wir liefern 1000 pcs am 14.03. zu 10.00 EUR."


def test_confirms_exact_stays_confirms():
    r = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-06", confirmed_quantity=1000, unit_price=10.0),
                                   BODY.replace("14.03.", "14.03."), TERMS)
    assert r["category"] == "confirms"


def test_confirms_small_price_increase_relabelled():
    r = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-06", confirmed_quantity=1000, unit_price=10.01),
                                   BODY, TERMS)
    assert r["category"] == "changed_conditions" and r["extracted"]["price_changed"] and r["needs_human"]


def test_price_decrease_is_not_a_flag():
    r = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-06", confirmed_quantity=1000, unit_price=9.5),
                                   BODY, TERMS)
    assert r["category"] == "changed_conditions" and not r["extracted"]["price_changed"]
    assert "price_decreased" in r["info"]


def test_quantity_and_date_flags_and_tolerance():
    r = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-07", confirmed_quantity=900, unit_price=10.0),
                                   BODY, TERMS)
    assert r["extracted"]["quantity_changed"] and r["extracted"]["date_changed"]
    cfg = {"confirm_tolerance": {"date_days": 1}}
    r = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-07", confirmed_quantity=1000, unit_price=10.0),
                                   BODY, TERMS, cfg)
    assert r["category"] == "confirms" and any(i.startswith("closed_within_tolerance") for i in r["info"])


def test_unverified_quote_is_dropped_and_unverifiable_confirm_not_closed():
    r = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-06", confirmed_quantity=1000, unit_price=10.0),
                                   "Ok, thanks.", TERMS)
    assert r["extracted"]["unit_price"] is None and r["category"] == "question_or_partial" and r["needs_human"]


def test_low_confidence_needs_human():
    d = raw("cannot_deliver")
    d["confidence"] = 0.5
    assert cs.finalize_classification(d, BODY, TERMS)["needs_human"]


def test_confirm_close_is_code_guarded(con, case):
    cid = case["case_id"]
    to_awaiting(con, case)
    good = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-06", confirmed_quantity=1000, unit_price=10.0), BODY, TERMS)
    cs.case_append_inbound(con, case_id=cid, supplier_id="S-1", channel_msg_id="in-1", subject="s", body=BODY,
                           classification=good, now=NOW)
    assert cs.get_case(con, cid)["state"] == "reply_received"
    c = cs.transition(con, cid, "closed", actor="agent", outcome="confirmed_as_agreed", note="ok", now=NOW)
    assert c["outcome"] == "confirmed_as_agreed"


def test_agent_cannot_close_confirmed_when_label_is_changed(con, case):
    cid = case["case_id"]
    to_awaiting(con, case)
    bad = cs.finalize_classification(raw("confirms", confirmed_date="2026-03-06", confirmed_quantity=1000, unit_price=11.0), BODY, TERMS)
    cs.case_append_inbound(con, case_id=cid, supplier_id="S-1", channel_msg_id="in-1", subject="s", body=BODY,
                           classification=bad, now=NOW)
    with pytest.raises(cs.IllegalTransition):
        cs.transition(con, cid, "closed", actor="agent", outcome="confirmed_as_agreed", note="ok", now=NOW)
    with pytest.raises(cs.IllegalTransition):   # financial change: not an agent decision
        cs.transition(con, cid, "closed", actor="agent", outcome="conditions_accepted", note="ok", now=NOW)


def test_inbound_dedupe_cancels_followup_and_auto_reply_keeps_state(con, case):
    cid = case["case_id"]
    mid = to_awaiting(con, case)
    cs.schedule(con, cid, 24, "chase", mid, now=NOW)
    cs.case_append_inbound(con, case_id=cid, supplier_id="S-1", channel_msg_id="in-0", subject="OOO", body="away",
                           classification={"category": "auto_reply"}, now=NOW)
    assert cs.get_case(con, cid)["state"] == "awaiting_reply"
    r = cs.case_append_inbound(con, case_id=cid, supplier_id="S-1", channel_msg_id="in-1", subject="s", body="b",
                               classification={"category": "question_or_partial"}, now=NOW)
    assert cs.get_case(con, cid)["state"] == "reply_received"
    assert cs.case_append_inbound(con, case_id=cid, supplier_id="S-1", channel_msg_id="in-1", subject="s", body="b",
                                  classification=None, now=NOW)["duplicate"]
    assert not cs.list_followups(con, cid)


def test_an_out_of_office_reply_keeps_the_followup(con, case):
    """An auto-reply is no answer: the follow-up stays pending and still fires, else the case waits forever."""
    cid = case["case_id"]
    mid = to_awaiting(con, case)
    cs.schedule(con, cid, 24, "chase", mid, now=NOW)
    cs.case_append_inbound(con, case_id=cid, supplier_id="S-1", channel_msg_id="in-0", subject="OOO", body="away",
                           classification={"category": "auto_reply"}, now=NOW + timedelta(hours=1))
    assert len(cs.list_followups(con, cid, ("pending",))) == 1
    woken = []
    res = cs.followup_tick(con, worker="w1", now=NOW + timedelta(hours=25), wake=lambda **k: woken.append(k))
    assert [r["action"] for r in res] == ["woken"] and woken


# ---- scheduler

def test_followup_wakes_then_escalates_when_exhausted(con, case):
    cid = case["case_id"]
    mid = to_awaiting(con, case)
    f = cs.schedule(con, cid, 24, "chase", mid, now=NOW)
    assert f["attempt"] == 1 and f["attempts_left"] == 1
    woken = []
    later = NOW + timedelta(hours=25)
    assert cs.followup_tick(con, worker="w1", now=NOW, wake=lambda **k: woken.append(k)) == []
    res = cs.followup_tick(con, worker="w1", now=later, wake=lambda **k: woken.append(k))
    assert res[0]["action"] == "woken" and woken[0]["wake_reason"] == "followup_due"
    # the agent follows up (attempt counter +1) and schedules the last one
    cs.transition(con, cid, "awaiting_reply", actor="agent", note="followup sent", now=later)
    f2 = cs.schedule(con, cid, 24, "chase 2", mid, now=later)
    assert f2["attempt"] == 2 and f2["attempts_left"] == 0
    res = cs.followup_tick(con, worker="w1", now=later + timedelta(hours=25), wake=lambda **k: woken.append(k))
    assert res[0]["action"] == "escalated" and len(woken) == 1
    c = cs.get_case(con, cid)
    assert c["state"] == "awaiting_human" and c["human_reason"] == "escalation"


def test_claim_is_atomic_between_workers(con, case):
    mid = to_awaiting(con, case)
    cs.schedule(con, case["case_id"], 1, "chase", mid, now=NOW)
    t = NOW + timedelta(hours=2)
    a = cs.followup_tick(con, worker="w1", now=t)
    b = cs.followup_tick(con, worker="w2", now=t)
    assert len(a) == 1 and b == []


def test_run_lock_serialises():
    con = cs.connect(":memory:")
    assert cs.acquire_run_lock(con, "S-1", "T1", "a", NOW)
    assert not cs.acquire_run_lock(con, "S-1", "T1", "b", NOW)
    assert cs.acquire_run_lock(con, "S-1", "T1", "b", NOW + timedelta(minutes=11))   # stale lock expires
    cs.release_run_lock(con, "S-1", "T1", "b")
    assert cs.acquire_run_lock(con, "S-1", "T1", "c", NOW)


def test_business_hours_moves_due_to_next_slot():
    cfg = {"business_hours": {"default": {"tz": "UTC", "days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
                                          "from": "08:00", "to": "17:00"}}}
    fri_evening = datetime(2026, 3, 6, 18, 0, tzinfo=timezone.utc)
    assert cs.next_working_slot(fri_evening, cfg) == datetime(2026, 3, 9, 8, 0, tzinfo=timezone.utc)


def test_run_out_day_pulls_followup_forward(con):
    c = cs.case_open(con, trigger_type="line_stopper", supplier_id="S-1", bundle="b", order_number="PO-1",
                     line_number="1", original_terms=TERMS, need_date="2026-03-02", now=NOW)
    mid = to_awaiting(con, c)
    cs.schedule(con, c["case_id"], 100, "chase", mid, now=NOW)
    res = cs.followup_tick(con, worker="w", now=NOW + timedelta(minutes=1))
    assert res[0]["action"] == "escalated"


# ---- tools

def test_case_tools_roundtrip(con, case):
    ctx = ctx_for(con, case)
    r = call(tc.case_get, ctx, include_thread=True)
    assert r["ok"] and r["result"]["state"] == "opened" and r["result"]["version"] == 0
    r = call(tc.case_update, ctx, to_state="reply_received", note="x", expected_version=0)
    assert not r["ok"] and r["error"] == "not_allowed" and "awaiting_reply" in r["hint"]
    r = call(tc.case_update, ctx, to_state="awaiting_reply", note="sent", expected_version=0)
    assert r["ok"] and r["result"]["state"] == "awaiting_reply"
    r = call(tc.case_update, ctx, to_state="sourcing", note="x", expected_version=0)
    assert not r["ok"] and r["error"] == "invalid_input"   # stale version
    r = call(tc.case_update, ctx, current_offer={"unit_price": 11.0, "currency": "EUR"}, note="offer", expected_version=1)
    assert r["ok"]
    assert call(tc.case_get, ctx)["result"]["current_offer"]["unit_price"] == 11.0


def test_questions_and_audit_tools(con, case):
    ctx = ctx_for(con, case, agent_id="chase")
    q = call(tc.case_add_question, ctx, text="Which plant?")["result"]
    a = call(tc.case_add_question, ctx, qid=q["qid"], answer="Plant 2")["result"]
    assert a["status"] == "answered"
    assert call(tc.audit_note, ctx, decision="chase", rationale="no confirmation", refs=["f#1"])["ok"]
    recs = call(tc.audit_log_read, ctx, tool="audit_note")["result"]["records"]
    assert recs[0]["actor"] == "agent:chase" and recs[0]["output"]["rationale"] == "no confirmation"


def test_candidates_need_known_suppliers(con, case):
    import sqlite3
    claims = sqlite3.connect(":memory:")
    claims.row_factory = sqlite3.Row
    claims.execute("create table supplier(supplier_id, name, country, email, language)")
    claims.execute("insert into supplier values ('S-2','B','DE','b@x.test','de')")
    ctx = ctx_for(con, case, claims_db=claims)
    r = call(tc.case_attach_candidates, ctx, candidates=[{"supplier_id": "S-9", "evidence": "x"}])
    assert not r["ok"] and r["error"] == "unknown_supplier"
    r = call(tc.case_attach_candidates, ctx, candidates=[{"supplier_id": "S-2", "evidence": "has terms"}])
    assert r["ok"] and r["result"]["candidates"][0]["status"] == "proposed"
    r = call(tc.case_set_candidate, ctx, supplier_id="S-2", status="offered", offer={"unit_price": 10.5})
    assert r["result"]["status"] == "offered" and r["result"]["offer"]["unit_price"] == 10.5


def test_schedule_followup_tool_and_cancel(con, case):
    ctx = ctx_for(con, case)
    mid = to_awaiting(con, case)
    r = call(tc.schedule_followup, ctx, after_hours=24, reason="chase", anchor_message_id=mid)
    assert r["ok"] and r["result"]["attempts_left"] == 1
    assert call(tc.schedule_followup, ctx, after_hours=500, reason="x", anchor_message_id=mid)["error"] == "invalid_input"
    assert call(tc.cancel_followup, ctx, followup_id=r["result"]["followup_id"], reason="phoned")["result"]["cancelled"]


def test_case_history_excludes_current(con, case):
    cs.transition(con, case["case_id"], "awaiting_human", actor="agent", human_reason="escalation", now=NOW)
    cs.transition(con, case["case_id"], "closed", actor="human:x", outcome="resolved_by_human", note="done", now=NOW)
    new = cs.case_open(con, trigger_type="line_stopper", supplier_id="S-1", bundle="b", order_number="PO-100",
                       line_number="1", original_terms=TERMS, now=NOW)
    r = call(tc.get_case_history, ctx_for(con, new))["result"]["cases"]
    assert [c["case_id"] for c in r] == [case["case_id"]] and r[0]["outcome"] == "resolved_by_human"
