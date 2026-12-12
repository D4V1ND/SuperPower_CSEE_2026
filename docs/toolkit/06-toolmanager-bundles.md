# 06 ToolManager and bundles (round 2)

Builds on `docs/toolkit/README.md` sections 9-11 and docs 01-05, 07. Vocabulary follows `CONTEXT.md`.
Status: `[draft]`. The ToolManager is deterministic code, no LLM.
## 1. Role and ownership

```
Registry (doc 05)        bundles.yaml          policy section of bundles.yaml + customer config
        \                    |                    /
         +------------- ToolManager -------------+
            get_bundle()  combine()  switch()  call()
                ^                                ^
   agent factory / MCP server (doc 07)     agent: only via call()
```

- The registry holds tools only. `bundles.yaml` holds bundles only. The manager joins them.
- Owned here: the **financial rule** and the **supplier-switch rule**. **Financial rule (decided):** anything financially related always needs a human. That means accepting or countering a price, a quantity change that changes spend, payment terms, a new order, a supplier switch, or any commitment. No auto-accept limits exist. The agent may only restate the Agreed Terms and ask the supplier to confirm them (no new number offered), chase dates, and draft for a human. Any change of supplier is a `commit`, only a human closes it.
- Not owned here: **check tolerances** (doc 02, `config/judgment.yaml`), tool schemas (doc 05), case states and reply labels (doc 04), email templates and per-tool checks (doc 03).
- Side-effect levels are doc 05's: `read < write < external_send < commit`. (Doc 03 still writes `send`: to align.) Other limits (chase and RFQ caps) are placeholders.

## 2. Bundle config format

```yaml
<bundle_name>:
  description: >     # situation, what the agent can do, what it cannot do
  state: [..]  judgment: [..]  action: [..]  memory: [..]     # tool names per layer
  policy:
    max_side_effect: external_send   # ceiling: write (drafts, case notes) | external_send
    commit: escalate                 # always: commits go to escalate_to_human
    financial: human                 # always: any price, spend or commitment change needs a human (no numeric auto-accept)
    max_chases_per_case: 2           # matches doc 03 chase cap
triggers: {line_stopper_unconfirmed: confirmation_chase, ...}   # section 6
```

### v1 bundles

```yaml
confirmation_chase:
  description: >
    An Order Line has no Order Confirmation or the confirmation is late (typical Line Stopper
    start). Read the line, Agreed Terms and supplier, check whether the need date is reachable,
    email the known supplier, schedule a follow-up. Cannot change price or quantity, cannot
    contact other suppliers, cannot commit.
  state: [get_order_line, get_agreed_terms, get_supplier]
  judgment: [check_deadline_risk]
  action: [send_email, reply_email, escalate_to_human]
  memory: [case_get, get_case_history, case_update, case_add_question, schedule_followup, cancel_followup, audit_note]
  policy: {max_side_effect: external_send, commit: escalate, max_chases_per_case: 2}

delivery_watch:
  description: >
    A Shipment slips or a promised date falls after the Part's Run-out Day. Compare new arrival
    to stock and run-out; accept, ask for partial or faster delivery, or escalate. Cannot change
    price or order, cannot contact other suppliers.
  state: [get_order_line, get_shipments, get_run_out, get_stock, get_supplier]
  judgment: [check_deadline_risk, compute_shortage_runway]
  action: [send_email, reply_email, escalate_to_human]
  memory: [case_get, case_update, case_add_question, schedule_followup, cancel_followup, audit_note]
  policy: {max_side_effect: external_send, commit: escalate, max_chases_per_case: 2}

price_guard:
  description: >
    An order or confirmation price differs from the Agreed Terms. Verify the difference, then
    restate the Agreed Terms to the supplier, then escalate to a human for any accept or counter (financial rule).
    Can read orders and terms, email the known supplier, escalate. Cannot place orders or switch
    supplier.
  state: [get_agreed_terms, get_order_line, get_price_history, get_supplier]
  judgment: [check_price, evaluate_offer]
  action: [draft_email, send_email, reply_email, escalate_to_human]
  memory: [case_get, case_update, case_add_question, schedule_followup, cancel_followup, audit_note]
  policy: {max_side_effect: external_send, commit: escalate, financial: human, max_chases_per_case: 2}

quantity_guard:
  description: >
    Confirmed or delivered quantity differs from the order. Compare ordered, confirmed, received
    and minimum order; accept, ask for the rest, or escalate. Cannot change price, cannot contact
    other suppliers.
  state: [get_order_line, get_receipts, get_run_out, get_agreed_terms, get_supplier]
  judgment: [check_quantity, evaluate_offer]
  action: [send_email, reply_email, escalate_to_human]
  memory: [case_get, case_update, case_add_question, schedule_followup, cancel_followup, audit_note]
  policy: {max_side_effect: external_send, commit: escalate, financial: human, max_chases_per_case: 2}

supplier_fallback:
  description: >
    The supplier cannot deliver. Find known alternative suppliers, attach them to the case, send
    them an RFQ with the original conditions, evaluate offers, escalate the choice. Only suppliers
    in the supplier table. Placing an order or switching supplier is a commit: escalate_to_human.
  state: [get_bom_and_plan, get_run_out, get_agreed_terms, list_known_suppliers, find_alternative_suppliers]
  judgment: [evaluate_offer, compute_shortage_runway]
  action: [send_rfq, escalate_to_human]
  memory: [case_get, case_update, case_add_question, case_attach_candidates, case_set_candidate,
           schedule_followup, cancel_followup, audit_note]
  policy: {max_side_effect: external_send, commit: escalate, max_rfqs_per_case: 5}

data_check:
  description: >
    Our systems disagree (order vs receipts vs stock, or a Conflict on one fact). Find which
    Claim is right, write the finding to the case, escalate if a person must decide. Sends no
    email to suppliers.
  state: [get_order_line, get_receipts, get_stock, get_conflicts]
  judgment: [check_quantity]
  action: [escalate_to_human]
  memory: [case_get, case_update, case_add_question, audit_note]
  policy: {max_side_effect: write, commit: escalate}   # no external mail; escalate_to_human is an internal write
```

