"""Case memory (doc 04): cases.sqlite, state machine, follow-ups, locks, audit, reply classification.

Plain functions over a sqlite3 connection. Agent-facing tools live in toolkit/tools/cases.py.
System-only entry points here: case_open, case_append_inbound, followup_tick, audit_write.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from pydantic import BaseModel, Field

STATES = ("opened", "awaiting_reply", "reply_received", "sourcing", "awaiting_human", "closed")
OUTCOMES = ("confirmed_as_agreed", "conditions_accepted", "alternative_supplier_committed",
            "resolved_by_human", "superseded", "abandoned")
HUMAN_REASONS = ("approval", "question", "escalation")
CATEGORIES = ("confirms", "cannot_deliver", "changed_conditions", "question_or_partial", "auto_reply", "unclear")
FLAGS = ("price_changed", "quantity_changed", "date_changed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS "case"(
  case_id TEXT PRIMARY KEY, parent_case_id TEXT REFERENCES "case"(case_id),
  trigger_type TEXT NOT NULL, order_number TEXT, line_number TEXT, part_id TEXT,
  trigger_snapshot TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('opened','awaiting_reply','reply_received','sourcing','awaiting_human','closed')),
  human_reason TEXT CHECK(human_reason IN ('approval','question','escalation')),
  return_state TEXT, pending_action TEXT,
  outcome TEXT, outcome_note TEXT,
  supplier_id TEXT NOT NULL, bundle TEXT NOT NULL, need_date TEXT,
  original_terms TEXT NOT NULL, current_offer TEXT,
  followup_attempts INTEGER NOT NULL DEFAULT 0, next_check_at TEXT, wake_reason TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  CHECK((state='closed') = (outcome IS NOT NULL)));
CREATE UNIQUE INDEX IF NOT EXISTS one_open_case ON "case"(order_number,line_number,trigger_type) WHERE state<>'closed';
CREATE TABLE IF NOT EXISTS message(
  message_id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case",
  direction TEXT NOT NULL, supplier_id TEXT NOT NULL, channel_msg_id TEXT, in_reply_to TEXT,
  thread_id TEXT, template TEXT, idempotency_key TEXT,
  at TEXT NOT NULL, subject TEXT, body_text TEXT, attachments TEXT,
  status TEXT NOT NULL, approved_by TEXT, classification TEXT,
  UNIQUE(case_id, channel_msg_id));
CREATE UNIQUE INDEX IF NOT EXISTS message_idem ON message(case_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS open_question(
  qid TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case", text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', answer TEXT, asked_at TEXT NOT NULL, answered_at TEXT, options TEXT);
CREATE TABLE IF NOT EXISTS case_candidate(
  case_id TEXT NOT NULL REFERENCES "case", supplier_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'proposed', evidence TEXT, offer TEXT, updated_at TEXT NOT NULL,
  PRIMARY KEY(case_id, supplier_id));
CREATE TABLE IF NOT EXISTS followup(
  followup_id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case",
  due_at TEXT NOT NULL, reason TEXT NOT NULL, attempt INTEGER NOT NULL,
  anchor_message_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  claimed_by TEXT, claimed_at TEXT, fired_at TEXT);
CREATE INDEX IF NOT EXISTS followup_due ON followup(status, due_at);
CREATE TABLE IF NOT EXISTS run_lock(lock_key TEXT PRIMARY KEY, owner TEXT NOT NULL, acquired_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS escalation(
  escalation_id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case", reason TEXT NOT NULL, flags TEXT,
  brief TEXT, options TEXT, recommended TEXT, evidence TEXT, owner TEXT, status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL);
-- A person's approval of exact new terms (an escalation option with figures). It lets exactly one Supplier email
-- with those figures through the financial rule; used_message_id marks it spent.
CREATE TABLE IF NOT EXISTS approval(
  approval_id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL REFERENCES "case", escalation_id TEXT,
  approver TEXT NOT NULL, role TEXT, terms TEXT NOT NULL, reply_message_id TEXT, at TEXT NOT NULL,
  used_message_id TEXT);
CREATE TABLE IF NOT EXISTS audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, case_id TEXT, run_id TEXT,
  actor TEXT NOT NULL, bundle TEXT, tool TEXT, side_effect TEXT, decision TEXT,
  input TEXT, output TEXT, error TEXT, state_before TEXT, state_after TEXT,
  data_ref TEXT, idempotency_key TEXT, duration_ms INTEGER);
CREATE INDEX IF NOT EXISTS audit_case ON audit_log(case_id, seq);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT,'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log BEGIN SELECT RAISE(ABORT,'audit_log is append-only'); END;
"""


class CaseError(Exception):
    """Base for store errors. `kind` is a short code the tool layer maps to a ToolError."""
    kind = "error"

    def __init__(self, message: str, **extra: Any):
        super().__init__(message)
        self.message, self.extra = message, extra


class NotFound(CaseError):
    kind = "not_found"


class IllegalTransition(CaseError):
    kind = "illegal_transition"


class VersionConflict(CaseError):
    kind = "version_conflict"


class Invalid(CaseError):
    kind = "invalid"


# ---------------------------------------------------------------- connection / helpers

