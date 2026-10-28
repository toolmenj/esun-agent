"""最終 JSON、外部狀態與提交邊界的負向測試；全程離線、不呼叫後台。"""
import copy
import json
from datetime import datetime

import pytest

from core.dplan import audit, submit
from core.dplan.build import DayContext, build_dplan, prev_nav
from core.dplan.validator import REJECT, SKIP, WARN, Finding, is_clean, is_submittable, validate
from core.ledger import datapack
from core.ops import clock
from tests.dplan_factory import valid_context, write_valid_plan


@pytest.fixture
def produced(tmp_path):
    path = tmp_path / "D-Plan_TEAM_042_2026-10-27.json"
    plan, context = write_valid_plan(path)
    return path, plan, context


def codes(findings):
    return {f.code for f in findings}


def test_complete_audit_is_clean(produced):
    path, _, _ = produced
    assert audit.audit_file(path) == []


@pytest.mark.parametrize("level", [REJECT, WARN, SKIP])
def test_clean_requires_no_unresolved_findings(level):
    assert not is_clean([Finding("TEST", level, "問題")])


@pytest.mark.parametrize("broken", [None, [], {}, {"orders": None}])
def test_malformed_schema_reports_instead_of_crashing(broken):
    assert any(f.level == REJECT for f in validate(broken, audit.SCHEMA))


def test_state_cannot_silently_price_missing_ticker_at_zero(produced):
    _, plan, c = produced
    del c["state"]["prev_close"][next(iter(c["state"]["holdings"]))]
    assert "C-STATE" in codes(audit.audit_plan(plan, c))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, 0])
def test_invalid_reference_nav_blocks(produced, value):
    _, plan, c = produced
    c["state"]["prev_nav"] = value
    assert "C-STATE" in codes(audit.audit_plan(plan, c))


def test_plan_nan_is_invalid_json(produced):
    _, plan, c = produced
    plan["observations"][0]["values"]["bad"] = float("nan")
    assert "L1" in codes(audit.audit_plan(plan, c))


def test_duplicate_no_trade_is_rejected(produced):
    _, plan, c = produced
    plan["no_trade_decisions"].append(copy.deepcopy(plan["no_trade_decisions"][0]))
    assert "C-DUP" in codes(audit.audit_plan(plan, c))


def test_impossible_date_and_reversed_times(produced):
    _, plan, c = produced
    plan["trade_date"] = "2026-02-30"
    assert any(f.level == REJECT for f in audit.audit_plan(plan, c))
    plan["trade_date"] = "2026-10-27"
    plan["agent_metadata"]["run_started_at"] = "2026-10-27T08:00:00+08:00"
    assert "C-TIME" in codes(audit.audit_plan(plan, c))


def test_future_source_is_rejected(produced):
    _, plan, c = produced
    plan["sources"][0]["content_as_of"] = "2026-10-27T08:00:00+08:00"
    assert "C-TIME" in codes(audit.audit_plan(plan, c))


def test_reference_nav_uses_official_value():
    ctx = DayContext("TEAM_042", "2026-10-27", "2026-10-23", {"2330": 1000}, 1000,
                     {"2330": 100}, {}, {}, reference_nav=1e9)
    assert prev_nav(ctx) == 1e9


def test_official_nav_disagrees_with_local_prices_warns(produced):
    _, plan, c = produced
    c["state"]["prev_nav"] += 1e6
    findings = audit.audit_plan(plan, c)
    assert any(f.code == "A-NAV" and f.level != REJECT for f in findings)
    assert is_submittable(findings)


def test_transaction_fees_can_push_weight_over_cap():
    from core.dplan.validator import check_compliance
    c = valid_context()
    s = c["state"]
    ticker = next(t for t in s["holdings"] if t != "2330")
    plan = {"orders": [{"ticker": ticker, "side": "BUY", "shares": 600_000}]}
    # 前 NAV 看起來正好 10%，但交易費使結算 NAV 下降，應提出警告。
    assert "C-WGT" in codes(check_compliance(plan, s["holdings"], s["prev_nav"], s["prev_close"], s["cash"]))


def test_short_history_is_rejected_before_indexing():
    from core.features.build import build_features
    from tests.test_brain import make_history
    with pytest.raises(ValueError, match="至少需要 61 日"):
        build_features(make_history(9))


def test_initial_or_fallback_ledger_cannot_be_certified(produced):
    _, plan, c = produced
    for source in ("initial", "fallback", "simulated"):
        c["ledger_source"] = source
        assert "A-LEDGER" in codes(audit.audit_plan(plan, c))


@pytest.mark.parametrize("bad", [None, {}, {"00980A": {"top15": {}}}])
def test_incomplete_benchmarks_are_not_passed(produced, bad):
    _, plan, c = produced
    c["benchmarks"] = bad
    findings = audit.audit_plan(plan, c)
    assert any(f.code == "A-AS" and f.level != REJECT for f in findings)
    assert is_submittable(findings)


