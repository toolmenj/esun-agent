"""執行機排程：容器內長駐，依 deploy/schedule.yaml 在台北時間執行每日工作。

    python tools/scheduler.py                # 長駐（容器的 command）
    python tools/scheduler.py --list         # 列出今天每個工作的狀態，不執行
    python tools/scheduler.py --once collect-evening   # 立刻執行一個工作（部署測試用）

為什麼不用 cron：容器裡的 cron 會丟掉 .env 帶進來的環境變數，也照容器時區（預設 UTC）計時。
這支只用 core/ops/clock 的台北時間，並且會補跑：容器重啟後，錯過但仍在 grace 內的工作照樣執行。

- 每個工作一天最多跑一次；狀態記在 data/scheduler/state.json（重啟不會重跑）
- 輸出逐行寫到 data/scheduler/<日期>.log，也印到 stdout（docker logs 看得到）
- 工作逾時 60 分鐘強制結束；notify_on_failure 的工作結束碼非 0 時代為推播
- 每 5 分鐘 ping 一次 HEALTHCHECK_URL（.env，healthchecks.io）：執行機斷網、當機、排程卡住時，
  推播本身也送不出去，改由外部服務「收不到 ping」就告警（deploy/README.md「外部監控」）
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time as _time
from datetime import datetime, timedelta
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.ops import clock, notify  # noqa: E402

SCHEDULE = ROOT / "deploy" / "schedule.yaml"
STATE_DIR = ROOT / "data" / "scheduler"
TIMEOUT = 60 * 60
TICK = 20
PING_EVERY = 5 * 60
_stop = False


def load_jobs(path=SCHEDULE) -> list[dict]:
    jobs = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["jobs"]
    for j in jobs:
        hh, mm = (int(x) for x in j["at"].split(":"))
        j["_at"] = (hh, mm)
    return sorted(jobs, key=lambda j: j["_at"])


def due(job: dict, now: datetime, state: dict) -> str | None:
    """'run'：該跑了；'missed'：今天錯過且超過 grace；None：還沒到或今天跑過。"""
    today = now.date().isoformat()
    if state.get(job["name"]) == today:
        return None
    at = now.replace(hour=job["_at"][0], minute=job["_at"][1], second=0, microsecond=0)
    if now < at:
        return None
    return "run" if now - at <= timedelta(minutes=job.get("grace_minutes", 30)) else "missed"


def _log(line: str, state_dir=STATE_DIR):
    stamp = f"{clock.now():%Y-%m-%d %H:%M:%S}"
    msg = f"[{stamp}] {line}"
    print(msg, flush=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / f"{clock.today()}.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def run_job(job: dict, state_dir=STATE_DIR) -> int:
    cmd = [sys.executable if c == "python" else c for c in job["cmd"]]
    _log(f"▶ {job['name']}: {' '.join(job['cmd'])}", state_dir)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    try:
        p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=TIMEOUT)
        out, code = (p.stdout + p.stderr).strip(), p.returncode
    except subprocess.TimeoutExpired as exc:
        out, code = f"逾時 {TIMEOUT // 60} 分鐘，強制結束\n{exc.stdout or ''}", 124
    for line in out.splitlines()[-200:]:
        _log(f"  {job['name']} | {line}", state_dir)
    _log(f"■ {job['name']} 結束碼 {code}", state_dir)
    if code and job.get("notify_on_failure"):
        tail = "\n".join(out.splitlines()[-8:])
        notify.send(f"🚨 執行機工作 {job['name']} 失敗（結束碼 {code}）\n{tail}")
    return code


def load_state(state_dir=STATE_DIR) -> dict:
    p = state_dir / "state.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_state(state: dict, state_dir=STATE_DIR):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def tick(jobs, now, state, state_dir=STATE_DIR, runner=run_job) -> list[str]:
    """跑所有到期的工作（依時間順序），回傳這一輪處理過的工作名稱。"""
    handled = []
    for job in jobs:
        status = due(job, now, state)
        if status is None:
            continue
        if status == "missed":
            _log(f"⚠ {job['name']} 今天 {job['at']} 錯過且超過補跑時限，略過", state_dir)
            state[job["name"] + "#result"] = "錯過（超過補跑時限）"
        else:
            code = runner(job, state_dir)
            state[job["name"] + "#result"] = f"已執行，結束碼 {code}"
        state[job["name"]] = now.date().isoformat()
        save_state(state, state_dir)
        handled.append(job["name"])
    return handled


def ping(url=None, get=requests.get) -> bool:
    """外部心跳。沒設定就略過；失敗（例如正好斷網）不重試、不推播：漏掉 ping 本身就是外部服務要抓的訊號。"""
    url = url if url is not None else os.environ.get("HEALTHCHECK_URL", "")
    if not url:
        return False
    try:
        get(url, timeout=10)
        return True
    except requests.RequestException:
        return False


def _handle_stop(*_):
    global _stop
    _stop = True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--list", action="store_true", help="列出今天的工作狀態")
    ap.add_argument("--once", metavar="JOB", help="立刻執行指定工作")
    args = ap.parse_args(argv)
    jobs = load_jobs()
    if args.list:
        now, state = clock.now(), load_state()
        for j in jobs:
            done_today = state.get(j["name"]) == now.date().isoformat()
            label = state.get(j["name"] + "#result", "已處理") if done_today else {"run": "到期，待執行", "missed": "錯過"}.get(due(j, now, state), "未到")
            print(f"{j['at']}  {j['name']:<18} {label}")
        return 0
    if args.once:
        job = next((j for j in jobs if j["name"] == args.once), None)
        if job is None:
            raise SystemExit(f"沒有工作 {args.once}：{', '.join(j['name'] for j in jobs)}")
        return run_job(job)

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    mode = os.environ.get("RUNNER_MODE", "auto")
    nxt = ", ".join(f"{j['at']} {j['name']}" for j in jobs)
    _log(f"排程啟動（模式 {mode}）：{nxt}")
    notify.send(f"執行機排程已啟動 {clock.now_ts()}（模式 {mode}）\n" + "\n".join(f"{j['at']} {j['name']}" for j in jobs))
    last_ping = None
    while not _stop:
        if last_ping is None or _time.monotonic() - last_ping >= PING_EVERY:   # 放在迴圈裡：工作卡住時也停止 ping
            ping()
            last_ping = _time.monotonic()
        try:
            tick(jobs, clock.now(), load_state())
        except Exception as exc:  # noqa: BLE001 — 排程本身絕不能死
            _log(f"排程錯誤：{type(exc).__name__}: {exc}")
            notify.send(f"🚨 執行機排程錯誤：{type(exc).__name__}: {exc}")
        for _ in range(TICK):
            if _stop:
                break
            _time.sleep(1)
    _log("排程停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
