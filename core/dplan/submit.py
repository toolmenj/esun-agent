"""提交前把關、待上傳指標、上傳紀錄。檔名 D-Plan_<team_id>_<trade_date>.json，同日重繳同檔名。

主辦方不提供提交 API，但允許 Agent 自動化操作後台（官方問答 10/17）。流程是**系統指定、自動上傳、人工備援**（#46）：

    1. tools/daily.py 產出並驗證後，呼叫 mark_ready() 寫 logs/runs/<日期>/SUBMIT.json，
       指向「最後一個通過檢查的版本」——人不挑版本（workflow/fallback.yaml：不得在版本間挑選）
    2. upload() 以隊員帳號登入後台，送出與網頁「文件繳交」相同的請求，只上傳那一個檔案，回讀確認後寫上傳紀錄
    3. 自動上傳失敗時推播檔案，人依 workflow/submit_sop.md 上傳，
       再執行 python -m core.dplan.submit <日期> --record 留下上傳紀錄（次數、時間、檔案 hash）

繳交窗口（辦法五(三)）：交易日「前一日 19:30」到「當日 08:55」，以主辦方系統時間為準。
schema 說明另寫 05:00–08:55（待主辦方確認，#10），所以預設上傳時段取兩者交集內的 07:30–08:30。
"""

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import requests
import yaml

from core.data import calendar
from core.dplan.validator import REJECT, WARN, validate
from core.dplan.audit import STATE_FILE, audit_file
from core.ledger import datapack
from core.ops import clock

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "docs" / "official" / "D-Plan.schema.json"
RUNS = ROOT / "logs" / "runs"
DAILY_LIMIT = 25
WINDOW_OPEN = time(19, 30)          # 前一日
WINDOW_CLOSE = time(8, 55)          # 當日
UPLOAD_SLOT = (time(7, 30), time(8, 30))


class UploadError(RuntimeError):
    pass


class ValidationError(UploadError):
    """計畫本身未通過，不能改叫人工上傳同一份檔案。"""


def team_id() -> str:
    return yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["team_id"]


def filename(trade_date: str) -> str:
    return f"D-Plan_{team_id()}_{trade_date}.json"


def window(trade_date: str) -> tuple[datetime, datetime]:
    """(開始, 結束)，台北時間。前一日指日曆上的前一天：週一的窗口從週日 19:30 開始。"""
    d = date.fromisoformat(trade_date)
    return (datetime.combine(d - timedelta(days=1), WINDOW_OPEN, clock.TPE),
            datetime.combine(d, WINDOW_CLOSE, clock.TPE))


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def preflight(path: Path, trade_date: str, *, now: datetime | None = None, cal_root=None) -> tuple[list[str], list[str]]:
    """(擋下的問題, 警告)。重驗後僅 REJECT 阻止提交；WARN/SKIP 記錄並通知。"""
    now = now or clock.now()
    path = Path(path)
    blocks, warns = [], []
    if not path.exists():
        return [f"找不到檔案 {path}"], []
    if path.name != filename(trade_date):
        blocks.append(f"檔名應為 {filename(trade_date)}，實際是 {path.name}")
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return blocks + [f"不是合法 JSON：{exc}"], warns
    if not isinstance(plan, dict):
        return blocks + ["D-Plan 必須是 JSON object"], warns
    if plan.get("team_id") != team_id():
        blocks.append(f"team_id 應為 {team_id()}，實際是 {plan.get('team_id')}")
    if plan.get("trade_date") != trade_date:
        blocks.append(f"trade_date 應為 {trade_date}，實際是 {plan.get('trade_date')}")
    kw = {} if cal_root is None else {"root": cal_root}
    try:
        if not calendar.is_trading_day(date.fromisoformat(trade_date), **kw):
            blocks.append(f"{trade_date} 不是交易日（TWSE 休市表）")
    except calendar.CalendarError as exc:
        warns.append(f"無法確認是否為交易日：{exc}")
    if now >= window(trade_date)[1]:
        blocks.append(f"已過繳交截止時間 {window(trade_date)[1]:%m/%d %H:%M}")
    schema_errors = [f for f in validate(plan, str(SCHEMA), path=str(path)) if f.level == REJECT]
    if schema_errors:
        return blocks + [f"結構檢查 {f.code}：{f.message}" for f in schema_errors], warns
    done = plan["agent_metadata"]["run_completed_at"]
    if done and done > now.isoformat(timespec="seconds"):
        blocks.append(f"run_completed_at {done} 晚於現在（指南：不得晚於實際提交時間）")

    try:
        preceding = calendar.trading_days(date.fromisoformat(trade_date) - timedelta(days=30),
                                         date.fromisoformat(trade_date) - timedelta(days=1), **kw)
        if not preceding:
            warns.append("無法確認前一交易日")
        for f in audit_file(path, expected_as_of=preceding[-1].isoformat() if preceding else None):
            (blocks if f.level == REJECT else warns).append(f"完整重驗 {f.code}[{f.level}]：{f.message}")
    except (OSError, ValueError, KeyError, TypeError, calendar.CalendarError) as exc:
        warns.append(f"缺少或無效的 {STATE_FILE}，未完成完整重驗：{exc}")
    fpath = path.parent / "findings.json"
    if not fpath.exists():
        blocks.append("缺少 findings.json（產出端的完整驗證結果）")
    else:
        try:
            for f in json.loads(fpath.read_text(encoding="utf-8")):
                (blocks if f["level"] == REJECT else warns).append(f"驗證 {f['code']}[{f['level']}]：{f['message']}")
        except (ValueError, KeyError, TypeError) as exc:
            blocks.append(f"findings.json 無效：{exc}")
    return blocks, warns


