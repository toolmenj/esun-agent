"""ETF 投資策略說明文件產生器（2026/10/21–10/26 繳交）。

    python tools/gen_prospectus.py             # 呼叫 LLM 產生、驗證、填入官方範本
    python tools/gen_prospectus.py --dry-run   # 只印出 prompt，不呼叫 API

辦法五(三)：說明文件須由 AI Agent 產製，不可人為撰寫。人只決定 rules/prospectus.yaml
這份結構化規格；文案由 LLM 寫，程式檢查官方欄位限制與因子覆蓋，不合格就把錯誤
回饋給模型重寫。人不挑版本：通過驗證的那一版直接成為 logs/prospectus/submission.docx。

每次執行在 logs/prospectus/<時間戳>/ 留下完整證據：每輪的 request、原始 response、
檢查結果，以及當時的 code_version。

離開碼：0 產出通過驗證的版本／1 重試用盡仍未通過／2 設定或 API 錯誤
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "rules" / "prospectus.yaml"
MODELS = ROOT / "config" / "models.yaml"
SECRETS = ROOT / "config" / "secrets.env"
TEMPLATE = ROOT / "docs" / "official" / "att_2.docx"
LOG_DIR = ROOT / "logs" / "prospectus"

MAX_ATTEMPTS = 3

# 官方欄位限制（att_3 / att_2）。字數一律不計空白。
NAME_PREFIX = "主動"
NAME_MAX = 20
THEME_MAX = 50
PHILOSOPHY_RANGE = (100, 300)
NAME_CHARSET = re.compile(r"^[一-鿿A-Za-z ]+$")  # 限中文或英文：不得有數字、標點

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "theme": {"type": "string"},
        "philosophy": {"type": "string"},
    },
    "required": ["name", "theme", "philosophy"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
你是一檔台股主動型 ETF 的 AI Agent 基金經理人，現在要撰寫「ETF 投資策略說明文件」。

主辦單位會用這份文件檢核你在初賽 24 個交易日的每一筆交易，是否與文件宣告的投資主題、
投資理念及選股因子具有合理關聯；長期偏離會被要求改善，未改善者取消資格。
因此文件必須忠實反映使用者提供的策略規格：不可宣告規格裡沒有的因子、不可承諾規格做不到的事，
也不要寫得過窄而綁死日後依規格可以做的操作。

文風是正式的公開說明書：具體、可檢驗，不誇大報酬、不保證獲利。"""

USER_TEMPLATE = """\
請依下列策略規格撰寫說明文件的三個欄位。

<策略規格>
{spec}
</策略規格>

<投資範圍>
初賽標的限 150 檔台股：2026 年 7 月底上市市值前 100 大及上櫃市值前 50 大個股，僅限現股整股交易。
法規限制：持股 20 至 30 檔，單一個股不超過淨值 10%（台積電 25%），現金部位低於淨值 25%。
</投資範圍>

<欄位要求>
1. name（ETF 名稱）：開頭必須是「主動」二字；{name_max} 字以內；只能使用中文或英文字母，不得有數字或標點符號。
2. theme（投資主題）：一句話說明主要投資方向或核心策略，{theme_max} 字以內。
3. philosophy（投資理念）：{phil_min} 至 {phil_max} 字（不計空白），說明為何選擇此主題、主要投資邏輯，
   以及希望追求的投資目標。必須明確提到每一個宣告的選股因子（{factor_names}），
   並說明 AI Agent 的決策機制。
4. theme 或 philosophy 必須寫出產業錨點「{anchor}」。
</欄位要求>"""


# ---------------------------------------------------------------- 輸入

def build_user_prompt(spec_text, spec):
    return USER_TEMPLATE.format(
        spec=spec_text.strip(),
        name_max=NAME_MAX,
        theme_max=THEME_MAX,
        phil_min=PHILOSOPHY_RANGE[0],
        phil_max=PHILOSOPHY_RANGE[1],
        factor_names="、".join(f["name"] for f in spec["factors"]),
        anchor=spec["industry_anchor"]["statement"],
    )


# ---------------------------------------------------------------- 檢查

def char_count(text):
    return len(re.sub(r"\s", "", text))


