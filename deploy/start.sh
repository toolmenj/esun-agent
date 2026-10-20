#!/usr/bin/env bash
# 在背景啟動執行機排程（登出 SSH 也會繼續跑）。已在執行就不重複啟動。
#
#   bash deploy/start.sh
#
# 容器或主機重啟後要再執行一次；錯過的工作會在時限內自動補跑（deploy/schedule.yaml 的 grace_minutes），
# 啟動時 Telegram 會收到「執行機排程已啟動」。
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/scheduler
PIDFILE=data/scheduler/supervisor.pid

if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "排程已在執行（pid $(cat "$PIDFILE")）"
    exit 0
fi
[ -x .venv/bin/python ] || { echo "還沒初始化：先執行 bash deploy/setup.sh" >&2; exit 1; }

rm -f data/scheduler/stop
nohup bash deploy/supervise.sh >> data/scheduler/supervisor.log 2>&1 < /dev/null &
echo $! > "$PIDFILE"
sleep 3
echo "排程已啟動（pid $!）"
tail -3 data/scheduler/supervisor.log
