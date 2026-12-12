"""SQLite store. One file, JSON rows, idempotent upserts. Every package reads and writes through this."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional, TypeVar

from pydantic import BaseModel

from data_factory.models import RECORD_TYPES, ChaseCase, Message

T = TypeVar("T", bound=BaseModel)

SCHEMA = """
create table if not exists records (type text, key text, body text, primary key (type, key));
create table if not exists cases (case_id text primary key, state text, priority real, body text);
create table if not exists messages (message_id text primary key, case_id text, sent_at text, body text);
create table if not exists events (id integer primary key autoincrement, ts text, case_id text, kind text, body text);
create table if not exists meta (key text primary key, value text);
"""


KEY_OF = {
    "supplier": lambda r: r.supplier_id,
    "order_line": lambda r: r.key,
    "confirmation": lambda r: f"{r.key}@{r.source_doc}",  # one PO line can have several confirmations
    "shipment": lambda r: r.shipment_id,
    "stock_cover": lambda r: r.material_id,
    "person": lambda r: r.email or r.role,
}


def record_key(rec: BaseModel) -> str:
    return KEY_OF[type_name(type(rec))](rec)


def type_name(cls: type[BaseModel]) -> str:
    return next(k for k, v in RECORD_TYPES.items() if v is cls)


class Store:
    def __init__(self, path: str | Path = "superpower.db"):
        # ponytail: one connection + lock; switch to a pool if the API gets concurrent writers
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.executescript(SCHEMA)

    # records -------------------------------------------------------------
    def upsert(self, records: Iterable[BaseModel]) -> int:
        """Insert or replace. Returns how many rows actually changed."""
        changed = 0
        with self._lock, self._db:
            for rec in records:
                t, k, body = type_name(type(rec)), record_key(rec), rec.model_dump_json()
                row = self._db.execute("select body from records where type=? and key=?", (t, k)).fetchone()
                if row and row[0] == body:
                    continue
                self._db.execute("insert or replace into records values (?,?,?)", (t, k, body))
                changed += 1
        return changed

    def get(self, cls: type[T], key: str) -> Optional[T]:
        row = self._db.execute("select body from records where type=? and key=?", (type_name(cls), key)).fetchone()
        return cls.model_validate_json(row[0]) if row else None

    def all(self, cls: type[T]) -> list[T]:
        rows = self._db.execute("select body from records where type=? order by key", (type_name(cls),)).fetchall()
        return [cls.model_validate_json(r[0]) for r in rows]

    # cases ---------------------------------------------------------------
    def save_case(self, case: ChaseCase) -> None:
        with self._lock, self._db:
            self._db.execute(
                "insert or replace into cases values (?,?,?,?)",
                (case.case_id, case.state.value, case.priority, case.model_dump_json()),
            )

    def get_case(self, case_id: str) -> Optional[ChaseCase]:
        row = self._db.execute("select body from cases where case_id=?", (case_id,)).fetchone()
        return ChaseCase.model_validate_json(row[0]) if row else None

    def cases(self, states: Optional[Iterable[str]] = None) -> list[ChaseCase]:
        rows = self._db.execute("select body from cases order by priority desc").fetchall()
        out = [ChaseCase.model_validate_json(r[0]) for r in rows]
        if states is not None:
            wanted = {str(getattr(s, "value", s)) for s in states}
            out = [c for c in out if c.state.value in wanted]
        return out

    # messages ------------------------------------------------------------
    def save_message(self, msg: Message) -> bool:
        """Returns False if the message was already stored (idempotent inbox reads)."""
        with self._lock, self._db:
            cur = self._db.execute(
                "insert or ignore into messages values (?,?,?,?)",
                (msg.message_id, msg.case_id, msg.sent_at.isoformat(), msg.model_dump_json()),
            )
            return cur.rowcount == 1

    def update_message(self, msg: Message) -> None:
        with self._lock, self._db:
            self._db.execute(
                "insert or replace into messages values (?,?,?,?)",
                (msg.message_id, msg.case_id, msg.sent_at.isoformat(), msg.model_dump_json()),
            )

    def messages(self, case_id: Optional[str] = None) -> list[Message]:
        if case_id is None:
            rows = self._db.execute("select body from messages order by sent_at").fetchall()
        else:
            rows = self._db.execute("select body from messages where case_id=? order by sent_at", (case_id,)).fetchall()
        return [Message.model_validate_json(r[0]) for r in rows]

    # events (trace log) --------------------------------------------------
    def log(self, kind: str, case_id: Optional[str] = None, **data) -> None:
        with self._lock, self._db:
            self._db.execute(
                "insert into events (ts, case_id, kind, body) values (?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), case_id, kind, json.dumps(data, default=str)),
            )

    def events(self, case_id: Optional[str] = None, limit: int = 200) -> list[dict]:
        q, args = "select ts, case_id, kind, body from events", ()
        if case_id:
            q, args = q + " where case_id=?", (case_id,)
        rows = self._db.execute(q + " order by id desc limit ?", (*args, limit)).fetchall()
        return [{"ts": t, "case_id": c, "kind": k, **json.loads(b)} for t, c, k, b in rows]

    # meta ----------------------------------------------------------------
    def get_meta(self, key: str) -> Optional[str]:
        row = self._db.execute("select value from meta where key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute("insert or replace into meta values (?,?)", (key, value))
