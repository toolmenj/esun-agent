#!/usr/bin/env bash
# 停止執行機排程。正在執行的工作會被中斷（下次啟動時，仍在時限內的工作會補跑）。
#
#   bash deploy/stop.sh
set -euo pipefail
cd "$(dirname "$0")/.."
PIDFILE=data/scheduler/supervisor.pid

if [ ! -f "$PIDFILE" ] || ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "排程沒有在執行"
    rm -f "$PIDFILE"
    exit 0
fi
touch data/scheduler/stop
pkill -TERM -f "$(pwd)/tools/scheduler.py" 2>/dev/null || pkill -TERM -f "tools/scheduler.py" || true
for _ in $(seq 1 30); do
    kill -0 "$(cat "$PIDFILE")" 2>/dev/null || break
    sleep 1
done
if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    kill "$(cat "$PIDFILE")" || true
fi
rm -f "$PIDFILE"
echo "排程已停止"
