import pytest
from toolkit.core import ToolContext, build_registry
from tests.toolkit.fixtures import build_fixture_db, NOW, JUDGMENT_CONFIG

REG = build_registry(["toolkit.tools.state"], strict=True)


@pytest.fixture()
def ctx():
    return ToolContext("c1", claims_db=build_fixture_db(), config=JUDGMENT_CONFIG, now=lambda: NOW)


def call(ctx, name, **args):
    out = REG.get(name).call(ctx, args)
    assert out["ok"], out
    return out["result"]


def test_all_state_tools_registered():
    names = {t.name for t in REG.list("state")}
    assert len(names) == 13 and {"get_order_line", "find_alternative_suppliers", "get_price_history"} <= names
    assert all(t.side_effect == "read" for t in REG.list("state"))


def test_order_line_and_unknown(ctx):
    l = call(ctx, "get_order_line", order_number="PO-100")["items"][0]
    assert l["open_qty"] == 1000 and l["due_basis"] == "promised" and l["confirmed_qty"] is None
    assert call(ctx, "get_order_line", order_number="NOPE")["items"] == []


def test_cancelled_and_unconfirmed(ctx):
    assert call(ctx, "get_order_line", order_number="PO-102")["items"][0]["status"] == "cancelled"
    r = call(ctx, "list_open_order_lines", unconfirmed_only=True)["items"]
    assert [c["line"]["order_number"] for c in r] == ["PO-103", "PO-110", "PO-100"]  # by Run-out Day
    assert "PO-101" not in [c["line"]["order_number"] for c in r]


def test_degraded_mode_without_confirmation_table(ctx):
    ctx.claims_db.execute("drop table order_confirmation")
    r = call(ctx, "get_order_line", order_number="PO-101")
    assert r["confirmation_source"] == "order_line.promised_date"
    assert r["items"][0]["confirmed_qty"] is None


def test_line_stopper_first(ctx):
    items = call(ctx, "list_open_order_lines")["items"]
    assert items[0]["priority_rank"] == 1
    stoppers = call(ctx, "list_open_order_lines", line_stopper=True)["items"]
    assert "PO-100" in [c["line"]["order_number"] for c in stoppers]


def test_supplier(ctx):
    assert call(ctx, "get_supplier", supplier_id="S-3")["supplier"]["missing"] == ["email"]
    assert call(ctx, "get_supplier", supplier_id="X")["found"] is False


def test_terms_and_alternatives(ctx):
    t = call(ctx, "get_agreed_terms", part_id="P-1005", supplier_id="S-2")["items"]
    assert t[0]["supplier_known"] and not t[1]["supplier_known"]
    alt = call(ctx, "find_alternative_suppliers", part_id="P-1001", exclude_supplier_ids=["S-1"])
    ids = [c["supplier"]["supplier_id"] for c in alt["items"]]
    assert ids[0] == "S-2" and "S-1" not in ids and "S-3" not in ids and "S-3" in alt["unreachable"]



def test_alternatives_rank_similar_parts_above_same_product(ctx):
    ctx.claims_db.execute("update part set name='Cable seal' where part_id='P-1003'")   # S-1 supplies it; S-4 only the Housing
    alt = call(ctx, "find_alternative_suppliers", part_id="P-1005", exclude_supplier_ids=["S-2"])["items"]
    assert [(c["supplier"]["supplier_id"], c["basis"]) for c in alt] == [("S-1", "similar_parts"), ("S-4", "same_product_parts")]


def test_shipments_receipts_stock_runout(ctx):
    sh = call(ctx, "get_shipments", order_number="PO-110")["items"]
    assert sh[0]["eta_slipped_days"] == 2
    rc = call(ctx, "get_receipts", order_number="PO-110")
    assert rc["total_qty"] == 40
    assert call(ctx, "get_stock", part_id="P-1001")["stock"]["quantity"] == 100
    ro = call(ctx, "get_run_out", part_id="P-1001")["run_out"]
    assert ro["run_out_day"] == "2026-03-09" and ro["days_left"] == 5
    assert call(ctx, "get_run_out", part_id="P-1004")["run_out"]["run_out_day"] is None


def test_bom_conflicts_price_history(ctx):
    bp = call(ctx, "get_bom_and_plan", part_id="P-1005")
    assert [u["product_id"] for u in bp["uses"]] == ["PR-1"]  # PR-2 line expired
    assert call(ctx, "get_bom_and_plan", part_id="P-1004")["built_in_into"] == "P-1001"
    assert len(call(ctx, "get_conflicts", order_number="PO-101")["items"]) == 1
    h = call(ctx, "get_price_history", part_id="P-1002")["items"]
    assert h[0]["order_number"] == "PO-101" and h[-1]["unit_price"] == 5.2
