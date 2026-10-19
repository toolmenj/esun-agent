"""監控面板（#22）的計數：成功繳交、警告、Active Share 連續違反、價格波動超限寬限。"""
import json

import yaml

from tools.make_monitor import ROOT, build, counters, drift_streaks, streak

RULES = yaml.safe_load((ROOT / "rules" / "compliance.yaml").read_text(encoding="utf-8"))


def day(date, as_min=0.5, warns=(), submittable=True, receipt=None):
    return {"date": date, "as_min": as_min, "warns": list(warns), "submittable": submittable, "receipt": receipt}


def test_streak_counts_only_the_tail():
    assert streak([True, False, True, True]) == 2 and streak([True, False]) == 0 and streak([]) == 0


def test_active_share_streak_and_estimated_counts():
    days = [day("d1", 0.15), day("d2", 0.5, warns=["[C-CASH] x"]), day("d3", 0.19, submittable=False), day("d4", 0.18)]
    c = counters(days, RULES)
    assert c["as_streak"] == 2 and not c["official"]
    assert c["ok"] == 3 and c["failed"] == 1 and c["fail_budget"] == 1
    assert c["warn_days"] == 2                       # 一天有 WARN、一天不可提交


def test_receipts_override_estimates():
    days = [day("d1", warns=["[C-CASH] x"], receipt={"accepted": True, "warnings": []}),
            day("d2", receipt={"accepted": False, "warnings": ["未繳交"]})]
    c = counters(days, RULES)
    assert c["official"] and c["ok"] == 1 and c["warn_days"] == 1


def test_price_drift_streak_per_ticker():
    w = "[C-WGT] 2454 委託後權重 10.4% 超過上限 10%（價格波動造成，5 個交易日內須減碼）"
    days = [day("d1", warns=[w]), day("d2", warns=[w]), day("d3", warns=[w, w.replace("2454", "3017")])]
    assert drift_streaks(days) == {"2454": 3, "3017": 1}


def test_build_reads_run_dirs(tmp_path):
    for i, (d, nav) in enumerate([("2026-10-26", 1e9), ("2026-10-27", 1.02e9)]):
        p = tmp_path / d
        p.mkdir()
        (p / "ledger.json").write_text(json.dumps({"as_of": f"2026-10-2{3 + i}", "nav_prev_close": nav, "cash": 5e7,
                                                   "holdings": {"2330": 1000}}), encoding="utf-8")
        (p / "findings.json").write_text("[]", encoding="utf-8")
    data = build(tmp_path, "2026-10-26", "2026-11-27", None)
    assert [p["ret"] for p in data["nav"]] == [0.0, 0.02]
    assert data["counters"]["ok"] == 2 and data["days"][1]["holdings"] == 1


def test_reads_designated_version_and_upload_log(tmp_path):
    """daily.py 的版面：versions/<HHMM>/ 放產出、SUBMIT.json 指定版本、submissions.jsonl 記人工上傳。"""
    day = tmp_path / "2026-10-27"
    for v, nav in (("1945", 1e9), ("2300", 9e8)):
        p = day / "versions" / v
        p.mkdir(parents=True)
        (p / "ledger.json").write_text(json.dumps({"as_of": "2026-10-24", "nav_prev_close": nav, "cash": 5e7,
                                                   "holdings": {}}), encoding="utf-8")
        (p / "findings.json").write_text("[]", encoding="utf-8")
        (p / "alerts.json").write_text(json.dumps([f"告警{v}"], ensure_ascii=False), encoding="utf-8")
    (day / "SUBMIT.json").write_text(json.dumps({"version": "1945"}), encoding="utf-8")
    (day / "submissions.jsonl").write_text(json.dumps({"in_window": True}) + "\n", encoding="utf-8")
    data = build(tmp_path, "2026-10-26", "2026-11-27", None)
    d = data["days"][0]
    assert d["version"] == "1945" and d["nav"] == 1e9 and d["alerts"] == ["告警1945"]
    c = data["counters"]
    assert c["official"] and c["manual"] and c["ok"] == 1
