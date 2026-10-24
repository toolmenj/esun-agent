"""D-Plan 組裝：用合成的一天組出 D-Plan，必須通過官方 validator（schema、引用鏈、官方公式、posture、覆蓋）。"""
from pathlib import Path

from core.contracts import EventAdjustment, NewsItem
from core.dplan.build import DayContext, build_dplan, official_shares, prev_nav
from core.dplan.validator import REJECT, WARN, validate

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = str(ROOT / "docs" / "official" / "D-Plan.schema.json")
TICKERS = [str(2000 + i) for i in range(30)]


def ctx(holdings, trade_targets, event_adjust=None):
    close = {t: 100.0 + i for i, t in enumerate(TICKERS)}
    facts = {t: {"mom_60_20_pct": 12.3, "ret_5_pct": -1.2, "rv_20_pct": 3.4, "turn_ratio": 1.1,
                 "inst_20_pct": 0.8, "rev_yoy_3m": 25.0} for t in TICKERS}
    return DayContext(team_id="TEAM_11105", trade_date="2026-10-27", as_of="2026-10-26", holdings=holdings,
                      cash=1_000_000_000.0 - sum(n * close[t] for t, n in holdings.items()), prev_close=close,
                      market_of={t: "twse" if i < 20 else "tpex" for i, t in enumerate(TICKERS)},
                      trade_targets=trade_targets, rank={t: 1 - i / 30 for i, t in enumerate(TICKERS)}, facts=facts,
                      event_adjust=event_adjust or {}, market={"ew_chg_pct": 0.5, "up": 80, "down": 60, "ew_ret_20_pct": 3.0},
                      calibration={"method": "ml_self_calibrated", "mode": "weighted", "weights": {"LightGBM": 0.6, "短期反轉": 0.4}},
                      code_version="git:test", run_started_at="2026-10-26T20:00:00+08:00", run_completed_at="2026-10-26T20:00:05+08:00")


def check(c, tmp_path):
    plan = build_dplan(c)
    path = tmp_path / f"D-Plan_{c.team_id}_{c.trade_date}.json"
    f = validate(plan, SCHEMA, path=str(path), holdings=c.holdings, prev_holdings=list(c.holdings),
                 prev_nav=prev_nav(c), prev_close=c.prev_close, cash=c.cash)
    bad = [x for x in f if x.level in (REJECT, WARN)]
    assert not bad, bad
    return plan


def test_first_day_build_passes_validator(tmp_path):
    targets = {t: (0.085 if i < 10 else 0.009) for i, t in enumerate(TICKERS[:22])}
    plan = check(ctx({}, targets), tmp_path)
    assert len(plan["decisions"]) == 22 and all(d["action"] == "BUY" for d in plan["decisions"])
    assert plan["market_view"]["posture"]["net_exposure_intent"] == "increase"


def test_rebalance_with_holds_exits_and_veto(tmp_path):
    holdings = {t: 800_000 if i < 10 else 90_000 for i, t in enumerate(TICKERS[:22])}
    ev = NewsItem(title="【樣本】停工公告", url="https://example.com/x", authority="mops",
                  published_at="2026-10-26T17:00:00+08:00", fetched_at="2026-10-26T18:00:00+08:00", tickers=[TICKERS[3]])
    adj = {TICKERS[3]: EventAdjustment(TICKERS[3], "veto", 0.0, "停工或重大災害：工廠停工", [ev])}
    targets = {TICKERS[3]: 0.0, TICKERS[21]: 0.0, TICKERS[22]: 0.009, TICKERS[23]: 0.009}
    plan = check(ctx(holdings, targets, adj), tmp_path)
    actions = {d["ticker"]: d["action"] for d in plan["decisions"]}
    assert actions[TICKERS[3]] == "SELL_ALL" and actions[TICKERS[22]] == "BUY"
    held = {n["ticker"] for n in plan["no_trade_decisions"]}
    assert held == set(holdings) - set(actions)
    assert any(o["topic"] == "event" for o in plan["observations"])


def test_orders_follow_official_formula(tmp_path):
    c = ctx({}, {TICKERS[0]: 0.0873})
    plan = build_dplan(c)
    assert plan["orders"][0]["shares"] == official_shares(0.0873, prev_nav(c), c.prev_close[TICKERS[0]])


