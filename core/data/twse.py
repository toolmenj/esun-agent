"""TWSE 盤後：上市個股日收盤價量、三大法人買賣超、加權指數、處置股。authority='twse'
"""

from datetime import date

from core.data.http import get_json, roc_date

PUNISH = "https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={start}&endDate={end}&response=json"


def fetch_stock_day_all(date):
    raise NotImplementedError

def fetch_institutional(date):
    raise NotImplementedError

def fetch_taiex(date):
    raise NotImplementedError


def parse_disposition(payload: dict) -> list[dict]:
    """處置有價證券公告（含權證等非股票，由呼叫端依 150 檔過濾）。"""
    if payload.get("stat") != "OK":
        return []        # 期間內無資料時 stat 不是 OK
    out = []
    for row in payload.get("data", []):
        r = dict(zip(payload["fields"], row))
        code = str(r.get("證券代號", "")).strip()
        if not code:
            continue
        out.append({
            "market": "twse",
            "ticker": code,
            "name": str(r.get("證券名稱", "")).strip(),
            "date": roc_date(r["公布日期"]),
            "period": str(r.get("處置起迄時間", "")).strip(),
            "reason": str(r.get("處置條件", "")).strip(),
            "measure": str(r.get("處置措施", "")).strip(),
            "content": str(r.get("處置內容", "")).strip(),
        })
    return out


def fetch_disposition(start: date, end: date) -> list[dict]:
    """公布日期介於 start～end 的上市處置股。"""
    return parse_disposition(get_json(PUNISH.format(start=f"{start:%Y%m%d}", end=f"{end:%Y%m%d}")))
