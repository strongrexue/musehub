#!/usr/bin/env python3
"""musehub 长期运行存储巡检。

原则：热缓存保留，只清过期或超限部分，绝不整目录清空。
- 缩略图/媒体缓存：TTL + 总量上限，超限从最旧删，最新保留。
- Chromium profile：只碰命名缓存子目录（Cache/Code Cache/GPUCache
  等），不碰 Cookies/Login Data/IndexedDB 等登录态与站点数据；
  每 profile 缓存总量上限，优先删过期文件。
- 备份/临时/诊断/日志文件：保留期 + 数量上限。
- 对话历史缓存：单文件高上限，超限只裁最旧消息、保留最新段
  与元数据（max seq 在消息内，最新段保留即不丢增量游标）。
巡检每日一轮（启动后先跑一轮），只记一行汇总日志。
Docker 容器日志由 compose json-file 轮转封顶（10m x 3）。
"""
import json
import logging
import os
import shutil
import threading
import time

log = logging.getLogger("musehub.storage")

MB = 1024 * 1024
DAY = 86400

DATA_DIR = os.environ.get("MUSEHUB_STORAGE_DATA_DIR", "/svcdata")
INTERVAL_S = float(os.environ.get("MUSEHUB_STORAGE_INTERVAL_S", DAY))
FIRST_DELAY_S = float(os.environ.get("MUSEHUB_STORAGE_FIRST_DELAY_S", 90))

# 目录缓存策略: (相对 DATA_DIR 路径, 上限字节, TTL 秒)
# TTL 内且未超限的文件一律保留（热缓存秒显不受影响）。
CACHE_POLICIES = [
    ("materials-thumbs", 32 * MB, 7 * DAY),
    ("chat-thumbs", 32 * MB, 7 * DAY),
    ("works-thumbs", 32 * MB, 7 * DAY),
    ("chat-media-cache", 128 * MB, 7 * DAY),
    ("avatars", 96 * MB, 30 * DAY),
]
# env 自定义缓存目录 (与 private_chat/works_wall 的 env 名对齐, 两种
# 前缀都认): 设了就管实际路径, 不设走 DATA_DIR 下默认目录。
CACHE_ENV_VARS = {
    "chat-media-cache": ("PMO_CHAT_MEDIA_CACHE",
                         "MUSEHUB_CHAT_MEDIA_CACHE"),
    "chat-thumbs": ("PMO_CHAT_THUMB_CACHE",
                    "MUSEHUB_CHAT_THUMB_CACHE"),
    "works-thumbs": ("PMO_WORKS_THUMB_DIR",
                     "MUSEHUB_WORKS_THUMB_DIR"),
}
# 旧版缓存写在容器 /tmp (守护管不到、重建即丢); 巡检时收编进
# 受管目录再封顶, 历史图不丢、超限部分按策略淘汰。
LEGACY_CACHE_DIRS = {
    "chat-media-cache": "/tmp/musehub-chat-media-cache",
    "chat-thumbs": "/tmp/musehub-chat-thumbs",
    "works-thumbs": "/tmp/musehub-works-thumbs",
}


def _cache_root(data_dir, rel):
    for var in CACHE_ENV_VARS.get(rel, ()):
        val = os.environ.get(var)
        if val:
            return val
    return os.path.join(data_dir, rel)


def _migrate_legacy_cache(rel, root, cap=0, ttl=0, now=None):
    """把旧 /tmp 缓存文件搬进受管目录 (保 mtime), 返回搬动文件数。"""
    legacy = LEGACY_CACHE_DIRS.get(rel)
    if not legacy or os.path.realpath(legacy) == os.path.realpath(root):
        return 0
    if not os.path.isdir(legacy):
        return 0
    # 先在旧目录按同一封顶淘汰, 只搬保留部分 (旧缓存可能数 GB)
    if cap or ttl:
        _prune_dir(legacy, cap, ttl,
                   time.time() if now is None else now)
    moved = 0
    for path, size, mtime in list(_iter_files(legacy)):
        dest = os.path.join(root, os.path.relpath(path, legacy))
        try:
            if os.path.exists(dest):
                os.unlink(path)
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(path, dest)  # /tmp 与数据卷可能跨文件系统
            os.utime(dest, (mtime, mtime))
            moved += 1
        except OSError:
            continue
    for dirpath, dirnames, _ in os.walk(legacy, topdown=False):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    if moved:
        log.info("storage guard: migrated %d legacy %s files to %s",
                 moved, rel, root)
    return moved

