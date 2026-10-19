"""資料層共用的 HTTP 與日期工具。

TWSE / TPEx / MOPS 對密集請求會暫時封鎖 IP：每次請求後停 PAUSE 秒，失敗退避重試 3 次。
"""

import time
from datetime import date, datetime

import requests

UA = {"User-Agent": "Mozilla/5.0"}
PAUSE = 2.5


def _request(method, url, *, data=None, timeout=30, missing_ok=False):
    last = None
    for attempt in range(3):
        try:
            r = requests.request(method, url, data=data, headers=UA, timeout=timeout)
            if missing_ok and r.status_code == 404:
                time.sleep(PAUSE)
                return None
            r.raise_for_status()
            time.sleep(PAUSE)
            return r
        except requests.RequestException as exc:
            last = exc
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"抓取失敗：{method} {url}：{last}")


def get_json(url):
    try:
        return _request("GET", url).json()
    except ValueError as exc:
        raise RuntimeError(f"回應不是 JSON：{url}") from exc


def post_text(url, data):
    r = _request("POST", url, data=data, timeout=60)
    r.encoding = "utf-8"
    return r.text


def get_bytes(url):
    """取原始位元組（MOPS 月營收頁是 Big5）；404 表示該頁不存在，回傳 None。"""
    r = _request("GET", url, timeout=60, missing_ok=True)
    return None if r is None else r.content


def num(s):
    """'1,234.5' → 1234.5；'--'、空白（當日無成交）→ None。"""
    s = str(s).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def now_ts():
    """抓取時間，台北時間 ISO 格式。"""
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S+08:00")


def roc_date(s: str) -> str:
    """民國日期 → ISO。接受 '1151015'、'115/10/15'、'115年10月15日'。"""
    s = s.strip().replace("年", "/").replace("月", "/").replace("日", "")
    if "/" in s:
        y, m, d = (int(x) for x in s.split("/"))
    else:
        y, m, d = int(s[:-4]), int(s[-4:-2]), int(s[-2:])
    return date(y + 1911, m, d).isoformat()


def hms(s: str) -> str:
    """'64428' / '064428' / '06:44:28' → '06:44:28'。"""
    s = s.strip().replace(":", "").zfill(6)
    return f"{s[:2]}:{s[2:4]}:{s[4:]}"
