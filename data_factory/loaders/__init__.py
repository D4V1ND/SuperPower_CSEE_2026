"""Loaders turn source files into records. Each one is fetch(ctx) -> raw, parse(raw, ctx) -> records.

LOADERS runs in order; ctx.done holds every earlier loader's records, so a later loader can use them.
"""
from __future__ import annotations

import logging
from pathlib import Path

from data_factory.loaders import confirmations, order_lines, people, shipments, stock_cover, suppliers
from data_factory.loaders.base import Ctx, Loader
from data_factory.store import Store

log = logging.getLogger(__name__)

LOADERS: list[Loader] = [
    Loader("suppliers", suppliers.fetch, suppliers.parse),
    Loader("people", people.fetch, people.parse),
    Loader("order_lines", order_lines.fetch, order_lines.parse),
    Loader("shipments", shipments.fetch, shipments.parse),
    Loader("stock_cover", stock_cover.fetch, stock_cover.parse),
    Loader("confirmations", confirmations.fetch, confirmations.parse),
]


def run_loaders(data_root: Path, store: Store, use_llm: bool = True) -> dict[str, int]:
    ctx = Ctx(Path(data_root).resolve(), store, use_llm)
    changed = {}
    for loader in LOADERS:
        records = loader.parse(loader.fetch(ctx), ctx)
        ctx.done[loader.name] = records
        changed[loader.name] = store.upsert(records)
        log.info("%s: %d records, %d changed", loader.name, len(records), changed[loader.name])
    return changed
