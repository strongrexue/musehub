#!/usr/bin/env python3
"""Meta 原生定时（面板抽屉「定时」tab）。

只保留原生定时：经协议 tasks.list 真读、tasks.pause/resume/run/
delete 真操作（参考 Mengv0320/muse-hub native_tasks），落盘缓存
先显 + 后台刷新，失败保留旧值；协议关闭/失败明示，不假装同步。
站内精准定时（自有存储/后台线程/CRUD）已删除，不再代发消息。
"""
import json
import os
import threading
import time


class ScheduledHub:
    def __init__(self, ctx=None):
        self.ctx = ctx or {}
        # 原生定时落盘缓存先显 + 后台刷新 (2026-12-17 全局盘查:
        # 旧版仅内存 20 秒, 过期/重启同步等协议必慢; 失败保留旧值)
        self._native_cache = {}  # wid->{result,fetched_at,attempt_at}
        self._native_lock = threading.Lock()
        self._native_refreshing = set()
        self._native_cache_file = os.environ.get(
            "MUSEHUB_NATIVE_SCHEDULED_CACHE_FILE",
            "/svcdata/native-scheduled-cache.json")
        try:
            with open(self._native_cache_file,
                      encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self._native_cache = {
                    str(k): v for k, v in loaded.items()
                    if isinstance(v, dict)
                    and isinstance(v.get("result"), dict)}
        except (OSError, ValueError):
            pass

    # ---------- Meta 原生定时 (参考 native_tasks) ----------
    def _proto_call(self, worker_id, route, body=None,
                    path_params=None, timeout=15):
        fetch = self.ctx.get("fetch_cookies")
        if not callable(fetch):
            raise RuntimeError("协议未接入")
        flag = self.ctx.get("protocol_enabled")
        if callable(flag) and not flag(worker_id):
            raise RuntimeError("协议已关闭")
        import proto_sidecar as ps
        workers = {}
        get_workers = self.ctx.get("get_workers")
        if callable(get_workers):
            workers = get_workers() or {}
        cfg = workers.get(str(worker_id)) or {}
        proxy = __import__("global_proxy").effective_proxy(
            cfg if isinstance(cfg, dict) else {})
        with ps.gateway_session(str(worker_id),
                                fetch_cookies=fetch, proxy=proxy,
                                enabled=True) as sess:
            if sess.err is not None:
                raise RuntimeError(
                    sess.err.get("fallback_reason")
                    or sess.err.get("status") or "协议连接失败")
            try:
                return sess.gw.call_json(
                    route, body=body, path_params=path_params,
                    timeout=timeout)
            except Exception as e:
                sess.invalidate()
                raise RuntimeError(ps.sanitize(
                    f"{type(e).__name__}: {e}", sess.secrets)) from e

    @staticmethod
    def _normalize_native(raw):
        schedules = raw.get("schedules") if isinstance(raw, dict) else []
        items = []
        for row in schedules if isinstance(schedules, list) else []:
            if not isinstance(row, dict) or row.get("is_heartbeat"):
                continue
            job_id = str(row.get("id") or "").strip()
            if not job_id:
                continue
            items.append({
                "job_id": job_id,
                "title": str(row.get("title") or job_id),
                "schedule_key": str(row.get("schedule_key") or ""),
                "mode": str(row.get("mode") or "task"),
                "enabled": bool(row.get("enabled", True)),
                "next_run_at_utc": row.get("next_run_at_utc"),
                "timezone": str(row.get("timezone")
                                or os.environ.get("TZ")
                                or "UTC"),
                "pausable": bool(row.get("pausable", True)),
            })
        return items

    def _save_native_cache(self):
        try:
            os.makedirs(os.path.dirname(self._native_cache_file),
                        exist_ok=True)
            tmp = self._native_cache_file + ".tmp"
            with self._native_lock:
                snapshot = json.loads(json.dumps(self._native_cache))
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._native_cache_file)
        except OSError:
            pass

    def _refresh_native(self, wid):
        with self._native_lock:
            if wid in self._native_refreshing:
                return
            self._native_refreshing.add(wid)
        def run():
            try:
                raw = self._proto_call(wid, "tasks.list", timeout=12)
                result = {"available": True,
                          "items": self._normalize_native(raw),
                          "error": None}
                with self._native_lock:
                    self._native_cache[wid] = {
                        "result": result,
                        "fetched_at": time.time(),
                        "attempt_at": time.time()}
            except Exception as e:  # noqa: BLE001 失败保留旧值
                with self._native_lock:
                    entry = self._native_cache.setdefault(wid, {
                        "result": {"available": False, "items": [],
                                   "error": str(e)},
                        "fetched_at": 0})
                    entry["attempt_at"] = time.time()
                    if not entry["result"].get("items"):
                        entry["result"] = {
                            "available": False, "items": [],
                            "error": str(e)}
            finally:
                self._save_native_cache()
                with self._native_lock:
                    self._native_refreshing.discard(wid)
        threading.Thread(target=run, daemon=True,
                         name=f"native-sched-{wid}").start()

    def native_items(self, worker_id, refresh=False):
        """秒回落盘旧值; 过期/强制后台刷新, refreshing 标记。"""
        wid = str(worker_id or "")
        if not wid:
            return {"available": False, "items": [],
                    "error": "缺少对象"}
        now = time.time()
        with self._native_lock:
            entry = self._native_cache.get(wid) or {}
            result = entry.get("result") or {
                "available": False, "items": [], "error": None}
            fetched = float(entry.get("fetched_at") or 0)
            attempt = float(entry.get("attempt_at") or 0)
            busy = wid in self._native_refreshing
        if (refresh or now - fetched > 60) and not busy and (
                refresh or now - attempt > 60):
            self._refresh_native(wid)
            busy = True
        out = dict(result)
        out["refreshing"] = busy
        return out

    def control_native(self, worker_id, job_id, action):
        methods = {"pause": "tasks.pause",
                   "resume": "tasks.resume",
                   "run": "tasks.run",
                   "delete": "tasks.delete"}
        if action not in methods:
            raise ValueError(f"不支持的任务操作：{action}")
        result = self._proto_call(
            worker_id, methods[action],
            path_params={"job_id": str(job_id)}, body={},
            timeout=15)
        self._refresh_native(str(worker_id))
        return {"ok": True,
                "result": result if isinstance(result, dict)
                else {"ok": True}}


def register_scheduled_admin(app, ctx):
    from fastapi import Header, HTTPException
    check_session = (ctx or {}).get("check_session")
    if not callable(check_session):
        raise ValueError("scheduled ctx requires check_session")
    hub = ScheduledHub(ctx)

    def require(authorization):
        if check_session(authorization) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    @app.get("/admin/api/scheduled")
    def scheduled_list(worker_id: str | None = None,
                       refresh: bool = False,
                       authorization: str | None = Header(default=None)):
        require(authorization)
        if not worker_id:
            meta_native = {"available": False, "items": [],
                           "error": "缺少对象"}
        else:
            meta_native = hub.native_items(worker_id,
                                           refresh=refresh)
        return {"ok": True, "meta_native": meta_native}

    @app.post("/admin/api/scheduled/native/{worker_id}/{job_id}/{action}")
    def scheduled_native_control(worker_id: str, job_id: str,
                                 action: str,
                                 authorization: str | None = Header(default=None)):
        require(authorization)
        try:
            return hub.control_native(worker_id, job_id, action)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(
                status_code=409,
                detail=f"操作 Meta 原生定时失败：{e}")

    return hub
