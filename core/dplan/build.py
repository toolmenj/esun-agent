"""把一天的選股結果組成 D-Plan（官方 schema v4.3）：
sources → observations → market_view / inferences → decisions / no_trade_decisions → orders → agent_metadata

ID 規則：大寫前綴＋數字，從 1 連續遞增、不跳號、不補零，每日重新起算。
委託股數一律用官方公式（與 core/dplan/validator.check_orders 同一寫法）：
    目標股數 = int(target_weight × 前日淨值 ÷ 前日收盤價 // 1000) × 1000，委託 = 目標 − 現有
證據鏈預設用固定模板產生（確定性、零 API 成本）；skills/ 的 LLM 版本由呼叫端選用後覆寫對應段落。
"""

import re
from dataclasses import dataclass, field

from core.contracts import EventAdjustment
from core.portfolio.construct import after_weights, group_weights, load_params

FACT_LABELS = {  # 個股事實：鍵 → (說明, 單位)
    "mom_60_20_pct": ("第 60 至第 20 個交易日前的漲幅", "%"),
    "ret_5_pct": ("近 5 日漲跌", "%"),
    "rv_20_pct": ("近 20 日日報酬標準差", "%"),
    "turn_ratio": ("近 5 日均成交金額／近 60 日", "倍"),
    "inst_20_pct": ("近 20 日三大法人淨買超占成交金額", "%"),
    "rev_yoy_3m": ("近三個月月營收年增率平均", "%"),
}
DIRECTIONAL = {  # 有方向的因子：鍵 → (支持門檻, 顯示格式)；高於門檻＝支持持有
    "mom_60_20_pct": (0.0, "{:+.1f}%"),
    "rev_yoy_3m": (0.0, "{:+.1f}%"),
    "inst_20_pct": (0.0, "{:+.1f}%"),
    "turn_ratio": (1.0, "{:.2f} 倍"),
}
RISK_OF = {"mom_60_20_pct": "中期趨勢向下，排名可能反轉", "rev_yoy_3m": "基本面成長放緩，高波動可能來自下跌",
           "inst_20_pct": "法人持續賣超，籌碼面不支撐", "turn_ratio": "成交量萎縮，動能可能不延續"}
FACTOR_OF = {"mom_60_20_pct": "價格動能", "ret_5_pct": "價格動能", "rv_20_pct": "波動率",
             "turn_ratio": "成交量變化", "inst_20_pct": "法人籌碼", "rev_yoy_3m": "營收動能"}


@dataclass
class DayContext:
    team_id: str
    trade_date: str                     # T：委託成交日
    as_of: str                          # T−1：資料日（前一交易日）
    holdings: dict[str, int]            # 結算後持股（股）——正式環境以主辦方資料包為準
    cash: float
    prev_close: dict[str, float]
    market_of: dict[str, str]           # 代號 → "twse" / "tpex"
    trade_targets: dict[str, float]     # 今天要交易的標的 → 目標權重（0 = 出清）；不在這裡的持股＝不動
    rank: dict[str, float] = field(default_factory=dict)
    facts: dict[str, dict[str, float]] = field(default_factory=dict)
    hold_reasons: dict[str, str] = field(default_factory=dict)   # 不動的持股 → in_band / top_ranked / watch
    event_adjust: dict[str, EventAdjustment] = field(default_factory=dict)
    market: dict[str, float] = field(default_factory=dict)       # 市場級事實（150 檔漲跌家數、等權漲跌）
    calibration: dict = field(default_factory=dict)
    theme_note: str = ""                                          # 主題一致性說明（科技類占比），寫進 market_view
    model_version: str = "claude-opus-5"
    code_version: str = "git:unknown"
    run_started_at: str = ""
    run_completed_at: str = ""
    reference_nav: float | None = None    # 主辦方 nav_tradable（不是 aum，也不以本地行情覆蓋）


