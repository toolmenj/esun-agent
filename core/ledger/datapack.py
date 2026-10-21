"""主辦方資料包（DataPack，規格見 docs/official/DataPack_spec.md）：結算後持股、現金與前一交易日的委託結果。

主辦方沒有提供持股 API。資料包只能由人在參賽者後台「文件繳交」頁下載，轉傳給 Telegram bot；
執行機產出前以 core.ops.notify.fetch_documents() 收進 data/datapack/（原檔保存，人只搬檔、不改內容）。

- 持股只取 shares > 0：只有應收配股（shares = 0）的不算持股，也不用寫進 D-Plan（官方問答 10/14）
- holdings 為 null 代表「還沒結算」，不是空手；missing 含 prev_settlement 時 account、holdings 都是 null
- 前一交易日的委託結果（整批作廢、被排除的代號）與當日違規紀錄轉成告警：Agent 每天從這裡得知前一天的結果
"""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
INBOX = ROOT / "data" / "datapack"
TEAM_ID = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["team_id"]


class DataPackError(RuntimeError):
    pass


def parse(pack: dict, trade_date: str, as_of: str, team_id: str = TEAM_ID) -> dict:
    """驗證並取出 {"holdings", "cash", "nav", "as_of"}；資料包不能用時丟 DataPackError。"""
    if pack.get("doc_type") != "DataPack":
        raise DataPackError(f"不是資料包（doc_type={pack.get('doc_type')!r}）")
    if pack.get("team_id") != team_id:
        raise DataPackError(f"資料包隊伍是 {pack.get('team_id')}，不是 {team_id}")
    if pack.get("trade_date") != trade_date:
        raise DataPackError(f"資料包對應交易日 {pack.get('trade_date')}，不是 {trade_date}")
    if pack.get("account") is None or pack.get("holdings") is None:
        raise DataPackError(f"{trade_date} 的資料包還沒有結算資料（missing={pack.get('missing')}），結算後請重新下載")
    if pack.get("as_of_date") not in (None, as_of):
        raise DataPackError(f"資料包結算日 {pack['as_of_date']} 不是前一交易日 {as_of}")
    holdings = {}
    for h in pack["holdings"]:
        if h["shares"]:
            holdings[str(h["code"])] = int(h["shares"])
    return {"holdings": holdings, "cash": float(pack["account"]["cash"]),
            "nav": float(pack["account"]["nav_tradable"]), "as_of": pack.get("as_of_date")}


def feedback(pack: dict) -> list[str]:
    """前一交易日的委託結果與新的違規紀錄，轉成告警文字。"""
    alerts = []
    prev = pack.get("prev_day_orders") or {}
    if prev.get("outcome") == "voided":
        alerts.append(f"主辦方：前一交易日委託整批作廢（{', '.join(prev.get('void_reasons') or [])}）")
    if prev.get("excluded_codes"):
        alerts.append(f"主辦方：前一交易日 {', '.join(prev['excluded_codes'])} 的委託被排除、未成交")
    for i in (pack.get("compliance") or {}).get("incidents", []):
        if i.get("date") == pack.get("as_of_date"):
            label = "違規" if i.get("status") == "fail" else "異常提示"
            alerts.append(f"主辦方{label}（{i.get('date')} {i.get('check_code')}）：{i.get('message')}")
    if pack.get("missing"):
        alerts.append(f"資料包缺少 {', '.join(pack['missing'])}")
    return alerts


def load(trade_date: str, as_of: str, inbox: Path = INBOX, team_id: str = TEAM_ID) -> dict:
    """收件匣裡 trade_date 的資料包取最新產生的一份。回傳 parse() 的結果加上 path、raw、generated_at、alerts。"""
    packs = []
    for p in Path(inbox).glob("*.json"):
        try:
            pack = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(pack, dict) and pack.get("doc_type") == "DataPack" and pack.get("trade_date") == trade_date:
            packs.append((pack.get("generated_at") or "", p, pack))
    if not packs:
        raise DataPackError(f"沒有 {trade_date} 的資料包：請到後台「文件繳交」頁下載，轉傳給 Telegram bot")
    generated_at, path, pack = max(packs, key=lambda x: x[0])
    return {**parse(pack, trade_date, as_of, team_id), "path": str(path), "raw": pack,
            "generated_at": generated_at, "alerts": feedback(pack)}
