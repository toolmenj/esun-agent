"""完整、可本地認證的合成提交；官方三檔範例只用於格式黃金測試。"""
import json

import yaml

from core.dplan.audit import save_context
from core.dplan.build import DayContext, build_dplan
from core.portfolio.active_share import BENCH_LIST
from core.portfolio.theme import tech_set


def valid_context():
    tickers = sorted(tech_set())[:22]
    return {"as_of": "2026-10-23", "ledger_source": "datapack", "vetoed": [],
            "state": {"holdings": {t: 400_000 for t in tickers}, "prev_holdings": tickers,
                      "prev_close": {t: 100.0 for t in tickers}, "prev_nav": 1e9, "cash": 120e6},
            "benchmarks": {e["ticker"]: {"as_of": "2026-10-23", "top15": {"FOREIGN.US": 0.8}}
                           for e in yaml.safe_load(BENCH_LIST.read_text())["etfs"]}}


def write_valid_plan(path, context=None):
    context = context or valid_context()
    s = context["state"]
    plan = build_dplan(DayContext(team_id="TEAM_042", trade_date="2026-10-27", as_of=context["as_of"],
                                 holdings=s["holdings"], cash=s["cash"], prev_close=s["prev_close"],
                                 market_of={}, trade_targets={}, run_started_at="2026-10-27T05:02:10+08:00",
                                 run_completed_at="2026-10-27T07:21:36+08:00"))
    path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    save_context(path, context)
    (path.parent / "findings.json").write_text("[]", encoding="utf-8")
    return plan, context
