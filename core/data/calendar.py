"""台股交易日曆：TWSE 官方「市場開休市日期」，判斷明天要不要產出 D-Plan。authority='twse'

    from core.data import calendar
    calendar.is_trading_day(date(2026, 10, 26))      # False：光復節補假
    calendar.next_trading_day(date(2026, 10, 23))    # 2026-10-27

注意（2026 實測）：
- 表上同時列了「開始交易日」「最後交易日」這類**有交易**的日子，不能把表上每一天都當休市
- 颱風假等臨時休市不會出現在表上（例：2026-07-10）。日曆說要交易、實際卻休市時，
  照常產出的 D-Plan 只是用不到；隔天以最後一個有行情的交易日為基準，不影響正確性
- 表只涵蓋當年度（民國年）；跨年時次年的表要等交易所公布
"""

import json
from datetime import date, timedelta
from pathlib import Path

from core.data.http import get_json, now_ts, roc_date

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data" / "calendar"
HOLIDAYS = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
REFRESH_DAYS = 7
TRADING_NAMES = ("開始交易", "最後交易")      # 表上這些日子照常交易


class CalendarError(RuntimeError):
    pass


def parse_holidays(rows: list[dict]) -> list[str]:
    """休市日（ISO 日期，含週末的假日；呼叫端另外判斷週末）。"""
    out = set()
    for r in rows:
        if any(k in r.get("Name", "") for k in TRADING_NAMES):
            continue
        out.add(roc_date(r["Date"]))
    return sorted(out)


def _cache_path(year: int, root=CACHE) -> Path:
    return Path(root) / f"holidays_{year}.json"


def closed_days(year: int, root=CACHE, fetch=None) -> set[str]:
    """該年休市日。快取超過 REFRESH_DAYS 天就重抓；抓不到時用舊快取；完全沒有資料才拋錯。"""
    path = _cache_path(year, root)
    cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    fresh = cached and date.fromisoformat(cached["fetched_at"][:10]) >= date.fromisoformat(now_ts()[:10]) - timedelta(days=REFRESH_DAYS)
    if not fresh:
        try:
            rows = (fetch or (lambda: get_json(HOLIDAYS)))()
            days = [d for d in parse_holidays(rows) if d.startswith(str(year))]
            if not days:
                raise CalendarError(f"休市表沒有 {year} 年的資料")
            cached = {"year": year, "source": HOLIDAYS, "fetched_at": now_ts(), "closed": days}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(cached, ensure_ascii=False, indent=1), encoding="utf-8")
        except (RuntimeError, KeyError, ValueError) as exc:
            if cached is None:
                raise CalendarError(f"取不到 {year} 年交易日曆，也沒有快取：{exc}") from exc
    return set(cached["closed"])


def is_trading_day(d: date, root=CACHE, fetch=None) -> bool:
    return d.weekday() < 5 and d.isoformat() not in closed_days(d.year, root, fetch)


def next_trading_day(d: date, root=CACHE, fetch=None) -> date:
    """d 之後（不含 d）的第一個交易日。"""
    for i in range(1, 30):
        n = d + timedelta(days=i)
        if is_trading_day(n, root, fetch):
            return n
    raise CalendarError(f"{d} 之後 30 天內沒有交易日，日曆資料可能有誤")


def trading_days(start: date, end: date, root=CACHE, fetch=None) -> list[date]:
    out, d = [], start
    while d <= end:
        if is_trading_day(d, root, fetch):
            out.append(d)
        d += timedelta(days=1)
    return out
