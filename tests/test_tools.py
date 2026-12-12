import json
from datetime import date, datetime, timezone

import pytest

from data_factory.models import CaseReason, CaseState, ChaseCase, OrderLine, Person, Supplier
from data_factory.store import Store
from tools import impl
from tools.context import ToolContext
from tools.email_io import LocalMailer
from tools.registry import REGISTRY, tools_for

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
SUPPLIER_EMAIL = "sales@hwaseong.example"
CASE_ID = "4500318774-1-missing_confirmation"


@pytest.fixture
def ctx(tmp_path):
    store = Store(":memory:")
    store.upsert([
        Supplier(supplier_id="SUP-0010", name="Hwaseong", country="KR", language="ko",
                 contact_name="Kim", contact_email=SUPPLIER_EMAIL),
        OrderLine(po_number="4500318774", po_line=1, supplier_id="SUP-0010", material_id="CMP-1",
                  quantity=100, status="open", buyer="Anna Buyer", source_doc="erp/po.csv"),
        Person(name="Anna Buyer", role="Buyer", email="anna@acme.example"),
        Person(name="Dr. Maren Vogt", role="Head of Procurement", email="maren@acme.example"),
    ])
    store.save_case(ChaseCase(case_id=CASE_ID, po_number="4500318774", po_line=1, supplier_id="SUP-0010",
                              material_id="CMP-1", reason=CaseReason.missing_confirmation, priority=5,
                              state=CaseState.review, created_at=NOW, updated_at=NOW))
    return ToolContext(store=store, data_root=tmp_path, mailer=LocalMailer(tmp_path), today=date(2026, 12, 12))


def drop_inbox(tmp_path, name, **mail):
    (tmp_path / "inbox").mkdir(exist_ok=True)
    (tmp_path / "inbox" / f"{name}.json").write_text(json.dumps(mail))


def test_send_email_requires_approval_then_sends(ctx, tmp_path):
    args = (CASE_ID, SUPPLIER_EMAIL, "PO 4500318774", "Please confirm.")
    refused = impl.send_email(ctx, *args)
    assert not refused["ok"] and "not approved" in refused["error"]
    assert not (tmp_path / "outbox").exists()

    ctx.approved_drafts.add(impl.draft_hash(*args[1:]))
    sent = impl.send_email(ctx, *args, language="en")
    assert sent["ok"], sent
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 1
    assert ctx.store.messages(CASE_ID)[0].thread_ref == sent["data"]["message_id"]
    assert not impl.send_email(ctx, *args)["ok"], "approval is single-use"


def test_send_email_rejects_unknown_recipient(ctx):
    args = (CASE_ID, "evil@example.com", "s", "b")
    ctx.approved_drafts.add(impl.draft_hash(*args[1:]))
    assert "neither" in impl.send_email(ctx, *args)["error"]


def test_follow_up_threads_and_reply_matches_by_thread_ref(ctx, tmp_path):
    first = ("PO 4500318774", "Please confirm.")
    ctx.approved_drafts.add(impl.draft_hash(SUPPLIER_EMAIL, *first))
    mid = impl.send_email(ctx, CASE_ID, SUPPLIER_EMAIL, *first)["data"]["message_id"]

    follow = ("Re: PO", "Reminder.")
    ctx.approved_drafts.add(impl.draft_hash(SUPPLIER_EMAIL, *follow))
    impl.send_email(ctx, CASE_ID, SUPPLIER_EMAIL, *follow)
    outbox = [json.loads(p.read_text()) for p in (tmp_path / "outbox").glob("*.json")]
    assert any(m["in_reply_to"] == mid for m in outbox)

    drop_inbox(tmp_path, "r1", message_id="<r1@sup>", sender="someone@else.example", to="buyer@acme.local",
               subject="Re: your order", body="Delivery 2027-01-10.", in_reply_to=mid,
               sent_at="2026-12-13T08:00:00+00:00")
    got = impl.read_inbox(ctx)
    assert got["ok"] and [m["case_id"] for m in got["data"]] == [CASE_ID]
    assert impl.read_inbox(ctx)["data"] == [], "second read is idempotent"


def test_reply_matches_by_po_and_sender(ctx, tmp_path):
    drop_inbox(tmp_path, "r2", message_id="<r2@sup>", sender=f"Kim <{SUPPLIER_EMAIL}>", subject="AB 4500318774",
               body="confirmed", sent_at="2026-12-13T08:00:00+00:00")
    drop_inbox(tmp_path, "r3", message_id="<r3@x>", sender="stranger@x.example", subject="AB 4500318774",
               body="?", sent_at="2026-12-13T08:00:00+00:00")
    by_id = {m["message_id"]: m["case_id"] for m in impl.read_inbox(ctx)["data"]}
    assert by_id == {"<r2@sup>": CASE_ID, "<r3@x>": None}


def test_update_case_rejects_illegal_transition(ctx):
    bad = impl.update_case(ctx, CASE_ID, "resolved")
    assert not bad["ok"] and "illegal transition" in bad["error"]
    assert not impl.update_case(ctx, CASE_ID, "contacted", {"state": "open"})["ok"]

    ok = impl.update_case(ctx, CASE_ID, "contacted", {"attempts": 1, "next_action_at": "2026-12-15T09:00:00Z"},
                          [{"source_doc": "email:<x>", "field": "date", "value": "2027-01-10"}])
    assert ok["ok"], ok
    case = ctx.store.get_case(CASE_ID)
    assert case.state == CaseState.contacted and case.attempts == 1 and len(case.evidence) == 1


def test_escalate_owner_fallback(ctx, tmp_path):
    res = impl.escalate(ctx, CASE_ID, "Escalation", "Brief")
    assert res["ok"] and res["data"]["owner_email"] == "anna@acme.example"
    assert ctx.store.get_case(CASE_ID).state == CaseState.escalated

    case = ctx.store.get_case(CASE_ID).model_copy(update={"owner_email": None, "state": CaseState.open})
    ctx.store.save_case(case)
    ctx.store.upsert([OrderLine(po_number="4500318774", po_line=1, supplier_id="SUP-0010", material_id="CMP-1",
                                quantity=100, status="open", buyer="Nobody Known", source_doc="erp/po.csv")])
    assert impl.escalate(ctx, CASE_ID, "E", "B")["data"]["owner_email"] == "maren@acme.example"


def test_find_documents_by_po_and_delivery_note(ctx, tmp_path):
    (tmp_path / "erp").mkdir()
    (tmp_path / "erp" / "goods_receipts.csv").write_text(
        "gr_number,po_number,po_line,delivery_note\n1,4500318774,1,DN-1\n2,4500000000,1,DN-2\n")
    for f in ["OA1_4500318774.pdf", "20261016_DN-1.jpg", "20261016_DN-2.jpg"]:
        (tmp_path / f).write_text("x")
    files = impl.find_documents(ctx, "4500318774")["data"]["files"]
    assert files == ["20261016_DN-1.jpg", "OA1_4500318774.pdf"]


def test_registry_schemas():
    assert set(REGISTRY) == {"get_case", "get_order_line", "get_stock_cover", "get_supplier", "find_documents",
                             "send_email", "read_inbox", "update_case", "escalate"}
    assert tools_for(["get_case"])[0].params_json_schema["required"] == ["case_id"]
