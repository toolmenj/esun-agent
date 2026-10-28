"""Part D：台北時鐘、交易日曆、提交前把關與上傳紀錄、每日主流程、推播。全部離線。

交易日曆 fixture 是 2026-10 抓的 TWSE 官方休市表；D-Plan 用官方正例（TEAM_042、2026-10-27）。
"""
import json
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import daily  # noqa: E402
from core.data import calendar  # noqa: E402
from core.dplan import submit  # noqa: E402
from core.ops import clock, notify  # noqa: E402
from tests.dplan_factory import write_valid_plan  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "data"
GOLDEN = Path(__file__).parent / "golden" / "D-Plan_TEAM_042_2026-10-27.json"
HOLIDAYS = json.loads((FIX / "twse_holiday_schedule.json").read_text(encoding="utf-8"))
DAY_1023 = json.dumps({"date": "2026-10-23", "quotes": {}, "inst_net_shares": {}})


def at(m, d, h=0, mi=0):
    return datetime(2026, m, d, h, mi, tzinfo=clock.TPE)


@pytest.fixture
def cal(tmp_path):
    """日曆快取目錄：用 fixture 建好快取，之後的呼叫不連網。"""
    root = tmp_path / "calendar"
    calendar.closed_days(2026, root, fetch=lambda: HOLIDAYS)
    return root


# ---------------------------------------------------------------- 時鐘與日曆


def test_clock_is_taipei():
    assert clock.now().utcoffset() == timedelta(hours=8)
    assert clock.now_ts().endswith("+08:00")


def test_holiday_table_keeps_trading_days(cal):
    closed = calendar.closed_days(2026, cal)
    assert "2026-10-26" in closed and "2026-02-12" in closed                # 光復節補假、春節前只辦交割
    assert "2026-01-02" not in closed and "2026-02-11" not in closed        # 表上的「開始交易日」「最後交易日」照常交易
    assert not calendar.is_trading_day(date(2026, 10, 26), cal)
    assert calendar.next_trading_day(date(2026, 10, 23), cal) == date(2026, 10, 27)
    days = calendar.trading_days(date(2026, 10, 27), date(2026, 11, 27), cal)
    assert len(days) == 24                                                  # 初賽 24 個交易日


def test_calendar_cache_fallback(tmp_path):
    root = tmp_path / "cal"
    with pytest.raises(calendar.CalendarError):                             # 沒有快取又抓不到 → 拋錯
        calendar.closed_days(2026, root, fetch=lambda: (_ for _ in ()).throw(RuntimeError("斷網")))
    calendar.closed_days(2026, root, fetch=lambda: HOLIDAYS)
    stale = json.loads((root / "holidays_2026.json").read_text(encoding="utf-8"))
    stale["fetched_at"] = "2026-01-01T00:00:00+08:00"                       # 快取過期但抓不到 → 用舊快取
    (root / "holidays_2026.json").write_text(json.dumps(stale), encoding="utf-8")
    assert "2026-10-26" in calendar.closed_days(2026, root, fetch=lambda: (_ for _ in ()).throw(RuntimeError("斷網")))


# ---------------------------------------------------------------- 提交前把關


@pytest.fixture
def day(tmp_path, monkeypatch):
    """官方正例當作系統產出：logs/runs/2026-10-27/versions/1945/。"""
    monkeypatch.setattr(submit, "team_id", lambda: "TEAM_042")
    v = tmp_path / "runs" / "2026-10-27" / "versions" / "1945"
    v.mkdir(parents=True)
    write_valid_plan(v / GOLDEN.name)
    (v / "findings.json").write_text("[]", encoding="utf-8")
    return v


def test_window_starts_previous_calendar_day():
    opened, closes = submit.window("2026-10-27")
    assert opened == at(10, 26, 19, 30) and closes == at(10, 27, 8, 55)
    assert submit.window("2026-11-02")[0] == at(11, 1, 19, 30)                # 週一的窗口從週日晚上開始


def test_preflight_passes_fully_validated_portfolio(day, cal):
    blocks, warns = submit.preflight(day / GOLDEN.name, "2026-10-27", now=at(10, 27, 8, 0), cal_root=cal)
    assert blocks == [] and warns == []


def test_preflight_blocks(day, cal, monkeypatch):
    f = day / GOLDEN.name
    assert any("截止" in b for b in submit.preflight(f, "2026-10-27", now=at(10, 27, 9, 0), cal_root=cal)[0])
    assert any("run_completed_at" in b for b in submit.preflight(f, "2026-10-27", now=at(10, 27, 7, 0), cal_root=cal)[0])
    assert any("檔名" in b for b in submit.preflight(f, "2026-10-28", now=at(10, 27, 8, 0), cal_root=cal)[0])
    monkeypatch.setattr(submit, "team_id", lambda: "TEAM_11105")
    assert any("team_id" in b for b in submit.preflight(f, "2026-10-27", now=at(10, 27, 8, 0), cal_root=cal)[0])


