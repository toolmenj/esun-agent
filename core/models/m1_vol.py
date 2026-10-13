"""M1 波動度預測：HAR-RV，全體標的合併做最小平方法。→ SignalSet.vol_forecast

    特徵（t 日收盤可得）：rv1 = |r_t|、rv5 = 近 5 日日報酬標準差、rv22 = 近 22 日
    目標：未來 horizon 日的日報酬標準差
    訓練：只用「目標在 t 日以前已完全實現」的樣本（s + horizon ≤ t），取最近 train_window 個日期

用途是部位大小與高波動偏好，所以預測的是「日波動度」的水準，不是方向。
訓練樣本不足時退回 rv22（最近 22 日實現波動度），並不會讓整條線停擺。
"""

import numpy as np
import pandas as pd

FEATURES = ["rv1", "rv5", "rv22"]


def har_features(close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    r = np.log(close / close.shift(1))
    return {"r": r, "rv1": r.abs(), "rv5": r.rolling(5).std(), "rv22": r.rolling(22).std()}


def _stack(frames: dict[str, pd.DataFrame], dates) -> pd.DataFrame:
    cols = {k: frames[k].loc[dates].stack() for k in frames}
    return pd.DataFrame(cols).dropna()


def fit_predict(close: pd.DataFrame, as_of: str, horizon: int = 5, train_window: int = 120,
                min_train_dates: int = 20) -> tuple[dict[str, float], dict]:
    """回傳 (預測, 診斷資訊)。close 是日期 × 標的的收盤價面板，只會用到 as_of（含）以前的列。"""
    close = close.loc[:as_of]
    h = har_features(close)
    # 未來 horizon 日實現波動度，對齊到起算日 s
    target = h["r"][::-1].rolling(horizon).std()[::-1].shift(-1)

    dates = close.index
    last_trainable = len(dates) - 1 - horizon        # s + horizon ≤ t
    train_dates = dates[max(0, last_trainable - train_window + 1): last_trainable + 1]

    x_now = pd.DataFrame({k: h[k].iloc[-1] for k in FEATURES}).dropna()
    train = _stack({**{k: h[k] for k in FEATURES}, "y": target}, train_dates)
    n_dates = train.index.get_level_values(0).nunique()   # 特徵與目標都齊全的日期數
    info = {"as_of": as_of, "horizon": horizon, "train_dates": int(n_dates)}

    if n_dates < min_train_dates:
        info["method"] = "fallback_rv22"
        return {t: float(v) for t, v in x_now["rv22"].items()}, info

    X = np.column_stack([np.ones(len(train)), train[FEATURES].to_numpy()])
    beta, *_ = np.linalg.lstsq(X, train["y"].to_numpy(), rcond=None)

    pred = np.column_stack([np.ones(len(x_now)), x_now[FEATURES].to_numpy()]) @ beta
    floor = float(x_now["rv22"].min()) * 0.5      # 線性模型可能外插出負值，給一個保守下限
    info.update(method="har_ols", beta=[round(float(b), 6) for b in beta], train_rows=len(train))
    return {t: max(float(v), floor) for t, v in zip(x_now.index, pred)}, info
