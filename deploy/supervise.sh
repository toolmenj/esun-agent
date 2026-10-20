#!/usr/bin/env bash
# 由 deploy/start.sh 在背景啟動，不要直接執行。
# 載入 .env、固定台北時區，執行 tools/scheduler.py；排程意外結束時 30 秒後自動重啟，
# 直到 deploy/stop.sh 放下 data/scheduler/stop 為止。
cd "$(dirname "$0")/.."
set -a
[ -f .env ] && . ./.env
set +a
export TZ=Asia/Taipei PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8

while true; do
    .venv/bin/python tools/scheduler.py
    code=$?
    if [ -f data/scheduler/stop ]; then
        rm -f data/scheduler/stop
        echo "[$(date '+%F %T')] 已停止"
        exit 0
    fi
    echo "[$(date '+%F %T')] 排程結束（結束碼 $code），30 秒後重啟"
    sleep 30
done
