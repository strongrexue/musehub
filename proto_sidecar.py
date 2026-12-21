#!/usr/bin/env python3
"""协议侧车服务内模块 (一期, 2026-12-16, owner 批准)。

把 proto_probe.py 试点 (某成员 10/10、旁聊 4.2 秒) 做成可被
owner_send_service 整合的模块。整合方 (协调者) 负责:
- 在 BrowserManager 串行锁内现取 Cookie, 以 fetch_cookies 回调注入;
- 传入该技师的 proxy dict (workers.json 现读, 形状同试点
  _normalize_proxy 的输出) 或 None (无代理直连, 如 8号路径);
- 按返回 dict 的 channel / safe_to_fallback 决定是否走浏览器回退。

本模块纪律 (复用试点, 不打折):
- 正式默认开: 领队+全队技师默认走协议, 新成员自动在内;
  设置页不提供协议开关; 只有环境变量 PMO_PROTO_SIDECAR=0
  这一紧急开关才关。关时立即返回
  fallback, 不取 Cookie、不 import muse_cli。
- 只 import muse_cli.gateway (绝不碰 muse_cli.cli, 它会缓存 token
  落盘); import 在函数内惰性做, 包缺失时优雅返回 fallback,
  不抛错拖垮服务。
- 会话复用 (owner 2026-12-16): 一次复合操作内嵌套调用共用
  同一 Gateway; 跨操作短 TTL 内存热池 (默认 90 秒滑动过期,
  PMO_PROTO_POOL_TTL_S 可调, 0 关闭) 复用, 过期定时器销毁并
  close。Cookie 仍现取现用不落库: 热池只留 Gateway 对象本身
  (凭证在其内存里), 不另存 Cookie 串, secrets 每次释放清空;
  node_id 进程内随机, 不落盘。
- Cookie 只进内存: 本模块不打开浏览器、不写文件、不把 Cookie /
  代理凭据打进日志或返回 dict; 异常信息一律经 sanitize 脱敏。
- 代理凭据只进进程环境变量, 调用结束恢复原值; 无代理时临时
  清除环境里的代理变量保证真直连, 结束同样恢复。配置了代理但
  形状非法时返回 fallback, 绝不悄悄改走直连 (出口 IP 会变)。
- 回声校验: 发送后轮询 chat.history, message.user 回声 (seq 大于
  发送前基线且文本匹配) 必须恰好 1 条; 多于 1 条标记
  duplicate_suspected, 不自动重发。

回退语义 (整合方必读):
- safe_to_fallback=True: 消息确定还没发出去 (开关关 / 包缺失 /
  取 Cookie 失败 / 发送前协议错误 / 代理非法), 可放心走浏览器
  通道重发。
- safe_to_fallback=False 且 ok=False: 消息可能已经发出去
  (发送调用抛错、超时没等到回声、回声重复), 整合方不要自动
  用浏览器重发, 先查历史/人工确认, 否则会重复派单。
- ok=True: 回声恰好 1 条, 已确认送达 (status=sent /
  sent_with_reply / sent_reply_timeout); reply_text 在等到正式
  回复时有值 (wait_reply=False 时回复恰好已到也会带上)。
  派单场景建议
  wait_reply=False (只确认回声), 不要阻塞串行队列等技师干活。

并发: 代理环境变量只在 Gateway 建连 (HTTP 鉴权+WS 握手) 时
短暂串行; 已建连的 WS 调用不读环境, 不同成员并发、同成员
entry 锁串行。函数是阻塞的, 整合方请在线程里调用。
"""
from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse

log = logging.getLogger(__name__)

ENV_SWITCH = "PMO_PROTO_SIDECAR"
# node_id 进程内随机, 不落盘 (同试点)。
NODE_ID = "proto-" + secrets.token_hex(6)

_PROXY_ENV_KEYS = ("https_proxy", "http_proxy", "all_proxy",
                   "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")

# _PROTO_LOCK 只护热池表; 建连时代理环境变量走 _EnvGate
# (同代理并发建连, 不同代理互斥, 用户触发优先于预热);
# 每 entry 一把 RLock 护同成员 WS 逻辑调用, 不同成员真并发。
_PROTO_LOCK = threading.RLock()
_CONSTRUCT_LOCKS = {}

ENV_POOL_TTL = "PMO_PROTO_POOL_TTL_S"
_POOL = {}          # worker_id -> entry dict (见 gateway_session)
_POOL_SEQ = [0]
_ACTIVE = threading.local()  # 本线程嵌套会话栈 [(worker_id, entry)]


def enabled(worker_id=None) -> bool:
    """正式默认开; 只有 PMO_PROTO_SIDECAR 显式非 1 才关。"""
    if ENV_SWITCH in os.environ:
        return os.environ.get(ENV_SWITCH, "").strip() == "1"
    return True


# ---------- 脱敏 (复用试点 sanitize, 密钥改为单次调用作用域) ----------
def sanitize(text, secrets_to_hide=()) -> str:
    """脱敏任意文本/异常: 先替换本次调用的已知密钥, 再套通用模式。

    试点用进程级 _SECRETS 列表累积密钥; 服务内改成单次调用传入,
    用完即弃, 避免凭证在进程里长期驻留。
    """
    s = str(text)
    for sec in secrets_to_hide:
        if sec:
            s = s.replace(str(sec), "<redacted>")
    s = re.sub(r"hatch_sess=[^;\s\"']+", "hatch_sess=<redacted>", s)
    s = re.sub(r"(auth_token|access_token|token)=[^&\s\"']+",
               r"\1=<redacted>", s)
    # 代理 URL 内嵌凭据 scheme://user:pass@host
    s = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s\"']+@",
               r"\1<redacted>@", s)
    s = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+", "Bearer <redacted>", s)
    s = re.sub(r"(?i)\b(password|passwd|cookie)\s*[:=]\s*[^\s;\"']+",
               r"\1=<redacted>", s)
    return s[:300]


_TRANSIENT_NETWORK_MARKERS = (
    "ssl", "boringssl", "connection closed", "connection reset",
    "connection aborted", "connection refused", "broken pipe",
    "eof occurred", "timed out", "timeout", "temporarily unavailable",
    "network is unreachable", "name or service not known",
    "curl: (7)", "curl: (28)", "curl: (35)", "curl: (52)",
    "curl: (56)", "remote end closed", "server disconnected",
    # 网关瞬时不可用 (2026-12-17 群聊 @5号 502 未送达):
    # 发送前基线阶段报的, 消息确定未发出, 可退避重试。
    "service unavailable", "bad gateway", "gateway status=502",
    "gateway status=503", "gateway status=504", "websocketclosed",
    "server eof",
)


def _is_transient_network_error(result) -> bool:
    text = str((result or {}).get("fallback_reason") or "").lower()
    return any(marker in text for marker in _TRANSIENT_NETWORK_MARKERS)


def friendly_send_error(result) -> str:
    """把协议发送结果翻成给人看的短句，不暴露原始异常。"""
    result = result or {}
    status = str(result.get("status") or "")
    if status in ("send_error_uncertain", "sent_unconfirmed",
                  "duplicate_suspected"):
        return "发送结果不确定，可能已发出，请先查看对话，不要重复发送"
    reason = str(result.get("fallback_reason") or "").lower()
    if any(m in reason for m in (
            "service unavailable", "bad gateway",
            "gateway status=502", "gateway status=503",
            "gateway status=504")):
        return "服务暂时不可用，已自动重试仍未发送，可稍后重发"
    if _is_transient_network_error(result):
        return "网络连接中断，已自动重试仍未发送，请稍后再试"
    if status == "disabled":
        return "协议已关闭，未发送"
    if status in ("missing_session_cookie", "cookie_fetch_failed"):
        return "登录状态不可用，未发送，请重新登录后再试"
    return "发送前连接失败，未发送，请稍后重试"