def test_preflight_findings_levels(day, cal):
    f = day / GOLDEN.name
    (day / "findings.json").write_text(json.dumps([{"level": "WARN", "code": "C2", "message": "現金比例超過 25%"}]), encoding="utf-8")
    blocks, warns = submit.preflight(f, "2026-10-27", now=at(10, 27, 8, 0), cal_root=cal)
    assert blocks == [] and any("C2" in w for w in warns)             # 警告通知但不阻止上傳
    (day / "findings.json").write_text(json.dumps([{"level": "REJECT", "code": "C1", "message": "schema"}]), encoding="utf-8")
    assert submit.preflight(f, "2026-10-27", now=at(10, 27, 8, 0), cal_root=cal)[0]
    (day / "findings.json").unlink()
    assert any("findings.json" in b for b in submit.preflight(f, "2026-10-27", now=at(10, 27, 8, 0), cal_root=cal)[0])


def test_mark_ready_and_record_upload(day):
    runs = day.parents[2]
    submit.mark_ready(day / GOLDEN.name, "2026-10-27", "1945", [], runs)
    ptr = submit.ready("2026-10-27", runs)
    assert ptr["file"] == GOLDEN.name and (runs / "2026-10-27" / GOLDEN.name).exists()
    rec = submit.record_upload("2026-10-27", "競技場顯示成功", runs, now=at(10, 27, 8, 0))
    assert rec["in_window"] and rec["sha256"] == ptr["sha256"]
    assert not submit.record_upload("2026-10-27", "", runs, now=at(10, 27, 9, 0))["in_window"]
    (runs / "2026-10-27" / GOLDEN.name).write_text("{}", encoding="utf-8")   # 有人改了檔案
    with pytest.raises(SystemExit, match="hash"):
        submit.record_upload("2026-10-27", "", runs, now=at(10, 27, 8, 0))


def test_record_upload_daily_limit(day, monkeypatch):
    runs = day.parents[2]
    submit.mark_ready(day / GOLDEN.name, "2026-10-27", "1945", [], runs)
    monkeypatch.setattr(submit, "DAILY_LIMIT", 2)
    submit.record_upload("2026-10-27", "", runs, now=at(10, 27, 8, 0))
    submit.record_upload("2026-10-27", "", runs, now=at(10, 27, 8, 1))
    with pytest.raises(SystemExit, match="上限"):
        submit.record_upload("2026-10-27", "", runs, now=at(10, 27, 8, 2))


# ---------------------------------------------------------------- 每日主流程


def test_target_date(cal):
    assert daily.target_date(at(10, 16, 19, 45), cal) is None                # 週五晚上：週一的窗口還沒開
    assert daily.target_date(at(10, 18, 19, 45), cal) == date(2026, 10, 19)  # 週日晚上產出週一
    assert daily.target_date(at(10, 19, 7, 15), cal) == date(2026, 10, 19)   # 早上補跑當天
    assert daily.target_date(at(10, 19, 9, 0), cal) == date(2026, 10, 20)    # 過了截止就做明天
    assert daily.target_date(at(10, 25, 19, 45), cal) is None                # 10/26 休市
    assert daily.target_date(at(10, 26, 19, 45), cal) == date(2026, 10, 27)
    assert daily.expected_as_of(date(2026, 10, 27), cal) == date(2026, 10, 23)


@pytest.fixture
def env(tmp_path, monkeypatch, cal):
    """假的 run_day：把官方正例當產出，記錄呼叫次數；推播改成收集訊息。"""
    monkeypatch.setattr(submit, "team_id", lambda: "TEAM_042")
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, file=None: sent.append((text, file)) or True)
    monkeypatch.setattr(notify, "fetch_documents", lambda dest: [])
    monkeypatch.setattr(daily.datapack, "download", lambda inbox: Path(inbox) / "auto_none.json")
    market = tmp_path / "market"
    (market / "daily").mkdir(parents=True)
    calls, llm = [], []

    def fake_run(t, out_dir, runs_dir, quiet, use_llm=False, **kw):
        calls.append(t)
        llm.append(use_llm)
        out_dir.mkdir(parents=True, exist_ok=True)
        write_valid_plan(out_dir / GOLDEN.name)
        (out_dir / "findings.json").write_text("[]", encoding="utf-8")
        (out_dir / "ledger.json").write_text(json.dumps({"source": "api"}), encoding="utf-8")
        (out_dir / "portfolio.json").write_text(json.dumps({"rebalance_day": True}), encoding="utf-8")
        return {"as_of": daily.expected_as_of(date.fromisoformat(t), cal).isoformat(),
                "alerts": [], "dplan_path": str(out_dir / GOLDEN.name), "decisions": 21,
                "orders": 21, "no_trade": 0, "calibration": {"mode": "weighted"}, "tech_share": 0.9,
                "active_share": {"min": 0.6}, "code_version": "git:abc1234"}

    kw = dict(rehearsal=True, use_git=False, runs=tmp_path / "runs", market=market, cal_root=cal, run=fake_run,
              clock_now=lambda: at(10, 27, 8, 0), log=lambda *a: None, inbox=tmp_path / "datapack")
    return {"kw": kw, "calls": calls, "llm": llm, "sent": sent, "market": market, "runs": tmp_path / "runs",
            "inbox": tmp_path / "datapack"}


