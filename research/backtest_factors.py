"""五因子回測：比較回看期間與權重組合，產出給隊長做決策的表格。

    python research/backtest_factors.py            # 讀 data/research/，結果寫到 research/results/

設計（盡量貼近比賽）：
- t 日收盤後算特徵與排序（只用 t 日以前資料）
- 進場價 = t+1 日成交均價（比賽以當日均價成交），出場價 = t+H 日成交均價
- 指標：
    IC          排序分數與未來報酬的等級相關，逐日計算後取平均；t 值 = 平均 / 標準誤
    前10超額    排名前 10 檔（≈ 核心持股）的平均報酬 − 全體平均
    前10勝率    前10超額 > 0 的日期比例
    前10波動    前 10 檔等權組合的日報酬標準差（越高越符合高波動目標）
- 限制：只有約 7 個月資料、單一市況，結果只用來排除明顯不好的設定，不可當作績效預測
"""

import copy
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.features.build import FACTORS, compute, load_params, panels  # noqa: E402
from core.models.m2_rank import zscores  # noqa: E402
from core.contracts import FeatureFrame  # noqa: E402
from research.load import load_revenue, load_snapshots  # noqa: E402

OUT = ROOT / "research" / "results"

WEIGHT_SETS = {
    "定案（動能0.3、量0.1）": {"price_momentum": 0.3, "revenue_momentum": 0.2, "volatility": 0.2, "volume_change": 0.1, "institutional": 0.2},
    "等權": {f: 0.2 for f in FACTORS},
    "動能為主": {"price_momentum": 0.3, "revenue_momentum": 0.3, "volatility": 0.2, "volume_change": 0.1, "institutional": 0.1},
    "價格＋波動": {"price_momentum": 0.4, "revenue_momentum": 0.1, "volatility": 0.4, "volume_change": 0.05, "institutional": 0.05},
    "不含波動": {"price_momentum": 0.25, "revenue_momentum": 0.25, "volatility": 0.0, "volume_change": 0.25, "institutional": 0.25},
}
MOMENTUM_LOOKBACKS = [40, 60]   # 皆跳過近 price_momentum_skip 日
HORIZONS = [5, 20]
TOP_N = 10


def vwap_panel(snaps):
    return pd.DataFrame.from_dict({s.date: {t: q.vwap for t, q in s.quotes.items()} for s in snaps},
                                  orient="index").sort_index()


def run():
    snaps = load_snapshots()
    revenue = load_revenue()
    p = panels(snaps)
    vwap = vwap_panel(snaps)
    close = p["close"]
    dates = list(close.index)
    base = load_params()
    daily_ret = close.pct_change()

    eval_idx = range(max(base["min_history_days"], max(MOMENTUM_LOOKBACKS) + 1), len(dates) - 1)
    rows, single = [], {}
    for lb in MOMENTUM_LOOKBACKS:
        params = copy.deepcopy(base)
        params["lookback"]["price_momentum"] = lb
        params["min_history_days"] = max(base["min_history_days"], lb + 1)
        feats = {dates[i]: compute(p, revenue, dates[i], params) for i in eval_idx}

        for H in HORIZONS:
            for name, w in WEIGHT_SETS.items():
                ics, excess, top_vol = [], [], []
                for i in eval_idx:
                    if i + H >= len(dates):
                        break
                    t, entry, exit_ = dates[i], dates[i + 1], dates[i + H]
                    df = feats[t]
                    ff = FeatureFrame(t, {k: r.dropna().to_dict() for k, r in df.iterrows()}, FACTORS)
                    z = zscores(ff)
                    score = sum(z[f] * w[f] for f in FACTORS)
                    fwd = (vwap.loc[exit_] / vwap.loc[entry] - 1).reindex(score.index).dropna()
                    s = score.reindex(fwd.index)
                    if len(fwd) < 30:
                        continue
                    ics.append(s.rank().corr(fwd.rank()))
                    top = s.nlargest(TOP_N).index
                    excess.append(fwd[top].mean() - fwd.mean())
                    top_vol.append(daily_ret.loc[dates[i + 1]: exit_, top].mean(axis=1).std() if H > 1 else np.nan)
                ics, excess = np.array(ics), np.array(excess)
                rows.append({
                    "價格動能回看": lb, "持有天數": H, "權重": name, "樣本日數": len(ics),
                    "IC": ics.mean(), "IC t值": ics.mean() / (ics.std(ddof=1) / np.sqrt(len(ics))),
                    "前10超額%": excess.mean() * 100, "前10勝率%": (excess > 0).mean() * 100,
                    "前10日波動%": np.nanmean(top_vol) * 100,
                })

            # 單一因子 IC（用定案的回看 60、跳過 20），看各因子本身有沒有預測力
            if lb == 60:
                for f in FACTORS:
                    ics = []
                    for i in eval_idx:
                        if i + H >= len(dates):
                            break
                        fwd = (vwap.loc[dates[i + H]] / vwap.loc[dates[i + 1]] - 1)
                        x = feats[dates[i]][f]
                        both = pd.concat([x, fwd], axis=1).dropna()
                        if len(both) >= 30:
                            ics.append(both.iloc[:, 0].rank().corr(both.iloc[:, 1].rank()))
                    ics = np.array(ics)
                    single[(f, H)] = (ics.mean(), ics.mean() / (ics.std(ddof=1) / np.sqrt(len(ics))))

    table = pd.DataFrame(rows).round(3)
    single_df = pd.DataFrame([{"因子": f, "持有天數": H, "IC": round(v[0], 3), "IC t值": round(v[1], 2)}
                              for (f, H), v in single.items()])
    OUT.mkdir(parents=True, exist_ok=True)
    period = f"{dates[eval_idx.start]} ~ {dates[-1]}"
    md = [f"# 五因子回測\n\n資料期間（評估起點）：{period}；標的 {close.shape[1]} 檔\n",
          "## 單一因子 IC\n", single_df.to_markdown(index=False), "\n## 組合比較\n", table.to_markdown(index=False)]
    (OUT / "factor_backtest.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    run()
