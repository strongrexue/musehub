#!/usr/bin/env python3
"""额度批量快照服务模块 (一期工作流 C, 2026-12-16 已批准)。

把 quota_probe.py 试点 (试点 7.1 秒) 做成服务内模块, 供协调者整合挂载:
- 复用 quota_probe 的 STEP_JS 步进脚本与 parse_quota_text 解析函数
  (import 复用, 不复制, 防漂移)。quota_probe 顶层 import 只读环境变量
  + import pw_engine/mh_proxy, playwright 在 _launch 内懒加载,
  import 本模块不起浏览器、不起线程。
- probe_one 的页面流程与 quota_probe.probe_once 同构 (launch -> goto ->
  等 WS -> 验登录态 -> STEP_JS 步进 -> 解析), 区别: 整体 45 秒上限
  (probe_once 的 goto/等 WS 各有 60 秒超时, 步进另有 45 秒);
  且不做 other_chromium_running 检查 —— 服务内由整合方传入的
  BrowserManager 串行锁保证同一时间只有一个浏览器。
- 读不到就 ok=False + 脱敏 error, 绝不猜数; 解析出的百分比还要能在
  原文案中找到对应数字 (verify), 对不上按失败处理。

快照存储 (JSON 文件, 路径环境变量 MUSEHUB_QUOTA_SNAPSHOTS_FILE,
默认 /svcdata/quota-snapshots.json):
  {"updated_at": <ISO8601 UTC 或 null>,
   "snapshots": {worker_id: {
       "worker_id": str,          # 扩展字段, 与外层 key 一致
       "weekly_pct": float|null,  # 周额度已用 %
       "extra_pct": float|null,   # 额外额度已用 % (无额外区为 null)
       "extra_left": str|null,    # 额外剩余额度原文标签, 如 "31B tokens left"
       "plan": str|null,          # 如 "Free"
       "reset_date": str|null,    # 解析出的重置日期, 可能无年份如 "-12-22"
       "fetched_at": str,         # 本次探针时间 ISO8601 UTC
       "ok": bool,
       "error": str|null,         # ok 时为 null; 失败为脱敏后的短描述
       "ms": int,                 # 扩展字段, 本次探针耗时
       "last_ok_at": str          # 扩展字段, 仅失败且有历史成功时出现
   }}}
失败快照若有历史成功记录, 会带上次成功的额度字段 (ok=False +
last_ok_at 标明), 供后台展示"上次成功值 + 本次失败"; 预警逻辑先看
ok, 带过来的旧值不会触发耗尽警告。

本模块不起线程、不做调度: 低频定时由整合方用 should_refresh 判断。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone

__all__ = [
    "DEFAULT_SNAPSHOTS_FILE", "DEFAULT_TIMEOUT_S", "DEFAULT_STALE_AFTER_S",
    "DEFAULT_REFRESH_INTERVAL_S", "EXHAUSTED_PCT",
    "snapshots_path", "empty_store", "load_snapshots", "save_snapshots",
    "update_snapshots", "probe_one", "run_all", "quota_warning",
    "sort_by_weekly", "distribution", "should_refresh",
]

DEFAULT_SNAPSHOTS_FILE = "/svcdata/quota-snapshots.json"
DEFAULT_TIMEOUT_S = 45.0            # 单人探针整体上限
DEFAULT_STALE_AFTER_S = 6 * 3600    # 快照过期阈值
DEFAULT_REFRESH_INTERVAL_S = 6 * 3600  # 建议刷新间隔
EXHAUSTED_PCT = 99.0                # 视为耗尽的已用百分比


# ---------- 时间 ----------
def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _to_epoch(value) -> float | None:
    """epoch float / ISO8601 字符串 / datetime -> epoch; 解析不了 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


# ---------- 快照存储 ----------
def snapshots_path(path: str | None = None) -> str:
    return path or os.environ.get(
        "MUSEHUB_QUOTA_SNAPSHOTS_FILE", DEFAULT_SNAPSHOTS_FILE)


def empty_store() -> dict:
    return {"updated_at": None, "snapshots": {}}


