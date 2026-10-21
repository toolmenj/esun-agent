"""金鑰載入：config/secrets.env 的 KEY=VALUE 放進環境變數（Telegram、Anthropic）。

主辦方沒有提供持股 API：持股與現金改由資料包取得（core/ledger/datapack.py）。
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SECRETS = ROOT / "config" / "secrets.env"


def load_secrets(path=SECRETS):
    """config/secrets.env 的 KEY=VALUE 載入環境變數；已設定的環境變數優先。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#") and value:
            os.environ.setdefault(key, value)
