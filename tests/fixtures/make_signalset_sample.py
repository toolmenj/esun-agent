"""產生 tests/fixtures/SignalSet_sample.json，讓 B（組合建構）在 C 的模型完成前就能開工。

    python tests/fixtures/make_signalset_sample.py

數值全部是固定種子的合成資料，不是模型輸出；兩筆事件調整的證據也是虛構樣本
（標題標明【樣本】、網址用 example.com）。只用來驗證介面與組合邏輯，不可拿來回測。
"""

import random
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.contracts import EventAdjustment, NewsItem, SignalSet  # noqa: E402
from core.models.io import save_signalset  # noqa: E402

DATE = "2026-10-08"
SEED = 11105


def main():
    universe = yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))
    tickers = [t["ticker"] for t in universe["tickers"]]
    rng = random.Random(SEED)

    # 日波動度約 1%–7%，右偏；排序分數與波動度略為正相關，模擬「高動能多半高波動」
    vol = {t: round(min(0.07, max(0.008, rng.lognormvariate(-3.7, 0.45))), 4) for t in tickers}
    raw = {t: rng.gauss(0, 1) + 25 * vol[t] for t in tickers}
    order = sorted(tickers, key=raw.get)
    rank = {t: round(i / (len(order) - 1), 4) for i, t in enumerate(order)}

    top = sorted(tickers, key=rank.get, reverse=True)
    vetoed, downweighted = top[1], top[4]

    def sample_news(n, ticker):
        return NewsItem(
            title=f"【樣本】{ticker} 虛構重大訊息 {n}",
            url=f"https://example.com/sample/material-info-{n}",
            authority="mops",
            published_at=f"{DATE}T17:3{n}:00+08:00",
            fetched_at=f"{DATE}T18:0{n}:00+08:00",
            body="測試用虛構內容，非真實公告。",
            tickers=[ticker],
        )

    signals = SignalSet(
        date=DATE,
        vol_forecast=vol,
        return_rank=rank,
        regime="risk_on",
        regime_confidence=0.62,
        event_adjust={
            vetoed: EventAdjustment(
                ticker=vetoed, action="veto", multiplier=0.0,
                reason="【樣本】重大訊息揭露營運重大不利事項，暫不納入",
                evidence=[sample_news(1, vetoed)],
            ),
            downweighted: EventAdjustment(
                ticker=downweighted, action="downweight", multiplier=0.5,
                reason="【樣本】月營收年增率轉負，動能訊號可信度下降，權重減半",
                evidence=[sample_news(2, downweighted)],
            ),
        },
    )
    out = Path(__file__).with_name("SignalSet_sample.json")
    save_signalset(signals, out)
    print(f"寫入 {out}（{len(tickers)} 檔；否決 {vetoed}、降權 {downweighted}）")


if __name__ == "__main__":
    main()
