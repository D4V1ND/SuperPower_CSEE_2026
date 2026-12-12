"""ToolManager tests: fake registry of dummy tools, real bundles.yaml, in-memory sqlite."""
import sqlite3
from datetime import datetime, timezone

import pytest
import yaml
from pydantic import BaseModel

from toolkit import policy as P
from toolkit.core import Registry, Tool
from toolkit.manager import ESCALATE, ToolManager, load_bundles_cfg

# name -> (layer, side_effect)
TOOLS = {}
for n in ["get_order_line", "get_agreed_terms", "get_supplier", "list_known_suppliers", "find_alternative_suppliers",
          "get_shipments", "get_receipts", "get_stock", "get_run_out", "get_bom_and_plan", "get_conflicts",
          "get_price_history"]:
    TOOLS[n] = ("state", "read")
for n in ["check_deadline_risk", "check_quantity", "check_price", "compute_shortage_runway", "evaluate_offer"]:
    TOOLS[n] = ("judgment", "read")
TOOLS.update({"send_email": ("action", "external_send"), "reply_email": ("action", "external_send"),
              "send_rfq": ("action", "external_send"), "draft_email": ("action", "write"),
              "escalate_to_human": ("action", "write")})
for n, se in [("case_get", "read"), ("get_case_history", "read"), ("case_update", "write"),
              ("case_add_question", "write"), ("case_attach_candidates", "write"), ("case_set_candidate", "write"),
              ("schedule_followup", "write"), ("cancel_followup", "write"), ("audit_note", "write")]:
    TOOLS[n] = ("memory", se)


class In(BaseModel):
    model_config = {"extra": "allow"}


class Out(BaseModel):
    ok: bool = True


def make_registry(calls):
    reg = Registry()
    for name, (layer, se) in TOOLS.items():
        def fn(ctx, _n=name, **kw):
            calls.append((_n, ctx.idempotency_key, ctx.config.get("registered_sender"), ctx.round))
            return Out()
        reg.register(Tool(name=name, layer=layer, side_effect=se, approval="none", description=f"{name} doc",
                          input_model=In, output_model=Out, fn=fn))
    return reg


SCHEMA = """
CREATE TABLE supplier(supplier_id TEXT PRIMARY KEY, email TEXT);
INSERT INTO supplier VALUES ('S1','a@s1.example'),('S2','a@s2.example'),('S3','a@s3.example');
"""
CASE_SCHEMA = """
CREATE TABLE "case"(case_id TEXT PRIMARY KEY, order_number TEXT, line_number TEXT, followup_attempts INTEGER DEFAULT 0);
CREATE TABLE message(message_id TEXT, case_id TEXT, direction TEXT, supplier_id TEXT, channel_msg_id TEXT, status TEXT);
CREATE TABLE case_candidate(case_id TEXT, supplier_id TEXT, status TEXT DEFAULT 'proposed');
INSERT INTO "case" VALUES ('C1','PO1','10',0);
INSERT INTO case_candidate(case_id, supplier_id) VALUES ('C1','S2');
INSERT INTO message VALUES ('M1','C1','in','S1','<x@s1>','received');
"""
CFG = {"registered_senders": ["buyer@acme.example"]}


@pytest.fixture
def env():
    calls = []
    cdb, kdb = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
    kdb.executescript(SCHEMA)
    cdb.executescript(CASE_SCHEMA)
    tm = ToolManager(make_registry(calls), None, kdb, cdb, dict(CFG),
                     clock=lambda: datetime(2026, 12, 12, tzinfo=timezone.utc))
    return tm, calls, cdb


def audit_rows(cdb):
    return cdb.execute("SELECT tool, decision FROM audit_log").fetchall()


# ---- inventory, get_bundle, schemas ----------------------------------------------------------
def test_inventory_every_bundle_resolves_and_has_description(env):
    tm, _, _ = env
    cfg = load_bundles_cfg()["bundles"]
    assert set(cfg) == {"confirmation_chase", "delivery_watch", "price_guard", "quantity_guard",
                        "supplier_fallback", "data_check"}
    for name in cfg:
        b = tm.get_bundle(name)
        assert b.description.strip() and b.policy["financial"] == "human"
        assert "numeric" not in str(b.policy)


def test_unknown_tool_fails_at_startup():
    reg = make_registry([])
    del reg._tools["check_price"]
    with pytest.raises(Exception):
        ToolManager(reg, None, None, None, {})


