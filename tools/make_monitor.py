"""開賽期間每日監控面板（#22）：淨值、前 6 名門檻、自主校正、Active Share、科技占比、警告與繳交天數。

    python tools/make_monitor.py                                   # 讀 logs/runs/（正式），比賽期間由排程每天跑
    python tools/make_monitor.py --runs logs/dryrun --start 2026-09-01 --data research   # 用歷史空跑預覽
    → logs/monitor/index.html（單一檔案，資料內嵌，可直接開啟或上傳）

讀取 logs/runs/<交易日>/。tools/daily.py 每次產出放在 versions/<HHMM>/，SUBMIT.json 指定當天上傳的版本；
以下檔案先讀指定版本（沒有 SUBMIT.json 時取最後一個版本），找不到再讀日期目錄本身（--simulate 空跑沒有版本目錄）：
    ledger.json        結算後持股、現金、前收淨值（nav_prev_close）
    calibration.json   自主校正模式與權重
    active_share.json  對 30 檔主動 ETF 的最低 Active Share
    theme.json         委託後科技類占比
    findings.json      我方 validator 結果（REJECT＝不可提交、WARN＝預估會被記警告）
    alerts.json        當天告警
    state_after.json   只有 --simulate 有：當日收盤淨值
日期目錄另有：
    submissions.jsonl  上傳紀錄（自動上傳，或人工上傳後 python tools/daily.py record），in_window 為真才算有繳交
    receipt.json       主辦方回執（提交 API 出來後）：{"accepted": bool, "warnings": ["..."]}，有就以它為準
沒有任何上傳紀錄時，繳交天數與警告次數以我方 validator「預估」，頁面會標明

前 6 名門檻：主辦方沒有公布排名，用「同期隨機挑 22 檔等權的 3000 支模擬隊伍」的第 96 百分位估計
（150 隊取前 6 ≈ 前 4%，與 research/optimize.py 的 thresholds 同一口徑）。
"""

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OUT = ROOT / "logs" / "monitor"
TEMPLATE = ROOT / "tools" / "monitor_template.html"
TEAMS, TOP, PICKS = 3000, 0.96, 22


def _yaml(rel):
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def _json(p: Path, default=None):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def source_dir(day: Path) -> Path:
    """當天產出檔所在：SUBMIT.json 指定的版本 → 最後一個版本 → 日期目錄本身。"""
    ptr = _json(day / "SUBMIT.json")
    if ptr and (day / "versions" / ptr["version"]).is_dir():
        return day / "versions" / ptr["version"]
    versions = sorted(p for p in (day / "versions").glob("*") if p.is_dir()) if (day / "versions").is_dir() else []
    return versions[-1] if versions else day


def read_receipt(day: Path) -> dict | None:
    """主辦方回執優先；否則用人工上傳紀錄（窗口內有上傳就算繳交，官方警告未知）。"""
    rec = _json(day / "receipt.json")
    if rec is not None:
        return rec
    p = day / "submissions.jsonl"
    if not p.exists():
        return None
    ups = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    return {"accepted": any(u.get("in_window") for u in ups), "warnings": [], "manual": True, "uploads": len(ups)}


def read_day(day: Path) -> dict | None:
    """一個執行日的摘要；沒有 ledger.json（run_day 中途失敗）回傳 None。"""
    src = source_dir(day)

    def get(name, default=None):
        return _json(src / name, _json(day / name, default))

    ledger = get("ledger.json")
    if ledger is None:
        return None
    cal, act = get("calibration.json", {}), get("active_share.json", {})
    theme, findings = get("theme.json", {}), get("findings.json", [])
    after, receipt = get("state_after.json"), read_receipt(day)
    nav = ledger["nav_prev_close"]
    stock = nav - ledger["cash"]
    return {
        "date": day.name, "version": src.name if src != day else None, "as_of": ledger.get("as_of"), "nav": nav, "ledger_source": ledger.get("source"),
        "nav_close": after["nav_close"] if after else None,
        "holdings": len(ledger.get("holdings", {})), "cash_pct": ledger["cash"] / nav if nav else None,
        "stock_pct": stock / nav if nav else None,
        "mode": cal.get("mode"), "weights": cal.get("weights", {}), "ic": cal.get("ic", {}),
        "as_min": act.get("min"), "as_worst": act.get("worst_etf"), "as_error": act.get("error"),
        "tech": theme.get("after"),
        "submittable": not any(f["level"] == "REJECT" for f in findings),
        "warns": [f"[{f['code']}] {f['message']}" for f in findings if f["level"] == "WARN"],
        "alerts": get("alerts.json") or (get("run.json") or {}).get("alerts", []),
        "receipt": receipt,
    }


def streak(flags: list[bool]) -> int:
    """結尾連續為真的天數。"""
    n = 0
    for f in reversed(flags):
        if not f:
            break
        n += 1
    return n


DRIFT = re.compile(r"\[C-WGT\] (\d{4,6}) .*價格波動造成")


def drift_streaks(days: list[dict]) -> dict[str, int]:
    """價格波動造成的單檔超限：每檔到最後一天為止連續幾天（辦法給 5 個交易日寬限）。"""
    names = {m for d in days for w in d["warns"] for m in DRIFT.findall(w)}
    out = {t: streak([any(t in DRIFT.findall(w) for w in d["warns"]) for d in days]) for t in names}
    return {t: n for t, n in sorted(out.items()) if n}


