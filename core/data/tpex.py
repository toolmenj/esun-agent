"""櫃買中心：上櫃個股日行情、三大法人、除權除息、處置股。authority='tpex'（與 twse 是兩套代碼，不可混用）

舊端點 stk_quote_result.php 會忽略日期參數，不可用；一律走 /www/zh-tw/ 的新端點。
"""

import re
from datetime import date

from core.data.http import get_json, num, roc_date

OTC = "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={slash}&type=EW&response=json"
INSTI = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash}&response=json"
EXDAILYQ = "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate={start}&endDate={end}&response=json"
DISPOSAL = "https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={start}&endDate={end}&response=json"


def _slash(d: date) -> str:
    return f"{d:%Y/%m/%d}"


def _table(payload: dict, what: str) -> dict:
    tables = payload.get("tables") or []
    if not tables:
        raise RuntimeError(f"TPEx {what} 回應沒有資料表（可能改版或被擋）")
    return tables[0]


# ---------------------------------------------------------------- 日行情、三大法人


def parse_quotes(payload: dict, tickers) -> dict:
    t = _table(payload, "日行情")
    f = [x.strip() for x in t["fields"]]
    out = {}
    for row in t["data"]:
        if row[0] in tickers:
            r = dict(zip(f, row))
            out[row[0]] = {"open": num(r["開盤"]), "high": num(r["最高"]), "low": num(r["最低"]),
                           "close": num(r["收盤"]), "volume": num(r["成交股數"]),
                           "turnover": num(r["成交金額(元)"]), "market": "tpex"}
    return out


def parse_institutional(payload: dict, tickers) -> dict:
    """三大法人買賣超股數合計（最後一欄）。"""
    t = _table(payload, "三大法人")
    if "三大法人買賣超" not in t["fields"][-1]:
        raise RuntimeError(f"TPEx 三大法人最後一欄不是買賣超合計：{t['fields'][-1]}")
    return {row[0]: num(row[-1]) for row in t["data"] if row[0] in tickers}


def _dated(payload: dict, d: date, what: str) -> dict:
    """回應帶的日期必須是查詢日，避免拿到別天的資料。"""
    if payload.get("date") and payload["date"] != f"{d:%Y%m%d}":
        raise RuntimeError(f"TPEx {what} 回應日期 {payload['date']} 不是查詢日 {d}")
    return payload


def fetch_quotes(d: date, tickers) -> dict:
    return parse_quotes(_dated(get_json(OTC.format(slash=_slash(d))), d, "日行情"), tickers)


def fetch_institutional(d: date, tickers) -> dict:
    return parse_institutional(_dated(get_json(INSTI.format(slash=_slash(d))), d, "三大法人"), tickers)


# ---------------------------------------------------------------- 除權除息


def parse_exrights(payload: dict, tickers) -> list[dict]:
    out = []
    for row in _table(payload, "除權息").get("data", []):
        if row[1] in tickers and num(row[3]) and num(row[4]):
            out.append({"date": roc_date(row[0]), "ticker": row[1], "prev_close": num(row[3]),
                        "ref": num(row[4]), "kind": row[8].strip()})
    return out


def fetch_exrights(start: date, end: date, tickers) -> list[dict]:
    return parse_exrights(get_json(EXDAILYQ.format(start=_slash(start), end=_slash(end))), tickers)


# ---------------------------------------------------------------- 處置股


def _clean(s) -> str:
    s = re.sub(r"<br\s*/?>", "\n", str(s or ""))
    return s.strip()


def parse_disposition(payload: dict) -> list[dict]:
    """處置有價證券公告。無資料的日子會有一列「本日無處置資料」，證券代號為空，略過。"""
    tables = payload.get("tables") or []
    if not tables:
        return []
    fields = [f.strip() for f in tables[0].get("fields", [])]
    out = []
    for row in tables[0].get("data", []):
        r = dict(zip(fields, row))
        code = str(r.get("證券代號", "")).strip()
        if not code:
            continue
        out.append({
            "market": "tpex",
            "ticker": code,
            "name": re.sub(r"\(.*\)$", "", str(r.get("證券名稱", ""))).strip(),   # 名稱後面接著連結
            "date": roc_date(r["公布日期"]),
            "period": str(r.get("處置起訖時間", "")).strip(),
            "reason": str(r.get("處置原因", "")).strip(),
            "measure": str(r.get("處置措施", "")).strip(),
            "content": _clean(r.get("處置內容")),
        })
    return out


def fetch_disposition(start: date, end: date) -> list[dict]:
    """公布日期介於 start～end 的上櫃處置股。"""
    return parse_disposition(get_json(DISPOSAL.format(start=_slash(start), end=_slash(end))))
