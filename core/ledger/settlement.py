"""每日執行前的「結算後持股與現金」來源。tools/run_day.py 只透過這裡取得持股，不自行記帳。

LiveLedger（正式）：持股與現金以主辦方資料包為準（core/ledger/datapack.py）
  - 另依結算推算現金（前一筆帳 + 持股變動 × 前一交易日成交均價）與資料包對帳
  - 資料包的前一日委託結果（作廢、排除）與違規紀錄轉成告警
  - 沒有可用的資料包：當天零交易並告警（#45）。持股列出前一筆帳加上之後買進、可能持有的部位，只用來寫續抱決策
  - 每天的帳寫在 logs/runs/<日期>/ledger.json（進版控，稽核證據），資料包原檔寫 datapack.json
SimLedger（--simulate 歷史空跑）：扮演主辦方，以 T 日成交均價模擬成交並結算，帳本在 logs/dryrun_state.json
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from core.contracts import MarketSnapshot
from core.ledger import book
from core.ledger import datapack
from core.ledger.datapack import DataPackError
from core.ledger.reconcile import reconcile

ROOT = Path(__file__).resolve().parents[2]
INITIAL_CASH = float(yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))["initial_nav"])


@dataclass
class Settled:
    holdings: dict[str, int]
    cash: float
    days_since_rebalance: int | None
    record: dict = field(default_factory=dict)       # 寫進 ledger.json
    alerts: list[str] = field(default_factory=list)  # 交給推播（#25）
    zero_trade: bool = False                         # 持股不可信（沒有資料包）→ 當天不下任何委託（#45）


def _runs_before(runs_dir: Path, trade_date: str) -> list[Path]:
    return sorted((p for p in Path(runs_dir).glob("????-??-??") if p.name < trade_date), reverse=True)


def days_since_rebalance(runs_dir: Path, trade_date: str) -> int | None:
    """往前數有幾個執行日沒有換股（portfolio.json 由 run_day 寫入）；從沒換過股回傳 None。"""
    n = 0
    for p in _runs_before(runs_dir, trade_date):
        f = p / "portfolio.json"
        if not f.exists():
            continue
        if json.loads(f.read_text(encoding="utf-8")).get("rebalance_day"):
            return n
        n += 1
    return None


class LiveLedger:
    def __init__(self, runs_dir: Path, fetch=datapack.load, initial_cash: float = INITIAL_CASH):
        self.runs_dir, self.fetch, self.initial_cash = Path(runs_dir), fetch, initial_cash

    def _previous(self, trade_date):
        """最近一個有 ledger.json 的執行日：(目錄, 帳)。"""
        for p in _runs_before(self.runs_dir, trade_date):
            if (p / "ledger.json").exists():
                return p, json.loads((p / "ledger.json").read_text(encoding="utf-8"))
        return None, None

    def load(self, trade_date: str, snap: MarketSnapshot, out_dir: Path) -> Settled:
        """snap 是前一交易日（as_of）的快照：提供成交均價（推算現金）與收盤價（淨值、保守估算）。"""
        close = {t: q.close for t, q in snap.quotes.items()}
        vwap = {t: q.vwap for t, q in snap.quotes.items() if q.vwap}
        prev_dir, prev = self._previous(trade_date)
        base_h = {t: int(n) for t, n in (prev or {}).get("holdings", {}).items()}
        base_cash = prev["cash"] if prev else self.initial_cash
        dsr = days_since_rebalance(self.runs_dir, trade_date)
        alerts = []
        rec = {"trade_date": trade_date, "as_of": snap.date, "prev_ledger": prev_dir.name if prev_dir else None}

        try:
            api = self.fetch(trade_date, snap.date)
        except DataPackError as exc:
            if prev is None:                                  # 開賽首日之前沒有任何委託：全現金是確定的
                holdings, cash, source = {}, self.initial_cash, "initial"
                alerts.append(f"沒有可用的資料包，僅有初始全現金估計，尚未通過正式提交認證：{exc}")
            else:
                alerts.append(f"沒有可用的資料包，當天零交易：{exc}")
                orders = []
                plan = next(prev_dir.glob("D-Plan_*.json"), None)
                if plan:
                    orders = json.loads(plan.read_text(encoding="utf-8")).get("orders", [])
                holdings, cash = book.possible(base_h, base_cash, orders, close)
                source = "fallback"
            rec.update(source=source, error=str(exc), cash_source=source)
        else:
            holdings = api["holdings"]
            alerts += api["alerts"]
            (Path(out_dir) / "datapack.json").write_text(json.dumps(api["raw"], ensure_ascii=False, indent=1),
                                                         encoding="utf-8")
            derived = None
            if prev and prev.get("as_of") and prev["as_of"] < snap.date:
                try:
                    derived = book.derive_cash(base_cash, base_h, holdings, vwap)
                except KeyError as exc:
                    alerts.append(f"缺 {exc} 的成交均價，無法推算現金")
                if prev_dir.name != snap.date:
                    alerts.append(f"前一筆帳是 {prev_dir.name}，與資料日 {snap.date} 之間有缺漏，推算現金可能失準")
            elif prev is None:
                derived = book.derive_cash(self.initial_cash, {}, holdings, vwap) if holdings else self.initial_cash
            cash, cash_source = api["cash"], "datapack"
            d_nav = book.nav(holdings, derived, close) if derived is not None else None
            recon = reconcile({"cash": derived, "nav": d_nav}, {"cash": api["cash"], "nav": api["nav"]})
            alerts += recon["alerts"]
            raw = api["raw"]
            rec.update(source="datapack", cash_source=cash_source, official_nav=api["nav"],
                       datapack={"path": api["path"], "generated_at": api["generated_at"], "as_of": api["as_of"],
                                 "prev_day_orders": raw.get("prev_day_orders"), "compliance": raw.get("compliance")},
                       fills=book.fills(base_h, holdings) if prev else {}, reconcile=recon)

        rec.update(holdings=holdings, cash=round(cash, 2), nav_prev_close=round(book.nav(holdings, cash, close), 2),
                   days_since_rebalance=dsr, alerts=alerts)
        return Settled(holdings, cash, dsr, rec, alerts, zero_trade=rec["source"] == "fallback")


class SimLedger:
    """歷史空跑用的模擬主辦方：不讀資料包，以 T 日成交均價成交、結算後寫回帳本檔。"""

    def __init__(self, path: Path, initial_cash: float = INITIAL_CASH):
        self.path, self.initial_cash = Path(path), initial_cash

    def _state(self):
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {"cash": self.initial_cash, "holdings": {}, "days_since_rebalance": None}

    def load(self, trade_date: str, snap: MarketSnapshot, out_dir: Path) -> Settled:
        s = self._state()
        holdings = {t: int(n) for t, n in s["holdings"].items()}
        close = {t: q.close for t, q in snap.quotes.items()}
        rec = {"trade_date": trade_date, "as_of": snap.date, "source": "simulated", "cash_source": "simulated",
               "holdings": holdings, "cash": round(s["cash"], 2),
               "nav_prev_close": round(book.nav(holdings, s["cash"], close), 2),
               "days_since_rebalance": s.get("days_since_rebalance"), "alerts": []}
        return Settled(holdings, s["cash"], s.get("days_since_rebalance"), rec, [])

    def settle(self, plan: dict, snap: MarketSnapshot, rebalance_day: bool, dsr: int | None) -> dict:
        """以 T 日成交均價模擬成交（比賽規則），先賣後買；無成交量的委託當日不成交。"""
        s = self._state()
        cash, holdings = s["cash"], dict(s["holdings"])
        for o in sorted(plan["orders"], key=lambda o: o["side"] != "SELL"):
            q = snap.quotes.get(o["ticker"])
            if q is None or not q.volume:
                continue
            amount = o["shares"] * q.vwap
            if o["side"] == "BUY":
                cash -= amount * (1 + book.FEE)
                holdings[o["ticker"]] = holdings.get(o["ticker"], 0) + o["shares"]
            else:
                cash += amount * (1 - book.FEE - book.TAX)
                holdings[o["ticker"]] -= o["shares"]
                if holdings[o["ticker"]] == 0:
                    del holdings[o["ticker"]]
        nav = cash + sum(n * snap.quotes[t].close for t, n in holdings.items() if t in snap.quotes)
        after = {"cash": cash, "holdings": holdings, "nav_close": nav, "date": snap.date,
                 "days_since_rebalance": 0 if rebalance_day else (dsr or 0) + 1}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(after, ensure_ascii=False, indent=2), encoding="utf-8")
        return after
