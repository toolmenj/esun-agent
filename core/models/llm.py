"""Claude 呼叫的共用部分：structured outputs、拒答處理、原始 IO 落盤。

Opus 5 不接受 temperature，確定性重放靠這裡落盤的原始回應（record_raw_io）。
"""

import json
from datetime import datetime
from pathlib import Path

import yaml

MODELS = Path(__file__).resolve().parents[2] / "config" / "models.yaml"


def llm_config(path=MODELS) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))["llm"]


def structured_call(client, llm_cfg: dict, system: str, messages: list, schema: dict, max_tokens: int = 16000):
    """回傳 (response, 解析後的 dict)。拒答或截斷拋 RuntimeError。"""
    response = client.beta.messages.create(
        model=llm_cfg["model"],
        max_tokens=max_tokens,
        system=system,
        messages=messages,
        thinking={"type": "adaptive"},
        output_config={
            "effort": llm_cfg.get("effort", "high"),
            "format": {"type": "json_schema", "schema": schema},
        },
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        raise RuntimeError(f"模型拒答：{response.stop_details}")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("輸出被 max_tokens 截斷")
    text = next(b.text for b in response.content if b.type == "text")
    return response, json.loads(text)


def record(log_dir, name: str, payload: dict) -> Path:
    """原始輸入輸出落盤。SDK 物件用 to_dict() 序列化。"""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{name}_{datetime.now():%H%M%S%f}.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=lambda o: o.to_dict()),
        encoding="utf-8",
    )
    return path
