# Architecture: from portal files to Run-out Days

The data pipeline turns a Customer's files, as they come, into one Run-out Day per part: the first production day the stock no longer covers. The Supplier Chaser reads that result next.

Nothing in the code is written for one Customer. Each new Layout gets a Recipe, so a new Customer needs new Recipes, not new code (ADR 0001). Terms in capitals (Claim, Layout, Recipe) are defined in [`CONTEXT.md`](../CONTEXT.md).

## The parts

```mermaid
flowchart LR
  portal["Lio portal API"] -- "Source Files" --> sync["sync.py"]
  sync -- "data/portal + change log" --> pipeline["pipeline.py"]
  pipeline -- "Claims in SQLite" --> radar["radar.py"]
  radar -- "resolved tables + run_out" --> chaser["Supplier Chaser tools (toolkit/)"]
  pipeline <-. "draft and check a Recipe; read each PDF once" .-> ai["OpenAI API"]
  pipeline <-. "questions the data can't answer" .-> person["Person"]
  radar <-. "Built-in Part?" .-> ai
  radar <-. "Built-in Part?" .-> person
```

| Part | Job | Writes |
|---|---|---|
| `sync.py` | Mirrors the portal, once or every N minutes (`--every 5`). Keeps the old copy of every file it replaces or removes. | `data/portal/`, `data/portal-history/`, `data/portal-changes.jsonl` |
| `pipeline.py` | Finds each table's Layout by its header row, gets a proven Recipe for it, then reads every row strictly into Claims. Has `documents.py` read every PDF. | `data/recipes/*.json`, `data/documents/<sha256>.json`, `claim_*` tables in `data/claims.sqlite` |
| `radar.py` | Combines the Claims into one value per fact (the resolved tables), detects Built-in Parts, walks production days to each part's Run-out Day | resolved tables, `run_out` and `conflicts` in `data/claims.sqlite`, `data/decisions.json` |

Everything under `data/` is git-ignored: Customer data never enters the repo.

## The pipeline, step by step

1. **Mirror the portal** (`sync.py`). Copy every file into `data/portal`. Each new, changed or removed file adds one line to the change log, with the time of the sync.
2. **Find the Layout** (`pipeline.py`). A table's Layout is its header row, never its file name, so a renamed file keeps its Recipe.
3. **Write a Recipe.** For a Layout with no Recipe yet, the AI drafts one from the column names and the first 25 rows: which business objects the table holds, which column fills which field, and how values are written (date format, decimal comma, ID template, the meaning of each status code).
4. **Prove the Recipe.** The AI checks the draft against evidence from this table and the Customer's other tables. What the data proves is accepted. What it can't prove becomes a question for a person, answered once and saved in the Recipe (ADR 0003).
5. **Read rows into Claims.** Plain code applies the Recipe to every row. Each Claim keeps its Source File, row number and file time. The same input always gives the same Claims.
6. **Read the documents** (`documents.py`). Every PDF goes to the AI once, as the text pypdf extracts (page by page, no file name) or, for a scan without text, as the PDF itself. The AI sorts it (Order Confirmation, contract, Supplier Notice, other) and, for an Order Confirmation, copies each confirmed line: order and line number, part number, date, quantity, price, currency, drawing revision, page. The result is saved under the file's sha256, so a renamed file is not read again and an update reads only new or changed PDFs. Each line becomes a Claim with the page as its row. A part number stays a raw Supplier Part Number unless the document labels it as the Customer's. A document the AI could not read goes to the Needs-a-Look List and is tried again next run.
7. **Set aside what fails.** A row that doesn't fit its Recipe goes to the Needs-a-Look List with the reason. If more than half of a table's rows for one business object fail, all of that object's rows from that table are left out and named in a warning; the table's other objects are still read. Nothing is guessed.
8. **Combine the Claims** (`radar.py`). When files disagree about a fact, the newest Claim wins: the file's change time first, then the row's own time. A tie goes to the most cautious value (ADR 0002). Disagreements are kept in the `conflicts` table, keyed by object, key and field. The result is written as resolved tables, one row per fact (section D). An Order Confirmation's line is matched to a Part only by proof: the Customer's number on it, a Supplier Part Number that is exactly a Customer part number, or the order line it names.
9. **Find Built-in Parts.** A part the plan uses but that is never ordered or received may arrive fitted inside another part. The AI decides only on proof; otherwise a person does. The decision is saved in `decisions.json`.
10. **Walk to the Run-out Day.** Start from the stock, add arrivals on the day they land (a goods receipt dated after the stock count; else the shipment ETA; else the date of the newest Order Confirmation; else the promised date; else the requested date, labelled as not confirmed), subtract each day's use from the Production Plan and Bill of Materials, and stop on the first day the stock can't cover the use. Overdue orders and orders not yet approved are not counted; they appear in the note.

