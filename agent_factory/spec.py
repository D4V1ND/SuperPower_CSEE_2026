"""An agent is config, not a subclass: which toolkit bundle it works with, what it is told, what it returns."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

from pydantic import BaseModel

from data_factory.sync import env

DEFAULT_MODEL = "gpt-5.6-terra"
MODEL = env("OPENAI_AGENT_MODEL") or env("OPENAI_DATA_MODEL") or DEFAULT_MODEL
MAX_TURNS = int(env("MAX_TURNS") or 12)


@dataclass(frozen=True)
class AgentSpec:
    name: str
    instructions: str
    output_type: type[BaseModel]
    bundle: str | None = None          # toolkit bundle or combo ("price_guard+quantity_guard"); None = no tools
    max_turns: int = MAX_TURNS
    model: str = MODEL

    def render(self, context: dict) -> str:
        """Instructions plus the case facts the runner already holds, so the agent spends no turns fetching them."""
        facts = "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, default=str, ensure_ascii=False)}"
                          for k, v in context.items())
        return f"{self.instructions}\n\n# This run\n{facts}" if facts else self.instructions
