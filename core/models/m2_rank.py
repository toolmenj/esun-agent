"""M2 五因子評分排序 → SignalSet.return_rank（當日橫斷面百分位 0–1，1 最看好）。

1. 每個因子做橫斷面 z 分數，截尾 ±3（避免單一極端值主導）
2. 依 rules/factor_params.yaml 的權重加總；某因子缺值的標的，該因子以 0（中性）計
3. 綜合分數轉百分位：最低 0、最高 1；同分取平均名次

完全確定性：同一份 FeatureFrame 與參數，必得同一組排序。
"""

import pandas as pd

from core.contracts import FeatureFrame
from core.features.build import FACTORS, load_params


def zscores(features: FeatureFrame) -> pd.DataFrame:
    df = pd.DataFrame.from_dict(features.values, orient="index").reindex(columns=FACTORS)
    z = (df - df.mean()) / df.std(ddof=0)
    return z.clip(-3, 3).fillna(0.0)


def composite(features: FeatureFrame, params: dict | None = None) -> pd.Series:
    weights = (params or load_params())["weights"]
    z = zscores(features)
    return sum(z[f] * weights[f] for f in FACTORS)


def rank_returns(features: FeatureFrame, params: dict | None = None) -> dict[str, float]:
    score = composite(features, params)
    if len(score) < 2:
        return {t: 1.0 for t in score.index}
    pct = (score.rank(method="average") - 1) / (len(score) - 1)
    return {t: round(float(v), 6) for t, v in pct.sort_index().items()}
