#!/usr/bin/env python3
"""musehub 私聊聚合视图（替代已取消的群聊频道层，owner 2026-12-16：
不要群聊，保持私聊）。

定位：后台按技师看 1 对 1 对话聚合——主对话 + 旁聊列表、未读/
最近回复，并能从后台直接私聊派发。实际发送走
协调者注入的现有通道 dispatch_fn（即 /send 背后那条），本模块
不自己发消息、不碰浏览器、不取凭证（协议旁聊列表除外，见下）。

协调者整合示例（撤群聊挂载/导航、挂本模块时照此接）：

    from private_chat import (register_private_chat_admin,
                              sessions_factory)

    hub = register_private_chat_admin(app, {
        "check_session": check_session,      # 必填, 失败抛 401
        "render_shell": render_shell,        # 可选, 缺省 admin_shell
        "get_workers": get_workers,          # 可选 {wid: cfg}
        # 私聊派发: 走现有 /send 通道。协议开关默认关 -> 浏览器
        # 主对话 (session_id 必为 None, 本模块在关时拒绝指定旁聊,
        # 防旁聊消息被静默发进主对话); 协议开 -> 可带旁聊
        # session_id 走协议。返回须如实填 channel。
        "dispatch_fn": lambda wid, msg, session_id=None: {...},
        "protocol_enabled": _proto_enabled,  # bool/可调用, 缺省 False
        # 旁聊列表来源（二选一，都可选）:
        "sessions_provider": sessions_factory(
            fetch_cookies=<BrowserManager 串行锁内现取 Cookie>,
            get_workers=get_workers,          # 取该技师 proxy
            enabled_flag=<None 读 PMO_PROTO_SIDECAR / bool / callable>),
        # 或直接给 "fetch_cookies": ... (+ gateway_factory /
        # enabled_flag)，本模块现造 sessions_factory，效果同上。
        "private_chat_file": None,             # 可选, 覆盖日志路径
    })
    # 成员回复回流（旁聊回复到达时由协调者调用，计未读）:
    hub.record_reply(worker_id, text, session_id=None)
    # 老板在后台看过后清未读（可选，页面暂不自动清）:
    hub.mark_read(worker_id)

公网白名单：/admin/chats 与 /admin/api/chats* 与其它后台路径
同口径，外网仍须 404。

聚合口径 worker_conversations(worker_id, ctx)：
  {worker_id, label,
   main: {session_id: None, title: "主对话", last_reply, last_at,
          unread},
   side_chats: [{session_id, title, last_at, unread, archived,
                 last_reply}],
   unread_total, last_reply, last_at,   # 顶层摘要（左侧列表用）
   side_chats_status, protocol_enabled, dispatch_mode,
   dispatch_mode_label, errors: {...}}
- 旁聊列表只来自 sessions_provider（协议 sessions.list 防御
  解析）；未注入/协议关 -> side_chats=[]、side_chats_status=
  "disabled"，只显主对话占位，不取凭证、不连技师。
- 最近回复/未读来自协议历史与本模块私聊日志的回流回复。协议 sessions.list 若带主对话条目，其 unread 与本地
  计算取较大者（同一回复可能两边都有，避免重复计数）。
- 任一 provider 缺失/抛错/形状不对都降级：该源为空、errors 里
  记脱敏原因，聚合绝不抛错拖垮页面。

私聊日志：JSON 文件 env PMO_PRIVATE_CHAT_FILE，默认
/svcdata/private-chat-log.json。发送记录 + 回流回复，文本脱敏
截断（4000 字），原子写（同目录 tmp + fsync + rename）+ 600
权限 + 同路径进程内线程锁，全局保留最近 5000 条。发送先落
dispatching 记录再锁外派发（浏览器慢路径不持锁），派发完回写
结果；idempotency_key 同技师同 key 同文同目标返回已有记录、
不重复派发，同 key 异文/异目标抛 IdempotencyConflict（API
409）。日志损坏/不可写时发送在派发前报错，绝不发无记录的
消息。dispatch_fn 缺失/失败/抛错都落一条 failed 记录并返回
ok=False，不抛给页面。
"""
# 注: 不用 from __future__ import annotations——FastAPI 要靠运行时
# 注解对象识别 Request/Body 参数（同 channel_hub 的教训）。
import copy
import hashlib
import hmac
import inspect
import json
import logging
import os
import queue
import re
import secrets
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
except Exception:  # noqa: BLE001 - 无 tzdata/时区名无效时退 UTC
    _TZ = timezone.utc

log = logging.getLogger("musehub.private_chat")

# 私聊媒体流式票据 (老板 2026-12-21): video 不能带 Bearer,
# 旧版整包下载 blob 才播放; 改短期 HMAC 票据直连
# FileResponse Range 流式, 票据只认该成员该文件。
_CHAT_TICKET_TTL = 6 * 3600
_CHAT_TICKET_SECRET = None