def counters(days: list[dict], rules: dict) -> dict:
    sub, as_floor = rules["submission"], rules.get("active_share", {}).get("min", 0.20)
    official = all(d["receipt"] is not None for d in days) and bool(days)
    manual = official and any(d["receipt"].get("manual") for d in days)    # 人工上傳紀錄：知道有沒有交，不知道官方警告
    ok = sum((d["receipt"] or {}).get("accepted", False) if official else d["submittable"] for d in days)
    if official and not manual:
        warn_days = sum(bool(d["receipt"].get("warnings")) for d in days)
    else:
        warn_days = sum(bool(d["warns"]) or not d["submittable"] or (official and not d["receipt"]["accepted"])
                        for d in days)
    total, need = sub["total_trading_days"], sub["min_successful_days"]
    return {
        "official": official, "manual": manual,
        "ran": len(days), "ok": ok, "failed": len(days) - ok,
        "need": need, "total": total, "fail_budget": total - need - (len(days) - ok),
        "warn_days": warn_days, "warn_max": rules["warnings"]["max_before_disqualify"],
        "as_floor": as_floor, "as_disq": rules["active_share"]["consecutive_days_to_disqualify"],
        "as_streak": streak([d["as_min"] is not None and d["as_min"] < as_floor for d in days]),
        "drift": drift_streaks(days),
    }


def threshold_path(snaps, start_as_of: str, dates: list[str], seed=11105) -> dict:
    """從 start_as_of 收盤到每個日期：150 檔等權報酬、隨機 22 檔隊伍的前 4% 門檻。"""
    from core.models.ml_rank import snapshot_panels
    close = snapshot_panels(snaps)["close"]
    if start_as_of not in close.index:
        return {}
    base = close.loc[start_as_of]
    cols = base.dropna().index
    rng = np.random.default_rng(seed)
    picks = np.argsort(rng.random((TEAMS, len(cols))), axis=1)[:, :PICKS]
    out = {}
    for d in dates:
        if d not in close.index:
            continue
        r = (close.loc[d, cols] / base[cols] - 1).fillna(0).to_numpy()
        out[d] = {"bench": round(float(r.mean()), 4), "top6": round(float(np.quantile(r[picks].mean(axis=1), TOP)), 4)}
    return out


def load_snaps(source):
    if source == "research":
        from research.load import load_snapshots
    else:
        from core.store.snapshot import load_snapshots
    return load_snapshots()


def build(runs: Path, start: str, end: str, data_source: str | None) -> dict:
    rules = _yaml("rules/compliance.yaml")
    initial = float(_yaml("config/settings.yaml")["initial_nav"])
    days = [x for x in (read_day(p) for p in sorted(runs.glob("????-??-??")) if start <= p.name <= end) if x]
    names = {t["ticker"]: t["name"] for t in _yaml("rules/universe.yaml")["tickers"]}

    # 淨值點：每天的前收淨值（日期＝as_of），最後一天若有模擬收盤再補一點
    nav = [{"date": d["as_of"], "nav": d["nav"]} for d in days]
    if days and days[-1]["nav_close"]:
        nav.append({"date": days[-1]["date"], "nav": days[-1]["nav_close"]})
    th = {}
    if data_source and days:
        try:
            th = threshold_path(load_snaps(data_source), days[0]["as_of"], [p["date"] for p in nav])
        except Exception as exc:                                    # noqa: BLE001  門檻是參考值，算不出來不影響其他
            print(f"前 6 名門檻計算失敗：{exc}", file=sys.stderr)
    for p in nav:
        p["ret"] = round(p["nav"] / initial - 1, 4)
        p.update(th.get(p["date"], {}))

    return {"generated_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
            "runs": str(runs.relative_to(ROOT)) if runs.is_relative_to(ROOT) else str(runs),
            "initial": initial, "days": days, "nav": nav, "counters": counters(days, rules), "names": names}


def main():
    contest = _yaml("config/settings.yaml")["contest"]
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", default=str(ROOT / "logs" / "runs"))
    ap.add_argument("--start", default=contest["start_date"])
    ap.add_argument("--end", default=contest["end_date"])
    ap.add_argument("--data", choices=("market", "research", "none"), default="market",
                    help="算前 6 名門檻用的行情（none＝不算）")
    ap.add_argument("--out", default=str(OUT / "index.html"))
    args = ap.parse_args()
    runs = Path(args.runs).resolve()
    data = build(runs, args.start, args.end, None if args.data == "none" else args.data)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tpl = TEMPLATE.read_text(encoding="utf-8")
    out.write_text(tpl.replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":"))), encoding="utf-8")
    c = data["counters"]
    print(f"{len(data['days'])} 個執行日 → {out}")
    print(f"成功繳交 {c['ok']}/{c['ran']}（{'官方回執' if c['official'] else '預估'}），警告 {c['warn_days']}/{c['warn_max']}，"
          f"Active Share 連續違反 {c['as_streak']} 日")
    return 0


if __name__ == "__main__":
    sys.exit(main())