def test_unknown_bundle_keyerror(env):
    with pytest.raises(KeyError):
        env[0].get_bundle("nope")


def test_get_bundle_layer_order_schemas_and_mcp(env):
    tm = env[0]
    b = tm.get_bundle("confirmation_chase")
    layers = [t.layer for t in b.tools]
    assert layers == sorted(layers, key=["state", "judgment", "action", "memory"].index)
    assert set(b.schemas()) == b.names()
    assert all({"input", "output"} <= set(v) for v in b.schemas().values())
    assert b.tools[0].to_mcp()["name"] == b.tools[0].name
    assert tm.get_bundle("confirmation_chase").names() == b.names()


# ---- combine ---------------------------------------------------------------------------------
def test_combine_union_keeps_draft_and_orders_name(env):
    tm = env[0]
    b = tm.get_bundle(["supplier_fallback", "price_guard"])
    assert b.name == "price_guard+supplier_fallback"
    assert {"draft_email", "send_rfq", "send_email"} <= b.names()
    assert {"get_price_history", "find_alternative_suppliers"} <= b.names()
    assert len([t for t in b.tools if t.name == "case_get"]) == 1
    assert b.names() == tm.get_bundle("price_guard+supplier_fallback").names()
    assert b.description.startswith("Combined bundle: price_guard + supplier_fallback.")


def test_combine_strictest_ceiling_drops_send_keeps_draft(env):
    b = env[0].combine(["price_guard", "data_check"])
    assert b.policy["max_side_effect"] == "write"
    assert "send_email" not in b.names() and "draft_email" in b.names()
    assert b.policy["financial"] == "human" and b.policy["commit"] == "escalate"


def test_combine_smallest_limit_wins_and_single_source_limit_applies(env):
    tm = env[0]
    tm.bundles_cfg["price_guard"]["policy"]["max_chases_per_case"] = 1
    tm._cache.clear()
    b = tm.combine(["price_guard", "delivery_watch", "supplier_fallback"])
    assert b.policy["max_chases_per_case"] == 1 and b.policy["max_rfqs_per_case"] == 5


# ---- gates (one test each) --------------------------------------------------------------------
def mail(tpl="late_confirmation", sid="S1", **kw):
    return {"supplier_id": sid, "template": tpl, "facts": {"values": {}}, **kw}


def test_gate1_tool_outside_bundle(env):
    tm, calls, cdb = env
    r = tm.call("data_check", "send_email", mail(), "C1", "a1")
    assert (r["ok"], r["error"], r["gate"]) == (False, "not_allowed", "bundle_membership")
    assert not calls and ("send_email", "denied:not_allowed:bundle_membership") in audit_rows(cdb)


def test_gate1_case_id_mismatch(env):
    r = env[0].call("confirmation_chase", "case_get", {"case_id": "OTHER"}, "C1", "a1")
    assert r["gate"] == "bundle_membership"


def test_gate2_side_effect_ceiling_and_supplier_switch(env):
    tm, calls, _ = env
    b = tm.combine(["price_guard", "data_check"])            # ceiling write
    tm.bundles_cfg["data_check"]["action"].append("send_email")   # even if listed, it is dropped
    tm._cache.clear()
    b = tm.combine(["price_guard", "data_check"])
    assert "send_email" not in b.names()
    r = tm.call(b, "send_email", mail(), "C1", "a1")
    assert r["gate"] == "bundle_membership"
    # direct gate: ceiling violation for a tool that is a member
    g = P.GateCtx(b, tm.registry.get("send_email"), {}, "C1", "a")
    assert P.gate_side_effect(g).code == "not_allowed"
    # supplier switch via case_update
    r = tm.call("confirmation_chase", "case_update",
                {"outcome": "alternative_supplier_committed", "note": "x"}, "C1", "a1")
    assert (r["error"], r["gate"]) == ("not_allowed", "side_effect") and not calls


def test_gate3_unknown_supplier(env):
    tm, calls, _ = env
    r = tm.call("confirmation_chase", "send_email", mail(sid="S99"), "C1", "a1")
    assert (r["error"], r["gate"], r["retryable"]) == ("unknown_supplier", "known_supplier", False)
    assert not calls