def test_produce_promotes_one_version(env):
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    assert daily.produce(at(10, 26, 19, 45), **env["kw"]) == 0
    day = env["runs"] / "2026-10-27"
    assert (day / "SUBMIT.json").exists() and (day / "ledger.json").exists() and (day / "portfolio.json").exists()
    assert (day / "versions" / "1945" / "run.json").exists()
    assert env["sent"][0][1] == day / GOLDEN.name                          # 推播附上要上傳的那一個檔案
    assert daily.produce(at(10, 26, 20, 30), **env["kw"]) == 0              # 已有待上傳檔案：不產第二版
    assert env["calls"] == ["2026-10-27"]


def test_produce_uses_llm_by_default(env, monkeypatch):
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    monkeypatch.delenv("RUNNER_LLM", raising=False)
    daily.produce(at(10, 26, 19, 45), **env["kw"])
    monkeypatch.setenv("RUNNER_LLM", "0")
    daily.produce(at(10, 26, 19, 45), force=True, **env["kw"])
    assert env["llm"] == [True, False]


def test_produce_stale_data_stops(env):
    collected = []
    with pytest.raises(daily.Stop, match="收盤行情抓不到"):
        daily.produce(at(10, 26, 19, 45), collect=lambda *a: collected.append(a), **env["kw"])
    assert collected and env["calls"] == []                                # 先補抓一次，仍沒有就不產出
    assert not (env["runs"] / "2026-10-27" / "SUBMIT.json").exists()


def test_produce_typhoon_closure_counts_as_ready(env):
    (env["market"] / "daily" / "20261023.closed").touch()                   # 交易所臨時休市
    assert daily.produce(at(10, 26, 19, 45), **env["kw"]) == 0


def test_produce_blocked_version_is_not_promoted(env, monkeypatch):
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    monkeypatch.setattr(submit, "preflight", lambda *a, **k: (["結構檢查 C1：schema"], []))
    with pytest.raises(daily.Stop, match="未通過提交前檢查"):
        daily.produce(at(10, 26, 19, 45), **env["kw"])
    assert not (env["runs"] / "2026-10-27" / "SUBMIT.json").exists()


def test_produce_refuses_outside_contest_unless_rehearsal(env):
    kw = {**env["kw"], "rehearsal": False, "use_git": False}
    with pytest.raises(daily.Stop) as exc:
        daily.produce(at(10, 19, 19, 45), **kw)                             # 開賽前寫 logs/runs 會汙染正式帳本
    assert exc.value.code == 0 and env["calls"] == []


def contest_day2(env):
    """正式模式、10/27 已有帳：目標 10/28，依據 10/27 收盤。"""
    (env["market"] / "daily" / "20261027.json").write_text(DAY_1023, encoding="utf-8")
    (env["runs"] / "2026-10-27").mkdir(parents=True)
    (env["runs"] / "2026-10-27" / "ledger.json").write_text("{}", encoding="utf-8")
    return {**env["kw"], "rehearsal": False}


def test_produce_waits_for_datapack_in_evening(env):
    with pytest.raises(daily.Stop, match="等結算後的資料包") as exc:
        daily.produce(at(10, 27, 19, 45), **contest_day2(env))
    assert exc.value.code == 2 and env["calls"] == []


def test_produce_runs_when_datapack_arrived(env, monkeypatch):
    env["inbox"].mkdir()
    pack = {"doc_type": "DataPack", "team_id": daily.datapack.TEAM_ID, "trade_date": "2026-10-28",
            "as_of_date": "2026-10-27", "generated_at": "2026-10-27T19:00:00+08:00", "missing": [],
            "account": {"cash": 1e8, "nav_tradable": 1e9}, "holdings": []}
    (env["inbox"] / "1_DataPack_86_2026-10-28.json").write_text(json.dumps(pack), encoding="utf-8")
    monkeypatch.setattr(submit, "preflight", lambda *a, **k: ([], []))
    daily.produce(at(10, 27, 19, 45), **contest_day2(env))
    assert env["calls"] == ["2026-10-28"]


