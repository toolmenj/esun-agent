"""Part C 對外的單一入口：快照歷史 → SignalSet。Part D 的 run_day 只呼叫這裡。

    signals = build_signals(history, news, holdings=["2330", ...], log_dir="logs/runs/<date>/llm_raw")

月營收取自 history 最後一天快照的 revenue 欄位（MarketSnapshot 契約）。

順序：
1. 排序：歷史足夠時用正式策略（core/models/strategy.py：高波動名單內的機器學習 + 自主校正），
   不足時退回五因子綜合分數（M2）。機器學習只排序高波動名單內的 50 檔，名單外的標的不給排名
2. M1 波動度預測：全部標的都給（部位大小與現有持股都需要）
3. 候選股（排名前 N + 現有持股）交給 LLM 讀事件，否決或降權。
   LLM 失敗（金鑰、逾時、格式）不中斷：當天不做事件調整，原因加進 alerts 並寫 log_dir/event_veto_error.json

自主校正當天的紀錄（各方法 IC、權重、模式）寫到 log_dir/calibration.json，供組裝 D-Plan 時由 LLM 解釋。
"""

import json
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

import yaml

from core.contracts import MarketSnapshot, NewsItem, SignalSet
from core.features.build import build_features, load_params, panels
from core.models import event_veto, m1_vol, m2_rank, strategy
from core.models.llm import llm_config

N_CANDIDATES = 40   # 送 LLM 審查的排名前段檔數（核心＋衛星最多 30 檔，多留緩衝給換股）


def _m1_cfg():
    cfg = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "models.yaml").read_text(encoding="utf-8"))
    return cfg["quant"]["m1_vol"]


def rank_today(history: list[MarketSnapshot]) -> tuple[dict[str, float], dict]:
    """回傳 (排名, 診斷)。歷史足夠用機器學習＋自主校正，否則退回五因子。"""
    score, calib = strategy.ml_scores(history)
    if score is not None:
        cfg = strategy.load_config()
        return strategy.to_rank(score), {"method": "ml_self_calibrated", "failsafe": cfg["failsafe"],
                                          "methods": list(cfg["methods"]), **asdict(calib)}
    params = load_params()
    rank = m2_rank.rank_returns(build_features(history, params), params)
    return rank, {"method": "five_factor_fallback", "reason": f"歷史不足 {strategy.required_days()} 個交易日"}


def build_signals(history: list[MarketSnapshot], news: list[NewsItem] = (), holdings: list[str] = (), *,
                  client=None, log_dir=None, use_llm: bool = True, alerts: list | None = None,
                  news_until: str | None = None) -> SignalSet:
    """news_until：事件的可用截止時點（ISO 日期時間，例 2026-10-27T07:20:00+08:00）。
    預設只看到 as_of（前一交易日）當天為止；盤前重跑時傳入執行當下，納入交易日早上的重訊。"""
    latest = max(history, key=lambda s: s.date)
    as_of, revenue = latest.date, latest.revenue
    rank, diag = rank_today(history)
    if log_dir:
        Path(log_dir).mkdir(parents=True, exist_ok=True)
        (Path(log_dir) / "calibration.json").write_text(
            json.dumps({"date": as_of, **diag}, ensure_ascii=False, indent=2), encoding="utf-8")

    m1 = _m1_cfg()
    vol, _ = m1_vol.fit_predict(panels(history)["close"], as_of, horizon=m1["horizon"], train_window=m1["train_window"])

    adjust = {}
    if use_llm:
        rules = event_veto.load_rules()
        top = sorted(rank, key=rank.get, reverse=True)[:N_CANDIDATES]
        candidates = sorted(set(top) | set(holdings))
        since = _days_before(as_of, rules["lookback_days"])
        events = [n for n in news if n.published_at[:10] >= since] + \
            event_veto.revenue_events(revenue, as_of, since)
        try:
            adjust = event_veto.review(candidates, events, news_until or as_of, client=client, llm_cfg=llm_config(),
                                       rules=rules, log_dir=log_dir)
        except Exception as exc:                                  # noqa: BLE001  否決是加分項，不能擋住繳交
            msg = f"LLM 事件否決失敗，當天不做事件調整：{type(exc).__name__}: {exc}"
            if alerts is not None:
                alerts.append(msg)
            if log_dir:
                (Path(log_dir) / "event_veto_error.json").write_text(
                    json.dumps({"date": as_of, "error": msg, "candidates": candidates, "events": len(events)},
                               ensure_ascii=False, indent=2), encoding="utf-8")

    return SignalSet(date=as_of, vol_forecast=vol, return_rank=rank, event_adjust=adjust)


def _days_before(iso_date: str, days: int) -> str:
    return (date.fromisoformat(iso_date) - timedelta(days=days)).isoformat()
