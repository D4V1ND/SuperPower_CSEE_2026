"""Core types of the toolkit: errors, context, Tool, @tool, Registry (doc 05)."""
from __future__ import annotations

import importlib
import inspect
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Literal, get_type_hints

from pydantic import BaseModel, ValidationError, create_model

Layer = Literal["state", "judgment", "action", "memory"]
SideEffect = Literal["read", "write", "external_send", "commit"]
Approval = Literal["none", "recommend", "required"]

SIDE_EFFECT_ORDER: dict[str, int] = {"read": 0, "write": 1, "external_send": 2, "commit": 3}


class ErrorCode(str, Enum):
    NOT_FOUND = "not_found"
    INVALID_INPUT = "invalid_input"
    UNKNOWN_SUPPLIER = "unknown_supplier"
    NOT_ALLOWED = "not_allowed"
    NEEDS_APPROVAL = "needs_approval"
    DATA_UNTRUSTED = "data_untrusted"
    UPSTREAM_FAILED = "upstream_failed"
    INTERNAL = "internal"


class ToolError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.retryable, self.hint = code, message, retryable, hint

    def to_dict(self) -> dict:
        return {"error": self.code.value, "message": self.message,
                "retryable": self.retryable, "hint": self.hint}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class ToolContext:
    """Built once per call by the server/ToolManager, never by the agent."""
    case_id: str
    claims_db: sqlite3.Connection | None = None   # read-only claims.sqlite (row_factory=sqlite3.Row)
    case_db: sqlite3.Connection | None = None     # case memory, the only writable store
    config: dict[str, Any] | None = None          # customer config (toolkit.config.load_config())
    now: Callable[[], datetime] = _utcnow         # fake in tests
    outbox: Any = None                            # MailTransport, None in read-only bundles
    idempotency_key: str = ""                     # set by the ToolManager
    agent_id: str = ""
    round: int = 1                                # set by the ToolManager (messages already sent + 1)

    def __post_init__(self) -> None:
        if self.config is None:
            self.config = {}


@dataclass(frozen=True)
class Tool:
    name: str
    layer: Layer
    side_effect: SideEffect
    approval: Approval
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    fn: Callable[..., BaseModel]

    def input_schema(self) -> dict:
        return self.input_model.model_json_schema()

    def to_mcp(self) -> dict:
        return {"name": self.name, "description": self.description,
                "inputSchema": self.input_schema(),
                "outputSchema": self.output_model.model_json_schema(),
                "annotations": {"readOnlyHint": self.side_effect == "read",
                                "destructiveHint": self.side_effect == "commit",
                                "openWorldHint": self.side_effect == "external_send"}}

    def to_openai(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": self.input_schema()}}

    def call(self, ctx: ToolContext, raw_args: dict | None) -> dict:
        """Single entry point. Never raises: returns {"ok": True, "result"} or {"ok": False, error...}."""
        try:
            args = self.input_model.model_validate(raw_args or {})
            kwargs = {k: getattr(args, k) for k in type(args).model_fields}  # keep nested models
            out = self.fn(ctx, **kwargs)
            if not isinstance(out, BaseModel):
                raise TypeError(f"{self.name} must return a Pydantic model, got {type(out).__name__}")
            return {"ok": True, "result": out.model_dump(mode="json")}
        except ValidationError as e:
            return {"ok": False, **ToolError(ErrorCode.INVALID_INPUT, str(e),
                    hint="Fix the arguments and call again.").to_dict()}
        except ToolError as e:
            return {"ok": False, **e.to_dict()}
        except Exception as e:  # a bug in a tool must not kill the agent loop
            return {"ok": False, **ToolError(ErrorCode.INTERNAL, repr(e)).to_dict()}


def tool(*, layer: Layer, side_effect: SideEffect, approval: Approval = "none",
         name: str | None = None):
    """Pure metadata: builds a Tool and attaches it as `fn.tool`. Registers nothing."""
    def wrap(fn):
        if not (fn.__doc__ or "").strip():
            raise TypeError(f"{fn.__name__}: a tool needs a docstring (it is the LLM description)")
        hints = get_type_hints(fn, include_extras=True)
        if "return" not in hints:
            raise TypeError(f"{fn.__name__}: a tool needs a return annotation (Pydantic model)")
        out = hints.pop("return")
        params = inspect.signature(fn).parameters
        fields = {p: (hints[p], ... if params[p].default is inspect.Parameter.empty else params[p].default)
                  for p in params if p != "ctx"}
        fn.tool = Tool(name=name or fn.__name__, layer=layer, side_effect=side_effect,
                       approval=approval, description=inspect.cleandoc(fn.__doc__),
                       input_model=create_model(f"{fn.__name__}_input", **fields),
                       output_model=out, fn=fn)
        return fn
    return wrap


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, t: Tool) -> None:
        if t.name in self._tools:
            raise ValueError(f"duplicate tool name: {t.name}")
        if not (isinstance(t.output_model, type) and issubclass(t.output_model, BaseModel)):
            raise TypeError(f"{t.name}: return type must be a Pydantic model")
        self._tools[t.name] = t

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolError(ErrorCode.NOT_FOUND, f"unknown tool {name}") from None

    def list(self, layer: Layer | None = None) -> list[Tool]:
        return sorted((t for t in self._tools.values() if layer in (None, t.layer)),
                      key=lambda t: t.name)

    def schema_for(self, name: str) -> dict:
        return self.get(name).to_mcp()

    def openai_for(self, name: str) -> dict:
        return self.get(name).to_openai()

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)


TOOL_MODULES = ("toolkit.tools.state", "toolkit.tools.judgment",
                "toolkit.tools.cases", "toolkit.tools.actions")


def tools_in_module(mod) -> list[Tool]:
    """All @tool functions defined or imported in a module (same Tool object counted once)."""
    seen: dict[int, Tool] = {}
    for obj in vars(mod).values():
        t = getattr(obj, "tool", None)
        if callable(obj) and isinstance(t, Tool):
            seen[id(t)] = t
    return list(seen.values())


def build_registry(modules=None, *, strict: bool = False) -> Registry:
    """Explicit: no import side effects, no global.

    modules: module objects or dotted names; default is TOOL_MODULES. A module that is not
    importable yet is skipped unless strict=True (tests use strict)."""
    reg = Registry()
    for m in modules or TOOL_MODULES:
        if isinstance(m, str):
            try:
                m = importlib.import_module(m)
            except ModuleNotFoundError as e:
                if strict or (e.name and e.name != m):   # missing dependency inside the module is a real error
                    raise
                continue
        for t in tools_in_module(m):
            reg.register(t)
    return reg
