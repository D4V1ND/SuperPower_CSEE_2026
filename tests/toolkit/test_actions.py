from datetime import datetime, timedelta, timezone

import pytest

from tests.toolkit.fixtures import build_fixture_db
from toolkit import casestore as cs
from toolkit.core import ToolContext
from toolkit.tools import actions as ta
from toolkit.transport import DryRunTransport, InMemoryTransport, parse_case_token

NOW = datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc)
TERMS = {"quantity": 1000, "unit_price": 10.0, "currency": "EUR", "requested_date": "2026-03-06"}
CFG = {"mail": {"sender": "buyer@acme.example"}, "caps": {"max_chases_per_case": 2, "max_rfqs_per_case": 5}}
EV = [{"source_file": "erp_orders.csv", "row": 2, "fact": "promised_date", "value": "2026-03-13"}]
FACTS = {"order_number": "PO-100", "line_number": "1", "part_id": "P-1001",
         "values": {"qty": "1000", "need_date": "2026-03-09"}, "deadline": "2026-03-05"}


@pytest.fixture
def env():
    con = cs.connect(":memory:")
    case = cs.case_open(con, trigger_type="line_stopper", supplier_id="S-1", bundle="confirmation_chase",
                        order_number="PO-100", line_number="1", part_id="P-1001", original_terms=TERMS,
                        need_date="2026-03-09", now=NOW)
    tr = DryRunTransport()
    state = {"now": NOW}

    def mk(**kw):
        return ToolContext(case_id=case["case_id"], claims_db=build_fixture_db(), case_db=con, config=kw.pop("config", CFG),
                           now=lambda: state["now"], outbox=kw.pop("outbox", tr), **kw)
    return con, case, tr, mk, state


def run(fn, ctx, **a):
    return fn.tool.call(ctx, a)


def test_send_email_renders_german_with_token_evidence_and_transitions(env):
    con, case, tr, mk, _ = env
    r = run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation",
            facts=FACTS, evidence=EV)
    assert r["ok"] and r["result"]["status"] == "dry_run"
    m = tr.sent[0]
    assert m.to == "sales@alpha.example" and m.sender == "buyer@acme.example"
    assert parse_case_token(m.subject) == case["case_id"]
    assert "Auftragsbestätigung" in m.body and "Nachweise:" in m.body and "erp_orders.csv" in m.body
    assert cs.get_case(con, case["case_id"])["state"] == "awaiting_reply"
    assert con.execute("select count(*) from message where status='sent'").fetchone()[0] == 1


def test_chase_states_the_date_we_requested_not_the_run_out_day(env):
    """need_date is the Part's Run-out Day; telling the Supplier we 'requested' it invites a later delivery."""
    con, case, tr, mk, _ = env
    run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    body = tr.sent[0].body
    assert "gewünscht zum 2026-03-06" in body and "requested for 2026-03-06" in body and "2026-03-09" not in body


def test_no_to_argument_and_unknown_or_unreachable_supplier(env):
    _, case, tr, mk, _ = env
    assert "to" not in ta.send_email.tool.input_model.model_fields
    for sid in ("S-99", "S-3"):    # unknown, and known without address
        r = run(ta.send_email, mk(), case_id=case["case_id"], supplier_id=sid, template="late_confirmation",
                facts=FACTS, evidence=EV)
        assert not r["ok"] and r["error"] == "unknown_supplier"
    assert tr.sent == []


def test_duplicate_returns_original_without_second_send(env):
    _, case, tr, mk, _ = env
    a = run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    b = run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    assert b["result"]["status"] == "duplicate" and b["result"]["message_id"] == a["result"]["message_id"]
    assert len(tr.sent) == 1