def connect(path: str = ":memory:") -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    if path != ":memory:":
        con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    try:   # ponytail: the one column added after release; a migration list if more follow
        con.execute("ALTER TABLE open_question ADD COLUMN options TEXT")
    except sqlite3.OperationalError:
        pass   # already there
    con.commit()
    return con


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _j(v: Any) -> str | None:
    return None if v is None else json.dumps(v, default=str, ensure_ascii=False)


def _l(s: str | None) -> Any:
    return None if s is None else json.loads(s)


def _case_row(con: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    row = con.execute('SELECT * FROM "case" WHERE case_id=?', (case_id,)).fetchone()
    if row is None:
        raise NotFound(f"no case {case_id}")
    return row


def case_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("trigger_snapshot", "original_terms", "current_offer", "pending_action"):
        if d.get(k) is not None:
            try:
                d[k] = json.loads(d[k])
            except (TypeError, ValueError):
                pass
    return d


def get_case(con: sqlite3.Connection, case_id: str) -> dict:
    return case_dict(_case_row(con, case_id))


# ---------------------------------------------------------------- audit

def audit_write(con: sqlite3.Connection, *, actor: str, case_id: str | None = None, tool: str | None = None,
                decision: str | None = None, now: datetime | None = None, commit: bool = True, **fields: Any) -> int:
    """Append one audit record. Called by the ToolManager around every call and by store transitions."""
    cols = {"run_id", "bundle", "side_effect", "input", "output", "error", "state_before", "state_after",
            "data_ref", "idempotency_key", "duration_ms"}
    vals = {}
    for k, v in fields.items():
        if k not in cols:
            raise Invalid(f"unknown audit field {k}")
        vals[k] = _j(v) if isinstance(v, (dict, list)) else v
    names = ["ts", "case_id", "actor", "tool", "decision", *vals]
    cur = con.execute(f"INSERT INTO audit_log({','.join(names)}) VALUES ({','.join('?' * len(names))})",
                      (_ts(_now(now)), case_id, actor, tool, decision, *vals.values()))
    if commit:
        con.commit()
    return cur.lastrowid


def audit_read(con: sqlite3.Connection, case_id: str, last_n: int = 20, tool: str | None = None) -> list[dict]:
    q = "SELECT * FROM audit_log WHERE case_id=?"
    args: list[Any] = [case_id]
    if tool:
        q += " AND tool=?"
        args.append(tool)
    rows = con.execute(q + " ORDER BY seq DESC LIMIT ?", (*args, last_n)).fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        for k in ("input", "output", "data_ref"):
            d[k] = _l(d[k]) if d[k] else None
        out.append(d)
    return out


# ---------------------------------------------------------------- open

def _next_case_id(con: sqlite3.Connection, now: datetime) -> str:
    n = con.execute('SELECT COUNT(*) FROM "case"').fetchone()[0] + 1
    while True:
        cid = f"C-{now.year}-{n:06d}"
        if con.execute('SELECT 1 FROM "case" WHERE case_id=?', (cid,)).fetchone() is None:
            return cid
        n += 1


def case_open(con: sqlite3.Connection, *, trigger_type: str, supplier_id: str, bundle: str,
              order_number: str | None = None, line_number: str | None = None, part_id: str | None = None,
              snapshot: dict | None = None, original_terms: dict | None = None, need_date: str | None = None,
              parent_case_id: str | None = None, now: datetime | None = None, actor: str = "system") -> dict:
    """System only. Idempotent: an open case for the same (order, line, trigger) is returned unchanged."""
    now = _now(now)
    if order_number is not None:
        row = con.execute('SELECT * FROM "case" WHERE order_number=? AND line_number IS ? AND trigger_type=? '
                          "AND state<>'closed'", (order_number, line_number, trigger_type)).fetchone()
        if row:
            return case_dict(row)
    cid = _next_case_id(con, now)
    t = _ts(now)
    with con:
        con.execute('INSERT INTO "case"(case_id,parent_case_id,trigger_type,order_number,line_number,part_id,'
                    "trigger_snapshot,state,supplier_id,bundle,need_date,original_terms,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,'opened',?,?,?,?,?,?)",
                    (cid, parent_case_id, trigger_type, order_number, line_number, part_id, _j(snapshot or {}),
                     supplier_id, bundle, need_date, _j(original_terms or {}), t, t))
        audit_write(con, actor=actor, case_id=cid, tool="case_open", decision="allowed", now=now, commit=False,
                    state_before=None, state_after="opened", bundle=bundle,
                    input={"trigger_type": trigger_type, "order_number": order_number, "line_number": line_number})
    return get_case(con, cid)


# ---------------------------------------------------------------- state machine

OPEN_STATES = ("opened", "awaiting_reply", "reply_received", "sourcing", "awaiting_human")
HUMAN_CLOSE = ("alternative_supplier_committed", "resolved_by_human", "abandoned")

# (from, to) -> actors allowed. "scheduler" counts as system where listed.
_T: dict[tuple[str, str], set[str]] = {
    ("opened", "awaiting_reply"): {"agent", "system"},
    ("opened", "sourcing"): {"agent"},
    ("awaiting_reply", "awaiting_reply"): {"agent"},
    ("awaiting_reply", "reply_received"): {"system"},
    ("sourcing", "reply_received"): {"system"},
    ("reply_received", "awaiting_reply"): {"agent"},
    ("reply_received", "sourcing"): {"agent"},
    ("reply_received", "closed"): {"agent", "system", "human"},
    ("sourcing", "sourcing"): {"agent"},
    ("awaiting_human", "awaiting_reply"): {"human", "system"},
    ("awaiting_human", "reply_received"): {"human"},
    ("awaiting_human", "sourcing"): {"human"},
    ("awaiting_human", "opened"): {"human"},
    ("awaiting_human", "closed"): {"human"},
}
for _s in ("opened", "awaiting_reply", "reply_received", "sourcing"):
    _T[(_s, "awaiting_human")] = {"agent", "system"}
for _s in OPEN_STATES:
    _T.setdefault((_s, "closed"), set()).add("system")   # superseded only (checked below)

_APPROVAL_FROM = ("opened", "reply_received", "sourcing")


def _actor_kind(actor: str) -> str:
    k = actor.split(":")[0]
    return "system" if k in ("scheduler", "mail_poller", "tool_manager", "system") else k


def legal_targets(state: str, actor: str = "agent") -> list[str]:
    kind = _actor_kind(actor)
    return sorted(t for (f, t), who in _T.items() if f == state and kind in who)


QUESTION_CAP = 3   # questions to people per case; a Supplier chase has its own cap and does not count


def questions_asked(con: sqlite3.Connection, case_id: str) -> int:
    """How often the case has asked people: every pause for a person (a decision, a draft to approve, a question,
    a stalled agent), not a person's own takeover and not the hand-over after the cap."""
    return con.execute("SELECT COUNT(*) FROM audit_log WHERE case_id=? AND decision='transition' AND "
                       "state_after='awaiting_human' AND COALESCE(tool,'') NOT IN ('takeover','question_cap')",
                       (case_id,)).fetchone()[0]


def transition(con: sqlite3.Connection, case_id: str, to_state: str, *, actor: str, note: str = "",
               outcome: str | None = None, expected_version: int | None = None,
               human_reason: str | None = None, pending_action: Any = None,
               current_offer: dict | None = None, now: datetime | None = None,
               commit: bool = True, tool: str = "case_update", bundle: str | None = None,
               extra_audit: dict | None = None) -> dict:
    """Apply one legal transition. Writes the audit record in the same transaction."""
    now = _now(now)
    row = _case_row(con, case_id)
    cur, kind = row["state"], _actor_kind(actor)
    if to_state not in STATES:
        raise Invalid(f"unknown state {to_state}")
    if expected_version is not None and expected_version != row["version"]:
        raise VersionConflict(f"case version is {row['version']}, you sent {expected_version}",
                              version=row["version"])

    def illegal(why: str = "") -> IllegalTransition:
        return IllegalTransition(why or f"{cur} -> {to_state} is not allowed for {kind}",
                                 allowed=legal_targets(cur, actor), state=cur)

    who = _T.get((cur, to_state))
    if who is None or kind not in who:
        raise illegal()
    updates: dict[str, Any] = {}
    if to_state == "closed":
        if outcome not in OUTCOMES:
            raise Invalid("closing needs an outcome", outcomes=list(OUTCOMES))
        if not note:
            raise Invalid("closing needs a note")
        if outcome == "alternative_supplier_committed" or outcome in HUMAN_CLOSE:
            if kind != "human" or cur != "awaiting_human":
                raise illegal(f"outcome {outcome} needs a human decision (state awaiting_human, actor human)")
        elif outcome == "superseded":
            if kind != "system":
                raise illegal("superseded is set by the system only")
        elif cur == "awaiting_human":
            raise illegal("from awaiting_human only a human can close with resolved_by_human or abandoned")
        elif outcome == "confirmed_as_agreed":
            if kind == "human" or kind == "agent" or kind == "system":
                ok, why = _confirm_guard(con, row)
                if not ok:
                    raise illegal(f"cannot close as confirmed_as_agreed: {why}")
        elif outcome == "conditions_accepted":
            cl = _last_inbound_class(con, case_id) or {}
            ex = (cl.get("extracted") or {})
            if kind == "agent" and (ex.get("price_changed") or ex.get("quantity_changed")
                                    or cl.get("category") != "changed_conditions"):
                raise illegal("conditions_accepted by an agent is only allowed for non-financial changes "
                              "(date). Price or quantity changes need a human: escalate_to_human.")
        if cur in ("opened", "awaiting_reply", "sourcing") and outcome != "superseded" and kind != "human":
            raise illegal()
        updates.update(outcome=outcome, outcome_note=note, closed_at=_ts(now), human_reason=None,
                       return_state=None, pending_action=None)
    else:
        if outcome:
            raise Invalid("outcome only when closing")
    if to_state == "awaiting_human":
        if human_reason not in HUMAN_REASONS:
            raise Invalid("awaiting_human needs reason approval|question|escalation")
        if human_reason == "approval" and cur not in _APPROVAL_FROM:
            raise illegal("approval pauses start from opened, reply_received or sourcing")
        if tool != "takeover" and questions_asked(con, case_id) >= QUESTION_CAP:
            # A 4th question is not asked: the case goes to its owner with what is known and what is still open
            # (app/colleagues.pending writes that summary). Nothing is emailed; the audit row says question_cap.
            pending_action = {**(pending_action if isinstance(pending_action, dict) else {}),
                              "handover": note or "the agent needs a person"}
            tool = "question_cap"
        updates.update(human_reason=human_reason, return_state=cur, pending_action=_j(pending_action))
    elif cur == "awaiting_human" and to_state != "closed":
        if to_state == "awaiting_reply" and row["human_reason"] != "approval" and kind == "system":
            raise illegal("only an approved draft sends from awaiting_human")
        updates.update(human_reason=None, return_state=None, pending_action=None)
    if cur == "awaiting_reply" and to_state == "awaiting_reply":
        updates["followup_attempts"] = row["followup_attempts"] + 1
    if to_state == "reply_received":
        updates["wake_reason"] = "reply_received"
    if current_offer is not None:
        updates["current_offer"] = _j(current_offer)
    updates.update(state=to_state, updated_at=_ts(now), version=row["version"] + 1)
    sets = ", ".join(f"{k}=?" for k in updates)
    cur_cx = con.execute(f'UPDATE "case" SET {sets} WHERE case_id=? AND version=?',
                         (*updates.values(), case_id, row["version"]))
    if cur_cx.rowcount != 1:
        con.rollback()
        raise VersionConflict("concurrent update", version=_case_row(con, case_id)["version"])
    if to_state in ("closed", "reply_received"):
        con.execute("UPDATE followup SET status='cancelled' WHERE case_id=? AND status IN ('pending','claimed')",
                    (case_id,))
        con.execute('UPDATE "case" SET next_check_at=NULL WHERE case_id=?', (case_id,))
    audit_write(con, actor=actor, case_id=case_id, tool=tool, decision="transition", now=now, commit=False,
                state_before=cur, state_after=to_state, bundle=bundle,
                input={"to_state": to_state, "outcome": outcome, "note": note, "human_reason": human_reason,
                       **(extra_audit or {})})
    if commit:
        con.commit()
    return get_case(con, case_id)


def update_case_fields(con: sqlite3.Connection, case_id: str, *, now: datetime | None = None, **fields: Any) -> None:
    """Non-state writes (supplier_id, bundle, current_offer, ...). Bumps version."""
    allowed = {"supplier_id", "bundle", "current_offer", "need_date", "wake_reason"}
    bad = set(fields) - allowed
    if bad:
        raise Invalid(f"cannot set {sorted(bad)}")
    vals = {k: (_j(v) if isinstance(v, (dict, list)) else v) for k, v in fields.items()}
    sets = ", ".join(f"{k}=?" for k in vals)
    con.execute(f'UPDATE "case" SET {sets}, updated_at=?, version=version+1 WHERE case_id=?',
                (*vals.values(), _ts(_now(now)), case_id))
    con.commit()


# ---------------------------------------------------------------- messages

def add_message(con: sqlite3.Connection, *, case_id: str, direction: str, supplier_id: str, status: str,
                subject: str = "", body: str = "", message_id: str | None = None, channel_msg_id: str | None = None,
                in_reply_to: str | None = None, thread_id: str | None = None, template: str | None = None,
                idempotency_key: str | None = None, attachments: list | None = None, classification: dict | None = None,
                now: datetime | None = None, commit: bool = False) -> str:
    n = con.execute("SELECT COUNT(*) FROM message").fetchone()[0] + 1
    mid = message_id or f"M-{n:06d}"
    con.execute("INSERT INTO message(message_id,case_id,direction,supplier_id,channel_msg_id,in_reply_to,thread_id,"
                "template,idempotency_key,at,subject,body_text,attachments,status,classification) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, case_id, direction, supplier_id, channel_msg_id, in_reply_to, thread_id, template,
                 idempotency_key, _ts(_now(now)), subject, body, _j(attachments or []), status, _j(classification)))
    if commit:
        con.commit()
    return mid


