"""櫃買中心：上櫃個股價量、櫃買指數、處置股。authority='tpex'（與 twse 是兩套代碼，不可混用）
"""

import re
from datetime import date

from core.data.http import get_json, roc_date

DISPOSAL = "https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={start}&endDate={end}&response=json"


def fetch_otc_day(date):
    raise NotImplementedError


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
    return parse_disposition(get_json(DISPOSAL.format(start=f"{start:%Y/%m/%d}", end=f"{end:%Y/%m/%d}")))