def _result(*, ok, channel, status, worker_id, session_id=None,
            fallback_reason=None, echo_count=0, reply_text=None,
            reply_attachments=None, reply_options=None,
            reply_option_style=None,
            elapsed_s=0.0, safe_to_fallback=False,
            duplicate_suspected=False) -> dict:
    return {
        "ok": bool(ok),
        "channel": channel,               # 'proto' | 'fallback'
        "status": status,                 # 见各返回点; 整合方按此分支
        "fallback_reason": fallback_reason,  # 已脱敏, 可直接记日志
        "echo_count": int(echo_count),
        "reply_text": reply_text,
        # 正式回复附带的图片/视频/音频/文件身份 (rel_path),
        # 群聊据此把附件同步进群; 无附件为空表。
        "reply_attachments": reply_attachments or [],
        # 官方选项卡标签在 payload.widgets, 正文只有
        # [[hatch_widget:...]] 标记。群聊靠这两个字段渲染
        # 可点审批按钮, 不能只回正文让标记露原文。
        "reply_options": reply_options or [],
        "reply_option_style": reply_option_style,
        "elapsed_s": round(float(elapsed_s), 3),
        "session_id": session_id,         # None = 主对话
        "worker_id": worker_id,
        "safe_to_fallback": bool(safe_to_fallback),
        "duplicate_suspected": bool(duplicate_suspected),
    }


def _fallback(status, reason, *, worker_id, session_id, t0,
              safe=True) -> dict:
    return _result(ok=False, channel="fallback", status=status,
                   worker_id=worker_id, session_id=session_id,
                   fallback_reason=reason,
                   elapsed_s=time.monotonic() - t0,
                   safe_to_fallback=safe)


# ---------- Gateway 加载 (惰性, 缺失优雅回退) ----------
def _load_gateway_class():
    """只 import muse_cli.gateway; 失败抛 ImportError 由调用方回退。"""
    from muse_cli.gateway import Gateway
    return Gateway


# ---------- 代理 ----------
def _normalize_proxy(proxy):
    """归一化 proxy 入参 -> {server, username, password} 或 None。

    接受: None / {} / {"server": ""} (无代理直连);
    {"server": "http://host:port", "username": ..., "password": ...}
    (试点 _normalize_proxy 的输出形状); 或单个 URL 字符串
    (可内嵌凭据, 在此拆开)。形状非法抛 ValueError, 调用方回退,
    绝不降级直连。
    """
    if proxy is None:
        return None
    if isinstance(proxy, str):
        proxy = {"server": proxy.strip()}
    if not isinstance(proxy, dict):
        raise ValueError("proxy must be dict, str or None")
    server = str(proxy.get("server") or "").strip()
    if not server:
        return None
    username = str(proxy.get("username") or "")
    password = str(proxy.get("password") or "")
    parts = urllib.parse.urlsplit(server)
    if parts.username is not None or parts.password is not None:
        username = urllib.parse.unquote(parts.username or "")
        password = urllib.parse.unquote(parts.password or "")
        server = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc.rsplit("@", 1)[-1], "", "", ""))
        parts = urllib.parse.urlsplit(server)
    if parts.scheme not in _PROXY_SCHEMES or not parts.hostname:
        raise ValueError("invalid proxy server")
    return {"server": server, "username": username, "password": password}


class _ProxyEnv:
    """代理凭据只进进程环境变量, 用完恢复 (同试点 ProxyEnv)。

    与试点的差别: proxy=None 时临时清除环境里的代理变量, 保证
    无代理技师真直连, 不被容器环境残留的代理带偏出口。
    """

    def __init__(self, proxy, secrets_sink):
        self.proxy = proxy
        self.saved = {}
        self._secrets_sink = secrets_sink

    def __enter__(self):
        for k in _PROXY_ENV_KEYS:
            self.saved[k] = os.environ.get(k)
        if self.proxy:
            parts = urllib.parse.urlsplit(self.proxy["server"])
            auth = ""
            if self.proxy.get("username"):
                auth = urllib.parse.quote(self.proxy["username"], safe="")
                if self.proxy.get("password"):
                    auth += ":" + urllib.parse.quote(
                        self.proxy["password"], safe="")
                auth += "@"
            host = parts.hostname
            if ":" in host:  # IPv6
                host = f"[{host}]"
            url = f"{parts.scheme}://{auth}{host}"
            if parts.port:
                url += f":{parts.port}"
            self._secrets_sink.append(url)
            if self.proxy.get("password"):
                self._secrets_sink.append(self.proxy["password"])
            for k in _PROXY_ENV_KEYS:
                os.environ[k] = url
        else:
            for k in _PROXY_ENV_KEYS:
                os.environ.pop(k, None)
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.saved = {}
        return False


class _EnvGate:
    """建连代理环境门 (owner 2026-12-16 重启冷启动根治)。

    muse_cli 只认环境变量代理, 原来一把全局锁串行所有成员
    建连: 重启全队预热排队, 当前会话被堵几十秒。改为同代理
    (含同为直连/全局代理) 并发建连, 不同代理才互斥等环境
    切换; 空闲时高优先级 (用户打开/发送) 先于低优先级
    (启动预热) 入场。环境变量只在首个入场时设置、末个
    离场时恢复, 凭据不进日志。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._key = None        # 当前环境对应的代理 key
        self._count = 0         # 在场建连数
        self._saved = None      # 入场前环境快照
        self._waiters = []      # [(seq, priority, key)]
        self._seq = 0

    @staticmethod
    def _proxy_key(proxy):
        if not proxy:
            return None
        return (proxy.get("server") or "",
                proxy.get("username") or "",
                proxy.get("password") or "")

    @contextlib.contextmanager
    def hold(self, proxy, secrets_sink, priority=0):
        key = self._proxy_key(proxy)
        with self._cond:
            self._seq += 1
            ticket = (self._seq, int(priority), key)
            self._waiters.append(ticket)
            try:
                while True:
                    # 公平轮换 (2026-12-17 群聊某成员开通卡 7 分钟):
                    # 全局代理成员同 key 不断加入并发, count 永不
                    # 归零, 专属代理 key 永远等不到空场被饿死。
                    # 已有更早排队的不同 key (优先级不低于我) 时,
                    # 同 key 新来者不再插队加入, 等它先开场。
                    blocked = any(
                        s < ticket[0] and p >= int(priority)
                        and k != key
                        for s, p, k in self._waiters)
                    if self._count > 0 and self._key == key \
                            and not blocked:
                        break  # 同代理直接加入并发
                    if self._count == 0:
                        # 空闲: 最高优先级里排最前的 key 开场,
                        # 同 key 一起进; 防唤醒竞态下后排的
                        # 不同 key 抢先开场饿死先排的。
                        top = max(p for _s, p, _k in self._waiters)
                        if int(priority) >= top:
                            first_key = min(
                                (s, k) for s, p, k in self._waiters
                                if p == top)[1]
                            if key == first_key:
                                break
                    self._cond.wait(timeout=5)
            finally:
                self._waiters.remove(ticket)
            if self._count == 0:
                env = _ProxyEnv(proxy, secrets_sink)
                env.__enter__()
                self._saved = env
                self._key = key
            else:
                # 同代理加入: 凭据登记进自己的 secrets 供脱敏。
                if proxy and proxy.get("password"):
                    secrets_sink.append(proxy["password"])
            self._count += 1
        try:
            yield
        finally:
            with self._cond:
                self._count -= 1
                if self._count == 0:
                    env, self._saved = self._saved, None
                    self._key = None
                    if env is not None:
                        env.__exit__(None, None, None)
                self._cond.notify_all()


_ENV_GATE = _EnvGate()


class _PriorityRLock:
    """同成员会话锁: 可重入 + 高优先级先行。

    当前会话历史追赶 (priority=1) 不被全队冷读/预热
    (priority=-1) 的 FIFO 队列堵几十秒 (2026-12-16)。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._owner = None
        self._count = 0
        self._waiters = []  # [(-priority, seq, thread_id)]
        self._seq = 0

    def acquire(self, priority=0):
        me = threading.get_ident()
        with self._cond:
            if self._owner == me:
                self._count += 1
                return
            self._seq += 1
            ticket = (-int(priority), self._seq, me)
            self._waiters.append(ticket)
            try:
                while self._owner is not None or \
                        min(self._waiters) != ticket:
                    self._cond.wait(timeout=5)
            finally:
                self._waiters.remove(ticket)
            self._owner = me
            self._count = 1

    def release(self):
        with self._cond:
            self._count -= 1
            if self._count <= 0:
                self._owner = None
                self._count = 0
                self._cond.notify_all()


