"""端到端每日執行：資料 → 選股（機器學習＋自主校正）→ 組合與委託 → D-Plan → 驗證 → 落盤（→ 模擬成交）。

    python tools/run_day.py --date 2026-10-14                       # 產出 2026-10-14 的 D-Plan（用 10/13 收盤資料）
    python tools/run_day.py --date 2026-10-14 --simulate            # 另以 10/14 均價模擬成交並更新帳本（歷史空跑用）
    python tools/run_day.py --start 2026-09-01 --days 5 --simulate --fresh   # 從全現金重新連續空跑 5 個交易日
    python tools/run_day.py --date 2026-10-14 --llm                 # 啟用 LLM 事件否決（會呼叫 API）

這是 Part D 的端到端骨架：
- 資料：Part A 正式資料層（core/store/snapshot.py，先跑 python -m core.data.collect）；--data research 改讀研究資料
- 帳本：正式執行以主辦方資料包為準（core/ledger/settlement.LiveLedger，沒有資料包當天零交易並告警）；
        --simulate 由 SimLedger 扮演主辦方模擬成交，帳本在 logs/dryrun_state.json
- 組合：core/portfolio/construct.plan_trades（目標組合 → 再平衡 → 產業占比 → Active Share → 合規預檢）
- 證據鏈：固定模板（core/dplan/build.py）；之後可改由 skills/ 的 LLM 版本撰寫
產出：logs/runs/<date>/（正式）或 logs/dryrun/<date>/（--simulate）下的 D-Plan、ledger.json、portfolio.json、
calibration.json、theme.json、active_share.json、findings.json、alerts.json（--simulate 另有 state_after.json；
--llm 另有 news.json 與 LLM 原始 IO）
"""

import argparse
import json
import math
import subprocess
import sys
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.ops import clock  # noqa: E402
from core.dplan.build import DayContext, build_dplan, official_shares, prev_nav  # noqa: E402
from core.dplan.audit import audit_plan, save_context  # noqa: E402
from core.dplan.validator import REJECT, WARN, is_submittable, validate  # noqa: E402
from core.ledger.api import load_secrets  # noqa: E402
from core.ledger.settlement import LiveLedger, SimLedger  # noqa: E402
from core.models.ml_rank import snapshot_panels  # noqa: E402
from core.models.event_veto import load_rules  # noqa: E402
from core.models.signals import build_signals  # noqa: E402
from core.portfolio import active_share as AS  # noqa: E402
from core.portfolio.construct import load_params, plan_trades, suppress_rebalance  # noqa: E402

SCHEMA = ROOT / "docs" / "official" / "D-Plan.schema.json"
RUNS = ROOT / "logs" / "runs"          # 正式執行：開賽後的稽核證據
DRYRUN = ROOT / "logs" / "dryrun"      # --simulate 歷史空跑：不進版控，不可與正式紀錄混用
SIM_LEDGER = ROOT / "logs" / "dryrun_state.json"   # --simulate 的模擬結算帳本（不進版控）
_contest = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["contest"]
CONTEST = (_contest["start_date"], _contest["end_date"])          # 收尾不換股的依據


def now_ts():
    return clock.now_ts()


def code_version():
    git = lambda *a: subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return "git:" + git("rev-parse", "--short", "HEAD") + ("-dirty" if git("status", "--porcelain", "--untracked-files=no") else "")


def load_history(source="market"):
    """market：Part A 正式資料層（data/market/）；research：研究資料（data/research/），兩者格式相同。"""
    if source == "research":
        from research.load import load_snapshots
        return load_snapshots()
    from core.store.snapshot import load_snapshots
    snaps = load_snapshots()
    if not snaps:
        raise SystemExit("data/market/ 沒有行情資料：先執行 python -m core.data.collect --start <起日>（或改用 --data research）")
    return snaps


def stock_facts(history, tickers) -> dict[str, dict[str, float]]:
    """個股事實（原始數值，供觀察層）：只用 as_of 以前的資料。"""
    p = snapshot_panels(history)
    c, to, inst = p["close"], p["turnover"], p["inst"].reindex_like(p["close"])
    lr = np.log(c / c.shift(1))
    latest = max(history, key=lambda s: s.date)
    rev = {}
    for r in sorted(latest.revenue, key=lambda r: r.period):
        rev.setdefault(r.ticker, []).append(r.yoy_pct)
    out = {}
    for t in tickers:
        if t not in c.columns:
            continue
        f = {}
        s = c[t].dropna()
        if len(s) > 60:
            f["mom_60_20_pct"] = (s.iloc[-21] / s.iloc[-61] - 1) * 100
        if len(s) > 5:
            f["ret_5_pct"] = (s.iloc[-1] / s.iloc[-6] - 1) * 100
        v = lr[t].dropna()
        if len(v) >= 20:
            f["rv_20_pct"] = v.iloc[-20:].std() * 100
        tt = to[t].dropna()
        if len(tt) >= 60:
            f["turn_ratio"] = tt.iloc[-5:].mean() / tt.iloc[-60:].mean()
        if len(tt) >= 20 and inst[t].iloc[-20:].notna().any():
            f["inst_20_pct"] = inst[t].iloc[-20:].sum() / (tt.iloc[-20:].sum() / 1e8) * 100
        if len(rev.get(t, [])) >= 3:
            f["rev_yoy_3m"] = float(np.mean(rev[t][-3:]))
        out[t] = {k: float(x) for k, x in f.items() if np.isfinite(x)}
    return out


