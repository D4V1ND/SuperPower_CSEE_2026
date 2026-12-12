"""The chase loop: read replies, detect cases, chase or escalate the due ones."""
from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Callable, Optional

from agent_factory import config, factory, review
from agent_factory.detect import detect_cases
from agent_factory.specs import CHASER, ESCALATOR, REPLY_READER, EmailDraft, ReplyVerdict
from data_factory.models import CaseState, ChaseCase, Message, OrderLine, StockCover, Supplier
from data_factory.store import Store
from tools import impl
from tools.context import ToolContext

CHASEABLE = {CaseState.open, CaseState.follow_up}


def make_context(store: Optional[Store] = None) -> ToolContext:
    from tools.email_io import make_mailer

    today = date.fromisoformat(os.environ["SUPERPOWER_TODAY"]) if os.environ.get("SUPERPOWER_TODAY") else date.today()
    return ToolContext(
        store=store or Store(os.environ.get("SUPERPOWER_DB", "superpower.db")),
        data_root=Path(os.environ.get("DATA_ROOT", "data/acme")),
        mailer=make_mailer(),
        today=today,
    )


def _json(model) -> str:
    return model.model_dump_json() if model is not None else "(none on file)"


def _history(msgs: list[Message]) -> str:
    if not msgs:
        return "(no messages yet)"
    return "\n\n".join(f"[{m.sent_at.date()}] {m.direction} to={m.to} from={m.sender or 'Acme'}\n"
                       f"Subject: {m.subject}\n{m.body}" for m in msgs)


def case_context(ctx: ToolContext, case: ChaseCase) -> dict:
    cover = ctx.store.get(StockCover, case.material_id)
    return {
        "case_id": case.case_id,
        "case": case.model_dump_json(),
        "order_line": _json(ctx.store.get(OrderLine, f"{case.po_number}-{case.po_line}")),
        "supplier": _json(ctx.store.get(Supplier, case.supplier_id)),
        "stock_cover": _json(cover),
        "history": _history(ctx.store.messages(case.case_id)),
        "today": ctx.today.isoformat(),
        "reply_by": config.reply_by(ctx.today, cover.days_of_cover if cover else None).isoformat(),
        "attempt": case.attempts + 1,
    }


def _update(ctx: ToolContext, case_id: str, state: CaseState, fields: Optional[dict] = None,
            evidence: Optional[list[dict]] = None) -> ChaseCase:
    res = impl.update_case(ctx, case_id, state.value, fields, evidence)
    if not res["ok"]:
        raise RuntimeError(res["error"])
    return ChaseCase.model_validate(res["data"])


def _next_action_at(ctx: ToolContext, case: ChaseCase) -> str:
    cover = ctx.store.get(StockCover, case.material_id)
    day = config.reply_by(ctx.today, cover.days_of_cover if cover else None)
    return datetime.combine(day, time(9, 0), tzinfo=timezone.utc).isoformat()


def _due(ctx: ToolContext, case: ChaseCase) -> bool:
    return case.next_action_at is None or case.next_action_at.date() <= ctx.today


def _escalate(ctx: ToolContext, case: ChaseCase, why: str) -> dict:
    brief = factory.run_spec(ESCALATOR, ctx, {**case_context(ctx, case), "why": why}, "Write the escalation brief.")
    res = impl.escalate(ctx, case.case_id, brief.subject, brief.body)
    if not res["ok"]:
        raise RuntimeError(res["error"])
    return {"case_id": case.case_id, "action": "escalated", "why": why, "to": res["data"]["owner_email"]}


def chase(ctx: ToolContext, case: ChaseCase) -> dict:
    """One chase step for a case in open or follow_up: escalate at the limit, else draft, review, send."""
    if case.attempts >= config.MAX_ATTEMPTS:
        return _escalate(ctx, case, f"{case.attempts} attempts without a usable answer")

    context = case_context(ctx, case)
    case = _update(ctx, case.case_id, CaseState.review)
    rejections: list[list[str]] = []
    try:
        while True:
            draft: EmailDraft = factory.run_spec(CHASER, ctx, context, "Draft the email for this case.")
            decision = review.review_draft(ctx, case, draft)
            if decision.approved:
                break
            rejections.append(decision.reasons)
            if len(rejections) > config.REVIEW_MAX_REJECTIONS:
                reasons = "; ".join(rejections[-1])
                return {**_escalate(ctx, case, f"drafts rejected by review: {reasons}"), "rejections": rejections}
            context = {**context, "review_feedback": "\n".join(f"- {r}" for r in decision.reasons)}
    except Exception:
        _update(ctx, case.case_id, CaseState.open)  # never leave a case stuck in review
        raise

    if not config.AUTO_SEND:
        ctx.store.log("draft_pending", case.case_id, to=draft.to, subject=draft.subject, body=draft.body,
                      language=draft.language)
        return {"case_id": case.case_id, "action": "draft_pending", "to": draft.to, "subject": draft.subject,
                "body": draft.body, "rejections": rejections}
    return {**send_draft(ctx, case, draft.to, draft.subject, draft.body, draft.language), "rejections": rejections}


def send_draft(ctx: ToolContext, case: ChaseCase, to: str, subject: str, body: str,
               language: Optional[str] = None) -> dict:
    """Send a reviewed draft (by the agent, or by a human approving it in the UI) and advance the case."""
    ctx.approved_drafts.add(impl.draft_hash(to, subject, body))
    sent = impl.send_email(ctx, case.case_id, to, subject, body, language)
    if not sent["ok"]:
        _update(ctx, case.case_id, CaseState.open)
        raise RuntimeError(sent["error"])
    _update(ctx, case.case_id, CaseState.contacted,
            {"attempts": case.attempts + 1, "next_action_at": _next_action_at(ctx, case)})
    return {"case_id": case.case_id, "action": "sent", "attempt": case.attempts + 1, "to": to, "subject": subject}


