"""主題產業占比：科技類對照、占比計算、低於下限時換股。"""
from core.portfolio import theme


def test_industry_file_covers_universe():
    assert "2330" in theme.tech_set() and "2881" not in theme.tech_set()   # 台積電科技、富邦金非科技


def test_tech_share_and_enforce():
    w = {"2330": 0.3, "2454": 0.2, "2881": 0.25, "2882": 0.25}           # 科技 50%
    assert abs(theme.tech_share(w) - 0.5) < 1e-9
    ranked = ["2330", "2454", "2881", "2882", "2303", "3037"]
    fixed, swaps, share = theme.enforce_min_tech(w, ranked, min_share=0.6)
    assert share >= 0.6 and swaps[0] == ("2882", "2303")                  # 換掉排名最後的非科技股
    assert abs(sum(fixed.values()) - 1.0) < 1e-9
