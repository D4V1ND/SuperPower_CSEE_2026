"""Purchase order lines from the current ERP export and the legacy SAP export (EKPO-style columns)."""
from __future__ import annotations

import unicodedata

from data_factory.extract import po_line as sap_line
from data_factory.loaders.base import Ctx, find_tables, parse_rows, read_table, to_date, to_float
from data_factory.models import OrderLine, Person, Supplier

# Legacy ZZSTAT values. GL = geliefert, LO = Loeschkennzeichen (cancellation rows with negative MENGE).
SAP_STATUS = {"GL": "delivered", "LO": "cancelled", "ST": "cancelled", "OF": "open", "TL": "open", "FR": "awaiting_approval"}


def fetch(ctx: Ctx):
    current = [(ctx.rel(p), read_table(p)) for p in find_tables(ctx.data_root, "po_number", "po_line", "material_id", "requested_date")]
    legacy = [(ctx.rel(p), read_table(p)) for p in find_tables(ctx.data_root, "EBELN", "EBELP", "LIFNR", "MATNR")]
    return current, legacy


def sap_supplier(lifnr: str) -> str:
    return f"SUP-{int(lifnr):04d}" if lifnr.isdigit() else lifnr


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().upper()


def buyer_resolver(people: list[Person]):
    """SAP user names are first initial + truncated surname (MLIN, FBRUNN). Match them to contacts."""
    keys = []
    for p in people:
        parts = [t for t in p.name.split() if not t.endswith(".")]
        if len(parts) >= 2:
            keys.append((_ascii(parts[0][0] + parts[-1]), "buyer" not in p.role.lower(), p.name))

    def resolve(short: str) -> str | None:
        if not short:
            return None
        hits = sorted((rank, name) for key, rank, name in keys if len(short) >= 3 and key.startswith(_ascii(short)))
        return hits[0][1] if hits else short
    return resolve


def parse(raw, ctx: Ctx) -> list[OrderLine]:
    current, legacy = raw
    currency = {s.supplier_id: s.currency for s in ctx.done.get("suppliers", []) if isinstance(s, Supplier)}
    buyer = buyer_resolver(ctx.done.get("people", []))
    out = []

    for source, rows in current:
        out += parse_rows(rows, lambda r: OrderLine(
            po_number=r["po_number"],
            po_line=int(r["po_line"]),
            supplier_id=r["supplier_id"],
            material_id=r["material_id"],
            quantity=to_float(r["quantity"]),
            unit_price=to_float(r.get("unit_price", "")),
            currency=r.get("currency") or currency.get(r["supplier_id"]),
            order_date=to_date(r.get("order_date", "")),
            requested_date=to_date(r.get("requested_date", "")),
            promised_date=to_date(r.get("promised_date", "")),
            actual_delivery_date=to_date(r.get("actual_delivery_date", "")),
            status=r.get("status") or "open",
            buyer=r.get("buyer") or None,
            source_doc=source,
        ), source)

    def make_legacy(r, source):
        supplier_id = sap_supplier(r["LIFNR"])
        delivered = to_date(r.get("WEDAT", ""))
        status = SAP_STATUS.get(r.get("ZZSTAT", "").upper()) or ("delivered" if delivered else "open")
        return OrderLine(
            po_number=r["EBELN"],
            po_line=sap_line(r["EBELP"]),
            supplier_id=supplier_id,
            material_id=r["MATNR"],
            quantity=to_float(r["MENGE"]),  # negative on cancellation lines, as in the current export
            unit_price=to_float(r.get("NETPR", "")),
            currency=r.get("WAERS") or currency.get(supplier_id),
            order_date=to_date(r.get("BEDAT", "")),
            requested_date=to_date(r.get("EINDT", "")),
            promised_date=to_date(r.get("ZZCONF", "")),
            actual_delivery_date=delivered,
            status=status,
            buyer=buyer(r.get("ERNAM", "")),
            source_doc=source,
        )

    for source, rows in legacy:
        out += parse_rows(rows, lambda r, s=source: make_legacy(r, s), source)
    return out