# ---------- Cookie 注入 ----------
def _call_fetch_cookies(fetch_cookies, worker_id) -> str:
    """调用整合方注入的 fetch_cookies, 归一化为 Cookie 头字符串。

    约定签名 fetch_cookies(worker_id) -> str (完整 Cookie 头,
    含 hatch_sess); 也兼容无参 callable, 以及返回
    (cookies, names) / {"cookies": ...} 的形状。整合方应在
    BrowserManager 串行锁内现取、取完关浏览器 (同试点)。
    """
    try:
        params = [p for p in inspect.signature(fetch_cookies).parameters
                  .values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD,
                                p.VAR_POSITIONAL)]
        takes_arg = bool(params)
    except (TypeError, ValueError):
        takes_arg = True
    raw = fetch_cookies(worker_id) if takes_arg else fetch_cookies()
    if isinstance(raw, (tuple, list)):
        raw = raw[0] if raw else ""
    if isinstance(raw, dict):
        raw = raw.get("cookies") or raw.get("cookie") or ""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("fetch_cookies returned no cookies")
    return raw.strip()


def _register_cookie_secrets(cookies, sink):
    sink.append(cookies)
    for pair in cookies.split(";"):
        if "=" in pair:
            sink.append(pair.split("=", 1)[1].strip())


# ---------- 历史事件 (同试点 history_events / event_kind) ----------
def _history_events(gw, session_id, limit=20):
    body = {"limit": limit}
    if session_id:
        body["session_id"] = session_id
    d = gw.call_json("chat.history", body=body)
    events = d.get("chat_events", []) if isinstance(d, dict) else []
    return sorted(events, key=lambda e: e.get("seq", 0))


def _event_text(ev):
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    return p.get("display_text") or p.get("content") or "", p


def _is_echo(ev, message):
    """message.user 回声判定: 文本与发出消息匹配 (同试点包含判定,
    另兼容服务端截断显示时回声是原文子串的情况)。"""
    if (ev.get("event_name") or "") != "message.user":
        return False
    text, _ = _event_text(ev)
    text = text.strip()
    msg = message.strip()
    if not text or not msg:
        return False
    return msg in text or (len(text) >= 8 and text in msg)


def _assistant_reply(ev):
    """正式回复文本; 流式草稿不算。

    还在写的回复 payload 没有 status, display_text 只是写到
    一半的草稿 (muse_cli bridge/cli 同口径: final = 有 status)。
    2026-12-17 群聊截断真因: 不判 status 就取草稿, 轮询一见
    非空就停, 群里只剩「收到，领队」/第一句。status=error 的
    错误气泡也不当回复。"""
    if (ev.get("event_name") or "") != "message.assistant":
        return ""
    text, p = _event_text(ev)
    if ev.get("reply_to_message_id") or p.get("reply_to_message_id"):
        return ""
    status = str(p.get("status") or "").strip().lower()
    if not status or status == "error":
        return ""
    return text


def _assistant_options(ev):
    """正式回复的官方选项卡: (options, button_style)。

    与 private_chat 历史归一化同口径。草稿/错误事件不取,
    免得半截选项先入群。标签保留原文, 点击时原样发送。
    """
    if not _assistant_reply(ev):
        return [], None
    _text, payload = _event_text(ev)
    options, style = [], None
    for widget in payload.get("widgets") or []:
        if not isinstance(widget, dict):
            continue
        if str(widget.get("kind") or "").lower() not in (
                "option", "options"):
            continue
        data = widget.get("data") if isinstance(
            widget.get("data"), dict) else {}
        for opt in data.get("options") or []:
            label = None
            if isinstance(opt, str):
                label = opt
            elif isinstance(opt, dict):
                label = (opt.get("label") or opt.get("text")
                         or opt.get("value"))
            if isinstance(label, str) and label.strip() \
                    and label.strip() not in options:
                options.append(label.strip()[:2000])
        if data.get("button_style"):
            style = str(data["button_style"])[:40]
    return options[:8], style


# ---------- 回复附件 (群聊同步用, 2026-12-17) ----------
# 成员在专用旁聊生成的图只在事件 payload 里 (image_path /
# data.images[].path / fallback_text 的 sandbox 标记), 正文
# display_text 只有一句话。旧发送只取 reply_text, 附件在
# 协议层就丢了, 群里永远只有文字。口径与 private_chat
# _event_attachments 一致: 完整 workspace 路径是附件身份,
# 通用名 (image.png) 无路径不猜。
import re as _re

_MARKER_RE = _re.compile(
    r"(?:sandbox://)?(workspace/[\w\-.\u4e00-\u9fff/]+"
    r"\.(?:png|jpe?g|gif|webp|bmp|svg|avif|mp4|mov|webm|"
    r"mkv|m4v|mp3|wav|m4a|ogg|flac|aac|opus|pdf|zip|rar|"
    r"7z|tar|gz|md|txt|rtf|docx|doc|xlsx|xls|pptx|ppt|"
    r"csv|tsv|json|epub|odt|ods|odp|srt|ass|vtt|lrc|"
    r"part\d{1,4}|z\d{2}|\d{3}))", _re.I)


def _event_attachments(ev):
    """单事件附件列表 [{name, rel_path, size?}], 去重。"""
    if not isinstance(ev, dict):
        return []
    payload = ev.get("payload") if isinstance(
        ev.get("payload"), dict) else {}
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
        key = rel.lower()
        if key in seen:
            if isinstance(size, (int, float)) and size:
                for item in out:
                    if item["rel_path"].lower() == key:
                        item["size"] = int(size)
            return
        seen.add(key)
        item = {"name": name, "rel_path": rel}
        if isinstance(size, (int, float)) and size:
            item["size"] = int(size)
        out.append(item)

    data = payload.get("data") if isinstance(
        payload.get("data"), dict) else {}
    metadata = payload.get("metadata") if isinstance(
        payload.get("metadata"), dict) else {}
    for source in (payload, data, ev):
        for key in ("display_text", "fallback_text", "content",
                    "text"):
            value = source.get(key)
            if isinstance(value, str):
                for rel in _MARKER_RE.findall(value):
                    add(rel)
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
    paths = [a for a in out if "/" in a["rel_path"]]
    if paths:
        names = {a["name"].lower() for a in paths}
        out = [a for a in out if "/" in a["rel_path"]
               or (a["name"].lower() not in names
                   and not _re.fullmatch(
                       r"(image|file|video|audio)\.[a-z0-9]+",
                       a["name"], _re.I))]
    return out


def _reply_event_attachments(ev):
    """正式回复/媒体呈现事件的附件; 草稿与用户回声不算。"""
    name = str(ev.get("event_name") or "")
    if name == "message.assistant":
        return _event_attachments(ev) if _assistant_reply(ev) \
            else []
    if name == "delta.presentation":
        payload = ev.get("payload") if isinstance(
            ev.get("payload"), dict) else {}
        if str(payload.get("kind") or "").lower() in (
                "file", "image", "video", "audio"):
            return _event_attachments(ev)
    return []


