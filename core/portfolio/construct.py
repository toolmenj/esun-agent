"""正式組合建構：換股日的目標組合，以及每日從訊號到「今天要交易的目標權重」的完整流程。

    plan_trades() = target_weights()（換股日）→ rebalance.apply_rebalance()（帶寬、強制減碼、補足檔數、30 筆上限）
                    → 主題產業占比 → Active Share → 合規預檢

參數一律讀 config/models.yaml 的 quant.strategy.portfolio（與 C 回測選定的版本同一份），
單檔上限讀 rules/compliance.yaml，強制減碼門檻讀 rules/risk_limits.yaml。
取代 tools/run_day.py 的 mvp_targets()；同樣輸入下結果與 MVP 相同。
"""

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from core.contracts import SignalSet, TargetWeights
from core.portfolio import active_share as AS
from core.portfolio import theme

ROOT = Path(__file__).resolve().parents[2]
INVEST = 0.97              # 總投入上限：委託以前收估算、實際以當日均價成交，留 3% 現金避免負現金
MAX_DECISIONS = 60         # D-Plan schema v4.3 的 decisions／orders 上限（v4.0 為 30；no_trade_decisions 仍為 30）


@dataclass(frozen=True)
class Params:
    core_n: int
    core_w: float
    sat_n: int
    sat_w: float
    rebalance_every: int
    no_rebalance_last_days: int           # 初賽剩 ≤N 個交易日不換目標組合（0＝不用）
    keep_buffer: int
    band: float
    cash_on_failsafe: float
    first_day_cash: float                 # 首日全現金建倉時至少保留的現金（#44）
    trim_at: float                        # 單檔超過即強制減回目標（上限 10% 前的緩衝）
    min_count: int
    max_count: int
    max_weight: float
    max_weight_exceptions: dict = field(default_factory=dict)
    group_cap: float = 1.0                # 同集團合計上限（#58）
    groups: dict = field(default_factory=dict)   # {集團: [代號]}

    @property
    def keep_top(self) -> int:            # 已持有者在前 keep_top 名內就續抱
        return self.core_n + self.sat_n + self.keep_buffer

    def cap(self, ticker: str) -> float:
        return self.max_weight_exceptions.get(ticker, self.max_weight)

    def scale(self, failsafe: bool, first_day: bool = False) -> float:
        invest = min(INVEST, 1 - self.first_day_cash) if first_day else INVEST
        s = invest / (self.core_n * self.core_w + self.sat_n * self.sat_w)
        return s * ((1 - self.cash_on_failsafe) if failsafe else 1.0)


def _yaml(rel):
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def load_params() -> Params:
    pf = _yaml("config/models.yaml")["quant"]["strategy"]["portfolio"]
    comp = _yaml("rules/compliance.yaml")
    risk = _yaml("rules/risk_limits.yaml")
    return Params(core_n=pf["core_n"], core_w=pf["core_w"], sat_n=pf["sat_n"], sat_w=pf["sat_w"],
                  rebalance_every=pf["rebalance_every"], no_rebalance_last_days=int(pf.get("no_rebalance_last_days", 0)),
                  keep_buffer=pf["keep_buffer"], band=pf["band"],
                  cash_on_failsafe=pf.get("cash_on_failsafe", 0.0), first_day_cash=pf.get("first_day_cash", 0.0),
                  trim_at=risk["rebalance"]["tier1_forced_trim"]["trigger_weight"],
                  group_cap=risk.get("group_cap", {}).get("max_weight", 1.0),
                  groups={g: [str(t) for t in ts] for g, ts in risk.get("group_cap", {}).get("groups", {}).items()},
                  min_count=comp["holdings"]["min_count"], max_count=comp["holdings"]["max_count"],
                  max_weight=comp["weights"]["default_max"],
                  max_weight_exceptions={str(k): v for k, v in comp["weights"]["exceptions"].items()})


