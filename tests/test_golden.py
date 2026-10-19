"""黃金案例：官方正例必過、官方反例必擋。

反例 _NOTE 宣告的三項必須全部重現：
  V1[C1]  D3 引用不存在的 I9  → 拒收
  V2[C2]  2330 委託 3000 股 != 推導值 2000 股  → 警告
  V3[C9]  宣告 reduce 卻淨買超、現金 3.75% 落在宣告區間 [8%,15%] 之外  → 警告
"""
import json
from pathlib import Path

from core.dplan.validator import REJECT, WARN, is_submittable, validate

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "docs" / "official" / "D-Plan.schema.json"
GOLDEN = ROOT / "tests" / "golden"


def _run(team):
    path = GOLDEN / f"D-Plan_{team}_2026-10-27.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    state = json.loads((GOLDEN / f"state_{team}.json").read_text(encoding="utf-8"))
    return validate(plan, str(SCHEMA), path=str(path), **state)


def test_positive_passes_clean():
    findings = _run("TEAM_042")
    assert is_submittable(findings)
    assert findings == [] or all(f.level not in (REJECT, WARN) for f in findings)


def test_negative_is_rejected():
    findings = _run("TEAM_043")
    assert not is_submittable(findings)


def test_negative_reproduces_official_codes():
    codes = {(f.code, f.level) for f in _run("TEAM_043")}
    assert ("C1", REJECT) in codes
    assert ("C2", WARN) in codes
    assert ("C9", WARN) in codes


def test_positive_unaffected_by_compliance_flag_off():
    """官方正例是縮小比例示範檔（3 檔），業務規則預設不開；開了會指出檔數不足。"""
    path = GOLDEN / "D-Plan_TEAM_042_2026-10-27.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    state = json.loads((GOLDEN / "state_TEAM_042.json").read_text(encoding="utf-8"))
    codes = {f.code for f in validate(plan, str(SCHEMA), path=str(path), compliance=True, **state)}
    assert "C-CNT" in codes
