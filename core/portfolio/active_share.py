"""Active Share 檢查（辦法五(十三)）：連續 2 個交易日低於 20% → 主辦方有權直接取消資格，沒有警告緩衝。

    Active Share = ½ × Σ |W_i(我方前 10 大) − W_i(某檔主動型 ETF 前 10 大)|，對 30 檔 ETF 各算一次

官方沒有說明權重是否在前 10 大內重新標準化，所以兩種都算、取較低（較危險）者：
    raw   以淨值權重直接相減
    norm  雙方前 10 大各自標準化成 100% 再相減
ETF 持有的美股、期貨等我方買不到的部位照樣計入（我方權重 0）。

資料源：MoneyDJ ETF 持股頁（每日更新，2026-10-14 實測 30 檔全數可取得），每日快取到 data/active_etf/<日期>.json，
保留來源網址與抓取時間。下單前以 enforce() 自動修正，門檻預設 25%（法規 20% 再留 5% 緩衝）。
"""

import io
import json
import re
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parents[2]
BENCH_LIST = ROOT / "rules" / "active_etf_benchmark.yaml"
CACHE = ROOT / "data" / "active_etf"
URL = "https://www.moneydj.com/etf/x/basic/basic0007.xdjhtm?etfid={}.tw"
LEGAL_MIN = 0.20
SAFE_MIN = 0.25


def _code(name: str) -> str:
    """'台積電(2330.TW)' → '2330'；'Tesla(TSLA.US)' → 'TSLA.US'（我方買不到，仍計入）。"""
    m = re.search(r"\(([^)]+)\)\s*$", str(name))
    code = m.group(1) if m else str(name)
    return code[:-3] if code.endswith(".TW") or code.endswith(".TWO") else code


def fetch_one(etf: str) -> dict:
    html = requests.get(URL.format(etf.lower()), headers={"User-Agent": "Mozilla/5.0"}, timeout=30).content.decode("utf-8", "ignore")
    table = next(t for t in pd.read_html(io.StringIO(html)) if "個股名稱" in t.columns)
    dates = re.findall(r"資料日期[^0-9]*([0-9]{4}/[0-9]{2}/[0-9]{2})", html)
    return {"as_of": dates[-1].replace("/", "-") if dates else None, "url": URL.format(etf.lower()),
            "top10": {_code(r["個股名稱"]): float(r["投資比例(%)"]) / 100 for _, r in table.head(10).iterrows()}}


def fetch_benchmarks(day: str | None = None, pause: float = 1.0, refresh: bool = False) -> dict:
    """{ETF 代號: {as_of, url, top10: {代號: 淨值權重}}}。同一天只抓一次（快取）。"""
    day = day or datetime.now().strftime("%Y-%m-%d")
    path = CACHE / f"{day}.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))["etfs"]
    etfs = [e["ticker"] for e in yaml.safe_load(BENCH_LIST.read_text(encoding="utf-8"))["etfs"]]
    out, failed = {}, []
    for e in etfs:
        try:
            out[e] = fetch_one(e)
        except Exception as exc:                       # 單檔失敗不中斷，記錄並告警
            failed.append(f"{e}: {exc!r}")
        time.sleep(pause)
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                "source": "MoneyDJ", "failed": failed, "etfs": out}, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    return out


def top10(weights: dict[str, float]) -> dict[str, float]:
    return dict(sorted(((t, w) for t, w in weights.items() if w > 0), key=lambda x: (-x[1], x[0]))[:10])


def active_share(ours: dict[str, float], bench: dict[str, float], normalize: bool) -> float:
    a, b = top10(ours), dict(bench)
    if normalize:
        sa, sb = sum(a.values()) or 1, sum(b.values()) or 1
        a, b = {k: v / sa for k, v in a.items()}, {k: v / sb for k, v in b.items()}
    return 0.5 * sum(abs(a.get(k, 0) - b.get(k, 0)) for k in set(a) | set(b))


def check(weights: dict[str, float], benchmarks: dict) -> dict:
    """回傳每檔 ETF 的 Active Share（取 raw、norm 較低者）與最低值。weights 為我方淨值權重。"""
    per = {}
    for etf, b in benchmarks.items():
        raw, norm = active_share(weights, b["top10"], False), active_share(weights, b["top10"], True)
        per[etf] = round(min(raw, norm), 4)
    worst = min(per, key=per.get) if per else None
    return {"min": per.get(worst, 1.0), "worst_etf": worst, "per_etf": per, "our_top10": list(top10(weights))}


def overlap_score(ticker: str, benchmarks: dict) -> float:
    """這檔股票在所有主動 ETF 前 10 大中的權重加總：越高代表越容易拉低 Active Share。"""
    return sum(b["top10"].get(ticker, 0) for b in benchmarks.values())


def enforce(weights: dict[str, float], ranked: list[str], benchmarks: dict, threshold: float = SAFE_MIN,
            max_swaps: int = 10) -> tuple[dict[str, float], list[tuple[str, str]], dict]:
    """若最低 Active Share < threshold，把我方前 10 大中重疊最嚴重的一檔，換成排名最前、且不在任何
    主動 ETF 前 10 大的候選股（沿用原權重）。回傳 (新權重, 換股清單 [(換出, 換入)], 最終檢查結果)。"""
    w = dict(weights)
    swaps = []
    result = check(w, benchmarks)
    while result["min"] < threshold and len(swaps) < max_swaps:
        held_top = list(top10(w))
        out = max(held_top, key=lambda t: (overlap_score(t, benchmarks), -ranked.index(t) if t in ranked else 0))
        if overlap_score(out, benchmarks) == 0:
            break                                           # 已無重疊可換（理論上不會發生）
        cand = next((t for t in ranked if t not in w and overlap_score(t, benchmarks) == 0), None)
        if cand is None:
            break
        w[cand] = w.pop(out)
        swaps.append((out, cand))
        result = check(w, benchmarks)
    return w, swaps, result
