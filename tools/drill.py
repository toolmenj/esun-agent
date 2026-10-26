"""降級演練（#26）：外部服務一個一個故障，確認仍交得出合法 D-Plan、告警正確（workflow/fallback.yaml）。

    python tools/drill.py                 # 用真實資料跑全部情境，結果寫 workflow/drills.md
    python tools/drill.py --target 2026-10-21

每個情境用真實的行情與程式（run_day、提交前把關），只把一個外部服務換成故障；產出寫在暫存目錄，
不碰 logs/runs、不 push、不推播。「合法」= 提交前把關沒有擋下的問題（core/dplan/submit.preflight）。
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from core.data import calendar  # noqa: E402
from core.dplan import submit  # noqa: E402
from core.ledger.datapack import DataPackError  # noqa: E402
from core.ledger.settlement import INITIAL_CASH, LiveLedger  # noqa: E402
from core.ops import clock, notify  # noqa: E402
from core.store.snapshot import load_snapshots  # noqa: E402

REPORT = ROOT / "workflow" / "drills.md"


# ---------------------------------------------------------------- 外部服務：正常與故障


def pack_ok(trade_date, as_of):
    return {"holdings": {}, "cash": 1_000_000_000.0, "nav": 1_000_000_000.0, "as_of": as_of, "path": "drill://datapack",
            "raw": {"doc_type": "DataPack", "trade_date": trade_date, "as_of_date": as_of}, "generated_at": clock.now_ts(),
            "alerts": []}


def pack_missing(trade_date, as_of):
    raise DataPackError(f"沒有 {trade_date} 的資料包（演練）")


class LLM:
    """正常：回一份「沒有事件需要調整」的結構化結果；故障：拋出指定例外。"""

    def __init__(self, error: Exception | None = None):
        self.error, self.calls = error, 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        resp = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({"reviews": []})}]}
        ns = SimpleNamespace(stop_reason="end_turn", stop_details=None,
                             content=[SimpleNamespace(type="text", text=resp["content"][0]["text"])])
        ns.to_dict = lambda: resp
        return ns


class Unavailable:
    def __init__(self, exc):
        self.exc = exc

    def __getattr__(self, name):
        raise self.exc

    def __iter__(self):
        raise self.exc


# ---------------------------------------------------------------- 情境

SCENARIOS = [
    {"id": "baseline", "name": "正常（基準）", "how": "資料包、MoneyDJ、LLM、重訊都正常",
     "expect": "合法 D-Plan，沒有告警", "alerts": []},
    {"id": "holdings", "name": "沒有資料包", "how": "收件匣沒有當日資料包",
     "expect": "合法 D-Plan；當天零交易並告警", "alerts": ["沒有可用的資料包"]},
    {"id": "moneydj", "name": "Active Share 資料源故障", "how": "MoneyDJ 連線失敗",
     "expect": "合法 D-Plan；跳過 Active Share 換股並告警", "alerts": ["Active Share benchmark 抓取失敗"]},
    {"id": "llm", "name": "LLM 逾時", "how": "LLM 呼叫逾時",
     "expect": "合法 D-Plan；當天不做事件調整並告警", "alerts": ["LLM 事件否決失敗"]},
    {"id": "news", "name": "重訊資料讀取失敗", "how": "data/news 讀取拋錯",
     "expect": "合法 D-Plan；事件否決只用月營收並告警", "alerts": ["重訊讀取失敗"]},
    {"id": "offline", "name": "斷網（以上全部同時故障）", "how": "資料包、MoneyDJ、LLM、重訊同時失敗",
     "expect": "合法 D-Plan；三到四項告警（沒有重訊時若也沒有營收事件，LLM 不會被呼叫）",
     "alerts": ["沒有可用的資料包", "Active Share benchmark 抓取失敗", "重訊讀取失敗"],
     "optional": ["LLM 事件否決失敗"]},
]


def run_scenario(sc: dict, target: str, snaps, work: Path) -> dict:
    from run_day import run_day

    out, runs = work / sc["id"] / "out", work / sc["id"] / "runs"
    down = {"holdings", "moneydj", "llm", "news"} if sc["id"] == "offline" else {sc["id"]}
    if "holdings" in down:                    # 演練開賽第二天：首日照基準版本下單，今天沒有資料包（首日全現金不需要資料包）
        prev = runs / (date.fromisoformat(target) - timedelta(days=1)).isoformat()
        prev.mkdir(parents=True, exist_ok=True)
        (prev / "ledger.json").write_text(json.dumps({"holdings": {}, "cash": INITIAL_CASH}), encoding="utf-8")
        shutil.copy(next((work / "baseline" / "out").glob("D-Plan_*.json")), prev)
    kw = dict(ledger=LiveLedger(runs, fetch=pack_missing if "holdings" in down else pack_ok),
              llm_client=LLM(TimeoutError("Request timed out（演練）") if "llm" in down else None))
    if "moneydj" in down:
        kw["benchmarks"] = Unavailable(ConnectionError("MoneyDJ 無回應（演練）"))
    t0 = time.time()
    with ExitStack() as stack:
        if "news" in down:
            stack.enter_context(mock.patch("core.store.news.load_news", side_effect=OSError("data/news 讀取失敗（演練）")))
        result = run_day(target, use_llm=True, snaps=snaps, quiet=True, out_dir=out, runs_dir=runs, **kw)
    blocks, warns = submit.preflight(Path(result["dplan_path"]), target, now=clock.now())
    got = result["alerts"]
    missing_alerts = [a for a in sc["alerts"] if not any(a in g for g in got)]
    unexpected = [g for g in got if not any(a in g for a in sc["alerts"] + sc.get("optional", []))]
    ok = not blocks and not missing_alerts and not unexpected
    return {**sc, "ok": ok, "seconds": round(time.time() - t0, 1), "blocks": blocks, "alerts_got": got,
            "missing_alerts": missing_alerts, "unexpected_alerts": unexpected,
            "decisions": result["decisions"], "orders": result["orders"]}


def run_data_missing(target: str, work: Path) -> dict:
    """行情抓不到：不能用舊資料硬產出，要停止並告警（下一個排程重試）。"""
    import daily

    sc = {"id": "market", "name": "行情資料源故障", "how": "前一交易日的收盤行情抓不到（補抓也失敗）",
          "expect": "不產出、不指定上傳檔案；緊急告警（07:20 自動重試）"}
    empty = work / "market_empty"
    (empty / "daily").mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    evening = datetime.combine(daily.expected_as_of(date.fromisoformat(target)), dtime(20, 0), clock.TPE)  # 收盤資料應已公布
    try:
        daily.produce(evening, rehearsal=True, use_git=False, date_override=target, runs=work / "market_runs",
                      market=empty, collect=lambda *a: None, log=lambda *a: None)
        ok, detail = False, "沒有停止"
    except daily.Stop as exc:
        ready = submit.ready(target, work / "market_runs")
        ok, detail = exc.code == 2 and "抓不到" in str(exc) and ready is None, str(exc).splitlines()[0]
    return {**sc, "ok": ok, "seconds": round(time.time() - t0, 1), "detail": detail}


def run_telegram_down() -> dict:
    sc = {"id": "telegram", "name": "推播故障", "how": "Telegram API 連線失敗",
          "expect": "推播回報失敗，不讓主流程中斷"}
    import requests
    with mock.patch.object(notify, "_config", return_value=("0:DRILL", "0")), \
            mock.patch.object(requests, "post", side_effect=requests.ConnectionError("api.telegram.org 無回應（演練）")):
        try:
            sent = notify.send("演練")
            ok, detail = sent is False, f"send() 回傳 {sent}"
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"拋出例外 {exc!r}"
    return {**sc, "ok": ok, "seconds": 0.0, "detail": detail}


# ---------------------------------------------------------------- 報告


def write_report(results: list[dict], target: str, as_of: str, path=REPORT):
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    passed = sum(r["ok"] for r in results)
    lines = [
        "# 降級演練紀錄（#26）",
        "",
        f"- 執行時間：{clock.now_ts()}　程式版本：`git:{commit}`　指令：`python tools/drill.py`",
        f"- 目標交易日 {target}（依據 {as_of} 收盤，真實行情與程式；只把外部服務換成故障）",
        f"- 結果：**{passed} / {len(results)} 通過**",
        "- 「合法 D-Plan」= 提交前把關（`core/dplan/submit.preflight`）沒有擋下的問題；降級規則見 `workflow/fallback.yaml`",
        "",
        "| 情境 | 模擬方式 | 預期 | 結果 | 實際告警／說明 |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        if "alerts_got" in r:
            note = "；".join(a[:60] for a in r["alerts_got"]) or "（無）"
            if r["blocks"]:
                note += "；擋下：" + "；".join(r["blocks"])
            note += f"（決策 {r['decisions']} 筆，{r['seconds']} 秒）"
        else:
            note = r["detail"]
        lines.append(f"| {r['name']} | {r['how']} | {r['expect']} | {'✅' if r['ok'] else '❌'} | {note} |")
    lines += ["", "沒有涵蓋：提交（主辦方不提供提交 API，人工上傳見 `workflow/submit_sop.md`）、執行機停機（由每日 12:00 心跳發現）。", ""]
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return passed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--target", help="目標交易日（預設：最新行情之後的下一個交易日）")
    ap.add_argument("--no-report", action="store_true", help="不寫 workflow/drills.md")
    args = ap.parse_args(argv)
    snaps_all = load_snapshots()
    if not snaps_all:
        raise SystemExit("data/market/ 沒有行情資料")
    import daily
    t = daily.target_date(clock.now()) or calendar.next_trading_day(clock.today())
    target = args.target or t.isoformat()                 # 與正式流程相同：已過截止就以下一個交易日為目標
    snaps = [s for s in snaps_all if s.date < target]
    work = Path(tempfile.mkdtemp(prefix="drill_"))
    try:
        results = []
        for sc in SCENARIOS:
            r = run_scenario(sc, target, snaps, work)
            print(f"{'✅' if r['ok'] else '❌'} {r['name']}：{'；'.join(r['alerts_got']) or '無告警'}"
                  + (f"；擋下 {r['blocks']}" if r["blocks"] else ""), flush=True)
            results.append(r)
        for fn in (lambda: run_data_missing(target, work), run_telegram_down):
            r = fn()
            print(f"{'✅' if r['ok'] else '❌'} {r['name']}：{r['detail']}", flush=True)
            results.append(r)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    passed = sum(r["ok"] for r in results)
    if not args.no_report:
        write_report(results, target, snaps[-1].date)
        print(f"報告：{REPORT.relative_to(ROOT)}")
    print(f"{passed} / {len(results)} 通過")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
