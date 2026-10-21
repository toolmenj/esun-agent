"""Part C：五因子特徵、M2 排序、M1 波動度、LLM 否決。全部用合成資料與 mock，CI 不需網路與金鑰。

重點是兩件事：不用到未來資料、同樣輸入得到同樣輸出。
"""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from core.contracts import MarketSnapshot, MonthlyRevenue, NewsItem, Quote
from core.features.build import FACTORS, build_features, load_params, panels
from core.models import event_veto, m1_vol, m2_rank

TICKERS = ["1111", "2222", "3333", "4444", "5555"]


def make_history(n_days=80, seed=0, revenue=None):
    rng = np.random.default_rng(seed)
    d, days = date(2026, 6, 1), []
    while len(days) < n_days:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    vols = [0.01, 0.02, 0.03, 0.04, 0.05]
    price = {t: 100.0 for t in TICKERS}
    snaps = []
    for day in days:
        quotes, inst = {}, {}
        for t, v in zip(TICKERS, vols):
            price[t] *= float(np.exp(rng.normal(0.001, v)))
            vol = int(rng.integers(1_000_000, 3_000_000))
            quotes[t] = Quote(t, day, price[t], price[t], price[t], price[t], vol, vol * price[t], price[t])
            inst[t] = float(rng.normal(0, 1))
        snaps.append(MarketSnapshot(day, quotes, {}, inst, {}, {}, {}, revenue=list(revenue or [])))
    return snaps


REVENUE = [MonthlyRevenue(t, f"2026-0{m}", f"2026-0{m + 1}-11", 1000.0, yoy)
           for t, base in zip(TICKERS, [-10, 0, 10, 20, 30])
           for m, yoy in [(5, base), (6, base + 1), (7, base + 2), (8, base + 50)]]


def test_features_have_all_declared_factors():
    ff = build_features(make_history(revenue=REVENUE))
    assert ff.feature_names == FACTORS
    assert set(ff.values) == set(TICKERS)
    assert all(set(v) == set(FACTORS) for v in ff.values.values())


def test_features_ignore_future_rows():
    hist = make_history(80)
    as_of = hist[69].date
    p_all, p_cut = panels(hist), panels(hist[:70])
    from core.features.build import compute
    params = load_params()
    a = compute(p_all, REVENUE, as_of, params)
    b = compute(p_cut, REVENUE, as_of, params)
    assert a.equals(b)


def test_revenue_not_used_before_available():
    hist = make_history(80, revenue=REVENUE)     # 最後一天在 2026-09 中旬
    ff = build_features(hist)
    last = max(s.date for s in hist)
    # 2026-08 的營收 2026-09-11 才可用；最後一天若在那之前，平均不能含 +50 那筆
    expect_months = [5, 6, 7, 8] if last >= "2026-09-11" else [5, 6, 7]
    yoys = {5: -10, 6: -9, 7: -8, 8: 40}
    want = np.mean([yoys[m] for m in expect_months[-3:]])
    assert ff.values["1111"]["revenue_momentum"] == pytest.approx(want)


def test_volatility_factor_orders_by_true_vol():
    ff = build_features(make_history(80, seed=1, revenue=REVENUE))
    vol = [ff.values[t]["volatility"] for t in TICKERS]
    assert vol == sorted(vol)


def test_rank_is_percentile_and_deterministic():
    ff = build_features(make_history(revenue=REVENUE))
    r1, r2 = m2_rank.rank_returns(ff), m2_rank.rank_returns(ff)
    assert r1 == r2
    assert min(r1.values()) == 0.0 and max(r1.values()) == 1.0


def test_rank_follows_weights():
    ff = build_features(make_history(revenue=REVENUE))
    params = load_params()
    only_rev = {**params, "weights": {f: (1.0 if f == "revenue_momentum" else 0.0) for f in FACTORS}}
    r = m2_rank.rank_returns(ff, only_rev)
    assert sorted(TICKERS, key=r.get) == TICKERS        # 營收年增率 1111 最低、5555 最高


def test_m1_uses_only_realized_targets_and_orders_vol():
    p = panels(make_history(150, seed=2))
    close = p["close"]
    as_of = close.index[-1]
    pred, info = m1_vol.fit_predict(close, as_of, horizon=5, train_window=120)
    assert info["method"] == "har_ols"
    # 真實日波動 1%–5%：預測的排序要與真實排序高度一致（相鄰兩檔可能因抽樣互換）
    order = sorted(TICKERS, key=pred.get)
    assert order[0] == "1111" and order[-1] in ("4444", "5555")
    assert np.corrcoef([pred[t] for t in TICKERS], [0.01, 0.02, 0.03, 0.04, 0.05])[0, 1] > 0.9
    # 改掉 as_of 之後的價格，預測不變
    future = close.copy()
    future.loc["2099-01-01"] = future.iloc[-1] * 2
    pred2, _ = m1_vol.fit_predict(future, as_of, horizon=5, train_window=120)
    assert pred2 == pred


def test_m1_falls_back_when_history_short():
    close = panels(make_history(30))["close"]
    pred, info = m1_vol.fit_predict(close, close.index[-1], horizon=5, train_window=120, min_train_dates=20)
    assert info["method"] == "fallback_rv22" and set(pred) == set(TICKERS)


