"""Turn a Customer's files into Claims: data/portal/** (every CSV, spreadsheet sheet and PDF) -> data/claims.sqlite.

    python -m data_factory.pipeline

Each table is read through the Recipe of its Layout (data/recipes/*.json, matched by its header row, never by file
name). A Layout without a Recipe goes to the AI: it drafts one from the header and ~25 rows, plain code applies the
draft to every row, and the AI checks its draft against that evidence and against the Customer's other tables.
What the evidence proves is accepted; what it cannot prove becomes a question in the terminal, and until a person
answers, the uncertain part is not used. Then every row is read strictly: a value that does not fit its Recipe
goes to the Needs-a-Look List with the reason. It is never guessed. PDFs are read once by the AI (documents.py).
Claims of each business object go to table claim_<object>; radar.py writes the resolved tables next to them.
"""
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import openpyxl
from pydantic import BaseModel

from data_factory import documents, sync

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

# The business objects: the same for every Customer. field: (kind, required, meaning)
OBJECTS = {
    "part": {
        "part_id": ("id", True, "the Customer's own part number"),
        "name": ("text", False, "part description"),
        "unit": ("text", False, "unit of measure"),
    },
    "supplier": {
        "supplier_id": ("id", True, "the Customer's number for the supplier"),
        "name": ("text", False, "supplier name"),
        "country": ("text", False, "country"),
        "email": ("text", False, "contact email address"),
        "language": ("text", False, "language the supplier writes in"),
    },
    "agreed_terms": {
        "part_id": ("id", True, "part the terms are for"),
        "supplier_id": ("id", False, "supplier the terms are with"),
        "unit_price": ("number", False, "agreed price per unit"),
        "currency": ("text", False, "currency of the price"),
        "lead_time_days": ("number", False, "agreed lead time in days"),
        "min_order_qty": ("number", False, "minimum order quantity"),
        "note": ("text", False, "free-text remark about this part"),
    },
    "order_line": {
        "order_number": ("id", True, "purchase order number"),
        "line_number": ("id", False, "line within the order"),
        "supplier_id": ("id", False, "supplier the order went to"),
        "part_id": ("id", True, "part ordered"),
        "quantity": ("number", True, "quantity ordered"),
        "unit_price": ("number", False, "price per unit on the order"),
        "currency": ("text", False, "currency of the price"),
        "order_date": ("date", False, "date the order was placed"),
        "requested_date": ("date", False, "delivery date the Customer asked for"),
        "promised_date": ("date", False, "delivery date the supplier confirmed"),
        "delivered_date": ("date", False, "date the goods actually arrived"),
        "status": ("enum", False, "state of the line"),
    },
    "goods_receipt": {
        "order_number": ("id", True, "purchase order the goods belong to"),
        "part_id": ("id", True, "part received"),
        "quantity": ("number", True, "quantity received"),
        "receipt_date": ("date", False, "date received"),
        "delivery_note": ("text", False, "delivery note number"),
    },
    "shipment": {
        "reference": ("text", True, "container number, air waybill or truck reference"),
        "shipment_id": ("id", False, "the Customer's shipment number"),
        "order_numbers": ("list", False, "purchase order numbers on board"),
        "part_ids": ("list", False, "part numbers on board"),
        "quantity": ("number", False, "quantity on board"),
        "eta": ("date", False, "expected arrival date"),
        "status": ("text", False, "where the shipment is"),
        "updated_at": ("timestamp", False, "when this row was last updated"),
    },
    "stock": {
        "part_id": ("id", True, "part in stock"),
        "quantity": ("number", True, "quantity on hand"),
        "as_of": ("date", False, "date of the stock figure"),
    },
    "production_plan": {
        "product_id": ("id", True, "finished product"),
        "units_per_week": ("number", False, "planned output per week"),
        "units_per_day": ("number", False, "planned output per production day"),
    },
    "order_confirmation": {
        "order_number": ("id", True, "purchase order the supplier confirms"),
        "line_number": ("id", False, "line within the order"),
        "part_id": ("id", False, "the Customer's part number, when the confirmation writes it"),
        "supplier_part_number": ("text", False, "the supplier's own number for the part"),
        "confirmed_date": ("date", False, "delivery date the supplier confirms"),
        "confirmed_qty": ("number", False, "quantity the supplier confirms"),
        "confirmed_price": ("number", False, "price per unit the supplier confirms"),
        "currency": ("text", False, "currency of the price"),
        "drawing_rev": ("text", False, "drawing or revision index"),
        "language": ("text", False, "language the confirmation is written in"),
        "received_at": ("date", False, "date of the confirmation"),
    },
    "bom": {
        "product_id": ("id", True, "finished product"),
        "part_id": ("id", True, "part that goes into it"),
        "qty_per": ("number", True, "how many of the part go into one product"),
        "valid_from": ("date", False, "first day this line applies"),
        "valid_to": ("date", False, "last day this line applies"),
    },
}
ENUMS = {("order_line", "status"): ["open", "awaiting_approval", "delivered", "cancelled"]}


