"""Supplier order confirmations (PDF). Extraction is cached by file hash, so reruns make no model calls."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from data_factory import extract
from data_factory.loaders.base import Ctx
from data_factory.models import Confirmation

log = logging.getLogger(__name__)

WORKERS = 8


def fetch(ctx: Ctx):
    return sorted(ctx.data_root.rglob("order_confirmations/**/*.pdf"))


def parse(raw, ctx: Ctx) -> list[Confirmation]:
    docs, misses = {}, []
    for path in raw:
        digest = extract.sha256(path)
        doc = extract.cached(ctx.store, digest)
        if doc:
            docs[path] = doc
        else:
            misses.append((path, digest))

    if misses and not ctx.use_llm:
        log.info("confirmations: %d PDFs not extracted yet (use_llm=False)", len(misses))
    elif misses:
        log.info("confirmations: extracting %d PDFs", len(misses))
        with ThreadPoolExecutor(WORKERS) as pool:
            futures = {pool.submit(extract.call_llm, path): (path, digest) for path, digest in misses}
            for fut, (path, digest) in futures.items():
                try:
                    doc = fut.result()
                except Exception as e:  # not cached, so the next sync retries it
                    log.warning("extraction failed for %s: %s", ctx.rel(path), e)
                    continue
                extract.remember(ctx.store, digest, doc)  # main thread only: the store's reads are unlocked
                docs[path] = doc

    return [c for path in raw if path in docs for c in extract.to_confirmations(docs[path], ctx.rel(path))]