def test_gate3_rfq_to_non_candidate_and_candidate_ok(env):
    tm, calls, _ = env
    r = tm.call("supplier_fallback", "send_rfq", {"candidate_supplier_ids": ["S3"]}, "C1", "a1")
    assert r["error"] == "unknown_supplier"                   # known, but not on candidate list
    r = tm.call("supplier_fallback", "send_rfq", {"candidate_supplier_ids": ["S2"]}, "C1", "a1")
    assert r["ok"] and calls[-1][0] == "send_rfq"


def test_gate3_reply_recipient_must_be_inbound_known(env):
    tm, calls, _ = env
    bad = tm.call("confirmation_chase", "reply_email", {"in_reply_to": "M404", "template": "clarify"}, "C1", "a")
    assert bad["error"] == "unknown_supplier"
    ok = tm.call("confirmation_chase", "reply_email", {"in_reply_to": "M1", "template": "clarify"}, "C1", "a")
    assert ok["ok"]


def test_gate4_unregistered_sender(env):
    tm, calls, _ = env
    tm.config["registered_senders"] = []
    r = tm.call("confirmation_chase", "send_email", mail(), "C1", "a1")
    assert (r["error"], r["gate"]) == ("not_allowed", "registered_sender") and not calls
    tm.config["registered_senders"] = ["buyer@acme.example"]
    assert tm.call("confirmation_chase", "send_email", mail(), "C1", "a1")["ok"]
    assert calls[-1][2] == "buyer@acme.example"               # manager picked the sender


@pytest.mark.parametrize("args", [
    mail("accept"), mail("counter"),
    mail(facts={"values": {"new_price": "1.99"}}),
    mail(note="We accept your price of 2.10"),
    mail(facts={"values": {"payment_terms": "60 days"}}),
])
def test_gate5_financial_blocks_any_price_change(env, args):
    tm, calls, _ = env
    r = tm.call("price_guard", "send_email" if args["template"] not in ("accept", "counter") else "reply_email",
                {**args, "in_reply_to": "M1"}, "C1", "a1")
    assert (r["error"], r["gate"]) == ("needs_approval", "financial") and "escalate_to_human" in r["hint"]
    assert not calls


def test_gate5_an_approval_lets_one_email_with_exactly_its_figures_through(env):
    tm, calls, cdb = env
    accept = lambda price, **kw: {**mail("accept", facts={"values": {"new_price": price}}, **kw), "in_reply_to": "M1"}
    cdb.execute("CREATE TABLE approval(approval_id INTEGER PRIMARY KEY, case_id TEXT, terms TEXT, used_message_id TEXT)")
    cdb.execute("INSERT INTO approval(case_id, terms) VALUES ('C1', '{\"unit_price\": \"23.10\", \"currency\": \"EUR\", \"quantity\": \"37500\"}')")
    assert tm.call("price_guard", "reply_email", accept("23.50"), "C1", "a1")["gate"] == "financial"   # another figure
    assert tm.call("price_guard", "reply_email", accept("23.10", note="We accept 25.00"), "C1", "a1")["gate"] == "financial"
    for note in ("We accept 2310 EUR per piece.", "We accept 23.10 USD.",              # a shuffled figure, another currency
                 "We accept 23.10 EUR, and 9 EUR for 2026 extra pieces in 3 days."):    # figures from nowhere
        assert tm.call("price_guard", "reply_email", accept("23.10", note=note), "C1", "a1")["gate"] == "financial", note
    assert tm.call("price_guard", "reply_email", accept("23.10", note="We accept 23,10 EUR for 37,500 pcs."), "C1", "a1")["ok"]
    assert cdb.execute("SELECT used_message_id FROM approval").fetchone()[0]      # spent once sent
    again = tm.call("price_guard", "reply_email", accept("23.10", note="Again: 23.10"), "C1", "a1")
    assert again["gate"] == "financial" and len(calls) == 1                     # a second email is blocked

    # an email with the approved figures spends the approval even when the gate itself had nothing to stop
    cdb.execute("INSERT INTO approval(case_id, terms) VALUES ('C1', '{\"unit_price\": \"23.10\"}')")
    quiet = {**mail("clarify", facts={"values": {"new_unit_price": "23.10"}}), "in_reply_to": "M1"}
    assert tm.call("price_guard", "reply_email", quiet, "C1", "a1")["ok"]
    assert cdb.execute("SELECT count(*) FROM approval WHERE used_message_id IS NULL").fetchone()[0] == 0