def get_messages(con: sqlite3.Connection, case_id: str, last_n: int = 10) -> list[dict]:
    rows = con.execute("SELECT * FROM message WHERE case_id=? ORDER BY at DESC, rowid DESC LIMIT ?",
                       (case_id, last_n)).fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        d["classification"] = _l(d["classification"])
        d["attachments"] = _l(d["attachments"]) or []
        out.append(d)
    return out


def _last_inbound_class(con: sqlite3.Connection, case_id: str) -> dict | None:
    r = con.execute("SELECT classification FROM message WHERE case_id=? AND direction='in' "
                    "AND classification IS NOT NULL ORDER BY at DESC, rowid DESC LIMIT 1", (case_id,)).fetchone()
    return _l(r[0]) if r else None


def case_append_inbound(con: sqlite3.Connection, *, case_id: str, supplier_id: str, channel_msg_id: str,
                        subject: str, body: str, classification: dict | None, in_reply_to: str | None = None,
                        thread_id: str | None = None, now: datetime | None = None, actor: str = "mail_poller") -> dict:
    """System only (mail poller). Stores the inbound mail once per case (dedupe on channel_msg_id), cancels
    pending follow-ups and moves awaiting_reply|sourcing -> reply_received. auto_reply keeps awaiting_reply."""
    now = _now(now)
    dup = con.execute("SELECT message_id FROM message WHERE case_id=? AND channel_msg_id=?",
                      (case_id, channel_msg_id)).fetchone()
    if dup:
        return {"message_id": dup[0], "duplicate": True, "state": get_case(con, case_id)["state"]}
    case = get_case(con, case_id)
    cat = (classification or {}).get("category")
    with con:
        mid = add_message(con, case_id=case_id, direction="in", supplier_id=supplier_id, status="received",
                          subject=subject, body=body, channel_msg_id=channel_msg_id, in_reply_to=in_reply_to,
                          thread_id=thread_id or f"CASE-{case_id}", classification=classification, now=now)
        if cat != "auto_reply":  # an out-of-office is no answer: the follow-up still has to fire
            con.execute("UPDATE followup SET status='cancelled' WHERE case_id=? AND status IN ('pending','claimed')",
                        (case_id,))
    if case["state"] in ("awaiting_reply", "sourcing") and cat != "auto_reply":
        case = transition(con, case_id, "reply_received", actor=actor, now=now, tool="case_append_inbound",
                          note=f"inbound {channel_msg_id}")
    elif case["state"] == "awaiting_human":
        audit_write(con, actor=actor, case_id=case_id, tool="case_append_inbound", decision="stored_while_paused",
                    now=now, state_before="awaiting_human", state_after="awaiting_human")
    return {"message_id": mid, "duplicate": False, "state": case["state"]}


