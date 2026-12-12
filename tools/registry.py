"""The one explicit list of tools. Agent specs pick from it by name."""
from __future__ import annotations

from agents import FunctionTool

from tools import definitions as d

REGISTRY: dict[str, FunctionTool] = {t.name: t for t in [
    d.get_case, d.get_order_line, d.get_stock_cover, d.get_supplier, d.find_documents,
    d.send_email, d.read_inbox, d.update_case, d.escalate,
]}


def tools_for(names: list[str]) -> list[FunctionTool]:
    return [REGISTRY[n] for n in names]
