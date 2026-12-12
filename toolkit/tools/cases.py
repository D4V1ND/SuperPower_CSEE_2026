"""Case memory tools (doc 04 section 5). The case id is bound by the connection (ctx.case_id)."""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field

from toolkit import casestore as cs
from toolkit.core import ErrorCode, ToolContext, ToolError, tool

AGENT = "agent"


def _actor(ctx: ToolContext) -> str:
    return f"agent:{ctx.agent_id}" if ctx.agent_id else "agent"


def _map(e: cs.CaseError) -> ToolError:
    if isinstance(e, cs.NotFound):
        return ToolError(ErrorCode.NOT_FOUND, e.message, hint="Check the id; do not guess.")
    if isinstance(e, cs.IllegalTransition):
        return ToolError(ErrorCode.NOT_ALLOWED, e.message,
                         hint=f"Allowed next states from {e.extra.get('state')}: {e.extra.get('allowed')}. "
                              "Anything financial or a supplier switch: escalate_to_human.")
    if isinstance(e, cs.VersionConflict):
        return ToolError(ErrorCode.INVALID_INPUT, e.message, hint="Call case_get again and use the new version.")
    return ToolError(ErrorCode.INVALID_INPUT, e.message, hint=str(e.extra) if e.extra else "")


def _guard(fn):
    def run(*a, **k):
        try:
            return fn(*a, **k)
        except cs.CaseError as e:
            raise _map(e) from e
    return run


def _db(ctx: ToolContext):
    if ctx.case_db is None:
        raise ToolError(ErrorCode.INTERNAL, "no case database in context")
    return ctx.case_db


def _known_supplier(ctx: ToolContext):
    def check(sid: str) -> bool:
        if ctx.claims_db is None:
            return False
        cur = ctx.claims_db.cursor()
        return cur.execute("SELECT 1 FROM supplier WHERE supplier_id=?", (sid,)).fetchone() is not None
    return check


class Offer(BaseModel):
    quantity: float | None = None
    unit_price: float | None = None
    currency: str | None = None
    date: str | None = Field(None, description="Offered delivery date, YYYY-MM-DD")
    supplier_id: str | None = None
    source_message_id: str | None = None


class CaseView(BaseModel):
    case_id: str
    trigger_type: str
    trigger_ref: dict
    state: str
    human_reason: str | None = None
    return_state: str | None = None
    pending_action: Any = None
    outcome: str | None = None
    supplier_id: str
    bundle: str
    need_date: str | None = None
    original_terms: dict
    current_offer: dict | None = None
    open_questions: list[dict]
    candidates: list[dict]
    followup_attempts: int
    next_check_at: str | None = None
    due_followups: list[dict]
    wake_reason: str | None = None
    version: int
    thread: list[dict] = []


class CaseState(BaseModel):
    state: str
    version: int


@tool(layer="memory", side_effect="read")
def case_get(ctx: ToolContext,
             include_thread: Annotated[bool, Field(description="Also return the emails of this case")] = False,
             last_n_messages: Annotated[int, Field(description="How many latest emails", ge=1, le=50)] = 10
             ) -> CaseView:
    """Read THIS case (current state, live): state, supplier, need date, original terms, current offer,
    open questions, candidates, follow-up status. Call first when you wake up.
    Use include_thread to read the emails. Read only."""
    @_guard
    def run():
        con = _db(ctx)
        c = cs.get_case(con, ctx.case_id)
        return CaseView(
            case_id=c["case_id"], trigger_type=c["trigger_type"],
            trigger_ref={"order_number": c["order_number"], "line_number": c["line_number"], "part_id": c["part_id"]},
            state=c["state"], human_reason=c["human_reason"], return_state=c["return_state"],
            pending_action=c["pending_action"], outcome=c["outcome"], supplier_id=c["supplier_id"],
            bundle=c["bundle"], need_date=c["need_date"], original_terms=c["original_terms"] or {},
            current_offer=c["current_offer"], open_questions=cs.list_questions(con, ctx.case_id),
            candidates=cs.list_candidates(con, ctx.case_id), followup_attempts=c["followup_attempts"],
            next_check_at=c["next_check_at"], due_followups=cs.list_followups(con, ctx.case_id),
            wake_reason=c["wake_reason"], version=c["version"],
            thread=cs.get_messages(con, ctx.case_id, last_n_messages) if include_thread else [])
    return run()


