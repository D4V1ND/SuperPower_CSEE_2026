"""The Supplier Chaser loop on the toolkit: read replies into cases, detect, run due cases in Chase Priority order.

    python -m agent_factory.runner [--limit N] [--case ID]

The toolkit owns case states, gates, templates, follow-up scheduling and case memory. This module only decides
which case runs when, with which agent, and makes sure every run leaves the case in a state that moves on:
an agent run that ends without progress hands the case to a person.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import threading
from data_factory import sync
from data_factory.sync import data_path
from collections import Counter
from datetime import timedelta
from email.utils import parseaddr

from agent_factory import detect as detect_mod
from agent_factory import factory, review
from agent_factory.specs import REPLY_READER, CaseOutcome, spec_for
from toolkit import casestore as cs
from toolkit import data
from toolkit.config import load_config
from toolkit.manager import ESCALATE, ToolManager, build_manager
from toolkit.runner import Session
from toolkit.session_log import SessionLog
from toolkit.transport import DryRunTransport, InboundMail, SmtpImapTransport, parse_case_token

INBOX_LOOKBACK_DAYS = 14          # inbound mail is deduped per case, so re-reading a window is safe
RUNNABLE = ("opened", "reply_received")


def make_manager() -> ToolManager:
    """ToolManager over CLAIMS_DB (read-only) and CASE_DB, mail via SMTP/IMAP when SMTP_HOST is set, else dry run."""
    path = data_path("CLAIMS_DB", "data/served.sqlite")
    if not path.exists():
        raise FileNotFoundError(f"{path} not found: run data_factory.sync, data_factory.pipeline and data_factory.radar first, or set CLAIMS_DB")
    claims = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    claims.row_factory = sqlite3.Row
    cfg = load_config(os.environ.get("CUSTOMER", "acme"))
    sender = (os.environ.get("MAIL_SENDER") or os.environ.get("SENDER_EMAIL") or os.environ.get("SMTP_USER")
              or "procurement@example.invalid")
    saved = sync.settings()
    cfg["mail"] = {**cfg["mail"], "sender": sender, "signature": saved.get("signature") or saved.get("agent_name") or ""}
    cfg["registered_senders"] = [s for s in cfg.get("registered_senders", []) if "@" in str(s)] or [sender]
    transport = SmtpImapTransport() if os.environ.get("SMTP_HOST") else DryRunTransport()
    return review.install(build_manager(claims, cs.connect(str(data_path("CASE_DB", "data/cases.sqlite"))),
                                        transport, cfg))


def _log() -> SessionLog:
    return SessionLog(data_path("SESSION_LOG", "logs/sessions.jsonl"))


# ---------------------------------------------------------------- inbound mail

def _match(tm, mail: InboundMail) -> tuple[dict, str] | None:
    """(case, supplier_id) when the subject token AND the sender address both belong to the case (doc 03 s5)."""
    try:
        case = cs.get_case(tm.case_db, parse_case_token(mail.subject) or "")
    except cs.NotFound:
        return None
    sender = parseaddr(mail.sender)[1].lower()
    for sid in [case["supplier_id"], *(c["supplier_id"] for c in cs.list_candidates(tm.case_db, case["case_id"]))]:
        if ((data.supplier_row(tm.claims_db, sid) or {}).get("email") or "").lower() == sender:
            return case, sid
    return None


def classify(tm, case: dict, mail: InboundMail, log: SessionLog) -> dict:
    """LLM reading, then the toolkit's code checks (verbatim quotes, confirms verified against the terms)."""
    terms = case["original_terms"] or {}
    try:
        raw = factory.run(REPLY_READER, f"Subject: {mail.subject}\n\n{mail.body}", case_id=case["case_id"], log=log,
                          context={"order": f"{case['order_number']}/{case['line_number']} part {case['part_id']}",
                                   "ordered": terms}).model_dump()
    except Exception as e:
        raw = {"category": "unclear", "confidence": 0.0, "needs_human": True,
               "info": [f"classifier_error: {type(e).__name__}"]}
    return cs.finalize_classification(raw, mail.body, terms, tm.config)


def _escalate(tm, case_id: str, note: str, reason: str = "escalation") -> None:
    cs.transition(tm.case_db, case_id, "awaiting_human", actor="system", human_reason=reason, note=note,
                  pending_action={"escalation": note}, now=tm.clock(), tool="runner")


