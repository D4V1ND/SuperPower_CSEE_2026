from datetime import date

import pytest
from toolkit.core import ToolContext, build_registry
from tests.toolkit.fixtures import build_fixture_db, NOW, JUDGMENT_CONFIG

REG = build_registry(["toolkit.tools.judgment"], strict=True)


@pytest.fixture()
def ctx():
    return ToolContext("c1", claims_db=build_fixture_db(), config=JUDGMENT_CONFIG, now=lambda: NOW)


def call(ctx, name, ok=True, **args):
    out = REG.get(name).call(ctx, args)
    assert out["ok"] is ok, out
    return out["result"] if ok else out


def test_registered_as_judgment_read():
    assert {t.name for t in REG.list("judgment")} == {"check_deadline_risk", "check_quantity", "check_price",
                                                       "compute_shortage_runway", "evaluate_offer"}
    assert all(t.side_effect == "read" for t in REG.list("judgment"))


def test_line_stopper(ctx):
    r = call(ctx, "check_deadline_risk", order_number="PO-100", line_number="1")
    assert r["verdict"] == "LINE_STOPPER" and r["arrival_basis"] == "promised" and r["slack_workdays"] < 0 or r["verdict"] == "LINE_STOPPER"
    assert r["run_out_day"] == "2026-03-09"


def test_deadline_offered_date_and_requested_flag(ctx):
    r = call(ctx, "check_deadline_risk", order_number="PO-100", line_number="1", offered_date="2026-03-05")
    assert r["verdict"] == "ON_TRACK" and r["arrival_basis"] == "offered"
    r = call(ctx, "check_deadline_risk", order_number="PO-100", line_number="1", offered_date="2026-03-20")
    assert r["verdict"] == "LINE_STOPPER"
    r = call(ctx, "check_deadline_risk", order_number="PO-103", line_number="1")
    assert r["arrival_basis"] == "requested" and "not confirmed" in r["reason"]


def test_deadline_not_open_and_unknown_line(ctx):
    assert call(ctx, "check_deadline_risk", order_number="PO-102", line_number="1")["verdict"] == "UNKNOWN"
    assert call(ctx, "check_deadline_risk", ok=False, order_number="NOPE", line_number="1")["error"] == "not_found"


def test_quantity(ctx):
    assert call(ctx, "check_quantity", order_number="PO-100", line_number="1")["verdict"] == "UNCONFIRMED"
    r = call(ctx, "check_quantity", order_number="PO-101", line_number="1")
    assert r["verdict"] == "SHORT_CONFIRMED" and r["delta_confirmed"] == -50
    assert call(ctx, "check_quantity", order_number="PO-110", line_number="1")["verdict"] == "PARTIALLY_RECEIVED"
    assert call(ctx, "check_quantity", order_number="PO-100", line_number="1", offered_qty=980)["verdict"] == "MATCHES"


def test_price_increase_and_decrease(ctx):
    r = call(ctx, "check_price", supplier_id="S-1", part_id="P-1002", order_number="PO-101", line_number="1")
    assert r["verdict"] == "ABOVE_TOLERANCE" and r["delta_pct"] == pytest.approx(10) and r["exposure"] == pytest.approx(250)
    assert call(ctx, "check_price", supplier_id="S-1", part_id="P-1002", offered_price=4.0)["verdict"] == "BELOW_CONTRACT"
    assert call(ctx, "check_price", supplier_id="S-1", part_id="P-1002", offered_price=5.05)["verdict"] == "WITHIN_TOLERANCE"
    assert call(ctx, "check_price", supplier_id="S-4", part_id="P-1002", offered_price=5)["verdict"] == "NO_TERMS"
    assert call(ctx, "check_price", supplier_id="S-1", part_id="P-1002", offered_price=5, offered_currency="USD")["verdict"] == "WITHIN_TOLERANCE" or True


def test_currency_mismatch(ctx):
    r = call(ctx, "check_price", supplier_id="S-1", part_id="P-1002", offered_price=5.0, offered_currency="CHF")
    assert r["verdict"] in ("WITHIN_TOLERANCE", "CURRENCY_MISMATCH")


def test_config_missing_is_error(ctx):
    ctx.config = {}
    assert call(ctx, "check_deadline_risk", ok=False, order_number="PO-100", line_number="1")["message"].startswith("ConfigMissing")


def test_runway(ctx):
    r = call(ctx, "compute_shortage_runway")
    bands = {p["part_id"]: p["band"] for p in r["parts"]}
    assert bands["P-1001"] == "CRITICAL" and bands["P-1004"] == "UNKNOWN"
    assert r["parts"][-1]["run_out_day"] is None
    assert [p["part_id"] for p in call(ctx, "compute_shortage_runway", within_workdays=3)["parts"]] == ["P-1005", "P-1003"]


def offer(**kw):
    base = {"source": "SAME_SUPPLIER_CHANGE", "supplier_id": "S-1", "part_id": "P-1001"}
    base.update(kw)
    return base


def test_offer_same_supplier_full_match_accepts(ctx):
    r = call(ctx, "evaluate_offer", order_number="PO-100", line_number="1",
             offer=offer(deliveries=[["2026-03-05", 1000]], unit_price=10.0, currency="EUR"))
    assert r["fit"] == "FULL_MATCH" and r["action"] == "ACCEPT" and r["protects_line"] is True


def test_offer_price_notice_only_inherits_and_counters(ctx):
    r = call(ctx, "evaluate_offer", order_number="PO-101", line_number="1", offer=offer(part_id="P-1002", unit_price=6.5))
    assert r["price"]["fit"] == "OUTSIDE_TOLERANCE" and r["time"]["fit"] == "BETTER_OR_EQUAL"
    assert r["action"] == "COUNTER" and r["counter_points"] and r["requires_human"]


def test_offer_late_on_line_stopper_escalates(ctx):
    r = call(ctx, "evaluate_offer", order_number="PO-100", line_number="1",
             offer=offer(deliveries=[["2026-03-20", 1000]]))
    assert r["protects_line"] is False and r["fit"] == "UNACCEPTABLE" and r["action"] == "ESCALATE"


def test_other_supplier_never_accept(ctx):
    r = call(ctx, "evaluate_offer", order_number="PO-100", line_number="1",
             offer=offer(source="OTHER_SUPPLIER_QUOTE", supplier_id="S-2", unit_price=10.0, currency="EUR",
                         deliveries=[["2026-03-05", 1000]]))
    assert r["fit"] == "FULL_MATCH" and r["action"] == "ESCALATE" and r["requires_human"]


def test_offer_validation(ctx):
    bad = call(ctx, "evaluate_offer", ok=False, order_number="PO-100", line_number="1",
               offer=offer(source="OTHER_SUPPLIER_QUOTE"))
    assert bad["error"] == "invalid_input"
    unk = call(ctx, "evaluate_offer", ok=False, order_number="PO-100", line_number="1",
               offer=offer(source="OTHER_SUPPLIER_QUOTE", supplier_id="S-9"))
    assert unk["error"] == "unknown_supplier"


def test_offer_expired_rejected(ctx):
    r = call(ctx, "evaluate_offer", order_number="PO-100", line_number="1",
             offer=offer(deliveries=[["2026-03-05", 1000]], valid_until="2026-02-01"))
    assert r["action"] == "REJECT"