@tool(layer="memory", side_effect="write")
def case_update(ctx: ToolContext,
                note: Annotated[str, Field(description="What you learned or why you move the case")],
                expected_version: Annotated[int, Field(description="version from case_get")],
                to_state: Annotated[str | None, Field(description="Target state, only legal transitions work")] = None,
                outcome: Annotated[str | None, Field(description="Needed when closing")] = None,
                current_offer: Annotated[Offer | None, Field(description="Latest supplier offer")] = None
                ) -> CaseState:
    """Move the case to a new state or record what you learned. Only legal transitions work.
    Closing needs an outcome and a note. You cannot close with a supplier switch: escalate instead.
    Returns the new state and version, or not_allowed with the allowed next states."""
    @_guard
    def run():
        con = _db(ctx)
        offer = current_offer.model_dump(exclude_none=True) if current_offer else None
        if to_state is None:
            if offer is None:
                raise cs.Invalid("give to_state or current_offer")
            row = cs.get_case(con, ctx.case_id)
            if row["version"] != expected_version:
                raise cs.VersionConflict("stale version", version=row["version"])
            cs.update_case_fields(con, ctx.case_id, current_offer=offer, now=ctx.now())
            cs.audit_write(con, actor=_actor(ctx), case_id=ctx.case_id, tool="case_update", decision="note",
                           now=ctx.now(), input={"note": note, "current_offer": offer})
            c = cs.get_case(con, ctx.case_id)
        else:
            c = cs.transition(con, ctx.case_id, to_state, actor=_actor(ctx), note=note, outcome=outcome,
                              expected_version=expected_version, current_offer=offer, now=ctx.now())
        return CaseState(state=c["state"], version=c["version"])
    return run()


class Question(BaseModel):
    qid: str
    text: str
    status: str
    answer: str | None = None


@tool(layer="memory", side_effect="write")
def case_add_question(ctx: ToolContext,
                      text: Annotated[str | None, Field(description="New open question")] = None,
                      qid: Annotated[str | None, Field(description="Id of a question to mark answered")] = None,
                      answer: Annotated[str | None, Field(description="The answer, with qid")] = None,
                      options: Annotated[list[str] | None, Field(description="2 to 4 short answers to choose from, "
                                                                 "e.g. ['Yes, split the delivery', 'No, keep one delivery']")] = None) -> Question:
    """Record something you still need to know (from the supplier or a person). Give options wherever you can: a
    person picks one faster than they write. Open questions go out with your next pause (escalate_to_human), all in
    one message. Mark it answered later with qid and answer. Returns the question."""
    @_guard
    def run():
        con = _db(ctx)
        if qid:
            if not answer:
                raise cs.Invalid("qid needs an answer")
            q = cs.answer_question(con, ctx.case_id, qid, answer, ctx.now())
        elif text:
            q = cs.add_question(con, ctx.case_id, text, ctx.now(), options=options)
        else:
            raise cs.Invalid("give text, or qid and answer")
        return Question(qid=q["qid"], text=q["text"], status=q["status"], answer=q["answer"])
    return run()


class CandidateIn(BaseModel):
    supplier_id: str
    evidence: str = Field("", description="Short reason why this supplier is a candidate")


class CandidateOut(BaseModel):
    supplier_id: str
    status: str
    evidence: str | None = None
    offer: dict | None = None


class CandidateList(BaseModel):
    candidates: list[CandidateOut]


@tool(layer="memory", side_effect="write")
def case_attach_candidates(ctx: ToolContext,
                           candidates: Annotated[list[CandidateIn], Field(description="Suppliers with a reason each")]
                           ) -> CandidateList:
    """Attach known suppliers as fallback candidates for this case, with a short reason each.
    Only suppliers in the supplier list are accepted. This does not contact them."""
    @_guard
    def run():
        try:
            rows = cs.attach_candidates(_db(ctx), ctx.case_id, [c.model_dump() for c in candidates],
                                        _known_supplier(ctx), ctx.now())
        except cs.Invalid as e:
            raise ToolError(ErrorCode.UNKNOWN_SUPPLIER, e.message, hint="Only suppliers in memory can be used.") from e
        return CandidateList(candidates=[CandidateOut(**{k: r[k] for k in CandidateOut.model_fields}) for r in rows])
    return run()


@tool(layer="memory", side_effect="write")
def case_set_candidate(ctx: ToolContext,
                       supplier_id: Annotated[str, Field(description="Candidate supplier id")],
                       status: Annotated[str, Field(description="rfq_sent | offered | declined | no_reply")],
                       offer: Annotated[Offer | None, Field(description="The offer, when status is offered")] = None
                       ) -> CandidateOut:
    """Update one candidate: rfq_sent, offered (with the Offer), declined or no_reply.
    Returns the candidate. Does not switch the supplier."""
    @_guard
    def run():
        r = cs.set_candidate(_db(ctx), ctx.case_id, supplier_id, status,
                             offer.model_dump(exclude_none=True) if offer else None, ctx.now())
        return CandidateOut(**{k: r[k] for k in CandidateOut.model_fields})
    return run()


