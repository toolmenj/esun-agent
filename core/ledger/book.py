"""帳本計算：現金推算、淨值、沒有資料包時的可能持股。成交價 = 當日成交均價，手續費 0.1425%、賣出證交稅 0.3%。

⚠️ 持股基準一律以主辦方資料包為準，不可自行推算（超賣 → 整份拒收 C13）。
   這裡只推算現金（與資料包對帳），以及沒有資料包時「可能持有」的部位（當天零交易，只用來寫續抱決策）。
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
    缺成交均價就無法推算（丟 KeyError），呼叫端改用資料包現金並告警。"""
    cash = prev_cash
    for t, n in fills(before, after).items():
        amount = abs(n) * vwap[t]
        cash += -amount * (1 + FEE) if n > 0 else amount * (1 - FEE - TAX)
    return cash


def nav(holdings: dict[str, int], cash: float, price: dict[str, float]) -> float:
    return cash + sum(n * price[t] for t, n in holdings.items())


def possible(holdings: dict[str, int], cash: float, orders: list[dict], price: dict[str, float]):
    """沒有資料包時，前一筆帳之後的委託不知道有沒有成交：持股假設賣單全沒成交、買單全成交 → 每一檔可能持有的部位
    都列出（續抱決策才不會漏掉）；現金假設買單全成交、賣單全沒成交 → 下界。price 用來估買單金額（取前收）。"""
    h = dict(holdings)
    for o in orders:
        if o["side"] == "BUY":
            h[o["ticker"]] = h.get(o["ticker"], 0) + o["shares"]
            cash -= o["shares"] * price.get(o["ticker"], 0) * (1 + FEE)
    return h, cash
