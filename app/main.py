"""FastAPI backend: JSON API under /api, static UI from web/.

Reads: Claims and resolved tables in CLAIMS_DB (sync.py -> pipeline.py -> radar.py), case memory in CASE_DB
(toolkit.casestore). Human actions write through casestore with a human actor. The agent runner
(agent_factory.runner) is imported lazily inside the endpoints that need it.
"""
from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")   # before the imports below read the environment (DATA_ROOT, CLAIMS_DB, OPENAI_API_KEY, SMTP_*)

from data_factory import backend

from app import colleagues, places

from data_factory import sync
from data_factory.sync import data_path
from toolkit import casestore as cs
from toolkit.data import has_table, jlist, query

ROOT = Path(__file__).resolve().parent.parent
CLAIMS_DB = data_path("CLAIMS_DB", "data/served.sqlite")
os.environ.setdefault("CLAIMS_DB", str(CLAIMS_DB))  # the agent reads the served copy too: the pipeline deletes claims.sqlite on each rebuild
CASE_DB = data_path("CASE_DB", "data/cases.sqlite")
SESSION_LOG = data_path("SESSION_LOG", "logs/sessions.jsonl")
DATA_ROOT = data_path("DATA_ROOT", "data/portal") if os.environ.get("DATA_ROOT") else \
    next((p for p in (ROOT / "data" / "portal", ROOT / "data" / "acme") if p.is_dir()), ROOT / "data" / "portal")
CLAIM_TABLES = ("part", "supplier", "agreed_terms", "order_line", "goods_receipt", "shipment", "stock",
                "production_plan", "bom")


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Serve the data pipeline's last run at once, then rebuild it every few minutes (0 = never)."""
    minutes = float(os.environ.get("PIPELINE_REFRESH_MINUTES", "5"))
    if (backend.DATA / "claims.sqlite").exists():
        backend.publish()
    if minutes > 0:
        threading.Thread(target=backend.refresh_every, args=(minutes,), daemon=True).start()
    inbox = float(os.environ.get("INBOX_POLL_SECONDS", "5"))
    if inbox > 0:
        threading.Thread(target=read_inbox_every, args=(inbox,), daemon=True).start()
    yield


def read_inbox_every(seconds: float) -> None:
    """Every 5 seconds (INBOX_POLL_SECONDS; 0 = off): store and classify new Supplier replies, then run the agent on each
    Auto-run case that has something to do (just opened, or a reply came in). Other cases wait for Run agent / Run cycle.
    ponytail: one thread does mail and agent runs, so a long run delays the next mail check; and a press of Run agent
    during an auto run can run the same case twice. Split the thread or add a per-case lock if either shows up."""
    from agent_factory import review
    from agent_factory.runner import RUNNABLE, make_manager, read_inbox, run_case
    tried: dict[str, str] = {}   # case_id -> updated_at of the last auto run, so a failing run is not retried until the case changes
    while True:
        tm = None
        try:
            tm = review.install(make_manager())
            out = read_inbox(tm)
            if out["stored"]:
                print("inbox:", [(m["case_id"], m["category"], m["state"]) for m in out["stored"]], flush=True)
            if os.environ.get("ASK_COLLEAGUES", "1") != "0":
                answered = colleagues.read_answers(tm.case_db, out["unmatched"], DATA_ROOT,
                                                   lambda *a, tm=tm: apply_reply(tm, *a))
                answered += colleagues.apply_defaults(tm.case_db, lambda *a, tm=tm: apply_reply(tm, *a))
                # ponytail: mail to colleagues skips the agent's mail review (it is built from the escalation, not
                # written freely); route it through tm.outbox if that review should see internal mail too.
                raw = getattr(tm.outbox, "inner", tm.outbox)
                asked = colleagues.ask_open(tm.case_db, raw, tm.config["mail"]["sender"], DATA_ROOT, claims=tm.claims_db,
                                            signoff=tm.config["mail"]["signature"] or tm.config["mail"]["sender"])
                if answered or asked:
                    print("colleagues:", {"asked": asked, "answered": answered}, flush=True)
            tm.case_db.execute("create table if not exists auto_run (case_id text primary key)")
            for cid, updated in tm.case_db.execute(
                    f'select c.case_id, c.updated_at from auto_run a join "case" c using (case_id) '
                    f'where c.state in ({",".join("?" * len(RUNNABLE))})', RUNNABLE).fetchall():
                if tried.get(cid) == updated:
                    continue
                res = run_case(cid, tm)
                tried[cid] = cs.get_case(tm.case_db, cid)["updated_at"]
                print("auto-run:", cid, res.get("error") or res.get("state") or res.get("action"), flush=True)
        except Exception:  # mailbox down or no mail settings: try again next round
            traceback.print_exc()
        finally:
            if tm:
                tm.claims_db.close()
                tm.case_db.close()
        time.sleep(seconds)


app = FastAPI(title="SuperPower", lifespan=lifespan)


@app.middleware("http")
async def revalidate_ui_files(request: Request, call_next):
    """The UI is plain files that change under the browser; make it recheck them (ETag) instead of keeping a stale copy."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

# Data pipeline (pipeline.py, radar.py via backend.py): read from data/served.sqlite.
app.get("/api/radar")(backend.run_out_days)
app.get("/api/chase")(backend.chase_list)
app.get("/api/conflicts")(backend.conflicts)
app.get("/api/needs-a-look")(backend.needs_a_look)
app.get("/api/data-sources")(backend.data_sources)


class Answer(BaseModel):
    id: str
    answer: str


@app.post("/api/answers")
def answer(a: Answer):
    """A person's answer to an open question from /api/needs-a-look; a new pipeline run starts at once."""
    try:
        backend.answer_question(a.id, a.answer)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"saved": True}

HINT_CLAIMS = "No Claims yet. Run `python -m data_factory.sync`, then `python -m data_factory.pipeline`, then `python -m data_factory.radar`."
HINT_RADAR = "No Run-out Days yet. Run `python -m data_factory.radar`."
HINT_STATE = "No resolved order or shipment state yet. Run `python -m data_factory.radar`."



@app.exception_handler(ImportError)
def _not_ready(_: Request, exc: ImportError):
    return JSONResponse({"detail": f"not available yet: {exc}"}, status_code=503)


@app.exception_handler(cs.CaseError)
def _case_error(_: Request, exc: cs.CaseError):
    return JSONResponse({"detail": str(exc)}, status_code=404 if isinstance(exc, cs.NotFound) else 409)


