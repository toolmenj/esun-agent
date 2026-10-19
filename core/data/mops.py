"""公開資訊觀測站：重大訊息、月營收。authority='mops'

重大訊息有兩個來源（2026-10 實測）：

  主要  mopsov「公司當日重大訊息之詳細內容」ajax_t05st02
        可查任一日期，含說明全文；某日的頁面包含「前一日 17:30 以後」到當日的訊息，
        所以週五晚上的重訊出現在週六的頁面——每個日曆日都要抓，不能只抓交易日
  備援  TWSE / TPEx OpenAPI 每日重大訊息（t187ap04_L、mopsfin_t187ap04_O）
        含全文，但只給前一日，主要來源掛掉時用

每則重訊的 url 是 mopsov 的單則明細頁（co_id + 發言日期 + 時間 + 序號），
可直接開啟查證，也讓 D-Plan 組裝時每則證據各自成為一個 source（build.py 以 url 去重）。
"""

import re
from datetime import date
from html.parser import HTMLParser

from core.contracts import NewsItem
from core.data.http import get_json, hms, now_ts, post_text, roc_date

T05ST02 = "https://mopsov.twse.com.tw/mops/web/ajax_t05st02"
DETAIL = ("https://mopsov.twse.com.tw/mops/web/ajax_t05st01?firstin=1&off=1&step=2"
          "&TYPEK={market}&co_id={ticker}&spoke_date={ymd}&spoke_time={hms}&seq_no={seq}")
OPENAPI = {
    "sii": "https://openapi.twse.com.tw/v1/opendata/t187ap04_L",
    "otc": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O",
}

# t05st02 每一列一個 form，隱藏欄位 h{列號}{0-8}：
FIELDS = {"0": "name", "1": "ticker", "2": "ymd", "3": "time", "4": "subject",
          "5": "seq_no", "6": "clause", "7": "fact_ymd", "8": "body"}


class _T05st02Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self._cur = [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._cur = {}
        elif tag == "input" and self._cur is not None:
            name = a.get("name") or ""
            if re.fullmatch(r"h\d+", name):
                self._cur[FIELDS.get(name[-1], name)] = a.get("value") or ""
            m = re.search(r'TYPEK\.value="(\w+)"', a.get("onclick") or "")
            if m:
                self._cur["market"] = m.group(1)

    def handle_endtag(self, tag):
        if tag == "form" and self._cur is not None:
            if self._cur.get("ticker"):
                self.rows.append(self._cur)
            self._cur = None


def _subject(s: str) -> str:
    """主旨在原始資料裡常被硬換行（例如「公開」與「發行」被拆成兩行），接回一行。"""
    return re.sub(r"\s*[\r\n]+\s*", "", s or "").strip()


def _ymd(s: str) -> str:
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def parse_t05st02(html: str) -> list[dict]:
    """解析 t05st02 頁面。頁面不是重訊列表（被擋、改版）時拋錯，不回傳空清單假裝沒有重訊。"""
    if "公司當日重大訊息" not in html:
        raise RuntimeError("t05st02 回應不是重大訊息頁（可能被暫時封鎖或改版）")
    p = _T05st02Parser()
    p.feed(html)
    items = []
    for r in p.rows:
        items.append({
            "market": r.get("market", ""),
            "ticker": r["ticker"].strip(),
            "name": r.get("name", "").strip(),
            "date": _ymd(r["ymd"]),
            "time": hms(r["time"]),
            "seq_no": r.get("seq_no", "").strip() or None,
            "clause": r.get("clause", "").strip(),
            "fact_date": _ymd(r["fact_ymd"]) if len(r.get("fact_ymd", "")) == 8 else None,
            "subject": _subject(r.get("subject", "")),
            "body": r.get("body", "").strip(),
        })
    return items


def fetch_material_news(d: date) -> dict:
    """抓 d 當天頁面的全部重訊（全市場，不限 150 檔），回傳原始紀錄。"""
    form = {"encodeURIComponent": 1, "step": 0, "firstin": 1, "off": 1, "TYPEK": "all",
            "year": d.year - 1911, "month": d.month, "day": d.day}
    fetched = now_ts()
    items = parse_t05st02(post_text(T05ST02, form))
    return {"source": "t05st02", "query_date": d.isoformat(), "fetched_at": fetched, "items": items}


def parse_openapi(rows: list[dict], market: str) -> list[dict]:
    items = []
    for r in rows:
        r = {k.strip(): v for k, v in r.items()}
        clause = re.sub(r"\D", "", r.get("符合條款", ""))
        fact = r.get("事實發生日", "").strip()
        items.append({
            "market": market,
            "ticker": (r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip(),
            "name": (r.get("公司名稱") or r.get("CompanyName") or "").strip(),
            "date": roc_date(r["發言日期"]),
            "time": hms(r["發言時間"]),
            "seq_no": None,
            "clause": clause,
            "fact_date": roc_date(fact) if fact else None,
            "subject": _subject(r.get("主旨")),
            "body": (r.get("說明") or "").replace("\r\n", "\n").strip(),
        })
    return items


def fetch_material_news_openapi() -> dict:
    """備援：OpenAPI 只給前一日的重訊。"""
    fetched = now_ts()
    items = []
    for market, url in OPENAPI.items():
        items += parse_openapi(get_json(url), market)
    return {"source": "openapi", "query_date": None, "fetched_at": fetched, "items": items}


def news_key(it: dict) -> tuple:
    """同一則重訊在兩個來源、相鄰兩天的頁面都可能出現，以此去重。"""
    return it["ticker"], it["date"], it["time"], re.sub(r"\s+", "", it["subject"])


def detail_url(it: dict) -> str:
    return DETAIL.format(market=it["market"] or "all", ticker=it["ticker"], ymd=it["date"].replace("-", ""),
                         hms=it["time"].replace(":", ""), seq=it["seq_no"] or "")


def to_news_item(it: dict, fetched_at: str) -> NewsItem:
    head = f"符合條款：第{it['clause']}款" if it["clause"] else ""
    if it["fact_date"]:
        head += ("；" if head else "") + f"事實發生日：{it['fact_date']}"
    return NewsItem(
        title=f"{it['name']}（{it['ticker']}）重大訊息：{it['subject']}",
        url=detail_url(it),
        authority="mops",
        published_at=f"{it['date']}T{it['time']}+08:00",
        fetched_at=fetched_at,
        body=(head + "\n" + it["body"].replace("\r\n", "\n")).strip(),
        tickers=[it["ticker"]],
    )


def fetch_monthly_revenue(year, month):
    raise NotImplementedError
