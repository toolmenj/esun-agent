"""機器學習排序：在高波動標的裡預測「隔天均價買進、持有 5 日」的相對報酬。

流程（每個交易日 t 收盤後）：
1. 波動篩選：近 20 日實現波動度最高的 UNIVERSE_N 檔（高波動是範圍，不是加分項）
2. 特徵：五個宣告因子的多種版本 + 波動 + 收盤相對均價，全部只用 t 日以前資料，
   每天在 150 檔內轉成排名百分位（消除不同時期的尺度差異）
3. 標籤：vwap(t+1+H) / vwap(t+1) − 1（比賽以當日均價成交），再轉成當天篩選後名單內的排名
4. 訓練只用標籤已實現的樣本：d + 1 + H ≤ t，也就是 d ≤ t − H − 1
5. 模型：LightGBM（可學因子交互作用）與 Ridge（線性對照）

每週重新訓練一次（RETRAIN_EVERY）；訓練程序寫死、完全自動，屬於 Agent 自主學習而非人為調參。
"""

import numpy as np
import pandas as pd

from core.contracts import MarketSnapshot

HORIZON = 5
UNIVERSE_N = 50
RETRAIN_EVERY = 5
MIN_TRAIN_DATES = 120

FEATURES = [
    # 價格動能
    "ret_5", "ret_20", "ret_60", "mom_60_20",
    # 收盤相對均價（比賽以均價成交、收盤計價）
    "close_vwap", "close_vwap_5",
    # 波動率
    "rv_5", "rv_20", "range_5",
    # 成交量變化
    "turn_ratio", "turn_20",
    # 法人籌碼
    "inst_5", "inst_20",
    # 營收動能
    "rev_yoy", "rev_yoy_3m", "rev_yoy_chg", "rev_age",
]
LGB_PARAMS = dict(n_estimators=300, learning_rate=0.03, num_leaves=15, min_child_samples=80,
                  subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
                  random_state=11105, verbose=-1, deterministic=True, force_row_wise=True)


def snapshot_panels(history: list[MarketSnapshot]) -> dict[str, pd.DataFrame]:
    snaps = sorted(history, key=lambda s: s.date)
    get = lambda f: pd.DataFrame.from_dict({s.date: {t: f(q) for t, q in s.quotes.items()} for s in snaps},
                                           orient="index").sort_index()
    return {
        "close": get(lambda q: q.close), "vwap": get(lambda q: q.vwap), "high": get(lambda q: q.high),
        "low": get(lambda q: q.low), "turnover": get(lambda q: q.turnover),
        "inst": pd.DataFrame.from_dict({s.date: dict(s.institutional) for s in snaps}, orient="index").sort_index(),
    }


def revenue_features(history: list[MarketSnapshot], dates, tickers) -> dict[str, pd.DataFrame]:
    """每個日期 × 標的，取當天已可用（available_from ≤ 日期）的最新營收資訊。"""
    recs = {(r.ticker, r.period): r for s in history for r in s.revenue}   # 每份快照都帶完整清單，去重
    by_ticker: dict[str, list] = {}
    for r in recs.values():
        by_ticker.setdefault(r.ticker, []).append(r)
    out = {k: pd.DataFrame(index=dates, columns=tickers, dtype=float) for k in ("rev_yoy", "rev_yoy_3m", "rev_yoy_chg", "rev_age")}
    idx = pd.to_datetime(pd.Index(dates))
    for t, rs in by_ticker.items():
        if t not in tickers:
            continue
        rs = sorted(rs, key=lambda r: r.period)
        yoy = [r.yoy_pct for r in rs]
        rows = []
        for k, r in enumerate(rs):
            prev3 = yoy[max(0, k - 3):k]
            rows.append({"avail": pd.Timestamp(r.available_from), "rev_yoy": yoy[k],
                         "rev_yoy_3m": float(np.mean(yoy[max(0, k - 2):k + 1])),
                         "rev_yoy_chg": yoy[k] - float(np.mean(prev3)) if prev3 else np.nan})
        # 同一可用日可能有多筆（回補）：取期別最新者
        df = pd.DataFrame(rows).groupby("avail").last().sort_index()
        m = pd.merge_asof(pd.DataFrame({"d": idx}), df, left_on="d", right_index=True, direction="backward")
        last_avail = pd.merge_asof(pd.DataFrame({"d": idx}), pd.DataFrame({"a": df.index}, index=df.index),
                                   left_on="d", right_index=True, direction="backward")["a"]
        out["rev_yoy"][t] = m["rev_yoy"].to_numpy()
        out["rev_yoy_3m"][t] = m["rev_yoy_3m"].to_numpy()
        out["rev_yoy_chg"][t] = m["rev_yoy_chg"].to_numpy()
        out["rev_age"][t] = (idx - pd.DatetimeIndex(last_avail)).days.to_numpy()
    return out


