"""主辦方持股 API client：GET {api.base_url}{api.holdings_endpoint}

⚠️ 認證方式與回應格式主辦方尚未公布（代辦.md 待確認第 6 題）。目前的假設，拿到規格後只需改這裡：
  - 認證：HTTP header `Authorization: <api.auth_scheme> <ESUN_API_TOKEN>`（auth_scheme 預設 Bearer，
    設定在 config/settings.yaml；金鑰放 config/secrets.env 或環境變數，不進版控）
  - 回應：parse_holdings() 接受幾種常見形狀（見其 docstring），認不出來就丟 HoldingsAPIError，
    寧可走保守備援也不要用錯的持股下單（超賣 → 整份拒收 C13）
"""

import os
from datetime import datetime
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[2]
SECRETS = ROOT / "config" / "secrets.env"

_TICKER_KEYS = ("ticker", "stock_id", "stock_code", "symbol", "code")
_SHARES_KEYS = ("shares", "quantity", "qty", "volume", "position")
_CASH_KEYS = ("cash", "cash_balance", "available_cash")
_NAV_KEYS = ("nav", "net_asset_value", "total_value")


class HoldingsAPIError(RuntimeError):
    pass


def load_secrets(path=SECRETS):
    """config/secrets.env 的 KEY=VALUE 載入環境變數；已設定的環境變數優先。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#") and value:
            os.environ.setdefault(key, value)


def _first(d: dict, keys):
    return next((d[k] for k in keys if k in d and d[k] is not None), None)


def _shares(t, v) -> int:
    n = float(str(v).replace(",", ""))
    if n < 0 or n != int(n) or int(n) % 1000:
        raise HoldingsAPIError(f"{t} 持股 {v} 不是 1000 的非負整數倍")
    return int(n)


def parse_holdings(payload) -> dict:
    """回傳 {"holdings": {代號: 股數}, "cash": float|None, "nav": float|None}。接受：
      [{"ticker": "2330", "shares": 17000}, ...]
      {"holdings"|"positions"|"data"|"results": [...], "cash": ..., "nav": ...}
      {"2330": 17000, ...}
    代號欄位可為 ticker/stock_id/stock_code/symbol/code，股數可為 shares/quantity/qty/volume/position。"""
    cash = nav = None
    rows = payload
    if isinstance(payload, dict):
        cash, nav = _first(payload, _CASH_KEYS), _first(payload, _NAV_KEYS)
        inner = _first(payload, ("holdings", "positions", "data", "results"))
        if isinstance(inner, dict) and _first(inner, ("holdings", "positions")) is not None:
            cash = cash if cash is not None else _first(inner, _CASH_KEYS)
            nav = nav if nav is not None else _first(inner, _NAV_KEYS)
            inner = _first(inner, ("holdings", "positions"))
        if inner is not None:
            rows = inner
        elif all(str(k).isdigit() for k in payload):
            rows = [{"ticker": k, "shares": v} for k, v in payload.items()]
        else:
            raise HoldingsAPIError(f"認不出的回應格式，欄位 {sorted(payload)[:10]}")
    if isinstance(rows, dict):
        rows = [{"ticker": k, "shares": v} for k, v in rows.items()]
    if not isinstance(rows, list):
        raise HoldingsAPIError(f"認不出的回應格式：{type(rows).__name__}")
    holdings = {}
    for r in rows:
        if not isinstance(r, dict):
            raise HoldingsAPIError(f"持股列不是物件：{r!r}")
        t, n = _first(r, _TICKER_KEYS), _first(r, _SHARES_KEYS)
        if t is None or n is None:
            raise HoldingsAPIError(f"持股列缺代號或股數：{r!r}")
        t = str(t).split(".")[0].strip()
        n = _shares(t, n)
        if n:
            holdings[t] = holdings.get(t, 0) + n
    return {"holdings": holdings, "cash": float(cash) if cash is not None else None,
            "nav": float(nav) if nav is not None else None}


def api_settings() -> dict:
    s = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["api"]
    return {"url": s["base_url"].rstrip("/") + "/" + s["holdings_endpoint"].lstrip("/"),
            "auth_scheme": s.get("auth_scheme", "Bearer"), "timeout": s.get("timeout", 20)}


def fetch_holdings(session=None, token: str | None = None, settings: dict | None = None) -> dict:
    """呼叫持股 API。回傳 parse_holdings() 的結果加上 url、fetched_at、raw（原始回應，落盤當稽核證據）。
    任何失敗（無金鑰、連線、HTTP 錯誤、格式不符）一律丟 HoldingsAPIError。"""
    s = settings or api_settings()
    if token is None:
        load_secrets()
        token = os.environ.get("ESUN_API_TOKEN")
    if not token:
        raise HoldingsAPIError("缺少 ESUN_API_TOKEN（config/secrets.env）")
    http = session or requests
    try:
        resp = http.get(s["url"], headers={"Authorization": f"{s['auth_scheme']} {token}", "Accept": "application/json"},
                        timeout=s["timeout"])
        resp.raise_for_status()
        raw = resp.json()
    except HoldingsAPIError:
        raise
    except Exception as exc:
        raise HoldingsAPIError(f"持股 API 失敗：{exc!r}") from exc
    return {**parse_holdings(raw), "url": s["url"], "raw": raw,
            "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds")}
