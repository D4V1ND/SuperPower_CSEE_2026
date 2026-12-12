"""Acme people from any contacts table (name, role, email). Rows without an email are vacancies."""
from __future__ import annotations

from data_factory.loaders.base import Ctx, find_tables, read_table
from data_factory.models import Person


def fetch(ctx: Ctx):
    return [read_table(p) for p in find_tables(ctx.data_root, "name", "role", "email")]


def parse(raw, ctx: Ctx) -> list[Person]:
    return [Person(name=r["name"], role=r["role"], email=r["email"]) for rows in raw for r in rows if r.get("email") and r.get("name")]
