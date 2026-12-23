#!/usr/bin/env python3
"""musehub 内存回收（2026-12-23 内存优化）。

主进程 RSS 高位的主因不是活数据，是 glibc arena 滞留：媒体
下载、图片处理、额度刷新用过的大缓冲释放后留在 arena 里不
还系统。start.sh 已限 MALLOC_ARENA_MAX=2 并调小 trim/mmap
阈值；这里在大操作后与定时 sweep 里 gc.collect() +
malloc_trim(0) 主动还内存。限频执行（默认最短间隔 60 秒），
trim 停顿低频可忽略；任何失败只记日志，绝不拖垮主流程。
"""
import gc
import logging
import os
import threading
import time

log = logging.getLogger("musehub.mem")

MIN_INTERVAL_S = float(os.environ.get(
    "PMO_MEM_TRIM_MIN_INTERVAL_S", 60))
SWEEP_INTERVAL_S = float(os.environ.get(
    "PMO_MEM_SWEEP_INTERVAL_S", 300))

_lock = threading.Lock()
_started = False
_last_trim_at = 0.0
_libc = None
_libc_tried = False


def rss_mb():
    """当前进程 RSS（MB），读不到返回 None。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:  # noqa: BLE001
        pass
    return None


def _malloc_trim():
    global _libc, _libc_tried
    if not _libc_tried:
        _libc_tried = True
        try:
            import ctypes
            _libc = ctypes.CDLL("libc.so.6", use_errno=True)
        except Exception:  # noqa: BLE001 - 非 glibc 环境跳过
            _libc = None
    if _libc is None:
        return False
    try:
        _libc.malloc_trim(0)
        return True
    except Exception:  # noqa: BLE001
        return False


def trim_memory(reason="", force=False):
    """gc + malloc_trim 还内存。限频：距上次不足
    MIN_INTERVAL_S 直接跳过（force 除外）。返回是否真执行。"""
    global _last_trim_at
    now = time.time()
    with _lock:
        if not force and now - _last_trim_at < MIN_INTERVAL_S:
            return False
        _last_trim_at = now
    before = rss_mb()
    try:
        gc.collect()
        _malloc_trim()
    except Exception:  # noqa: BLE001 - 回收失败不拖垮主流程
        log.warning("mem trim failed reason=%s", reason,
                    exc_info=True)
        return False
    after = rss_mb()
    if before is not None and after is not None:
        log.info("mem trim reason=%s rss=%dMB->%dMB",
                 reason or "-", before, after)
    return True


def start_background():
    """定时 sweep：周期 trim（幂等）。"""
    global _started
    with _lock:
        if _started:
            return
        _started = True

    def _loop():
        while True:
            time.sleep(SWEEP_INTERVAL_S)
            trim_memory("sweep")

    threading.Thread(target=_loop, daemon=True,
                     name="musehub-mem-guard").start()
