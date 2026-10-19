"""台北時間。全系統的「現在」都從這裡取，不依賴機器或容器的時區設定。

容器預設是 UTC：直接用 datetime.now() 會差 8 小時，17:30 的行情判斷、繳交窗口、
抓取時間戳記全部會錯。台灣沒有日光節約時間，固定 UTC+8 即可（也不需要 tzdata）。
"""

from datetime import date, datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8), "Asia/Taipei")


def now() -> datetime:
    return datetime.now(TPE)


def now_ts() -> str:
    """'2026-10-19T19:45:00+08:00'：D-Plan 與各種紀錄的時間戳記格式。"""
    return now().isoformat(timespec="seconds")


def today() -> date:
    return now().date()
