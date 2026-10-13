"""自主校正：準的方法加權、全部失準觸發保護、只用已實現的報酬。"""
import numpy as np
import pandas as pd

from core.models.self_calibrate import calibrate


def make(n_days=60, n_tickers=30, seed=0):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2026-01-01", periods=n_days).strftime("%Y-%m-%d")
    idx = pd.MultiIndex.from_product([dates, [f"{1000 + i}" for i in range(n_tickers)]], names=["date", "ticker"])
    fwd = pd.Series(rng.normal(0, 0.05, len(idx)), index=idx)
    noise = lambda: pd.Series(rng.normal(0, 0.05, len(idx)), index=idx)
    return dates, fwd, noise


def test_accurate_method_gets_the_weight():
    dates, fwd, noise = make()
    preds = {"好": fwd + noise() * 0.5, "壞": -fwd + noise() * 0.5, "純高波動": noise()}
    _, logs = calibrate(preds, fwd)
    late = logs[-1]
    assert late.mode == "weighted" and late.weights.get("好", 0) > 0.9
    assert late.weights.get("壞", 0) == 0


def test_failsafe_when_everything_fails():
    dates, fwd, noise = make()
    preds = {"A": -fwd + noise() * 0.3, "B": -fwd + noise() * 0.3, "純高波動": -fwd + noise() * 0.3}
    _, logs = calibrate(preds, fwd, failsafe="pure_vol")
    assert logs[-1].mode == "failsafe" and logs[-1].weights == {"純高波動": 1.0}
    _, logs2 = calibrate(preds, fwd, failsafe="equal")
    assert logs2[-1].mode == "failsafe" and len(logs2[-1].weights) == 3


def test_weights_use_only_realized_returns():
    """把第 40 天之後的實現報酬改掉，第 40+H 天以前的權重必須不變。"""
    dates, fwd, noise = make()
    preds = {"好": fwd + noise() * 0.5, "壞": -fwd + noise() * 0.5, "純高波動": noise()}
    _, a = calibrate(preds, fwd)
    fwd2 = fwd.copy()
    late = fwd2.index.get_level_values("date") >= dates[40]
    fwd2[late] = -fwd2[late]
    _, b = calibrate(preds, fwd2)
    for x, y in zip(a[:46], b[:46]):                 # 第 46 天才可能用到第 40 天的實現報酬（H=5）
        assert x.weights == y.weights, x.date
    assert any(x.weights != y.weights for x, y in zip(a[46:], b[46:]))


def test_warmup_uses_equal_weights():
    dates, fwd, noise = make(10)
    preds = {"A": noise(), "B": noise()}
    _, logs = calibrate(preds, fwd)
    assert logs[0].mode == "warmup" and logs[0].weights == {"A": 0.5, "B": 0.5}
