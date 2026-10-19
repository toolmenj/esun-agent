"""Part A：盤後行情、除權息、月營收、point-in-time 快照與 hash（#15、#16）。

解析測試的 fixture 取自 2026-10 的真實回應（截短）；快照測試用手造的小型原始資料，
數字簡單到可以心算驗證。全部離線。
"""
import json
from datetime import date, datetime
from pathlib import Path

import pytest

from core.data import collect, market, mops, tpex, twse
from core.data.universe import listed, otc, universe
from core.store import snapshot

FIX = Path(__file__).parent / "fixtures" / "data"


def fx(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 解析（真實回應）


def test_universe_split():
    assert len(listed()) == 100 and len(otc()) == 50 and not listed() & otc()
    assert "2330" in listed() and "1815" in otc()


def test_parse_twse_quotes_and_institutional():
    q = twse.parse_quotes(fx("twse_mi_index.json"), universe())
    assert set(q) == {"2330", "2317"}                                     # ETF 00400A 不在 150 檔
    assert q["2330"] == {"open": 2430.0, "high": 2445.0, "low": 2420.0, "close": 2420.0,
                         "volume": 43046982.0, "turnover": 104583063462.0, "market": "twse"}
    assert twse.parse_quotes({"stat": "很抱歉，沒有符合條件的資料!"}, universe()) is None   # 休市
    inst = twse.parse_institutional(fx("twse_t86.json"), universe())
    assert set(inst) == {"2330", "2317"} and all(isinstance(v, float) for v in inst.values())
    with pytest.raises(RuntimeError):
        twse.parse_institutional({"stat": "OK", "data": []}, universe())   # 三大法人尚未公布


def test_parse_tpex_quotes_and_institutional():
    q = tpex.parse_quotes(fx("tpex_otc.json"), universe())
    assert set(q) == {"1785", "1815"} and q["1815"]["market"] == "tpex"
    inst = tpex.parse_institutional(fx("tpex_insti.json"), universe())
    assert set(inst) == {"1785", "1815"}
    with pytest.raises(RuntimeError):
        tpex._dated({"date": "20261015"}, date(2026, 10, 16), "日行情")       # 回應不是查詢日


def test_parse_exrights():
    tw = twse.parse_exrights(fx("twse_twt49u.json"), universe())
    assert tw[0] == {"date": "2026-07-01", "ticker": "1101", "prev_close": 24.05, "ref": 23.25, "kind": "息"}
    tp = tpex.parse_exrights(fx("tpex_exdailyq.json"), otc())
    assert [e["ticker"] for e in tp] == ["3211"] and tp[0]["date"] == "2026-07-02"


def test_parse_revenue_page_big5():
    rows = mops.parse_revenue_page((FIX / "mops_t21sc03_115_9_sii0.html").read_bytes(), universe())
    assert rows == {"1101": {"revenue": 14321556.0, "mom_pct": 5.96, "yoy_pct": 7.62}}
    assert mops.default_available_from(2026, 9) == "2026-10-11"
    assert mops.default_available_from(2026, 12) == "2027-01-11"


def test_fetch_day_rejects_incomplete(monkeypatch):
    full_l = {t: {"close": 1} for t in listed()}
    full_o = {t: {"close": 1} for t in otc()}
    monkeypatch.setattr(twse, "fetch_quotes", lambda d, tk: full_l)
    monkeypatch.setattr(twse, "fetch_institutional", lambda d, tk: full_l)
    monkeypatch.setattr(tpex, "fetch_quotes", lambda d, tk: full_o)
    monkeypatch.setattr(tpex, "fetch_institutional", lambda d, tk: dict(list(full_o.items())[:40]))   # 只有 40/50
    with pytest.raises(RuntimeError, match="上櫃三大法人"):
        market.fetch_day(date(2026, 10, 16))
    monkeypatch.setattr(tpex, "fetch_institutional", lambda d, tk: full_o)
    assert len(market.fetch_day(date(2026, 10, 16))["quotes"]) == 150
    monkeypatch.setattr(twse, "fetch_quotes", lambda d, tk: None)
    assert market.fetch_day(date(2026, 10, 17)) is None                  # 休市


# ---------------------------------------------------------------- 快照（手造資料）


def q(close, volume=1000.0):
    return {"open": close, "high": close, "low": close, "close": close, "volume": volume,
            "turnover": close * volume, "market": "twse"}


@pytest.fixture
def raw(tmp_path):
    """A 在 01-06 除息（100 → 參考價 95）；B 在 01-07 面額分割 1 拆 2（200 → 100），表上沒有。"""
    days = {"2026-01-05": {"A": q(100), "B": q(200)},
            "2026-01-06": {"A": q(95), "B": q(200)},
            "2026-01-07": {"A": q(96), "B": q(100, 2000.0)}}
    for d, quotes in days.items():
        snapshot.write_snapshot({"date": d, "quotes": quotes, "inst_net_shares": {"A": 1e6}}, tmp_path)
    snapshot.write_json(tmp_path / "exrights.json",
                        [{"date": "2026-01-06", "ticker": "A", "prev_close": 100.0, "ref": 95.0, "kind": "息"}])
    snapshot.write_json(tmp_path / "revenue" / "2025-12.json",
                        {"period": "2025-12", "available_from": "2026-01-11",
                         "rows": {"A": {"revenue": 1.0, "mom_pct": 0, "yoy_pct": 10.0},
                                  "B": {"revenue": 2.0, "mom_pct": 0, "yoy_pct": 20.0}},
                         "first_seen": {"A": "2026-01-06"}})                 # A 於 01-06 就公布（#16）
    return tmp_path


def test_adjustment_and_point_in_time(raw):
    snaps = snapshot.load_snapshots(raw)
    a = [s.quotes["A"].close for s in snaps]
    b = [s.quotes["B"].close for s in snaps]
    assert a == pytest.approx([95, 95, 96])                               # 除息不算跌
    assert b == pytest.approx([100, 100, 100])                            # 分割由單日變動偵測
    assert snaps[0].quotes["B"].volume == 2000                            # 股數同步還原

    pit = snapshot.load_snapshots(raw, until="2026-01-06")               # 01-07 的分割當時還不知道
    assert [s.date for s in pit] == ["2026-01-05", "2026-01-06"]
    assert [s.quotes["B"].close for s in pit] == pytest.approx([200, 200])


def test_revenue_first_seen(raw):
    snaps = {s.date: s for s in snapshot.load_snapshots(raw)}
    assert [r.ticker for r in snaps["2026-01-05"].revenue] == []
    assert [r.ticker for r in snaps["2026-01-06"].revenue] == ["A"]      # A 實際公布日就可用
    assert snaps["2026-01-06"].revenue[0].available_from == "2026-01-06"
    assert {r.ticker for r in snapshot.load_revenue(raw)} == {"A", "B"}   # B 沒有紀錄，維持 01-11


def test_snapshot_hash_is_stable_and_chained(raw):
    full = {s.date: s.snapshot_hash for s in snapshot.load_snapshots(raw)}
    assert all(h.startswith("sha256:") for h in full.values()) and len(set(full.values())) == 3
    assert snapshot.snapshot_hash("2026-01-06", raw) == full["2026-01-06"]     # 之後的資料不影響之前的 hash
    assert snapshot.load_snapshots(raw)[1].snapshot_hash == full["2026-01-06"]  # 重算結果相同

    rec = json.loads(snapshot.day_path("2026-01-06", raw).read_text(encoding="utf-8"))
    rec["quotes"]["A"]["close"] = 95.5                                     # 改一筆原始資料
    snapshot.write_snapshot(rec, raw)
    changed = {s.date: s.snapshot_hash for s in snapshot.load_snapshots(raw)}
    assert changed["2026-01-05"] == full["2026-01-05"]
    assert changed["2026-01-06"] != full["2026-01-06"] and changed["2026-01-07"] != full["2026-01-07"]


def test_matches_research_loader(raw):
    """與研究版讀取程式（research/load.py）逐欄位一致；研究版不認得 first_seen，比對前先拿掉。"""
    from research.load import load_snapshots as research_load

    path = raw / "revenue" / "2025-12.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec.pop("first_seen")
    snapshot.write_json(path, rec)
    ours, theirs = snapshot.load_snapshots(raw), research_load(raw)
    assert len(ours) == len(theirs)
    for a, b in zip(ours, theirs):
        assert a.quotes == b.quotes and a.institutional == b.institutional and a.revenue == b.revenue


def test_load_snapshot_missing_day(raw):
    with pytest.raises(KeyError):
        snapshot.load_snapshot("2026-01-08", raw)


# ---------------------------------------------------------------- 排程入口（不連網）


def test_collect_days_timing_and_closed(tmp_path, monkeypatch):
    calls = []

    def fake(d):
        calls.append(d)
        if d == date(2026, 10, 15):
            raise RuntimeError("三大法人尚未公布")
        if d in (date(2026, 10, 14), date(2026, 10, 16)):
            return None                                                    # 交易所沒有資料
        return {"date": d.isoformat(), "quotes": {}, "inst_net_shares": {}}

    monkeypatch.setattr(market, "fetch_day", fake)
    quiet = lambda *a: None
    # 10/16 下午 3 點：當天的資料還沒齊，只抓到 10/15
    errors = collect.collect_days(date(2026, 10, 12), date(2026, 10, 16), datetime(2026, 10, 16, 15, 0), tmp_path, quiet)
    assert calls == [date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14), date(2026, 10, 15)]
    assert len(errors) == 1 and "2026-10-15" in errors[0]
    assert snapshot.is_done("2026-10-14", tmp_path)                       # 過去的日子沒資料 → 休市

    calls.clear()                                                          # 晚上 8 點重跑：只補缺的
    collect.collect_days(date(2026, 10, 12), date(2026, 10, 18), datetime(2026, 10, 16, 20, 0), tmp_path, quiet)
    assert calls == [date(2026, 10, 15), date(2026, 10, 16)]              # 週末不抓
    assert not snapshot.is_done("2026-10-16", tmp_path)                   # 當天沒資料不標休市，明天再確認