def test_gate5_restating_agreed_terms_allowed(env):
    r = env[0].call("price_guard", "send_email",
                    mail("price_pushback", facts={"values": {"contract_price": "1.82", "ordered_price": "1.90"}}),
                    "C1", "a1")
    assert r["ok"]


def test_gate5_commit_outcome_conditions_accepted(env):
    r = env[0].call("price_guard", "case_update", {"outcome": "conditions_accepted", "note": "x"}, "C1", "a")
    assert r["error"] == "needs_approval"


def test_gate5_chase_cap(env):
    tm, calls, cdb = env
    cdb.executemany("INSERT INTO message VALUES (?,?,?,?,?,?)",
                    [("O1", "C1", "out", "S1", None, "sent"), ("O2", "C1", "out", "S1", None, "sent")])
    r = tm.call("confirmation_chase", "send_email", mail("no_reply_followup"), "C1", "a1")
    assert (r["gate"], r["error"]) == ("chase_cap", "not_allowed") and "escalate" in r["hint"]


def test_gate5_rfq_cap(env):
    tm, _, cdb = env
    cdb.executemany("INSERT INTO case_candidate VALUES ('C1',?,?)", [(f"X{i}", "rfq_sent") for i in range(5)])
    r = tm.call("supplier_fallback", "send_rfq", {"candidate_supplier_ids": ["S2"]}, "C1", "a")
    assert r["gate"] == "rfq_cap"


def test_gate6_idempotency_second_identical_send_dedups(env):
    tm, calls, _ = env
    first = tm.call("confirmation_chase", "send_email", mail(note="v1"), "C1", "a1")
    second = tm.call("confirmation_chase", "send_email", mail(note="reworded retry"), "C1", "a1")
    assert first["ok"] and second["ok"] and second["deduplicated"] is True
    assert sum(1 for c in calls if c[0] == "send_email") == 1


def test_gate7_blocked_call_is_audited_and_audit_failure_fails_call(env):
    tm, calls, cdb = env
    tm.call("data_check", "send_email", mail(), "C1", "a1")
    assert audit_rows(cdb)
    ok = tm.call("data_check", "case_get", {}, "C1", "a1")
    assert ok["ok"] and ("case_get", "allowed") in audit_rows(cdb)
    cdb.execute("DROP TABLE audit_log")
    cdb.execute("CREATE VIEW audit_log AS SELECT 1 AS x")      # inserts now fail
    r = tm.call("data_check", "case_get", {}, "C1", "a1")
    assert r["ok"] is False


def test_gate_order_membership_before_unknown_supplier(env):
    r = env[0].call("data_check", "send_email", mail(sid="S99"), "C1", "a1")
    assert r["gate"] == "bundle_membership"


# ---- switch ----------------------------------------------------------------------------------
def cls(cat, conf=0.9, **flags):
    return {"category": cat, "confidence": conf, "needs_human": False, "extracted": flags}


CASE = {"case_id": "C1", "bundle": "confirmation_chase", "switch_count": 0}


def test_switch_table(env):
    tm = env[0]
    assert tm.switch(CASE, cls("confirms"), None) is None
    assert tm.switch(CASE, cls("cannot_deliver"), None) == "supplier_fallback"
    assert tm.switch(CASE, cls("changed_conditions", price_changed=True), None) == "price_guard"
    assert tm.switch(CASE, cls("changed_conditions", quantity_changed=True), None) == "quantity_guard"
    assert tm.switch(CASE, cls("changed_conditions", date_changed=True), None) == "delivery_watch"
    assert tm.switch(CASE, cls("changed_conditions", price_changed=True, date_changed=True),
                     None) == "delivery_watch+price_guard"   # canonical yaml order
    assert tm.switch(CASE, cls("changed_conditions"), None) is None            # no flag: stay
    for c in ("question_or_partial", "auto_reply", "unclear"):
        assert tm.switch(CASE, cls(c), None) is None
    assert tm.switch(CASE, cls("cannot_deliver", conf=0.3), None) is None      # low confidence
    assert tm.switch(CASE, {**cls("cannot_deliver"), "needs_human": True}, None) is None
    assert tm.switch(CASE, None, "no_reply") is None
    assert tm.switch({"case_id": "C1", "bundle": "price_guard"}, cls("changed_conditions", price_changed=True),
                     None) is None                                             # same bundle


