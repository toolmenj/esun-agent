"""五因子特徵。嚴禁未來函數：計算 t 日特徵只用 t 日收盤（含）以前已公布的資料。

五個因子對應 rules/prospectus.yaml 宣告的選股因子（說明書寫了什麼，這裡就算什麼）：

    price_momentum    價格動能    close_{t-skip} / close_{t-N} - 1（跳過近期，避開短期反轉）
    revenue_momentum  營收動能    最近 N 個已公告月份的營收年增率平均（%）
    volatility        波動率      近 N 日日對數報酬標準差
    volume_change     成交量變化  近 5 日均成交金額 / 近 60 日均成交金額
    institutional     法人籌碼    近 N 日三大法人淨買超金額 / 同期成交金額

輸入是逐日的 MarketSnapshot（Part A 的正式資料層，或 research/ 的研究資料轉成的同格式）。
月營收取自最後一天快照的 revenue 欄位；計算時仍會再濾一次 available_from，防止資料層誤放未來資料。
"""

from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from core.contracts import FeatureFrame, MarketSnapshot, MonthlyRevenue  # noqa: F401（MonthlyRevenue 供舊 import 路徑使用）

PARAMS_PATH = Path(__file__).resolve().parents[2] / "rules" / "factor_params.yaml"
FACTORS = ["price_momentum", "revenue_momentum", "volatility", "volume_change", "institutional"]


def load_params(path=PARAMS_PATH) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def panels(history: list[MarketSnapshot]) -> dict[str, pd.DataFrame]:
    """逐日快照 → 日期 × 標的的面板。"""
    rows = {"close": {}, "turnover": {}, "inst": {}}
    for snap in sorted(history, key=lambda s: s.date):
        rows["close"][snap.date] = {t: q.close for t, q in snap.quotes.items()}
        rows["turnover"][snap.date] = {t: q.turnover for t, q in snap.quotes.items()}
        rows["inst"][snap.date] = dict(snap.institutional)
    return {k: pd.DataFrame.from_dict(v, orient="index").sort_index() for k, v in rows.items()}


def revenue_momentum(revenue: list[MonthlyRevenue], as_of: str, months: int) -> dict[str, float]:
    """as_of 當天已可用的最近 N 個月份年增率平均。可用月份不足 N 個的標的不給值。"""
    usable: dict[str, list[MonthlyRevenue]] = {}
    for r in revenue:
        if r.available_from <= as_of and r.yoy_pct is not None:
            usable.setdefault(r.ticker, []).append(r)
    out = {}
    for ticker, recs in usable.items():
        recent = sorted(recs, key=lambda r: r.period)[-months:]
        if len(recent) == months:
            out[ticker] = float(np.mean([r.yoy_pct for r in recent]))
    return out


def compute(p: dict[str, pd.DataFrame], revenue: list[MonthlyRevenue], as_of: str, params: dict) -> pd.DataFrame:
    """as_of 這一天的五因子原始值，index = 標的。只看 as_of 以前（含）的列。"""
    lb = params["lookback"]
    close = p["close"].loc[:as_of]
    turnover = p["turnover"].loc[:as_of]
    inst = p["inst"].loc[:as_of]

    required = max(params["min_history_days"], lb["price_momentum"] + 1, lb["price_momentum_skip"] + 1)
    if len(close) < required:
        raise ValueError(f"{as_of} 以前只有 {len(close)} 個交易日，五因子備援至少需要 {required} 日")

    enough = close.notna().sum() >= params["min_history_days"]
    tickers = enough[enough].index

    n, skip = lb["price_momentum"], lb.get("price_momentum_skip", 0)
    mom = close.iloc[-1 - skip] / close.iloc[-1 - n] - 1
    # 拉回：扣掉最近 skip 日的漲幅（中期強勢、短期沒有追高）。權重 0 即不扣
    pullback = lb.get("price_pullback_weight", 0.0)
    if pullback and skip:
        mom = mom - pullback * (close.iloc[-1] / close.iloc[-1 - skip] - 1)

    logret = np.log(close / close.shift(1))
    vol = logret.iloc[-lb["volatility"]:].std()

    vchg = turnover.iloc[-lb["volume_short"]:].mean() / turnover.iloc[-lb["volume_long"]:].mean()

    k = lb["institutional"]
    flow = inst.iloc[-k:].sum() / (turnover.iloc[-k:].sum() / 1e8)  # 億元 / 億元

    df = pd.DataFrame({
        "price_momentum": mom,
        "volatility": vol,
        "volume_change": vchg,
        "institutional": flow,
    }).reindex(tickers)
    rev = revenue_momentum(revenue, as_of, lb["revenue_months"])
    df["revenue_momentum"] = pd.Series(rev).reindex(tickers)
    return df[FACTORS]


def build_features(history: list[MarketSnapshot], params: dict | None = None) -> FeatureFrame:
    """以 history 最後一天為 t，產出 t 日特徵。缺值不放進 dict（契約規定）。"""
    params = params or load_params()
    latest = max(history, key=lambda s: s.date)
    as_of, revenue = latest.date, latest.revenue
    df = compute(panels(history), revenue, as_of, params)
    values = {
        t: {f: float(v) for f, v in row.items() if pd.notna(v) and np.isfinite(v)}
        for t, row in df.iterrows()
    }
    return FeatureFrame(date=as_of, values=values, feature_names=list(FACTORS))
