# 01 State tools (read-only tools over the processed data)

Status: round 2. Baseline: `docs/toolkit/README.md` section 3. Vocabulary: `CONTEXT.md`.

## 0. Ground rules

- All tools: `layer="state"`, `side_effect="read"`. Open `data/claims.sqlite` read-only.
- Tools read **only resolved tables** (section 1), never raw Claim tables and never `needs_a_look` rows. `needs_a_look` only shows up as `data_gaps` (whole files left out).
- Inputs are IDs, outputs typed objects, each with `sources: list[Source]` (evidence for emails). Missing = `None` plus the field name in `missing`, never `0` or `""`.
- Unknown id returns `None` / `[]`. Lists capped at 50 rows with `truncated: bool`. `today` comes from an injected clock.

```python
class Source(BaseModel): src_file: str; src_row: int | None; src_time: str
class DataGap(BaseModel): src_file: str; object: str | None; reason: str
```

## 1. Required from the data factory

Decision: `resolve.py` (shared by `radar.py` and the tools: `load`, `when`, `pick`, per-file netting of lines, shipment merge) and the tables below are written by `radar.py`. They carry the "newest Claim wins" result; Cancellation Lines are already netted.

**`order_state`**, one row per (order_number, part_id):

| Column | Meaning |
|---|---|
| order_number, part_id, supplier_id | key, supplier |
| line_numbers | json list |
| ordered_qty, received_qty, open_qty | net of Cancellation Lines; receipts deduped; `open = max(ordered - received, 0)` |
| unit_price, currency | from the newest Claim |
| order_date, requested_date, promised_date | as stated; `promised_date` NULL = no confirmation read |
| due_date, due_basis | promised else requested (`promised`/`requested`/`none`), as radar counts it |
| status | `open`/`awaiting_approval`/`delivered`/`cancelled` (radar's state rule) |
| has_conflict | 1 if a `conflicts` row names this order and part |
| src_file, src_row, src_time | evidence of the winning Claim |

**`shipment_state`**, one row per `reference`: `shipment_id, eta, eta_prev` (older Claim's eta, for slip), `status, updated_at, carries` (json of [order, part] pairs, part `*` = not named), `split_unknown` (order also on other shipments), `has_conflict, src_file, src_row, src_time`.

**`run_out`** (exists), change `next_arrival` into columns `next_arrival_date, next_arrival_qty, next_arrival_basis` (shipment/receipt/promised/requested), keep `note`; add `built_in_into`.

**`conflicts`** (exists), add `object, key, field` (json key) next to `fact, used, claims`; also record price, promised_date, status, supplier email conflicts.

**Resolved views of the other objects** (same rule, one row per key): `supplier_now`, `agreed_terms_now` (per part, supplier; supplier NULL kept), `stock_now` (per part: totals per file, newest file, smaller on tie), `receipt_state` (goods receipts deduped), `bom_now` (newest file per product and part, valid_from/to kept), `plan_now` (units_per_day, week/5 filled).

**`order_confirmation`** (proposed new object, docs 02 and 03 may rely on it once built): one row per (order_number, part_id, confirmation received)

| Column | Meaning |
|---|---|
| order_number, line_number, part_id, supplier_id | what is confirmed |
| confirmed_date, confirmed_qty, confirmed_price, currency | the Supplier's promise (any may be NULL) |
| received_at | when the Supplier sent it (email/portal time) |
| source_file, source_row (or page) | Claim evidence |

Feed: Recipes for email/PDF confirmations. `order_state` gains `confirmed_date, confirmed_qty, confirmed_price` from the newest row; `due_date` then prefers `confirmed_date`.

**Until `order_confirmation` exists** ("missing confirmation" degrades): unconfirmed = `order_state.promised_date IS NULL`; `confirmed_qty` and `confirmed_price` are always `None` (so supplier price/quantity changes cannot be detected from a confirmation, only from a changed Order Line). Tools return `confirmation_source="order_line.promised_date"` so judgment tools know the signal is weak (cannot tell "never confirmed" from "confirmation not read").

## 2. Tool specs

### 2.1 `get_order_line`
**Description:** Look up purchase order positions by order number (and Part). Returns net ordered, received and open quantity, price, the date we requested, the date the Supplier confirmed (null = not confirmed) and the date we are counting on. Use it first in any case that starts from an order. Do not chase cancelled or delivered lines.

```python
class OrderLine(BaseModel):
    order_number: str; part_id: str; supplier_id: str | None; line_numbers: list[str]
    ordered_qty: float; received_qty: float; open_qty: float
    unit_price: float | None; currency: str | None
    order_date: str | None; requested_date: str | None; promised_date: str | None
    confirmed_qty: float | None; confirmed_price: float | None     # None until order_confirmation exists
    due_date: str | None; due_basis: Literal["confirmed","promised","requested","none"]
    status: Literal["open","awaiting_approval","delivered","cancelled"]
    days_overdue: int | None; has_conflict: bool
    missing: list[str]; sources: list[Source]
def get_order_line(order_number: str, part_id: str | None = None) -> list[OrderLine]
```
Notes: `SELECT FROM order_state`. `days_overdue` = today - due_date when open and past. `awaiting_approval` is returned but radar does not count it. Fully netted line returns `cancelled`.

### 2.2 `list_open_order_lines`
**Description:** List open Order Lines, most urgent first (earliest Run-out Day of the Part). Use it to find what to chase. `line_stopper=true` keeps late lines whose arrival falls after the Run-out Day.

```python
class ChaseCandidate(BaseModel):
    line: OrderLine; run_out_day: str | None; run_out_note: str; line_stopper: bool; priority_rank: int
def list_open_order_lines(supplier_id: str | None = None, part_id: str | None = None, unconfirmed_only: bool = False,
                          overdue_only: bool = False, line_stopper: bool = False, limit: int = 50) -> list[ChaseCandidate]
```
Notes: `order_state` (status `open`) join `run_out`; order by `run_out_day` NULLs last. NULL run-out is not safe (Built-in, left-out file): sort last, return the note. Line Stopper = arrival (`next_arrival_date` if a shipment carries it, else `due_date`) > `run_out_day`.

### 2.3 `get_agreed_terms`
**Description:** Agreed Terms for a Part with a Supplier: price, currency, lead time, minimum order, free-text note. The reference when an order or confirmation looks off. No row means no known contract: do not invent a price.

```python
class AgreedTerms(BaseModel):
    part_id: str; supplier_id: str | None; unit_price: float | None; currency: str | None
    lead_time_days: float | None; min_order_qty: float | None; note: str | None
    supplier_known: bool; has_conflict: bool; sources: list[Source]
def get_agreed_terms(part_id: str, supplier_id: str | None = None) -> list[AgreedTerms]
```
Notes: `agreed_terms_now`. Exact supplier match first, then NULL-supplier rows with `supplier_known=False` (not binding). Never compare across currencies. No tolerance or change-rule field exists: tolerance comes from customer config.

### 2.4 `get_supplier`
**Description:** Contact data of a known Supplier (name, country, email, language to write in) and counts of open and late lines. Agents may only contact Suppliers that exist here.

```python
class Supplier(BaseModel):
    supplier_id: str; name: str | None; country: str | None; email: str | None; language: str | None
    open_lines: int; late_lines: int; missing: list[str]
def get_supplier(supplier_id: str) -> Supplier | None
```
Notes: `supplier_now` + counts from `order_state`. Email NULL: `missing=["email"]`, action tools refuse, agent escalates. Supplier id on orders but no row: `None`.

### 2.5 `list_known_suppliers`
**Description:** All Suppliers we hold in memory, optionally those that already deliver a Part. The only pool allowed for RFQs.

```python
def list_known_suppliers(part_id: str | None = None) -> list[Supplier]
```
Notes: `supplier_now`; with `part_id`: suppliers in `agreed_terms_now` or `order_state` for it.

### 2.6 `find_alternative_suppliers`
**Description:** Known Suppliers that could cover a Part when the current one cannot. Ranked by evidence: supplies this Part in past orders or terms, then supplies Parts used in the same products. Excludes the failing Supplier. Returns candidates only; contacting one is an action, placing the order is a commit for a human.

```python
class Candidate(BaseModel):
    supplier: Supplier
    basis: Literal["terms_for_part","past_orders_for_part","similar_parts","same_product_parts"]
    evidence_parts: list[str]; last_order_date: str | None
    terms: AgreedTerms | None                   # price, lead time, min order if known
    open_lines: int; late_lines: int            # reliability signal
def find_alternative_suppliers(part_id: str, exclude_supplier_ids: list[str] = [], limit: int = 5) -> list[Candidate]
```
Notes: (1) `agreed_terms_now` where part, supplier not excluded: `terms_for_part`. (2) `order_state` for the part with status delivered or received_qty > 0: `past_orders_for_part`. (3) suppliers via `order_state` of other Parts whose names share a word of 4+ letters (e.g. "die-cast aluminium"): `similar_parts`, standing in for a part category the data does not carry. (4) `bom_now` products containing the Part, their other Parts, suppliers of those via `order_state`: `same_product_parts` (weak). Rank 1 < 2 < 3 < 4, then fewer `late_lines`. Drop suppliers with NULL email (cannot be asked), list them in `unreachable`. Empty list is a valid answer: escalate. Never returns suppliers outside `supplier_now`.

### 2.7 `get_shipments`
**Description:** Shipments (left the Supplier, not yet arrived) carrying an order or Part, with expected arrival, status and slip. `[]` means nothing known on the way, not nothing on the way.

```python
class Shipment(BaseModel):
    reference: str; shipment_id: str | None; order_numbers: list[str]; part_ids: list[str]; quantity: float | None
    eta: str | None; eta_prev: str | None; eta_slipped_days: int | None; status: str | None; updated_at: str | None
    split_unknown: bool; has_conflict: bool; sources: list[Source]
def get_shipments(order_number: str | None = None, part_id: str | None = None) -> list[Shipment]
```
Notes: `shipment_state`, match `carries` on (order, part) or (order, `*`). `split_unknown=True`: radar counts the order in full on the last shipment (may over-alarm). Status delivered with no receipt in `receipt_state` is a data-mismatch signal.

### 2.8 `get_receipts`
**Description:** Goods Receipts booked for an order or Part: what actually arrived and when.

```python
class Receipt(BaseModel): order_number: str; part_id: str; quantity: float; receipt_date: str | None; delivery_note: str | None; source: Source
class Receipts(BaseModel): receipts: list[Receipt]; total_qty: float; after_stock_count_qty: float
def get_receipts(order_number: str | None = None, part_id: str | None = None) -> Receipts
```
Notes: `receipt_state` (deduped). `after_stock_count_qty` = receipts dated after `stock_now.as_of` (not yet in Stock). Negative quantities (returns) kept.

### 2.9 `get_stock`
**Description:** Quantity of a Part held and the day of the count. Quantity is null (not 0) when a stock file was left out; see `data_gaps`.

```python
class StockLevel(BaseModel): part_id: str; quantity: float | None; as_of: str | None; data_gaps: list[DataGap]; has_conflict: bool; sources: list[Source]
def get_stock(part_id: str) -> StockLevel | None
```

### 2.10 `get_run_out`
**Description:** Run-out Day of a Part (first production day stock plus arrivals no longer cover use), daily use, next arrival, and what to trust less. Null `run_out_day` is not "safe": read `note`.

```python
class RunOut(BaseModel):
    part_id: str; name: str | None; stock: float | None; daily_use: float
    run_out_day: str | None; days_left: int | None
    next_arrival_date: str | None; next_arrival_qty: float | None; next_arrival_basis: str | None
    note: str; built_in_into: str | None; data_gaps: list[DataGap]
def get_run_out(part_id: str) -> RunOut | None
```
Notes: `run_out` row; `days_left` in production days (Mon-Fri). Built-in Part: follow `built_in_into` for urgency. Stock NULL with a stock gap: state it.

### 2.11 `get_bom_and_plan`
**Description:** Which products a Part goes into, quantity per product, validity, and planned units per day. Shows what production a supplier failure hits.

```python
class PartUse(BaseModel): product_id: str; qty_per: float; valid_from: str | None; valid_to: str | None; units_per_day: float | None; daily_need: float | None
class BomAndPlan(BaseModel): part_id: str; uses: list[PartUse]; built_in_into: str | None; sources: list[Source]
def get_bom_and_plan(part_id: str) -> BomAndPlan
```
Notes: `bom_now` x `plan_now`; drop lines with `valid_to < today`. Built-in Part: report the host's uses.

### 2.12 `get_conflicts`
**Description:** Claims that disagree about a fact on an order, Part or shipment: the value in use and every disagreeing Claim with file and row. Cite them; do not pick a side.

```python
class Conflict(BaseModel): fact: str; field: str; used: str; claims: list[str]
def get_conflicts(order_number: str | None = None, part_id: str | None = None, reference: str | None = None) -> list[Conflict]
```
Notes: `conflicts` filtered on the new `object/key` columns (today only a free-text `fact`, so a `LIKE` fallback).

### 2.13 `get_price_history`
**Description:** Prices paid for a Part (optionally one Supplier) on earlier orders, newest first. Shows whether a price change is new or a repeat.

```python
class PricePoint(BaseModel): order_number: str; order_date: str | None; unit_price: float; currency: str | None; supplier_id: str | None
def get_price_history(part_id: str, supplier_id: str | None = None, limit: int = 10) -> list[PricePoint]
```
Notes: `order_state` for the pair, status != cancelled, `unit_price` not NULL, by `order_date` desc. Same currency only. Only source today; see G4.

`get_case_history` (past emails and outcomes of this case) is a case tool: see `04-case-memory.md`.

## 3. Per-escalation views

Bundle input lists, not new tools.

| Escalation | Tools | Handling |
|---|---|---|
| Late / missing confirmation | `get_order_line`, `get_agreed_terms`, `get_supplier`, `list_open_order_lines(unconfirmed_only)` | Unconfirmed = `due_basis != confirmed` (degraded: `promised_date IS NULL`); compare order age to `lead_time_days` |
| Shipment delay | `get_order_line`, `get_shipments`, `get_run_out`, `get_supplier` | Past due, no shipment, no receipt: "overdue, no new date"; arrival vs Run-out Day |
| Price change | `get_agreed_terms`, `get_order_line`, `get_price_history` | Different currency or NULL supplier on terms: unknown, never compare |
| Quantity change | `get_order_line`, `get_receipts`, `get_run_out` | Cancellation Lines already netted; short delivery = `open_qty > 0` after receipt |
| Supplier cannot deliver | `get_bom_and_plan`, `get_run_out`, `get_agreed_terms`, `list_known_suppliers`, `find_alternative_suppliers` | Built-in Part: look at host; pass failing supplier in `exclude_supplier_ids` |
| Data mismatch | `get_order_line`, `get_receipts`, `get_stock`, `get_conflicts`, `get_shipments` | Quote Claims, never pick one; name what `needs_a_look` waits on |

## 4. Remaining gaps

| # | Gap | Fix |
|---|---|---|
| G1 | No Supplier Notice object (price lists, shutdowns); price lists land in `agreed_terms` with NULL supplier | `supplier_notice` (supplier_id, kind, effective_date, text, src) |
| G2 | No Supplier Part Number mapping | mapping object, so confirmations quoting `R-7781` match |
| G3 | Agreed Terms carry no tolerance or change rules | tolerance in customer config; `note` as evidence only |
| G4 | No price history except old Order Lines; `agreed_terms` unversioned | keep every terms Claim with `valid_from` |
| G5 | No part category, so alternatives are weak | allow a `category` field on `part` |
| G6 | A newer stock snapshot may count a receipt twice | `after_stock_count_qty` makes it visible; fix in radar |

## Session log

- Round 2: all tools now read resolved tables only; added "Required from the data factory" (order_state, shipment_state, run_out columns, resolved views, conflicts keys, proposed `order_confirmation`) and the degraded mode (`promised_date IS NULL`, confirmed qty/price None).
- Dropped `get_case_history` to doc 04; added `find_alternative_suppliers` (terms, past orders, same-product Parts; excludes failing supplier; unreachable suppliers without email listed apart).
- Trimmed from about 270 lines to about 230; prose cut, tables and code kept.
- Unsure: the `same_product_parts` ranking is weak without a part category; whether `order_confirmation` rows can really be fed from emails/PDFs by Recipes.
- Unsure: `due_basis` gets a `confirmed` value only once `order_confirmation` exists; docs 02 and 03 must handle both modes. Nothing tested against a real `claims.sqlite`.
