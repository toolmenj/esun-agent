"""Point-in-time 市場快照與 hash。重放的基礎：同一個 snapshot_hash 必須重現同一份 D-Plan。

原始資料（不進 git），目錄結構與 data/research/ 相同，研究版讀取程式可直接拿來比對：

    data/market/daily/<YYYYMMDD>.json     150 檔日行情＋三大法人；休市日留 <YYYYMMDD>.closed
    data/market/exrights.json             除權除息（上市＋上櫃）
    data/market/revenue/<YYYY-MM>.json    月營收；first_seen 為各公司第一次被抓到的日期（#16）

讀取：

    snaps = load_snapshots()                  # 全部，與研究版行為相同（run_day 用）
    snaps = load_snapshots(until="2026-10-16")  # 只用該日以前可取得的資料（重放用）

價格還原除權息與分割（與 research/load.py 同一套規則）：
1. 官方除權息表：比例 = 參考價 / 除權息前收盤價（股息由比賽期末加回淨值，故還原成總報酬）
2. 表上沒有、但單日變動超過漲跌幅上限者（面額變更、分割）：比例 = 當日收盤 / 前日收盤
"""

import hashlib
import json
import os
from pathlib import Path

from core.contracts import MarketSnapshot, MonthlyRevenue, Quote

ROOT = Path(__file__).resolve().parents[2]
MARKET = ROOT / "data" / "market"
LIMIT = 0.105   # 台股單日漲跌幅上限 10%，超過只可能是除權息、分割、減資


# ---------------------------------------------------------------- 落盤


def write_json(path: Path, obj) -> Path:
    """原子寫入：先寫暫存檔再改名。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def day_path(d: str, root=MARKET) -> Path:
    return Path(root) / "daily" / f"{d.replace('-', '')}.json"


def write_snapshot(rec: dict, root=MARKET) -> Path:
    """存一個交易日的原始行情（market.fetch_day 的輸出）。"""
    return write_json(day_path(rec["date"], root), rec)


def mark_closed(d: str, root=MARKET) -> None:
    p = Path(root) / "daily" / f"{d.replace('-', '')}.closed"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()


def is_done(d: str, root=MARKET) -> bool:
    p = day_path(d, root)
    return p.exists() or p.with_suffix(".closed").exists()


# ---------------------------------------------------------------- 讀取


def _raw_days(root, until) -> list[dict]:
    paths = sorted((Path(root) / "daily").glob("*.json"))
    raw = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    return [r for r in raw if until is None or r["date"] <= until]


def _exrights(root, until) -> list[dict]:
    p = Path(root) / "exrights.json"
    ex = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    return [e for e in ex if until is None or e["date"] <= until]


def adjustment_factors(raw: list[dict], exrights: list[dict]) -> dict[tuple[str, str], float]:
    """{(日期, 代號): 還原比例}。該日以前的價格乘上比例，除權息與分割就不會被算成漲跌。"""
    factors = {(e["date"], e["ticker"]): e["ref"] / e["prev_close"] for e in exrights}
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


def load_revenue(root=MARKET, until=None) -> list[MonthlyRevenue]:
    """available_from 優先用實際第一次抓到的日期（#16），沒有紀錄時用法定期限次日。"""
    out = []
    for path in sorted((Path(root) / "revenue").glob("*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        seen = rec.get("first_seen", {})
        for t, r in rec["rows"].items():
            if r["yoy_pct"] is None:
                continue
            avail = min(seen.get(t, rec["available_from"]), rec["available_from"])
            if until is None or avail <= until:
                out.append(MonthlyRevenue(ticker=t, period=rec["period"], available_from=avail,
                                          revenue=r["revenue"], yoy_pct=r["yoy_pct"]))
    return out


def _canon(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hash_chain(raw: list[dict], exrights: list[dict], revenue: list[MonthlyRevenue]) -> dict[str, str]:
    """每個交易日的 snapshot_hash = sha256(前一日 hash ＋ 當日新增的原始輸入)。

    鏈式 hash 涵蓋「到該日為止」用到的全部原始資料：日行情、除權息、當日變成可用的月營收。
    任何一天的任何一筆原始資料不同，之後每一天的 hash 都會不同；之後才出現的資料不影響之前的 hash。
    """
    out, h, prev = {}, "", ""
    for rec in raw:
        d = rec["date"]
        payload = {
            "day": rec,
            "exrights": [e for e in exrights if prev < e["date"] <= d],
            "revenue": sorted([r.ticker, r.period, r.available_from, r.revenue, r.yoy_pct]
                              for r in revenue if prev < r.available_from <= d),
        }
        h = hashlib.sha256(h.encode() + _canon(payload)).hexdigest()
        out[d] = "sha256:" + h
        prev = d
    return out


def load_snapshots(root=MARKET, until: str | None = None, adjust: bool = True) -> list[MarketSnapshot]:
    """每份快照只放當天已可取得的月營收（available_from ≤ date）。until 之後的原始資料完全不讀。"""
    raw = _raw_days(root, until)
    exrights = _exrights(root, until)
    revenue = sorted(load_revenue(root, until), key=lambda r: r.available_from)
    hashes = _hash_chain(raw, exrights, revenue)

    cum: dict[tuple[str, str], float] = {}
    if adjust:
        by_ticker: dict[str, list] = {}
        for (d, t), f in adjustment_factors(raw, exrights).items():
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
                                    revenue=[r for r in revenue if r.available_from <= rec["date"]],
                                    snapshot_hash=hashes[rec["date"]]))
    return snaps


def load_snapshot(date: str, root=MARKET) -> MarketSnapshot:
    """單日快照（point-in-time：只用該日以前的資料）。"""
    snaps = load_snapshots(root, until=date)
    if not snaps or snaps[-1].date != date:
        raise KeyError(f"{date} 沒有行情資料")
    return snaps[-1]


def snapshot_hash(date: str, root=MARKET) -> str:
    return load_snapshot(date, root).snapshot_hash
