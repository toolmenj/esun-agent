"""Part A 每日抓取入口：重大訊息、處置股（data/news/）與盤後行情、除權息、月營收（data/market/）。

    python -m core.data.collect                                    # 每日排程：今天，並自動補齊近期缺漏
    python -m core.data.collect --start 2026-01-02 --end 2026-10-16    # 回補
    python -m core.data.collect --only news                        # 只抓重訊與處置股（market 同理）

可重複執行：已完整的資料略過，所以中斷後重跑即可續抓。有任何失敗時結束碼為 1，給排程判斷是否告警。

重訊與處置股
- 每個日曆日都抓（週五晚上的重訊在週六的頁面）；頁面在當日結束後才算完整
- t05st02 有任何一天失敗時，改抓 OpenAPI 備援（只有前一日）
- 處置股：每次重抓近 7 天，每段查詢原樣存一檔

行情、除權息、月營收
- 只抓交易日；當天的行情 17:30 以後才抓（三大法人較晚公布），太早執行就只補到前一日
- 每次自動往前補 MARKET_LOOKBACK 天內缺漏的交易日；休市日留 .closed 標記
- 月營收：公布期間每次都重抓並記下每家公司第一次出現的日期（first_seen，#16），
  過了法定期限次日再抓一次定稿，之後不再重抓
"""

import argparse
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from core.data import disposition, market, mops
from core.data.http import now_ts
from core.data.universe import universe
from core.ops import clock
from core.store import news as store
from core.store import snapshot

DISPOSITION_LOOKBACK = 6
MARKET_LOOKBACK = 14
MARKET_READY = time(17, 30)
REVENUE_MONTHS_BACK = 12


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


def run_news(start: date, end: date, root=store.NEWS, log=print) -> list[str]:
    errors = collect_mops(start - timedelta(days=1), end, root, log)
    if errors:
        errors += collect_openapi(root, log)
    errors += collect_disposition(start - timedelta(days=DISPOSITION_LOOKBACK), end, root, log)
    return errors


# ---------------------------------------------------------------- 行情、除權息、月營收


def collect_days(start: date, end: date, now: datetime, root=snapshot.MARKET, log=print) -> list[str]:
    today = now.date()
    last = today if now.time() >= MARKET_READY else today - timedelta(days=1)
    errors, d = [], start
    while d <= min(end, last):
        if d.weekday() < 5 and not snapshot.is_done(d.isoformat(), root):
            try:
                rec = market.fetch_day(d)
            except RuntimeError as exc:
                errors.append(f"行情 {d}：{exc}")
                log(f"行情 {d} 失敗，下次重跑再補：{exc}")
            else:
                if rec is not None:
                    snapshot.write_snapshot(rec, root)
                    log(f"行情 {d}：{len(rec['quotes'])} 檔、法人 {len(rec['inst_net_shares'])} 檔")
                elif d < today:
                    snapshot.mark_closed(d.isoformat(), root)
                    log(f"行情 {d}：休市")
                else:
                    log(f"行情 {d}：交易所尚無資料（休市或未公布），明天再確認")
        d += timedelta(days=1)
    return errors


def collect_exrights(start: date, end: date, root=snapshot.MARKET, log=print) -> list[str]:
    try:
        new = market.fetch_exrights(start, end)
    except RuntimeError as exc:
        log(f"除權息 {start}～{end} 失敗：{exc}")
        return [f"除權息：{exc}"]
    path = Path(root) / "exrights.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    merged = {(e["date"], e["ticker"]): e for e in old + new}
    snapshot.write_json(path, sorted(merged.values(), key=lambda e: (e["date"], e["ticker"])))
    log(f"除權息 {start}～{end}：{len(new)} 筆（累計 {len(merged)} 筆）")
    return []


def _months(y: int, m: int, until_y: int, until_m: int):
    while (y, m) <= (until_y, until_m):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def _final(rec: dict | None) -> bool:
    """法定期限次日以後抓的才是定稿；研究資料沒有 fetched_at，一律是期限後才抓的。"""
    return bool(rec) and rec.get("fetched_at", "9999")[:10] >= rec["available_from"]


def collect_revenue(start: date, today: date, root=snapshot.MARKET, log=print) -> list[str]:
    """start 所在月份往前 REVENUE_MONTHS_BACK 個月起，到上個月為止，未定稿的月份都抓。"""
    y, m = start.year, start.month - REVENUE_MONTHS_BACK
    while m < 1:
        y, m = y - 1, m + 12
    last_y, last_m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    errors = []
    for yy, mm in _months(y, m, last_y, last_m):
        path = Path(root) / "revenue" / f"{yy}-{mm:02d}.json"
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if _final(old):
            continue
        try:
            fetched = now_ts()
            rec = mops.fetch_monthly_revenue(yy, mm, universe())
        except (RuntimeError, ValueError) as exc:
            errors.append(f"月營收 {yy}-{mm:02d}：{exc}")
            log(f"月營收 {yy}-{mm:02d} 失敗：{exc}")
            continue
        seen = dict((old or {}).get("first_seen", {}))
        day = fetched[:10]
        if day < rec["available_from"]:                     # 公布期間：記下第一次出現的日期
            for t in rec["rows"]:
                seen.setdefault(t, day)
        rec = {**rec, "rows": {**(old or {}).get("rows", {}), **rec["rows"]}, "first_seen": seen, "fetched_at": fetched}
        snapshot.write_json(path, rec)
        state = "定稿" if _final(rec) else f"公布期間，已公布 {len(rec['rows'])} 檔"
        gap = f"；注意：交易所頁面空白 {', '.join(rec['empty_pages'])}" if rec.get("empty_pages") else ""
        log(f"月營收 {yy}-{mm:02d}：{len(rec['rows'])} 檔（{state}）{gap}")
    return errors


def run_market(start: date, end: date, now: datetime, root=snapshot.MARKET, log=print) -> list[str]:
    lo = start - timedelta(days=MARKET_LOOKBACK)
    errors = collect_revenue(start, now.date(), root, log)
    errors += collect_exrights(lo, end, root, log)
    errors += collect_days(lo, end, now, root, log)
    return errors


def main(argv=None):
    now = clock.now()
    today = now.date()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--start", type=date.fromisoformat, default=today)
    ap.add_argument("--end", type=date.fromisoformat, default=today)
    ap.add_argument("--only", choices=("news", "market"), help="只抓其中一類（預設兩類都抓）")
    args = ap.parse_args(argv)
    if args.end > today:
        ap.error("--end 不可晚於今天")
    errors = []
    if args.only != "market":
        errors += run_news(args.start, args.end)
    if args.only != "news":
        errors += run_market(args.start, args.end, now)
    if errors:
        print(f"完成，但有 {len(errors)} 項失敗：", *errors, sep="\n  ", file=sys.stderr)
        return 1
    print("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
