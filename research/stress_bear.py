"""空頭壓力測試：正式策略在 2022 年台股空頭的表現。

    python research/fetch_history.py --start 2021-06-01 --end 2022-12-30 --revenue-from 2020-06 --out data/research_2022
    python research/stress_bear.py            # → results/stress_bear.md

設定與正式環境相同（config/models.yaml quant.strategy）：波動前 50 名、預測 5 日、LightGBM＋Ridge＋純高波動、
自主校正 20 日、失準退回純高波動、每 5 日換股、續抱前 35 名。滾動訓練從 2021/6 起，約 2022/1 開始有預測。
限制：標的用 2026 年的 150 檔清單（存活者偏差、部分個股當時未上市），結果偏樂觀。
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import research.replay as rp  # noqa: E402
from core.models import ml_rank, strategy  # noqa: E402
from core.models.self_calibrate import calibrate  # noqa: E402
from research.load import load_snapshots  # noqa: E402

DATA = ROOT / "data" / "research_2022"
OUT = ROOT / "research" / "results"
W = 24


def main():
    cfg = strategy.load_config()
    snaps = load_snapshots(DATA)
    data = ml_rank.build_dataset(snaps, horizon=cfg["horizon"], universe_n=cfg["universe_n"])
    uni = data[data["in_universe"]]
    lg, _ = ml_rank.walk_forward(data, "lgbm", horizon=cfg["horizon"])
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=cfg["horizon"])
    every = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index], "短期反轉": -uni["ret_5"].loc[lg.index]}
    preds = {m: every[m] for m in cfg["methods"]}
    cal, logs = calibrate(preds, uni["fwd"], failsafe=cfg["failsafe"], vol_key="純高波動", window=cfg["window"], horizon=cfg["horizon"])
    scores = {d: g.droplevel("date") for d, g in cal.groupby(level="date")}
    pf = cfg["portfolio"]
    rp.CORE_N, rp.CORE_W, rp.SAT_N, rp.SAT_W = pf["core_n"], pf["core_w"], pf["sat_n"], pf["sat_w"]
    daily, _, _ = rp.run(start=min(scores), buffer=pf["keep_buffer"], every=pf["rebalance_every"], band=pf["band"],
                         scores=scores, data_dir=DATA)
    nav, bench = daily.set_index("date")["nav_index"], daily.set_index("date")["bench_index"]
    r24, b24 = (nav.shift(-W) / nav - 1).dropna(), (bench.shift(-W) / bench - 1).dropna()
    modes = pd.Series([lg_.mode for lg_ in logs]).value_counts(normalize=True).mul(100).round(1)

    def row(name, n, r):
        return {"": name, "總報酬%": round((n.iloc[-1] - 1) * 100, 1), "最大回撤%": round((n / n.cummax() - 1).min() * 100, 1),
                "24日正報酬機率%": round((r > 0).mean() * 100, 1), "24日中位數%": round(r.median() * 100, 1),
                "最差10%%": round(r.quantile(0.1) * 100, 1), "最差%": round(r.min() * 100, 1)}

    table = pd.DataFrame([row("正式策略", nav, r24), row("150 檔等權", bench, b24)])
    monthly = pd.DataFrame({"策略%": nav.groupby(nav.index.str[:7]).last().pct_change().mul(100).round(1),
                            "等權%": bench.groupby(bench.index.str[:7]).last().pct_change().mul(100).round(1)})
    md = [f"# 空頭壓力測試（{daily['date'].iloc[0]} ~ {daily['date'].iloc[-1]}，{len(daily)} 個交易日）\n",
          "設定同正式環境；限制：用 2026 年的 150 檔清單（存活者偏差），結果偏樂觀。\n",
          table.to_markdown(index=False), "\n## 自主校正模式占比（%）\n", modes.to_frame("占比").to_markdown(),
          "\n## 每月報酬\n", monthly.dropna().to_markdown()]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "stress_bear.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