def today() -> date:
    return date.fromisoformat(os.environ["SUPERPOWER_TODAY"]) if os.environ.get("SUPERPOWER_TODAY") else date.today()


# connections ---------------------------------------------------------------------
def claims() -> Optional[sqlite3.Connection]:
    """claims.sqlite read-only, or None when the pipeline has not run yet."""
    if not CLAIMS_DB.is_file():
        return None
    con = sqlite3.connect(f"file:{CLAIMS_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def cases_db() -> sqlite3.Connection:
    CASE_DB.parent.mkdir(parents=True, exist_ok=True)
    con = cs.connect(str(CASE_DB))
    con.execute("create table if not exists auto_run (case_id text primary key)")   # cases the agent runs on its own
    return con


def auto_ids(con) -> set[str]:
    return {r[0] for r in con.execute("select case_id from auto_run")}


def rows(con, sql: str, params: tuple = ()) -> list[dict]:
    return query(con, sql, params) if con else []


def src(r: Optional[dict]) -> Optional[dict]:
    """The Claim behind a row: Source File and row, linkable through /api/doc."""
    if not r:
        return None
    f = r.get("src_file") or r.get("source_file")
    return {"file": f, "row": r.get("src_row", r.get("source_row"))} if f else None


def newest(rs: list[dict]) -> Optional[dict]:
    return max(rs, key=lambda r: r.get("src_time") or "") if rs else None


# reference data ------------------------------------------------------------------
def suppliers(con) -> dict[str, dict]:
    table = "supplier_now" if con and has_table(con, "supplier_now") else "supplier"
    by: dict[str, list] = {}
    for r in rows(con, f"select * from {table}"):
        by.setdefault(r["supplier_id"], []).append(r)
    out = {k: {**newest(v), "src": src(newest(v))} for k, v in by.items()}
    named = places.profiles(DATA_ROOT)   # a Supplier the Claims know only by id still has its name in its profile
    for k, v in out.items():
        if not v.get("name") and named.get(k, {}).get("name"):
            v["name"] = named[k]["name"]
    return out


def part_names(con) -> dict[str, str]:
    out = {r["part_id"]: r["name"] for r in rows(con, "select part_id, name from part where name is not null")}
    out.update({r["part_id"]: r["name"] for r in rows(con, "select part_id, name from run_out where name is not null")})
    return out


def arrival(r: dict) -> Optional[str]:
    """run_out.next_arrival_date, or the date that leads the older free-text next_arrival column."""
    if r.get("next_arrival_date"):
        return str(r["next_arrival_date"])[:10]
    m = re.match(r"\d{4}-\d{2}-\d{2}", str(r.get("next_arrival") or ""))
    return m.group(0) if m else None


def run_out(con) -> dict[str, dict]:
    return {r["part_id"]: {**r, "next_arrival_date": arrival(r)} for r in rows(con, "select * from run_out")}


def shipments(con) -> list[dict]:
    """shipment_state, else the raw shipment Claims (one per row, not merged)."""
    if con and has_table(con, "shipment_state"):
        return [{**r, "carries": jlist(r.get("carries")), "src": src(r)} for r in rows(con, "select * from shipment_state")]
    out = []
    for r in rows(con, "select * from shipment"):
        orders, parts = jlist(r.get("order_numbers")), jlist(r.get("part_ids")) or ["*"]
        out.append({**r, "carries": [[o, p] for o in orders for p in parts], "src": src(r)})
    return out


def line_stoppers(con, ro: dict[str, dict], ships: list[dict]) -> dict[tuple, dict]:
    """Open Order Lines whose expected arrival (shipment ETA if one carries it, else the due date) falls after
    their Part's Run-out Day. Keyed by (order_number, part_id)."""
    out = {}
    for o in rows(con, "select * from order_state where status='open'"):
        day = (ro.get(o["part_id"]) or {}).get("run_out_day")
        etas = [s["eta"] for s in ships if s.get("eta") and any(c[0] == o["order_number"] and c[1] in (o["part_id"], "*")
                                                               for c in s["carries"])]
        expected = max(etas) if etas else o.get("due_date")
        if day and expected and str(expected)[:10] > str(day)[:10]:
            out[(o["order_number"], o["part_id"])] = {**o, "expected_arrival": str(expected)[:10],
                                                      "expected_basis": "shipment" if etas else o.get("due_basis"),
                                                      "run_out_day": day, "src": src(o)}
    return out


@lru_cache(maxsize=None)
def coordinates() -> tuple[dict, ...]:
    """Every row of every CSV under the data root that has lat and lon columns (supplier profiles, sites, ports)."""
    out = []
    for p in sorted(DATA_ROOT.rglob("*.csv")):
        try:
            with open(p, newline="", encoding="utf-8-sig") as f:
                r = csv.DictReader(f)
                if {"lat", "lon"} <= set(r.fieldnames or ()):
                    out += [{**row, "_file": p.relative_to(DATA_ROOT).as_posix(), "_row": i}
                            for i, row in enumerate(r, 2)]
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
    return tuple(out)


def _float(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# cases ---------------------------------------------------------------------------
def draft_of(con, case: dict) -> Optional[dict]:
    if case["state"] != "awaiting_human" or case.get("human_reason") != "approval":
        return None
    mid = (case.get("pending_action") or {}).get("draft_message_id") if isinstance(case.get("pending_action"), dict) else None
    r = con.execute("select * from message where case_id=? and status='draft' and (? is null or message_id=?) "
                    "order by at desc limit 1", (case["case_id"], mid, mid)).fetchone()
    return dict(r) if r else None


def _running_cases() -> set:
    """Cases whose agent is working now. Nothing runs if the runner was never loaded."""
    return getattr(sys.modules.get("agent_factory.runner"), "RUNNING", set())


def summary(case: dict, sups, names, ro, stoppers, questions: int, draft: bool, auto: bool = False) -> dict:
    part = case.get("part_id")
    r = ro.get(part) or {}
    return {
        **{k: case.get(k) for k in ("case_id", "state", "human_reason", "outcome", "trigger_type", "bundle", "supplier_id",
                                    "part_id", "order_number", "line_number", "need_date", "followup_attempts",
                                    "next_check_at", "updated_at", "created_at")},
        "supplier_name": (sups.get(case["supplier_id"]) or {}).get("name") or case["supplier_id"],
        "part_name": names.get(part),
        "run_out_day": r.get("run_out_day"),
        "line_stopper": case["trigger_type"] == "line_stopper" or (case.get("order_number"), part) in stoppers,
        "open_questions": questions,
        "pending_draft": draft,
        "auto_run": auto,
        "running": case["case_id"] in _running_cases(),
    }


def _priority(c: dict):
    return (c["state"] == "closed", not c["pending_draft"] and c["state"] != "awaiting_human",
            c["run_out_day"] or c["need_date"] or "9999", c["case_id"])


@app.get("/api/cases")
def list_cases(state: Optional[str] = None):
    """Chase Priority: open before closed, then earliest Run-out Day."""
    con, cl = cases_db(), claims()
    ro, ships = run_out(cl), shipments(cl)
    sups, names, stoppers = suppliers(cl), part_names(cl), line_stoppers(cl, ro, ships)
    qs = dict(con.execute("select case_id, count(*) from open_question where status='open' group by case_id").fetchall())
    sql, args = 'select * from "case"', ()
    if state:
        states = state.split(",")
        sql, args = sql + f" where state in ({','.join('?' * len(states))})", tuple(states)
    autos = auto_ids(con)
    out = [summary(c, sups, names, ro, stoppers, qs.get(c["case_id"], 0), draft_of(con, c) is not None, c["case_id"] in autos)
           for c in map(cs.case_dict, con.execute(sql, args).fetchall())]
    return sorted(out, key=_priority)


def trace(con, case_id: str) -> list[dict]:
    """The case's audit log, interleaved with what the agent said (session log)."""
    out = [{"ts": a["ts"], "kind": "audit", "actor": a["actor"], "tool": a["tool"], "decision": a["decision"],
            "state_before": a["state_before"], "state_after": a["state_after"], "error": a["error"],
            "note": (a["input"] or {}).get("note") if isinstance(a["input"], dict) else None}
           for a in cs.audit_read(con, case_id, last_n=500)]
    if SESSION_LOG.is_file():
        for line in SESSION_LOG.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("case_id") == case_id and e.get("kind") == "agent_message":
                out.append({"ts": e["ts"], "kind": "say", "actor": f"agent:{e.get('agent_id', '')}", "note": e.get("text")})
    return sorted(out, key=lambda e: e["ts"])


@app.get("/api/cases/{case_id}")
def get_case(case_id: str):
    con, cl = cases_db(), claims()
    case = cs.get_case(con, case_id)
    ro, ships = run_out(cl), shipments(cl)
    sups, names = suppliers(cl), part_names(cl)
    o, p = case.get("order_number"), case.get("part_id")
    order = rows(cl, "select * from order_state where order_number=? and (? is null or part_id=?)", (o, p, p))
    if not order and cl and not has_table(cl, "order_state"):  # resolved table not built yet: newest Claim
        order = [newest(rows(cl, "select * from order_line where order_number=? and (? is null or part_id=?)"
                             " and (? is null or line_number=?)", (o, p, p, case.get("line_number"), case.get("line_number"))))]
        order = [x for x in order if x]
    stoppers = line_stoppers(cl, ro, ships)
    questions = cs.list_questions(con, case_id)
    draft = draft_of(con, case)
    people = {c["email"]: c for c in colleagues.contacts(DATA_ROOT)}
    return {
        "case": {**summary(case, sups, names, ro, stoppers, sum(q["status"] == "open" for q in questions), draft is not None,
                         case_id in auto_ids(con)),
                 **{k: case.get(k) for k in ("trigger_snapshot", "original_terms", "current_offer", "outcome_note",
                                             "return_state", "closed_at", "version")}},
        "order": {**order[0], "src": src(order[0])} if order else None,
        "confirmations": [{**c, "src": src(c)} for c in
                          rows(cl, "select * from order_confirmation where order_number=? and part_id=?", (o, p))],
        "supplier": sups.get(case["supplier_id"]),
        "run_out": ro.get(p),
        "line_stopper": stoppers.get((o, p)),
        "shipments": [s for s in ships if any(c[0] == o and c[1] in (p, "*") for c in s["carries"])],
        "messages": [{**m, "contact": people.get(m["supplier_id"][len(colleagues.TAG):]) if m["supplier_id"].startswith(colleagues.TAG) else None}
                     for m in cs.get_messages(con, case_id, last_n=500)],
        "questions": questions,
        "candidates": cs.list_candidates(con, case_id),
        "followups": cs.list_followups(con, case_id),
        "draft": draft,
        "trace": trace(con, case_id),
        "legal": cs.legal_targets(case["state"], "human"),
        "hint": None if cl else HINT_CLAIMS,
    }


# human actions -------------------------------------------------------------------
def _who(body: dict) -> str:
    return body.get("by") or os.environ.get("BUYER", "buyer")


@app.post("/api/cases/{case_id}/approve")
def approve(case_id: str, body: dict = Body(default={})):
    """Send the held draft. actions.approve_draft re-runs the send-time checks (financial guard, sender, supplier)."""
    con = cases_db()
    draft = draft_of(con, cs.get_case(con, case_id))
    if not draft:
        raise HTTPException(404, "no draft waiting for approval")
    from toolkit.core import ToolError
    try:
        ref = _approve(None, case_id, draft["message_id"], _who(body))
    except ToolError as e:
        raise HTTPException(409, e.message)
    return {"ok": True, "status": ref.status, "message_id": ref.message_id}


def _approve(tm, case_id: str, message_id: str, who: str):
    """Send a held draft; approve_draft re-runs the send-time checks (financial guard, sender, Supplier)."""
    from agent_factory.runner import make_manager
    from toolkit.core import ToolContext
    from toolkit.tools.actions import approve_draft
    tm = tm or make_manager()
    ctx = ToolContext(case_id=case_id, claims_db=tm.claims_db, case_db=tm.case_db, config=tm.config,
                      now=tm.clock, outbox=tm.outbox)
    return approve_draft(ctx, message_id, who)


def _take(con, case: dict, who: str, note: str) -> dict:
    """A person owns the case: awaiting_human (escalation). casestore lets only agent or system enter that state,
    so the system makes the transition on the person's behalf and the person's request is audited first."""
    if case["state"] == "awaiting_human":
        return case
    cs.audit_write(con, actor=f"human:{who}", case_id=case["case_id"], tool="takeover", decision="requested",
                   state_before=case["state"], state_after="awaiting_human", input={"note": note})
    return cs.transition(con, case["case_id"], "awaiting_human", actor="system:takeover", human_reason="escalation",
                         note=note or f"taken over by {who}", tool="takeover")


@app.post("/api/cases/{case_id}/takeover")
def takeover(case_id: str, body: dict = Body(default={})):
    con = cases_db()
    case = cs.get_case(con, case_id)
    if case["state"] == "closed":
        raise HTTPException(409, "case is closed")
    return _take(con, case, _who(body), body.get("note", ""))


@app.post("/api/cases/{case_id}/auto")
def set_auto(case_id: str, body: dict = Body(...)):
    """Switch Auto-run for one case: the background loop then runs its agent whenever the case has something to do."""
    con = cases_db()
    cs.get_case(con, case_id)
    on = bool(body.get("on"))
    con.execute("insert or ignore into auto_run values (?)" if on else "delete from auto_run where case_id=?", (case_id,))
    con.commit()
    cs.audit_write(con, actor=f"human:{_who(body)}", case_id=case_id, tool="auto_run", decision="on" if on else "off")
    return {"case_id": case_id, "auto_run": on}


@app.post("/api/cases/{case_id}/decide")
def decide(case_id: str, body: dict = Body(...)):
    """A person picks one option of the agent's escalation. A closing option closes the case; any other goes back to
    the agent, with the choice saved as an answered question that case_get shows it on its next run."""
    con = cases_db()
    case = cs.get_case(con, case_id)
    eid = (case.get("pending_action") or {}).get("escalation_id")
    e = con.execute("select * from escalation where escalation_id=?", (eid,)).fetchone() if eid else None
    if case["state"] != "awaiting_human" or not e:
        raise HTTPException(409, "this case has no open escalation")
    own = str(body.get("answer") or "").strip()
    if own:   # the person's own words instead of one of the agent's options
        opt = {"key": "own_answer", "label": own[:1500], "consequence": "", "own": True}
    else:
        opt = next((o for o in json.loads(e["options"] or "[]") if o.get("key") == body.get("option")), None)
    if not opt:
        raise HTTPException(400, "unknown option")
    return apply_decision(con, case, e, opt, _who(body))


def apply_decision(con, case: dict, e, opt: dict, who: str, by: Optional[dict] = None) -> dict:
    """One option of an escalation, chosen by a person in the app or by email (by: their role and reply message).
    An option with exact figures (terms) is an approval: by email it must be within the person's limit in the
    approval policy, else the decision moves to the role that may approve it."""
    case_id, note, terms = case["case_id"], f"{who} {'answered' if opt.get('own') else 'chose'}: {opt['label']}", opt.get("terms")
    if terms and by:
        t = case.get("original_terms") or {}
        # ponytail: qty x unit price in the order's currency, compared with the policy's EUR limits as if EUR. Too strict
        # (never too lax) for CNY, INR and USD; add exchange rates when a currency above EUR (GBP, CHF) shows up.
        value = float(terms.get("quantity") or t.get("quantity") or 0) * float(terms.get("unit_price") or t.get("unit_price") or 0)
        if value >= colleagues.limit(DATA_ROOT, by["role"]):
            need = colleagues.approver(DATA_ROOT, value)
            con.execute("update escalation set owner=? where escalation_id=?", (need, e["escalation_id"]))
            cs.audit_write(con, actor=f"human:{who}", case_id=case_id, tool="decide", decision="above_limit",
                           input={"option": opt["key"], "role": by["role"], "order_value": value, "needs": need})
            return {"refused": f"above_limit: needs {need}"}
    cs.audit_write(con, actor=f"human:{who}", case_id=case_id, tool="decide", decision=opt["key"], input={"option": opt})
    con.execute("update escalation set status='decided' where escalation_id=?", (e["escalation_id"],))
    con.execute("update approval set used_message_id='superseded' where case_id=? and used_message_id is null", (case_id,))
    if terms:   # lets exactly one Supplier email with these figures through the financial rule (toolkit/policy.py)
        # ponytail: the app has no sign-in, so a choice made there carries no role and no limit check
        con.execute("insert into approval(case_id, escalation_id, approver, role, terms, reply_message_id, at) "
                    "values (?,?,?,?,?,?,?)", (case_id, e["escalation_id"], who, (by or {}).get("role"),
                                               json.dumps(terms), (by or {}).get("reply_id"), cs._ts(cs._now(None))))
        cs.audit_write(con, actor=f"human:{who}", case_id=case_id, tool="decide", decision="approval", output=terms,
                       commit=False)
    con.commit()
    # ponytail: the agent names the option keys; "close" in the key means close. Add an explicit flag to the options if this misfires.
    if "close" in opt["key"]:
        return cs.transition(con, case_id, "closed", actor=f"human:{who}", outcome="resolved_by_human", note=note, tool="decide")
    q = cs.add_question(con, case_id, f"Escalation: {e['brief']}")
    cs.answer_question(con, case_id, q["qid"], f"The buyer's own instruction: {opt['label']}" if opt.get("own") else (
        f"{opt['label']}. {opt.get('consequence') or ''}".strip() + (
            f" Approved figures: {json.dumps(terms)}. Send exactly one reply_email (template accept) whose facts.values "
            "carry new_price (and new_quantity) equal to them, naming no other figure." if terms else "")))
    # A choice that authorizes looking for other Suppliers needs the agent that can: supplier_fallback finds known
    # alternatives and sends them RFQs, and still escalates before any order or switch.
    # ponytail: read from the option's key and label; give options an explicit "next bundle" if this misfires.
    if case.get("bundle") != "supplier_fallback" and ALT_SOURCING.search(f"{opt['key']} {opt['label']}"):
        cs.update_case_fields(con, case_id, bundle="supplier_fallback")
        cs.audit_write(con, actor=f"human:{who}", case_id=case_id, tool="decide", decision="bundle supplier_fallback")
    return cs.transition(con, case_id, "reply_received", actor=f"human:{who}", note=note, tool="decide")


ALT_SOURCING = re.compile(r"alternat|sourcing|other supplier|second source|backup supplier|\brfq\b|quot", re.I)


def apply_reply(tm, con, case: dict, p: dict, text: str, who: str, by: Optional[dict] = None) -> Optional[str]:
    """A colleague's emailed reply to what the case waits on (colleagues.pending). With several numbered points, each
    answered point is applied on its own: the other questions first, the main point (which hands the case back) last.
    Returns what it did, or None when the reply is unclear and the case waits for a person in the app."""
    items = p.get("items") or [p]
    if len(items) == 1:
        return _apply_one(tm, con, case, p, text, who, by, main=True)
    parts = colleagues.per_item(text, items)
    did = {i: _apply_one(tm, con, case, items[i - 1], parts[i], who, by, main=i == 1) for i in sorted(parts, reverse=True)}
    return ", ".join(f"{i}:{did[i]}" for i in sorted(did)) or None


def _apply_one(tm, con, case: dict, p: dict, text: str, who: str, by: Optional[dict], main: bool) -> Optional[str]:
    cid = case["case_id"]
    if p["kind"] == "done":
        return "already answered"
    if p["kind"] == "question":
        k = colleagues.choice(text, p["options"]) if p["options"] else None
        text = next(o["label"] for o in p["options"] if o["key"] == k) if k else text
        if not text:
            return None
        cs.answer_question(con, cid, p["key"], text)
        cs.audit_write(con, actor=f"human:{who}", case_id=cid, tool="answer_question", decision="answered",
                       input={"qid": p["key"], "note": text})
        if main and not any(q["status"] == "open" for q in cs.list_questions(con, cid)):
            cs.transition(con, cid, "reply_received", actor=f"human:{who}", note=f"{who} answered", tool="colleague_answer")
        return "answered"
    k = colleagues.choice(text, p["options"])
    if p["kind"] == "pause" and not k and text:   # free words on a pause are directions for the agent
        k = "close" if re.match(r"\W*close\b", text, re.I) else "continue"
    if not k:
        return None
    opt = next(o for o in p["options"] if o["key"] == k)
    if p["kind"] == "escalation":
        return apply_decision(con, case, p["row"], opt, who, by).get("refused") or k
    elif k == "approve":
        from toolkit.core import ToolError
        try:
            _approve(tm, cid, p["key"], who)
        except ToolError as e:   # the send-time checks still apply; the draft waits in the app
            return f"approve blocked: {e.message}"[:120]
    elif k == "close":
        cs.transition(con, cid, "closed", actor=f"human:{who}", outcome="resolved_by_human",
                      note=f"{who} closed it by email", tool="colleague_answer")
    else:   # rewrite a draft, or go on after a pause: the agent reads the words as an answered question next run
        q = cs.add_question(con, cid, f"{p['title']}: {p['text'][:400]}")
        cs.answer_question(con, cid, q["qid"], re.sub(r"^\W*[1-9](?!\d)[.):,]?\s*", "", text) or opt["label"])   # the words, not "2."
        cs.transition(con, cid, "reply_received", actor=f"human:{who}", note=f"{who} by email: {opt['label']}",
                      tool="colleague_answer")
    return k


@app.post("/api/cases/{case_id}/close")
def close(case_id: str, body: dict = Body(default={})):
    con = cases_db()
    case = cs.get_case(con, case_id)
    if case["state"] == "closed":
        raise HTTPException(409, "case is already closed")
    who, outcome = _who(body), body.get("outcome", "resolved_by_human")
    case = _take(con, case, who, "taken over to close")
    return cs.transition(con, case_id, "closed", actor=f"human:{who}", outcome=outcome,
                         note=body.get("note") or f"closed by {who}", tool="human_close")


@app.post("/api/cases/{case_id}/questions/{qid}")
def answer_case_question(case_id: str, qid: str, body: dict = Body(...)):
    if not str(body.get("answer", "")).strip():
        raise HTTPException(422, "answer is empty")
    con = cases_db()
    p = colleagues.pending(con, cs.get_case(con, case_id)) or {"items": [{}]}
    if p["items"][0].get("kind") == "pause" and p["items"][0]["key"] == qid:   # directions for a stuck (or handed-over) case
        return {"did": apply_reply(None, con, cs.get_case(con, case_id), {**p["items"][0], "items": p["items"][:1]},
                                   body["answer"].strip(), _who(body))}
    q = cs.answer_question(con, case_id, qid, body["answer"].strip())
    cs.audit_write(con, actor=f"human:{_who(body)}", case_id=case_id, tool="answer_question", decision="answered",
                   input={"qid": qid, "note": body["answer"].strip()})
    return q


@app.post("/api/cases/{case_id}/run")
def run_one(case_id: str):  # sync def: FastAPI runs it in its threadpool
    cs.get_case(cases_db(), case_id)
    from agent_factory.runner import RUNNING, run_case
    if case_id in RUNNING:
        raise HTTPException(409, "the agent is already running on this case")
    return run_case(case_id)


@app.post("/api/sync")
def sync_data():
    """Sync: pull the portal, rebuild Claims and Run-out Days, publish, then open cases for what needs chasing.
    Sends no mail; chasing stays with Run agent and auto-run."""
    from agent_factory.detect import detect
    from agent_factory.runner import make_manager
    backend.refresh()
    tm = make_manager()
    try:
        opened = detect(tm)
    finally:
        tm.claims_db.close()
    return {"opened": len(opened), "cases": [c.get("case_id") for c in opened]}


@app.post("/api/run")
def run_all(limit: Optional[int] = None):
    from agent_factory.runner import run_cycle
    return run_cycle(limit=limit)


@app.get("/api/events")
def events(limit: int = 50):
    con = cases_db()
    return [dict(r) for r in con.execute("select seq, ts, case_id, actor, tool, decision, state_after from audit_log "
                                         "order by seq desc limit ?", (limit,))]


# inbox: what the agent needs from the human, and what it did ----------------------
def _json(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return None


@app.get("/api/inbox")
def inbox(limit: int = 40):
    """`needs`: every case waiting on a human (approval, question, escalation) with what the human must decide.
    `updates`: the agent's recent actions and its own words, newest first."""
    con, cl = cases_db(), claims()
    ro, ships = run_out(cl), shipments(cl)
    sups, names, stoppers = suppliers(cl), part_names(cl), line_stoppers(cl, ro, ships)
    cases = {c["case_id"]: c for c in map(cs.case_dict, con.execute('select * from "case"').fetchall())}

    def head(c: dict) -> dict:
        s = summary(c, sups, names, ro, stoppers, 0, False)
        return {k: s[k] for k in ("case_id", "supplier_id", "supplier_name", "part_name", "order_number", "line_number",
                                  "run_out_day", "line_stopper", "need_date")}

    needs = []
    for c in cases.values():
        if c["state"] != "awaiting_human":
            continue
        kind = c.get("human_reason") or "escalation"
        item = {**head(c), "kind": kind, "since": c.get("updated_at")}
        if kind == "approval":
            d = draft_of(con, c)
            item["draft"] = {"message_id": d["message_id"], "subject": d["subject"], "body": d["body_text"]} if d else None
        # every open question shows on the card, whatever else waits: one card asks everything at once
        item["questions"] = [{"qid": q["qid"], "text": q["text"], "options": _json(q["options"]) or []}
                             for q in cs.list_questions(con, c["case_id"]) if q["status"] == "open"]
        p = colleagues.pending(con, c) or {}
        item.update(round=p.get("round"), cap=cs.QUESTION_CAP, default=p.get("default"),
                    pause_key=next((i["key"] for i in p.get("items", [])[:1] if i["kind"] == "pause"), None),
                    handover=p["text"] if p.get("kind") == "handover" else None)
        pa = c.get("pending_action") if isinstance(c.get("pending_action"), dict) else {}
        item["asked"], item["note"] = colleagues.asked(con, c, DATA_ROOT), pa.get("escalation") or pa.get("reason")
        e = con.execute("select * from escalation where escalation_id=?", (pa.get("escalation_id"),)).fetchone() if pa.get("escalation_id") else None
        if e:   # a commitment or a Supplier switch waits here with the agent's brief; no draft is held
            e = dict(e)
            item["escalation"] = {"reason": e["reason"], "brief": e["brief"], "owner": e["owner"], "recommended": e["recommended"],
                                  "options": _json(e["options"]) or [], "flags": _json(e["flags"]) or []}
        needs.append(item)
    needs.sort(key=lambda n: (not n["line_stopper"], n["run_out_day"] or n["need_date"] or "9999", n["case_id"]))

    updates = [{"ts": r["ts"], "kind": "action", "case_id": r["case_id"], "actor": r["actor"], "tool": r["tool"],
                "decision": r["decision"], "state_after": r["state_after"], "error": r["error"]}
               for r in con.execute("select ts, case_id, actor, tool, decision, state_after, error from audit_log order by seq desc limit ?", (limit,))]
    if SESSION_LOG.is_file():
        for line in SESSION_LOG.read_text(encoding="utf-8").splitlines()[-400:]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("kind") == "agent_message" and e.get("text"):
                updates.append({"ts": e["ts"], "kind": "say", "case_id": e.get("case_id"), "actor": f"agent:{e.get('agent_id', '')}", "text": e["text"]})
    updates = sorted(updates, key=lambda u: u["ts"], reverse=True)[:limit]
    for u in updates:
        c = cases.get(u.get("case_id"))
        if c:
            u.update({k: v for k, v in head(c).items() if k in ("supplier_name", "part_name", "order_number")})
    return {"needs": needs, "updates": updates}


# data ----------------------------------------------------------------------------
@app.get("/api/meta")
def meta():
    cl = claims()
    try:
        from toolkit.config import load_config
        cfg = load_config(os.environ.get("CUSTOMER", "acme"))
    except Exception:  # noqa: BLE001 - no config is fine for reading
        cfg = {}
    hints = [] if cl else [HINT_CLAIMS]
    if cl and not has_table(cl, "run_out"):
        hints.append(HINT_RADAR)
    if cl and not has_table(cl, "order_state"):
        hints.append(HINT_STATE)
    return {"today": today().isoformat(), "customer": os.environ.get("CUSTOMER_NAME") or cfg.get("customer"),
            "max_attempts": (cfg.get("followup") or {}).get("max_attempts"), "hints": hints}


@app.get("/api/parts")
def parts():
    """Every Part by Run-out Day, earliest first, with its Line Stoppers."""
    cl = claims()
    if not cl:
        return {"parts": [], "hint": HINT_CLAIMS}
    if not has_table(cl, "run_out"):
        return {"parts": [], "hint": HINT_RADAR}
    ro, ships = run_out(cl), shipments(cl)
    stoppers = line_stoppers(cl, ro, ships)
    con = cases_db()
    open_by_part = dict(con.execute("select part_id, count(*) from \"case\" where state<>'closed' group by part_id").fetchall())
    out = [{**r, "line_stoppers": [s for (o, p), s in stoppers.items() if p == r["part_id"]],
            "open_cases": open_by_part.get(r["part_id"], 0)} for r in ro.values()]
    out.sort(key=lambda r: (r["run_out_day"] is None, r["run_out_day"] or "", r["part_id"]))
    return {"parts": out, "hint": None if has_table(cl, "order_state") else HINT_STATE}


@lru_cache(maxsize=None)
def std_costs() -> dict[str, dict]:
    """Standard cost per finished product: any CSV under the data root with a product_id and a std_cost[_<currency>] column.
    ponytail: read by column name, like coordinates(); move it into the pipeline as a product Claim when a Recipe needs it."""
    out = {}
    for p in sorted(DATA_ROOT.rglob("*.csv")):
        try:
            with open(p, newline="", encoding="utf-8-sig") as f:
                r = csv.DictReader(f)
                col = next((c for c in r.fieldnames or () if c.lower().startswith("std_cost")), None)
                if not col or "product_id" not in r.fieldnames:
                    continue
                cur = col[len("std_cost_"):].upper() or None
                for i, row in enumerate(r, 2):
                    if row.get("product_id") and _float(row[col]) is not None:
                        out[row["product_id"]] = {"cost": _float(row[col]), "currency": cur, "name": row.get("name"),
                                                  "line": row.get("assembly_line"),
                                                  "src": {"file": p.relative_to(DATA_ROOT).as_posix(), "row": i}}
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
    return out


def _days(a, b) -> Optional[int]:
    return (date.fromisoformat(str(b)[:10]) - date.fromisoformat(str(a)[:10])).days if a and b else None


SETTING_KEYS = ("agent_name", "signature", "DATA_API_URL", "LIO_TOKEN")
SECRET_KEYS = ("LIO_TOKEN",)


@app.get("/api/settings")
def get_settings():
    """What the Settings tab shows. A secret is never sent back, only whether one is saved."""
    s = sync.settings()
    return {"agent_name": s.get("agent_name") or "", "signature": s.get("signature") or "",
            "sender": os.environ.get("MAIL_SENDER") or os.environ.get("SENDER_EMAIL") or os.environ.get("SMTP_USER") or "",
            "DATA_API_URL": sync.env("DATA_API_URL") or sync.BASE, "LIO_TOKEN_set": bool(sync.env("LIO_TOKEN"))}


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    """Save the Settings tab. An empty secret keeps the saved one; the agent and the next data sync read them."""
    s = sync.settings()
    for k in SETTING_KEYS:
        v = str(body.get(k) or "").strip()
        if k in SECRET_KEYS and not v:
            continue
        if k == "DATA_API_URL" and v and not re.match(r"https?://", v):
            raise HTTPException(400, "the data API address must start with http:// or https://")
        s[k] = v
    sync.SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    sync.SETTINGS.write_text(json.dumps(s, indent=2), encoding="utf-8")
    return get_settings()


@app.post("/api/settings/test")
def test_settings():
    """Ask the saved data API for its file list."""
    try:
        files = json.loads(sync.get(f"{(sync.env('DATA_API_URL') or sync.BASE).rstrip('/')}/api/v1/files", sync.env("LIO_TOKEN") or ""))["files"]
    except Exception as e:   # any failure is the answer here: bad address, bad token, offline
        return {"ok": False, "error": str(e)[:200]}
    return {"ok": True, "files": len(files)}


@app.get("/api/money")
def money():
    """Three money views from the Claims: what a stopped line costs per day at standard cost, how reliably each Supplier
    delivers, and what each Part has cost from each Supplier over time."""
    cl = claims()
    if not cl:
        return {"lines": [], "suppliers": [], "parts": [], "hint": HINT_CLAIMS}
    t = today().isoformat()
    ro, ships = run_out(cl), shipments(cl)
    stopped = {p for _, p in line_stoppers(cl, ro, ships)}
    names, sups, costs = part_names(cl), suppliers(cl), std_costs()
    sup_name = lambda sid: (sups.get(sid) or {}).get("name") or sid

    # 1. a stopped line: the plan's pumps per day at standard cost, and the Part of its Bill of Materials that runs out first
    bom: dict[str, list] = {}
    for r in rows(cl, "select product_id, part_id from bom where coalesce(valid_from, '') <= ? and coalesce(valid_to, '9999') >= ?", (t, t)):
        bom.setdefault(r["product_id"], []).append(r["part_id"])
    lines = []
    for p in rows(cl, "select * from production_plan"):
        c = costs.get(p["product_id"]) or {}
        outs = sorted((ro[x]["run_out_day"], x) for x in bom.get(p["product_id"], []) if (ro.get(x) or {}).get("run_out_day"))
        first = outs[0][1] if outs else None
        lines.append({"product_id": p["product_id"], "name": c.get("name"), "line": c.get("line"),
                      "units_per_day": p["units_per_day"], "unit_cost": c.get("cost"), "currency": c.get("currency"),
                      "per_day": p["units_per_day"] * c["cost"] if c and p["units_per_day"] is not None else None,
                      "first_out": {"part_id": first, "name": names.get(first), "run_out_day": outs[0][0],
                                    "line_stopper": first in stopped} if first else None,
                      "src": src(p), "cost_src": c.get("src")})

    # 2. reliability: a delivered Order Line is on time when its last Goods Receipt is on or before the requested date
    got = {(r["order_number"], r["part_id"]): r for r in rows(
        cl, "select order_number, part_id, min(receipt_date) first, max(receipt_date) last from receipt_state group by 1, 2")}
    orders = rows(cl, "select * from order_state where status <> 'cancelled' order by order_date")
    rel: dict[str, dict] = {}
    for o in orders:
        s = rel.setdefault(o["supplier_id"], {"supplier_id": o["supplier_id"], "name": sup_name(o["supplier_id"]), "since": o["order_date"],
                                              "delivered": 0, "on_time": 0, "late_days": [], "open": 0, "slipping": 0, "slip_days": []})
        g = got.get((o["order_number"], o["part_id"]))
        if o["status"] == "delivered" and g and o.get("requested_date"):
            late = _days(o["requested_date"], g["last"])
            s["delivered"] += 1
            s["on_time"] += late <= 0
            if late > 0:
                s["late_days"].append(late)
        elif o["status"] == "open":
            s["open"] += 1
            slip = _days(o.get("requested_date"), o.get("promised_date"))
            if slip and slip > 0:
                s["slipping"] += 1
                s["slip_days"].append(slip)
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None
    reliability = sorted(({**{k: v for k, v in s.items() if k not in ("late_days", "slip_days")},
                           "avg_days_late": avg(s.pop("late_days")), "avg_slip_days": avg(s.pop("slip_days"))} for s in rel.values()),
                         key=lambda s: (s["on_time"] / s["delivered"] if s["delivered"] else 1, s["name"]))

    # 3. what each Part cost from each Supplier: every price change in order-date order, and the usual lead time.
    # Lines without a currency take the Supplier's only known currency for that Part, and say so.
    by: dict[tuple, dict] = {}
    for o in orders:
        if o.get("unit_price") is None:
            continue
        b = by.setdefault((o["part_id"], o["supplier_id"]), {"steps": [], "currencies": set(), "unpriced_currency": 0, "lead": []})
        if not b["steps"] or b["steps"][-1]["price"] != o["unit_price"]:
            b["steps"].append({"date": o["order_date"], "price": o["unit_price"]})
        b["last_order"] = o["order_date"]
        if o.get("currency"):
            b["currencies"].add(o["currency"])
        else:
            b["unpriced_currency"] += 1
        g = got.get((o["order_number"], o["part_id"]))
        if g and _days(o["order_date"], g["first"]) is not None:
            b["lead"].append(_days(o["order_date"], g["first"]))
    parts: dict[str, dict] = {}
    for (pid, sid), b in by.items():
        cur = next(iter(b["currencies"])) if len(b["currencies"]) == 1 else None
        first, last = b["steps"][0]["price"], b["steps"][-1]["price"]
        r = ro.get(pid) or {}
        part = parts.setdefault(pid, {"part_id": pid, "name": names.get(pid), "run_out_day": r.get("run_out_day"),
                                      "line_stopper": pid in stopped, "suppliers": []})
        part["suppliers"].append({"supplier_id": sid, "name": sup_name(sid), "currency": cur,
                                  "currency_assumed": bool(cur and b["unpriced_currency"]),
                                  "price": last, "first_price": first, "since": b["steps"][0]["date"], "last_order": b["last_order"],
                                  "change_pct": round(100 * (last - first) / first, 1) if first and (cur or not b["currencies"]) else None,
                                  "steps": b["steps"], "lead_days": round(avg(b["lead"])) if b["lead"] else None})
    for p in parts.values():
        p["suppliers"].sort(key=lambda s: s["last_order"], reverse=True)
    out_parts = sorted(parts.values(), key=lambda p: (p["run_out_day"] is None, p["run_out_day"] or "", p["part_id"]))
    return {"today": t, "lines": lines, "suppliers": reliability, "parts": out_parts, "hint": None}


_CLAIM = re.compile(r"^(?P<value>.*) \((?P<file>.+) row (?P<row>[^)]+)\)$")


@app.get("/api/data")
def data_health():
    """The Customer's data health check: Claims per object, Conflicts, the Needs-a-Look List."""
    cl = claims()
    if not cl:
        return {"tables": {}, "conflicts": [], "needs_a_look": [], "hint": HINT_CLAIMS}
    tables = {t: cl.execute(f"select count(*) from {t}").fetchone()[0] for t in CLAIM_TABLES if has_table(cl, t)}
    conflicts = []
    for c in rows(cl, "select * from conflicts"):
        parsed = [(m.groupdict() if (m := _CLAIM.match(s)) else {"value": s, "file": None, "row": None})
                  for s in jlist(c.get("claims"))]
        conflicts.append({**c, "claims": parsed})
    look = [{**r, "src": src(r)} for r in rows(cl, "select * from needs_a_look order by src_file, src_row")]
    return {"tables": tables, "conflicts": conflicts, "needs_a_look": look,
            "hint": None if has_table(cl, "run_out") else HINT_RADAR}


@app.get("/api/doc")
def doc(path: str):
    """A Source File, so every Claim is one click away. A sheet label like 'plan.xlsx [W51]' opens the workbook."""
    p = (DATA_ROOT / re.sub(r" \[[^\]]*\]$", "", path)).resolve()
    if not p.is_relative_to(DATA_ROOT.resolve()) or not p.is_file():
        raise HTTPException(404, "no such document")
    return FileResponse(p)


# plant (globe) -------------------------------------------------------------------
def _used_ports(ships: list[dict]) -> list[dict]:
    """The ports and airports on a shipment's route (origin, via, destination) that have coordinates."""
    known = places.ports(DATA_ROOT)
    codes = {c for s in ships for c in [s.get("origin"), s.get("destination"), *(s.get("via") or [])] if c}
    return [known[c] for c in sorted(codes) if c in known]


@app.get("/api/plant")
def plant():
    cl = claims()
    con = cases_db()
    open_cases = [dict(r) for r in con.execute("select supplier_id, part_id, order_number from \"case\" where state<>'closed'")]
    ro, ships = run_out(cl), shipments(cl)
    stoppers = line_stoppers(cl, ro, ships)
    supplier_of = {r["order_number"]: r["supplier_id"] for r in rows(cl, "select order_number, supplier_id from order_state")}
    if not supplier_of:
        supplier_of = {r["order_number"]: r["supplier_id"] for r in rows(cl, "select order_number, supplier_id from order_line")}
    t = today().isoformat()

    def risk(day: Optional[str], stop: bool) -> str:
        if stop:
            return "high"
        if not day:
            return "none"
        return "medium" if (date.fromisoformat(day[:10]) - today()).days < 14 else "low"

    def worst(pairs) -> str:
        levels = [risk((ro.get(p) or {}).get("run_out_day"), (o, p) in stoppers) for o, p in pairs]
        return next((lv for lv in ("high", "medium", "low") if lv in levels), "none")

    coords = coordinates()
    by_sup = {r["supplier_id"]: r for r in coords if r.get("supplier_id")}
    site = next((r for r in coords if any(str(v).strip().lower() == "plant" for v in r.values())), None)
    base, profs, comps = suppliers(cl), places.profiles(DATA_ROOT), places.components(DATA_ROOT)
    out_sup = []
    for sid in [*base, *(i for i in profs if i not in base)]:
        s, pr = base.get(sid) or {}, profs.get(sid) or {}
        c = by_sup.get(sid, {})
        mine = [(x["order_number"], x["part_id"]) for x in open_cases if x["supplier_id"] == sid]
        out_sup.append({"supplier_id": sid, "name": s.get("name") or pr.get("name") or sid,
                        "country": s.get("country") or pr.get("country"), "language": s.get("language") or pr.get("language"),
                        "email": s.get("email") or pr.get("email"), "city": c.get("city") or pr.get("city"),
                        "lat": _float(c.get("lat")) if c else pr.get("lat"), "lon": _float(c.get("lon")) if c else pr.get("lon"),
                        "src": s.get("src") or pr.get("src"),
                        "coord_src": {"file": c["_file"], "row": c["_row"]} if c else pr.get("src"),
                        "open_cases": len(mine), "risk": worst(mine),
                        "profile": {k: pr.get(k) for k in ("legal_name", "category", "currency", "payment_terms", "incoterm",
                                                           "since", "status", "qualification", "contact", "phone", "notes")},
                        "supplies": comps.get(sid, [])})
    ships = places.enrich_shipments(DATA_ROOT, ships) if ships else places.open_shipments(DATA_ROOT)
    out_ship = []
    for s in ships:
        pairs = [tuple(c[:2]) for c in s["carries"]]
        sids = sorted({supplier_of.get(o) for o, _ in pairs} - {None})
        out_ship.append({"reference": s.get("reference"), "shipment_id": s.get("shipment_id"), "eta": s.get("eta"),
                         "eta_prev": s.get("eta_prev"), "status": s.get("status"), "carries": pairs,
                         "supplier_id": s.get("supplier_id") or (sids[0] if sids else None), "src": s["src"],
                         **{k: s.get(k) for k in ("mode", "carrier", "origin", "via", "destination", "etd", "note",
                                                  "last_lat", "last_lon", "updated_at")},
                         "arrived": bool(s.get("eta") and str(s["eta"])[:10] <= t and
                                         re.search(r"arriv|deliver|receiv", str(s.get("status") or ""), re.I)),
                         "risk": worst([(o, p) for o, p in pairs if p != "*"] or
                                       [(o, x["part_id"]) for o, _ in pairs for x in open_cases if x["order_number"] == o])})
    return {
        "today": t,
        "plant": {"name": site.get("name"), "city": site.get("city"), "country": site.get("country"), "lat": _float(site["lat"]), "lon": _float(site["lon"]),
                  "src": {"file": site["_file"], "row": site["_row"]}} if site else None,
        "suppliers": out_sup,
        "shipments": out_ship,
        "ports": _used_ports(out_ship),
        "hint": None if cl else HINT_CLAIMS,
    }


app.mount("/globes", StaticFiles(directory=ROOT / "globes"), name="globes")
app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