# ---------------------------------------------------------------- questions / candidates

def add_question(con: sqlite3.Connection, case_id: str, text: str, now: datetime | None = None,
                 options: list[str] | None = None) -> dict:
    n = con.execute("SELECT COUNT(*) FROM open_question WHERE case_id=?", (case_id,)).fetchone()[0] + 1
    qid = f"{case_id}-Q{n}"
    con.execute("INSERT INTO open_question(qid,case_id,text,asked_at,options) VALUES (?,?,?,?,?)",
                (qid, case_id, text, _ts(_now(now)), _j(options) if options else None))
    con.commit()
    return dict(con.execute("SELECT * FROM open_question WHERE qid=?", (qid,)).fetchone())


def answer_question(con: sqlite3.Connection, case_id: str, qid: str, answer: str, now: datetime | None = None) -> dict:
    cur = con.execute("UPDATE open_question SET status='answered', answer=?, answered_at=? WHERE qid=? AND case_id=?",
                      (answer, _ts(_now(now)), qid, case_id))
    if cur.rowcount != 1:
        raise NotFound(f"no question {qid} in this case")
    con.commit()
    return dict(con.execute("SELECT * FROM open_question WHERE qid=?", (qid,)).fetchone())


def list_questions(con: sqlite3.Connection, case_id: str) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM open_question WHERE case_id=? ORDER BY asked_at, qid", (case_id,))]