def test_produce_falls_back_in_the_morning_without_datapack(env, monkeypatch):
    monkeypatch.setattr(submit, "preflight", lambda *a, **k: ([], []))
    daily.produce(at(10, 28, 7, 20), **contest_day2(env))                  # 07:20 仍沒有：照常產出（帳本判定零交易）
    assert env["calls"] == ["2026-10-28"]


def test_receive_datapack_notifies_when_download_fails(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, file=None: sent.append(text) or True)
    monkeypatch.setattr(notify, "fetch_documents", lambda dest: [])

    def down(inbox):
        raise daily.datapack.DataPackError("自動下載資料包失敗：ConnectionError: x")

    monkeypatch.setattr(daily.datapack, "download", down)
    assert "沒有 2026-10-28 的資料包" in daily.receive_datapack("2026-10-28", "2026-10-27", tmp_path, log=lambda *a: None)
    assert len(sent) == 1 and "自動下載資料包失敗" in sent[0] and "轉傳給這個 bot" in sent[0]


def test_receive_datapack_acknowledges_forwarded_file(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, file=None: sent.append(text) or True)
    monkeypatch.setattr(daily.datapack, "download", lambda inbox: Path(inbox) / "auto_none.json")

    def fetch(dest):
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / "5_DataPack_86_2026-10-22.json"
        p.write_text((ROOT / "docs" / "official" / "DataPack_TEAM_11105_2026-10-22_test.json").read_text(encoding="utf-8"),
                     encoding="utf-8")
        return [p]

    monkeypatch.setattr(notify, "fetch_documents", fetch)
    reason = daily.receive_datapack("2026-10-22", "2026-10-21", tmp_path / "inbox", log=lambda *a: None)
    assert "還沒有結算資料" in reason
    assert sent and "交易日 2026-10-22" in sent[0] and "缺 prev_settlement" in sent[0]


def recheck_env(env, adjust_after=None, fail=False):
    """晚上 19:45 產出 10/27 的版本後，換成早上重跑用的假 run_day：記錄 news_until，回傳指定的事件調整。"""
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    assert daily.produce(at(10, 26, 19, 45), **env["kw"]) == 0
    evening = env["kw"]["run"]
    seen = []

    def morning(t, **kw):
        seen.append(kw.get("news_until"))
        if fail:
            raise RuntimeError("LLM 逾時")
        r = evening(t, **kw)
        r["event_adjust"] = adjust_after or {}
        return r

    kw = {**env["kw"], "run": morning}
    kw.pop("clock_now")
    return kw, seen


def test_recheck_keeps_evening_version_when_events_unchanged(env):
    kw, seen = recheck_env(env)
    assert daily.recheck(at(10, 27, 7, 22), clock_now=lambda: at(10, 27, 8, 0), **kw) == 0
    ptr = submit.ready("2026-10-27", env["runs"])
    assert ptr["version"] == "1945" and seen == ["2026-10-27T07:22:00+08:00"]
    assert (env["runs"] / "2026-10-27" / "versions" / "0722" / "run.json").exists()   # 重跑結果留存備查
    assert len(env["sent"]) == 1                                                       # 只有晚上那則


def test_recheck_switches_version_when_premarket_news_changes_events(env):
    kw, _ = recheck_env(env, adjust_after={"4979": "veto"})
    assert daily.recheck(at(10, 27, 7, 22), clock_now=lambda: at(10, 27, 8, 0), **kw) == 0
    assert submit.ready("2026-10-27", env["runs"])["version"] == "0722"
    text, file = env["sent"][-1]
    assert "盤前重訊改版" in text and "4979 無 → veto" in text and file is not None


def test_recheck_failure_keeps_evening_version(env):
    kw, _ = recheck_env(env, fail=True)
    assert daily.recheck(at(10, 27, 7, 22), clock_now=lambda: at(10, 27, 8, 0), **kw) == 1
    assert submit.ready("2026-10-27", env["runs"])["version"] == "1945"
    assert "盤前重跑失敗" in env["sent"][-1][0]


def test_recheck_without_designated_file_does_nothing(env):
    kw = {**env["kw"]}
    kw.pop("clock_now")
    assert daily.recheck(at(10, 27, 7, 22), **kw) == 0 and env["calls"] == []


