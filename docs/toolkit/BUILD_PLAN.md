# Build plan: toolkit implementation (5 agents)

Source of truth for behaviour: `docs/toolkit/01-07` (and `docs/toolkit/README.md`, `CONTEXT.md`). Doc 05 is the interface contract for core types, doc 06 for the ToolManager.
Branch: `toolkit-implementation`. Python 3.11, venv at `.venv` (git-ignored; Windows: `.venv\Scripts\python`).

## Ownership (each agent writes ONLY its own files)

| # | Agent | Files | Docs |
|---|---|---|---|
| 1 | core | `toolkit/__init__.py`, `toolkit/core.py` (ToolError, ToolContext, Tool, @tool, Registry, build_registry, schema output for MCP and OpenAI), `toolkit/config.py` + `toolkit/config/acme.yaml` (customer config: tolerances, caps, sender, hours), `toolkit/transport.py` (MailTransport protocol, DryRunTransport, InMemoryTransport) | 05, parts of 02/03/04 config |
| 2 | manager | `toolkit/manager.py` (ToolManager: get_bundle, combine, switch, call with the 7 gates), `toolkit/bundles.yaml` (six v1 bundles with descriptions), `toolkit/policy.py` | 06 |
| 3 | data tools | `toolkit/data.py` (read access to resolved tables, degraded mode), `toolkit/tools/state.py`, `toolkit/tools/judgment.py`, `tests/toolkit/fixtures.py` (synthetic resolved tables) | 01, 02 |
| 4 | cases and actions | `toolkit/casestore.py` (cases.sqlite, state machine), `toolkit/tools/cases.py`, `toolkit/tools/actions.py` | 03, 04 |
| 5 | MCP and demo | `toolkit/mcp_server.py`, `toolkit/runner.py` (in-process runner), `toolkit/session_log.py`, `toolkit/tail_sessions.py`, `toolkit/demo.py`, `toolkit/requirements.txt`, `tests/toolkit/test_integration.py` | 07 |

Tests: each agent writes `tests/toolkit/test_<area>.py` for its own files and runs only those (`.venv\Scripts\python -m pytest tests/toolkit/test_<area>.py -q`).
Do not touch any other file in the repo (no `pipeline.py`, `radar.py`, `sync.py`, no `requirements.txt`, no git).

## Rules everyone follows
- Contract first: agent 1 publishes `toolkit/core.py` with the doc 05 signatures within the first minutes (stubs are fine), then fills in. Others code against the doc 05 signatures and the section 'Contract with the ToolManager and MCP server'.
- Message each other (SendMessage) when you need or change an interface. Keep messages short and concrete (names, signatures). Tell agent 1 and the orchestrator when a doc 05 signature must change.
- Resolved tables (`order_state`, `shipment_state`, `order_confirmation`, `run_out`, `conflicts`) do not exist in the real data factory yet. Agent 3 builds `data.py` against the columns in doc 01 and a synthetic fixture; real wiring is a follow-up. Do not modify the data factory.
- Financial rule (doc 06): anything financial needs a human. No numeric auto-accept limits.
- Known suppliers only (rows of the `supplier` table). Mail goes through `MailTransport`; the default is dry-run. Never send real email in tests.
- Never put tokens or customer data in code, tests or logs. Tests use synthetic data only.
- Where the code forces a change to a doc, record it in your final report under 'Deviations from docs'; do not edit the docs.

## Rounds
1. Build and test your own area; report 6 lines: what exists, tests passing, interfaces others rely on, open points.
2. The orchestrator runs the whole suite, reviews, and sends feedback; revise.
3. Integration: agent 5 runs one case end to end in-process (a Line Stopper with no confirmation: bundle, read tools, drafted email via dry-run, reply classified as changed price, escalation to a human), then over MCP.
