"""#26 重放：輸入封存（內容定址倉庫）、LLM 錄製回放、完整精度帳本、差異比對。全部離線。

真實資料的端到端重放（產出 → 封存 → 在當天 commit 的 worktree 重放 → 逐位元比對）
以 python tools/replay_day.py 實測；這裡測各零件的契約。
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import replay_day  # noqa: E402
from core.ops import archive  # noqa: E402


@pytest.fixture
def store(tmp_path):
    return tmp_path / "objects"


def test_store_put_get_and_tamper(tmp_path, store):
    f = tmp_path / "a.json"
    f.write_text('{"x": 1}', encoding="utf-8")
    sha = archive.put(f, store)
    assert archive.put(f, store) == sha                                     # 同內容只存一份
    assert archive.get(sha, store) == f.read_bytes()
    archive._obj(sha, store).write_text('{"x": 2}', encoding="utf-8")       # 被改動
    with pytest.raises(archive.ArchiveError, match="hash 不符"):
        archive.get(sha, store)
    with pytest.raises(archive.ArchiveError, match="缺少"):
        archive.get("0" * 64, store)


@pytest.fixture
def produced(tmp_path, store):
    """一次產出：行情（含依據日之後的檔）、休市標記、重訊、benchmark、LLM 紀錄。"""
    market = tmp_path / "market"
    (market / "daily").mkdir(parents=True)
    (market / "revenue").mkdir()
    for d in ("20261022", "20261023", "20261026"):                           # 10/26 在依據日之後，不該收
        (market / "daily" / f"{d}.json").write_text(json.dumps({"date": d}), encoding="utf-8")
    (market / "daily" / "20261021.closed").touch()
    (market / "exrights.json").write_text("[]", encoding="utf-8")
    (market / "revenue" / "2026-09.json").write_text('{"first_seen": {}}', encoding="utf-8")
    etf = tmp_path / "active_etf"
    etf.mkdir()
    (etf / "2026-10-26.json").write_text('{"etfs": {"00981A": {}}}', encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "news_items.json").write_text("[]", encoding="utf-8")
    (out / "event_veto_195012000000.json").write_text("{}", encoding="utf-8")
    (out / "D-Plan_TEAM_11105_2026-10-27.json").write_text('{"plan": 1}', encoding="utf-8")
    result = {"trade_date": "2026-10-27", "as_of": "2026-10-23", "dplan_path": str(out / "D-Plan_TEAM_11105_2026-10-27.json"),
              "snapshot_hash": "sha256:x", "code_version": "git:abc", "run_started_at": "2026-10-26T19:45:01+08:00",
              "run_completed_at": "2026-10-26T19:45:40+08:00", "use_llm": True, "benchmarks_day": "2026-10-26",
              "active_share": {}, "settled": {"holdings": {"2330": 1000}, "cash": 123456789.123456789,
                                               "days_since_rebalance": 2, "alerts": [], "record": {"source": "api"}}}
    path = archive.record(out, result, market=market, active_etf=etf, store=store)
    return json.loads(path.read_text(encoding="utf-8")), tmp_path


def test_record_manifest(produced):
    man, _ = produced
    files = man["files"]
    assert "market/daily/20261023.json" in files and "market/daily/20261026.json" not in files   # 只收依據日以前
    assert man["closed"] == ["20261021"]
    assert {"market/exrights.json", "market/revenue/2026-09.json", "news_items.json",
            "benchmarks/2026-10-26.json", "llm/event_veto_195012000000.json"} <= set(files)
    assert man["settled"]["cash"] == 123456789.123456789                     # 完整精度，不是 ledger.json 的兩位小數
    assert man["timestamps"] == ["2026-10-26T19:45:01+08:00", "2026-10-26T19:45:40+08:00"]
    assert man["dplan_sha256"] == archive.sha256_bytes(b'{"plan": 1}')
    assert man["environment"]["python"] and "lightgbm" in man["environment"]["packages"]


def test_materialize_export_import(produced, store, tmp_path):
    man, _ = produced
    dest = archive.materialize(man, tmp_path / "restored", store)
    assert json.loads((dest / "market" / "daily" / "20261023.json").read_text(encoding="utf-8")) == {"date": "20261023"}
    assert (dest / "market" / "daily" / "20261021.closed").exists()

    mpath = tmp_path / "inputs.json"
    mpath.write_text(json.dumps(man), encoding="utf-8")
    info = archive.export([mpath], tmp_path / "archive.tar.gz", store)
    assert info["objects"] == len(set(man["files"].values()))
    fresh = tmp_path / "fresh_store"
    assert archive.missing(man, fresh)                                       # 審查方一開始沒有內容
    archive.import_tar(tmp_path / "archive.tar.gz", fresh)
    assert archive.missing(man, fresh) == []


# ---------------------------------------------------------------- LLM 錄製回放


def _recording(tmp_path, error=None):
    d = tmp_path / "llm"
    d.mkdir()
    rec = {"system": "SYS", "messages": [{"role": "user", "content": "事件"}],
           "response": {"stop_reason": "end_turn", "stop_details": None,
                        "content": [{"type": "thinking", "thinking": "…"}, {"type": "text", "text": '{"reviews": []}'}]},
           "parsed": {"reviews": []}}
    (d / "event_veto_195012000000.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    if error:
        (d / "event_veto_error.json").write_text(json.dumps({"error": error}, ensure_ascii=False), encoding="utf-8")
    return d


def test_replay_llm_returns_recorded_response(tmp_path):
    from core.models.llm import structured_call
    llm = replay_day.ReplayLLM(_recording(tmp_path))
    resp, data = structured_call(llm, {"model": "m"}, "SYS", [{"role": "user", "content": "事件"}], {})
    assert data == {"reviews": []} and llm.calls == 1
    assert resp.to_dict()["stop_reason"] == "end_turn"                      # llm.record 能照樣落盤


def test_replay_llm_detects_divergence(tmp_path):
    from core.models.llm import structured_call
    llm = replay_day.ReplayLLM(_recording(tmp_path))
    with pytest.raises(replay_day.ReplayMismatch):
        structured_call(llm, {"model": "m"}, "SYS", [{"role": "user", "content": "不同的事件"}], {})
    assert llm.mismatches


def test_replay_llm_reproduces_recorded_failure(tmp_path):
    msg = "LLM 事件否決失敗，當天不做事件調整：TimeoutError: Request timed out"
    d = tmp_path / "llm"
    d.mkdir()
    (d / "event_veto_error.json").write_text(json.dumps({"error": msg}, ensure_ascii=False), encoding="utf-8")
    llm = replay_day.ReplayLLM(d)
    with pytest.raises(Exception) as exc:
        llm.beta.messages.create(system="SYS", messages=[])
    assert f"{type(exc.value).__name__}: {exc.value}" == "TimeoutError: Request timed out"   # 告警文字相同


def test_replay_ledger_keeps_full_precision():
    led = replay_day.ReplayLedger({"holdings": {"2330": "3000"}, "cash": 987654321.987654321,
                                   "days_since_rebalance": None, "record": {"source": "api"}, "alerts": ["x"]})
    s = led.load("2026-10-27", None, None)
    assert s.holdings == {"2330": 3000} and s.cash == 987654321.987654321 and s.alerts == ["x"]


def test_diff_lists_changed_paths(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"orders": [{"shares": 1000}], "x": 1}), encoding="utf-8")
    b.write_text(json.dumps({"orders": [{"shares": 2000}], "x": 1}), encoding="utf-8")
    assert replay_day._diff(a, b) == ["$.orders[0].shares: 1000 ≠ 2000"]
