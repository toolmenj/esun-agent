"""處置股（上市 TWSE、上櫃 TPEx）→ NewsItem，供 LLM 事件否決的 disposition 類別使用。

公告只有公布日期、沒有時間。交易所在收盤後公布，published_at 一律記為公布日 18:00，
寧可晚用不可早用：回放時盤前（07:30）的執行看不到當天傍晚才公布的處置。
"""

from datetime import date

from core.contracts import NewsItem
from core.data import tpex, twse

PUBLISHED_TIME = "18:00:00"


def fetch_disposition(start: date, end: date) -> list[dict]:
    return twse.fetch_disposition(start, end) + tpex.fetch_disposition(start, end)


def detail_url(it: dict) -> str:
    """查詢當天公告的 API 網址；#代號 讓同日多檔各自成為一個 source（build.py 以 url 去重）。"""
    ymd = it["date"].replace("-", "")
    if it["market"] == "twse":
        url = twse.PUNISH.format(start=ymd, end=ymd)
    else:
        slash = it["date"].replace("-", "/")
        url = tpex.DISPOSAL.format(start=slash, end=slash)
    return f"{url}#{it['ticker']}"


def to_news_item(it: dict, fetched_at: str) -> NewsItem:
    market = "上市" if it["market"] == "twse" else "上櫃"
    lines = [f"處置期間：{it['period']}", f"處置原因：{it['reason']}", f"處置措施：{it['measure']}"]
    if it["content"]:
        lines.append(it["content"])
    return NewsItem(
        title=f"{it['name']}（{it['ticker']}）列為處置股票（{market}，{it['measure']}，{it['period']}）",
        url=detail_url(it),
        authority=it["market"],
        published_at=f"{it['date']}T{PUBLISHED_TIME}+08:00",
        fetched_at=fetched_at,
        body="\n".join(lines),
        tickers=[it["ticker"]],
    )
