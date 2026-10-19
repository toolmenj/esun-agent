"""帳本計算：現金推算、淨值、API 失效時的保守持股。成交價 = 當日成交均價，手續費 0.1425%、賣出證交稅 0.3%。

⚠️ 持股基準一律以 GET /api/portfolio/holdings/ 為準，不可自行推算（超賣 → 整份拒收 C13）。
   這裡只推算 API 沒給的現金，以及 API 失效時「一定不會超賣」的保守持股。
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
_trading = yaml.safe_load((ROOT / "rules" / "compliance.yaml").read_text(encoding="utf-8"))["trading"]
FEE, TAX = _trading["fee_rate"], _trading["tax_rate"]


def fills(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    """兩次結算之間的成交股數（正 = 買進，負 = 賣出）。"""
    out = {t: after.get(t, 0) - before.get(t, 0) for t in set(before) | set(after)}
    return {t: n for t, n in out.items() if n}


def derive_cash(prev_cash: float, before: dict[str, int], after: dict[str, int], vwap: dict[str, float]) -> float:
    """依結算推算現金：持股變動 × 當日成交均價，買進加手續費、賣出扣手續費與證交稅。
    缺成交均價就無法推算（丟 KeyError），呼叫端要改用 API 現金或告警。"""
    cash = prev_cash
    for t, n in fills(before, after).items():
        amount = abs(n) * vwap[t]
        cash += -amount * (1 + FEE) if n > 0 else amount * (1 - FEE - TAX)
    return cash


def nav(holdings: dict[str, int], cash: float, price: dict[str, float]) -> float:
    return cash + sum(n * price[t] for t, n in holdings.items())


def conservative(holdings: dict[str, int], cash: float, orders: list[dict], price: dict[str, float]):
    """API 失效時的保守帳：假設之後送出的賣單全部成交、買單全部沒成交 → 持股是實際持股的下界
    （賣出量不可能超過實際持有）；現金則假設買單全部成交、賣單全部沒成交 → 現金是下界（不會買超）。
    price 用來估買單金額（取前收即可，委託另留 3% 現金緩衝）。"""
    h = dict(holdings)
    for o in orders:
        if o["side"] == "SELL":
            left = h.get(o["ticker"], 0) - o["shares"]
            if left > 0:
                h[o["ticker"]] = left
            else:
                h.pop(o["ticker"], None)
        else:
            cash -= o["shares"] * price.get(o["ticker"], 0) * (1 + FEE)
    return h, cash
