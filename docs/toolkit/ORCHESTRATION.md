# Orchestration log

Orchestrator: manager of one agent per toolkit topic. Flow: round 1 (draft) -> orchestrator feedback -> round 2 (revise).
Each agent owns one file in this folder and writes only to it. Every session is logged here.

| # | Topic | File | Round 1 | Feedback | Round 2 |
|---|---|---|---|---|---|
| 1 | State tools | `01-state-tools.md` | done | sent | done |
| 2 | Judgment tools | `02-judgment-tools.md` | done | sent | done |
| 3 | Action tools and policy | `03-action-tools.md` | done | sent | done |
| 4 | Case memory | `04-case-memory.md` | done | sent | done |
| 5 | Tool anatomy and registry | `05-tool-anatomy-registry.md` | done | sent | done |
| 6 | ToolManager and bundles | `06-toolmanager-bundles.md` | done | sent | done |
| 7 | MCP server | `07-mcp-server.md` | done | sent | done |

## Sessions

### Round 1: agent 5 (tool anatomy and registry), done
Wrote ToolError and ToolContext, the Tool dataclass, the @tool decorator, MCP and OpenAI schema output, the Registry with tests, and two worked examples. Adds `pydantic>=2` as a dependency (requirements.txt not edited).
Open questions: (1) idempotency key for send_email chosen by the agent or derived by the ToolManager from (case_id, template, recipient)? (2) OpenAI strict function mode, and global registry vs explicit `build_registry()`?

### Round 1: agent 3 (action tools), done
Six tools with typed signatures and side_effect levels, policy-check table, MailTransport abstraction with dry-run, inbound poller, four templates. `send_*` takes no `to`: the address comes from the supplier row. Bodies come from templates plus structured facts; the renderer appends the evidence block. Idempotency key and chase cap are enforced in the ToolManager.
Open questions: (1) does the portal mailbox expose a fetch endpoint and thread ids, or only SMTP/IMAP? (2) which registered sender per case or buyer, and who owns that mapping (assumed ToolManager config)?
Cross-check for round 2: agent 5 asks whether the agent or the ToolManager derives the idempotency key; agent 3 already says ToolManager. Settle as: ToolManager derives it.

### Round 1: agent 6 (ToolManager and bundles), done
YAML format with all six v1 bundles, ToolManager API skeleton (bundle, combine, switch, execute), strictest-policy-wins combine rule, 7-gate execute() pipeline, trigger and reply-label to bundle tables, 7-point test plan.
Open questions: (1) combine intersects side effects, so price_guard+supplier_fallback loses draft_email: acceptable, or union for read layers and strict for side effects? (2) who owns the reply-classifier label set? Assumed: confirms_as_agreed, cannot_deliver, changed_price, changed_quantity, changed_date, data_conflict, no_reply, unclear. Agents 3 and 4 must match. Approval limits (5% price, 10% quantity) are placeholders pending Dr. Vogt and Felix Brunner.
Orchestrator decision for round 2: union for read layers (state, judgment, memory), strictest for action side effects; label set is owned by agent 4 (case memory) and the other agents conform to it.

### Round 1: agent 7 (MCP server), done
Streamable HTTP transport (stdio only as smoke test); bundle in the URL path, case_id in the `X-Case-Id` header, one MCP app per bundle; result and error mapping; reconnect for mid-case bundle switch; Agents SDK connection sketch; demo with JSONL session logs; in-process fallback.
Verified in docs: OpenAI Agents SDK MCP API (`MCPServerStreamableHttp`, `create_static_tool_filter`, `invalidate_tools_cache`). Not verified: FastMCP, `streamable_http_app`, low-level handlers, request-context access in the `mcp` SDK. `mcp` is not installed and not in requirements.txt.
Open questions: (1) docs 05 and 06 must expose `get_bundle`, `call(bundle, tool, args, case_id, agent_id)` and a JSON schema per tool. (2) which `mcp` API do we pin (`MCPServer` vs 1.x `FastMCP`)? Per-request headers and path access decide one app per bundle vs one server.