def test_actual_active_share_low_warns(produced):
    _, plan, c = produced
    _, _, _, w = audit.after_orders(plan, c["state"])
    for b in c["benchmarks"].values():
        b["top15"] = dict(sorted(w.items())[:15])
    findings = audit.audit_plan(plan, c)
    assert any(f.code == "A-AS" and f.level != REJECT for f in findings)
    assert is_submittable(findings)


def test_final_holdings_group_cap_not_only_target_weights(tmp_path):
    c = valid_context()
    s = c["state"]
    for t in list(s["holdings"])[:3]:
        del s["holdings"][t]
    for t in ("1301", "1303", "6505"):
        s["holdings"][t], s["prev_close"][t] = 600_000, 100.0
    s["cash"] = s["prev_nav"] - sum(n * s["prev_close"][t] for t, n in s["holdings"].items())
    s["prev_holdings"] = list(s["holdings"])
    path = tmp_path / "D-Plan_TEAM_042_2026-10-27.json"
    plan, c = write_valid_plan(path, c)
    findings = audit.audit_plan(plan, c)
    assert any(f.code == "A-GROUP" and f.level != REJECT for f in findings)
    assert is_submittable(findings)


def test_vetoed_stock_in_final_holdings_warns(produced):
    _, plan, c = produced
    c["vetoed"] = [next(iter(c["state"]["holdings"]))]
    findings = audit.audit_plan(plan, c)
    assert any(f.code == "A-EVENT" and f.level != REJECT for f in findings)
    assert is_submittable(findings)


def test_clean_old_findings_dont_allow_modified_plan(produced):
    path, plan, _ = produced
    plan["agent_metadata"]["model_version"] = "modified"
    path.write_text(json.dumps(plan))
    assert "A-HASH" in codes(audit.audit_file(path))


def test_upload_rejects_modified_plan_before_login(produced, monkeypatch):
    path, _, _ = produced
    runs = path.parent / "runs"
    (runs / "2026-10-27").mkdir(parents=True)
    submit.mark_ready(path, "2026-10-27", "test", [], runs)
    monkeypatch.setattr(submit, "team_id", lambda: "TEAM_042")
    monkeypatch.setattr(submit.calendar, "is_trading_day", lambda *a, **k: True)
    calls = []
    monkeypatch.setattr(submit.datapack, "login", lambda *a: calls.append("login"))
    (runs / "2026-10-27" / path.name).write_text("{}")
    # 更新提交指標 hash，讓測試確實進入內容重驗而非版本完整性檢查。
    pointer = runs / "2026-10-27" / "SUBMIT.json"
    data = json.loads(pointer.read_text())
    data["sha256"] = submit.sha256(runs / "2026-10-27" / path.name)
    pointer.write_text(json.dumps(data))
    with pytest.raises(submit.UploadError, match="重驗"):
        submit.upload("2026-10-27", runs, now=datetime(2026, 10, 27, 8, tzinfo=clock.TPE))
    assert calls == []


def test_wrong_side_and_cross_ticker_decision_are_rejected():
    root = audit.ROOT / "tests" / "golden"
    plan = json.loads((root / "D-Plan_TEAM_042_2026-10-27.json").read_text())
    state = json.loads((root / "state_TEAM_042.json").read_text())
    plan["orders"][0]["side"] = "BUY"
    assert "C-SIDE" in codes(validate(plan, audit.SCHEMA, **state))
    plan["orders"][0]["ticker"] = "2454"
    assert "C-ORDER" in codes(validate(plan, audit.SCHEMA, **state))


def test_duplicate_orders_are_rejected():
    root = audit.ROOT / "tests" / "golden"
    plan = json.loads((root / "D-Plan_TEAM_042_2026-10-27.json").read_text())
    state = json.loads((root / "state_TEAM_042.json").read_text())
    plan["orders"].append(copy.deepcopy(plan["orders"][0]))
    assert "C-DUP" in codes(validate(plan, audit.SCHEMA, **state))


@pytest.mark.parametrize("field,value", [("cash", float("nan")), ("nav_tradable", 0), ("cash", -1)])
def test_bad_datapack_account_rejected(field, value):
    from tests.test_ledger import spec_pack
    p = spec_pack()
    p["account"][field] = value
    with pytest.raises(datapack.DataPackError):
        datapack.parse(p, "2026-10-28", "2026-10-27", "TEAM_042")


@pytest.mark.parametrize("shares", [-1000, 1000.5, float("inf")])
def test_bad_datapack_shares_not_silently_truncated(shares):
    from tests.test_ledger import spec_pack
    p = spec_pack()
    p["holdings"][0]["shares"] = shares
    with pytest.raises(datapack.DataPackError):
        datapack.parse(p, "2026-10-28", "2026-10-27", "TEAM_042")