class Value(BaseModel):
    raw: str
    value: str


class Field(BaseModel):
    field: str
    column: str
    date_format: str | None  # strptime format, only for dates written as text
    decimal: str | None  # "." or ",", only for numbers written as text
    thousands: str | None  # thousands separator or null
    id_template: str | None  # e.g. "S-{:04d}" when the IDs here are bare numbers
    split: str | None  # separator, only for list fields
    values: list[Value] | None  # meaning of each raw value, only for enum fields


class ObjectMap(BaseModel):
    object: str
    fields: list[Field]


class Recipe(BaseModel):
    header_row: int
    objects: list[ObjectMap]
    notes: str


class Proof(BaseModel):
    object: str
    field: str
    evidence: str


class Question(BaseModel):
    object: str
    field: str
    raw: str | None  # the enum value asked about, or null when the question is which column fits
    question: str
    options: list[str]


class Checked(BaseModel):
    recipe: Recipe
    proven: list[Proof]
    questions: list[Question]


# ---------- reading tables ----------

def read_csv(raw):
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:  # older Windows exports; a byte cp1252 lacks shows as U+FFFD, never as a guess
            text = raw.decode("cp1252", errors="replace")
    sample = "\n".join(text.split("\n")[:20])
    try:
        delim = csv.Sniffer().sniff(sample, ",;\t|").delimiter
    except csv.Error:  # a title line, "sep=;" or a single column: take the most common separator
        delim = max(",;\t|", key=sample.count)
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=delim)  # line breaks: only \n and \r, as csv knows them
    return [(i, r) for i, r in enumerate(rows, 1) if any(c.strip() for c in r)]


def tables(source):
    """Every CSV and every spreadsheet sheet under source: (label, path, [(row number, cells)]), empty rows dropped.
    A file that cannot be read gives (label, path, the error) instead of rows, so one bad file never stops a run."""
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source).as_posix()
        try:
            if path.suffix.lower() == ".csv":
                yield rel, path, read_csv(path.read_bytes())
            elif path.suffix.lower() == ".xlsx":
                wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
                try:
                    sheets = [(ws.title, [(i, list(r)) for i, r in enumerate(ws.iter_rows(values_only=True), 1)
                                          if any(c is not None and str(c).strip() for c in r)]) for ws in wb.worksheets]
                finally:
                    wb.close()  # read-only mode keeps the file open; on Windows that blocks sync.py from replacing it
                for title, rows in sheets:
                    yield f"{rel} [{title}]", path, rows
        except Exception as e:  # noqa: BLE001 - any broken file: report it, read the rest
            yield rel, path, e


def cell_text(c):
    return "" if c is None else str(c).strip()


def at(cells, i):
    return cell_text(cells[i]) if i < len(cells) else ""


def header_of(rows, header_row):
    cells = next((r for i, r in rows if i == header_row), None)
    if cells is None:
        return None
    h = [cell_text(c) for c in cells]
    while h and not h[-1]:
        h.pop()
    return h