CANDIDATE_STATUS = ("proposed", "rfq_sent", "offered", "declined", "no_reply")


def attach_candidates(con: sqlite3.Connection, case_id: str, candidates: list[dict],
                      known_supplier: Callable[[str], bool], now: datetime | None = None) -> list[dict]:
    for c in candidates:
        if not known_supplier(c["supplier_id"]):
            raise Invalid(f"unknown supplier {c['supplier_id']}", supplier_id=c["supplier_id"])
    t = _ts(_now(now))
    with con:
        for c in candidates:
            con.execute("INSERT INTO case_candidate(case_id,supplier_id,status,evidence,updated_at) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(case_id,supplier_id) DO UPDATE SET evidence=excluded.evidence, updated_at=excluded.updated_at",
                        (case_id, c["supplier_id"], "proposed", c.get("evidence", ""), t))
    return list_candidates(con, case_id)


def set_candidate(con: sqlite3.Connection, case_id: str, supplier_id: str, status: str, offer: dict | None = None,
                  now: datetime | None = None, commit: bool = True) -> dict:
    if status not in CANDIDATE_STATUS:
        raise Invalid(f"status must be one of {CANDIDATE_STATUS}")
    cur = con.execute("UPDATE case_candidate SET status=?, offer=COALESCE(?,offer), updated_at=? "
                      "WHERE case_id=? AND supplier_id=?", (status, _j(offer), _ts(_now(now)), case_id, supplier_id))
    if cur.rowcount != 1:
        raise NotFound(f"{supplier_id} is not a candidate of this case")
    if commit:
        con.commit()
    return next(c for c in list_candidates(con, case_id) if c["supplier_id"] == supplier_id)


def list_candidates(con: sqlite3.Connection, case_id: str) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM case_candidate WHERE case_id=? ORDER BY supplier_id", (case_id,)):
        d = dict(r)
        d["offer"] = _l(d["offer"])
        out.append(d)
    return out


# ---------------------------------------------------------------- follow-ups and scheduler

DEFAULT_FOLLOWUP = {"max_attempts": 2, "claim_timeout_min": 10}