def test_evidence_required_and_other_case_rejected(env):
    _, case, tr, mk, _ = env
    r = run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=[])
    assert not r["ok"] and "no_evidence" in r["message"]
    r = run(ta.send_email, mk(), case_id="C-other", supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    assert r["error"] == "not_allowed"


def test_chase_cap_then_escalate_hint(env):
    con, case, tr, mk, st = env
    for rnd in (1, 2):
        r = run(ta.send_email, mk(round=rnd), case_id=case["case_id"], supplier_id="S-1", template="no_reply_followup",
                facts=FACTS, evidence=EV)
        assert r["ok"], r
        st["now"] += timedelta(hours=5)
    r = run(ta.send_email, mk(round=3), case_id=case["case_id"], supplier_id="S-1", template="no_reply_followup",
            facts=FACTS, evidence=EV)
    assert not r["ok"] and "chase_limit" in r["message"] and "escalate" in r["hint"]
    assert cs.get_case(con, case["case_id"])["followup_attempts"] == 1   # the second chase counted as follow-up


def test_min_gap_blocks_quick_second_mail(env):
    cfg = {**CFG, "caps": {**CFG["caps"], "min_gap_hours_per_supplier": 4}}
    _, case, tr, mk, _ = env
    run(ta.send_email, mk(config=cfg), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    r = run(ta.send_email, mk(config=cfg, round=2), case_id=case["case_id"], supplier_id="S-1", template="no_reply_followup",
            facts=FACTS, evidence=EV)
    assert not r["ok"] and r["retryable"]


def _inbound(con, case, classification=None):
    cs.case_append_inbound(con, case_id=case["case_id"], supplier_id="S-1", channel_msg_id="<in-1@alpha>",
                           subject=f"Re: x [CASE-{case['case_id']}]", body="price is now 11.00",
                           classification=classification or {"category": "changed_conditions",
                                                             "extracted": {"price_changed": True}}, now=NOW)
    return con.execute("select message_id from message where direction='in'").fetchone()[0]


def test_reply_email_keeps_thread_and_blocks_financial_accept_counter(env):
    con, case, tr, mk, _ = env
    run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    mid = _inbound(con, case)
    for t in ("accept", "counter"):
        r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to=mid, template=t, facts=FACTS, evidence=EV)
        assert not r["ok"] and r["error"] == "needs_approval" and "escalate_to_human" in r["hint"]
    # free text with accept language in a financial case is blocked too
    r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to=mid, template="clarify", facts=FACTS, evidence=EV,
            note="We accept the new price.")
    assert r["error"] == "needs_approval"
    # restating Agreed Terms is allowed
    f = {**FACTS, "values": {**FACTS["values"], "contract_price": "10.00", "ordered_price": "10.00"}, "ask": "please confirm 10.00 EUR"}
    r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to=mid, template="clarify", facts=f, evidence=EV)
    assert r["ok"], r
    assert tr.sent[-1].in_reply_to == "<in-1@alpha>" and tr.sent[-1].to == "sales@alpha.example"
    assert cs.get_case(con, case["case_id"])["state"] == "awaiting_reply"


def test_accept_with_a_persons_approval_passes_only_the_approved_price(env):
    con, case, tr, mk, _ = env
    run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    mid = _inbound(con, case)
    con.execute("insert into approval(case_id, approver, terms, at) values (?, 'Ann', '{\"unit_price\": \"11.00\"}', 'x')",
                (case["case_id"],))
    f = lambda p: {**FACTS, "values": {"new_price": p}, "ask": f"new unit price {p} EUR"}
    r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to=mid, template="accept", facts=f("11.50"), evidence=EV)
    assert r["error"] == "needs_approval"
    r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to=mid, template="accept", facts=f("11.00"), evidence=EV)
    assert r["ok"], r
    assert "11.00" in tr.sent[-1].body


def test_the_last_question_to_people_needs_a_safe_option(env):
    from toolkit import policy as P
    con, case, tr, mk, _ = env
    accept = {"key": "accept", "label": "Accept 11.00 EUR", "consequence": "", "terms": {"unit_price": "11.00"}}
    air = {"key": "air", "label": "Book air freight", "consequence": "4,000 EUR"}
    hold = {"key": "hold", "label": "Hold the agreed price", "consequence": ""}
    assert P.safe_default([accept, air]) is None and P.safe_default([accept, air, hold]) == hold
    assert P.safe_default([{"key": "keep", "label": "Keep it and accept the new order date"}]) is None
    for i in range(2):   # two earlier pauses for a person
        cs.transition(con, case["case_id"], "awaiting_human", actor="agent:a1", human_reason="question", note=f"q{i}")
        cs.transition(con, case["case_id"], "reply_received", actor="human:ann", note="answered")
    r = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="changed_conditions", brief="price up",
            options=[accept, air], evidence=EV, flags=["price_changed"])
    assert r["error"] == "invalid_input" and r["message"].startswith("last_question")
    r = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="changed_conditions", brief="price up",
            options=[accept, hold], evidence=EV, flags=["price_changed"])
    assert r["ok"], r


