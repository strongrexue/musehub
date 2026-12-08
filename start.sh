#!/bin/bash
# musehub 启动脚本：只剩发送器一个进程（中转站 relay 已于 2026-12-07 停用）。
#   sender (端口 18611): 号主派单发送器 POST /send + 工人交文件 POST /upload
#                        + 事件驱动盯对话 GET /replies（独立 watcher 浏览器在
#                        服务进程内，CDP 19215，不另起进程）。
# relay 代码 (relay/app.py) 与 relay.db 保留在磁盘上归档，不再启动。
set -u

supervise() {
  local name="$1"; shift
  while true; do
    echo "[musehub] starting $name" >&2
    "$@"
    local rc=$?
    echo "[musehub] $name exited rc=$rc, restarting in 3s" >&2
    sleep 3
  done
}

supervise sender python3 /work/owner_send_service.py &
wait
