"""逐日選股回放：每天選了哪些股、買賣什麼、淨值怎麼走。

    python research/replay.py                 # 結果寫到 research/results/replay/
    python research/replay.py --start 2025-01-02

規則（盡量貼近比賽，組合規則為簡化版，Part B 的正式版完成後替換）：
- 10 億現金起始；t 日收盤後依五因子排序選股，t+1 日以成交均價成交（比賽以當日均價成交）
- 核心：排名前 10 檔，各 8.8%；衛星：第 11–22 名，各 0.9%；合計 22 檔，現金約 1%
- 無交易帶：權重偏離目標 < 1.5% 不動（rules/risk_limits.yaml no_trade_band）；
  進出名單一律交易；單檔權重 > 9.5% 強制減回目標（tier1）
- 整張交易（1000 股倍數）；手續費 0.1425%（買賣皆收）、證交稅 0.3%（賣出）
- 不跑 LLM 否決：LLM 可能記得歷史事件的後續，回測會偷看答案
- 比較基準：150 檔等權（每日再平衡）。研究資料沒有存加權指數
"""

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.contracts import FeatureFrame  # noqa: E402
from core.features.build import FACTORS, compute, load_params, panels  # noqa: E402
from core.models.m2_rank import composite, zscores  # noqa: E402
from research.backtest_factors import vwap_panel  # noqa: E402
from research.load import load_revenue, load_snapshots  # noqa: E402

OUT = ROOT / "research" / "results" / "replay"
NAV0 = 1_000_000_000
CORE_N, CORE_W = 10, 0.088
SAT_N, SAT_W = 12, 0.009
BAND = 0.015
TRIM_AT = 0.095
FEE, TAX = 0.001425, 0.003
LOT = 1000


def targets(rank: pd.Series, held=(), buffer: int = 0) -> dict[str, tuple[str, float]]:
    """buffer > 0：已持有的標的只要還在前 22 + buffer 名就續抱，空出來的名額才由新股遞補。"""
    order = list(rank.sort_values(ascending=False).index)
    n = CORE_N + SAT_N
    keep = [t for t in order[:n + buffer] if t in held] if buffer else []
    chosen = keep + [t for t in order if t not in keep][:max(0, n - len(keep))]
    chosen = sorted(chosen[:n], key=order.index)
    out = {t: ("核心", CORE_W) for t in chosen[:CORE_N]}
    out.update({t: ("衛星", SAT_W) for t in chosen[CORE_N:]})
    return out


