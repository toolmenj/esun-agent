"""公開資訊觀測站：月營收、財報、重大訊息。authority='mops'

⚠️ 重訊 API 只給當日，沒有歷史 — 排程必須立刻開跑，晚一天就永久少一天
"""

def fetch_material_news(date):
    raise NotImplementedError

def fetch_monthly_revenue(year, month):
    raise NotImplementedError