def _fu_cfg(config: dict | None) -> dict:
    return {**DEFAULT_FOLLOWUP, **((config or {}).get("followup") or {})}


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:   # no tzdata on this machine: fall back to UTC
        return timezone.utc


_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def next_working_slot(dt: datetime, config: dict | None, supplier_id: str | None = None) -> datetime:
    """Move dt into business hours (config only, no holidays). No config -> unchanged."""
    bh = ((config or {}).get("business_hours") or {})
    spec = dict(bh.get("default") or {})
    if supplier_id and (bh.get("per_supplier") or {}).get(supplier_id):
        spec.update(bh["per_supplier"][supplier_id])
    if not spec:
        return dt
    tz = _tz(spec.get("tz", "UTC"))
    days = spec.get("days") or _DAYS[:5]
    fh, fm = map(int, spec.get("from", "08:00").split(":"))
    th, tm = map(int, spec.get("to", "17:00").split(":"))
    local = dt.astimezone(tz)
    for _ in range(15):
        start = local.replace(hour=fh, minute=fm, second=0, microsecond=0)
        end = local.replace(hour=th, minute=tm, second=0, microsecond=0)
        if _DAYS[local.weekday()] in days:
            if local < start:
                return start.astimezone(timezone.utc)
            if local <= end:
                return local.astimezone(timezone.utc)
        local = (local + timedelta(days=1)).replace(hour=fh, minute=fm, second=0, microsecond=0)
        if _DAYS[local.weekday()] in days:
            return local.astimezone(timezone.utc)
    return dt


def schedule(con: sqlite3.Connection, case_id: str, after_hours: int, reason: str, anchor_message_id: str,
             config: dict | None = None, now: datetime | None = None, actor: str = "agent") -> dict:
    now = _now(now)
    case = get_case(con, case_id)
    if case["state"] != "awaiting_reply":
        raise IllegalTransition("a follow-up needs the case in awaiting_reply (send the mail first)",
                                allowed=legal_targets(case["state"], actor), state=case["state"])
    if not 1 <= after_hours <= 168:
        raise Invalid("after_hours must be 1..168")
    if con.execute("SELECT 1 FROM message WHERE message_id=? AND case_id=? AND direction='out'",
                   (anchor_message_id, case_id)).fetchone() is None:
        raise NotFound(f"anchor {anchor_message_id} is not an outbound message of this case")
    mx = _fu_cfg(config)["max_attempts"]
    attempt = case["followup_attempts"] + 1
    if attempt > mx:
        raise Invalid(f"no follow-ups left (max {mx}); escalate_to_human", attempts_left=0)
    due = next_working_slot(now + timedelta(hours=after_hours), config, case["supplier_id"])
    fid = f"F-{case_id}-{attempt}-{int(now.timestamp())}"
    with con:
        con.execute("UPDATE followup SET status='cancelled' WHERE case_id=? AND status='pending'", (case_id,))
        con.execute("INSERT INTO followup(followup_id,case_id,due_at,reason,attempt,anchor_message_id) VALUES (?,?,?,?,?,?)",
                    (fid, case_id, _ts(due), reason, attempt, anchor_message_id))
        con.execute('UPDATE "case" SET next_check_at=?, updated_at=? WHERE case_id=?', (_ts(due), _ts(now), case_id))
        audit_write(con, actor=actor, case_id=case_id, tool="schedule_followup", decision="allowed", now=now,
                    commit=False, output={"followup_id": fid, "due_at": _ts(due), "attempt": attempt})
    return {"followup_id": fid, "due_at": _ts(due), "attempt": attempt, "attempts_left": mx - attempt}


def cancel(con: sqlite3.Connection, case_id: str, followup_id: str, reason: str, now: datetime | None = None,
           actor: str = "agent") -> bool:
    cur = con.execute("UPDATE followup SET status='cancelled' WHERE followup_id=? AND case_id=? "
                      "AND status IN ('pending','claimed')", (followup_id, case_id))
    if cur.rowcount:
        con.execute('UPDATE "case" SET next_check_at=NULL WHERE case_id=?', (case_id,))
        audit_write(con, actor=actor, case_id=case_id, tool="cancel_followup", decision="allowed", now=now,
                    commit=False, input={"followup_id": followup_id, "reason": reason})
    con.commit()
    return bool(cur.rowcount)


def list_followups(con: sqlite3.Connection, case_id: str, statuses: tuple = ("pending", "claimed")) -> list[dict]:
    q = ",".join("?" * len(statuses))
    return [dict(r) for r in con.execute(f"SELECT * FROM followup WHERE case_id=? AND status IN ({q}) ORDER BY due_at",
                                         (case_id, *statuses))]


# per-(supplier, thread) run lock

