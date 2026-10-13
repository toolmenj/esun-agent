"""機器學習排序：不偷看未來、波動篩選、確定性。合成資料，不需網路。"""
from datetime import date, timedelta

import numpy as np
import pandas as pd

from core.contracts import MarketSnapshot, MonthlyRevenue, Quote
from core.models import ml_rank


def make_history(n_days=170, n_tickers=60, seed=0):
    rng = np.random.default_rng(seed)
    tickers = [f"{1000 + i}" for i in range(n_tickers)]
    vols = np.linspace(0.01, 0.05, n_tickers)
    d, days = date(2025, 1, 2), []
    while len(days) < n_days:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    rev = [MonthlyRevenue(t, f"2025-{m:02d}", f"2025-{m + 1:02d}-11", 1000.0, float(rng.normal(10, 20)))
           for t in tickers for m in range(1, 10)]
    price = np.full(n_tickers, 100.0)
    snaps = []
    for day in days:
        price = price * np.exp(rng.normal(0, vols))
        quotes = {}
        for t, p in zip(tickers, price):
            v = int(rng.integers(1, 5)) * 1_000_000
            vw = p * (1 + rng.normal(0, 0.003))
            quotes[t] = Quote(t, day, p, p * 1.01, p * 0.99, p, v, v * vw, vw)
        inst = {t: float(rng.normal(0, 1)) for t in tickers}
        snaps.append(MarketSnapshot(day, quotes, {}, inst, {}, {}, {},
                                    revenue=[r for r in rev if r.available_from <= day]))
    return snaps


def test_dataset_filters_high_vol_universe():
    df = ml_rank.build_dataset(make_history())
    per_day = df.groupby(level="date")["in_universe"].sum()
    assert per_day.max() == ml_rank.UNIVERSE_N
    late = df.loc[df.index.get_level_values("date")[-1]]
    assert late[late["in_universe"]]["rv_20_raw"].min() >= late[~late["in_universe"]]["rv_20_raw"].max()


def test_label_is_vwap_to_vwap_after_next_day():
    snaps = make_history(80)
    df = ml_rank.build_dataset(snaps)
    d0, t = snaps[30].date, "1000"
    expect = snaps[30 + 1 + ml_rank.HORIZON].quotes[t].vwap / snaps[31].quotes[t].vwap - 1
    assert df.loc[(d0, t), "fwd"] == expect


def test_features_do_not_use_future_data():
    snaps = make_history()
    cut = 120
    a = ml_rank.build_dataset(snaps)
    b = ml_rank.build_dataset(snaps[:cut + 1])
    d = snaps[cut].date
    pd.testing.assert_frame_equal(a.loc[d, ml_rank.FEATURES], b.loc[d, ml_rank.FEATURES])


def test_walk_forward_predictions_ignore_future_prices():
    """把第 150 天之後的價格亂改，第 150 天以前的預測必須完全相同（訓練只用已實現的標籤）。"""
    snaps = make_history(170)
    p1, _ = ml_rank.walk_forward(ml_rank.build_dataset(snaps), "lgbm", min_train_dates=100)
    rng = np.random.default_rng(99)
    for s in snaps[150:]:
        for q in s.quotes.values():
            k = float(rng.uniform(0.5, 1.5))
            q.close *= k; q.vwap *= k; q.high *= k; q.low *= k; q.turnover *= k
    p2, _ = ml_rank.walk_forward(ml_rank.build_dataset(snaps), "lgbm", min_train_dates=100)
    cut = snaps[150].date
    early1 = p1[p1.index.get_level_values("date") < cut]
    early2 = p2[p2.index.get_level_values("date") < cut]
    assert len(early1) > 0
    pd.testing.assert_series_equal(early1, early2)


def test_walk_forward_is_deterministic_and_ridge_runs():
    df = ml_rank.build_dataset(make_history(150))
    a, imp = ml_rank.walk_forward(df, "lgbm", min_train_dates=100)
    b, _ = ml_rank.walk_forward(df, "lgbm", min_train_dates=100)
    pd.testing.assert_series_equal(a, b)
    assert list(imp.columns) == ml_rank.FEATURES
    r, _ = ml_rank.walk_forward(df, "ridge", min_train_dates=100)
    assert len(r) == len(a)
