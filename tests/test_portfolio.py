"""正式組合建構（#20）：目標組合、再平衡、事件調整、合規預檢。合成資料，不需網路。"""
import pytest
import yaml

from core.contracts import EventAdjustment, NewsItem, SignalSet
from core.portfolio.construct import Params, load_params, plan_trades, precheck, target_weights
from core.portfolio.rebalance import apply_rebalance
from core.portfolio.theme import tech_set

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
UNIVERSE = [t["ticker"] for t in yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))["tickers"]]
TECH = [t for t in UNIVERSE if t in tech_set()]
P = load_params()
NAV = 1_000_000_000
PRICE = 100.0


def news():
    return [NewsItem(title="重大訊息", url="https://mops.twse.com.tw/x", authority="mops",
                     published_at="2026-10-13T18:00:00+08:00", fetched_at="2026-10-13T18:05:00+08:00")]


def signals(order, adjust=None):
    """order 依序由高到低排名。"""
    n = len(order)
    return SignalSet(date="2026-10-13", return_rank={t: 1 - i / n for i, t in enumerate(order)}, event_adjust=adjust or {})


def shares_for(w):
    return int(w * NAV / PRICE // 1000) * 1000


def held(weights):
    return {t: shares_for(w) for t, w in weights.items()}


def prices(ts):
    return {t: PRICE for t in ts}


def test_params_read_from_models_yaml():
    assert (P.core_n, P.sat_n, P.rebalance_every, P.band) == (10, 12, 5, 0.03)
    assert P.trim_at == 0.095 and P.cap("2330") == 0.25 and P.cap("2317") == 0.10


def test_target_core_satellite_and_invest():
    tw = target_weights(signals(TECH[:40]), {}, P)
    assert len(tw.weights) == P.core_n + P.sat_n
    core = [w for t, w in tw.weights.items() if tw.rationale[t] == "core"]
    assert len(core) == P.core_n and all(w <= 0.10 for w in tw.weights.values())
    assert sum(tw.weights.values()) == pytest.approx(1 - P.first_day_cash)    # 首日全現金：多留現金（#44）


def test_first_day_cash_only_when_no_holdings():
    assert P.first_day_cash == pytest.approx(0.05)
    some = held({TECH[0]: 0.05})
    tw = target_weights(signals(TECH[:40]), some, P)
    assert sum(tw.weights.values()) == pytest.approx(0.97)                 # 有持股的換股日恢復正常投入


def test_target_keeps_holdings_within_buffer():
    order = TECH[:60]
    holding = order[30]                                       # 第 31 名：在前 35 名內 → 續抱
    tw = target_weights(signals(order), {holding: 1000}, P)
    assert holding in tw.weights
    tw = target_weights(signals(order), {order[40]: 1000}, P)  # 第 41 名：跌出續抱範圍
    assert order[40] not in tw.weights


def test_veto_excluded_and_downweight_multiplied():
    order = TECH[:40]
    adj = {order[0]: EventAdjustment(order[0], "veto", 0.0, "財報造假", news()),
           order[1]: EventAdjustment(order[1], "downweight", 0.5, "訴訟", news())}
    tw = target_weights(signals(order, adj), {}, P)
    assert order[0] not in tw.weights
    assert tw.weights[order[1]] == pytest.approx(P.core_w * P.scale(False, first_day=True) * 0.5)


def test_rebalance_band_keeps_small_deviation():
    order = TECH[:40]
    tw = target_weights(signals(order), {}, P)
    h = held(tw.weights)
    trade, reasons = apply_rebalance(signals(order), h, prices(order), NAV, tw, P)
    assert trade == {} and set(reasons) == set(h)


def test_non_rebalance_day_trims_overweight_and_vetoes():
    order = TECH[:40]
    tw = target_weights(signals(order), {}, P)
    w = dict(tw.weights)
    w[order[0]] = 0.099                                       # 價格上漲逼近上限
    h = held(w)
    adj = {order[1]: EventAdjustment(order[1], "veto", 0.0, "下市", news())}
    trade, _ = apply_rebalance(signals(order, adj), h, prices(order), NAV, None, P)
    assert trade[order[0]] == pytest.approx(P.core_w * P.scale(False))
    assert trade[order[1]] == 0.0
    assert not [t for t in trade if t not in h]                # 出清 1 檔 → 22-1=21 ≥ 20，不必補


def test_non_rebalance_day_refills_to_min_count():
    order = TECH[:40]
    h = held({t: 0.04 for t in order[:20]})
    adj = {order[0]: EventAdjustment(order[0], "veto", 0.0, "下市", news())}
    trade, _ = apply_rebalance(signals(order, adj), h, prices(order), NAV, None, P)
    new = [t for t in trade if t not in h]
    assert trade[order[0]] == 0.0 and len(new) == 1 and new[0] == order[20]


def test_plan_trades_full_pipeline_compliant():
    order = TECH[:60]
    tp = plan_trades(signals(order), {}, prices(order), NAV, rebalance_day=True, benchmarks={})
    assert len(tp.trade) == 22 and tp.precheck == [] and tp.active_share["min"] == 1.0


def test_precheck_flags_count_weight_cash():
    p = Params(**{**P.__dict__})
    msgs = precheck({"2317": 0.12}, {}, {"2317": PRICE}, NAV, p)
    assert any("1 檔" in m for m in msgs) and any("超過上限" in m for m in msgs) and any("現金" in m for m in msgs)


def test_full_turnover_fits_in_60_and_count_never_below_min(monkeypatch):
    """schema v4.3 決策上限 60：22 檔全換（44 筆）一次做完；若上限較小，延後的必須是出清而非新建，檔數不得跌破 20。"""
    order = TECH[:80]
    h = held({t: 0.04 for t in order[50:72]})
    tw = target_weights(signals(order), h, P)
    trade, _ = apply_rebalance(signals(order), h, prices(order), NAV, tw, P)
    assert len(trade) == 44
    import core.portfolio.rebalance as rb
    monkeypatch.setattr(rb, "MAX_DECISIONS", 30)
    trade, _ = apply_rebalance(signals(order), h, prices(order), NAV, tw, P)
    after = len(h) + sum(1 for t in trade if t not in h) - sum(1 for t, w in trade.items() if w == 0)
    assert len(trade) <= 30 and after >= P.min_count


def test_high_priced_stock_not_used_as_satellite():
    """衛星 0.88% 買不到一張的高價股（如 5274 信驊 15,900 元）不能進衛星，否則委託 0 股、持股短少。"""
    order = TECH[:40]
    px = prices(order)
    px[order[15]] = 15_900.0                                    # 第 16 名：衛星區
    tp = plan_trades(signals(order), {}, px, NAV, True, params=P, benchmarks={})
    assert order[15] not in tp.target.weights and len(tp.target.weights) == 22
    assert all(int(w * NAV / px[t] // 1000) >= 1 for t, w in tp.target.weights.items())
    px[order[0]] = 15_900.0                                     # 核心 8.6% 買得到 5 張，照常
    tp = plan_trades(signals(order), {}, px, NAV, True, params=P, benchmarks={})
    assert order[0] in tp.target.weights
def test_plan_trades_frozen_places_no_orders():
    """沒有資料包（#45）：即使有否決事件、權重超限，也不下委託；主題占比與 Active Share 只回報。"""
    order = TECH[:40]
    w = dict(target_weights(signals(order), {}, P).weights)
    over = next(t for t in order if t != "2330" and t in w)    # 2330 上限 25%，換一檔
    w[over] = 0.105
    h = held(w)
    adj = {order[1]: EventAdjustment(order[1], "veto", 0.0, "下市", news())}
    tp = plan_trades(signals(order, adj), h, prices(order), NAV, rebalance_day=True, benchmarks={}, frozen=True)
    assert tp.trade == {} and tp.reasons == {t: "frozen" for t in h} and tp.target is None
    assert tp.theme["swaps"] == [] and tp.active_share["swaps"] == []
    assert any("超過上限" in m for m in tp.precheck)                # 預檢照樣回報，交給告警


def test_group_cap_trims_lowest_ranked_member():
    """同集團合計 > 15% 時由排名低者削減到 15%，削掉的留現金（#58）。"""
    from core.portfolio.construct import group_weights
    assert P.group_cap == pytest.approx(0.15) and "1301" in P.groups["台塑集團"]
    order = ["1301", "1303", "6505"] + [t for t in TECH[:40] if t not in ("1301", "1303", "6505")]   # 三檔台塑都在核心
    tp = plan_trades(signals(order), {}, prices(order), NAV, True, params=P, benchmarks={})
    gw = group_weights(tp.target.weights, P)
    assert gw["台塑集團"] == pytest.approx(0.15, abs=1e-6)
    assert tp.target.weights["1301"] == pytest.approx(P.core_w * P.scale(False, first_day=True))     # 排名最高的不動
    assert "6505" not in tp.target.weights                                                           # 排名最低的削到 0、換人
    assert tp.target.weights["1303"] == pytest.approx(0.15 - tp.target.weights["1301"], abs=1e-6)   # 次低的削到剛好 15%
    assert tp.groups["trimmed"] and tp.groups["after"]["台塑集團"] == pytest.approx(0.15, abs=1e-6)
    assert len(tp.target.weights) == 22 and "1326" not in tp.target.weights                           # 遞補不會再補同集團


def test_suppress_rebalance_in_last_days():
    """初賽剩 ≤ no_rebalance_last_days 個交易日不換目標組合；比賽期間外不適用；日曆用假的。"""
    from datetime import date, timedelta
    from core.portfolio.construct import days_remaining, suppress_rebalance
    contest = ("2026-10-27", "2026-11-27")
    fake = lambda a, b: [a + timedelta(days=i) for i in range((b - a).days + 1) if (a + timedelta(days=i)).weekday() < 5]
    assert P.no_rebalance_last_days == 4
    assert days_remaining("2026-11-24", contest, fake) == 4 and days_remaining("2026-11-17", contest, fake) == 9
    assert days_remaining("2026-09-01", contest, fake) is None
    assert suppress_rebalance("2026-11-24", P, contest, fake) and not suppress_rebalance("2026-11-17", P, contest, fake)
    assert suppress_rebalance("2026-09-01", P, contest, fake) is None
    h = held({t: 0.04 for t in TECH[:22]})
    tp = plan_trades(signals(TECH[:40]), h, prices(TECH[:40]), NAV, False, params=P, benchmarks={})
    assert tp.target is None and all(w > 0 or t not in h for t, w in tp.trade.items())   # 非換股日：不換組合
