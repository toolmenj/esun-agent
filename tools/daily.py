"""每日主流程（執行機排程呼叫）：判斷交易日 → 產出 D-Plan → 把關 → 指定待上傳檔案 → 落盤 → 推播。

    python tools/daily.py produce                 # 19:45：明天是交易日就產出明天的 D-Plan
    python tools/daily.py produce --rehearsal     # 強制演練：寫 logs/rehearsal/，不碰正式紀錄、不 push
    python tools/daily.py recheck                 # 07:22：納入盤前重訊重跑事件否決，結果不同才改版（#47）
    python tools/daily.py upload                  # 07:24、08:10：指定的版本還沒上傳就自動上傳（#46；產出後也會立即上傳）
    python tools/daily.py remind                  # 07:25：今天要上傳哪個檔案（再傳一次檔案）
    python tools/daily.py escalate                # 08:40：今天還沒有上傳紀錄就緊急告警
    python tools/daily.py heartbeat               # 12:00：報平安（沒收到就代表執行機掛了）
    python tools/daily.py record --date <日期>    # 人工上傳後留紀錄並 push（外部探針看得到）
    python tools/daily.py probe                   # 外部探針（GitHub Actions 交易日 08:30）：main 上沒有今天的上傳紀錄就推播

設計（workflow/daily.yaml、fallback.yaml）：
- 目標交易日：現在早於今天 08:55 且今天是交易日 → 今天（補跑）；否則明天是交易日 → 明天；否則不產出。
  繳交窗口是「前一日 19:30」起算，所以週五晚上不產出週一的 D-Plan，週日晚上才產出
- 一天只有一個正式版本：已有 SUBMIT.json 就略過（--force 重產）。每次執行存在 versions/<時分>/，
  通過把關的版本才複製到當日根目錄並寫 SUBMIT.json；只上傳那一個檔案，不挑版本
- 指定檔案後在繳交窗口內就自動上傳（#46）；失敗推播檔案，由上傳負責人照 SOP 手動上傳
- 資料不是最新（前一交易日的行情沒抓到）時先補抓一次，仍不是最新就不產出、緊急告警，等下一次排程重試
- 模式（--mode，預設 auto）：目標日在開賽前自動演練（logs/rehearsal/、不 push），從開賽日起自動正式
- 只在 main、工作目錄乾淨時執行（演練也檢查）；跑前只快進 pull；正式模式跑後 commit 並 push logs/runs/<日期>/
- 結束碼：0 完成或不需產出；1 有警告但已指定待上傳檔案；2 沒有可上傳的檔案（需要人處理）
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from core.data import calendar  # noqa: E402
from core.dplan import submit  # noqa: E402
from core.ledger import datapack  # noqa: E402
from core.ops import clock, notify  # noqa: E402

RUNS = ROOT / "logs" / "runs"
REHEARSAL = ROOT / "logs" / "rehearsal"
MARKET = ROOT / "data" / "market"
PROMOTE = ("ledger.json", "portfolio.json", "calibration.json", "theme.json", "active_share.json", "findings.json")
SETTINGS = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
CONTEST = (SETTINGS["contest"]["start_date"], SETTINGS["contest"]["end_date"])


class Stop(Exception):
    """流程停止：message 會推播；code 是結束碼。"""
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 判斷


def target_date(now: datetime, cal_root=None) -> date | None:
    kw = {} if cal_root is None else {"root": cal_root}
    today = now.date()
    if now < datetime.combine(today, submit.WINDOW_CLOSE, clock.TPE) and calendar.is_trading_day(today, **kw):
        return today
    tomorrow = today + timedelta(days=1)
    return tomorrow if calendar.is_trading_day(tomorrow, **kw) else None


def expected_as_of(target: date, cal_root=None) -> date:
    """目標交易日的前一個交易日（D-Plan 依據的收盤日）。"""
    kw = {} if cal_root is None else {"root": cal_root}
    d = target - timedelta(days=1)
    while not calendar.is_trading_day(d, **kw):
        d -= timedelta(days=1)
    return d


def data_ready(as_of: date, market=MARKET) -> bool:
    """前一交易日的行情已落盤（或交易所當天臨時休市，例如颱風假）。"""
    k = f"{as_of:%Y%m%d}"
    return (Path(market) / "daily" / f"{k}.json").exists() or (Path(market) / "daily" / f"{k}.closed").exists()


# ---------------------------------------------------------------- git


def git(*args, check=True) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode != 0:
        raise Stop(f"git {' '.join(args)} 失敗：{(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def git_preflight(pull=True):
    branch = git("branch", "--show-current")
    if branch != "main":
        raise Stop(f"執行機不在 main（目前 {branch}）：正式 D-Plan 只能用 main 產出")
    # logs/runs 是紀錄不是程式（上傳紀錄在 commit 後才追加），不影響 code_version，不擋產出
    dirty = git("status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude)logs/runs")
    if dirty:
        raise Stop(f"執行機工作目錄有未提交的改動，code_version 會對不上，停止產出：\n{dirty[:300]}")
    if pull:
        git("pull", "--ff-only", "--quiet")


def git_publish(day: Path, message: str) -> str | None:
    """commit 並 push 當日紀錄；失敗只回傳錯誤訊息（D-Plan 已產出，不擋上傳）。"""
    try:
        git("add", str(day.relative_to(ROOT)))
        if not git("diff", "--cached", "--name-only"):
            return None
        git("commit", "--quiet", "-m", message)
        git("push", "--quiet")
        return None
    except Stop as exc:
        return str(exc)


# ---------------------------------------------------------------- 產出


def summary(result: dict, ptr: dict) -> str:
    rec = json.loads((Path(result["dplan_path"]).parent / "ledger.json").read_text(encoding="utf-8"))
    lines = [f"交易日 {ptr['trade_date']}（依據 {result['as_of']} 收盤）",
             f"決策 {result['decisions']} 筆、委託 {result['orders']} 筆、不交易 {result['no_trade']} 筆",
             f"校正模式 {result['calibration'].get('mode')}，科技類占比 {result['tech_share']:.0%}，"
             f"Active Share 最低 {result['active_share'].get('min')}",
             f"持股來源 {rec.get('source')}，版本 {ptr['version']}，{result['code_version']}"]
    if "news" in result:
        adj = result.get("event_adjust") or {}
        lines.append(f"事件否決：讀 {result['news']} 則重訊／處置，"
                     + ("、".join(f"{t} {a}" for t, a in adj.items()) if adj else "沒有調整"))
    return "\n".join(lines)


def is_rehearsal(t: str, mode: str) -> bool:
    """mode：auto（目標日在開賽前就是演練）、rehearsal、live。auto 讓 10/26 晚上自動切成正式，不靠人記得改設定。"""
    if mode == "auto":
        return t < CONTEST[0]
    return mode == "rehearsal"


def llm_enabled() -> bool:
    """LLM 事件否決（#21）：預設開啟；RUNNER_LLM=0 關閉。LLM 失敗時 run_day 當天不做事件調整、照常產出並告警。"""
    return os.environ.get("RUNNER_LLM", "1").strip() not in ("0", "false", "no", "")