def _close_gateway(gw):
    if gw is not None:
        try:
            gw.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            pass


def _prepare_head(worker_id, session_id, proxy, enabled_flag,
                  gateway_factory, t0):
    """开关 -> import -> 代理归一化 (不取 Cookie)。

    返回 (gateway_class, proxy_dict, error_dict)。热池命中时只走
    这一步, 不开浏览器取 Cookie。"""
    flag = enabled(worker_id) if enabled_flag is None else bool(enabled_flag)
    if not flag:
        return None, None, _fallback(
            "disabled", "proto_sidecar_disabled",
            worker_id=worker_id, session_id=session_id, t0=t0)
    try:
        gateway_class = gateway_factory or _load_gateway_class()
    except Exception as e:  # noqa: BLE001 - 未装包/装坏都回退
        return None, None, _fallback(
            "import_missing",
            sanitize(f"muse_cli_gateway_unavailable: "
                     f"{type(e).__name__}: {e}"),
            worker_id=worker_id, session_id=session_id, t0=t0)
    try:
        proxy_dict = _normalize_proxy(proxy)
    except Exception as e:  # noqa: BLE001
        return None, None, _fallback(
            "invalid_proxy", sanitize(f"invalid_proxy: {e}"),
            worker_id=worker_id, session_id=session_id, t0=t0)
    return gateway_class, proxy_dict, None


def _fetch_cookie_checked(worker_id, session_id, fetch_cookies, t0):
    """现取 Cookie 并校验 hatch_sess。返回 (cookies, secrets, err)。"""
    secrets_list: list[str] = []
    try:
        cookies = _call_fetch_cookies(fetch_cookies, worker_id)
    except Exception as e:  # noqa: BLE001
        return None, secrets_list, _fallback(
            "cookie_fetch_failed",
            sanitize(f"cookie_fetch_failed: {type(e).__name__}: {e}",
                     secrets_list),
            worker_id=worker_id, session_id=session_id, t0=t0)
    _register_cookie_secrets(cookies, secrets_list)
    if "hatch_sess=" not in cookies:
        return None, secrets_list, _fallback(
            "missing_session_cookie", "missing_session_cookie: no hatch_sess",
            worker_id=worker_id, session_id=session_id, t0=t0)
    return cookies, secrets_list, None


def _prepare(worker_id, session_id, fetch_cookies, proxy, enabled_flag,
             gateway_factory, t0):
    """发送前准备: 开关 -> import -> 代理归一化 -> 取 Cookie。

    返回 (gateway_class, proxy_dict, cookies, secrets_list, error_dict);
    error_dict 非 None 时其余为 None, 调用方直接返回它。此阶段
    任何失败都还没发消息, safe_to_fallback=True。
    顺序刻意把 import 放在取 Cookie 之前: 包缺失时不白开浏览器。
    (兼容旧调用; 新代码走 gateway_session 复用。)
    """
    gateway_class, proxy_dict, err = _prepare_head(
        worker_id, session_id, proxy, enabled_flag, gateway_factory,
        t0)
    if err is not None:
        return None, None, None, [], err
    cookies, secrets_list, err = _fetch_cookie_checked(
        worker_id, session_id, fetch_cookies, t0)
    if err is not None:
        return None, None, None, [], err
    return gateway_class, proxy_dict, cookies, secrets_list, None


# ---------- 会话复用: 操作内嵌套 + 短 TTL 内存热池 ----------
def _pool_ttl():
    try:
        return max(0.0, float(os.environ.get(ENV_POOL_TTL, "300")))
    except (TypeError, ValueError):
        return 300.0


def _close_entry(entry):
    timer = entry.get("timer")
    if timer is not None:
        timer.cancel()
        entry["timer"] = None
    _close_gateway(entry.get("gw"))
    entry["gw"] = None
    entry["secrets"].clear()


def _expire_entry(worker_id, entry_id):
    with _PROTO_LOCK:
        entry = _POOL.get(str(worker_id))
        if entry is None or entry["id"] != entry_id:
            return
        if entry["refs"] > 0:
            entry["expired"] = True
            return
        _POOL.pop(str(worker_id), None)
        _close_entry(entry)


def _arm_expiry(worker_id, entry):
    ttl = _pool_ttl()
    if entry.get("timer") is not None:
        entry["timer"].cancel()
        entry["timer"] = None
    entry["expires_at"] = time.monotonic() + ttl
    entry["expired"] = False
    if ttl > 0:
        timer = threading.Timer(ttl, _expire_entry,
                                args=(str(worker_id), entry["id"]))
        timer.daemon = True
        timer.start()
        entry["timer"] = timer


def _clear_pool():
    with _PROTO_LOCK:
        for wid, entry in list(_POOL.items()):
            _POOL.pop(wid, None)
            if entry["refs"] > 0:
                entry["expired"] = True
            else:
                _close_entry(entry)


def invalidate_pool(worker_id=None):
    """协议出错后失效热池 (下次现取重建), 防坏连接被复用。"""
    with _PROTO_LOCK:
        if worker_id is None:
            _clear_pool()
            return
        entry = _POOL.pop(str(worker_id), None)
        if entry is not None:
            if entry["refs"] > 0:
                entry["expired"] = True
            else:
                _close_entry(entry)


class _ProtoSession:
    """gateway_session 产出: gw / secrets / err / reused / invalidate。"""

    def __init__(self, gw, secrets, err, entry=None, reused=False):
        self.gw = gw
        self.secrets = secrets
        self.err = err
        self.reused = reused
        self._entry = entry

    def invalidate(self):
        if self._entry is not None:
            with _PROTO_LOCK:
                self._entry["expired"] = True
                if _POOL.get(self._entry["worker_id"]) is self._entry:
                    _POOL.pop(self._entry["worker_id"], None)


def _construct_lock(wid):
    with _PROTO_LOCK:
        return _CONSTRUCT_LOCKS.setdefault(wid, threading.Lock())


