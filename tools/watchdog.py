"""GitHub 上的交易日巡檢：不在執行機上跑，執行機斷網、當機時照樣能告警。

    python tools/watchdog.py            # .github/workflows/watchdog.yml 在交易日 07:45、08:25（台北）執行
    python tools/watchdog.py --date 2026-10-28

只看 main 上的檔案（執行機每天 push 的 logs/runs/<日期>/）：
- 沒有 SUBMIT.json：執行機沒產出，或產出後 push 不上來（斷網）
- 有 SUBMIT.json 但沒有對應 hash 的上傳紀錄（submissions.jsonl）：還沒上傳，或上傳後紀錄 push 不上來
有問題就推播 Telegram（TELEGRAM_BOT_TOKEN／TELEGRAM_CHAT_ID 放 GitHub Secrets），並以結束碼 1 結束，
讓 workflow 失敗、GitHub 另外寄信——Telegram 送不出去時還有第二條路。
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.data import calendar  # noqa: E402
from core.ops import clock, notify  # noqa: E402

RUNS = ROOT / "logs" / "runs"
SETTINGS = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
CONTEST = (SETTINGS["contest"]["start_date"], SETTINGS["contest"]["end_date"])


def is_trading_day(d: date, cal_root=None) -> tuple[bool, str]:
    """(是否交易日, 備註)。GitHub 上沒有日曆快取，抓不到官方休市表時寧可當交易日檢查（誤報好過漏報）。"""
    try:
        kw = {} if cal_root is None else {"root": cal_root}
        return calendar.is_trading_day(d, **kw), ""
    except calendar.CalendarError as exc:
        return d.weekday() < 5, f"（交易日曆取不到，以平日判斷：{exc}）"


def check(t: str, runs=RUNS) -> str | None:
    """t 當天的問題；沒問題回傳 None。"""
    day = Path(runs) / t
    p = day / "SUBMIT.json"
    if not p.exists():
        return f"main 上沒有 {t} 的 SUBMIT.json：執行機沒有產出，或斷網 push 不上來"
    ptr = json.loads(p.read_text(encoding="utf-8"))
    s = day / "submissions.jsonl"
    recs = [json.loads(x) for x in s.read_text(encoding="utf-8").splitlines() if x.strip()] if s.exists() else []
    if not any(r.get("sha256") == ptr["sha256"] for r in recs):
        return (f"{t} 指定的版本 {ptr['version']}（{ptr['file']}）在 main 上沒有上傳紀錄：還沒上傳，或執行機斷網紀錄 push 不上來")
    return None


def main(argv=None, runs=RUNS, cal_root=None, send=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="檢查的交易日（預設今天，台北時間）")
    args = ap.parse_args(argv)
    d = date.fromisoformat(args.date) if args.date else clock.today()
    t = d.isoformat()
    if not CONTEST[0] <= t <= CONTEST[1]:
        print(f"{t} 不在初賽期間，不檢查")
        return 0
    trading, note = is_trading_day(d, cal_root)
    if not trading:
        print(f"{t} 休市，不檢查")
        return 0
    problem = check(t, runs)
    if problem is None:
        print(f"{t} 已產出並有上傳紀錄")
        return 0
    msg = (f"🚨［GitHub 巡檢 {clock.now():%H:%M}］{problem}{note}\n"
           f"08:55 截止。請立即：①確認執行機與網路（bash deploy/status.sh）②照 workflow/submit_sop.md 手動上傳 "
           f"③在執行機執行 python -m core.dplan.submit {t} --record")
    print(msg)
    (send or notify.send)(msg)
    return 1


if __name__ == "__main__":
    sys.exit(main())
