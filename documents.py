"""Read every PDF once (ADR 0001): sort it (Order Confirmation, contract, Supplier Notice, other) and, for an Order
Confirmation, extract each confirmed line with its page. Called by pipeline.build; the AI is passed in.

The AI reads the text pypdf extracts, or the PDF itself when it has no text (a scan). It never sees the file name.
Results are saved by the file's sha256 in data/documents/, so a renamed file is not read again and an update only
reads new or changed documents.
"""
import base64
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Literal

import pypdf
from pydantic import BaseModel


class Line(BaseModel):
    order_number: str | None  # the Customer's purchase order number
    line_number: str | None
    part_number: str | None  # as written on the line
    customers_part_number: bool  # the document itself labels part_number as the Customer's own number
    confirmed_date: date | None
    confirmed_qty: float | None
    confirmed_price: float | None  # per unit
    currency: str | None
    drawing_rev: str | None
    page: int


class Document(BaseModel):
    kind: Literal["order_confirmation", "contract", "supplier_notice", "other"]
    language: str | None  # ISO 639-1
    document_date: date | None
    lines: list[Line]


READ = """You read one document a manufacturer (the Customer) received. Decide from its content only.
kind:
- order_confirmation: a supplier's written promise for lines of the Customer's purchase order (date, quantity, price).
- contract: agreed terms between a supplier and the Customer (supply, frame or quality agreement).
- supplier_notice: a supplier's document outside any single order (price list, shutdown, allocation, change notice).
- other: anything else.
language: ISO 639-1 code of the document's text. document_date: the date the document was written, null if none.
lines: only for an order_confirmation, one per confirmed line; [] otherwise. Copy what is written, never compute:
- order_number: the Customer's purchase order number the line confirms. line_number: as written.
- part_number: the part number on the line. customers_part_number: true only when the document labels it as the
  Customer's number (e.g. "your part no."); a supplier's own article number is false.
- confirmed_date: the delivery date the supplier confirms. Numbers: read the document's own decimal and thousands
  separators. confirmed_price: price per unit. drawing_rev: drawing or revision index, if stated.
- page: the page the line is on (pages are marked "--- page N ---").
Leave a field null when the document does not state it."""


def text_pages(raw):
    """Text per page; [] when pypdf finds none (a scan) or cannot open the file."""
    try:
        pages = [p.extract_text() or "" for p in pypdf.PdfReader(io.BytesIO(raw)).pages]
    except Exception:  # noqa: BLE001 - a PDF pypdf cannot open still goes to the AI as a file
        return []
    return pages if any(t.strip() for t in pages) else []


def read(raw, ai):
    pages = text_pages(raw)
    if pages:
        content = "\n".join(f"--- page {i} ---\n{t}" for i, t in enumerate(pages, 1))
    else:
        content = [{"role": "user", "content": [
            {"type": "input_file", "filename": "document.pdf",
             "file_data": "data:application/pdf;base64," + base64.b64encode(raw).decode()},
            {"type": "input_text", "text": "The document is attached; it has no text layer."}]}]
    return ai(READ, content, Document)


def claims(doc):
    """Order Confirmation lines as Claims (fields of pipeline.OBJECTS['order_confirmation'] plus _row = page), and
    lines that cannot be one (row, reason). A Supplier Part Number stays raw: radar maps it only by proof."""
    if doc.kind != "order_confirmation":
        return [], []
    ok, bad = [], []
    for ln in doc.lines:
        if not ln.order_number:
            bad.append((ln.page, "confirmed line names no order number"))
            continue
        ok.append({"_row": ln.page, "order_number": ln.order_number, "line_number": ln.line_number,
                   "part_id": ln.part_number if ln.customers_part_number else None,
                   "supplier_part_number": None if ln.customers_part_number else ln.part_number,
                   "confirmed_date": ln.confirmed_date and ln.confirmed_date.isoformat(),
                   "confirmed_qty": ln.confirmed_qty, "confirmed_price": ln.confirmed_price, "currency": ln.currency,
                   "drawing_rev": ln.drawing_rev, "language": doc.language,
                   "received_at": doc.document_date and doc.document_date.isoformat()})
    return ok, bad


def read_all(source, out, ai):
    """Every PDF under source: [(rel, path, sha256, Document or the error)]. New fingerprints go to the AI at once;
    each result is saved as soon as it arrives, so a failed run loses no AI work. A copy of an already listed file
    (same fingerprint) is skipped: its Claims would only repeat."""
    cache = out / "documents"
    cache.mkdir(parents=True, exist_ok=True)
    found, seen = [], set()
    for path in sorted(p for p in source.rglob("*") if p.suffix.lower() == ".pdf"):
        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        if sha not in seen:
            seen.add(sha)
            found.append((path.relative_to(source).as_posix(), path, sha, raw))

    def one(item):
        rel, path, sha, raw = item
        saved = cache / f"{sha}.json"
        if saved.exists():
            return rel, path, sha, Document(**json.loads(saved.read_text(encoding="utf-8"))["document"])
        try:
            doc = read(raw, ai)
        except Exception as e:  # noqa: BLE001 - one unreadable document never stops a run; tried again next run
            return rel, path, sha, e
        saved.write_text(json.dumps({"example_source": rel, "document": doc.model_dump(mode="json")},
                                    indent=1, ensure_ascii=False), encoding="utf-8")
        return rel, path, sha, doc

    todo = sum(not (cache / f"{sha}.json").exists() for _, _, sha, _ in found)
    if todo:
        print(f"AI reads {todo} new documents ...")
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(one, found))
