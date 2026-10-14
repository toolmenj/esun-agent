"""策略比較網站：多個設定的淨值、任意 24 日報酬、正報酬機率、衝進前 6 名機率、逐日選股。

    python research/make_compare_page.py      # → research/results/compare/compare.html

設定清單見 CONFIGS；預測使用 research/optimize.py 的快取（data/research/opt_cache/）。
"""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import research.optimize as op  # noqa: E402
import research.replay as rp  # noqa: E402
from core.models.ml_rank import snapshot_panels  # noqa: E402
from core.models.self_calibrate import calibrate  # noqa: E402

OUT = ROOT / "research" / "results" / "compare"
CONFIGS = [  # 鍵, 顯示名稱, 選股範圍, 方法組合, 失效保護
    ("orig", "原設定（50 名、四法、等權保護）", 50, "四法", "equal"),
    ("opt", "最佳化（50 名、三法、純高波動保護）", 50, "三法無反轉", "pure_vol"),
    ("alt80", "備選（80 名、三法、等權保護）", 80, "三法無反轉", "equal"),
]
SPLIT = "2025-12-31"
W = 24


def run_config(N, methods, failsafe):
    P = op.predictions(N, 5)
    preds = {m: P[m] for m in op.METHOD_SETS[methods]}
    cal, logs = calibrate(preds, P["fwd"], failsafe=failsafe, vol_key="純高波動" if "純高波動" in preds else "LightGBM",
                          window=20, horizon=5)
    sc = {d: g.droplevel("date") for d, g in cal.groupby(level="date")}
    daily, picks, trades = rp.run(start=max(op.START, min(sc)), buffer=13, every=5, band=0.03, scores=sc)
    weights = {lg.date: [lg.mode, {k: round(v, 2) for k, v in lg.weights.items() if v > 0}] for lg in logs}
    return daily, picks, trades, weights


def stats(r24: pd.Series, th: pd.Series) -> dict:
    out = {}
    for per, mask in (("all", r24.index == r24.index), ("val", r24.index > SPLIT)):
        x, t = r24[mask], th.reindex(r24[mask].index)
        out[per] = {"pos": round(float((x > 0).mean() * 100), 1), "top6": round(float((x > t).mean() * 100), 1),
                    "med": round(float(x.median() * 100), 1), "p10": round(float(x.quantile(0.1) * 100), 1),
                    "min": round(float(x.min() * 100), 1)}
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    names = {t["ticker"]: t["name"] for t in yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))["tickers"]}
    close = snapshot_panels(op.snaps())["close"]
    cdates = list(close.index)
    th = op.thresholds()
    fwd24 = {}

    def f24(d, t):
        if (d, t) not in fwd24:
            i = cdates.index(d)
            v = close[t].iloc[i + W] / close[t].iloc[i] - 1 if i + W < len(cdates) else np.nan
            fwd24[(d, t)] = None if pd.isna(v) else round(float(v), 4)
        return fwd24[(d, t)]

    data = {"configs": [], "split": SPLIT}
    common = None
    for key, label, N, methods, failsafe in CONFIGS:
        daily, picks, trades, weights = run_config(N, methods, failsafe)
        nav = daily.set_index("date")["nav_index"]
        common = daily if common is None else common
        r24 = (nav.shift(-W) / nav - 1).dropna()
        data["configs"].append({
            "key": key, "label": label,
            "nav": [round(float(v), 4) for v in nav],
            "r24": {d: round(float(v), 4) for d, v in r24.items()},
            "stats": stats(r24, th),
            "total": round(float((nav.iloc[-1] - 1) * 100), 1),
            "mdd": round(float((nav / nav.cummax() - 1).min() * 100), 1),
            "picks": {d: [[r.ticker, names.get(r.ticker, ""), r.role, r.rank_pct, f24(d, r.ticker)] for r in g.itertuples()]
                      for d, g in picks.groupby("date")},
            "trades": {d: [[r.ticker, names.get(r.ticker, ""), r.side, int(r.shares), int(r.amount)] for r in g.itertuples()]
                       for d, g in trades.groupby("date")},
            "weights": weights,
        })
        print(f"{label} 完成", flush=True)
    bench = common.set_index("date")["bench_index"]
    br24 = (bench.shift(-W) / bench - 1).dropna()
    data["dates"] = list(common["date"])
    data["bench"] = {"label": "基準（150 檔等權）", "nav": [round(float(v), 4) for v in bench],
                     "r24": {d: round(float(v), 4) for d, v in br24.items()}, "stats": stats(br24, th),
                     "total": round(float((bench.iloc[-1] - 1) * 100), 1),
                     "mdd": round(float((bench / bench.cummax() - 1).min() * 100), 1)}
    data["th"] = {d: round(float(v), 4) for d, v in th.items() if d in set(data["dates"])}
    tpl = (ROOT / "research" / "compare_template.html").read_text(encoding="utf-8")
    (OUT / "compare.html").write_text(tpl.replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":"))),
                                      encoding="utf-8")
    print(f"寫入 {OUT / 'compare.html'}")


if __name__ == "__main__":
    main()
