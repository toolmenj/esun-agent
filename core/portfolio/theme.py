"""主題產業占比（撰寫指南自我檢查 #5）：說明書宣告「以科技成長股為主，不限產業」，主辦方以主題產業占比檢核一致性。

科技類＝rules/prospectus.yaml industry_anchor.sectors 的電子類 8 產業；150 檔對照在 rules/industry.yaml。
下限 MIN_TECH（預設 60%）：低於下限時，把排名最後的非科技持股換成排名最前、尚未持有的科技股（沿用原權重）。
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
INDUSTRY = ROOT / "rules" / "industry.yaml"
MIN_TECH = 0.60

_tech = None


def tech_set() -> set[str]:
    global _tech
    if _tech is None:
        rows = yaml.safe_load(INDUSTRY.read_text(encoding="utf-8"))["tickers"]
        _tech = {r["ticker"] for r in rows if r["tech"]}
    return _tech


def tech_share(weights: dict[str, float]) -> float:
    """持股中科技類的權重占比（以股票部位為分母，不含現金）。"""
    total = sum(w for w in weights.values() if w > 0)
    return sum(w for t, w in weights.items() if w > 0 and t in tech_set()) / total if total else 0.0


def enforce_min_tech(weights: dict[str, float], ranked: list[str], min_share: float = MIN_TECH,
                     max_swaps: int = 10) -> tuple[dict[str, float], list[tuple[str, str]], float]:
    """回傳 (新權重, 換股清單 [(換出, 換入)], 換後科技占比)。"""
    w, swaps, tech = dict(weights), [], tech_set()
    order = {t: i for i, t in enumerate(ranked)}
    while tech_share(w) < min_share and len(swaps) < max_swaps:
        non_tech = [t for t in w if w[t] > 0 and t not in tech]
        cand = next((t for t in ranked if t in tech and t not in w), None)
        if not non_tech or cand is None:
            break
        out = max(non_tech, key=lambda t: order.get(t, len(order)))      # 排名最後的非科技股
        w[cand] = w.pop(out)
        swaps.append((out, cand))
    return w, swaps, tech_share(w)
