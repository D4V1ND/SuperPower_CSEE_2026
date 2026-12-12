"""An agent is config, not a subclass."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from pydantic import BaseModel

from agent_factory import config


@dataclass(frozen=True)
class AgentSpec:
    name: str
    instructions: str  # str.format template; placeholders are the context_fields
    output_type: type[BaseModel]
    context_fields: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)  # names in tools.registry.REGISTRY
    max_turns: int = config.MAX_TURNS
    model: str = config.MODEL
    # before(ctx, context) -> context, after(ctx, context, output) -> output
    before: Optional[Callable[[Any, dict], dict]] = None
    after: Optional[Callable[[Any, dict, BaseModel], BaseModel]] = None

    def render(self, context: dict) -> str:
        return self.instructions.format(**{k: context.get(k, "(none)") for k in self.context_fields})
