"""D-Plan 驗證器。

分兩層，對應官方的兩道關卡：
  L1 結構層 — D-Plan.schema.json（JSON Schema 2020-12）
  L2 語意層 — 官方 verify_dplan.py 的 C 檢查；這裡自行重建，代碼沿用官方反例揭露的編號

官方反例 TEAM_043 揭露的三項：
  C1  引用不存在的 id（孤兒決策）        → 拒收
  C2  委託股數 != 官方公式推導值          → 警告
  C9  posture 宣告與實際委託方向不符      → 警告
  C13 賣出股數超過實際持有                → 拒收

業務規則（compliance=True）：C-UNIV 名單外、C-CNT 檔數、C-WGT 單檔上限、C-CASH 現金 → 警告（官方記警告，不拒收）

需要外部狀態（持股、前日淨值、前日收盤價）的檢查在缺資料時回報 SKIPPED，
不會假裝通過 —— 開賽前這些檢查必須全部亮綠燈。
"""

import json
import math
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

REJECT, WARN, SKIP = "REJECT", "WARN", "SKIP"

_PREFIX = {
    "sources": ("source_id", "S"),
    "observations": ("obs_id", "O"),
    "inferences": ("inf_id", "I"),
    "decisions": ("decision_id", "D"),
}


class Finding:
    def __init__(self, code, level, message):
        self.code, self.level, self.message = code, level, message

    def __repr__(self):
        return "[{}] {}: {}".format(self.level, self.code, self.message)


def _ids(plan, layer):
    key = _PREFIX[layer][0]
    return [item[key] for item in plan.get(layer, []) if key in item]


def check_schema(plan, schema_path):
    """L1 結構層。"""
    def nonfinite(obj):
        if isinstance(obj, float):
            return not math.isfinite(obj)
        if isinstance(obj, dict):
            return any(nonfinite(v) for v in obj.values())
        if isinstance(obj, list):
            return any(nonfinite(v) for v in obj)
        return False
    if nonfinite(plan):
        return [Finding("L1", REJECT, "JSON 不允許 NaN 或 Infinity")]
    try:
        import jsonschema
    except ImportError:
        return [Finding("L1", SKIP, "jsonschema 未安裝，結構層未驗證")]
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    out = []
    for err in sorted(validator.iter_errors(plan), key=lambda e: tuple(map(str, e.path))):
        loc = "/".join(str(p) for p in err.path) or "(root)"
        out.append(Finding("L1", REJECT, "{}: {}".format(loc, err.message)))
    return out


def check_id_sequence(plan):
    """流水號：從 1 開始、連續遞增、不跳號、不補前導零、同層不重複。"""
    out = []
    for layer, (_key, prefix) in _PREFIX.items():
        ids = _ids(plan, layer)
        if not ids:
            continue
        for i in ids:
            if not re.fullmatch(prefix + r"[1-9][0-9]{0,2}", i):
                out.append(Finding("C-ID", REJECT,
                                   "{}: id '{}' 格式錯誤（不可有前導零）".format(layer, i)))
        if len(set(ids)) != len(ids):
            out.append(Finding("C-ID", REJECT, "{}: id 重複 {}".format(layer, ids)))
        nums = [int(i[1:]) for i in ids if i[1:].isdigit()]
        if nums and nums != list(range(1, len(nums) + 1)):
            out.append(Finding("C-ID", REJECT,
                               "{}: 流水號需從 1 連續遞增，實際為 {}".format(layer, nums)))
    return out


def check_reference_chain(plan):
    """C1 引用鏈完整性 —— order→decision→inference→observation→source 不得斷環。"""
    out = []
    known = {layer: set(_ids(plan, layer)) for layer in _PREFIX}

    def ref(where, refs, layer):
        for r in refs or []:
            if r not in known[layer]:
                out.append(Finding("C1", REJECT,
                                   "{} 引用不存在的 {}（孤兒引用）".format(where, r)))

    for o in plan.get("observations", []):
        ref("observation " + str(o.get("obs_id")), o.get("source_ref"), "sources")
    ref("market_view", plan.get("market_view", {}).get("basis_refs"), "observations")
    for i in plan.get("inferences", []):
        ref("inference " + str(i.get("inf_id")), i.get("premise_refs"), "observations")
    for d in plan.get("decisions", []):
        did = str(d.get("decision_id"))
        ref("decision " + did, d.get("inference_refs"), "inferences")
        ref("decision " + did + ".funding_for", d.get("funding_for"), "decisions")
    for n in plan.get("no_trade_decisions", []):
        ref("no_trade " + str(n.get("ticker")), n.get("reason_refs"), "inferences")
    for o in plan.get("orders", []):
        ref("order " + str(o.get("ticker")), [o.get("decision_ref")], "decisions")

    used = {o.get("decision_ref") for o in plan.get("orders", [])}
    for d in plan.get("decisions", []):
        if d.get("decision_id") not in used:
            out.append(Finding("C1b", WARN,
                               "decision {} 沒有對應的 order".format(d.get("decision_id"))))
    return out


