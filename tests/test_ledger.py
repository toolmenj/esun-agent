"""持股以主辦方結算為準（#19、#40、#45）：現金推算、對帳、資料包接續帳本、沒有資料包時零交易。不需網路。"""
import json
from pathlib import Path

import pytest

from core.contracts import MarketSnapshot, Quote
from core.ledger import book
from core.ledger import datapack
from core.ledger.datapack import DataPackError
from core.ledger.reconcile import reconcile
from core.ledger.settlement import LiveLedger, SimLedger, days_since_rebalance

ROOT = Path(__file__).resolve().parents[1]


def snap(date, px):
    """px: {代號: (收盤, 成交均價)}"""
    q = {t: Quote(t, date, c, c, c, c, 1000, c * 1000, v) for t, (c, v) in px.items()}
    return MarketSnapshot(date=date, quotes=q, taiex={}, institutional={}, us_close={}, adr={}, futures_night={})


# ---------------------------------------------------------------- 帳本計算

def test_derive_cash_fee_and_tax():
    cash = book.derive_cash(1_000_000, {"A": 2000}, {"A": 1000, "B": 1000}, {"A": 100.0, "B": 50.0})
    # 賣 A 1000 股 @100：+100000×(1-0.001425-0.003)；買 B 1000 股 @50：-50000×1.001425
    assert cash == pytest.approx(1_000_000 + 100000 * (1 - book.FEE - book.TAX) - 50000 * (1 + book.FEE))


def test_possible_positions_list_everything_maybe_held():
    h, cash = book.possible({"A": 3000, "B": 1000}, 100.0,
                            [{"ticker": "A", "side": "SELL", "shares": 2000},
                             {"ticker": "B", "side": "SELL", "shares": 1000},
                             {"ticker": "C", "side": "BUY", "shares": 1000}], {"C": 0.05})
    assert h == {"A": 3000, "B": 1000, "C": 1000}                  # 賣單可能沒成交、買單可能成交：都要寫續抱
    assert cash == pytest.approx(100.0 - 50 * (1 + book.FEE))


def test_reconcile_threshold():
    assert reconcile({"cash": 1e6, "nav": 1e9}, {"cash": 1e6 + 5e5, "nav": 1e9})["status"] == "ok"      # 0.05%
    r = reconcile({"cash": 1e6, "nav": 1e9}, {"cash": 3e6, "nav": 1e9})                              # 0.2%
    assert r["status"] == "alert" and r["alerts"]
    assert reconcile({"cash": 1e6, "nav": 1e9}, {"cash": None, "nav": None})["status"] == "unverified"


# ---------------------------------------------------------------- LiveLedger