class FakeResp:
    def __init__(self, status, body):
        self.status_code, self.ok, self._body, self.text = status, status < 400, body, json.dumps(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(str(self.status_code))


class FakeBackend:
    """假的後台：記錄送出的內容，回應收件；today 可改成回讀不符。"""
    def __init__(self, status=201, today_id=None):
        self.posted, self.status, self.today_id, self.cookies = [], status, today_id, {"csrftoken": "c"}

    def post(self, url, data, timeout, headers):
        self.posted.append(data)
        return FakeResp(self.status, {"id": 269, "status": "received", "attempt_no": len(self.posted),
                                      "counts": {"bad": 0, "warn": 0, "pass": 11}, "attempts_remaining": 24})

    def get(self, url, timeout):
        return FakeResp(200, {"dplan": {"status": "received", "submission_id": self.today_id or 269}})


@pytest.fixture
def produced(env, monkeypatch):
    """10/26 19:45 產出 10/27 的檔案；後台登入改成假的。"""
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    daily.produce(at(10, 26, 19, 45), **env["kw"])
    backend = FakeBackend()
    monkeypatch.setattr(submit.datapack, "login", lambda session=None: session or backend)
    # 固定官方交易日曆，所有 upload() 邊界重驗都保持離線。
    original_is_trading_day = submit.calendar.is_trading_day
    monkeypatch.setattr(submit.calendar, "is_trading_day",
                        lambda d, *a, **k: original_is_trading_day(d, root=env["kw"]["cal_root"]))
    return {**env, "backend": backend}


def test_upload_sends_designated_file_and_records(produced):
    runs, b = produced["runs"], produced["backend"]
    rec = submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24))
    ptr = submit.ready("2026-10-27", runs)
    assert b.posted == [(runs / "2026-10-27" / ptr["file"]).read_bytes()]          # 原檔位元組，不重新序列化
    assert rec["submission_id"] == 269 and rec["in_window"] and submit.uploaded("2026-10-27", runs)


def test_upload_refuses_before_sending(produced, monkeypatch):
    runs, b = produced["runs"], produced["backend"]
    with pytest.raises(submit.UploadError, match="窗口"):
        submit.upload("2026-10-27", runs, now=at(10, 27, 9, 0))
    monkeypatch.setattr(submit, "DAILY_LIMIT", 0)
    with pytest.raises(submit.UploadError, match="上限"):
        submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24))
    (runs / "2026-10-27" / submit.ready("2026-10-27", runs)["file"]).write_text("{}", encoding="utf-8")
    with pytest.raises(submit.UploadError, match="hash"):
        submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24))
    assert b.posted == [] and submit.submissions("2026-10-27", runs) == []


def test_upload_readback_mismatch_is_not_recorded(produced):
    runs = produced["runs"]
    with pytest.raises(submit.UploadError, match="回讀不符"):
        submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24), session=FakeBackend(today_id=1))
    with pytest.raises(submit.UploadError, match="平台回 400"):
        submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24), session=FakeBackend(status=400))
    assert submit.submissions("2026-10-27", runs) == []


def test_upload_step(produced, monkeypatch, cal):
    runs, sent, b = produced["runs"], produced["sent"], produced["backend"]
    assert daily.upload(at(10, 27, 7, 24), runs, rehearsal=True, cal_root=cal) == 0 and b.posted == []   # 強制演練不上傳
    assert daily.upload(at(10, 27, 7, 24), runs, cal_root=cal) == 0
    assert "已自動上傳" in sent[-1][0] and len(b.posted) == 1
    assert daily.upload(at(10, 27, 8, 10), runs, cal_root=cal) == 0 and len(b.posted) == 1              # 同版本不重傳
    assert daily.remind(at(10, 27, 7, 25), runs, cal) == 0 and daily.escalate(at(10, 27, 8, 40), runs, cal) == 0


def test_upload_step_failure_asks_for_manual_upload(produced, monkeypatch, cal):
    runs, sent = produced["runs"], produced["sent"]
    monkeypatch.setattr(submit.datapack, "login", lambda session=None: (_ for _ in ()).throw(
        submit.datapack.DataPackError("登入後台失敗：ConnectionError: x")))
    assert daily.upload(at(10, 27, 7, 24), runs, cal_root=cal) == 2
    text, file = sent[-1]
    assert "自動上傳失敗" in text and "手動上傳" in text and file is not None
    assert daily.escalate(at(10, 27, 8, 40), runs, cal) == 2