def has_prev_ledger(runs: Path, t: str) -> bool:
    """t 之前有沒有帳：沒有代表開賽首日（全現金是確定的），不需要資料包。"""
    return any((p / "ledger.json").exists() for p in Path(runs).glob("????-??-??") if p.name < t)


def receive_datapack(t: str, as_of: str, inbox: Path, log=print) -> str | None:
    """先自動下載資料包，失敗推播提醒；再收下轉傳給 bot 的資料包（備案）。回傳 t 還沒有可用資料包的原因（可用時回傳 None）。"""
    try:
        log(f"已自動下載資料包 {datapack.download(inbox).name}")
    except datapack.DataPackError as exc:
        msg = f"⚠️ {exc}\n請到後台「文件繳交」頁下載資料包，轉傳給這個 bot"
        notify.send(msg)
        log(msg)
    try:
        for p in notify.fetch_documents(inbox):
            try:
                pack = json.loads(p.read_text(encoding="utf-8"))
                msg = (f"📥 已收到 {p.name}：交易日 {pack.get('trade_date')}，結算日 {pack.get('as_of_date')}"
                       + (f"，缺 {', '.join(pack['missing'])}" if pack.get("missing") else ""))
            except (ValueError, AttributeError):
                msg = f"📥 已收到 {p.name}，但不是資料包"
            notify.send(msg)
            log(msg)
    except RuntimeError as exc:
        log(f"從 Telegram 收資料包失敗：{exc}")
    try:
        datapack.load(t, as_of, inbox=inbox)
    except datapack.DataPackError as exc:
        return str(exc)
    return None


