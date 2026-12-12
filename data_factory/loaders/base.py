"""Loader contract and the small helpers the CSV loaders share."""
from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel

from data_factory.store import Store

log = logging.getLogger(__name__)


@dataclass
class Ctx:
    data_root: Path
    store: Store
    use_llm: bool = True
    done: dict[str, list[BaseModel]] = field(default_factory=dict)

    def rel(self, path: Path) -> str:
        return path.relative_to(self.data_root).as_posix()


@dataclass(frozen=True)
class Loader:
    name: str
    fetch: Callable[[Ctx], Any]
    parse: Callable[[Any, Ctx], list[BaseModel]]


# --- helpers shared by the CSV loaders -------------------------------------

def read_table(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8-sig")
    header = text.split("\n", 1)[0]
    sep = ";" if header.count(";") > header.count(",") else ","
    return [{k.strip(): (v or "").strip() for k, v in row.items() if k} for row in csv.DictReader(io.StringIO(text), delimiter=sep)]


def find_tables(root: Path, *columns: str) -> list[Path]:
    """CSV files under root whose header has all the given columns. Files are found by shape, not by name."""
    out = []
    for path in sorted(root.rglob("*.csv")):
        with path.open(encoding="utf-8-sig") as f:
            header = f.readline()
        sep = ";" if header.count(";") > header.count(",") else ","
        if set(columns) <= {c.strip() for c in header.strip().split(sep)}:
            out.append(path)
    return out


def to_date(s: str) -> Optional[date]:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    return None


def to_float(s: str) -> Optional[float]:
    """Accepts 1234.5, 1,234.5 and the European 1.234,5 / 3,3300."""
    s = s.replace(" ", "")
    if not s:
        return None
    if "," in s and ("." not in s or s.rfind(",") > s.rfind(".")):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def parse_rows(rows, make: Callable[[dict], Optional[BaseModel]], source: str) -> list[BaseModel]:
    """Build one record per row; a bad row is logged and skipped so one typo can't stop a sync."""
    out = []
    for i, row in enumerate(rows, start=2):
        try:
            rec = make(row)
        except Exception as e:  # untrusted input: any malformed row
            log.warning("%s line %d skipped: %s", source, i, e)
            continue
        if rec is not None:
            out.append(rec)
    return out
