"""端到端每日執行：資料 → 選股（機器學習＋自主校正）→ 組合與委託 → D-Plan → 驗證 → 落盤（→ 模擬成交）。

    python tools/run_day.py --date 2026-10-14                       # 產出 2026-10-14 的 D-Plan（用 10/13 收盤資料）
    python tools/run_day.py --date 2026-10-14 --simulate            # 另以 10/14 均價模擬成交並更新帳本（歷史空跑用）
    python tools/run_day.py --start 2026-09-01 --days 5 --simulate  # 連續空跑 5 個交易日
    python tools/run_day.py --date 2026-10-14 --llm                 # 啟用 LLM 事件否決（會呼叫 API）

這是 Part D 的端到端骨架（MVP）：
- 資料：Part A 正式資料層（core/store/snapshot.py，先跑 python -m core.data.collect）；--data research 改讀研究資料
- 帳本：先用 logs/state.json 自行記帳；正式環境必須改用 GET /api/portfolio/holdings/（Part B）
- 組合：先用回測選定的簡化規則（mvp_targets）；Part B 的 core/portfolio/ 完成後換掉
- 證據鏈：固定模板（core/dplan/build.py）；之後可改由 skills/ 的 LLM 版本撰寫
產出：logs/runs/<date>/（正式）或 logs/dryrun/<date>/（--simulate）下的 D-Plan、calibration.json、findings.json、state_after.json
"""

import argparse
import json
import math
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.dplan.build import DayContext, build_dplan, official_shares, prev_nav  # noqa: E402
from core.dplan.validator import REJECT, WARN, is_submittable, validate  # noqa: E402
from core.models.ml_rank import snapshot_panels  # noqa: E402
from core.models.signals import build_signals  # noqa: E402
from core.portfolio import active_share as AS  # noqa: E402
from core.portfolio import theme  # noqa: E402

SCHEMA = ROOT / "docs" / "official" / "D-Plan.schema.json"
RUNS = ROOT / "logs" / "runs"          # 正式執行：開賽後的稽核證據
DRYRUN = ROOT / "logs" / "dryrun"      # --simulate 歷史空跑：不進版控，不可與正式紀錄混用
STATE = ROOT / "logs" / "state.json"

# MVP 組合規則：參數讀 config/models.yaml 的 quant.strategy.portfolio（Part B 正式版完成後替換 mvp_targets）
_PF = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))["quant"]["strategy"]["portfolio"]
CORE_N, CORE_W, SAT_N, SAT_W = _PF["core_n"], _PF["core_w"], _PF["sat_n"], _PF["sat_w"]
INVEST = 0.97              # 總投入上限：委託以前收估算、實際以當日均價成交，留 3% 現金避免負現金
KEEP_TOP = CORE_N + SAT_N + _PF["keep_buffer"]   # 已持有者在前 KEEP_TOP 名內就續抱
REBALANCE_EVERY = _PF["rebalance_every"]
BAND = _PF["band"]
CASH_ON_FAILSAFE = _PF.get("cash_on_failsafe", 0.0)
TRIM_AT = 0.095            # 單檔 > 9.5% 強制減回目標（上限 10%）
MAX_DECISIONS = 30         # schema 上限
FEE, TAX = 0.001425, 0.003


def now_ts():
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S+08:00")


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


def load_state(path):
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"cash": 1_000_000_000.0, "holdings": {}, "days_since_rebalance": None}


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


def mvp_targets(signals, holdings, prev_close, nav, rebalance_day, failsafe=False):
    """回傳 (今天要交易的 {代號: 目標權重}, 不動持股的理由)。"""
    rank, adj = signals.return_rank, signals.event_adjust
    order = [t for t in sorted(rank, key=rank.get, reverse=True) if not (t in adj and adj[t].action == "veto")]
    cur_w = {t: n * prev_close[t] / nav for t, n in holdings.items()}
    scale = INVEST / (CORE_N * CORE_W + SAT_N * SAT_W) * ((1 - CASH_ON_FAILSAFE) if failsafe else 1.0)
    trade, reasons = {}, {}

    if rebalance_day or not holdings:
        n = CORE_N + SAT_N
        keep = [t for t in order[:KEEP_TOP] if t in holdings]
        chosen = sorted((keep + [t for t in order if t not in keep])[:n], key=order.index)
        target = {t: (CORE_W if i < CORE_N else SAT_W) * scale for i, t in enumerate(chosen)}
        for t, w in target.items():
            if t in adj and adj[t].action == "downweight":
                target[t] = w * adj[t].multiplier
        for t in set(holdings) | set(target):
            tw, cw = target.get(t, 0.0), cur_w.get(t, 0.0)
            if (t in holdings) != (t in target) or abs(cw - tw) > BAND or cw > TRIM_AT:
                trade[t] = tw
            else:
                reasons[t] = "in_band" if abs(cw - tw) > 1e-9 else "top_ranked"
    else:
        for t, cw in cur_w.items():
            if t in adj and adj[t].action == "veto":
                trade[t] = 0.0                                   # 事件否決：非換股日也出清
            elif cw > TRIM_AT:
                trade[t] = CORE_W * scale                        # 逼近 10% 上限：減回核心目標
            else:
                reasons[t] = "top_ranked" if t in order[:KEEP_TOP] else "watch"
        # 出清後檔數不足 20：依排名補足衛星
        remaining = len(holdings) - sum(1 for w in trade.values() if w == 0)
        for t in order:
            if remaining >= 20:
                break
            if t not in holdings and t not in trade:
                trade[t] = SAT_W * scale
                remaining += 1

    # schema 上限 30 筆決策：出清、新建優先，其次偏離大者；超出的延到下次
    def priority(t):
        new_or_exit = (t in holdings) != (trade[t] > 0)
        return (0 if new_or_exit else 1, -abs(cur_w.get(t, 0) - trade[t]))
    kept = sorted(trade, key=priority)[:MAX_DECISIONS]
    for t in set(trade) - set(kept):
        if t in holdings:
            reasons[t] = "watch"
    return {t: trade[t] for t in kept}, reasons