def find_recipe(rows, recipes):
    """The saved Recipe whose header equals one of the table's first rows (the Layout's fingerprint)."""
    for i, cells in rows[:15]:
        h = header_of(rows, i)
        for r in recipes:
            if r["header"] == h:
                return r, i
    return None, None


# ---------- strict reading ----------

def parse(kind, raw, f):
    """One value, read exactly as the Recipe says, or ValueError. None for an empty cell."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if kind == "text":
        return cell_text(raw)
    if kind == "id":
        s = str(int(raw)) if isinstance(raw, float) and raw.is_integer() else cell_text(raw)
        if f.id_template:
            if not s.isdigit():
                raise ValueError(f"ID {s!r} is not a bare number for {f.id_template}")
            return f.id_template.format(int(s))
        return s
    if kind == "number":
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return round(float(raw), 9)  # spreadsheet noise: 8.800000000000001 -> 8.8
        th = f.thousands
        d = f.decimal or ("," if th == "." else ".")
        if d == th:
            raise ValueError(f"decimal and thousands separator are both {d!r}")
        s = cell_text(raw).replace("\u00a0", " ")
        digits = rf"(\d{{1,3}}({re.escape(th)}\d{{3}})+|\d+)" if th else r"\d+"
        if not re.fullmatch(rf"-?{digits}({re.escape(d)}\d+)?", s):
            raise ValueError(f"{s!r} is not a number written with decimal {d!r}, thousands {th!r}")
        return float((s.replace(th, "") if th else s).replace(d, "."))
    if kind in ("date", "timestamp"):
        if isinstance(raw, datetime):
            d = raw
        elif isinstance(raw, date):
            d = datetime(raw.year, raw.month, raw.day)
        elif f.date_format:
            try:
                d = datetime.strptime(cell_text(raw), f.date_format)
            except ValueError:
                raise ValueError(f"{cell_text(raw)!r} does not fit date format {f.date_format!r}") from None
        else:
            raise ValueError(f"{cell_text(raw)!r} is text but the Recipe gives no date format")
        return d.isoformat() if kind == "timestamp" else d.date().isoformat()
    if kind == "list":
        return json.dumps([x.strip() for x in cell_text(raw).split(f.split or ",") if x.strip()])
    if kind == "enum":
        meaning = {v.raw: v.value for v in f.values or []}
        if cell_text(raw) not in meaning:
            raise ValueError(f"value {cell_text(raw)!r} has no settled meaning in the Recipe")
        return meaning[cell_text(raw)]
    raise ValueError(f"unknown kind {kind}")


def row_problem(obj, rec):
    """Sense checks on one parsed row; None when it is fine."""
    missing = [k for k, (_, req, _) in OBJECTS[obj].items() if req and rec.get(k) is None]
    if missing:
        return f"missing {', '.join(missing)}"
    q = rec.get("quantity")
    if obj == "order_line" and q is not None and q <= 0 and rec.get("status") != "cancelled":
        return f"quantity {q:g} on a line that is not a cancellation"
    if obj in ("goods_receipt", "bom", "stock") and (rec.get("quantity", rec.get("qty_per")) or 0) < 0:
        return "negative quantity"
    return None


def apply(recipe, rows, header_row):
    """(claims, rejected): claims are dicts with _object and _row; rejected are (row, object, reason)."""
    header = header_of(rows, header_row)
    claims, rejected = [], []
    for om in recipe.objects:
        cols = {f.field: header.index(f.column) for f in om.fields}
        for i, cells in rows:
            if i <= header_row:
                continue
            rec, problem = {}, None
            for f in om.fields:
                raw = cells[cols[f.field]] if cols[f.field] < len(cells) else None
                try:
                    rec[f.field] = parse(OBJECTS[om.object][f.field][0], raw, f)
                except ValueError as e:
                    problem = f"{f.field} ({f.column}): {e}"
                    break
            filled = sum(v is not None for v in rec.values())
            if problem is None and filled == 0:
                continue  # not a data row (blank under this object's columns)
            only = [cell_text(c) for c in cells if cell_text(c)]
            if problem is None and len(header) >= 3 and len(only) == 1 and (" " in only[0] or only[0].endswith(":")):  # prose, "Summe:"
                problem = f"only 1 of {len(header)} columns filled: looks like a note, not a data row"
            if problem is None and filled == 1 and len(om.fields) >= 3:
                problem = f"only 1 of {len(om.fields)} columns filled: looks like a note, not a data row"
            problem = problem or row_problem(om.object, rec)
            if problem:
                rejected.append((i, om.object, problem))
            else:
                claims.append({"_object": om.object, "_row": i, **rec})
    return claims, rejected


def valid(recipe, rows):
    """Plain checks that a Recipe can be applied at all; a list of problems."""
    header = header_of(rows, recipe.header_row)
    if not header:
        return [f"header_row {recipe.header_row} is not a row of this table"]
    problems = []
    for om in recipe.objects:
        if om.object not in OBJECTS:
            problems.append(f"unknown object {om.object}")
            continue
        for f in om.fields:
            if f.field not in OBJECTS[om.object]:
                problems.append(f"{om.object} has no field {f.field}")
            elif f.column not in header:
                problems.append(f"column {f.column!r} is not in the header {header}")
            elif f.decimal and f.decimal == f.thousands:
                problems.append(f"{om.object}.{f.field}: decimal and thousands separator are both {f.decimal!r}")
            elif OBJECTS[om.object][f.field][0] == "enum" and any(v.value not in ENUMS[(om.object, f.field)] for v in f.values or []):
                problems.append(f"{om.object}.{f.field} values must be one of {ENUMS[(om.object, f.field)]}")
    return problems


# ---------- the AI: draft, then test against evidence ----------

def ai(instructions, content, schema):
    from openai import OpenAI
    key = sync.env("OPENAI_API_KEY") or sys.exit("No OPENAI_API_KEY in .env")
    client = OpenAI(api_key=key)
    return client.responses.parse(model=sync.env("OPENAI_DATA_MODEL") or "gpt-5.6-terra", instructions=instructions,
                                  input=content, text_format=schema).output_parsed


def show(rows, n=25):
    def c(v):
        return f"[date {v:%Y-%m-%d}]" if isinstance(v, (datetime, date)) else cell_text(v)
    return "\n".join(f"row {i}: " + " | ".join(c(v) for v in cells) for i, cells in rows[:n])


OBJECT_HELP = "\n".join(
    f"- {o}: " + "; ".join(f"{k} ({kind}{', required' if req else ''}: {m}"
                           + (f", one of {ENUMS[(o, k)]}" if (o, k) in ENUMS else "") + ")"
                           for k, (kind, req, m) in fs.items())
    for o, fs in OBJECTS.items())

DRAFT = f"""You read one table from a manufacturer's procurement data and write a Recipe: how its rows become our
business objects. The same Recipe will be applied by plain code to every row, and to future versions of this table.

