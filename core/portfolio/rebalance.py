"""再平衡：把目標組合與目前持股的差距轉成「今天要交易的目標權重」。

換股日（有 target）：
  ① 進出場：新進或移出目標組合的一律交易
  ② 帶寬：權重偏離目標 > band 才調整
  ③ 強制減碼：單檔 > trim_at（上限 10% 前的緩衝）就減回目標
非換股日（target 為 None）：
  ① 事件否決（veto）的持股出清；事件降權（downweight）且偏離超過帶寬者減到降權後目標
  ② 單檔 > trim_at 減回核心目標
  ③ 出清後檔數不足下限時，依排名補衛星
最後套 D-Plan schema 決策上限（v4.3 為 60，全部換股 22 出＋22 進也放得下）：出清、新建優先，其次偏離大者；
超出的延到下次，但延後時不得讓持股檔數跌破下限（出清太多、新建被延後會記警告）。
"""

from core.contracts import SignalSet, TargetWeights
from core.portfolio.construct import MAX_DECISIONS, Params, ranked, ranked_buyable


def apply_rebalance(signals: SignalSet, holdings: dict[str, int], prev_close: dict[str, float], nav: float,
                    target: TargetWeights | None, params: Params, failsafe: bool = False):
    """回傳 (今天要交易的 {代號: 目標權重}, 不動持股的理由)。"""
    order = ranked(signals)
    adj = signals.event_adjust
    cur_w = {t: n * prev_close[t] / nav for t, n in holdings.items()}
    scale = params.scale(failsafe)
    trade, reasons = {}, {}

    if target is not None:
        tgt = target.weights
        for t in set(holdings) | set(tgt):
            tw, cw = tgt.get(t, 0.0), cur_w.get(t, 0.0)
            if (t in holdings) != (t in tgt) or abs(cw - tw) > params.band or cw > params.trim_at:
                trade[t] = tw
            else:
                reasons[t] = "in_band" if abs(cw - tw) > 1e-9 else "top_ranked"
    else:
        for t, cw in cur_w.items():
            a = adj.get(t)
            if a and a.action == "veto":
                trade[t] = 0.0                                   # 事件否決：非換股日也出清
                continue
            base = params.core_w * scale if cw >= (params.core_w + params.sat_w) / 2 * scale else params.sat_w * scale
            if a and a.action == "downweight" and cw - base * a.multiplier > params.band:
                trade[t] = base * a.multiplier                  # 事件降權：減到降權後目標
            elif cw > params.trim_at:
                trade[t] = params.core_w * scale                 # 逼近 10% 上限：減回核心目標
            else:
                reasons[t] = "top_ranked" if t in order[:params.keep_top] else "watch"
        remaining = len(holdings) - sum(1 for w in trade.values() if w == 0)
        for t in ranked_buyable(signals, prev_close, nav, params, failsafe):   # 出清後檔數不足：依排名補足衛星（要買得到一張）
            if remaining >= params.min_count:
                break
            if t not in holdings and t not in trade:
                trade[t] = params.sat_w * scale
                remaining += 1

    def priority(t):
        new_or_exit = (t in holdings) != (trade[t] > 0)
        return (0 if new_or_exit else 1, -abs(cur_w.get(t, 0) - trade[t]))
    kept = sorted(trade, key=priority)[:MAX_DECISIONS]
    if len(kept) < len(trade):                                   # 截斷後檔數仍須 ≥ 下限：多餘的出清延後
        count = len(holdings) + sum(1 for t in kept if t not in holdings) - sum(1 for t in kept if trade[t] == 0)
        for t in [t for t in reversed(kept) if trade[t] == 0 and t in holdings]:
            if count >= params.min_count:
                break
            kept.remove(t)
            count += 1
    for t in set(trade) - set(kept):
        if t in holdings:
            reasons[t] = "watch"
    return {t: trade[t] for t in kept}, reasons
