"""python test_e2e.py (or pytest): the offline end-to-end run of e2e.py, with its key outcomes asserted."""
import e2e


def test_offline_end_to_end():
    d = e2e.offline(e2e.Transcript(quiet=True))
    final = {c["part_id"]: c for c in d["final"]}
    first = d["cycles"][0]["summary"]["runs"][0]
    assert first["case_id"] == final["P-GUSS"]["case_id"], first  # Line Stopper with the earliest Run-out Day first
    assert final["P-GUSS"]["trigger_type"] == "line_stopper"

    mails = [m for c in d["cycles"] for b in c["cases"].values() for m in b["mails_out"]]
    assert any(f["action"] == "woken" for c in d["cycles"] for f in c["summary"].get("followups", []))
    assert [m["template"] for m in mails].count("no_reply_followup") == 1

    hub = final["P-MOT"]  # out-of-office, then no reply: followed up once, then a person
    assert (hub["state"], hub["human_reason"], hub["mails_out"]) == ("awaiting_human", "escalation", 2), hub
    kow = final["P-GUSS"]  # Polish price increase: switched to price_guard, never accepted, handed to a person
    assert (kow["state"], kow["bundle"], kow["escalation"]["reason"]) == ("awaiting_human", "price_guard", "changed_conditions"), kow
    assert not any("akcept" in m["body"].lower() or "we accept" in m["body"].lower() for m in mails)
    nb = final["P-DICHT"]  # clean confirmation: thanked and closed
    assert (nb["state"], nb["outcome"]) == ("closed", "confirmed_as_agreed"), nb
    assert "requested for 2026-12-22" in next(m["body"] for m in mails if m["to"].endswith("northbridge.example"))

    assert d["api"]["problems"] == [], d["api"]["problems"]
    bad = [s for s in d["surprises"] if any(w in s for w in ("stuck", "rejected", "failed", "no progress", "safety net"))]
    assert bad == [], bad


if __name__ == "__main__":
    test_offline_end_to_end()
    print("test_e2e: all checks passed")