def handle_reply(ctx: ToolContext, msg: dict) -> dict:
    case = ctx.store.get_case(msg["case_id"])
    if case is None or case.state in (CaseState.resolved, CaseState.escalated, CaseState.review):
        return {"case_id": msg["case_id"], "action": "reply_ignored", "state": case.state.value if case else None}
    context = case_context(ctx, case)
    reply = f"From: {msg.get('sender')}\nSubject: {msg.get('subject')}\n\n{msg.get('body')}"
    if msg.get("attachments"):
        reply += f"\n\nAttachments: {', '.join(str(a) for a in msg['attachments'])}"
    verdict: ReplyVerdict = factory.run_spec(REPLY_READER, ctx, context, reply)
    decision = review.review_reply(ctx, case, verdict)
    outcome = verdict.outcome if decision.approved else ("shortage" if verdict.outcome == "shortage" else "follow_up")

    stored = Message.model_validate({k: v for k, v in msg.items() if k != "attachments"})
    ctx.store.update_message(stored.model_copy(update={"parsed": verdict.parsed}))
    source = f"email:{msg['message_id']}"
    evidence = [{"source_doc": source, "field": f"reply_{k}", "value": str(v)}
                for k, v in verdict.parsed.model_dump().items() if v is not None]

    # contacted goes through parsed; follow_up has no parsed state, so it moves directly.
    if case.state == CaseState.contacted:
        case = _update(ctx, case.case_id, CaseState.parsed, None, evidence)
        evidence = None
    if outcome == "resolved":
        _update(ctx, case.case_id, CaseState.resolved, None, evidence)
    elif outcome == "shortage":
        if evidence:
            case = _update(ctx, case.case_id, case.state, None, evidence)
        return {**_escalate(ctx, case, f"supplier reply means a shortage: {verdict.rationale}"), "reply": source}
    else:
        # An open case (supplier wrote before we chased) stays open; it has no edge to follow_up.
        target = CaseState.follow_up if case.state in (CaseState.parsed, CaseState.follow_up) else case.state
        _update(ctx, case.case_id, target, {"next_action_at": _next_action_at(ctx, case)}, evidence)
    return {"case_id": case.case_id, "action": f"reply_{outcome}", "reply": source,
            "review": decision.reasons, "rationale": verdict.rationale}


def _promote_overdue(ctx: ToolContext) -> None:
    for case in ctx.store.cases([CaseState.contacted]):
        if case.next_action_at and case.next_action_at.date() <= ctx.today:
            _update(ctx, case.case_id, CaseState.follow_up)


def _safely(ctx: ToolContext, case_id: Optional[str], fn, *args) -> dict:
    try:
        return fn(ctx, *args)
    except Exception as e:
        ctx.store.log("runner_error", case_id, error=f"{type(e).__name__}: {e}")
        return {"case_id": case_id, "action": "error", "error": f"{type(e).__name__}: {e}"}


def run_cycle(ctx_factory: Callable[[], ToolContext] = make_context, limit: Optional[int] = None) -> dict:
    ctx = ctx_factory()
    actions = []

    inbox = impl.read_inbox(ctx)
    if not inbox["ok"]:
        actions.append({"case_id": None, "action": "error", "error": inbox["error"]})
    for msg in inbox.get("data") or []:
        if msg.get("case_id"):
            ctx.case_id = msg["case_id"]
            actions.append(_safely(ctx, msg["case_id"], handle_reply, msg))

    detected = detect_cases(ctx.store, ctx.today)
    _promote_overdue(ctx)

    due = [c for c in ctx.store.cases(CHASEABLE) if _due(ctx, c)]  # already priority desc
    seen_lines: set[str] = set()
    chased = 0
    for case in due:
        if limit is not None and chased >= limit:
            break
        # One email per order line per cycle, even when it has several reasons open.
        line_key = f"{case.po_number}-{case.po_line}"
        if line_key in seen_lines:
            continue
        seen_lines.add(line_key)
        ctx.case_id = case.case_id
        actions.append(_safely(ctx, case.case_id, chase, case))
        chased += 1

    counts: dict[str, int] = {}
    for a in actions:
        counts[a["action"]] = counts.get(a["action"], 0) + 1
    summary = {"today": ctx.today.isoformat(), "detected": len(detected), "replies": len(inbox.get("data") or []),
               "counts": counts, "actions": actions}
    ctx.store.log("cycle", None, **{k: v for k, v in summary.items() if k != "actions"})
    return summary


def run_case(ctx_factory: Callable[[], ToolContext], case_id: str) -> dict:
    ctx = ctx_factory()
    ctx.case_id = case_id
    case = ctx.store.get_case(case_id)
    if case is None:
        return {"case_id": case_id, "action": "error", "error": "no such case"}
    if case.state == CaseState.contacted:
        case = _update(ctx, case_id, CaseState.follow_up)
    if case.state not in CHASEABLE:
        return {"case_id": case_id, "action": "skipped", "state": case.state.value}
    return _safely(ctx, case_id, chase, case)


def main() -> None:
    from dotenv import load_dotenv
    load_dotenv()
    p = argparse.ArgumentParser(description="Run the supplier-chasing loop once.")
    p.add_argument("--limit", type=int, default=None, help="chase at most N cases")
    p.add_argument("--case", default=None, help="chase one case now, ignoring its schedule")
    args = p.parse_args()
    out = run_case(make_context, args.case) if args.case else run_cycle(make_context, args.limit)
    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