def write_day(runs, date, ledger, plan_orders=(), rebalance_day=False):
    d = runs / date
    d.mkdir(parents=True)
    (d / "ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
    (d / f"D-Plan_TEAM_11105_{date}.json").write_text(json.dumps({"orders": list(plan_orders)}), encoding="utf-8")
    (d / "portfolio.json").write_text(json.dumps({"rebalance_day": rebalance_day}), encoding="utf-8")


def pack(holdings, cash, nav, as_of, alerts=()):
    return lambda trade_date, as_of_: {"holdings": holdings, "cash": cash, "nav": nav, "as_of": as_of, "path": "p",
                                       "raw": {"doc_type": "DataPack", "trade_date": trade_date}, "generated_at": "t",
                                       "alerts": list(alerts)}


def test_live_first_day_datapack(tmp_path):
    led = LiveLedger(tmp_path, fetch=pack({}, 1e9, 1e9, None), initial_cash=1e9)
    out = tmp_path / "2026-10-26"
    out.mkdir()
    s = led.load("2026-10-26", snap("2026-10-23", {"A": (100, 100)}), out)
    assert s.holdings == {} and s.cash == 1e9 and s.record["source"] == "datapack" and s.days_since_rebalance is None
    assert (out / "datapack.json").exists()


def test_live_derives_cash_from_fills_and_reconciles(tmp_path):
    write_day(tmp_path, "2026-10-26", {"as_of": "2026-10-23", "holdings": {}, "cash": 1e9},
              [{"ticker": "A", "side": "BUY", "shares": 10000}], rebalance_day=True)
    cash = 1e9 - 1_000_000 * (1 + book.FEE)
    out = tmp_path / "2026-10-27"
    out.mkdir()
    s = LiveLedger(tmp_path, fetch=pack({"A": 10000}, cash, cash + 10000 * 102, "2026-10-26", ["主辦方異常提示"])).load(
        "2026-10-27", snap("2026-10-26", {"A": (102, 100)}), out)
    assert s.cash == pytest.approx(cash) and s.holdings == {"A": 10000}
    assert s.record["cash_source"] == "datapack" and s.record["fills"] == {"A": 10000}
    assert s.record["reconcile"]["status"] == "ok" and s.days_since_rebalance == 0
    assert s.alerts == ["主辦方異常提示"]


def test_live_without_datapack_is_zero_trade(tmp_path):
    write_day(tmp_path, "2026-10-27", {"as_of": "2026-10-26", "holdings": {"A": 10000, "B": 5000}, "cash": 1e6},
              [{"ticker": "A", "side": "SELL", "shares": 4000}, {"ticker": "C", "side": "BUY", "shares": 1000}])

    def broken(trade_date, as_of):
        raise DataPackError("沒有資料包")
    out = tmp_path / "2026-10-28"
    out.mkdir()
    s = LiveLedger(tmp_path, fetch=broken).load("2026-10-28", snap("2026-10-27", {"A": (10, 10), "B": (10, 10), "C": (20, 20)}), out)
    assert s.zero_trade and s.holdings == {"A": 10000, "B": 5000, "C": 1000}
    assert s.cash == pytest.approx(1e6 - 20000 * (1 + book.FEE))
    assert s.record["source"] == "fallback" and any("零交易" in a for a in s.alerts)


def test_live_without_datapack_before_any_run_is_all_cash(tmp_path):
    def broken(trade_date, as_of):
        raise DataPackError("沒有資料包")
    out = tmp_path / "2026-10-26"
    out.mkdir()
    s = LiveLedger(tmp_path, fetch=broken, initial_cash=1e9).load("2026-10-26", snap("2026-10-23", {}), out)
    assert s.holdings == {} and s.cash == 1e9 and s.record["source"] == "initial"
    assert s.alerts == []                                                   # 首日照常交易，不能告警「當天零交易」


def test_days_since_rebalance_counts_runs(tmp_path):
    for d, rb in [("2026-10-26", True), ("2026-10-27", False), ("2026-10-28", False)]:
        write_day(tmp_path, d, {}, rebalance_day=rb)
    assert days_since_rebalance(tmp_path, "2026-10-29") == 2
    assert days_since_rebalance(tmp_path, "2026-10-27") == 0


# ---------------------------------------------------------------- SimLedger

def test_sim_ledger_settles_at_vwap(tmp_path):
    led = SimLedger(tmp_path / "sim.json", initial_cash=1e6)
    s = led.load("2026-10-27", snap("2026-10-26", {"A": (10, 10)}), tmp_path)
    assert s.holdings == {} and s.cash == 1e6
    after = led.settle({"orders": [{"ticker": "A", "side": "BUY", "shares": 1000}]}, snap("2026-10-27", {"A": (12, 11)}), True, None)
    assert after["holdings"] == {"A": 1000} and after["cash"] == pytest.approx(1e6 - 11000 * (1 + book.FEE))
    assert led.load("2026-10-28", snap("2026-10-27", {"A": (12, 11)}), tmp_path).days_since_rebalance == 0


# ---------------------------------------------------------------- 資料包（docs/official/DataPack_spec.md）

def spec_pack(**over):
    """規格書 §3.1 的形狀：已結算、有部位。"""
    p = {"schema_version": "3.0", "doc_type": "DataPack", "team_id": "TEAM_042", "trade_date": "2026-10-28",
         "as_of_date": "2026-10-27", "generated_at": "2026-10-27T18:58:18+08:00", "missing": [],
         "prev_day_orders": {"outcome": "executed", "void_reasons": [], "excluded_codes": []},
         "account": {"cash": 135237741.0, "cash_ratio_tradable": 0.135265, "nav_tradable": 999795141.0,
                     "aum": 999795141.0, "receivable_cash": 0.0, "holdings_count": 2},
         "holdings": [{"code": "2330", "shares": 73000, "receivable_shares": 0, "close_price": 2585.0, "tradable_weight": 0.188744},
                      {"code": "6669", "shares": 0, "receivable_shares": 9913, "close_price": 2610.0, "tradable_weight": None},
                      {"code": "2317", "shares": 267000, "receivable_shares": 0, "close_price": 256.0, "tradable_weight": 0.068366}],
         "compliance": {"violations": 0, "notices": 0, "incidents": []}}
    return {**p, **over}


def test_datapack_parse_settled():
    r = datapack.parse(spec_pack(), "2026-10-28", "2026-10-27", team_id="TEAM_042")
    assert r == {"holdings": {"2330": 73000, "2317": 267000}, "cash": 135237741.0, "nav": 999795141.0, "as_of": "2026-10-27"}


def test_datapack_parse_first_day_is_all_cash():
    p = spec_pack(trade_date="2026-10-27", as_of_date=None, holdings=[],
                  account={"cash": 1e9, "cash_ratio_tradable": 1.0, "nav_tradable": 1e9, "aum": 1e9,
                           "receivable_cash": 0.0, "holdings_count": 0})
    assert datapack.parse(p, "2026-10-27", "2026-10-23", team_id="TEAM_042")["holdings"] == {}


@pytest.mark.parametrize("over, msg", [
    ({"missing": ["prev_settlement"], "account": None, "holdings": None, "as_of_date": None}, "還沒有結算"),
    ({"trade_date": "2026-10-29"}, "對應交易日"),
    ({"team_id": "TEAM_043"}, "隊伍"),
    ({"as_of_date": "2026-10-24"}, "結算日"),
])
def test_datapack_parse_rejects(over, msg):
    with pytest.raises(DataPackError, match=msg):
        datapack.parse(spec_pack(**over), "2026-10-28", "2026-10-27", team_id="TEAM_042")


def test_datapack_official_test_download_is_not_settled():
    raw = json.loads((ROOT / "docs" / "official" / "DataPack_TEAM_11105_2026-10-22_test.json").read_text(encoding="utf-8"))
    with pytest.raises(DataPackError, match="還沒有結算"):
        datapack.parse(raw, "2026-10-22", "2026-10-21")


def test_datapack_feedback_reports_previous_day():
    p = spec_pack(prev_day_orders={"outcome": "voided", "void_reasons": ["oversell"], "excluded_codes": ["3661"]},
                  compliance={"violations": 1, "notices": 1, "incidents": [
                      {"date": "2026-10-27", "check_code": "oversell", "status": "fail", "message": "賣出 5,000 股超過庫存 3,000 股"},
                      {"date": "2026-10-20", "check_code": "cash_ratio", "status": "warn", "message": "舊紀錄"}]})
    alerts = datapack.feedback(p)
    assert len(alerts) == 3 and "整批作廢（oversell）" in alerts[0] and "3661" in alerts[1]
    assert "違規" in alerts[2] and "舊紀錄" not in " ".join(alerts)


def test_datapack_load_picks_latest_for_trade_date(tmp_path):
    early = spec_pack(missing=["prev_settlement"], account=None, holdings=None, as_of_date=None,
                      generated_at="2026-10-27T18:30:00+08:00")
    (tmp_path / "1_DataPack_86_2026-10-28.json").write_text(json.dumps(early), encoding="utf-8")
    (tmp_path / "2_DataPack_86_2026-10-28.json").write_text(json.dumps(spec_pack()), encoding="utf-8")
    (tmp_path / "3_DataPack_86_2026-10-27.json").write_text(json.dumps(spec_pack(trade_date="2026-10-27")), encoding="utf-8")
    (tmp_path / "note.json").write_text("not json", encoding="utf-8")
    r = datapack.load("2026-10-28", "2026-10-27", inbox=tmp_path, team_id="TEAM_042")
    assert r["path"].endswith("2_DataPack_86_2026-10-28.json") and r["holdings"]["2330"] == 73000
    with pytest.raises(DataPackError, match="沒有 2026-10-29 的資料包"):
        datapack.load("2026-10-29", "2026-10-28", inbox=tmp_path, team_id="TEAM_042")


class Resp:
    def __init__(self, body=None, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}
        self.content = json.dumps(body).encode()

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self.body


class FakeBackend:
    """照網頁的登入流程回應：後台登入入口 → 主平台 token → SSO 授權 → 回呼 → 資料包。"""

    def __init__(self, token_status=200):
        self.token_status, self.calls = token_status, []

    def get(self, url, **kw):
        self.calls.append(("GET", url))
        if url.endswith("/api/auth/login?next=/overview"):
            return Resp(headers={"location": "https://esun-ai-challenge.tw/api/sso/authorize/?event=fundaiagent&redirect_uri=cb&state=st"})
        if url.endswith("/api/data-pack/"):
            return Resp(spec_pack(), headers={"content-disposition": 'attachment; filename="DataPack_86_2026-10-28.json"'})
        return Resp()

    def post(self, url, json=None, headers=None, **kw):
        self.calls.append(("POST", url, json))
        if url.endswith("/api/token/"):
            return Resp({"access": "jwt"}, self.token_status)
        return Resp({"redirect_url": "https://fundaiagent.esun-ai-challenge.tw/api/auth/callback?code=c&state=st"})


def test_datapack_download_follows_sso_and_saves_original(tmp_path, monkeypatch):
    monkeypatch.setenv("ESUN_EMAIL", "a@b.c")
    monkeypatch.setenv("ESUN_PASSWORD", "pw")
    fake = FakeBackend()
    p = datapack.download(tmp_path, session=fake)
    assert p.name.endswith("_DataPack_86_2026-10-28.json") and json.loads(p.read_text())["trade_date"] == "2026-10-28"
    sso = next(c for c in fake.calls if c[1].endswith("/api/sso/authorize/"))
    assert sso[2] == {"event": "fundaiagent", "redirect_uri": "cb", "state": "st"}
    assert not any("submissions" in c[1] for c in fake.calls)                 # 只讀：不碰檢核、繳交


def test_datapack_download_errors_hide_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ESUN_EMAIL", "a@b.c")
    monkeypatch.setenv("ESUN_PASSWORD", "s3cret")
    with pytest.raises(DataPackError) as exc:
        datapack.download(tmp_path, session=FakeBackend(token_status=401))
    assert "s3cret" not in str(exc.value) and list(tmp_path.iterdir()) == []
    monkeypatch.delenv("ESUN_PASSWORD")
    monkeypatch.setattr(datapack, "load_secrets", lambda: None)
    with pytest.raises(DataPackError, match="未設定"):
        datapack.download(tmp_path, session=FakeBackend())
