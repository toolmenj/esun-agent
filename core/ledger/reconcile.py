"""與主辦方結算對帳，偏差即告警。

自行推算的現金／淨值 vs 主辦方給的數字（持股 API 回應或淨值表），相對偏差超過 TOLERANCE（0.1%）就告警。
主辦方沒給數字時狀態為 unverified，也要告警——開賽後每天都必須有一個能對的數字。
"""

TOLERANCE = 0.001


def reconcile(derived: dict, official: dict, tol: float = TOLERANCE) -> dict:
    """derived / official 各為 {"cash": …, "nav": …}（缺的填 None）。
    回傳 {"status": ok|alert|unverified, "checks": {欄位: {derived, official, diff_pct}}, "alerts": [說明]}。"""
    checks, alerts = {}, []
    for k in ("cash", "nav"):
        d, o = derived.get(k), official.get(k)
        if d is None or o is None:
            continue
        base = official.get("nav") or abs(o) or 1.0                   # 現金偏差以淨值為分母，避免現金近 0 時放大
        diff = (d - o) / base
        checks[k] = {"derived": round(d, 2), "official": round(o, 2), "diff_pct": round(diff * 100, 4)}
        if abs(diff) > tol:
            alerts.append(f"{k} 自行推算 {d:,.0f} 與主辦方 {o:,.0f} 偏差 {diff:+.3%}（容許 ±{tol:.1%}）")
    if not checks:
        return {"status": "unverified", "checks": {}, "alerts": ["主辦方未提供現金或淨值，今日無法對帳"]}
    return {"status": "alert" if alerts else "ok", "checks": checks, "alerts": alerts}
