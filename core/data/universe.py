"""比賽標的 150 檔（rules/universe.yaml）。資料層只保留這 150 檔，原始全市場資料另存時除外。"""

from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def tickers() -> tuple[str, ...]:
    data = yaml.safe_load((ROOT / "rules" / "universe.yaml").read_text(encoding="utf-8"))
    return tuple(t["ticker"] for t in data["tickers"])


def universe() -> frozenset[str]:
    return frozenset(tickers())


def listed() -> frozenset[str]:
    """上市 100 檔（清單前 100 檔，依官方清單順序）。"""
    return frozenset(tickers()[:100])


def otc() -> frozenset[str]:
    """上櫃 50 檔（清單後 50 檔）。"""
    return frozenset(tickers()[100:])
