"""把 data/research/ 的研究資料讀成正式契約格式（MarketSnapshot、MonthlyRevenue）。

特徵與模型只認契約格式，所以研究資料與 Part A 的正式資料層可以直接互換。
這裡沒有美股、夜盤、新聞，那些欄位留空。
"""

import json
from pathlib import Path

from core.contracts import MarketSnapshot, MonthlyRevenue, Quote

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "research"


def load_snapshots(data=DATA) -> list[MarketSnapshot]:
    """每份快照只放當天已可取得的月營收（available_from ≤ date），與正式資料層同規則。"""
    revenue = sorted(load_revenue(data), key=lambda r: r.available_from)
    snaps = []
    for path in sorted((Path(data) / "daily").glob("*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        quotes, inst = {}, {}
        for t, q in rec["quotes"].items():
            if not q["close"] or not q["volume"]:
                continue  # 當日無成交
            quotes[t] = Quote(ticker=t, date=rec["date"], open=q["open"], high=q["high"], low=q["low"],
                              close=q["close"], volume=int(q["volume"]), turnover=q["turnover"],
                              vwap=q["turnover"] / q["volume"])
            shares = rec["inst_net_shares"].get(t)
            if shares is not None:
                inst[t] = shares * q["close"] / 1e8  # 股數 × 收盤價 → 億元（近似）
        snaps.append(MarketSnapshot(date=rec["date"], quotes=quotes, taiex={}, institutional=inst,
                                    us_close={}, adr={}, futures_night={},
                                    revenue=[r for r in revenue if r.available_from <= rec["date"]]))
    return snaps


def load_revenue(data=DATA) -> list[MonthlyRevenue]:
    out = []
    for path in sorted((Path(data) / "revenue").glob("*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        for t, r in rec["rows"].items():
            if r["yoy_pct"] is None:
                continue
            out.append(MonthlyRevenue(ticker=t, period=rec["period"], available_from=rec["available_from"],
                                      revenue=r["revenue"], yoy_pct=r["yoy_pct"]))
    return out
