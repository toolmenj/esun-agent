"""每日抓取重大訊息與處置股，落盤到 data/news/（排程每天跑，可重複執行）。

    python -m core.data.collect                                   # 今天（連同昨天的頁面補齊）
    python -m core.data.collect --start 2026-09-01 --end 2026-10-15   # 回補

- 重訊：每個日曆日都抓（週五晚上的重訊在週六的頁面）。頁面在當日結束後才算完整，
  完整的日子重跑時略過，所以回補中斷後重跑即可續抓
- t05st02 有任何一天失敗時，改抓 OpenAPI 備援（只有前一日）
- 處置股：每次重抓近 7 天，每段查詢原樣存一檔
- 有任何失敗時結束碼為 1，給排程判斷是否告警
"""

import argparse
import sys
from datetime import date, datetime, timedelta

from core.data import disposition, mops
from core.data.http import now_ts
from core.store import news as store

DISPOSITION_LOOKBACK = 6


def _complete(rec: dict | None) -> bool:
    """頁面在查詢日結束後抓的，才包含當天全部訊息。"""
    return bool(rec) and rec["fetched_at"][:10] > rec["query_date"]


def collect_mops(start: date, end: date, root=store.NEWS, log=print) -> list[str]:
    errors = []
    d = start
    while d <= end:
        old = store.read("mops", d, root)
        if _complete(old):
            d += timedelta(days=1)
            continue
        try:
            rec = mops.fetch_material_news(d)
        except RuntimeError as exc:
            errors.append(f"重訊 {d}：{exc}")
            log(f"重訊 {d} 失敗，下次重跑再補：{exc}")
        else:
            store.save("mops", d, rec, root)
            n = sum(it["ticker"] in store.universe() for it in rec["items"])
            log(f"重訊 {d}：全市場 {len(rec['items'])} 則，150 檔 {n} 則")
        d += timedelta(days=1)
    return errors


def collect_openapi(root=store.NEWS, log=print) -> list[str]:
    try:
        rec = mops.fetch_material_news_openapi()
    except RuntimeError as exc:
        log(f"OpenAPI 備援也失敗：{exc}")
        return [f"重訊 OpenAPI：{exc}"]
    days = sorted({it["date"] for it in rec["items"]})
    for d in days:
        store.save("mops_openapi", d, {**rec, "query_date": d,
                                       "items": [it for it in rec["items"] if it["date"] == d]}, root)
    log(f"OpenAPI 備援：{len(rec['items'])} 則（發言日期 {', '.join(days) or '無'}）")
    return []


def collect_disposition(start: date, end: date, root=store.NEWS, log=print) -> list[str]:
    """以 7 天為一段查詢，每段原樣存成一檔（檔名為該段最後一天）。

    交易所回傳的是「處置期間與查詢區間重疊」的全部公告，會包含區間前就公布的；
    讀取時再依公布日期過濾，所以這裡不拆檔。
    """
    errors = []
    lo = start
    while lo <= end:
        hi = min(lo + timedelta(days=DISPOSITION_LOOKBACK), end)
        try:
            fetched = now_ts()
            items = disposition.fetch_disposition(lo, hi)
        except RuntimeError as exc:
            errors.append(f"處置股 {lo}～{hi}：{exc}")
            log(f"處置股 {lo}～{hi} 失敗：{exc}")
        else:
            store.save("disposition", hi, {"source": "twse+tpex", "query_date": hi.isoformat(),
                                           "query_start": lo.isoformat(), "fetched_at": fetched,
                                           "items": items}, root)
            n = sum(it["ticker"] in store.universe() for it in items)
            log(f"處置股 {lo}～{hi}：{len(items)} 筆，150 檔 {n} 筆")
        lo = hi + timedelta(days=1)
    return errors


def run(start: date, end: date, root=store.NEWS, log=print) -> list[str]:
    errors = collect_mops(start - timedelta(days=1), end, root, log)
    if errors:
        errors += collect_openapi(root, log)
    errors += collect_disposition(start - timedelta(days=DISPOSITION_LOOKBACK), end, root, log)
    return errors


def main(argv=None):
    today = datetime.now().astimezone().date()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--start", type=date.fromisoformat, default=today)
    ap.add_argument("--end", type=date.fromisoformat, default=today)
    args = ap.parse_args(argv)
    if args.end > today:
        ap.error("--end 不可晚於今天")
    errors = run(args.start, args.end)
    if errors:
        print(f"完成，但有 {len(errors)} 項失敗：", *errors, sep="\n  ", file=sys.stderr)
        return 1
    print("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
