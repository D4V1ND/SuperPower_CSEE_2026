from __future__ import annotations

import os
from datetime import date, datetime, timezone

import pytest

from agent_factory import config, detect, factory, review, runner
from agent_factory.specs import CHASER, Brief, EmailDraft, ReplyVerdict, ReviewDecision
from data_factory.models import (
    CaseState,
    ChaseCase,
    Confirmation,
    OrderLine,
    ParsedReply,
    Person,
    Shipment,
    StockCover,
    Supplier,
)
from data_factory.store import Store
from tools.context import ToolContext

TODAY = date(2026, 12, 11)  # a Friday
SUPPLIER = Supplier(supplier_id="SUP-0010", name="Hwaseong Electronics", country="KR", language="ko",
                    contact_name="Seo-yeon Kim", contact_email="sy.kim@hwaseong.example")


class FakeMailer:
    def __init__(self):
        self.sent: list[dict] = []
        self.inbox: list[dict] = []

    def send(self, to, subject, body, in_reply_to=None):
        self.sent.append({"to": to, "subject": subject, "body": body, "in_reply_to": in_reply_to})
        return f"<m{len(self.sent)}@acme>"

    def fetch(self, since_iso=None):
        out, self.inbox = self.inbox, []
        return out


def line(**kw) -> OrderLine:
    base = dict(po_number="4500318945", po_line=1, supplier_id="SUP-0010", material_id="CMP-ECP-001",
                quantity=17000, unit_price=9.8, currency="USD", order_date=date(2026, 10, 1),
                requested_date=date(2026, 12, 20), promised_date=date(2027, 1, 8), status="open",
                buyer="Felix Brunner", source_doc="acme/erp/purchase_orders.csv")
    return OrderLine(**{**base, **kw})


@pytest.fixture
def ctx() -> ToolContext:
    store = Store(":memory:")
    store.upsert([SUPPLIER, line(),
                  StockCover(material_id="CMP-ECP-001", book_qty=13200, usable_qty=13200, daily_need=1250,
                             days_of_cover=10.5, source_doc="acme/erp/stock_snapshot.csv"),
                  Person(name="Felix Brunner", role="Senior Buyer", email="felix@acme.example"),
                  Person(name="Mei Lin", role="Buyer", email="mei@acme.example")])
    return ToolContext(store=store, data_root=__import__("pathlib").Path("."), mailer=FakeMailer(), today=TODAY)


def good_draft(ctx: ToolContext, case: ChaseCase) -> EmailDraft:
    reply_by = config.reply_by(ctx.today, 10.5)
    body = (f"김서연님, PO 4500318945 라인 1 (CMP-ECP-001, 17000개) 납기를 {reply_by}까지 확인해 주십시오.\n"
            f"--- English version ---\nDear Seo-yeon Kim, for PO 4500318945 line 1 (CMP-ECP-001, quantity 17000), "
            f"requested 2026-12-20 and promised 2027-01-08, please confirm a firm delivery date by {reply_by}.\n"
            "Acme Procurement")
    return EmailDraft(to=SUPPLIER.contact_email, subject="PO 4500318945-1 delivery date", body=body, language="ko")


def fake_run_spec(responses: dict):
    calls = []

    def run(spec, ctx, context, input):
        calls.append(spec.name)
        r = responses[spec.name]
        return r(ctx, ctx.store.get_case(context["case_id"])) if callable(r) else r
    run.calls = calls
    return run


def no_model(*a, **k):
    raise AssertionError("deterministic check should reject before any model call")


# detect ---------------------------------------------------------------------

