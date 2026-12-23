"""派单成果自动转发 watcher。

派单带 origin 且落技师项目旁聊时登记 watch。后台轮询该旁聊
历史，只处理派单后技师新发的附件：字节直传领队工作区，再把
sandbox 标记发回 origin 对话。origin 决定唯一落点，失败只在
origin 明确提示，绝不改发主会话或其他旁聊。

状态落 /svcdata/auto-forward-watches.json，容器重启后继续。
同一技师+项目旁聊只保留最新 watch，避免旧 origin 抢新成果；
同一 watch 内同一附件路径只转发一次，多文件逐个转发。
"""
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime

log = logging.getLogger("pmo-owner-dispatch.auto-forward")


def _item_ts(item):
    ts = item.get("ts")
    if isinstance(ts, (int, float)) and ts:
        return float(ts)
    at = str(item.get("at") or "")
    try:
        return datetime.fromisoformat(
            at.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _attachment_rel(att):
    rel = str((att or {}).get("rel_path")
              or (att or {}).get("stored_name") or "")
    rel = rel.strip().replace("\\", "/")
    if rel.startswith("sandbox://"):
        rel = rel[len("sandbox://"):]
    return rel.lstrip("/")


class AutoForwardWatcher:
    def __init__(self, *, history_fn, direct_forward_fn,
                 send_origin_fn, label_fn=None, path=None,
                 poll_s=None, ttl_s=None):
        self.history_fn = history_fn
        self.direct_forward_fn = direct_forward_fn
        self.send_origin_fn = send_origin_fn
        self.label_fn = label_fn or (lambda wid: str(wid))
        self.path = path or os.environ.get(
            "PMO_AUTO_FORWARD_FILE",
            "/svcdata/auto-forward-watches.json")
        self.poll_s = float(poll_s or os.environ.get(
            "PMO_AUTO_FORWARD_POLL_S") or 15)
        self.ttl_s = float(ttl_s or os.environ.get(
            "PMO_AUTO_FORWARD_TTL_S") or 7 * 24 * 3600)
        self._lock = threading.RLock()
        self._thread = None
        self._stop = threading.Event()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f) or {}
            if isinstance(data, dict) \
                    and isinstance(data.get("watches"), list):
                return data
        except Exception:
            pass
        return {"watches": []}

    def _save(self, data):
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @staticmethod
    def _origin_target(origin):
        if not isinstance(origin, dict):
            return None, "origin 缺失"
        surface = str(origin.get("surface") or "").strip()
        chat_id = str(origin.get("chat_id") or "").strip()
        if surface == "main":
            return {"surface": "main", "chat_id": None,
                    "label": origin.get("label")}, None
        if surface == "side_chat":
            if not chat_id:
                return None, "旁聊 origin 缺 chat_id，无法自动转发"
            return {"surface": "side_chat", "chat_id": chat_id,
                    "label": origin.get("label")}, None
        return None, "origin surface 不支持自动转发"

    def _baseline(self, worker, session_id):
        try:
            hist = self.history_fn(
                worker, sync=False, session_id=session_id) or {}
        except Exception:
            return None, []
        items = [it for it in (hist.get("messages") or [])
                 if isinstance(it, dict)]
        seqs = [int(it["seq"]) for it in items
                if isinstance(it.get("seq"), (int, float))]
        keys = []
        for it in items:
            for att in it.get("attachments") or []:
                rel = _attachment_rel(att)
                if rel:
                    keys.append(rel.lower())
        return (max(seqs) if seqs else None), sorted(set(keys))

    def register(self, worker, session_id, project, origin):
        """派单发送前登记 pending watch 并抓基线。"""
        worker = str(worker or "").strip()
        session_id = str(session_id or "").strip()
        if not worker or not session_id:
            return {"ok": False,
                    "detail": "缺技师或项目旁聊，未登记自动转发"}
        target, err = self._origin_target(origin)
        if err:
            return {"ok": False, "detail": err}
        baseline_seq, baseline_keys = self._baseline(
            worker, session_id)
        now = time.time()
        watch = {
            "id": "afw-" + uuid.uuid4().hex[:16],
            "worker": worker,
            "session_id": session_id,
            "project": str(project or "").strip(),
            "origin": target,
            "status": "pending",
            "created_at": now,
            "expires_at": now + self.ttl_s,
            "baseline_seq": baseline_seq,
            "baseline_keys": baseline_keys,
            "seen_keys": [],
            "forwarded": [],
            "failures": [],
        }
        with self._lock:
            data = self._load()
            for old in data["watches"]:
                if old.get("worker") == worker \
                        and old.get("session_id") == session_id \
                        and old.get("status") in (
                            "pending", "active"):
                    old["status"] = "superseded"
                    old["superseded_at"] = now
            data["watches"].append(watch)
            data["watches"] = [
                w for w in data["watches"]
                if float(w.get("expires_at") or 0) > now - 86400
            ][-200:]
            self._save(data)
        return {"ok": True, "watch_id": watch["id"],
                "status": "pending"}

    def activate(self, watch_id):
        with self._lock:
            data = self._load()
            for watch in data["watches"]:
                if watch.get("id") == watch_id \
                        and watch.get("status") == "pending":
                    watch["status"] = "active"
                    watch["activated_at"] = time.time()
                    self._save(data)
                    return True
        return False

    def cancel(self, watch_id, reason="dispatch_failed"):
        with self._lock:
            data = self._load()
            changed = False
            for watch in data["watches"]:
                if watch.get("id") == watch_id \
                        and watch.get("status") in (
                            "pending", "active"):
                    watch["status"] = "cancelled"
                    watch["cancel_reason"] = reason
                    changed = True
            if changed:
                self._save(data)
            return changed

    def snapshot(self):
        with self._lock:
            data = self._load()
        now = time.time()
        active = [w for w in data["watches"]
                  if w.get("status") == "active"
                  and float(w.get("expires_at") or 0) > now]
        return {"active": len(active),
                "watches": [{
                    "id": w.get("id"), "worker": w.get("worker"),
                    "project": w.get("project"),
                    "origin_surface": (w.get("origin") or {}).get(
                        "surface"),
                    "forwarded": len(w.get("forwarded") or []),
                    "failures": len(w.get("failures") or []),
                } for w in active]}

    def _origin_message(self, watch, name, dest_rel):
        # 一行提示 (owner 2026-12-18 定): 只留谁+项目+sandbox
        # 路径, 领队收到直接附该文件内联展示、一句话 (规则在
        # pmo-dispatch 技能/dispatch-rules, 不再每条带展示话术)。
        label = self.label_fn(watch["worker"])
        project = watch.get("project") or "项目"
        return f"{label}「{project}」成果已到：sandbox://{dest_rel}"

    def _notify_failure(self, watch, name, detail):
        label = self.label_fn(watch["worker"])
        project = watch.get("project") or "项目"
        text = (f"{label}「{project}」成果自动转发失败："
                f"{name}。{detail}。未改发其他会话，"
                "请到该项目旁聊查看原文件。")
        try:
            out = self.send_origin_fn(watch["origin"], text) or {}
            return bool(out.get("ok"))
        except Exception:
            log.exception("auto-forward failure notice failed "
                          "watch=%s", watch.get("id"))
            return False

    def _candidates(self, watch, items):
        created = float(watch.get("created_at") or 0)
        baseline_seq = watch.get("baseline_seq")
        baseline_keys = set(watch.get("baseline_keys") or [])
        seen = set(watch.get("seen_keys") or [])
        out = []
        for item in sorted(
                items,
                key=lambda it: float(it.get("seq") or 0)):
            if str(item.get("kind") or "") not in (
                    "worker", "assistant"):
                continue
            if item.get("incomplete") \
                    or item.get("complete") is False:
                continue
            seq = item.get("seq")
            seq = int(seq) if isinstance(
                seq, (int, float)) else None
            ts = _item_ts(item)
            if ts and ts < created - 5:
                continue
            if baseline_seq is not None and seq is not None \
                    and seq <= int(baseline_seq) and not ts:
                continue
            if baseline_seq is None and not ts:
                continue
            for att in item.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                rel = _attachment_rel(att)
                if not rel:
                    continue
                key = rel.lower()
                if key in seen:
                    continue
                if key in baseline_keys and (
                        seq is None or baseline_seq is None
                        or seq <= int(baseline_seq)):
                    continue
                name = str(att.get("name")
                           or rel.rsplit("/", 1)[-1])
                out.append({"seq": seq, "rel_path": rel,
                            "name": name, "key": key})
                seen.add(key)
        return out

    def poll_once(self, now=None):
        now = float(now or time.time())
        with self._lock:
            data = self._load()
            watches = [dict(w) for w in data["watches"]
                       if w.get("status") == "active"
                       and float(w.get("expires_at") or 0) > now]
            changed = False
            for watch in data["watches"]:
                if watch.get("status") == "active" \
                        and float(watch.get("expires_at") or 0) <= now:
                    watch["status"] = "expired"
                    changed = True
            if changed:
                self._save(data)
        results = []
        for watch in watches:
            try:
                hist = self.history_fn(
                    watch["worker"], sync=True,
                    session_id=watch["session_id"]) or {}
            except Exception as e:  # noqa: BLE001
                log.warning("auto-forward history failed "
                            "watch=%s err=%s", watch["id"], e)
                continue
            items = [it for it in (hist.get("messages") or [])
                     if isinstance(it, dict)]
            if watch.get("baseline_seq") is None:
                seqs = [int(it["seq"]) for it in items
                        if isinstance(it.get("seq"), (int, float))]
                if seqs:
                    self._update_watch(
                        watch["id"], baseline_seq=max(seqs))
                    watch["baseline_seq"] = max(seqs)
            for cand in self._candidates(watch, items):
                result = self._forward_one(watch, cand)
                results.append(result)
                watch.setdefault("seen_keys", []).append(
                    cand["key"])
        return results

    def _update_watch(self, watch_id, **fields):
        with self._lock:
            data = self._load()
            for watch in data["watches"]:
                if watch.get("id") == watch_id:
                    watch.update(fields)
                    self._save(data)
                    return watch
        return None

    def _record(self, watch_id, cand, *, ok, detail,
                dest_rel=None):
        with self._lock:
            data = self._load()
            for watch in data["watches"]:
                if watch.get("id") != watch_id:
                    continue
                seen = watch.setdefault("seen_keys", [])
                if cand["key"] not in seen:
                    seen.append(cand["key"])
                rec = {"name": cand["name"],
                       "rel_path": cand["rel_path"],
                       "seq": cand.get("seq"),
                       "at": time.time(), "detail": detail}
                if dest_rel:
                    rec["dest_rel_path"] = dest_rel
                watch.setdefault(
                    "forwarded" if ok else "failures",
                    []).append(rec)
                self._save(data)
                return

    def _forward_one(self, watch, cand):
        rel = cand["rel_path"]
        name = cand["name"]
        if not rel.startswith("workspace/") \
                or ".." in rel.split("/"):
            detail = "附件没有可直传的 workspace 路径"
            self._record(watch["id"], cand, ok=False,
                         detail=detail)
            notified = self._notify_failure(
                watch, name, detail)
            return {"watch_id": watch["id"], "ok": False,
                    "name": name, "detail": detail,
                    "notified": notified}
        try:
            out = self.direct_forward_fn(
                watch["worker"], "leader", rel, name) or {}
        except Exception as e:  # noqa: BLE001
            out = {"ok": False, "detail": str(e)}
        file_info = out.get("file") or {}
        dest_rel = str(file_info.get("rel_path") or "")
        if not out.get("ok") or not dest_rel.startswith(
                "workspace/"):
            detail = str(out.get("detail") or "直传失败")
            self._record(watch["id"], cand, ok=False,
                         detail=detail)
            notified = self._notify_failure(
                watch, name, detail)
            return {"watch_id": watch["id"], "ok": False,
                    "name": name, "detail": detail,
                    "notified": notified}
        text = self._origin_message(watch, name, dest_rel)
        try:
            sent = self.send_origin_fn(
                watch["origin"], text) or {}
        except Exception as e:  # noqa: BLE001
            sent = {"ok": False, "detail": str(e)}
        if not sent.get("ok"):
            detail = str(sent.get("detail")
                         or "origin 对话发送失败")
            self._record(watch["id"], cand, ok=False,
                         detail=detail, dest_rel=dest_rel)
            log.warning("auto-forward origin send failed "
                        "watch=%s detail=%s",
                        watch["id"], detail)
            return {"watch_id": watch["id"], "ok": False,
                    "name": name, "detail": detail,
                    "notified": False}
        self._record(watch["id"], cand, ok=True,
                     detail="forwarded", dest_rel=dest_rel)
        log.info("auto-forward ok watch=%s worker=%s file=%s",
                 watch["id"], watch["worker"], name)
        try:
            import mem_guard as _mem_guard
            _mem_guard.trim_memory("forward")
        except Exception:  # noqa: BLE001 - 回收不拖垮主流程
            pass
        return {"watch_id": watch["id"], "ok": True,
                "name": name, "dest_rel_path": dest_rel}

    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()

        def run():
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except Exception:  # noqa: BLE001
                    log.exception("auto-forward poll failed")
                self._stop.wait(max(5.0, self.poll_s))

        self._thread = threading.Thread(
            target=run, daemon=True, name="auto-forward")
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
