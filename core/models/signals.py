"""Part C 對外的單一入口：快照歷史 → SignalSet。Part D 的 run_day 只呼叫這裡。

    signals = build_signals(history, news, holdings=["2330", ...], log_dir="logs/runs/<date>/llm_raw")

月營收取自 history 最後一天快照的 revenue 欄位（MarketSnapshot 契約）。

順序：五因子特徵 → M2 排序 → M1 波動度 → 候選股（排名前 N + 現有持股）交給 LLM 讀事件。
"""

from datetime import date, timedelta
from pathlib import Path

import yaml

from core.contracts import MarketSnapshot, NewsItem, SignalSet
from core.features.build import build_features, load_params, panels
from core.models import event_veto, m1_vol, m2_rank
from core.models.llm import llm_config

N_CANDIDATES = 40   # 送 LLM 審查的排名前段檔數（核心＋衛星最多 30 檔，多留緩衝給換股）


def _m1_cfg():
    cfg = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "models.yaml").read_text(encoding="utf-8"))
    return cfg["quant"]["m1_vol"]


def build_signals(history: list[MarketSnapshot], news: list[NewsItem] = (), holdings: list[str] = (), *,
                  client=None, log_dir=None, use_llm: bool = True) -> SignalSet:
    params = load_params()
    features = build_features(history, params)
    revenue = max(history, key=lambda s: s.date).revenue
    as_of = features.date
    rank = m2_rank.rank_returns(features, params)

    m1 = _m1_cfg()
    vol, _ = m1_vol.fit_predict(panels(history)["close"], as_of, horizon=m1["horizon"], train_window=m1["train_window"])
    vol = {t: v for t, v in vol.items() if t in rank}

    adjust = {}
    if use_llm:
        rules = event_veto.load_rules()
        top = sorted(rank, key=rank.get, reverse=True)[:N_CANDIDATES]
        candidates = sorted(set(top) | set(holdings))
        since = _days_before(as_of, rules["lookback_days"])
        events = [n for n in news if n.published_at[:10] >= since] + \
            event_veto.revenue_events(revenue, as_of, since)
        adjust = event_veto.review(candidates, events, as_of, client=client, llm_cfg=llm_config(),
                                   rules=rules, log_dir=log_dir)

    return SignalSet(date=as_of, vol_forecast=vol, return_rank=rank, event_adjust=adjust)


def _days_before(iso_date: str, days: int) -> str:
    return (date.fromisoformat(iso_date) - timedelta(days=days)).isoformat()
