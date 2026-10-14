"""正式選股策略：高波動名單內的機器學習排序 + Agent 自主校正。

每個交易日收盤後（由 core/models/signals.build_signals 呼叫）：
1. 建特徵與標籤（core/models/ml_rank.py），每天取近 20 日波動最高的 50 檔
2. 多種方法影子預測（config 的 methods；可選 LightGBM、Ridge、純高波動、短期反轉）
3. 自主校正（core/models/self_calibrate.py）：依最近 window 個已實現日的 IC 配權，全部失準時依 failsafe 處理
   （2026-10-14 一個月最佳化選定：LightGBM＋Ridge＋純高波動、window 20、failsafe pure_vol）
4. 今天的綜合分數 → 名單內百分位 → SignalSet.return_rank（名單外的標的不給值）

參數在 config/models.yaml 的 quant.strategy，10/25 凍結。
選定依據（research/README.md）：2024/10–2026/10 滾動回測，三段期間中兩段大幅勝過 150 檔等權。
歷史不足以訓練時退回五因子綜合分數（core/models/m2_rank.py），整條線不停擺。
"""

from pathlib import Path

import pandas as pd
import yaml

from core.contracts import MarketSnapshot
from core.models import ml_rank
from core.models.self_calibrate import calibrate

CONFIG = Path(__file__).resolve().parents[2] / "config" / "models.yaml"
ALL_METHODS = ("LightGBM", "Ridge", "純高波動", "短期反轉")


def load_config(path=CONFIG) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))["quant"]["strategy"]


def required_days(cfg: dict | None = None) -> int:
    cfg = cfg or load_config()
    return ml_rank.MIN_TRAIN_DATES + cfg.get("horizon", ml_rank.HORIZON) + cfg["window"] + 2


def ml_scores(history: list[MarketSnapshot], cfg: dict | None = None):
    """回傳 (今天名單內的綜合分數 Series[ticker], 今天的 CalibrationLog)。歷史不足回傳 (None, None)。"""
    cfg = cfg or load_config()
    H = cfg.get("horizon", ml_rank.HORIZON)
    data = ml_rank.build_dataset(history, horizon=H, universe_n=cfg.get("universe_n"))
    uni = data[data["in_universe"]]
    dates = sorted(uni.index.get_level_values("date").unique())
    if len(dates) < required_days(cfg):
        return None, None
    # 校正只需要最近 window 個已實現日的預測：從 t − H − window 起預測即可（與完整回測結果相同）
    predict_from = dates[-(cfg["window"] + H + 1)]
    lg, _ = ml_rank.walk_forward(data, "lgbm", horizon=H, predict_from=predict_from)
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=H, predict_from=predict_from)
    if lg.empty:
        return None, None
    # 各方法對齊同一組日期（與回測相同）：只用模型有預測的日期
    every = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index], "短期反轉": -uni["ret_5"].loc[lg.index]}
    preds = {m: every[m] for m in cfg.get("methods", ALL_METHODS)}
    vol_key = "純高波動" if "純高波動" in preds else next(iter(preds))
    combined, logs = calibrate(preds, uni["fwd"], failsafe=cfg["failsafe"], vol_key=vol_key,
                               window=cfg["window"], horizon=H, metric="ic")
    today = dates[-1]
    return combined.xs(today, level="date"), logs[-1]


def to_rank(score: pd.Series) -> dict[str, float]:
    """名單內百分位 0–1，1 最看好。"""
    if len(score) < 2:
        return {t: 1.0 for t in score.index}
    pct = (score.rank(method="average") - 1) / (len(score) - 1)
    return {t: round(float(v), 6) for t, v in pct.sort_index().items()}