def read_inbox(tm, log: SessionLog | None = None) -> dict:
    """Store each new supplier reply on its case, classified, then switch bundle or hand it to a person."""
    log = log or SessionLog(None)
    out: dict = {"stored": [], "duplicate": 0, "unmatched": []}
    for mail in tm.outbox.fetch_new(tm.clock() - timedelta(days=INBOX_LOOKBACK_DAYS)):
        hit = _match(tm, mail)
        if hit is None:
            out["unmatched"].append({"message_id": mail.message_id, "sender": mail.sender, "subject": mail.subject, "body": mail.body})
            continue
        case, sid = hit
        if tm.case_db.execute("SELECT 1 FROM message WHERE case_id=? AND channel_msg_id=?",
                              (case["case_id"], mail.message_id)).fetchone():
            out["duplicate"] += 1
            continue
        cl = classify(tm, case, mail, log)
        res = cs.case_append_inbound(tm.case_db, case_id=case["case_id"], supplier_id=sid,
                                     channel_msg_id=mail.message_id, subject=mail.subject, body=mail.body,
                                     classification=cl, now=tm.clock())
        case = cs.get_case(tm.case_db, case["case_id"])
        if case["state"] == "reply_received":
            if cl["needs_human"]:          # unclear, low confidence, or a price/quantity difference in a "confirms"
                _escalate(tm, case["case_id"], f"reply needs a person: {cl['category']} {cl.get('info')}",
                          "approval" if cl["extracted"]["price_changed"] or cl["extracted"]["quantity_changed"]
                          else "question")
            else:
                nxt = tm.switch(case, cl)
                if nxt == ESCALATE:
                    _escalate(tm, case["case_id"], "bundle switch limit reached")
                elif nxt:
                    cs.update_case_fields(tm.case_db, case["case_id"], bundle=nxt, now=tm.clock())
        out["stored"].append({"case_id": case["case_id"], "message_id": res["message_id"],
                              "category": cl["category"], "state": cs.get_case(tm.case_db, case["case_id"])["state"]})
    return out


# ---------------------------------------------------------------- one case

def _outbound(tm, case_id: str) -> list[dict]:
    return [dict(r) for r in tm.case_db.execute(
        "SELECT * FROM message WHERE case_id=? AND direction='out' AND status='sent' ORDER BY at, rowid", (case_id,))]


def _context(tm, case: dict, wake: str) -> dict:
    ctx = {"today": tm.clock().date().isoformat(), "wake_reason": wake, "case_id": case["case_id"],
           "trigger": case["trigger_type"], "bundle": case["bundle"], "supplier_id": case["supplier_id"],
           "order_number": case["order_number"], "line_number": case["line_number"], "part_id": case["part_id"],
           "need_date": case["need_date"], "original_terms": case["original_terms"],
           "checks_at_open": (case["trigger_snapshot"] or {}).get("checks"),
           "emails_sent": len(_outbound(tm, case["case_id"]))}
    inbound = [m for m in cs.get_messages(tm.case_db, case["case_id"], 20) if m["direction"] == "in"]
    if inbound:
        m = inbound[-1]
        ctx["last_reply"] = {"message_id": m["message_id"], "subject": m["subject"], "body": m["body_text"],
                             "classification": m["classification"]}
    return ctx


def _ensure_followup(tm, case: dict) -> None:
    """A case waiting on the supplier always has a follow-up pending (the agent normally schedules it)."""
    if case["state"] != "awaiting_reply" or cs.list_followups(tm.case_db, case["case_id"], ("pending",)):
        return
    sent = _outbound(tm, case["case_id"])
    hours = (tm.config.get("followup") or {}).get("after_hours") or [24]
    try:
        cs.schedule(tm.case_db, case["case_id"], int(hours[min(case["followup_attempts"], len(hours) - 1)]),
                    "no_reply", sent[-1]["message_id"], tm.config, tm.clock(), actor="system")
    except cs.CaseError as e:
        _escalate(tm, case["case_id"], f"no follow-up possible: {e.message}")


RUNNING: set[str] = set()   # cases whose agent is working right now (the app shows Run agent as busy, and a second run is refused)
_running_lock = threading.Lock()


def _run(tm, case: dict, wake: str, log: SessionLog) -> dict:
    """Run the case's agent unless it is already running on that case (a second press, Auto-run and Run cycle never overlap)."""
    cid = case["case_id"]
    with _running_lock:
        if cid in RUNNING:
            return {"case_id": cid, "skipped": True, "running": True, "state": case["state"], "human_reason": case["human_reason"]}
        RUNNING.add(cid)
    try:
        return _run_now(tm, case, wake, log)
    finally:
        with _running_lock:
            RUNNING.discard(cid)


