# 04 Case memory (round 1 draft)

Scope: `case_store`, `schedule_followup`, `audit_log`, and the reply classifier output that drives the case branches (docs/toolkit/README.md section 11). Vocabulary follows `CONTEXT.md`.

## Reply labels (canonical)

Owned by this doc. Docs 03 and 06 copy this table. Set by the classifier per order line (section 7), except `no_reply`.

| Label | Set by | Case branch | Bundle |
|---|---|---|---|
| `confirms` | classifier + code check | close (`confirmed_as_agreed`) | none needed |
| `cannot_deliver` | classifier | `sourcing` (fallback to known suppliers) | `supplier_fallback` |
| `changed_conditions` + flags `price_changed`, `quantity_changed`, `date_changed` | classifier or code check | accept / counter / escalate | `price_guard`, `quantity_guard`, `delivery_watch` (combined if several flags) |

`price_changed` is true only for a price increase (or above tolerance upward). A decrease is logged as an info note in the audit log and switches no bundle: doc 02's `BELOW_CONTRACT` verdict maps to no flag.
| `question_or_partial` | classifier (also for ambiguous lines) | agent answers or escalates | current bundle |
| `auto_reply` | classifier | stay `awaiting_reply`, reschedule | none |
| `unclear` | classifier | `awaiting_human` | none |
| `no_reply` | **scheduler only** | follow-up, then escalate | `confirmation_chase` |

## 1. Principles

- Case memory is the only **written** state in the toolkit. Everything else (Order Line, Agreed Terms, Supplier) is read from `data/claims.sqlite` and never copied into the case, except as a **snapshot** taken at open time (so the audit shows what the agent saw).
- Separate DB file `data/cases.sqlite` (git-ignored like the rest of `data/`). `claims.sqlite` is rebuilt by the pipeline; cases must survive that. Cases reference facts by key (`order_number`, `line_number`, `part_id`, `supplier_id`), never by Claim row id. If a key vanishes after a rebuild, the case is flagged `data_gone` and a human sees it.
- One case per trigger subject: for a Line Stopper, one open case per (order_number, line_number). Opening twice returns the existing case (idempotent, unique partial index).
- Agents get **case-scoped** tools: `case_id` comes from the connection (see MCP topic), not from the model. An agent cannot read or write another case.
- Supplier rows stay read-only. Fallback candidates are attached to the case as `case_candidate` rows.

## 2. Case data model

```
Case
  case_id            text  "C-2026-000123"
  trigger_type       enum  line_stopper | late_confirmation | shipment_delay | price_diff | qty_diff | data_mismatch
  trigger_ref        json  {order_number, line_number, part_id}      # subject of the case
  trigger_snapshot   json  Order Line, Agreed Terms, run_out row at open time
  state              enum  (section 3)
  outcome            enum? null until closed (section 3)
  outcome_note       text?
  supplier_id        text  current counterpart (changes on fallback; history in thread)
  bundle             text  current bundle name (swappable, memory stays)
  need_date          date  Run-out Day or requested_date the case must still meet
  original_terms     json  {quantity, unit_price, currency, requested_date}  # what candidates are asked for
  current_offer      json? latest Offer {quantity, unit_price, currency, date, supplier_id, source_message_id}
  open_questions     [Question]   {qid, text, status open|answered, answer?, asked_at}
  candidates         [Candidate]  {supplier_id, status proposed|rfq_sent|offered|declined|no_reply, offer?, evidence}
  followup_attempts  int   for the active supplier
  next_check_at      ts?   mirror of earliest pending Followup (read convenience)
  created_at, updated_at, closed_at, version (optimistic lock)
Message               # the email thread, append-only
  message_id, case_id, direction in|out, supplier_id, channel_msg_id (mail Message-ID),
  in_reply_to, sent_at, subject, body_text, attachments [ref], status draft|sent|received,
  classification? (section 7), approved_by?
```

## 3. State machine

| State | Meaning |
|---|---|
| `opened` | Created by a trigger, agent not yet acted |
| `awaiting_reply` | An outbound mail or RFQ is out, a Followup is pending |
| `reply_received` | Inbound mail stored and classified, agent must decide |
| `sourcing` | Cannot-deliver branch: RFQs go to attached candidates, offers are being collected |
| `awaiting_human` | Agent paused until a person answers. `reason` is `approval` (drafted email or commit proposal waits for yes/no), `question` (unclear mail, ambiguous line) or `escalation` (exhausted follow-ups, over policy limits). Holds `return_state` and `pending_action` (draft message_id or commit proposal) |
| `closed` | Final. `outcome` is set. Reopening creates a **new** case with `parent_case_id` |

