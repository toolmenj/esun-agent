"""自行記帳：NAV、現金、持股成本。成交價=當日成交均價，手續費 0.1425%、賣出證交稅 0.3%

⚠️ 持股基準一律以 GET /api/portfolio/holdings/ 為準，不可自行推算（超賣 → 整份拒收 C13）
"""

def update_after_fill(date):
    raise NotImplementedError

def current_nav(date):
    raise NotImplementedError

