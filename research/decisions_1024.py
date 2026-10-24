"""10/24 兩個待決定事項的回測（#57 失效保護退路、#58 集團權重上限）。

    python research/decisions_1024.py        # → research/results/failsafe_options.md、group_cap.md

#57 自主校正全部失準時的退路（現況：純高波動）：
    A  現況：失準 → 純高波動
    B  失準 → 五因子等權 z-score 綜合（rules/factor_params.yaml 的權重，與說明書一致），只在波動前 50 名內排序
    C  B 再加上「LightGBM、Ridge 權重皆為 0（只剩純高波動）」的日子也改用五因子
    D  對照：全程五因子（波動前 50 名內）
#58 集團上限：A 的選股加上「同集團合計 ≤ 15%，超過時由排名低者依序削減、削掉的留現金」。

設定同正式策略（config/models.yaml）。資料 data/research/。
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import research.replay as rp  # noqa: E402
from core.contracts import FeatureFrame  # noqa: E402
from core.features.build import FACTORS, compute, load_params, panels  # noqa: E402
from core.models import ml_rank, strategy  # noqa: E402
from core.models.m2_rank import composite  # noqa: E402
from core.models.self_calibrate import calibrate  # noqa: E402
from research.load import load_revenue, load_snapshots  # noqa: E402

OUT = ROOT / "research" / "results"
GROUPS = {"台塑集團": ["1301", "1303", "1326", "6505"], "鴻海集團": ["2317", "3481"], "聯電集團": ["2303", "3034", "6147"],
          "華新集團": ["1605", "2344"], "長榮集團": ["2603", "2618"], "遠東集團": ["1402", "4904"]}
CAP = 0.15
WINDOWS = (("全期 2025/5–", "2025-05-14"), ("2026/5–", "2026-05-01"), ("2026/8–", "2026-08-03"))


def stats(daily: pd.DataFrame, since: str) -> dict:
    d = daily[daily["date"] >= since]
    nav = d.set_index("date")["nav_index"]
    nav = nav / nav.iloc[0]
    bench = d.set_index("date")["bench_index"]
    r24 = (nav.shift(-24) / nav - 1).dropna()
    return {"總報酬%": round((nav.iloc[-1] - 1) * 100, 1), "等權%": round((bench.iloc[-1] / bench.iloc[0] - 1) * 100, 1),
            "最大回撤%": round((nav / nav.cummax() - 1).min() * 100, 1),
            "24日中位數%": round(r24.median() * 100, 1) if len(r24) else None,
            "24日正報酬%": round((r24 > 0).mean() * 100, 1) if len(r24) else None,
            "24日最差%": round(r24.min() * 100, 1) if len(r24) else None}


def table(results: dict[str, pd.DataFrame]) -> str:
    rows = []
    for label, since in WINDOWS:
        for name, daily in results.items():
            rows.append({"期間": label, "設定": name, **stats(daily, since)})
    return pd.DataFrame(rows).to_markdown(index=False)


def overlap(p1: pd.DataFrame, p2: pd.DataFrame, since: str) -> str:
    a = {d: set(g["ticker"]) for d, g in p1[p1["date"] >= since].groupby("date")}
    b = {d: set(g["ticker"]) for d, g in p2[p2["date"] >= since].groupby("date")}
    common = sorted(set(a) & set(b))
    ov = [len(a[d] & b[d]) / max(1, len(a[d])) for d in common]
    return f"平均 {np.mean(ov) * 100:.0f}%、最低 {np.min(ov) * 100:.0f}%" if ov else "—"


def main():
    cfg = strategy.load_config()
    H = cfg.get("horizon", ml_rank.HORIZON)
    snaps = load_snapshots()
    data = ml_rank.build_dataset(snaps, horizon=H, universe_n=cfg.get("universe_n"))
    uni = data[data["in_universe"]]
    lg, _ = ml_rank.walk_forward(data, "lgbm", horizon=H)
    rd, _ = ml_rank.walk_forward(data, "ridge", horizon=H)
    preds = {"LightGBM": lg, "Ridge": rd, "純高波動": uni["rv_20_raw"].loc[lg.index]}
    combined, logs = calibrate(preds, uni["fwd"], failsafe=cfg["failsafe"], vol_key="純高波動", window=cfg["window"], horizon=H)
    A = {d: g.droplevel("date") for d, g in combined.groupby(level="date")}
    mode = {x.date: x.mode for x in logs}
    vol_only = {x.date for x in logs if all(v == 0 for k, v in x.weights.items() if k != "純高波動")}
    print(f"預測完成：{len(A)} 日，失效保護 {sum(m == 'failsafe' for m in mode.values())} 日，只剩純高波動 {len(vol_only)} 日", flush=True)

    # 五因子綜合（波動前 50 名內）
    params = load_params()
    p, revenue = panels(snaps), load_revenue()
    five = {}
    for d, sc in A.items():
        f = compute(p, revenue, d, params)
        ff = FeatureFrame(d, {t: r.dropna().to_dict() for t, r in f.iterrows() if t in sc.index}, FACTORS)
        five[d] = composite(ff, params).reindex(sc.index).fillna(0.0)
    print("五因子完成", flush=True)

    B = {d: (five[d] if mode.get(d) == "failsafe" else sc) for d, sc in A.items()}
    C = {d: (five[d] if d in vol_only else sc) for d, sc in A.items()}
    variants = {"A 現況（失準→純高波動）": A, "B 失準→五因子": B, "C 只剩純高波動時也用五因子": C, "D 全程五因子（對照）": five}
    results, picks = {}, {}
    for name, sc in variants.items():
        daily, pk, _ = rp.run(start="2025-05-14", buffer=13, every=5, band=0.03, scores=sc)
        results[name], picks[name] = daily, pk
        print(f"{name} 完成", flush=True)

    md = ["# #57 失效保護退路（資料到 %s）\n" % snaps[-1].date,
          f"失效保護日 {sum(m == 'failsafe' for m in mode.values())} 日、LightGBM 與 Ridge 權重皆 0 的日子 {len(vol_only)} 日（共 {len(A)} 日）。\n",
          table(results), "\n與現況 A 的每日選股重疊率（2026/5 起）：\n"]
    for name in list(variants)[1:]:
        md.append(f"- {name}：{overlap(picks[list(variants)[0]], picks[name], '2026-05-01')}")
    (OUT / "failsafe_options.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md), flush=True)

    # ---- #58 集團上限
    member = {t: g for g, ts in GROUPS.items() for t in ts}
    exceed = []

    def cap_groups(d, pending, rank):
        out = dict(pending)
        for g, ts in GROUPS.items():
            held = sorted([t for t in ts if t in out], key=lambda t: rank.get(t, 0))        # 排名低者先削
            total = sum(out[t][1] for t in held)
            if total > CAP:
                exceed.append((d, g, round(total, 4)))
            for t in held:
                if total <= CAP + 1e-9:
                    break
                role, w = out[t]
                cut = min(w, total - CAP)
                out[t] = (role, w - cut)
                total -= cut
        return {t: v for t, v in out.items() if v[1] > 0}

    capped, pk_c, _ = rp.run(start="2025-05-14", buffer=13, every=5, band=0.03, scores=A, adjust_targets=cap_groups)
    ex = pd.DataFrame(exceed, columns=["date", "集團", "合計權重"])
    freq = ex.groupby("集團").size().to_dict() if len(ex) else {}
    ind = {t["ticker"]: t["industry"] for t in yaml.safe_load((ROOT / "rules" / "industry.yaml").read_text(encoding="utf-8"))["tickers"]}
    pa = picks[list(variants)[0]].copy()
    pa["industry"] = pa["ticker"].map(ind)
    ind_sum = pa.groupby(["date", "industry"])["target_w"].sum().reset_index()
    ind_max = ind_sum.groupby("industry")["target_w"].agg(["max", "mean"]).sort_values("max", ascending=False).head(8)
    md2 = [f"# #58 集團權重上限 {CAP:.0%}（資料到 {snaps[-1].date}）\n",
           f"集團定義（150 檔內有 2 檔以上）：{ {g: ts for g, ts in GROUPS.items()} }\n",
           f"換股日集團合計超過 {CAP:.0%} 的次數（共 {len({d for d, _, _ in exceed} | set(pk_c['date']))} 個換股日）：{freq or '無'}\n",
           ex.sort_values('合計權重', ascending=False).head(10).to_markdown(index=False) if len(ex) else "",
           "\n## 報酬影響（削掉的權重留現金）\n", table({"A 現況": results[list(variants)[0]], "A＋集團上限 15%": capped}),
           "\n## 參考：現況各細產業（證交所分類）在目標組合的合計權重\n", ind_max.rename(columns={"max": "最高", "mean": "平均"}).round(3).to_markdown(),
           "\n半導體等科技細產業動輒 30–60%，細產業上限會拆掉策略本身；只有「集團」口徑可行。"]
    (OUT / "group_cap.md").write_text("\n".join(md2), encoding="utf-8")
    print("\n".join(md2), flush=True)


if __name__ == "__main__":
    main()
