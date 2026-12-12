"""Write toolkit/templates/<lang>.json: the supplier email templates in every language a Supplier writes in.

The languages come from the Claims (claim_supplier.language). The data pipeline runs this after it builds the
Claims; run it by hand with `python -m toolkit.translate_templates [path/to/claims.sqlite]`. One AI call per
language that has no file yet. A translation that loses or adds a {placeholder} is not saved, so those suppliers
keep getting English. Files are plain JSON: have a native speaker check them, edit them by hand if needed.
"""
from __future__ import annotations

import json
import sqlite3
import string
import sys
from pathlib import Path

from pydantic import BaseModel

from toolkit.tools.actions import EVIDENCE_HEAD, LANG_CODE, SIGNATURE, T, TEMPLATE_DIR

INSTRUCTIONS = """Translate procurement email texts from English into the language with ISO 639 code "{lang}".
The sender is the procurement team of a manufacturer, writing to one of its suppliers: polite, formal business
style as used in that country. Keep every {{placeholder}} exactly as written, braces and name unchanged, and keep
line breaks. Translate faithfully: add nothing, leave nothing out, make no promise, acceptance or concession
that the English does not make. Return one entry per input key, with the same key."""


class Text(BaseModel):
    key: str
    text: str


class Translation(BaseModel):
    texts: list[Text]


def english() -> dict[str, str]:
    d = {f"{name}.{part}": v["en"][i] for name, v in T.items() for i, part in enumerate(("subject", "body"))}
    return d | {"signature": SIGNATURE["en"], "evidence_head": EVIDENCE_HEAD["en"]}


def _fields(s: str) -> list[str]:
    return sorted(f for _, f, _, _ in string.Formatter().parse(s) if f)


def translate(lang: str, ai) -> dict:
    """{templates, signature, evidence_head} in lang. Raises ValueError if a text is missing or a placeholder changed."""
    en = english()
    got = {t.key: t.text for t in ai(INSTRUCTIONS.format(lang=lang), json.dumps(en, ensure_ascii=False), Translation).texts}
    bad = [k for k, v in en.items() if k not in got or _fields(got[k]) != _fields(v)]
    if bad:
        raise ValueError(f"missing text or changed placeholders in {bad}")
    return {"templates": {name: [got[f"{name}.subject"], got[f"{name}.body"]] for name in T},
            "signature": got["signature"], "evidence_head": got["evidence_head"]}


def main(claims_db: Path, ai) -> None:
    con = sqlite3.connect(claims_db)
    langs = {(r[0] or "").strip().lower() for r in con.execute("select distinct language from claim_supplier")}
    con.close()
    TEMPLATE_DIR.mkdir(exist_ok=True)
    for lang in sorted(langs):
        p = TEMPLATE_DIR / f"{lang}.json"
        if lang in SIGNATURE or not LANG_CODE.fullmatch(lang) or p.exists():
            continue
        try:
            p.write_text(json.dumps(translate(lang, ai), ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  templates: wrote {p.name}")
        except Exception as e:   # no file: those suppliers get English, as before
            print(f"  ! WARNING templates for {lang!r} not written ({e}); those suppliers get English")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    from data_factory.pipeline import DATA, ai
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else DATA / "claims.sqlite", ai)
