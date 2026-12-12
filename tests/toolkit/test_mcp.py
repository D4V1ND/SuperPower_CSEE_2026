"""MCP layer: same ToolManager, same gate results, same log lines as in-process."""
import asyncio

import httpx
import pytest

from toolkit.demo import make_demo_manager, open_demo_case, run_scenario
from toolkit.mcp_server import running_server
from toolkit.session_log import SessionLog


def test_list_is_per_bundle_and_calls_are_gated():
    async def go():
        tm, transport = make_demo_manager()
        case = open_demo_case(tm)
        cid = case["case_id"]
        async with running_server(tm) as url:
            from toolkit.runner import McpSession
            async with McpSession(tm, "confirmation_chase", cid, "agent-x", base_url=url) as s:
                assert set(s.tools) == tm.get_bundle("confirmation_chase").names()
                assert "send_rfq" not in s.tools
                r = await s.call("send_rfq", {"candidate_supplier_ids": ["S-2"]})   # bypasses the list
                assert r["ok"] is False and r["gate"] == "bundle_membership"
                r = await s.call("get_order_line", {"order_number": "PO-100", "line_number": "1"})
                assert r["ok"] is True
                r = await s.call("get_order_line", {"order_number": ["x"], "line_number": "1"})   # bad type
                assert r["ok"] is False and r["error"] == "invalid_input"
            async with McpSession(tm, "price_guard", cid, "agent-y", base_url=url) as s2:
                assert set(s2.tools) == tm.get_bundle("price_guard").names()
            async with httpx.AsyncClient() as c:
                assert (await c.post(f"{url}/bundles/nope/cases/{cid}/mcp", json={})).status_code == 404
                assert (await c.post(f"{url}/other", json={})).status_code == 404
    asyncio.run(go())


def test_combined_bundle_url():
    async def go():
        tm, _ = make_demo_manager()
        cid = open_demo_case(tm)["case_id"]
        async with running_server(tm) as url:
            from toolkit.runner import McpSession
            async with McpSession(tm, "price_guard+supplier_fallback", cid, "a", base_url=url) as s:
                assert set(s.tools) == tm.get_bundle("price_guard+supplier_fallback").names()
    asyncio.run(go())


def test_mcp_and_inproc_produce_same_log(tmp_path):
    async def go(transport):
        log = SessionLog(tmp_path / f"{transport}.jsonl")
        tm, mail = make_demo_manager()
        if transport == "mcp":
            async with running_server(tm) as url:
                res = await run_scenario(tm, log, "mcp", url)
        else:
            res = await run_scenario(tm, log)
        return res, log.read(), mail
    r1, l1, m1 = asyncio.run(go("inproc"))
    r2, l2, m2 = asyncio.run(go("mcp"))
    sig = lambda ls: [(e.get("agent_id"), e.get("bundle"), e.get("tool"), e.get("status")) for e in ls]
    assert sig(l1) == sig(l2)
    assert len(m1.sent) == len(m2.sent)
    assert r2["case"]["state"] == "awaiting_human"