@contextlib.contextmanager
def gateway_session(worker_id, *, fetch_cookies, proxy=None,
                    enabled=None, gateway_factory=None,
                    session_id=None,
                    pool=True, priority=0):
    """一次协议会话。不同成员并发, 同成员 entry 锁串行。

    代理环境只在建连瞬间持 _EnvGate (同代理并发、不同代理
    互斥、priority 高者先入场); 已建连 WS 调用不读环境
    变量, yield 期间不持门。热池默认 300 秒滑动过期。
    """
    t0 = time.monotonic()
    wid = str(worker_id)
    gateway_class, proxy_dict, err = _prepare_head(
        worker_id, session_id, proxy, enabled, gateway_factory,
        t0)
    if err is not None:
        yield _ProtoSession(None, [], err)
        return
    stack = getattr(_ACTIVE, "stack", None)
    if stack is None:
        stack = _ACTIVE.stack = []
    entry = None
    reused = False
    for active_wid, active_entry in reversed(stack):
        if active_wid == wid and not active_entry["expired"] \
                and active_entry["proxy"] == proxy_dict:
            entry = active_entry
            reused = True
            break
    use_pool = bool(pool and gateway_factory is None
                    and _pool_ttl() > 0)
    if entry is None and use_pool:
        with _PROTO_LOCK:
            pooled = _POOL.get(wid)
            if pooled is not None and not pooled["expired"] \
                    and pooled["proxy"] == proxy_dict \
                    and time.monotonic() < pooled["expires_at"]:
                entry = pooled
                reused = True
            elif pooled is not None:
                _POOL.pop(wid, None)
                if pooled["refs"] == 0:
                    _close_entry(pooled)
                else:
                    pooled["expired"] = True
    if entry is None:
        # 同成员建连单飞; 不同成员取 Cookie 并发 (整合方限流)。
        with _construct_lock(wid):
            if use_pool:
                with _PROTO_LOCK:
                    pooled = _POOL.get(wid)
                    if pooled is not None and not pooled["expired"] \
                            and pooled["proxy"] == proxy_dict \
                            and time.monotonic() < pooled["expires_at"]:
                        entry = pooled
                        reused = True
            if entry is None:
                cookies, secrets_list, err = _fetch_cookie_checked(
                    worker_id, session_id, fetch_cookies, t0)
                if err is not None:
                    yield _ProtoSession(None, secrets_list, err)
                    return
                with _PROTO_LOCK:
                    _POOL_SEQ[0] += 1
                    seq = _POOL_SEQ[0]
                entry = {"id": seq, "worker_id": wid, "gw": None,
                         "proxy": proxy_dict, "secrets": secrets_list,
                         "refs": 0, "expired": False, "timer": None,
                         "expires_at": 0.0, "pooled": False,
                         "lock": _PriorityRLock()}
                try:
                    # 环境变量只影响建连 HTTP/WS 握手, 短临界区。
                    with _ENV_GATE.hold(proxy_dict, secrets_list,
                                        priority=priority):
                        entry["gw"] = gateway_class(cookies)
                except Exception as e:  # noqa: BLE001
                    secrets_list.clear()
                    yield _ProtoSession(None, [], _fallback(
                        "pre_send_error",
                        sanitize(f"pre_send_error: "
                                 f"{type(e).__name__}: {e}"),
                        worker_id=worker_id, session_id=session_id,
                        t0=t0))
                    return
                finally:
                    cookies = None
                    del cookies
                if use_pool:
                    entry["pooled"] = True
                    with _PROTO_LOCK:
                        _POOL[wid] = entry
                        _arm_expiry(wid, entry)
    with _PROTO_LOCK:
        entry["refs"] += 1
    stack.append((wid, entry))
    entry["lock"].acquire(priority=priority)
    try:
        yield _ProtoSession(entry["gw"], entry["secrets"],
                            None, entry=entry, reused=reused)
    finally:
        entry["lock"].release()
        stack.pop()
        with _PROTO_LOCK:
            entry["refs"] -= 1
            if entry["refs"] == 0:
                entry["secrets"].clear()
                if entry["expired"] or not entry["pooled"]:
                    if _POOL.get(wid) is entry:
                        _POOL.pop(wid, None)
                    _close_entry(entry)
                else:
                    _arm_expiry(wid, entry)


def prewarm_gateway(worker_id, *, fetch_cookies, proxy=None,
                    enabled=None):
    """预热热池: 只建连入池不发调用; 已热直接回 reused。

    低优先级入场, 不堵用户当前会话建连 (2026-12-16)。"""
    t0 = time.monotonic()
    with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                         proxy=proxy, enabled=enabled,
                         priority=-1) as sess:
        return {"ok": sess.err is None, "reused": sess.reused,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "error": (sess.err or {}).get("fallback_reason")}



# ---------- 核心: 协议发送 ----------
def _send_via_proto_once(worker_id, message, *, session_id=None, fetch_cookies,
                   proxy=None, timeout_s=30.0, wait_reply=False,
                   poll_interval_s=0.5, enabled=None,
                   gateway_factory=None, priority=0,
                   expect_attachments=False) -> dict:
    """经协议侧车给某技师发一条 owner 消息。

    参数:
      worker_id: 技师 id (仅用于回调与结果标注, 本模块不查配置)。
      message: 消息文本。
      session_id: None = 主对话; 传旁聊 id 则发到该旁聊。
      fetch_cookies: 整合方注入的现取 Cookie 回调 (见
        _call_fetch_cookies 约定), 在串行锁内调用。
      proxy: 该技师代理 dict / URL 字符串 / None (直连)。
      timeout_s: 发送后等回声 (及 wait_reply 时等回复) 的上限秒数。
        注意 muse_cli 的 call_json 本身无超时参数 (试点亦然),
        单次历史请求挂死无法在此层打断, 整合方需有外层看门狗。
      wait_reply: True 时回声确认后继续等正式回复填 reply_text;
        派单场景保持 False。
      enabled: None = 读环境变量开关; True/False = 配置显式覆盖。
      gateway_factory: 测试注入点, 生产传 None (惰性 import)。

    返回 dict 字段见 _result; 绝不抛异常, 绝不带凭证细节。
    """
    t0 = time.monotonic()
    with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                         proxy=proxy, enabled=enabled,
                         gateway_factory=gateway_factory,
                         session_id=session_id,
                         priority=priority) as sess:
        if sess.err is not None:
            log.info("proto_sidecar send worker=%s status=%s",
                     worker_id, sess.err["status"])
            return sess.err
        gw = sess.gw
        secrets_list = sess.secrets
        # 发送前: 建连接 + 取基线 seq。错误 session_id 在此
        # 被服务端拒绝 (试点回退演练), 尚未发消息, 可回退。
        try:
            before = _history_events(gw, session_id, limit=20)
            base_seq = before[-1].get("seq", 0) if before else 0
        except Exception as e:  # noqa: BLE001
            sess.invalidate()
            return _fallback(
                "pre_send_error",
                sanitize(f"pre_send_error: {type(e).__name__}: {e}",
                         secrets_list),
                worker_id=worker_id, session_id=session_id, t0=t0)
        body = {"items": [{"type": "text", "text": message}],
                "node_id": NODE_ID, "capabilities": {}}
        if session_id:
            body["session_id"] = session_id
        try:
            gw._open("chat.stream", body=body)
        except Exception as e:  # noqa: BLE001
            # 发送调用抛错: 消息可能已达服务端, 不可自动重发。
            sess.invalidate()
            return _result(
                ok=False, channel="proto",
                status="send_error_uncertain",
                worker_id=worker_id, session_id=session_id,
                fallback_reason=sanitize(
                    f"send_error_uncertain: "
                    f"{type(e).__name__}: {e}", secrets_list),
                elapsed_s=time.monotonic() - t0,
                safe_to_fallback=False)
        # 发送后: 轮询历史确认回声恰好 1 条 (同试点判定)。
        echo_seqs = set()
        reply_text = ""
        reply_options = []
        reply_option_style = None
        reply_atts = {}
        last_seq = base_seq
        last_event_at = time.monotonic()
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                events = _history_events(gw, session_id, limit=50)
            except Exception:  # noqa: BLE001 - 已发送, 继续等到超时
                events = []
            for ev in events:
                if ev.get("seq", 0) > last_seq:
                    last_seq = ev.get("seq", 0)
                    last_event_at = time.monotonic()
                if ev.get("seq", 0) <= base_seq:
                    continue
                if _is_echo(ev, message):
                    echo_seqs.add(ev.get("seq"))
                reply = _assistant_reply(ev)
                if reply:
                    reply_text = reply
                    opts, opt_style = _assistant_options(ev)
                    if opts:
                        reply_options = opts
                        reply_option_style = opt_style
                for att in _reply_event_attachments(ev):
                    reply_atts[att["rel_path"].lower()] = att
            if len(echo_seqs) > 1:
                break
            if echo_seqs and (reply_text or not wait_reply):
                # 要图/文件时中间一句 (如「生成测试图…」) 不是
                # 最终回复: 附件没到就继续等 (生成静默期可达
                # 数十秒), 附件到齐或静默 60 秒才收。普通聊天
                # 不受影响, 第一句正式回复即返回。
                if wait_reply and expect_attachments \
                        and reply_text and not reply_atts \
                        and time.monotonic() - last_event_at < 60:
                    time.sleep(max(0.0, float(poll_interval_s)))
                    continue
                # 正文带 widget 标记但选项标签还没到: 标签在
                # payload.widgets, 可能晚一个事件; 立即收窗
                # 群里只剩无按钮文本、老板只能去私聊批。
                if wait_reply and reply_text \
                        and "[[hatch_widget:" in reply_text \
                        and not reply_options \
                        and time.monotonic() < deadline \
                        and time.monotonic() - last_event_at < 15:
                    time.sleep(max(0.0, float(poll_interval_s)))
                    continue
                if wait_reply and reply_text and (
                        expect_attachments or reply_atts):
                    # 多附件一条回复: 每个文件一个呈现事件,
                    # 逐个到达可间隔数秒。旧逻辑正式回复后
                    # 只多等 1 秒就收窗, 后面的附件全丢
                    # (2026-12-21 8/5/6/2号只落第一个; 单
                    # 事件带多图的 4号不受影响)。改为附件
                    # 静默期: 最后事件后 quiet 秒无新事件
                    # 才收; 超时上限仍由 deadline 兜底,
                    # 再晚的由群聊 followup watcher 救援。
                    try:
                        quiet_s = float(
                            os.environ.get(
                                "PMO_PROTO_ATT_QUIET_S")
                            or os.environ.get(
                                "MUSEHUB_PROTO_ATT_QUIET_S")
                            or 6.0)
                    except Exception:
                        quiet_s = 6.0
                    if time.monotonic() < deadline and (
                            time.monotonic() - last_event_at
                            < max(0.0, quiet_s)):
                        time.sleep(max(
                            0.0, float(poll_interval_s)))
                        continue
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.0, float(poll_interval_s)))
        reply_attachments = list(reply_atts.values())
        echo_count = len(echo_seqs)
        elapsed = time.monotonic() - t0
        if echo_count > 1:
            result = _result(
                ok=False, channel="proto",
                status="duplicate_suspected",
                worker_id=worker_id, session_id=session_id,
                fallback_reason="duplicate_suspected: "
                                f"echo_count={echo_count}",
                echo_count=echo_count,
                reply_text=reply_text or None,
                reply_attachments=reply_attachments,
                reply_options=reply_options,
                reply_option_style=reply_option_style,
                elapsed_s=elapsed, safe_to_fallback=False,
                duplicate_suspected=True)
        elif echo_count == 1:
            result = _result(
                ok=True, channel="proto",
                status=("sent_with_reply" if reply_text else
                        "sent_reply_timeout" if wait_reply
                        else "sent"),
                worker_id=worker_id, session_id=session_id,
                echo_count=1, reply_text=reply_text or None,
                reply_attachments=reply_attachments,
                reply_options=reply_options,
                reply_option_style=reply_option_style,
                elapsed_s=elapsed, safe_to_fallback=False)
        else:
            result = _result(
                ok=False, channel="proto",
                status="sent_unconfirmed",
                worker_id=worker_id, session_id=session_id,
                fallback_reason="sent_unconfirmed: no user echo "
                                "before timeout",
                echo_count=0, reply_text=reply_text or None,
                reply_attachments=reply_attachments,
                reply_options=reply_options,
                reply_option_style=reply_option_style,
                elapsed_s=elapsed, safe_to_fallback=False)
        if not result["ok"]:
            sess.invalidate()
        log.info("proto_sidecar send worker=%s status=%s "
                 "echo=%d elapsed=%.3fs reused=%s",
                 worker_id, result["status"], echo_count, elapsed,
                 sess.reused)
        result["reused_session"] = sess.reused
        return result