def test_event_reasons_reach_inferences(tmp_path):
    """降權的買進要寫出降權原因；被否決而沒買的候選股，事件證據也要有推論承接。"""
    def ev(t, title):
        return NewsItem(title=title, url=f"https://example.com/{t}", authority="mops",
                        published_at="2026-10-26T17:00:00+08:00", fetched_at="2026-10-26T18:00:00+08:00", tickers=[t])
    adj = {TICKERS[0]: EventAdjustment(TICKERS[0], "downweight", 0.5, "月營收由正轉負：年增率轉負", [ev(TICKERS[0], "營收")]),
           TICKERS[25]: EventAdjustment(TICKERS[25], "veto", 0.0, "停工或重大災害：工廠停工", [ev(TICKERS[25], "停工")])}
    targets = {t: (0.085 if i < 10 else 0.009) for i, t in enumerate(TICKERS[:22])}
    targets[TICKERS[0]] = 0.0425
    plan = check(ctx({}, targets, adj), tmp_path)
    logic = {i["conclusion"]: i["logic"] for i in plan["inferences"]}
    assert any("月營收由正轉負" in v and "乘以 0.5" in v for k, v in logic.items() if k.startswith(TICKERS[0]))
    veto = [i for i in plan["inferences"] if "事件否決" in i["conclusion"]]
    assert len(veto) == 1 and TICKERS[25] in veto[0]["conclusion"]
    ev_obs = {o["obs_id"] for o in plan["observations"] if o["topic"] == "event"}
    assert ev_obs <= {r for i in plan["inferences"] for r in i["premise_refs"]}


def test_zero_trade_day_holds_everything(tmp_path):
    """沒有資料包（#45）：不下委託，可能持有的每一檔都寫進 no_trade_decisions，仍可提交。"""
    holdings = {t: 800_000 if i < 10 else 90_000 for i, t in enumerate(TICKERS[:22])}
    c = ctx(holdings, {})
    c.hold_reasons = {t: "frozen" for t in holdings}
    plan = check(c, tmp_path)
    assert plan["orders"] == [] and plan["decisions"] == []
    assert {n["ticker"] for n in plan["no_trade_decisions"]} == set(holdings)
    assert plan["market_view"]["posture"]["net_exposure_intent"] == "hold"
    assert all("未取得主辦方" in n["reason"] for n in plan["no_trade_decisions"])


def test_reasoning_follows_factor_direction(tmp_path):
    """#56：方向性因子多數為負時不得寫「符合高動能」；反方證據取該檔最弱的因子，不能整批同一句模板。"""
    import re
    targets = {t: (0.085 if i < 10 else 0.009) for i, t in enumerate(TICKERS[:22])}
    c = ctx({}, targets)
    for i, t in enumerate(TICKERS):
        c.facts[t] = {"mom_60_20_pct": (-1) ** i * (3 + i), "ret_5_pct": 2.0 - i * 0.3, "rv_20_pct": 3.0 + i * 0.1,
                      "turn_ratio": 0.8 + (i % 4) * 0.15, "inst_20_pct": (-1) ** (i // 2) * (1 + i % 5),
                      "rev_yoy_3m": 20.0 - i * 2}
    weak = TICKERS[21]
    c.facts[weak] = {"mom_60_20_pct": -8.3, "rv_20_pct": 4.0, "turn_ratio": 0.7, "inst_20_pct": -8.1, "rev_yoy_3m": -4.2}
    plan = check(c, tmp_path)
    inf = {i["conclusion"].split()[0]: i for i in plan["inferences"] if " BUY " in i["conclusion"]}
    assert "高動能成長股" not in inf[weak]["logic"] and "波動排名" in inf[weak]["logic"]
    for t, i in inf.items():
        pos = sum(c.facts[t][k] > thr for k, thr in (("mom_60_20_pct", 0), ("rev_yoy_3m", 0), ("inst_20_pct", 0),
                                                       ("turn_ratio", 1)))
        if "符合本 ETF" in i["logic"]:
            assert pos >= 3 and c.facts[t]["mom_60_20_pct"] > 0, (t, i["logic"])
    counters = [i["counter_evidence"] for i in inf.values()]
    shapes = {re.sub(r"[-+]?\d+(\.\d+)?", "#", x) for x in counters}
    assert len(shapes) >= 4, shapes
    from collections import Counter
    assert max(Counter(re.sub(r"[-+]?\d+(\.\d+)?", "#", x) for x in counters).values()) <= len(counters) // 2
    assert not any("近 5 日漲跌" in x for x in counters)
    assert all("。。" not in i["logic"] for i in plan["inferences"])