def load_snapshots(path: str | None = None) -> dict:
    """读快照文件。文件不存在/损坏/结构不对一律返回空结构, 不抛错。"""
    try:
        with open(snapshots_path(path), encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return empty_store()
    if not isinstance(obj, dict) or not isinstance(obj.get("snapshots"), dict):
        return empty_store()
    snaps = {str(k): v for k, v in obj["snapshots"].items()
             if isinstance(v, dict)}
    updated = obj.get("updated_at")
    return {"updated_at": updated if isinstance(updated, str) else None,
            "snapshots": snaps}


def save_snapshots(store: dict, path: str | None = None,
                   now: float | None = None) -> str:
    """原子写: 同目录临时文件 + fsync + rename。返回实际路径。"""
    target = snapshots_path(path)
    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)
    out = {"updated_at": store.get("updated_at") or _iso(
               now if now is not None else time.time()),
           "snapshots": store.get("snapshots") or {}}
    fd, tmp = tempfile.mkstemp(prefix=".quota-snapshots-", suffix=".tmp",
                               dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def update_snapshots(new_snapshots: dict, path: str | None = None,
                     now: float | None = None) -> dict:
    """把若干人的新快照合并进现有存储并落盘, 返回合并后的 store。"""
    store = load_snapshots(path)
    for wid, snap in (new_snapshots or {}).items():
        if isinstance(snap, dict):
            store["snapshots"][str(wid)] = snap
    store["updated_at"] = _iso(now if now is not None else time.time())
    save_snapshots(store, path, now=now)
    return store


# ---------- 错误脱敏 ----------
_URL_CRED = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")
_KV_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret|cookie|authorization)\b"
    r"(\s*[:=]\s*)\S+")


def _sanitize_error(text) -> str:
    s = str(text or "").strip()
    s = _URL_CRED.sub(r"\1***@", s)
    s = _KV_SECRET.sub(r"\1\2***", s)
    return s[:300]


def _failed_snapshot(worker_id, error, fetched_epoch, ms) -> dict:
    return {"worker_id": str(worker_id), "weekly_pct": None,
            "extra_pct": None, "extra_left": None,
            "extra_left_yi": None, "plan": None,
            "reset_date": None, "fetched_at": _iso(fetched_epoch),
            "ok": False, "error": _sanitize_error(error), "ms": int(ms)}


def _carry_over_previous(new_snap: dict, prev) -> dict:
    """新快照失败但有历史成功时, 带上次成功的额度字段供展示。"""
    if new_snap.get("ok") or not isinstance(prev, dict) or not prev.get("ok"):
        return new_snap
    merged = dict(new_snap)
    for key in ("weekly_pct", "extra_pct", "extra_left",
                "extra_left_yi", "plan",
                "reset_date"):
        merged[key] = prev.get(key)
    merged["last_ok_at"] = prev.get("fetched_at")
    return merged


# ---------- 单人探针 ----------
def _default_sender_factory():
    from pw_engine import PlaywrightSender
    return PlaywrightSender(login_wait=60)


