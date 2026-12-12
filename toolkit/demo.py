"""End-to-end demo, scripted agent, no network, no real mail.

    python -m toolkit.demo [--transport inproc|mcp] [--log logs/sessions.jsonl]

Scenario: a Line Stopper (PO-100/1) with no Order Confirmation.
 1. confirmation_chase: read tools, chase email to the known supplier (dry-run), duplicate send is deduplicated.
 2. The supplier replies with a higher price (injected). The reply is classified changed_conditions + price_changed.
 3. ToolManager.switch -> price_guard. The agent may restate the agreed terms but not accept; accept is refused
    and the case is escalated to a human (awaiting_human).
Neither agent is an LLM: they are scripts, so the run is deterministic. A real agent plugs in the same Session.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from toolkit import casestore as cs                                      # noqa: E402
from toolkit.config import load_config                                    # noqa: E402
from toolkit.manager import build_manager                                 # noqa: E402
from toolkit.runner import Session, run_agent                             # noqa: E402
from toolkit.session_log import SessionLog                                # noqa: E402
from toolkit.transport import DryRunTransport, InboundMail                # noqa: E402

SENDER = "procurement@acme.example"


def make_demo_manager(claims_db=None, now=None):
    """(ToolManager, transport) over the synthetic fixture database and an in-memory case store."""
    from tests.toolkit.fixtures import NOW, build_fixture_db
    cfg = load_config()
    cfg["mail"]["sender"] = SENDER  # synthetic data: never the real sender from the environment or .env
    cfg["registered_senders"] = [SENDER]
    transport = DryRunTransport()
    tm = build_manager(claims_db or build_fixture_db(), cs.connect(), transport, cfg, clock=lambda: now or NOW)
    return tm, transport


def open_demo_case(tm) -> dict:
    return cs.case_open(
        tm.case_db, trigger_type="line_stopper", supplier_id="S-1", bundle=tm.bundle_for_trigger("line_stopper"),
        order_number="PO-100", line_number="1", part_id="P-1001", need_date="2026-03-09",
        original_terms={"unit_price": 10.0, "currency": "EUR", "quantity": 1000}, now=tm.clock())


EVIDENCE = [{"source_file": "order_state", "row": 2, "fact": "promised_date", "value": "2026-03-13"}]
FACTS = {"order_number": "PO-100", "line_number": "1", "part_id": "P-1001",
         "ask": "confirm delivery date", "values": {"qty": "1000", "need_date": "2026-03-09"}}


async def line_stopper_agent(s: Session) -> dict:
    """Scripted confirmation_chase agent. Returns what it did, for the demo and tests."""
    out: dict = {"visible": list(s.tools)}
    s.say("Line Stopper PO-100/1 without confirmation: reading the order line.")
    out["line"] = await s.call("get_order_line", {"order_number": "PO-100", "line_number": "1"})
    await s.call("get_agreed_terms", {"supplier_id": "S-1", "part_id": "P-1001"})
    await s.call("check_deadline_risk", {"order_number": "PO-100", "line_number": "1"})
    s.say("Need date is at risk. Chasing the supplier.")
    mail = {"supplier_id": "S-1", "template": "late_confirmation", "facts": FACTS, "evidence": EVIDENCE}
    out["send"] = await s.call("send_email", mail)
    out["send_again"] = await s.call("send_email", mail)             # duplicate: must not go out twice
    out["outside_bundle"] = await s.call("send_rfq", {"candidate_supplier_ids": ["S-2"]})
    cs_ = await s.call("case_get", {})
    ver = cs_.get("result", {}).get("version", 1)
    await s.call("case_update", {"note": "chased supplier", "to_state": "awaiting_reply", "expected_version": ver})
    return out


async def price_guard_agent(s: Session) -> dict:
    out: dict = {"visible": list(s.tools)}
    s.say("Supplier reply raised the price. Verifying against the agreed terms.")
    await s.call("get_agreed_terms", {"supplier_id": "S-1", "part_id": "P-1001"})
    out["check"] = await s.call("check_price", {"supplier_id": "S-1", "part_id": "P-1001",
                                                 "order_number": "PO-100", "line_number": "1",
                                                 "offered_price": 11.5, "offered_currency": "EUR"})
    s.say("Price differs from the agreed terms. Restating the terms, no accept.")
    facts = {**FACTS, "values": {"ordered_price": "11.50", "contract_price": "10.00", "currency": "EUR"},
             "ask": "confirm the agreed price"}
    out["restate"] = await s.call("send_email", {"supplier_id": "S-1", "template": "price_pushback",
                                                 "facts": facts, "evidence": EVIDENCE})
    thread = (await s.call("case_get", {"include_thread": True})).get("result", {}).get("thread", [])
    reply_id = next((m["message_id"] for m in thread if m.get("direction") == "in"), "")
    out["accept"] = await s.call("reply_email", {"in_reply_to": reply_id, "template": "accept",
                                                 "facts": facts, "evidence": EVIDENCE})
    s.say("Any accept needs a human. Escalating.")
    out["escalate"] = await s.call("escalate_to_human", {
        "reason": "changed_conditions", "flags": ["price_changed"], "evidence": EVIDENCE,
        "brief": "Supplier S-1 raised the unit price from 10.00 to 11.50 EUR on PO-100/1.",
        "options": [{"key": "hold", "label": "Hold the agreed price", "consequence": "May delay delivery"},
                    {"key": "accept", "label": "Accept 11.50 EUR", "consequence": "Spend increases",
                     "terms": {"unit_price": "11.50", "currency": "EUR"}}],
        "recommended": "hold"})
    return out


def supplier_reply(tm, case_id: str) -> dict:
    """Inject a reply with a higher price, classify it (stand-in for the LLM classifier) and store it."""
    body = "We confirm delivery on 2026-03-13 but the unit price is now 11.50 EUR."
    raw = {"category": "changed_conditions", "confidence": 0.95, "language": "en",
           "extracted": {"confirmed_date": "2026-03-13", "unit_price": 11.5, "currency": "EUR"},
           "evidence": [{"field": "unit_price", "quote": "unit price is now 11.50 EUR"},
                        {"field": "confirmed_date", "quote": "delivery on 2026-03-13"}]}
    case = cs.get_case(tm.case_db, case_id)
    cl = cs.finalize_classification(raw, body, case["original_terms"] or {}, tm.config)
    mail = InboundMail(message_id="<reply-1@s1.example>", sender="sales@s1.example", received_at=tm.clock(),
                       subject=f"Re: PO-100 [{case_id}]", body=body)
    cs.case_append_inbound(tm.case_db, case_id=case_id, supplier_id="S-1", channel_msg_id=mail.message_id,
                           subject=mail.subject, body=mail.body, classification=cl)
    return cl


async def run_scenario(tm, log: SessionLog, transport: str = "inproc", base_url: str | None = None) -> dict:
    case = open_demo_case(tm)
    cid = case["case_id"]
    kw = dict(transport=transport, base_url=base_url)
    r1 = await run_agent(line_stopper_agent, tm, case["bundle"], cid, "agent-1", log, **kw)
    from datetime import timedelta
    clock0 = tm.clock
    tm.clock = lambda: clock0() + timedelta(days=1)          # the reply arrives a day later (min-gap gate)
    cl = supplier_reply(tm, cid)
    now_case = cs.get_case(tm.case_db, cid)
    nxt = tm.switch(now_case, cl, None)
    if nxt and nxt != now_case["bundle"]:
        cs.update_case_fields(tm.case_db, cid, bundle=nxt)
        log.write("bundle_switch", tool="bundle_switch", agent_id="tool_manager", case_id=cid, bundle=nxt,
                  result_summary=f"{case['bundle']} -> {nxt}", status="ok")
    r2 = await run_agent(price_guard_agent, tm, nxt, cid, "agent-2", log, **kw) if nxt else None
    return {"case_id": cid, "classification": cl, "next_bundle": nxt, "chase": r1, "price_guard": r2,
            "case": cs.get_case(tm.case_db, cid)}


async def main_async(args) -> dict:
    log = SessionLog(args.log)
    tm, transport = make_demo_manager()
    if args.transport == "mcp":
        from toolkit.mcp_server import running_server
        async with running_server(tm) as url:
            res = await run_scenario(tm, log, "mcp", url)
    else:
        res = await run_scenario(tm, log)
    res["mail"] = transport.sent
    return res


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--transport", choices=["inproc", "mcp"], default=os.environ.get("TRANSPORT", "inproc"))
    ap.add_argument("--log", default="logs/sessions.jsonl")
    args = ap.parse_args(argv)
    res = asyncio.run(main_async(args))
    print(f"case {res['case_id']}: final state {res['case']['state']} ({res['case'].get('human_reason')}), "
          f"bundle {res['next_bundle']}, {len(res['mail'])} dry-run mail(s)")
    for m in res["mail"]:
        print(f"  mail to {m.to}: {m.subject}")
    from toolkit.tail_sessions import format_line
    for e in SessionLog(args.log).read()[-40:]:
        print(format_line(e))


if __name__ == "__main__":
    main()
