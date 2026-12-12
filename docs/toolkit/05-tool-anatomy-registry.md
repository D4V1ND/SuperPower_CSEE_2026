# 05. Tool anatomy and registry `[draft]`

Scope: how one tool is defined in code, and the registry that holds them. Bundles, policy gates and the MCP transport are other topics; this file only says what they can rely on.

Principles:
- A tool is a plain typed function plus metadata. Callable in-process and through MCP with the same code.
- Schemas come from type hints (Pydantic v2). The docstring is the description the LLM reads. One source of truth.
- The registry holds tools only. It never filters by bundle or policy.
- New dependency: `pydantic>=2` (add to `requirements.txt`). Everything else is stdlib, sqlite3, OpenAI SDK.

## 1. Errors and context

```python
# toolkit/core.py
from __future__ import annotations
import inspect, sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Callable, Literal, get_type_hints
from pydantic import BaseModel, Field, ValidationError, create_model

Layer = Literal["state", "judgment", "action", "memory"]
SideEffect = Literal["read", "write", "external_send", "commit"]
Approval = Literal["none", "recommend", "required"]   # input for the ToolManager policy gates
# none: runs freely. recommend: agent should draft/ask first. required: parked until a human approves.

class ErrorCode(str, Enum):
    NOT_FOUND = "not_found"              # id unknown: agent should re-check its input
    INVALID_INPUT = "invalid_input"      # schema violation: fix arguments, retry
    UNKNOWN_SUPPLIER = "unknown_supplier"  # recipient not in supplier table: do not retry
    NOT_ALLOWED = "not_allowed"          # policy / bundle gate: escalate_to_human
    NEEDS_APPROVAL = "needs_approval"    # action parked: wait or escalate
    DATA_UNTRUSTED = "data_untrusted"    # row is in needs_a_look: escalate
    UPSTREAM_FAILED = "upstream_failed"  # mail/SMTP etc: retry later is ok
    INTERNAL = "internal"                # bug: stop, do not retry

class ToolError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.retryable, self.hint = code, message, retryable, hint
    def to_dict(self) -> dict:
        return {"error": self.code.value, "message": self.message,
                "retryable": self.retryable, "hint": self.hint}

@dataclass
class ToolContext:
    """Built once per call by the server/ToolManager, never by the agent."""
    case_id: str
    claims_db: sqlite3.Connection        # data/claims.sqlite, read-only connection
    case_db: sqlite3.Connection          # case memory, the only writable store
    config: dict[str, Any]               # tolerances, registered senders, ...
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)  # fake in tests
    outbox: Any = None                   # mail adapter, None in read-only bundles
    idempotency_key: str = ""            # set by the ToolManager, never by the agent (section 6)
    agent_id: str = ""                   # for the audit log
```

## 2. Tool, decorator, schemas

The implementation signature is `fn(ctx: ToolContext, args: InputModel) -> OutputModel`. Input and output models are derived from the type hints: the function's own parameters (minus `ctx`) become the input model, the return annotation is the output model.

```python
@dataclass(frozen=True)
class Tool:
    name: str
    layer: Layer
    side_effect: SideEffect
    approval: Approval               # metadata only; the ToolManager enforces it, config may tighten it
    description: str                 # docstring, dedented
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    fn: Callable[..., BaseModel]

    # --- schemas -------------------------------------------------------
    def input_schema(self) -> dict:
        # Field(description=...) on every parameter ends up in properties[*].description
        return self.input_model.model_json_schema()

    def to_mcp(self) -> dict:                      # MCP tools/list entry
        return {"name": self.name, "description": self.description,
                "inputSchema": self.input_schema(),
                "outputSchema": self.output_model.model_json_schema(),
                "annotations": {"readOnlyHint": self.side_effect == "read",
                                "destructiveHint": self.side_effect == "commit",
                                "openWorldHint": self.side_effect == "external_send"}}

    def to_openai(self) -> dict:                   # chat.completions `tools=[...]`
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": self.input_schema()}}   # no "strict": true in v1, see decision below

    # --- call ----------------------------------------------------------
    def call(self, ctx: ToolContext, raw_args: dict) -> dict:
        """The one entry point for MCP and in-process. Never raises: returns a dict."""
        try:
            args = self.input_model.model_validate(raw_args)
            return {"ok": True, "result": self.fn(ctx, **args.model_dump()).model_dump(mode="json")}
        except ValidationError as e:
            return {"ok": False, **ToolError(ErrorCode.INVALID_INPUT, str(e),
                    hint="Fix the arguments and call again.").to_dict()}
        except ToolError as e:
            return {"ok": False, **e.to_dict()}
        except Exception as e:                     # bug in a tool must not kill the agent loop
            return {"ok": False, **ToolError(ErrorCode.INTERNAL, repr(e)).to_dict()}

def tool(*, layer: Layer, side_effect: SideEffect, approval: Approval = "none",
         name: str | None = None):
    """Pure metadata: builds a Tool and attaches it as `fn.tool`. Registers nothing."""
    def wrap(fn):
        if not (fn.__doc__ or "").strip():
            raise TypeError(f"{fn.__name__}: a tool needs a docstring (it is the LLM description)")
        hints = get_type_hints(fn, include_extras=True)   # keeps Annotated[..., Field(description=)]
        out = hints.pop("return")
        params = inspect.signature(fn).parameters
        fields = {p: (hints[p], ... if params[p].default is inspect._empty else params[p].default)
                  for p in params if p != "ctx"}
        fn.tool = Tool(name=name or fn.__name__, layer=layer, side_effect=side_effect,
                       approval=approval, description=inspect.cleandoc(fn.__doc__),
                       input_model=create_model(f"{fn.__name__}_input", **fields),
                       output_model=out, fn=fn)
        return fn                                  # still a plain, directly callable function
    return wrap
```

