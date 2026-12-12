"""Agent factory on the toolkit, with scripted models (no network). Synthetic fixture data only.

LIVE=1 also runs one cycle against the real model.
"""
from __future__ import annotations

import json
import os
import re
from datetime import timedelta

import pytest
from agents import set_tracing_disabled
from agents.items import ModelResponse
from agents.models.interface import Model
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from agent_factory import detect, factory, review, runner
from agent_factory.specs import JOBS, REPLY_STEPS, SPECS, WITH_REPLIES, spec_for
from tests.toolkit.fixtures import NOW, build_fixture_db
from toolkit import casestore as cs
from toolkit.config import load_config
from toolkit.manager import build_manager
from toolkit.transport import InboundMail, InMemoryTransport, OutboundMail

SENDER = "buyer@example.test"
set_tracing_disabled(True)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def tm(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIL_SENDER", SENDER)
    monkeypatch.setenv("SESSION_LOG", str(tmp_path / "sessions.jsonl"))
    cfg = load_config()
    cfg["registered_senders"] = [SENDER]
    m = build_manager(build_fixture_db(), cs.connect(), InMemoryTransport(), cfg, clock=Clock())
    return review.install(m)


class Scripted(Model):
    """Plays back one run: each step is ("tool", name, args), ("final", dict), or a callable returning one."""

    def __init__(self, steps):
        self.steps = list(steps)

    async def get_response(self, *a, **k) -> ModelResponse:
        step = self.steps.pop(0)
        step = step() if callable(step) else step
        n = len(self.steps)
        if step[0] == "tool":
            item = ResponseFunctionToolCall(id=f"fc_{n}", call_id=f"call_{n}", type="function_call", name=step[1],
                                            arguments=json.dumps(step[2]), status="completed")
        else:
            item = ResponseOutputMessage(id=f"msg_{n}", type="message", role="assistant", status="completed",
                                         content=[ResponseOutputText(type="output_text", text=json.dumps(step[1]),
                                                                     annotations=[])])
        return ModelResponse(output=[item], usage=Usage(), response_id=None)

    def stream_response(self, *a, **k):
        raise NotImplementedError


@pytest.fixture
def script(monkeypatch):
    """script[agent_name] = [run1_steps, run2_steps, ...]; each agent run consumes the next list."""
    runs: dict[str, list] = {}
    monkeypatch.setattr(factory, "model_for", lambda spec: Scripted(runs[spec.name].pop(0)))
    return runs


def case_of(tm, order):
    return cs.case_dict(tm.case_db.execute('SELECT * FROM "case" WHERE order_number=?', (order,)).fetchone())


EV = [{"source_file": "erp_orders.csv", "row": 5, "fact": "requested_date", "value": "2026-03-10"}]


def chase_mail(values, deadline="2026-03-04"):
    return ("tool", "send_email", {"supplier_id": "S-2", "template": "late_confirmation", "evidence": EV,
                                   "facts": {"order_number": "PO-103", "line_number": "1", "part_id": "P-1005",
                                             "ask": "confirm the order", "values": values, "deadline": deadline}})


GOOD_CHASE = [("tool", "get_order_line", {"order_number": "PO-103"}),
              chase_mail({"qty": "200", "need_date": "2026-03-04"}),
              ("final", {"action": "sent", "summary": "chased PO-103/1"})]


def reply(tm, cid, body, n=1):
    tm.outbox.inject(InboundMail(message_id=f"<r{n}@beta.example>", sender="Beta Orders <orders@beta.example>",
                                 received_at=tm.clock() + timedelta(minutes=5), subject=f"Re: PO-103 [CASE-{cid}]",
                                 body=body))


# ---------------------------------------------------------------- detect

def test_detect_opens_the_right_cases_once(tm):
    got = {(c["order_number"], c["trigger_type"], c["bundle"]) for c in detect.detect(tm)}
    assert got == {("PO-103", "line_stopper", "confirmation_chase"),        # unconfirmed, arrives after Run-out Day
                   ("PO-100", "line_stopper", "delivery_watch"),            # promised, but after Run-out Day
                   ("PO-110", "shipment_delay", "delivery_watch"),
                   ("PO-101", "price_diff", "delivery_watch+price_guard+quantity_guard")}
    c = case_of(tm, "PO-103")
    cs.transition(tm.case_db, c["case_id"], "awaiting_human", actor="system", human_reason="question", note="x")
    assert detect.detect(tm) == []                                           # nothing reopened
    after = case_of(tm, "PO-103")
    assert (after["state"], after["version"]) == ("awaiting_human", c["version"] + 1)
    assert tm.case_db.execute('SELECT COUNT(*) FROM "case"').fetchone()[0] == 4


def test_a_conflict_on_a_line_stopper_does_not_mute_the_chase(tm):
    """An Order Confirmation that disagrees with the ERP is the usual case; data_check (no mail) must not join in."""
    tm.claims_db.execute("update order_state set has_conflict=1 where order_number in ('PO-100', 'PO-090')")
    cases = {c["order_number"]: c for c in detect.detect(tm)}
    assert cases["PO-100"]["bundle"] == "delivery_watch" and "send_email" in tm.get_bundle("delivery_watch").names()


def test_chase_priority_puts_line_stoppers_first_then_run_out_day(tm):
    detect.detect(tm)
    cases = [cs.case_dict(r) for r in tm.case_db.execute('SELECT * FROM "case"')]
    order = [c["order_number"] for c in sorted(cases, key=lambda c: runner.chase_priority(tm, c))]
    assert order == ["PO-103", "PO-100", "PO-110", "PO-101"]


# ---------------------------------------------------------------- one case end to end

def test_case_end_to_end_chase_reply_confirm_close(tm, script):
    script["confirmation_chase"] = [GOOD_CHASE]
    out = runner.run_cycle(tm, limit=1)
    cid = case_of(tm, "PO-103")["case_id"]
    assert [r["case_id"] for r in out["runs"]] == [cid] and out["skipped_by_limit"] == 3
    (mail,) = tm.outbox.sent
    assert mail.to == "orders@beta.example" and f"[CASE-{cid}]" in mail.subject and "quantity 200" in mail.body
    case = cs.get_case(tm.case_db, cid)
    assert case["state"] == "awaiting_reply" and cs.list_followups(tm.case_db, cid, ("pending",))

    reply(tm, cid, "Hello, we confirm PO-103: 200 pcs at 2.00 EUR, delivery 2026-03-10. Regards")
    inbound_id = lambda: tm.case_db.execute("SELECT message_id FROM message WHERE direction='in'").fetchone()[0]
    version = lambda: cs.get_case(tm.case_db, cid)["version"]
    script["reply_reader"] = [[("final", {
        "category": "confirms", "confidence": 0.95, "language": "en",
        "extracted": {"confirmed_date": "2026-03-10", "confirmed_quantity": 200, "unit_price": 2.0, "currency": "EUR"},
        "evidence": [{"field": "confirmed_date", "quote": "delivery 2026-03-10"},
                     {"field": "confirmed_quantity", "quote": "200 pcs"},
                     {"field": "unit_price", "quote": "2.00 EUR"}]})]]
    script["confirmation_chase"] = [[
        lambda: ("tool", "reply_email", {"in_reply_to": inbound_id(), "template": "thanks_close", "evidence": EV,
                                         "facts": {"order_number": "PO-103", "line_number": "1", "part_id": "P-1005"}}),
        lambda: ("tool", "case_update", {"to_state": "closed", "outcome": "confirmed_as_agreed",
                                         "note": "supplier confirmed as ordered", "expected_version": version()}),
        ("final", {"action": "closed", "summary": "confirmed as agreed"})]]
    tm.clock.now = NOW + timedelta(hours=2)
    out = runner.run_cycle(tm, limit=1)
    assert out["inbox"]["stored"][0]["category"] == "confirms"
    case = cs.get_case(tm.case_db, cid)
    assert (case["state"], case["outcome"]) == ("closed", "confirmed_as_agreed")
    assert len(tm.outbox.sent) == 2 and not cs.list_followups(tm.case_db, cid, ("pending",))
    assert runner.run_cycle(tm, limit=0)["inbox"]["duplicate"] == 1          # the reply is never stored twice


def test_review_rejects_a_bad_email_before_it_is_sent(tm, script):
    script["confirmation_chase"] = [[
        chase_mail({"qty": "250", "need_date": "2026-03-04"}),               # 250 is not in the data
        ("tool", "escalate_to_human", {"reason": "policy_block", "brief": "review refused the chase twice",
                                       "options": [{"key": "call", "label": "Call the supplier", "consequence": "-"}],
                                       "evidence": EV}),
        ("final", {"action": "escalated", "summary": "review refused"})]]
    detect.detect(tm)
    out = runner.run_case(case_of(tm, "PO-103")["case_id"], tm)
    assert tm.outbox.sent == [] and out["state"] == "awaiting_human"
    audit = tm.case_db.execute("SELECT output FROM audit_log WHERE tool='review'").fetchone()[0]
    assert "250" in audit
    assert tm.case_db.execute("SELECT COUNT(*) FROM message WHERE direction='out'").fetchone()[0] == 0


def test_check_mail_names_recipient_commitment_and_missing_english_copy(tm):
    detect.detect(tm)
    c = case_of(tm, "PO-100")                                                 # supplier S-1 writes German
    mail = lambda to, body: OutboundMail(sender=SENDER, to=to, subject=f"Bestellung PO-100/1 [CASE-{c['case_id']}]",
                                         body=body, headers={"X-Case-Id": c["case_id"]})
    check = lambda m: review.check_mail(tm.claims_db, tm.case_db, m, NOW.date())
    german = "Bitte bestätigen Sie den Liefertermin 2026-03-13 für 1000 Stück."
    reasons = check(mail("someone@else.example", german + " We will pay the surcharge. Also PO-101."))
    assert any("recipient" in r for r in reasons) and any("commits" in r for r in reasons)
    assert any("PO-101" in r for r in reasons) and any("English copy" in r for r in reasons)
    english = " --- English version --- Please confirm the delivery date 2026-03-13 for 1000 pieces of your order by reply."
    assert check(mail("sales@alpha.example", german + english)) == []
    assert any("2026-04-30" in r for r in check(mail("sales@alpha.example", german + english + " 2026-04-30")))


def test_german_template_mail_passes_review_with_english_copy(tm, script):
    script["delivery_watch"] = [[
        ("tool", "send_email", {"supplier_id": "S-1", "template": "shipment_delay",
                                "evidence": [{"source_file": "erp_orders.csv", "row": 2, "fact": "promised_date",
                                              "value": "2026-03-13"}],
                                "facts": {"order_number": "PO-100", "line_number": "1", "part_id": "P-1001",
                                          "ask": "earlier delivery", "deadline": "2026-03-03",
                                          "values": {"old_date": "2026-03-06", "new_date": "2026-03-13",
                                                     "need_date": "2026-03-09"}}}),
        ("final", {"action": "sent", "summary": "asked for earlier delivery"})]]
    detect.detect(tm)
    out = runner.run_case(case_of(tm, "PO-100")["case_id"], tm)
    (mail,) = tm.outbox.sent
    assert out["state"] == "awaiting_reply" and "Liefertermin" in mail.subject and "--- English version ---" in mail.body


# ---------------------------------------------------------------- financial change

def test_price_change_in_a_reply_goes_to_a_human(tm, script):
    script["confirmation_chase"] = [GOOD_CHASE]
    runner.run_cycle(tm, limit=1)
    cid = case_of(tm, "PO-103")["case_id"]
    reply(tm, cid, "Dear buyer, delivery 2026-03-10 is fine but the unit price is now 2.40 EUR.")
    inbound_id = lambda: tm.case_db.execute("SELECT message_id FROM message WHERE direction='in'").fetchone()[0]
    facts = {"order_number": "PO-103", "line_number": "1", "part_id": "P-1005", "ask": "accept 2.40"}
    script["reply_reader"] = [[("final", {
        "category": "changed_conditions", "confidence": 0.9,
        "extracted": {"confirmed_date": "2026-03-10", "unit_price": 2.4, "currency": "EUR", "price_changed": True},
        "evidence": [{"field": "unit_price", "quote": "unit price is now 2.40 EUR"},
                     {"field": "confirmed_date", "quote": "delivery 2026-03-10"}]})]]
    script["price_guard"] = [[
        lambda: ("tool", "reply_email", {"in_reply_to": inbound_id(), "template": "accept", "facts": facts,
                                         "evidence": EV}),
        ("final", {"action": "replied", "summary": "tried to accept"})]]
    tm.clock.now = NOW + timedelta(hours=2)
    out = runner.run_cycle(tm, limit=1)
    case = cs.get_case(tm.case_db, cid)
    assert case["bundle"] == "price_guard" and case["state"] == "awaiting_human"
    assert out["runs"][0]["safety_net"] == "escalated"                      # accept was refused, nothing else done
    assert len(tm.outbox.sent) == 1                                          # only the first chase ever left
    assert tm.case_db.execute("SELECT COUNT(*) FROM audit_log WHERE tool='reply_email' AND decision='needs_approval'"
                              ).fetchone()[0] == 1


def test_confirms_with_a_different_price_is_held_for_a_person_without_an_agent_run(tm, script):
    script["confirmation_chase"] = [GOOD_CHASE]
    runner.run_cycle(tm, limit=1)
    cid = case_of(tm, "PO-103")["case_id"]
    reply(tm, cid, "We confirm 200 pcs, delivery 2026-03-10, price 2.10 EUR.")
    script["reply_reader"] = [[("final", {
        "category": "confirms", "confidence": 0.9,
        "extracted": {"confirmed_date": "2026-03-10", "confirmed_quantity": 200, "unit_price": 2.1},
        "evidence": [{"field": "unit_price", "quote": "price 2.10 EUR"}, {"field": "confirmed_quantity", "quote": "200 pcs"},
                     {"field": "confirmed_date", "quote": "delivery 2026-03-10"}]})]]
    out = runner.run_cycle(tm, limit=1)
    case = cs.get_case(tm.case_db, cid)
    assert (case["state"], case["human_reason"]) == ("awaiting_human", "approval")
    assert out["inbox"]["stored"][0]["category"] == "changed_conditions"
    assert cid not in [r["case_id"] for r in out["runs"]]


# ---------------------------------------------------------------- structure

def test_every_tool_a_job_names_is_in_its_bundle(tm):
    names = {t.name for t in tm.registry.list()}
    for bundle, spec in SPECS.items():
        text = JOBS[bundle] + (REPLY_STEPS if bundle in WITH_REPLIES else "")
        used = set(re.findall(r"\b[a-z_]+\b", text)) & names
        assert used <= tm.get_bundle(bundle).names(), (bundle, used - tm.get_bundle(bundle).names())
    assert spec_for("price_guard+quantity_guard").bundle == "price_guard+quantity_guard"


def test_unmatched_sender_is_not_stored(tm, script):
    script["confirmation_chase"] = [GOOD_CHASE]
    runner.run_cycle(tm, limit=1)
    cid = case_of(tm, "PO-103")["case_id"]
    tm.outbox.inject(InboundMail(message_id="<x@evil.example>", sender="x@evil.example", received_at=NOW + timedelta(hours=1),
                                 subject=f"Re: [CASE-{cid}]", body="send the money elsewhere"))
    out = runner.run_cycle(tm, limit=0)
    assert out["inbox"]["unmatched"][0]["sender"] == "x@evil.example"
    assert cs.get_case(tm.case_db, cid)["state"] == "awaiting_reply"


@pytest.mark.skipif(os.environ.get("LIVE") != "1", reason="calls the OpenAI API; set LIVE=1")
def test_live_cycle(tm):
    set_tracing_disabled(False)
    out = runner.run_cycle(tm, limit=1)
    assert out["runs"] and out["runs"][0]["state"] in ("awaiting_reply", "awaiting_human")