def ranked(signals: SignalSet) -> list[str]:
    """排名由高到低，剔除事件否決（veto）。"""
    rank, adj = signals.return_rank, signals.event_adjust
    return [t for t in sorted(rank, key=rank.get, reverse=True) if not (t in adj and adj[t].action == "veto")]


def target_weights(signals: SignalSet, holdings: dict[str, int], params: Params, failsafe: bool = False) -> TargetWeights:
    """換股日的目標組合：核心 core_n 檔 × core_w、衛星 sat_n 檔 × sat_w，等比例放大到總投入 INVEST。
    已持有且仍在前 keep_top 名者優先保留（降低換手）；事件降權（downweight）乘上 multiplier。
    沒有任何持股（首日全現金建倉）時總投入降為 1 − first_day_cash，避免交割金額不足整批作廢（#44）。"""
    order = ranked(signals)
    scale = params.scale(failsafe, first_day=not holdings)
    n = params.core_n + params.sat_n
    keep = [t for t in order[:params.keep_top] if t in holdings]
    chosen = sorted((keep + [t for t in order if t not in keep])[:n], key=order.index)
    weights, why = {}, {}
    for i, t in enumerate(chosen):
        w = (params.core_w if i < params.core_n else params.sat_w) * scale
        why[t] = "core" if i < params.core_n else "satellite"
        adj = signals.event_adjust.get(t)
        if adj and adj.action == "downweight":
            w *= adj.multiplier
            why[t] += f"；事件降權 ×{adj.multiplier}"
        weights[t] = min(w, params.cap(t))
    return TargetWeights(date=signals.date, weights=weights, rationale=why)


def days_remaining(trade_date: str, contest: tuple[str, str], trading_days=None) -> int | None:
    """初賽期間內，含 trade_date 到最後一個交易日還有幾個交易日（TWSE 休市表）；不在比賽期間回 None。"""
    start, end = contest
    if not (start <= trade_date <= end):
        return None
    from datetime import date
    if trading_days is None:
        from core.data import calendar
        trading_days = calendar.trading_days
    return len(trading_days(date.fromisoformat(trade_date), date.fromisoformat(end)))


def suppress_rebalance(trade_date: str, params: Params, contest: tuple[str, str], trading_days=None) -> str | None:
    """收尾不換股（no_rebalance_last_days）：要關閉換股時回傳原因，否則 None。"""
    if params.no_rebalance_last_days <= 0:
        return None
    left = days_remaining(trade_date, contest, trading_days)
    if left is not None and left <= params.no_rebalance_last_days:
        return f"初賽剩 {left} 個交易日（≤ {params.no_rebalance_last_days}），不再換目標組合"
    return None