Notes: `output_model` must be a `BaseModel` subclass (checked in `register`). Descriptions follow one template, "what it does / when to use / what it returns / what it will not do", enforced by review, not code. Every parameter is `Annotated[T, Field(description="...")]` so MCP clients and models see per-field help.

Decision, strict mode: v1 does **not** use OpenAI `strict: true` (it demands `additionalProperties: false` and all fields required, which our optional fields break). Instead the ToolManager validates every call with the Pydantic input model (`Tool.call`) and returns `invalid_input` with a hint. Revisit if a model proves unreliable at argument shape.

## 3. Registry

```python
class Registry:
    def __init__(self): self._tools: dict[str, Tool] = {}

    def register(self, t: Tool) -> None:
        if t.name in self._tools:
            raise ValueError(f"duplicate tool name: {t.name}")  # also fires on double import with different fn
        if not (isinstance(t.output_model, type) and issubclass(t.output_model, BaseModel)):
            raise TypeError(f"{t.name}: return type must be a Pydantic model")
        self._tools[t.name] = t

    def get(self, name: str) -> Tool:
        try: return self._tools[name]
        except KeyError: raise ToolError(ErrorCode.NOT_FOUND, f"unknown tool {name}") from None

    def list(self, layer: Layer | None = None) -> list[Tool]:
        return sorted((t for t in self._tools.values() if layer in (None, t.layer)),
                      key=lambda t: t.name)       # sorted: stable tools/list, stable prompt cache

    def schema_for(self, name: str) -> dict:      # MCP entry; add .to_openai() via get(name) if needed
        return self.get(name).to_mcp()

def build_registry(modules=None) -> Registry:
    """Explicit: no import side effects, no global. Called once by the server, freely by tests."""
    from toolkit.tools import state, judgment, actions, memory
    reg = Registry()
    for mod in modules or (state, judgment, actions, memory):
        for obj in vars(mod).values():
            if callable(obj) and isinstance(getattr(obj, "tool", None), Tool):
                reg.register(obj.tool)
    return reg
```

Tests (`tests/test_registry.py`, pytest, each test uses a fresh `Registry()`):

```python
def make(reg, name="t", layer="state"):
    @tool(layer=layer, side_effect="read", name=name)
    def f(ctx: ToolContext, x: int) -> Out:
        """Does a thing."""
        return Out(y=x)
    reg.register(f.tool)

def test_build_registry_has_all_tools_and_no_duplicates():
    reg = build_registry()                         # raises on duplicates
    assert {"get_order_line", "send_email"} <= {t.name for t in reg.list()}

def test_duplicate_name_rejected():
    reg = Registry(); make(reg)
    with pytest.raises(ValueError): make(reg)

def test_list_by_layer_sorted():
    reg = Registry(); make(reg, "b"); make(reg, "a"); make(reg, "c", layer="action")
    assert [t.name for t in reg.list("state")] == ["a", "b"]

def test_unknown_tool_is_tool_error():
    with pytest.raises(ToolError) as e: Registry().get("nope")
    assert e.value.code is ErrorCode.NOT_FOUND

def test_missing_docstring_rejected(): ...        # TypeError at decoration time
def test_call_bad_args_returns_invalid_input(): ...  # {"ok": False, "error": "invalid_input"}
def test_schemas_have_same_parameters():             # to_mcp()["inputSchema"] == to_openai()[...]["parameters"]
    ...
```

## 4. Worked example A: read tool

```python
# toolkit/tools/state.py
class OrderLineOut(BaseModel):
    order_number: str; line_number: str; supplier_id: str; part_id: str
    quantity: float; unit_price: float | None; requested_date: str | None
    promised_date: str | None; delivered_date: str | None; status: str | None

@tool(layer="state", side_effect="read", approval="none")
def get_order_line(ctx: ToolContext,
                   order_number: Annotated[str, Field(description="Order number, e.g. from the case")],
                   line_number: Annotated[str, Field(description="Line number within that order")]
                   ) -> OrderLineOut:
    """Return one Order Line with the supplier's promised date.
    Use first in any late or missing confirmation case, to see what was ordered and promised.
    Returns quantity, price, requested and promised date, status. Read only."""
    row = ctx.claims_db.execute(
        "SELECT * FROM order_line WHERE order_number=? AND line_number=?",
        (order_number, line_number)).fetchone()
    if row is None:
        raise ToolError(ErrorCode.NOT_FOUND, f"no Order Line {order_number}/{line_number}",
                        hint="Check the ids in the case; do not guess.")
    return OrderLineOut(**dict(row))     # claims_db.row_factory = sqlite3.Row
```