def test_accept_allowed_for_non_financial_date_change(env):
    con, case, tr, mk, _ = env
    run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation", facts=FACTS, evidence=EV)
    mid = _inbound(con, case, {"category": "changed_conditions", "extracted": {"date_changed": True}})
    r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to=mid, template="accept",
            facts={**FACTS, "ask": "new date 2026-03-08"}, evidence=EV)
    assert r["ok"], r


def test_reply_to_unknown_message(env):
    _, case, tr, mk, _ = env
    r = run(ta.reply_email, mk(), case_id=case["case_id"], in_reply_to="M-999", template="clarify", facts=FACTS, evidence=EV)
    assert r["error"] == "not_found"


def test_price_pushback_may_quote_supplier_price(env):
    _, case, tr, mk, _ = env
    f = {**FACTS, "values": {"ordered_price": "11.00", "contract_price": "10.00", "currency": "EUR"}}
    r = run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="price_pushback", facts=f, evidence=EV)
    assert r["ok"], r
    assert "10.0% difference" in tr.sent[0].body or "10,0" in tr.sent[0].body


def test_draft_then_approve_sends_and_reject_returns(env):
    con, case, tr, mk, _ = env
    r = run(ta.draft_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation",
            facts=FACTS, evidence=EV)
    d = r["result"]
    assert r["ok"] and d["to"] == "sales@alpha.example" and tr.sent == []
    c = cs.get_case(con, case["case_id"])
    assert c["state"] == "awaiting_human" and c["human_reason"] == "approval" and c["return_state"] == "opened"
    ref = ta.approve_draft(mk(), d["draft_id"], "j.vogt")
    assert ref.status == "dry_run" and len(tr.sent) == 1
    assert cs.get_case(con, case["case_id"])["state"] == "awaiting_reply"
    # reject path on a second case
    c2 = cs.case_open(con, trigger_type="price_diff", supplier_id="S-2", bundle="b", order_number="PO-103",
                      line_number="1", original_terms=TERMS, now=NOW)
    ctx2 = ToolContext(case_id=c2["case_id"], claims_db=build_fixture_db(), case_db=con, config=CFG, now=lambda: NOW, outbox=tr)
    d2 = run(ta.draft_email, ctx2, case_id=c2["case_id"], supplier_id="S-2", template="late_confirmation",
             facts={**FACTS, "order_number": "PO-103"}, evidence=EV)["result"]
    assert "(" not in d2["lang"] and d2["lang"] == "en"
    ta.reject_draft(ctx2, d2["draft_id"], "j.vogt")
    assert cs.get_case(con, c2["case_id"])["state"] == "opened"


def test_language_fallback_flagged(env):
    _, case, tr, mk, _ = env
    r = run(ta.draft_email, mk(), case_id=case["case_id"], supplier_id="S-4", template="late_confirmation", facts=FACTS, evidence=EV)
    assert "language_fallback_en:nl" in r["result"]["checks"] and r["result"]["lang"] == "en"


def _attach(con, case, ids):
    cs.attach_candidates(con, case["case_id"], [{"supplier_id": s, "evidence": "terms"} for s in ids], lambda s: True, NOW)


COND = {"part_id": "P-1001", "quantity": "1000", "need_date": "2026-03-06", "target_price": "10.0", "currency": "EUR", "incoterm": "DAP"}


