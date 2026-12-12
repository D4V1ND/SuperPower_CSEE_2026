# Interface contract

The four packages meet only at these names. `data_factory/models.py` holds the record types; `data_factory/store.py` is the only persistence. Everything else is private to its package.

## data_factory (Davin)

- `data_factory.loaders.run_loaders(data_root: Path, store: Store, use_llm: bool = True) -> dict[str, int]`
  runs every registered loader in order and upserts their records. Returns changed-row counts per loader. Idempotent.
- `python -m data_factory.sync [--once] [--no-llm]` pulls the Lio portal into `data/portal/` when `LIO_TOKEN` is set, then calls `run_loaders`. Without a token it loads `DATA_ROOT` (default `data/acme`).
- Records produced: `Supplier`, `OrderLine`, `Confirmation`, `Shipment`, `StockCover`, `Person`.

## tools (Chia)

- `tools.context.ToolContext`, `tools.context.Mailer` (already defined).
- `tools.email_io.make_mailer() -> Mailer` picks SMTP/IMAP from env, otherwise a local outbox under `data/outbox/` and inbox under `data/inbox/`.
- `tools.impl.<name>(ctx: ToolContext, ...) -> dict` plain implementations. Always `{"ok": True, "data": ...}` or `{"ok": False, "error": "..."}`; never raise.
- `tools.registry.REGISTRY: dict[str, FunctionTool]` Agents SDK tools wrapping the implementations, keyed by the names in the README tool table.

## agent_factory (Jackson)

- `agent_factory.spec.AgentSpec` declarative agent spec; `agent_factory.factory.run_spec(spec, ctx, context: dict, input: str) -> output_type`.
- `agent_factory.detect.detect_cases(store, today) -> list[ChaseCase]` creates or refreshes cases. Never resets the state of an existing case.
- `agent_factory.runner.run_cycle(ctx_factory, limit: int | None = None) -> dict` one full pass: read inbox, handle replies, chase due cases, escalate. Returns a summary.
- `agent_factory.runner.run_case(ctx_factory, case_id) -> dict` the same for one case, ignoring `next_action_at`.
- `agent_factory.runner.make_context(store=None) -> ToolContext` default context from env.

## app (Wen)

- `uvicorn app.main:app` serves the JSON API under `/api` and the static UI from `web/`.
