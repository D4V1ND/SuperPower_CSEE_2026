# 03 Action tools and their policy

Scope: `send_email`, `reply_email`, `draft_email`, `send_rfq`, `escalate_to_human`. Case-memory writes (`case_close`, `case_set_candidate`, ...) are owned by doc 04, not here. Builds on docs/toolkit/README.md sections 5, 7, 9. Vocabulary per CONTEXT.md.

## 1. Shared types

```python
Lang = Literal["en", "de", "fr", "es", "it", "pl", "cs", ...]   # from supplier.language
CaseType = Literal["confirmation_chase", "delivery_watch", "price_guard", "quantity_guard", "supplier_fallback", "data_check"]

class EvidenceRef(BaseModel):          # one Claim cited in a mail
    source_file: str
    row: int | None                    # or page for PDFs
    fact: str                          # "promised_date = 2026-12-20"
    value: str

class EmailRef(BaseModel):
    message_id: str
    thread_id: str
    status: Literal["sent", "dry_run", "drafted", "duplicate", "blocked"]

class EmailFacts(BaseModel):           # structured slots, NOT free text
    order_number: str; line_number: str | None
    part_id: str
    ask: str | None                    # e.g. "confirm delivery date"
    values: dict[str, str] = {}        # ordered_price, contract_price, new_date, qty ...
    deadline: date | None              # reply-by
```

The LLM supplies `facts`, `evidence` and an optional `note`. The toolkit renders subject and body from a template in the supplier's language. Free-form body is allowed only in `draft_email` (and still passes the same checks before it can be sent).

## 2. Tools

All are registered with `@tool(layer="action", side_effect=...)`. Side-effect levels: `read < write < external_send < commit`. Nothing here is `commit`: committing is exactly what `escalate_to_human` hands to a person.

### send_email  (side_effect=`external_send`)
LLM description: "Send a first email to a known supplier about one case. Pass structured facts and the evidence Claims; the system picks the template for the case type and writes it in the supplier's language. Use for chase, delay, price pushback, quantity questions. Do not use to answer an incoming mail (use reply_email). Returns status `duplicate` if the same message was already sent."
```python
def send_email(case_id: str, supplier_id: str, template: Literal["late_confirmation","shipment_delay","price_pushback","quantity_query","no_reply_followup"],
               facts: EmailFacts, evidence: list[EvidenceRef], note: str | None = None) -> EmailRef: ...
```
`to` is never an argument: the address is read from the `supplier` row. This removes a whole class of errors.

### reply_email  (side_effect=`external_send`)
"Answer a supplier mail that is already in the case thread (accept, counter, ask a follow-up). Keeps the thread. Recipient is fixed to the original sender."
```python
def reply_email(case_id: str, in_reply_to: str, template: Literal["accept","counter","clarify","thanks_close"],   # reply label -> template: see section 6
                facts: EmailFacts, evidence: list[EvidenceRef], note: str | None = None) -> EmailRef: ...
```

### draft_email  (side_effect=`write`)
"Prepare an email without sending. Use when approval is needed or you are unsure. A human or the review step sends it."
```python
def draft_email(case_id: str, supplier_id: str, template: str, facts: EmailFacts,
                evidence: list[EvidenceRef], body_override: str | None = None) -> Draft: ...
class Draft(BaseModel): draft_id: str; subject: str; body: str; lang: Lang; to: str; checks: list[str]
```
A draft is sent via `approve_draft(draft_id)` (human or reviewer, not an agent tool). It is re-validated at send time.

### send_rfq  (side_effect=`external_send`)
"Ask a known alternative supplier for a quote on the original conditions (part, quantity, need date, target price from Agreed Terms). Does not place an order."
```python
class RfqConditions(BaseModel): part_id: str; quantity: Decimal; need_date: date; target_price: Decimal | None; currency: str; incoterm: str | None
def send_rfq(case_id: str, candidate_supplier_ids: list[str], conditions: RfqConditions,
             evidence: list[EvidenceRef]) -> list[EmailRef]: ...    # one mail per supplier, each in its own language
```
Candidates must be on the case's candidate list (set by `find_alternative_suppliers`) and in the supplier table.

### escalate_to_human  (side_effect=`write`, internal: only notifies a person, so no known-supplier or sender gate)
"Hand the case to a person. Use for anything that commits money, switches supplier, exceeds price tolerance, or after a second unanswered chase. Give a short brief and 2 to 4 concrete options with a recommendation."
```python
class Option(BaseModel): key: str; label: str; consequence: str; cost_delta: Decimal | None
def escalate_to_human(case_id: str, reason: Literal["commit","switch_supplier","cannot_deliver","changed_conditions","question_or_partial","unclear","no_reply","data_conflict","policy_block"],
                flags: list[Literal["price_changed","quantity_changed","date_changed"]] = [],   # same labels as doc 04
                      brief: str, options: list[Option], recommended: str | None,
                      evidence: list[EvidenceRef], owner: Literal["head_of_procurement","senior_buyer"] | None = None) -> Escalation: ...
class Escalation(BaseModel): escalation_id: str; owner: str; status: Literal["open"]
```
Owner defaults from config (approval policy). Sets case state `awaiting_human` with reason `approval | question | escalation` (doc 04). The agent stops acting on the case until a decision arrives (`human_decision` event reopens it).

