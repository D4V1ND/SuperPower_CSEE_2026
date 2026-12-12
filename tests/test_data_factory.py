from pathlib import Path

import pytest

from data_factory.extract import ExtractedDoc, ExtractedLine, to_confirmations
from data_factory.loaders import run_loaders
from data_factory.models import OrderLine, Person, StockCover, Supplier
from data_factory.store import Store

DATA = Path(__file__).resolve().parents[1] / "data" / "acme"
pytestmark = pytest.mark.skipif(not DATA.is_dir(), reason="Acme data not present")


@pytest.fixture(scope="module")
def loaded(tmp_path_factory):
    store = Store(tmp_path_factory.mktemp("db") / "t.db")
    first = run_loaders(DATA, store, use_llm=False)
    return store, first


def test_both_order_formats(loaded):
    store, _ = loaded
    lines = store.all(OrderLine)
    legacy = [o for o in lines if "legacy" in o.source_doc]
    assert legacy and len(lines) > len(legacy)
    first = store.get(OrderLine, "4500318401-1")
    assert first.unit_price == pytest.approx(3.33)  # "3,3300"
    assert first.supplier_id == "SUP-0019" and first.currency == "CNY"
    assert str(first.requested_date) == "2024-10-29"  # 10/29/2024
    assert first.buyer in {p.name for p in store.all(Person)}
    # both exports book a cancellation as a negative line with status cancelled
    assert all(o.status == "cancelled" for o in lines if o.quantity < 0)
    assert any(o.quantity < 0 for o in legacy)


def test_days_of_cover(loaded):
    store, _ = loaded
    c = store.get(StockCover, "CMP-ECP-001")
    assert c.daily_need == pytest.approx(24000 / 5 + 3600 / 5)
    assert c.days_of_cover == pytest.approx(c.usable_qty / c.daily_need, abs=0.01)
    assert c.inbound
    # stocked at zero but never ordered on its own: no cover to compute, not "0 days"
    assert store.get(StockCover, "CMP-MAG-005").days_of_cover is None


def test_suppliers(loaded):
    store, _ = loaded
    hw = store.get(Supplier, "SUP-0010")
    assert hw.language == "ko" and hw.lead_time_days == 63


def test_rerun_changes_nothing(loaded):
    store, first = loaded
    assert first["order_lines"] > 0
    assert set(run_loaders(DATA, store, use_llm=False).values()) == {0}


def test_confirmation_item_numbers():
    doc = ExtractedDoc(language="ko", lines=[
        ExtractedLine(po_number="4500318982", item="00020", confirmed_date="2027-02-04", confirmed_qty=11000,
                      confirmed_price=5.4, currency="usd", drawing_rev=None),
        ExtractedLine(po_number="4500318982", item="00010", confirmed_date="not a date", confirmed_qty=None,
                      confirmed_price=None, currency=None, drawing_rev="C"),
    ])
    a, b = to_confirmations(doc, "suppliers/x/OA1_4500318982.pdf")
    assert (a.po_line, a.currency, str(a.confirmed_date)) == (2, "USD", "2027-02-04")
    assert (b.po_line, b.confirmed_date, b.drawing_rev) == (1, None, "C")