def test_detect_reasons_priority_and_owner(ctx):
    ctx.store.upsert([line(po_number="4500318950", material_id="CMP-X", promised_date=date(2026, 12, 20)),
                      Shipment(shipment_id="S1", po_numbers=["4500318950"], mode="sea", status="in_transit",
                               supplier_id="SUP-0010", source_doc="s.csv")])
    cases = {c.case_id: c for c in detect.detect_cases(ctx.store, TODAY)}
    assert set(cases) == {"4500318945-1-missing_confirmation", "4500318945-1-date_slip",
                          "4500318945-1-no_shipment", "4500318950-1-missing_confirmation"}
    slip = cases["4500318945-1-date_slip"]
    assert slip.owner_email == "felix@acme.example"
    assert {e.field for e in slip.evidence} >= {"requested_date", "promised_date", "days_of_cover"}
    assert slip.priority > cases["4500318950-1-missing_confirmation"].priority  # low cover beats no cover record


def test_detect_confirmation_mismatch_and_past_due(ctx):
    ctx.store.upsert([line(promised_date=date(2026, 12, 1), requested_date=date(2026, 12, 1)),
                      Confirmation(po_number="4500318945", po_line=1, confirmed_date=date(2026, 12, 1),
                                   confirmed_qty=16000, confirmed_price=10.2, source_doc="oa.pdf")])
    reasons = {c.reason.value for c in detect.detect_cases(ctx.store, TODAY)}
    assert reasons == {"doc_mismatch", "past_due", "no_shipment"}


def test_detect_refresh_keeps_state_and_attempts(ctx):
    detect.detect_cases(ctx.store, TODAY)
    case = ctx.store.get_case("4500318945-1-date_slip")
    ctx.store.save_case(case.model_copy(update={"state": CaseState.contacted, "attempts": 3}))
    detect.detect_cases(ctx.store, TODAY)
    again = ctx.store.get_case("4500318945-1-date_slip")
    assert (again.state, again.attempts) == (CaseState.contacted, 3)


def test_owner_email_matches_erp_login():
    assert detect._owner_email("MLIN", [Person(name="Mei Lin", role="Buyer", email="mei@x")]) == "mei@x"


# review ---------------------------------------------------------------------

@pytest.fixture
def case(ctx):
    detect.detect_cases(ctx.store, TODAY)
    return ctx.store.get_case("4500318945-1-date_slip")


@pytest.mark.parametrize("change, reason", [
    (lambda d: d.model_copy(update={"to": "someone@else.example"}), "recipient"),
    (lambda d: d.model_copy(update={"body": d.body + "\nSee also PO 4500319999."}), "PO numbers not on this case"),
    (lambda d: d.model_copy(update={"body": d.body + "\nShip by 15.01.2027."}), "dates not backed"),
    (lambda d: d.model_copy(update={"body": d.body + "\nWe expect 18,000 pcs."}), "quantities or prices"),
    (lambda d: d.model_copy(update={"body": d.body + "\nWe agree to the new price."}), "commits Acme"),
    (lambda d: d.model_copy(update={"body": d.body.split("--- English")[0]}), "English copy"),
])
def test_review_draft_rejects_without_model_call(ctx, case, monkeypatch, change, reason):
    monkeypatch.setattr(factory, "run_spec", no_model)
    decision = review.review_draft(ctx, case, change(good_draft(ctx, case)))
    assert not decision.approved
    assert any(reason in r for r in decision.reasons), decision.reasons


def test_review_draft_rejects_at_attempt_limit(ctx, case, monkeypatch):
    monkeypatch.setattr(factory, "run_spec", no_model)
    case = case.model_copy(update={"attempts": config.MAX_ATTEMPTS})
    assert "attempt limit" in review.review_draft(ctx, case, good_draft(ctx, case)).reasons[0]


def test_review_draft_good_draft_goes_to_reviewer(ctx, case, monkeypatch):
    run = fake_run_spec({"reviewer": ReviewDecision(approved=True)})
    monkeypatch.setattr(factory, "run_spec", run)
    assert review.check_draft(ctx, case, good_draft(ctx, case)) == []
    assert review.review_draft(ctx, case, good_draft(ctx, case)).approved
    assert run.calls == ["reviewer"]