### Round 1: agent 4 (case memory), done
Case and Message model, six-state machine (opened, awaiting_reply, reply_received, sourcing, awaiting_human, closed), SQLite schema in a separate `data/cases.sqlite`, 8 agent tools plus system-only `case_open`, `case_append_inbound`, `followup_tick`, `audit_write`, scheduler wake semantics, audit record format, reply classification schema.
Decisions: `no_reply` is a scheduler event, not a classifier label. `confirms` closes a case only if code confirms date, quantity and price match the terms within tolerance.
Open questions: (1) is the strict deterministic check acceptable to buyers (a date one day late becomes changed_conditions)? Should a draft awaiting approval be its own state? (2) where do business-hours and timezone calendars come from for follow-up `due_at`, and how is one supplier mail covering several order lines split across cases?
Cross-check: agent 6 assumed a `no_reply` label; agent 4 makes it a scheduler event. Round 2: agent 6 conforms to agent 4.

### Round 1: agent 1 (state tools), done
Twelve state tool specs (prompt-style descriptions, Pydantic I/O, SQLite notes), the six per-escalation views, a gap table G1-G9 with fixes. About 270 lines (over target).
Key finding: `claims.sqlite` holds raw Claims. "Newest wins" and Cancellation Line netting only run inside `radar.py`; only `run_out` and `conflicts` are persisted, and `run_out.next_arrival` is a free-text string. Proposal: a shared `resolve.py` plus `order_state` and `shipment_state` tables.
Open questions: (1) will the data-factory owner persist resolved tables, or do tools recompute per call? (2) where does Order Confirmation and Supplier Notice data come from? Neither has a table, so "missing confirmation" can only be inferred from `promised_date IS NULL`.
Round 2 impact: agents 2, 3 and 6 must read resolved values (order_state, shipment_state), not raw Claims.

### Round 1: agent 2 (judgment tools), done
Five tools with LLM descriptions, types, step logic, config keys and edge cases; shared verdict enums; evaluate_offer returns fit per dimension, overall fit, action (ACCEPT, COUNTER, REJECT, ESCALATE) and score; a quote from another supplier never gets ACCEPT (switching is a commit).
Open questions: (1) radar.py needs a what-if `run_out_with`, an exposed workdays helper and net ordered quantity. (2) Order Confirmation quantity has no table; who owns the auto-accept limit and supplier-switch rule?

## Orchestrator cross-check after round 1
Found by comparing the seven files:
1. Tool names: doc 06 used names that do not exist in 01-04 (`case_store`, `reply_class`, `get_case_history` unowned, `find_alternative_suppliers` unspecified).
2. Reply labels: doc 04 (`confirms | cannot_deliver | changed_conditions + flags | question_or_partial | auto_reply | unclear`) differs from doc 06 (`changed_price`, `changed_quantity`, `changed_date`, `no_reply`).
3. Data: doc 01 found that tools cannot read raw Claims (newest-wins and cancellation netting live only in radar.py).
4. Overlap: `update_case` (doc 03) vs the case tools in doc 04.

## Round 2: feedback sent (decisions)
- D1 Resolved data: assume `resolve.py` plus `order_state`, `shipment_state` and a proposed `order_confirmation` table. Tools read those only. Needs the data factory owner to agree.
- D2 Reply labels: doc 04 owns them. `no_reply` is a scheduler event. `changed_conditions` carries flags price_changed, quantity_changed, date_changed.
- D3 Tool names: doc 04 owns case tools incl. `get_case_history`; doc 01 specifies `find_alternative_suppliers`; doc 03 drops `update_case`; doc 06 checks every bundle tool exists.
- D4 Idempotency key is derived by the ToolManager from (case_id, template, order line or recipient).
- D5 Ownership: tolerances in judgment config (02); approval limits and supplier-switch rule in ToolManager policy (06).
- D6 Combine: union for read layers, strictest for actions.
- D7 Interfaces: registry get/list/schema_for (05); ToolManager get_bundle and call(bundle, tool, args, case_id, agent_id) (06); MCP server written against both (07). Explicit `build_registry()`, no strict function mode in v1.
- D8 MCP: verify the `mcp` SDK API; consider case_id in the URL path; keep in-process path first-class; JSONL session log plus a tail viewer.

