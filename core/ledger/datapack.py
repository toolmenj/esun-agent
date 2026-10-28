"""主辦方資料包（DataPack，規格見 docs/official/DataPack_spec.md）：結算後持股、現金與前一交易日的委託結果。

主辦方沒有提供持股 API，資料包在參賽者後台「文件繳交」頁下載。執行機產出前先以隊員帳號自動下載（download()，
走與網頁相同的登入流程：主平台 JWT → SSO → 後台 session → GET /api/data-pack/）；失敗時推播提醒，
由人下載後轉傳給 Telegram bot，以 core.ops.notify.fetch_documents() 收進 data/datapack/。兩條路都原檔保存、不改內容。

- 持股只取 shares > 0：只有應收配股（shares = 0）的不算持股，也不用寫進 D-Plan（官方問答 10/14）
- holdings 為 null 代表「還沒結算」，不是空手；missing 含 prev_settlement 時 account、holdings 都是 null
- 前一交易日的委託結果（整批作廢、被排除的代號）與當日違規紀錄轉成告警：Agent 每天從這裡得知前一天的結果
"""

import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
import yaml

from core.ledger.api import load_secrets

ROOT = Path(__file__).resolve().parents[2]
INBOX = ROOT / "data" / "datapack"
TEAM_ID = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["team_id"]
BACKEND = "https://fundaiagent.esun-ai-challenge.tw"        # 參賽者後台
PLATFORM = "https://esun-ai-challenge.tw"                   # 主平台（帳號、SSO）


class DataPackError(RuntimeError):
    pass


def parse(pack: dict, trade_date: str, as_of: str, team_id: str = TEAM_ID) -> dict:
    """驗證並取出 {"holdings", "cash", "nav", "as_of"}；資料包不能用時丟 DataPackError。"""
    if not isinstance(pack, dict):
        raise DataPackError("資料包必須為 JSON object")
    if pack.get("doc_type") != "DataPack":
        raise DataPackError(f"不是資料包（doc_type={pack.get('doc_type')!r}）")
    if pack.get("team_id") != team_id:
        raise DataPackError(f"資料包隊伍是 {pack.get('team_id')}，不是 {team_id}")
    if pack.get("trade_date") != trade_date:
        raise DataPackError(f"資料包對應交易日 {pack.get('trade_date')}，不是 {trade_date}")
    if pack.get("account") is None or pack.get("holdings") is None:
        raise DataPackError(f"{trade_date} 的資料包還沒有結算資料（missing={pack.get('missing')}），結算後請重新下載")
    if set(pack.get("missing") or []) & {"prev_settlement", "prev_close"}:
        raise DataPackError(f"資料包缺少結算或前收（missing={pack['missing']}），不能驗證持股與淨值")
    if pack.get("as_of_date") not in (None, as_of):
        raise DataPackError(f"資料包結算日 {pack['as_of_date']} 不是前一交易日 {as_of}")
    finite = lambda n: isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n)
    try:
        cash, nav = pack["account"]["cash"], pack["account"]["nav_tradable"]
        if not finite(cash) or cash < 0 or not finite(nav) or nav <= 0:
            raise ValueError("現金或可交易淨值無效")
        if not isinstance(pack["holdings"], list):
            raise ValueError("holdings 必須為陣列")
        holdings, seen = {}, set()
        for h in pack["holdings"]:
            t, n = str(h["code"]), h["shares"]
            if t in seen or not re.fullmatch(r"\d{4}", t):
                raise ValueError(f"持股代號 {t} 重複或無效")
            seen.add(t)
            if not finite(n) or n < 0 or int(n) != n:
                raise ValueError(f"{t} 股數不是非負整數")
            if n:
                holdings[t] = int(n)
        if pack.get("as_of_date") is None and (holdings or cash != nav):
            raise ValueError("無結算日期僅允許初始全現金、零持股資料包")
    except (KeyError, TypeError, ValueError) as exc:
        raise DataPackError(f"資料包帳戶或持股無效：{exc}") from exc
    return {"holdings": holdings, "cash": float(cash), "nav": float(nav), "as_of": pack.get("as_of_date")}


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


def login(session=None) -> requests.Session:
    """以隊員帳號（ESUN_EMAIL／ESUN_PASSWORD，.env，不進版控）登入後台，回傳帶 session cookie 的 Session。
    任何失敗丟 DataPackError（訊息不含帳密與 token）。"""
    load_secrets()
    email, password = os.environ.get("ESUN_EMAIL"), os.environ.get("ESUN_PASSWORD")
    if not email or not password:
        raise DataPackError("未設定 ESUN_EMAIL／ESUN_PASSWORD，無法登入後台")
    s = session or requests.Session()
    try:
        r = s.get(BACKEND + "/api/auth/login?next=/overview", allow_redirects=False, timeout=20)
        q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
        t = s.post(PLATFORM + "/api/token/", json={"email": email, "password": password}, timeout=20)
        t.raise_for_status()
        a = s.post(PLATFORM + "/api/sso/authorize/", timeout=20,
                   json={"event": q["event"], "redirect_uri": q["redirect_uri"], "state": q["state"]},
                   headers={"Authorization": "Bearer " + t.json()["access"]})
        a.raise_for_status()
        s.get(a.json()["redirect_url"], allow_redirects=False, timeout=20)
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise DataPackError(f"登入後台失敗：{type(exc).__name__}: {exc}") from None
    return s


def download(inbox: Path = INBOX, session=None) -> Path:
    """登入後台並下載當下的資料包，原樣存進 inbox。只讀：不呼叫檢核或繳交。任何失敗丟 DataPackError。"""
    try:
        s = login(session)
    except DataPackError as exc:
        raise DataPackError(f"自動下載資料包失敗：{exc}") from None
    try:
        d = s.get(BACKEND + "/api/data-pack/", timeout=20)
        d.raise_for_status()
        pack = d.json()
    except (requests.RequestException, ValueError) as exc:
        raise DataPackError(f"自動下載資料包失敗：{type(exc).__name__}: {exc}") from None
    if not isinstance(pack, dict) or pack.get("doc_type") != "DataPack":
        raise DataPackError("自動下載的檔案不是資料包")
    m = re.search(r'filename="?([^";]+)"?', d.headers.get("content-disposition", ""))
    name = Path(m.group(1)).name if m else f"DataPack_{pack.get('trade_date')}.json"
    inbox = Path(inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"auto{datetime.now():%Y%m%d%H%M%S}_{name}"
    path.write_bytes(d.content)
    return path
