#!/usr/bin/env python3
"""musehub Web Push 系统通知。

未读新消息 -> 手机系统通知，点击直达对应会话。
- VAPID 私钥落 /svcdata/vapid-private.pem（600），不进日志/前端。
- 订阅落 /svcdata/push-subscriptions.json（600），上限 10 台，
  推送返回 404/410 的失效订阅自动删除。
- 触发只看新增：首轮建基线不补推历史；未读按成员+会话 seq
  去重，状态落 push-state.json。
- 发送走 pywebpush（Dockerfile 依赖；过渡部署装 proto-venv）。
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.parse

log = logging.getLogger("musehub.push")

DATA_DIR = os.environ.get("MUSEHUB_STORAGE_DATA_DIR", "/svcdata")
VAPID_FILE = os.environ.get(
    "MUSEHUB_VAPID_FILE", os.path.join(DATA_DIR, "vapid-private.pem"))
SUBS_FILE = os.environ.get(
    "MUSEHUB_PUSH_SUBS_FILE",
    os.path.join(DATA_DIR, "push-subscriptions.json"))
STATE_FILE = os.environ.get(
    "MUSEHUB_PUSH_STATE_FILE", os.path.join(DATA_DIR, "push-state.json"))
DIAG_FILE = os.environ.get(
    "MUSEHUB_PUSH_DIAG_FILE", os.path.join(DATA_DIR, "push-diagnostics.json"))
ACCESS_FILE = os.environ.get(
    "MUSEHUB_ACCESS_FILE", os.path.join(DATA_DIR, "access.json"))
POLL_S = float(os.environ.get("MUSEHUB_PUSH_POLL_S", 20))
MAX_SUBS = 10
# Web Push 载荷上限约 4KB (含加密开销): 发送前强制预算。
PAYLOAD_BUDGET_BYTES = 3500
SUMMARY_TAG = "musehub-summary"
_lock = threading.Lock()
_started = False
_get_workers = None


def _atomic_json(path, data):
    # 唯一 tmp: 并发写同一文件不互相踩 (旧固定 .tmp 会串话)。
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".push-",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _safe_reason(value, limit=80):
    """诊断/日志只留短原因: 去 URL/长串, 不带 endpoint/keys。"""
    text = re.sub(r"https?://\S+", "", str(value or ""))
    text = re.sub(r"[^A-Za-z0-9_.\- ]+", " ", text).strip()
    return re.sub(r"\s+", " ", text)[:limit]


def _payload_json(data):
    return json.dumps(data, ensure_ascii=False,
                      separators=(",", ":"))


def _payload_size(data):
    return len(_payload_json(data).encode("utf-8"))


def _fit_payload(data, budget=PAYLOAD_BUDGET_BYTES):
    """渐进裁剪到 UTF-8 字节预算内。保留 title/body/url/tag/
    ack_id/ack_token/total; 先裁 extra items/actions, 再裁
    body/title, 最后丢非保留 extra。返回 JSON 字符串。"""
    data = dict(data)
    if _payload_size(data) <= budget:
        return _payload_json(data)
    items = data.get("items")
    if isinstance(items, list):
        trimmed = []
        for item in items:
            if isinstance(item, dict):
                item = dict(item)
                if item.get("text"):
                    item["text"] = str(item["text"])[:40]
                if item.get("label"):
                    item["label"] = str(item["label"])[:24]
            trimmed.append(item)
        data["items"] = trimmed
        while len(data["items"]) > 1 and \
                _payload_size(data) > budget:
            data["items"].pop()
        if _payload_size(data) > budget and data["items"]:
            data["items"] = []
    if _payload_size(data) > budget:
        actions = data.get("actions")
        if isinstance(actions, list) and actions:
            data["actions"] = [
                {**a, "title": str(a.get("title") or "")[:18]}
                if isinstance(a, dict) else a
                for a in actions[:1]]
            urls = data.get("action_urls")
            if isinstance(urls, dict) and data["actions"]:
                keep = data["actions"][0].get("action") \
                    if isinstance(data["actions"][0], dict) else None
                data["action_urls"] = {
                    k: v for k, v in urls.items() if k == keep}
        if _payload_size(data) > budget:
            data.pop("actions", None)
            data.pop("action_urls", None)
    for limit in (800, 400, 200, 100, 50):
        if _payload_size(data) <= budget:
            break
        body = str(data.get("body") or "")
        if len(body) > limit:
            data["body"] = body[:limit].rstrip() + "…"
    if _payload_size(data) > budget:
        keep = {"title", "body", "url", "tag", "ack_id",
                "ack_token", "total", "require_interaction",
                "timestamp"}
        data = {k: v for k, v in data.items() if k in keep}
    # 硬裁 body/title 到预算内 (url/tag/ack/total 不动)。
    for field in ("body", "title"):
        while _payload_size(data) > budget and data.get(field):
            text = str(data[field])
            over = _payload_size(data) - budget
            cut = max(1, min(len(text), over // 2 + 1))
            data[field] = text[:-cut].rstrip()
            if data[field]:
                data[field] += "…"
                if _payload_size(data) > budget and \
                        len(data[field]) > 1:
                    data[field] = data[field][:-1]
    return _payload_json(data)


_TRANSIENT_MARKERS = (
    "ssl", "connection", "connecttimeout", "readtimeout",
    "timeout", "timed out", "eof", "broken pipe",
    "connection reset", "temporarily", "name or service",
    "network is unreachable", "remote disconnected")


def _is_transient_send_error(exc):
    """SSL/网络瞬时错误才重试。原文只做分类, 不进日志/诊断。"""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        hay = (type(cur).__name__ + " " +
               type(cur).__module__).lower()
        if any(m in hay for m in _TRANSIENT_MARKERS):
            return True
        if isinstance(cur, (ConnectionError, TimeoutError)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception:  # noqa: BLE001
        return default


def _vapid():
    """返回 (private_pem_path, public_key_b64url)。缺失则生成。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    if os.path.exists(VAPID_FILE):
        try:
            os.chmod(VAPID_FILE, 0o600)
        except OSError:
            pass
        with open(VAPID_FILE, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), None)
    else:
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        os.makedirs(DATA_DIR, exist_ok=True)
        fd = os.open(VAPID_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
    raw = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    import base64
    pub = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return VAPID_FILE, pub


def public_key():
    return _vapid()[1]


def _subs():
    data = _load_json(SUBS_FILE, [])
    return [s for s in data if isinstance(s, dict)
            and s.get("endpoint")]


def _diag_update(**values):
    with _lock:
        data = _load_json(DIAG_FILE, {})
        data.update(values)
        _atomic_json(DIAG_FILE, data)
    return data


def diagnostics():
    data = _load_json(DIAG_FILE, {})
    devices = []
    for sub in _subs():
        host = urllib.parse.urlparse(sub["endpoint"]).hostname or ""
        device = sub.get("device") or {}
        devices.append({
            "host": host,
            "updated_at": sub.get("updated_at"),
            "standalone": bool(device.get("standalone")),
            "platform": str(device.get("platform") or "")[:40],
            "browser": str(device.get("browser") or "")[:40],
        })
    return {
        "subscriptions": len(devices),
        "devices": devices,
        "last_accepted_at": data.get("last_accepted_at"),
        "last_accepted_tag": data.get("last_accepted_tag"),
        "last_ack_at": data.get("last_ack_at"),
        "last_ack_tag": data.get("last_ack_tag"),
        "last_ack_host": data.get("last_ack_host"),
        "last_failure_at": data.get("last_failure_at"),
        "last_failure_tag": data.get("last_failure_tag"),
        "last_failure_host": data.get("last_failure_host"),
        "last_failure_status": data.get("last_failure_status"),
        "last_failure_reason": data.get("last_failure_reason"),
        "last_results": data.get("last_results") or [],
    }


def _ack_token(ack_id):
    try:
        with open(VAPID_FILE, "rb") as f:
            secret = f.read()
    except Exception:  # noqa: BLE001
        secret = b"musehub-push-ack"
    return hmac.new(secret, str(ack_id).encode(),
                    hashlib.sha256).hexdigest()


def record_ack(ack_id, token, tag="", host=""):
    if not ack_id or not hmac.compare_digest(
            str(token or ""), _ack_token(ack_id)):
        return False
    host = str(host or "")[:120]
    if not re.fullmatch(r"[A-Za-z0-9.-]*", host):
        host = ""
    _diag_update(last_ack_at=time.time(),
                 last_ack_tag=str(tag or "")[:80],
                 last_ack_host=host)
    log.info("webpush ack tag=%s host=%s", str(tag or "")[:80], host)
    return True


def _vapid_subject():
    """Apple 拒绝 mailto:...@localhost（403 BadJwtToken）。

    优先显式 MUSEHUB_VAPID_SUBJECT；否则用已配置公网地址的域名拼
    mailto:admin@<host>。py_vapid 只接受 mailto 形式。
    """
    configured = os.environ.get("MUSEHUB_VAPID_SUBJECT", "").strip()
    if configured.startswith("mailto:") and "@" in configured \
            and not configured.endswith("@localhost"):
        return configured
    public_url = ""
    try:
        public_url = str(_load_json(ACCESS_FILE, {}).get(
            "public_url") or "")
    except Exception:  # noqa: BLE001
        public_url = ""
    if not public_url:
        public_url = os.environ.get("MUSEHUB_PUBLIC_URL", "")
    host = urllib.parse.urlparse(public_url).hostname or ""
    if host and host != "localhost" and "." in host:
        return f"mailto:admin@{host}"
    return "mailto:admin@example.com"


def _push_topic(tag):
    """Apple 对 Topic 做 base64url 长度校验，短标签如 push-test
    （9 字符）会被 400 BadWebPushTopic 拒绝。统一哈希成稳定的
    32 字符 base64url，同类通知仍可折叠。"""
    digest = hashlib.sha256(str(tag or "musehub").encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")[:32]


def subscribe(sub, device=None):
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        raise ValueError("bad subscription")
    endpoint = str(sub["endpoint"])
    if not endpoint.startswith("https://"):
        raise ValueError("bad endpoint")
    keys = sub.get("keys") or {}
    if not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("bad subscription keys")
    device = device if isinstance(device, dict) else {}
    clean = {"endpoint": endpoint,
             "keys": {"p256dh": str(keys["p256dh"]),
                      "auth": str(keys["auth"])},
             "device": {
                 "standalone": bool(device.get("standalone")),
                 "platform": str(device.get("platform") or "")[:40],
                 "browser": str(device.get("browser") or "")[:40],
             },
             "updated_at": time.time()}
    with _lock:
        subs = [s for s in _subs() if s["endpoint"] != endpoint]
        subs.append(clean)
        subs = subs[-MAX_SUBS:]
        _atomic_json(SUBS_FILE, subs)
    return {"ok": True, "subscriptions": len(subs)}


def unsubscribe(endpoint):
    with _lock:
        subs = [s for s in _subs()
                if s["endpoint"] != str(endpoint or "")]
        _atomic_json(SUBS_FILE, subs)
    return {"ok": True, "subscriptions": len(subs)}


def send_push(title, body, url, tag, extra=None):
    """推给全部订阅设备；失效订阅自动清理。返回成功数。

    发送前载荷强制裁到 PAYLOAD_BUDGET_BYTES; SSL/网络瞬时
    错误重试一次; 日志/诊断不含 endpoint 全文、keys、
    ack_token 与 traceback, 只记 host/status/脱敏短原因。"""
    subs = _subs()
    if not subs:
        return 0
    try:
        from pywebpush import WebPushException, webpush
    except Exception:  # noqa: BLE001
        log.warning("pywebpush unavailable, push skipped")
        return 0
    private_path, _ = _vapid()
    topic = _push_topic(tag)
    subject = _vapid_subject()
    ok = 0
    dead = set()
    results = []

    def _record_failure(host, code, reason):
        reason = _safe_reason(reason)
        results.append({"host": host, "ok": False,
                        "status": code, "reason": reason})
        _diag_update(last_failure_at=time.time(),
                     last_failure_tag=str(tag or "")[:80],
                     last_failure_host=host,
                     last_failure_status=code,
                     last_failure_reason=reason)
        log.warning("webpush failed status=%s host=%s reason=%s",
                    code, host, reason)

    for sub in subs:
        host = urllib.parse.urlparse(sub["endpoint"]).hostname or ""
        ack_id = secrets.token_urlsafe(18)
        payload_data = {
            "title": title, "body": body, "url": url, "tag": tag,
            "ack_id": ack_id, "ack_token": _ack_token(ack_id),
            "require_interaction": str(tag) == "push-test",
            "timestamp": int(time.time() * 1000),
        }
        if isinstance(extra, dict):
            payload_data.update(extra)
            # extra 不得覆盖核心/回执字段。
            payload_data.update({
                "title": title, "body": body, "url": url,
                "tag": tag, "ack_id": ack_id,
                "ack_token": _ack_token(ack_id)})
        payload = _fit_payload(payload_data)
        for attempt in (1, 2):
            try:
                resp = webpush(
                    subscription_info={
                        "endpoint": sub["endpoint"],
                        "keys": sub["keys"]},
                    data=payload,
                    vapid_private_key=private_path,
                    vapid_claims={"sub": subject},
                    ttl=3600,
                    # 高优先级 + Topic: 离线时同类只保留最新
                    # 一条, 尽量避免安卓 Doze/厂商省电把通知
                    # 压后或吞掉。FCM 201 只代表推送服务接受,
                    # 不代表手机已显示; 手机 SW 显示后回 ack。
                    headers={"Urgency": "high", "Topic": topic})
                status = getattr(resp, "status_code", None)
                log.info("webpush accepted status=%s host=%s",
                         status, host)
                results.append({"host": host, "ok": True,
                                "status": status, "reason": ""})
                ok += 1
                break
            except WebPushException as e:
                response = getattr(e, "response", None)
                code = getattr(response, "status_code", None)
                reason = ""
                try:
                    reason = str(json.loads(
                        getattr(response, "text", "") or "{}").get(
                            "reason") or "")
                except Exception:  # noqa: BLE001
                    reason = ""
                if attempt == 1 and code in (429, 502, 503, 504):
                    log.info("webpush transient retry host=%s "
                             "status=%s", host, code)
                    time.sleep(0.5)
                    continue
                _record_failure(host, code,
                                reason or type(e).__name__)
                if code in (404, 410):
                    dead.add(sub["endpoint"])
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 1 and _is_transient_send_error(e):
                    log.info("webpush transient retry host=%s "
                             "err=%s", host, type(e).__name__)
                    time.sleep(0.5)
                    continue
                _record_failure(host, None, type(e).__name__)
                break
    if dead:
        with _lock:
            _atomic_json(SUBS_FILE, [
                s for s in _subs() if s["endpoint"] not in dead])
    _diag_update(last_results=results,
                 last_results_at=time.time(),
                 last_results_tag=str(tag or "")[:80])
    if ok:
        _diag_update(last_accepted_at=time.time(),
                     last_accepted_tag=str(tag or "")[:80])
        log.info("webpush sent tag=%s devices=%d",
                 str(tag or "")[:80], ok)
    return ok

def _members():
    workers = {}
    try:
        if callable(_get_workers):
            workers = _get_workers() or {}
    except Exception:  # noqa: BLE001
        workers = {}
    out = []
    seen = set()
    if "leader" not in workers:
        out.append(("leader", "领队")); seen.add("leader")
    for wid, cfg in workers.items():
        wid = str(wid)
        if wid in seen:
            continue
        seen.add(wid)
        label = (cfg or {}).get("label") or (
            f"{wid}号技师" if wid.isdigit() else "成员")
        out.append((wid, str(label)))
    return out




def _chat_prefs():
    path = (os.environ.get("MUSEHUB_CHAT_PREFS_FILE")
            or os.environ.get("PMO_CHAT_PREFS_FILE")
            or os.path.join(DATA_DIR, "chat-prefs.json"))
    data = _load_json(path, {})
    return data if isinstance(data, dict) else {}


def _group_unread_items(muted):
    """群聊未读: 成员回复晚于 read_at[group:<id>] 才计。"""
    path = (os.environ.get("MUSEHUB_GROUP_CHAT_FILE")
            or os.environ.get("PMO_GROUP_CHAT_FILE")
            or os.path.join(DATA_DIR, "group-chats.json"))
    data = _load_json(path, {})
    prefs = _chat_prefs()
    read_at = prefs.get("read_at") or {}
    out = []
    for group in (data.get("groups") or []):
        if not isinstance(group, dict) or group.get("deleted"):
            continue
        gid = str(group.get("id") or "")
        if not gid:
            continue
        since = float(read_at.get("group:" + gid) or 0)
        fresh = [m for m in (group.get("messages") or [])
                 if isinstance(m, dict)
                 and m.get("kind") == "member"
                 and float(m.get("ts") or 0) > since]
        if not fresh:
            continue
        latest = fresh[-1]
        out.append({
            "kind": "group",
            "label": str(group.get("title") or "群聊"),
            "count": len(fresh),
            "seq": int(float(latest.get("ts") or 0) * 1000),
            "key": "group:" + gid,
            "text": (str(latest.get("label") or "") + "：" +
                     str(latest.get("text") or "有新消息")),
            "url": "/admin/chats?group=" +
                   urllib.parse.quote(gid),
            "muted": bool(muted.get("group:" + gid)),
        })
    return out

def _summary_payload(unread_items, latest_item=None):
    """把全部当前未读合成一张可展开通知卡。

    Android 展开通知会显示 body 的多行列表；Web Notification
    每行本身不能单独点击，所以另给最多两个直达按钮（最新一项，
    以及另一类/第二项）。卡片主体点击永远直达最新一项对应
    成员对应会话（主/旁聊）（点通知卡
    没直达对话：旧版多项时主体只进总览）。
    """
    unread_total = sum(int(i.get("count") or 0)
                       for i in unread_items)
    title = f"musehub · {unread_total} 条新消息"

    lines = []
    for item in unread_items:
        count = int(item.get("count") or 0)
        suffix = f"（{count}）" if count > 1 else ""
        lines.append(
            f"💬 {item['label']}{suffix}："
            f"{str(item.get('text') or '有新消息')[:80]}")
    shown = lines[:8]
    if len(lines) > len(shown):
        shown.append(f"还有 {len(lines) - len(shown)} 项，点开查看")
    body = "\n".join(shown) or "有新通知"

    all_items = list(unread_items)
    ordered = []
    if latest_item:
        ordered.append(latest_item)
    ordered.extend(i for i in all_items if i not in ordered)

    actions = []
    action_urls = {}
    for idx, item in enumerate(ordered[:2]):
        action = f"open-{idx}"
        label = f"看{item['label']}"[:18]
        actions.append({"action": action, "title": label})
        action_urls[action] = item["url"]

    # 主体直达最新一项；items 同序（最新在前），安卓原生壳
    # 按钮取前三项也先是最新会话，不再按成员名单顺序。
    url = ordered[0]["url"] if ordered else "/admin/chats"
    extra = {
        "items": [{
            "kind": i.get("kind"), "label": i.get("label"),
            "count": int(i.get("count") or 1),
            "text": str(i.get("text") or "")[:80],
            "url": i.get("url"),
        } for i in ordered[:12]],
        "actions": actions,
        "action_urls": action_urls,
        "total": unread_total,
        "require_interaction": False,
    }
    return title, body, url, extra


def _collect_current():
    muted = (_chat_prefs().get("muted") or {})
    unread_items = []
    try:
        from private_chat import _cache_unread, _cache_unread_target
    except Exception:  # noqa: BLE001
        _cache_unread = _cache_unread_target = None
    if _cache_unread_target:
        for wid, label in _members():
            try:
                target = _cache_unread_target(wid)
                count = _cache_unread(wid)
            except Exception:  # noqa: BLE001
                continue
            if not target or not count:
                continue
            url = "/admin/chats?worker=" + urllib.parse.quote(wid)
            if target.get("session_id"):
                url += "&session=" + urllib.parse.quote(
                    str(target["session_id"]))
            unread_items.append({
                "kind": "unread", "label": label,
                "count": int(count),
                "seq": int(target.get("seq") or 0),
                "key": f"{wid}|{target.get('session_id') or ''}",
                "text": str(target.get("text") or "有新消息"),
                "url": url,
                "muted": bool(muted.get(wid)),
            })
    unread_items.extend(_group_unread_items(muted))
    return unread_items



def poll_once(notify=True):
    """一轮新增检测。首轮只建基线。返回本轮通知数。"""
    state = _load_json(STATE_FILE, {})
    first = not state
    unread_seen = state.get("unread") or {}
    unread_items = _collect_current()
    latest_item = None
    has_new = False
    for item in unread_items:
        if item["seq"] > int(unread_seen.get(item["key"]) or 0):
            # 免打扰也推进基线, 取消免打扰不补推旧消息;
            # 未读角标仍在列表里。
            if not item.get("muted"):
                has_new = True
                if latest_item is None or item["seq"] >= int(
                        latest_item.get("seq") or 0):
                    latest_item = item
            unread_seen[item["key"]] = item["seq"]
    sent = 0
    visible = [i for i in unread_items if not i.get("muted")]
    if notify and not first and has_new and visible:
        title, body, url, extra = _summary_payload(
            visible, latest_item)
        sent = bool(send_push(title, body, url, SUMMARY_TAG,
                              extra=extra))
    _atomic_json(STATE_FILE, {
        "unread": unread_seen,
        "updated_at": time.time()})
    return sent


def register_push_admin(app, ctx):
    from fastapi import Body, Header, HTTPException
    check_session = ctx.get("check_session") if isinstance(ctx, dict) \
        else None

    def require(authorization):
        if callable(check_session) \
                and check_session(authorization) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    @app.get("/admin/api/push/config")
    def push_config(authorization: str | None = Header(default=None)):
        require(authorization)
        try:
            return {"ok": True, "public_key": public_key(),
                    **diagnostics()}
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=503,
                                detail="push unavailable") from e


    @app.post("/admin/api/push/subscribe")
    def push_subscribe(payload: dict = Body(...),
                       authorization: str | None = Header(default=None)):
        require(authorization)
        try:
            return subscribe(payload.get("subscription") or payload,
                             payload.get("device"))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/admin/api/push/unsubscribe")
    def push_unsubscribe(payload: dict = Body(...),
                         authorization: str | None = Header(default=None)):
        require(authorization)
        return unsubscribe(payload.get("endpoint"))

    @app.post("/admin/api/push/ack")
    def push_ack(payload: dict = Body(...)):
        # Service Worker 无后台 session，用每条推送的 HMAC 回执令牌鉴权；
        # 此路由不进公网白名单，只在后台入口同源可达。
        ok = record_ack(payload.get("ack_id"), payload.get("ack_token"),
                        payload.get("tag"), payload.get("host"))
        if not ok:
            raise HTTPException(status_code=401, detail="bad ack")
        return {"ok": True}

    @app.post("/admin/api/push/test")
    def push_test(authorization: str | None = Header(default=None)):
        require(authorization)
        sent = send_push("musehub 通知测试", "系统通知已开通",
                         "/admin/chats", "push-test")
        return {"ok": sent > 0, "sent": sent,
                "subscriptions": len(_subs()), **diagnostics()}


def start_background(get_workers=None):
    global _started, _get_workers
    if get_workers is not None:
        _get_workers = get_workers
    with _lock:
        if _started:
            return
        _started = True

    def _loop():
        time.sleep(20)
        while True:
            try:
                if _subs():
                    poll_once()
                else:
                    poll_once(notify=False)  # 无订阅也推进基线
            except Exception:  # noqa: BLE001
                log.warning("push poll failed")
            time.sleep(POLL_S)

    threading.Thread(target=_loop, daemon=True,
                     name="musehub-webpush").start()