def run(start=None, end=None, data_from=None, buffer=0, every=1, band=BAND, band_on_rebalance_only=False, params=None, scores=None, invest_scale=None, data_dir=None, adjust_targets=None):
    """scores：{date: Series(ticker → 分數)}，給了就用它選股（例如機器學習預測），不用五因子綜合分數。
    data_dir：研究資料夾（預設 data/research；空頭壓力測試用 data/research_2022）。
    adjust_targets：換股日選好目標後的鉤子 f(date, pending, rank) → pending，例如集團上限（research/decisions_1024.py）。"""
    kw = {"data": data_dir} if data_dir else {}
    snaps = [s for s in load_snapshots(**kw) if not data_from or s.date >= data_from]   # 資料須連續，不可跨斷層
    revenue = load_revenue(**kw)
    p = panels(snaps)
    close, vwap = p["close"], vwap_panel(snaps)
    params = params or load_params()
    names = {t["ticker"]: t["name"] for t in yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))["tickers"]}

    dates = list(close.index)
    first = params["min_history_days"]
    if start:
        first = max(first, next(i for i, d in enumerate(dates) if d >= start))
    last = len(dates) - 1 if not end else max(i for i, d in enumerate(dates) if d <= end)

    cash, shares = float(NAV0), {}
    daily, picks, trades = [], [], []
    bench = 1.0
    pending = None                                    # t 日決定、t+1 日執行的目標

    for i in range(first, last + 1):
        d = dates[i]
        px_close, px_vwap = close.loc[d], vwap.loc[d]

        # ---- 1. 執行前一日的決定（以今日均價成交）
        traded = 0.0
        if pending is not None:
            rebalance_day = (i - 1 - first) % every == 0
            nav_ref = cash + sum(n * px_close.get(t, np.nan) for t, n in shares.items() if not math.isnan(px_close.get(t, np.nan)))
            orders = []
            for t in sorted(set(shares) | set(pending)):
                price = px_vwap.get(t)
                if price is None or not np.isfinite(price):
                    continue                          # 今日無成交，延到下次
                cur_w = shares.get(t, 0) * price / nav_ref
                tgt_w = pending.get(t, (None, 0.0))[1]
                drift = abs(cur_w - tgt_w) > band and (rebalance_day or not band_on_rebalance_only)
                need = (t in pending) != (t in shares) or drift or cur_w > TRIM_AT
                if not need:
                    continue
                target_shares = math.floor(tgt_w * nav_ref / price / LOT) * LOT   # 整張，無條件捨去
                delta = target_shares - shares.get(t, 0)
                if delta:
                    orders.append((t, delta, price))
            for t, delta, price in sorted(orders, key=lambda o: o[1]):     # 先賣後買
                amount = abs(delta) * price
                if delta > 0:
                    cost = amount * (1 + FEE)
                    if cost > cash:                   # 現金不足就少買幾張，現金不得為負
                        delta = int(cash / (price * (1 + FEE)) / LOT) * LOT
                        if delta <= 0:
                            continue
                        amount, cost = delta * price, delta * price * (1 + FEE)
                    cash -= cost
                else:
                    cash += amount * (1 - FEE - TAX)
                shares[t] = shares.get(t, 0) + delta
                if shares[t] == 0:
                    del shares[t]
                traded += amount
                trades.append({"date": d, "ticker": t, "name": names.get(t, ""), "side": "BUY" if delta > 0 else "SELL",
                               "shares": abs(delta), "price": round(price, 2), "amount": round(amount)})

        # ---- 2. 收盤評價
        nav = cash + sum(n * px_close[t] for t, n in shares.items() if np.isfinite(px_close.get(t, np.nan)))
        if i > first:
            r = (close.loc[d] / close.loc[dates[i - 1]] - 1).dropna()
            bench *= 1 + r.mean()
        daily.append({"date": d, "nav": round(nav), "nav_index": nav / NAV0, "bench_index": bench,
                      "cash_pct": cash / nav, "holdings": len(shares), "turnover_pct": traded / nav})

        # ---- 3. 收盤後選股，明天執行
        if i < last and scores is not None:
            sc = scores.get(d)
            if sc is not None and len(sc) >= CORE_N + SAT_N:
                rank = (sc.rank(method="average") - 1) / (len(sc) - 1)
                if (i - first) % every == 0 or pending is None:
                    pending = targets(rank, set(shares), buffer)
                    if adjust_targets is not None:
                        pending = adjust_targets(d, pending, rank)
                    k = (invest_scale or {}).get(d, 1.0)          # 例：模型全部失準時降低持股比重
                    if k != 1.0:
                        pending = {t: (role, w * k) for t, (role, w) in pending.items()}
                for t, (role, w) in pending.items():
                    picks.append({"date": d, "ticker": t, "name": names.get(t, ""), "role": role, "target_w": w,
                                  "rank_pct": round(float(rank.get(t, np.nan)), 4)})
        elif i < last:
            f = compute(p, revenue, d, params)
            ff = FeatureFrame(d, {t: r.dropna().to_dict() for t, r in f.iterrows()}, FACTORS)
            score = composite(ff, params)
            rank = (score.rank(method="average") - 1) / (len(score) - 1)
            if (i - first) % every == 0 or pending is None:
                pending = targets(rank, set(shares), buffer)
            # 非換股日：沿用上次目標（仍會因無交易帶外的偏離或超過 9.5% 而調整）
            z = zscores(ff)
            for t, (role, w) in pending.items():
                picks.append({"date": d, "ticker": t, "name": names.get(t, ""), "role": role, "target_w": w,
                              "rank_pct": round(float(rank[t]), 4),
                              **{f"z_{k}": round(float(z.loc[t, k]), 2) for k in FACTORS},
                              **{k: (None if pd.isna(f.loc[t, k]) else round(float(f.loc[t, k]), 5)) for k in FACTORS}})

    return pd.DataFrame(daily), pd.DataFrame(picks), pd.DataFrame(trades)


