"""Active Share：公式、兩種權重口徑取較低者、自動換掉重疊持股。合成資料，不需網路。"""
import pytest

from core.portfolio.active_share import _code, active_share, check, enforce

BENCH = {"ETF_A": {"as_of": "2026-10-14", "top10": {"1001": 0.10, "1002": 0.08, "1003": 0.06, "TSLA.US": 0.05}},
         "ETF_B": {"as_of": "2026-10-14", "top10": {"2001": 0.10}}}


def test_code_parsing():
    assert _code("台積電(2330.TW)") == "2330" and _code("Tesla(TSLA.US)") == "TSLA.US"


def test_formula_no_overlap_raw():
    ours = {"9001": 0.09, "9002": 0.09}
    # ½ × (0.09 + 0.09 + 0.10 + 0.08 + 0.06 + 0.05)
    assert active_share(ours, BENCH["ETF_A"]["top10"], False) == pytest.approx(0.235)
    assert active_share(ours, BENCH["ETF_A"]["top10"], True) == pytest.approx(1.0)


def test_identical_portfolio_is_zero():
    b = {"1001": 0.5, "1002": 0.5}
    assert active_share(b, b, False) == 0 and active_share(b, b, True) == 0


def test_check_takes_lower_of_two_and_worst_etf():
    ours = {"1001": 0.10, "1002": 0.08, "1003": 0.06, "9001": 0.05}
    r = check(ours, BENCH)
    assert r["worst_etf"] == "ETF_A" and r["min"] < 0.2


def test_enforce_swaps_out_overlap_until_safe():
    # 極端情境：前 10 大（核心 10 檔各 8.6%）有 8 檔與 ETF_A 前 10 大重疊
    overlap = [f"10{i:02d}" for i in range(8)]
    ours = {**{t: 0.086 for t in overlap}, "9000": 0.086, "9001": 0.086}
    bench = {"ETF_A": {"top10": {t: 0.09 for t in overlap}}, "ETF_B": {"top10": {"2001": 0.10}}}
    assert check(ours, bench)["min"] < 0.20
    ranked = list(ours) + ["2001"] + [f"91{i:02d}" for i in range(10)]
    fixed, swaps, result = enforce(ours, ranked, bench, threshold=0.25)
    assert result["min"] >= 0.25
    assert all(o in overlap for o, _ in swaps)
    assert all(i.startswith("91") for _, i in swaps)                         # 換入的不在任何 ETF 前 10 大
    assert sum(fixed.values()) == pytest.approx(sum(ours.values()))
