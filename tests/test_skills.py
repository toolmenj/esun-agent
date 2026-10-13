"""6 個 Skill：提示詞與契約可載入；runner 擋得下不合格的輸入與輸出。API 全部 mock。"""
import json
from types import SimpleNamespace

import jsonschema
import pytest

from skills.runner import load_skill, run_skill, strict_schema

NAMES = ["observe", "news_extract", "infer", "market_view", "narrate_no_trade", "audit"]
CFG = {"model": "claude-opus-5", "effort": "high"}


def fake_client(output):
    text = json.dumps(output, ensure_ascii=False)
    resp = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)],
                           to_dict=lambda: {"text": text})
    calls = []
    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: calls.append(kw) or resp)))
    return client, calls


@pytest.mark.parametrize("name", NAMES)
def test_skill_loads_with_prompt_and_valid_schemas(name):
    prompt, schema = load_skill(name)
    assert "TODO" not in prompt and len(prompt) > 200
    jsonschema.Draft202012Validator.check_schema(schema["input"])
    jsonschema.Draft202012Validator.check_schema(schema["output"])


def test_strict_schema_strips_unsupported_keywords():
    s = strict_schema(load_skill("infer")[1]["output"])
    text = json.dumps(s)
    for k in ('"pattern"', '"minLength"', '"maxItems"', '"minimum"'):
        assert k not in text


INFER_IN = {
    "next_inf_id": 1, "max_inferences": 10,
    "observations": [{"obs_id": "O1", "topic": "price_momentum", "statement": "4966 近 20 日上漲 18.4%"}],
    "candidates": [{"ticker": "4966", "action": "BUY", "target_weight": 0.09, "rank_pct": 0.98,
                    "factor_z": {"price_momentum": 2.1}, "event": None, "obs_ids": ["O1"]}],
}
INFER_OUT = {
    "inferences": [{"inf_id": "I1", "premise_refs": ["O1"], "logic": "近 20 日上漲 18.4%，價格動能位居前段，符合高動能成長的選股因子，納入核心持股。",
                    "conclusion": "動能領先，買進", "counter_evidence": None}],
    "ticker_refs": [{"ticker": "4966", "inf_ids": ["I1"]}],
}


def test_run_skill_returns_validated_output_and_sends_strict_schema():
    client, calls = fake_client(INFER_OUT)
    assert run_skill("infer", INFER_IN, client=client, llm_cfg=CFG) == INFER_OUT
    sent = json.dumps(calls[0]["output_config"]["format"]["schema"])
    assert '"pattern"' not in sent and calls[0]["system"].startswith("你是台股主動型 ETF")


def test_run_skill_rejects_output_breaking_official_constraints():
    bad = json.loads(json.dumps(INFER_OUT))
    bad["inferences"][0]["logic"] = "太短"                     # 官方 minLength 20
    client, _ = fake_client(bad)
    with pytest.raises(jsonschema.ValidationError):
        run_skill("infer", INFER_IN, client=client, llm_cfg=CFG)


def test_run_skill_rejects_bad_input_before_calling_api():
    client, calls = fake_client(INFER_OUT)
    with pytest.raises(jsonschema.ValidationError):
        run_skill("infer", {**INFER_IN, "candidates": []}, client=client, llm_cfg=CFG)
    assert calls == []