def acquire_run_lock(con: sqlite3.Connection, supplier_id: str, thread_id: str, owner: str,
                     now: datetime | None = None, ttl_min: int = 10) -> bool:
    now = _now(now)
    key = f"{supplier_id}|{thread_id}"
    with con:
        row = con.execute("SELECT owner, acquired_at FROM run_lock WHERE lock_key=?", (key,)).fetchone()
        if row and (now - _parse_ts(row["acquired_at"])) < timedelta(minutes=ttl_min) and row["owner"] != owner:
            return False
        con.execute("INSERT INTO run_lock(lock_key,owner,acquired_at) VALUES (?,?,?) "
                    "ON CONFLICT(lock_key) DO UPDATE SET owner=excluded.owner, acquired_at=excluded.acquired_at",
                    (key, owner, _ts(now)))
    return True


def release_run_lock(con: sqlite3.Connection, supplier_id: str, thread_id: str, owner: str) -> None:
    con.execute("DELETE FROM run_lock WHERE lock_key=? AND owner=?", (f"{supplier_id}|{thread_id}", owner))
    con.commit()


def followup_tick(con: sqlite3.Connection, *, worker: str, config: dict | None = None, now: datetime | None = None,
                  wake: Callable[..., Any] | None = None, limit: int = 20) -> list[dict]:
    """Scheduler pass. Atomically claims due follow-ups, rechecks, then wakes the agent
    (wake(case_id=, bundle=, wake_reason=, attempt=)) or escalates when attempts are exhausted."""
    now = _now(now)
    cfg = _fu_cfg(config)
    results: list[dict] = []
    # crash recovery: release stale claims
    stale = _ts(now - timedelta(minutes=cfg["claim_timeout_min"]))
    con.execute("UPDATE followup SET status='pending', claimed_by=NULL, claimed_at=NULL "
                "WHERE status='claimed' AND claimed_at<?", (stale,))
    # run-out pressure: pull forward pending follow-ups of cases whose need date has arrived
    con.execute("UPDATE followup SET due_at=? WHERE status='pending' AND due_at>? AND case_id IN "
                '(SELECT case_id FROM "case" WHERE need_date IS NOT NULL AND need_date<=?)',
                (_ts(now), _ts(now), now.date().isoformat()))
    con.commit()
    with con:
        con.execute("UPDATE followup SET status='claimed', claimed_by=?, claimed_at=? WHERE followup_id IN "
                    "(SELECT followup_id FROM followup WHERE status='pending' AND due_at<=? ORDER BY due_at LIMIT ?)",
                    (worker, _ts(now), _ts(now), limit))
    for f in con.execute("SELECT * FROM followup WHERE status='claimed' AND claimed_by=?", (worker,)).fetchall():
        case = get_case(con, f["case_id"])
        late = con.execute("SELECT 1 FROM message WHERE case_id=? AND direction='in' AND at>=(SELECT at FROM message "
                           "WHERE message_id=?) AND coalesce(json_extract(classification, '$.category'), '') <> 'auto_reply'",
                           (f["case_id"], f["anchor_message_id"])).fetchone()
        if case["state"] != "awaiting_reply" or late:
            con.execute("UPDATE followup SET status='cancelled' WHERE followup_id=?", (f["followup_id"],))
            con.commit()
            results.append({"followup_id": f["followup_id"], "action": "cancelled"})
            continue
        if not acquire_run_lock(con, case["supplier_id"], f"CASE-{case['case_id']}", worker, now):
            con.execute("UPDATE followup SET status='pending', claimed_by=NULL WHERE followup_id=?", (f["followup_id"],))
            con.commit()
            results.append({"followup_id": f["followup_id"], "action": "locked"})
            continue
        try:
            run_out = bool(case["need_date"] and case["need_date"] <= now.date().isoformat())
            if f["attempt"] < cfg["max_attempts"] and not run_out:
                update_case_fields(con, case["case_id"], wake_reason="followup_due", now=now)
                if wake:
                    wake(case_id=case["case_id"], bundle=case["bundle"], wake_reason="followup_due",
                         attempt=f["attempt"])
                action = "woken"
            else:
                action = "escalated"
                transition(con, case["case_id"], "awaiting_human", actor="scheduler", human_reason="escalation",
                           note="no_reply" if not run_out else "no_reply, run-out day reached", now=now,
                           tool="followup_tick", pending_action={"escalation": "no_reply", "attempt": f["attempt"]})
            con.execute("UPDATE followup SET status='fired', fired_at=? WHERE followup_id=?",
                        (_ts(now), f["followup_id"]))
            con.commit()
        finally:
            release_run_lock(con, case["supplier_id"], f"CASE-{case['case_id']}", worker)
        results.append({"followup_id": f["followup_id"], "case_id": case["case_id"], "action": action})
    return results


# ---------------------------------------------------------------- reply classification

class Evidence(BaseModel):
    field: str
    quote: str


class Extracted(BaseModel):
    confirmed_date: str | None = None
    confirmed_quantity: float | None = None
    unit_price: float | None = None
    currency: str | None = None
    price_changed: bool = False
    quantity_changed: bool = False
    date_changed: bool = False
    partial_deliveries: list[dict] = Field(default_factory=list)
    reason: str | None = None
    can_deliver_again_from: str | None = None
    alternative_offered: str | None = None
    questions_for_us: list[str] = Field(default_factory=list)
    auto_reply_return_date: str | None = None


