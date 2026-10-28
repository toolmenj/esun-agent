"""D-Plan 驗證 CLI。

    python tools/validate_dplan.py <D-Plan.json> [--state state.json] [--compliance]

--state 可選，提供外部狀態讓語意層檢查跑滿：
    {"holdings": {"2330": 17000}, "prev_holdings": ["2330", "2317"],
     "prev_nav": 1020000000, "prev_close": {"2330": 1480}, "cash": 40000000}

--compliance 另檢查業務規則（150 檔、20–30 檔、單檔上限、現金 0–25%），需搭配 --state。

離開碼：0 可提交（可能含警告）／1 有拒收項／2 讀檔或參數錯誤
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.dplan.validator import REJECT, SKIP, WARN, is_clean, is_submittable, validate  # noqa: E402
from core.dplan.audit import audit_file  # noqa: E402

SCHEMA = Path(__file__).resolve().parents[1] / "docs" / "official" / "D-Plan.schema.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dplan")
    ap.add_argument("--state", default=None)
    ap.add_argument("--schema", default=str(SCHEMA))
    ap.add_argument("--compliance", action="store_true", help="另檢查業務規則（需 --state）")
    ap.add_argument("--strict", action="store_true", help="警告或未驗證亦回傳失敗")
    ap.add_argument("--audit", action="store_true", help="用同目錄 validation_state.json 完整重驗（自動 strict；離線、不提交）")
    args = ap.parse_args()

    try:
        plan = json.loads(Path(args.dplan).read_text(encoding="utf-8"))
    except Exception as exc:
        print("讀檔失敗:", exc)
        return 2

    try:
        state = json.loads(Path(args.state).read_text(encoding="utf-8")) if args.state else {}
        findings = audit_file(args.dplan) if args.audit else validate(
            plan, args.schema, path=args.dplan, compliance=args.compliance, **state)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print("驗證輸入錯誤:", exc)
        return 2

    order = {REJECT: 0, WARN: 1, SKIP: 2}
    for f in sorted(findings, key=lambda f: order.get(f.level, 3)):
        print(f)

    n_reject = sum(1 for f in findings if f.level == REJECT)
    n_warn = sum(1 for f in findings if f.level == WARN)
    n_skip = sum(1 for f in findings if f.level == SKIP)
    ok = is_clean(findings) if args.strict or args.audit else is_submittable(findings)
    label = ("完整通過" if ok else "未完整通過") if args.strict or args.audit else ("無拒收項（不代表完整通過）" if ok else "不可提交")
    print("\n{}  拒收 {} / 警告 {} / 未驗證 {}".format(label, n_reject, n_warn, n_skip))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
