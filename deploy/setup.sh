#!/usr/bin/env bash
# 執行機初始化（一般 Linux／SSH 進去的 Ubuntu 容器，不需要 Docker）。可重複執行。
#
#   bash deploy/setup.sh
#
# 建立 .venv、安裝 requirements.txt、凍結套件版本、設定 repo 的 git（hook、只快進 pull、提交者身分），
# 沒有 .env 時從範本建立（權限 600）。不會動任何金鑰。
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "需要 Python 3.11 以上（建議 3.12），目前：$("$PY" --version 2>&1)。可用 PYTHON=/path/to/python3.12 bash deploy/setup.sh 指定" >&2
    exit 1
fi

[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt
mkdir -p data
.venv/bin/python -m pip freeze > data/pip-freeze.txt

# 選股模型（LightGBM）需要系統的 libgomp1；缺了不會在安裝時報錯，要到每天產出時才失敗，所以在這裡先檢查
if ! .venv/bin/python -c "import lightgbm" 2>/dev/null; then
    echo "LightGBM 無法載入（通常是缺少 libgomp1）：apt-get install -y libgomp1 後再執行一次 bash deploy/setup.sh" >&2
    exit 1
fi

git config core.hooksPath .githooks
git config pull.ff only
git config user.name "${RUNNER_GIT_NAME:-esun-runner}"
git config user.email "${RUNNER_GIT_EMAIL:-esun-runner@users.noreply.github.com}"

if [ ! -f .env ]; then
    cp deploy/.env.example .env
    chmod 600 .env
    echo "已建立 .env（權限 600），請填入 Telegram 等設定"
fi

echo "OK：$(.venv/bin/python --version)，套件 $(wc -l < data/pip-freeze.txt) 個（data/pip-freeze.txt），分支 $(git branch --show-current) $(git rev-parse --short HEAD)"
