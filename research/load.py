"""把 data/research/ 的研究資料讀成正式契約格式（MarketSnapshot、MonthlyRevenue）。

特徵與模型只認契約格式，所以研究資料與 Part A 的正式資料層可以直接互換。
這裡沒有美股、夜盤、新聞，那些欄位留空。
"""

import json
from pathlib import Path

from core.contracts import MarketSnapshot, MonthlyRevenue, Quote

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "research"


LIMIT = 0.105   # 台股單日漲跌幅上限 10%，超過只可能是除權息、分割、減資


def adjustment_factors(raw: list[dict], data=DATA) -> dict[tuple[str, str], float]:
    """{(日期, 代號): 還原比例}。該日以前的價格乘上比例，除權息與分割就不會被算成漲跌。

    1. 官方除權息表：比例 = 參考價 / 除權息前收盤價（股息由比賽期末加回淨值，故還原成總報酬）
    2. 表上沒有、但單日變動超過漲跌幅上限者（例如面額變更／分割）：比例 = 當日收盤 / 前日收盤
    """
    factors = {}
    ex_path = Path(data) / "exrights.json"
    for e in (json.loads(ex_path.read_text(encoding="utf-8")) if ex_path.exists() else []):
        factors[(e["date"], e["ticker"])] = e["ref"] / e["prev_close"]
    prev: dict[str, tuple[str, float]] = {}
    for rec in raw:
        for t, q in rec["quotes"].items():
            if not q["close"]:
                continue
            if t in prev:
                pd_, pc = prev[t]
                explained = any(pd_ < d <= rec["date"] for d, tt in factors if tt == t)
                if not explained and abs(q["close"] / pc - 1) > LIMIT:
                    factors[(rec["date"], t)] = q["close"] / pc
            prev[t] = (rec["date"], q["close"])
    return factors


def load_snapshots(data=DATA, adjust=True) -> list[MarketSnapshot]:
    """每份快照只放當天已可取得的月營收（available_from ≤ date），與正式資料層同規則。

    adjust=True：價格還原除權息與分割（研究用；正式資料層由 Part A 處理，比賽以主辦方結算為準）。
    """
    revenue = sorted(load_revenue(data), key=lambda r: r.available_from)
    raw = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((Path(data) / "daily").glob("*.json"))]
    cum: dict[tuple[str, str], float] = {}
    if adjust:
        events = adjustment_factors(raw, data)
        by_ticker: dict[str, list] = {}
        for (d, t), f in events.items():
            by_ticker.setdefault(t, []).append((d, f))
        for rec in raw:
            for t in rec["quotes"]:
                k = 1.0
                for d, f in by_ticker.get(t, []):
                    if rec["date"] < d:
                        k *= f
                cum[(rec["date"], t)] = k
    snaps = []
    for rec in raw:
        quotes, inst = {}, {}
        for t, q in rec["quotes"].items():
            if not q["close"] or not q["volume"]:
                continue  # 當日無成交
            k = cum.get((rec["date"], t), 1.0)
            o = q["open"] or q["close"]
            quotes[t] = Quote(ticker=t, date=rec["date"], open=o * k, high=(q["high"] or o) * k,
                              low=(q["low"] or o) * k, close=q["close"] * k, volume=int(q["volume"] / k),
                              turnover=q["turnover"], vwap=q["turnover"] / q["volume"] * k)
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
