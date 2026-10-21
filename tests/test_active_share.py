"""Active Share：官方口徑（前 15 大聯集、原始權重）、官方範例、自動換掉重疊持股。合成資料，不需網路。"""
import pytest

from core.portfolio.active_share import TOP_N, _code, active_share, check, enforce

BENCH = {"ETF_A": {"as_of": "2026-10-14", "top15": {"1001": 0.10, "1002": 0.08, "1003": 0.06, "TSLA.US": 0.05}},
         "ETF_B": {"as_of": "2026-10-14", "top15": {"2001": 0.10}}}


def test_code_parsing():
    assert _code("台積電(2330.TW)") == "2330" and _code("Tesla(TSLA.US)") == "TSLA.US"


def test_official_example():
    # 官方問答 10/13：A（台積電 20%、聯發科 10%、台光電 8%）vs B（台積電 18%、聯發科 9%、欣興 9%）→ 10%
    a = {"2330": 0.20, "2454": 0.10, "2383": 0.08}
    b = {"2330": 0.18, "2454": 0.09, "3037": 0.09}
    assert active_share(a, b) == pytest.approx(0.10)


def test_formula_no_overlap_uses_raw_weights():
    ours = {"9001": 0.09, "9002": 0.09}
    # ½ × (0.09 + 0.09 + 0.10 + 0.08 + 0.06 + 0.05)：不重新標準化，海外股我方權重 0
    assert active_share(ours, BENCH["ETF_A"]["top15"]) == pytest.approx(0.235)


def test_only_our_top15_counts():
    ours = {f"9{i:03d}": 0.05 - i * 0.001 for i in range(20)}           # 20 檔，第 16 名以後不比較
    bench = {"9019": 0.05}
    assert active_share(ours, bench) == pytest.approx(0.5 * (sum(sorted(ours.values(), reverse=True)[:TOP_N]) + 0.05))


def test_identical_portfolio_is_zero():
    b = {"1001": 0.5, "1002": 0.5}
    assert active_share(b, b) == 0


def test_check_reports_worst_etf():
    ours = {"1001": 0.10, "1002": 0.08, "1003": 0.06, "9001": 0.05}
    r = check(ours, BENCH)
    assert r["worst_etf"] == "ETF_A" and r["min"] < 0.15 and r["our_top15"][0] == "1001"


def test_enforce_swaps_out_overlap_until_safe():
    # 極端情境：前 15 大（各 5.8%）有 12 檔與 ETF_A 前 15 大重疊
    overlap = [f"10{i:02d}" for i in range(12)]
    ours = {**{t: 0.058 for t in overlap}, "9000": 0.058, "9001": 0.058, "9002": 0.058}
    bench = {"ETF_A": {"top15": {t: 0.06 for t in overlap}}, "ETF_B": {"top15": {"2001": 0.10}}}
    assert check(ours, bench)["min"] < 0.15
    ranked = list(ours) + ["2001"] + [f"91{i:02d}" for i in range(15)]
    fixed, swaps, result = enforce(ours, ranked, bench, threshold=0.20)
    assert result["min"] >= 0.20
    assert all(o in overlap for o, _ in swaps)
    assert all(i.startswith("91") for _, i in swaps)                         # 換入的不在任何 ETF 前 15 大
    assert sum(fixed.values()) == pytest.approx(sum(ours.values()))
