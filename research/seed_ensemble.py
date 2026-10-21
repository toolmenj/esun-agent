"""補強候選：LightGBM 多種子平均（降低單一模型的隨機性）對預測力與淨值的影響。

    python research/seed_ensemble.py            # → research/results/seed_ensemble.md

設定與正式策略相同（config/models.yaml），只把 LightGBM 換成 3 個種子的平均預測，其餘（Ridge、純高波動、自主校正）不變。
每日執行時間約乘 3（目前 6 秒），仍可接受。只報告，不改設定——參數 10/25 凍結，由隊長決定。
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import research.replay as rp  # noqa: E402
from core.models import ml_rank, strategy  # noqa: E402
from core.models.self_calibrate import calibrate, daily_ic  # noqa: E402
from research.load import load_snapshots  # noqa: E402

OUT = ROOT / "research" / "results"
SEEDS = (11105, 1, 2)
PERIODS = (("挑選期 2025/5–12", "2025-05-14", "2025-12-31"), ("驗證期 2026", "2026-01-01", "2099-01-01"))


def main():
    cfg = strategy.load_config()
    H = cfg.get("horizon", ml_rank.HORIZON)
    snaps = load_snapshots()
    data = ml_rank.build_dataset(snaps, horizon=H, universe_n=cfg.get("universe_n"))
    uni = data[data["in_universe"]]
    lg = {}
    for seed in SEEDS:
        ml_rank.LGB_PARAMS["random_state"] = seed
        lg[seed], _ = ml_rank.walk_forward(data, "lgbm", horizon=H)
        print(f"seed {seed} 完成", flush=True)
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=H)
    fwd = uni["fwd"]
    variants = {"單一種子（現行）": lg[SEEDS[0]],
                "3 種子平均": pd.concat([lg[s].groupby(level="date").rank(pct=True) for s in SEEDS], axis=1).mean(axis=1)}
    rows = []
    for name, lgbm in variants.items():
        preds = {"LightGBM": lgbm, "Ridge": rd.loc[lgbm.index], "純高波動": uni["rv_20_raw"].loc[lgbm.index]}
        combined, _ = calibrate(preds, fwd, failsafe=cfg["failsafe"], vol_key="純高波動", window=cfg["window"], horizon=H)
        sc = {d: g.droplevel("date") for d, g in combined.groupby(level="date")}
        ic = daily_ic(lgbm, fwd)
        for pname, a, b in PERIODS:
            daily, _, _ = rp.run(start=a, end=b, buffer=13, every=5, band=0.03, scores=sc)
            nav = daily.set_index("date")["nav_index"]
            r24 = (nav.shift(-24) / nav - 1).dropna()
            sub = ic[(ic.index >= a) & (ic.index <= b)]
            rows.append({"設定": name, "期間": pname, "LightGBM IC": round(sub.mean(), 4), "IC t值": round(sub.mean() / sub.std() * np.sqrt(len(sub)), 2),
                         "總報酬%": round((nav.iloc[-1] / nav.iloc[0] - 1) * 100, 1),
                         "最大回撤%": round((nav / nav.cummax() - 1).min() * 100, 1),
                         "24日報酬中位數%": round(r24.median() * 100, 1), "24日正報酬%": round((r24 > 0).mean() * 100, 1)})
    md = ["# LightGBM 多種子平均（補強候選）\n", f"資料 {snaps[0].date} ~ {snaps[-1].date}；其餘設定同正式策略。\n",
          pd.DataFrame(rows).to_markdown(index=False)]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "seed_ensemble.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