def mark_ready(path: Path, trade_date: str, version: str, warns: list[str], runs=RUNS) -> Path:
    """寫 SUBMIT.json：今天要上傳的就是這一個檔案。"""
    path = Path(path)
    day = Path(runs) / trade_date
    final = day / path.name
    if path.resolve() != final.resolve():
        final.write_bytes(path.read_bytes())                        # 根目錄放一份同名副本，上傳就拿這個
        for name in (STATE_FILE, "findings.json"):
            source = path.parent / name
            target = final.parent / name
            if source.exists():
                target.write_bytes(source.read_bytes())
            elif target.exists():
                target.unlink()    # 不可沿用另一版的驗證輸入
    ptr = {"trade_date": trade_date, "file": final.name, "version": version, "sha256": sha256(final),
           "prepared_at": clock.now_ts(), "warnings": warns,
           "window": [t.isoformat() for t in window(trade_date)],
           "upload_slot": f"{UPLOAD_SLOT[0]:%H:%M}–{UPLOAD_SLOT[1]:%H:%M}"}
    out = day / "SUBMIT.json"
    out.write_text(json.dumps(ptr, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def ready(trade_date: str, runs=RUNS) -> dict | None:
    p = Path(runs) / trade_date / "SUBMIT.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def submissions(trade_date: str, runs=RUNS) -> list[dict]:
    p = Path(runs) / trade_date / "submissions.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def record_upload(trade_date: str, note: str = "", runs=RUNS, now: datetime | None = None) -> dict:
    """人工上傳後留紀錄。檢查上傳的就是指標指的檔案（hash 相同）、在窗口內、沒超過每日次數。"""
    now = now or clock.now()
    ptr = ready(trade_date, runs)
    if ptr is None:
        raise SystemExit(f"{trade_date} 沒有 SUBMIT.json：系統沒有指定要上傳的檔案")
    path = Path(runs) / trade_date / ptr["file"]
    if sha256(path) != ptr["sha256"]:
        raise SystemExit("檔案內容和系統指定的版本不同（hash 不符）：不得修改 D-Plan，請重新產出")
    opened, closes = window(trade_date)
    past = submissions(trade_date, runs)
    if len(past) >= DAILY_LIMIT:
        raise SystemExit(f"{trade_date} 已記錄 {len(past)} 次上傳，達每日上限 {DAILY_LIMIT}")
    rec = {"uploaded_at": now.isoformat(timespec="seconds"), "file": ptr["file"], "sha256": ptr["sha256"],
           "version": ptr["version"], "in_window": opened <= now < closes, "note": note}
    with (Path(runs) / trade_date / "submissions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def publish(trade_date: str, message: str, runs=RUNS) -> str | None:
    """把當日的上傳紀錄 commit 並 push 到 main：GitHub 上的巡檢（tools/watchdog.py）只看得到 main，
    執行機斷線時才能從外部發現「今天沒上傳」。沒有新紀錄就不 commit。失敗只回傳錯誤訊息，不擋流程。"""
    p = Path(runs) / trade_date / "submissions.jsonl"
    if not p.exists():
        return None

    def git(*args):
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} 失敗：{(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout.strip()

    try:
        rel = str(p.relative_to(ROOT))
        git("add", rel)
        if not git("diff", "--cached", "--name-only", "--", rel):
            return None
        git("commit", "--quiet", "-m", message, "--", rel)
        git("push", "--quiet")
        return None
    except (RuntimeError, ValueError) as exc:
        return str(exc)


def uploaded(trade_date: str, runs=RUNS) -> bool:
    """SUBMIT.json 指定的版本已有上傳紀錄（改版後舊版本的紀錄不算）。"""
    ptr = ready(trade_date, runs)
    return ptr is not None and any(r["sha256"] == ptr["sha256"] for r in submissions(trade_date, runs))


def upload(trade_date: str, runs=RUNS, *, now: datetime | None = None, session=None, cal_root=None) -> dict:
    """自動上傳 SUBMIT.json 指定的檔案：hash 相符、在窗口內、未達每日上限才送出；送出後回讀今日繳交狀態，
    收件編號相符才寫上傳紀錄。任何失敗丟 UploadError（訊息不含帳密與 token），由呼叫端推播請人手動上傳。"""
    now = now or clock.now()
    ptr = ready(trade_date, runs)
    if ptr is None:
        raise UploadError(f"{trade_date} 沒有 SUBMIT.json：系統沒有指定要上傳的檔案")
    raw = (Path(runs) / trade_date / ptr["file"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != ptr["sha256"]:
        raise UploadError("檔案內容和系統指定的版本不同（hash 不符），不上傳")
    opened, closes = window(trade_date)
    if not opened <= now < closes:
        raise UploadError(f"現在不在繳交窗口 {opened:%m/%d %H:%M}～{closes:%m/%d %H:%M} 內")
    if len(submissions(trade_date, runs)) >= DAILY_LIMIT:
        raise UploadError(f"{trade_date} 已記錄 {DAILY_LIMIT} 次上傳，達每日上限")
    blocks, warns = preflight(Path(runs) / trade_date / ptr["file"], trade_date, now=now, cal_root=cal_root)
    if blocks:
        raise ValidationError("提交前完整重驗未通過：\n- " + "\n- ".join(blocks))
    try:
        s = datapack.login(session)
        r = s.post(datapack.BACKEND + "/api/submissions/dplan/", data=raw, timeout=60,
                   headers={"Content-Type": "application/json", "Accept": "application/json",
                            "X-CSRFToken": s.cookies.get("csrftoken", ""), "Referer": datapack.BACKEND + "/docs"})
        if not r.ok:
            raise UploadError(f"平台回 {r.status_code}：{r.text[:300]}")
        got = r.json()
        today = s.get(datapack.BACKEND + "/api/submissions/today/", timeout=20)
        today.raise_for_status()
        dplan = today.json().get("dplan") or {}
    except datapack.DataPackError as exc:
        raise UploadError(str(exc)) from None
    except (requests.RequestException, ValueError) as exc:
        raise UploadError(f"上傳失敗：{type(exc).__name__}: {exc}") from None
    if got.get("status") != "received" or dplan.get("submission_id") != got.get("id"):
        raise UploadError(f"回讀不符：送出回應 {got.get('status')}／編號 {got.get('id')}，"
                          f"今日繳交狀態 {dplan.get('status')}／編號 {dplan.get('submission_id')}")
    counts = got.get("counts") or {}
    rec = record_upload(trade_date, f"自動上傳：平台收件編號 {got['id']}，第 {got.get('attempt_no')} 次，"
                                    f"檢核 {json.dumps(counts, ensure_ascii=False)}", runs, now)
    return {**rec, "submission_id": got["id"], "counts": counts, "attempts_remaining": got.get("attempts_remaining"), "warnings": warns}


def main(argv=None):
    ap = argparse.ArgumentParser(description="D-Plan 提交：查看待上傳檔案、記錄人工上傳")
    ap.add_argument("trade_date", help="交易日 YYYY-MM-DD")
    ap.add_argument("--record", action="store_true", help="上傳完成後執行，留下上傳紀錄")
    ap.add_argument("--note", default="", help="備註（例：競技場顯示成功）")
    ap.add_argument("--runs", default=str(RUNS))
    args = ap.parse_args(argv)
    if args.record:
        rec = record_upload(args.trade_date, args.note, Path(args.runs))
        print(json.dumps(rec, ensure_ascii=False, indent=1))
        err = publish(args.trade_date, f"[upload] {args.trade_date} 人工上傳紀錄（版本 {rec['version']}）", Path(args.runs))
        if err:
            print(f"上傳紀錄 push 失敗（GitHub 巡檢會誤報沒上傳）：{err}", file=sys.stderr)
        return 0 if rec["in_window"] else 1
    ptr = ready(args.trade_date, Path(args.runs))
    if ptr is None:
        print(f"{args.trade_date} 還沒有待上傳的檔案")
        return 1
    print(json.dumps({**ptr, "path": str(Path(args.runs) / args.trade_date / ptr["file"]),
                      "uploads_so_far": len(submissions(args.trade_date, Path(args.runs)))}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