## 5. Worked example B: external_send tool

```python
class SendEmailOut(BaseModel):
    message_id: str; sent_to: str; sent_at: str; deduplicated: bool

@tool(layer="action", side_effect="external_send", approval="recommend")
def send_email(ctx: ToolContext,
               supplier_id: Annotated[str, Field(description="Supplier id from the supplier table")],
               subject: Annotated[str, Field(description="Mail subject, in the supplier's language")],
               body: Annotated[str, Field(description="Mail body, plain text")]) -> SendEmailOut:
    """Email a Supplier we hold in memory, in the registered sender's name.
    Use after the situation is verified; use draft_email when approval is needed.
    The recipient and language come from the supplier table, you cannot pass an address.
    Returns the message id. Repeating the same mail in the same case sends once."""
    sup = ctx.claims_db.execute("SELECT email FROM supplier WHERE supplier_id=?",
                                (supplier_id,)).fetchone()
    if sup is None or not sup["email"]:
        raise ToolError(ErrorCode.UNKNOWN_SUPPLIER, f"{supplier_id} is not a known supplier",
                        hint="Only suppliers in memory can be contacted. Escalate instead.")
    key = ctx.idempotency_key   # derived by the ToolManager from (case_id, template, order line or recipient)
    prev = ctx.case_db.execute("SELECT message_id, sent_at FROM sent WHERE k=?", (key,)).fetchone()
    if prev:
        return SendEmailOut(message_id=prev[0], sent_to=sup["email"], sent_at=prev[1], deduplicated=True)
    try:
        mid = ctx.outbox.send(to=sup["email"], subject=subject, body=body,
                              sender=ctx.config["registered_sender"])
    except ConnectionError as e:
        raise ToolError(ErrorCode.UPSTREAM_FAILED, str(e), retryable=True) from e
    now = ctx.now().isoformat()
    ctx.case_db.execute("INSERT INTO sent(k, message_id, sent_at) VALUES (?,?,?)", (key, mid, now))
    ctx.case_db.commit()
    return SendEmailOut(message_id=mid, sent_to=sup["email"], sent_at=now, deduplicated=False)
```

The tool re-checks the supplier itself (defence in depth); the ToolManager gate is the primary check and also decides whether the call runs at all.

## 6. Contract with the ToolManager and MCP server (docs 06, 07)

```python
# Registry (this doc)
Registry.get(name: str) -> Tool                       # raises ToolError(NOT_FOUND)
Registry.list(layer: Layer | None = None) -> list[Tool]
Registry.schema_for(name: str) -> dict                # MCP tool entry (name, description, inputSchema, ...)

# ToolManager (doc 06)
ToolManager.get_bundle(name: str) -> Bundle
ToolManager.call(bundle: Bundle, tool: str, args: dict, case_id: str, agent_id: str) -> dict
```

- `ToolManager.call` order: tool in bundle? -> gates from `side_effect` and `approval` (known supplier, registered sender, approval limit) -> build `ToolContext` (including `idempotency_key` derived from case_id, template, order line or recipient) -> `registry.get(tool).call(ctx, args)` -> audit log.
- MCP server (doc 07): `list_tools` = `[registry.schema_for(n) for n in bundle tools]`; `call_tool` = `ToolManager.call(...)`. No tool code is reached except through the manager.
- Every result is `{"ok": true, "result": ...}` or `{"ok": false, "error": code, "message", "retryable", "hint"}`.

## Session log

- Pydantic v2 chosen over hand-written JSON schema: one hint gives MCP, OpenAI and runtime validation. Costs one new dependency in `requirements.txt`.
- `Tool.call` never raises, errors are data with a code. Agent prompts must list the codes and the reaction to each (not_allowed -> escalate, upstream_failed -> retry later).
- Round 2: idempotency key removed from the agent-facing `send_email`; it is a `ToolContext` field derived by the ToolManager. `@tool` is now pure metadata and `build_registry()` is explicit (no global, no import side effects).
- Round 2: no OpenAI strict mode in v1; Pydantic validation in `Tool.call` instead. Added `approval` (none | recommend | required) as metadata; the manager enforces it. Contract signatures for docs 06 and 07 are in section 6.
- Doubt: the key derivation must distinguish a legitimate second mail (a follow-up) from a duplicate; the template name plus a follow-up counter may be needed, doc 06 decides.
- Doubt: `build_registry()` scans module attributes for `.tool`; a tool defined but forgotten in the module list is silently missing, so the registry test lists expected names.
- Doubt: does `approval` live only in code, or may bundle config tighten it per customer? Written as "config may tighten", unconfirmed.
