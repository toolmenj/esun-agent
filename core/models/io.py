"""SignalSet 與 JSON 互轉。

C 把模型輸出存成 JSON（落盤、樣本、重放），B 與 D 讀回成 SignalSet。
巢狀的 EventAdjustment / NewsItem 要還原成物件，讀回時會重跑 __post_init__ 的檢查。
"""

import json
from dataclasses import asdict
from pathlib import Path

from core.contracts import EventAdjustment, NewsItem, SignalSet


def signalset_to_dict(signals: SignalSet) -> dict:
    return asdict(signals)


def signalset_from_dict(d: dict) -> SignalSet:
    adjust = {
        ticker: EventAdjustment(**{**a, "evidence": [NewsItem(**n) for n in a["evidence"]]})
        for ticker, a in d.get("event_adjust", {}).items()
    }
    return SignalSet(**{**d, "event_adjust": adjust})


def load_signalset(path) -> SignalSet:
    return signalset_from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def save_signalset(signals: SignalSet, path) -> None:
    Path(path).write_text(
        json.dumps(signalset_to_dict(signals), ensure_ascii=False, indent=2), encoding="utf-8"
    )