def send_via_proto(worker_id, message, **kwargs) -> dict:
    """协议发送入口：仅发送前瞬时网络错误自动重试。

    SSL/连接中断发生在建连或取发送前基线时，消息确定未发出，
    最多尝试 3 次；一旦进入发送调用，结果不确定绝不重发。
    """
    result = None
    for attempt in range(1, 4):
        result = _send_via_proto_once(worker_id, message, **kwargs)
        result["attempts"] = attempt
        if not (result.get("status") == "pre_send_error"
                and result.get("safe_to_fallback")
                and _is_transient_network_error(result)
                and attempt < 3):
            return result
        log.info("proto_sidecar transient pre-send retry worker=%s "
                 "attempt=%d", worker_id, attempt)
        time.sleep(0.8 * attempt)
    return result


def _stat_size_from(payload):
    """fs.stat 返回里防御性找文件大小 (嵌套 dict)。"""
    stack = [payload]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for key in ("size", "bytes", "byte_len", "file_size"):
                value = cur.get(key)
                if isinstance(value, (int, float)) \
                        and not isinstance(value, bool) \
                        and value >= 0:
                    return int(value)
            stack.extend(cur.values())
    return None


def _gateway_stat_size(gw, path):
    """fs.stat 源文件真实大小; 不可用返回 None (不抛)。"""
    try:
        return _stat_size_from(
            gw.call_json("fs.stat", body={"path": path}))
    except Exception:  # noqa: BLE001 - stat 不可用回退声明大小
        return None


def download_member_file(worker_id, rel_path, *, fetch_cookies,
                         proxy=None, enabled=None, timeout=60,
                         expected_size=None):
    """按完整 workspace rel_path 取成员工作区文件字节。

    群聊附件同步用: 成员回复附的图在各自工作区, 下载落盘到
    群文件目录后群里才能直接显示。失败返回 None, 不抛异常,
    Cookie 现取现用不落盘。只认 workspace/ 下无 .. 的路径。
    先 fs.stat 源文件真实大小: 声明 expected_size 过时以
    stat 为准; stat 不可用才用 expected_size。大小不一致
    视为截断, 重试后仍不一致返回 None, 绝不把截断字节当
    完整文件交付 (2026-12-20 act1-b 只解出约 5 秒教训)。
    日志只记 worker/rel/大小, 不记凭证。
    """
    rel = str(rel_path or "").strip().replace("\\", "/")
    if rel.startswith("sandbox://"):
        rel = rel[len("sandbox://"):]
    rel = rel.lstrip("/")
    if not rel.startswith("workspace/") or ".." in rel.split("/"):
        return None
    declared = int(expected_size) if isinstance(
        expected_size, (int, float)) \
        and not isinstance(expected_size, bool) \
        and expected_size else None
    for attempt in range(3):
        want = declared
        try:
            with gateway_session(
                    worker_id, fetch_cookies=fetch_cookies,
                    proxy=proxy, enabled=enabled,
                    priority=1) as sess:
                if sess.err is not None:
                    return None
                stat_size = _gateway_stat_size(sess.gw, rel)
                if stat_size is not None:
                    if declared is not None \
                            and stat_size != declared:
                        log.info(
                            "download_member_file stat size "
                            "worker=%s rel=%s stat=%d declared=%d",
                            worker_id, rel, stat_size, declared)
                    want = stat_size
                data = sess.gw.download_file(rel, timeout=timeout)
        except Exception:  # noqa: BLE001 - 取不到由调用方如实提示
            data = None
        if isinstance(data, (bytes, bytearray)):
            if want is not None and len(data) == want:
                return bytes(data)
            if want is None and data:
                return bytes(data)
            if data or want:
                log.warning(
                    "download_member_file truncated worker=%s "
                    "rel=%s got=%d want=%s attempt=%d",
                    worker_id, rel, len(data), want, attempt + 1)
        if attempt < 2:
            time.sleep(0.8 * (attempt + 1))
    return None