def test_rehearsal_does_not_upload_or_alarm(env, monkeypatch, cal):
    """開賽前演練：產出後不上傳（平台演練窗口只收 10/27）；remind 不叫人上傳、escalate 不告警。"""
    backend = FakeBackend()
    monkeypatch.setattr(submit.datapack, "login", lambda session=None: backend)
    monkeypatch.setattr(submit, "preflight", lambda *a, **k: ([], []))
    (env["market"] / "daily" / "20261021.json").write_text(DAY_1023.replace("2026-10-23", "2026-10-21"), encoding="utf-8")
    kw = {**env["kw"], "rehearsal": None, "clock_now": lambda: at(10, 21, 19, 45)}
    sent = []
    monkeypatch.setattr(daily.notify, "send", lambda text, file=None: sent.append((text, file)))
    daily.produce(at(10, 21, 19, 45), **kw)
    assert submit.ready("2026-10-22", env["runs"]) and backend.posted == [] and not submit.uploaded("2026-10-22", env["runs"])
    sent.clear()
    assert daily.remind(at(10, 22, 7, 25), env["runs"], cal, rehearsal=True) == 0
    assert len(sent) == 1 and "不需上傳" in sent[0][0] and sent[0][1] is None
    assert daily.escalate(at(10, 22, 8, 40), env["runs"], cal, rehearsal=True) == 0 and len(sent) == 1


def test_auto_mode_switches_on_contest_start():
    assert daily.is_rehearsal("2026-10-23", "auto") and not daily.is_rehearsal("2026-10-27", "auto")
    assert daily.is_rehearsal("2026-10-27", "rehearsal") and not daily.is_rehearsal("2026-10-20", "live")


def test_remind_and_escalate(env, cal):
    runs = env["runs"]
    assert daily.remind(at(10, 27, 7, 20), runs, cal) == 2                  # 交易日卻沒有待上傳檔案
    assert "沒有可上傳" in env["sent"][-1][0]
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    daily.produce(at(10, 26, 19, 45), **env["kw"])
    assert daily.remind(at(10, 27, 7, 20), runs, cal) == 0 and env["sent"][-1][1] is not None
    assert daily.escalate(at(10, 27, 8, 40), runs, cal) == 2
    submit.record_upload("2026-10-27", "", runs, now=at(10, 27, 8, 0))
    assert daily.escalate(at(10, 27, 8, 40), runs, cal) == 0
    assert daily.remind(at(10, 26, 7, 20), runs, cal) == 0                  # 休市日不提醒


# ---------------------------------------------------------------- 推播


def test_notify_without_config_does_not_fail(monkeypatch):
    monkeypatch.setattr(notify, "_config", lambda: ("", ""))
    assert notify.send("hi") is False


def test_notify_hides_token_in_errors(monkeypatch, capsys):
    import requests
    monkeypatch.setattr(notify, "_config", lambda: ("123:SECRET", "42"))

    def boom(url, **kw):
        raise requests.ConnectionError(f"failed to reach {url}")

    monkeypatch.setattr(requests, "post", boom)
    assert notify.send("hi") is False
    err = capsys.readouterr().err
    assert "SECRET" not in err and "<token>" in err


def test_fetch_documents_only_from_own_chat(tmp_path, monkeypatch):
    import requests
    monkeypatch.setattr(notify, "_config", lambda: ("123:SECRET", "42"))
    updates = [{"update_id": 7, "message": {"chat": {"id": 42}, "document": {"file_id": "a", "file_name": "DataPack_86_2026-10-28.json"}}},
               {"update_id": 8, "message": {"chat": {"id": 99}, "document": {"file_id": "b", "file_name": "evil.json"}}},
               {"update_id": 9, "message": {"chat": {"id": 42}, "text": "hi"}}]
    calls = []

    def call(method, token, data, files=None):
        calls.append((method, data))
        return {"result": updates} if method == "getUpdates" else {"result": {"file_path": "documents/f.json"}}

    class Resp:
        content = b'{"doc_type": "DataPack"}'

        def raise_for_status(self):
            pass

    monkeypatch.setattr(notify, "_call", call)
    monkeypatch.setattr(requests, "get", lambda url, timeout: Resp())
    saved = notify.fetch_documents(tmp_path)
    assert [p.name for p in saved] == ["7_DataPack_86_2026-10-28.json"]       # 別人傳的檔案不收
    assert (tmp_path / ".telegram_offset").read_text() == "10"               # 下次從 10 開始，不重複下載
    updates.clear()
    assert notify.fetch_documents(tmp_path) == []
    assert calls[-1] == ("getUpdates", {"offset": 10, "timeout": 0})


# ---------------------------------------------------------------- 執行機排程


import scheduler  # noqa: E402


def test_schedule_file_is_valid():
    jobs = scheduler.load_jobs()
    names = [j["name"] for j in jobs]
    assert names[0] == "collect-morning" and "produce-evening" in names
    evening = {j["name"]: j["_at"] for j in jobs}
    assert evening["collect-evening"] < evening["produce-evening"]          # 先抓資料再產出
    assert (evening["collect-morning"] < evening["produce-morning"] < evening["recheck-morning"]
            < evening["upload-morning"] < evening["remind"] < evening["upload-retry"] < evening["escalate"])
    assert all(Path(ROOT / c).exists() for j in jobs for c in j["cmd"] if c.endswith(".py"))


