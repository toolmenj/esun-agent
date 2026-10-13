"""機器學習排序的滾動回測：LightGBM vs Ridge vs 純高波動，並接回放算淨值。

    python research/ml_backtest.py            # 結果寫到 research/results/ml_backtest.md

所有預測都是滾動產生：每 5 天只用標籤已實現的資料重新訓練（見 core/models/ml_rank.py）。
回放規則同 research/replay.py，搭配每週換股、緩衝、帶寬 3%（降低換手）。
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.models import ml_rank  # noqa: E402
from core.models.self_calibrate import calibrate  # noqa: E402
from research.load import load_snapshots  # noqa: E402
from research.replay import run, summarize  # noqa: E402

OUT = ROOT / "research" / "results"
PERIODS = [("2025 下半", "2025-05-01", "2025-12-31"), ("2026", "2026-01-01", "2026-12-31")]


def contiguous(snaps, max_gap_days=20):   # 農曆春節連假可達 12 天，不可誤判為斷層
    """資料中間若有斷層（還沒抓完），只取最後一段連續資料。"""
    ds = pd.to_datetime([s.date for s in snaps])
    cut = 0
    for i in range(1, len(ds)):
        if (ds[i] - ds[i - 1]).days > max_gap_days:
            cut = i
    return snaps[cut:], (snaps[0].date if cut == 0 else snaps[cut].date)


def evaluate(pred: pd.Series, data: pd.DataFrame, name: str) -> list[dict]:
    df = data.loc[pred.index].assign(pred=pred)
    rows = []
    for pname, a, b in PERIODS:
        g = df[(df.index.get_level_values("date") >= a) & (df.index.get_level_values("date") <= b)].dropna(subset=["fwd"])
        if g.empty:
            continue
        ics, top, uni = [], [], []
        for _, x in g.groupby(level="date"):
            ics.append(x["pred"].rank().corr(x["fwd"].rank()))
            top.append(x.nlargest(22, "pred")["fwd"].mean())
            uni.append(x["fwd"].mean())
        ics, top, uni = map(np.array, (ics, top, uni))
        rows.append({"方法": name, "期間": pname, "樣本日數": len(ics), "IC": round(ics.mean(), 3),
                     "IC t值": round(ics.mean() / (ics.std(ddof=1) / np.sqrt(len(ics))), 2),
                     "選22檔5日報酬%": round(top.mean() * 100, 2), "50檔平均5日報酬%": round(uni.mean() * 100, 2),
                     "贏過50檔比例%": round((top > uni).mean() * 100, 1)})
    return rows


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    snaps, start = contiguous(load_snapshots())
    print(f"使用資料：{start} 起，{len(snaps)} 個交易日")
    data = ml_rank.build_dataset(snaps)

    preds = {}
    preds["LightGBM"], imp = ml_rank.walk_forward(data, "lgbm")
    preds["Ridge（線性）"], _ = ml_rank.walk_forward(data, "ridge")
    uni = data[data["in_universe"]]
    preds["純高波動"] = uni["rv_20_raw"].loc[preds["LightGBM"].index]
    base = {"LightGBM": preds["LightGBM"], "Ridge（線性）": preds["Ridge（線性）"], "純高波動": preds["純高波動"]}
    fwd = uni["fwd"]
    mode_rows = []
    for label, fs in (("自主校正（失準→純高波動）", "pure_vol"), ("自主校正（失準→等權）", "equal")):
        preds[label], logs = calibrate(base, fwd, failsafe=fs, vol_key="純高波動")
        modes = pd.Series([lg.mode for lg in logs]).value_counts(normalize=True).round(3) * 100
        mode_rows.append({"方法": label, **modes.to_dict()})
        if fs == "pure_vol":
            pd.DataFrame([{"date": lg.date, "mode": lg.mode, **{f"w_{k}": v for k, v in lg.weights.items()},
                           **{f"ic_{k}": v for k, v in lg.ic.items()}} for lg in logs]).to_csv(
                OUT / "calibration_log.csv", index=False, encoding="utf-8-sig")

    ic_rows = sum((evaluate(p, data, n) for n, p in preds.items()), [])
    ic_table = pd.DataFrame(ic_rows)

    nav_rows = []
    first_pred = preds["LightGBM"].index.get_level_values("date").min()
    for n, p in preds.items():
        scores = {d: g.droplevel("date") for d, g in p.groupby(level="date")}
        for pname, a, b in PERIODS:
            s0 = max(a, first_pred)
            if s0 > b or b < start:
                continue                                 # 這段期間沒有資料或還沒有預測
            daily, _, _ = run(start=s0, end=b, data_from=start, buffer=13, every=5, band=0.03, scores=scores)
            if len(daily) < 30:
                continue
            sm = summarize(daily)
            nav_rows.append({"方法": n, "期間": pname, "交易日": len(daily), "總報酬%": sm["總報酬%"],
                             "基準(150檔等權)%": sm["基準總報酬%"], "年化波動%": sm["年化波動%"],
                             "最大回撤%": sm["最大回撤%"], "24日σ%": sm["24日報酬_標準差%"],
                             "24日勝基準%": sm["24日勝過基準比例%"]})
    nav_table = pd.DataFrame(nav_rows)
    top_imp = imp.mean().sort_values(ascending=False).round(1)

    md = [f"# 機器學習排序回測\n\n資料 {start} 起；滾動訓練（每 5 天重訓，只用已實現標籤）；波動前 {ml_rank.UNIVERSE_N} 名內選 22 檔；"
          f"標籤＝隔天均價買進、持有 {ml_rank.HORIZON} 日\n",
          "## 預測力（波動前 50 名內）\n", ic_table.to_markdown(index=False),
          "\n## 回放淨值（每週換股、緩衝、帶寬 3%，扣費稅）\n", nav_table.to_markdown(index=False),
          "\n## 自主校正模式占比（%）\n", pd.DataFrame(mode_rows).to_markdown(index=False),
          "\n## LightGBM 特徵重要度（各次重訓平均）\n", top_imp.to_frame("重要度").to_markdown()]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "ml_backtest.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