def test_review_reply_rejects_late_resolved_and_bad_qty(ctx, case):
    late = ReplyVerdict(parsed=ParsedReply(date="2027-01-08"), outcome="resolved", rationale="")
    assert not review.review_reply(ctx, case, late).approved
    too_many = ReplyVerdict(parsed=ParsedReply(date="2026-12-18", qty=20000), outcome="resolved", rationale="")
    assert not review.review_reply(ctx, case, too_many).approved
    ok = ReplyVerdict(parsed=ParsedReply(date="2026-12-18", qty=17000, price=9.8), outcome="resolved", rationale="")
    assert review.review_reply(ctx, case, ok).approved


# factory --------------------------------------------------------------------

def test_tool_cap_blocks_after_limit():
    trace = factory.RunTrace(max_calls_per_tool=2)
    assert [trace.admit("get_case") for _ in range(3)] == [True, True, False]
    assert trace.admit("get_supplier")


def test_build_renders_context_and_tools():
    agent = factory.build(CHASER, {"case": "CASE-JSON", "today": "2026-12-11"})
    assert "CASE-JSON" in agent.instructions and "(none)" in agent.instructions
    assert [t.name for t in agent.tools] == CHASER.tools


# lifecycle ------------------------------------------------------------------

def only(ctx, case_id):
    """Keep one case so a cycle chases exactly it."""
    for c in ctx.store.cases():
        if c.case_id != case_id:
            ctx.store.save_case(c.model_copy(update={"state": CaseState.resolved}))


def test_lifecycle_send_follow_up_then_resolve(ctx, monkeypatch):
    run = fake_run_spec({"chaser": good_draft, "reviewer": ReviewDecision(approved=True)})
    monkeypatch.setattr(factory, "run_spec", run)
    detect.detect_cases(ctx.store, TODAY)
    only(ctx, "4500318945-1-date_slip")

    out = runner.run_cycle(lambda: ctx)
    case = ctx.store.get_case("4500318945-1-date_slip")
    assert out["counts"] == {"sent": 1}
    assert (case.state, case.attempts) == (CaseState.contacted, 1)
    assert ctx.mailer.sent[0]["to"] == SUPPLIER.contact_email
    assert case.next_action_at.date() == date(2026, 12, 15)  # 2 business days over the weekend
    assert runner.run_cycle(lambda: ctx)["counts"] == {}  # not due yet

    ctx.today = date(2026, 12, 15)
    out = runner.run_cycle(lambda: ctx)
    case = ctx.store.get_case("4500318945-1-date_slip")
    assert out["counts"] == {"sent": 1}
    assert (case.state, case.attempts) == (CaseState.contacted, 2)
    assert ctx.mailer.sent[1]["in_reply_to"] == "<m1@acme>"

    run_reply = fake_run_spec({"reply_reader": ReplyVerdict(
        parsed=ParsedReply(date="2026-12-18", qty=17000), outcome="resolved", rationale="firm date given")})
    monkeypatch.setattr(factory, "run_spec", run_reply)
    ctx.mailer.inbox.append({"message_id": "<r1@sup>", "sender": SUPPLIER.contact_email, "to": "buyer@acme",
                             "subject": "Re: PO 4500318945-1", "body": "2026-12-18 납품 확정합니다.",
                             "in_reply_to": "<m2@acme>", "sent_at": "2026-12-15T10:00:00+00:00"})
    out = runner.run_cycle(lambda: ctx)
    case = ctx.store.get_case("4500318945-1-date_slip")
    assert case.state == CaseState.resolved
    assert any(e.source_doc == "email:<r1@sup>" and e.value == "2026-12-18" for e in case.evidence)
    assert ctx.store.messages("4500318945-1-date_slip")[-1].parsed.date == "2026-12-18"


def test_two_rejections_escalate(ctx, monkeypatch):
    bad = lambda c, case: good_draft(c, case).model_copy(update={"to": "wrong@x.example"})
    run = fake_run_spec({"chaser": bad, "escalator": Brief(subject="Escalation", body="brief")})
    monkeypatch.setattr(factory, "run_spec", run)
    detect.detect_cases(ctx.store, TODAY)
    only(ctx, "4500318945-1-date_slip")
    out = runner.run_cycle(lambda: ctx)
    assert out["counts"] == {"escalated": 1}
    assert run.calls == ["chaser", "chaser", "escalator"]
    assert ctx.store.get_case("4500318945-1-date_slip").state == CaseState.escalated
    assert ctx.mailer.sent[-1]["to"] == "felix@acme.example"