def lot_ok(ticker: str, weight: float, prev_close: dict[str, float], nav: float) -> bool:
    """官方公式 floor(weight × NAV ÷ 前收 ÷ 1000) × 1000 至少 1 張。衛星 0.88% 買不到一張的高價股（例 5274、2059）
    不能當衛星，否則委託為 0 股、持股檔數短少。"""
    px = prev_close.get(ticker)
    return bool(px) and int(weight * nav / px // 1000) >= 1


def ranked_buyable(signals: SignalSet, prev_close: dict[str, float], nav: float, params: Params, failsafe: bool = False) -> list[str]:
    """排名清單，去掉以衛星權重買不到一張的標的（補衛星、換股的候選一律用這份）。"""
    w = params.sat_w * params.scale(failsafe)
    return [t for t in ranked(signals) if lot_ok(t, w, prev_close, nav)]


def fill_lots(target: TargetWeights, signals: SignalSet, prev_close: dict[str, float], nav: float, params: Params,
              failsafe: bool = False, exclude: set | None = None) -> TargetWeights:
    """目標組合裡買不到一張的標的（衛星或降權後的權重太小）換成排名其後、買得到的候選；
    檔數不足 core_n + sat_n（例如集團上限削掉一檔）也用同樣方式補足。exclude：不得遞補的標的。"""
    weights, why = dict(target.weights), dict(target.rationale)
    dropped = [t for t, w in weights.items() if not lot_ok(t, w, prev_close, nav)]
    if not dropped and len(weights) >= params.core_n + params.sat_n:
        return target
    block = set(dropped) | set(exclude or ())                 # 不得遞補：剛被拿掉的、以及已達上限集團的成員
    for t in dropped:
        weights.pop(t), why.pop(t)
    sat = params.sat_w * params.scale(failsafe)
    for c in ranked_buyable(signals, prev_close, nav, params, failsafe):
        if len(weights) >= params.core_n + params.sat_n:
            break
        if c not in weights and c not in block and not (c in signals.event_adjust and signals.event_adjust[c].action == "veto"):
            weights[c], why[c] = min(sat, params.cap(c)), "satellite；遞補買不到一張的標的"
    return TargetWeights(date=target.date, weights=weights, rationale=why)


def group_weights(weights: dict[str, float], params: Params) -> dict[str, float]:
    """各集團在 weights 裡的合計權重（只列有持有的集團）。"""
    out = {g: sum(weights.get(t, 0.0) for t in ts) for g, ts in params.groups.items()}
    return {g: round(w, 6) for g, w in out.items() if w > 0}


def cap_groups(target: TargetWeights, signals: SignalSet, params: Params) -> tuple[TargetWeights, list[dict]]:
    """同集團合計超過 group_cap 時，由排名低者依序削減到上限；削掉的權重留現金（#58）。回傳 (新目標, 削減紀錄)。"""
    weights, why, trimmed = dict(target.weights), dict(target.rationale), []
    order = ranked(signals)
    for g, ts in params.groups.items():
        held = sorted([t for t in ts if t in weights], key=lambda t: -order.index(t) if t in order else 1)   # 排名低者先削
        total = sum(weights[t] for t in held)
        for t in held:
            if total <= params.group_cap + 1e-9:
                break
            cut = min(weights[t], total - params.group_cap)
            trimmed.append({"group": g, "ticker": t, "from": round(weights[t], 6), "to": round(weights[t] - cut, 6)})
            weights[t] = round(weights[t] - cut, 6)
            why[t] += f"；{g}合計上限 {params.group_cap:.0%} 削減"
            total -= cut
            if weights[t] <= 0:
                weights.pop(t), why.pop(t)
    return TargetWeights(date=target.date, weights=weights, rationale=why), trimmed


def after_weights(trade: dict[str, float], holdings: dict[str, int], prev_close: dict[str, float], nav: float) -> dict[str, float]:
    """委託後（假設全數成交）的權重：有交易的用目標權重，不動的用目前權重。"""
    after = {t: n * prev_close[t] / nav for t, n in holdings.items() if t not in trade}
    after.update({t: w for t, w in trade.items() if w > 0})
    return after


def theme_guard(trade, holdings, prev_close, nav, signals):
    """主題產業占比（撰寫指南 #5）：委託後科技類占比低於下限就把排名最後的非科技股換成科技股。"""
    after = after_weights(trade, holdings, prev_close, nav)
    before = theme.tech_share(after)
    fixed, swaps, share = theme.enforce_min_tech(after, ranked_buyable(signals, prev_close, nav, load_params()))
    for out, inn in swaps:
        trade[out] = 0.0
        trade[inn] = fixed[inn]
    return trade, {"before": round(before, 4), "after": round(share, 4), "min": theme.MIN_TECH, "swaps": swaps}


def active_share_guard(trade, holdings, prev_close, nav, signals, benchmarks=None):
    """Active Share（辦法五(十三)，連續 2 日 < 20% 取消資格）；低於 25% 自動換股。
    抓不到 benchmark 不擋下單，但回報 error 供告警。"""
    after = after_weights(trade, holdings, prev_close, nav)
    try:
        bench = AS.fetch_benchmarks() if benchmarks is None else benchmarks
        fixed, swaps, result = AS.enforce(after, ranked_buyable(signals, prev_close, nav, load_params()), bench)
        report = {**result, "swaps": swaps, "swapped_out": [o for o, _ in swaps],
                  "benchmark_dates": sorted({b["as_of"] for b in bench.values() if b.get("as_of")})}
        for out, inn in swaps:
            trade[out] = 0.0
            trade[inn] = fixed[inn]
    except Exception as exc:
        report = {"min": None, "worst_etf": None, "swaps": [], "swapped_out": [], "error": repr(exc)}
    return trade, report


def precheck(trade, holdings, prev_close, nav, params: Params) -> list[str]:
    """合規預檢（以前收、全數成交估算）：檔數 20–30、單檔上限、現金 0–25%。回傳違規說明，空 list 表示通過。"""
    after = after_weights(trade, holdings, prev_close, nav)
    out = []
    if not params.min_count <= len(after) <= params.max_count:
        out.append(f"委託後持股 {len(after)} 檔，不在 {params.min_count}–{params.max_count} 檔")
    for t, w in sorted(after.items()):
        if w > params.cap(t) + 1e-9:
            out.append(f"{t} 委託後權重 {w:.2%} 超過上限 {params.cap(t):.0%}")
    cash = 1 - sum(after.values())
    if not 0 <= cash <= 0.25:
        out.append(f"委託後現金估 {cash:.2%}，不在 0–25%")
    return out


@dataclass
class TradePlan:
    trade: dict[str, float]               # 今天要交易的 {代號: 目標權重}（0 = 出清）
    reasons: dict[str, str]               # 不動持股的理由（in_band / top_ranked / watch）
    target: TargetWeights | None          # 換股日的目標組合（非換股日為 None）
    theme: dict
    active_share: dict
    precheck: list[str]
    groups: dict = field(default_factory=dict)      # {"after": {集團: 合計權重}, "cap": 上限, "trimmed": [...]}


def plan_trades(signals: SignalSet, holdings: dict[str, int], prev_close: dict[str, float], nav: float,
                rebalance_day: bool, failsafe: bool = False, params: Params | None = None, benchmarks=None,
                frozen: bool = False) -> TradePlan:
    """frozen：持股不可信（沒有資料包，#45）→ 不下任何委託，主題占比與 Active Share 只回報、不換股。"""
    from core.portfolio.rebalance import apply_rebalance
    params = params or load_params()
    if frozen:
        _, theme_report = theme_guard({}, holdings, prev_close, nav, signals)
        _, as_report = active_share_guard({}, holdings, prev_close, nav, signals, benchmarks)
        theme_report["swaps"], as_report["swaps"], as_report["swapped_out"] = [], [], []
        return TradePlan({}, {t: "frozen" for t in holdings}, None, theme_report, as_report,
                         precheck({}, holdings, prev_close, nav, params))
    target = target_weights(signals, holdings, params, failsafe) if (rebalance_day or not holdings) else None
    trimmed = []
    if target is not None:
        target = fill_lots(target, signals, prev_close, nav, params, failsafe)
        target, trimmed = cap_groups(target, signals, params)
        if trimmed:                                            # 削到 0 的集團成員會少一檔：遞補時避開已達上限的集團
            capped = {t for x in trimmed for t in params.groups[x["group"]]}
            target = fill_lots(target, signals, prev_close, nav, params, failsafe, exclude=capped)
    trade, reasons = apply_rebalance(signals, holdings, prev_close, nav, target, params, failsafe)
    trade, theme_report = theme_guard(trade, holdings, prev_close, nav, signals)
    trade, as_report = active_share_guard(trade, holdings, prev_close, nav, signals, benchmarks)
    for t in as_report.get("swapped_out", []) + [o for o, _ in theme_report["swaps"]]:
        reasons.pop(t, None)
    groups = {"after": group_weights(after_weights(trade, holdings, prev_close, nav), params), "cap": params.group_cap, "trimmed": trimmed}
    return TradePlan(trade, reasons, target, theme_report, as_report, precheck(trade, holdings, prev_close, nav, params), groups)