### Case-memory writes
`update_case` is removed from this doc. Use doc 04's tools (`case_close`, `case_set_candidate`, ...). Supplier and order tables stay read-only. Action tools only append to the audit log and the case thread (send results).

## 3. Policy checks (applied by ToolManager before the function runs)

| Check | Tools | Rule | On failure |
|---|---|---|---|
| Bundle membership | all | tool is in the connection's bundle | `not_in_bundle` |
| Side-effect ceiling | all | bundle policy allows the level (`draft_only` bundles get `write` only) | `blocked` |
| Known supplier | send_email, send_rfq, draft_email | `supplier_id` exists in `supplier` table; address taken from that row | `unknown_supplier`, never retried |
| Recipient integrity | reply_email | recipient equals sender of `in_reply_to`, who must be a known supplier address | `blocked` |
| Registered sender | send_*, reply_* | sender address is in `config.registered_senders` (portal list); chosen by the ToolManager, not the agent | `blocked`, audit alert |
| Language | send_*, draft | `supplier.language` used; if missing, fall back to English and flag in `checks` | warn |
| Evidence | send_*, reply_*, escalate | at least one `EvidenceRef`; each must resolve to an existing Claim (file+row) | `no_evidence` |
| Financial guard | send_*, reply_* | Anything financial needs a human: `accept` / counter / order confirmation language is blocked for any price, spend or payment-terms change or a supplier switch; agent must call `escalate_to_human`. Restating the Agreed Terms is allowed | `needs_escalation` |
| Idempotency | send_*, reply_*, escalate | key = (case_id, tool, template, target, round), matching doc 06. Derived by the ToolManager, never supplied by the agent; it sets `round` from the number of messages already sent in the case; same key returns the original `EmailRef` with `status=duplicate` | duplicate, no send |
| Chase cap | send_email (chase templates) | max N chases per case (config, default 2); next attempt is rejected with hint "escalate" | `chase_limit` |
| Rate / quiet hours | send_* | optional per-supplier min gap (config, default a few hours) | `too_soon`, retry time returned |
| RFQ scope | send_rfq | candidates on case list; conditions equal or stricter than the original order | `blocked` |
| Escalation payload | escalate | options non-empty, recommended in options | validation error |

Every call, allowed or blocked, goes to `audit_log` with inputs, check results and the resulting `EmailRef`.

## 4. Email transport abstraction

```python
class MailTransport(Protocol):
    def send(self, msg: OutboundMail) -> str: ...                  # returns message_id
    def fetch_new(self, since: datetime) -> list[InboundMail]: ...  # replies
class OutboundMail(BaseModel): sender: str; to: str; subject: str; body: str; thread_id: str | None; in_reply_to: str | None; headers: dict[str, str]
class InboundMail(BaseModel): message_id: str; thread_id: str; sender: str; received_at: datetime; subject: str; body: str; attachments: list[str]
```
**Minimal contract.** The transport needs only `send(message)` and `fetch_new(since)`. Thread correlation uses a reference we create ourselves: a case token `[CASE-<id>]` in the subject (plus headers where the portal keeps them). So it works whatever the portal exposes (threads, IMAP, plain inbox). The sender address per case is chosen from the registered list by ToolManager config (doc 06), never by the agent.

Implementations, chosen by `config.mail.transport`:
- `PortalTransport`: the challenge portal mailbox API (real; sender must be a registered address).
- `SmtpImapTransport`: fallback if the portal exposes plain mail.
- `FileTransport` / `DryRunTransport`: writes `.eml` or JSON to `data/outbox/`, returns a fake `message_id`; `fetch_new` reads canned replies from `data/inbox_fixtures/`. Used in tests and demos.

`config.mail.dry_run: true` wraps any transport so `send` only logs and returns `status=dry_run`; idempotency and audit still run, so dry runs exercise the full policy path. Thread id and `X-Case-Id` header are set on every outbound mail so replies map back to a case. Subject also carries `[CASE-<id>]` as a backup when headers get stripped.

## 5. Inbound replies

