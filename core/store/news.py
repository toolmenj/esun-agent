"""重大訊息與處置股的落盤與讀取。

原始紀錄（全市場、含抓取時間）一天一個 JSON，放在 data/news/（不進 git）：

    data/news/mops/<YYYYMMDD>.json          t05st02 該日頁面（含前一日 17:30 以後的訊息）
    data/news/mops_openapi/<YYYYMMDD>.json  OpenAPI 備援，檔名為發言日期
    data/news/disposition/<YYYYMMDD>.json   上市＋上櫃處置股，每段查詢（最長 7 天）一檔，檔名為該段最後一天

讀取時才過濾 150 檔、去重並轉成 NewsItem：

    news = load_news("2026-10-09", "2026-10-15")
    build_signals(history, news=news, ...)
"""

import json
import os
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import yaml

from core.contracts import NewsItem
from core.data import disposition, mops

ROOT = Path(__file__).resolve().parents[2]
NEWS = ROOT / "data" / "news"
KINDS = ("mops", "mops_openapi", "disposition")
DISPOSITION_SPAN = 7   # 與 collect 的分段長度一致：某日公布的處置，必定在之後 7 天內的某一檔裡


@lru_cache(maxsize=1)
def universe() -> frozenset[str]:
    data = yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))
    return frozenset(t["ticker"] for t in data["tickers"])


def path_for(kind: str, d: date | str, root=NEWS) -> Path:
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return Path(root) / kind / f"{d:%Y%m%d}.json"


def save(kind: str, d: date | str, record: dict, root=NEWS) -> Path:
    """原子寫入：先寫暫存檔再改名，中斷不會留下半個檔案。"""
    assert kind in KINDS, kind
    path = path_for(kind, d, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def read(kind: str, d: date, root) -> dict | None:
    p = path_for(kind, d, root)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _days(start: date, end: date):
    while start <= end:
        yield start
        start += timedelta(days=1)


def load_news(since: str, until: str, tickers=None, root=NEWS) -> list[NewsItem]:
    """發布日期介於 since～until（含）的重訊與處置股，只留 tickers（預設 150 檔）。

    時點過濾到「日」為止；更細的 as_of（例如盤前 07:30）由使用端依 published_at 判斷，
    event_veto.review 已經會這樣做。
    """
    keep = set(tickers) if tickers is not None else universe()
    lo, hi = date.fromisoformat(since), date.fromisoformat(until)
    out: list[NewsItem] = []

    seen = set()
    # t05st02 先讀（有序號、明細連結較準），OpenAPI 只補缺漏；until 隔天的頁面含 until 當晚 17:30 後的訊息
    sources = [("mops", _days(lo, hi + timedelta(days=1))), ("mops_openapi", _days(lo, hi))]
    for kind, days in sources:
        for d in days:
            rec = read(kind, d, root)
            for it in (rec or {}).get("items", []):
                if it["ticker"] not in keep or not since <= it["date"] <= until:
                    continue
                k = mops.news_key(it)
                if k not in seen:
                    seen.add(k)
                    out.append(mops.to_news_item(it, rec["fetched_at"]))

    seen = set()
    for d in _days(lo, hi + timedelta(days=DISPOSITION_SPAN - 1)):
        rec = read("disposition", d, root)
        for it in (rec or {}).get("items", []):
            k = (it["market"], it["ticker"], it["date"], it["period"])
            if it["ticker"] in keep and since <= it["date"] <= until and k not in seen:
                seen.add(k)
                out.append(disposition.to_news_item(it, rec["fetched_at"]))

    return sorted(out, key=lambda n: (n.published_at, n.url))
