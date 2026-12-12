"""FastAPI backend: JSON API under /api, static UI from web/.

Other packages (data_factory.loaders, tools.impl, agent_factory) are imported lazily inside
the endpoints that need them, so the app starts while they are still being built.
"""
from __future__ import annotations

from dotenv import load_dotenv

load_dotenv()

import csv
import os
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import backend

from data_factory.models import (
    TRANSITIONS, CaseState, OrderLine, Person, Shipment, StockCover, Supplier,
)
from data_factory.store import Store

ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = Path(os.environ.get("DATA_ROOT", ROOT / "data" / "acme"))
store = Store(os.environ.get("SUPERPOWER_DB", "superpower.db"))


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

CLOSED = {CaseState.resolved.value}


@app.exception_handler(ImportError)
def _not_ready(_: Request, exc: ImportError):
    return JSONResponse({"detail": f"not available yet: {exc}"}, status_code=503)


def today() -> date:
    return date.fromisoformat(os.environ["SUPERPOWER_TODAY"]) if os.environ.get("SUPERPOWER_TODAY") else date.today()


# raw master data the records don't carry (coordinates, safety stock) -------------
@lru_cache(maxsize=None)
def _csv(name: str) -> tuple[dict, ...]:
    """All rows of every file called `name` under the data root (e.g. each supplier's profile.csv)."""
    rows = []
    for p in sorted(DATA_ROOT.rglob(name)):
        with open(p, newline="", encoding="utf-8-sig") as f:
            rows += list(csv.DictReader(f))
    return tuple(rows)


