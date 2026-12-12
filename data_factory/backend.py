"""The backend's plain functions: the agent calls them as tools, app/main.py serves them under /api.

Everything is read from data/served.sqlite, a finished copy of the last run, so a reader never sees a half-built run.
refresh() makes that copy: sync the portal, rebuild the Claims, work out the Run-out Days, publish.
answer_question() is for a person (the Data Sources page), never for the agent (ADR 0003).
"""
import json
import sqlite3
import threading
import traceback
from contextlib import closing

from data_factory import pipeline, radar, sync

DATA = pipeline.DATA
LOCK = threading.Lock()  # one writer at a time: a run, or a person's answer
WAKE = threading.Event()  # set by an answer: run again now, not at the next tick


def _db():
    return closing(sqlite3.connect(f"{(DATA / 'served.sqlite').as_uri()}?mode=ro", uri=True))


def run_out_days():
    """Shortage Radar: every Part with its Stock, daily use, Run-out Day (null: does not run out within the horizon),
    next arrival and notes. Earliest Run-out Day first."""
    with _db() as con:
        rows = radar.load(con, "run_out")
    return sorted(rows, key=lambda r: (r["run_out_day"] or "9999", r["part_id"]))


def conflicts():
    """Facts our sources disagree about: the value used (newest Claim, ADR 0002) and every Claim with file and row."""
    with _db() as con:
        return [{**c, "claims": json.loads(c["claims"])} for c in radar.load(con, "conflicts")]


def chase_list():
    """Supplier Chaser: open Order Lines to chase, most urgent first (Line Stoppers, then by their Part's Run-out Day).

    late: expected after the date the Customer asked for. overdue: its date has passed, no new date, not on a shipment.
    unconfirmed: no promised date and not on a shipment. line_stopper: late, due by its Part's Run-out Day, and its known
    arrival falls after it: on time, it would have kept the line running. An unknown arrival, or one that was never due
    before the Run-out Day, is not called one (no false alarms, ADR 0002).
    Each line carries its Supplier (name, email, language), its evidence (file and row) and any Conflicts about it."""
    with _db() as con:
        lines, parts, sups = radar.load(con, "open_lines"), radar.load(con, "run_out"), radar.load(con, "supplier")
        facts = {c["fact"]: {**c, "claims": json.loads(c["claims"])} for c in radar.load(con, "conflicts")}
    parts = {p["part_id"]: p for p in parts}
    sup = {f: radar.pick(sups, lambda c: c["supplier_id"], f, lambda v: v[0], []) for f in ("name", "email", "language")}
    out = []
    for c in lines:
        overdue = c["arrives"] is None and c["expected"] is not None
        needed = c["requested_date"] or c["promised_date"]
        late = overdue or bool(needed and c["expected"] and c["expected"] > needed)
        unconfirmed = not c["promised_date"] and not c["shipment"]
        if not (late or unconfirmed):
            continue
        day = parts.get(c["part_id"], {}).get("run_out_day")
        about = [f"quantity of {(c['order_number'], c['part_id'])}", *(f"{f} of {c['shipment']}" for f in ("eta", "status", "orders"))]
        out.append({**c, "part_name": parts.get(c["part_id"], {}).get("name"), "run_out_day": day,
                    "reasons": [r for r, yes in (("overdue", overdue), ("late", late and not overdue), ("unconfirmed", unconfirmed)) if yes],
                    "line_stopper": bool(late and day and c["arrives"] and needed <= day < c["arrives"]),
                    "supplier": {"supplier_id": c["supplier_id"], **{f: v.get(c["supplier_id"]) for f, v in sup.items()}},
                    "evidence": json.loads(c["evidence"]),
                    "conflicts": [facts[f] for f in about if f in facts]})
    return sorted(out, key=lambda c: (not c["line_stopper"], c["run_out_day"] or "9999", c["expected"] or "9999", c["order_number"]))


def data_sources():
    """How we read each Layout: header, Recipe (their column -> our field, formats), what the AI proved, its
    questions, a person's answers and who accepted it."""
    with _db() as con:
        return [{"layout": r["layout"], **json.loads(r["saved"])} for r in radar.load(con, "recipes")]


