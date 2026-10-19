#!/usr/bin/env bash
# 執行機狀態：排程是否在跑、今天各工作狀態、最近的紀錄。
#
#   bash deploy/status.sh
cd "$(dirname "$0")/.."
PIDFILE=data/scheduler/supervisor.pid
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "排程：執行中（pid $(cat "$PIDFILE")）"
else
    echo "排程：沒有在執行（啟動：bash deploy/start.sh）"
fi
echo "時間：$(TZ=Asia/Taipei date '+%F %T %Z')　分支：$(git branch --show-current) $(git rev-parse --short HEAD)$(git status --porcelain --untracked-files=no | grep -q . && echo '（工作目錄有改動！）')"
echo "最新行情：$(ls data/market/daily 2>/dev/null | grep json | tail -1)　最新重訊：$(ls data/news/mops 2>/dev/null | tail -1)"
echo "--- 今天的工作"
set -a; [ -f .env ] && . ./.env; set +a
.venv/bin/python tools/scheduler.py --list
echo "--- 最近紀錄"
tail -15 "data/scheduler/$(TZ=Asia/Taipei date +%F).log" 2>/dev/null || echo "（今天還沒有紀錄）"