def test_due_and_catch_up():
    job = {"name": "produce-evening", "at": "19:45", "_at": (19, 45), "grace_minutes": 720}
    assert scheduler.due(job, at(10, 26, 19, 0), {}) is None                 # 還沒到
    assert scheduler.due(job, at(10, 26, 19, 46), {}) == "run"
    assert scheduler.due(job, at(10, 27, 2, 0), {}) is None                  # 隔天凌晨：新的一天還沒到 19:45
    assert scheduler.due(job, at(10, 26, 23, 0), {"produce-evening": "2026-10-26"}) is None   # 今天跑過
    short = {**job, "grace_minutes": 10}
    assert scheduler.due(short, at(10, 26, 20, 0), {}) == "missed"           # 超過補跑時限


def test_tick_runs_in_order_and_persists(tmp_path):
    jobs = scheduler.load_jobs()
    ran = []
    state = {}
    handled = scheduler.tick(jobs, at(10, 26, 19, 50), state, tmp_path, runner=lambda j, d: ran.append(j["name"]) or 0)
    assert ran == ["collect-evening", "produce-evening"]                     # 早上的工作今天錯過太久 → 只記錄不跑
    assert "escalate" in handled and "escalate" not in ran
    again = scheduler.tick(jobs, at(10, 26, 19, 55), scheduler.load_state(tmp_path), tmp_path,
                           runner=lambda j, d: ran.append(j["name"]) or 0)
    assert again == [] and len(ran) == 2                                     # 重啟後不重跑


def test_run_job_notifies_on_failure(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, file=None: sent.append(text) or True)
    job = {"name": "collect-evening", "cmd": ["python", "-c", "import sys; print('TWSE 被擋'); sys.exit(1)"],
           "notify_on_failure": True}
    assert scheduler.run_job(job, tmp_path) == 1
    assert "collect-evening" in sent[0] and "TWSE 被擋" in sent[0]
    assert "TWSE 被擋" in next(tmp_path.glob("*.log")).read_text(encoding="utf-8")


def test_heartbeat(env, cal):
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    daily.heartbeat(at(10, 24, 12, 0), env["runs"], env["market"], cal, log=lambda *a: None)
    text = env["sent"][-1][0]
    assert "執行機正常" in text and "20261023" in text and "明天不是交易日" in text   # 週六中午
    daily.heartbeat(at(10, 26, 12, 0), env["runs"], env["market"], cal, log=lambda *a: None)
    assert "2026-10-27（正式" in env["sent"][-1][0]                                 # 10/26 中午：今晚產出第一份正式


# ---------------------------------------------------------------- 外部監控（執行機斷網時也能告警）


import watchdog  # noqa: E402


def test_ping(monkeypatch):
    calls = []
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    assert scheduler.ping(get=lambda url, timeout: calls.append(url)) is False and calls == []   # 沒設定就略過
    assert scheduler.ping("https://hc.example/abc", get=lambda url, timeout: calls.append((url, timeout))) is True
    assert calls == [("https://hc.example/abc", 10)]

    def down(url, timeout):
        raise requests.ConnectionError("Failed to resolve")
    assert scheduler.ping("https://hc.example/abc", get=down) is False      # 斷網：不丟例外，排程照跑


def test_publish_outside_repo_returns_error(produced):
    runs = produced["runs"]
    submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24))
    assert submit.publish("2026-10-27", "x", runs)                            # 不在 repo 裡：回傳錯誤，不丟例外
    assert submit.publish("2026-10-28", "x", runs) is None                    # 沒有上傳紀錄：不 commit


def test_upload_step_publishes_record(produced, monkeypatch, cal):
    runs, sent = produced["runs"], produced["sent"]
    pushed = []
    monkeypatch.setattr(submit, "publish", lambda t, message, runs: pushed.append((t, message)) or None)
    assert daily.upload(at(10, 27, 7, 24), runs, cal_root=cal) == 0 and pushed == []          # 預設不碰 git（測試、--no-git）
    assert daily.upload(at(10, 27, 8, 10), runs, cal_root=cal, use_git=True) == 0
    assert pushed == [("2026-10-27", "[upload] 2026-10-27 上傳紀錄")]                       # 已上傳：補推之前沒推上去的紀錄

    monkeypatch.setattr(submit, "publish", lambda t, message, runs: "git push 失敗：Could not resolve host")
    (runs / "2026-10-27" / "submissions.jsonl").unlink()
    assert daily.upload(at(10, 27, 8, 11), runs, cal_root=cal, use_git=True) == 0             # push 失敗不影響上傳
    assert "上傳紀錄 push 失敗" in sent[-1][0]