def write_member_file(worker_id, rel_path, data, *, fetch_cookies,
                      proxy=None, enabled=None, chunk_bytes=45056):
    """把字节直写进成员工作区 (fs.write data_base64, 2026-12-18
    领队账号实测: 二进制写入读回字节一致)。

    文件直传转发用: 源成员字节经内存中转写进目标成员
    workspace, 不落 服务器 交付目录。分块 append 防大文件单请求
    过大; 写后 fs.stat 核大小, 不一致返回失败。只认
    workspace/ 下无 .. 的路径。返回 {ok, rel_path, size} 或
    {ok: False, detail}, 绝不带凭证细节。
    """
    import base64 as _b64
    rel = str(rel_path or "").strip().replace("\\", "/")
    if rel.startswith("sandbox://"):
        rel = rel[len("sandbox://"):]
    rel = rel.lstrip("/")
    if not rel.startswith("workspace/") or ".." in rel.split("/") \
            or not isinstance(data, (bytes, bytearray)) or not data:
        return {"ok": False, "detail": "直传路径或文件不合法"}
    data = bytes(data)
    # fs 路径相对成员 home (如 workspace/your_files、MEMORY.md),
    # 不能拼 ~/ : 网关不展开 ~, 会落到字面 ~/ 目录 (2026-12-18
    # 生图测试直传落字面 ~ 目录实测)。
    path = rel
    import hashlib as _hl
    want_hash = _hl.sha256(data).hexdigest()

    def _stat_size(gw):
        return _gateway_stat_size(gw, path)

    def _write_once(gw):
        offset = 0
        first = True
        while offset < len(data):
            chunk = data[offset:offset + chunk_bytes]
            res = gw.call_json("fs.write", body={
                "path": path,
                "data_base64": _b64.b64encode(chunk).decode(),
                "overwrite": first, "append": not first,
                "create_parent": True})
            if isinstance(res, dict) and (
                    res.get("ok") is False or res.get("error")):
                raise IOError(
                    f"fs.write rejected at {offset}: "
                    f"{str(res.get('error') or res.get('detail') or '')[:120]}")
            offset += len(chunk)
            first = False

    try:
        with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                             proxy=proxy, enabled=enabled,
                             priority=1) as sess:
            if sess.err is not None:
                return {"ok": False,
                        "detail": "目标成员协议不可用，未直传"}
            gw = sess.gw
            last_detail = "直传后校验不一致"
            for attempt in range(2):
                _write_once(gw)
                # stat 强制校验: 拿不到大小或不一致都不算成功
                # (2026-12-20 截断文件被报直传成功教训)。
                try:
                    size = _stat_size(gw)
                except Exception:  # noqa: BLE001
                    size = None
                if size != len(data):
                    last_detail = (
                        f"直传后大小校验不一致: 落盘 {size} / "
                        f"应 {len(data)}")
                    log.warning(
                        "write_member_file size mismatch "
                        "worker=%s rel=%s got=%s want=%d "
                        "attempt=%d", worker_id, rel, size,
                        len(data), attempt + 1)
                    continue
                # 读回哈希校验: 读回截断/损坏即重写; 读回
                # 通道本身失败时以 stat 为准不误杀。
                back = None
                try:
                    back = gw.download_file(path, timeout=120)
                except Exception:  # noqa: BLE001
                    back = None
                if isinstance(back, (bytes, bytearray)) and back:
                    if _hl.sha256(bytes(back)).hexdigest() \
                            != want_hash:
                        last_detail = "直传读回哈希校验不一致"
                        log.warning(
                            "write_member_file hash mismatch "
                            "worker=%s rel=%s attempt=%d",
                            worker_id, rel, attempt + 1)
                        continue
                return {"ok": True, "rel_path": rel,
                        "size": len(data), "sha256": want_hash}
            return {"ok": False, "detail": last_detail}
    except Exception as e:  # noqa: BLE001
        return {"ok": False,
                "detail": sanitize(
                    f"直传失败: {type(e).__name__}: {e}")[:300]}


