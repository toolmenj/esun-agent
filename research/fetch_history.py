"""研究用歷史資料：150 檔的日價量、三大法人、月營收。只供 Part C 決定因子參數與回測。

    python research/fetch_history.py --start 2026-03-02 --end 2026-10-13

這不是正式資料層（那是 Part A 的 core/data/）。資料落在 data/research/（不進 git），
每天、每月一個檔，已抓過的跳過，中斷後重跑即可續抓。

來源（2026-10 實測可用）：
  TWSE 日行情   /rwd/zh/afterTrading/MI_INDEX        上市
  TWSE 三大法人 /rwd/zh/fund/T86                       上市
  TPEx 日行情   /www/zh-tw/afterTrading/otc            上櫃（舊的 stk_quote_result.php 會忽略日期，不可用）
  TPEx 三大法人 /www/zh-tw/insti/dailyTrade             上櫃
  MOPS 月營收   mopsov.twse.com.tw/nas/t21/{sii,otc}/  上市、上櫃各一頁

point-in-time：日資料在收盤後（約 15:00–16:30）公布；月營收依法於次月 10 日前公告，
回測一律視為「次月 11 日起才可用」，寧可晚用不可早用。
"""

import argparse
import io
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "research"
UA = {"User-Agent": "Mozilla/5.0"}
PAUSE = 2.5  # TWSE 對密集請求會暫時封鎖 IP


def num(s):
    s = str(s).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None  # '--'：當日無成交


def get_json(url):
    for attempt in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=30)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError):
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"抓取失敗：{url}")


def get_page(url):
    for attempt in range(3):
        try:
            return requests.get(url, headers=UA, timeout=60)
        except requests.RequestException:
            time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"抓取失敗：{url}")


def universe():
    data = yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))
    return {t["ticker"] for t in data["tickers"]}


