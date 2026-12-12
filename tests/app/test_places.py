"""app.places: the Plant globe's location detail, read from portal CSVs. No network, no model."""
from pathlib import Path

from app import places


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def portal(tmp_path: Path) -> Path:
    write(tmp_path / "suppliers/SUP-1_Acme_Gears/profile.csv",
          "supplier_id,name,category,country,city,lat,lon,currency,payment_terms,incoterm,supplier_since,status,"
          "qualification_status,contact_name,contact_email,phone,preferred_language,notes\n"
          "SUP-1,Gears Ltd,Mechanical,DE,Essen,51.45,7.01,EUR,NET30,EXW,2019-01-01,active,qualified,Ann,a@g.example,+49 1,de,\n")
    write(tmp_path / "suppliers/SUP-1_Acme_Gears/components.csv",
          "component_id,description,category,share,unit_price,currency,lead_time_days,moq,primary,note\n"
          "CMP-1,Gear,Mechanical,1,2.5,EUR,14,100,Y,\n")
    write(tmp_path / "acme/master/ports.csv", "locode,name,country,lat,lon,mode\nDEHAM,Hamburg,DE,53.54,9.98,sea\nXXBAD,Nowhere,XX,,,sea\n")
    write(tmp_path / "acme/master/logistics_providers.csv", "carrier_id,name,city,country,modes\nLSP-1,Nordhav,Copenhagen,DK,ocean\n")
    write(tmp_path / "acme/erp/open_shipments.csv",
          "shipment_id,carrier_id,mode,reference,supplier_id,po_numbers,material_ids,origin,destination,via,etd,eta,status,last_lat,last_lon,updated_at,note\n"
          "SHP-1,LSP-1,sea,REF1,SUP-1,4500;4501,CMP-1,KRPUS,DEHAM,SGSIN,2026-11-01,2026-12-20,in_transit,50.1,8.2,2026-12-12T10:00:00,\n"
          "SHP-2,LSP-1,air,REF2,SUP-1,4502,,FRA,DEHAM,,2026-11-01,2026-12-21,booked,,,,\n")
    return tmp_path


def test_profiles_carry_coordinates_contact_and_terms(tmp_path):
    p = places.profiles(portal(tmp_path))["SUP-1"]
    assert (p["lat"], p["lon"]) == (51.45, 7.01)
    assert (p["contact"], p["payment_terms"], p["incoterm"], p["language"]) == ("Ann", "NET30", "EXW", "de")
    assert p["src"] == {"file": "suppliers/SUP-1_Acme_Gears/profile.csv", "row": 2}


def test_components_are_keyed_by_the_supplier_next_to_them(tmp_path):
    c = places.components(portal(tmp_path))["SUP-1"]
    assert c == [{"component_id": "CMP-1", "name": "Gear", "category": "Mechanical", "unit_price": 2.5, "currency": "EUR",
                  "lead_time_days": 14.0, "moq": 100.0, "primary": True}]


def test_ports_without_coordinates_are_left_out(tmp_path):
    assert list(places.ports(portal(tmp_path))) == ["DEHAM"]


def test_open_shipments_have_route_carrier_position_and_every_order_part_pair(tmp_path):
    a, b = places.open_shipments(portal(tmp_path))
    assert a["carrier"] == "Nordhav" and a["via"] == ["SGSIN"] and (a["last_lat"], a["last_lon"]) == (50.1, 8.2)
    assert a["carries"] == [["4500", "CMP-1"], ["4501", "CMP-1"]]
    assert b["last_lat"] is None and b["carries"] == [["4502", "*"]]       # no position, no material: still listed


def test_claim_shipments_gain_route_and_position_but_keep_their_own_eta(tmp_path):
    root = portal(tmp_path)
    claim = {"shipment_id": "SHP-1", "reference": "REF1", "eta": "2027-01-02", "status": "delayed", "carries": [["4500", "CMP-1"]]}
    out = places.enrich_shipments(root, [claim, {"shipment_id": "UNKNOWN", "carries": []}])
    assert out[0]["eta"] == "2027-01-02" and out[0]["status"] == "delayed"   # the Claim wins
    assert out[0]["origin"] == "KRPUS" and out[0]["last_lat"] == 50.1
    assert out[1].get("origin") is None                                       # no match: untouched


def test_missing_files_give_empty_results_not_errors(tmp_path):
    assert places.profiles(tmp_path) == {} and places.components(tmp_path) == {} and places.ports(tmp_path) == {}
    assert places.open_shipments(tmp_path) == [] and places.enrich_shipments(tmp_path, []) == []
