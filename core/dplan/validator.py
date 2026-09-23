"""D-Plan 驗證器。

分兩層，對應官方的兩道關卡：
  L1 結構層 — D-Plan.schema.json（JSON Schema 2020-12）
  L2 語意層 — 官方 verify_dplan.py 的 C 檢查；這裡自行重建，代碼沿用官方反例揭露的編號

官方反例 TEAM_043 揭露的三項：
  C1  引用不存在的 id（孤兒決策）        → 拒收
  C2  委託股數 != 官方公式推導值          → 警告
  C9  posture 宣告與實際委託方向不符      → 警告
  C13 賣出股數超過實際持有                → 拒收

需要外部狀態（持股、前日淨值、前日收盤價）的檢查在缺資料時回報 SKIPPED，
不會假裝通過 —— 開賽前這些檢查必須全部亮綠燈。
"""

import json
import re
from pathlib import Path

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
    try:
        import jsonschema
    except ImportError:
        return [Finding("L1", SKIP, "jsonschema 未安裝，結構層未驗證")]
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    out = []
    for err in sorted(validator.iter_errors(plan), key=lambda e: list(e.path)):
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
    traded = {d["ticker"] for d in plan.get("decisions", [])}
    held = {n["ticker"] for n in plan.get("no_trade_decisions", [])}
    for dup in sorted(traded & held):
        out.append(Finding("C-COV", REJECT,
                           "{} 同時出現在 decisions 與 no_trade_decisions".format(dup)))
    for missing in sorted(set(prev_holdings) - traded - held):
        out.append(Finding("C-COV", REJECT, "前日持股 {} 未交代（兩邊都沒有）".format(missing)))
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
    for o in plan.get("orders", []):
        tk = o["ticker"]
        have = holdings.get(tk, 0)
        if o["side"] == "SELL" and o["shares"] > have:
            out.append(Finding("C13", REJECT,
                               "{} 賣出 {} 股 > 實際持有 {} 股".format(tk, o["shares"], have)))
        ref = target_w.get(o.get("decision_ref"))
        if ref and prev_nav and prev_close and tk in prev_close:
            want = int(ref[1] * prev_nav / prev_close[tk] // 1000) * 1000
            delta = want - have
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
             prev_nav=None, prev_close=None, cash=None):
    findings = []
    findings += check_schema(plan, schema_path)
    findings += check_id_sequence(plan)
    findings += check_reference_chain(plan)
    findings += check_funding_for(plan)
    findings += check_funding_gap(plan, prev_close, prev_nav, cash)
    findings += check_coverage(plan, prev_holdings)
    findings += check_orders(plan, holdings, prev_nav, prev_close)
    findings += check_posture(plan, prev_close, prev_nav, cash)
    findings += check_filename(plan, path)
    return findings


def is_submittable(findings):
    return not any(f.level == REJECT for f in findings)