Note: `escalate_to_human` is an internal `write`, so `data_check` allows it with no exception. Case-memory tools are `write` or `read` (doc 04). Escalation and approval both use case state `awaiting_human` with a reason (`approval | question | escalation`).

## 3. ToolManager API (contract with docs 05 and 07)

```python
class ToolManager:
    def __init__(self, registry, bundles_cfg, claims_db, case_db, config, clock=...): ...

    def get_bundle(self, name_or_combo: str | list[str]) -> Bundle:
        """'price_guard' or 'price_guard+supplier_fallback' or a list. Resolves tools via the
        registry (unknown tool = startup error), orders layers state/judgment/action/memory."""

    def combine(self, names: list[str]) -> Bundle: ...        # section 4; get_bundle delegates

    def switch(self, case: CaseView, classification: dict | None, event: str | None) -> str | None:
        """Next bundle name or None (no change). Pure lookup, section 6."""

    def call(self, bundle: str, tool: str, args: dict, case_id: str, agent_id: str) -> dict:
        """Gate pipeline (section 5) then Tool.call(ctx, args). Never raises."""

@dataclass(frozen=True)
class ToolSpec:                      # what doc 07 iterates
    name: str; layer: str; side_effect: str; description: str
    input_schema: dict; output_schema: dict      # Tool.input_schema(), output_model.model_json_schema()
    def to_mcp(self) -> dict: ...                # = Tool.to_mcp() (doc 05)

@dataclass(frozen=True)
class Bundle:
    name: str; description: str; tools: list[ToolSpec]; policy: dict; sources: tuple[str, ...]
    def schemas(self) -> dict[str, dict]:        # for doc 07: {tool: {"input":..., "output":...}}
        return {t.name: {"input": t.input_schema, "output": t.output_schema} for t in self.tools}
    def names(self) -> set[str]: ...

# call(), the whole pipeline in one place
def call(self, bundle, tool, args, case_id, agent_id):
    b = self._resolve(bundle); t = self.registry.get(tool)       # NOT_FOUND -> error dict
    ctx = ToolContext(case_id=case_id, claims_db=self.ro, case_db=self.cases, config=self.cfg, now=self.clock)
    key = self.idempotency_key(case_id, tool, args)              # None for read tools
    for gate in self.gates:                                      # fixed order, section 5
        v = gate(GateCtx(b, t, args, ctx, agent_id, key))        # Allow | Block(code, hint) | Approval(approver)
        if v.final:  return self.audit.write(ctx, b, t, args, v) # block, approval, or dedup (cached result)
    out = t.call(ctx, args)                                      # doc 05: {"ok":..., "result"|error}
    self.audit.write(ctx, b, t, args, out, key); return out
```