Business objects and their fields:
{OBJECT_HELP}

Rules:
- Decide from the content only. A table can hold several objects (one row can be both stock and a plan figure), or none
  (ports, contacts, routes: objects = []). Map an object only if its required fields are in the table.
- header_row: the row number of the column headers. column: the exact header text.
- Map a field only when the column clearly means it. Leave a field out rather than guess.
- Dates written as text: give a Python strptime date_format. Look at all sample values to tell month/day order.
  Cells shown as [date ...] are real dates: date_format null.
- Numbers written as text: decimal "." or ",", and thousands separator or null ("3,3300" = decimal ","; "7.200" meaning
  seven thousand two hundred = thousands "."). Real numbers need neither.
- IDs: id_template null unless you know this Customer writes the same IDs with a prefix elsewhere.
- list fields: give the split separator. enum fields: give the meaning of every raw value you can tell; leave out
  values you cannot tell.
- notes: one or two sentences on anything you are unsure about."""

CHECK = """You drafted the Recipe below for one table of a Customer's procurement data. Plain code applied it to every
row; the evidence shows what happened, and what the Customer's OTHER tables say about the same objects.

Test every decision against this evidence, not against your own opinion:
- Fix the Recipe where the evidence shows a mistake: a date or number format that rejects rows, an ID written
  differently from the same IDs in other tables (then set id_template, e.g. "S-{:04d}" when other tables write
  S-0019 for this table's 19), an enum value whose rows behave like a value with a known meaning elsewhere.
- proven: for each enum value and each field where another column could also fit, one sentence of evidence with
  numbers when the data proves your choice (e.g. "all 120 ERL rows have a delivered_date, all 6 STO rows have none").
- questions: when nothing in the data can prove a meaning, ask one short question with options instead of guessing.
  raw = the enum value asked about, or null when the question is which column fits (then options are column names).
  Leave the unproven value or field in the Recipe; it will not be used until a person answers.
Return the full Recipe again, corrected."""


def profile(recipe, rows, header_row):
    """What happened when the Recipe was applied: the evidence the AI checks its draft against."""
    claims, rejected = apply(recipe, rows, header_row)
    header = header_of(rows, header_row)
    out = {}
    for om in recipe.objects:
        mine = [c for c in claims if c["_object"] == om.object]
        p = {"rows_read": len(mine), "rows_rejected": len([r for r in rejected if r[1] == om.object]),
             "rejection_examples": [f"row {i}: {why}" for i, o, why in rejected if o == om.object][:5]}
        for f in om.fields:
            vals = sorted({str(c[f.field]) for c in mine if c.get(f.field) is not None})
            p[f.field] = {"column": f.column, "filled": sum(c.get(f.field) is not None for c in mine),
                          "distinct": len(vals), "examples": vals[:4] + (vals[-2:] if len(vals) > 6 else [])}
            if OBJECTS[om.object][f.field][0] == "enum":  # how the rows of each raw value behave
                col = header.index(f.column)
                by_raw = {}
                for i, cells in rows:
                    if i > header_row and col < len(cells) and cell_text(cells[col]):
                        by_raw.setdefault(cell_text(cells[col]), []).append(cells)
                p[f.field]["per_raw_value"] = {
                    raw: {"rows": len(rs), **{
                        g.field: f"{sum(not at(r, header.index(g.column)) for r in rs)} empty, "
                                 f"{sum(at(r, header.index(g.column)).startswith('-') for r in rs)} negative"
                        for g in om.fields if g is not f}}
                    for raw, rs in by_raw.items()}
        out[om.object] = p
    return out


def ask_person(q, label):
    """One question in the terminal; None when nobody is there to answer."""
    if not sys.stdin.isatty():
        return None
    print(f"\n? {label}: {q.object}.{q.field}" + (f" = {q.raw!r}" if q.raw else "") + f"\n  {q.question}")
    for n, o in enumerate(q.options, 1):
        print(f"  {n}) {o}")
    try:
        a = input("  answer (number, Enter = skip): ").strip()
    except EOFError:  # no one at the keyboard after all
        return None
    return q.options[int(a) - 1] if a.isdigit() and 0 < int(a) <= len(q.options) else None


def self_evident(recipe, q):
    """An enum value written exactly as our own name for it ('open' -> open) needs no person: the data says it.
    Puts that meaning into the Recipe and returns the evidence, else None."""
    word = re.sub(r"[\s-]+", "_", (q.raw or "").strip().lower())
    if q.raw is None or word not in ENUMS.get((q.object, q.field), []):
        return None
    for om in recipe.objects:
        for f in om.fields:
            if (om.object, f.field) == (q.object, q.field):
                f.values = [v for v in f.values or [] if v.raw != q.raw] + [Value(raw=q.raw, value=word)]
                return {"object": q.object, "field": q.field, "evidence": f"'{q.raw}' is written exactly as our {word}"}
    return None


NONE = "none of these (leave it out)"


def allowed(q, header):
    """What a person may answer: one of our meanings for an enum value, or a column of the header."""
    return ENUMS.get((q.object, q.field), []) if q.raw is not None else [h for h in header or [] if h]


def key_of(q):
    """Where a person's answer is filed in a Recipe: 'object.field', or 'object.field=raw' for one enum value."""
    return f"{q.object}.{q.field}" + (f"={q.raw}" if q.raw else "")


def for_person(q, header):
    """The question as a person gets it: only answers that keep the Recipe working, plus NONE."""
    ok = allowed(q, header)
    options = [o for o in q.options if o in ok]
    if options:
        return q.model_copy(update={"options": options + [NONE]})
    asked = f"What does {q.raw!r} mean here?" if q.raw is not None else f"Which column holds {q.object}.{q.field}?"
    return q.model_copy(update={"options": ok + [NONE], "question": f"{asked} (the AI asked: {q.question})"})  # its options were not ours (yes/no)


def settle(recipe, questions, answers, header=None):
    """Apply a person's answers; leave out whatever is still unanswered (or answered with something not allowed)."""
    for q in questions:
        key = key_of(q)
        a = answers.get(key)
        if a == NONE:  # a person decided: no meaning, no column
            a = None
        elif a is not None and (q.raw is not None or header is not None) and a not in allowed(q, header):
            print(f"  ! answer {a!r} to {key} is not one of {allowed(q, header)}: not used")
            a = None
        for om in recipe.objects:
            if om.object != q.object:
                continue
            if a and q.raw is None and all(f.field != q.field for f in om.fields):
                print(f"  ! {key}: the Recipe has no such field to set to {a!r}; a new draft is needed")
            for f in list(om.fields):
                if f.field != q.field:
                    continue
                if q.raw is not None:
                    f.values = [v for v in f.values or [] if v.raw != q.raw] + ([Value(raw=q.raw, value=a)] if a else [])
                elif a:
                    f.column = a
                else:
                    om.fields.remove(f)
    return recipe


def new_recipes(todo, known):
    """AI drafts for the Layouts in todo, each tested against its own evidence and the other tables'."""
    print(f"AI drafts Recipes for {len(todo)} new Layouts ...")
    with ThreadPoolExecutor(8) as pool:
        drafts = list(pool.map(lambda t: draft(*t), todo))
    evidence = {label: profile(r, rows, r.header_row) for (label, rows), r in zip(todo, drafts) if r}
    evidence.update(known)
    out = {}

    def check(item):
        (label, rows), r = item
        if r is None:
            return label, None, None
        mine = {o.object for o in r.objects}  # other tables numbered, not named: the AI never sees file names
        others = {f"table {n}": v for n, (k, v) in enumerate(evidence.items(), 1) if k != label and set(v) & mine}
        msg = (f"Recipe:\n{r.model_dump_json()}\n\nTable:\n{show(rows)}\n\nEvidence from this table:\n"
               f"{json.dumps(evidence[label])}\n\nEvidence from the Customer's other tables:\n{json.dumps(others)}")
        c = ai(CHECK, msg, Checked)
        if problems := valid(c.recipe, rows):
            c = ai(CHECK, f"{msg}\n\nYour corrected Recipe could not be applied: {problems}. Fix it.", Checked)
        if problems := valid(c.recipe, rows):
            print(f"  ! {label}: no Recipe could be proven ({problems}); not read now, tried again next run")
            return label, None, None
        used = {(om.object, f.field, OBJECTS[om.object].get(f.field, ("",))[0])
                for om in c.recipe.objects for f in om.fields}
        c.questions = [q for q in c.questions  # only questions about what this Recipe actually uses
                       if any((o, fl) == (q.object, q.field) and (q.raw is None or kind == "enum") for o, fl, kind in used)]
        return label, c.recipe, c

    with ThreadPoolExecutor(8) as pool:
        for label, r, c in pool.map(check, zip(todo, drafts)):
            out[label] = (r, c)
    return out


def draft(label, rows):
    sheet = label.split(" [")[1][:-1] if " [" in label else None
    msg = (f"Sheet name: {sheet}\n" if sheet else "") + show(rows)
    for _ in range(2):
        r = ai(DRAFT, msg, Recipe)
        problems = valid(r, rows)
        if not problems:
            return r
        msg += f"\n\nYour previous Recipe could not be applied: {problems}. Fix it."
    print(f"  ! no usable Recipe for {label}: {problems}")
    return None


# ---------- build ----------

def save(recipes_dir, saved):
    name = hashlib.sha256(json.dumps(saved["header"]).encode()).hexdigest()[:12]
    (recipes_dir / f"{name}.json").write_text(json.dumps(saved, indent=1, ensure_ascii=False), encoding="utf-8")


def last_changed(source):
    """When each Source File last changed, from sync.py's change log; file time as a fallback."""
    times = {}
    log = source.parent / "portal-changes.jsonl"
    for line in log.read_text(encoding="utf-8").splitlines() if log.exists() else []:
        e = json.loads(line)
        if e["kind"] != "removed":
            times[e["path"]] = e["time"]
    return lambda rel, path: times.get(rel) or datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")


def build(source=DATA / "portal", out=DATA):
    """Rebuild out/claims.sqlite from scratch; returns the path."""
    recipes_dir = out / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    recipes = [json.loads(p.read_text(encoding="utf-8")) for p in recipes_dir.glob("*.json")]
    found, broken = [], []
    for label, path, rows in tables(source):
        if isinstance(rows, Exception):
            print(f"  ! WARNING {label}: cannot be read ({rows}); left out")
            broken.append((label, f"cannot be read: {rows}"))
        else:
            found.append((label, path, rows))

    # Layouts without a Recipe go to the AI, one per distinct first row (6 supplier profiles share one). Tables the
    # new Recipes still do not fit (same first row, other header) go in the next round.
    tried = set()
    for _ in range(3):
        todo, seen = [], set()
        for label, path, rows in found:
            first = tuple(map(cell_text, rows[0][1])) if rows else None
            if rows and label not in tried and first not in seen and find_recipe(rows, recipes)[0] is None:
                seen.add(first)
                tried.add(label)
                todo.append((label, rows))
        if not todo:
            break
        known = {}
        for label, path, rows in found:
            r, h = find_recipe(rows, recipes)
            if r:
                known[label] = profile(Recipe(**r["recipe"]), rows, h)
        for label, (r, c) in new_recipes(todo, known).items():
            if r is None:
                continue
            rows = next(rw for lb, _, rw in found if lb == label)
            header = header_of(rows, r.header_row)
            if any(s["header"] == header for s in recipes):
                continue  # two tables of one Layout drafted in the same round: the first Recipe stays
            saved = {"header": header, "example_source": label, "recipe": r.model_dump(),
                     "proven": [p.model_dump() for p in c.proven],
                     "questions": [q.model_dump() for q in c.questions], "answers": {}}
            save(recipes_dir, saved)  # before any question: AI work is never lost
            recipes.append(saved)

    # Ask what the data could not prove (again on every run, until someone answers), then save.
    for saved in recipes:
        r, still_open = Recipe(**saved["recipe"]), []
        for d in saved["questions"]:
            proof = self_evident(r, Question(**d))
            saved["proven"].append(proof) if proof else still_open.append(d)
        saved["questions"], saved["recipe"] = still_open, r.model_dump()
        for q in map(lambda d: Question(**d), saved["questions"]):
            key = key_of(q)
            if saved["answers"].get(key) not in (None, NONE, *allowed(q, saved["header"])):
                print(f"  ! {saved['example_source']}: saved answer {saved['answers'].pop(key)!r} to {key} is not allowed; asked again")
            if key not in saved["answers"] and (a := ask_person(for_person(q, saved["header"]), saved["example_source"])):
                saved["answers"][key] = a
        open_qs = len(saved["questions"]) - len(saved["answers"])
        saved["accepted_by"] = "ai (evidence)" if not saved["questions"] else \
            f"ai (evidence) + person ({len(saved['answers'])} answered, {open_qs} open)"
        save(recipes_dir, saved)

    # Read every table strictly into Claims.
    db = out / "claims.sqlite"
    db.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    src = ["src_file", "src_row", "src_time"]
    for o, fs in OBJECTS.items():
        con.execute(f"create table claim_{o} ({', '.join([*fs, *src])})")
    con.execute("create table needs_a_look (src_file, src_row, object, reason)")
    changed = last_changed(source)
    unread = [(label, "no Recipe yet: not read") for label, _, rows in found if rows and find_recipe(rows, recipes)[0] is None]
    unread += [(label, "empty: nothing to read") for label, _, rows in found if not rows]
    for label, why in broken + unread:  # src_row empty: the whole file is missing from the Claims
        con.execute("insert into needs_a_look values (?,?,?,?)", (label, None, None, why))
    for label, path, rows in found:
        saved, h = find_recipe(rows, recipes)
        if saved is None:
            continue
        r = settle(Recipe(**saved["recipe"]), [Question(**q) for q in saved["questions"]], saved["answers"], saved["header"])
        r.header_row = h  # this file's header row; the Layout may sit lower in another file
        if problems := valid(r, rows):
            print(f"  ! WARNING {label}: its Recipe cannot be applied ({problems}); left out")
            con.execute("insert into needs_a_look values (?,?,?,?)", (label, None, None, f"Recipe unusable: {problems}"))
            continue
        claims, rejected = apply(r, rows, h)
        when = changed(path.relative_to(source).as_posix(), path)
        for obj in dict.fromkeys(om.object for om in r.objects):  # once per object, even if two maps feed it
            ok = [c for c in claims if c["_object"] == obj]
            bad = [x for x in rejected if x[1] == obj]
            if bad and len(bad) > len(ok):  # most of the file fails: its Recipe no longer fits, leave it out
                print(f"  ! WARNING {label}: {len(bad)} of {len(ok) + len(bad)} {obj} rows failed; left out")
                con.execute("insert into needs_a_look values (?,?,?,?)",
                            (label, None, obj, f"{len(bad)} of {len(ok) + len(bad)} rows failed: file left out"))
                continue
            fs = list(OBJECTS[obj])
            con.executemany(f"insert into claim_{obj} values ({', '.join('?' * (len(fs) + 3))})",
                            [[c.get(k) for k in fs] + [label, c["_row"], when] for c in ok])
            con.executemany("insert into needs_a_look values (?,?,?,?)", [(label, i, o, why) for i, o, why in bad])

    # Documents: what each PDF is, and the Claims of every Order Confirmation, page by page.
    con.execute("create table document (src_file, fingerprint, kind, language)")
    fs = list(OBJECTS["order_confirmation"])
    for rel, path, sha, doc in documents.read_all(source, out, ai):
        if isinstance(doc, Exception):
            print(f"  ! WARNING {rel}: not read ({doc}); tried again next run")
            con.execute("insert into needs_a_look values (?,?,?,?)", (rel, None, "order_confirmation", f"document not read: {doc}"))
            continue
        con.execute("insert into document values (?,?,?,?)", (rel, sha, doc.kind, doc.language))
        ok, bad = documents.claims(doc)
        when = changed(rel, path)
        con.executemany(f"insert into claim_order_confirmation values ({', '.join('?' * (len(fs) + 3))})",
                        [[c.get(k) for k in fs] + [rel, c["_row"], when] for c in ok])
        con.executemany("insert into needs_a_look values (?,?,?,?)", [(rel, i, "order_confirmation", why) for i, why in bad])
    con.commit()
    counts = {o: con.execute(f"select count(*) from claim_{o}").fetchone()[0] for o in OBJECTS}
    counts |= {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ("document", "needs_a_look")}
    con.close()
    print("Claims:", ", ".join(f"{k} {v}" for k, v in counts.items()))
    if unread:
        print(f"No Recipe (not read): {len(unread)} tables, e.g. {[u for u, _ in unread[:3]]}")
    return db


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    from toolkit import translate_templates   # supplier emails in each Supplier's language
    translate_templates.main(build(), ai)