def test_collect_revenue_first_seen_then_final(tmp_path, monkeypatch):
    pages = iter([{"A": 1}, {"A": 1, "B": 2}, {"A": 1, "B": 2, "C": 3}])
    stamps = iter(["2026-11-03T19:30:00+08:00", "2026-11-05T19:30:00+08:00", "2026-11-12T19:30:00+08:00"])
    monkeypatch.setattr(collect, "REVENUE_MONTHS_BACK", 0)
    monkeypatch.setattr(collect, "now_ts", lambda: next(stamps))
    monkeypatch.setattr(mops, "fetch_monthly_revenue", lambda y, m, tk: {
        "period": f"{y}-{m:02d}", "available_from": mops.default_available_from(y, m),
        "rows": {t: {"revenue": v, "mom_pct": 0, "yoy_pct": 1.0} for t, v in next(pages).items()}})
    path = tmp_path / "revenue" / "2026-10.json"
    quiet = lambda *a: None

    collect.collect_revenue(date(2026, 10, 1), date(2026, 11, 3), tmp_path, quiet)    # 10 月營收的公布期間
    collect.collect_revenue(date(2026, 10, 1), date(2026, 11, 5), tmp_path, quiet)
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["first_seen"] == {"A": "2026-11-03", "B": "2026-11-05"}

    collect.collect_revenue(date(2026, 10, 1), date(2026, 11, 12), tmp_path, quiet)   # 期限後定稿
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert set(rec["rows"]) == {"A", "B", "C"} and "C" not in rec["first_seen"]       # C 照法定期限
    assert collect._final(rec)
    collect.collect_revenue(date(2026, 10, 1), date(2026, 11, 13), tmp_path, quiet)   # 定稿後不再重抓


def test_revenue_empty_page_is_recorded_not_fatal(monkeypatch):
    """實測 2026-04 上櫃外國公司頁回應成功但內容空白：記下來、不擋整個月份；非表格頁則要失敗。"""
    page = (FIX / "mops_t21sc03_115_9_sii0.html").read_bytes()
    bodies = {"sii_0": page, "sii_1": None, "otc_0": None, "otc_1": b""}
    monkeypatch.setattr(mops, "get_bytes", lambda url: bodies["_".join(url.split("/")[-2:-1] + [url[-6]])])
    rec = mops.fetch_monthly_revenue(2026, 4, universe())
    assert set(rec["rows"]) == {"1101"} and rec["empty_pages"] == ["otc_1"]
    bodies["otc_1"] = b"<html>blocked</html>"
    with pytest.raises(RuntimeError):
        mops.fetch_monthly_revenue(2026, 4, universe())
