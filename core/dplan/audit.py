"""以最終 JSON 委託與保存的輸入重驗；不信任舊 findings 或目標權重。

state.json 是本地旁檔，不加入官方 D-Plan。前收情境能驗證文件與預估持倉，
不能保證未知的當日成交均價、收盤價與排除成交後仍然合規。
"""

import hashlib
import json
import math
from datetime import date
from pathlib import Path

import yaml

from core.dplan.validator import Finding, REJECT, SKIP, WARN, _compliance_rules, validate
from core.portfolio import active_share as AS, theme
from core.portfolio.construct import group_weights, load_params

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "docs" / "official" / "D-Plan.schema.json"
STATE_FILE = "validation_state.json"


def after_orders(plan, state):
    """前收、全數成交情境，含手續費與證交稅，以成交後 NAV 算比率。"""
    h, cash = dict(state["holdings"]), state["cash"]
    px = state["prev_close"]
    trading = _compliance_rules()["trading"]
    for o in plan["orders"]:
        t, n = o["ticker"], o["shares"]
        buy = o["side"] == "BUY"
        h[t] = h.get(t, 0) + (n if buy else -n)
        cash += n * px[t] * (-(1 + trading["fee_rate"]) if buy else 1 - trading["fee_rate"] - trading["tax_rate"])
    h = {t: n for t, n in h.items() if n > 0}
    nav = cash + sum(n * px[t] for t, n in h.items())
    return h, cash, nav, {t: n * px[t] / nav for t, n in h.items()}


def audit_plan(plan, context, path=None):
    state = context["state"]
    findings = validate(plan, SCHEMA, path=path, compliance=True, **state)
    if any(f.level in (REJECT, SKIP) for f in findings):
        return findings
    if context.get("ledger_source") != "datapack":
        findings.append(Finding("A-LEDGER", SKIP, "未以主辦方 DataPack 確認持股與淨值，不能認證正式提交"))
    local_nav = state["cash"] + sum(n * state["prev_close"][t] for t, n in state["holdings"].items())
    if not math.isclose(local_nav, state["prev_nav"], rel_tol=1e-8, abs_tol=0.01):
        findings.append(Finding("A-NAV", WARN, "官方可交易淨值與現金＋交易所前收持倉市值不一致，請先對帳"))
    try:
        as_of = date.fromisoformat(context["as_of"])
        if as_of >= date.fromisoformat(plan["trade_date"]):
            raise ValueError("依據日不得晚於或等於交易日")
    except (KeyError, ValueError) as exc:
        findings.append(Finding("A-DATE", REJECT, f"行情依據日無效：{exc}"))

    _, cash, nav, weights = after_orders(plan, state)
    if nav <= 0:
        return findings
    p = load_params()
    for g, w in group_weights(weights, p).items():
        if w > p.group_cap + 1e-9:
            findings.append(Finding("A-GROUP", WARN, f"最終持倉 {g} 合計 {w:.3%} 超過 {p.group_cap:.0%}"))
    share = theme.tech_share(weights)
    if share + 1e-9 < theme.MIN_TECH:
        findings.append(Finding("A-THEME", WARN, f"最終科技占比 {share:.2%} 低於 {theme.MIN_TECH:.0%}"))
    for t in context.get("vetoed", []):
        if t in weights:
            findings.append(Finding("A-EVENT", WARN, f"事件否決 {t} 仍在最終持倉"))

    bench = context.get("benchmarks")
    expected = {e["ticker"] for e in yaml.safe_load(AS.BENCH_LIST.read_text(encoding="utf-8"))["etfs"]}
    try:
        if not isinstance(bench, dict) or not expected <= set(bench):
            raise ValueError("缺少完整的主動 ETF benchmark")
        for t in expected:
            b = bench[t]
            if not b.get("top15") or len(b["top15"]) > AS.TOP_N:
                raise ValueError(f"{t} 持股資料為空或超過前15大")
            if not all(isinstance(w, (int, float)) and math.isfinite(w) and 0 <= w <= 1 for w in b["top15"].values()):
                raise ValueError(f"{t} 權重無效")
            if sum(b["top15"].values()) > 1 + 1e-6:
                raise ValueError(f"{t} 權重合計大於100%")
            if date.fromisoformat(b["as_of"]) > date.fromisoformat(plan["agent_metadata"]["run_completed_at"][:10]):
                raise ValueError(f"{t} benchmark 來自未來")
        result = AS.check(weights, {t: bench[t] for t in expected})
        minimum = _compliance_rules()["active_share"]["min"]
        if result["min"] < minimum:
            findings.append(Finding("A-AS", WARN, f"最終 Active Share {result['min']:.2%} 低於 {minimum:.0%}（{result['worst_etf']}）"))
    except (KeyError, TypeError, ValueError) as exc:
        findings.append(Finding("A-AS", SKIP, f"Active Share 未完整驗證：{exc}"))
    return findings


def save_context(path, context):
    """綁定原始 JSON，避免 D-Plan 改動後仍沿用舊的乾淨報告。"""
    path = Path(path)
    payload = {**context, "dplan_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    (path.parent / STATE_FILE).write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def audit_file(path, expected_as_of=None):
    path = Path(path)
    context = json.loads((path.parent / STATE_FILE).read_text(encoding="utf-8"))
    if context.get("dplan_sha256") != hashlib.sha256(path.read_bytes()).hexdigest():
        return [Finding("A-HASH", REJECT, "D-Plan 與驗證輸入綁定的 hash 不符，須重新產出")]
    if expected_as_of and context.get("as_of") != expected_as_of:
        return [Finding("A-DATE", REJECT, f"行情依據日 {context.get('as_of')} 不是前一交易日 {expected_as_of}")]
    return audit_plan(json.loads(path.read_text(encoding="utf-8")), context, path)