def _float(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ports() -> dict[str, dict]:
    out = {r["locode"]: {"code": r["locode"], "name": r["name"], "lat": _float(r["lat"]), "lon": _float(r["lon"])}
           for r in _csv("ports.csv")}
    for r in _csv("sites.csv"):  # destinations may be a site id like PLT-HAM
        out.setdefault(r["site_id"], {"code": r["site_id"], "name": r["name"], "lat": _float(r["lat"]), "lon": _float(r["lon"])})
    return out


def _descriptions() -> dict[str, str]:
    d = {r["component_id"]: r["description"] for r in _csv("components.csv") if r.get("component_id")}
    d.update({s.material_id: s.description for s in store.all(StockCover) if s.description})
    return d


# helpers -------------------------------------------------------------------------
def _case_or_404(case_id: str):
    case = store.get_case(case_id)
    if not case:
        raise HTTPException(404, f"no case {case_id}")
    return case


def _context(case_id: Optional[str] = None):
    try:
        from agent_factory.runner import make_context
        ctx = make_context(store)
    except ImportError:
        from tools.context import ToolContext
        from tools.email_io import make_mailer
        ctx = ToolContext(store=store, data_root=DATA_ROOT, mailer=make_mailer(), today=today())
    ctx.case_id = case_id
    return ctx


def _update_case(case_id: str, state: CaseState, fields: dict) -> dict:
    try:
        from tools.impl import update_case
    except ImportError:  # ponytail: fallback until tools.impl lands; delete it then
        case = _case_or_404(case_id)
        if state != case.state and state not in TRANSITIONS[case.state]:
            return {"ok": False, "error": f"{case.state.value} -> {state.value} not allowed"}
        store.save_case(case.model_copy(update={**fields, "state": state, "updated_at": datetime.now(timezone.utc)}))
        store.log("case_updated", case_id, state=state.value, fields=fields, by="human")
        return {"ok": True, "data": store.get_case(case_id).model_dump(mode="json")}
    return update_case(_context(case_id), case_id, state.value, fields)


def _ok(res: dict) -> dict:
    if not res.get("ok"):
        raise HTTPException(409, res.get("error", "failed"))
    return res


def _pending_draft(case_id: str) -> Optional[dict]:
    """The latest draft event wins: draft_pending means it still waits for a human."""
    for e in store.events(case_id, limit=500):
        if e["kind"] in ("draft_pending", "draft_approved", "email_sent"):
            return e if e["kind"] == "draft_pending" else None
    return None


# cases ---------------------------------------------------------------------------
def _row(case, suppliers, covers, desc) -> dict:
    cover = covers.get(case.material_id)
    sup = suppliers.get(case.supplier_id)
    return {
        **case.model_dump(mode="json", exclude={"evidence"}),
        "supplier_name": sup.name if sup else case.supplier_id,
        "material_description": desc.get(case.material_id),
        "days_of_cover": cover.days_of_cover if cover else None,
        "pending_draft": _pending_draft(case.case_id) is not None,
    }


@app.get("/api/cases")
def list_cases(state: Optional[str] = None):
    suppliers = {s.supplier_id: s for s in store.all(Supplier)}
    covers = {c.material_id: c for c in store.all(StockCover)}
    desc = _descriptions()
    cases = store.cases(state.split(",") if state else None)
    return [_row(c, suppliers, covers, desc) for c in cases]


@app.get("/api/cases/{case_id}")
def get_case(case_id: str):
    case = _case_or_404(case_id)
    sup = store.get(Supplier, case.supplier_id)
    cover = store.get(StockCover, case.material_id)
    return {
        "case": case.model_dump(mode="json"),
        "order_line": (ol.model_dump(mode="json") if (ol := store.get(OrderLine, f"{case.po_number}-{case.po_line}")) else None),
        "supplier": sup.model_dump(mode="json") if sup else None,
        "stock_cover": cover.model_dump(mode="json") if cover else None,
        "material_description": _descriptions().get(case.material_id),
        "messages": [m.model_dump(mode="json") for m in store.messages(case_id)],
        "events": store.events(case_id),
        "pending_draft": _pending_draft(case_id),
    }


@app.post("/api/cases/{case_id}/run")
def run_one(case_id: str):  # sync def: FastAPI runs it in its threadpool
    _case_or_404(case_id)
    from agent_factory.runner import make_context, run_case
    return run_case(make_context, case_id)


@app.post("/api/run")
def run_all(limit: Optional[int] = None):
    from agent_factory.runner import make_context, run_cycle
    return run_cycle(make_context, limit=limit)


def _human_for(case) -> Optional[str]:
    """The buyer on the order line if we know their email, else the first buyer on file."""
    people = store.all(Person)
    ol = store.get(OrderLine, f"{case.po_number}-{case.po_line}")
    if ol and ol.buyer:
        for p in people:
            if p.email and ol.buyer.lower() in (p.name.lower(), p.email.lower()):
                return p.email
    return next((p.email for p in people if p.email and "buyer" in p.role.lower()), None)


@app.post("/api/cases/{case_id}/takeover")
def takeover(case_id: str, body: dict = Body(default={})):
    case = _case_or_404(case_id)
    owner = body.get("owner_email") or _human_for(case)
    res = _ok(_update_case(case_id, CaseState.escalated, {"owner_email": owner}))
    store.log("human_takeover", case_id, owner_email=owner)
    return res


@app.post("/api/cases/{case_id}/close")
def close(case_id: str, body: dict = Body(default={})):
    _case_or_404(case_id)
    fields = {"summary": body["summary"]} if body.get("summary") else {}
    res = _ok(_update_case(case_id, CaseState.resolved, fields))
    store.log("human_closed", case_id)
    return res


@app.post("/api/cases/{case_id}/edit")
def edit_draft(case_id: str, body: dict = Body(...)):
    draft = _pending_draft(case_id)
    if not draft:
        raise HTTPException(404, "no pending draft")
    new = {k: body.get(k, draft.get(k)) for k in ("to", "subject", "body")}
    store.log("draft_pending", case_id, **new, edited_by="human")
    return _pending_draft(case_id)


@app.post("/api/cases/{case_id}/approve")
def approve_draft(case_id: str):
    draft = _pending_draft(case_id)
    if not draft:
        raise HTTPException(404, "no pending draft")
    from agent_factory.runner import send_draft
    case = _case_or_404(case_id)
    try:
        res = send_draft(_context(case_id), case, draft["to"], draft["subject"], draft["body"], draft.get("language"))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    store.log("draft_approved", case_id, by="human")
    return res


@app.post("/api/sync")
def sync():
    from data_factory.loaders import run_loaders
    counts = run_loaders(DATA_ROOT, store, use_llm=False)
    _csv.cache_clear()
    try:
        from agent_factory.detect import detect_cases
        cases = len(detect_cases(store, today()))
    except ImportError:  # loaders still useful before detect lands
        cases = None
    store.log("sync", counts=counts, cases=cases)
    return {"loaded": counts, "cases": cases}


@app.get("/api/events")
def events(limit: int = 50):
    return store.events(limit=limit)


@app.get("/api/doc")
def doc(path: str):
    """A source document, so every Evidence.source_doc is one click away."""
    p = (DATA_ROOT / path).resolve()
    if not p.is_file() or not p.is_relative_to(DATA_ROOT.resolve()):
        raise HTTPException(404, "no such document")
    return FileResponse(p)


# plant (3D view) -----------------------------------------------------------------
def _progress(s: Shipment, t: date) -> Optional[float]:
    if not (s.etd and s.eta) or s.eta <= s.etd:
        return None
    return max(0.0, min(1.0, (t - s.etd).days / (s.eta - s.etd).days))


@app.get("/api/plant")
def plant():
    t = today()
    ports = _ports()
    open_cases = [c for c in store.cases() if c.state.value not in CLOSED]
    by_sup, by_mat = {}, {}
    for c in open_cases:
        by_sup[c.supplier_id] = by_sup.get(c.supplier_id, 0) + 1
        by_mat[c.material_id] = by_mat.get(c.material_id, 0) + 1

    cover = {c.material_id: c.days_of_cover for c in store.all(StockCover)}

    def risk(cases) -> str:
        """Cases glow by how close their part is to running out: high < 5 days, medium < 10, low otherwise."""
        days = [cover.get(c.material_id) for c in cases]
        known = [d for d in days if d is not None]
        if not cases:
            return "none"
        worst = min(known) if known else None
        return "high" if worst is not None and worst < 5 else "medium" if worst is not None and worst < 10 else "low"

    profiles = {r["supplier_id"]: r for r in _csv("profile.csv")}
    suppliers = []
    for s in store.all(Supplier):
        p = profiles.get(s.supplier_id, {})
        suppliers.append({**s.model_dump(mode="json"), "city": p.get("city"),
                          "lat": _float(p.get("lat")), "lon": _float(p.get("lon")),
                          "open_cases": by_sup.get(s.supplier_id, 0),
                          "risk": risk([c for c in open_cases if c.supplier_id == s.supplier_id])})

    shipments = []
    for s in store.all(Shipment):
        mine = [c for c in open_cases if c.material_id in s.material_ids]
        shipments.append({**s.model_dump(mode="json"), "origin_port": ports.get(s.origin),
                          "destination_port": ports.get(s.destination), "progress": _progress(s, t),
                          "open_cases": len(mine), "risk": risk(mine)})

    safety = {}  # stock_snapshot.csv safety_stock is in units, one value per material
    for r in _csv("stock_snapshot.csv"):
        if (v := _float(r.get("safety_stock"))) is not None:
            safety[r["material_id"]] = v
    desc = _descriptions()
    stock = []
    for c in store.all(StockCover):
        ss = safety.get(c.material_id)
        stock.append({**c.model_dump(mode="json"), "description": c.description or desc.get(c.material_id),
                      "safety_qty": ss, "safety_days": ss / c.daily_need if ss is not None and c.daily_need else None,
                      "open_cases": by_mat.get(c.material_id, 0)})
    stock.sort(key=lambda x: (x["days_of_cover"] is None, x["days_of_cover"] or 0))

    site = next((r for r in _csv("sites.csv") if r.get("type") == "plant"), None)
    return {
        "today": t.isoformat(),
        "plant": {"id": site["site_id"], "name": site["name"], "city": site["city"],
                  "lat": _float(site["lat"]), "lon": _float(site["lon"])} if site else None,
        "ports": list(ports.values()),
        "suppliers": suppliers,
        "shipments": shipments,
        "stock": stock,
    }


app.mount("/globes", StaticFiles(directory=ROOT / "globes"), name="globes")
app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
