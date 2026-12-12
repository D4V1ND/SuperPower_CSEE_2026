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
import threading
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

from app import places

from data_factory.sync import data_path
from toolkit import casestore as cs
from toolkit.data import has_table, jlist, query

ROOT = Path(__file__).resolve().parent.parent
CLAIMS_DB = data_path("CLAIMS_DB", "data/served.sqlite")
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
    yield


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
    return cs.connect(str(CASE_DB))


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


def summary(case: dict, sups, names, ro, stoppers, questions: int, draft: bool) -> dict:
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
    out = [summary(c, sups, names, ro, stoppers, qs.get(c["case_id"], 0), draft_of(con, c) is not None)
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
    return {
        "case": {**summary(case, sups, names, ro, stoppers, sum(q["status"] == "open" for q in questions), draft is not None),
                 **{k: case.get(k) for k in ("trigger_snapshot", "original_terms", "current_offer", "outcome_note",
                                             "return_state", "closed_at", "version")}},
        "order": {**order[0], "src": src(order[0])} if order else None,
        "confirmations": [{**c, "src": src(c)} for c in
                          rows(cl, "select * from order_confirmation where order_number=? and part_id=?", (o, p))],
        "supplier": sups.get(case["supplier_id"]),
        "run_out": ro.get(p),
        "line_stopper": stoppers.get((o, p)),
        "shipments": [s for s in ships if any(c[0] == o and c[1] in (p, "*") for c in s["carries"])],
        "messages": cs.get_messages(con, case_id, last_n=500),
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
    from agent_factory.runner import make_manager
    from toolkit.core import ToolContext, ToolError
    from toolkit.tools.actions import approve_draft
    tm = make_manager()
    ctx = ToolContext(case_id=case_id, claims_db=tm.claims_db, case_db=tm.case_db, config=tm.config,
                      now=tm.clock, outbox=tm.outbox)
    try:
        ref = approve_draft(ctx, draft["message_id"], _who(body))
    except ToolError as e:
        raise HTTPException(409, e.message)
    return {"ok": True, "status": ref.status, "message_id": ref.message_id}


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
    q = cs.answer_question(con, case_id, qid, body["answer"].strip())
    cs.audit_write(con, actor=f"human:{_who(body)}", case_id=case_id, tool="answer_question", decision="answered",
                   input={"qid": qid, "note": body["answer"].strip()})
    return q


@app.post("/api/cases/{case_id}/run")
def run_one(case_id: str):  # sync def: FastAPI runs it in its threadpool
    cs.get_case(cases_db(), case_id)
    from agent_factory.runner import run_case
    return run_case(case_id)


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
        elif kind == "question":
            item["questions"] = [{"qid": q["qid"], "text": q["text"]} for q in cs.list_questions(con, c["case_id"]) if q["status"] == "open"]
        pa = c.get("pending_action") if isinstance(c.get("pending_action"), dict) else {}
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
        "plant": {"name": site.get("name"), "city": site.get("city"), "lat": _float(site["lat"]), "lon": _float(site["lon"]),
                  "src": {"file": site["_file"], "row": site["_row"]}} if site else None,
        "suppliers": out_sup,
        "shipments": out_ship,
        "ports": _used_ports(out_ship),
        "hint": None if cl else HINT_CLAIMS,
    }


app.mount("/globes", StaticFiles(directory=ROOT / "globes"), name="globes")
app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