def _chat_ticket_secret():
    global _CHAT_TICKET_SECRET
    if _CHAT_TICKET_SECRET:
        return _CHAT_TICKET_SECRET
    path = os.environ.get(
        "PMO_CHAT_TICKET_SECRET_FILE",
        "/svcdata/chat-ticket-secret.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            _CHAT_TICKET_SECRET = value
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except FileExistsError:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip() or value
        except OSError:
            pass
    except OSError:
        pass
    _CHAT_TICKET_SECRET = value
    return value


def make_chat_file_ticket(wid, name, ttl=_CHAT_TICKET_TTL,
                          now=None):
    exp = int((time.time() if now is None else now) + ttl)
    sig = hmac.new(_chat_ticket_secret().encode(),
                   f"chat-file\n{wid}\n{name}\n{exp}".encode(),
                   hashlib.sha256).hexdigest()
    return f"v1.{exp}.{sig}", exp


def verify_chat_file_ticket(wid, name, ticket, now=None):
    parts = str(ticket or "").split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    expected = hmac.new(_chat_ticket_secret().encode(),
                        f"chat-file\n{wid}\n{name}\n{exp}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[2]):
        return False
    return exp > (time.time() if now is None else now)

# ---------- 协议后台刷新串行队列 (owner 2026-12-16 19:35) ----------
# 节点恢复后旁聊没自动恢复的根源: 摘要不触发后台刷新、前端
# 重试约 1 分钟封顶、后端无定时补齐, 只有逐个打开详情才拉,
# 而每人现取 Cookie 要 35-50s 且走浏览器串行锁。所有后台
# 刷新 (旁聊/历史) 进一条全局串行队列: 同 key 去重、一次只
# 跑一个, 不 pile-up 占串行锁; 摘要打开与定时后台刷新负责入队。
_REFRESH_LOCK = threading.Lock()
_REFRESH_QUEUE = []
_REFRESH_KEYS = set()
_REFRESH_EVENT = threading.Event()
_REFRESH_THREADS = []
_REFRESH_SEQ = [0]


def _enqueue_proto_refresh(key, fn, front=False, priority=0):
    """入队后台刷新; 同 key 已在队/在跑返回 False。
    front=True 当前打开会话最高优先; 跨成员未读探针
    priority=1, 后台刷新/预热 priority=-1。旧 FIFO 让领队
    旁聊探针排在全队主/旁刷新后, 实测一轮 10.5 秒才
    落缓存弹提示 (owner 2026-12-17 约 10 秒)。"""
    with _REFRESH_LOCK:
        if key in _REFRESH_KEYS:
            return False
        _REFRESH_KEYS.add(key)
        prio = 2 if front else int(priority)
        _REFRESH_SEQ[0] += 1
        item = (key, fn, prio, _REFRESH_SEQ[0])
        pos = next((i for i, old in enumerate(_REFRESH_QUEUE)
                    if old[2] < prio), len(_REFRESH_QUEUE))
        _REFRESH_QUEUE.insert(pos, item)
        # 后台增量 6 并发: 单串行队列全队主旁排队太久;
        # 同 key 去重不变, 同成员协议会话由优先级锁限流。
        alive = [t for t in _REFRESH_THREADS if t.is_alive()]
        while len(alive) < 6:
            t = threading.Thread(
                target=_proto_refresh_loop, daemon=True,
                name="proto-refresh-queue")
            t.start()
            alive.append(t)
        _REFRESH_THREADS[:] = alive
    _REFRESH_EVENT.set()
    return True


def _refresh_queue_depth():
    with _REFRESH_LOCK:
        return len(_REFRESH_QUEUE), len(_REFRESH_KEYS)


def _proto_refresh_loop():
    while True:
        _REFRESH_EVENT.wait()
        while True:
            with _REFRESH_LOCK:
                if not _REFRESH_QUEUE:
                    _REFRESH_EVENT.clear()
                    break
                key, fn = _REFRESH_QUEUE.pop(0)[:2]
            try:
                fn()
            except Exception:  # noqa: BLE001 - 后台刷新绝不拖垮服务
                log.exception("proto refresh failed key=%s", key)
            finally:
                with _REFRESH_LOCK:
                    _REFRESH_KEYS.discard(key)


__all__ = [
    "DEFAULT_PRIVATE_CHAT_FILE", "ENV_FILE", "ENV_SWITCH",
    "WORKER_ORDER", "PRIVATE_CHAT_ROUTES", "PrivateChatError",
    "IdempotencyConflict", "PrivateChatStoreError",
    "private_chat_path", "sanitize_text", "parse_sessions",
    "sessions_factory", "history_factory", "worker_conversations",
    "all_worker_conversations", "send_private",
    "send_private_async", "send_status",
    "reconcile_send_records", "record_reply",
    "mark_read", "list_private_log", "clear_private_log",
    "PrivateChatHub",
    "register_private_chat_admin",
]

DEFAULT_PRIVATE_CHAT_FILE = "/svcdata/private-chat-log.json"
ENV_FILE = "PMO_PRIVATE_CHAT_FILE"
ENV_SWITCH = "PMO_PROTO_SIDECAR"

# 成员排序以配置顺序为准, 不预置任何成员。
WORKER_ORDER = ()

MAX_RECORDS = 5000
_TEXT_STORE_MAX = 4000
# 历史正文上限: 4000 会把长回复真截断 (2026-12-18 私聊截断)。
_HISTORY_TEXT_MAX = 20000
_TEXT_INPUT_MAX = 20000
_SUMMARY_MAX = 300
_DETAIL_MAX = 500
_TITLE_MAX = 200
_IDEM_MAX = 128

PRIVATE_CHAT_ROUTES = (
    "GET /admin/chats",
    "GET /admin/api/chats",
    "GET /admin/api/chats/prefs",
    "POST /admin/api/chats/prefs",
    "POST /admin/api/chats/{worker_id}/mark-read",
    "POST /admin/api/chats/{worker_id}/forward-file",
    "GET /admin/api/chats/{worker_id}",
    "POST /admin/api/chats/{worker_id}/send",
    "GET /admin/api/chats/{worker_id}/send-status",
    "POST /admin/api/chats/{worker_id}/upload",
    "POST /admin/api/chats/{worker_id}/clear-log",
    "POST /admin/api/chats/{worker_id}/rename-session",
    "POST /admin/api/chats/{worker_id}/archive-session",
)

# 私聊附件真上传（owner 2026-12-16 composer 工具栏「文件」）：
# 后台鉴权后落 服务器 交付目录 <label>/inbox-<ts>-<name>，技师用
# 现有取文件通道 /files/<wid>/<stored_name> 取；单文件上限 100MB。
CHAT_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
ENV_DELIVERIES_DIR = "DELIVERIES_DIR"
DEFAULT_DELIVERIES_DIR = "/deliveries"
# 未发送附件清理 (owner 2026-12-17): 选文件即上传落盘, 没点
# 发送就成孤儿。上传登记待发送表, 发送成功销账, 超过 TTL
# 未发送自动删文件+销账。全局: 领队/全队/新增成员同口径。
ENV_CHAT_UPLOAD_PENDING_FILE = "PMO_CHAT_UPLOAD_PENDING_FILE"
DEFAULT_CHAT_UPLOAD_PENDING_FILE = "/svcdata/chat-upload-pending.json"
CHAT_UPLOAD_PENDING_TTL_S = 24 * 3600
_pending_lock = threading.Lock()

_DISABLED_MSG = ("协议已关闭：旁聊列表暂不可见，"
                 "私聊走浏览器主对话。")

# 旁聊本地别名（owner 2026-12-16 改名）：协议 session.rename
# 真改官方名优先；失败才落本地别名并明示 title_source=local。
ENV_ALIAS_FILE = "PMO_SIDE_CHAT_ALIAS_FILE"
DEFAULT_ALIAS_FILE = "/svcdata/side-chat-aliases.json"
_alias_lock = threading.Lock()


def _alias_path(ctx=None):
    override = _ctx_get(ctx, "side_chat_alias_file") if ctx else None
    return (override or os.environ.get(ENV_ALIAS_FILE)
            or DEFAULT_ALIAS_FILE)


def _load_aliases(ctx=None):
    try:
        with open(_alias_path(ctx), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 无文件/损坏按无别名
        return {}


def _save_alias(wid, session_id, title, ctx=None):
    """title 空=删别名（官方改名成功后清）。原子写 600。"""
    path = _alias_path(ctx)
    with _alias_lock:
        data = _load_aliases(ctx)
        bucket = data.get(str(wid))
        if not isinstance(bucket, dict):
            bucket = {}
        if title:
            bucket[str(session_id)] = title
        else:
            bucket.pop(str(session_id), None)
        data[str(wid)] = bucket
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".alias-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _is_group_session(wid, session_id):
    """该旁聊是否为某群聊的成员专用旁聊 (按群登记核对,
    不靠标题, 改名也拦得住)。读不到登记按否处理, 前端
    另按「群聊：」标题隐藏入口双保险。"""
    path = (os.environ.get("MUSEHUB_GROUP_CHAT_FILE")
            or os.environ.get("PMO_GROUP_CHAT_FILE")
            or "/svcdata/group-chats.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return False
    for g in (data.get("groups") or []):
        if g.get("deleted"):
            continue
        sess = (g.get("sessions") or {}).get(str(wid)) or {}
        if (sess.get("session_id") == session_id
                and not sess.get("archived")):
            return True
    return False


def _apply_aliases(wid, side, ctx=None):
    aliases = _load_aliases(ctx).get(str(wid)) or {}
    for entry in side or []:
        alias = aliases.get(str(entry.get("session_id") or ""))
        if alias:
            entry["official_title"] = entry.get("title")
            entry["title"] = alias
            entry["title_source"] = "local"
        else:
            entry.setdefault("title_source", "official")
    return side


_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")

_SECRET_RES = (
    (re.compile(r"hatch_sess=[^;\s\"']+"), "hatch_sess=[redacted]"),
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s\"']+@"),
     r"\1[redacted]@"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token"
                r"|upload[_-]?key|send[_-]?key|auth_token|token|password"
                r"|passwd|secret|cookie|authorization)(\s*[:=]\s*)\S+"),
     r"\1\2[redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "[redacted]"),
)

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class PrivateChatError(Exception):
    """私聊层通用错误。"""


class IdempotencyConflict(PrivateChatError, ValueError):
    """同技师同 idempotency_key 但文本/目标不一致（API 映射 409）。"""


class PrivateChatStoreError(PrivateChatError):
    """私聊日志损坏/不可写（API 映射 500）；损坏时不覆盖原文件。"""


# ---------- 基础小工具 ----------
def _now_iso() -> str:
    return datetime.now(_TZ).isoformat(timespec="seconds")


def sanitize_text(text, max_len=_TEXT_STORE_MAX) -> str:
    """脱敏 + 截断。None -> ''；非 str 先 str()。"""
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    for rx, repl in _SECRET_RES:
        s = rx.sub(repl, s)
    s = s.strip()
    if max_len and len(s) > max_len:
        s = s[:max_len].rstrip() + "…[截断]"
    return s


def _sanitize_error(text) -> str:
    return sanitize_text(text, _DETAIL_MAX) or "unknown error"


def _lock_for(path: str) -> threading.RLock:
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def private_chat_path(path=None) -> str:
    return path or os.environ.get(ENV_FILE, DEFAULT_PRIVATE_CHAT_FILE)


def _sort_key(wid: str):
    """通用排序: 领队最前, 数字 id 按数值升序, 其余按字典序。"""
    wid = str(wid)
    if wid in WORKER_ORDER:
        return (0, WORKER_ORDER.index(wid), "")
    if wid == "leader":
        return (0, -1, "")
    if wid.isdigit():
        return (1, int(wid), "")
    return (2, 0, wid)


def _to_int(value, default=0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _first_str(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return ""


def _norm_ts(value):
    """时间戳归一 -> ISO 字符串或 None。接受 ISO 串 / epoch 秒/毫秒。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e12:      # 毫秒
            ts /= 1000.0
        if ts <= 0:
            return None
        try:
            return datetime.fromtimestamp(ts, _TZ).isoformat(
                timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if re.fullmatch(r"\d{9,13}(\.\d+)?", s):  # epoch 秒/毫秒数字串
        return _norm_ts(float(s))
    return s or None


def _ts_sort(value) -> float:
    """ISO/epoch -> 可排序 epoch 秒；解析不了返回 0（排最后）。"""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        return ts / 1000.0 if ts > 1e12 else ts
    s = str(value).strip()
    if not s:
        return 0.0
    if re.fullmatch(r"\d{9,13}(\.\d+)?", s):
        ts = float(s)
        return ts / 1000.0 if ts > 1e12 else ts
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_TZ)
    return dt.timestamp()


def _resolve_enabled(enabled_flag, worker_id=None) -> bool:
    """协议开关求值：callable 调它 / None 读 env / 其余取 bool。
    求值抛错按关处理（默认关纪律）。"""
    try:
        if callable(enabled_flag):
            try:
                return bool(enabled_flag(worker_id))
            except TypeError:
                return bool(enabled_flag())
        if enabled_flag is None:
            return (ENV_SWITCH not in os.environ
                or os.environ.get(ENV_SWITCH, "").strip() == "1")  # 正式默认开
        return bool(enabled_flag)
    except Exception:  # noqa: BLE001
        return False


# ---------- ctx 注入（dict / 对象两种形状） ----------
def _ctx_get(ctx, key, default=None):
    if ctx is None:
        return default
    if isinstance(ctx, dict):
        return ctx.get(key, default)
    return getattr(ctx, key, default)


def _ctx_has(ctx, key) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, dict):
        return key in ctx
    return hasattr(ctx, key)


def _ctx_first(ctx, keys, default=None):
    for key in keys:
        value = _ctx_get(ctx, key)
        if value is not None:
            return value
    return default


def _call_provider(provider, *args):
    """按 provider 实际位置参数个数调用（兼容少参签名）。"""
    try:
        params = list(inspect.signature(provider).parameters.values())
        var = any(p.kind == p.VAR_POSITIONAL for p in params)
        if not var:
            positional = [p for p in params if p.kind in (
                p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            args = args[:len(positional)]
    except (TypeError, ValueError):
        pass
    return provider(*args)


# ---------- workers 归一 ----------
def _normalize_workers(workers) -> dict:
    """各种 workers 形状 -> {wid: cfg}，保留账号成员元数据。"""
    out = {}
    keys = ("member_id", "account_id", "is_leader", "status", "quota",
            "capabilities", "quota_tier", "position",
            "responsibilities", "personality", "notes", "proxy",
            "session_present")
    if isinstance(workers, dict):
        items = workers.items()
    elif isinstance(workers, (list, tuple)):
        items = []
        for item in workers:
            if isinstance(item, dict):
                wid = _first_str(item.get("id"), item.get("worker_id"))
                items.append((wid, item))
            else:
                items.append((str(item).strip(), None))
    else:
        items = []
    for wid, cfg in items:
        wid = str(wid or "").strip()
        if not wid:
            continue
        meta = {}
        if isinstance(cfg, dict):
            label = _first_str(cfg.get("label"), cfg.get("name"))
            for key in keys:
                if key in cfg:
                    meta[key] = copy.deepcopy(cfg[key])
            meta["is_leader"] = bool(
                cfg.get("is_leader") or wid == "leader")
            meta["dispatch_enabled"] = bool(cfg.get(
                "dispatch_enabled", not meta["is_leader"]))
        elif cfg:
            label = str(cfg).strip()
        else:
            label = ""
        out[wid] = {"label": label or wid, **meta}
    return out

def _workers_from_ctx(ctx):
    """返回 (workers_map, injected, error)。

    get_workers 未注入 -> 空成员表（injected=False）；
    注入了以注入为准（哪怕为空，injected=True）；注入抛错 ->
    空表 + error（降级不拖垮页面）。"""
    get_workers = _ctx_get(ctx, "get_workers")
    if not callable(get_workers):
        static = _ctx_get(ctx, "workers")
        if static is not None:
            return _normalize_workers(static), True, None
        return {}, False, None
    try:
        return _normalize_workers(get_workers()), True, None
    except Exception as e:  # noqa: BLE001
        return {}, False, _sanitize_error(f"get_workers failed: {e}")


def _worker_label(workers, wid) -> str:
    cfg = (workers or {}).get(str(wid)) or {}
    return cfg.get("label") or str(wid)


def _protocol_flag(ctx):
    """ctx 里的协议开关原始值（未注入返回 False——默认关；
    注意与 sessions_factory 的 None=读 env 不同：后台 UI 明示
    以协调者注入为准，没注入就按关展示、禁指定旁聊）。"""
    for key in ("protocol_enabled", "enabled_flag", "proto_enabled",
                "enabled"):
        if _ctx_has(ctx, key):
            return _ctx_get(ctx, key)
    return False


def _dispatch_mode(ctx, worker_id=None) -> dict:
    enabled = _resolve_enabled(_protocol_flag(ctx), worker_id)
    return {
        "protocol_enabled": enabled,
        "dispatch_mode": "proto" if enabled else "browser",
        "dispatch_mode_label": (
            "协议已开启：可指定旁聊发送，主对话也可发"
            if enabled else
            "协议已手动关闭：私聊走浏览器主对话，"
            "旁聊不可见、不可指定"),
        "dispatch_configured": callable(_ctx_get(ctx, "dispatch_fn")),
    }


# ---------- 旁聊列表解析（防御多形状） ----------
def _session_items(raw):
    """sessions.list 各种返回形状 -> 条目列表；认不出返回 None。"""
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if isinstance(raw, dict):
        for key in ("side_chats", "sessions", "chats", "conversations",
                    "items", "results", "list"):
            if isinstance(raw.get(key), (list, tuple)):
                return list(raw[key])
        for key in ("data", "result"):
            nested = raw.get(key)
            if isinstance(nested, (list, tuple, dict)):
                items = _session_items(nested)
                if items is not None:
                    return items
        if raw.get("session_id") or raw.get("id") or raw.get("title"):
            return [raw]
    return None


def _entry_text(value) -> str:
    if isinstance(value, dict):
        return _first_str(value.get("text"), value.get("content"),
                          value.get("display_text"), value.get("preview"))
    return _first_str(value)


def _is_main_entry(item, session_id, title) -> bool:
    if item.get("is_main") or item.get("main") is True \
            or item.get("is_primary"):
        return True
    kind = _first_str(item.get("kind"), item.get("type"),
                      item.get("session_type")).lower()
    if kind in ("main", "primary", "default"):
        return True
    if session_id in (None, "", "main", "primary", "default"):
        return True
    return title == "主对话"


def _parse_sessions_full(raw):
    """-> (side_chats, main_info or None)。main_info 同 side 条目
    形状但 session_id=None。"""
    items = _session_items(raw)
    if items is None:
        return [], None
    side, main_info, seen = [], None, set()
    for item in items:
        if not isinstance(item, dict):
            continue
        session_id = _first_str(item.get("session_id"), item.get("id"),
                                item.get("chat_id"),
                                item.get("conversation_id")) or None
        title = sanitize_text(
            _first_str(item.get("title"), item.get("name"),
                       item.get("label")), _TITLE_MAX)
        status = _first_str(item.get("status"), item.get("state")).lower()
        archived = bool(item.get("archived") or item.get("is_archived")
                        or status in ("archived", "archive"))
        unread = max(0, _to_int(_first_str(
            item.get("unread_count"), item.get("unread"),
            item.get("unread_messages")) or 0))
        if item.get("unread") is True and not unread:
            unread = 1
        entry = {
            "session_id": session_id,
            "title": title,
            "last_at": _norm_ts(_first_str(
                item.get("last_at"), item.get("updated_at"),
                item.get("last_message_at"), item.get("last_activity_at"),
                item.get("timestamp"), item.get("created_at")) or None),
            "unread": unread,
            "archived": archived,
            "last_reply": sanitize_text(_entry_text(
                item.get("last_reply") or item.get("last_message")
                or item.get("preview") or item.get("snippet")),
                _SUMMARY_MAX) or None,
        }
        if _is_main_entry(item, session_id, title):
            entry["session_id"] = None
            # delta 事件带主会话真实 id: 保留内部映射, 否则
            # 成稿同步会把主历史另存成旁聊缓存重复计未读。
            entry["raw_session_id"] = session_id
            entry["title"] = "主对话"
            if main_info is None:
                main_info = entry
            continue
        if not session_id or session_id in seen:
            continue
        seen.add(session_id)
        entry["title"] = title or "旁聊"
        side.append(entry)
    side.sort(key=lambda e: (e["archived"], -_ts_sort(e["last_at"])))
    return side, main_info


def parse_sessions(raw) -> list:
    """sessions.list 返回体 -> 旁聊列表（主对话条目剔除，防御解析）。

    每条 {session_id, title, last_at, unread, archived, last_reply}，
    未归档在前、各自按 last_at 新到旧；无 id/重复 id 剔除；
    epoch 秒/毫秒时间戳归一为 ISO。形状认不出返回 []。"""
    return _parse_sessions_full(raw)[0]


# ---------- 协议工厂：sessions.list（复用 proto_sidecar 模式） ----------
def _sessions_result(worker_id, *, ok, status, side_chats=None,
                     main=None, error=None):
    return {
        "ok": bool(ok),
        "status": status,
        "worker_id": str(worker_id),
        "side_chats": side_chats or [],
        "main": main,
        "protocol_enabled": status != "disabled",
        "error": _sanitize_error(error) if error else None,
        "message": _DISABLED_MSG if status == "disabled" else None,
    }


def sessions_factory(fetch_cookies, get_workers=None,
                     gateway_factory=None, enabled_flag=None,
                     cache_file=None, **kwargs):
    """造旁聊列表函数 fetch(worker_id) -> 结果 dict。

    约定同通用协议工厂：enabled_flag None 读 env
    PMO_PROTO_SIDECAR=1 / bool / callable（enabled= 为别名）；
    关时返回 disabled 占位，不取 Cookie、不 import muse_cli。
    开时复用 proto_sidecar 的 _prepare（现取 Cookie）+ _ProxyEnv
    + 串行锁 + sanitize，只走只读路由 sessions.list；技师不在
    get_workers 表里（表非空时）直接 unknown_worker，不取
    Cookie、不猜代理。绝不抛异常，返回值不带凭证细节。"""
    if enabled_flag is None and "enabled" in kwargs:
        enabled_flag = kwargs.pop("enabled")
    if kwargs:
        raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
    # 旁聊列表 120s 缓存 + stale-while-revalidate：摘要/详情
    # 绝不同步等现取 Cookie（浏览器串行锁最长 300s，owner
    # 2026-12-16 私聊首进加载不出）。有缓存立即回（过期后台
    # 单飞刷新），无缓存 wait=False 回 loading 后台拉，
    # wait=True 才同步拉（显式调用方）。
    # 落盘缓存（owner 2026-12-16 17:15 旁聊消失）：内存缓存
    # 容器重启即冷，Cookie 现取一失败前端就误报暂无旁聊。
    # 成功列表落 /svcdata（600），新工厂启动即载入旧列表
    # 立即显示，后台刷新失败保留旧列表。目录不存在（本地
    # 测试）静默跳过落盘。
    if cache_file is None:
        cache_file = os.environ.get(
            "PMO_SIDE_CHATS_CACHE_FILE",
            "/svcdata/side-chats-cache.json")
    _cache = {}
    _cache_lock = threading.Lock()
    _bg_running = set()
    _last_error = {}
    try:
        with open(cache_file, encoding="utf-8") as _f:
            _disk = json.load(_f)
        if isinstance(_disk, dict):
            for _wid, _ent in _disk.items():
                if (isinstance(_ent, dict)
                        and isinstance(_ent.get("result"), dict)
                        and _ent["result"].get("status") == "ok"):
                    _cache[str(_wid)] = (
                        float(_ent.get("ts") or 0), _ent["result"])
    except Exception:  # noqa: BLE001 - 无缓存/损坏按冷启动
        pass

    def _persist_cache():
        if not cache_file:
            return
        try:
            with _cache_lock:
                data = {wid: {"ts": ts, "result": result}
                        for wid, (ts, result) in _cache.items()}
            # 多工厂实例共用一文件: 合并磁盘已有条目, 防互相覆盖
            try:
                with open(cache_file, encoding="utf-8") as _f:
                    _disk = json.load(_f)
                if isinstance(_disk, dict):
                    for _wid, _ent in _disk.items():
                        if _wid not in data and isinstance(_ent, dict):
                            data[_wid] = _ent
            except Exception:  # noqa: BLE001
                pass
            tmp = cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, cache_file)
        except Exception:  # noqa: BLE001 - 落盘失败不拖垮列表
            pass

    def _fail(worker_id, result):
        """刷新失败：有旧列表保留旧列表（stale），无则记
        最近错误供前端明示重试，不误报暂无。"""
        with _cache_lock:
            _last_error[worker_id] = (time.time(), result)
            hit = _cache.get(worker_id)
        if hit:
            stale = dict(hit[1])
            stale["status"] = "stale"
            stale["stale"] = True
            stale["refreshing"] = True
            stale["error"] = result.get("error")
            return stale
        return result

    def _refresh_bg(worker_id):
        with _cache_lock:
            if worker_id in _bg_running:
                return False
            _bg_running.add(worker_id)
        def _run():
            try:
                _fetch_sync(worker_id)
            except Exception:  # noqa: BLE001
                pass
            finally:
                with _cache_lock:
                    _bg_running.discard(worker_id)
        queued = _enqueue_proto_refresh(
            ("sessions", cache_file or "", worker_id), _run,
            priority=-1)
        if not queued:
            with _cache_lock:
                _bg_running.discard(worker_id)
        return queued

    def _cache_age(worker_id):
        with _cache_lock:
            hit = _cache.get(str(worker_id))
        if not hit:
            return None
        return max(0.0, time.time() - hit[0])

    def _refresh_bg_if_stale(worker_id, min_age=1800):
        """缺失或缓存超过 min_age 才入队刷新 (摘要/后台刷新用);
        刚失败 60s 内不重复锤现取 Cookie。返回是否入队。"""
        worker_id = str(worker_id)
        if not _resolve_enabled(enabled_flag, worker_id):
            return False
        age = _cache_age(worker_id)
        if age is not None and age < min_age:
            return False
        with _cache_lock:
            last = _last_error.get(worker_id)
        if last and time.time() - last[0] < 60:
            return False
        return _refresh_bg(worker_id)

    def fetch_sessions(worker_id, wait=True, bg=True):
        worker_id = str(worker_id)
        if not _resolve_enabled(enabled_flag, worker_id):
            return _sessions_result(worker_id, ok=False,
                                    status="disabled")
        with _cache_lock:
            hit = _cache.get(worker_id)
        if hit and time.time() - hit[0] < 120:
            return hit[1]
        if not wait:
            if hit:
                if bg:
                    _refresh_bg(worker_id)
                stale = dict(hit[1])
                stale["stale"] = True
                stale["refreshing"] = True
                return stale
            with _cache_lock:
                last = _last_error.get(worker_id)
                running = worker_id in _bg_running
            if not bg:
                return _sessions_result(worker_id, ok=False,
                                        status="loading")
            if last and not running and time.time() - last[0] < 15:
                # 刚失败过：明示错误状态等前端重试，不误报暂无，
                # 也不每 3 秒锤一次现取 Cookie。
                return last[1]
            _refresh_bg(worker_id)
            return _sessions_result(worker_id, ok=False,
                                    status="loading")
        return _fetch_sync(worker_id)

    def _fetch_sync(worker_id):
        try:
            import proto_sidecar as ps
        except Exception as e:  # noqa: BLE001
            return _fail(worker_id, _sessions_result(
                worker_id, ok=False, status="import_missing",
                error=f"proto_sidecar unavailable: {e}"))
        proxy = None
        if callable(get_workers):
            try:
                workers = get_workers() or {}
            except Exception as e:  # noqa: BLE001 - 不猜代理
                return _fail(worker_id, _sessions_result(
                    worker_id, ok=False, status="workers_unavailable",
                    error=ps.sanitize(f"get_workers failed: "
                                      f"{type(e).__name__}: {e}")))
            cfg = None
            if isinstance(workers, dict):
                cfg = workers.get(worker_id)
                if cfg is None and workers and worker_id != "leader":
                    return _sessions_result(
                        worker_id, ok=False, status="unknown_worker",
                        error=f"unknown worker: {worker_id}")
            elif isinstance(workers, (list, tuple)):
                cfg = next((c for c in workers if isinstance(c, dict)
                            and str(c.get("id")) == worker_id), None)
                if cfg is None and workers and worker_id != "leader":
                    return _sessions_result(
                        worker_id, ok=False, status="unknown_worker",
                        error=f"unknown worker: {worker_id}")
            if isinstance(cfg, dict):
                proxy = __import__("global_proxy").effective_proxy(cfg)
        t0 = time.monotonic()
        with ps.gateway_session(
                worker_id, fetch_cookies=fetch_cookies, proxy=proxy,
                enabled=True,
                gateway_factory=gateway_factory) as sess:
            if sess.err is not None:
                err = sess.err
                return _fail(worker_id, _sessions_result(
                    worker_id, ok=False,
                    status=err.get("status") or "proto_error",
                    error=err.get("fallback_reason")
                    or err.get("status")))
            secrets_list = sess.secrets
            try:
                raw = sess.gw.call_json("sessions.list", body={})
                if isinstance(raw, dict) and raw.get("error"):
                    sess.invalidate()
                    return _fail(worker_id, _sessions_result(
                        worker_id, ok=False, status="proto_read_failed",
                        error=ps.sanitize(str(raw.get("error")),
                                          secrets_list)))
                side, main_info = _parse_sessions_full(raw)
                result = _sessions_result(
                    worker_id, ok=True, status="ok",
                    side_chats=side, main=main_info)
                result["elapsed_s"] = round(time.monotonic() - t0, 3)
                result["reused_session"] = sess.reused
                with _cache_lock:
                    _cache[worker_id] = (time.time(), result)
                    _last_error.pop(worker_id, None)
                _persist_cache()
                return result
            except Exception as e:  # noqa: BLE001 - 降级不抛、脱敏
                sess.invalidate()
                return _fail(worker_id, _sessions_result(
                    worker_id, ok=False, status="proto_read_failed",
                    error=ps.sanitize(
                        f"sessions.list failed: {type(e).__name__}: {e}",
                        secrets_list)))

    fetch_sessions.refresh_bg = _refresh_bg_if_stale
    fetch_sessions.cache_age = _cache_age
    return fetch_sessions


# ---------- 协议主对话历史增量缓存（owner 2026-12-16） ----------
# 真协议实测：chat.history 单页上限 200，before_seq 向前分页，
# has_more 标识是否还有更早事件。首次全量分页，之后只拉到与
# 缓存 seq 重叠为止；按 seq 去重落 /svcdata/proto-history/<wid>.json。
# 只对协议白名单内技师同步；摘要列表只读缓存不触发同步。
ENV_HISTORY_DIR = "PMO_PROTO_HISTORY_DIR"
DEFAULT_HISTORY_DIR = "/svcdata/proto-history"
_HISTORY_PAGE_LIMIT = 200
_HISTORY_CACHE_TTL_S = 30


def _history_cache_path(worker_id, directory=None, session_id=None):
    base = directory or os.environ.get(
        ENV_HISTORY_DIR, DEFAULT_HISTORY_DIR)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(worker_id))
    if session_id:
        digest = hashlib.sha256(
            str(session_id).encode()).hexdigest()[:16]
        return os.path.join(base, f"{safe}--side-{digest}.json")
    return os.path.join(base, f"{safe}.json")


def _marker_attachments(text):
    """正文 workspace 路径标记 -> 唯一附件身份列表。"""
    paths = re.findall(
        r"(?:sandbox://)?(workspace/[\w\-.\u4e00-\u9fff/]+"
        r"\.(?:png|jpe?g|gif|webp|bmp|svg|avif|mp4|mov|webm|"
        r"mkv|m4v|mp3|wav|m4a|ogg|flac|aac|opus|pdf|zip|"
        r"rar|7z|tar|gz|md|txt|rtf|docx|doc|xlsx|xls|pptx|"
        r"ppt|csv|tsv|json|epub|odt|ods|odp|srt|ass|vtt|"
        r"lrc|part\d{1,4}|z\d{2}|\d{3}))", text or "",
        flags=re.I)
    out, seen = [], set()
    for rel in paths:
        if rel in seen:
            continue
        seen.add(rel)
        out.append({"name": rel.rsplit("/", 1)[-1],
                    "stored_name": rel, "rel_path": rel})
    return out


def _event_attachments(ev, payload, text):
    """协议附件完整身份: Muse 回复图在 payload.image_path /
    data.images[].path (sandbox://workspace/...), 正文只有
    display_text 时标记为空。旧归一化只取 basename, 前端直读
    猜不到 onboarding_tour/goals.png 这类路径, 只剩文件卡
    (owner 2026-12-17)。图片/视频/文件全局同口径。"""
    out, seen = [], set()

    def add(value, size=None, label=None):
        if isinstance(value, dict):
            size = size or value.get("byte_len") \
                or value.get("size") or value.get("size_bytes")
            label = label or value.get("label") \
                or value.get("filename") or value.get("file_name") \
                or value.get("name") or value.get("title")
            for key in ("path", "sandbox_path", "rel_path",
                        "image_path", "file_path", "video_path",
                        "audio_path"):
                if value.get(key):
                    add(value[key], size=size, label=label)
                    return
            if label:
                add(str(label), size=size, label=label)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                add(item, size=size, label=label)
            return
        raw = str(value or "").strip().replace("\\", "/")
        if not raw or raw.startswith(("http://", "https://")):
            return
        rel = raw[len("sandbox://"):] \
            if raw.startswith("sandbox://") else raw.lstrip("/")
        if ".." in rel.split("/"):
            return
        name = rel.rsplit("/", 1)[-1]
        if not name:
            return
        # 通用名无路径身份, 正文标记/完整路径优先时不重复入列。
        key = rel.lower()
        if key in seen:
            if isinstance(size, (int, float)) and size:
                for item in out:
                    if item["rel_path"].lower() == key:
                        item["size"] = int(size)
            return
        seen.add(key)
        item = {"name": name, "stored_name": rel,
                "rel_path": rel}
        if isinstance(size, (int, float)) and size:
            item["size"] = int(size)
        out.append(item)

    for att in _marker_attachments(text):
        add(att["rel_path"])
    data = payload.get("data") if isinstance(
        payload.get("data"), dict) else {}
    metadata = payload.get("metadata") if isinstance(
        payload.get("metadata"), dict) else {}
    # fallback_text 常带 sandbox 标记, display_text 不带。
    for source in (payload, data, ev):
        for key in ("fallback_text",):
            if isinstance(source.get(key), str):
                for att in _marker_attachments(source[key]):
                    add(att["rel_path"])
    for source in (data, payload, metadata, ev):
        for key in ("images", "videos", "audios", "files",
                    "attachments", "artifacts"):
            if source.get(key) is not None:
                add(source[key])
        for key in ("file", "image", "video", "audio",
                    "attachment"):
            if source.get(key) is not None:
                add(source[key])
        for key in ("image_path", "file_path", "video_path",
                    "audio_path", "sandbox_path"):
            if source.get(key):
                add(source[key])
        content = source.get("content")
        if isinstance(content, (list, tuple)):
            for part in content:
                if isinstance(part, dict) and str(
                        part.get("type") or "").lower() in (
                        "file", "attachment", "artifact", "image",
                        "video", "audio", "document"):
                    add(part)
    # 有完整 workspace 路径时, 同名 basename 副本去掉。
    paths = [a for a in out if "/" in a["rel_path"]]
    if paths:
        names = {a["name"].lower() for a in paths}
        out = [a for a in out if "/" in a["rel_path"]
               or (a["name"].lower() not in names
                   and not re.fullmatch(
                       r"(image|file|video|audio)\.[a-z0-9]+",
                       a["name"], re.I))]
    return out


# 系统/工具错误不是技师回复 (owner 2026-12-17 成员气泡):
# 旧过滤只认裸 "Error", 漏了整句 Playwright Sync API 错误。
_ERROR_BUBBLE_RE = re.compile(
    r"^(?:error|错误|失败)[:：]?\s*$"
    r"|^Error:\s+(?:It looks like you are using Playwright\b"
    r"|Please use the Async API instead\b"
    r"|.*\b(?:Sync API inside|Async API instead"
    r"|Traceback \(most recent call last\))\b)",
    re.I | re.S)


def _is_error_bubble_text(text) -> bool:
    return bool(_ERROR_BUBBLE_RE.match(str(text or "").strip()))


# ---------- 本地已读水位未读 (owner 2026-12-16 跨成员提示) ----------
# 官方 sessions.list 未读对领队旁聊恒 0 (本人账号已读态),
# 切到 88 窗口时领队新消息不弹提示、侧栏无未读。改本地
# 水位: 打开详情记该会话已读 seq, 摘要按历史缓存里水位后
# 的技师消息计未读; 无水位先建基线不把历史全算未读。
_READ_MARKS_LOCK = threading.Lock()
_UNREAD_COUNT_CACHE = {}  # path -> (mtime, size, mark, count, maxseq)
_LATEST_MSG_CACHE = {}  # path -> (mtime, size, latest|None)


def _read_marks_path():
    return os.environ.get("PMO_CHAT_READ_FILE",
                          "/svcdata/chat-read.json")


def _load_read_marks():
    try:
        with open(_read_marks_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _mark_read(worker_id, session_id, seq_max, directory=None,
               official_unread=None):
    if not isinstance(seq_max, int) or seq_max <= 0:
        return
    stem = os.path.basename(_history_cache_path(
        worker_id, directory, session_id))[:-5]
    with _READ_MARKS_LOCK:
        marks = _load_read_marks()
        changed = False
        if int(marks.get(stem) or 0) < seq_max:
            marks[stem] = seq_max
            changed = True
        # 官方未读基线 (owner 2026-12-17 88打开未读1不消):
        # 后台打开不改变官方已读态, sessions.list 缓存仍报
        # 未读1; 记下打开时官方数抵扣, 之后官方再涨才算新。
        if official_unread is not None:
            key = stem + "#off"
            if int(marks.get(key) or 0) != int(official_unread):
                marks[key] = int(official_unread)
                changed = True
        if not changed:
            return
        path = _read_marks_path()
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)),
                        exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=".chat-read-", suffix=".tmp",
                dir=os.path.dirname(os.path.abspath(path)))
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(marks, f)
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:  # noqa: BLE001
            pass


def _store_unread_baseline(worker_id, session_id, kind, count,
                           directory=None):
    stem = os.path.basename(_history_cache_path(
        worker_id, directory, session_id))[:-5]
    with _READ_MARKS_LOCK:
        marks = _load_read_marks()
        if int(marks.get(stem + kind) or 0) == int(count):
            return
        marks[stem + kind] = int(count)
        try:
            with open(_read_marks_path(), "w",
                      encoding="utf-8") as f:
                json.dump(marks, f)
            os.chmod(_read_marks_path(), 0o600)
        except Exception:  # noqa: BLE001
            pass


def _official_unread_effective(worker_id, session_id, official,
                               directory=None, kind="#off"):
    """官方/本地未读抵扣打开时基线; 数回落则基线跟随回落,
    免得已读后新消息被旧基线吞掉。全队同理。"""
    official = max(_to_int(official, 0), 0)
    stem = os.path.basename(_history_cache_path(
        worker_id, directory, session_id))[:-5]
    marks = _load_read_marks()
    base = marks.get(stem + kind)
    if base is None:
        return official
    base = int(base)
    if official < base:
        with _READ_MARKS_LOCK:
            m2 = _load_read_marks()
            m2[stem + kind] = official
            try:
                with open(_read_marks_path(), "w",
                          encoding="utf-8") as f:
                    json.dump(m2, f)
                os.chmod(_read_marks_path(), 0o600)
            except Exception:  # noqa: BLE001
                pass
        return 0
    return official - base


def _message_signature(message):
    if not isinstance(message, dict):
        return None
    seq = message.get("seq")
    if not isinstance(seq, int):
        return None
    return (seq, message.get("kind"),
            str(message.get("text") or ""),
            str(message.get("file") or ""))


def _main_message_signatures(worker_id, directory=None):
    """主会话消息签名集: delta 曾带主会话真实 id, 历史被
    另存为旁聊缓存 (3/4/5/6号同文同 seq), 手动打开主
    会话后仍被旁聊副本顶住未读。旁聊里与主会话同 seq
    同文的消息是同一条, 不重复计未读/不作跳转目标。"""
    try:
        with open(_history_cache_path(worker_id, directory),
                  encoding="utf-8") as f:
            msgs = (json.load(f) or {}).get("messages") or []
    except Exception:  # noqa: BLE001
        return set()
    return {sig for sig in (_message_signature(m) for m in msgs)
            if sig is not None}


def _cache_unread(worker_id, directory=None):
    """该成员全部会话缓存中水位后的技师消息数。"""
    base = directory or os.environ.get(
        ENV_HISTORY_DIR, DEFAULT_HISTORY_DIR)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(worker_id))
    try:
        names = [n for n in os.listdir(base)
                 if n == f"{safe}.json"
                 or n.startswith(f"{safe}--side-")]
    except Exception:  # noqa: BLE001
        return 0
    marks = _load_read_marks()
    main_sigs = _main_message_signatures(worker_id, base)
    total = 0
    for name in names:
        path = os.path.join(base, name)
        stem = name[:-5]
        mark = marks.get(stem)
        try:
            st = os.stat(path)
        except Exception:  # noqa: BLE001
            continue
        cached = _UNREAD_COUNT_CACHE.get(path)
        if cached and cached[:3] == (st.st_mtime, st.st_size, mark):
            total += cached[3]
            continue
        try:
            with open(path, encoding="utf-8") as f:
                msgs = (json.load(f) or {}).get("messages") or []
        except Exception:  # noqa: BLE001
            continue
        seqs = [m.get("seq") for m in msgs
                if isinstance(m, dict)
                and isinstance(m.get("seq"), int)]
        maxseq = max(seqs) if seqs else 0
        if mark is None:
            # 首见建基线: 历史不算未读, 之后新消息才计。
            if maxseq:
                with _READ_MARKS_LOCK:
                    m2 = _load_read_marks()
                    m2[stem] = maxseq
                    try:
                        with open(_read_marks_path(), "w",
                                  encoding="utf-8") as f:
                            json.dump(m2, f)
                        os.chmod(_read_marks_path(), 0o600)
                    except Exception:  # noqa: BLE001
                        pass
            count = 0
            mark = maxseq
        else:
            count = sum(
                1 for m in msgs
                if isinstance(m, dict) and m.get("kind") != "owner"
                and not _is_error_bubble_text(m.get("text"))
                and isinstance(m.get("seq"), int)
                and m["seq"] > int(mark)
                and not ("--side-" in name
                         and _message_signature(m) in main_sigs))
        _UNREAD_COUNT_CACHE[path] = (
            st.st_mtime, st.st_size, mark, count, maxseq)
        total += count
    return total


# ---------- 会话偏好: 置顶/免打扰/已读水位 (微信式) ----------
# 服务端落盘, 手机/PC 同步; 免打扰只拦 toast/系统推送,
# 未读角标保留。key 为成员 id 或 group:<群 id>。
_CHAT_PREFS_LOCK = threading.Lock()
DEFAULT_CHAT_PREFS_FILE = "/svcdata/chat-prefs.json"


def _chat_prefs_path(ctx=None):
    override = _ctx_get(ctx, "chat_prefs_file") if ctx else None
    return (override or os.environ.get("MUSEHUB_CHAT_PREFS_FILE")
            or os.environ.get("PMO_CHAT_PREFS_FILE")
            or DEFAULT_CHAT_PREFS_FILE)


def _empty_chat_prefs():
    return {"pinned": {}, "muted": {}, "read_at": {}, "order": []}


def chat_prefs(ctx=None):
    try:
        with open(_chat_prefs_path(ctx), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return _empty_chat_prefs()
    out = _empty_chat_prefs()
    if isinstance(data, dict):
        for key in ("pinned", "muted", "read_at"):
            if isinstance(data.get(key), dict):
                out[key] = {str(k): v for k, v in data[key].items()}
        if isinstance(data.get("order"), list):
            out["order"] = [str(k) for k in data["order"]
                            if re.fullmatch(r"[A-Za-z0-9_:\-]{1,96}",
                                            str(k))]
    return out


def _save_chat_prefs(data, ctx=None):
    path = _chat_prefs_path(ctx)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".chat-prefs-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return data


def update_chat_pref(key, *, pinned=None, muted=None, read_at=None,
                     ctx=None):
    key = str(key or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_:\-]{1,96}", key):
        raise ValueError("bad chat key")
    with _CHAT_PREFS_LOCK:
        data = chat_prefs(ctx)
        if pinned is not None:
            if pinned:
                data["pinned"][key] = time.time()
            else:
                data["pinned"].pop(key, None)
        if muted is not None:
            if muted:
                data["muted"][key] = True
            else:
                data["muted"].pop(key, None)
        if read_at is not None:
            data["read_at"][key] = float(read_at)
        return _save_chat_prefs(data, ctx)


def remove_chat_pref(key, ctx=None):
    """删一个会话的全部偏好 (群/成员删除时清残留)。

    key 可为成员 id、w:<wid>、group:<gid> 或 g:<gid>; pinned/
    muted/read_at 与 order 里的等价写法一并清掉, 其它会话不动。
    返回保存后的 prefs。"""
    key = str(key or "").strip()
    if key.startswith(("group:", "g:")):
        gid = key.split(":", 1)[1]
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,96}", gid):
            raise ValueError("bad chat key")
        dict_keys = {"group:" + gid, "g:" + gid}
        order_keys = {"g:" + gid, "group:" + gid}
    elif key.startswith("w:"):
        wid = key[2:]
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,96}", wid):
            raise ValueError("bad chat key")
        dict_keys = {wid, "w:" + wid}
        order_keys = {"w:" + wid, wid}
    else:
        if not re.fullmatch(r"[A-Za-z0-9_:\-]{1,96}", key):
            raise ValueError("bad chat key")
        dict_keys = {key}
        order_keys = {key, "w:" + key}
    with _CHAT_PREFS_LOCK:
        data = chat_prefs(ctx)
        for field in ("pinned", "muted", "read_at"):
            for k in dict_keys:
                data[field].pop(k, None)
        data["order"] = [k for k in data["order"]
                         if k not in order_keys]
        return _save_chat_prefs(data, ctx)


def update_chat_order(order, ctx=None):
    """合并聊天列表自定义顺序 (2026-12-18 长按拖动排序):
    key 形如 w:<wid> / g:<gid>, 服务端持久跨设备。"""
    clean = []
    for k in order or []:
        k = str(k or "").strip()
        if re.fullmatch(r"[wg]:[A-Za-z0-9_\-]{1,96}", k) \
                and k not in clean:
            clean.append(k)
    with _CHAT_PREFS_LOCK:
        data = chat_prefs(ctx)
        data["order"] = clean[:200]
        return _save_chat_prefs(data, ctx)


def mark_all_chat_read(worker_id, ctx=None):
    """标为已读: 历史水位推到各会话最新 seq, 私聊日志回复
    全清, 并记 read_at 抵扣官方/本地旧未读。"""
    wid = _clean_worker_id(worker_id)
    directory = _ctx_get(ctx, "proto_history_dir") if ctx else None
    base = directory or os.environ.get(
        ENV_HISTORY_DIR, DEFAULT_HISTORY_DIR)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", wid)
    try:
        names = [n for n in os.listdir(base)
                 if n == f"{safe}.json"
                 or n.startswith(f"{safe}--side-")]
    except Exception:  # noqa: BLE001
        names = []
    with _READ_MARKS_LOCK:
        marks = _load_read_marks()
        changed = False
        for name in names:
            try:
                with open(os.path.join(base, name),
                          encoding="utf-8") as fh:
                    msgs = (json.load(fh) or {}).get(
                        "messages") or []
            except Exception:  # noqa: BLE001
                continue
            seqs = [m.get("seq") for m in msgs
                    if isinstance(m, dict)
                    and isinstance(m.get("seq"), int)]
            if seqs and int(marks.get(name[:-5]) or 0) < max(seqs):
                marks[name[:-5]] = max(seqs)
                changed = True
        if changed:
            path = _read_marks_path()
            os.makedirs(os.path.dirname(os.path.abspath(path)),
                        exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=".chat-read-", suffix=".tmp",
                dir=os.path.dirname(os.path.abspath(path)))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(marks, fh)
                os.replace(tmp, path)
                os.chmod(path, 0o600)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    try:
        mark_read(wid, ctx=ctx)
    except Exception:  # noqa: BLE001
        pass
    update_chat_pref(wid, read_at=time.time(), ctx=ctx)
    return True


def _message_preview(message):
    """未读/最新预览: 正文优先, 纯附件消息也不能丢目标。"""
    if not isinstance(message, dict):
        return ""
    text = re.sub(r"\[\[hatch_widget:[^\]]*\]\]", "",
                  str(message.get("text") or ""))
    text = re.sub(r"\[(?:image|file|video|audio):[^\]]*\]", "",
                  text).strip()
    if text:
        return sanitize_text(text, _SUMMARY_MAX)
    opts = [str(o).strip() for o in (message.get("options") or [])
            if str(o).strip()]
    if opts:
        return sanitize_text("[选项] " + " / ".join(opts[:4]),
                             _SUMMARY_MAX)
    name = _history_filename(message.get("file")) or _history_filename(
        message.get("attachments"))
    return sanitize_text(f"[附件] {name}" if name else "[附件]",
                         _SUMMARY_MAX) if (
        name or message.get("attachments")) else ""


def _cache_unread_target(worker_id, directory=None, side_chats=None):
    """最新未读技师消息所在会话 (提示点查看跳转用)。

    owner 2026-12-17: 领队旁聊新消息提示点查看跳主会话。
    未读必须带 session_id: 主会话 None, 旁聊为其 id。
    会话身份优先缓存文件顶层 session_id, 次按文件名摘要
    对 side_chats, 再用消息自带 session_id 兜底。"""
    base = directory or os.environ.get(
        ENV_HISTORY_DIR, DEFAULT_HISTORY_DIR)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(worker_id))
    try:
        names = [n for n in os.listdir(base)
                 if n == f"{safe}.json"
                 or n.startswith(f"{safe}--side-")]
    except Exception:  # noqa: BLE001
        return None
    by_digest = {}
    titles = {}
    for side in side_chats or []:
        sid = side.get("session_id")
        if sid:
            digest = hashlib.sha256(
                str(sid).encode()).hexdigest()[:16]
            by_digest[digest] = sid
            titles[str(sid)] = side.get("title")
    marks = _load_read_marks()
    main_sigs = _main_message_signatures(worker_id, base)
    best = None
    for name in names:
        stem = name[:-5]
        mark = marks.get(stem)
        if mark is None:
            continue  # 无水位 = 首见基线, 历史不算未读
        path = os.path.join(base, name)
        try:
            file_mtime = os.stat(path).st_mtime
            with open(path, encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:  # noqa: BLE001
            continue
        msgs = data.get("messages") or []
        file_sid = data.get("session_id")
        if not file_sid and "--side-" in stem:
            file_sid = by_digest.get(stem.rsplit("--side-", 1)[-1])
        for m in msgs:
            if not isinstance(m, dict) or m.get("kind") == "owner" \
                    or _is_error_bubble_text(m.get("text")) \
                    or not isinstance(m.get("seq"), int) \
                    or m["seq"] <= int(mark) \
                    or ("--side-" in name
                        and _message_signature(m) in main_sigs) \
                    or not _message_preview(m):
                continue
            sid = file_sid or m.get("session_id") or None
            cand = {"session_id": sid,
                    "session_title": titles.get(str(sid)) if sid
                    else None,
                    "text": _message_preview(m),
                    "at": m.get("at"), "seq": m.get("seq"),
                    "_mtime": file_mtime}
            cand_key = (_ts_sort(cand["at"]), cand["_mtime"],
                        cand["seq"])
            best_key = (_ts_sort(best.get("at")),
                        best.get("_mtime") or 0,
                        best.get("seq") or 0) if best else None
            if best is None or cand_key >= best_key:
                best = cand
    if best is not None:
        best = {k: v for k, v in best.items() if k != "_mtime"}
    return best


def _cache_latest_worker_message(worker_id, directory=None):
    """全会话缓存最新技师消息 (提示预览用)。

    摘要 last_message 旧只合并主会话尾条, 旁聊未读弹
    提示时预览却是老板旧问题 (owner 2026-12-17)。
    按文件 mtime/size 缓存解析结果, 轮询不反复读全文。"""
    base = directory or os.environ.get(
        ENV_HISTORY_DIR, DEFAULT_HISTORY_DIR)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(worker_id))
    try:
        names = [n for n in os.listdir(base)
                 if n == f"{safe}.json"
                 or n.startswith(f"{safe}--side-")]
    except Exception:  # noqa: BLE001
        return None
    best = None
    main_sigs = _main_message_signatures(worker_id, base)
    for name in names:
        path = os.path.join(base, name)
        try:
            st = os.stat(path)
        except Exception:  # noqa: BLE001
            continue
        cached = _LATEST_MSG_CACHE.get(path)
        if cached and cached[:2] == (st.st_mtime, st.st_size):
            latest = cached[2]
        else:
            latest = None
            try:
                with open(path, encoding="utf-8") as f:
                    msgs = (json.load(f) or {}).get("messages") or []
            except Exception:  # noqa: BLE001
                msgs = []
            for m in msgs:
                if not isinstance(m, dict) \
                        or m.get("kind") == "owner" \
                        or _is_error_bubble_text(m.get("text")) \
                        or ("--side-" in name
                            and _message_signature(m) in main_sigs) \
                        or not _message_preview(m):
                    continue
                cand = {"text": _message_preview(m),
                        "at": m.get("at"), "kind": m.get("kind"),
                        "source": "proto_history",
                        "seq": m.get("seq"),
                        "session_id": m.get("session_id")}
                if latest is None or _ts_sort(cand["at"]) >= \
                        _ts_sort(latest.get("at")):
                    latest = cand
            _LATEST_MSG_CACHE[path] = (
                st.st_mtime, st.st_size, latest)
        if latest and (best is None or _ts_sort(latest.get("at"))
                       >= _ts_sort(best.get("at"))):
            best = latest
    return best


def _load_history_cache(worker_id, directory=None, session_id=None):
    path = _history_cache_path(worker_id, directory, session_id)
    try:
        with _lock_for(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
    except Exception:  # noqa: BLE001 - 缓存损坏降级为空，不拖垮私聊
        return {"messages": [], "fetched_at": 0}
    if not isinstance(data, dict) or not isinstance(
            data.get("messages"), list):
        return {"messages": [], "fetched_at": 0}
    # 旧缓存修复: 系统 Error 整句不进气泡 (成员 Playwright
    # Sync API 错误已落缓存, 只改新事件归一化清不掉)。
    data["messages"] = [
        m for m in data["messages"]
        if not (isinstance(m, dict) and m.get("kind") != "owner"
                and not m.get("attachments") and not m.get("file")
                and _is_error_bubble_text(m.get("text")))]
    # 旧缓存修复: 通用 image.png + 正文唯一标记路径 -> 以标记
    # 为准 (串图/重复卡, 2026-12-16 22:37)。
    for m in data["messages"]:
        if isinstance(m, dict):
            atts = _marker_attachments(str(m.get("text") or ""))
            if atts:
                m["attachments"] = atts
                m["file"] = atts[0]["name"]
    return data


def _save_history_cache(worker_id, payload, directory=None,
                        session_id=None):
    path = _history_cache_path(worker_id, directory, session_id)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with _lock_for(path):
        fd, tmp = tempfile.mkstemp(
            prefix=".proto-history-", suffix=".tmp", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return path


def _history_filename(value):
    if isinstance(value, str):
        return value.replace("\\", "/").rstrip("/").split("/")[-1]
    if isinstance(value, dict):
        for key in ("filename", "file_name", "name", "title",
                    "path", "rel_path", "image_path"):
            name = _history_filename(value.get(key))
            if name:
                return name
    if isinstance(value, (list, tuple)):
        for item in value:
            name = _history_filename(item)
            if name:
                return name
    return ""


def _normalize_history_event(ev):
    if not isinstance(ev, dict):
        return None
    payload = ev.get("payload") if isinstance(
        ev.get("payload"), dict) else {}
    name = str(ev.get("event_name") or "").lower()
    seq = ev.get("seq")
    if not isinstance(seq, (int, float)) or isinstance(seq, bool):
        return None
    seq = int(seq)
    if name == "message.user":
        kind = "owner"
    elif name == "message.assistant":
        kind = "worker"
    elif name == "delta.presentation" and str(
            payload.get("kind") or "").lower() in (
                "file", "image", "video", "audio"):
        kind = "worker"
    else:
        return None
    text = ""
    for source in (payload, ev):
        for key in ("display_text", "content", "fallback_text",
                    "text"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                text = value
                break
        if text:
            break
    data = payload.get("data") if isinstance(
        payload.get("data"), dict) else {}
    filename = ""
    for value in (data.get("file"), data.get("images"),
                  data.get("videos"), payload.get("image_path"),
                  (payload.get("metadata") or {}).get("attachments")
                  if isinstance(payload.get("metadata"), dict)
                  else None):
        filename = _history_filename(value)
        if filename:
            break
    # 老板上传图事件的 metadata 文件名恒为通用 image.png，
    # 正文标记 workspace/.../image-<hash>.png 才是该 seq 的
    # 唯一附件身份 (2026-12-16 22:37 串图: 通用名命中缓存
    # 旧图且与标记路径重复成两卡)。标记路径优先。
    attachments = _event_attachments(ev, payload, text)
    if attachments:
        filename = attachments[0]["name"]
    if not text and filename:
        text = filename
    if not text and not filename:
        return None
    # 错误事件不进历史气泡 (owner 2026-12-16/17): 状态/kind
    # 标 error 或系统 Error 整句的 assistant 事件丢弃。
    if kind == "worker" and not filename and (
            str(payload.get("status") or "").lower() == "error"
            or str(payload.get("kind") or "").lower() == "error"
            or _is_error_bubble_text(text)):
        return None
    # 官方选项按钮 (owner 2026-12-17): 正文只有
    # [[hatch_widget:...]] 标记, 选项标签在
    # payload.widgets[kind=option].data.options, 后台渲染
    # 可点按钮, 点击发送对应回复原文。
    options = []
    option_style = None
    for w in payload.get("widgets") or []:
        if not isinstance(w, dict):
            continue
        if str(w.get("kind") or "").lower() not in (
                "option", "options"):
            continue
        wdata = w.get("data") if isinstance(
            w.get("data"), dict) else {}
        for opt in wdata.get("options") or []:
            if isinstance(opt, str) and opt.strip():
                options.append(sanitize_text(opt.strip(), 300))
            elif isinstance(opt, dict):
                label = opt.get("label") or opt.get("text") \
                    or opt.get("value")
                if isinstance(label, str) and label.strip():
                    options.append(
                        sanitize_text(label.strip(), 300))
        if wdata.get("button_style"):
            option_style = sanitize_text(
                str(wdata["button_style"]), 40)
    # 流式草稿判定 (2026-12-18 私聊截断, 群聊同类已修):
    # 还在写的 assistant 事件 payload 无 status, display_text
    # 只是半截草稿; 正式稿同 seq 带 status。旧归一化不带
    # 完成标志, 草稿按 seq 落缓存后增量游标 after_seq 越过
    # 它, 正式稿永远拉不回, 气泡永久截断。标记 incomplete,
    # 增量游标回退到草稿 seq 前重拉覆盖补全。
    _status = str(payload.get("status") or "").strip().lower()
    incomplete = name == "message.assistant" and not _status
    occurred_ms = ev.get("occurred_at_ms") or payload.get(
        "occurred_at_ms")
    at = None
    if isinstance(occurred_ms, (int, float)) and occurred_ms:
        at = datetime.fromtimestamp(
            occurred_ms / 1000, tz=_TZ).isoformat(timespec="seconds")
    return {
        "id": f"proto-{seq}",
        "seq": seq,
        "kind": kind,
        "source": "proto_history",
        "text": sanitize_text(text, _HISTORY_TEXT_MAX) or None,
        "complete": not incomplete,
        "incomplete": incomplete,
        "at": at,
        "session_id": None,
        "channel": "proto",
        "status": None,
        "detail": None,
        "file": sanitize_text(filename, 300) or None,
        "attachments": attachments,
        "attachment_paths_checked": True,
        "options": options,
        "option_style": option_style,
        "contract": None,
        "sensitive": False,
        "unread": False,
    }


def _history_result(worker_id, cache, *, ok, status, pages=0,
                    fetched_events=0, error=None, cached=False):
    messages = cache.get("messages") or []
    seqs = [m.get("seq") for m in messages
            if isinstance(m.get("seq"), int)]
    return {
        "ok": bool(ok),
        "status": status,
        "worker_id": str(worker_id),
        "messages": messages,
        "count": len(messages),
        "seq_min": min(seqs) if seqs else None,
        "seq_max": max(seqs) if seqs else None,
        "pages": pages,
        "fetched_events": fetched_events,
        "has_more": bool(cache.get("has_more")),
        "fetched_at": cache.get("fetched_at"),
        "cached": bool(cached),
        "error": _sanitize_error(error) if error else None,
    }


def history_factory(fetch_cookies, get_workers=None,
                    gateway_factory=None, enabled_flag=None,
                    directory=None, **kwargs):
    """造主对话历史函数 fetch(worker_id, sync=True)。

    sync=False 或协议未对该技师开启时只读缓存、不取 Cookie；
    sync=True 且白名单内才现取 Cookie 分页增量同步。"""
    if enabled_flag is None and "enabled" in kwargs:
        enabled_flag = kwargs.pop("enabled")
    if kwargs:
        raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")

    _bg_lock = threading.Lock()
    _bg_running = set()
    _last_fail = {}
    _sync_inflight = {}

    def _fetch_history_impl(worker_id, sync=True, session_id=None,
                            bg=True, _force_bg=False, priority=None,
                            bg_min_age=None):
        wid = str(worker_id)
        cache = _load_history_cache(wid, directory, session_id)
        if not sync:
            # 缓存优先不阻塞首屏（owner 2026-12-16 私聊加载
            # 不出来）：过期且白名单内只触发单飞后台增量同步。
            age = time.time() - float(cache.get("fetched_at") or 0)
            _lf = _last_fail.get((wid, session_id or ""), 0)
            # 跨成员未读探针可传 bg_min_age=2: 旧预取阈值 20s
            # 被这里 30s TTL 吞掉, 领队旁聊新消息要等缓存
            # 过 30s 才拉, 再加前端 8s 轮询, 实测 20s 没提示
            # (owner 2026-12-17 00:07)。探针仍守 60s 失败退避,
            # 只有详情显式 force 才绕退避。
            _min_age = (_HISTORY_CACHE_TTL_S if bg_min_age is None
                        else max(0, float(bg_min_age)))
            if bg and (_force_bg or age >= _min_age) and _resolve_enabled(
                    enabled_flag, wid) and (
                    (_force_bg and bg_min_age is None)
                    or time.time() - _lf >= 60):
                bg_key = (wid, session_id or "")
                with _bg_lock:
                    start = bg_key not in _bg_running
                    if start:
                        _bg_running.add(bg_key)
                if start:
                    # 未读探针 priority=0: 高于后台刷新 -1, 低于
                    # 当前会话 1; 队列同理探针插到后台刷新前。
                    _prio = (priority if priority is not None
                             else (1 if _force_bg else -1))
                    def _run():
                        try:
                            fetch_history(
                                wid, sync=True,
                                session_id=session_id,
                                priority=_prio)
                        except Exception:  # noqa: BLE001
                            pass
                        finally:
                            with _bg_lock:
                                # 旧 bug: discard(wid) 与 key 元组
                                # 不匹配, 单飞标记永不清, 后台
                                # 历史失败一次永不再试 (19:35)。
                                _bg_running.discard(bg_key)
                    queued = _enqueue_proto_refresh(
                        ("history", directory or "", wid,
                         session_id or ""), _run,
                        front=bool(_force_bg and _prio >= 1),
                        priority=1 if bg_min_age is not None
                        else _prio)
                    if not queued:
                        with _bg_lock:
                            _bg_running.discard(bg_key)
            return _history_result(
                wid, cache, ok=bool(cache.get("messages")),
                status="cached" if cache.get("messages") else "empty",
                cached=True)
        if not _resolve_enabled(enabled_flag, wid):
            return _history_result(
                wid, cache, ok=bool(cache.get("messages")),
                status="disabled", cached=True)
        age = time.time() - float(cache.get("fetched_at") or 0)
        # 显式 sync=1 是前端 6 秒轮询增量 (owner 2026-12-16
        # 22:41 不止 6 秒没新消息): 不能被 120 秒缓存 TTL
        # 挡回, 否则轮询永远拿到旧缓存。只留 4 秒防抖,
        # 轮询间隔 6 秒 > 防抖, 每轮真拉增量。
        if cache.get("messages") and age < 2:
            return _history_result(
                wid, cache, ok=True, status="cached", cached=True)
        try:
            import proto_sidecar as ps
        except Exception as e:  # noqa: BLE001
            return _history_result(
                wid, cache, ok=bool(cache.get("messages")),
                status="import_missing", error=str(e), cached=True)
        proxy = None
        if callable(get_workers):
            try:
                workers = get_workers() or {}
            except Exception as e:  # noqa: BLE001
                return _history_result(
                    wid, cache, ok=bool(cache.get("messages")),
                    status="workers_unavailable", error=str(e),
                    cached=True)
            cfg = None
            if isinstance(workers, dict):
                cfg = workers.get(wid)
                if cfg is None and workers and wid != "leader":
                    return _history_result(
                        wid, cache, ok=False, status="unknown_worker",
                        cached=True)
            elif isinstance(workers, (list, tuple)):
                cfg = next((c for c in workers if isinstance(c, dict)
                            and str(c.get("id")) == wid), None)
            if isinstance(cfg, dict):
                proxy = __import__("global_proxy").effective_proxy(cfg)
        cached_by_seq = {
            int(m["seq"]): m for m in cache.get("messages") or []
            if isinstance(m, dict) and isinstance(m.get("seq"), int)}
        cached_max = max(cached_by_seq) if cached_by_seq else None
        t0 = time.monotonic()
        with ps.gateway_session(
                wid, fetch_cookies=fetch_cookies, proxy=proxy,
                enabled=True, gateway_factory=gateway_factory,
                session_id=session_id,
                priority=1 if priority is None else priority) as sess:
            if sess.err is not None:
                err = sess.err
                _last_fail[(wid, session_id or "")] = time.time()
                return _history_result(
                    wid, cache, ok=bool(cache.get("messages")),
                    status=err.get("status") or "proto_error",
                    error=err.get("fallback_reason"), cached=True)
            gw = sess.gw
            secrets_list = sess.secrets
            pages = 0
            fetched_events = 0
            has_more = False
            revision = cache.get("transcript_revision")
            try:
                before_seq = None
                # 增量只拉 after_seq 新事件 (owner 2026-12-16
                # 数十几秒): 有缓存游标时 limit 50 只取新事件,
                # 不再每轮拉最新 200 条全页解析; 热池复用会话。
                # 例外: 旧缓存有 [[hatch_widget:]] 标记但无
                # options 字段 (选项按钮上线前落盘), 增量永远
                # 补不到, 一次性全量回填到最早标记 seq 为止,
                # 之后 options 字段齐全不再触发。
                _token_seqs = [
                    seq for seq, m in cached_by_seq.items()
                    if ("options" not in m
                        and "[[hatch_widget:" in (m.get("text") or ""))
                    or (m.get("file") and not m.get("attachments")
                        and not m.get("attachment_paths_checked")
                        and re.search(
                            r"\.(?:png|jpe?g|gif|webp|bmp|svg|mp4|"
                            r"mov|webm|mkv|mp3|wav|m4a|pdf)$",
                            str(m.get("file")), re.I))]
                backfill_min = min(_token_seqs) if _token_seqs \
                    else None
                _incomplete_seqs = [
                    seq for seq, m in cached_by_seq.items()
                    if isinstance(m, dict) and m.get("incomplete")]
                # 存量缓存无完成标志, 已截断的草稿混在里面:
                # 一次性拉最新一页覆盖同 seq 补全 (draft_repair_v1)。
                _repair_latest = bool(cached_by_seq) and not \
                    cache.get("draft_repair_v1")
                if backfill_min is not None:
                    after_seq = None
                elif _incomplete_seqs:
                    after_seq = min(_incomplete_seqs) - 1
                elif _repair_latest:
                    after_seq = None
                else:
                    after_seq = cached_max
                for _ in range(200):
                    body = {"limit": 50 if after_seq is not None
                            else _HISTORY_PAGE_LIMIT}
                    if session_id:
                        body["session_id"] = session_id
                    if after_seq is not None:
                        body["after_seq"] = after_seq
                    elif before_seq is not None:
                        body["before_seq"] = before_seq
                    raw = gw.call_json("chat.history", body=body)
                    if not isinstance(raw, dict):
                        raise RuntimeError(
                            "chat.history 返回形状无法识别")
                    events = raw.get("chat_events") or []
                    pages += 1
                    fetched_events += len(events)
                    has_more = bool(raw.get("has_more"))
                    revision = raw.get(
                        "transcript_revision", revision)
                    seqs = []
                    for ev in events:
                        if isinstance(ev, dict) and isinstance(
                                ev.get("seq"), (int, float)):
                            seqs.append(int(ev["seq"]))
                        normalized = _normalize_history_event(ev)
                        if normalized:
                            normalized["session_id"] = session_id
                            _old = cached_by_seq.get(
                                normalized["seq"]) or {}
                            if normalized.get("incomplete"):
                                _first = _old.get(
                                    "draft_first_seen") \
                                    if _old.get("incomplete") and \
                                    _old.get("text") == \
                                    normalized.get("text") else None
                                normalized["draft_first_seen"] = \
                                    _first or time.time()
                                # 无 status 的正式稿兜底: 同文
                                # 15 分钟不变视为完成, 不再每轮
                                # 回退游标重拉。
                                if time.time() - normalized[
                                        "draft_first_seen"] > 900:
                                    normalized["incomplete"] = False
                                    normalized["complete"] = True
                            cached_by_seq[normalized["seq"]] = \
                                normalized
                    if not events or not seqs:
                        break
                    if _repair_latest and backfill_min is None \
                            and not _incomplete_seqs:
                        break
                    if after_seq is not None:
                        nxt = max(seqs)
                        if not has_more or nxt <= after_seq:
                            break
                        after_seq = nxt
                        continue
                    if not has_more:
                        break
                    if cached_max is not None and \
                            min(seqs) <= cached_max and (
                            backfill_min is None
                            or min(seqs) <= backfill_min):
                        break
                    next_before = min(seqs)
                    if before_seq is not None and \
                            next_before >= before_seq:
                        break
                    before_seq = next_before
                if backfill_min is not None:
                    # 回填后仍无 options 的标记条目 (原始事件
                    # 无 widget 数据) 置空, 避免每轮重复全量拉。
                    for m in cached_by_seq.values():
                        m.setdefault("options", [])
                        m.setdefault(
                            "attachment_paths_checked", True)
                messages = [cached_by_seq[seq]
                            for seq in sorted(cached_by_seq)]
                new_cache = {
                    "version": 1,
                    "worker_id": wid,
                    "session_id": session_id,
                    "fetched_at": time.time(),
                    "transcript_revision": revision,
                    "has_more": has_more and cached_max is None,
                    "draft_repair_v1": True,
                    "messages": messages,
                }
                _save_history_cache(wid, new_cache, directory, session_id)
                _last_fail.pop((wid, session_id or ""), None)
                (log.info if fetched_events else log.debug)(
                    "proto history worker=%s pages=%s events=%s "
                    "messages=%s elapsed=%.3fs", wid, pages,
                    fetched_events, len(messages),
                    time.monotonic() - t0)
                return _history_result(
                    wid, new_cache, ok=True, status="ok", pages=pages,
                    fetched_events=fetched_events)
            except Exception as e:  # noqa: BLE001 - 有缓存则降级回缓存
                _last_fail[(wid, session_id or "")] = time.time()
                sess.invalidate()
                return _history_result(
                    wid, cache, ok=bool(cache.get("messages")),
                    status="proto_read_failed", pages=pages,
                    fetched_events=fetched_events,
                    error=ps.sanitize(
                        f"chat.history failed: {type(e).__name__}: {e}",
                        secrets_list),
                    cached=True)

    def fetch_history(worker_id, sync=True, session_id=None, bg=True,
                      _force_bg=False, priority=None, bg_min_age=None):
        """同步拉单飞 (21:38 实测同旁聊并发拉两遍各 20s+):
        同 (成员,会话) 并发同步只跑一遍, 其余等同一结果;
        缓存先显路径 (sync=False) 不受影响。"""
        if not sync:
            return _fetch_history_impl(
                worker_id, sync=False, session_id=session_id, bg=bg,
                _force_bg=_force_bg, priority=priority,
                bg_min_age=bg_min_age)
        key = (str(worker_id), session_id or "")
        with _bg_lock:
            holder = _sync_inflight.get(key)
            owner = holder is None
            if owner:
                holder = {"event": threading.Event(), "result": None}
                _sync_inflight[key] = holder
        if not owner:
            holder["event"].wait(120)
            if holder["result"] is not None:
                return holder["result"]
            return _fetch_history_impl(
                worker_id, sync=False, session_id=session_id, bg=False)
        try:
            holder["result"] = _fetch_history_impl(
                worker_id, sync=True, session_id=session_id, bg=bg,
                priority=priority)
            return holder["result"]
        finally:
            with _bg_lock:
                _sync_inflight.pop(key, None)
            holder["event"].set()

    def _hist_cache_age(worker_id, session_id=None):
        cache = _load_history_cache(
            str(worker_id), directory, session_id)
        fetched = float(cache.get("fetched_at") or 0)
        if not fetched:
            return None
        return max(0.0, time.time() - fetched)

    def _hist_refresh_bg(worker_id, min_age=3600):
        """历史缺失或超过 min_age 才入队增量同步。"""
        wid = str(worker_id)
        if not _resolve_enabled(enabled_flag, wid):
            return False
        age = _hist_cache_age(wid)
        if age is not None and age < min_age:
            return False
        fetch_history(wid, sync=False, _force_bg=True,
                      priority=-1)
        return True

    fetch_history.cache_age = _hist_cache_age
    fetch_history.refresh_bg = _hist_refresh_bg

    return fetch_history


# ---------- 私聊日志存储 ----------
def _empty_store() -> dict:
    return {"version": 1, "records": []}


def _load_store(path: str) -> dict:
    """读日志；不存在返回空结构，损坏抛 PrivateChatStoreError
    （绝不静默清空，以免下一次写覆盖历史/幂等记录）。持锁调用。"""
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except FileNotFoundError:
        return _empty_store()
    except (OSError, ValueError) as e:
        raise PrivateChatStoreError(
            f"私聊日志读取失败: {_sanitize_error(e)}")
    if not isinstance(obj, dict) or not isinstance(
            obj.get("records"), list):
        raise PrivateChatStoreError("私聊日志结构损坏: records 不是列表")
    return {"version": 1,
            "records": [r for r in obj["records"]
                        if isinstance(r, dict) and r.get("id")]}


def _save_store(store: dict, path: str) -> str:
    """原子写 600：同目录临时文件 + fsync + rename。持锁调用。"""
    parent = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(parent, exist_ok=True)
        payload = {"version": 1, "updated_at": _now_iso(),
                   "records": store["records"][-MAX_RECORDS:]}
        fd, tmp = tempfile.mkstemp(prefix=".private-chat-",
                                   suffix=".tmp", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as e:
        raise PrivateChatStoreError(
            f"私聊日志写入失败: {_sanitize_error(e)}")
    return path


def _clean_worker_id(worker_id) -> str:
    wid = str(worker_id or "").strip()
    if not _WORKER_ID_RE.match(wid):
        raise ValueError(f"非法 worker_id: {worker_id!r}")
    return wid


def _clean_session_id(session_id):
    if session_id is None:
        return None
    sid = str(session_id).strip()
    if not sid:
        return None
    if not _SESSION_ID_RE.match(sid):
        raise ValueError(f"非法 session_id: {session_id!r}")
    return sid


def _clean_message(message, field="message") -> str:
    if message is None or not isinstance(message, str):
        raise ValueError(f"{field} 必须是字符串")
    if not message.strip():
        raise ValueError(f"{field} 不能为空")
    if len(message) > _TEXT_INPUT_MAX:
        raise ValueError(f"{field} 过长（上限 {_TEXT_INPUT_MAX} 字）")
    return message


def _clean_idem(value):
    if value is None:
        return None
    key = str(value).strip()
    if not key:
        return None
    if len(key) > _IDEM_MAX:
        raise ValueError(f"idempotency_key 过长（上限 {_IDEM_MAX} 字）")
    return key


def _message_hash(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def _public_record(record) -> dict:
    return copy.deepcopy(record)


def list_private_log(worker_id=None, limit=100, path=None) -> list:
    """私聊日志（新到旧），可按技师过滤。文件损坏抛
    PrivateChatStoreError（聚合层内部读会降级，这里如实抛）。"""
    path = private_chat_path(path)
    with _lock_for(path):
        records = _load_store(path)["records"]
    if worker_id is not None:
        wid = str(worker_id)
        records = [r for r in records if str(r.get("worker_id")) == wid]
    limit = min(max(_to_int(limit, 100), 0), MAX_RECORDS)
    return [_public_record(r) for r in reversed(records[-limit:])] \
        if limit else []


def _send_result(record, duplicate=False) -> dict:
    status = record.get("status")
    return {
        "ok": bool(record.get("ok")) and status == "sent",
        "accepted": status in ("dispatching", "sent"),
        "status": status,
        "worker_id": record.get("worker_id"),
        "session_id": record.get("session_id"),
        "channel": record.get("channel"),
        "detail": record.get("detail"),
        "error": record.get("error"),
        "uncertain": bool(record.get("uncertain")),
        "safe_to_retry": bool(record.get("safe_to_retry")),
        "attempts": _to_int(record.get("attempts"), 1),
        "duplicate": bool(duplicate),
        "record_id": record.get("id"),
        "idempotency_key": record.get("idempotency_key"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "record": _public_record(record),
    }

def _clean_contract(contract):
    """交付要求归一：只留期望产出/验收标准等文本字段，脱敏截断。"""
    if contract is None:
        return None
    if not isinstance(contract, dict):
        raise ValueError("contract 必须是对象")
    out = {}
    for key in ("expected_output", "acceptance", "deliverable",
                "criteria", "note"):
        val = sanitize_text(contract.get(key), 1000)
        if val:
            out[key] = val
    return out or None


def _clean_attachments(attachments):
    """附件引用归一：只认上传接口回的 stored_name 等安全字段。"""
    if attachments is None:
        return []
    if not isinstance(attachments, list) or len(attachments) > 5:
        raise ValueError("attachments 必须是最多 5 项的数组")
    out = []
    for item in attachments:
        if not isinstance(item, dict):
            raise ValueError("attachments 每项必须是对象")
        stored = str(item.get("stored_name") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._\-\u4e00-\u9fff]{1,180}",
                            stored) or stored in (".", ".."):
            raise ValueError("附件 stored_name 不合法")
        rel = sanitize_text(item.get("rel_path"), 300)
        out.append({
            "name": sanitize_text(item.get("name"), 180) or stored,
            "stored_name": stored,
            "size": max(0, _to_int(item.get("size"))),
            "rel_path": rel,
            "direct": bool(item.get("direct"))
            and rel.startswith("workspace/"),
        })
    return out


def _compose_dispatch_text(message, contract, attachments, worker_id):
    """派发正文 = 原文 + 契约段 + 附件引用段（技师在对话里
    直接看到期望产出/验收与取文件路径；）。"""
    parts = [message]
    if contract:
        lines = []
        if contract.get("expected_output") or contract.get("deliverable"):
            lines.append("期望产出：" + (
                contract.get("expected_output")
                or contract.get("deliverable")))
        if contract.get("acceptance") or contract.get("criteria"):
            lines.append("验收标准：" + (
                contract.get("acceptance") or contract.get("criteria")))
        if contract.get("note"):
            lines.append("备注：" + contract["note"])
        if lines:
            parts.append("【交付要求】\n" + "\n".join(lines))
    for att in attachments or []:
        if att.get("direct") and str(
                att.get("rel_path") or "").startswith("workspace/"):
            # 直传已落目标成员工作区: 一行附件标记 (owner
            # 2026-12-18 定, 不再带展示话术), sandbox 标记让
            # musehub 私聊内联渲染播放器, 成员可直接用文件
            # (不经 服务器)。官方客户端用户消息不渲染 sandbox
            # 标记, 领队收到一行提示直接附链接展示 (规则在
            # pmo-dispatch 技能/dispatch-rules)。
            parts.append(
                f"【附件】{att['name']}（sandbox://{att['rel_path']}）")
        else:
            parts.append(
                f"【附件】{att['name']}（已存 服务器 交付目录 "
                f"{att.get('rel_path') or att['stored_name']}，"
                f"取文件：/files/{worker_id}/{att['stored_name']}）")
    return "\n\n".join(parts)


def _chat_upload_pending_path(deliveries_dir=None, pending_file=None):
    if pending_file:
        return pending_file
    env = os.environ.get(ENV_CHAT_UPLOAD_PENDING_FILE)
    if env:
        return env
    if os.path.isdir("/svcdata"):
        return DEFAULT_CHAT_UPLOAD_PENDING_FILE
    base = os.path.realpath(
        deliveries_dir or os.environ.get(ENV_DELIVERIES_DIR)
        or DEFAULT_DELIVERIES_DIR)
    return os.path.join(os.path.dirname(base),
                        ".chat-upload-pending.json")


def _load_chat_upload_pending(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        rows = data.get("pending") if isinstance(data, dict) else data
        return [r for r in rows if isinstance(r, dict)] \
            if isinstance(rows, list) else []
    except Exception:  # noqa: BLE001 - 无表/损坏按空表
        return []


def _save_chat_upload_pending(path, rows):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"pending": rows}, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _record_chat_upload_pending(ref, worker_id, deliveries_dir=None,
                                pending_file=None, group_id=None):
    """登记未发送附件待清理。私聊 ref 带 rel_path; 群聊 ref
    带 group_id + nas_rel_path (群聊/<群目录>/group-...), 显式
    group_id 优先。kind: group / private。"""
    ref = ref if isinstance(ref, dict) else {}
    gid = str(group_id or ref.get("group_id") or "").strip()
    kind = "group" if gid else str(ref.get("kind") or "private")
    if kind not in ("group", "private"):
        kind = "private"
    rel = str(ref.get("rel_path") or ref.get("nas_rel_path") or "")
    path = _chat_upload_pending_path(deliveries_dir, pending_file)
    with _pending_lock:
        rows = [r for r in _load_chat_upload_pending(path)
                if r.get("stored_name") != ref["stored_name"]]
        row = {"stored_name": ref["stored_name"],
               "rel_path": rel,
               "worker_id": str(worker_id),
               "kind": kind,
               "at": time.time()}
        if gid:
            row["group_id"] = gid
        rows.append(row)
        _save_chat_upload_pending(path, rows)
    return row


def _clear_chat_upload_pending(stored_names, deliveries_dir=None,
                               pending_file=None):
    names = {str(n) for n in (stored_names or []) if n}
    if not names:
        return 0
    path = _chat_upload_pending_path(deliveries_dir, pending_file)
    with _pending_lock:
        rows = _load_chat_upload_pending(path)
        kept = [r for r in rows
                if r.get("stored_name") not in names]
        if len(kept) != len(rows):
            _save_chat_upload_pending(path, kept)
        return len(rows) - len(kept)


def cleanup_expired_chat_uploads(deliveries_dir=None,
                                 pending_file=None,
                                 max_age_s=CHAT_UPLOAD_PENDING_TTL_S,
                                 now=None):
    """删超过 TTL 未发送的附件 (文件+待发送登记), 返回删除数。
    私聊只删交付目录内的 inbox- 文件; 群聊 (kind=group/带
    group_id/group- 前缀) 只删 deliveries/群聊/ 内的登记文件。
    路径穿越/软链出界一律不删文件、保留登记待人工核。"""
    base = os.path.realpath(
        deliveries_dir or os.environ.get(ENV_DELIVERIES_DIR)
        or DEFAULT_DELIVERIES_DIR)
    group_base = os.path.join(base, "群聊")
    path = _chat_upload_pending_path(deliveries_dir, pending_file)
    cutoff = (now if now is not None else time.time()) - max_age_s
    removed = 0
    with _pending_lock:
        rows = _load_chat_upload_pending(path)
        kept = []
        for r in rows:
            expired = float(r.get("at") or 0) <= cutoff
            rel = str(r.get("rel_path") or r.get("nas_rel_path")
                      or "")
            name = str(r.get("stored_name") or "")
            is_group = (r.get("kind") == "group"
                        or bool(r.get("group_id"))
                        or name.startswith("group-"))
            if expired and rel and name \
                    and os.path.basename(name) == name:
                if is_group and name.startswith("group-"):
                    root = group_base
                elif not is_group and name.startswith("inbox-"):
                    root = base
                else:
                    root = None
                if root is not None:
                    dest = os.path.realpath(os.path.join(base, rel))
                    if os.path.commonpath([root, dest]) == root \
                            and os.path.basename(dest) == name:
                        try:
                            os.unlink(dest)
                            removed += 1
                        except OSError:
                            pass
                        continue  # 过期登记销账 (文件已不在也清)
            kept.append(r)
        if len(kept) != len(rows):
            _save_chat_upload_pending(path, kept)
    return removed

def save_chat_upload(worker_id, label, filename, chunks,
                     deliveries_dir=None, pending_file=None):
    """流式保存私聊附件到交付目录，返回引用 dict。
    chunks: 可迭代 bytes；超限抛 ValueError 并删半成品。"""
    wid = _clean_worker_id(worker_id)
    base = os.path.realpath(
        deliveries_dir or os.environ.get(ENV_DELIVERIES_DIR)
        or DEFAULT_DELIVERIES_DIR)
    safe_label = re.sub(r"[/\\]", "_", str(label or wid)).strip()
    if safe_label in ("", ".", ".."):
        safe_label = wid
    label_dir = os.path.realpath(os.path.join(base, safe_label))
    if os.path.commonpath([base, label_dir]) != base:
        raise ValueError("交付目录路径不合法")
    raw_name = os.path.basename(str(filename or "file")).strip()
    safe_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_",
                       raw_name)[:120].strip("._") or "file"
    stamp = datetime.now(_TZ).strftime("%Y%m%d%H%M%S")
    stored = f"inbox-{stamp}-{uuid.uuid4().hex[:6]}-{safe_name}"
    os.makedirs(label_dir, exist_ok=True)
    dest = os.path.join(label_dir, stored)
    tmp = dest + ".part"
    size = 0
    digest = hashlib.sha256()
    try:
        with open(tmp, "wb") as fh:
            for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > CHAT_UPLOAD_MAX_BYTES:
                    raise ValueError(
                        f"文件超过上限 {CHAT_UPLOAD_MAX_BYTES // 1048576}MB")
                digest.update(chunk)
                fh.write(chunk)
        if size == 0:
            raise ValueError("文件为空")
        os.replace(tmp, dest)
        os.chmod(dest, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    ref = {"name": raw_name, "stored_name": stored, "size": size,
           "sha256": digest.hexdigest(),
           "rel_path": f"{safe_label}/{stored}",
           "fetch_path": f"/files/{wid}/{stored}"}
    try:
        _record_chat_upload_pending(ref, wid, deliveries_dir,
                                    pending_file)
    except Exception:  # noqa: BLE001 - 登记失败不丢已传文件
        log.warning("chat upload pending record failed wid=%s", wid)
    return ref


_UNCERTAIN_SEND_ERRORS = frozenset({
    "proto_uncertain", "send_error_uncertain", "sent_unconfirmed",
    "duplicate_suspected", "send_uncertain", "uncertain",
})
_SAFE_SEND_ERRORS = frozenset({
    "busy", "browser_restart_failed", "dispatch_missing",
    "not_in_main_chat", "proxy_failed", "session_expired",
    "side_chat_proto_failed", "side_chat_proto_unavailable",
    "unknown_worker", "pre_send_error", "disabled",
    "missing_session_cookie", "cookie_fetch_failed", "not_enrolled",
    "attachment_unavailable", "no_session", "unknown_member",
})
_STALE_DISPATCHING_S = 600


def _classify_send_outcome(raw, *, exception=False, missing=False):
    """把派发结果分成 sent / 安全失败 / 结果不确定。

    只有明确证明未发出的失败才 safe_to_retry；进入派发后抛错、
    协议不确定、重复嫌疑一律不自动/手动重发，先用历史对账。"""
    if missing:
        return {"ok": False, "status": "failed", "channel": None, "error": "dispatch_missing",
                "uncertain": False, "safe_to_retry": True,
                "detail": "dispatch_fn 未注入，只记日志未发送"}
    if exception:
        detail = sanitize_text(raw, _DETAIL_MAX) or "dispatch failed"
        return {"ok": False, "status": "uncertain", "channel": None, "error": "send_error_uncertain",
                "uncertain": True, "safe_to_retry": False,
                "detail": "发送结果不确定，可能已发出，请先核对历史："
                          + detail}
    if isinstance(raw, bool):
        if raw:
            return {"ok": True, "status": "sent", "channel": None, "error": None,
                    "uncertain": False, "safe_to_retry": False,
                    "detail": None}
        return {"ok": False, "status": "uncertain", "channel": None, "error": "send_error_uncertain",
                "uncertain": True, "safe_to_retry": False,
                "detail": "发送结果不确定，可能已发出，请先核对历史"}
    if not isinstance(raw, dict):
        return {"ok": False, "status": "uncertain", "channel": None, "error": "send_error_uncertain",
                "uncertain": True, "safe_to_retry": False,
                "detail": "发送结果不确定，可能已发出，请先核对历史"}
    ok = bool(raw.get("ok"))
    error = sanitize_text(raw.get("error") or raw.get("status"), 128) or None
    detail = sanitize_text(
        raw.get("detail") or raw.get("error") or raw.get("status"),
        _DETAIL_MAX) or None
    if ok:
        return {"ok": True, "status": "sent",
                "channel": sanitize_text(raw.get("channel"), 64) or None,
                "error": None, "uncertain": False,
                "safe_to_retry": False, "detail": detail,
                "_actual_session_id": raw.get("session_id")}
    uncertain = bool(raw.get("uncertain") or raw.get("duplicate_suspected")
                     or error in _UNCERTAIN_SEND_ERRORS
                     or (detail and ("发送结果不确定" in detail
                                     or "可能已发出" in detail)))
    safe = bool(not uncertain and (
        raw.get("safe_to_retry") or raw.get("safe_to_fallback")
        or error in _SAFE_SEND_ERRORS))
    return {"ok": False,
            "status": "uncertain" if uncertain else "failed",
            "channel": sanitize_text(raw.get("channel"), 64) or None,
            "error": error or ("send_error_uncertain" if uncertain
                               else "send_failed"),
            "uncertain": uncertain, "safe_to_retry": safe,
            "detail": detail or ("发送结果不确定，可能已发出，请先核对历史"
                                 if uncertain else "发送失败"),
            "_actual_session_id": raw.get("session_id")}


def _expire_stale_dispatching(record, now_ts=None):
    if record.get("status") != "dispatching":
        return False
    updated = _ts_sort(record.get("updated_at") or record.get("created_at"))
    now_ts = time.time() if now_ts is None else now_ts
    if not updated or now_ts - updated <= _STALE_DISPATCHING_S:
        return False
    record.update({
        "ok": False, "status": "uncertain",
        "error": "send_error_uncertain", "uncertain": True,
        "safe_to_retry": False,
        "detail": "发送确认超时，结果不确定，可能已发出；请核对历史，不要重复发送",
        "updated_at": _now_iso()})
    return True


def _prepare_send(worker_id, message, session_id=None,
                  dispatch_fn=None, idempotency_key=None, *,
                  path=None, ctx=None, contract=None,
                  sensitive=False, attachments=None, source=None,
                  retry_failed=False):
    wid = _clean_worker_id(worker_id)
    message = _clean_message(message)
    sid = _clean_session_id(session_id)
    idem = _clean_idem(idempotency_key)
    contract = _clean_contract(contract)
    attachments = _clean_attachments(attachments)
    sensitive = bool(sensitive)
    if dispatch_fn is None:
        dispatch_fn = _ctx_get(ctx, "dispatch_fn")
    if path is None:
        path = _ctx_get(ctx, "private_chat_file")
    path = private_chat_path(path)
    dispatch_text = _compose_dispatch_text(
        message, contract, attachments, wid)
    msg_hash = _message_hash(json.dumps(
        {"m": message, "c": contract, "a": attachments,
         "s": sensitive}, ensure_ascii=False, sort_keys=True))
    lock = _lock_for(path)
    with lock:
        store = _load_store(path)
        if idem:
            for record in store["records"]:
                if not (record.get("kind") == "send"
                        and str(record.get("worker_id")) == wid
                        and record.get("idempotency_key") == idem):
                    continue
                if record.get("message_hash") != msg_hash \
                        or record.get("session_id") != sid:
                    raise IdempotencyConflict(
                        "idempotency_key 已用于另一条私聊"
                        f"（worker={wid}）")
                if _expire_stale_dispatching(record):
                    _save_store(store, path)
                can_retry = bool(
                    retry_failed and record.get("status") == "failed"
                    and record.get("safe_to_retry")
                    and not record.get("uncertain"))
                if not can_retry:
                    return {"duplicate": True,
                            "result": _send_result(record, duplicate=True),
                            "record": copy.deepcopy(record)}
                now = _now_iso()
                record.update({
                    "status": "dispatching", "ok": False,
                    "channel": None, "detail": None,
                    "error": None, "uncertain": False,
                    "safe_to_retry": False,
                    "attempts": _to_int(record.get("attempts"), 1) + 1,
                    "updated_at": now})
                _save_store(store, path)
                return {"duplicate": False, "record_id": record["id"],
                        "worker_id": wid, "session_id": sid,
                        "message": message,
                        "dispatch_text": dispatch_text,
                        "dispatch_fn": dispatch_fn,
                        "idempotency_key": idem, "path": path,
                        "ctx": ctx, "contract": contract,
                        "sensitive": sensitive,
                        "attachments": attachments, "source": source,
                        "created_at": record.get("created_at"),
                        "record": copy.deepcopy(record)}
        now = _now_iso()
        record = {
            "id": "pc-" + uuid.uuid4().hex[:16],
            "kind": "send", "worker_id": wid, "session_id": sid,
            "text": ("[敏感消息，原文未存日志]" if sensitive
                     else sanitize_text(message)),
            "sensitive": sensitive,
            "source": sanitize_text(source, 64) or "admin_private_chat",
            "contract": contract, "attachments": attachments,
            "message_hash": msg_hash, "idempotency_key": idem,
            "status": "dispatching", "ok": False, "channel": None, "detail": None, "error": None,
            "uncertain": False, "safe_to_retry": False, "attempts": 1,
            "unread": False, "read": True,
            "created_at": now, "updated_at": now,
        }
        store["records"].append(record)
        _save_store(store, path)
        return {"duplicate": False, "record_id": record["id"],
                "worker_id": wid, "session_id": sid,
                "message": message, "dispatch_text": dispatch_text,
                "dispatch_fn": dispatch_fn,
                "idempotency_key": idem, "path": path, "ctx": ctx,
                "contract": contract, "sensitive": sensitive,
                "attachments": attachments, "source": source,
                "created_at": now, "record": copy.deepcopy(record)}


def _complete_send(prepared):
    if prepared.get("duplicate"):
        return prepared["result"]
    wid = prepared["worker_id"]; sid = prepared["session_id"]
    dispatch_fn = prepared.get("dispatch_fn")
    if not callable(dispatch_fn):
        outcome = _classify_send_outcome(None, missing=True)
    else:
        try:
            raw = _call_provider(
                dispatch_fn, wid, prepared["dispatch_text"], sid,
                {"contract": prepared.get("contract"),
                 "sensitive": prepared.get("sensitive"),
                 "attachments": prepared.get("attachments"),
                 "idempotency_key": prepared.get("idempotency_key"),
                 "source": prepared.get("source") or "admin_private_chat",
                 "is_leader": wid == "leader"})
            outcome = _classify_send_outcome(raw)
        except Exception as e:
            outcome = _classify_send_outcome(
                f"dispatch failed: {type(e).__name__}: {e}",
                exception=True)
    actual_sid = outcome.pop("_actual_session_id", None)
    if actual_sid is not None and str(actual_sid) != str(sid or ""):
        note = f"实际 session_id={actual_sid}"
        outcome["detail"] = (f"{outcome['detail']}；{note}"
                             if outcome.get("detail") else note)
    path = prepared["path"]; lock = _lock_for(path)
    with lock:
        store = _load_store(path)
        for record in store["records"]:
            if record.get("id") != prepared["record_id"]:
                continue
            if record.get("status") == "sent" and record.get("ok"):
                return _send_result(record)
            record.update(outcome)
            record["updated_at"] = _now_iso()
            _save_store(store, path)
            if outcome["ok"]:
                try:
                    _clear_chat_upload_pending(
                        [a.get("stored_name")
                         for a in prepared.get("attachments") or []],
                        _ctx_get(prepared.get("ctx"), "deliveries_dir"))
                except Exception:
                    log.warning("chat upload pending clear failed")
            return _send_result(record)
        ghost = {"id": prepared["record_id"], "kind": "send",
                 "worker_id": wid, "session_id": sid,
                 "idempotency_key": prepared.get("idempotency_key"),
                 "created_at": prepared.get("created_at"),
                 "updated_at": _now_iso(), "attempts": 1, **outcome}
        return _send_result(ghost)


def send_private(worker_id, message, session_id=None, dispatch_fn=None,
                 idempotency_key=None, *, path=None, ctx=None,
                 contract=None, sensitive=False,
                 attachments=None, source=None,
                 retry_failed=False) -> dict:
    """同步发送（定时/内部调用保持原语义）。"""
    prepared = _prepare_send(
        worker_id, message, session_id=session_id,
        dispatch_fn=dispatch_fn, idempotency_key=idempotency_key,
        path=path, ctx=ctx, contract=contract, sensitive=sensitive,
        attachments=attachments, source=source,
        retry_failed=retry_failed)
    return _complete_send(prepared)


def send_private_async(worker_id, message, session_id=None,
                       dispatch_fn=None, idempotency_key=None, *,
                       path=None, ctx=None, contract=None,
                       sensitive=False, attachments=None, source=None,
                       retry_failed=False) -> dict:
    """先落 dispatching 记录并立即返回，后台完成真实派发确认。"""
    prepared = _prepare_send(
        worker_id, message, session_id=session_id,
        dispatch_fn=dispatch_fn, idempotency_key=idempotency_key,
        path=path, ctx=ctx, contract=contract, sensitive=sensitive,
        attachments=attachments, source=source,
        retry_failed=retry_failed)
    if prepared.get("duplicate"):
        return prepared["result"]
    def run():
        try:
            _complete_send(prepared)
        except Exception:
            log.exception("async private send completion failed wid=%s",
                          prepared.get("worker_id"))
    threading.Thread(target=run, daemon=True,
                     name=f"private-send-{prepared['worker_id']}").start()
    return _send_result(prepared["record"])


def send_status(worker_id, idempotency_key, *, path=None, ctx=None):
    """按成员+幂等键查发送状态；无记录返回 None。"""
    wid = _clean_worker_id(worker_id)
    idem = _clean_idem(idempotency_key)
    if not idem:
        raise ValueError("idempotency_key 不能为空")
    if path is None:
        path = _ctx_get(ctx, "private_chat_file")
    path = private_chat_path(path)
    with _lock_for(path):
        store = _load_store(path)
        for record in reversed(store["records"]):
            if record.get("kind") == "send" \
                    and str(record.get("worker_id")) == wid \
                    and record.get("idempotency_key") == idem:
                if _expire_stale_dispatching(record):
                    _save_store(store, path)
                return _send_result(record)
    return None


def _norm_match_text(value):
    text = str(value or "")
    text = re.sub(r"【附件】.*?取文件：[^\s）]+）", "", text,
                  flags=re.S)
    text = re.sub(r"附件下载（24 小时有效）：\S+", "", text)
    text = re.sub(r"【交付要求】.*", "", text, flags=re.S)
    return re.sub(r"\s+", "", text).strip()


def reconcile_send_records(worker_id, proto_messages, session_id=None,
                           *, path=None, ctx=None) -> int:
    """用协议历史把 dispatching/uncertain/failed 对账为 sent。"""
    wid = _clean_worker_id(worker_id)
    sid = _clean_session_id(session_id)
    if path is None:
        path = _ctx_get(ctx, "private_chat_file")
    path = private_chat_path(path)
    owners = []
    for msg in proto_messages or []:
        if not isinstance(msg, dict):
            continue
        kind = str(msg.get("kind") or msg.get("role") or "")
        if kind not in ("owner", "user"):
            continue
        msg_sid = msg.get("session_id") or None
        if msg_sid != sid:
            continue
        text = str(msg.get("text") or "")
        names = set()
        if msg.get("file"):
            names.add(str(msg["file"]))
        for att in msg.get("attachments") or []:
            if isinstance(att, dict):
                for key in ("stored_name", "name", "rel_path", "file"):
                    if att.get(key):
                        names.add(str(att[key]))
            elif att:
                names.add(str(att))
        owners.append({"text": text, "norm": _norm_match_text(text),
                       "at": _ts_sort(msg.get("at") or msg.get("created_at")),
                       "names": names})
    if not owners:
        return 0
    changed = 0
    with _lock_for(path):
        store = _load_store(path)
        for record in store["records"]:
            if record.get("kind") != "send" \
                    or str(record.get("worker_id")) != wid \
                    or (record.get("session_id") or None) != sid \
                    or record.get("status") not in (
                        "dispatching", "uncertain", "failed"):
                continue
            created = _ts_sort(record.get("created_at"))
            rec_norm = "" if record.get("sensitive") else \
                _norm_match_text(record.get("text"))
            stored = {str(a.get("stored_name"))
                      for a in record.get("attachments") or []
                      if isinstance(a, dict) and a.get("stored_name")}
            matched = False
            for owner in owners:
                if created and owner["at"] and not (
                        created - 300 <= owner["at"] <= created + 3600):
                    continue
                if stored and (stored & owner["names"] or any(
                        name and name in owner["text"] for name in stored)):
                    matched = True; break
                if rec_norm and owner["norm"] and (
                        rec_norm == owner["norm"]
                        or rec_norm in owner["norm"]
                        or owner["norm"] in rec_norm):
                    matched = True; break
            if not matched:
                continue
            record.update({
                "ok": True, "status": "sent", "error": None,
                "uncertain": False, "safe_to_retry": False,
                "channel": record.get("channel") or "proto",
                "detail": "历史对账确认已发送",
                "updated_at": _now_iso()})
            changed += 1
            try:
                _clear_chat_upload_pending(
                    list(stored), _ctx_get(ctx, "deliveries_dir"))
            except Exception:
                pass
        if changed:
            _save_store(store, path)
    return changed

def record_reply(worker_id, text, session_id=None, *, path=None,
                 ctx=None, idempotency_key=None, at=None) -> dict:
    """记录一条成员回流回复（旁聊回复到达时协调者调用）。

    落私聊日志、计未读（read=False），聚合时进最近回复/未读
    角标；mark_read 后清。idempotency_key 同技师重复回流返回
    已有记录不重复计未读。返回记录 dict。"""
    wid = _clean_worker_id(worker_id)
    text = _clean_message(text, field="text")
    sid = _clean_session_id(session_id)
    idem = _clean_idem(idempotency_key)
    if path is None:
        path = _ctx_get(ctx, "private_chat_file")
    path = private_chat_path(path)
    with _lock_for(path):
        store = _load_store(path)
        if idem:
            for record in store["records"]:
                if record.get("kind") == "reply" \
                        and str(record.get("worker_id")) == wid \
                        and record.get("idempotency_key") == idem:
                    return _public_record(record)
        now = _norm_ts(at) or _now_iso()
        record = {
            "id": "pc-" + uuid.uuid4().hex[:16],
            "kind": "reply",
            "worker_id": wid,
            "session_id": sid,
            "text": sanitize_text(text),
            "message_hash": _message_hash(text),
            "idempotency_key": idem,
            "status": "received",
            "ok": True,
            "channel": None,
            "detail": None,
            "unread": True,
            "read": False,
            "created_at": now,
            "updated_at": now,
        }
        store["records"].append(record)
        _save_store(store, path)
        return _public_record(record)


def mark_read(worker_id, session_id=None, *, path=None, ctx=None) -> int:
    """把某技师（可限定旁聊 session_id）的回流回复标已读，
    返回清掉的未读条数。session_id=None 清全部（含旁聊）。"""
    wid = _clean_worker_id(worker_id)
    sid = _clean_session_id(session_id)
    if path is None:
        path = _ctx_get(ctx, "private_chat_file")
    path = private_chat_path(path)
    cleared = 0
    with _lock_for(path):
        store = _load_store(path)
        for record in store["records"]:
            if record.get("kind") != "reply" \
                    or str(record.get("worker_id")) != wid \
                    or not record.get("unread"):
                continue
            if sid is not None and record.get("session_id") != sid:
                continue
            record["unread"] = False
            record["read"] = True
            record["updated_at"] = _now_iso()
            cleared += 1
        if cleared:
            _save_store(store, path)
    return cleared


def clear_private_log(worker_id, *, path=None, ctx=None) -> int:
    """清空某技师的后台本地私聊日志，返回删除条数。

    只删 private-chat-log.json 里该 worker 的记录；不删成员
    对话。owner 2026-12-16 三点菜单「清空聊天记录」。
    """
    wid = _clean_worker_id(worker_id)
    if path is None:
        path = _ctx_get(ctx, "private_chat_file")
    path = private_chat_path(path)
    with _lock_for(path):
        store = _load_store(path)
        before = len(store["records"])
        store["records"] = [
            r for r in store["records"]
            if str(r.get("worker_id")) != wid]
        removed = before - len(store["records"])
        if removed:
            _save_store(store, path)
    return removed


# ---------- 聚合数据源（全部降级不抛） ----------


def _fetch_side_chats(wid, ctx, errors):
    """-> (side_chats, main_info, status)。provider 缺失/协议关
    返回 disabled 占位；抛错降级 error。"""
    provider = _ctx_first(ctx, ("sessions_provider", "proto_sessions",
                                "sessions"))
    if not callable(provider):
        fetch_cookies = _ctx_get(ctx, "fetch_cookies")
        if callable(fetch_cookies):
            provider = sessions_factory(
                fetch_cookies=fetch_cookies,
                get_workers=_ctx_get(ctx, "get_workers"),
                gateway_factory=_ctx_get(ctx, "gateway_factory"),
                enabled_flag=_ctx_first(
                    ctx, ("enabled_flag", "enabled", "proto_enabled",
                          "protocol_enabled")))
    if not callable(provider):
        return [], None, "disabled"
    try:
        try:
            raw = provider(wid, wait=False,
                           bg=bool(_ctx_get(ctx, "_sessions_bg", True)))
        except TypeError:
            raw = _call_provider(provider, wid)
    except Exception as e:  # noqa: BLE001 - 降级不抛
        errors["sessions"] = _sanitize_error(
            f"sessions_provider failed: {type(e).__name__}: {e}")
        return [], None, "error"
    if isinstance(raw, dict) and ("status" in raw or "ok" in raw) \
            and ("side_chats" in raw
                 or _session_items(raw) is None):
        status = str(raw.get("status")
                     or ("ok" if raw.get("ok") else "error"))
        if raw.get("error"):
            errors["sessions"] = _sanitize_error(raw.get("error"))
        side, main_info = _parse_sessions_full(raw.get("side_chats") or [])
        raw_main = raw.get("main")
        if main_info is None and isinstance(raw_main, dict):
            _, main_info = _parse_sessions_full([raw_main])
        return _apply_aliases(wid, side, ctx), main_info, status
    side, main_info = _parse_sessions_full(raw)
    return _apply_aliases(wid, side, ctx), main_info, "ok"


def _fetch_log_records(wid, ctx, errors):
    """私聊日志里该技师的记录（旧到新）。ctx private_chat_file
    为 False 时跳过日志源；文件损坏降级记 errors。"""
    if _ctx_has(ctx, "private_chat_file") \
            and _ctx_get(ctx, "private_chat_file") is False:
        return []
    path = private_chat_path(_ctx_get(ctx, "private_chat_file"))
    try:
        with _lock_for(path):
            records = _load_store(path)["records"]
    except PrivateChatStoreError as e:
        errors["private_chat_log"] = _sanitize_error(e)
        return []
    return [r for r in records if str(r.get("worker_id")) == wid]


# ---------- IM 时间线（真实数据合并，不造假） ----------
_TIMELINE_MAX = 2000


def _dedupe_key(text, at):
    norm = re.sub(r"\s+", "", str(text or ""))[:80]
    minute = str(at or "")[:16]
    return (norm, minute) if norm else None


def _build_timeline(records):
    """合并私聊日志（主人派发/成员回流）为 IM 气泡时间线。"""
    messages = []
    seen = set()

    def push(entry):
        key = _dedupe_key(entry.get("text"), entry.get("at"))
        if entry.get("kind") == "worker" and key and key in seen:
            return
        if key:
            seen.add(key)
        messages.append(entry)

    for record in records or []:
        kind = record.get("kind")
        if kind not in ("send", "reply"):
            continue
        push({
            "id": record.get("id"),
            "kind": "owner" if kind == "send" else "worker",
            "source": record.get("source") or "private_log",
            "text": sanitize_text(record.get("text"),
                                  _TEXT_STORE_MAX) or None,
            "at": _norm_ts(record.get("created_at")),
            "session_id": record.get("session_id"),
            "channel": record.get("channel"),
            "status": record.get("status"),
            "detail": sanitize_text(record.get("detail"),
                                    _DETAIL_MAX) or None,
            "file": ((record.get("attachments") or [{}])[0]
                     .get("name") if record.get("attachments")
                     else None),
            "attachments": record.get("attachments") or [],
            "contract": record.get("contract"),
            "sensitive": bool(record.get("sensitive")),
            "unread": bool(record.get("unread")),
        })
    messages = [m for m in messages if m.get("text") or m.get("file")]
    messages.sort(key=lambda m: (_ts_sort(m.get("at")),
                                 0 if m.get("kind") == "owner" else 1))
    return messages[-_TIMELINE_MAX:]


def _merge_proto_history(local_messages, proto_messages):
    """协议全量历史为主，本地日志只补协议里没有的
    最近条目。去重按 kind + 去空白文本前缀（本地条目可能是
    摘要截断），避免同一派发/回复在时间线出现两遍。"""
    if not proto_messages:
        return local_messages
    merged = list(proto_messages)
    proto_norm = []
    for msg in proto_messages:
        norm = re.sub(r"\s+", "", str(msg.get("text") or ""))
        if norm:
            proto_norm.append((msg.get("kind"), norm))
    for msg in local_messages or []:
        norm = re.sub(r"\s+", "", str(msg.get("text") or ""))
        duplicate = False
        if norm:
            probe = norm[:80]
            for kind, proto_text in proto_norm:
                if kind != msg.get("kind"):
                    continue
                if probe and (probe in proto_text or
                              proto_text[:80] in norm):
                    duplicate = True
                    break
        if not duplicate:
            merged.append(msg)
    merged.sort(key=lambda m: (_ts_sort(m.get("at")),
                               m.get("seq") or 0,
                               0 if m.get("kind") == "owner" else 1))
    return merged[-_TIMELINE_MAX:]


# ---------- 聚合 ----------
LEADER_ID = "leader"


def _leader_info(ctx):
    """领队信息（ctx get_leader 可调用/字典）；无领队返回 None。"""
    raw = _ctx_get(ctx, "get_leader", "leader")
    if callable(raw):
        try:
            raw = raw()
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(raw, dict):
        return None
    if not (raw.get("account_id") or raw.get("label")):
        return None
    return {"worker_id": LEADER_ID,
            "label": str(raw.get("label") or "领队"),
            "account_id": raw.get("account_id"),
            "status": raw.get("status") or "",
            "quota": raw.get("quota") if isinstance(
                raw.get("quota"), dict) else None,
            "is_leader": True}


def worker_conversations(worker_id, ctx=None, **providers) -> dict:
    """一位成员的私聊聚合（主对话 + 旁聊）。

    ctx providers（dict 或对象，全部可选，缺失降级不抛）：
      get_workers / workers        名单与 label
      sessions_provider(wid)       旁聊列表（sessions_factory 产物
                                   或裸 sessions.list 返回体）
      fetch_cookies (+gateway_factory/enabled_flag)
                                   无 sessions_provider 时现造工厂
      private_chat_file            私聊日志路径（False 跳过日志源）
      protocol_enabled             协议开关明示（缺省 False）
      dispatch_fn                  只影响 dispatch_configured 明示
    providers 关键字与 ctx 同名键合并（关键字优先），方便直调：
    worker_conversations("member-1", sessions_provider=..., ...)。"""
    wid = str(worker_id or "").strip()
    merged = dict(ctx) if isinstance(ctx, dict) else {}
    if ctx is not None and not isinstance(ctx, dict):
        for key in ("check_session", "render_shell", "get_workers",
                    "workers", "sessions_provider", "fetch_cookies",
                    "gateway_factory", "enabled_flag", "enabled",
                    "proto_enabled", "protocol_enabled", "dispatch_fn",
                    "private_chat_file",
                    "history_provider", "proto_history_dir",
                    "_history_sync"):
            if hasattr(ctx, key):
                merged[key] = getattr(ctx, key)
    merged.update(providers)
    ctx = merged
    errors = {}
    workers, _injected, workers_error = _workers_from_ctx(ctx)
    if workers_error:
        errors["workers"] = workers_error
    leader = _leader_info(ctx) if wid == LEADER_ID else None
    member_cfg = (workers or {}).get(wid) or {}
    is_leader = bool(leader or member_cfg.get("is_leader")
                     or wid == LEADER_ID)
    dispatch_enabled = not is_leader
    label = (leader["label"] if leader
             else _worker_label(workers, wid))

    side_chats, main_info, side_status = _fetch_side_chats(
        wid, ctx, errors)
    records = _fetch_log_records(wid, ctx, errors)

    # 私聊日志：主对话回复候选 + 旁聊回复回填 + 未读。
    main_candidates = []
    log_main_unread = 0
    side_log_unread = {}
    side_by_id = {s["session_id"]: s for s in side_chats}
    for record in records:
        if record.get("kind") != "reply":
            continue
        text = sanitize_text(record.get("text"), _SUMMARY_MAX)
        at = _norm_ts(record.get("created_at"))
        sid = record.get("session_id")
        if sid:
            side = side_by_id.get(sid)
            if side is not None:
                if record.get("unread"):
                    side["unread"] = _to_int(side.get("unread")) + 1
                    side_log_unread[sid] = \
                        side_log_unread.get(sid, 0) + 1
                if text and _ts_sort(at) >= _ts_sort(side.get("last_at")):
                    side["last_reply"] = text
                    side["last_at"] = at
            continue
        if record.get("unread"):
            log_main_unread += 1
        if text:
            main_candidates.append({"text": text, "at": at,
                                    "unread": bool(record.get("unread"))})
    if main_info and main_info.get("last_reply"):
        main_candidates.append({"text": main_info["last_reply"],
                                "at": main_info.get("last_at"),
                                "unread": False})
    last_reply, last_at = None, None
    if main_candidates:
        best = max(main_candidates, key=lambda c: _ts_sort(c.get("at")))
        last_reply, last_at = best.get("text") or None, best.get("at")
    if last_at is None and main_info:
        last_at = main_info.get("last_at")

    local_unread = log_main_unread
    proto_main_unread = _to_int((main_info or {}).get("unread"), 0)
    main_unread = max(local_unread, proto_main_unread)
    side_unread = sum(_to_int(s.get("unread")) for s in side_chats)

    mode = _dispatch_mode(ctx, wid)
    messages = _build_timeline(records)
    proto_history = None
    if True:  # 领队入灰度后同样走协议历史 (owner 2026-12-16 扩全队)
        provider = _ctx_get(ctx, "history_provider")
        if not callable(provider) and callable(
                _ctx_get(ctx, "fetch_cookies")):
            provider = history_factory(
                fetch_cookies=_ctx_get(ctx, "fetch_cookies"),
                get_workers=_ctx_get(ctx, "get_workers"),
                gateway_factory=_ctx_get(ctx, "gateway_factory"),
                enabled_flag=_ctx_first(
                    ctx, ("enabled_flag", "enabled", "proto_enabled",
                          "protocol_enabled")),
                directory=_ctx_get(ctx, "proto_history_dir"))
        if callable(provider):
            target_session = _ctx_get(ctx, "_session_id") or None
            try:
                proto_history = provider(
                    wid, sync=bool(_ctx_get(ctx, "_history_sync", True)),
                    session_id=target_session,
                    bg=bool(_ctx_get(ctx, "_history_bg", True)),
                    _force_bg=bool(_ctx_get(
                        ctx, "_history_force_bg", False)))
            except TypeError:
                try:
                    proto_history = provider(wid)
                except Exception as e:  # noqa: BLE001
                    errors["proto_history"] = _sanitize_error(e)
            except Exception as e:  # noqa: BLE001
                errors["proto_history"] = _sanitize_error(e)
            if isinstance(proto_history, dict):
                try:
                    reconcile_send_records(
                        wid, proto_history.get("messages") or [],
                        session_id=target_session, ctx=ctx)
                except Exception:
                    log.warning("send history reconcile failed wid=%s", wid)
                if proto_history.get("error"):
                    errors["proto_history"] = _sanitize_error(
                        proto_history["error"])
                if _ctx_get(ctx, "_summary"):
                    # 摘要不合并 499 条历史（首屏只用最近一条）：
                    # 协议尾条比本地新才补进时间线尾。
                    tail = (proto_history.get("messages") or [])[-1:]
                    if tail:
                        messages = _merge_proto_history(
                            messages, tail)
                else:
                    local = messages
                    if target_session:
                        local = [m for m in messages
                                 if m.get("session_id")
                                 == target_session]
                    messages = _merge_proto_history(
                        local, proto_history.get("messages") or [])
                # 历史元数据不重复带全文 messages 给前端。
                proto_history = {
                    k: v for k, v in proto_history.items()
                    if k != "messages"}
                # 打开详情即已读该会话 (跨成员未读水位)。
                # 预取 peek 只读: 总览切私聊默认打开领队主会话
                # 时会预取全部旁聊, 不能顺手清旁聊计数
                # (owner 2026-12-17)。
                if not _ctx_get(ctx, "_summary") and not _ctx_get(
                        ctx, "_peek"):
                    _off = (_to_int((main_info or {}).get(
                        "unread"), 0) if not target_session else
                        _to_int((side_by_id.get(target_session)
                                 or {}).get("unread"), 0)
                        - side_log_unread.get(target_session, 0))
                    _mark_read(wid, target_session,
                               proto_history.get("seq_max"),
                               _ctx_get(ctx, "proto_history_dir"),
                               official_unread=max(_off, 0))
                    # 日志回流未读同清 (只清打开的会话)。
                    try:
                        _lp = private_chat_path(
                            _ctx_get(ctx, "private_chat_file"))
                        with _lock_for(_lp):
                            _store = _load_store(_lp)
                            _cleared = False
                            for _r in _store["records"]:
                                if _r.get("kind") == "reply" \
                                        and str(_r.get(
                                            "worker_id")) == wid \
                                        and _r.get("unread") \
                                        and (_r.get("session_id")
                                             or None) == (
                                             target_session or None):
                                    _r["unread"] = False
                                    _r["read"] = True
                                    _cleared = True
                            if _cleared:
                                _save_store(_store, _lp)
                    except Exception:  # noqa: BLE001
                        pass
    leader_history = None
    if (leader and not _ctx_get(ctx, "_session_id")
            and not (proto_history or {}).get("count")):
        # 只读抓取的是主对话历史，旁聊视图绝不混入 (串话修复)。
        # 领队主对话历史（只读抓取缓存，owner 2026-12-16 别整虚的）：
        # 缓存气泡在前、本地日志在后，同文去重；抓不到如实带原因。
        provider = _ctx_get(ctx, "leader_history_provider")
        if callable(provider):
            try:
                leader_history = provider(False)
            except Exception as e:  # noqa: BLE001
                leader_history = {"ok": False,
                                  "detail": _sanitize_error(e),
                                  "messages": []}
        hist = []
        for it in (leader_history or {}).get("messages") or []:
            text = sanitize_text(it.get("text"), _TEXT_STORE_MAX)
            if not text:
                continue
            hist.append({
                "id": None,
                "kind": "owner" if it.get("role") == "user"
                        else "worker",
                "source": "leader_history", "text": text,
                "at": None, "session_id": None, "channel": None,
                "status": None, "detail": None, "file": None, "attachments": [],
                "contract": None, "sensitive": False,
                "unread": False})
        local_texts = {str(m.get("text") or "").strip()
                       for m in messages}
        hist = [h for h in hist
                if str(h["text"]).strip() not in local_texts]
        messages = hist + messages
    last_message = None
    if messages:
        tail = messages[-1]
        last_message = {"text": tail.get("text"), "at": tail.get("at"),
                        "kind": tail.get("kind"),
                        "source": tail.get("source")}
    if _ctx_get(ctx, "_summary"):
        # 提示预览取全会话最新技师消息: 旁聊未读时旧
        # last_message 是本地时间线尾条 (老板旧问题)。
        latest = _cache_latest_worker_message(
            wid, _ctx_get(ctx, "proto_history_dir"))
        if latest and (not last_message or _ts_sort(
                latest.get("at")) >= _ts_sort(
                last_message.get("at"))):
            last_message = latest
            last_reply = latest.get("text") or last_reply
            last_at = latest.get("at") or last_at
    # 分页懒加载（owner 2026-12-16）：默认只回最近 N 条，
    # offset 向更早翻；last_message/unread 已按全量算完。
    messages_total = len(messages)
    msg_limit = _to_int(_ctx_get(ctx, "_msg_limit"), 0)
    msg_offset = max(_to_int(_ctx_get(ctx, "_msg_offset"), 0), 0)
    has_more_older = False
    if msg_limit > 0:
        end = max(messages_total - msg_offset, 0)
        start = max(end - msg_limit, 0)
        has_more_older = start > 0
        messages = messages[start:end]
    # 未读清零全局口径 (owner 2026-12-17): 打开贴底的会话
    # 官方未读按基线抵扣、日志未读已清, 侧栏/头部/总览
    # 同一数字; 其余会话未读保留。
    _opened = None if _ctx_get(ctx, "_summary") else (
        _ctx_get(ctx, "_session_id") or None)
    _is_detail = (not _ctx_get(ctx, "_summary")
                  and not _ctx_get(ctx, "_peek"))
    _dir = _ctx_get(ctx, "proto_history_dir")
    if _is_detail and not _opened:
        _store_unread_baseline(
            wid, None, "#off", proto_main_unread, _dir)
        _store_unread_baseline(
            wid, None, "#local",
            log_main_unread, _dir)
    proto_main_unread = _official_unread_effective(
        wid, None, proto_main_unread, _dir)
    local_unread = _official_unread_effective(
        wid, None,
        log_main_unread,
        _dir, kind="#local")
    main_unread = max(local_unread, proto_main_unread)
    for _s in side_chats:
        _sid = _s.get("session_id")
        _raw_off = max(_to_int(_s.get("unread"), 0)
                       - side_log_unread.get(_sid, 0), 0)
        if _is_detail and _opened == _sid:
            _store_unread_baseline(wid, _sid, "#off", _raw_off, _dir)
            _store_unread_baseline(
                wid, _sid, "#local",
                side_log_unread.get(_sid, 0), _dir)
        _log_part = _official_unread_effective(
            wid, _sid, side_log_unread.get(_sid, 0),
            _dir, kind="#local")
        _off_part = _official_unread_effective(
            wid, _sid, _raw_off, _dir)
        _s["unread"] = _log_part + _off_part
    side_unread = sum(_to_int(s.get("unread")) for s in side_chats)
    _prefs = chat_prefs(ctx)
    _cache_unread_total = _cache_unread(
        wid, _ctx_get(ctx, "proto_history_dir"))
    _read_at = float((_prefs.get("read_at") or {}).get(wid) or 0)
    if (_read_at and not _cache_unread_total
            and _ts_sort(last_at) <= _read_at):
        main_unread = 0
        side_unread = 0
        for _s in side_chats:
            _s["unread"] = 0
    return {
        "pinned": wid in (_prefs.get("pinned") or {}),
        "pinned_at": (_prefs.get("pinned") or {}).get(wid),
        "muted": bool((_prefs.get("muted") or {}).get(wid)),
        "worker_id": wid,
        "member_id": wid,
        "label": label,
        "dispatch_enabled": dispatch_enabled,
        "account_id": member_cfg.get("account_id") or
                      (leader or {}).get("account_id") or "",
        "is_leader": is_leader,
        "status": (leader or {}).get("status") or
                  member_cfg.get("status") or "",
        "quota": (leader or {}).get("quota") or member_cfg.get("quota"),
        "leader_history": leader_history,
        "proto_history": proto_history,
        "messages": messages,
        "messages_total": messages_total,
        "messages_offset": msg_offset,
        "has_more_older": has_more_older,
        "last_message": last_message,
        "main": {
            "session_id": None,
            "title": "主对话",
            "last_reply": last_reply,
            "last_at": last_at,
            "unread": main_unread,
        },
        "side_chats": side_chats,
        # 本地水位未读兜底: 官方未读恒 0 时跨成员新消息
        # 靠缓存水位计数弹提示/侧栏角标 (2026-12-16)。
        "unread_total": max(main_unread + side_unread,
                            _cache_unread_total),
        # 最新未读所在会话: 提示点查看直达旁聊不跳主会话
        "unread_target": _cache_unread_target(
            wid, _ctx_get(ctx, "proto_history_dir"), side_chats),
        "last_reply": last_reply,
        "last_at": last_at,
        "side_chats_status": side_status,
        "side_chats_message": (_DISABLED_MSG
                               if side_status == "disabled" else None),
        **mode,
        "errors": errors,
    }


_PROBE_CURSOR = [0]
_PROBE_KNOWN = set()


def _probe_batch(worker_ids):
    """全队公平未读探针批次 (owner 2026-12-17 应用全局)。

    领队不再每轮独占优先、技师轮转: 所有成员同一规则,
    每轮探约半队, 两轮覆盖全队 (含领队), 避免全队主/旁
    同时探挤占队列。新增成员首次出现优先进本轮, 不等
    轮转游标转到它。名单每次现读, 新成员自动纳入。"""
    ids = [str(w) for w in worker_ids]
    if not ids:
        return []
    batch_size = max(1, (len(ids) + 1) // 2)
    # 已删除成员不留已知集, 同 id 重新加入按新增优先。
    _PROBE_KNOWN.intersection_update(ids)
    unseen = [w for w in ids if w not in _PROBE_KNOWN]
    batch = unseen[:batch_size]
    if len(batch) < batch_size:
        start = _PROBE_CURSOR[0] % len(ids)
        for i in range(len(ids)):
            wid = ids[(start + i) % len(ids)]
            if wid not in batch:
                batch.append(wid)
            if len(batch) >= batch_size:
                break
    _PROBE_KNOWN.update(batch)
    _PROBE_CURSOR[0] += batch_size
    return batch


def _prefetch_side_histories(ctx, worker_ids, min_age_floor=0):
    """旁聊历史预取 (owner 2026-12-16 21:39): 旁聊列表缓存里
    每个旁聊的历史落盘缓存过期就入后台串行队列增量刷新,
    进旁聊秒显缓存不用现拉。只读列表缓存, 不阻塞调用方;
    失败 60s 退避在 history_factory 内。"""
    if not isinstance(ctx, dict):
        return 0
    sessions = ctx.get("sessions_provider")
    history = ctx.get("history_provider")
    if not callable(sessions) or not callable(history):
        return 0
    if not hasattr(sessions, "refresh_bg"):
        return 0
    queued = 0
    for wid in worker_ids:
        try:
            res = sessions(wid, wait=False, bg=False)
        except Exception:  # noqa: BLE001
            continue
        sides = [side for side in
                 (res or {}).get("side_chats") or []
                 if side.get("session_id")
                 and not side.get("archived")]
        # 最近活跃旁聊优先: 全队每轮探全部旁聊会挤占
        # 同成员锁, 领队活跃旁聊实测 10.5s 才落缓存。
        # 每人最近 2 个 2s 高频探针, 其余 20s 降频。
        sides.sort(key=lambda side: _ts_sort(
            side.get("last_at")), reverse=True)
        for idx, side in enumerate(sides):
            sid = side.get("session_id")
            min_age = max(min_age_floor,
                          10 if idx < 2 else 60)
            age_fn = getattr(history, "cache_age", None)
            age = age_fn(wid, sid) if callable(age_fn) else None
            if not (int(side.get("unread") or 0) > 0
                    or age is None or age >= min_age):
                continue
            try:
                try:
                    history(wid, sync=False, session_id=sid,
                            bg_min_age=min_age, priority=0)
                except TypeError:
                    history(wid, sync=False, session_id=sid,
                            _force_bg=True)
                queued += 1
            except Exception:  # noqa: BLE001
                pass
    return queued


def _probe_main_histories(ctx, worker_ids):
    """摘要轮询触发主会话未读探针 (缓存超 2 秒后台增量)。

    旧路径摘要 provider 受 30s TTL 门控, 跨成员主会话新
    消息同样要等 30s+前端轮询才弹提示。探针只入后台
    队列不阻塞摘要, 失败退避在 history_factory 内。"""
    if not isinstance(ctx, dict):
        return 0
    history = ctx.get("history_provider")
    if not callable(history):
        return 0
    queued = 0
    age_fn = getattr(history, "cache_age", None)
    for wid in worker_ids:
        try:
            age = age_fn(wid) if callable(age_fn) else None
        except Exception:  # noqa: BLE001
            age = None
        if age is not None and age < 10:
            continue
        try:
            try:
                history(wid, sync=False, bg_min_age=10,
                        priority=0)
            except TypeError:
                history(wid, sync=False, _force_bg=True)
            queued += 1
        except Exception:  # noqa: BLE001
            pass
    return queued


def all_worker_conversations(ctx=None, worker_ids=None) -> dict:
    """全队私聊聚合摘要（左侧技师列表用）：逐人聚合、逐人降级，
    摘要条目只带会话摘要。
    worker_ids 缺省取 ctx 名单（未注入名单时为空表；
    注入空名单返回 no_workers）。"""
    errors = {}
    workers, injected, workers_error = _workers_from_ctx(ctx)
    if workers_error:
        errors["workers"] = workers_error
    if worker_ids is None:
        worker_ids = sorted(workers, key=_sort_key)
    worker_ids = [str(w) for w in worker_ids]
    mode = _dispatch_mode(ctx)
    if not worker_ids:
        return {"ok": False, "status": "no_workers", "workers": [],
                "total_unread": 0, **mode, "errors": errors,
                "message": "没有技师名单（ctx get_workers 为空）"}
    summaries = []
    leader = _leader_info(ctx)
    if leader and LEADER_ID not in worker_ids:
        worker_ids = [LEADER_ID] + worker_ids  # 领队置顶
    summary_ctx = dict(ctx) if isinstance(ctx, dict) else ctx
    if isinstance(summary_ctx, dict):
        # 摘要列表只读历史缓存，打开某人详情时才增量同步，
        # 避免侧栏加载额外取 Cookie。
        summary_ctx["_history_sync"] = False
        # 摘要轮询触发后台主会话增量 (跨成员未读提示靠它;
        # delta 订阅实测不推消息事件)。
        summary_ctx["_history_bg"] = True
        summary_ctx["_sessions_bg"] = False
        summary_ctx["_msg_limit"] = 5
        summary_ctx["_summary"] = True
    # 未读探针先行入队 (主+旁), 本轮摘要读旧缓存、下一轮
    # 3s 轮询即见未读增量弹 toast; 不等后台刷新 20s/30s TTL。
    if isinstance(ctx, dict):
        # 全队同一探针规则 (含领队与新增成员): 每轮约半队,
        # 两轮覆盖全队; 新增成员首轮优先。旧领队每轮+
        # 技师轮转 4 人造成提示延迟不一致。
        probe_ids = _probe_batch(worker_ids)
        _probe_main_histories(ctx, probe_ids)
        _prefetch_side_histories(ctx, probe_ids)
        # 新增成员自动常驻事件订阅, 不等重启预热名单。
        prewarm = ctx.get("_event_prewarm")
        if callable(prewarm):
            for wid in worker_ids:
                if _dispatch_mode(ctx, wid).get(
                        "protocol_enabled"):
                    try:
                        prewarm(wid)
                    except Exception:  # noqa: BLE001
                        pass
    for wid in worker_ids:
        try:
            conv = worker_conversations(wid, summary_ctx)
        except Exception as e:  # noqa: BLE001 - 逐人降级兜底
            conv = {"worker_id": wid,
                    "label": _worker_label(workers, wid),
                    "main": {"session_id": None, "title": "主对话",
                             "last_reply": None, "last_at": None,
                             "unread": 0},
                    "side_chats": [], "unread_total": 0,
                    "last_reply": None, "last_at": None,
                    "side_chats_status": "error",
                    "errors": {"aggregate": _sanitize_error(e)}}
        summaries.append({
            "worker_id": conv["worker_id"],
            "member_id": conv.get("member_id") or conv["worker_id"],
            "label": conv["label"],
            "dispatch_enabled": bool(conv.get("dispatch_enabled", True)),
            "account_id": conv.get("account_id") or "",
            "is_leader": bool(conv.get("is_leader")),
            "status": conv.get("status") or "",
            "quota": conv.get("quota"),
            "main": conv["main"],
            "side_chats": conv["side_chats"],
            "side_chat_count": len(conv["side_chats"]),
            "unread_total": conv["unread_total"],
            "last_reply": conv["last_reply"],
            "last_at": conv["last_at"],
            "last_message": conv.get("last_message"),
            "unread_target": conv.get("unread_target"),
            "side_chats_status": conv["side_chats_status"],
            "pinned": bool(conv.get("pinned")),
            "pinned_at": conv.get("pinned_at"),
            "muted": bool(conv.get("muted")),
            "errors": conv["errors"],
        })
    # 打开私聊列表即自动补齐 (owner 2026-12-16 19:35): 旁聊
    # 缺失/超 30 分钟、历史缺失/超 1 小时入串行队列后台刷新,
    # 摘要本身只读缓存不阻塞; 节点恢复后无需逐个点详情。
    if isinstance(ctx, dict):
        for _prov, _age in ((ctx.get("sessions_provider"), 300),
                            (ctx.get("history_provider"), 300)):
            _rb = getattr(_prov, "refresh_bg", None)
            if callable(_rb):
                for _wid in worker_ids:
                    try:
                        _rb(_wid, min_age=_age)
                    except Exception:  # noqa: BLE001
                        pass
    _order = {str(w): i for i, w in enumerate(worker_ids)}
    summaries.sort(key=lambda x: (
        0 if x.get("pinned") else 1,
        -float(x.get("pinned_at") or 0),
        _order.get(str(x.get("worker_id")), 9999)))
    return {"ok": True, "status": "ok", "workers": summaries,
            "chat_prefs": chat_prefs(ctx),
            "total_unread": sum(s["unread_total"] for s in summaries),
            **mode, "errors": errors}


# ---------- 门面 ----------
class PrivateChatHub:
    """绑定一份 ctx 的私聊门面（register_private_chat_admin 返回它，
    协调者留着它调 record_reply 做回复回流）。"""

    def __init__(self, ctx=None):
        self.ctx = dict(ctx) if isinstance(ctx, dict) else (ctx or {})

    def worker_conversations(self, worker_id):
        return worker_conversations(worker_id, self.ctx)

    def all_conversations(self, worker_ids=None):
        return all_worker_conversations(self.ctx, worker_ids)

    # 别名：摘要口径
    summary = all_conversations

    def dispatch_mode(self):
        return _dispatch_mode(self.ctx)

    def workers_map(self):
        workers, injected, _err = _workers_from_ctx(self.ctx)
        return workers, injected

    def _dispatch_for(self, worker_id):
        return (_ctx_get(self.ctx, "leader_dispatch_fn")
                if str(worker_id) == LEADER_ID else
                _ctx_get(self.ctx, "dispatch_fn"))

    def send_private(self, worker_id, message, session_id=None,
                     idempotency_key=None, contract=None,
                     sensitive=False, attachments=None,
                     retry_failed=False):
        sid = _clean_session_id(session_id)
        if sid and not _resolve_enabled(_protocol_flag(self.ctx), worker_id):
            raise ValueError(
                "协议已关闭，不能指定旁聊发送；私聊只能走浏览器主对话")
        is_leader = str(worker_id) == LEADER_ID
        return send_private(
            worker_id, message, session_id=sid,
            dispatch_fn=self._dispatch_for(worker_id),
            idempotency_key=idempotency_key,
            path=_ctx_get(self.ctx, "private_chat_file"),
            ctx=self.ctx, contract=contract, sensitive=sensitive,
            attachments=attachments,
            source=("admin_leader_chat" if is_leader
                    else "admin_private_chat"),
            retry_failed=retry_failed)

    def send_private_async(self, worker_id, message, session_id=None,
                           idempotency_key=None, contract=None,
                           sensitive=False, attachments=None,
                           retry_failed=False):
        sid = _clean_session_id(session_id)
        if sid and not _resolve_enabled(_protocol_flag(self.ctx), worker_id):
            raise ValueError(
                "协议已关闭，不能指定旁聊发送；私聊只能走浏览器主对话")
        is_leader = str(worker_id) == LEADER_ID
        return send_private_async(
            worker_id, message, session_id=sid,
            dispatch_fn=self._dispatch_for(worker_id),
            idempotency_key=idempotency_key,
            path=_ctx_get(self.ctx, "private_chat_file"),
            ctx=self.ctx, contract=contract, sensitive=sensitive,
            attachments=attachments,
            source=("admin_leader_chat" if is_leader
                    else "admin_private_chat"),
            retry_failed=retry_failed)

    def send_status(self, worker_id, idempotency_key):
        return send_status(
            worker_id, idempotency_key,
            path=_ctx_get(self.ctx, "private_chat_file"), ctx=self.ctx)

    def record_reply(self, worker_id, text, session_id=None,
                     idempotency_key=None, at=None):
        return record_reply(
            worker_id, text, session_id=session_id,
            path=_ctx_get(self.ctx, "private_chat_file"),
            idempotency_key=idempotency_key, at=at)

    def mark_read(self, worker_id, session_id=None):
        return mark_read(
            worker_id, session_id=session_id,
            path=_ctx_get(self.ctx, "private_chat_file"))


# ---------- 后台页面与路由 ----------
_CHATS_BODY = """
<style>
.chat-wrap{display:grid;grid-template-columns:300px 1fr;gap:12px;
align-items:start}

.worker-item{display:block;width:100%;text-align:left;margin:0 0 8px}
.worker-item.active{border-color:var(--accent);color:var(--accent)}
.badge{display:inline-block;min-width:20px;text-align:center;
border-radius:999px;padding:0 6px;font-size:12px;margin-left:6px;
background:var(--red);color:#fff}
.conv{border:1px solid var(--border);border-radius:12px;padding:10px 12px;
margin:0 0 10px;background:var(--bg)}
.conv .meta{font-size:12px;color:var(--muted);margin-bottom:4px}
.conv .text{white-space:pre-wrap;word-break:break-word;font-size:14px}
.chip{display:inline-block;border:1px solid var(--border);
border-radius:999px;padding:1px 8px;font-size:12px;margin:4px 4px 0 0}
.chip.ok{color:var(--green)} .chip.bad{color:var(--red)}
textarea#composer{width:100%;padding:9px 10px;border:1px solid
var(--border);border-radius:10px;background:var(--bg);color:var(--text);
font:inherit;resize:vertical}
select#target{width:100%;padding:9px 10px;margin:4px 0 10px;
border:1px solid var(--border);border-radius:10px;background:var(--bg);
color:var(--text)}
.mini{font-size:13px;margin:0 0 6px}
</style>
<div class="card"><h2>私聊</h2>
<p class="sub" id="modeBanner">协议已开启；手动关闭时私聊走
<b>浏览器主对话</b>，旁聊列表暂不可见、不可指定。保持 1 对 1 私聊，
没有群聊。</p></div>
<div class="chat-wrap">
<div class="card"><h2>技师</h2>
<div id="workerList" class="sub">加载中…</div></div>
<div>
<div class="card" id="detailCard">
<h2 id="detailTitle">对话</h2>
<div id="detailMeta" class="sub">先在左侧选一位技师。</div>
<div id="convList" style="margin-top:10px"></div>
<label>发送到
<select id="target"><option value="">主对话</option></select></label>
<textarea id="composer" rows="3"
placeholder="给这位技师发私聊…"></textarea>
<div style="margin-top:8px">
<button class="primary" id="sendBtn" type="button">发送私聊</button>
<span class="result hidden" id="sendResult"></span></div>
</div>
</div>
</div>
"""

_CHATS_JS = r"""
let WORKERS = [], CURRENT = null, MODE = {};
function badge(n){
  return n ? '<span class="badge">' + esc(n) + '</span>' : '';
}
function channelName(c){
  if(c === 'proto') return '协议旁聊';
  if(c === 'browser') return '浏览器主对话';
  return c || '未知通道';
}
function showResult(ok, text){
  const el = $('#sendResult'); el.textContent = text;
  el.className = 'result ' + (ok ? 'ok' : 'bad');
}
function renderMode(){
  const b = $('#modeBanner');
  if(MODE.protocol_enabled){
    b.innerHTML = '协议已开启：旁聊列表可见，可选旁聊发送，' +
      '也可发主对话。保持 1 对 1 私聊，没有群聊。';
  }else{
    b.innerHTML = '协议已手动关闭：私聊走' +
      '<b>浏览器主对话</b>，旁聊列表暂不可见、不可指定。' +
      '保持 1 对 1 私聊，没有群聊。';
  }
  if(!MODE.dispatch_configured){
    b.innerHTML += '（当前 dispatch_fn 未注入，只记日志不发送。）';
  }
}
function renderWorkers(){
  $('#workerList').innerHTML = WORKERS.length ? WORKERS.map(w =>
    '<button type="button" class="worker-item' +
    (CURRENT && CURRENT.worker_id === w.worker_id ? ' active' : '') +
    '" data-worker="' + esc(w.worker_id) + '">' + esc(w.label) +
    badge(w.unread_total) +
    '<br><span class="sub">' +
    esc(w.last_reply || '暂无最近回复') +
    (w.last_at ? ' · ' + esc(fmtLocalTime(w.last_at)) : '') +
    (w.side_chat_count ? ' · 旁聊 ' + esc(w.side_chat_count) : '') +
    '</span></button>').join('')
    : '还没有技师。';
}
function convHtml(title, c, extra){
  return '<div class="conv"><div class="meta">' + esc(title) +
    (c.archived ? '<span class="tag">已归档</span>' : '') +
    badge(c.unread) +
    (c.last_at ? ' · ' + esc(fmtLocalTime(c.last_at)) : '') +
    (extra ? ' · ' + esc(extra) : '') + '</div>' +
    '<div class="text">' + esc(c.last_reply || '暂无最近回复') +
    '</div></div>';
}
function renderDetail(){
  if(!CURRENT){
    $('#detailTitle').textContent = '对话';
    $('#detailMeta').textContent = '先在左侧选一位技师。';
    $('#convList').innerHTML = '';
    return;
  }
  const c = CURRENT;
  $('#detailTitle').textContent = c.label + ' · 私聊';
  let meta = '未读 ' + (c.unread_total || 0) +
    ' · 旁聊 ' + ((c.side_chats || []).length);
  if(c.side_chats_status === 'disabled'){
    meta += ' · ' + (c.side_chats_message || '旁聊暂不可见');
  }else if(c.side_chats_status && c.side_chats_status !== 'ok'){
    meta += ' · 旁聊列表状态 ' + c.side_chats_status;
  }
  const errs = Object.entries(c.errors || {});
  if(errs.length){
    meta += ' · 部分数据源降级：' +
      errs.map(e => e[0]).join('、');
  }
  $('#detailMeta').textContent = meta;
  $('#convList').innerHTML =
    convHtml('主对话', c.main || {}, '浏览器主对话') +
    (c.side_chats || []).map(s =>
      convHtml(s.title || '旁聊', s, '协议旁聊')).join('');
  const target = $('#target');
  const prev = target.value;
  target.innerHTML = '<option value="">主对话</option>' +
    (MODE.protocol_enabled
      ? (c.side_chats || []).filter(s => !s.archived).map(s =>
          '<option value="' + esc(s.session_id) + '">旁聊：' +
          esc(s.title || s.session_id) + '</option>').join('')
      : '');
  target.value = Array.from(target.options)
    .some(o => o.value === prev) ? prev : '';
}
async function loadDetail(wid){
  const d = await api('/admin/api/chats/' + encodeURIComponent(wid));
  CURRENT = d.conversation;
  MODE = d;
  renderMode(); renderWorkers(); renderDetail();
}
async function loadAll(selectId){
  const d = await api('/admin/api/chats');
  WORKERS = d.workers || [];
  MODE = d;
  renderMode(); renderWorkers();
  const pick = selectId || (CURRENT && CURRENT.worker_id) ||
    (WORKERS[0] && WORKERS[0].worker_id);
  if(pick) await loadDetail(pick);
  else renderDetail();
}
document.addEventListener('click', async ev => {
  const btn = ev.target.closest('[data-worker]');
  if(!btn) return;
  try{ await loadDetail(btn.getAttribute('data-worker')); }
  catch(e){ showResult(false, e.message); }
});
$('#sendBtn').addEventListener('click', async () => {
  if(!CURRENT){ showResult(false, '先选技师。'); return; }
  const text = $('#composer').value.trim();
  if(!text){ showResult(false, '先写点什么。'); return; }
  const btn = $('#sendBtn'); btn.disabled = true;
  const idem = 'ui-' + Date.now().toString(36) + '-' +
    Math.random().toString(36).slice(2, 10);
  const body = {message: text, idempotency_key: idem};
  if($('#target').value) body.session_id = $('#target').value;
  try{
    const d = await api('/admin/api/chats/' +
      encodeURIComponent(CURRENT.worker_id) + '/send',
      {method:'POST', body: JSON.stringify(body)});
    if(d.ok) $('#composer').value = '';
    showResult(!!d.ok, d.ok
      ? '已发送 · ' + channelName(d.channel) +
      : '发送失败' + (d.detail ? '：' + d.detail : ''));
    await loadAll(CURRENT.worker_id);
  }catch(e){ showResult(false, e.message); }
  btn.disabled = false;
});
loadAll().catch(e => {
  $('#workerList').innerHTML = '<span class="result bad">' +
    esc(e.message) + '</span>';
});
"""


def _fallback_shell(active, title, body_html, script_js=""):
    """admin_shell 不可用时的最小壳（与骨架同一 session 模式）。"""
    import html as _html
    common = r"""
const $ = s => document.querySelector(s);
let SESSION = localStorage.getItem('musehub-admin-session') || '';
if(!SESSION){ location.replace('/'); }
function esc(s){ return String(s ?? '').replace(/[&<>\"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function api(path, opts){
  const res = await fetch(path, Object.assign({headers:{
    'Authorization':'Bearer ' + SESSION,
    'Content-Type':'application/json'}}, opts || {}));
  if(res.status === 401){
    localStorage.removeItem('musehub-admin-session');
    location.replace('/'); throw new Error('unauthorized');
  }
  let data = {}; try{ data = await res.json(); }catch(e){}
  if(!res.ok) throw new Error((data && data.detail) ||
    ('HTTP ' + res.status));
  return data;
}
"""
    from favicon_data import FAVICON_LINK as _fav
    from pwa import DESKTOP_VIEWPORT as _vp
    return ("<!doctype html>\n<html lang=\"zh-CN\"><head>"
            "<meta charset=\"utf-8\">" + _vp
            + f"<title>musehub · {_html.escape(title)}</title>{_fav}</head>"
            f"<body>{body_html}<script>{common}\n{script_js}"
            "</script></body></html>")


# ---------- 协议事件流 (owner 2026-12-16 实时像真网页) ----------
# 参考 muse-hub _DeltaInbox: chat.subscribe delta 事件, 独立
# Gateway (use_pool=False)——subscribe_raw 读帧线程会吞同连接
# 其他流的帧, 绝不能与热池 call_json 共用。只在有前端 SSE
# 客户端时为该成员建一条订阅, 多客户端共享; 无客户端即断。
class _ChatSubscribeError(Exception):
    """订阅失败只带脱敏 status, 不带凭证/endpoint 原文。"""

    def __init__(self, status):
        self.status = (status if isinstance(status, str)
                       and re.fullmatch(r"[A-Za-z0-9_.\-]{1,48}",
                                        status) else "proto")
        super().__init__(self.status)


class _ChatEventHub:
    # 建连限流/退避: 13 人同时断线不齐发重连。信号量只护
    # gateway 构造 (取 Cookie+WS 握手), subscribe 长连接不占。
    CONNECT_LIMIT = 3
    BASE_BACKOFF_S = 5.0
    MAX_BACKOFF_S = 300.0
    STABLE_S = 120.0       # 订阅持续这么久才算稳定
    IDLE_TIMEOUT_S = 600   # 拉长防误杀慢成员; 死连接 10 分钟发现
    OVERALL_TIMEOUT_S = 3600
    NORMAL_RECONNECT_S = 1.0

    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.Lock()
        self.subs = {}  # wid -> {clients:set, thread, gw}
        self._connect_sem = threading.BoundedSemaphore(
            self.CONNECT_LIMIT)

    def _proxy_for(self, wid):
        get_workers = _ctx_get(self.ctx, "get_workers")
        cfg = None
        if callable(get_workers):
            try:
                workers = get_workers() or {}
            except Exception:
                workers = {}
            if isinstance(workers, dict):
                cfg = workers.get(wid)
            elif isinstance(workers, (list, tuple)):
                cfg = next((c for c in workers if isinstance(c, dict)
                            and str(c.get("id")) == wid), None)
        if isinstance(cfg, dict):
            try:
                return __import__("global_proxy").effective_proxy(cfg)
            except Exception:
                return None
        return None

    def subscribe(self, wid, session_id=None):
        q = queue.Queue(maxsize=200)
        with self.lock:
            ent = self.subs.get(wid)
            if ent is None:
                ent = {"clients": set(), "gw": None,
                       "catchup_sids": set(),
                       "keepalive_until": 0.0}
                self.subs[wid] = ent
                threading.Thread(target=self._run, args=(wid, ent),
                                 daemon=True,
                                 name=f"chat-sub-{wid}").start()
            ent["clients"].add(q)
            if not ent.get("prewarm"):
                ent["keepalive_until"] = 0.0
            # 订阅前缺口追赶 (owner 2026-12-16 23:28): 事件流
            # 只推订阅后的 delta, 打开前产生的消息靠 after_seq
            # 历史增量补齐; 记下要追的会话, 订阅就绪后并发追。
            ent.setdefault("catchup_sids", set()).add(
                session_id or "")
        return q

    def _catchup(self, wid, ent):
        # 并发追赶主会话+当前旁聊 after_seq 缺口, 完成后广播
        # stream.catchup 让前端强制刷新; 与订阅并发不丢帧。
        prov = _ctx_get(self.ctx, "history_provider")
        if not callable(prov):
            return
        with self.lock:
            sids = list(ent.get("catchup_sids") or {""})
            ent["catchup_sids"] = set()
        for sid in sids:
            _t0 = time.monotonic()
            try:
                res = prov(wid, sync=True,
                           session_id=sid or None)
                (log.info if (res or {}).get("fetched_events")
                 else log.debug)(
                    "chat catchup wid=%s sid=%s fetched=%s "
                         "elapsed=%.3fs", wid, bool(sid),
                         (res or {}).get("fetched_events"),
                         time.monotonic() - _t0)
                self._broadcast(ent, {
                    "event": "stream.catchup",
                    "session_id": sid or "",
                    "seq_max": (res or {}).get("seq_max"),
                    "fetched_events":
                        (res or {}).get("fetched_events")})
            except Exception as e:  # noqa: BLE001
                log.warning("chat catchup failed wid=%s err=%s",
                            wid, type(e).__name__)

    def prewarm(self, wid):
        # 启动预热订阅常驻 (owner 2026-12-16 跨成员提示):
        # 无前端客户端也保持 chat.subscribe, delta 成稿即落
        # 历史缓存, 切到别的成员窗口时新消息靠未读水位弹
        # 提示; 打开私聊直接 ready 不等建连。
        with self.lock:
            ent = self.subs.get(wid)
            if ent is None:
                ent = {"clients": set(), "gw": None,
                       "catchup_sids": {""}, "prewarm": True,
                       "keepalive_until": float("inf")}
                self.subs[wid] = ent
                threading.Thread(target=self._run, args=(wid, ent),
                                 daemon=True,
                                 name=f"chat-sub-{wid}").start()
            else:
                ent["prewarm"] = True
                ent["keepalive_until"] = float("inf")
    def unsubscribe(self, wid, q):
        # 切成员不立即断订阅: 保留 5 分钟, 切回秒 ready
        # (现取 Cookie 建连实测 21s, 反复切人反复等)。
        with self.lock:
            ent = self.subs.get(wid)
            if ent:
                ent["clients"].discard(q)
                if not ent["clients"] and not ent.get("prewarm"):
                    ent["keepalive_until"] = time.time() + 300
                    def _expire(_wid=wid, _ent=ent):
                        time.sleep(305)
                        with self.lock:
                            if (_ent["clients"] or
                                    time.time() <
                                    _ent.get("keepalive_until", 0)):
                                return
                            self.subs.pop(_wid, None)
                            gw = _ent.get("gw")
                        if gw is not None:
                            try: gw.close()
                            except Exception: pass
                    threading.Thread(target=_expire, daemon=True,
                                     name="chat-sub-expire").start()

    def _broadcast(self, ent, item):
        for q in list(ent["clients"]):
            try: q.put_nowait(item)
            except queue.Full: pass

    @staticmethod
    def _safe_reason(exc):
        """日志/广播只记脱敏 status 或异常类型, 绝不带异常原文
        (可能含 endpoint/cookie/token/代理凭据)。"""
        status = getattr(exc, "status", None)
        if isinstance(status, str) and re.fullmatch(
                r"[A-Za-z0-9_.\-]{1,48}", status):
            return status
        return type(exc).__name__

    @classmethod
    def _is_normal_expiry(cls, exc, subscribe_s, since_record_s):
        """idle/overall 到期是正常轮换, 不是失败。明确 idle/
        overall 字样直接认; 裸 TimeoutError 须真的活够时长,
        建连超时仍算失败。异常原文只做分类, 不进日志。"""
        name = type(exc).__name__.lower()
        msg = str(exc).lower()[:200]
        if "idle" in name or "idle" in msg or "overall" in msg:
            return True
        if isinstance(exc, TimeoutError) or "timeout" in name:
            return (since_record_s >= cls.IDLE_TIMEOUT_S * 0.8
                    or subscribe_s >= cls.OVERALL_TIMEOUT_S * 0.8)
        return False

    @staticmethod
    def _backoff_delay(wid, backoff):
        """per-member 确定性 jitter/stagger: 同退避档各成员错开
        0.75~1.25 倍, 不齐发; 同成员每轮同一系数可预期。"""
        frac = int(hashlib.sha256(
            str(wid).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        return round(float(backoff) * (0.75 + 0.5 * frac), 3)

    def _ent_expired(self, ent):
        with self.lock:
            return (not ent["clients"] and time.time() >=
                    ent.get("keepalive_until", 0))

    def _acquire_connect(self, ent):
        while not self._ent_expired(ent):
            if self._connect_sem.acquire(timeout=0.5):
                return True
        return False

    def _wait_reconnect(self, ent, delay):
        deadline = time.monotonic() + max(0.0, float(delay))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return not self._ent_expired(ent)
            if self._ent_expired(ent):
                return False
            time.sleep(min(0.5, remaining))

    def _note_outcome(self, wid, ent, backoff, *, stable, normal):
        """稳定订阅 (收到记录或持续够久) 才重置退避; gateway
        构造成功不算。返回 (本次等待秒, 下一档退避)。"""
        if stable:
            delay = self._backoff_delay(
                wid, self.NORMAL_RECONNECT_S * 2 if normal
                else self.BASE_BACKOFF_S)
            next_backoff = self.BASE_BACKOFF_S
        else:
            delay = self._backoff_delay(wid, backoff)
            next_backoff = min(backoff * 2, self.MAX_BACKOFF_S)
        ent["backoff_s"] = next_backoff
        ent["last_delay_s"] = delay
        ent["stable"] = bool(stable)
        ent["normal_expiry"] = bool(normal)
        return delay, next_backoff

    def _run(self, wid, ent):
        backoff = self.BASE_BACKOFF_S
        while not self._ent_expired(ent):
            _sub_t0 = time.monotonic()
            records = 0
            last_record_at = None
            subscribe_started_at = None
            acquired = False
            delay = None
            try:
                import proto_sidecar as ps
                fetch = _ctx_get(self.ctx, "fetch_cookies")
                if not callable(fetch):
                    raise _ChatSubscribeError("no_fetch_cookies")
                if not self._acquire_connect(ent):
                    return
                acquired = True
                with ps.gateway_session(
                        wid, fetch_cookies=fetch,
                        proxy=self._proxy_for(wid), enabled=True,
                        pool=False) as sess:
                    if sess.err is not None:
                        raise _ChatSubscribeError(
                            sess.err.get("status") or "proto")
                    ent["gw"] = sess.gw
                    # gateway 已构造: 放建连名额, 长订阅不占信号量。
                    self._connect_sem.release()
                    acquired = False

                    def on_record(line):
                        nonlocal records, last_record_at
                        try:
                            ev = json.loads(line)
                        except Exception:
                            return
                        if not isinstance(ev, dict):
                            return
                        records += 1
                        last_record_at = time.monotonic()
                        name = str(ev.get("event") or
                                   ev.get("event_name") or "")
                        if not name.startswith(
                                ("delta.", "message.",
                                 "commentary", "tool.")):
                            return
                        payload = ev.get("payload") if isinstance(
                            ev.get("payload"), dict) else {}
                        _raw_sid = str(
                            payload.get("session_id") or
                            ev.get("session_id") or "")
                        # delta 的 session_id 可能是主会话真实
                        # id: 映射回主会话, 不另存旁聊副本。
                        try:
                            _sp = _ctx_get(
                                self.ctx, "sessions_provider")
                            _sres = _sp(wid, wait=False,
                                        bg=False) if callable(
                                            _sp) else {}
                            _main_raw = str(((_sres or {}).get(
                                "main") or {}).get(
                                    "raw_session_id") or "")
                            if _raw_sid and _raw_sid == _main_raw:
                                _raw_sid = ""
                        except Exception:  # noqa: BLE001
                            pass
                        item = {"event": name,
                                "session_id": _raw_sid,
                                "message_id": str(
                                    payload.get("message_id") or ""),
                                "text": str(payload.get("text") or
                                            "")[:20000]}
                        if name == "delta.message_done":
                            tr = payload.get("transcript")
                            if isinstance(tr, dict):
                                item["text"] = str(
                                    tr.get("text") or "")[:20000]
                            prov = _ctx_get(self.ctx, "history_provider")
                            if callable(prov):
                                _dsid = item["session_id"] or None
                                threading.Thread(
                                    target=lambda: prov(
                                        wid, sync=True,
                                        session_id=_dsid),
                                    daemon=True,
                                    name="chat-delta-sync").start()
                        log.debug("chat delta wid=%s event=%s "
                                 "sid=%s text_len=%s",
                                 wid, name,
                                 bool(item["session_id"]),
                                 len(item["text"]))
                        self._broadcast(ent, item)

                    # ready 语义: subscribe 调用真正开始才报,
                    # gateway 构造成功不假报 ready。
                    subscribe_started_at = time.monotonic()
                    ent["stream_ready"] = True
                    log.debug("chat subscribe starting wid=%s "
                             "elapsed=%.3fs clients=%s", wid,
                             subscribe_started_at - _sub_t0,
                             len(ent["clients"]))
                    self._broadcast(ent, {
                        "event": "stream.ready",
                        "phase": "subscribe_started"})
                    threading.Thread(
                        target=self._catchup, args=(wid, ent),
                        daemon=True,
                        name=f"chat-catchup-{wid}").start()
                    sess.gw.subscribe_raw(
                        "chat.subscribe",
                        body={"capabilities":
                              ["chat_cancel", "delta_stream"]},
                        max_records=100000,
                        idle_timeout=self.IDLE_TIMEOUT_S,
                        overall_timeout=self.OVERALL_TIMEOUT_S,
                        on_record=on_record)
                # subscribe_raw 正常返回: idle/overall 到期轮换。
                now = time.monotonic()
                subscribe_s = (now - subscribe_started_at
                               if subscribe_started_at else 0.0)
                since_record_s = (now - last_record_at
                                  if last_record_at else subscribe_s)
                stable = records > 0 or subscribe_s >= self.STABLE_S
                normal = bool(
                    stable
                    or since_record_s >= self.IDLE_TIMEOUT_S * 0.8
                    or subscribe_s >= self.OVERALL_TIMEOUT_S * 0.8)
                delay, backoff = self._note_outcome(
                    wid, ent, backoff, stable=stable, normal=normal)
                if normal:
                    log.info("chat subscribe expired wid=%s "
                             "elapsed=%.3fs records=%d "
                             "reconnect_in=%.3fs", wid,
                             now - _sub_t0, records, delay)
                else:
                    log.warning("chat subscribe closed early wid=%s "
                                "reason=closed_early elapsed=%.3fs "
                                "records=%d reconnect_in=%.3fs",
                                wid, now - _sub_t0, records, delay)
                    self._broadcast(ent, {
                        "event": "stream.error",
                        "detail": "closed_early"})
            except Exception as e:  # noqa: BLE001
                now = time.monotonic()
                subscribe_s = (now - subscribe_started_at
                               if subscribe_started_at else 0.0)
                since_record_s = (now - last_record_at
                                  if last_record_at else subscribe_s)
                normal = self._is_normal_expiry(
                    e, subscribe_s, since_record_s)
                stable = bool(normal or records > 0
                              or subscribe_s >= self.STABLE_S)
                delay, backoff = self._note_outcome(
                    wid, ent, backoff, stable=stable, normal=normal)
                if normal:
                    log.info("chat subscribe expired wid=%s "
                             "reason=%s elapsed=%.3fs records=%d "
                             "reconnect_in=%.3fs", wid,
                             self._safe_reason(e), now - _sub_t0,
                             records, delay)
                else:
                    log.warning("chat subscribe failed wid=%s "
                                "reason=%s err=%s elapsed=%.3fs "
                                "records=%d reconnect_in=%.3fs",
                                wid, self._safe_reason(e),
                                type(e).__name__, now - _sub_t0,
                                records, delay)
                    self._broadcast(ent, {
                        "event": "stream.error",
                        "detail": self._safe_reason(e)})
            finally:
                ent["gw"] = None
                ent["stream_ready"] = False
                if acquired:
                    self._connect_sem.release()
            if delay is None or not self._wait_reconnect(ent, delay):
                return

def register_private_chat_admin(app, ctx):
    """把私聊聚合路由挂到 sender 的 FastAPI app 上，返回
    PrivateChatHub（协调者留着它调 record_reply 做回复回流）。

    ctx: check_session(authorization) 必填（失败抛 401，或返回
           False）；render_shell(active, title, body, script) 可选
           （缺省 import admin_shell.render_shell，active="chats"）；
         get_workers() -> {wid: cfg} 可选（名单/label，缺省为空表；注入非空名单时名单外 worker 详情/发送 404）；
         dispatch_fn(worker_id, message, session_id) 可选（缺省
           只记日志不发送）；protocol_enabled 可选 bool/可调用
           （缺省 False：UI 明示浏览器主对话且拒绝指定旁聊）；
         sessions_provider / fetch_cookies(+gateway_factory/
           enabled_flag) 可选（旁聊列表，见模块 docstring）；
         private_chat_file 可选（覆盖私聊日志路径，测试用）。
    页面壳无数据（浏览器导航带不了 Bearer，与其它分区同一模式），
    全部数据 API 先 check_session。dispatch_fn 须为同步函数
    （发送端点在线程池执行，浏览器慢派发不阻塞事件循环）。"""
    from fastapi import Body, File, Header, HTTPException, UploadFile
    from fastapi.responses import HTMLResponse, JSONResponse

    ctx = ctx or {}
    # 群选项卡私聊点选镜像回调 (group_chat 注册后填入)。
    option_choice_fn = _ctx_get(ctx, "option_choice_fn")
    check_session = _ctx_get(ctx, "check_session")
    if not callable(check_session):
        raise ValueError("private_chat ctx requires check_session")
    render_shell = _ctx_get(ctx, "render_shell")
    if render_shell is None:
        try:
            from admin_shell import render_shell as _rs
            render_shell = _rs
        except Exception:  # noqa: BLE001
            render_shell = _fallback_shell
    # 共享 provider 只造一次：工厂内缓存（旁聊 120s/历史后台
    # 单飞）跨请求才命中；此前每请求新建工厂、缓存永不命中，
    # 摘要每次同步现取 Cookie 堵首屏（2026-12-16 实测摘要
    # 接口 30 分钟无一次完成）。
    if isinstance(ctx, dict) and callable(ctx.get("fetch_cookies")):
        _enabled = None
        for _k in ("enabled_flag", "enabled", "proto_enabled",
                   "protocol_enabled"):
            if ctx.get(_k) is not None:
                _enabled = ctx.get(_k)
                break
        if not callable(ctx.get("sessions_provider")):
            ctx["sessions_provider"] = sessions_factory(
                fetch_cookies=ctx["fetch_cookies"],
                get_workers=ctx.get("get_workers"),
                gateway_factory=ctx.get("gateway_factory"),
                enabled_flag=_enabled)
        if not callable(ctx.get("history_provider")):
            ctx["history_provider"] = history_factory(
                fetch_cookies=ctx["fetch_cookies"],
                get_workers=ctx.get("get_workers"),
                gateway_factory=ctx.get("gateway_factory"),
                enabled_flag=_enabled,
                directory=ctx.get("proto_history_dir"))
    hub = PrivateChatHub(ctx)

    # 定时自动恢复后台刷新 (owner 2026-12-16 19:35): 节点/代理
    # 恢复后不打开页面也自动补旁聊与历史。5 分钟一轮, 只入
    # 串行队列 (缺失/旁聊超 30 分钟/历史超 1 小时), 协议关
    # 的成员 refresh_bg 内部跳过。PMO_PROTO_SWEEP=0 可关。
    global _SWEEPER_STARTED
    if (os.environ.get("PMO_PROTO_SWEEP", "1") != "0"
            and not globals().get("_SWEEPER_STARTED")):
        globals()["_SWEEPER_STARTED"] = True

        def _sweep_loop():
            time.sleep(60)  # 启动先让预热/当前会话, 后台刷新后置
            while True:
                try:
                    workers, _inj = hub.workers_map()
                    wids = list(workers or {})
                    if _leader_info(ctx):
                        wids = [LEADER_ID] + wids
                    queued = 0
                    for _prov, _age in (
                            (ctx.get("sessions_provider"), 300),
                            (ctx.get("history_provider"), 120)):
                        _rb = getattr(_prov, "refresh_bg", None)
                        if callable(_rb):
                            for _wid in wids:
                                try:
                                    if _rb(_wid, min_age=_age):
                                        queued += 1
                                except Exception:  # noqa: BLE001
                                    pass
                    queued += _prefetch_side_histories(
                        ctx, wids, min_age_floor=60)
                    try:
                        _gone = cleanup_expired_chat_uploads(
                            _ctx_get(ctx, "deliveries_dir"))
                        if _gone:
                            log.info("chat upload orphan cleanup "
                                     "removed=%s", _gone)
                    except Exception:  # noqa: BLE001
                        log.warning("chat upload cleanup failed")
                    if queued:
                        _qd, _qk = _refresh_queue_depth()
                        log.debug("proto sweep queued=%s depth=%s "
                                 "inflight=%s", queued, _qd, _qk)
                except Exception:  # noqa: BLE001
                    log.exception("proto sweep failed")
                try:
                    interval = int(os.environ.get(
                        "PMO_PROTO_SWEEP_S", "60"))
                except ValueError:
                    interval = 60
                time.sleep(max(30, interval))

        threading.Thread(target=_sweep_loop, daemon=True,
                         name="proto-sweep").start()

    def require_session(authorization):
        if check_session(authorization) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    def require_worker(worker_id):
        wid = str(worker_id or "").strip()
        if not _WORKER_ID_RE.match(wid):
            raise HTTPException(status_code=404,
                                detail=f"unknown worker: {worker_id}")
        if wid == LEADER_ID and _leader_info(ctx):
            return wid
        workers, injected = hub.workers_map()
        if injected and workers and wid not in workers:
            raise HTTPException(status_code=404,
                                detail=f"unknown worker: {wid}")
        return wid

    def map_error(e):
        if isinstance(e, IdempotencyConflict):
            return HTTPException(status_code=409, detail=str(e))
        if isinstance(e, PrivateChatStoreError):
            return HTTPException(status_code=500,
                                 detail=_sanitize_error(e))
        return HTTPException(status_code=400, detail=str(e))

    # ---------- 页面（壳无数据） ----------
    # IM 式私聊页在 chats_page.py（owner 2026-12-16 私聊页改造）；
    # 模块缺失时回退本文件旧聚合页，不拖垮后台。
    try:
        from chats_page import CHATS_BODY as _IM_BODY
        from chats_page import CHATS_JS as _IM_JS
        # 群聊为私聊页原生功能 (2026-12-18), 无嵌入/旧群聊页
    except Exception:  # noqa: BLE001
        _IM_BODY, _IM_JS = _CHATS_BODY, _CHATS_JS

    @app.get("/admin/chats", include_in_schema=False)
    def chats_page():
        return HTMLResponse(render_shell(
            "chats", "私聊", _IM_BODY, _IM_JS),
            headers={"Cache-Control":
                     "no-store, no-cache, must-revalidate",
                     "Pragma": "no-cache"})

    # ---------- API ----------
    @app.get("/admin/api/chats")
    def chats_summary_api(
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        return all_worker_conversations(ctx)

    @app.get("/admin/api/chats/prefs")
    def chats_prefs_api(authorization: str | None = Header(default=None)):
        require_session(authorization)
        return {"ok": True, "prefs": chat_prefs(ctx)}

    @app.post("/admin/api/chats/prefs")
    def chats_prefs_update_api(
            body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        body = body if isinstance(body, dict) else {}
        if isinstance(body.get("order"), list):
            return {"ok": True,
                    "prefs": update_chat_order(body["order"], ctx=ctx)}
        key = str(body.get("worker_id") or body.get("key") or "")
        if not key.startswith("group:"):
            key = require_worker(key)
        try:
            prefs = update_chat_pref(
                key,
                pinned=(bool(body["pinned"])
                        if "pinned" in body else None),
                muted=(bool(body["muted"])
                       if "muted" in body else None),
                ctx=ctx)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "key": key, "prefs": prefs}

    @app.post("/admin/api/chats/{worker_id}/mark-read")
    def chats_mark_read_api(
            worker_id: str,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        wid = require_worker(worker_id)
        mark_all_chat_read(wid, ctx=ctx)
        return {"ok": True, "worker_id": wid, "unread_total": 0}

    @app.post("/admin/api/chats/{worker_id}/forward-file")
    def chats_forward_file_api(
            worker_id: str, body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        """转发附件: 源在成员 workspace 时字节直传目标成员
        workspace (不落 服务器, owner 2026-12-18); 源在交付
        目录时复制到目标成员目录。失败明确报错。"""
        require_session(authorization)
        wid = require_worker(worker_id)
        body = body if isinstance(body, dict) else {}
        target = require_worker(body.get("target_worker_id") or "")
        rel_path = str(body.get("rel_path") or "").strip()
        if rel_path.startswith("sandbox://"):
            rel_path = rel_path[len("sandbox://"):]
        if rel_path.startswith("workspace/") \
                and ".." not in rel_path.split("/"):
            fn = _ctx_get(ctx, "direct_forward_fn")
            if not callable(fn):
                raise HTTPException(
                    status_code=502, detail="直传通道不可用")
            out = fn(wid, target, rel_path,
                     str(body.get("name") or
                         rel_path.rsplit("/", 1)[-1]))
            if not (isinstance(out, dict) and out.get("ok")):
                raise HTTPException(
                    status_code=502,
                    detail=str((out or {}).get("detail")
                               or "直传失败"))
            return {"ok": True, "file": out["file"]}
        stored = os.path.basename(
            str(body.get("stored_name") or "").strip())
        if not stored or stored in (".", ".."):
            raise HTTPException(status_code=400, detail="bad file")
        workers, _inj = hub.workers_map()

        def _label(x):
            if x == LEADER_ID:
                return ((_leader_info(ctx) or {}).get("label")
                        or "leader")
            return (workers.get(x) or {}).get("label") or x

        base = os.path.realpath(
            _ctx_get(ctx, "deliveries_dir")
            or os.environ.get(ENV_DELIVERIES_DIR)
            or DEFAULT_DELIVERIES_DIR)
        src_label = re.sub(r"[/\\]", "_", str(_label(wid))).strip()
        src = os.path.realpath(os.path.join(base, src_label, stored))
        if (os.path.commonpath([base, src]) != base
                or not os.path.isfile(src) or os.path.islink(src)):
            raise HTTPException(status_code=404,
                                detail="源附件不在交付目录，无法转发文件")
        if os.path.getsize(src) > CHAT_UPLOAD_MAX_BYTES:
            raise HTTPException(status_code=400,
                                detail="文件超过转发上限")

        raw_name = str(body.get("name") or stored)
        # 去掉 inbox-<时间>-<随机>- 前缀, 保留原文件名观感
        raw_name = re.sub(
            r"^inbox-\d{14}-[0-9a-f]{6}-", "", raw_name)
        # 源在交付目录 (群聊/旧保留文件): 字节直写目标成员
        # 工作区, 不再复制一份落 服务器 (2026-12-18)。
        fn = _ctx_get(ctx, "direct_write_fn")
        if not callable(fn):
            raise HTTPException(
                status_code=502, detail="直传通道不可用，未落 服务器")
        with open(src, "rb") as fh:
            data = fh.read()
        out = fn(target, raw_name, data)
        if not (isinstance(out, dict) and out.get("ok")):
            raise HTTPException(
                status_code=502,
                detail=str((out or {}).get("detail")
                           or "直传失败，未落 服务器"))
        return {"ok": True, "file": out["file"]}

    @app.get("/admin/api/chats/{worker_id}")
    def chats_detail_api(
            worker_id: str, limit: int = 50, offset: int = 0,
            sync: int = 0, session_id: str | None = None,
            peek: int = 0,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        wid = require_worker(worker_id)
        # 首屏缓存优先：默认不同步等协议/抓取，后台刷新；
        # 分页默认最近 50 条，上滑 offset 翻更早。
        detail_ctx = dict(ctx) if isinstance(ctx, dict) else ctx
        if isinstance(detail_ctx, dict):
            detail_ctx["_msg_limit"] = min(max(limit, 1), 200)
            detail_ctx["_msg_offset"] = max(offset, 0)
            # sync=1 打开/轮询强制增量 (owner 2026-12-16
            # 23:28 缺很多消息): 只入后台队列会被全队后台刷新
            # 堵住迟迟不增。改为限时同步追赶 after_seq
            # (单飞+热池, 热时亚秒), 2.5 秒未完回缓存且后台
            # 线程继续跑完落盘, 下一轮轮询可见。
            detail_ctx["_peek"] = bool(peek)
            detail_ctx["_history_sync"] = False
            detail_ctx["_history_force_bg"] = bool(sync)
            if sync:
                _prov = detail_ctx.get("history_provider")
                if callable(_prov):
                    _sid = (_clean_session_id(session_id)
                            if session_id else None)
                    _done = threading.Event()
                    def _force(_p=_prov, _s=_sid):
                        try:
                            _p(wid, sync=True, session_id=_s)
                        except Exception:  # noqa: BLE001
                            pass
                        finally:
                            _done.set()
                    threading.Thread(target=_force, daemon=True,
                                     name="chat-force-sync").start()
                    _done.wait(0.35)
            if session_id:
                detail_ctx["_session_id"] = _clean_session_id(session_id)
                # 进旁聊缓存先显 (owner 2026-12-16 21:38 老超时):
                # 落盘缓存立即回, 过期后台增量刷新; 同步真拉
                # 现取 Cookie+串行锁排队实测 19-53s, 必撞前端
                # 20s 超时。显式 sync=1 才同步等。
        conv = worker_conversations(wid, detail_ctx)
        return {"ok": True, "conversation": conv,
                **hub.dispatch_mode()}

    _event_hub = _ChatEventHub(ctx)
    if isinstance(ctx, dict):
        ctx["_event_prewarm"] = _event_hub.prewarm
    if isinstance(getattr(hub, "ctx", None), dict):
        hub.ctx["_event_prewarm"] = _event_hub.prewarm

    # 启动预热 (owner 2026-12-16 重启后增量慢、连续对话快):
    # 领队立即预热; 其余成员延后错峰, 不与用户当前会话
    # 抢建连/CPU (全队齐发曾把领队追赶堵 67 秒)。
    def _startup_prewarm():
        time.sleep(1)
        try:
            workers, _inj = hub.workers_map()
            wids = list(workers or {})
            if _leader_info(ctx):
                wids = [LEADER_ID] + wids
        except Exception:  # noqa: BLE001
            return
        fetch = _ctx_get(ctx, "fetch_cookies")
        for _i, wid in enumerate(wids):
            if _i == 1:
                time.sleep(20)  # 领队先行, 其余延后
            elif _i > 1:
                time.sleep(3)   # 逐个错峰
            try:
                _event_hub.prewarm(wid)
            except Exception:  # noqa: BLE001
                pass
            if callable(fetch):
                try:
                    import proto_sidecar as _ps
                    cfg = (workers or {}).get(wid)
                    proxy = None
                    if isinstance(cfg, dict):
                        proxy = __import__(
                            "global_proxy").effective_proxy(cfg)
                    _t0 = time.monotonic()
                    _r = _ps.prewarm_gateway(
                        wid, fetch_cookies=fetch, proxy=proxy)
                    log.debug("startup prewarm wid=%s ok=%s "
                             "reused=%s elapsed=%.3fs", wid,
                             _r.get("ok"), _r.get("reused"),
                             time.monotonic() - _t0)
                except Exception:  # noqa: BLE001
                    log.exception("startup prewarm failed wid=%s",
                                  wid)
    threading.Thread(target=_startup_prewarm, daemon=True,
                     name="startup-prewarm").start()

    @app.get("/admin/api/chats/{worker_id}/events")
    def chats_events_api(worker_id: str,
                         session_id: str | None = None,
                         authorization: str | None = Header(default=None)):
        require_session(authorization)
        wid = require_worker(worker_id)
        from fastapi.responses import StreamingResponse
        q = _event_hub.subscribe(
            wid, _clean_session_id(session_id)
            if session_id else None)
        def gen():
            try:
                yield "data: {\"event\":\"stream.open\"}\n\n"
                while True:
                    try:
                        item = q.get(timeout=15)
                        yield "data: " + json.dumps(
                            item, ensure_ascii=False) + "\n\n"
                    except queue.Empty:
                        yield ": ping\n\n"
            finally:
                _event_hub.unsubscribe(wid, q)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store",
                                          "X-Accel-Buffering": "no"})

    # 同步端点: 派发可能走浏览器慢路径, FastAPI 线程池执行,
    # 不阻塞 sender 事件循环。dispatch_fn 须为同步函数。
    @app.post("/admin/api/chats/{worker_id}/send")
    def chats_send_api(
            worker_id: str, body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        wid = require_worker(worker_id)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400,
                                detail="请求体必须是 JSON 对象")
        try:
            result = hub.send_private_async(
                wid, body.get("message"),
                session_id=body.get("session_id"),
                idempotency_key=body.get("idempotency_key"),
                contract=body.get("contract"),
                sensitive=bool(body.get("sensitive")),
                attachments=body.get("attachments"),
                retry_failed=bool(body.get("retry_failed")))
        except (PrivateChatError, ValueError) as e:
            raise map_error(e)
        # 私聊点选群选项卡: 即时镜像回群, 不与群脱节。
        # 只认群专用旁聊+选项原文, 普通私聊不进群。
        if callable(option_choice_fn):
            try:
                option_choice_fn(
                    wid, body.get("session_id"),
                    body.get("message"))
            except Exception:  # noqa: BLE001 - 不拖垮私聊发送
                pass
        if result.get("status") == "dispatching":
            code = 202
        elif result.get("duplicate"):
            code = 200
        else:
            code = 201
        return JSONResponse(result, status_code=code)

    @app.get("/admin/api/chats/{worker_id}/send-status")
    def chats_send_status_api(
            worker_id: str, idempotency_key: str = "",
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        wid = require_worker(worker_id)
        try:
            result = hub.send_status(wid, idempotency_key)
        except (PrivateChatError, ValueError) as e:
            raise map_error(e)
        if result is None:
            raise HTTPException(status_code=404,
                                detail="send record not found")
        return {"ok": True, **result}

    @app.post("/admin/api/chats/{worker_id}/upload")
    def chats_upload_api(
            worker_id: str, file: UploadFile | None = File(default=None),
            authorization: str | None = Header(default=None)):
        """私聊附件上传：后台 session 鉴权，字节经内存直写
        目标成员工作区（只留群聊文件落 服务器，2026-12-18），
        返回 direct 引用供随消息派发。不在公网白名单。"""
        require_session(authorization)
        wid = require_worker(worker_id)
        if file is None:
            raise HTTPException(status_code=400, detail="缺少文件")
        fn = _ctx_get(ctx, "direct_write_fn")
        if not callable(fn):
            raise HTTPException(
                status_code=502, detail="直传通道不可用，未落 服务器")
        data = bytearray()
        while True:
            chunk = file.file.read(1024 * 1024)
            if not chunk:
                break
            data += chunk
            if len(data) > CHAT_UPLOAD_MAX_BYTES:
                raise HTTPException(
                    status_code=400,
                    detail=f"文件超过上限 "
                           f"{CHAT_UPLOAD_MAX_BYTES // 1048576}MB")
        if not data:
            raise HTTPException(status_code=400, detail="文件为空")
        out = fn(wid, file.filename or "file", bytes(data))
        if not (isinstance(out, dict) and out.get("ok")):
            raise HTTPException(
                status_code=502,
                detail=str((out or {}).get("detail")
                           or "直传失败，未落 服务器"))
        return {"ok": True, "file": out["file"],
                "max_bytes": CHAT_UPLOAD_MAX_BYTES}

    @app.get("/admin/api/chats/{worker_id}/file-ticket")
    def chats_file_ticket_api(
            worker_id: str, name: str = "",
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        wid = require_worker(worker_id)
        ticket, exp = make_chat_file_ticket(wid, name)
        return {"ok": True, "ticket": ticket, "expires_at": exp}

    @app.get("/admin/api/chats/{worker_id}/file")
    def chats_file_api(
            worker_id: str, name: str = "", thumb: int = 0,
            download: int = 0, ticket: str = "",
            authorization: str | None = Header(default=None)):
        """私聊附件直读 (owner 2026-12-16 21:44 图片/视频内联):
        按文件名在交付目录精确找 (优先该成员目录), session
        鉴权, FileResponse 带 Range。历史图片/老板上传/技师
        交付同路, 不再只靠作品墙索引命中才预览。"""
        if not verify_chat_file_ticket(
                str(worker_id or "").strip(), name, ticket):
            require_session(authorization)
        wid = require_worker(worker_id)
        fname = os.path.basename(str(name or "").strip())
        if not fname or fname in (".", ".."):
            raise HTTPException(status_code=400, detail="bad name")
        from fastapi.responses import FileResponse
        base = os.path.realpath(
            _ctx_get(ctx, "deliveries_dir")
            or os.environ.get(ENV_DELIVERIES_DIR)
            or DEFAULT_DELIVERIES_DIR)
        workers, _inj = hub.workers_map()
        label = (workers.get(wid) or {}).get("label") or ""
        if wid == LEADER_ID:
            label = (_leader_info(ctx) or {}).get("label") or label
        candidates = []
        if label:
            candidates.append(os.path.join(base, label, fname))
        candidates.append(os.path.join(base, fname))
        found = next((c for c in candidates if os.path.isfile(c)),
                     None)
        # 不再全交付目录按 basename 乱找: 通用名 image.png 会
        # 串到别人/旧图 (22:37)。只认该成员目录, 其余走协议
        # 按完整 rel_path 取。
        if found is None:
            # 协议回退: 领队/技师工作区文件 (your_files/上传图)
            # 经 fs.raw 取字节落缓存, 下次直读; 失败才 404。
            cache_dir = os.path.join(
                os.environ.get("PMO_CHAT_MEDIA_CACHE",
                               "/tmp/musehub-chat-media-cache"),
                re.sub(r"[^A-Za-z0-9_-]", "_", str(wid)))
            # 缓存键含完整请求路径哈希, 通用名不串图。
            _digest = hashlib.sha256(
                str(name or "").encode()).hexdigest()[:16]
            cached = os.path.join(
                cache_dir, f"{_digest}-{fname}")
            if os.path.isfile(cached):
                found = cached
                base = os.path.realpath(cache_dir)
            else:
                fetch_cookies = _ctx_get(ctx, "fetch_cookies")
                data = None
                if "/" not in str(name or "") and re.fullmatch(
                        r"(image|file|video|audio)\.[a-z0-9]+",
                        fname, flags=re.I):
                    fetch_cookies = None  # 通用名无身份, 不猜
                if callable(fetch_cookies):
                    rels = []
                    raw_name = str(name or "").strip().lstrip("/")
                    if "/" in raw_name and ".." not in raw_name:
                        rels.append(raw_name if raw_name.startswith(
                            "workspace/") else "workspace/" + raw_name)
                    rels += [f"workspace/your_files/{fname}",
                             f"workspace/user/files/{fname}",
                             f"workspace/user/media_library/image/{fname}",
                             f"workspace/user/media_library/{fname}"]
                    proxy = None
                    get_workers = _ctx_get(ctx, "get_workers")
                    if callable(get_workers):
                        try:
                            cfg = (get_workers() or {}).get(wid) or {}
                            proxy = __import__(
                                "global_proxy").effective_proxy(cfg)
                        except Exception:  # noqa: BLE001
                            proxy = None
                    try:
                        import proto_sidecar as ps
                        with ps.gateway_session(
                                wid, fetch_cookies=fetch_cookies,
                                proxy=proxy, enabled=True) as sess:
                            if sess.err is None:
                                for rel in rels:
                                    try:
                                        data = sess.gw.download_file(
                                            rel, timeout=60)
                                        if data:
                                            break
                                    except Exception:  # noqa: BLE001
                                        data = None
                    except Exception:  # noqa: BLE001
                        data = None
                if data:
                    os.makedirs(cache_dir, exist_ok=True)
                    tmp = cached + ".part"
                    with open(tmp, "wb") as fh:
                        fh.write(data)
                    os.replace(tmp, cached)
                    found = cached
                    base = os.path.realpath(cache_dir)
            if found is None:
                raise HTTPException(status_code=404,
                                    detail="file not found")
        real = os.path.realpath(found)
        if os.path.commonpath([base, real]) != base:
            raise HTTPException(status_code=403, detail="bad path")
        import mimetypes
        media = mimetypes.guess_type(fname)[0] \
            or "application/octet-stream"
        if re.match(r"voice-\d+s\.", fname, re.I):
            media = "audio/webm" if fname.lower().endswith(".webm") \
                else media
        elif fname.lower().endswith(".opus"):
            media = "audio/opus"
        if thumb and media.split("/")[0] in ("image", "video"):
            # 缩略图/视频封面落盘缓存 (owner 2026-12-17 图片
            # 视频加载慢): 640px WebP, 键含 mtime+size, 生成
            # 一次后直读; 失败回退原文件不报错。
            try:
                st = os.stat(real)
                digest = hashlib.sha256(
                    f"{wid}|{name}|{st.st_mtime_ns}|{st.st_size}"
                    .encode()).hexdigest()[:24]
                tdir = os.environ.get(
                    "PMO_CHAT_THUMB_CACHE", "/tmp/musehub-chat-thumbs")
                os.makedirs(tdir, exist_ok=True)
                tpath = os.path.join(tdir, digest + ".webp")
                if not os.path.isfile(tpath):
                    tmp = tpath + ".part"
                    if media.startswith("image/"):
                        from PIL import Image, ImageOps
                        with Image.open(real) as im:
                            im = ImageOps.exif_transpose(im)
                            im.thumbnail((640, 640))
                            im.convert("RGB").save(
                                tmp, "WEBP", quality=78)
                    else:
                        import subprocess
                        subprocess.run(
                            ["ffmpeg", "-v", "error", "-y",
                             "-ss", "0.5", "-i", real,
                             "-frames:v", "1", "-vf",
                             "scale='min(640,iw)':-2", tmp],
                            check=True, timeout=30)
                    os.replace(tmp, tpath)
                return FileResponse(
                    tpath, media_type="image/webp",
                    headers={"Cache-Control":
                             "private, max-age=604800, immutable",
                             "Content-Disposition": "inline"})
            except Exception:  # noqa: BLE001
                pass
        if download:
            # FileResponse filename 自动生成 attachment +
            # filename*=UTF-8 中文名 (老板下载媒体)。
            return FileResponse(
                real, media_type=media, filename=fname,
                headers={"Cache-Control": "private, max-age=3600"})
        return FileResponse(
            real, media_type=media, filename=fname,
            headers={"Cache-Control": "private, max-age=3600",
                     "Content-Disposition": "inline"})

    @app.get("/admin/api/chats/{worker_id}/avatar")
    def chats_avatar_api(
            worker_id: str, scene: str | None = None,
            authorization: str | None = Header(default=None)):
        """成员 Muse 自设头像缓存图（服务器 落盘，不热链）。
        scene 给场景静图 {wid}.{scene}.png/jpg/webp，缺省 idle/旧图；
        没缓存 404，前端回退编号圆。"""
        require_session(authorization)
        wid = require_worker(worker_id)
        if scene is not None and scene not in (
                "idle", "working", "waking", "making_something",
                "milestone_level_up", "activity"):
            raise HTTPException(status_code=400, detail="bad scene")
        import os as _os
        from fastapi.responses import FileResponse
        base = _os.environ.get("PMO_AVATAR_DIR", "/svcdata/avatars")
        candidates = []
        if scene:
            candidates += [(f"{wid}.{scene}.{ext}", media)
                           for ext, media in (("webp", "image/webp"),
                                              ("png", "image/png"),
                                              ("jpg", "image/jpeg"))]
        candidates += [(f"{wid}.idle.{ext}", media)
                       for ext, media in (("png", "image/png"),
                                          ("jpg", "image/jpeg"),
                                          ("webp", "image/webp"))]
        candidates.append((f"{wid}.png", "image/png"))
        for name, media in candidates:
            path = _os.path.join(base, name)
            if _os.path.isfile(path):
                return FileResponse(
                    path, media_type=media,
                    headers={"Cache-Control":
                             "private, max-age=86400, stale-while-revalidate=604800"})
        raise HTTPException(status_code=404,
                            detail="avatar not cached")

    @app.get("/admin/api/chats/{worker_id}/avatar/video")
    def chats_avatar_video_api(
            worker_id: str, scene: str = "idle",
            authorization: str | None = Header(default=None)):
        """成员自设虚拟形象状态视频（服务器 落盘 {wid}.{scene}.webm/mp4）。

        素材来自账号 avatar.assets 的 status.* 动态资源（协议灰度后
        拉取落盘）；没素材 404，前端走 CSS 动态回退，不假装。
        """
        require_session(authorization)
        wid = require_worker(worker_id)
        if scene not in ("idle", "working", "waking",
                         "making_something", "milestone_level_up"):
            raise HTTPException(status_code=400, detail="bad scene")
        import os as _os
        from fastapi.responses import FileResponse
        base = _os.environ.get("PMO_AVATAR_DIR", "/svcdata/avatars")
        for ext, media in (("webm", "video/webm"),
                           ("mp4", "video/mp4")):
            path = _os.path.join(base, f"{wid}.{scene}.{ext}")
            if _os.path.isfile(path):
                return FileResponse(
                    path, media_type=media,
                    headers={"Cache-Control":
                             "private, max-age=86400, stale-while-revalidate=604800"})
        raise HTTPException(status_code=404,
                            detail="avatar video not cached")

    @app.post("/admin/api/chats/{worker_id}/rename-session")
    def chats_rename_session_api(
            worker_id: str,
            body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        """旁聊改名：协议 session.rename 真改官方名优先，失败
        落本地别名并明示。主会话不可改名。不在公网白名单。"""
        require_session(authorization)
        wid = require_worker(worker_id)
        body = body if isinstance(body, dict) else {}
        session_id = _clean_session_id(body.get("session_id"))
        title = str(body.get("title") or "").strip()
        if not session_id:
            raise HTTPException(status_code=400,
                                detail="主会话不可改名")
        if not title or len(title) > 60:
            raise HTTPException(status_code=400,
                                detail="旁聊名需 1-60 字")
        enabled = _resolve_enabled(
            _ctx_first(ctx, ("enabled_flag", "enabled",
                             "proto_enabled", "protocol_enabled")),
            wid)
        if not enabled:
            raise HTTPException(
                status_code=400,
                detail="协议已关闭（或该技师被排除），不能改旁聊名")
        fetch_cookies = _ctx_get(ctx, "fetch_cookies")
        result = None
        if callable(fetch_cookies):
            proxy = None
            get_workers = _ctx_get(ctx, "get_workers")
            if callable(get_workers):
                try:
                    cfg = (get_workers() or {}).get(wid) or {}
                    proxy = __import__("global_proxy").effective_proxy(cfg)
                except Exception:  # noqa: BLE001
                    proxy = None
            try:
                import proto_sidecar as ps
                result = ps.rename_session(
                    wid, session_id, title,
                    fetch_cookies=fetch_cookies, proxy=proxy,
                    enabled=True,
                    gateway_factory=_ctx_get(ctx, "gateway_factory"))
            except Exception as e:  # noqa: BLE001
                result = {"ok": False, "status": "rename_error",
                          "fallback_reason": _sanitize_error(
                              f"{type(e).__name__}: {e}")}
        if result and result.get("ok"):
            _save_alias(wid, session_id, None, ctx)
            return {"ok": True, "worker_id": wid,
                    "session_id": session_id, "title": title,
                    "title_source": "official",
                    "elapsed_s": result.get("elapsed_s")}
        _save_alias(wid, session_id, title, ctx)
        return {"ok": True, "worker_id": wid,
                "session_id": session_id, "title": title,
                "title_source": "local",
                "detail": "协议改名未成功，已存本地别名（仅后台显示）",
                "proto_status": (result or {}).get("status")}

    @app.post("/admin/api/chats/{worker_id}/archive-session")
    def chats_archive_session_api(
            worker_id: str,
            body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        """归档旁聊：协议只有 session.archive 没有真删除,
        如实叫归档 (从列表消失, 不是彻底删除)。主会话不可
        归档; 群聊专用旁聊不在这里归档 (断群成员链路),
        去群里移出成员。不在公网白名单。"""
        require_session(authorization)
        wid = require_worker(worker_id)
        body = body if isinstance(body, dict) else {}
        session_id = _clean_session_id(body.get("session_id"))
        if not session_id:
            raise HTTPException(status_code=400,
                                detail="主会话不可归档")
        if _is_group_session(wid, session_id):
            raise HTTPException(
                status_code=400,
                detail="群聊专用旁聊不能在这里归档，"
                       "请去群里移出该成员")
        enabled = _resolve_enabled(
            _ctx_first(ctx, ("enabled_flag", "enabled",
                             "proto_enabled", "protocol_enabled")),
            wid)
        if not enabled:
            raise HTTPException(
                status_code=400,
                detail="协议已关闭（或该技师被排除），不能归档旁聊")
        fetch_cookies = _ctx_get(ctx, "fetch_cookies")
        if not callable(fetch_cookies):
            raise HTTPException(status_code=503,
                                detail="协议通道未接通，不能归档旁聊")
        proxy = None
        get_workers = _ctx_get(ctx, "get_workers")
        if callable(get_workers):
            try:
                cfg = (get_workers() or {}).get(wid) or {}
                proxy = __import__("global_proxy").effective_proxy(cfg)
            except Exception:  # noqa: BLE001
                proxy = None
        try:
            import proto_sidecar as ps
            result = ps.archive_session(
                wid, session_id,
                fetch_cookies=fetch_cookies, proxy=proxy,
                enabled=True,
                gateway_factory=_ctx_get(ctx, "gateway_factory"))
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "status": "archive_error",
                      "fallback_reason": _sanitize_error(
                          f"{type(e).__name__}: {e}")}
        if result and result.get("ok"):
            _save_alias(wid, session_id, None, ctx)
            return {"ok": True, "worker_id": wid,
                    "session_id": session_id,
                    "status": "session_archived",
                    "elapsed_s": result.get("elapsed_s")}
        raise HTTPException(
            status_code=502,
            detail="归档失败：" + str(
                (result or {}).get("fallback_reason")
                or (result or {}).get("status") or "未知错误")[:200])

    @app.post("/admin/api/chats/leader/history")
    def chats_leader_history_api(
            authorization: str | None = Header(default=None)):
        """强制同步领队主对话历史（只读抓取，不发送）。"""
        require_session(authorization)
        provider = _ctx_get(ctx, "leader_history_provider")
        if not callable(provider):
            raise HTTPException(status_code=503,
                                detail="领队历史通道未接通")
        return provider(True)

    @app.post("/admin/api/chats/transcribe")
    def chats_transcribe_api(
            file: UploadFile | None = File(default=None),
            authorization: str | None = Header(default=None)):
        """私聊听写转写：Edge Android 的 SpeechRecognition 有壳
        无服务（不报错不出结果），前端录音上传、后台 whisper
        本地转写。后台 session 鉴权，不在公网白名单。"""
        require_session(authorization)
        if file is None:
            raise HTTPException(status_code=400, detail="缺少录音")
        data = file.file.read(25 * 1024 * 1024 + 1)
        try:
            from asr_service import AsrUnavailable, transcribe_audio
            text = transcribe_audio(data, file.filename or "voice.webm")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:  # noqa: BLE001 AsrUnavailable 等
            raise HTTPException(status_code=503, detail=str(e))
        return {"ok": True, "text": text}

    @app.post("/admin/api/chats/{worker_id}/clear-log")
    def chats_clear_log_api(
            worker_id: str,
            authorization: str | None = Header(default=None)):
        """只清后台本地私聊日志，不删成员对话。不在公网白名单。"""
        require_session(authorization)
        wid = require_worker(worker_id)
        try:
            removed = clear_private_log(wid, ctx=ctx)
        except (PrivateChatError, ValueError) as e:
            raise map_error(e)
        return {"ok": True, "worker_id": wid, "removed": removed}

    return hub