def test_watchdog(produced, cal):
    runs, alerts = produced["runs"], []
    kw = dict(runs=runs, cal_root=cal, send=alerts.append)
    assert "沒有上傳紀錄" in watchdog.check("2026-10-27", runs)
    assert watchdog.main(["--date", "2026-10-27"], **kw) == 1 and "08:55 截止" in alerts[-1]
    submit.upload("2026-10-27", runs, now=at(10, 27, 7, 24))
    assert watchdog.check("2026-10-27", runs) is None
    assert watchdog.main(["--date", "2026-10-27"], **kw) == 0
    assert "SUBMIT.json" in watchdog.check("2026-10-28", runs)              # 執行機沒產出（或斷網推不上來）
    assert watchdog.main(["--date", "2026-11-01"], **kw) == 0               # 週日不檢查
    assert watchdog.main(["--date", "2026-10-26"], **kw) == 0               # 開賽前不檢查
    assert len(alerts) == 1


def test_watchdog_calendar_unavailable_checks_weekdays(monkeypatch):
    def broken(d, **kw):
        raise calendar.CalendarError("openapi 連不上")
    monkeypatch.setattr(watchdog.calendar, "is_trading_day", broken)
    assert watchdog.is_trading_day(date(2026, 10, 28))[0] is True           # 寧可誤報也不漏報
    assert watchdog.is_trading_day(date(2026, 11, 1))[0] is False


@pytest.mark.parametrize("code", ["C1b", "C2", "C9", "C-UNIV", "C-CNT", "C-WGT", "C-CASH",
                                  "A-NAV", "A-GROUP", "A-THEME", "A-EVENT", "A-AS"])
def test_warning_still_uploads_and_notifies(produced, monkeypatch, cal, code):
    from core.dplan.validator import Finding, WARN
    runs = produced["runs"]
    day = runs / "2026-10-27"
    (day / "findings.json").write_text(json.dumps([
        {"level": "WARN", "code": code, "message": "提醒"}]))
    monkeypatch.setattr(submit, "audit_file", lambda *a, **k: [Finding(code, WARN, "提醒")])
    assert daily.upload(at(10, 27, 7, 24), runs, cal_root=cal) == 0
    assert len(produced["backend"].posted) == 1
    assert code in produced["sent"][-1][0]
    assert "本地檢查提醒" in produced["sent"][-1][0]


def test_missing_audit_context_notifies_without_blocking(day, cal):
    (day / "validation_state.json").unlink()
    blocks, warns = submit.preflight(day / GOLDEN.name, "2026-10-27", now=at(10, 27, 8), cal_root=cal)
    assert blocks == []
    assert any("未完成完整重驗" in w for w in warns)


def test_reject_still_stops_before_backend(produced, monkeypatch, cal):
    from core.dplan.validator import Finding, REJECT
    monkeypatch.setattr(submit, "audit_file", lambda *a, **k: [Finding("C13", REJECT, "超賣")])
    assert daily.upload(at(10, 27, 7, 24), produced["runs"], cal_root=cal) == 2
    assert produced["backend"].posted == []
    assert "停止上傳" in produced["sent"][-1][0]


def test_preflight_ignores_runner_logs(monkeypatch):
    """10/28：盤前改版 commit 了當日資料夾，之後追加的上傳紀錄讓工作目錄「不乾淨」，擋了整晚的產出。"""
    status = {"out": ""}

    def fake_git(*args, check=True):
        if args[0] == "branch":
            return "main"
        if args[0] == "status":
            return status["out"]
        return ""
    monkeypatch.setattr(daily, "git", fake_git)
    status["out"] = "M logs/runs/2026-10-28/submissions.jsonl"                 # git() 會 strip：第一行開頭空白被吃掉
    daily.git_preflight()
    status["out"] = "M logs/runs/2026-10-28/submissions.jsonl\n M tools/daily.py"
    with pytest.raises(daily.Stop, match="tools/daily.py"):
        daily.git_preflight()                                                  # 程式碼有改動照樣擋


def test_produce_uploads_with_time_after_run(env, monkeypatch):
    """10/29 00:25：用工作開始時間上傳，早於 run_completed_at，提交前重驗判「晚於現在」擋下。"""
    (env["market"] / "daily" / "20261023.json").write_text(DAY_1023, encoding="utf-8")
    seen = []
    monkeypatch.setattr(daily, "upload", lambda now, *a, **k: seen.append(now) or 0)
    daily.produce(at(10, 26, 19, 45), **env["kw"])
    assert seen == [at(10, 27, 8, 0)]                                          # env 的 clock_now，不是工作開始的 19:45
