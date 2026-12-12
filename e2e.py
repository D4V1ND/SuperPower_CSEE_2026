"""End to end: Source Files -> Claims -> Radar -> served.sqlite -> cases -> agents -> review -> mail -> replies -> API.

    python e2e.py --offline            made-up Customer in a temp dir, scripted model, in-memory mail, fake clock
    python e2e.py --live [--send]      data/portal (sync.py, LIO_TOKEN) or data/acme, real AI and agents, dry-run mail
                                       unless --send (SMTP/IMAP from env); --wait-minutes N polls the inbox
    common: --limit N (cases per cycle), --case ID (run one case), --json out.json (full transcript)

No mode is the default: offline when the OpenAI API cannot be reached, else live. Offline replaces only the LLM
(pipeline.ai and the Agents SDK model), the portal and the mail server; every other step is the real code. The
transcript is built from what the chain writes anyway: the session log, the case store's audit log and messages.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from data_factory import backend, documents, pipeline, radar  # noqa: E402
from agent_factory import factory, review, runner  # noqa: E402
from toolkit import casestore as cs  # noqa: E402
from toolkit.config import load_config  # noqa: E402
from toolkit.manager import build_manager  # noqa: E402
from toolkit.session_log import SessionLog  # noqa: E402
from toolkit.transport import DryRunTransport, InboundMail, InMemoryTransport  # noqa: E402

SENDER = "einkauf@brandt-pumpen.example"
T0 = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)  # Monday; the stock count is Friday 11 Dec


# ====================================================================== transcript

class Transcript:
    """Prints a compact, readable line and keeps the structured record for --json."""

    def __init__(self, quiet=False):
        self.quiet, self.data = quiet, {"stages": {}, "cycles": [], "final": [], "api": {}, "surprises": []}

    def say(self, text=""):
        if not self.quiet:
            print(text)

    def surprise(self, text):
        self.data["surprises"].append(text)


def short(v, n=70):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 3] + "..."


def args_text(args):
    return ", ".join(f"{k}={short(v, 60)}" for k, v in args.items() if k not in ("evidence",))


def indent(text, pad="      | "):
    return "\n".join(pad + ln for ln in text.splitlines())


# ====================================================================== stages 1-4: data

def data_stages(t: Transcript, src: Path, out: Path):
    db = pipeline.build(src, out)
    as_of, start, results, conflicts = radar.radar(out)
    backend.DATA = out
    backend.publish()
    con = sqlite3.connect(db)
    claims = {o: con.execute(f"select count(*) from claim_{o}").fetchone()[0] for o in pipeline.OBJECTS}
    look = con.execute("select src_file, src_row, object, reason from needs_a_look").fetchall()
    docs = con.execute("select src_file, kind, language from document").fetchall()
    con.close()
    chase = backend.chase_list()
    t.data["stages"] = {"claims": claims, "documents": docs, "needs_a_look": look, "conflicts": conflicts,
                        "as_of": str(as_of), "first_production_day": str(start), "run_out": results,
                        "open_lines_to_chase": len(chase)}
    t.say("== 1. Source Files -> Claims (pipeline.build + documents)")
    t.say("   Claims: " + ", ".join(f"{k} {v}" for k, v in claims.items() if v))
    for f, kind, lang in docs:
        t.say(f"   document {f}: {kind} ({lang})")
    t.say(f"   Needs-a-Look: {len(look)}")
    for f, row, obj, why in look:
        t.say(f"     - {f} row {row} {obj or ''}: {why}")
    t.say(f"== 2. Radar (stock as of {as_of}, first production day {start})")
    t.say(f"   Conflicts: {len(conflicts)}")
    for c in conflicts:
        t.say(f"     - {c['fact']}: used {c['used']}; claims {c['claims']}")
    stoppers = {(c["order_number"], c["part_id"]) for c in chase if c["line_stopper"]}
    for r in sorted(results, key=lambda r: r["run_out_day"] or "9999"):
        mark = [f"{o}" for o, p in stoppers if p == r["part_id"]]
        t.say(f"   {r['run_out_day'] or 'none':<10} {r['part_id']:<10} stock {r['stock'] or 0:>7g}  use/day "
              f"{r['daily_use']:>5g}  next {r['next_arrival'] or '-'}" + (f"  LINE STOPPER (order {', '.join(mark)})" if mark else ""))
    t.say(f"== 3. Published served.sqlite; /api/chase lists {len(chase)} open lines to chase")
    for c in chase:
        t.say(f"   {c['order_number']} {c['part_id']} {c['supplier']['name']} ({c['supplier']['language']}): "
              f"{', '.join(c['reasons'])}" + ("  [Line Stopper]" if c["line_stopper"] else ""))


# ====================================================================== stage 5+: cycles

class Watermark:
    """What the chain wrote since the last look: audit rows, messages, session-log lines."""

    def __init__(self, tm, log_path):
        self.tm, self.log = tm, SessionLog(log_path)
        self.audit = self.msg = self.lines = 0
        self.take()

    def take(self):
        db = self.tm.case_db
        audit = [dict(r) for r in db.execute("select * from audit_log where seq > ? order by seq", (self.audit,))]
        msgs = [dict(r) for r in db.execute("select rowid, * from message where rowid > ? order by rowid", (self.msg,))]
        lines = self.log.read()[self.lines:]
        self.audit = db.execute("select coalesce(max(seq), 0) from audit_log").fetchone()[0]
        self.msg = db.execute("select coalesce(max(rowid), 0) from message").fetchone()[0]
        self.lines += len(lines)
        return audit, msgs, lines


def case_head(tm, cid):
    c = cs.get_case(tm.case_db, cid)
    sup = (tm.claims_db.execute("select name, language, email from supplier where supplier_id=?", (c["supplier_id"],))
           .fetchone() or (c["supplier_id"], "?", "?"))
    ro = runner.chase_priority(tm, c)
    return c, f"{cid}  {c['trigger_type']}  order {c['order_number']}/{c['line_number']}  {c['part_id']}  " \
              f"{sup[0]} ({sup[1]})  run-out {ro[1] if ro[1] != '9999-12-31' else 'none'}"


def cycle(t: Transcript, tm, label: str, log_path, mark: Watermark, limit=None, case_id=None):
    t.say(f"\n== {label}  (clock {tm.clock().isoformat(timespec='minutes')})")
    out = runner.run_case(case_id, tm) if case_id else runner.run_cycle(tm, limit=limit)
    summary = {"runs": [out]} if case_id else out
    audit, msgs, lines = mark.take()
    rec = {"label": label, "clock": tm.clock().isoformat(), "summary": summary, "cases": {}}
    if summary.get("opened"):
        t.say(f"   detect opened {len(summary['opened'])}: {', '.join(summary['opened'])}")
    for f in summary.get("followups") or []:
        t.say(f"   follow-up {f['followup_id']}: {f['action']}")
    if summary.get("skipped_by_limit"):
        t.say(f"   skipped by --limit: {summary['skipped_by_limit']}")
    for u in (summary.get("inbox") or {}).get("unmatched", []):
        t.say(f"   unmatched mail from {u['sender']}: {u['subject']}")
        t.surprise(f"{label}: unmatched inbound mail from {u['sender']} ({u['subject']})")
    runs = {r["case_id"]: (i, r) for i, r in enumerate(summary.get("runs") or [], 1)}
    touched = list(runs) + sorted({x["case_id"] for x in audit + msgs if x["case_id"]} - set(runs))
    for cid in touched:
        rec["cases"][cid] = case_block(t, tm, cid, runs.get(cid), audit, msgs, lines, label)
    t.data["cycles"].append(rec)
    return summary


def case_block(t, tm, cid, run, audit, msgs, lines, label):
    case, head = case_head(tm, cid)
    mine_a = [a for a in audit if a["case_id"] == cid]
    mine_m = [m for m in msgs if m["case_id"] == cid]
    calls = [ln for ln in lines if ln.get("case_id") == cid and ln["kind"] == "tool_call"]
    runs_log = [ln for ln in lines if ln.get("case_id") == cid and ln["kind"] == "agent_run"]
    reviews = [a for a in mine_a if a["tool"] == "review"]
    outbound = [m for m in mine_m if m["direction"] == "out"]
    block = {"head": head, "tool_calls": [], "mails_out": [], "mails_in": [], "transitions": [], "run": run and run[1]}
    t.say(f"\n -- {head}")
    if run:
        i, r = run
        t.say(f"   run #{i} in Chase Priority: agent {r['agent']}, bundle {r['bundle']}, wake {r['wake']}")
    for m in (m for m in mine_m if m["direction"] == "in"):
        cl = json.loads(m["classification"] or "{}")
        ex = {k: v for k, v in (cl.get("extracted") or {}).items() if v not in (None, False, [], "")}
        t.say(f"   <- inbound from {m['supplier_id']}: {m['subject']}")
        t.say(indent(m["body_text"]))
        t.say(f"      reading: {cl.get('category')} (confidence {cl.get('confidence')}, lang {cl.get('language')}, "
              f"needs_human {cl.get('needs_human')}) {short(ex, 140)} {cl.get('info') or ''}")
        block["mails_in"].append({"subject": m["subject"], "body": m["body_text"], "classification": cl})
    for a in mine_a:
        if a["tool"] == "bundle_switch":
            t.say(f"   bundle switch ({a['decision']}): {short(a['input'], 120)}")
    for c in calls:
        args = c["args"]
        t.say(f"   . {c['tool']}({args_text(args)}) -> {c['status']}: {c['result_summary']}")
        block["tool_calls"].append({k: c[k] for k in ("tool", "args", "status", "result_summary")})
        if c["status"] != "ok":
            t.surprise(f"{label} {cid}: {c['tool']} {c['status']}: {c['result_summary']}")
        reached_review = c["tool"] in ("send_email", "reply_email", "send_rfq") and (
            c["status"] == "ok" or "review:" in c["result_summary"])
        if reached_review and reviews:
            rv = reviews.pop(0)
            reasons = (json.loads(rv["output"] or "{}")).get("reasons") or []
            t.say(f"     review: {rv['decision']}" + (f" ({'; '.join(reasons)})" if reasons else ""))
            if rv["decision"] == "rejected":
                t.surprise(f"{label} {cid}: review rejected {c['tool']}: {'; '.join(reasons)}")
        if reached_review and c["status"] == "ok" and outbound:
            m = outbound.pop(0)
            to = (tm.claims_db.execute("select email from supplier where supplier_id=?", (m["supplier_id"],)).fetchone() or ["?"])[0]
            t.say(f"     -> mail to {to}  [{m['template']}]\n      Subject: {m['subject']}")
            t.say(indent(m["body_text"]))
            block["mails_out"].append({"to": to, "template": m["template"], "subject": m["subject"], "body": m["body_text"]})
    for m in outbound:  # mail no agent tool call explains (approved drafts, system sends)
        t.say(f"     -> mail [{m['template']}] {m['subject']}")
        block["mails_out"].append({"template": m["template"], "subject": m["subject"], "body": m["body_text"]})
    for a in mine_a:
        if a["tool"] == "audit_note" and not a["decision"].startswith(("allowed", "denied", "error", "needs_approval", "dedup")):
            t.say(f"   note: {a['decision']}: {(json.loads(a['output'] or '{}')).get('rationale', '')}")
        if a["decision"] == "transition":
            note = (json.loads(a["input"] or "{}")).get("note", "")
            t.say(f"   state {a['state_before']} -> {a['state_after']}  ({a['actor']}, {a['tool']}: {short(note, 90)})")
            block["transitions"].append([a["state_before"], a["state_after"], a["actor"], note])
    for ln in runs_log:
        if ln["agent_id"] != "reply_reader":
            t.say(f"   agent {ln['status']}: {ln.get('result_summary', '')}")
    if run:
        r = run[1]
        if r.get("error"):
            t.surprise(f"{label} {cid}: agent run failed: {r['error']}")
            t.say(f"   ! run error: {r['error']}")
        if r.get("safety_net"):
            t.surprise(f"{label} {cid}: agent made no progress, safety net escalated")
    case = cs.get_case(tm.case_db, cid)
    t.say(f"   now: {case['state']}" + (f" ({case['human_reason']})" if case["human_reason"] else "")
          + (f" outcome {case['outcome']}" if case["outcome"] else "") + f", bundle {case['bundle']}")
    return block


def final(t: Transcript, tm, sent):
    t.say("\n== Final states")
    rows = [cs.case_dict(r) for r in tm.case_db.execute('select * from "case"')]
    rows.sort(key=lambda c: runner.chase_priority(tm, c))
    t.say(f"   {'case':<15} {'trigger':<18} {'order':<9} {'part':<9} {'sup':<6} {'bundle':<20} out in  "
          f"{'state':<22} outcome / escalation")
    for c in rows:
        n = dict(tm.case_db.execute("select direction, count(*) from message where case_id=? and status in "
                                    "('sent','received') group by direction", (c["case_id"],)).fetchall())
        esc = tm.case_db.execute("select reason, brief from escalation where case_id=? order by rowid desc limit 1",
                                 (c["case_id"],)).fetchone()
        why = c["outcome"] or (f"{esc['reason']}: {esc['brief']}" if esc else (c.get("pending_action") or "")) or ""
        st = c["state"] + (f"({c['human_reason']})" if c["human_reason"] else "")
        t.say(f"   {c['case_id']:<15} {c['trigger_type']:<18} {c['order_number'] + '/' + c['line_number']:<9} "
              f"{c['part_id']:<9} {c['supplier_id']:<6} {c['bundle']:<20} {n.get('out', 0):>3} {n.get('in', 0):>2}  "
              f"{st:<22} {short(why, 80)}")
        pending = cs.list_followups(tm.case_db, c["case_id"], ("pending",))
        t.data["final"].append({**{k: c[k] for k in ("case_id", "trigger_type", "order_number", "line_number", "part_id",
                                                     "supplier_id", "bundle", "state", "human_reason", "outcome")},
                                "mails_out": n.get("out", 0), "mails_in": n.get("in", 0),
                                "escalation": dict(esc) if esc else None, "pending_followups": len(pending)})
        if c["state"] == "awaiting_reply" and not pending:
            t.surprise(f"{c['case_id']} is stuck: awaiting_reply with no follow-up pending")
        if c["state"] not in ("closed", "awaiting_human") and n.get("out", 0) == 0:
            t.surprise(f"{c['case_id']} made no progress: {c['state']} and no mail sent")
    t.say(f"   mail through the transport: {len(sent)}")


# ====================================================================== API

def api_check(t: Transcript, tm, out: Path, case_db: Path, log_path: Path, sent):
    from fastapi.testclient import TestClient
    import app.main as web
    problems, notes = [], []
    with mock.patch.multiple(web, CLAIMS_DB=out / "served.sqlite", CASE_DB=case_db, SESSION_LOG=log_path):
        api = TestClient(web.app)  # no `with`: the lifespan's refresh thread stays off
        get = lambda p: api.get(p).json()
        cases, radar_rows, chase = get("/api/cases"), get("/api/radar"), get("/api/chase")
        conflicts, look = get("/api/conflicts"), get("/api/needs-a-look")
        store = {c["case_id"]: cs.case_dict(c) for c in tm.case_db.execute('select * from "case"')}
        if {c["case_id"] for c in cases} != set(store):
            problems.append(f"/api/cases lists {sorted(c['case_id'] for c in cases)}, store has {sorted(store)}")
        chase_key = {(c["order_number"], c["part_id"]): c for c in chase}
        for c in cases:
            s = store.get(c["case_id"]) or {}
            for k in ("state", "bundle", "outcome", "human_reason", "need_date"):
                if c[k] != s.get(k):
                    problems.append(f"{c['case_id']}: /api/cases {k}={c[k]!r}, store {s.get(k)!r}")
            d = get(f"/api/cases/{c['case_id']}")
            n = tm.case_db.execute("select count(*) from message where case_id=?", (c["case_id"],)).fetchone()[0]
            if len(d["messages"]) != n:
                problems.append(f"{c['case_id']}: detail shows {len(d['messages'])} messages, store {n}")
            audits = tm.case_db.execute("select count(*) from audit_log where case_id=?", (c["case_id"],)).fetchone()[0]
            if sum(e["kind"] == "audit" for e in d["trace"]) != audits:
                problems.append(f"{c['case_id']}: trace shows {sum(e['kind'] == 'audit' for e in d['trace'])} audit rows, store {audits}")
            ch = chase_key.get((c["order_number"], c["part_id"]))
            if ch and c["line_stopper"] != ch["line_stopper"]:
                notes.append(f"{c['case_id']} ({c['order_number']}): case board says line_stopper={c['line_stopper']}, "
                             f"/api/chase says {ch['line_stopper']} ({', '.join(ch['reasons'])})")
            if c["run_out_day"] != next((r["run_out_day"] for r in radar_rows if r["part_id"] == c["part_id"]), None):
                problems.append(f"{c['case_id']}: case board run-out {c['run_out_day']} differs from /api/radar")
        bodies = {m.body for m in sent}
        stored = {r[0] for r in tm.case_db.execute("select body_text from message where direction='out' and status='sent'")}
        if bodies != stored:
            problems.append(f"transport sent {len(bodies)} bodies, store holds {len(stored)} sent bodies, not the same")
        con = sqlite3.connect(out / "served.sqlite")
        if len(conflicts) != con.execute("select count(*) from conflicts").fetchone()[0]:
            problems.append("/api/conflicts count differs from served.sqlite")
        if len(look["refused"]) != con.execute("select count(*) from needs_a_look").fetchone()[0]:
            problems.append("/api/needs-a-look refused count differs from served.sqlite")
        con.close()
    t.data["api"] = {"cases": [{k: c[k] for k in ("case_id", "state", "line_stopper", "run_out_day")} for c in cases],
                     "radar": len(radar_rows), "chase": len(chase), "conflicts": len(conflicts),
                     "needs_a_look": len(look["refused"]), "questions": len(look["questions"]),
                     "problems": problems, "notes": notes}
    t.say("\n== API (FastAPI TestClient against served.sqlite and cases.sqlite)")
    t.say(f"   /api/cases {len(cases)} (board order: {', '.join(c['case_id'][-3:] + ':' + c['state'] for c in cases)})")
    t.say(f"   /api/radar {len(radar_rows)} parts, /api/chase {len(chase)} lines, /api/conflicts {len(conflicts)}, "
          f"/api/needs-a-look {len(look['refused'])} refused + {len(look['questions'])} questions")
    t.say("   consistent with the case store" if not problems else "   INCONSISTENT:")
    for p in problems:
        t.say(f"     ! {p}")
        t.surprise(f"API: {p}")
    for n in notes:
        t.say(f"     ~ {n}")
        t.surprise(f"API: {n}")


def wrap_up(t: Transcript, tm, out, case_db, log_path, sent):
    final(t, tm, sent)
    api_check(t, tm, out, case_db, log_path, sent)
    t.say("\n== Surprises" + ("" if t.data["surprises"] else ": none"))
    for s in t.data["surprises"]:
        t.say(f"   - {s}")


# ====================================================================== offline: the made-up Customer

def write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def made_up_customer(root: Path):
    """Brandt Pumpenwerk (made up): German ERP exports, a Polish, a German and an English Supplier, one German
    Order Confirmation PDF. Pre-written Recipes for these Layouts only, as the pipeline tests do."""
    from tests.data_factory.test_documents import pdf
    from tests.data_factory.test_pipeline import field, recipe
    src = root / "portal"
    write(src / "erp" / "Bestellungen.csv",
          "Bestell-Nr.;Pos.;Lieferant;Artikel;Menge;Preis;Bestelldatum;Wunschtermin;Liefertermin;Status\n"
          "5001;10;1;P-GUSS;2.000;4,50;01.12.2026;18.12.2026;;offen\n"           # unconfirmed, wanted after run-out
          "5002;10;2;P-MOT;1.500;12,40;20.11.2026;21.12.2026;21.12.2026;offen\n"  # the PDF confirms 08.01.2027
          "5003;10;3;P-DICHT;600;1,80;02.12.2026;22.12.2026;;offen\n"            # unconfirmed, in time
          "5004;10;3;P-DICHT;400;1,80;03.12.2026;2026-12-30;;offen\n"            # ISO date in a German column: refused
          "4990;10;1;P-GUSS;1.000;4,50;01.11.2026;20.11.2026;20.11.2026;geliefert\n")
    write(src / "erp" / "Wareneingang.csv", "Bestellung;Artikel;Menge;Datum\n4990;P-GUSS;1.000;19.11.2026\n")
    write(src / "stamm" / "Lieferanten.csv", "Lief.-Nr.;Name;Land;E-Mail;Sprache\n"
          "1;Odlewnia Kowalski Sp. z o.o.;PL;zamowienia@kowalski.example;pl\n"
          "2;Huber Elektronik GmbH;DE;vertrieb@huber-elektronik.example;de\n"
          "3;Northbridge Seals Ltd;GB;orders@northbridge.example;en\n")
    write(src / "stamm" / "Konditionen.csv", "Artikel;Lieferant;Preis;Währung;Lieferzeit (Tage)\n"
          "P-GUSS;1;4,50;EUR;30\nP-MOT;2;12,40;EUR;21\nP-DICHT;3;1,80;EUR;14\n")
    write(src / "lager" / "Lagerbestand.csv", "Artikel;Bezeichnung;Bestand;Stand\n"
          "P-GUSS;Pumpengehäuse;300;11.12.2026\nP-MOT;Motorplatine;800;11.12.2026\nP-DICHT;Dichtungssatz;1.000;11.12.2026\n")
    write(src / "plan" / "Stueckliste.csv", "Produkt;Teil;Menge\nPX-200;P-GUSS;1\nPX-200;P-MOT;1\nPX-200;P-DICHT;1\n")
    write(src / "plan" / "Produktionsplan.csv", "Produkt;Stück/Woche\nPX-200;500\n")
    (src / "post").mkdir()
    (src / "post" / "AB_Huber_5002.pdf").write_bytes(pdf([
        "Huber Elektronik GmbH - Auftragsbestaetigung AB-7781\nIhre Bestellung 5002 vom 20.11.2026\n"
        "Pos. 10 Ihre Art.-Nr. P-MOT Motorplatine 1.500 Stk 12,40 EUR\nLiefertermin: 08.01.2027"]))
    with (root / "portal-changes.jsonl").open("w", encoding="utf-8") as log:
        for p in src.rglob("*.*"):
            log.write(json.dumps({"time": "2026-12-11T22:00:00+01:00", "path": p.relative_to(src).as_posix(), "kind": "new"}) + "\n")
    de = {"date_format": "%d.%m.%Y"}
    sup = {"id_template": "L-{:03d}"}
    status = [{"raw": "offen", "value": "open"}, {"raw": "geliefert", "value": "delivered"}]
    rec = root / "recipes"
    rec.mkdir()
    for n, r in enumerate([
        recipe(["Bestell-Nr.", "Pos.", "Lieferant", "Artikel", "Menge", "Preis", "Bestelldatum", "Wunschtermin",
                "Liefertermin", "Status"], 1, [("order_line", [
                    field("order_number", "Bestell-Nr."), field("line_number", "Pos."), field("supplier_id", "Lieferant", **sup),
                    field("part_id", "Artikel"), field("quantity", "Menge", thousands="."),
                    field("unit_price", "Preis", decimal=","), field("order_date", "Bestelldatum", **de),
                    field("requested_date", "Wunschtermin", **de), field("promised_date", "Liefertermin", **de),
                    field("status", "Status", values=status)])]),
        recipe(["Bestellung", "Artikel", "Menge", "Datum"], 1, [("goods_receipt", [
            field("order_number", "Bestellung"), field("part_id", "Artikel"), field("quantity", "Menge", thousands="."),
            field("receipt_date", "Datum", **de)])]),
        recipe(["Lief.-Nr.", "Name", "Land", "E-Mail", "Sprache"], 1, [("supplier", [
            field("supplier_id", "Lief.-Nr.", **sup), field("name", "Name"), field("country", "Land"),
            field("email", "E-Mail"), field("language", "Sprache")])]),
        recipe(["Artikel", "Lieferant", "Preis", "Währung", "Lieferzeit (Tage)"], 1, [("agreed_terms", [
            field("part_id", "Artikel"), field("supplier_id", "Lieferant", **sup), field("unit_price", "Preis", decimal=","),
            field("currency", "Währung"), field("lead_time_days", "Lieferzeit (Tage)")])]),
        recipe(["Artikel", "Bezeichnung", "Bestand", "Stand"], 1, [
            ("stock", [field("part_id", "Artikel"), field("quantity", "Bestand", thousands="."), field("as_of", "Stand", **de)]),
            ("part", [field("part_id", "Artikel"), field("name", "Bezeichnung")])]),
        recipe(["Produkt", "Teil", "Menge"], 1, [("bom", [
            field("product_id", "Produkt"), field("part_id", "Teil"), field("qty_per", "Menge")])]),
        recipe(["Produkt", "Stück/Woche"], 1, [("production_plan", [
            field("product_id", "Produkt"), field("units_per_week", "Stück/Woche")])]),
    ]):
        (rec / f"{n}.json").write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
    return src


HUBER_OC = documents.Document(kind="order_confirmation", language="de", document_date=date(2026, 12, 10), lines=[
    documents.Line(order_number="5002", line_number="10", part_number="P-MOT", customers_part_number=True,
                   confirmed_date=date(2027, 1, 8), confirmed_qty=1500, confirmed_price=12.4, currency="EUR",
                   drawing_rev=None, page=1)])


def offline_ai(instructions, content, schema):
    """pipeline.ai offline: reads the one PDF of the made-up Customer. Recipes are pre-written, so nothing else."""
    if schema is documents.Document and "AB-7781" in str(content):
        return HUBER_OC
    raise AssertionError(f"offline run asked the AI for {schema.__name__}: add it to the made-up Customer")


# Supplier replies, each in its Supplier's language, with what a careful reader would extract from it.
REPLIES = {
    "L-001": ("Dzień dobry,\npotwierdzamy zamówienie 5001 poz. 10: 2000 szt., dostawa 18.12.2026.\n"
              "Od 01.12.2026 obowiązuje nowy cennik: cena jednostkowa 4,95 EUR.\nPozdrawiam\nAnna Kowalska",
              {"category": "changed_conditions", "confidence": 0.92, "language": "pl",
               "extracted": {"confirmed_date": "2026-12-18", "confirmed_quantity": 2000, "unit_price": 4.95,
                             "currency": "EUR", "price_changed": True, "reason": "new price list from 2026-12-01"},
               "evidence": [{"field": "confirmed_date", "quote": "dostawa 18.12.2026"},
                            {"field": "confirmed_quantity", "quote": "2000 szt."},
                            {"field": "unit_price", "quote": "cena jednostkowa 4,95 EUR"}]}),
    "L-003": ("Hello,\nwe confirm your order 5003 line 10: 600 pcs at 1.80 EUR each, delivery on 22 Dec 2026.\n"
              "Best regards\nTom Ashby, Northbridge Seals",
              {"category": "confirms", "confidence": 0.95, "language": "en",
               "extracted": {"confirmed_date": "2026-12-22", "confirmed_quantity": 600, "unit_price": 1.8, "currency": "EUR"},
               "evidence": [{"field": "confirmed_date", "quote": "delivery on 22 Dec 2026"},
                            {"field": "confirmed_quantity", "quote": "600 pcs"},
                            {"field": "unit_price", "quote": "1.80 EUR"}]}),
    "L-002": ("Vielen Dank für Ihre Nachricht. Ich bin bis einschließlich 04.01.2027 nicht im Büro und habe keinen "
              "Zugriff auf meine E-Mails.\n(Automatische Antwort)",
              {"category": "auto_reply", "confidence": 0.97, "language": "de",
               "extracted": {"auto_reply_return_date": "2027-01-04"}}),
}


# ---------------------------------------------------------------------- the scripted model

def _facts(instructions: str) -> dict:
    """The '# This run' block the runner renders into the prompt (AgentSpec.render)."""
    out = {}
    for ln in (instructions or "").split("# This run\n", 1)[-1].splitlines():
        k, _, v = ln.partition(": ")
        out[k] = json.loads(v) if v[:1] in "{[" or v == "null" else v  # render() writes strings raw
    return out


def _num(v):
    return f"{float(v):g}"


def chase_agent(ctx: dict, offered: set):
    """What a careful agent following specs.py does, as a generator: yield a tool call, receive its result.
    Arguments come from the prompt facts and from real tool results, never from the scenario."""
    o, ln, p, s = ctx["order_number"], ctx["line_number"], ctx["part_id"], ctx["supplier_id"]
    jobs, wake, did = ctx["bundle"].split("+"), ctx["wake_reason"], []
    stopper = ctx["trigger"] == "line_stopper"
    deadline = date.fromisoformat(ctx["today"])
    for _ in range(1 if stopper else 3):
        deadline += timedelta(days=1)
        while deadline.weekday() >= 5:
            deadline += timedelta(days=1)
    ev_line = []

    def call(name, **args):
        if name not in offered:  # a real model never sees a tool outside its bundle
            did.append(f"{name} not offered")
            return {"ok": False, "error": "not_offered"}
        return (yield ("tool", name, args))

    def line():
        r = yield from call("get_order_line", order_number=o, part_id=p)
        item = r["result"]["items"][0]
        src = (item.get("sources") or [{}])[0]
        ev_line[:] = [{"source_file": src.get("src_file", "order_state"), "row": src.get("src_row"),
                       "fact": "ordered_qty", "value": _num(item["ordered_qty"])}]
        return item

    def send(template, values, ask):
        r = yield from call("send_email", supplier_id=s, template=template, evidence=ev_line,
                            facts={"order_number": o, "line_number": ln, "part_id": p, "ask": ask, "values": values,
                                   "deadline": deadline.isoformat()})
        if r.get("ok"):
            did.append(f"sent {template}")
            return r["result"]["message_id"]
        did.append(f"{template} refused ({r.get('error')})")
        if "chase_limit" in r.get("message", "") or r.get("gate") == "chase_cap":
            yield from escalate("no_reply", "Supplier has not answered the chases.")
        return None

    def escalate(reason, brief, flags=(), options=None):
        opts = options or [{"key": "call", "label": "Call the Supplier", "consequence": "a person takes the case"},
                           {"key": "wait", "label": "Wait for the Supplier", "consequence": "risk to the line"}]
        r = yield from call("escalate_to_human", reason=reason, brief=brief, options=opts, recommended=opts[0]["key"],
                            flags=list(flags), evidence=ev_line or [{"source_file": "case", "row": None, "fact": "order",
                                                                    "value": f"{o}/{ln}"}])
        did.append(f"escalated {reason}" if r.get("ok") else f"escalation refused ({r.get('error')})")

    def open_confirmation_chase():
        item = yield from line()
        yield from call("get_agreed_terms", part_id=p, supplier_id=s)
        yield from call("get_supplier", supplier_id=s)
        yield from call("check_deadline_risk", order_number=o, line_number=ln)
        return (yield from send("late_confirmation", {"qty": _num(item["ordered_qty"]), "need_date": ctx["need_date"]},
                                "confirm quantity, price and delivery date"))

    def open_delivery_watch():
        item = yield from line()
        yield from call("get_shipments", order_number=o, part_id=p)
        yield from call("get_run_out", part_id=p)
        risk = (yield from call("check_deadline_risk", order_number=o, line_number=ln)).get("result") or {}
        return (yield from send("shipment_delay", {"old_date": item["requested_date"], "new_date": risk.get("effective_arrival"),
                                                   "need_date": ctx["need_date"]}, "earlier or partial delivery"))

    def open_price_guard():
        yield from line()
        yield from call("get_agreed_terms", part_id=p, supplier_id=s)
        pc = (yield from call("check_price", supplier_id=s, part_id=p, order_number=o, line_number=ln)).get("result") or {}
        if pc.get("verdict") in ("WITHIN_TOLERANCE", "BELOW_CONTRACT", None):
            did.append(f"price {pc.get('verdict')}: nothing to do")
            return None
        return (yield from send("price_pushback", {"ordered_price": _num(pc["checked_price"]), "currency": pc["contract_currency"],
                                                   "contract_price": _num(pc["contract_price"])}, "confirm the agreed price"))

    def open_quantity_guard():
        item = yield from line()
        q = (yield from call("check_quantity", order_number=o, line_number=ln)).get("result") or {}
        yield from call("get_run_out", part_id=p)
        return (yield from send("quantity_query", {"qty": _num(item["ordered_qty"]), "confirmed_qty": _num(q.get("confirmed") or 0)},
                                "confirm the ordered quantity"))

    def open_data_check():
        yield from line()
        for name, a in (("get_receipts", {"order_number": o}), ("get_stock", {"part_id": p}),
                        ("get_conflicts", {"order_number": o}), ("check_quantity", {"order_number": o, "line_number": ln})):
            yield from call(name, **a)
        yield from escalate("data_conflict", "Our sources disagree about this Order Line; a person should confirm which Claim is right.")
        return None

    if wake == "reply_received":
        last = ctx.get("last_reply") or {}
        cl = last.get("classification") or {}
        ex = cl.get("extracted") or {}
        yield from line()
        if cl.get("category") == "confirms":
            r = yield from call("reply_email", in_reply_to=last["message_id"], template="thanks_close", evidence=ev_line,
                                facts={"order_number": o, "line_number": ln, "part_id": p})
            did.append("thanked" if r.get("ok") else f"thanks refused ({r.get('error')})")
            v = (yield from call("case_get"))["result"]["version"]
            r = yield from call("case_update", to_state="closed", outcome="confirmed_as_agreed", expected_version=v,
                                note=f"Supplier confirmed {_num(ex.get('confirmed_quantity') or 0)} at "
                                     f"{ex.get('unit_price')} {ex.get('currency') or ''} for {ex.get('confirmed_date')}")
            did.append("closed" if r.get("ok") else f"close refused ({r.get('error')})")
        elif cl.get("category") == "changed_conditions" and (ex.get("price_changed") or ex.get("quantity_changed")):
            if ex.get("price_changed") and "check_price" in offered:
                yield from call("check_price", supplier_id=s, part_id=p, order_number=o, line_number=ln,
                                offered_price=ex.get("unit_price"), offered_currency=ex.get("currency"))
            flags = [f for f in ("price_changed", "quantity_changed", "date_changed") if ex.get(f)]
            yield from escalate("changed_conditions", f"Supplier changed {', '.join(flags)}: {ex.get('reason') or ''}".strip(),
                                flags, [{"key": "hold", "label": "Hold the Agreed Terms", "consequence": "supplier may delay"},
                                        {"key": "accept", "label": "Accept the new terms", "consequence": "higher spend"}])
        elif cl.get("category") == "changed_conditions" and ex.get("confirmed_date") and ctx.get("need_date") \
                and ex["confirmed_date"] <= ctx["need_date"]:
            v = (yield from call("case_get"))["result"]["version"]
            yield from call("case_update", to_state="closed", outcome="conditions_accepted", expected_version=v,
                            note=f"new date {ex['confirmed_date']} is before the need date")
            did.append("closed, new date in time")
        else:
            yield from escalate(cl.get("category") if cl.get("category") in ("cannot_deliver", "question_or_partial") else "unclear",
                                f"Supplier reply needs a person: {cl.get('category')}")
    elif wake == "followup_due":
        item = yield from line()
        yield from call("case_get")
        values = {"need_date": ctx["need_date"]}
        if jobs[0] == "confirmation_chase":
            values["qty"] = _num(item["ordered_qty"])
        if mid := (yield from send("no_reply_followup", values, "please answer")):
            yield from call("schedule_followup", after_hours=4 if stopper else 24, reason="no_reply", anchor_message_id=mid)
    else:
        first = None
        for job in jobs:
            if job != "data_check" and "send_email" not in offered:
                yield from escalate("policy_block", f"Bundle {ctx['bundle']} offers no send_email: cannot chase the Supplier.")
                break
            mid = yield from {"confirmation_chase": open_confirmation_chase, "delivery_watch": open_delivery_watch,
                              "price_guard": open_price_guard, "quantity_guard": open_quantity_guard,
                              "data_check": open_data_check}[job]()
            first = first or mid
        if first:
            yield from call("schedule_followup", after_hours=4 if stopper else 24, reason="no_reply", anchor_message_id=first)
    yield from call("audit_note", decision="; ".join(did) or "nothing", rationale=f"{wake} on {o}/{ln} with bundle {ctx['bundle']}")
    action = "escalated" if any(d.startswith("escalated") for d in did) else "closed" if "closed" in " ".join(did) else \
        "replied" if "thanked" in did else "sent" if any(d.startswith("sent") for d in did) else "nothing"
    yield ("final", {"action": action, "summary": "; ".join(did) or "nothing to do"})


def reader_agent(text: str, readings: dict):
    """reply_reader: what a careful reader extracts. The scenario holds one reading per Supplier reply."""
    for body, reading in readings.items():
        if body in text:
            yield ("final", reading)
            return
    yield ("final", {"category": "unclear", "confidence": 0.2, "needs_human": True})


def _fake_model_cls():
    from agents.items import ModelResponse
    from agents.models.interface import Model
    from agents.usage import Usage
    from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

    class FakeLLM(Model):
        """Offline stand-in for the model (the one thing replaced besides portal and mail). The Agents SDK runs the
        real loop: tools are the bundle's FunctionTools, so every call goes through ToolManager.call and its gates."""

        def __init__(self, spec, readings):
            self.spec, self.readings, self.gen, self.n = spec, readings, None, 0

        async def get_response(self, system_instructions, input, model_settings, tools, *a, **k):
            if self.gen is None:
                text = input if isinstance(input, str) else " ".join(
                    str(i.get("content") if isinstance(i, dict) else getattr(i, "content", "")) for i in input)
                self.gen = reader_agent(text, self.readings) if self.spec.name == "reply_reader" else \
                    chase_agent(_facts(system_instructions), {getattr(x, "name", "") for x in tools})
                step = next(self.gen)
            else:
                outs = [i for i in input if (i.get("type") if isinstance(i, dict) else getattr(i, "type", "")) == "function_call_output"]
                last = outs[-1]["output"] if isinstance(outs[-1], dict) else outs[-1].output
                step = self.gen.send(json.loads(last))
            self.n += 1
            if step[0] == "tool":
                item = ResponseFunctionToolCall(id=f"fc_{self.n}", call_id=f"call_{self.n}", type="function_call",
                                                name=step[1], arguments=json.dumps(step[2], default=str), status="completed")
            else:
                item = ResponseOutputMessage(id=f"msg_{self.n}", type="message", role="assistant", status="completed",
                                             content=[ResponseOutputText(type="output_text", text=json.dumps(step[1]),
                                                                         annotations=[])])
            return ModelResponse(output=[item], usage=Usage(), response_id=None)

        def stream_response(self, *a, **k):
            raise NotImplementedError

    return FakeLLM


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def offline(t: Transcript, limit=None, case_id=None, keep: Path | None = None):
    from agents import set_tracing_disabled
    FakeLLM = _fake_model_cls()
    set_tracing_disabled(True)
    with contextlib.ExitStack() as stack:
        root = keep or Path(stack.enter_context(tempfile.TemporaryDirectory()))
        log_path, case_db = root / "sessions.jsonl", root / "cases.sqlite"
        stack.enter_context(mock.patch.object(pipeline, "ai", offline_ai))
        stack.enter_context(mock.patch.object(pipeline, "ask_person", lambda q, label: None))
        stack.enter_context(mock.patch.object(backend, "DATA", root))
        stack.enter_context(mock.patch.object(factory, "model_for",
                                              lambda spec: FakeLLM(spec, dict(REPLIES.values()))))
        stack.enter_context(mock.patch.dict(os.environ, {"SESSION_LOG": str(log_path), "MAIL_SENDER": SENDER}))
        t.say(f"Offline run: made-up Customer 'Brandt Pumpenwerk' in {root}")
        data_stages(t, made_up_customer(root), root)
        claims = sqlite3.connect(f"file:{root / 'served.sqlite'}?mode=ro", uri=True)
        claims.row_factory = sqlite3.Row
        cfg = load_config()
        cfg["registered_senders"] = [SENDER]
        clock, mail = Clock(T0), InMemoryTransport()
        tm = review.install(build_manager(claims, cs.connect(str(case_db)), mail, cfg, clock=clock))
        mark = Watermark(tm, log_path)
        if case_id:
            from agent_factory import detect
            detect.detect(tm)
            cycle(t, tm, f"Run one case {case_id}", log_path, mark, case_id=case_id)
        else:
            cycle(t, tm, "Cycle 1: detect and first chases", log_path, mark, limit)
            first = {r["supplier_id"]: r for r in tm.case_db.execute(
                "select c.supplier_id, m.subject from message m join \"case\" c using(case_id) where m.direction='out'")}
            for sid, at in (("L-002", 15), ("L-001", 60), ("L-003", 70)):  # Huber's out-of-office comes first
                email = tm.claims_db.execute("select email from supplier where supplier_id=?", (sid,)).fetchone()[0]
                if sid in first:
                    mail.inject(InboundMail(message_id=f"<reply-{sid}@{email.split('@')[1]}>", sender=email,
                                            received_at=T0 + timedelta(minutes=at), subject=f"Re: {first[sid]['subject']}",
                                            body=REPLIES[sid][0]))
            clock.now = T0 + timedelta(hours=2)
            cycle(t, tm, "Cycle 2: replies arrive (Polish price change, English confirmation, German out-of-office)",
                  log_path, mark, limit)
            for n in (3, 4):
                due = tm.case_db.execute("select min(due_at) from followup where status='pending'").fetchone()[0]
                if not due:
                    t.say(f"\n== Cycle {n}: no follow-up pending, nothing to advance to")
                    break
                clock.now = cs._parse_ts(due) + timedelta(minutes=5)
                cycle(t, tm, f"Cycle {n}: clock advanced to the next follow-up (no reply)", log_path, mark, limit)
        wrap_up(t, tm, root, case_db, log_path, mail.sent)
    return t.data


