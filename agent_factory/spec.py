"""An agent is config, not a subclass: which toolkit bundle it works with, what it is told, what it returns."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

from pydantic import BaseModel

MODEL = os.environ.get("OPENAI_AGENT_MODEL", "gpt-5.6-terra")
MAX_TURNS = int(os.environ.get("MAX_TURNS", 12))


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
