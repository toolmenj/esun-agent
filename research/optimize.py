"""一個月（24 個交易日）最佳化：最大化「24 日報酬衝進前 6 名」的機率。

    python research/optimize.py stage1      # 選股範圍 × 預測期間（需重訓，最久）
    python research/optimize.py stage2      # 自主校正規則
    python research/optimize.py stage3      # 換股、集中度、現金
    python research/optimize.py report      # 彙整 → results/optimize.md

目標函數（隊長決定）：
    前 6 名門檻 = 該 24 日區間內「隨機挑 22 檔等權買進持有」3000 支模擬隊伍的第 96 百分位（150 隊取前 6＝前 4%）
    得分 = 策略 24 日報酬 > 門檻 的區間比例
防過度擬合：
    選參數只看「挑選期」（起點 2025-05-14 ~ 2025-12-31 的 24 日區間），
    「驗證期」（起點 2026-01-01 之後）只報告、不參與挑選。
分階段貪婪搜尋，每階段保留前幾名進下一階段；預測結果快取在 data/research/opt_cache/。
"""

import itertools
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import research.replay as rp  # noqa: E402
from core.models import ml_rank  # noqa: E402
from core.models.self_calibrate import calibrate  # noqa: E402
from research.load import load_snapshots  # noqa: E402

CACHE = ROOT / "data" / "research" / "opt_cache"
OUT = ROOT / "research" / "results"
WINDOW = 24
SELECT_END = "2025-12-31"
START = "2025-05-14"
TEAMS, TOP = 3000, 0.96

_snaps = None


def snaps():
    global _snaps
    if _snaps is None:
        _snaps = load_snapshots()
    return _snaps


# ---------------------------------------------------------------- 門檻：隨機隊伍的第 96 百分位
def thresholds() -> pd.Series:
    path = CACHE / "thresholds.pkl"
    if path.exists():
        return pickle.loads(path.read_bytes())
    close = ml_rank.snapshot_panels(snaps())["close"]
    dates = list(close.index)
    rng = np.random.default_rng(11105)
    out = {}
    for i, d in enumerate(dates):
        if d < START or i + WINDOW >= len(dates):
            continue
        r = (close.iloc[i + WINDOW] / close.iloc[i] - 1).dropna().to_numpy()
        picks = np.argsort(rng.random((TEAMS, len(r))), axis=1)[:, :22]
        out[d] = float(np.quantile(r[picks].mean(axis=1), TOP))
    s = pd.Series(out)
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pickle.dumps(s))
    return s


# ---------------------------------------------------------------- 預測（依選股範圍 N、預測期間 H 快取）
def predictions(N: int, H: int):
    path = CACHE / f"preds_N{N}_H{H}.pkl"
    if path.exists():
        return pickle.loads(path.read_bytes())
    ml_rank.UNIVERSE_N, ml_rank.HORIZON = N, H
    data = ml_rank.build_dataset(snaps(), horizon=H)
    uni = data[data["in_universe"]]
    lg, _ = ml_rank.walk_forward(data, "lgbm", horizon=H)
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=H)
    res = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index],
           "短期反轉": -uni["ret_5"].loc[lg.index], "fwd": uni["fwd"], "H": H}
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pickle.dumps(res))
    return res


METHOD_SETS = {"四法": ("LightGBM", "Ridge", "純高波動", "短期反轉"), "三法無反轉": ("LightGBM", "Ridge", "純高波動"),
               "只用機器學習": ("LightGBM", "Ridge"), "機器學習＋反轉": ("LightGBM", "Ridge", "短期反轉")}


def calibrated(P, window=20, methods="四法", failsafe="equal"):
    preds = {m: P[m] for m in METHOD_SETS[methods]}
    vol_key = "純高波動" if "純高波動" in preds else next(iter(preds))
    cal, logs = calibrate(preds, P["fwd"], failsafe=failsafe if failsafe != "cash" else "equal",
                          vol_key=vol_key, window=window, horizon=P["H"], metric="ic")
    modes = {lg.date: lg.mode for lg in logs}
    return {d: g.droplevel("date") for d, g in cal.groupby(level="date")}, modes


# ---------------------------------------------------------------- 組合與評分
PORTFOLIOS = {  # 名稱 → (核心檔數, 核心權重, 衛星檔數, 衛星權重)
    "現行 10×8.8%+12×0.9%": (10, 0.088, 12, 0.009),
    "集中 8×9.5%+14×1.5%": (8, 0.095, 14, 0.015),
    "極集中 5×9.5%+15×3.3%": (5, 0.095, 15, 0.033),
    "均等 22×4.5%": (0, 0.0, 22, 0.045),
}