# ====================================================================== live

def api_reachable() -> str | None:
    """None when the OpenAI API answers with this key, else why not. One call, up front."""
    from data_factory import sync
    key = sync.env("OPENAI_API_KEY") or ""
    if not key.startswith("sk-") or len(key) < 20 or "placeholder" in key.lower() or set(key[3:]) <= {"x", "X", "."}:
        return "OPENAI_API_KEY is missing or a placeholder (put the real key in .env)"
    try:
        from openai import OpenAI
        OpenAI(api_key=key, timeout=10, max_retries=0).models.list()
    except Exception as e:  # noqa: BLE001 - any failure means: not usable now
        return f"api.openai.com not usable: {type(e).__name__}: {str(e)[:160]}"
    return None


def live(t: Transcript, limit=None, case_id=None, send=False, wait_minutes=0):
    import time
    from data_factory import sync
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    if why := api_reachable():
        sys.exit(f"--live needs the OpenAI API: {why}. Use --offline.")
    if send and not os.environ.get("SMTP_HOST"):
        sys.exit("--send needs SMTP_HOST (and SMTP_USER, SMTP_PASSWORD, IMAP_*) in .env")
    data = pipeline.DATA
    if sync.env("LIO_TOKEN"):
        sync.sync(data=data)
        src = data / "portal"
    else:
        src = data / "acme"
    if not src.is_dir():
        sys.exit(f"no Source Files: {src} does not exist (set LIO_TOKEN or put the files in data/acme)")
    t.say(f"Live run: Source Files in {src}, mail {'SMTP/IMAP (sending!)' if send else 'dry run'}")
    data_stages(t, src, data)
    os.environ.setdefault("CLAIMS_DB", str(data / "served.sqlite"))
    os.environ.setdefault("CASE_DB", str(data / "cases.sqlite"))
    log_path = Path(os.environ.setdefault("SESSION_LOG", str(ROOT / "logs" / "sessions.jsonl")))
    tm = runner.make_manager()
    if not send:
        tm.outbox = review.ReviewedTransport(DryRunTransport(), tm)
    mark = Watermark(tm, log_path)
    sent = []
    if case_id:
        cycle(t, tm, f"Run one case {case_id}", log_path, mark, case_id=case_id)
    else:
        cycle(t, tm, "Cycle 1", log_path, mark, limit)
        end, n = time.time() + wait_minutes * 60, 2
        while time.time() < end:
            time.sleep(min(60, max(0, end - time.time())))
            cycle(t, tm, f"Cycle {n} (polling the inbox)", log_path, mark, limit)
            n += 1
    sent = list(getattr(tm.outbox, "sent", []))
    wrap_up(t, tm, data, Path(os.environ["CASE_DB"]), log_path, sent)
    return t.data


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Run the Supplier Chaser end to end and print a transcript.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="made-up Customer, scripted model, in-memory mail")
    mode.add_argument("--live", action="store_true", help="real data, real AI and agents")
    p.add_argument("--send", action="store_true", help="live: really send mail over SMTP (default dry run)")
    p.add_argument("--wait-minutes", type=float, default=0, help="live: keep polling the inbox and running cycles")
    p.add_argument("--limit", type=int, default=None, help="cases per cycle")
    p.add_argument("--case", default=None, help="run one case now")
    p.add_argument("--json", type=Path, default=None, help="write the full transcript as JSON")
    p.add_argument("--keep", type=Path, default=None, help="offline: build in this folder and keep it")
    a = p.parse_args(argv)
    t = Transcript()
    if not a.offline and not a.live:
        why = api_reachable()
        a.live = why is None
        if why:
            print(f"(offline: {why})")
    if a.live:
        data = live(t, a.limit, a.case, a.send, a.wait_minutes)
    else:
        if a.keep:
            a.keep.mkdir(parents=True, exist_ok=True)
        data = offline(t, a.limit, a.case, a.keep)
    if a.json:
        a.json.write_text(json.dumps(data, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"\ntranscript written to {a.json}")


if __name__ == "__main__":
    main()
