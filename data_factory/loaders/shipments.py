"""Open shipments. List columns are pipe-separated."""
from __future__ import annotations

from datetime import datetime

from data_factory.loaders.base import Ctx, find_tables, parse_rows, read_table, to_date, to_float
from data_factory.models import Shipment


def fetch(ctx: Ctx):
    return [(ctx.rel(p), read_table(p)) for p in find_tables(ctx.data_root, "shipment_id", "po_numbers", "material_ids")]


def split(s: str) -> list[str]:
    return [x.strip() for x in s.split("|") if x.strip()]


def parse(raw, ctx: Ctx) -> list[Shipment]:
    def make(r):
        return Shipment(
            shipment_id=r["shipment_id"],
            supplier_id=r.get("supplier_id") or None,
            po_numbers=split(r.get("po_numbers", "")),
            material_ids=split(r.get("material_ids", "")),
            mode=r.get("mode") or "unknown",
            origin=r.get("origin") or None,
            destination=r.get("destination") or None,
            etd=to_date(r.get("etd", "")),
            eta=to_date(r.get("eta", "")),
            status=r.get("status") or "unknown",
            last_lat=to_float(r.get("last_lat", "")),
            last_lon=to_float(r.get("last_lon", "")),
            updated_at=datetime.fromisoformat(r["updated_at"]) if r.get("updated_at") else None,
            source_doc=source,
        )
    out = []
    for source, rows in raw:
        out += parse_rows(rows, make, source)
    return out