def check_funding_for(plan):
    """C14 資金調度宣告。

    schema 對 funding_for 的要求有三項：
      ① 標記方自己必須是賣出（action=TRIM/SELL_ALL）
      ② 指向的必須是同日的 BUY/ADD 決策
      ③ 缺口必須真的存在——拿掉調度賣出重算，現金比要跌破
         market_view.target_cash_pct_range 下限，否則「錢夠卻宣稱調度」即拒件

    ③ 需要前收與淨值才能重算，見 check_funding_gap()。
    """
    out = []
    action = {d["decision_id"]: d.get("action") for d in plan.get("decisions", [])}
    for d in plan.get("decisions", []):
        if not d.get("funding_for"):
            continue
        if d.get("action") not in ("TRIM", "SELL_ALL"):
            out.append(Finding("C14", REJECT,
                               "{} 標記了 funding_for，但其 action={}（須為 TRIM/SELL_ALL）"
                               .format(d["decision_id"], d.get("action"))))
        for target in d["funding_for"]:
            if action.get(target) not in ("BUY", "ADD"):
                out.append(Finding("C14", REJECT,
                                   "{}.funding_for 指向 {}，但其 action={}（須為 BUY/ADD）"
                                   .format(d["decision_id"], target, action.get(target))))
    return out


def check_funding_gap(plan, prev_close, prev_nav, cash):
    """C14③ 缺口存在性：不執行調度賣出時，現金比須跌破宣告下限。"""
    flagged = [d for d in plan.get("decisions", []) if d.get("funding_for")]
    if not flagged:
        return []
    if not (prev_close and prev_nav and cash is not None):
        return [Finding("C14", SKIP, "未提供前收/淨值/現金，資金缺口存在性未驗證")]

    by_decision = {o.get("decision_ref"): o for o in plan.get("orders", [])}
    orders = plan.get("orders", [])
    buy = sum(o["shares"] * prev_close.get(o["ticker"], 0) for o in orders if o["side"] == "BUY")
    sell = sum(o["shares"] * prev_close.get(o["ticker"], 0) for o in orders if o["side"] == "SELL")

    withheld = 0
    for d in flagged:
        o = by_decision.get(d["decision_id"])
        if o and o["side"] == "SELL":
            withheld += o["shares"] * prev_close.get(o["ticker"], 0)

    lo = plan["market_view"]["posture"]["target_cash_pct_range"][0]
    without = (cash - buy + (sell - withheld)) / prev_nav
    if without >= lo:
        return [Finding("C14", REJECT,
                        "宣稱資金調度，但不執行該筆賣出時現金比仍有 {:.2%}（≥ 宣告下限 {:.0%}），"
                        "缺口不存在".format(without, lo))]
    return []


def check_coverage(plan, prev_holdings):
    """昨日每一檔持股都要出現在 decisions 或 no_trade_decisions，擇一且不重複。"""
    if prev_holdings is None:
        return [Finding("C-COV", SKIP, "未提供前日持股，覆蓋完整性未驗證")]
    out = []
    for layer in ("decisions", "no_trade_decisions", "orders"):
        for ticker, count in Counter(x["ticker"] for x in plan.get(layer, [])).items():
            if count > 1:
                out.append(Finding("C-DUP", REJECT, f"{layer}: {ticker} 重複 {count} 次"))
    traded = {d["ticker"] for d in plan.get("decisions", [])}
    held = {n["ticker"] for n in plan.get("no_trade_decisions", [])}
    for dup in sorted(traded & held):
        out.append(Finding("C-COV", REJECT,
                           "{} 同時出現在 decisions 與 no_trade_decisions".format(dup)))
    for missing in sorted(set(prev_holdings) - traded - held):
        out.append(Finding("C-COV", REJECT, "前日持股 {} 未交代（兩邊都沒有）".format(missing)))
    for extra in sorted(held - set(prev_holdings)):
        out.append(Finding("C-COV", REJECT, f"未持有 {extra} 卻列入 no_trade_decisions"))
    return out