def produce(now: datetime, *, rehearsal=None, force=False, use_git=True, date_override=None, use_llm=None,
            runs=None, market=MARKET, cal_root=None, run=None, collect=None, clock_now=clock.now, log=print,
            inbox=datapack.INBOX, news_until=None, keep_if_same=None) -> int:
    """rehearsal=None 依目標日自動判斷（見 is_rehearsal）；use_llm=None 讀 RUNNER_LLM（預設開啟）。
    news_until、keep_if_same 給盤前重跑（recheck）用：事件否決看到 news_until 為止的重訊；
    事件調整與 keep_if_same（已指定版本的 event_adjust）相同就不改版。"""
    use_llm = llm_enabled() if use_llm is None else use_llm
    target = date.fromisoformat(date_override) if date_override else target_date(now, cal_root)
    if target is None:
        log(f"{now:%m/%d %H:%M} 明天不是交易日（或繳交窗口尚未開始），不產出")
        return 0
    t = target.isoformat()
    if rehearsal is None:
        rehearsal = is_rehearsal(t, "auto")
    runs = Path(runs or (REHEARSAL if rehearsal else RUNS))
    if not rehearsal and not (CONTEST[0] <= t <= CONTEST[1]):
        raise Stop(f"{t} 不在初賽期間 {CONTEST[0]}～{CONTEST[1]}：開賽前請用演練模式", code=0)
    if submit.ready(t, runs) and not force:
        log(f"{t} 已有待上傳檔案，略過（--force 重產）")
        return 0
    if use_git:
        git_preflight()                       # 演練也檢查（在 main、乾淨、可 pull），只是不 push

    as_of = expected_as_of(target, cal_root)
    if not data_ready(as_of, market):
        log(f"{as_of} 的行情還沒落盤，先補抓一次")
        if collect is None:
            from core.data.collect import run_market as collect
        collect(as_of - timedelta(days=3), as_of, now)
        if not data_ready(as_of, market):
            from core.data.collect import MARKET_READY
            if as_of == now.date() and now.time() < MARKET_READY:
                raise Stop(f"{t} 的 D-Plan 未產出：{as_of} 的收盤資料 {MARKET_READY:%H:%M} 後才抓得到，"
                           f"排程 19:30 抓取、19:45 產出", code=0)
            raise Stop(f"{t} 的 D-Plan 未產出：{as_of} 收盤行情抓不到（資料源異常），下次排程會重試")

    pack_alert = receive_datapack(t, as_of.isoformat(), inbox, log)
    if pack_alert and not rehearsal and target > now.date() and has_prev_ledger(runs, t):
        raise Stop(f"{t} 的 D-Plan 暫不產出，等結算後的資料包：{pack_alert}\n"
                   f"轉傳後 20:30、21:30、22:30 自動重跑；當日 07:20 仍沒有就當天零交易", code=2)

    if news_until is None and target == now.date():          # 早上產出：事件否決看到現在為止的重訊
        news_until = now.isoformat(timespec="seconds")
    version = f"{now:%H%M}"
    out_dir = runs / t / "versions" / version
    out_dir.mkdir(parents=True, exist_ok=True)
    if run is None:
        from run_day import run_day as run
    from core.store.snapshot import load_snapshots
    snaps = load_snapshots(market, until=as_of.isoformat()) or None   # 只讀依據日以前：正式執行與重放讀到同一份資料
    try:
        result = run(t, use_llm=use_llm, out_dir=out_dir, runs_dir=runs, quiet=True, snaps=snaps, news_until=news_until)
    except SystemExit as exc:
        raise Stop(f"{t} run_day 停止：{exc}")
    except Exception as exc:  # noqa: BLE001 — 任何例外都要推播，不能靜默
        (out_dir / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise Stop(f"{t} run_day 發生錯誤：{type(exc).__name__}: {exc}")
    if result["as_of"] != as_of.isoformat():
        result["alerts"].append(f"依據日 {result['as_of']} 不是預期的 {as_of}（交易所臨時休市？）")
    (out_dir / "run.json").write_text(json.dumps({**{k: v for k, v in result.items() if k != "settled"},
                                                  "version": version, "rehearsal": rehearsal},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
    if "settled" in result:                   # 重放封存（#26）：失敗不擋上傳，但要告警，12/2 審查需要它
        try:
            from core.ops import archive
            archive.record(out_dir, result, market=market, active_etf=ROOT / "data" / "active_etf")
        except Exception as exc:  # noqa: BLE001
            result["alerts"].append(f"重放輸入封存失敗：{type(exc).__name__}: {exc}")

    changes = None
    if keep_if_same is not None:
        changes = event_changes(keep_if_same, result.get("event_adjust") or {})
        if not changes:
            log(f"{t} 盤前重訊沒有改變事件調整，沿用已指定的版本（重跑結果留在 versions/{version}）")
            return 0

    blocks, warns = submit.preflight(Path(result["dplan_path"]), t, now=clock_now(), cal_root=cal_root)
    if blocks:
        raise Stop(f"{t} 版本 {version} 未通過提交前檢查，沒有可上傳的檔案：\n- " + "\n- ".join(blocks))
    day = runs / t
    for name in PROMOTE:                      # 帳本接續（LiveLedger）讀當日根目錄：放被指定上傳的那一版
        if (out_dir / name).exists():
            shutil.copy2(out_dir / name, day / name)
    warns = warns + result["alerts"]
    ptr = json.loads(submit.mark_ready(Path(result["dplan_path"]), t, version, warns, runs).read_text(encoding="utf-8"))

    push_err = None
    if use_git and not rehearsal:
        push_err = git_publish(day, f"[run] {t} D-Plan 產出（版本 {version}，{result['code_version']}）")
    head = ("［演練］" if rehearsal else "") + ("⚠️ D-Plan 已產出，但有警告" if warns else "✅ D-Plan 已產出並通過檢查")
    if changes:
        head = (("［演練］" if rehearsal else "") + "🔄 盤前重訊改版，請改上傳這個檔案（舊檔作廢）\n事件調整變動："
                + "；".join(changes))
    text = (f"{head}\n{summary(result, ptr)}\n上傳時段 {ptr['upload_slot']}（截止 {t[5:]} 08:55），只上傳這個檔案。"
            + ("\n警告：\n- " + "\n- ".join(warns) if warns else "")
            + (f"\n紀錄 push 失敗（不影響上傳）：{push_err}" if push_err else ""))
    notify.send(text, day / ptr["file"])
    log(text)
    up = upload(now, runs, target=t, rehearsal=rehearsal, log=log, use_git=use_git)
    return max(1 if warns or push_err else 0, up)


def event_changes(before: dict, after: dict) -> list[str]:
    """事件調整（代號 → veto／downweight）的差異說明；相同回傳空清單。"""
    out = []
    for t in sorted(set(before) | set(after)):
        if before.get(t) != after.get(t):
            out.append(f"{t} {before.get(t) or '無'} → {after.get(t) or '無'}")
    return out


# ---------------------------------------------------------------- 早上


def recheck(now: datetime, *, rehearsal=None, use_git=True, cal_root=None, runs=None, log=print, **kw) -> int:
    """07:22 盤前重跑（#47）：今天已有指定檔案時，納入到現在為止的重訊重跑；事件調整不同才改版並推播。
    重跑失敗沿用已指定的版本並告警，不擋上傳。今天沒有指定檔案時不做事（produce-morning 負責補產）。"""
    kw_cal = {} if cal_root is None else {"root": cal_root}
    if not calendar.is_trading_day(now.date(), **kw_cal) or now >= datetime.combine(now.date(), submit.WINDOW_CLOSE, clock.TPE):
        return 0
    t = now.date().isoformat()
    if rehearsal is None:
        rehearsal = is_rehearsal(t, "auto")
    runs = Path(runs or (REHEARSAL if rehearsal else RUNS))
    ptr = submit.ready(t, runs)
    if ptr is None:
        log(f"{t} 沒有已指定的檔案，盤前重跑略過")
        return 0
    base = json.loads((runs / t / "versions" / ptr["version"] / "run.json").read_text(encoding="utf-8"))
    try:
        return produce(now, rehearsal=rehearsal, force=True, use_git=use_git, date_override=t, runs=runs,
                       cal_root=cal_root, log=log, news_until=now.isoformat(timespec="seconds"),
                       keep_if_same=base.get("event_adjust") or {}, **kw)
    except Stop as exc:
        msg = ("［演練］" if rehearsal else "") + f"⚠️ 盤前重跑失敗，沿用 {ptr['version']} 版本照常上傳：{exc}"
        notify.send(msg)
        log(msg)
        return 1


def upload(now: datetime, runs=RUNS, *, target=None, rehearsal=None, cal_root=None, log=print, use_git=True) -> int:
    """自動上傳（#46）：指定的版本還沒上傳過、且在繳交窗口內就上傳；失敗推播檔案請人手動上傳。
    上傳紀錄立即 push 到 main，外部探針（probe）才看得到今天已繳交。
    只有正式模式上傳。演練不上傳：平台的演練窗口只收開賽首日（10/27）的檔案，
    演練產出的 10/26 等日期上傳必被拒，失敗推播會叫人手動上傳一個不該傳的檔案。"""
    if target is None:
        d = target_date(now, cal_root)
        if d is None:
            return 0
        target = d.isoformat()
    t = target
    if rehearsal is None:
        rehearsal = is_rehearsal(t, "auto")
    if rehearsal or is_rehearsal(t, "auto"):
        log(f"{t} 是演練，不自動上傳（平台只收正式交易日的檔案）")
        return 0
    ptr = submit.ready(t, runs)
    if ptr is None or submit.uploaded(t, runs):
        return 0
    opened, closes = submit.window(t)
    if not opened <= now < closes:
        log(f"{t} 繳交窗口 {opened:%m/%d %H:%M} 才開始，由早上的排程上傳")
        return 0
    tag = "［演練］" if rehearsal else ""
    try:
        rec = submit.upload(t, runs, now=now)
    except submit.UploadError as exc:
        msg = (f"{tag}🚨 自動上傳失敗：{exc}\n請 417steven（代理 frog8174）在 {ptr['upload_slot']} 照 workflow/submit_sop.md "
               f"手動上傳這個檔案（截止 {t[5:]} 08:55），上傳後執行 python tools/daily.py record --date {t}")
        notify.send(msg, Path(runs) / t / ptr["file"])
        log(msg)
        return 2
    push_err = git_publish(Path(runs) / t, f"[upload] {t} 已自動上傳（版本 {rec['version']}，收件編號 {rec['submission_id']}）") \
        if use_git else None
    c = rec["counts"]
    flagged = c.get("bad", 0) or c.get("warn", 0)
    msg = (f"{tag}{'⚠️' if flagged else '✅'} 已自動上傳 {rec['file']}（版本 {rec['version']}）：平台收件編號 {rec['submission_id']}，"
           f"檢核 pass {c.get('pass', 0)}／warn {c.get('warn', 0)}／bad {c.get('bad', 0)}，今日還可上傳 {rec['attempts_remaining']} 次"
           + ("\n平台檢核有問題，請到後台「文件繳交」頁查看" if flagged else "")
           + (f"\n上傳紀錄 push 失敗（08:30 外部探針會誤報未上傳）：{push_err}" if push_err else ""))
    notify.send(msg)
    log(msg)
    return 1 if flagged or push_err else 0


def record(t: str, note: str = "", runs=RUNS, *, use_git=True, log=print) -> int:
    """人工上傳後留紀錄（hash 必須是指定的版本）並 push，外部探針才看得到。"""
    rec = submit.record_upload(t, note, runs)
    push_err = git_publish(Path(runs) / t, f"[upload] {t} 人工上傳紀錄（版本 {rec['version']}）") if use_git else None
    log(json.dumps(rec, ensure_ascii=False, indent=1) + (f"\n上傳紀錄 push 失敗：{push_err}" if push_err else ""))
    return 0 if rec["in_window"] and not push_err else 1


def probe(now: datetime, runs=RUNS, cal_root=None, log=print) -> int:
    """外部探針（.github/workflows/probe.yml，交易日 08:30）：只讀 main 上的紀錄，看不到今天的上傳就推播。
    跑在執行機以外，執行機整台停掉也抓得到（12:00 心跳只能靠「沒收到」發現）。"""
    kw = {} if cal_root is None else {"root": cal_root}
    t = now.date().isoformat()
    if not (CONTEST[0] <= t <= CONTEST[1]) or not calendar.is_trading_day(now.date(), **kw):
        log(f"{t} 不是初賽交易日，不檢查")
        return 0
    ptr = submit.ready(t, runs)
    if ptr is not None and submit.uploaded(t, runs):
        log(f"✅ {t} 已上傳 {ptr['file']}（版本 {ptr['version']}）")
        return 0
    if ptr is None:
        msg = (f"🚨［外部探針］{now:%H:%M} GitHub 上沒有 {t} 的 D-Plan：執行機可能停了，或產出、push 失敗。"
               f"請登入執行機執行 bash deploy/status.sh（08:55 截止）")
    else:
        msg = (f"🚨［外部探針］{now:%H:%M} GitHub 上沒有 {t} 的上傳紀錄（指定 {ptr['file']}，版本 {ptr['version']}）。"
               f"還沒上傳：請照 workflow/submit_sop.md 立即上傳（08:55 截止）；"
               f"已上傳：在執行機執行 python tools/daily.py record --date {t}")
    notify.send(msg)
    log(msg)
    return 2


def remind(now: datetime, runs=RUNS, cal_root=None, log=print, rehearsal=False) -> int:
    kw = {} if cal_root is None else {"root": cal_root}
    t = now.date().isoformat()
    if not calendar.is_trading_day(now.date(), **kw):
        return 0
    ptr = submit.ready(t, runs)
    if ptr is None:
        notify.send(("［演練］" if rehearsal else "") + f"🚨 今天 {t} 沒有可上傳的 D-Plan，08:55 截止：請立即檢查執行機（logs、data/collect.log）")
        return 2
    if submit.uploaded(t, runs):
        return 0
    if rehearsal:                         # 演練：只確認產出正常，不叫人上傳
        text = f"［演練］今天 {t} 的 D-Plan 已產出（{ptr['file']}），演練不需上傳"
        notify.send(text)
        log(text)
        return 0
    text = f"今天 {t} 請在 {ptr['upload_slot']} 上傳這個檔案（截止 08:55），上傳後執行 python tools/daily.py record --date {t}"
    notify.send(text, Path(runs) / t / ptr["file"])
    log(text)
    return 0


def escalate(now: datetime, runs=RUNS, cal_root=None, log=print, rehearsal=False) -> int:
    kw = {} if cal_root is None else {"root": cal_root}
    t = now.date().isoformat()
    if not calendar.is_trading_day(now.date(), **kw) or submit.uploaded(t, runs):
        return 0
    if rehearsal:                         # 演練不上傳，沒有上傳紀錄是正常的
        log(f"［演練］{t} 不上傳，不告警")
        return 0
    msg = f"🚨 {t} 指定的版本還沒有上傳紀錄，08:55 截止。已上傳請執行 python tools/daily.py record --date {t}"
    notify.send(msg)
    log(msg)
    return 2


def heartbeat(now: datetime, runs=RUNS, market=MARKET, cal_root=None, mode="auto", log=print) -> int:
    """每天中午報平安：執行機掛掉時就收不到這則，週末也送（不會和「週五本來就不產出」混淆）。"""
    def latest(folder, pattern):
        files = sorted(Path(folder).glob(pattern))
        return files[-1].stem if files else "無"
    target = target_date(now, cal_root)
    lines = [f"💓 執行機正常 {now:%m/%d %H:%M}",
             f"最新行情 {latest(Path(market) / 'daily', '*.json')}，最新重訊 {latest(ROOT / 'data' / 'news' / 'mops', '*.json')}",
             f"下一份 D-Plan：{target or '明天不是交易日'}"
             + (f"（{'演練' if is_rehearsal(target.isoformat(), mode) else '正式'}，今晚 19:45 產出）" if target else ""),
             f"LLM 事件否決：{'開啟' if llm_enabled() else '關閉'}"]
    kw = {} if cal_root is None else {"root": cal_root}
    if calendar.is_trading_day(now.date(), **kw):
        t = now.date().isoformat()
        r = REHEARSAL if is_rehearsal(t, mode) else Path(runs)
        lines.append(f"今天 {t[5:]}：" + ("已有上傳紀錄" if submit.submissions(t, r)
                                          else "已指定檔案、尚無上傳紀錄" if submit.ready(t, r) else "沒有指定檔案"))
    text = "\n".join(lines)
    notify.send(text)
    log(text)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", choices=("produce", "recheck", "upload", "remind", "escalate", "heartbeat", "record", "probe"))
    ap.add_argument("--mode", choices=("auto", "rehearsal", "live"), default=os.environ.get("RUNNER_MODE", "auto"),
                    help="auto：目標日在開賽前就演練（預設，可用環境變數 RUNNER_MODE 改）")
    ap.add_argument("--rehearsal", action="store_true", help="等同 --mode rehearsal")
    ap.add_argument("--force", action="store_true", help="已有待上傳檔案也重新產出")
    ap.add_argument("--date", help="指定目標交易日（補產或演練用）")
    ap.add_argument("--no-git", action="store_true", help="不檢查 git、不 commit／push")
    ap.add_argument("--note", default="", help="record：備註（例：競技場顯示成功）")
    args = ap.parse_args(argv)
    now = clock.now()
    mode = "rehearsal" if args.rehearsal else args.mode
    rehearsal = None if mode == "auto" else mode == "rehearsal"
    try:
        if args.step == "produce":
            return produce(now, rehearsal=rehearsal, force=args.force, use_git=not args.no_git,
                           date_override=args.date)
        if args.step == "recheck":
            return recheck(now, rehearsal=rehearsal, use_git=not args.no_git)
        if args.step == "heartbeat":
            return heartbeat(now, mode=mode)
        if args.step == "probe":
            return probe(now)
        if args.step == "record":
            return record(args.date or now.date().isoformat(), args.note, use_git=not args.no_git)
        reh = is_rehearsal(now.date().isoformat(), mode)
        runs = REHEARSAL if reh else RUNS
        if args.step == "upload":
            return upload(now, runs, rehearsal=rehearsal, use_git=not args.no_git)
        return (remind if args.step == "remind" else escalate)(now, runs, rehearsal=reh)
    except Stop as exc:
        if exc.code:
            notify.send(("［演練］" if mode == "rehearsal" else "") + f"🚨 {exc}")
        print(str(exc), file=sys.stderr)
        return exc.code
    except calendar.CalendarError as exc:
        notify.send(f"🚨 交易日曆異常，無法判斷是否要產出：{exc}")
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