def check(fields, spec):
    """回傳未通過的項目（空 list = 通過）。訊息會原樣回饋給模型，要寫得讓它能照著改。"""
    errors = []
    name = fields["name"].strip()
    theme = fields["theme"].strip()
    philosophy = fields["philosophy"].strip()

    if not name.startswith(NAME_PREFIX):
        errors.append(f"name 開頭必須是「{NAME_PREFIX}」，目前是「{name}」")
    if char_count(name) > NAME_MAX:
        errors.append(f"name 超過 {NAME_MAX} 字（目前 {char_count(name)} 字）")
    if not NAME_CHARSET.match(name):
        errors.append(f"name 只能使用中文或英文字母，不得有數字或標點：「{name}」")

    if not theme:
        errors.append("theme 不可為空")
    elif char_count(theme) > THEME_MAX:
        errors.append(f"theme 超過 {THEME_MAX} 字（目前 {char_count(theme)} 字）")

    lo, hi = PHILOSOPHY_RANGE
    n = char_count(philosophy)
    if not lo <= n <= hi:
        errors.append(f"philosophy 必須介於 {lo} 至 {hi} 字（目前 {n} 字）")

    anchor = spec["industry_anchor"]
    if not any(k in theme + philosophy for k in anchor["keywords"]):
        errors.append(
            f"theme 或 philosophy 必須寫出產業錨點「{anchor['statement']}」"
            f"（需出現以下任一詞：{'、'.join(anchor['keywords'])}）"
        )

    for factor in spec["factors"]:
        if not any(k in philosophy for k in factor["keywords"]):
            errors.append(
                f"philosophy 未提到宣告因子「{factor['name']}」"
                f"（需出現以下任一詞：{'、'.join(factor['keywords'])}）"
            )
    return errors


# ---------------------------------------------------------------- 輸出

def fill_template(fields, dst, template=TEMPLATE):
    """填入官方範本 att_2.docx：唯一一張表，三列的第二格依序是名稱／主題／理念。"""
    import docx

    doc = docx.Document(str(template))
    table = doc.tables[0]
    for row, key in zip(table.rows, ("name", "theme", "philosophy")):
        row.cells[1].paragraphs[0].text = fields[key].strip()
    doc.save(str(dst))


def code_version():
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    head = git("rev-parse", "--short", "HEAD")
    return head + ("-dirty" if git("status", "--porcelain") else "")


def _dump(path, obj):
    path.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2, default=lambda o: o.to_dict()),
        encoding="utf-8",
    )


# ---------------------------------------------------------------- LLM

def load_secrets(path=SECRETS):
    """config/secrets.env 的 KEY=VALUE 載入環境變數；已設定的環境變數優先。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#") and value:
            os.environ.setdefault(key, value)


def call_llm(client, llm_cfg, system, messages):
    """回傳 (response, fields)。拒答或截斷視為失敗，不重試——那是規格或 prompt 的問題。"""
    response = client.beta.messages.create(
        model=llm_cfg["model"],
        max_tokens=16000,
        system=system,
        messages=messages,
        thinking={"type": "adaptive"},
        output_config={
            "effort": llm_cfg.get("effort", "high"),
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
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


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只印出 prompt，不呼叫 API")
    args = ap.parse_args()

    spec_text = SPEC.read_text(encoding="utf-8")
    spec = yaml.safe_load(spec_text)
    llm_cfg = yaml.safe_load(MODELS.read_text(encoding="utf-8"))["llm"]
    user_prompt = build_user_prompt(spec_text, spec)

    if args.dry_run:
        print(SYSTEM_PROMPT, "\n\n", user_prompt, sep="")
        return 0

    load_secrets()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("缺少 ANTHROPIC_API_KEY：請複製 config/secrets.example.env 為 config/secrets.env 並填入")
        return 2

    import anthropic

    client = anthropic.Anthropic()
    run_dir = LOG_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True)
    result = {"code_version": code_version(), "model": llm_cfg["model"], "attempts": 0, "passed": False}

    messages = [{"role": "user", "content": user_prompt}]
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result["attempts"] = attempt
        try:
            response, fields = call_llm(client, llm_cfg, SYSTEM_PROMPT, messages)
        except (anthropic.APIError, RuntimeError) as exc:
            result["error"] = str(exc)
            _dump(run_dir / "result.json", result)
            print("API 失敗:", exc)
            return 2

        errors = check(fields, spec)
        _dump(run_dir / f"attempt_{attempt}.json", {
            "request": {"system": SYSTEM_PROMPT, "messages": messages},
            "response": response,
            "fields": fields,
            "errors": errors,
        })
        if not errors:
            result.update(passed=True, fields=fields)
            break

        print(f"第 {attempt} 輪未通過：", *errors, sep="\n  ")
        messages = messages + [
            {"role": "assistant", "content": response.content},
            {"role": "user", "content": "以下檢查未通過，請修正後重新輸出完整三個欄位：\n"
                                        + "\n".join(f"- {e}" for e in errors)},
        ]

    _dump(run_dir / "result.json", result)
    if not result["passed"]:
        print(f"重試 {MAX_ATTEMPTS} 輪仍未通過，紀錄在 {run_dir}")
        return 1

    # 自動選版：最新一次通過驗證的版本就是要繳交的版本，人不挑
    fill_template(result["fields"], run_dir / "prospectus.docx")
    shutil.copy(run_dir / "prospectus.docx", LOG_DIR / "submission.docx")
    _dump(LOG_DIR / "submission.json", {"run": run_dir.name, **result})

    for key in ("name", "theme", "philosophy"):
        print(f"{key}: {result['fields'][key]}")
    print(f"\n已產出 {LOG_DIR / 'submission.docx'}（第 {result['attempts']} 輪通過）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