def _after_weights(trade, holdings, prev_close, nav):
    after = {t: n * prev_close[t] / nav for t, n in holdings.items() if t not in trade}
    after.update({t: w for t, w in trade.items() if w > 0})
    return after


def theme_guard(trade, holdings, prev_close, nav, signals, out_dir):
    """主題產業占比（撰寫指南 #5）：委託後科技類占比低於下限就把排名最後的非科技股換成科技股。"""
    after = _after_weights(trade, holdings, prev_close, nav)
    ranked = sorted(signals.return_rank, key=signals.return_rank.get, reverse=True)
    before = theme.tech_share(after)
    fixed, swaps, share = theme.enforce_min_tech(after, ranked)
    for out, inn in swaps:
        trade[out] = 0.0
        trade[inn] = fixed[inn]
    report = {"before": round(before, 4), "after": round(share, 4), "min": theme.MIN_TECH, "swaps": swaps}
    (out_dir / "theme.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return trade, report


def active_share_guard(trade, holdings, prev_close, nav, signals, out_dir):
    """下單前檢查 Active Share（辦法五(十三)，連續 2 日 < 20% 取消資格）；低於 25% 自動換股。
    以「委託後」的權重檢查：有交易的用目標權重，不動的用目前權重。結果寫入 out_dir/active_share.json。"""
    after = _after_weights(trade, holdings, prev_close, nav)
    report = {}
    try:
        bench = AS.fetch_benchmarks()
        ranked = sorted(signals.return_rank, key=signals.return_rank.get, reverse=True)
        fixed, swaps, result = AS.enforce(after, ranked, bench)
        report = {**result, "swaps": swaps, "swapped_out": [o for o, _ in swaps],
                  "benchmark_dates": sorted({b["as_of"] for b in bench.values() if b.get("as_of")})}
        for out, inn in swaps:
            trade[out] = 0.0                                  # 換出：出清
            trade[inn] = fixed[inn]                           # 換入：沿用原權重
    except Exception as exc:                                   # 抓不到 benchmark 不擋下單，但要留紀錄並告警
        report = {"min": None, "worst_etf": None, "swaps": [], "error": repr(exc)}
    (out_dir / "active_share.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return trade, report


def simulate_fills(state, plan, snap):
    """以 T 日成交均價模擬成交（比賽規則）。無成交價的委託當日不成交。"""
    cash, holdings = state["cash"], dict(state["holdings"])
    for o in sorted(plan["orders"], key=lambda o: o["side"] != "SELL"):          # 先賣後買
        q = snap.quotes.get(o["ticker"])
        if q is None or not q.volume:
            continue
        amount = o["shares"] * q.vwap
        if o["side"] == "BUY":
            cash -= amount * (1 + FEE)
            holdings[o["ticker"]] = holdings.get(o["ticker"], 0) + o["shares"]
        else:
            cash += amount * (1 - FEE - TAX)
            holdings[o["ticker"]] -= o["shares"]
            if holdings[o["ticker"]] == 0:
                del holdings[o["ticker"]]
    nav = cash + sum(n * snap.quotes[t].close for t, n in holdings.items() if t in snap.quotes)
    return {"cash": cash, "holdings": holdings, "nav_close": nav, "date": snap.date}


def run_day(trade_date, state_path=STATE, use_llm=False, simulate=False, snaps=None, quiet=False):
    started = now_ts()
    snaps = snaps or load_history()
    dates = [s.date for s in snaps]
    prior = [d for d in dates if d < trade_date]
    if len(prior) < 2:
        raise SystemExit(f"{trade_date} 之前的資料不足")
    as_of = prior[-1]
    history = [s for s in snaps if s.date <= as_of]
    state = load_state(state_path)
    holdings = {t: int(n) for t, n in state["holdings"].items()}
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

    out_dir = (DRYRUN if simulate else RUNS) / trade_date
    out_dir.mkdir(parents=True, exist_ok=True)
    signals = build_signals(history, holdings=list(holdings), use_llm=use_llm, log_dir=out_dir)
    calibration = json.loads((out_dir / "calibration.json").read_text(encoding="utf-8"))

    ctx_cash = state["cash"]
    nav = ctx_cash + sum(n * prev_close[t] for t, n in holdings.items())
    dsr = state.get("days_since_rebalance")
    rebalance_day = dsr is None or dsr + 1 >= REBALANCE_EVERY
    trade, reasons = mvp_targets(signals, holdings, prev_close, nav, rebalance_day,
                                 failsafe=calibration.get("mode") == "failsafe")
    trade, theme_report = theme_guard(trade, holdings, prev_close, nav, signals, out_dir)
    trade, as_report = active_share_guard(trade, holdings, prev_close, nav, signals, out_dir)
    for t in as_report.get("swapped_out", []) + [o for o, _ in theme_report["swaps"]]:
        reasons.pop(t, None)
    involved = sorted(set(trade) | set(holdings))

    ctx = DayContext(team_id=yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["team_id"],
                     trade_date=trade_date, as_of=as_of, holdings=holdings, cash=ctx_cash, prev_close=prev_close,
                     market_of=market_of, trade_targets=trade, rank=signals.return_rank,
                     facts=stock_facts(history, involved), hold_reasons=reasons, event_adjust=signals.event_adjust,
                     market=market_facts(history), calibration=calibration,
                     theme_note=f"委託後持股中科技類（電子 8 產業）權重占 {theme_report['after']:.0%}，符合說明書「以科技成長股為主」。",
                     model_version=yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))["llm"]["model"],
                     code_version=code_version(), run_started_at=started)
    ctx.run_completed_at = now_ts()
    plan = build_dplan(ctx)
    path = out_dir / f"D-Plan_{ctx.team_id}_{trade_date}.json"
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    findings = validate(plan, str(SCHEMA), path=str(path), holdings=holdings, prev_holdings=list(holdings),
                        prev_nav=prev_nav(ctx), prev_close=prev_close, cash=ctx_cash)
    (out_dir / "findings.json").write_text(json.dumps([vars(f) for f in findings], ensure_ascii=False, indent=2), encoding="utf-8")
    ok = is_submittable(findings)

    result = {"trade_date": trade_date, "as_of": as_of, "submittable": ok, "rebalance_day": rebalance_day,
              "decisions": len(plan["decisions"]), "orders": len(plan["orders"]), "no_trade": len(plan["no_trade_decisions"]),
              "findings": [f"{f.level}[{f.code}] {f.message}" for f in findings if f.level in (REJECT, WARN)],
              "calibration": {k: calibration.get(k) for k in ("method", "mode", "weights")},
              "active_share": {k: as_report.get(k) for k in ("min", "worst_etf", "swaps", "error")},
              "tech_share": theme_report["after"]}
    if simulate:
        snap = next((s for s in snaps if s.date == trade_date), None)
        if snap is None:
            result["simulate"] = "沒有交易日資料，無法模擬"
        else:
            after = simulate_fills(state, plan, snap)
            after["days_since_rebalance"] = 0 if rebalance_day else (dsr or 0) + 1
            (out_dir / "state_after.json").write_text(json.dumps(after, ensure_ascii=False, indent=2), encoding="utf-8")
            Path(state_path).write_text(json.dumps(after, ensure_ascii=False, indent=2), encoding="utf-8")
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
    ap.add_argument("--state", default=str(STATE))
    ap.add_argument("--llm", action="store_true", help="啟用 LLM 事件否決（呼叫 API）")
    ap.add_argument("--simulate", action="store_true", help="以當日均價模擬成交並更新帳本")
    ap.add_argument("--data", choices=("market", "research"), default="market", help="資料來源（預設 Part A 正式資料層）")
    args = ap.parse_args()
    snaps = load_history(args.data)
    dates = [s.date for s in snaps]
    if args.start:
        todo = [d for d in dates if d >= args.start][:args.days]
    else:
        todo = [args.date]
    results = [run_day(d, args.state, args.llm, args.simulate, snaps, quiet=len(todo) > 1) for d in todo]
    if len(todo) > 1:
        for r in results:
            print(f"{r['trade_date']} 可提交={r['submittable']} 換股日={r['rebalance_day']} 決策 {r['decisions']} 委託 {r['orders']} "
                  f"不動 {r['no_trade']} 淨值 {r.get('nav_close', '-'):,} 持股 {r.get('holdings', '-')} 現金 {r.get('cash_pct', '-')} "
                  f"校正 {r['calibration']['mode']} {r['calibration']['weights']}" + (f"\n   {r['findings']}" if r["findings"] else ""))
    return 0 if all(r["submittable"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
