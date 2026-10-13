"""說明文件產生器：官方欄位限制、因子覆蓋、重試回饋、範本填寫。全部 mock 掉 API，CI 不需金鑰。"""
import json
from types import SimpleNamespace

import docx
import pytest
import yaml

from tools import gen_prospectus as gp

SPEC = yaml.safe_load(gp.SPEC.read_text(encoding="utf-8"))

GOOD = {
    "name": "主動高動能成長",
    "theme": "以科技成長股為主，聚焦營收與股價動能最強之台股企業",
    "philosophy": (
        "本 ETF 不限產業，追求初賽期間淨值最大化成長。AI Agent 每日依價格動能、營收動能、"
        "波動率、成交量變化與法人籌碼等因子，對一百五十檔標的評分排序並建構目標權重，"
        "核心持股集中於動能最強之個股，衛星持股補足分散。Agent 同時讀取公司重大訊息與月營收公告，"
        "對量化候選股進行否決或降權，並於法規限制內調整投資組合，主動承擔較高波動以換取上檔空間。"
    ),
}


def test_good_fields_pass():
    assert gp.check(GOOD, SPEC) == []


@pytest.mark.parametrize("name, fragment", [
    ("高動能成長", "開頭必須是"),
    ("主動高動能成長50", "不得有數字或標點"),
    ("主動高動能成長、優選", "不得有數字或標點"),
    ("主動" + "成長" * 10, "超過 20 字"),
])
def test_name_rules(name, fragment):
    errors = gp.check({**GOOD, "name": name}, SPEC)
    assert any(fragment in e for e in errors), errors


def test_name_allows_english():
    assert gp.check({**GOOD, "name": "主動 AI Momentum"}, SPEC) == []


def test_theme_too_long():
    errors = gp.check({**GOOD, "theme": "動能" * 26}, SPEC)
    assert any("theme 超過" in e for e in errors)


def test_philosophy_length_ignores_whitespace():
    short = "價格動能 營收 波動 成交量 法人" + " " * 200
    errors = gp.check({**GOOD, "philosophy": short}, SPEC)
    assert any("100 至 300 字" in e for e in errors)


def test_every_declared_factor_must_appear():
    errors = gp.check({**GOOD, "philosophy": GOOD["philosophy"].replace("法人籌碼", "市場資訊")}, SPEC)
    assert len(errors) == 1 and "法人籌碼" in errors[0]


def test_industry_anchor_must_appear():
    fields = {**GOOD, "theme": "聚焦營收與股價動能最強之台股企業"}
    errors = gp.check(fields, SPEC)
    assert len(errors) == 1 and "產業錨點" in errors[0]


def test_fill_template(tmp_path):
    dst = tmp_path / "out.docx"
    gp.fill_template(GOOD, dst)
    table = docx.Document(str(dst)).tables[0]
    assert [r.cells[1].text for r in table.rows] == [GOOD["name"], GOOD["theme"], GOOD["philosophy"]]
    assert "ETF 名稱" in table.rows[0].cells[0].text  # 左欄標題沒被動到


def _fake_response(fields):
    text = json.dumps(fields, ensure_ascii=False)
    block = SimpleNamespace(type="text", text=text, to_dict=lambda: {"type": "text", "text": text})
    return SimpleNamespace(content=[block], to_dict=lambda: {"content": [block.to_dict()]})


def _run_main(monkeypatch, tmp_path, outputs):
    """依序回傳 outputs 的假 LLM，回傳 (離開碼, 每輪送出的 messages)。"""
    sent = []

    def fake_call(client, llm_cfg, system, messages):
        sent.append(messages)
        fields = outputs[len(sent) - 1]
        return _fake_response(fields), fields

    monkeypatch.setattr(gp, "call_llm", fake_call)
    monkeypatch.setattr(gp, "LOG_DIR", tmp_path)
    monkeypatch.setattr(gp, "code_version", lambda: "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setattr("sys.argv", ["gen_prospectus.py"])
    return gp.main(), sent


def test_retry_feeds_errors_back_then_submits(monkeypatch, tmp_path):
    bad = {**GOOD, "name": "高動能成長"}
    code, sent = _run_main(monkeypatch, tmp_path, [bad, GOOD])

    assert code == 0 and len(sent) == 2
    feedback = sent[1][-1]["content"]
    assert feedback.startswith("以下檢查未通過") and "開頭必須是" in feedback

    submission = json.loads((tmp_path / "submission.json").read_text(encoding="utf-8"))
    assert submission["passed"] and submission["attempts"] == 2 and submission["fields"] == GOOD
    assert (tmp_path / "submission.docx").exists()


def test_gives_up_without_submission(monkeypatch, tmp_path):
    bad = {**GOOD, "name": "高動能成長"}
    code, sent = _run_main(monkeypatch, tmp_path, [bad] * gp.MAX_ATTEMPTS)

    assert code == 1 and len(sent) == gp.MAX_ATTEMPTS
    assert not (tmp_path / "submission.docx").exists()