def market_facts(history) -> dict[str, float]:
    c = snapshot_panels(history)["close"]
    r = c.iloc[-1] / c.iloc[-2] - 1
    ew20 = (1 + (c / c.shift(1) - 1).iloc[-20:].mean(axis=1)).prod() - 1
    return {"ew_chg_pct": float(r.mean() * 100), "up": float((r > 0).sum()), "down": float((r < 0).sum()),
            "ew_ret_20_pct": float(ew20 * 100)}


def load_day_news(as_of, news_until=None):
    """事件否決用的重訊與處置股（Part A 的 data/news/）：as_of 往前 lookback_days 個日曆日內發布者，
    到 news_until（盤前重跑：交易日早上的執行當下）為止；細到時分的過濾由 event_veto.review 依 published_at 做。
    沒有資料不中斷，只告警——否決是加分項，不能讓它擋住當天的繳交。"""
    from core.store.news import load_news
    since = (date.fromisoformat(as_of) - timedelta(days=load_rules()["lookback_days"])).isoformat()
    try:
        news = load_news(since, (news_until or as_of)[:10])
    except Exception as exc:                                    # noqa: BLE001
        return [], f"重訊讀取失敗，事件否決只用月營收：{exc}"
    return news, None


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


class _Unavailable:
    """Active Share benchmark 抓取失敗時傳給 plan_trades：一讀取就拋出原本的例外，讓合規檢查走同一條失敗路徑。"""
    def __init__(self, exc):
        self.exc = exc

    def __getattr__(self, name):
        raise self.exc

    def __iter__(self):
        raise self.exc


