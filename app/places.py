"""Location detail for the Plant globe, read straight from the portal CSVs under the data root.

The Claims carry what the agent reasons about; these files carry what the globe needs and the Claims do not:
Supplier profiles and components, ports, routes, carriers, and each shipment's last reported position.
Everything is optional: a missing file gives an empty result, never an error.
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Optional


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _read(path: Path) -> list[dict]:
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return [{k: (v or "").strip() for k, v in row.items() if k} for row in csv.DictReader(f)]
    except (OSError, UnicodeDecodeError, csv.Error):
        return []


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def profiles(root: Path) -> dict[str, dict]:
    """suppliers/*/profile.csv, keyed by supplier_id."""
    out = {}
    for p in sorted(root.glob("suppliers/*/profile.csv")):
        for i, r in enumerate(_read(p), 2):
            if r.get("supplier_id"):
                out[r["supplier_id"]] = {
                    "supplier_id": r["supplier_id"], "name": r.get("name"), "legal_name": r.get("legal_name"),
                    "category": r.get("category"), "country": r.get("country"), "city": r.get("city"),
                    "lat": _num(r.get("lat")), "lon": _num(r.get("lon")), "currency": r.get("currency"),
                    "payment_terms": r.get("payment_terms"), "incoterm": r.get("incoterm"),
                    "since": r.get("supplier_since"), "status": r.get("status"),
                    "qualification": r.get("qualification_status"), "contact": r.get("contact_name"),
                    "email": r.get("contact_email"), "phone": r.get("phone"), "language": r.get("preferred_language"),
                    "notes": r.get("notes") or None, "src": {"file": _rel(root, p), "row": i}}
    return out


def components(root: Path) -> dict[str, list[dict]]:
    """suppliers/*/components.csv: what each Supplier sells us, by supplier_id (from the profile next to it)."""
    out = {}
    for p in sorted(root.glob("suppliers/*/components.csv")):
        prof = _read(p.parent / "profile.csv")
        sid = prof[0].get("supplier_id") if prof else None
        if not sid:
            continue
        out[sid] = [{"component_id": r.get("component_id"), "name": r.get("description"), "category": r.get("category"),
                     "unit_price": _num(r.get("unit_price")), "currency": r.get("currency"),
                     "lead_time_days": _num(r.get("lead_time_days")), "moq": _num(r.get("moq")),
                     "primary": r.get("primary", "").upper() == "Y"} for r in _read(p)]
    return out


def ports(root: Path) -> dict[str, dict]:
    return {r["locode"]: {"code": r["locode"], "name": r.get("name"), "country": r.get("country"),
                          "lat": _num(r.get("lat")), "lon": _num(r.get("lon")), "mode": r.get("mode")}
            for r in _read(root / "acme" / "master" / "ports.csv") if r.get("locode") and _num(r.get("lat")) is not None}


def carriers(root: Path) -> dict[str, str]:
    return {r["carrier_id"]: r.get("name") for r in _read(root / "acme" / "master" / "logistics_providers.csv") if r.get("carrier_id")}


def open_shipments(root: Path) -> list[dict]:
    """acme/erp/open_shipments.csv, with the last reported position when there is one."""
    names = carriers(root)
    out = []
    for i, r in enumerate(_read(root / "acme" / "erp" / "open_shipments.csv"), 2):
        orders = [x for x in r.get("po_numbers", "").replace(";", ",").split(",") if x.strip()]
        mats = [x for x in r.get("material_ids", "").replace(";", ",").split(",") if x.strip()]
        out.append({"shipment_id": r.get("shipment_id"), "reference": r.get("reference"), "eta": r.get("eta") or None,
                    "eta_prev": None, "status": r.get("status"), "supplier_id": r.get("supplier_id") or None,
                    "mode": r.get("mode"), "carrier": names.get(r.get("carrier_id")) or r.get("carrier_id"),
                    "origin": r.get("origin"), "via": [x for x in r.get("via", "").replace(";", ",").split(",") if x],
                    "destination": r.get("destination"), "etd": r.get("etd") or None, "note": r.get("note") or None,
                    "last_lat": _num(r.get("last_lat")), "last_lon": _num(r.get("last_lon")),
                    "updated_at": r.get("updated_at") or None,
                    "carries": [[o.strip(), m.strip()] for o in orders for m in (mats or ["*"])],
                    "src": {"file": "acme/erp/open_shipments.csv", "row": i}})
    return out


def enrich_shipments(root: Path, ships: list[dict]) -> list[dict]:
    """Add route, carrier and last position to shipments that came from the Claims, matched on shipment_id or reference."""
    extra = {}
    for s in open_shipments(root):
        for k in (s["shipment_id"], s["reference"]):
            if k:
                extra[k] = s
    out = []
    for s in ships:
        e = extra.get(s.get("shipment_id")) or extra.get(s.get("reference")) or {}
        out.append({**s, **{k: e.get(k) for k in ("mode", "carrier", "origin", "via", "destination", "etd", "note",
                                                  "last_lat", "last_lon", "updated_at") if k not in s or s[k] is None}})
    return out