## The output

The examples below come from the made-up German Customer in [`test_pipeline.py`](../tests/data_factory/test_pipeline.py).

### A. Recipe: one per Layout

`data/recipes/<hash of the header>.json`. Abridged: four of the eight fields are shown.

```json
{
  "header": ["Bestell-Nr.", "Pos.", "Lieferant", "Artikel", "Menge", "Preis", "Liefertermin", "Status"],
  "example_source": "einkauf/Bestellungen.csv",
  "recipe": {
    "header_row": 1,
    "objects": [
      {
        "object": "order_line",
        "fields": [
          {"field": "supplier_id", "column": "Lieferant", "date_format": null, "decimal": null, "thousands": null, "id_template": "L-{:03d}", "split": null, "values": null},
          {"field": "quantity", "column": "Menge", "date_format": null, "decimal": ",", "thousands": ".", "id_template": null, "split": null, "values": null},
          {"field": "promised_date", "column": "Liefertermin", "date_format": "%d.%m.%Y", "decimal": null, "thousands": null, "id_template": null, "split": null, "values": null},
          {"field": "status", "column": "Status", "date_format": null, "decimal": null, "thousands": null, "id_template": null, "split": null, "values": [{"raw": "offen", "value": "open"}, {"raw": "storniert", "value": "open"}, {"raw": "geliefert", "value": "delivered"}]}
        ]
      }
    ],
    "notes": ""
  },
  "proven": [],
  "questions": [
    {"object": "order_line", "field": "status", "raw": "storniert", "question": "storniert: cancelled?", "options": ["cancelled", "open"]}
  ],
  "answers": {"order_line.status=storniert": "cancelled"},
  "accepted_by": "ai (evidence) + person (1 answered, 0 open)"
}
```

Read as a mapping:

| Their column | Our field | Read as |
|---|---|---|
| `Lieferant` | `supplier_id` | bare number `7` becomes `L-007` |
| `Menge` | `quantity` | decimal comma, thousands dot: `1.200` is 1,200 |
| `Liefertermin` | `promised_date` | date `DD.MM.YYYY` |
| `Status` | `status` | `offen` is open, `storniert` is cancelled, `geliefert` is delivered |

The AI's draft read `storniert` as open. It couldn't prove that, so it asked, and a person answered cancelled. The answer is saved in `answers` and overrides the draft whenever rows are read. `proven` lists one sentence of evidence for each choice the data proves; this hand-written test Recipe has none.

### B. Claims: one per fact, with where it came from

One SQLite table per business object, named `claim_<object>`: `part`, `supplier`, `agreed_terms`, `order_line`, `goods_receipt`, `shipment`, `stock`, `production_plan`, `order_confirmation`, `bom`. The fields of each come from `OBJECTS` in [`pipeline.py`](../pipeline.py). Every row also carries `src_file`, `src_row` and `src_time`.

```json
[
  {"order_number": "4711", "line_number": "10", "supplier_id": "L-007", "part_id": "P-ROT", "quantity": 1200.0,
   "unit_price": 3.5, "promised_date": "2027-01-20", "status": "open",
   "src_file": "einkauf/Bestellungen.csv", "src_row": 2, "src_time": "2026-12-11T23:00:00+01:00"},
  {"order_number": "4712", "line_number": "20", "supplier_id": "L-007", "part_id": "P-ROT", "quantity": -500.0,
   "unit_price": 3.5, "promised_date": "2027-01-05", "status": "cancelled",
   "src_file": "einkauf/Bestellungen.csv", "src_row": 3, "src_time": "2026-12-11T23:00:00+01:00"}
]
```

Empty fields (`currency`, `order_date`, `requested_date`, `delivered_date`) are left out above. The second line has a negative quantity and the status `cancelled`, so it is counted as a Cancellation Line: it subtracts from its order.

The `document` table lists every PDF read: `src_file`, `fingerprint`, `kind`, `language`.

Rows that could not be read go to `needs_a_look`. A row number of `null` means a whole table was left out, or, when `object` is filled, that object's rows from it:

| `src_file` | `src_row` | `object` | `reason` |
|---|---|---|---|
| `kaputt.xlsx` | | | cannot be read: File is not a zip file |
| `einkauf/Bestellungen.csv` | 4 | `order_line` | promised_date (Liefertermin): '13/02/2027' does not fit date format '%d.%m.%Y' |
| `einkauf/Bestellungen.csv` | 11 | `order_line` | only 1 of 8 columns filled: looks like a note, not a data row |