def build_dataset(history: list[MarketSnapshot], horizon: int = HORIZON, universe_n: int | None = None) -> pd.DataFrame:
    """長表：(date, ticker) × [特徵..., rv_20_raw, fwd, in_universe]。fwd 只供訓練與評估。"""
    p = snapshot_panels(history)
    close, vwap, turnover, inst = p["close"], p["vwap"], p["turnover"], p["inst"].reindex_like(p["close"])
    lr = np.log(close / close.shift(1))
    raw = {
        "ret_5": close / close.shift(5) - 1, "ret_20": close / close.shift(20) - 1, "ret_60": close / close.shift(60) - 1,
        "mom_60_20": close.shift(20) / close.shift(60) - 1,
        "close_vwap": close / vwap - 1, "close_vwap_5": (close / vwap - 1).rolling(5).mean(),
        "rv_5": lr.rolling(5).std(), "rv_20": lr.rolling(20).std(),
        "range_5": ((p["high"] - p["low"]) / close).rolling(5).mean(),
        "turn_ratio": turnover.rolling(5).mean() / turnover.rolling(60).mean(),
        "turn_20": np.log(turnover.rolling(20).mean()),
        "inst_5": inst.rolling(5).sum() / (turnover.rolling(5).sum() / 1e8),
        "inst_20": inst.rolling(20).sum() / (turnover.rolling(20).sum() / 1e8),
    }
    raw.update(revenue_features(history, close.index, list(close.columns)))
    # 每天在全體內轉成排名百分位
    feats = {k: v.astype(float).rank(axis=1, pct=True) for k, v in raw.items()}
    fwd = vwap.shift(-(1 + horizon)) / vwap.shift(-1) - 1
    vol_rank = raw["rv_20"].rank(axis=1, ascending=False)
    long = pd.concat({**{k: v.stack(future_stack=True) for k, v in feats.items()},
                      "rv_20_raw": raw["rv_20"].stack(future_stack=True),
                      "fwd": fwd.stack(future_stack=True),
                      "vol_rank": vol_rank.stack(future_stack=True)}, axis=1)
    long.index.names = ["date", "ticker"]
    long = long[long["rv_20_raw"].notna()]
    long["in_universe"] = long["vol_rank"] <= (universe_n or UNIVERSE_N)
    return long


def _label(df: pd.DataFrame) -> pd.Series:
    return df.groupby(level="date")["fwd"].rank(pct=True)


def fit(train: pd.DataFrame, kind: str):
    X, y = train[FEATURES], _label(train)
    ok = y.notna()
    X, y = X[ok], y[ok]
    if kind == "lgbm":
        import lightgbm as lgb
        return lgb.LGBMRegressor(**LGB_PARAMS).fit(X, y)
    from sklearn.linear_model import Ridge
    return Ridge(alpha=10.0).fit(X.fillna(0.5), y)


def predict(model, rows: pd.DataFrame, kind: str) -> pd.Series:
    X = rows[FEATURES] if kind == "lgbm" else rows[FEATURES].fillna(0.5)
    return pd.Series(model.predict(X), index=rows.index)


def walk_forward(data: pd.DataFrame, kind: str = "lgbm", horizon: int = HORIZON,
                 retrain_every: int = RETRAIN_EVERY, min_train_dates: int = MIN_TRAIN_DATES,
                 high_vol_only: bool = True, predict_from: str | None = None):
    """滾動預測。回傳 (預測 Series[date, ticker], 每次重訓的特徵重要度)。

    high_vol_only=True 只在波動篩選後的名單內訓練與預測；False 用全部 150 檔。
    predict_from：只輸出這天以後的預測（正式每日執行用）。重訓時點與完整回測相同，
    所以同一份歷史下，正式執行與回測得到逐位元相同的預測。
    """
    uni = data[data["in_universe"]] if high_vol_only else data
    dates = sorted(uni.index.get_level_values("date").unique())
    preds, importances = [], []
    model, fit_at = None, None                         # fit_at：目前模型（或應有模型）的重訓時點
    for i, d in enumerate(dates):
        last_train = i - horizon - 1                   # d' ≤ t − H − 1：標籤已實現
        if last_train + 1 < min_train_dates:
            continue
        if fit_at is None or (i - min_train_dates) % retrain_every == 0:
            fit_at, model = i, None
        if predict_from and d < predict_from:
            continue
        if model is None:
            model = fit(uni.loc[dates[0]:dates[fit_at - horizon - 1]], kind)
            if kind == "lgbm":
                importances.append(pd.Series(model.feature_importances_, index=FEATURES, name=dates[fit_at]))
        preds.append(predict(model, uni.loc[[d]], kind))
    imp = pd.DataFrame(importances) if importances else pd.DataFrame(columns=FEATURES)
    return pd.concat(preds) if preds else pd.Series(dtype=float), imp
