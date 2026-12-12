import copy
import json

import pytest

from toolkit import translate_templates as tt
from toolkit.tools import actions as ta


def fake_ai(prefix, drop_placeholder=False):
    def ai(instructions, content, schema):
        texts = [tt.Text(key=k, text=f"{prefix} {v}") for k, v in json.loads(content).items()]
        if drop_placeholder:
            texts[0].text = prefix
        return schema(texts=texts)
    return ai


def test_translation_keeps_placeholders_or_is_refused():
    d = tt.translate("zh", fake_ai("中文"))
    assert d["templates"]["late_confirmation"][1].startswith("中文 We have not received") and "{sender}" in d["signature"]
    with pytest.raises(ValueError, match="placeholders"):
        tt.translate("zh", fake_ai("中文", drop_placeholder=True))


def test_supplier_language_on_top_english_below(tmp_path, monkeypatch):
    for name in ("T", "SIGNATURE", "EVIDENCE_HEAD"):
        monkeypatch.setattr(ta, name, copy.deepcopy(getattr(ta, name)))
    monkeypatch.setattr(ta, "TEMPLATE_DIR", tmp_path)
    (tmp_path / "zh.json").write_text(json.dumps(tt.translate("zh", fake_ai("中文")), ensure_ascii=False), encoding="utf-8")
    facts = ta.EmailFacts(order_number="PO-1", part_id="P-9", deadline="2026-12-15", values={"qty": "5", "requested_date": "2026-12-20"})
    ev = [ta.EvidenceRef(source_file="po.csv", row=2, fact="qty", value="5")]
    subject, body, used, checks = ta.render("late_confirmation", "zh", facts, ev, "C1", "Anna")
    assert used == "zh" and not checks and subject.startswith("中文 Order PO-1")
    assert body.index("中文 We have not received") < body.index(ta.ENGLISH_COPY) < body.index("\nWe have not received")
    assert body.endswith("中文 Kind regards,\nAnna")
    assert ta.render("late_confirmation", "ko", facts, ev, "C1", "Anna")[2] == "en"   # no file: English
