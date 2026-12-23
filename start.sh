#!/bin/bash
# musehub 启动脚本：单进程 sender（端口 18611）+ 公网白名单口 18612。
set -u
export PYTHONDONTWRITEBYTECODE=1
# 内存优化 (2026-12-23): 限 glibc arena 数 + 调小
# trim/mmap 阈值, 大缓冲释放后及时还系统, 防 RSS
# 滞留高位 (122 线程默认最多 160 个 arena)。
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"
export MALLOC_TRIM_THRESHOLD_="${MALLOC_TRIM_THRESHOLD_:-131072}"
export MALLOC_MMAP_THRESHOLD_="${MALLOC_MMAP_THRESHOLD_:-131072}"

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

# 协议侧车 venv: 镜像内 /opt/proto-venv 优先; 过渡部署部署用持久
# /svcdata/proto-venv (重启不丢); 都没有则侧车自动回退浏览器。
for _pv in /opt/proto-venv /svcdata/proto-venv; do
  if [ -d "$_pv/lib/python3.12/site-packages" ]; then
    export PYTHONPATH="$_pv/lib/python3.12/site-packages${PYTHONPATH:+:$PYTHONPATH}"
  fi
done

# noVNC 登录窗组件自愈: 旧镜像或容器重建后 apt 层丢失, 云端
# 登录画面会黑屏 (2026-12-18 实测 VncUnavailable)。缺失才装,
# 装失败只记日志不挡 sender; 新镜像 Dockerfile 已含, 直接跳过。
if ! command -v Xvfb >/dev/null 2>&1 \
   || ! command -v x11vnc >/dev/null 2>&1 \
   || ! command -v websockify >/dev/null 2>&1 \
   || [ ! -f /usr/share/novnc/core/rfb.js ]; then
  echo "[musehub] noVNC components missing, installing..." >&2
  if apt-get update \
     && DEBIAN_FRONTEND=noninteractive apt-get install -y \
          --no-install-recommends x11vnc novnc websockify xdotool xvfb; then
    rm -rf /var/lib/apt/lists/*
    echo "[musehub] noVNC components installed" >&2
  else
    echo "[musehub] noVNC install failed, login window unavailable" >&2
  fi
fi

supervise sender python3 /work/owner_send_service.py &
wait
