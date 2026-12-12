"""Supplier master: every profile.csv, plus the lead time from the components file next to it."""
from __future__ import annotations

from data_factory.loaders.base import Ctx, find_tables, read_table
from data_factory.models import Supplier


def fetch(ctx: Ctx):
    out = []
    for profile in find_tables(ctx.data_root, "supplier_id", "contact_email", "preferred_language"):
        comps = find_tables(profile.parent, "component_id", "lead_time_days")
        comp_rows = [r for c in comps for r in read_table(c)]
        out.append((ctx.rel(profile), read_table(profile), comp_rows))
    return out


def lead_time(comp_rows: list[dict]) -> int | None:
    days = [(r.get("primary", "").upper() == "Y", int(r["lead_time_days"])) for r in comp_rows if r.get("lead_time_days", "").isdigit()]
    primary = [d for p, d in days if p]
    pool = primary or [d for _, d in days]
    return min(pool) if pool else None


def parse(raw, ctx: Ctx) -> list[Supplier]:
    out = []
    for source, rows, comp_rows in raw:
        for r in rows:
            if not r.get("supplier_id"):
                continue
            out.append(Supplier(
                supplier_id=r["supplier_id"],
                name=r.get("name") or r["supplier_id"],
                country=r.get("country", ""),
                language=(r.get("preferred_language") or "en").lower()[:2],
                contact_name=r.get("contact_name", ""),
                contact_email=r.get("contact_email", ""),
                lead_time_days=lead_time(comp_rows),
                currency=r.get("currency") or None,
                incoterm=r.get("incoterm") or None,
                payment_terms=r.get("payment_terms") or None,
            ))
    return out