### Round 2: agent 2 (judgment tools), done
Added an Ownership section (tolerances in judgment config; auto-accept limit and supplier-switch rule moved to ToolManager policy, doc 06). `evaluate_offer.action` is now a recommendation only; `auto_accept_limit` removed from config. Added 'Required from the data factory' (workdays, net_ordered, run_out_with, as_of, order_state and order_confirmation reads) and a table mapping verdicts to doc 04's flags. Now 264 lines.
Doubts: BELOW_CONTRACT (cheaper price) sets `price_changed`; doc 04 may want a separate flag. `run_out_with` is assumed to handle several deliveries, unverified.
Orchestrator note: a cheaper price should not open a price_guard case. Decision for final pass: doc 04 keeps `price_changed` only for increases; a decrease is logged as info and does not switch bundles. Ask agent 4 to confirm in its flag definition.

### Round 2: agent 3 (action tools), done
ToolManager derives the idempotency key from (case_id, template, order line or recipient). `update_case` removed (points to doc 04 case tools). `escalate_to_human` reasons and flags use doc 04's labels. Added `no_reply_followup` template and a reply-label to action table. Transport contract reduced to `send` and `fetch_new`, matched on our own `[CASE-id]` subject token. Sender mapping is ToolManager config (doc 06).
Doubts: the portal may rewrite subjects, and auto-replies that quote the token could fool matching, so doc 04's `auto_reply` label must catch them. Because the key lacks facts, a second price pushback on the same line needs its own template or a `chase_round` field (for doc 05).
Orchestrator decision for final pass: add `chase_round` (int, set by the ToolManager from the case's sent-message count) to the idempotency key. Matching should use token plus sender address, not token alone.

### Round 2: agent 1 (state tools), done
All tools read resolved tables only. New 'Required from the data factory' section with exact columns for order_state, shipment_state, run_out, conflicts, resolved views, and the proposed order_confirmation table (confirmed_date/qty/price, source_file/row) with a degraded mode (promised_date IS NULL, confirmed qty and price None). `get_case_history` dropped (doc 04). `find_alternative_suppliers` specified (terms, past orders, same-product Parts; failing supplier excluded). About 235 lines.
Doubts: same-product ranking is weak without a part category; docs 02 and 03 must handle due_basis with and without "confirmed". Nothing tested against a real claims.sqlite.

### Round 2: agent 4 (case memory), done
Canonical 'Reply labels' table at the top (no_reply scheduler-only). Configurable confirms tolerance (default date 0 days; qty and price from doc 02); within tolerance but not exact closes with outcome_note and audit record. New state `awaiting_approval` (return_state, pending_action). Multi-line mails: one classifier result per order line, fan out per open case (UNIQUE(case_id, channel_msg_id)), ambiguous lines to question_or_partial. Business hours as plain config. `get_case_history` added. 246 lines.
Doubts: two pause states (awaiting_approval, awaiting_human) may confuse the UI and could merge with a reason field; one mail updating several cases wakes several agents on one thread, needs serialising per supplier or thread.
Orchestrator decisions for final pass: merge the two pause states into `awaiting_human` with `reason` (approval | question | escalation) to keep the state machine small; serialise by supplier thread (one agent run per thread at a time); `price_changed` covers increases only, a decrease is logged as info.

### Round 2: agent 5 (tool anatomy and registry), done
`idempotency_key` removed from agent input, now a ToolContext field set by the manager. `@tool` is pure metadata (sets fn.tool, registers nothing); explicit `build_registry()`, no global DEFAULT. Added `approval` (none | recommend | required) to Tool and @tool. Fields use Annotated Field(description=...). Decision stated: no strict function mode in v1, Pydantic validation in Tool.call. New section 6 holds the signatures for docs 06 and 07.
Doubts: key derivation must tell a legitimate follow-up from a duplicate; whether config may tighten `approval` per customer is unconfirmed; `build_registry()` silently misses a tool left out of its module list.
Orchestrator decisions for final pass: the key includes `chase_round` (ToolManager sets it from the case's sent-message count); config may tighten approval per customer but never loosen it below the tool default; add a registry test that every `@tool` function in the tool modules is registered (fail on missing).

### Round 2: agent 7 (MCP server), done
Checked the `mcp` v2 docs (py.sdk.modelcontextprotocol.io): handlers can read `ctx.headers` but the docs call them non-identity, and the request path is not readable. Decision: bundle and case_id both in the URL (`/bundles/{b}/cases/{c}/mcp`), one app per (bundle, case) behind a single dispatcher in one process. Pins: `mcp>=2.3.0,<3`, `openai-agents>=0.27`, `uvicorn`, Python 3.11+. Section 'Dependencies on docs 05 and 06' with exact signatures. Demo runs in-process by default, `--transport mcp` as a flag. JSONL session log (ts, agent_id, case_id, bundle, tool, args, result_summary, status) written by the runner, plus `python -m toolkit.tail_sessions`.
Doubts: three things need a spike before building: `stateless_http`, passing explicit JSON schemas to `MCPServer`, serving a low-level `Server` over HTTP. Per-case apps need eviction. `FunctionTool` and run-hook names must be checked against the installed `openai-agents`.
Orchestrator note: version pins come from docs read by the agent, not from an install. Treat them as unverified until `pip install` and a smoke test succeed. First task in the build: a 30-minute spike for the three doubts.

### Round 2: agent 6 (ToolManager and bundles), done
Combine rule: union for read layers and action tools; strictest side-effect ceiling and numeric limits (draft_email survives price_guard+supplier_fallback). `switch()` follows doc 04 labels and flags. Contract matches 05 and 07: `get_bundle(name_or_combo)`, `call(bundle, tool, args, case_id, agent_id)`, `Bundle.schemas()`, `ToolSpec.to_mcp()`. Idempotency key derived from (case_id, tool, template, target, round). Added 'Tool inventory by bundle'.
It reported five mismatches in docs 01-04. I re-checked with grep: three were already fixed by the other agents in round 2 (find_alternative_suppliers now in 01, update_case gone from 03, idempotency_key moved to ToolContext in 05). Still real: state name `escalated` (03) vs `awaiting_human` (04), the two pause states in 04, escalate_to_human's side-effect level, `chase_round` vs `round`.

## Final pass (orchestrator decisions, sent to agents 2, 3, 4, 6)
- Pause states merged: one `awaiting_human` with reason (approval | question | escalation).
- `escalate_to_human` is an internal write, not `external_send`; no exception to the ceiling.
- Key field is `round`, set by the ToolManager from the number of messages already sent in the case.
- Inbound matching needs token plus sender address; quoted auto-replies are the `auto_reply` label.
- Serialise agent runs per supplier thread.
- `price_changed` only for increases; decreases are an info note and switch no bundle.
- Doc 06 refreshes its inventory-mismatch list and Session log against the current docs.
- Doc 02 trimmed to 250 lines.

### Final pass: agent 4 (case memory), done
One `awaiting_human` state with `reason` (approval, question, escalation), `return_state`, `pending_action`; `awaiting_approval` is gone from the file. Per-(supplier, thread) run lock with queued fan-out cases. `price_changed` for increases only. `case_get` vs `get_case_history` explained. 249 lines.
Doubt: the human inbox must filter by `reason`, since approvals and escalations go to different people (to settle with Dr. Vogt and Felix Brunner).

### Final pass: agent 3 (action tools), done
`escalate_to_human` is an internal `write` with no supplier or sender gate; it sets `awaiting_human` with reason approval, question or escalation. `chase_round` replaced by the ToolManager-set `round` in the key (case_id, tool, template, target, round). Inbound matching needs token and sender address; quoted-token auto-replies go to doc 04's `auto_reply`.
Doubt: the portal may rewrite subjects on replies. Test with one real reply early.

### Final pass: agent 2 (judgment tools), done
Trimmed to 240 lines (open questions section removed, session log merged). `BELOW_CONTRACT` sets no flag; only `ABOVE_TOLERANCE` and `CURRENCY_MISMATCH` set `price_changed`. `evaluate_offer` still scores a cheaper offer as `BETTER_OR_EQUAL`.

### Final pass: agent 6 (ToolManager and bundles), done
`find_alternative_suppliers` is in `supplier_fallback`'s state layer, `get_case_history` in `confirmation_chase`, every tool named in a bundle resolves to docs 01-04. `escalate_to_human` is an internal write, no ceiling exception. Policy uses a `max_side_effect` ceiling.
Agent 6 reported drift in docs 03 and 04; part of it was already fixed by those agents' own final pass. The rest the orchestrator fixed directly: doc 03 used side effect `send` instead of `external_send` and still called `escalate_to_human` a `send` level; stale notes in doc 06 about it were removed.

## Status
All seven topics: round 1, feedback, round 2, final pass done. Final grep check: no `escalated` or `awaiting_approval` left in docs 03-06; side-effect names consistent (`read < write < external_send < commit`).

## Needs a human decision
1. Data factory: add `resolve.py`, `order_state`, `shipment_state` and an `order_confirmation` table (docs 01 and 02 depend on it), or have tools recompute per call.
2. Approval limits (5% price, 10% quantity, 2 chases, 5 RFQs) are placeholders: ask Dr. Vogt and Felix Brunner. Also who receives approvals vs escalations.
3. MCP spike (about 30 minutes): `stateless_http`, explicit JSON schemas on `MCPServer`, low-level `Server` over HTTP; confirm package pins by installing.
4. Test early: does the portal rewrite subjects on replies (breaks the `[CASE-id]` token)?
5. radar.py needs `run_out_with`, a workdays helper and net ordered quantity exposed (doc 02).

## Decision from the user: financial rule
Anything financially related always needs a human in the loop. No numeric auto-accept limits (the 5% price and 10% quantity placeholders are removed). Applied in:
- doc 06: policy key `financial: human` replaces `max_price_delta_pct` and `max_qty_delta_pct`; gate 5 is now the financial rule; test: any price delta blocks accept language.
- doc 03: commit guard became a financial guard; restating the Agreed Terms is allowed, accept or counter language is not.
- doc 02: tolerances only detect and flag differences; they never allow acceptance.
- doc 04: a confirmation closes a case only if price and quantity match exactly; only the date has a tolerance.
Still placeholders: chase cap (2) and RFQ cap (5). Still open: who receives approvals vs escalations.

# Build phase (branch `toolkit-implementation`, option 2: fresh `toolkit/` package)
Five build agents, see `BUILD_PLAN.md`. Ownership: 1 core, 2 manager, 3 data tools, 4 cases and actions, 5 MCP and demo.

### Build round 1: agent 1 (core), done
`toolkit/__init__.py`, `core.py`, `config.py`, `config/acme.yaml`, `transport.py`, `tests/toolkit/test_core.py` (12 passed). `ToolContext(case_id, claims_db, case_db, config, now, outbox, idempotency_key, agent_id, round)`; `Tool.call(ctx, raw)` never raises; Registry get/list/schema_for/openai_for; `build_registry(modules=None, strict=False)` over state, judgment, cases, actions. Config raises `ConfigMissing` rather than defaulting; no auto-accept keys. Transport: `MailTransport` protocol, `DryRunTransport`, `InMemoryTransport` with `.sent` and `.inject`, case token helpers.
Deviations from docs: module list uses `cases` not `memory` (layer `memory` still allowed); `round` added to ToolContext.
Open: strict whole-registry test (get_order_line and send_email present) belongs in the integration round; the inbox poller belongs to agents 4 and 5.

### Build round 1: stall of agents 2, 3, 4, 5
The watchdog stopped agents 2, 3, 4 and 5 after 10 minutes without output (not a code error). On disk at that point: `manager.py`, `policy.py`, `bundles.yaml` (agent 2); `data.py`, `tools/state.py`, `tests/toolkit/fixtures.py` (agent 3); `casestore.py` (agent 4); nothing from agent 5. All four were resumed with the instruction to work in small steps and write files incrementally.
Agent 5's result carried an "unreviewed work" warning; it wrote no files then, and its text contained no instruction beyond its own to-do list.

### Build round 1: agent 2 (manager), done
`manager.py`, `policy.py`, `bundles.yaml` (top-level `triggers:` and `bundles:`; six bundles, `financial: human`, chase cap 2, RFQ cap 5), `tests/toolkit/test_manager.py`: 31 tests pass with a fake registry (one test per gate, combine, switch, idempotency, vertical slice).
API: `build_manager(claims_db, case_db, transport=None, config=None, clock=None, registry=None, bundles_path=None)`; `get_bundle(name | "a+b" | list)`; `call(bundle, tool, args, case_id, agent_id)` never raises; `switch(case, classification, event)` returns a bundle name, None or `ESCALATE`; `bundle_for_trigger(trigger_type, has_promised_date)`. Error codes: `not_allowed`, `unknown_supplier`, `needs_approval`.
Deviations: idempotency `round` = followup_attempts + 1 (not messages sent + 1) so a retry after a successful send still dedups; combined bundle names follow YAML order; chase cap counts outbound `message` rows with status sent; evidence-present check is left to the tools.
Assumptions to reconcile in round 2: case_db tables `"case"`, `message`, `case_candidate` (agent 4's schema must match); manager creates `audit_log` and `tool_idem` if missing (column names vs doc 04); the manager reads `config["registered_senders"]` but agent 1's config only has `mail.sender`.

### Build round 1: agent 3 (data tools), done
`data.py`, `tools/state.py` (13 read tools), `tools/judgment.py` (5 tools), `tests/toolkit/fixtures.py`, `test_state.py`, `test_judgment.py`: 24 passed. Fixture: `build_fixture_db()` (sqlite Row factory), `TODAY=2026-03-02`, `NOW`, `JUDGMENT_CONFIG`; demo case PO-100 / P-1001 / S-1, a Line Stopper with no confirmation row.
Deviations: core requires BaseModel returns, so lists and optionals are wrapped (`{items, truncated}`, `{found, supplier|stock|run_out}`, `{items, unreachable}`). Local replacements for the missing radar functions: `data.workdays_between`, `data.net_ordered`, `data.run_out_with` (simplified: uses order_state.due_date, ignores shipments). `check_quantity` skips UNCONFIRMED once anything was received. `evaluate_offer` treats an unstated dimension as BETTER_OR_EQUAL, so a price-only notice gets time = BETTER_OR_EQUAL.
Extra columns data.py reads beyond doc 01: `confirmed_*` on order_state, `receipt_state`, `data_gaps`, `has_conflict` on agreed_terms and stock, `quantity` on shipment_state. Missing tables read as empty.
Open: nothing run against the real claims.sqlite; agent 5 was not told the tool signatures (orchestrator to relay).

### Build round 1: agent 4 (cases and actions), done
`casestore.py`, `tools/cases.py` (10 tools), `tools/actions.py` (5 tools), `test_cases.py`, `test_actions.py`: 41 passed. Mail only through `ctx.outbox` (dry-run and in-memory transports in tests).
System functions: `connect`, `case_open`, `case_append_inbound`, `followup_tick`, `audit_write`, `transition`, `finalize_classification`, `verify_confirms`, `acquire_run_lock` / `release_run_lock`, `actions.approve_draft` / `reject_draft`. Error mapping: illegal transition and caps are `not_allowed`; financial guard is `needs_approval`.
Deviations: `send_rfq` returns `RfqResult{refs}`; templates are Python dicts (en, de) not `.j2` (jinja not installed); `message` gained `thread_id`, `template`, `idempotency_key`; `case` gained `wake_reason`; new `escalation` and `run_lock` tables; `awaiting_human` also reachable from `awaiting_reply`; price decrease = `changed_conditions` with no flag plus info note; a confirmation missing price, quantity or date becomes `question_or_partial` with `needs_human`; business hours fall back to UTC because no tzdata on this machine.
Open: config keys `followup.max_attempts`, `classification.min_confidence`, `approval.default_owner`, `registered_senders` are not in `acme.yaml` yet (defaults used). Agents 1 to 3 were not messaged.

## Orchestrator review after build round 1
Full suite `tests/toolkit`: 116 passed, 2 failed (agent 5's MCP tests, still in progress).
Seam found: tools take `case_id` as an input, so the schema shown to the agent over MCP requires it, though the case is already bound by the connection URL. Decision: the manager strips ctx-bound fields (`case_id`, `agent_id`) from the agent-facing schema and injects `case_id` itself; a different case_id from the agent is rejected with `not_allowed`.
Second seam: config keys. Agent 4 reads `followup.max_attempts`, `classification.min_confidence`, `approval.default_owner`, `registered_senders`; the manager reads `config["registered_senders"]`; `acme.yaml` has only `mail.sender`. Decision: agent 1 adds the keys, `registered_senders` is a list.

### Build round 2: agent 2 (manager), done
`Bundle.schemas()` and `ToolSpec.to_mcp()` strip `case_id` and `agent_id` from the agent-facing schema; `call()` sets both from its own arguments, and a different case_id or agent_id from the agent gives `not_allowed` (gate `bundle_membership`). 2 new tests, 33 pass. Agent 1 was asked to add `registered_senders` (list), `followup {after_hours, max_attempts: 2}`, `classification.min_confidence 0.7`, `approval.default_owner` to `acme.yaml` and `load_config()`.

### Build round 2: agent 1 (core), done
Config keys added at agent 2's request: `registered_senders` (list), `registered_sender` (first with "@"), `followup {after_hours: [24, 24], max_attempts: 2}`, `classification {min_confidence: 0.7}`, `approval {default_owner: senior_buyer}`. No auto-accept keys. Suite after this: 119 passed, 1 failed (`test_mcp_and_inproc_produce_same_log`: over MCP `check_price` reports missing `part_id`, `supplier_id`; agent 5's test, in progress).

### Build round 2: agent 5 (MCP and demo), done
`mcp_server.py`, `runner.py`, `session_log.py`, `tail_sessions.py`, `demo.py`, `SPIKE.md`, `requirements.txt` (pins from `.venv`), `test_mcp.py`, `test_integration.py`: 10 passed. Run `python -m toolkit.demo [--transport mcp]` and `python -m toolkit.tail_sessions`.
Spike verified (SPIKE.md): low-level `Server.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True)` works with explicit registry schemas and with `MCPServerStreamableHttp`; handlers can read `ctx.request.headers` and the URL path; unknown paths and bundles give 404; error results come back as results, not exceptions.
Deviations from doc 07: ONE Server and session manager serves all `/bundles/{b}/cases/{c}/mcp` URLs (path from `scope["root_path"]`), not one app per (bundle, case), because lazy app creation fails with a cancel-scope error. `tm.call` returns a dict; `session_log.status_of` maps it to the doc's status names. FunctionTool needs `strict_json_schema=False`. The Agents SDK validates required parameters client-side.
Open: demo uses a scripted agent only, so real-LLM runs are unverified, as is `tools/list_changed`; no mid-case reconnect factory yet (the demo calls `tm.switch` itself); the demo advances the clock one day to clear the supplier min-gap gate.

## Orchestrator verification (after all five)
`pytest tests/toolkit`: 120 passed. `python -m toolkit.demo` and `--transport mcp` both run the scenario: Line Stopper without confirmation, `confirmation_chase`, one chase (duplicate deduplicated), `send_rfq` refused as not in bundle, reply with higher price, switch to `price_guard`, price restatement sent, `accept` refused by the financial gate, `escalate_to_human`, case ends `awaiting_human`. Same tool and status lines in both transports.
Checked: no tokens or keys in code, tests or docs; no real network or mail calls (dry-run transport only).
Not verified: any run with a real LLM; the real `claims.sqlite` (resolved tables do not exist there yet); business-hours timezone (no tzdata here, falls back to UTC).