def test_send_rfq_per_candidate_and_scope_rules(env):
    con, case, tr, mk, _ = env
    r = run(ta.send_rfq, mk(), case_id=case["case_id"], candidate_supplier_ids=["S-2"], conditions=COND, evidence=EV)
    assert not r["ok"] and r["error"] == "not_allowed"       # not attached
    _attach(con, case, ["S-2", "S-4"])
    r = run(ta.send_rfq, mk(), case_id=case["case_id"], candidate_supplier_ids=["S-2"], conditions={**COND, "quantity": "500"}, evidence=EV)
    assert not r["ok"]                                         # weaker than the original
    r = run(ta.send_rfq, mk(), case_id=case["case_id"], candidate_supplier_ids=["S-2"], conditions={**COND, "need_date": "2026-03-10"}, evidence=EV)
    assert not r["ok"] and "need date" in r["message"]         # later than the line can wait (need date 03-09)
    r = run(ta.send_rfq, mk(), case_id=case["case_id"], candidate_supplier_ids=["S-2", "S-4"], conditions={**COND, "need_date": "2026-03-09"}, evidence=EV)
    assert r["ok"] and [x["status"] for x in r["result"]["refs"]] == ["dry_run", "dry_run"]
    assert {m.to for m in tr.sent} == {"orders@beta.example", "po@delta.example"}
    assert "not an order" in tr.sent[0].body
    assert cs.get_case(con, case["case_id"])["state"] == "sourcing"
    assert {c["status"] for c in cs.list_candidates(con, case["case_id"])} == {"rfq_sent"}
    again = run(ta.send_rfq, mk(), case_id=case["case_id"], candidate_supplier_ids=["S-2"], conditions=COND, evidence=EV)
    assert again["result"]["refs"][0]["status"] == "duplicate" and len(tr.sent) == 2


def test_escalate_sets_awaiting_human_with_reason_and_is_idempotent(env):
    con, case, tr, mk, _ = env
    bare = [{"key": "accept", "label": "Accept new price", "consequence": "+10%"}]
    r = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="changed_conditions", brief="price up 10%",
            options=bare, evidence=EV, flags=["price_changed"])
    assert r["error"] == "invalid_input" and "figures" in r["message"]   # a person approves an exact figure
    opts = [{"key": "accept", "label": "Accept 11.00 EUR", "consequence": "+10%", "cost_delta": "1000",
             "terms": {"unit_price": "11.00", "currency": "EUR"}},
            {"key": "reject", "label": "Hold price", "consequence": "delay"}]
    r = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="changed_conditions", brief="price up 10%",
            options=opts, recommended="reject", evidence=EV, flags=["price_changed"])
    assert r["ok"] and r["result"]["owner"] == "senior_buyer"
    c = cs.get_case(con, case["case_id"])
    assert c["state"] == "awaiting_human" and c["human_reason"] == "escalation"
    again = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="changed_conditions", brief="x",
                options=opts, evidence=EV)
    assert again["result"]["escalation_id"] == r["result"]["escalation_id"]
    # a paused case can not send
    assert not run(ta.send_email, mk(), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation",
                   facts=FACTS, evidence=EV)["ok"]


def test_escalate_validation_and_owner(env):
    _, case, tr, mk, _ = env
    bad = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="unclear", brief="b", options=[], evidence=EV)
    assert bad["error"] == "invalid_input"
    bad = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="unclear", brief="b", recommended="zz",
              options=[{"key": "a", "label": "l", "consequence": "c"}], evidence=EV)
    assert bad["error"] == "invalid_input"
    ok = run(ta.escalate_to_human, mk(), case_id=case["case_id"], reason="switch_supplier", brief="b",
             options=[{"key": "a", "label": "l", "consequence": "c"}], evidence=EV)
    assert ok["result"]["owner"] == "head_of_procurement"


def test_transport_failure_is_retryable_and_leaves_state(env):
    con, case, tr, mk, _ = env

    class Broken(InMemoryTransport):
        def send(self, msg):
            raise ConnectionError("down")
    r = run(ta.send_email, mk(outbox=Broken()), case_id=case["case_id"], supplier_id="S-1", template="late_confirmation",
            facts=FACTS, evidence=EV)
    assert r["error"] == "upstream_failed" and r["retryable"]
    assert cs.get_case(con, case["case_id"])["state"] == "opened"


def test_in_memory_transport_reports_sent(env):
    _, case, tr, mk, _ = env
    r = run(ta.send_email, mk(outbox=InMemoryTransport()), case_id=case["case_id"], supplier_id="S-1",
            template="late_confirmation", facts=FACTS, evidence=EV)
    assert r["result"]["status"] == "sent"
