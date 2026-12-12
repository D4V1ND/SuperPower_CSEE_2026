"""Read endpoints against a temp store seeded from the real Acme data (hand-made records if loaders are missing)."""
import importlib
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from data_factory.models import ChaseCase, OrderLine, StockCover, Supplier

DATA = Path(__file__).resolve().parent.parent / "data" / "acme"


@pytest.fixture(scope="module")
def client():
    os.environ["SUPERPOWER_DB"] = str(Path(tempfile.mkdtemp()) / "t.db")
    import app.main as m
    m = importlib.reload(m)  # pick up the temp DB
    try:
        from data_factory.loaders import run_loaders
        run_loaders(DATA, m.store, use_llm=False)
    except ImportError:
        m.store.upsert([
            Supplier(supplier_id="SUP-0010", name="Hwaseong Electronics", country="KR", language="ko",
                     contact_name="Seo-yeon Kim", contact_email="sy@example.com"),
            OrderLine(po_number="4500318945", po_line=10, supplier_id="SUP-0010", material_id="CMP-ECP-001",
                      quantity=1000, status="open", source_doc="erp/po.csv"),
            StockCover(material_id="CMP-ECP-001", book_qty=100, usable_qty=100, daily_need=10,
                       days_of_cover=3.2, source_doc="erp/stock_snapshot.csv"),
        ])
    ol = m.store.all(OrderLine)[0]
    now = datetime.now(timezone.utc)
    m.store.save_case(ChaseCase(case_id=f"{ol.key}-date_slip", po_number=ol.po_number, po_line=ol.po_line,
                                supplier_id=ol.supplier_id, material_id=ol.material_id, reason="date_slip",
                                priority=9.0, created_at=now, updated_at=now))
    m.store.log("draft_pending", f"{ol.key}-date_slip", to="x@example.com", subject="s", body="b")
    return TestClient(m.app), f"{ol.key}-date_slip", ol


def test_cases_list_and_filter(client):
    c, cid, ol = client
    rows = c.get("/api/cases").json()
    assert rows[0]["case_id"] == cid and rows[0]["supplier_name"] and rows[0]["pending_draft"]
    assert c.get("/api/cases?state=resolved").json() == []


def test_case_detail(client):
    c, cid, ol = client
    d = c.get(f"/api/cases/{cid}").json()
    assert d["order_line"]["po_number"] == ol.po_number
    assert d["supplier"]["supplier_id"] == ol.supplier_id
    assert d["pending_draft"]["subject"] == "s"
    assert c.get("/api/cases/nope").status_code == 404


def test_plant(client):
    c, _, _ = client
    p = c.get("/api/plant").json()
    assert p["plant"]["lat"] == pytest.approx(53.5511)
    assert any(s["lat"] is not None for s in p["suppliers"])
    assert all(0 <= s["progress"] <= 1 for s in p["shipments"] if s["progress"] is not None)
    assert sum(s["open_cases"] for s in p["suppliers"]) >= 1


def test_events_doc_and_static(client):
    c, cid, _ = client
    assert c.get("/api/events?limit=5").json()[0]["kind"] == "draft_pending"
    assert c.get("/api/doc?path=acme/master/ports.csv").text.startswith("locode")
    assert c.get("/api/doc?path=../../etc/passwd").status_code == 404
    assert "SuperPower" in c.get("/").text
