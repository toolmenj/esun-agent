"""TWSE 盤後：上市個股日行情、三大法人買賣超、除權除息、處置股。authority='twse'

端點與欄位沿用 research/fetch_history.py（2026-10 實測可用），原始格式也相同，
所以研究資料與正式資料層可以逐筆比對。
"""

from datetime import date

from core.data.http import get_json, num, roc_date

MI_INDEX = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json"
T86 = "https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json"
TWT49U = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={start}&endDate={end}&response=json"
PUNISH = "https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={start}&endDate={end}&response=json"


# ---------------------------------------------------------------- 日行情、三大法人


def parse_quotes(payload: dict, tickers) -> dict | None:
    """每日收盤行情。回傳 None 表示當天沒有行情（休市，或還沒公布）。"""
    if payload.get("stat") != "OK":
        return None
    table = next((t for t in payload.get("tables", []) if t.get("fields") and t["fields"][0] == "證券代號"), None)
    if table is None:
        raise RuntimeError("MI_INDEX 找不到每日收盤行情表（可能改版）")
    out = {}
    for row in table["data"]:
        if row[0] in tickers:
            r = dict(zip(table["fields"], row))
            out[row[0]] = {"open": num(r["開盤價"]), "high": num(r["最高價"]), "low": num(r["最低價"]),
                           "close": num(r["收盤價"]), "volume": num(r["成交股數"]),
                           "turnover": num(r["成交金額"]), "market": "twse"}
    return out


def parse_institutional(payload: dict, tickers) -> dict:
    """三大法人買賣超股數（最後一欄）。"""
    if payload.get("stat") != "OK" or not payload.get("data"):
        raise RuntimeError("T86 三大法人沒有資料（可能尚未公布）")
    if "三大法人買賣超" not in payload["fields"][-1]:
        raise RuntimeError(f"T86 最後一欄不是三大法人買賣超：{payload['fields'][-1]}")
    return {row[0]: num(row[-1]) for row in payload["data"] if row[0] in tickers}


def fetch_quotes(d: date, tickers) -> dict | None:
    return parse_quotes(get_json(MI_INDEX.format(ymd=f"{d:%Y%m%d}")), tickers)


def fetch_institutional(d: date, tickers) -> dict:
    return parse_institutional(get_json(T86.format(ymd=f"{d:%Y%m%d}")), tickers)


# ---------------------------------------------------------------- 除權除息


def parse_exrights(payload: dict, tickers) -> list[dict]:
    """除權除息計算結果表。還原比例 = 除權息參考價 / 除權息前收盤價。"""
    out = []
    for row in payload.get("data", []) if payload.get("stat") == "OK" else []:
        if row[1] in tickers and num(row[3]) and num(row[4]):
            out.append({"date": roc_date(row[0]), "ticker": row[1], "prev_close": num(row[3]),
                        "ref": num(row[4]), "kind": row[6]})
    return out


def fetch_exrights(start: date, end: date, tickers) -> list[dict]:
    return parse_exrights(get_json(TWT49U.format(start=f"{start:%Y%m%d}", end=f"{end:%Y%m%d}")), tickers)


# ---------------------------------------------------------------- 處置股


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