def probe_one(worker_id, profile_dir, proxy, sender_factory=None,
              timeout_s: float = DEFAULT_TIMEOUT_S,
              step_interval_s: float = 0.8,
              sleep=time.sleep, clock=time.time) -> dict:
    """探一个人, 返回 snapshot dict。任何失败都收进 ok=False, 不抛错。

    sender_factory() 须返回带 _launch/_close/_wait_ws_ready/_auth_state
    的 sender (默认 pw_engine.PlaywrightSender)。调用方须保证串行
    (持 BrowserManager 锁或经 run_all 的 lock 参数)。
    """
    t0 = clock()
    deadline = t0 + timeout_s

    def fail(error):
        return _failed_snapshot(worker_id, error, clock(),
                                (clock() - t0) * 1000)

    sender = pw = context = None
    try:
        from quota_probe import STEP_JS, parse_quota_text
        from pw_engine import SITE_URL
        sender = (sender_factory or _default_sender_factory)()
        pw, context = sender._launch(profile_dir, proxy, locale="zh-CN")
        page = context.pages[0] if context.pages else context.new_page()
        remaining_ms = max(1000, int((deadline - clock()) * 1000))
        page.goto(SITE_URL, wait_until="domcontentloaded",
                  timeout=min(60_000, remaining_ms))
        sender._wait_ws_ready(
            page, timeout=max(1.0, min(60.0, deadline - clock())))
        st = sender._auth_state(page) or {}
        if st.get("has_login_form") or not st.get("authenticated"):
            return fail("session_expired: 页面未登进应用"
                        " (登录表单或未认证), 停下不绕过")
        text = None
        last_detail = None
        while clock() < deadline:
            raw = page.evaluate(STEP_JS)
            step = json.loads(raw) if isinstance(raw, str) else {}
            if step.get("state") == "ready" and step.get("text"):
                text = step["text"]
                break
            last_detail = step.get("detail") or step.get("state")
            sleep(step_interval_s)
        if text is None:
            return fail(f"probe_timeout: {timeout_s:g}s 内没读到用量文案"
                        f" (last={last_detail})")
        parsed = parse_quota_text(text)
        if parsed is None or parsed.get("weekly_used_pct") is None:
            return fail("parse_failed: 读到对话框文案但解析不出周额度")
        # 对照校验: 解析出的百分比须能在原文案中找到对应数字, 绝不猜数
        for v in (parsed["weekly_used_pct"], parsed["topup_used_pct"]):
            if v is not None and ("%g" % v) not in text:
                return fail("verify_failed: 解析百分比在原文案中找不到")
        return {"worker_id": str(worker_id),
                "weekly_pct": parsed["weekly_used_pct"],
                "extra_pct": parsed["topup_used_pct"],
                "extra_left": parsed["topup_left_label"],
                "extra_left_yi": parsed.get("topup_left_yi"),
                "plan": parsed["plan"],
                "reset_date": parsed["reset_date"],
                "fetched_at": _iso(clock()), "ok": True, "error": None,
                "ms": int((clock() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001 - 失败收进快照, 不中断整轮
        return fail(f"{type(e).__name__}: {e}")
    finally:
        if context is not None and sender is not None:
            try:
                sender._close(pw, context)
            except Exception:  # noqa: BLE001
                pass


# ---------- 批量 ----------
def _normalize_target(target):
    """target: dict{worker_id|id, profile_dir, proxy} 或三元组。"""
    if isinstance(target, dict):
        wid = target.get("worker_id", target.get("id"))
        if wid is None or not target.get("profile_dir"):
            return None
        return str(wid), target["profile_dir"], target.get("proxy")
    if isinstance(target, (tuple, list)) and len(target) == 3:
        wid, profile_dir, proxy = target
        if wid is None or not profile_dir:
            return None
        return str(wid), profile_dir, proxy
    return None


def _acquire(lock, timeout_s):
    """返回 release 函数; 拿不到锁返回 None。lock=None 表示不加锁。"""
    if lock is None:
        return lambda: None
    if hasattr(lock, "acquire") and hasattr(lock, "release"):
        if timeout_s is None:
            got = lock.acquire()
        else:
            got = lock.acquire(timeout=timeout_s)
        if got is False:
            return None
        return lock.release
    if hasattr(lock, "__enter__") and hasattr(lock, "__exit__"):
        lock.__enter__()
        return lambda: lock.__exit__(None, None, None)
    raise TypeError("lock 须为 None / acquire+release / 上下文管理器")


def run_all(targets, lock=None, sender_factory=None, snapshots_file=None,
            timeout_s: float = DEFAULT_TIMEOUT_S, gap_s: float = 2.0,
            lock_timeout_s: float | None = None, probe_fn=None,
            save: bool = True, sleep=time.sleep, clock=time.time) -> dict:
    """串行逐个探 targets, 整轮结束合并写快照, 返回汇总 dict。

    lock: BrowserManager 串行锁 (threading.Lock) 或上下文管理器;
    每人探针期间单独持锁, 人与人之间 gap_s 间隔在锁外, 派单可插队。
    注意: 若整合方已在外层持有同一把锁, 这里传 lock=None,
    否则 threading.Lock 不可重入会死锁。
    单人失败 (含 probe_fn 抛错/拿不到锁) 不中断整轮。
    """
    started = clock()
    store = load_snapshots(snapshots_file)
    results: dict[str, dict] = {}
    skipped = 0
    normalized = []
    for target in targets or []:
        item = _normalize_target(target)
        if item is None:
            skipped += 1
        else:
            normalized.append(item)

    for i, (wid, profile_dir, proxy) in enumerate(normalized):
        if i and gap_s > 0:
            sleep(gap_s)
        release = _acquire(lock, lock_timeout_s)
        if release is None:
            snap = _failed_snapshot(
                wid, "lock_timeout: 等浏览器串行锁超时, 本轮跳过",
                clock(), 0)
        else:
            try:
                if probe_fn is not None:
                    snap = probe_fn(wid, profile_dir, proxy)
                else:
                    snap = probe_one(wid, profile_dir, proxy,
                                     sender_factory=sender_factory,
                                     timeout_s=timeout_s,
                                     sleep=sleep, clock=clock)
            except Exception as e:  # noqa: BLE001 - 单人失败不中断整轮
                snap = _failed_snapshot(
                    wid, f"{type(e).__name__}: {e}", clock(), 0)
            finally:
                release()
        if not isinstance(snap, dict):
            snap = _failed_snapshot(wid, "probe_returned_non_dict",
                                    clock(), 0)
        snap = _carry_over_previous(snap, store["snapshots"].get(wid))
        results[wid] = snap
        store["snapshots"][wid] = snap

    finished = clock()
    store["updated_at"] = _iso(finished)
    saved, save_error = False, None
    if save:
        try:
            save_snapshots(store, snapshots_file, now=finished)
            saved = True
        except Exception as e:  # noqa: BLE001 - 落盘失败不丢本轮结果
            save_error = _sanitize_error(f"{type(e).__name__}: {e}")
    ok_count = sum(1 for s in results.values() if s.get("ok"))
    return {"started_at": _iso(started), "finished_at": _iso(finished),
            "total": len(normalized), "ok_count": ok_count,
            "fail_count": len(results) - ok_count, "skipped": skipped,
            "snapshots": results, "saved": saved, "save_error": save_error}


# ---------- 派单前预警 ----------
_LEFT_NUM = re.compile(r"(\d[\d,.]*)\s*([BMK])?", re.I)


def _extra_left_is_zero(label) -> bool:
    if not label:
        return False
    m = _LEFT_NUM.search(str(label))
    if not m:
        return False
    try:
        return float(m.group(1).replace(",", "")) == 0
    except ValueError:
        return False


def _extra_exhausted(snap: dict) -> bool:
    extra_pct = snap.get("extra_pct")
    extra_left = snap.get("extra_left")
    if extra_pct is not None and extra_pct >= EXHAUSTED_PCT:
        return True
    if _extra_left_is_zero(extra_left):
        return True
    # 无额外区 (百分比和剩余标签都没有) 视为没有额外额度可用
    return extra_pct is None and not extra_left


def quota_warning(snapshot, now=None,
                  stale_after_s: float = DEFAULT_STALE_AFTER_S):
    """派单前预警: 返回 None (可派) 或警告文案。

    三态区分: 耗尽警告 (周>=99% 且额外耗尽) / 数据过期或未知提示
    (无快照、探针失败、快照超 stale_after_s、周额度缺失) / 正常 None。
    过期/未知优先于耗尽判断 —— 旧数据不拿来下耗尽结论。
    """
    if not isinstance(snapshot, dict) or not snapshot:
        return "额度未知：尚无额度快照，建议先刷新额度再派单。"
    if not snapshot.get("ok"):
        err = snapshot.get("error") or "未知错误"
        return (f"额度未知：上次额度探针失败（{_sanitize_error(err)}），"
                "数据可能已过期，派单前建议确认。")
    fetched = _to_epoch(snapshot.get("fetched_at"))
    now_epoch = _to_epoch(now)
    if now_epoch is None:
        now_epoch = time.time()
    if fetched is None or now_epoch - fetched > stale_after_s:
        hours = stale_after_s / 3600
        return (f"额度数据过期：快照已超过 {hours:g} 小时未更新，"
                "派单前建议先刷新额度。")
    weekly = snapshot.get("weekly_pct")
    if weekly is None:
        return "额度未知：快照缺少周额度数据，派单前建议确认。"
    if weekly >= EXHAUSTED_PCT and _extra_exhausted(snapshot):
        extra_pct = snapshot.get("extra_pct")
        extra_desc = (f"额外已用 {extra_pct:g}%" if extra_pct is not None
                      else "无额外额度")
        reset = snapshot.get("reset_date")
        reset_desc = f"，重置日期 {reset}" if reset else ""
        return (f"额度耗尽警告：周额度已用 {weekly:g}%，{extra_desc}"
                f"{reset_desc}，派单可能失败。")
    return None


# ---------- 排序 / 分布 (总览骨架) ----------
def _snapshot_items(snapshots):
    """接受 {worker_id: snap} 或 [snap, ...], 统一成 [(wid, snap)]。"""
    if isinstance(snapshots, dict):
        return [(str(k), v) for k, v in snapshots.items()
                if isinstance(v, dict)]
    items = []
    for snap in snapshots or []:
        if isinstance(snap, dict):
            items.append((str(snap.get("worker_id", "")), snap))
    return items


def _effective_weekly(snap: dict):
    """参与排序/统计的周额度: 探针失败或缺失一律算 unknown, 不误导。"""
    if not snap.get("ok"):
        return None
    weekly = snap.get("weekly_pct")
    return float(weekly) if isinstance(weekly, (int, float)) else None


def sort_by_weekly(snapshots, reverse: bool = True) -> list:
    """按周额度已用 % 排序, unknown 永远排最后。返回带 worker_id 的
    snapshot 副本列表 (不改原数据)。"""
    rows = []
    for wid, snap in _snapshot_items(snapshots):
        row = dict(snap)
        row["worker_id"] = wid
        rows.append(row)
    known = [r for r in rows if _effective_weekly(r) is not None]
    unknown = [r for r in rows if _effective_weekly(r) is None]
    known.sort(key=lambda r: (_effective_weekly(r), r["worker_id"]),
               reverse=reverse)
    unknown.sort(key=lambda r: r["worker_id"])
    return known + unknown


_BUCKETS = (("lt_50", 0.0, 50.0), ("50_80", 50.0, 80.0),
            ("80_95", 80.0, 95.0), ("95_99", 95.0, 99.0),
            ("ge_99", 99.0, float("inf")))


def distribution(snapshots) -> dict:
    """额度分布统计: 分桶计数 + 已知样本均值/极值; unknown 单独计数,
    不参与均值。"""
    values = []
    unknown = 0
    for _wid, snap in _snapshot_items(snapshots):
        weekly = _effective_weekly(snap)
        if weekly is None:
            unknown += 1
        else:
            values.append(weekly)
    buckets = {name: 0 for name, _lo, _hi in _BUCKETS}
    for v in values:
        for name, lo, hi in _BUCKETS:
            if lo <= v < hi:
                buckets[name] += 1
                break
    return {"total": len(values) + unknown, "known": len(values),
            "unknown": unknown, "buckets": buckets,
            "avg_weekly_pct": (round(sum(values) / len(values), 2)
                               if values else None),
            "min_weekly_pct": min(values) if values else None,
            "max_weekly_pct": max(values) if values else None,
            "exhausted_count": buckets["ge_99"]}


# ---------- 低频定时 ----------
def should_refresh(last_run, interval_s: float = DEFAULT_REFRESH_INTERVAL_S,
                   now=None) -> bool:
    """纯函数: 距上次刷新是否已到间隔。last_run 可为 epoch/ISO/datetime,
    缺失或解析不了视为该刷新。模块本身不起线程, 由整合方调度。"""
    last = _to_epoch(last_run)
    if last is None:
        return True
    now_epoch = _to_epoch(now)
    if now_epoch is None:
        now_epoch = time.time()
    return now_epoch - last >= interval_s
