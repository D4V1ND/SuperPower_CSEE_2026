"""One case end to end, in-process: Line Stopper -> confirmation_chase -> price_guard -> awaiting_human."""
import asyncio
import re

import pytest

from toolkit import casestore as cs
from toolkit.demo import make_demo_manager, run_scenario
from toolkit.session_log import SessionLog
from toolkit.tools.actions import ACCEPT_LANG

BUNDLE_OUTSIDE = {"send_rfq", "draft_email", "get_receipts"}


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    path = tmp_path_factory.mktemp("logs") / "sessions.jsonl"
    log = SessionLog(path)
    tm, transport = make_demo_manager()
    res = asyncio.run(run_scenario(tm, log))
    return tm, transport, log, res


def test_only_bundle_tools_visible(run):
    tm, _, _, res = run
    chase = res["chase"]["visible"]
    assert set(chase) == tm.get_bundle("confirmation_chase").names()
    assert not (set(chase) & {"send_rfq", "draft_email"})
    pg = res["price_guard"]["visible"]
    assert set(pg) == tm.get_bundle("price_guard").names()
    assert "send_rfq" not in pg and "draft_email" in pg


def test_call_outside_bundle_rejected(run):
    r = run[3]["chase"]["outside_bundle"]
    assert r["ok"] is False and r["gate"] == "bundle_membership"


def test_duplicate_send_is_deduplicated(run):
    _, transport, _, res = run
    assert res["chase"]["send"]["ok"] and not res["chase"]["send"].get("deduplicated")
    assert res["chase"]["send_again"]["deduplicated"] is True
    assert len(transport.sent) == 2          # one chase (not two) and one price restatement


def test_price_change_switches_bundle_and_never_accepts(run):
    tm, transport, _, res = run
    assert res["next_bundle"] == "price_guard"
    assert res["classification"]["category"] == "changed_conditions"
    assert res["price_guard"]["accept"]["ok"] is False
    for m in transport.sent:
        assert not ACCEPT_LANG.search(m.body), m.body
    assert all(m.to.endswith("@s1.example") or "@" in m.to for m in transport.sent)


def test_escalation_ends_in_awaiting_human(run):
    res = run[3]
    assert res["price_guard"]["escalate"]["ok"], res["price_guard"]["escalate"]
    assert res["case"]["state"] == "awaiting_human"


def test_session_log_lines(run):
    _, _, log, _ = run
    lines = log.read()
    calls = [e for e in lines if e["kind"] == "tool_call"]
    assert {e["agent_id"] for e in calls} == {"agent-1", "agent-2"}
    for e in calls:
        assert {"ts", "agent_id", "case_id", "bundle", "tool", "args", "result_summary", "status"} <= set(e)
        assert len(e["result_summary"]) <= 120
    st = [(e["tool"], e["status"]) for e in calls]
    assert ("get_order_line", "ok") in st
    assert ("check_price", "ok") in st and ("reply_email", "approval_required") in st
    assert ("send_email", "ok") in st and ("send_email", "deduplicated") in st
    assert ("send_rfq", "not_in_bundle") in st
    assert ("escalate_to_human", "ok") in st
    assert any(e["kind"] == "agent_message" for e in lines)
    assert any(e["kind"] == "bundle_switch" for e in lines)
    order = [e["tool"] for e in calls]
    assert order.index("get_order_line") < order.index("send_email") < order.index("escalate_to_human")
    assert all(e["bundle"] == "confirmation_chase" for e in calls if e["agent_id"] == "agent-1")
    assert all(e["bundle"] == "price_guard" for e in calls if e["agent_id"] == "agent-2")


def test_log_helpers():
    from toolkit.session_log import status_of, summarize
    assert status_of({"ok": False, "error": "needs_approval"}) == "approval_required"
    assert status_of({"ok": False, "error": "not_allowed", "gate": "side_effect"}) == "policy_blocked"
    assert len(summarize({"ok": True, "result": {"x": "y" * 500}})) == 120
