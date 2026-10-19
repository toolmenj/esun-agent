"""Part A：重大訊息與處置股的解析、落盤、讀取。全部離線，fixture 取自 2026-10 的真實回應（截短）。"""
import json
from datetime import date
from pathlib import Path

import pytest

from core.contracts import NewsItem
from core.data import collect, disposition, mops, tpex, twse
from core.store import news as store

FIX = Path(__file__).parent / "fixtures" / "data"


def fixture_json(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.fixture
def t05st02():
    return mops.parse_t05st02((FIX / "t05st02_20261014.html").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 解析


def test_parse_t05st02(t05st02):
    assert [(it["ticker"], it["market"]) for it in t05st02] == [("4164", "sii"), ("3037", "sii"), ("3264", "otc")]
    it = t05st02[1]
    assert it["date"] == "2026-10-13" and it["time"] == "20:13:46"      # 10/14 的頁面含前一日 17:30 以後
    assert it["subject"] == "本公司針對115/10/13工安意外之說明"
    assert it["seq_no"] == "1" and it["clause"] == "26" and it["fact_date"] == "2026-10-13"
    assert "\n" in it["body"] and it["body"].startswith("1.事實發生日")
    assert "\n" not in t05st02[0]["subject"]                            # 硬換行的主旨接回一行


def test_parse_t05st02_rejects_unexpected_page():
    with pytest.raises(RuntimeError):
        mops.parse_t05st02("<html><body>查詢過於頻繁，請稍後再試</body></html>")


def test_parse_openapi():
    sii = mops.parse_openapi(fixture_json("openapi_t187ap04_L.json"), "sii")[0]
    otc = mops.parse_openapi(fixture_json("openapi_mopsfin_t187ap04_O.json"), "otc")[0]
    assert sii["ticker"] == "3406" and sii["time"] == "06:44:28" and sii["date"] == "2026-10-15"
    assert sii["subject"].startswith("公告本公司董事會決議私募")             # 欄位名「主旨 」帶空白也讀得到
    assert sii["clause"] == "11" and sii["fact_date"] == "2026-10-14"
    assert otc["ticker"] == "4747" and otc["time"] == "07:00:03" and "\r" not in otc["body"]


def test_to_news_item(t05st02):
    n = mops.to_news_item(t05st02[1], "2026-10-14T19:50:00+08:00")
    assert isinstance(n, NewsItem) and n.authority == "mops" and n.tickers == ["3037"]
    assert n.published_at == "2026-10-13T20:13:46+08:00"
    assert "co_id=3037" in n.url and "spoke_date=20261013" in n.url and "spoke_time=201346" in n.url
    assert n.body.startswith("符合條款：第26款；事實發生日：2026-10-13\n")
    urls = {mops.to_news_item(it, "x").url for it in t05st02}
    assert len(urls) == len(t05st02)                                     # build.py 以 url 去重，必須一則一個


def test_parse_disposition():
    tw = twse.parse_disposition(fixture_json("twse_punish.json"))
    assert [(i["ticker"], i["date"]) for i in tw] == [("053040", "2026-10-14"), ("071804", "2026-10-12")]
    assert tw[0]["period"] == "115/10/15～115/10/21" and tw[0]["measure"] == "第一次處置"
    tp = tpex.parse_disposition(fixture_json("tpex_disposal.json"))
    assert [i["ticker"] for i in tp] == ["8358", "5475"]                 # 「本日無處置資料」列略過
    assert tp[0]["name"] == "金居" and "<br>" not in tp[0]["content"]
    assert twse.parse_disposition({"stat": "很抱歉，沒有符合條件的資料!"}) == []


def test_disposition_news_item():
    it = tpex.parse_disposition(fixture_json("tpex_disposal.json"))[0]
    n = disposition.to_news_item(it, "2026-10-08T07:00:00+08:00")
    assert n.authority == "tpex" and n.tickers == ["8358"]
    assert n.published_at == "2026-10-07T18:00:00+08:00"                 # 只有日期，記為收盤後
    assert n.url.endswith("#8358") and "處置期間" in n.body


# ---------------------------------------------------------------- 落盤與讀取


def rec(items, query_date, fetched_at, source="t05st02"):
    return {"source": source, "query_date": query_date, "fetched_at": fetched_at, "items": items}


def test_load_news_window_dedupe_and_filter(tmp_path, t05st02):
    # 10/14 的頁面含 10/13 晚上的欣興（3037）、10/14 的欣銓（3264）；4164 不在 150 檔
    store.save("mops", "2026-10-14", rec(t05st02, "2026-10-14", "2026-10-15T07:00:00+08:00"), tmp_path)
    # 同一則欣興也出現在 OpenAPI 備援 → 去重，只留 t05st02 版本
    dup = {**t05st02[1], "seq_no": None, "subject": t05st02[1]["subject"] + " "}
    store.save("mops_openapi", "2026-10-13", rec([dup], "2026-10-13", "2026-10-14T07:00:00+08:00", "openapi"), tmp_path)

    got = store.load_news("2026-10-13", "2026-10-13", root=tmp_path)
    assert [n.tickers for n in got] == [["3037"]]                        # 10/13 晚上的訊息在 10/14 的檔裡
    assert "seq_no=1" in got[0].url

    got = store.load_news("2026-10-13", "2026-10-14", root=tmp_path)
    assert [n.tickers[0] for n in got] == ["3037", "3264"]
    assert store.load_news("2026-10-13", "2026-10-14", tickers=["4164"], root=tmp_path)[0].tickers == ["4164"]
    assert store.load_news("2026-10-15", "2026-10-15", root=tmp_path) == []


def test_load_news_disposition_by_announce_date(tmp_path):
    items = tpex.parse_disposition(fixture_json("tpex_disposal.json"))        # 8358 公布 10/07、5475 公布 10/08
    items = [{**i, "ticker": "8358"} if i["ticker"] == "5475" else i for i in items]  # 兩筆都改成 150 檔內
    items[1]["date"] = "2026-10-12"
    # 查詢 10/06～10/12 的結果存在 10/12 的檔
    store.save("disposition", "2026-10-12", rec(items, "2026-10-12", "2026-10-12T19:00:00+08:00", "twse+tpex"), tmp_path)
    got = store.load_news("2026-10-07", "2026-10-07", root=tmp_path)     # 檔名晚於 until 仍讀得到
    assert [n.published_at[:10] for n in got] == ["2026-10-07"]
    assert store.load_news("2026-10-08", "2026-10-11", root=tmp_path) == []


def test_save_is_atomic_and_overwrites(tmp_path):
    p = store.save("mops", "2026-10-14", rec([], "2026-10-14", "a"), tmp_path)
    store.save("mops", "2026-10-14", rec([], "2026-10-14", "b"), tmp_path)
    assert json.loads(p.read_text(encoding="utf-8"))["fetched_at"] == "b"
    assert not list(p.parent.glob("*.tmp"))


# ---------------------------------------------------------------- 排程入口（不連網）


def test_collect_fallback_and_skip_complete(tmp_path, monkeypatch, t05st02):
    calls = []

    def fake_fetch(d):
        calls.append(d)
        if d == date(2026, 10, 14):
            raise RuntimeError("被擋")
        return rec(t05st02 if d == date(2026, 10, 15) else [], d.isoformat(), "2026-10-16T07:00:00+08:00")

    monkeypatch.setattr(mops, "fetch_material_news", fake_fetch)
    monkeypatch.setattr(mops, "fetch_material_news_openapi",
                        lambda: rec(mops.parse_openapi(fixture_json("openapi_t187ap04_L.json"), "sii"),
                                    None, "2026-10-15T20:00:00+08:00", "openapi"))
    monkeypatch.setattr(disposition, "fetch_disposition", lambda lo, hi: [])

    errors = collect.run_news(date(2026, 10, 15), date(2026, 10, 15), root=tmp_path, log=lambda *a: None)
    assert calls == [date(2026, 10, 14), date(2026, 10, 15)]             # 連同前一天的頁面
    assert len(errors) == 1 and "2026-10-14" in errors[0]
    assert store.read("mops_openapi", date(2026, 10, 15), tmp_path)["items"][0]["ticker"] == "3406"
    assert store.read("disposition", date(2026, 10, 15), tmp_path)["query_start"] == "2026-10-09"   # 近 7 天

    calls.clear()
    collect.run_news(date(2026, 10, 15), date(2026, 10, 15), root=tmp_path, log=lambda *a: None)
    assert calls == [date(2026, 10, 14)]                                 # 10/15 已在當日結束後抓過，略過