# ---------------------------------------------------------------- LLM 否決

def news(i, ticker, published="2026-10-07T18:00:00+08:00"):
    return NewsItem(title=f"事件{i}", url=f"https://example.com/{i}", authority="mops",
                    published_at=published, fetched_at=published, body="內容", tickers=[ticker])


class FakeClient:
    def __init__(self, reviews):
        self.calls = []
        text = json.dumps({"reviews": reviews}, ensure_ascii=False)
        resp = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)],
                               to_dict=lambda: {"text": text})
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: self.calls.append(kw) or resp))


CFG = {"model": "claude-opus-5", "effort": "high"}


def test_veto_and_downweight_use_rule_multipliers():
    items = [news(1, "1111"), news(2, "2222")]
    client = FakeClient([
        {"ticker": "1111", "category": "litigation", "evidence_ids": [1], "reason": "負責人遭起訴"},
        {"ticker": "2222", "category": "guidance_cut", "evidence_ids": [2], "reason": "下修全年展望"},
    ])
    out = event_veto.review(["1111", "2222"], items, "2026-10-08", client=client, llm_cfg=CFG)
    assert out["1111"].action == "veto" and out["1111"].multiplier == 0.0
    assert out["2222"].action == "downweight" and out["2222"].multiplier == 0.5
    assert out["1111"].evidence == [items[0]]


def test_evidence_from_other_ticker_is_rejected():
    items = [news(1, "1111"), news(2, "2222")]
    client = FakeClient([{"ticker": "1111", "category": "litigation", "evidence_ids": [2], "reason": "x"}])
    assert event_veto.review(["1111", "2222"], items, "2026-10-08", client=client, llm_cfg=CFG) == {}


def test_no_events_means_no_llm_call():
    client = FakeClient([])
    assert event_veto.review(["1111"], [], "2026-10-08", client=client, llm_cfg=CFG) == {}
    assert client.calls == []


def test_future_news_is_not_shown_to_llm():
    client = FakeClient([])
    event_veto.review(["1111"], [news(1, "1111", "2026-10-09T08:00:00+08:00")], "2026-10-08",
                      client=client, llm_cfg=CFG)
    assert client.calls == []


def test_revenue_turning_negative_becomes_event():
    rev = [MonthlyRevenue("1111", "2026-08", "2026-09-11", 900.0, 5.0),
           MonthlyRevenue("1111", "2026-09", "2026-10-11", 800.0, -3.0)]
    ev = event_veto.revenue_events(rev, "2026-10-13", "2026-10-08")
    assert len(ev) == 1 and "-3.00%" in ev[0].title and "前一月份（2026-08）年增率 5.00%" in ev[0].body


def test_build_signals_end_to_end_without_llm():
    from core.models.signals import build_signals
    s = build_signals(make_history(150, seed=3, revenue=REVENUE), use_llm=False)
    assert set(s.return_rank) == set(s.vol_forecast) == set(TICKERS)
    assert s.event_adjust == {}


def test_future_revenue_in_snapshot_is_still_ignored():
    """資料層若誤把尚未公告的月營收放進快照，特徵仍不得使用。"""
    future = [MonthlyRevenue(t, "2026-12", "2027-01-11", 1.0, 999.0) for t in TICKERS]
    a = build_features(make_history(80, revenue=REVENUE))
    b = build_features(make_history(80, revenue=REVENUE + future))
    assert a == b


def test_llm_failure_does_not_stop_signals(tmp_path):
    """LLM 掛掉（金鑰、逾時）時當天不做事件調整，照常產出 SignalSet 並告警。"""
    from core.models.signals import build_signals

    class Broken:
        beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(TimeoutError("逾時"))))

    history = make_history(150, seed=3, revenue=REVENUE)
    alerts = []
    s = build_signals(history, news=[news(1, t, f"{history[-1].date}T18:00:00+08:00") for t in TICKERS],
                      client=Broken(), log_dir=tmp_path, alerts=alerts)
    assert s.event_adjust == {} and s.return_rank
    assert len(alerts) == 1 and "逾時" in alerts[0]
    assert (tmp_path / "event_veto_error.json").exists()


def test_news_until_admits_premarket_news():
    """盤前重跑（news_until＝交易日早上）才看得到交易日早上的重訊；預設只到 as_of。"""
    morning = news(1, "1111", "2026-10-09T07:05:00+08:00")
    client = FakeClient([])
    event_veto.review(["1111"], [morning], "2026-10-08", client=client, llm_cfg=CFG)
    assert client.calls == []
    event_veto.review(["1111"], [morning], "2026-10-09T07:20:00+08:00", client=client, llm_cfg=CFG)
    assert len(client.calls) == 1


def test_partial_halt_is_downweight_not_veto():
    rules = event_veto.load_rules()
    cats = {c["id"]: c for c in rules["categories"]}
    assert cats["partial_halt"]["action"] == "downweight" and cats["halt_disaster"]["action"] == "veto"
    client = FakeClient([{"ticker": "1111", "category": "partial_halt", "evidence_ids": [1], "reason": "一廠部分停工"}])
    out = event_veto.review(["1111"], [news(1, "1111")], "2026-10-08", client=client, llm_cfg=CFG)
    assert out["1111"].action == "downweight" and out["1111"].multiplier == 0.5