`outcome` (only on `closed`): `confirmed_as_agreed`, `conditions_accepted`, `alternative_supplier_committed`, `resolved_by_human`, `superseded` (data now shows the trigger is gone, e.g. goods arrived), `abandoned` (human gave up).

Allowed transitions and who may trigger them:

| From | To | Trigger | Actor |
|---|---|---|---|
| (none) | `opened` | trigger found by the Supplier Chaser | system (`case_open`, not an agent tool) |
| `opened` | `awaiting_reply` | first mail sent | agent (via `send_email`, which calls the transition) |
| `opened` | `sourcing` | trigger type is "cannot deliver" known up front | agent |
| `opened`, `awaiting_reply`, `sourcing` | `awaiting_human` (`escalation`) | `escalate_to_human` | agent or system (policy gate) |
| `opened`, `reply_received`, `sourcing` | `awaiting_human` (`reason=approval`) | `draft_email` saved, or commit proposal made | agent |
| `awaiting_human` (`approval`) | `awaiting_reply` | draft approved and sent | human approves, system sends |
| `awaiting_human` (`approval`) | `return_state` (`reply_received`, `sourcing` or `opened`) | draft rejected or edited | human |
| `awaiting_human` (`approval`) | `closed` (`alternative_supplier_committed`, `resolved_by_human`) | commit approved | human only |
| `awaiting_reply`, `sourcing` | `reply_received` | inbound mail matched to the thread and classified | system (mail poller), never the agent |
| `reply_received` | `closed` (`confirmed_as_agreed`) | classifier says confirms **and** deterministic check passes: price and quantity exact, date within tolerance (section 7) | agent via `case_update`, guarded |
| `reply_received` | `closed` (`conditions_accepted`) | offer within policy limits | agent, guarded; above limits it must go to `awaiting_human` |
| `reply_received` | `awaiting_reply` | counter or follow-up question sent | agent |
| `reply_received` | `sourcing` | classifier says cannot deliver | agent |
| `awaiting_reply` | `awaiting_reply` | follow-up sent, `followup_attempts` +1 | agent (woken by scheduler) |
| `awaiting_reply` | `awaiting_human` | attempts exhausted, no reply | system (scheduler) |
| `sourcing` | `awaiting_human` (`reason=approval`) | offer found: switching supplier is a `commit` | agent |
| `awaiting_human` | `reply_received`, `awaiting_reply`, `sourcing` | person answers with an instruction | human |
| `awaiting_human` | `closed` | `resolved_by_human` or `abandoned` | human |
| any open state | `closed` (`superseded`) | data refresh shows the trigger is gone | system |

Everything else is rejected by `case_update`. A transition writes the audit record in the same SQLite transaction. Commits (placing an order, switching supplier) are never a transition the agent can make alone: `closed(alternative_supplier_committed)` requires `actor=human`.

## 4. SQLite schema (`data/cases.sqlite`)

```sql
PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;

CREATE TABLE "case"(
  case_id TEXT PRIMARY KEY, parent_case_id TEXT REFERENCES "case"(case_id),
  trigger_type TEXT NOT NULL, order_number TEXT, line_number TEXT, part_id TEXT,
  trigger_snapshot TEXT NOT NULL,              -- JSON
  state TEXT NOT NULL CHECK(state IN ('opened','awaiting_reply','reply_received','sourcing','awaiting_human','closed')),
  human_reason TEXT CHECK(human_reason IN ('approval','question','escalation')),
  return_state TEXT, pending_action TEXT,     -- set while awaiting_human
  outcome TEXT, outcome_note TEXT,
  supplier_id TEXT NOT NULL, bundle TEXT NOT NULL, need_date TEXT,
  original_terms TEXT NOT NULL, current_offer TEXT,
  followup_attempts INTEGER NOT NULL DEFAULT 0, next_check_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  CHECK((state='closed') = (outcome IS NOT NULL)));
CREATE UNIQUE INDEX one_open_case ON "case"(order_number,line_number,trigger_type) WHERE state<>'closed';

CREATE TABLE message(
  message_id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case",
  direction TEXT NOT NULL, supplier_id TEXT NOT NULL, channel_msg_id TEXT, in_reply_to TEXT, UNIQUE(case_id, channel_msg_id),
  at TEXT NOT NULL, subject TEXT, body_text TEXT, attachments TEXT,
  status TEXT NOT NULL, approved_by TEXT, classification TEXT);   -- classification: JSON, inbound only

CREATE TABLE open_question(
  qid TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case", text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', answer TEXT, asked_at TEXT NOT NULL, answered_at TEXT);

CREATE TABLE case_candidate(           -- fallback suppliers; supplier_id must exist in claims.supplier at attach time
  case_id TEXT NOT NULL REFERENCES "case", supplier_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'proposed', evidence TEXT, offer TEXT, updated_at TEXT NOT NULL,
  PRIMARY KEY(case_id, supplier_id));

CREATE TABLE followup(
  followup_id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES "case",
  due_at TEXT NOT NULL, reason TEXT NOT NULL, attempt INTEGER NOT NULL,
  anchor_message_id TEXT NOT NULL,     -- the outbound mail we wait on
  status TEXT NOT NULL DEFAULT 'pending',  -- pending|claimed|fired|cancelled
  claimed_by TEXT, claimed_at TEXT, fired_at TEXT);
CREATE INDEX followup_due ON followup(status, due_at);

CREATE TABLE audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, case_id TEXT, run_id TEXT,
  actor TEXT NOT NULL, bundle TEXT, tool TEXT, side_effect TEXT, decision TEXT,
  input TEXT, output TEXT, error TEXT, state_before TEXT, state_after TEXT,
  data_ref TEXT, idempotency_key TEXT, duration_ms INTEGER);
CREATE INDEX audit_case ON audit_log(case_id, seq);
-- append-only: triggers RAISE(ABORT) on UPDATE and DELETE
```