def _run_now(tm, case: dict, wake: str, log: SessionLog) -> dict:
    cid = case["case_id"]
    spec = spec_for(case["bundle"])
    before = (case["state"], len(_outbound(tm, cid)))
    cs.update_case_fields(tm.case_db, cid, wake_reason=wake, now=tm.clock())
    out: dict = {"case_id": cid, "bundle": case["bundle"], "agent": spec.name, "wake": wake, "state_before": before[0]}
    try:
        res: CaseOutcome = factory.run(spec, f"Work on case {cid} ({wake}).", log=log,
                                       session=Session(tm, case["bundle"], cid, spec.name, log),
                                       context=_context(tm, case, wake))
        out["output"] = res.model_dump()
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    case = cs.get_case(tm.case_db, cid)
    progressed = (case["state"], len(_outbound(tm, cid))) != before
    # a failed run (model down, turn cap) leaves the case as it was; the next cycle retries it
    if "output" in out and not progressed and case["state"] not in ("closed", "awaiting_human") and wake != "manual":
        _escalate(tm, cid, f"agent {spec.name} made no progress: {out['output']['summary']}")
        out["safety_net"] = "escalated"
    _ensure_followup(tm, cs.get_case(tm.case_db, cid))
    case = cs.get_case(tm.case_db, cid)
    return {**out, "state": case["state"], "human_reason": case["human_reason"], "outcome": case["outcome"]}


def run_case(case_id: str, tm=None) -> dict:
    """Run the case's agent now, ignoring its schedule. Closed or paused (awaiting_human) cases are skipped."""
    tm = review.install(tm or make_manager())
    try:
        case = cs.get_case(tm.case_db, case_id)
    except cs.NotFound:
        return {"case_id": case_id, "error": "no such case"}
    if case["state"] in ("closed", "awaiting_human"):
        return {"case_id": case_id, "skipped": True, "state": case["state"], "human_reason": case["human_reason"]}
    wake = {"opened": "opened", "reply_received": "reply_received"}.get(case["state"], "manual")
    return _run(tm, case, wake, _log())


# ---------------------------------------------------------------- the cycle

def chase_priority(tm, case: dict) -> tuple:
    """Line Stoppers first, then the Part's Run-out Day, earliest first (CONTEXT.md)."""
    ro = (data.run_out_row(tm.claims_db, case["part_id"]) or {}).get("run_out_day") if case["part_id"] else None
    return (case["trigger_type"] != "line_stopper", ro or "9999-12-31", case["case_id"])


def run_cycle(tm=None, limit: int | None = None) -> dict:
    """One pass: inbound mail, detection, due follow-ups, then agent runs (at most `limit`) in Chase Priority."""
    tm = review.install(tm or make_manager())
    log = _log()
    inbox = read_inbox(tm, log)
    opened = detect_mod.detect(tm)
    woken: list[str] = []
    ticks = cs.followup_tick(tm.case_db, worker="runner", config=tm.config, now=tm.clock(),
                             wake=lambda case_id, **_: woken.append(case_id))
    due = [cs.case_dict(r) for r in tm.case_db.execute(
        f'SELECT * FROM "case" WHERE state IN ({",".join("?" * len(RUNNABLE))})', RUNNABLE)]
    due += [cs.get_case(tm.case_db, c) for c in woken if cs.get_case(tm.case_db, c)["state"] == "awaiting_reply"]
    due.sort(key=lambda c: chase_priority(tm, c))
    runs = []
    for case in due[:limit] if limit is not None else due:
        wake = "followup_due" if case["state"] == "awaiting_reply" else case["state"]
        runs.append(_run(tm, case, wake, log))
    summary = {"today": tm.clock().date().isoformat(), "inbox": inbox, "opened": [c["case_id"] for c in opened],
               "followups": ticks, "runs": runs, "skipped_by_limit": max(len(due) - len(runs), 0),
               "states": dict(Counter(r["state"] for r in tm.case_db.execute('SELECT state FROM "case"')))}
    log.write("cycle", agent_id="runner", case_id=None, bundle=None, tool=None, status="ok",
              result_summary=json.dumps({k: summary[k] for k in ("opened", "skipped_by_limit", "states")})[:300])
    return summary


def main(argv=None) -> None:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    p = argparse.ArgumentParser(description="Run the Supplier Chaser once.")
    p.add_argument("--limit", type=int, default=None, help="run at most N cases")
    p.add_argument("--case", default=None, help="run one case now, ignoring its schedule")
    a = p.parse_args(argv)
    print(json.dumps(run_case(a.case) if a.case else run_cycle(limit=a.limit), indent=2, default=str))


if __name__ == "__main__":
    main()