### C. `run_out`: one row per part

What the Supplier Chaser reads. Columns: `part_id`, `name`, `stock`, `daily_use`, `run_out_day` (null when the part doesn't run out within 180 production days, is built in, isn't used by the plan, or has no stock while a stock file is left out), `next_arrival` (as text) and its parts `next_arrival_date`, `next_arrival_qty`, `next_arrival_basis` (receipt, shipment, confirmed, promised or requested), `note`, `built_in_into`.

```json
[
  {"part_id": "P-IMP", "name": "Impeller", "stock": 500.0, "daily_use": 200.0, "run_out_day": "2026-12-16",
   "next_arrival": null, "note": "order data incomplete: kaputt.xlsx left out"},
  {"part_id": "P-ROT", "name": "Rotor", "stock": 2000.0, "daily_use": 100.0, "run_out_day": "2027-01-11",
   "next_arrival": "2027-01-15 1200 order 4711 (shipment C2)",
   "note": "order 4711 also on C1 (2027-01-08): split unknown, all counted on C2; order data incomplete: kaputt.xlsx left out"},
  {"part_id": "M-1", "name": "Magnet", "stock": 0.0, "daily_use": 400.0, "run_out_day": null,
   "next_arrival": null, "note": "Built-in Part: arrives inside P-ROT (person: supplier note)"}
]
```

| Run-out Day | Part | Stock | Use / day | Next arrival |
|---|---|---|---|---|
| 2026-12-16 | P-IMP Impeller | 500 | 200 | none |
| 2027-01-11 | P-ROT Rotor | 2,000 | 100 | 1,200 on shipment C2, 15 Jan |
| none | M-1 Magnet | 0 | 400 | built into P-ROT |

The `note` column says what to trust less: a file that was left out, an order split across shipments in unknown parts, an order that is overdue or not yet approved.

### D. Resolved tables: one row per fact

What the tools in `toolkit/` read (columns as in [`docs/toolkit/01-state-tools.md`](toolkit/01-state-tools.md) section 1). Every row cites the Claim it comes from (`src_file`, `src_row`, `src_time`), and `has_conflict` marks a fact with a row in `conflicts`.

| Table | One row per | Notes |
|---|---|---|
| `order_state` | order and part | `ordered_qty` net of Cancellation Lines, `received_qty`, `open_qty`, `line_numbers` (JSON), `due_date` with `due_basis` (confirmed, promised, requested, none), `confirmed_date/qty/price` from the newest Order Confirmation, `status` |
| `order_confirmation` | confirmed line | written only when there are confirmations; without it the tools know a missing confirmation may just be unread |
| `receipt_state` | Goods Receipt | the same receipt in two exports counts once |
| `shipment_state` | reference | `eta`, `eta_prev` (an older Claim's ETA), `carries` (JSON order/part pairs), `split_unknown` |
| `part`, `supplier`, `agreed_terms`, `stock`, `bom`, `production_plan` | key of the object | newest Claim wins; `stock` is totalled per file first; `bom` keeps the newest file's lines; `units_per_day` filled from weekly figures |
| `data_gaps` | file left out | `src_file`, `object`, `reason` |

## Run it

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m data_factory.sync
.venv\Scripts\python -m data_factory.pipeline
.venv\Scripts\python -m data_factory.radar
```

Keys go in `.env` (copy `.env.example`): `LIO_TOKEN` for `sync.py`, `OPENAI_API_KEY` for the AI steps, `OPENAI_DATA_MODEL` for the model. The offline checks need no keys:

```powershell
.venv\Scripts\python -m pytest tests/data_factory/test_pipeline.py
.venv\Scripts\python -m pytest tests/data_factory/test_sync.py
.venv\Scripts\python -m pytest tests/data_factory/test_documents.py
```

## Known gaps

- Supplier price lists without a supplier column give Agreed Terms with no `supplier_id`.
- An order split across several shipments in unknown parts is counted in full on the latest one: cautious, and may raise a false alarm.
- A stock snapshot newer than the goods-receipts export can count one delivery twice.
- There is no holiday calendar: Monday to Friday are production days.
- Word files are not read yet, and contracts and Supplier Notices are only sorted, not extracted.
- An Order Confirmation's date is used over the order export's promised date even when the export changed later (the export's file time moves on every sync); the difference is kept as a Conflict.