def needs_a_look():
    """Everything waiting for a person: refused rows and files with the reason (src_row null: the whole file), and
    the open questions, each with its id and the answers a person may pick."""
    with _db() as con:
        refused = radar.load(con, "needs_a_look")
        recipes = [(r["layout"], json.loads(r["saved"])) for r in radar.load(con, "recipes")]
        decisions = json.loads(radar.load(con, "decisions")[0]["saved"])
    return {"refused": refused, "questions": _questions(recipes, decisions)}


def _questions(recipes, decisions):
    out = []
    for layout, saved in recipes:
        for q in map(lambda d: pipeline.Question(**d), saved["questions"]):
            if pipeline.key_of(q) not in saved["answers"]:
                p = pipeline.for_person(q, saved["header"])
                out.append({"id": f"{layout}:{pipeline.key_of(q)}", "about": saved["example_source"],
                            "question": p.question, "options": p.options})
    for key, d in decisions.items():
        if d.get("answer") is None and d.get("options"):
            out.append({"id": key, "about": key.split(":", 1)[1], "question": d["question"], "options": d["options"]})
    return out


def answer_question(qid, answer):
    """A person's answer to one open question (id and options from needs_a_look); used from the next run on, which
    starts now. ValueError when there is no such open question or the answer is not one of its options."""
    recipes_dir, decisions_file = DATA / "recipes", DATA / "decisions.json"
    with LOCK:
        recipes = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in recipes_dir.glob("*.json")}
        decisions = json.loads(decisions_file.read_text(encoding="utf-8")) if decisions_file.exists() else {}
        q = next((q for q in _questions(recipes.items(), decisions) if q["id"] == qid), None)
        if q is None:
            raise ValueError(f"no open question {qid!r}")
        if answer not in q["options"]:
            raise ValueError(f"{answer!r} is not one of {q['options']}")
        if qid in decisions:
            decisions[qid] |= {"answer": answer, "by": "person"}
            decisions_file.write_text(json.dumps(decisions, indent=1, ensure_ascii=False), encoding="utf-8")
        else:
            layout, key = qid.split(":", 1)
            recipes[layout]["answers"][key] = answer
            (recipes_dir / f"{layout}.json").write_text(json.dumps(recipes[layout], indent=1, ensure_ascii=False), encoding="utf-8")
    WAKE.set()


def publish():
    """Copy the finished run, with its Recipes and decisions, into served.sqlite in one step."""
    snap = sqlite3.connect(":memory:")
    with closing(sqlite3.connect(DATA / "claims.sqlite")) as con:
        con.backup(snap)
    snap.execute("create table recipes (layout, saved)")
    snap.executemany("insert into recipes values (?, ?)",
                     [(p.stem, p.read_text(encoding="utf-8")) for p in sorted((DATA / "recipes").glob("*.json"))])
    decisions = DATA / "decisions.json"
    snap.execute("create table decisions (saved)")
    snap.execute("insert into decisions values (?)", (decisions.read_text(encoding="utf-8") if decisions.exists() else "{}",))
    snap.commit()
    with closing(sqlite3.connect(DATA / "served.sqlite")) as served:
        snap.backup(served)
    snap.close()


def refresh():
    """One run: sync the portal (if there is a token), rebuild the Claims, work out the Run-out Days, publish."""
    with LOCK:
        if sync.env("LIO_TOKEN"):
            try:
                sync.sync(data=DATA)
            except (OSError, RuntimeError) as e:  # portal down, empty listing: build from the last copy
                print(f"sync failed, using the last copy: {e}")
        pipeline.ask_person = lambda q, label: None  # no terminal here: questions wait on the Needs-a-Look List
        pipeline.build(DATA / "portal", DATA)
        radar.radar(DATA)
        publish()


def refresh_every(minutes):
    """refresh() now, then every few minutes, and at once after a person's answer. A failed run is printed; the last
    good copy stays served."""
    while True:
        WAKE.clear()
        try:
            refresh()
        except (Exception, SystemExit):  # SystemExit: a missing key in .env; the loop goes on once it is there
            traceback.print_exc()
        WAKE.wait(minutes * 60)
