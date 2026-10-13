"""SignalSet 契約與樣本：B 依賴這份樣本開工，格式壞了要第一時間發現。"""
from pathlib import Path

import pytest
import yaml

from core.contracts import EventAdjustment, NewsItem
from core.models.io import load_signalset, save_signalset

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "fixtures" / "SignalSet_sample.json"
UNIVERSE = {t["ticker"] for t in yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))["tickers"]}

NEWS = NewsItem(title="t", url="https://example.com", authority="mops",
                published_at="2026-10-08T17:00:00+08:00", fetched_at="2026-10-08T18:00:00+08:00")


def test_sample_covers_universe_with_percentile_rank():
    s = load_signalset(SAMPLE)
    assert set(s.return_rank) == set(s.vol_forecast) == UNIVERSE
    assert all(0.0 <= r <= 1.0 for r in s.return_rank.values())
    assert max(s.return_rank.values()) == 1.0 and min(s.return_rank.values()) == 0.0


def test_sample_event_adjustments_have_evidence():
    s = load_signalset(SAMPLE)
    assert {a.action for a in s.event_adjust.values()} == {"veto", "downweight"}
    for ticker, a in s.event_adjust.items():
        assert a.ticker == ticker and a.evidence and a.evidence[0].published_at


def test_roundtrip(tmp_path):
    s = load_signalset(SAMPLE)
    save_signalset(s, tmp_path / "s.json")
    assert load_signalset(tmp_path / "s.json") == s


@pytest.mark.parametrize("kwargs, fragment", [
    ({"action": "veto", "multiplier": 0.5, "evidence": [NEWS]}, "veto"),
    ({"action": "downweight", "multiplier": 1.0, "evidence": [NEWS]}, "介於 0 與 1"),
    ({"action": "veto", "multiplier": 0.0, "evidence": []}, "沒有證據"),
])
def test_event_adjustment_rejects_invalid(kwargs, fragment):
    with pytest.raises(ValueError, match=fragment):
        EventAdjustment(ticker="2330", reason="r", **kwargs)
