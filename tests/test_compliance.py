"""validator 業務規則（#20）：150 檔、20–30 檔、單檔上限（含加碼／價格波動區分）、現金 0–25%。"""
from core.dplan.validator import SKIP, WARN, check_compliance

NAV = 1_000_000_000


def plan(orders):
    return {"orders": [{"ticker": t, "side": s, "shares": n, "decision_ref": "D1"} for t, s, n in orders]}


def base():
    """22 檔各 4%、現金 12%，價格皆 100。"""
    from core.portfolio.theme import tech_set
    ts = sorted(tech_set())[:22]
    return {t: 400_000 for t in ts}, {t: 100.0 for t in ts}, 0.12 * NAV


def codes(findings):
    return {(f.code, f.level) for f in findings}


def test_clean_portfolio_passes():
    h, px, cash = base()
    assert check_compliance(plan([]), h, NAV, px, cash) == []


def test_count_and_cash():
    h, px, cash = base()
    sells = [(t, "SELL", 400_000) for t in list(h)[:4]]          # 剩 18 檔、現金約 28%
    c = codes(check_compliance(plan(sells), h, NAV, px, cash))
    assert ("C-CNT", WARN) in c and ("C-CASH", WARN) in c


def test_weight_cap_buy_vs_drift():
    h, px, cash = base()
    t = next(iter(h))
    f = check_compliance(plan([(t, "BUY", 700_000)]), h, NAV, px, cash)       # 加碼到 11%
    assert any(x.code == "C-WGT" and "加碼" in x.message for x in f)
    px2 = dict(px, **{t: 300.0})                                               # 價格漲到 12%
    f = check_compliance(plan([]), h, NAV, px2, cash)
    assert any(x.code == "C-WGT" and "價格波動" in x.message for x in f)


def test_2330_cap_is_25pct():
    h, px, cash = base()
    h["2330"], px["2330"] = 200_000, 1000.0                                    # 20%
    assert not any(x.code == "C-WGT" for x in check_compliance(plan([]), h, NAV, px, cash - 0.2 * NAV + 0.1 * NAV))


def test_outside_universe():
    h, px, cash = base()
    h["9999"], px["9999"] = 1000, 100.0
    assert ("C-UNIV", WARN) in codes(check_compliance(plan([]), h, NAV, px, cash))


def test_skip_without_state():
    assert check_compliance(plan([]), None, None, None, None)[0].level == SKIP
