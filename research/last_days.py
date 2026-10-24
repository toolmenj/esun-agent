"""成交均價成交、收盤計價之下，24 日比賽的收尾幾天要不要換股？

    python research/last_days.py        # → research/results/last_days.md

每個 24 日區間（起點每 3 個交易日取一個）：第 1 天全現金以均價建倉，之後照正式策略每 5 天換股；
變體「最後 k 天不換股」：區間剩 ≤ k 天時不再換目標組合（帶寬與 9.5% 強制減碼照舊）。
比較 24 日報酬（以第 24 天收盤計）、衝進前 6 名機率（門檻同 research/optimize.py）。
換股的代價是手續費與證交稅（約 0.45% × 換手），好處是模型 5 日預測的超額報酬；剩不到 5 天時好處按比例縮水。
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import research.optimize as op  # noqa: E402
import research.replay as rp  # noqa: E402
from core.models import ml_rank, strategy  # noqa: E402
from core.models.self_calibrate import calibrate  # noqa: E402
from research.load import load_snapshots  # noqa: E402

OUT = ROOT / "research" / "results"
W = 24
KS = (0, 1, 2, 3, 4)


def main():
    cfg = strategy.load_config()
    H = cfg.get("horizon", ml_rank.HORIZON)
    snaps = load_snapshots()
    rp.load_snapshots = lambda **kw: snaps                     # 每個區間都要 run()，避免重複讀檔
    data = ml_rank.build_dataset(snaps, horizon=H, universe_n=cfg.get("universe_n"))
    uni = data[data["in_universe"]]
    lg, _ = ml_rank.walk_forward(data, "lgbm", horizon=H)
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=H)
    preds = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index]}
    combined, _ = calibrate(preds, uni["fwd"], failsafe=cfg["failsafe"], vol_key="純高波動", window=cfg["window"], horizon=H)
    scores = {d: g.droplevel("date") for d, g in combined.groupby(level="date")}
    th = op.thresholds()
    dates = [s.date for s in snaps]
    starts = [d for i, d in enumerate(dates) if d >= "2025-05-14" and d in scores and i + W < len(dates)][::3]
    print(f"{len(starts)} 個區間", flush=True)

    rows = []
    for s0 in starts:
        i0 = dates.index(s0)
        end = dates[i0 + W]
        for k in KS:
            freeze_from = dates[i0 + W - k] if k else None
            state = {"last": None}

            def hook(d, pending, rank, state=state, freeze_from=freeze_from):
                if freeze_from and d >= freeze_from and state["last"] is not None:
                    return state["last"]
                state["last"] = pending
                return pending

            daily, _, _ = rp.run(start=s0, end=end, buffer=13, every=5, band=0.03, scores=scores, adjust_targets=hook)
            nav = daily.set_index("date")["nav_index"]
            r = float(nav.iloc[-1] / nav.iloc[0] - 1)
            rows.append({"start": s0, "k": k, "r24": r, "top6": r > float(th.get(s0, np.nan)), "turnover": float(daily["turnover_pct"].sum())})
    df = pd.DataFrame(rows)
    base = df[df.k == 0].set_index("start")["r24"]
    out = []
    for k in KS:
        sub = df[df.k == k].set_index("start")
        diff = sub["r24"] - base
        out.append({"最後 k 天不換股": k, "區間數": len(sub), "24日報酬平均%": round(sub["r24"].mean() * 100, 2),
                    "中位數%": round(sub["r24"].median() * 100, 2), "衝前6機率%": round(sub["top6"].mean() * 100, 1),
                    "較 k=0 平均差%": round(diff.mean() * 100, 3), "較 k=0 勝率%": round((diff > 0).mean() * 100, 1),
                    "24日總換手%": round(sub["turnover"].mean() * 100, 0)})
    md = [f"# 收尾幾天不換股（均價成交、收盤計價；資料到 {snaps[-1].date}）\n",
          f"{len(starts)} 個 24 日區間（起點每 3 個交易日取一個）。k=0 為現況。\n", pd.DataFrame(out).to_markdown(index=False)]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "last_days.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md), flush=True)


if __name__ == "__main__":
    main()
