"""執行機歷史深度對回測結果的影響：執行機只回補 2026-01-02 起（deploy/README.md），回測卻用 2024-10 起的資料。

    python research/history_depth.py                      # → research/results/history_depth.md
    python research/history_depth.py --from 2026-01-02 --eval-start 2026-08-03

同一段評估期間（預設 2026-08-03 ~ 資料最後一天），比較：
  full   用全部歷史滾動訓練（研究回測的做法）
  short  只用 --from 起的歷史（執行機的狀況），其餘設定完全相同（正式策略 config/models.yaml）
輸出每日選股重疊率、淨值、24 日報酬，判斷執行機要不要回補更長的歷史。
"""

import argparse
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

OUT = ROOT / "research" / "results"


def scores_for(snaps, cfg):
    H = cfg.get("horizon", ml_rank.HORIZON)
    data = ml_rank.build_dataset(snaps, horizon=H, universe_n=cfg.get("universe_n"))
    uni = data[data["in_universe"]]
    lg, _ = ml_rank.walk_forward(data, "lgbm", horizon=H)
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=H)
    every = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index], "短期反轉": -uni["ret_5"].loc[lg.index]}
    preds = {m: every[m] for m in cfg["methods"]}
    combined, logs = calibrate(preds, uni["fwd"], failsafe=cfg["failsafe"], vol_key="純高波動",
                               window=cfg["window"], horizon=H, metric="ic")
    sc = {d: g.droplevel("date") for d, g in combined.groupby(level="date")}
    modes = {lg.date: lg.mode for lg in logs}
    return sc, modes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="short_from", default="2026-01-02")
    ap.add_argument("--eval-start", default="2026-08-03")
    args = ap.parse_args()
    cfg = strategy.load_config()
    snaps = load_snapshots()
    rows, picks = {}, {}
    for label, data_from in (("full", None), ("short", args.short_from)):
        sub = [s for s in snaps if not data_from or s.date >= data_from]
        sc, modes = scores_for(sub, cfg)
        daily, pk, _ = rp.run(start=args.eval_start, data_from=data_from, buffer=13, every=5, band=0.03, scores=sc)
        nav = daily.set_index("date")["nav_index"]
        r24 = (nav.shift(-24) / nav - 1).dropna()
        rows[label] = {"歷史起點": sub[0].date, "訓練日數(評估起點時)": sum(1 for s in sub if s.date < args.eval_start),
                       "總報酬%": round((nav.iloc[-1] - 1) * 100, 1), "最大回撤%": round((nav / nav.cummax() - 1).min() * 100, 1),
                       "24日報酬中位數%": round(r24.median() * 100, 1) if len(r24) else None,
                       "失效保護日占比%": round(100 * np.mean([modes.get(d) == "failsafe" for d in nav.index]), 1)}
        picks[label] = {d: set(g["ticker"]) for d, g in pk.groupby("date")}
    common = sorted(set(picks["full"]) & set(picks["short"]))
    overlap = [len(picks["full"][d] & picks["short"][d]) / max(1, len(picks["full"][d])) for d in common]
    bench = daily.set_index("date")["bench_index"]
    md = [f"# 執行機歷史深度（{args.short_from} 起）對結果的影響\n",
          f"評估期間 {args.eval_start} ~ {snaps[-1].date}，正式策略設定；150 檔等權同期 {round((bench.iloc[-1] / bench.iloc[0] - 1) * 100, 1)}%\n",
          pd.DataFrame(rows).T.to_markdown(),
          f"\n每日選股重疊率（22 檔）：平均 {np.mean(overlap) * 100:.0f}%、最低 {np.min(overlap) * 100:.0f}%（{len(common)} 日）\n"]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "history_depth.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