PROFILE_CACHE_DIRS = {
    "Cache", "Code Cache", "GPUCache", "DawnCache", "ShaderCache",
    "GrShaderCache", "CacheStorage", "blob_storage",
    "DawnGraphiteCache", "DawnWebGPUCache", "GPUPersistentCache",
    "extensions_crx_cache", "component_crx_cache",
    "AutofillAiModelCache",
}
PROFILE_CACHE_CAP = 4 * MB         # 每 profile 缓存总量上限
PROFILE_CACHE_FILE_CAP = 128       # 每 profile 缓存文件数上限
PROFILE_CACHE_TTL = DAY            # 过期先清
PROFILE_HOT_KEEP_S = 0             # 浏览器缓存可再生，不保留热文件
BACKUP_KEEP = 3                    # svcdata 备份保留最新份数
BACKUP_TTL = 7 * DAY
TMP_TTL = DAY
DIAG_TTL = 7 * DAY
LOG_TTL = 7 * DAY
LOG_CAP = 10 * MB                  # 单个 .log 超过且过期才删
HISTORY_FILE_CAP = 64 * MB
HISTORY_TRIM_TO = 48 * MB

_lock = threading.Lock()
_started = False


def _env_cap(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _iter_files(root):
    """yield (path, size, mtime)，跳过符号链接目录防越界。"""
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if os.path.islink(path):
                continue
            yield path, st.st_size, st.st_mtime


def _dir_size(root):
    return sum(size for _, size, _ in _iter_files(root))


def _prune_dir(root, cap, ttl, now, hot_keep_s=0):
    """清过期 + 超限最旧，保留热文件。返回 (before, after, freed, n)。"""
    files = sorted(_iter_files(root), key=lambda x: x[2])  # 旧->新
    before = sum(s for _, s, _ in files)
    total = before
    freed = 0
    removed = 0
    for path, size, mtime in files:
        expired = ttl and (now - mtime) > ttl
        over = cap and total > cap and (now - mtime) > hot_keep_s
        if not (expired or over):
            continue
        try:
            os.unlink(path)
        except OSError:
            continue
        total -= size
        freed += size
        removed += 1
    # 清掉空子目录（不删 root 本身）
    for dirpath, dirnames, _ in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    return before, total, freed, removed


def _prune_profiles(data_dir, now):
    """每 profile 只清命名缓存子目录，登录态文件永不碰。"""
    stats = {"profiles": 0, "before": 0, "after": 0,
             "before_files": 0, "after_files": 0,
             "freed": 0, "removed": 0}
    for root_name in ("profiles", "profiles-watch"):
        root = os.path.join(data_dir, root_name)
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            profile = os.path.join(root, entry)
            if not os.path.isdir(profile) or os.path.islink(profile):
                continue
            cache_files = []
            for dirpath, dirnames, filenames in os.walk(profile):
                rel = os.path.relpath(dirpath, profile)
                parts = [] if rel == "." else rel.split(os.sep)
                # 只进入路径中含命名缓存目录的分支
                if not any(p in PROFILE_CACHE_DIRS for p in parts):
                    dirnames[:] = [
                        d for d in dirnames
                        if d in PROFILE_CACHE_DIRS
                        or os.path.isdir(os.path.join(dirpath, d))]
                    # 非缓存分支继续下钻找 Default/Cache 等
                    if len(parts) >= 3:
                        dirnames[:] = [
                            d for d in dirnames
                            if d in PROFILE_CACHE_DIRS]
                    continue
                for name in filenames:
                    path = os.path.join(dirpath, name)
                    try:
                        st = os.lstat(path)
                    except OSError:
                        continue
                    if not os.path.islink(path):
                        cache_files.append((path, st.st_size,
                                            st.st_mtime))
            if not cache_files:
                continue
            stats["profiles"] += 1
            cache_files.sort(key=lambda x: x[2])
            total = sum(s for _, s, _ in cache_files)
            remaining = len(cache_files)
            stats["before"] += total
            stats["before_files"] += remaining
            for path, size, mtime in cache_files:
                expired = (now - mtime) > PROFILE_CACHE_TTL
                over = ((total > PROFILE_CACHE_CAP
                         or remaining > PROFILE_CACHE_FILE_CAP)
                        and (now - mtime) > PROFILE_HOT_KEEP_S)
                if not (expired or over):
                    continue
                try:
                    os.unlink(path)
                except OSError:
                    continue
                total -= size
                remaining -= 1
                stats["freed"] += size
                stats["removed"] += 1
            stats["after"] += total
            stats["after_files"] += remaining
    return stats


def run_profile_cache_once(data_dir=None, now=None):
    """只清 profile 浏览器缓存，供额度刷新后顺带封顶文件数。"""
    stats = _prune_profiles(data_dir or DATA_DIR,
                            time.time() if now is None else now)
    log.info("profile cache guard: files=%d->%d freed=%dKB removed=%d",
             stats["before_files"], stats["after_files"],
             stats["freed"] // 1024, stats["removed"])
    return stats


def _prune_loose_files(data_dir, now):
    """svcdata 顶层备份/临时/诊断/日志：保留期 + 备份份数上限。"""
    freed = 0
    removed = 0
    if not os.path.isdir(data_dir):
        return freed, removed
    backups = []
    for name in os.listdir(data_dir):
        path = os.path.join(data_dir, name)
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        age = now - st.st_mtime
        drop = False
        if ".bak" in name:
            backups.append((st.st_mtime, path, st.st_size))
            drop = age > BACKUP_TTL
        elif name.endswith((".tmp", ".part")):
            drop = age > TMP_TTL
        elif name.startswith(("diag-", "quota-probe-shot")):
            drop = age > DIAG_TTL
        elif name.endswith(".log"):
            drop = age > LOG_TTL and st.st_size > LOG_CAP
        if drop:
            try:
                os.unlink(path)
                freed += st.st_size
                removed += 1
            except OSError:
                pass
    backups.sort(reverse=True)  # 新->旧
    for _, path, size in backups[BACKUP_KEEP:]:
        try:
            os.unlink(path)
            freed += size
            removed += 1
        except OSError:
            pass
    # proto-history 里的残留 tmp 同口径
    hist = os.path.join(data_dir, "proto-history")
    if os.path.isdir(hist):
        for name in os.listdir(hist):
            if not name.endswith(".tmp"):
                continue
            path = os.path.join(hist, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if now - st.st_mtime > TMP_TTL:
                try:
                    os.unlink(path)
                    freed += st.st_size
                    removed += 1
                except OSError:
                    pass
    return freed, removed


def _trim_history(data_dir):
    """单会话历史缓存超高上限才裁最旧消息，保留最新段。"""
    hist = os.path.join(data_dir, "proto-history")
    trimmed = 0
    freed = 0
    if not os.path.isdir(hist):
        return trimmed, freed
    for name in os.listdir(hist):
        if not name.endswith(".json"):
            continue
        path = os.path.join(hist, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size <= HISTORY_FILE_CAP:
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            msgs = data.get("messages") if isinstance(data, dict) \
                else None
            if not isinstance(msgs, list) or not msgs:
                continue
            # 从最新往回保留到目标大小
            kept = []
            size = 0
            for m in reversed(msgs):
                size += len(json.dumps(m, ensure_ascii=False)
                            .encode("utf-8")) + 1
                if size > HISTORY_TRIM_TO and kept:
                    break
                kept.append(m)
            kept.reverse()
            if len(kept) >= len(msgs):
                continue
            data["messages"] = kept
            data["has_more"] = True
            tmp = path + ".guard-tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            # 写入期间文件被私聊更新则放弃，避免覆盖新消息
            if os.stat(path).st_mtime != st.st_mtime:
                os.unlink(tmp)
                continue
            os.replace(tmp, path)
            os.chmod(path, 0o600)
            trimmed += 1
            freed += max(0, st.st_size - os.path.getsize(path))
        except Exception:  # noqa: BLE001 - 单文件失败不拖垮巡检
            log.warning("storage guard history trim failed: %s", name)
    return trimmed, freed


def run_once(data_dir=None, now=None):
    """跑一轮巡检清理，返回状态 dict。"""
    data_dir = data_dir or DATA_DIR
    now = time.time() if now is None else now
    started = time.time()
    caches = {}
    total_freed = 0
    total_removed = 0
    for rel, cap, ttl in CACHE_POLICIES:
        root = _cache_root(data_dir, rel)
        _migrate_legacy_cache(rel, root, cap, ttl, now)
        before, after, freed, removed = _prune_dir(
            root, cap, ttl, now)
        caches[rel] = {"before": before, "after": after,
                       "cap": cap, "ttl_days": ttl // DAY,
                       "freed": freed, "removed": removed}
        total_freed += freed
        total_removed += removed
    profiles = _prune_profiles(data_dir, now)
    total_freed += profiles["freed"]
    total_removed += profiles["removed"]
    loose_freed, loose_removed = _prune_loose_files(data_dir, now)
    total_freed += loose_freed
    total_removed += loose_removed
    hist_trimmed, hist_freed = _trim_history(data_dir)
    total_freed += hist_freed
    state = {
        "last_run_at": now,
        "duration_s": round(time.time() - started, 2),
        "data_dir": data_dir,
        "data_bytes": _dir_size(data_dir),
        "cache_bytes": sum(c["after"] for c in caches.values()),
        "profile_cache_bytes": profiles["after"],
        "history_bytes": _dir_size(
            os.path.join(data_dir, "proto-history")),
        "freed_bytes": total_freed,
        "removed_files": total_removed,
        "caches": caches,
        "profiles": profiles,
        "loose": {"freed": loose_freed, "removed": loose_removed},
        "history_trimmed_files": hist_trimmed,
        "policy": {
            "profile_cache_cap_mb": PROFILE_CACHE_CAP // MB,
            "profile_cache_file_cap": PROFILE_CACHE_FILE_CAP,
            "profile_cache_ttl_days": PROFILE_CACHE_TTL // DAY,
            "backup_keep": BACKUP_KEEP,
            "backup_ttl_days": BACKUP_TTL // DAY,
            "history_file_cap_mb": HISTORY_FILE_CAP // MB,
            "docker_log_cap": "10m x 3",
            "interval_hours": INTERVAL_S / 3600,
        },
    }
    log.info("storage guard: data=%dMB cache=%dMB profile_cache=%dMB "
             "freed=%dKB removed=%d",
             state["data_bytes"] // MB, state["cache_bytes"] // MB,
             state["profile_cache_bytes"] // MB,
             total_freed // 1024, total_removed)
    return state


def start_background():
    """启动每日巡检线程（幂等）。"""
    global _started
    with _lock:
        if _started:
            return
        _started = True

    def _loop():
        time.sleep(FIRST_DELAY_S)
        while True:
            try:
                run_once()
            except Exception:  # noqa: BLE001
                log.warning("storage guard run failed", exc_info=True)
            time.sleep(INTERVAL_S)

    threading.Thread(target=_loop, daemon=True,
                     name="musehub-storage-guard").start()