def prev_nav(ctx: DayContext) -> float:
    return ctx.reference_nav if ctx.reference_nav is not None else ctx.cash + sum(n * ctx.prev_close[t] for t, n in ctx.holdings.items())


def official_shares(weight: float, nav: float, close: float) -> int:
    return int(weight * nav / close // 1000) * 1000


class _Ids:
    def __init__(self, prefix):
        self.prefix, self.n = prefix, 0

    def next(self):
        self.n += 1
        return f"{self.prefix}{self.n}"


def _tidy(s: str) -> str:
    """模板拼接可能出現「。。」「；。」等重複標點：收成一個。"""
    return re.sub(r"[。；，、]+。", "。", re.sub(r"。{2,}", "。", s))


def _pct(x, d=1):
    return round(float(x), d)


def build_dplan(ctx: DayContext) -> dict:
    nav = prev_nav(ctx)
    S, O, I, D = _Ids("S"), _Ids("O"), _Ids("I"), _Ids("D")
    sources, observations, inferences, decisions, no_trade, orders = [], [], [], [], [], []
    as_of_ts = f"{ctx.as_of}T14:30:00+08:00"
    ymd, slash = ctx.as_of.replace("-", ""), ctx.as_of.replace("-", "/")

    # ---------------- ① sources
    src = {}
    def add_source(key, authority, url, name, as_of=as_of_ts, **extra):
        if key not in src:
            sid = S.next()
            sources.append({"source_id": sid, "authority": authority, "url": url, "name": name,
                            "content_as_of": as_of, **extra})
            src[key] = sid
        return src[key]
    add_source("twse_quote", "twse", f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json",
               f"TWSE 每日收盤行情（{ctx.as_of}，含成交金額與股數）")
    add_source("tpex_quote", "tpex", f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={slash}&type=EW&response=json",
               f"TPEx 上櫃每日收盤行情（{ctx.as_of}）")
    add_source("twse_inst", "twse", f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json",
               f"TWSE 三大法人買賣超（{ctx.as_of}）")
    add_source("tpex_inst", "tpex", f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash}&response=json",
               f"TPEx 三大法人買賣明細（{ctx.as_of}）")
    add_source("mops_rev", "mops", "https://mopsov.twse.com.tw/nas/t21/sii/t21sc03_0_0_0.html",
               "公開資訊觀測站 每月營業收入彙總表", as_of=f"{ctx.as_of}T00:00:00+08:00")

    def ticker_sources(t, keys):
        mk = ctx.market_of.get(t, "twse")
        out = [src[f"{mk}_quote"]]
        if "inst_20_pct" in keys:
            out.append(src[f"{mk}_inst"])
        if "rev_yoy_3m" in keys:
            out.append(src["mops_rev"])
        return out

    # ---------------- ② observations：市場級 + 個股
    m = ctx.market
    obs_market = O.next()
    observations.append({
        "obs_id": obs_market, "source_ref": [src["twse_quote"], src["tpex_quote"]], "topic": "tw_market",
        "statement": f"{ctx.as_of} 150 檔標的等權平均漲跌 {m.get('ew_chg_pct', 0):+.2f}%，上漲 {int(m.get('up', 0))} 檔、下跌 {int(m.get('down', 0))} 檔；"
                     f"近 20 日等權累計 {m.get('ew_ret_20_pct', 0):+.1f}%",
        "values": {k: _pct(v, 2) for k, v in m.items()} or {"ew_chg_pct": 0.0},
    })
    obs_of = {}
    involved = sorted(set(ctx.trade_targets) | set(ctx.holdings))
    for t in involved:
        f = {k: v for k, v in ctx.facts.get(t, {}).items() if k in FACT_LABELS and v is not None}
        if not f:
            f = {"prev_close": ctx.prev_close[t]}
        parts = [f"{FACT_LABELS[k][0]} {v:.1f}%" if k == "rv_20_pct" else          # 標準差沒有正負
                 f"{FACT_LABELS[k][0]} {v:+.1f}%" if FACT_LABELS[k][1] == "%" else
                 f"{FACT_LABELS[k][0]} {v:.2f}{FACT_LABELS[k][1]}" for k, v in f.items() if k in FACT_LABELS]
        oid = O.next()
        observations.append({"obs_id": oid, "source_ref": ticker_sources(t, f), "topic": "stock_factors",
                             "statement": f"{t} " + ("；".join(parts) if parts else f"前日收盤 {ctx.prev_close[t]}"),
                             "values": {k: _pct(v, 2) for k, v in f.items()}})
        obs_of[t] = oid
    for t, adj in ctx.event_adjust.items():                      # 事件證據
        for n in adj.evidence[:3]:
            sid = add_source(f"ev:{n.url}", n.authority, n.url, n.title[:300],
                             as_of=n.published_at if "+08:00" in n.published_at else f"{n.published_at[:10]}T00:00:00+08:00",
                             **({"archive_url": n.archive_url} if n.archive_url else {}))
            oid = O.next()
            observations.append({"obs_id": oid, "source_ref": [sid], "topic": "event",
                                 "statement": f"{t} {n.title}"[:500], "values": {"event_flag": 1}})
            obs_of.setdefault(f"ev:{t}", []).append(oid)

    # ---------------- ③ decisions（先決定動作，posture 依委託加總）
    pp = load_params()
    group_of = {t: g for g, ts in pp.groups.items() for t in ts}
    gw = group_weights(after_weights({t: w for t, w in ctx.trade_targets.items()}, ctx.holdings, ctx.prev_close, nav), pp)
    trades = []
    for t in sorted(ctx.trade_targets):
        w = round(min(ctx.trade_targets[t], 0.25 if t == "2330" else 0.10), 6)
        want = official_shares(w, nav, ctx.prev_close[t])
        have = ctx.holdings.get(t, 0)
        delta = want - have
        if delta == 0:
            if have:
                ctx.hold_reasons.setdefault(t, "in_band")
            continue
        action = "BUY" if have == 0 else "SELL_ALL" if want == 0 else "ADD" if delta > 0 else "TRIM"
        trades.append((t, w, action, delta))

    buy = sum(d * ctx.prev_close[t] for t, _, _, d in trades if d > 0)
    sell = sum(-d * ctx.prev_close[t] for t, _, _, d in trades if d < 0)
    net = buy - sell
    est_cash = (ctx.cash - net) / nav
    intent = "hold" if abs(net) <= 0.02 * nav * 0.9 else ("increase" if net > 0 else "reduce")
    lo, hi = max(0.0, round(est_cash - 0.03, 4)), min(0.25, round(est_cash + 0.05, 4))

    # ---------------- ④ inferences：每筆交易一筆；不動持股依理由歸併
    def factor_text(t):
        f = ctx.facts.get(t, {})
        bits = []
        if "mom_60_20_pct" in f: bits.append(f"價格動能（中期漲幅 {f['mom_60_20_pct']:+.1f}%）")
        if "rev_yoy_3m" in f: bits.append(f"營收動能（近三月年增 {f['rev_yoy_3m']:+.1f}%）")
        if "rv_20_pct" in f: bits.append(f"波動率（日波動 {f['rv_20_pct']:.1f}%）")
        if "inst_20_pct" in f: bits.append(f"法人籌碼（{f['inst_20_pct']:+.1f}%）")
        if "turn_ratio" in f: bits.append(f"成交量變化（{f['turn_ratio']:.2f} 倍）")
        return "、".join(bits)

    # 有方向的因子：數值高於門檻＝支持持有（波動率是入選依據、不分正反；近 5 日屬短線雜訊，不計）
    def stance(t):
        f = ctx.facts.get(t, {})
        pro, con = [], []
        for k, (thr, fmt) in DIRECTIONAL.items():
            if k in f:
                (pro if f[k] > thr else con).append(f"{FACTOR_OF[k]} {fmt.format(f[k])}")
        return pro, con

    # 每個因子在今日涉及標的間的 z 分數，用來挑各檔相對最弱／最強的因子當反方證據
    zs: dict[str, dict[str, float]] = {}
    for k in DIRECTIONAL:
        xs = {t: f[k] for t, f in ctx.facts.items() if k in f}
        if len(xs) >= 2:
            mu = sum(xs.values()) / len(xs)
            sd = (sum((x - mu) ** 2 for x in xs.values()) / len(xs)) ** 0.5
            for t, x in xs.items():
                zs.setdefault(t, {})[k] = (x - mu) / sd if sd > 0 else 0.0

    def counter_for_buy(t):
        f = ctx.facts.get(t, {})
        neg = {k: z for k, z in (zs.get(t) or {}).items() if f[k] <= DIRECTIONAL[k][0]}
        if not neg:
            neg = {k: f[k] - DIRECTIONAL[k][0] for k in DIRECTIONAL if k in f and f[k] <= DIRECTIONAL[k][0]}
        if neg:                                      # 有負向因子：取 z 分數最低者為主，其餘一併列出
            k = min(neg, key=neg.get)
            also = [f"{FACTOR_OF[j]}（{DIRECTIONAL[j][1].format(f[j])}）" for j in sorted(neg, key=neg.get) if j != k]
            return (f"{FACTOR_OF[k]}偏弱：{FACT_LABELS[k][0]} {DIRECTIONAL[k][1].format(f[k])}，{RISK_OF[k]}" +
                    (f"；另{'、'.join(also)}亦為負向" if also else ""))
        parts = [f"日波動 {f['rv_20_pct']:.1f}%"] if "rv_20_pct" in f else []
        if "ret_5_pct" in f:
            parts.append(f"近 5 日{'已回檔' if f['ret_5_pct'] < 0 else '已上漲'} {f['ret_5_pct']:+.1f}%")
        if not parts:
            return None
        return (f"方向性因子皆為正，主要風險在波動本身：{'、'.join(parts)}，" +
                ("回檔可能延續、單日損失較大" if f.get("ret_5_pct", 0) < 0 else "短線漲多後回檔幅度可能放大"))

    def counter_for_sell(t):
        f = ctx.facts.get(t, {})
        pos = {k: z for k, z in (zs.get(t) or {}).items() if f[k] > DIRECTIONAL[k][0]}
        if not pos:
            return None
        k = max(pos, key=pos.get)
        return f"{FACTOR_OF[k]}仍偏強：{FACT_LABELS[k][0]} {DIRECTIONAL[k][1].format(f[k])}，減碼可能錯失後續漲幅"

    cal = ctx.calibration or {}
    wtxt = "、".join(f"{k} {round(v * 100)}%" for k, v in (cal.get("weights") or {}).items() if v > 0)
    model_txt = f"機器學習與自主校正綜合排名（今日權重：{wtxt}）" if cal.get("method") == "ml_self_calibrated" else "五因子綜合排名"
    dec_of = {}
    for t, w, action, delta in trades:
        r = ctx.rank.get(t)
        rank_txt = f"波動前 50 名內排名百分位 {r:.2f}" if r is not None else "已不在波動前 50 名內"
        ev = ctx.event_adjust.get(t)
        premise = [obs_of[t], obs_market] + obs_of.get(f"ev:{t}", [])
        if action in ("BUY", "ADD"):
            ev_txt = f"事件審查：{ev.reason}，目標權重乘以 {ev.multiplier}。" if ev and ev.action == "downweight" else ""
            pro, con = stance(t)
            mom = ctx.facts.get(t, {}).get("mom_60_20_pct")
            if len(pro) > len(con) and (mom is None or mom > 0):     # 「高動能」要價格動能為正且方向性因子過半
                fit = (f"支持因子：{'、'.join(pro)}" + (f"；反對因子：{'、'.join(con)}" if con else "") +
                       "。方向性因子過半為正且中期價格動能向上，符合本 ETF 以高波動、高動能成長股為核心的選股原則")
            else:
                vol = ctx.facts.get(t, {}).get("rv_20_pct")
                fit = ((f"反對因子：{'、'.join(con)}" if con else "方向性因子資料不足") +
                       (f"；支持因子：{'、'.join(pro)}" if pro else "") +
                       ("。中期價格動能為負" if mom is not None and mom <= 0 and len(pro) > len(con) else "。方向性因子未過半") +
                       "，入選主因為波動排名" + (f"（日波動 {vol:.1f}%）" if vol is not None else "") +
                       "，權重依模型排名配置而非動能訊號")
            logic = (f"{t} 依{model_txt}，{rank_txt}，名列持有範圍；五因子事實：{factor_text(t)}。{ev_txt}"
                     f"{fit}，依目標權重 {w:.1%} {'建倉' if action == 'BUY' else '加碼'}。")
            counter = counter_for_buy(t)
        else:
            why = (f"事件審查：{ev.reason}" if ev else
                   f"{rank_txt}，已跌出續抱範圍（前 35 名）" if action == "SELL_ALL" else
                   f"權重偏離目標超過無交易帶或逾單檔上限緩衝，調回 {w:.1%}")
            logic = f"{t} {why}；五因子事實：{factor_text(t)}。依{model_txt}{'出清' if action == 'SELL_ALL' else '減碼'}，資金轉向排名更前的標的。"
            counter = counter_for_sell(t)
        iid = I.next()
        inferences.append({"inf_id": iid, "premise_refs": premise[:10], "logic": _tidy(logic)[:1000],
                           "conclusion": f"{t} {action} 至 {w:.1%}"[:300], "counter_evidence": counter})
        did = D.next()
        dec_of[t] = did
        decisions.append({"decision_id": did, "ticker": t, "action": action, "target_weight": w, "inference_refs": [iid],
                          "risk_check": (f"目標 {w:.1%} ≤ 上限 {'25' if t == '2330' else '10'}%"
                                         + (f"；{group_of[t]}合計 {gw.get(group_of[t], 0):.1%} ≤ {pp.group_cap:.0%}" if t in group_of else ""))[:300]})
        orders.append({"ticker": t, "side": "BUY" if delta > 0 else "SELL", "shares": abs(delta), "decision_ref": did,
                       "derivation_detail": f"floor({w}×{nav:,.0f}/{ctx.prev_close[t]}/1000)×1000={delta + ctx.holdings.get(t, 0):,}；現持 {ctx.holdings.get(t, 0):,}"[:300]})

    groups = {"in_band": "權重偏離目標小於無交易帶（3%），換手成本高於調整效益，維持不動",
              "top_ranked": f"依{model_txt}仍在續抱範圍（波動前 50 名內前 35 名），動能延續，維持部位",
              "watch": "排名下滑但尚未跌出續抱範圍，且非換股日，暫不調整、持續觀察",
              "frozen": "未取得主辦方前一交易日結算後的持股資料，依推估持股下單可能超賣或交割金額不足，今日全部續抱、不下委託",
              "endgame": "初賽剩不到 5 個交易日：換股的 5 日預測超額報酬付不起手續費與證交稅（開賽前凍結的規則），不再更換目標組合、維持部位"}
    held = [t for t in sorted(ctx.holdings) if t not in dec_of]
    by_reason: dict[str, list[str]] = {}
    for t in held:
        by_reason.setdefault(ctx.hold_reasons.get(t, "top_ranked"), []).append(t)
    for reason, ts in by_reason.items():
        iid = I.next()
        prem = [obs_market] + [obs_of[t] for t in ts][:9]
        inferences.append({"inf_id": iid, "premise_refs": prem,
                           "logic": f"{'、'.join(ts)}：{groups.get(reason, groups['top_ranked'])}。各檔價格動能、營收動能、波動率等五因子事實見所引用之事實層。"[:1000],
                           "conclusion": f"{len(ts)} 檔維持不動", "counter_evidence": None})
        for t in ts:
            r = ctx.rank.get(t)
            no_trade.append({"ticker": t, "reason_refs": [iid],
                             "reason": (f"排名百分位 {r:.2f}，" if r is not None else "") + groups.get(reason, "")[:200]})

    vetoed = [t for t, a in sorted(ctx.event_adjust.items()) if a.action == "veto" and t not in dec_of and t not in ctx.holdings]
    if vetoed:              # 排名進入持有範圍、但被事件否決而不買進的標的：讓事件證據有推論承接
        iid = I.next()
        inferences.append({"inf_id": iid, "premise_refs": [o for t in vetoed for o in obs_of.get(f"ev:{t}", [])][:10],
                           "logic": _tidy("；".join(f"{t} 事件審查：{ctx.event_adjust[t].reason}" for t in vetoed)[:900] +
                                          "。依本 ETF 風控規則，屬否決類事件者不納入投資組合。"),
                           "conclusion": f"{'、'.join(vetoed)} 事件否決，不買進"[:300], "counter_evidence": None})

    if not inferences:      # schema 要求 inferences ≥ 1（例如首日全現金且無交易時）
        iid = I.next()
        inferences.append({"inf_id": iid, "premise_refs": [obs_market], "logic": "今日無持股異動，維持現金部位等待下一個換股日。",
                           "conclusion": "無交易", "counter_evidence": None})

    regime = "risk_on" if m.get("ew_ret_20_pct", 0) > 2 else "risk_off" if m.get("ew_ret_20_pct", 0) < -2 else "neutral"
    stance = {"increase": "aggressive", "reduce": "defensive", "hold": "neutral"}[intent]
    cal_line = ""
    if cal.get("method") == "ml_self_calibrated":
        fs = {"pure_vol": "退回以波動度選股的預設規則", "equal": "改採各模型等權"}.get(cal.get("failsafe"), "啟動失效保護")
        mode = {"weighted": "依各模型近 20 日實際預測力配權", "failsafe": f"各模型近 20 日皆失準，{fs}",
                "warmup": "實績累積中，暫以等權起步"}.get(cal.get("mode"), cal.get("mode"))
        cal_line = f"Agent 自主校正：{mode}（{wtxt}）。"
    market_view = {
        "basis_refs": [obs_market],
        "logic": _tidy(f"150 檔等權近 20 日 {m.get('ew_ret_20_pct', 0):+.1f}%、前日 {m.get('ew_chg_pct', 0):+.2f}%，研判市場 {regime}。{cal_line}"
                  f"本 ETF 主動承擔較高波動以追求淨值成長，今日委託淨{'買' if net >= 0 else '賣'}約 {abs(net) / nav:.1%} 淨值，"
                  f"預估委託後現金 {est_cash:.1%}。{ctx.theme_note}")[:1000],
        "regime": regime, "stance": stance,
        "posture": {"net_exposure_intent": intent, "target_cash_pct_range": [lo, hi]},
        "counter_evidence": "高波動標的回檔時淨值波動放大；若各模型持續失準，Agent 將自動啟動失效保護" if regime != "risk_off" else
                            "市場轉弱，但本 ETF 主題為高動能成長，維持持股並由自主校正調整模型權重",
        "confidence": 0.6,
    }

    return {
        "schema_version": "4.3", "doc_type": "D-Plan", "team_id": ctx.team_id, "trade_date": ctx.trade_date,
        "sources": sources, "observations": observations, "market_view": market_view, "inferences": inferences,
        "decisions": decisions, "no_trade_decisions": no_trade, "orders": orders,
        "agent_metadata": {"model_provider": "anthropic", "model_version": ctx.model_version,
                           "run_started_at": ctx.run_started_at, "run_completed_at": ctx.run_completed_at,
                           "code_version": ctx.code_version},
    }
