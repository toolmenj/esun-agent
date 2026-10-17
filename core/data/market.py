"""每日盤後資料：150 檔日行情＋三大法人（上市 TWSE、上櫃 TPEx），以及除權除息。

原始格式與 research/fetch_history.py 相同：
    {"date": "2026-10-16", "quotes": {代號: {open, high, low, close, volume, turnover, market}},
     "inst_net_shares": {代號: 股數}}

研究腳本缺少的檢查，這裡補上（寧可失敗重抓，不可存下殘缺資料）：
- 行情與法人都要涵蓋 150 檔的至少 COVERAGE；收盤後太早抓、三大法人還沒公布時會失敗
- TPEx 回應的日期必須是查詢日（避免休市時拿到前一日資料）
"""

from datetime import date

from core.data import tpex, twse
from core.data.universe import listed, otc

COVERAGE = 0.9   # 個股暫停交易或當日無成交時可能缺幾檔，低於九成視為資料不完整


def _check(what: str, got: dict, want: frozenset):
    have = len(set(got) & want)
    if have < COVERAGE * len(want):
        raise RuntimeError(f"{what} 只有 {have}/{len(want)} 檔，資料不完整（可能尚未公布）")


def fetch_day(d: date) -> dict | None:
    """回傳 None 表示 TWSE 當天沒有行情（休市或尚未公布）；資料不完整時拋錯。"""
    quotes = twse.fetch_quotes(d, listed())
    if quotes is None:
        return None
    _check(f"{d} 上市行情", quotes, listed())
    inst = twse.fetch_institutional(d, listed())
    _check(f"{d} 上市三大法人", inst, listed())

    otc_quotes = tpex.fetch_quotes(d, otc())
    _check(f"{d} 上櫃行情", otc_quotes, otc())
    otc_inst = tpex.fetch_institutional(d, otc())
    _check(f"{d} 上櫃三大法人", otc_inst, otc())

    return {"date": d.isoformat(), "quotes": {**quotes, **otc_quotes}, "inst_net_shares": {**inst, **otc_inst}}


def fetch_exrights(start: date, end: date) -> list[dict]:
    """除權息計算結果（上市 TWT49U、上櫃 exDailyQ）。還原比例 = 參考價 / 除權息前收盤價。"""
    out = twse.fetch_exrights(start, end, listed()) + tpex.fetch_exrights(start, end, otc())
    return sorted(out, key=lambda e: (e["date"], e["ticker"]))