# ---------- 旁聊: 建 / 归档 (补测与二期用) ----------
def create_session(worker_id, *, fetch_cookies, proxy=None, title=None,
                   enabled=None, gateway_factory=None,
                   priority=0) -> dict:
    """新建旁聊 (session.start, 同试点 body); title 非空时顺带改名
    (改名失败不影响建聊结果, 同试点)。返回 dict 同 _result 形状,
    session_id 为新建旁聊 id。"""
    t0 = time.monotonic()
    with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                         proxy=proxy, enabled=enabled,
                         gateway_factory=gateway_factory,
                         priority=priority) as sess:
        if sess.err is not None:
            log.warning(
                "proto_sidecar create_session worker=%s status=%s "
                "elapsed=%.1fs reason=%s", worker_id,
                sess.err.get("status"), time.monotonic() - t0,
                str(sess.err.get("fallback_reason") or "")[:200])
            return sess.err
        gw = sess.gw
        secrets_list = sess.secrets
        try:
            res = gw.call_json(
                "session.start",
                body={"method": "/api/session/start",
                      "params": {"origin": "fresh",
                                 "lifecycle": "persistent"}})
            new_id = None
            if isinstance(res, dict):
                new_id = res.get("session_id") or res.get("id")
            if not new_id:
                log.warning(
                    "proto_sidecar create_session worker=%s "
                    "no session_id elapsed=%.1fs", worker_id,
                    time.monotonic() - t0)
                return _fallback(
                    "create_session_failed",
                    "create_session_failed: no session_id in response",
                    worker_id=worker_id, session_id=None, t0=t0)
            if title:
                try:
                    gw.call_json("session.rename",
                                 body={"session_id": new_id,
                                       "title": title})
                except Exception:  # noqa: BLE001 - 同试点, 改名尽力而为
                    pass
            return _result(ok=True, channel="proto",
                           status="session_created",
                           worker_id=worker_id, session_id=new_id,
                           elapsed_s=time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001
            sess.invalidate()
            reason = sanitize(
                f"create_session_failed: "
                f"{type(e).__name__}: {e}", secrets_list)
            log.warning(
                "proto_sidecar create_session worker=%s "
                "elapsed=%.1fs reason=%s", worker_id,
                time.monotonic() - t0, reason[:200])
            return _fallback(
                "create_session_failed", reason,
                worker_id=worker_id, session_id=None, t0=t0)


def archive_session(worker_id, session_id, *, fetch_cookies, proxy=None,
                    enabled=None, gateway_factory=None) -> dict:
    """归档旁聊 (session.archive, 同试点 body)。返回 dict 同
    _result 形状。"""
    t0 = time.monotonic()
    with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                         proxy=proxy, enabled=enabled,
                         gateway_factory=gateway_factory,
                         session_id=session_id) as sess:
        if sess.err is not None:
            return sess.err
        gw = sess.gw
        secrets_list = sess.secrets
        try:
            gw.call_json("session.archive",
                         body={"method": "/api/session/archive",
                               "session_id": session_id})
            return _result(ok=True, channel="proto",
                           status="session_archived",
                           worker_id=worker_id, session_id=session_id,
                           elapsed_s=time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001
            sess.invalidate()
            return _fallback(
                "archive_session_failed",
                sanitize(f"archive_session_failed: "
                         f"{type(e).__name__}: {e}", secrets_list),
                worker_id=worker_id, session_id=session_id, t0=t0)


def rename_session(worker_id, session_id, title, *, fetch_cookies,
                   proxy=None, enabled=None,
                   gateway_factory=None) -> dict:
    """旁聊改名 (session.rename, 同建聊时改名 body)。

    真改官方旁聊名; 失败返回 fallback 形状, 调用方决定是否
    落本地别名。主会话无 session_id 不走这里。"""
    t0 = time.monotonic()
    title = str(title or "").strip()
    if not session_id or not title:
        return _fallback("rename_session_failed",
                         "rename_session_failed: empty session/title",
                         worker_id=worker_id, session_id=session_id,
                         t0=t0)
    with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                         proxy=proxy, enabled=enabled,
                         gateway_factory=gateway_factory,
                         session_id=session_id) as sess:
        if sess.err is not None:
            return sess.err
        gw = sess.gw
        secrets_list = sess.secrets
        try:
            res = gw.call_json("session.rename",
                               body={"session_id": session_id,
                                     "title": title})
            if isinstance(res, dict) and res.get("error"):
                sess.invalidate()
                return _fallback(
                    "rename_session_failed",
                    sanitize("rename_session_failed: "
                             f"{res.get('error')}", secrets_list),
                    worker_id=worker_id, session_id=session_id,
                    t0=t0)
            return _result(ok=True, channel="proto",
                           status="session_renamed",
                           worker_id=worker_id,
                           session_id=session_id,
                           elapsed_s=time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001
            sess.invalidate()
            return _fallback(
                "rename_session_failed",
                sanitize(f"rename_session_failed: "
                         f"{type(e).__name__}: {e}", secrets_list),
                worker_id=worker_id, session_id=session_id, t0=t0)


# ---------- 头像素材: avatar.assets 灰度拉取 (owner 2026-12-16) ----------
AVATAR_SCENES = ("idle", "working", "making_something", "waking",
                 "milestone_level_up")
# 全身变体映射默认空: 现行走 activity 透明全身图 + status.working
# alpha 透明视频, 不用 call.idle/working@7:12 白底全身素材覆盖。
# 映射留作未来配置开关, 填了才覆盖对应场景。
AVATAR_FULLBODY = {}
# activity 活动图 (owner 2026-12-17): 官方 25 张全是单帧透明
# WebP、无视频变体; 每成员按 wid 哈希选一张全身活动图存
# activity 场景, 前端浮动动画播放。curated 避开睡觉/就医类。
AVATAR_ACTIVITY = ("activity.reading", "activity.workout_running",
                   "activity.travel", "activity.concert",
                   "activity.call", "activity.workout_yoga",
                   "activity.taking_photo", "activity.work_time")
_AVATAR_MAX_BYTES = 25 * 1024 * 1024


def _avatar_asset_path(item, kind):
    node = item.get(kind) if isinstance(item, dict) else None
    if not isinstance(node, dict):
        return ""
    appearances = node.get("appearances")
    if not isinstance(appearances, dict):
        return ""
    for mode in ("alpha", "light", "dark"):
        appearance = appearances.get(mode)
        if not isinstance(appearance, dict):
            continue
        for entry in appearance.get("files") or []:
            if isinstance(entry, dict) and str(entry.get("path") or "").strip():
                return str(entry["path"]).strip()
    return ""


def _clean_avatar_path(path):
    clean = str(path or "").replace("\\", "/").strip()
    if not (clean.startswith("workspace/avatars/")
            or clean.startswith("assets/avatar/")):
        return ""
    if ".." in clean.split("/") or "\x00" in clean:
        return ""
    return clean


def _sniff_avatar_media(data, kind):
    data = bytes(data or b"")
    if kind == "still":
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "png"
        if data.startswith(b"\xff\xd8\xff"):
            return "jpg"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp"
        return ""
    if data[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if len(data) > 8 and data[4:8] == b"ftyp":
        return "mp4"
    return ""


def fetch_avatar_assets(worker_id, *, fetch_cookies, proxy=None,
                        enabled=None, gateway_factory=None) -> dict:
    """经协议拉账号虚拟形象场景素材。

    enabled 须由调用方显式传 True 才开（不跟随派单协议开关）；
    Cookie 现取现用不落库，Gateway 用完即关。返回
    {ok,status,worker_id,scenes:{scene:{still:{data,ext},
    video:{data,ext},loop}},detail}，不抛异常、不带凭证。
    """
    t0 = time.monotonic()
    with gateway_session(worker_id, fetch_cookies=fetch_cookies,
                         proxy=proxy, enabled=enabled,
                         gateway_factory=gateway_factory,
                         pool=False) as sess:
        if sess.err is not None:
            err = sess.err
            return {"ok": False, "status": err["status"],
                    "worker_id": worker_id, "scenes": {},
                    "detail": err.get("fallback_reason") or err["status"]}
        gw = sess.gw
        secrets_list = sess.secrets
        try:
            raw = gw.call_json("avatar.assets", timeout=30)
            assets = []
            if isinstance(raw, dict):
                assets = raw.get("assets") or []
            scenes = {}
            for item in assets if isinstance(assets, list) else []:
                if not isinstance(item, dict):
                    continue
                asset_id = str(item.get("id") or item.get("asset_id")
                               or "").strip()
                fullbody = asset_id in AVATAR_FULLBODY
                if asset_id in AVATAR_ACTIVITY:
                    import hashlib as _hl
                    pick = AVATAR_ACTIVITY[
                        int(_hl.sha256(str(worker_id).encode())
                            .hexdigest()[:8], 16)
                        % len(AVATAR_ACTIVITY)]
                    if asset_id != pick:
                        continue
                    scene = "activity"
                elif fullbody:
                    scene = AVATAR_FULLBODY[asset_id]
                elif asset_id.startswith("status."):
                    scene = asset_id.split(".", 1)[1]
                    if scene not in AVATAR_SCENES:
                        continue
                else:
                    continue
                entry = {"still": None, "video": None,
                         "loop": bool(((item.get("video") or {})
                                       .get("playback") or {})
                                      .get("loop"))
                         if isinstance(item.get("video"), dict)
                         else False}
                still_path = _clean_avatar_path(
                    _avatar_asset_path(item, "still"))
                if still_path:
                    try:
                        data = gw.request(
                            "fs.raw",
                            path_params={"*path": still_path},
                            timeout=30)
                        ext = _sniff_avatar_media(data, "still")
                        if ext and 0 < len(data) <= _AVATAR_MAX_BYTES:
                            entry["still"] = {"data": bytes(data),
                                              "ext": ext}
                    except Exception:  # noqa: BLE001 单场景失败不拖垮
                        pass
                video_path = _clean_avatar_path(
                    _avatar_asset_path(item, "video"))
                if video_path:
                    try:
                        data = gw.request(
                            "fs.raw",
                            path_params={"*path": video_path},
                            timeout=60)
                        ext = _sniff_avatar_media(data, "video")
                        if ext and 0 < len(data) <= _AVATAR_MAX_BYTES:
                            entry["video"] = {"data": bytes(data),
                                              "ext": ext}
                    except Exception:  # noqa: BLE001
                        pass
                if entry["still"] or entry["video"]:
                    if fullbody:
                        # 全身变体覆盖近景; 缺 still/video 的一侧
                        # 保留 status.* 已拉到的素材。
                        old = scenes.get(scene) or {}
                        entry = {"still": entry["still"] or old.get("still"),
                                 "video": entry["video"] or old.get("video"),
                                 "loop": entry["loop"]}
                        scenes[scene] = entry
                    elif scene not in scenes:
                        scenes[scene] = entry
                    else:
                        # status.* 后到时不覆盖已选全身变体, 只补缺侧。
                        old = scenes[scene]
                        old["still"] = old.get("still") or entry["still"]
                        old["video"] = old.get("video") or entry["video"]
            return {"ok": bool(scenes),
                    "status": "avatar_assets_fetched" if scenes
                    else "avatar_assets_empty",
                    "worker_id": worker_id, "scenes": scenes,
                    "detail": f"scenes={len(scenes)}",
                    "elapsed_s": round(time.monotonic() - t0, 3)}
        except Exception as e:  # noqa: BLE001
            sess.invalidate()
            return {"ok": False, "status": "avatar_fetch_failed",
                    "worker_id": worker_id, "scenes": {},
                    "detail": sanitize(
                        f"avatar_fetch_failed: {type(e).__name__}: {e}",
                        secrets_list)}
