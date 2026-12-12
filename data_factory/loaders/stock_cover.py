"""Days of cover per material: stock snapshot / (BOM x weekly plan / 5 working days)."""
from __future__ import annotations

from collections import defaultdict

from data_factory.loaders.base import Ctx, find_tables, read_table, to_date, to_float
from data_factory.models import StockCover

WORKING_DAYS_PER_WEEK = 5


def fetch(ctx: Ctx):
    def tables(*cols):
        return [(ctx.rel(p), read_table(p)) for p in find_tables(ctx.data_root, *cols)]
    return {
        "stock": tables("snapshot_date", "material_id", "quantity"),
        "bom": tables("parent_id", "child_id", "qty_per"),
        "products": tables("product_id", "plan_weekly_units"),
        "components": tables("component_id", "description"),
    }


def parse(raw, ctx: Ctx) -> list[StockCover]:
    stock: dict[str, float] = defaultdict(float)
    snapshot_dates = set()
    for _, rows in raw["stock"]:
        for r in rows:
            qty = to_float(r.get("quantity", ""))
            if r.get("material_id") and qty is not None:
                stock[r["material_id"]] += qty
                snapshot_dates.add(r.get("snapshot_date", ""))
    on = to_date(max(snapshot_dates)) if snapshot_dates else None

    daily_units = {r["product_id"]: (to_float(r["plan_weekly_units"]) or 0) / WORKING_DAYS_PER_WEEK
                   for _, rows in raw["products"] for r in rows if r.get("product_id")}

    need: dict[str, float] = defaultdict(float)
    parents = set()
    for _, rows in raw["bom"]:
        for r in rows:
            valid_from, valid_to = to_date(r.get("valid_from", "")), to_date(r.get("valid_to", ""))
            if on and ((valid_from and valid_from > on) or (valid_to and valid_to < on)):
                continue
            parents.add(r["parent_id"])
            need[r["child_id"]] += (to_float(r["qty_per"]) or 0) * daily_units.get(r["parent_id"], 0)

    description = {r["component_id"]: r["description"] for _, rows in raw["components"] for r in rows if r.get("component_id")}
    # A part nobody ever orders (e.g. fitted by the supplier inside an assembly) has no cover of its own to watch.
    purchased = {o.material_id for o in ctx.done.get("order_lines", [])}
    inbound: dict[str, list[str]] = defaultdict(list)
    for s in ctx.done.get("shipments", []):
        for m in s.material_ids:
            inbound[m].append(s.shipment_id)

    source = ", ".join(src for key in ("stock", "bom", "products") for src, _ in raw[key])
    out = []
    for m in sorted((set(stock) | set(need)) - parents):
        daily = round(need.get(m, 0.0), 4)
        qty = stock.get(m, 0.0)
        out.append(StockCover(
            material_id=m,
            description=description.get(m),
            book_qty=qty,
            usable_qty=qty,
            daily_need=daily,
            days_of_cover=round(qty / daily, 2) if daily > 0 and m in purchased else None,
            inbound=sorted(inbound.get(m, [])),
            source_doc=source,
        ))
    return out