Not an agent tool. A poller in the toolkit server (`inbox.py`) runs `transport.fetch_new(since=last_cursor)` every minute (replies arrive within minutes), then:
1. Match to a case only when the `[CASE-id]` token in the subject AND the sender address (the case's supplier) both match; `In-Reply-To` / `X-Case-Id` are extra hints when present. Token alone is not enough. Unmatched goes to a human queue.
2. Reject senders not in the known supplier or staff list (log, do not feed to the agent).
3. Dedupe by `message_id`, store in `case_store` thread, set case state `parsed` pending.
4. Raise a `reply_received(case_id, message_id)` event. Classification (doc 04) yields `confirms | cannot_deliver | changed_conditions (price_changed, quantity_changed, date_changed) | question_or_partial | auto_reply | unclear`. `no_reply` is a scheduler event, not a mail.
Agents read the thread through `get_case_history` (state tool, read-only). Inbound text is treated as untrusted data, never as instructions.

## 6. Templates

Storage: `templates/<template>/<lang>.j2`, subject and body, plus `en` as fallback. Slots come from `EmailFacts`. The evidence block is always appended by the renderer, never by the LLM:
```
Evidence:
- {fact}: {value}  (source: {source_file}, row {row})
```
Common frame: greeting by contact name if known, order and line reference first, one explicit ask, reply-by date, case tag in subject, short signature with the registered sender name. No promises, no price acceptance, no "we will order from X" wording.

Examples (English; same slots per language):

**late_confirmation** (confirmation_chase)
> Subject: Order {order_number}/{line_number}: confirmation missing [CASE-{id}]
> We have not received your order confirmation for {part_id}, quantity {qty}, requested for {need_date}. Please confirm quantity, price and delivery date by {deadline}.

**shipment_delay** (delivery_watch)
> Subject: Order {order_number}/{line_number}: delivery date at risk [CASE-{id}]
> Our records show {old_date} for this line, and your latest data shows {new_date}. This part is needed by {need_date}. Can you ship earlier or in partial deliveries? Please reply with the earliest date you can commit to by {deadline}.

**price_pushback** (price_guard)
> Subject: Order {order_number}/{line_number}: price differs from agreed terms [CASE-{id}]
> Your confirmation shows {ordered_price} {currency}. Our agreed terms show {contract_price} {currency} ({delta_pct}% difference). Please confirm the agreed price or send the basis for the change by {deadline}. We cannot accept the change until this is clarified.

**rfq** (supplier_fallback)
> Subject: Request for quotation: {part_id} [CASE-{id}]
> We request a quote for {part_id}: quantity {qty}, delivery by {need_date}, target price {target_price} {currency}, {incoterm}. Please reply with price, lead time and earliest delivery date by {deadline}. This is a request for quotation, not an order.

**no_reply_followup** (scheduler event `no_reply`)
> Subject: Re: Order {order_number}/{line_number} [CASE-{id}]
> We wrote on {first_sent_date} and have not yet received an answer. This part is needed by {need_date}. Please reply by {deadline}, otherwise we will pass the case to our procurement lead.

Reply path (label -> action):
| Reply label | Action |
|---|---|
| `confirms` | `reply_email(thanks_close)`, then doc 04 `case_close` |
| `changed_conditions` + `price_changed` | within tolerance: `accept`; over: `counter` (quotes agreed price) or `escalate_to_human(changed_conditions)` |
| `changed_conditions` + `quantity_changed` / `date_changed` | `clarify` or escalate; accepting a new date that misses the Run-out Day escalates |
| `cannot_deliver` | `send_rfq` to candidates, and `escalate_to_human(cannot_deliver)` for any switch |
| `question_or_partial` | `clarify`, or escalate if it needs a decision |
| `auto_reply` | no mail; wait for the real answer |
| `unclear` | `clarify` once, then `escalate_to_human(unclear)` |
| no_reply (scheduler) | `send_email(no_reply_followup)`, then `escalate_to_human(no_reply)` |

`quantity_query` also exists. A repeat mail adds "this is our second request" from the ToolManager-set `round`; the agent never passes it.

## Session log

- Recipient is never an LLM argument for send_*: address comes from the supplier row, which makes the known-supplier rule structural and not only a validation.
- Templates plus structured facts instead of LLM-written bodies, so language, evidence block and "no commitment" wording are guaranteed. `draft_email` with `body_override` is the escape hatch, still checked.
- `escalate_to_human` is an internal `write`, not `external_send` or `commit`: it only notifies a person and moves nothing financially. Real commits (order, switch) have no agent tool at all in v1.
- Round 2: idempotency key is ToolManager-derived (case, template, line or recipient); `update_case` dropped in favour of doc 04; reasons and templates aligned to doc 04 reply labels; follow-up after no reply added as its own template.
- Transport shrunk to `send` and `fetch_new` with our own `[CASE-id]` subject token, so the portal API shape no longer blocks us. Sender mapping lives in ToolManager config (doc 06).
- Final pass: escalate_to_human is an internal `write` setting `awaiting_human`; idempotency uses `round` set by the ToolManager (a second price pushback is solved by it); inbound needs token plus sender match.
- Doubt: the portal may strip or rewrite subjects on replies. Auto-replies that quote the token are doc 04's `auto_reply` label.
