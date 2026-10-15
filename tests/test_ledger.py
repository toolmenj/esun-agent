"""持股以主辦方結算為準（#19）：API 回應解析、現金推算、對帳、API 失敗時的保守持股。不需網路。"""
import json

import pytest

from core.contracts import MarketSnapshot, Quote
from core.ledger import book
from core.ledger.api import HoldingsAPIError, fetch_holdings, parse_holdings
from core.ledger.reconcile import reconcile
from core.ledger.settlement import LiveLedger, SimLedger, days_since_rebalance


def snap(date, px):
    """px: {代號: (收盤, 成交均價)}"""
    q = {t: Quote(t, date, c, c, c, c, 1000, c * 1000, v) for t, (c, v) in px.items()}
    return MarketSnapshot(date=date, quotes=q, taiex={}, institutional={}, us_close={}, adr={}, futures_night={})


# ---------------------------------------------------------------- API 回應解析

@pytest.mark.parametrize("payload", [
    [{"ticker": "2330", "shares": 17000}, {"ticker": "2317", "shares": "40,000"}],
    {"holdings": [{"stock_id": "2330", "quantity": 17000}, {"stock_id": "2317", "quantity": 40000}], "cash": 5e6},
    {"data": {"positions": [{"symbol": "2330.TW", "qty": 17000}, {"symbol": "2317", "qty": 40000}], "cash": 5e6}},
    {"2330": 17000, "2317": 40000},
])
def test_parse_holdings_shapes(payload):
    r = parse_holdings(payload)
    assert r["holdings"] == {"2330": 17000, "2317": 40000}


def test_parse_holdings_reads_cash_and_nav():
    r = parse_holdings({"holdings": [], "cash": "1000000", "nav": 1e9})
    assert r == {"holdings": {}, "cash": 1e6, "nav": 1e9}


@pytest.mark.parametrize("payload", [{"foo": 1}, [{"ticker": "2330"}], [{"ticker": "2330", "shares": 1500}], "x"])
def test_parse_holdings_rejects_unknown(payload):
    with pytest.raises(HoldingsAPIError):
        parse_holdings(payload)


class FakeResp:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def json(self):
        return self.body


class FakeSession:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def get(self, url, headers, timeout):
        self.calls.append((url, headers))
        return self.resp


SETTINGS = {"url": "https://example.test/api/portfolio/holdings/", "auth_scheme": "Bearer", "timeout": 5}


def test_fetch_sends_token_and_parses():
    s = FakeSession(FakeResp([{"ticker": "2330", "shares": 1000}]))
    r = fetch_holdings(session=s, token="tok", settings=SETTINGS)
    assert r["holdings"] == {"2330": 1000} and s.calls[0][1]["Authorization"] == "Bearer tok"


def test_fetch_http_error_and_missing_token():
    with pytest.raises(HoldingsAPIError):
        fetch_holdings(session=FakeSession(FakeResp({}, 503)), token="tok", settings=SETTINGS)
    with pytest.raises(HoldingsAPIError):
        fetch_holdings(session=FakeSession(FakeResp([])), token="", settings=SETTINGS)


# ---------------------------------------------------------------- 帳本計算

def test_derive_cash_fee_and_tax():
    cash = book.derive_cash(1_000_000, {"A": 2000}, {"A": 1000, "B": 1000}, {"A": 100.0, "B": 50.0})
    # 賣 A 1000 股 @100：+100000×(1-0.001425-0.003)；買 B 1000 股 @50：-50000×1.001425
    assert cash == pytest.approx(1_000_000 + 100000 * (1 - book.FEE - book.TAX) - 50000 * (1 + book.FEE))


def test_conservative_never_oversells():
    h, cash = book.conservative({"A": 3000, "B": 1000}, 100.0,
                                [{"ticker": "A", "side": "SELL", "shares": 2000},
                                 {"ticker": "B", "side": "SELL", "shares": 1000},
                                 {"ticker": "C", "side": "BUY", "shares": 1000}], {"C": 0.05})
    assert h == {"A": 1000} and cash == pytest.approx(100.0 - 50 * (1 + book.FEE))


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


def test_live_first_day_api_ok(tmp_path):
    led = LiveLedger(tmp_path, fetch=lambda: {"holdings": {}, "cash": None, "nav": None, "url": "u", "raw": [], "fetched_at": "t"},
                     initial_cash=1e9)
    out = tmp_path / "2026-10-26"
    out.mkdir()
    s = led.load("2026-10-26", snap("2026-10-23", {"A": (100, 100)}), out)
    assert s.holdings == {} and s.cash == 1e9 and s.record["source"] == "api" and s.days_since_rebalance is None
    assert (out / "holdings_api.json").exists()


def test_live_derives_cash_from_fills_and_reconciles(tmp_path):
    write_day(tmp_path, "2026-10-26", {"as_of": "2026-10-23", "holdings": {}, "cash": 1e9},
              [{"ticker": "A", "side": "BUY", "shares": 10000}], rebalance_day=True)
    api = {"holdings": {"A": 10000}, "cash": None, "nav": 1e9 - 1425 + 10000 * 2, "url": "u", "raw": [], "fetched_at": "t"}
    out = tmp_path / "2026-10-27"
    out.mkdir()
    s = LiveLedger(tmp_path, fetch=lambda: api).load("2026-10-27", snap("2026-10-26", {"A": (102, 100)}), out)
    assert s.cash == pytest.approx(1e9 - 1_000_000 * (1 + book.FEE))
    assert s.record["cash_source"] == "derived" and s.record["fills"] == {"A": 10000}
    assert s.record["reconcile"]["status"] == "ok" and s.days_since_rebalance == 0


def test_live_api_failure_uses_conservative_holdings(tmp_path):
    write_day(tmp_path, "2026-10-27", {"as_of": "2026-10-26", "holdings": {"A": 10000, "B": 5000}, "cash": 1e6},
              [{"ticker": "A", "side": "SELL", "shares": 4000}, {"ticker": "C", "side": "BUY", "shares": 1000}])

    def broken():
        raise HoldingsAPIError("timeout")
    out = tmp_path / "2026-10-28"
    out.mkdir()
    s = LiveLedger(tmp_path, fetch=broken).load("2026-10-28", snap("2026-10-27", {"A": (10, 10), "B": (10, 10), "C": (20, 20)}), out)
    assert s.holdings == {"A": 6000, "B": 5000}                # 賣單當作成交、買單當作沒成交
    assert s.cash == pytest.approx(1e6 - 20000 * (1 + book.FEE))
    assert s.record["source"] == "fallback" and any("保守" in a for a in s.alerts)


def test_live_api_failure_before_any_run_is_all_cash(tmp_path):
    def broken():
        raise HoldingsAPIError("down")
    out = tmp_path / "2026-10-26"
    out.mkdir()
    s = LiveLedger(tmp_path, fetch=broken, initial_cash=1e9).load("2026-10-26", snap("2026-10-23", {}), out)
    assert s.holdings == {} and s.cash == 1e9 and s.record["source"] == "initial"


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