class FollowupOut(BaseModel):
    followup_id: str
    due_at: str
    attempt: int
    attempts_left: int


@tool(layer="memory", side_effect="write")
def schedule_followup(ctx: ToolContext,
                      after_hours: Annotated[int, Field(description="Hours until the check", ge=1, le=168)],
                      reason: Annotated[str, Field(description="Why you ask again")],
                      anchor_message_id: Annotated[str, Field(description="message_id of the outbound mail we wait on")]
                      ) -> FollowupOut:
    """Ask again later if the supplier has not replied to your last email. Give hours until the check.
    The follow-up is cancelled automatically when a reply arrives. After the last allowed attempt the
    case escalates by itself. One pending follow-up per case; a new call replaces the old one."""
    @_guard
    def run():
        return FollowupOut(**cs.schedule(_db(ctx), ctx.case_id, after_hours, reason, anchor_message_id,
                                         ctx.config, ctx.now(), _actor(ctx)))
    return run()


class Cancelled(BaseModel):
    cancelled: bool


@tool(layer="memory", side_effect="write")
def cancel_followup(ctx: ToolContext,
                    followup_id: Annotated[str, Field(description="Follow-up id")],
                    reason: Annotated[str, Field(description="Why it is no longer needed")]) -> Cancelled:
    """Cancel a pending follow-up (e.g. you reached the supplier another way)."""
    @_guard
    def run():
        return Cancelled(cancelled=cs.cancel(_db(ctx), ctx.case_id, followup_id, reason, ctx.now(), _actor(ctx)))
    return run()


class Seq(BaseModel):
    seq: int


@tool(layer="memory", side_effect="write")
def audit_note(ctx: ToolContext,
               decision: Annotated[str, Field(description="What you decided")],
               rationale: Annotated[str, Field(description="Why, and what you saw")],
               refs: Annotated[list[str], Field(description="Claims or message ids you used")] = []) -> Seq:
    """Write your reasoning for a decision into the audit log: what you saw, what you decided, why.
    Call before any send or close."""
    n = cs.audit_write(_db(ctx), actor=_actor(ctx), case_id=ctx.case_id, tool="audit_note", decision=decision,
                       now=ctx.now(), output={"rationale": rationale, "refs": refs})
    return Seq(seq=n)


class AuditList(BaseModel):
    records: list[dict]


@tool(layer="memory", side_effect="read")
def audit_log_read(ctx: ToolContext,
                   last_n: Annotated[int, Field(description="How many records", ge=1, le=100)] = 20,
                   tool: Annotated[str | None, Field(description="Only this tool")] = None) -> AuditList:
    """Read the decisions made on this case so far (summary view, newest last)."""
    keep = ("seq", "ts", "actor", "tool", "decision", "state_before", "state_after", "input", "output")
    recs = cs.audit_read(_db(ctx), ctx.case_id, last_n, tool)
    return AuditList(records=[{k: r[k] for k in keep} for r in recs])


class CaseSummaries(BaseModel):
    cases: list[dict]


@tool(layer="memory", side_effect="read")
def get_case_history(ctx: ToolContext,
                     order_number: Annotated[str | None, Field(description="Defaults to this case's line")] = None,
                     line_number: Annotated[str | None, Field(description="Defaults to this case's line")] = None,
                     supplier_id: Annotated[str | None, Field(description="Cases with this supplier instead")] = None,
                     include_closed: Annotated[bool, Field(description="Include closed cases")] = True,
                     limit: Annotated[int, Field(description="Max cases", ge=1, le=20)] = 5) -> CaseSummaries:
    """Read EARLIER cases (not the current one) on this order line or with this supplier: trigger, state,
    outcome and the last emails. Use it to avoid repeating a request or to see if the supplier often delays."""
    con = _db(ctx)
    me = cs.get_case(con, ctx.case_id)
    q, args = 'SELECT * FROM "case" WHERE case_id<>?', [ctx.case_id]
    if supplier_id:
        q += " AND supplier_id=?"
        args.append(supplier_id)
    else:
        q += " AND order_number IS ? AND line_number IS ?"
        args += [order_number or me["order_number"], line_number or me["line_number"]]
    if not include_closed:
        q += " AND state<>'closed'"
    out = []
    for r in con.execute(q + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (*args, limit)).fetchall():
        c = cs.case_dict(r)
        out.append({"case_id": c["case_id"], "trigger_type": c["trigger_type"], "state": c["state"],
                    "outcome": c["outcome"], "opened_at": c["created_at"], "closed_at": c["closed_at"],
                    "last_messages": [{"direction": m["direction"], "subject": m["subject"], "body": m["body_text"],
                                       "at": m["at"]} for m in cs.get_messages(con, c["case_id"], 2)]})
    return CaseSummaries(cases=out)