def evaluate(scores, modes=None, every=5, buffer=13, band=0.03, portfolio="現行 10×8.8%+12×0.9%", cash_on_failsafe=0.0):
    cn, cw, sn, sw = PORTFOLIOS[portfolio]
    rp.CORE_N, rp.CORE_W, rp.SAT_N, rp.SAT_W = cn, cw, sn, sw
    scale = None
    if cash_on_failsafe and modes:
        scale = {d: (1 - cash_on_failsafe) if m == "failsafe" else 1.0 for d, m in modes.items()}
    try:
        daily, _, _ = rp.run(start=max(START, min(scores)), buffer=buffer, every=every, band=band,
                             scores=scores, invest_scale=scale)
    finally:
        rp.CORE_N, rp.CORE_W, rp.SAT_N, rp.SAT_W = 10, 0.088, 12, 0.009
    nav = daily.set_index("date")["nav_index"]
    r24 = (nav.shift(-WINDOW) / nav - 1).dropna()
    th = thresholds().reindex(r24.index)
    ok = th.notna()
    r24, th = r24[ok], th[ok]
    sel, val = r24.index <= SELECT_END, r24.index > SELECT_END
    hit = r24 > th
    return {"挑選期_衝進前6機率%": round(hit[sel].mean() * 100, 1), "驗證期_衝進前6機率%": round(hit[val].mean() * 100, 1),
            "全期_衝進前6機率%": round(hit.mean() * 100, 1),
            "挑選期_24日中位數%": round(r24[sel].median() * 100, 2), "驗證期_24日中位數%": round(r24[val].median() * 100, 2),
            "全期總報酬%": round((nav.iloc[-1] / nav.iloc[0] - 1) * 100, 1),
            "最大回撤%": round((nav / nav.cummax() - 1).min() * 100, 1)}


def save(stage, rows):
    OUT.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows).sort_values("挑選期_衝進前6機率%", ascending=False)
    df.to_csv(OUT / f"optimize_{stage}.csv", index=False, encoding="utf-8-sig")
    print(df.head(15).to_string(index=False), flush=True)
    return df


def stage1():
    thresholds()
    rows = []
    for N, H in itertools.product((30, 50, 80, 150), (5, 10, 20)):
        P = predictions(N, H)
        sc, modes = calibrated(P)
        rows.append({"選股範圍": N, "預測天數": H, **evaluate(sc, modes)})
        print(f"stage1 N={N} H={H} 完成：{rows[-1]}", flush=True)
    return save("stage1", rows)


def stage2(top=3):
    s1 = pd.read_csv(OUT / "optimize_stage1.csv").head(top)
    rows = []
    for _, a in s1.iterrows():
        P = predictions(int(a["選股範圍"]), int(a["預測天數"]))
        for window, methods, failsafe in itertools.product((10, 20, 40), METHOD_SETS, ("equal", "pure_vol")):
            if failsafe == "pure_vol" and "純高波動" not in METHOD_SETS[methods]:
                continue
            sc, modes = calibrated(P, window, methods, failsafe)
            rows.append({"選股範圍": int(a["選股範圍"]), "預測天數": int(a["預測天數"]), "校正視窗": window,
                         "方法組合": methods, "失效保護": failsafe, **evaluate(sc, modes)})
        print(f"stage2 N={a['選股範圍']} H={a['預測天數']} 完成", flush=True)
    return save("stage2", rows)


def stage3(top=3):
    s2 = pd.read_csv(OUT / "optimize_stage2.csv").head(top)
    rows = []
    for _, b in s2.iterrows():
        P = predictions(int(b["選股範圍"]), int(b["預測天數"]))
        sc, modes = calibrated(P, int(b["校正視窗"]), b["方法組合"], b["失效保護"])
        for every, buffer, portfolio, cash in itertools.product((5, 10), (0, 13, 28), PORTFOLIOS, (0.0, 0.2)):
            rows.append({"選股範圍": int(b["選股範圍"]), "預測天數": int(b["預測天數"]), "校正視窗": int(b["校正視窗"]),
                         "方法組合": b["方法組合"], "失效保護": b["失效保護"], "換股間隔": every, "續抱緩衝": buffer,
                         "組合": portfolio, "失準時現金": cash, **evaluate(sc, modes, every, buffer, 0.03, portfolio, cash)})
        print(f"stage3 候選 {b['選股範圍']}/{b['預測天數']}/{b['校正視窗']}/{b['方法組合']} 完成", flush=True)
    return save("stage3", rows)


if __name__ == "__main__":
    {"stage1": stage1, "stage2": stage2, "stage3": stage3}[sys.argv[1]]()
