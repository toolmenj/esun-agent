"""價格動能定義的比較：哪一種在研究期間不是反向？

    python research/momentum_variants.py

起因：research/backtest_factors.py 顯示近 10/20/60 日報酬（含最近幾天）的 IC 為負，
台股大型股 1–4 週常見短期反轉。學術上的「動能」通常跳過最近一個月（如 12-1 動能），
所以比較「跳過最近 N 日」的定義。進出場價同主回測：t+1 均價進、t+H 均價出。
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.features.build import panels  # noqa: E402
from research.backtest_factors import vwap_panel  # noqa: E402
from research.load import load_snapshots  # noqa: E402

TOP_N = 10


def main():
    snaps = load_snapshots()
    close = panels(snaps)["close"]
    vwap = vwap_panel(snaps)
    logret = np.log(close / close.shift(1))
    vol20 = logret.rolling(20).std()

    variants = {
        "近20日報酬（現行）": close / close.shift(20) - 1,
        "近60日報酬": close / close.shift(60) - 1,
        "60日跳過近5日": close.shift(5) / close.shift(60) - 1,
        "60日跳過近10日": close.shift(10) / close.shift(60) - 1,
        "60日跳過近20日": close.shift(20) / close.shift(60) - 1,
        "100日跳過近20日": close.shift(20) / close.shift(100) - 1,
        "近20日波動率": vol20,
        "（對照）近5日反轉": -(close / close.shift(5) - 1),
    }
    dates = list(close.index)
    start = 101
    rows = []
    for name, f in variants.items():
        for H in (5, 20):
            ics, excess = [], []
            for i in range(start, len(dates) - H):
                fwd = vwap.iloc[i + H] / vwap.iloc[i + 1] - 1
                both = pd.concat([f.iloc[i], fwd], axis=1).dropna()
                if len(both) < 30:
                    continue
                x, y = both.iloc[:, 0], both.iloc[:, 1]
                ics.append(x.rank().corr(y.rank()))
                excess.append(y[x.nlargest(TOP_N).index].mean() - y.mean())
            ics, excess = np.array(ics), np.array(excess)
            rows.append({"定義": name, "持有天數": H, "樣本日數": len(ics), "IC": round(ics.mean(), 3),
                         "IC t值": round(ics.mean() / (ics.std(ddof=1) / np.sqrt(len(ics))), 2),
                         "前10超額%": round(excess.mean() * 100, 2), "前10勝率%": round((excess > 0).mean() * 100, 1)})
    table = pd.DataFrame(rows)
    out = ROOT / "research" / "results" / "momentum_variants.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    md = f"# 價格動能定義比較\n\n評估期間：{dates[start]} ~ {dates[-1]}\n\n" + table.to_markdown(index=False)
    out.write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
