"""Skill 執行器：讀 skills/<name>/prompt.md 與 io_schema.json，呼叫 Claude，驗證輸出。

    out = run_skill("infer", payload, client=client, log_dir="logs/runs/<date>/llm_raw")

- 提示詞本體取自 prompt.md 的「## 提示詞」段落（提示詞是程式碼，改了要換 code_version）
- io_schema.json 的 output 是完整契約（含官方 schema 的 pattern、長度上下限）。
  送給 structured outputs 時先移除它不支援的限制；拿回來再用完整契約驗一次，不合格拋錯
- 原始輸入輸出落盤，供確定性重放
"""

import json
from pathlib import Path

import jsonschema

from core.models.llm import llm_config, record, structured_call

SKILLS = Path(__file__).resolve().parent
# structured outputs 不保證支援的 JSON Schema 關鍵字：送出前移除，回收後再完整驗證
_STRIP = {"pattern", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum",
          "format", "uniqueItems", "minProperties", "maxProperties", "description"}


def load_skill(name: str) -> tuple[str, dict]:
    text = (SKILLS / name / "prompt.md").read_text(encoding="utf-8")
    prompt = text.split("## 提示詞", 1)[1].split("\n## 版本", 1)[0].strip()
    schema = json.loads((SKILLS / name / "io_schema.json").read_text(encoding="utf-8"))
    return prompt, schema


def strict_schema(schema):
    """遞迴移除不支援的關鍵字；additionalProperties 為 schema（物件）時改成 false 以外的寬鬆型別不被支援，
    所以 values 這類「任意鍵、數字值」的物件改用 key/value 陣列表達（見各 io_schema）。"""
    if isinstance(schema, dict):
        return {k: strict_schema(v) for k, v in schema.items() if k not in _STRIP}
    if isinstance(schema, list):
        return [strict_schema(v) for v in schema]
    return schema


def run_skill(name: str, payload: dict, *, client=None, llm_cfg: dict | None = None, log_dir=None) -> dict:
    prompt, schema = load_skill(name)
    jsonschema.validate(payload, schema["input"])
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    messages = [{"role": "user", "content": "<輸入>\n" + json.dumps(payload, ensure_ascii=False, indent=1) + "\n</輸入>"}]
    response, out = structured_call(client, llm_cfg or llm_config(), prompt, messages, strict_schema(schema["output"]))
    if log_dir:
        record(log_dir, name, {"system": prompt, "messages": messages, "response": response, "parsed": out})
    jsonschema.validate(out, schema["output"])
    return out