Return shape is doc 05's: `{"ok": true, "result": ...}` or `{"ok": false, "error": <ErrorCode>, "message", "retryable", "hint"}` plus `"gate": "<name>"` on gate failures. Mapping: bundle membership and side-effect gates -> `not_allowed`; unknown supplier -> `unknown_supplier`; approval -> `needs_approval`; schema errors -> `invalid_input`. A dedup hit returns the stored `result` with `"deduplicated": true`. Doc 07 maps these to its MCP errors. Per-tool JSON schemas for doc 07 come from `Bundle.schemas()` and `ToolSpec.to_mcp()`.

## 4. How combine merges

| Part | Rule |
|---|---|
| Read layers (state, judgment, memory) | **Union**, de-duplicated, first-seen order. |
| Action layer | **Union** of tools, then each tool is kept only if its `side_effect` is at or below the merged ceiling. So `draft_email` (write) survives in `price_guard+supplier_fallback`. |
| `max_side_effect` | **Strictest** (lowest) of the sources. `commit` stays `escalate`. |
| Numeric limits (`max_*`) | **Strictest** (smallest). A limit set in only one source applies to the whole combined bundle. |
| Description | `"Combined bundle: A + B."`, then each source description in order, then `"Order of work: A first, then B if A cannot resolve it."` Deterministic template. |
| Name | Sources joined by `+`, canonical order from `bundles.yaml` so the name is stable. |

Rule of thumb: combining adds tools to look at and to act with, never loosens a gate. Example: `price_guard` (financial: human, drafts) + `data_check` (ceiling `write`) gives ceiling `write`, so `send_email` is dropped; `draft_email` stays. If a combination is common and needs its own policy, add a named entry in YAML (a named bundle beats a computed one).

## 5. Policy gate pipeline for call()

Fixed order, structural checks first. First failing gate stops the call; every outcome is audited (by the manager, never by the agent).

| # | Gate | Checks | On failure |
|---|---|---|---|
| 1 | Bundle membership | `tool` is in `bundle.names()` (and `case_id` matches the connection) | `not_allowed` |
| 2 | Side-effect level | `tool.side_effect <= policy.max_side_effect`; `commit` tools never run. Supplier switch or order placement (e.g. `case_update` closing with `alternative_supplier_committed`) is rejected here: use `escalate_to_human`. | `not_allowed` |
| 3 | Known-supplier check | For `send_email`, `draft_email`: `supplier_id` in `supplier` table; for `send_rfq`: each id in table **and** on the case candidate list; for `reply_email`: recipient is the sender of `in_reply_to`, a known supplier. Address always from the table. | `unknown_supplier`, no retry |
| 4 | Registered-sender check | Sender is chosen by the manager from `config.registered_senders`; if none valid, block. Only for `external_send` tools. | `not_allowed`, audit alert |
| 5 | Financial rule and caps | Any price or spend change (price delta, quantity change that alters spend, payment terms, new order, supplier switch) blocks accept or counter language and requires `escalate_to_human`; restating the Agreed Terms is allowed. Also chase cap, RFQ cap, evidence present (doc 03 checks). | `needs_approval` / hint "escalate" |
| 6 | Idempotency | Key (below) already done: return stored result, send nothing, `deduplicated: true`. | cached result |
| 7 | Audit log | Written before and after (`audit_write`, doc 04): inputs, gate verdicts, output, bundle, `agent_id`, key. If the write fails, the call fails. | call fails |

Gates 3-6 apply to write/send tools only; read tools pass 1, 2, 7. Idempotency key (derived here, never supplied by the agent): `sha256(case_id | tool | template | target | round)`, where `target` is `order_number/line_number` for mail tools and the sorted recipient ids for `send_rfq`, and `round` is the number of messages already sent in the case (set by the manager) so a real follow-up is a new key. Facts are not hashed, so a reworded retry still dedups. Tools receive it as `ctx.idempotency_key` (doc 05).

## 6. Trigger to bundle, and mid-case switch

### Trigger mapping (case `trigger_type` from doc 04, set by the Supplier Chaser)

| `trigger_type` | Start bundle |
|---|---|
| `line_stopper`, no `promised_date` | `confirmation_chase` |
| `line_stopper`, confirmed but arrival after Run-out Day | `delivery_watch` |
| `late_confirmation` | `confirmation_chase` |
| `shipment_delay` | `delivery_watch` |
| `price_diff` / `qty_diff` | `price_guard` / `quantity_guard` |
| `data_mismatch` | `data_check` |

Stored in the `triggers:` section of `bundles.yaml`. The factory writes the chosen name to `case.bundle`.

### Switch from the classification (doc 04 section 7) and scheduler events

`switch()` reads the stored `message.classification` (the agent cannot change it) and returns a bundle or `None`:

| Input | Result |
|---|---|
| `confirms` (and code-verified, doc 04) | `None`: agent closes the case with `case_update` |
| `cannot_deliver` | `supplier_fallback` (state `sourcing`) |
| `changed_conditions` + flags | `price_changed` (increases only, doc 04; a decrease does not switch) -> `price_guard`; `quantity_changed` -> `quantity_guard`; `date_changed` -> `delivery_watch`. Several flags -> `combine` in that order. No flag set -> stay. |
| `question_or_partial` | stay: the agent answers with `reply_email` or escalates |
| `auto_reply` | stay: the scheduler reschedules after the return date |
| `unclear`, `needs_human`, confidence under threshold | stay, case goes to `awaiting_human` (doc 04) |
| event `no_reply` (scheduler, not a label) | stay: follow-up wake with the same bundle; after `max_chases_per_case` the scheduler escalates itself, no agent run |

Rules: case memory is kept and `case.bundle` is updated; same bundle as current means no switch; the switch is audited with the label and flags; max 3 switches per case, then escalate. MCP: a switch means a reconnect with the new bundle (doc 07); idempotency keys are per case, so nothing repeats.

## 7. Tool inventory by bundle (check against docs 01-04)

Every name used above, checked against the specs. Layer in brackets.

| Doc | Names found and used |
|---|---|
| 01 state | get_order_line, get_agreed_terms, get_supplier, list_known_suppliers, find_alternative_suppliers, get_shipments, get_receipts, get_stock, get_run_out, get_bom_and_plan, get_conflicts, get_price_history (`list_open_order_lines` exists, used by the chaser, in no bundle) |
| 02 judgment | check_deadline_risk, check_quantity, check_price, compute_shortage_runway, evaluate_offer |
| 03 action | send_email, reply_email, draft_email, send_rfq, escalate_to_human |
| 04 memory | case_get, case_update, case_add_question, case_attach_candidates, case_set_candidate, schedule_followup, cancel_followup, audit_note, get_case_history (earlier cases; used in `confirmation_chase`) |

Result: every name resolves. Note:
1. `case_store`, `audit_log` (docs/toolkit/README.md) are not tools: `audit_log` is manager-written, only `audit_note` is agent-facing.

## 8. Test plan

Unit tests, no LLM or network; fresh `Registry()` with fake tools plus the real `bundles.yaml`.

1. **Inventory**: every tool in every bundle exists in the real registry every bundle has a description; unknown names fail at `get_bundle`.
2. **get_bundle / schemas**: tools ordered by layer; `schemas()` has an input and output schema per tool; names stable across calls.
3. **combine**: union of read layers; `price_guard+supplier_fallback` keeps `draft_email`; `price_guard+data_check` drops `send_email`; smallest numeric limit wins; order of arguments does not change the tool set.
4. **Gates, one test each**: tool outside bundle; `commit` close of a case; unknown supplier; RFQ to non-candidate; unregistered sender; any price delta, however small, blocks accept language and requires `escalate_to_human`; chase cap; second identical `send_email` sends once with `deduplicated`; blocked call still audited.
5. **Gate order**: a call failing gates 1 and 3 reports gate 1.
6. **switch**: each classification row of section 6; `cannot_deliver` -> `supplier_fallback`; flags price+date -> combined; `no_reply` -> stay; 4th switch escalates.
7. **Idempotency key**: same case/template/line same key; new `followup_attempts` new key; agent cannot pass a key.
8. **Vertical slice**: Line Stopper without confirmation -> `confirmation_chase` -> `get_order_line` -> `send_email` -> classified `changed_conditions` with `price_changed` -> `price_guard`, case history intact.

## Session log

- Combine now follows the orchestrator rule: union for read layers and action tools, strictest for the side-effect ceiling and numeric limits. A tool is dropped only if it exceeds the merged ceiling. Policy uses a ceiling (`max_side_effect`) instead of my old list of verbs, to match doc 03's "ceiling" and doc 05's levels.
- Idempotency key is derived in the manager from (case_id, tool, template, target, round), `round` = messages already sent in the case; the agent never supplies one. Facts are left out of the hash.
- After re-reading docs 01-05 the inventory resolves fully. Wording drift between docs 03, 04 and 05 was fixed in the final pass (`external_send`, one `awaiting_human` state with a reason).
- `escalate_to_human` is an internal `write`, so `data_check` needs no ceiling exception. A price decrease does not set `price_changed`, so it never switches to `price_guard`.
- Decided: anything financial always needs a human (no numeric auto-accept limits). Chase cap (2) and RFQ cap (5) stay as placeholders; per-customer overrides live in config, not code.