def fetch_day(d: date, tickers):
    """回傳 None 表示休市。"""
    ymd, slash = d.strftime("%Y%m%d"), d.strftime("%Y/%m/%d")
    quotes, inst = {}, {}

    twse = get_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json")
    time.sleep(PAUSE)
    if twse.get("stat") != "OK":
        return None
    table = next(t for t in twse["tables"] if t.get("fields") and t["fields"][0] == "證券代號")
    f = table["fields"]
    for row in table["data"]:
        if row[0] in tickers:
            r = dict(zip(f, row))
            quotes[row[0]] = {"open": num(r["開盤價"]), "high": num(r["最高價"]), "low": num(r["最低價"]),
                              "close": num(r["收盤價"]), "volume": num(r["成交股數"]),
                              "turnover": num(r["成交金額"]), "market": "twse"}

    t86 = get_json(f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json")
    time.sleep(PAUSE)
    for row in t86.get("data", []):
        if row[0] in tickers:
            inst[row[0]] = num(row[-1])

    otc = get_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={slash}&type=EW&response=json")
    time.sleep(PAUSE)
    t = otc["tables"][0]
    f = [x.strip() for x in t["fields"]]
    for row in t["data"]:
        if row[0] in tickers:
            r = dict(zip(f, row))
            quotes[row[0]] = {"open": num(r["開盤"]), "high": num(r["最高"]), "low": num(r["最低"]),
                              "close": num(r["收盤"]), "volume": num(r["成交股數"]),
                              "turnover": num(r["成交金額(元)"]), "market": "tpex"}

    ins = get_json(f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash}&response=json")
    time.sleep(PAUSE)
    for row in ins["tables"][0]["data"]:
        if row[0] in tickers:
            inst[row[0]] = num(row[-1])

    return {"date": d.isoformat(), "quotes": quotes, "inst_net_shares": inst}


def fetch_revenue(year, month, tickers):
    roc = year - 1911
    out = {}
    # _0 國內公司、_1 外國公司（KY 股在這頁）
    for market, page in (("sii", 0), ("sii", 1), ("otc", 0), ("otc", 1)):
        r = get_page(f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc}_{month}_{page}.html")
        if r.status_code == 404:
            continue
        r.raise_for_status()
        for t in pd.read_html(io.StringIO(r.content.decode("big5", errors="ignore"))):
            if t.shape[1] < 10 or t.shape[0] < 1:
                continue
            t.columns = [c[-1] if isinstance(c, tuple) else c for c in t.columns]
            for _, row in t.iterrows():
                code = str(row.iloc[0]).strip()
                if code in tickers:
                    out[code] = {"revenue": num(row.iloc[2]), "mom_pct": num(row.iloc[5]), "yoy_pct": num(row.iloc[6])}
        time.sleep(PAUSE)
    nxt = date(year + (month == 12), month % 12 + 1, 11)
    return {"period": f"{year}-{month:02d}", "available_from": nxt.isoformat(), "rows": out}


def fetch_exrights(start: date, end: date, tickers) -> list[dict]:
    """除權除息計算結果表（上市 TWT49U、上櫃 exDailyQ）。還原比例 = 除權息參考價 / 除權息前收盤價。"""
    def roc(s):
        s = s.replace("年", "/").replace("月", "/").replace("日", "")
        y, m, d = (int(x) for x in s.split("/"))
        return date(y + 1911, m, d).isoformat()
    out = []
    twse = get_json(f"https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={start:%Y%m%d}&endDate={end:%Y%m%d}&response=json")
    for row in twse.get("data", []):
        if row[1] in tickers and num(row[3]) and num(row[4]):
            out.append({"date": roc(row[0]), "ticker": row[1], "prev_close": num(row[3]), "ref": num(row[4]), "kind": row[6]})
    time.sleep(PAUSE)
    tpex = get_json(f"https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ?startDate={start:%Y/%m/%d}&endDate={end:%Y/%m/%d}&response=json")
    for row in tpex["tables"][0]["data"]:
        if row[1] in tickers and num(row[3]) and num(row[4]):
            out.append({"date": roc(row[0]), "ticker": row[1], "prev_close": num(row[3]), "ref": num(row[4]), "kind": row[8].strip()})
    return sorted(out, key=lambda e: (e["date"], e["ticker"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-03-02")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--revenue-from", default="2025-01")
    ap.add_argument("--out", default=str(OUT), help="輸出資料夾（不同期間且中間有斷層時分開存）")
    args = ap.parse_args()
    out = Path(args.out)
    tickers = universe()

    rev_dir = out / "revenue"
    rev_dir.mkdir(parents=True, exist_ok=True)
    y, m = map(int, args.revenue_from.split("-"))
    end = date.fromisoformat(args.end)
    while date(y + (m == 12), m % 12 + 1, 11) <= end:   # 次月 11 日（法定公告期限次日）已過才抓
        path = rev_dir / f"{y}-{m:02d}.json"
        if not path.exists():
            try:
                rec = fetch_revenue(y, m, tickers)
            except (RuntimeError, ValueError, ImportError) as exc:
                print(f"月營收 {y}-{m:02d} 略過，下次重跑再補：{exc}", flush=True)
            else:
                path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
                print(f"月營收 {y}-{m:02d}：{len(rec['rows'])} 檔", flush=True)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    ex = fetch_exrights(date.fromisoformat(args.start), end, tickers)
    old = out / "exrights.json"
    merged = {(e["date"], e["ticker"]): e for e in (json.loads(old.read_text(encoding="utf-8")) if old.exists() else []) + ex}
    old.write_text(json.dumps(sorted(merged.values(), key=lambda e: (e["date"], e["ticker"])), ensure_ascii=False), encoding="utf-8")
    print(f"除權息紀錄 {len(ex)} 筆（累計 {len(merged)} 筆）", flush=True)

    day_dir = out / "daily"
    day_dir.mkdir(parents=True, exist_ok=True)
    d = date.fromisoformat(args.start)
    while d <= end:
        path = day_dir / f"{d:%Y%m%d}.json"
        if d.weekday() < 5 and not path.exists() and not (day_dir / f"{d:%Y%m%d}.closed").exists():
            try:
                rec = fetch_day(d, tickers)
            except (RuntimeError, StopIteration, KeyError, IndexError) as exc:
                print(f"{d} 略過，下次重跑再補：{exc!r}", flush=True)
                d += timedelta(days=1)
                continue
            if rec is None:
                (day_dir / f"{d:%Y%m%d}.closed").touch()
                print(f"{d} 休市", flush=True)
            else:
                path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
                print(f"{d} 行情 {len(rec['quotes'])} 檔、法人 {len(rec['inst_net_shares'])} 檔", flush=True)
        d += timedelta(days=1)


if __name__ == "__main__":
    sys.exit(main())