## 5. Tools

All are `layer="memory"`. Case id is bound by the connection, so it is not an input unless marked.

| Tool | side_effect | LLM-facing description | Input | Output |
|---|---|---|---|---|
| `case_get` | read | "Read THIS case (current state, live): state, supplier, need date, original terms, current offer, open questions, candidates, follow-up status. Call first when you wake up. Use `include_thread` to read the emails." | `include_thread: bool=false`, `last_n_messages: int=10` | `CaseView` (section 2 plus `due_followups`, `wake_reason`) |
| `case_update` | write | "Move the case to a new state or record what you learned. Only legal transitions work. Closing needs an outcome and a note. You cannot close with a supplier switch: escalate instead." | `to_state?: State`, `outcome?: Outcome`, `note: str`, `current_offer?: Offer`, `expected_version: int` | `{state, version}` or `IllegalTransition{allowed:[...]}` |
| `case_add_question` | write | "Record something you still need to know (from the supplier or a person). Mark it answered later with the same tool." | `text` or `qid + answer` | `Question` |
| `case_attach_candidates` | write | "Attach known suppliers as fallback candidates for this case, with a short reason each. Only suppliers in the supplier list are accepted. This does not contact them." | `candidates: [{supplier_id, evidence: str}]` | `[{supplier_id, status}]` or `UnknownSupplier` |
| `case_set_candidate` | write | "Update one candidate: rfq_sent, offered (with the Offer), declined or no_reply." | `supplier_id, status, offer?` | `Candidate` |
| `schedule_followup` | write | "Ask again later if the supplier has not replied to your last email. Give hours until the check. The follow-up is cancelled automatically when a reply arrives. After the last allowed attempt the case escalates by itself." | `after_hours: int (1..168)`, `reason: str`, `anchor_message_id` | `{followup_id, due_at, attempt, attempts_left}` |
| `cancel_followup` | write | "Cancel a pending follow-up (e.g. you reached the supplier another way)." | `followup_id`, `reason` | `{cancelled: bool}` |
| `get_case_history` | read | "Read EARLIER cases (not the current one) on this order line or with this supplier: earlier cases, their outcomes, and the emails. Use it to avoid repeating a request or to see if the supplier often delays." | `order_number?, line_number?, supplier_id?` (defaults to this case's line), `include_closed: bool=true`, `limit: int=5` | `[CaseSummary{case_id, trigger_type, state, outcome, opened_at, closed_at, last_messages[2]}]` |
| `audit_note` | write | "Write your reasoning for a decision into the audit log: what you saw, what you decided, why. Call before any send or close." | `decision: str`, `rationale: str`, `refs: [str]` | `{seq}` |
| `audit_log_read` | read | "Read the decisions made on this case so far." | `last_n: int=20`, `tool?: str` | `[AuditRecord]` (summary view) |

Not agent tools (system code, same module): `case_open` (called by the Supplier Chaser with trigger and bundle), `case_append_inbound` (mail poller), `followup_tick` (scheduler), `audit_write` (called by the ToolManager around every tool call, so agents cannot skip it).

`case_store` in docs/toolkit/README.md is the family `case_get/case_update/case_add_question/case_attach_candidates/case_set_candidate`. `update_case` in the action table is the same as `case_update` (to be merged by the registry topic).

## 6. schedule_followup semantics

- **Setting.** `send_email` already puts the case in `awaiting_reply`. The agent then calls `schedule_followup(after_hours, anchor_message_id)`. Defaults per trigger and the maximum attempts come from customer config, e.g. `followup: {after_hours: [24, 24], max_attempts: 2}` (Line Stopper gets shorter waits, scaled by days to Run-out Day). One pending Followup per case; a new call replaces the old one.
- **Business hours.** `due_at` = now + `after_hours`, then moved to the next working slot. Config only, no external calendar: `business_hours: {default: {tz: "Europe/Berlin", days: [Mon..Fri], from: "08:00", to: "17:00"}, per_supplier: {S-12: {tz: "Asia/Shanghai", ...}}}`. Supplier-specific entries are optional (fallback: the supplier's country timezone from the `supplier` table, else default). Public holidays are ignored in v1.
- **Waking.** A scheduler loop (`followup_tick`, every minute, or cron) runs:
  1. `UPDATE followup SET status='claimed', claimed_by=:worker WHERE followup_id IN (SELECT ... WHERE status='pending' AND due_at<=now LIMIT n)` (atomic claim, so two workers never wake the same case).
  2. For each claim, **recheck**: case still `awaiting_reply` and no inbound message after `anchor_message_id`. If not, mark `cancelled`. This is the guard against races with an arriving reply.
  3. If `attempt < max_attempts`: call the agent factory with `(case_id, bundle, wake_reason="followup_due", attempt)`. The factory opens an MCP connection bound to the case. The agent starts with `case_get`, which returns `wake_reason`, the thread and what was already said, and is expected to send a short follow-up and call `schedule_followup` again.
  4. If attempts are exhausted: no agent call. The scheduler calls the escalation path itself: state `awaiting_human`, `escalate_to_human` with the thread summary, audit actor `scheduler`.
  5. Mark `fired`. A claim older than 10 min without `fired` is released (crash recovery). The agent run is idempotent on `followup_id` (the `send_email` idempotency key is `case_id + followup_id`).
- **Inbound wakes** use the same entry: the mail poller matches the reply by `In-Reply-To` / `References`, falls back to supplier address plus order number in the subject, appends it, cancels pending followups, classifies, sets `reply_received`, and calls the factory with `wake_reason="reply_received"`. A mail that cannot be matched goes to a human inbox, not to a case.
- **Serialisation.** Only one agent run per (supplier, thread) at a time (lock row keyed `supplier_id + thread_id`). A mail fanned out to several cases queues the other cases behind the first run; each wakes when the lock frees and re-reads `case_get`, so later runs see earlier sends. A due follow-up for a locked thread waits in `claimed` and is rechecked after the run.
- **Run-out pressure.** If the Run-out Day arrives before a follow-up is due, the scheduler pulls `due_at` forward to now and escalates (the case is then a real line stop).

## 7. Reply classification

Run by system code on every inbound message, before the agent wakes (one LLM call, structured output, temperature 0). Result stored on `message.classification` and shown in `case_get`. The agent may disagree and say so in `audit_note`, but it cannot overwrite the stored result.

```json
{
  "category": "confirms | cannot_deliver | changed_conditions | question_or_partial | auto_reply | unclear",
  "confidence": 0.0,
  "language": "de",
  "applies_to": [{"order_number": "...", "line_number": "...", "part_id": "..."}],
  "extracted": {
    "confirmed_date": "2026-03-14", "confirmed_quantity": 500,
    "unit_price": 1.82, "currency": "EUR",
    "price_changed": false, "quantity_changed": false, "date_changed": false,
    "partial_deliveries": [{"date": "...", "quantity": 0}],
    "reason": "string, e.g. raw material shortage",
    "can_deliver_again_from": "date?",
    "alternative_offered": "string?",
    "questions_for_us": ["string"],
    "auto_reply_return_date": "date?"
  },
  "evidence": [{"field": "confirmed_date", "quote": "wir liefern am 14.03."}],
  "needs_human": false
}
```

Rules:
- `no_reply` is **not** a classifier category. It is produced by the scheduler (no inbound message by `due_at`), so it cannot be hallucinated from a real mail.
- Every extracted field needs an `evidence` quote that appears verbatim in the mail body or attachment text; code verifies that. A field without a verified quote is dropped (set null).
- **Confirms is verified by code, not by the model.** The LLM labels, the check decides. Financial values are exact: price, quantity and payment terms must match the Agreed Terms and the order exactly, because anything financial needs a human (doc 06). Only the date has a tolerance, config default `confirm_tolerance: {date_days: 0}`. Result: exact match (date within tolerance) -> close `confirmed_as_agreed`; if the date is within tolerance but not exact, close with an `outcome_note` (e.g. "date +1 day") and an audit record `decision: closed_within_tolerance`. Any price or quantity difference, however small, or a date outside tolerance -> relabel `changed_conditions` with the matching `*_changed` flags; price or spend differences go to `awaiting_human` (reason `approval`).
- `confidence < 0.7` (config) or `needs_human` or `category=unclear` routes to `awaiting_human`. `auto_reply` (out of office) keeps `awaiting_reply` and reschedules the follow-up after `auto_reply_return_date`.
- **Multi-line mails.** One mail can cover several Order Lines. The classifier returns `results: [ {order_number, line_number, part_id, category, confidence, extracted, evidence, needs_human} ]`, one per referenced line (the shape above is one element, with `applies_to` replaced by the line keys). `case_append_inbound` stores the message once per matching open case (same `channel_msg_id`, one `message` row per case, unique on `(case_id, channel_msg_id)`) and gives each case only its own result. A line that cannot be matched to exactly one open case, or a mail where the line reference is ambiguous, gets `question_or_partial` for the affected case(s); an unmatched mail goes to the human inbox.
- Branch map: `confirms` -> close; `cannot_deliver` -> `sourcing` (bundle swap to `supplier_fallback`); `changed_conditions` -> `price_guard` / `quantity_guard` / delivery check, by which `*_changed` flags are true (combined bundle if several); `question_or_partial` -> agent answers or escalates; scheduler `no_reply` -> follow-up, then escalate.

## 8. audit_log record format

One row per tool call, written by the ToolManager (not by the tool), plus rows for transitions, scheduler actions and `audit_note`.

```json
{"seq": 4812, "ts": "2026-12-12T09:14:03Z", "case_id": "C-2026-000123", "run_id": "R-77",
 "actor": "agent:confirmation_chase | scheduler | mail_poller | human:j.vogt | tool_manager",
 "bundle": "confirmation_chase", "tool": "send_email", "side_effect": "write_external",
 "decision": "allowed | denied:not_known_supplier | denied:not_in_bundle | needs_approval | error",
 "input": {"...": "as called, secrets and mail bodies by reference"},
 "output": {"...": "result, or message_id for mail"},
 "state_before": "opened", "state_after": "awaiting_reply",
 "data_ref": {"claims": ["file.csv#row12"], "data_version": "claims.sqlite mtime/hash"},
 "idempotency_key": "C-2026-000123:send:1", "duration_ms": 214}
```

- Append-only (DB triggers block UPDATE and DELETE). Mail bodies live in `message`, the log keeps the id, so the log is small and can be shown to auditors.
- `data_ref` points to the Claims the decision used. That is the evidence trail promised by `CONTEXT.md` (Claim = evidence in a chase email). Because `claims.sqlite` is rebuilt, the key (file, row) plus the Source File's history copy in `data/portal-history/` is what stays resolvable.
- A denied call is logged too; it is the main signal that a bundle is wrong.

## 9. Open points for other topics

- ToolManager: wraps every call with `audit_write` and enforces `case_id` binding; legal transitions are enforced in `case_update`, not in bundles.
- Action tools: `send_email` must call the `opened/reply_received -> awaiting_reply` transition and store the `message` row in the same transaction as the send record.
- MCP: connection carries `case_id` and `wake_reason`; scheduler and mail poller are separate processes using the same DB module.

## Session log

- Data in `data/cases.sqlite` (WAL), linked to Claims by business keys plus a trigger snapshot, so pipeline rebuilds never orphan a case silently.
- Round 2: reply labels are canonical here (table at top); `no_reply` is scheduler-only. `confirms` is checked by code: price and quantity must match exactly (financial rule), only the date has a tolerance. Doubt: date tolerance default 0 days may close-with-note rarely and escalate often.
- Merged approval and human pause into one `awaiting_human` state with `reason` (approval | question | escalation), `return_state`, `pending_action`. Doubt: approval and escalation have different owners, so the inbox may need to filter by `reason`.
- Multi-line mails fan out per order line to each open case; ambiguous lines become `question_or_partial`. Doubt: one mail updating several cases at once makes `reply_received` wake several agents on the same thread.
- Owns `get_case_history` (doc 01 defers here). Business hours are plain config, holidays ignored in v1.