def check_orders(plan, holdings, prev_nav, prev_close):
    """C2 委託股數須等於官方公式推導值；C13 賣出不得超過實際持有。"""
    out = []
    for o in plan.get("orders", []):
        if o.get("shares", 0) % 1000:
            out.append(Finding("C-LOT", REJECT,
                               "{} 委託 {} 股非整股".format(o["ticker"], o["shares"])))
    if holdings is None:
        out.append(Finding("C2/C13", SKIP, "未提供持股/淨值/前收，委託推導與超賣未驗證"))
        return out
    target_w = {d["decision_id"]: (d["ticker"], d["target_weight"])
                for d in plan.get("decisions", [])}
    by_ref = Counter(o["decision_ref"] for o in plan.get("orders", []))
    for d in plan.get("decisions", []):
        if by_ref[d["decision_id"]] > 1:
            out.append(Finding("C-ORDER", REJECT, f"{d['decision_id']} 必須恰好對應一筆委託"))
        tk = d["ticker"]
        if prev_nav and prev_close and tk in prev_close:
            have = holdings.get(tk, 0)
            want = int(d["target_weight"] * prev_nav / prev_close[tk] // 1000) * 1000
            expected = "BUY" if have == 0 and want > 0 else "SELL_ALL" if have > 0 and want == 0 else \
                "ADD" if want > have else "TRIM" if 0 < want < have else None
            if d["action"] != expected:
                out.append(Finding("C-ACTION", REJECT,
                                   f"{tk} action={d['action']}，持股 {have} → {want} 應為 {expected or '不交易'}"))
    for o in plan.get("orders", []):
        tk = o["ticker"]
        have = holdings.get(tk, 0)
        if o["side"] == "SELL" and o["shares"] > have:
            out.append(Finding("C13", REJECT,
                               "{} 賣出 {} 股 > 實際持有 {} 股".format(tk, o["shares"], have)))
        ref = target_w.get(o.get("decision_ref"))
        if ref and ref[0] != tk:
            out.append(Finding("C-ORDER", REJECT, f"{tk} 委託引用了 {ref[0]} 的決策"))
        if ref and prev_nav and prev_close and tk in prev_close:
            want = int(ref[1] * prev_nav / prev_close[tk] // 1000) * 1000
            delta = want - have
            if delta == 0 or o["side"] != ("BUY" if delta > 0 else "SELL"):
                out.append(Finding("C-SIDE", REJECT, f"{tk} 委託方向與官方公式差額 {delta} 不一致"))
            if abs(delta) != o["shares"]:
                out.append(Finding("C2", WARN,
                                   "{} 委託 {} 股，官方公式推導為 {} 股"
                                   .format(tk, o["shares"], abs(delta))))
    return out


def check_posture(plan, prev_close, prev_nav, cash):
    """C9 posture 是承諾：宣告的淨曝險方向與現金區間必須與委託加總相符。"""
    if not (prev_close and prev_nav):
        return [Finding("C9", SKIP, "未提供前收/淨值，posture 一致性未驗證")]
    out = []
    orders = plan.get("orders", [])
    buy = sum(o["shares"] * prev_close.get(o["ticker"], 0) for o in orders if o["side"] == "BUY")
    sell = sum(o["shares"] * prev_close.get(o["ticker"], 0) for o in orders if o["side"] == "SELL")
    net = buy - sell
    intent = plan["market_view"]["posture"]["net_exposure_intent"]
    if intent == "increase" and net <= 0:
        out.append(Finding("C9", WARN, "宣告 increase 但淨買賣為 {:,.0f}（須淨買超）".format(net)))
    if intent == "reduce" and net >= 0:
        out.append(Finding("C9", WARN, "宣告 reduce 但淨買賣為 {:,.0f}（須淨賣超）".format(net)))
    if intent == "hold" and abs(net) > 0.02 * prev_nav:
        out.append(Finding("C9", WARN,
                           "宣告 hold 但淨買賣 {:,.0f} 超過淨值 2%".format(net)))
    if cash is not None:
        lo, hi = plan["market_view"]["posture"]["target_cash_pct_range"]
        est = (cash - net) / prev_nav
        if not lo <= est <= hi:
            out.append(Finding("C9", WARN,
                               "預估現金比 {:.2%} 不在宣告區間 [{:.0%}, {:.0%}]".format(est, lo, hi)))
    return out


_rules = None


def _compliance_rules():
    global _rules
    if _rules is None:
        root = Path(__file__).resolve().parents[2]
        comp = yaml.safe_load((root / "rules" / "compliance.yaml").read_text(encoding="utf-8"))
        uni = yaml.safe_load((root / comp["universe_file"]).read_text(encoding="utf-8"))
        _rules = {**comp, "universe": {str(t["ticker"]) for t in uni["tickers"]}}
    return _rules


def check_compliance(plan, holdings, prev_nav, prev_close, cash):
    """業務規則（辦法五(七)～(九)、(十四)，數字讀 rules/compliance.yaml）：以前收、委託全數成交估算結算後狀態。
      C-UNIV  持有或買進 150 檔名單外個股
      C-CNT   持股檔數非 20–30
      C-WGT   單檔超過上限 10%（2330 為 25%）；因加碼而超限當日即記警告，價格波動超限有 5 日寬限
      C-CASH  現金為負或超過 25%
    官方對這些情形是「記警告」而非拒收，所以等級為 WARN；未提供持股／前收／淨值／現金時回報 SKIP。"""
    if holdings is None or not prev_close or not prev_nav or cash is None:
        return [Finding("C-BIZ", SKIP, "未提供持股/前收/淨值/現金，業務規則未驗證")]
    rules = _compliance_rules()
    needed = set(holdings) | {o["ticker"] for o in plan.get("orders", [])}
    if any(t not in prev_close or not math.isfinite(prev_close[t]) or prev_close[t] <= 0 for t in needed):
        return [Finding("C-BIZ", SKIP, "持股或委託標的缺少有效前收，業務規則未驗證")]
    fee, tax = rules["trading"]["fee_rate"], rules["trading"]["tax_rate"]
    after, cash_after, bought = dict(holdings), cash, set()
    for o in plan.get("orders", []):
        tk, n = o["ticker"], o["shares"]
        amount = n * prev_close.get(tk, 0)
        if o["side"] == "BUY":
            after[tk] = after.get(tk, 0) + n
            cash_after -= amount * (1 + fee)
            bought.add(tk)
        else:
            after[tk] = after.get(tk, 0) - n
            cash_after += amount * (1 - fee - tax)
    after = {t: n for t, n in after.items() if n > 0}

    out = []
    for t in sorted(set(after) - rules["universe"]):
        out.append(Finding("C-UNIV", WARN, "{} 不在 150 檔名單內".format(t)))
    lo, hi = rules["holdings"]["min_count"], rules["holdings"]["max_count"]
    if not lo <= len(after) <= hi:
        out.append(Finding("C-CNT", WARN, "委託後持股 {} 檔，須介於 {}–{} 檔".format(len(after), lo, hi)))
    caps = {str(k): v for k, v in rules["weights"]["exceptions"].items()}
    nav_after = cash_after + sum(n * prev_close[t] for t, n in after.items())
    if nav_after <= 0:
        return out + [Finding("C-NAV", REJECT, "委託後可交易淨值必須為正")]
    for t, n in sorted(after.items()):
        if t not in prev_close:
            out.append(Finding("C-WGT", SKIP, "{} 缺前收，權重未驗證".format(t)))
            continue
        w, cap = n * prev_close[t] / nav_after, caps.get(t, rules["weights"]["default_max"])
        if w > cap:
            why = ("加碼造成，當日即記警告" if t in bought else
                   "價格波動造成，{} 個交易日內須減碼".format(rules["weights"]["breach_grace_days_price_drift"]))
            out.append(Finding("C-WGT", WARN, "{} 委託後權重 {:.2%} 超過上限 {:.0%}（{}）".format(t, w, cap, why)))
    pct = cash_after / nav_after
    if not rules["cash"]["min_pct"] <= pct <= rules["cash"]["max_pct"]:
        out.append(Finding("C-CASH", WARN, "委託後現金估 {:.2%}，須介於 {:.0%}–{:.0%}".format(
            pct, rules["cash"]["min_pct"], rules["cash"]["max_pct"])))
    return out


def check_state(plan, holdings, prev_nav, prev_close, cash):
    """需要的外部狀態不能缺價、非有限數、負持股；不可默默用 0 元估算委託。"""
    if holdings is None or prev_close is None or prev_nav is None or cash is None:
        return [Finding("C-STATE", SKIP, "缺少持股/前收/淨值/現金，完整語意檢查未完成")]
    finite = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    out = []
    if not finite(prev_nav) or prev_nav <= 0 or not finite(cash) or cash < 0:
        out.append(Finding("C-STATE", REJECT, "淨值須為有限正數，現金須為有限非負數"))
    for t, n in holdings.items():
        if not finite(n) or n < 0 or int(n) != n:
            out.append(Finding("C-STATE", REJECT, f"{t} 持股不是非負整數"))
    involved = set(holdings) | {d["ticker"] for d in plan["decisions"]} | {o["ticker"] for o in plan["orders"]}
    for t in sorted(involved):
        px = prev_close.get(t)
        if not finite(px) or px <= 0:
            out.append(Finding("C-STATE", REJECT, f"{t} 缺少有效前收（不可用 0 估價）"))
    return out


def check_times(plan):
    """檢查真實日期、執行順序、來源時點，不只比字串格式。"""
    out = []
    try:
        date.fromisoformat(plan["trade_date"])
        meta = plan["agent_metadata"]
        start = datetime.fromisoformat(meta["run_started_at"])
        done = datetime.fromisoformat(meta["run_completed_at"])
        times = [start, done] + [datetime.fromisoformat(s["content_as_of"]) for s in plan["sources"]]
        if any(t.utcoffset() != timedelta(hours=8) for t in times):
            out.append(Finding("C-TIME", REJECT, "時間必須含台北時區 +08:00"))
        if start > done:
            out.append(Finding("C-TIME", REJECT, "執行開始晚於完成時間"))
        if any(t > done for t in times[2:]):
            out.append(Finding("C-TIME", REJECT, "來源內容時點晚於 Agent 完成時間"))
    except (ValueError, TypeError):
        out.append(Finding("C-TIME", REJECT, "日期或時間無效"))
    lo, hi = plan["market_view"]["posture"]["target_cash_pct_range"]
    if lo > hi:
        out.append(Finding("C9", REJECT, "宣告現金區間下限大於上限"))
    return out


def check_filename(plan, path):
    """檔名須為 D-Plan_<team_id>_<trade_date>.json 且與內容一致。"""
    if path is None:
        return []
    want = "D-Plan_{}_{}.json".format(plan.get("team_id"), plan.get("trade_date"))
    if Path(path).name != want:
        return [Finding("C-NAME", REJECT,
                        "檔名應為 {}，實際為 {}".format(want, Path(path).name))]
    return []


def validate(plan, schema_path, path=None, holdings=None, prev_holdings=None,
             prev_nav=None, prev_close=None, cash=None, compliance=False):
    """compliance=True 另檢查業務規則（150 檔、20–30 檔、單檔上限、現金 0–25%）。
    官方正例是縮小比例的示範檔（3 檔持股），不適用業務規則，所以預設不開；每日執行一律要開。"""
    findings = []
    findings += check_schema(plan, schema_path)
    if any(f.level in (REJECT, SKIP) for f in findings):
        return findings       # 結構不合法時不索引語意欄位，回報錯誤而非崩潰
    findings += check_times(plan)
    state_findings = check_state(plan, holdings, prev_nav, prev_close, cash)
    findings += state_findings
    if any(f.level == REJECT for f in state_findings):
        return findings
    findings += check_id_sequence(plan)
    findings += check_reference_chain(plan)
    findings += check_funding_for(plan)
    findings += check_funding_gap(plan, prev_close, prev_nav, cash)
    findings += check_coverage(plan, prev_holdings)
    findings += check_orders(plan, holdings, prev_nav, prev_close)
    findings += check_posture(plan, prev_close, prev_nav, cash)
    findings += check_filename(plan, path)
    if compliance:
        findings += check_compliance(plan, holdings, prev_nav, prev_close, cash)
    return findings


def is_submittable(findings):
    return not any(f.level == REJECT for f in findings)


def is_clean(findings):
    """本地正式執行標準：拒收、警告或未驗證項目一律不算完整通過。"""
    return not any(f.level in (REJECT, WARN, SKIP) for f in findings)