def test_switch_audited_and_fourth_switch_escalates(env):
    tm, _, cdb = env
    live = {"case_id": "C1", "bundle": "confirmation_chase"}      # no switch_count: counted from audit
    for _ in range(3):
        assert tm.switch(live, cls("cannot_deliver"), None) == "supplier_fallback"
    assert tm.switch(live, cls("cannot_deliver"), None) == ESCALATE
    assert ("bundle_switch", "allowed") in audit_rows(cdb)


def test_trigger_mapping(env):
    tm = env[0]
    assert tm.bundle_for_trigger("line_stopper") == "confirmation_chase"
    assert tm.bundle_for_trigger("line_stopper", has_promised_date=True) == "delivery_watch"
    assert tm.bundle_for_trigger("price_diff") == "price_guard"
    assert tm.bundle_for_trigger("data_mismatch") == "data_check"


# ---- idempotency key -------------------------------------------------------------------------
def test_idempotency_key_rules(env):
    tm, calls, cdb = env
    k1 = tm.idempotency_key("C1", "send_email", mail())
    assert k1 == tm.idempotency_key("C1", "send_email", mail(note="other words"))
    assert k1 != tm.idempotency_key("C1", "send_email", mail("shipment_delay"))
    assert tm.idempotency_key("C1", "case_get", {}) is None
    cdb.execute('UPDATE "case" SET followup_attempts=1 WHERE case_id=?', ("C1",))
    assert tm.idempotency_key("C1", "send_email", mail()) != k1             # real follow-up: new key
    # agent cannot pass a key
    r = tm.call("confirmation_chase", "send_email", {**mail(), "idempotency_key": "evil"}, "C1", "a")
    assert r["ok"] and calls[-1][1] == tm.idempotency_key("C1", "send_email", mail())
    assert len(calls[-1][1]) == 64


# ---- vertical slice --------------------------------------------------------------------------
def test_vertical_slice_line_stopper_to_price_guard(env):
    tm, calls, cdb = env
    name = tm.bundle_for_trigger("line_stopper")
    assert name == "confirmation_chase"
    assert tm.call(name, "get_order_line", {"order_number": "PO1", "line_number": "10"}, "C1", "a")["ok"]
    assert tm.call(name, "send_email", mail(), "C1", "a")["ok"]
    nxt = tm.switch({"case_id": "C1", "bundle": name}, cls("changed_conditions", price_changed=True), None)
    assert nxt == "price_guard"
    assert tm.call(nxt, "send_email", mail("price_pushback"), "C1", "a")["ok"]
    assert tm.call(nxt, "reply_email", {"in_reply_to": "M1", "template": "accept"}, "C1", "a")["error"] == "needs_approval"
    assert tm.call(nxt, "escalate_to_human", {"reason": "changed_conditions"}, "C1", "a")["ok"]
    tools = [r[0] for r in audit_rows(cdb)]
    assert tools.index("get_order_line") < tools.index("send_email") < tools.index("bundle_switch")
    assert "escalate_to_human" in tools                                    # history intact, one audit trail


# ---- ctx-bound fields ------------------------------------------------------------------------
class InCase(BaseModel):
    case_id: str
    agent_id: str = ""
    note: str = ""


def test_schema_hides_case_id_and_call_injects_it(env):
    tm, calls, _ = env
    got = []
    def fn(ctx, case_id, agent_id, note):
        got.append((case_id, agent_id)); return Out()
    tm.registry._tools["audit_note"] = Tool(name="audit_note", layer="memory", side_effect="write", approval="none",
                                            description="d", input_model=InCase, output_model=Out, fn=fn)
    tm._cache.clear()
    b = tm.get_bundle("data_check")
    sch = b.schemas()["audit_note"]["input"]
    assert "case_id" not in sch["properties"] and "case_id" not in sch.get("required", [])
    assert "case_id" not in [t for t in b.tools if t.name == "audit_note"][0].to_mcp()["inputSchema"]["properties"]
    assert tm.call(b, "audit_note", {"note": "x"}, "C1", "ag7")["ok"] and got == [("C1", "ag7")]


def test_mismatching_case_id_rejected(env):
    tm, calls, _ = env
    r = tm.call("data_check", "case_get", {"case_id": "C2"}, "C1", "a")
    assert (r["error"], r["gate"]) == ("not_allowed", "bundle_membership") and not calls