def test_attempt_limit_escalates(ctx, monkeypatch):
    monkeypatch.setattr(factory, "run_spec", fake_run_spec({"escalator": Brief(subject="Escalation", body="brief")}))
    detect.detect_cases(ctx.store, TODAY)
    case = ctx.store.get_case("4500318945-1-date_slip")
    ctx.store.save_case(case.model_copy(update={"state": CaseState.follow_up, "attempts": config.MAX_ATTEMPTS}))
    assert runner.run_case(lambda: ctx, case.case_id)["action"] == "escalated"
    assert ctx.store.get_case(case.case_id).state == CaseState.escalated


def test_shortage_reply_escalates(ctx, monkeypatch):
    run = fake_run_spec({"escalator": Brief(subject="Escalation", body="brief"),
                         "reply_reader": ReplyVerdict(parsed=ParsedReply(reason="no capacity"), outcome="shortage",
                                                      rationale="cannot deliver")})
    monkeypatch.setattr(factory, "run_spec", run)
    detect.detect_cases(ctx.store, TODAY)
    only(ctx, "4500318945-1-no_shipment")
    other = ctx.store.get_case("4500318945-1-no_shipment")
    ctx.store.save_case(other.model_copy(update={"state": CaseState.contacted, "attempts": 1,
                                                 "next_action_at": datetime(2026, 12, 20, tzinfo=timezone.utc)}))
    ctx.mailer.inbox.append({"message_id": "<r2@sup>", "sender": SUPPLIER.contact_email, "to": "buyer@acme",
                             "subject": "PO 4500318945", "body": "No capacity.", "in_reply_to": None})
    out = runner.run_cycle(lambda: ctx, limit=0)
    case = ctx.store.get_case("4500318945-1-no_shipment")
    assert out["counts"] == {"escalated": 1}
    assert case.state == CaseState.escalated
    assert any(e.field == "reply_reason" and e.value == "no capacity" for e in case.evidence)


# live -----------------------------------------------------------------------

@pytest.mark.skipif(not os.environ.get("LIVE"), reason="set LIVE=1 to call the OpenAI API")
def test_live_chaser_draft_passes_deterministic_review(ctx, case):
    draft = factory.run_spec(CHASER, ctx, runner.case_context(ctx, case), "Draft the email for this case.")
    print("\n--- LIVE CHASER DRAFT ---\nTo:", draft.to, "\nSubject:", draft.subject, "\n" + draft.body)
    assert draft.to == SUPPLIER.contact_email
    assert review.check_draft(ctx, case, draft) == []
    assert ctx.store.events(case.case_id)[0]["kind"] == "agent_run"


def test_manual_mode_holds_draft_until_approved(ctx, monkeypatch):
    monkeypatch.setattr(factory, "run_spec", fake_run_spec({"chaser": good_draft, "reviewer": ReviewDecision(approved=True)}))
    monkeypatch.setattr(config, "AUTO_SEND", False)
    detect.detect_cases(ctx.store, TODAY)
    only(ctx, "4500318945-1-date_slip")

    assert runner.run_cycle(lambda: ctx)["counts"] == {"draft_pending": 1}
    case = ctx.store.get_case("4500318945-1-date_slip")
    assert case.state == CaseState.review and not ctx.mailer.sent
    assert runner.run_cycle(lambda: ctx)["counts"] == {}  # a held draft is not redrafted

    draft = next(e for e in ctx.store.events(case.case_id) if e["kind"] == "draft_pending")
    runner.send_draft(ctx, case, draft["to"], draft["subject"], draft["body"], draft["language"])
    case = ctx.store.get_case(case.case_id)
    assert (case.state, case.attempts, len(ctx.mailer.sent)) == (CaseState.contacted, 1, 1)