def run_day(trade_date, use_llm=False, simulate=False, snaps=None, quiet=False, ledger=None, out_dir=None, runs_dir=None,
            news=None, benchmarks=None, llm_client=None, timestamps=None, news_until=None):
    """out_dir：這次執行的產出目錄（tools/daily.py 給 <runs>/<日期>/versions/<時分>/）；
    runs_dir：正式帳本接續的目錄（預設 logs/runs；演練用 logs/rehearsal，不汙染正式紀錄）。

    以下四個參數給 tools/replay_day.py 重放用（正式執行不傳）：
    news：事件否決用的重訊（不讀 data/news/）；benchmarks：Active Share benchmark（不連 MoneyDJ）；
    llm_client：錄製回應的 LLM 客戶端（不呼叫 API）；timestamps：(run_started_at, run_completed_at)。
    news_until：事件否決看得到的最晚發布時點（ISO 日期時間）。不傳＝只到 as_of 當天；
    盤前重跑傳執行當下，納入交易日早上的重訊。重放時要傳回同一個值（寫在結果的 news_until）。"""
    started = timestamps[0] if timestamps else now_ts()
    snaps = snaps or load_history()
    dates = [s.date for s in snaps]
    prior = [d for d in dates if d < trade_date]
    if len(prior) < 2:
        raise SystemExit(f"{trade_date} 之前的資料不足")
    as_of = prior[-1]
    history = [s for s in snaps if s.date <= as_of]
    last = history[-1]
    prev_close = {t: q.close for t, q in last.quotes.items()}
    market_of = {}
    for t in prev_close:                                         # 上市／上櫃：研究資料有 market 欄
        market_of[t] = getattr(last.quotes[t], "market", None) or "twse"
    try:
        u = yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))
        otc = {t["ticker"] for t in u["tickers"][100:]}            # 清單後 50 檔為上櫃市值前 50
        market_of = {t: ("tpex" if t in otc else "twse") for t in prev_close}
    except Exception:
        pass

    out_dir = Path(out_dir) if out_dir else (DRYRUN if simulate else Path(runs_dir or RUNS)) / trade_date
    out_dir.mkdir(parents=True, exist_ok=True)
    ledger = ledger or (SimLedger(SIM_LEDGER) if simulate else LiveLedger(Path(runs_dir or RUNS)))
    settled = ledger.load(trade_date, last, out_dir)               # 結算後持股與現金：正式以主辦方 API 為準
    write_json(out_dir / "ledger.json", settled.record)
    holdings, ctx_cash = settled.holdings, settled.cash

    if news is not None:
        news, news_alert = list(news), None
    else:
        news, news_alert = load_day_news(as_of, news_until) if use_llm else ([], None)
    llm_alerts = [news_alert] if news_alert else []
    if use_llm:
        if llm_client is None:
            load_secrets()                                      # ANTHROPIC_API_KEY（config/secrets.env）
        write_json(out_dir / "news.json", [{"published_at": n.published_at, "tickers": n.tickers, "title": n.title,
                                            "url": n.url, "authority": n.authority} for n in news])
        write_json(out_dir / "news_items.json", [asdict(n) for n in news])     # 全文：重放輸入（只進封存，不進 git）
    signals = build_signals(history, news=news, holdings=list(holdings), use_llm=use_llm, log_dir=out_dir,
                            alerts=llm_alerts, client=llm_client, news_until=news_until)
    calibration = json.loads((out_dir / "calibration.json").read_text(encoding="utf-8"))

    nav = settled.record.get("official_nav") or (ctx_cash + sum(n * prev_close[t] for t, n in holdings.items()))
    params = load_params()
    dsr = settled.days_since_rebalance
    rebalance_day = dsr is None or dsr + 1 >= params.rebalance_every
    suppressed = None
    if holdings and rebalance_day:                              # 收尾不換股（config/models.yaml no_rebalance_last_days）
        try:
            suppressed = suppress_rebalance(trade_date, params, CONTEST)
        except Exception as exc:                                # noqa: BLE001  日曆取不到：照常換股並告警
            llm_alerts.append(f"交易日曆取不到，收尾不換股規則未套用：{exc}")
        if suppressed:
            rebalance_day = False
    bench_day = clock.today().isoformat()
    if benchmarks is None and not simulate:
        try:                                                    # 明確指定日期抓取，封存時才知道用的是哪一份快取
            benchmarks = AS.fetch_benchmarks(day=bench_day)
        except Exception as exc:                                # noqa: BLE001  交給合規檢查回報 error
            benchmarks = _Unavailable(exc)
    tp = plan_trades(signals, holdings, prev_close, nav, rebalance_day,
                     failsafe=calibration.get("mode") == "failsafe", params=params, benchmarks=benchmarks,
                     frozen=settled.zero_trade)
    trade, reasons = tp.trade, tp.reasons
    if suppressed:                                              # D-Plan 要說明為什麼收尾不換股
        reasons = {t: r if r == "frozen" else "endgame" for t, r in reasons.items()}   # 零交易日（frozen）維持原因
    write_json(out_dir / "theme.json", tp.theme)
    write_json(out_dir / "active_share.json", {k: v for k, v in tp.active_share.items() if k != "swapped_out"})
    write_json(out_dir / "portfolio.json", {"rebalance_day": rebalance_day, "days_since_rebalance": dsr, "groups": tp.groups,
                                            "rebalance_suppressed": suppressed,
                                            "target": tp.target.weights if tp.target else None,
                                            "trade": trade, "precheck": tp.precheck})
    involved = sorted(set(trade) | set(holdings))

    ctx = DayContext(team_id=yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["team_id"],
                     trade_date=trade_date, as_of=as_of, holdings=holdings, cash=ctx_cash, prev_close=prev_close,
                     market_of=market_of, trade_targets=trade, rank=signals.return_rank,
                     facts=stock_facts(history, involved), hold_reasons=reasons, event_adjust=signals.event_adjust,
                     market=market_facts(history), calibration=calibration,
                     theme_note=f"委託後持股中科技類（電子 8 產業）占股票部位（不含現金）{tp.theme['after']:.0%}，符合說明書「以科技成長股為主」。",
                     model_version=yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))["llm"]["model"],
                     code_version=code_version(), run_started_at=started, reference_nav=nav)
    ctx.run_completed_at = timestamps[1] if timestamps else now_ts()
    plan = build_dplan(ctx)
    path = out_dir / f"D-Plan_{ctx.team_id}_{trade_date}.json"
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    context = {"state": {"holdings": holdings, "prev_holdings": list(holdings), "prev_nav": prev_nav(ctx),
                         "prev_close": prev_close, "cash": ctx_cash}, "as_of": as_of,
               "ledger_source": settled.record.get("source"),
               "benchmarks": benchmarks if isinstance(benchmarks, dict) else None,
               "vetoed": [t for t, a in signals.event_adjust.items() if a.action == "veto"]}
    save_context(path, context)
    findings = audit_plan(plan, context, path)
    (out_dir / "findings.json").write_text(json.dumps([vars(f) for f in findings], ensure_ascii=False, indent=2), encoding="utf-8")
    ok = is_submittable(findings)

    alerts = list(settled.alerts) + llm_alerts
    if tp.active_share.get("error"):
        alerts.append(f"Active Share benchmark 抓取失敗：{tp.active_share['error']}")
    alerts += [f"合規預檢：{m}" for m in tp.precheck]
    write_json(out_dir / "alerts.json", alerts)                     # 監控面板（#22）與推播（#25）讀這裡
    result = {"trade_date": trade_date, "as_of": as_of, "submittable": ok, "rebalance_day": rebalance_day,
              "decisions": len(plan["decisions"]), "orders": len(plan["orders"]), "no_trade": len(plan["no_trade_decisions"]),
              "findings": [f"{f.level}[{f.code}] {f.message}" for f in findings if f.level in (REJECT, WARN)],
              "calibration": {k: calibration.get(k) for k in ("method", "mode", "weights")},
              "active_share": {k: tp.active_share.get(k) for k in ("min", "worst_etf", "swaps", "error")},
              "tech_share": tp.theme["after"], "ledger": settled.record.get("source"), "alerts": alerts,
              "dplan_path": str(path), "snapshot_hash": last.snapshot_hash, "code_version": ctx.code_version,
              "run_started_at": started, "run_completed_at": ctx.run_completed_at,
              "news": len(news), "news_until": news_until, "event_adjust": {t: a.action for t, a in signals.event_adjust.items()},
              "use_llm": use_llm, "benchmarks_day": None if simulate else bench_day,
              "settled": {"holdings": holdings, "cash": settled.cash, "days_since_rebalance": dsr,
                          "alerts": list(settled.alerts), "record": settled.record}}
    if simulate:
        snap = next((s for s in snaps if s.date == trade_date), None)
        if snap is None:
            result["simulate"] = "沒有交易日資料，無法模擬"
        else:
            after = ledger.settle(plan, snap, rebalance_day, dsr)
            write_json(out_dir / "state_after.json", after)
            result.update(nav_close=round(after["nav_close"]), cash_pct=round(after["cash"] / after["nav_close"], 4),
                          holdings=len(after["holdings"]))
    if not quiet:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--start")
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--llm", action="store_true", help="啟用 LLM 事件否決（呼叫 API）")
    ap.add_argument("--news-until", help="事件否決納入到這個時點的重訊（ISO，例 2026-10-27T07:20:00+08:00；預設只到前一交易日）")
    ap.add_argument("--simulate", action="store_true", help="以當日均價模擬成交並更新模擬帳本（歷史空跑）")
    ap.add_argument("--state", default=str(SIM_LEDGER), help="--simulate 的模擬結算帳本路徑")
    ap.add_argument("--fresh", action="store_true", help="--simulate 前清空模擬帳本，從全現金開始")
    ap.add_argument("--data", choices=("market", "research"), default="market", help="資料來源（預設 Part A 正式資料層）")
    ap.add_argument("--out-dir", help="單日產物目錄（本機驗證可用 logs/smoke/<名稱>；不指定提交版本、不上傳）")
    args = ap.parse_args()
    if args.out_dir and args.start:
        ap.error("--out-dir 只適用單日 --date，不可與 --start 合用")
    ledger = None
    if args.simulate:
        ledger = SimLedger(Path(args.state))
        if args.fresh:
            Path(args.state).unlink(missing_ok=True)
    snaps = load_history(args.data)
    dates = [s.date for s in snaps]
    if args.start:
        todo = [d for d in dates if d >= args.start][:args.days]
    else:
        todo = [args.date]
    results = [run_day(d, args.llm, args.simulate, snaps, quiet=len(todo) > 1, ledger=ledger,
                       news_until=args.news_until, out_dir=args.out_dir)
               for d in todo]
    if len(todo) > 1:
        for r in results:
            print(f"{r['trade_date']} 可提交={r['submittable']} 換股日={r['rebalance_day']} 決策 {r['decisions']} 委託 {r['orders']} "
                  f"不動 {r['no_trade']} 淨值 {r.get('nav_close', '-'):,} 持股 {r.get('holdings', '-')} 現金 {r.get('cash_pct', '-')} "
                  f"校正 {r['calibration']['mode']} {r['calibration']['weights']}"
                  + (f"\n   {r['findings']}" if r["findings"] else "") + (f"\n   告警 {r['alerts']}" if r["alerts"] else ""))
    return 0 if all(r["submittable"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