class ReplyClassification(BaseModel):
    category: str
    confidence: float = 1.0
    language: str | None = None
    applies_to: list[dict] = Field(default_factory=list)
    extracted: Extracted = Field(default_factory=Extracted)
    evidence: list[Evidence] = Field(default_factory=list)
    needs_human: bool = False
    info: list[str] = Field(default_factory=list)


_EVIDENCED = ("confirmed_date", "confirmed_quantity", "unit_price")


def _dec(v: Any) -> Decimal | None:
    try:
        return None if v is None else Decimal(str(v))
    except InvalidOperation:
        return None


def _norm(s: str) -> str:
    return " ".join(s.split()).lower()


def verify_confirms(original_terms: dict, extracted: dict, date_tolerance_days: int = 0) -> dict:
    """Deterministic check. Price and quantity exact; only the date has a tolerance.
    Returns {ok, flags, date_delta_days, within_tolerance_note, missing, info}."""
    flags = {f: False for f in FLAGS}
    missing: list[str] = []
    info: list[str] = []
    delta = None
    op, oq, od = _dec(original_terms.get("unit_price")), _dec(original_terms.get("quantity")), original_terms.get("requested_date")
    p, q, d = _dec(extracted.get("unit_price")), _dec(extracted.get("confirmed_quantity")), extracted.get("confirmed_date")
    if op is not None:
        if p is None:
            missing.append("unit_price")
        elif p > op:
            flags["price_changed"] = True          # increases only
        elif p < op:
            info.append("price_decreased")         # logged, no flag, but not an exact confirmation
    if oq is not None:
        if q is None:
            missing.append("confirmed_quantity")
        elif q != oq:
            flags["quantity_changed"] = True
    if od:
        if not d:
            missing.append("confirmed_date")
        else:
            try:
                delta = (date.fromisoformat(str(d)[:10]) - date.fromisoformat(str(od)[:10])).days
                if abs(delta) > date_tolerance_days:
                    flags["date_changed"] = True
            except ValueError:
                missing.append("confirmed_date")
    exact = not any(flags.values()) and not missing and not info and (op is None or p == op) and (oq is None or q == oq)
    note = f"date {delta:+d} day(s)" if exact and delta else None
    return {"ok": exact, "flags": flags, "date_delta_days": delta, "within_tolerance_note": note,
            "missing": missing, "info": info}


def finalize_classification(raw: dict, body: str, original_terms: dict, config: dict | None = None) -> dict:
    """Post-process the LLM output: drop fields without a verbatim quote, code-verify `confirms`,
    apply the confidence rule. The agent can not overwrite the result."""
    cfg = config or {}
    tol = int(((cfg.get("confirm_tolerance") or {}).get("date_days", 0)))
    min_conf = float(((cfg.get("classification") or {}).get("min_confidence", 0.7)))
    res = ReplyClassification.model_validate(raw)
    ex = res.extracted.model_dump()
    nb = _norm(body)
    quoted = {e.field for e in res.evidence if e.quote and _norm(e.quote) in nb}
    for f in _EVIDENCED:
        if ex.get(f) is not None and f not in quoted:
            ex[f] = None
            res.info.append(f"dropped_unverified:{f}")
    res.evidence = [e for e in res.evidence if e.field in quoted]
    if res.category not in CATEGORIES:
        res.category, res.needs_human = "unclear", True
    if res.category == "confirms":
        chk = verify_confirms(original_terms, ex, tol)
        res.info += chk["info"]
        if chk["ok"]:
            if chk["within_tolerance_note"]:
                res.info.append("closed_within_tolerance:" + chk["within_tolerance_note"])
        elif chk["missing"] and not any(chk["flags"].values()):
            res.category, res.needs_human = "question_or_partial", True
            res.info.append("confirm_unverifiable:" + ",".join(chk["missing"]))
        else:
            res.category = "changed_conditions"
            ex.update(chk["flags"])
            if chk["flags"]["price_changed"] or chk["flags"]["quantity_changed"] or chk["info"]:
                res.needs_human = True
    elif res.category == "changed_conditions":
        chk = verify_confirms(original_terms, ex, tol)
        # code decides flags where the data allows; keep model flags otherwise
        for f in FLAGS:
            ex[f] = bool(chk["flags"][f]) if not chk["missing"] else bool(ex.get(f) or chk["flags"][f])
        res.info += chk["info"]
    if res.confidence < min_conf or res.category == "unclear":
        res.needs_human = True
    res.extracted = Extracted(**ex)
    return res.model_dump()


def _confirm_guard(con: sqlite3.Connection, case_row: sqlite3.Row) -> tuple[bool, str]:
    cl = _last_inbound_class(con, case_row["case_id"])
    if not cl or cl.get("category") != "confirms":
        return False, "the stored classification of the last inbound mail is not 'confirms'"
    chk = verify_confirms(_l(case_row["original_terms"]) or {}, cl.get("extracted") or {}, _tol_from_class(cl))
    if not chk["ok"]:
        return False, "price and quantity must match exactly and the date must be within tolerance"
    return True, ""


def _tol_from_class(cl: dict) -> int:
    for i in cl.get("info") or []:
        if str(i).startswith("closed_within_tolerance"):
            return 10 ** 6   # already accepted at classification time under the configured tolerance
    return 0