def summarize(daily: pd.DataFrame) -> dict:
    nav, bench = daily["nav_index"], daily["bench_index"]
    ret, bret = nav.pct_change().dropna(), bench.pct_change().dropna()
    dd = nav / nav.cummax() - 1
    w24 = (nav.shift(-24) / nav - 1).dropna()
    b24 = (bench.shift(-24) / bench - 1).dropna()
    return {
        "期間": f"{daily['date'].iloc[0]} ~ {daily['date'].iloc[-1]}（{len(daily)} 個交易日）",
        "總報酬%": round((nav.iloc[-1] - 1) * 100, 2),
        "基準總報酬%": round((bench.iloc[-1] - 1) * 100, 2),
        "年化波動%": round(ret.std() * math.sqrt(252) * 100, 2),
        "基準年化波動%": round(bret.std() * math.sqrt(252) * 100, 2),
        "最大回撤%": round(dd.min() * 100, 2),
        "平均日換手%": round(daily["turnover_pct"].mean() * 100, 2),
        "24日報酬_中位數%": round(w24.median() * 100, 2),
        "24日報酬_最佳%": round(w24.max() * 100, 2),
        "24日報酬_最差%": round(w24.min() * 100, 2),
        "24日報酬_標準差%": round(w24.std() * 100, 2),
        "基準24日報酬_標準差%": round(b24.std() * 100, 2),
        "24日勝過基準比例%": round(((w24 - b24.reindex(w24.index)) > 0).mean() * 100, 1),
    }


FACTOR_PROXY = {"price_momentum": "mom_60_20", "revenue_momentum": "rev_yoy_3m", "volatility": "rv_20",
                "volume_change": "turn_ratio", "institutional": "inst_20"}


def run_ml(start=None, end=None):
    """正式策略（core/models/strategy.py 的回測版）：四法滾動預測 + 自主校正，每 5 天換股、續抱前 35 名、帶寬 3%。"""
    from core.models import ml_rank
    from core.models.self_calibrate import calibrate
    snaps = load_snapshots()
    data = ml_rank.build_dataset(snaps)
    uni = data[data["in_universe"]]
    lg, _ = ml_rank.walk_forward(data, "lgbm")
    rd, _ = ml_rank.walk_forward(data, "ridge")
    preds = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index], "短期反轉": -uni["ret_5"].loc[lg.index]}
    cal, logs = calibrate(preds, uni["fwd"], failsafe="equal", vol_key="純高波動", window=20, metric="ic")
    scores = {d: g.droplevel("date") for d, g in cal.groupby(level="date")}
    start = max(start or "", min(scores))
    daily, picks, trades = run(start, end, buffer=13, every=5, band=0.03, scores=scores)
    for f, col in FACTOR_PROXY.items():                  # 選股當下的因子百分位（150 檔內）
        picks[f"pct_{f}"] = [round(float(data[col].get((d, t), np.nan)) * 100, 0) for d, t in zip(picks["date"], picks["ticker"])]
    calib = pd.DataFrame([{"date": lg_.date, "mode": lg_.mode, **{f"w_{k}": v for k, v in lg_.weights.items()}} for lg_ in logs])
    return daily, picks, trades, calib


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--data-from", help="只用這天以後的資料（資料中間有斷層時用）")
    ap.add_argument("--strategy", choices=["five_factor", "ml"], default="ml")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if args.strategy == "ml":
        daily, picks, trades, calib = run_ml(args.start, args.end)
        calib.to_csv(OUT / "calibration.csv", index=False, encoding="utf-8-sig")
    else:
        daily, picks, trades = run(args.start, args.end, args.data_from)
        (OUT / "calibration.csv").unlink(missing_ok=True)
    daily.to_csv(OUT / "daily.csv", index=False, encoding="utf-8-sig")
    picks.to_csv(OUT / "picks.csv", index=False, encoding="utf-8-sig")
    trades.to_csv(OUT / "trades.csv", index=False, encoding="utf-8-sig")
    summary = summarize(daily)
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in summary.items():
        print(f"{k}: {v}")
    print(f"\n寫入 {OUT}（daily / picks / trades .csv、summary.json）")


if __name__ == "__main__":
    main()
