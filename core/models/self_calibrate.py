"""Agent 自主校正：依最近實績自動調配多個選股方法的權重，開賽期間不需人工介入。

每個交易日 t：
1. 每種方法（LightGBM、Ridge、純高波動…）都產生預測（影子比賽，只有綜合結果真的下單）
2. 對答案：取標籤已實現的最近 WINDOW 個日期（d ≤ t − H − 1），算各方法在波動篩選名單內的 IC
3. 配權：權重 ∝ max(IC, 0)；綜合分數 = Σ 權重 × 該方法當天的排名百分位
4. 全部方法的 IC 都 ≤ 0 → 失效保護（FAILSAFE），依開賽前凍結的規則處理

規則與參數在開賽前凍結；每天的 IC、權重、模式都輸出成紀錄，由 LLM 寫進 D-Plan 說明「為什麼調整」。
"""

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

WINDOW = 20
HORIZON = 5


@dataclass
class CalibrationLog:
    date: str
    mode: str                                # "weighted" / "failsafe"
    ic: dict[str, float] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    n_eval_dates: int = 0


def daily_ic(pred: pd.Series, fwd: pd.Series) -> pd.Series:
    """每天一個 IC（預測排名與實現報酬排名的相關）。pred、fwd 索引為 (date, ticker)。"""
    df = pd.DataFrame({"p": pred, "f": fwd}).dropna()
    return df.groupby(level="date").apply(lambda x: x["p"].rank().corr(x["f"].rank()) if len(x) > 5 else np.nan)


def daily_top_excess(pred: pd.Series, fwd_all: pd.Series, top_n: int = 22) -> pd.Series:
    """每天一個值：該方法排名前 top_n 檔的實現報酬平均 − 全體（150 檔）平均。直接衡量「有沒有賺」。"""
    df = pd.DataFrame({"p": pred}).join(fwd_all.rename("f"), how="left").dropna()
    mean_all = fwd_all.groupby(level="date").mean()
    top = df.groupby(level="date").apply(lambda x: x.nlargest(top_n, "p")["f"].mean() if len(x) >= top_n else np.nan)
    return top - mean_all.reindex(top.index)


def calibrate(preds: dict[str, pd.Series], fwd: pd.Series, failsafe: str = "pure_vol",
              vol_key: str = "純高波動", window: int = WINDOW, horizon: int = HORIZON,
              metric: str = "ic"):
    """回傳 (綜合分數 Series[date, ticker], 每日 CalibrationLog 清單)。

    metric：
      "ic"      以預測與報酬的排名相關評分（各方法須在同一名單內比較）
      "excess"  以前 22 檔相對全體的超額報酬評分（不同名單的方法也能比較；fwd 須含全體）

    failsafe：
      "pure_vol"  全部失準時改用 vol_key 方法的分數（只持有最高波動）
      "equal"     全部失準時各方法等權（不押任何一個）
    """
    score_fn = daily_ic if metric == "ic" else daily_top_excess
    ics = pd.DataFrame({m: score_fn(p, fwd) for m, p in preds.items()}).sort_index()
    dates = sorted(set().union(*[p.index.get_level_values("date") for p in preds.values()]))
    ranks = {m: p.groupby(level="date").rank(pct=True) for m, p in preds.items()}
    out, logs = [], []
    for i, d in enumerate(dates):
        # 只用標籤已實現的日期：d' ≤ d − H − 1（以預測日序列計）
        realized = [x for x in dates[:max(0, i - horizon)] if x in ics.index][-window:]
        recent = ics.loc[realized].mean() if realized else pd.Series(dtype=float)
        pos = recent.clip(lower=0).fillna(0)
        if realized and pos.sum() > 0:
            w = (pos / pos.sum()).to_dict()
            mode = "weighted"
        elif not realized:
            w = {m: 1 / len(preds) for m in preds}          # 還沒有實績：等權起步
            mode = "warmup"
        else:
            w = {vol_key: 1.0} if failsafe == "pure_vol" else {m: 1 / len(preds) for m in preds}
            mode = "failsafe"
        parts = [ranks[m].xs(d, level="date") * wt for m, wt in w.items() if wt > 0 and d in ranks[m].index.get_level_values("date")]
        if parts:
            # 不在某方法名單內的標的，該方法的貢獻記 0（名單不同的方法也能合併）
            s = pd.concat(parts, axis=1).fillna(0).sum(axis=1)
            out.append(pd.concat({d: s}, names=["date", "ticker"]))
        logs.append(CalibrationLog(d, mode, {k: round(float(v), 4) for k, v in recent.items()},
                                   {k: round(float(v), 4) for k, v in w.items()}, len(realized)))
    return (pd.concat(out) if out else pd.Series(dtype=float)), logs
