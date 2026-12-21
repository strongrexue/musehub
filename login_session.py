#!/usr/bin/env python3
"""内嵌网页登录：一次一个登录会话（后台自用）。

替代原来“粘贴 cookie 导入”的入口。流程：
- 后台点开始 -> 在 服务器上临时起一个 Chromium
  （复用 pw_engine.PlaywrightSender._launch，和派单同一个启动参数），
  打开 https://muse.ai/ 登录页；
- 直播画面以约 1fps 的 JPEG 推给前端，鼠标点击 / 键盘 / 滚轮经接口
  转发进浏览器，用户直接在画面里登录；
- 检测到 profile 里出现 hatch_sess 就关浏览器，调 on_logged_in 回调
  （admin.py 里：跑现成的 MANAGER.test_account 验证，通过才写账号
  记录、入编；不过的不存账号）。登录浏览器用小视口 1280x860
  （LOGIN_VIEWPORT），截图比派单的 1440x2400 小得多，直播不卡；
  鼠标移动也转发（前端 100ms 节流），光标/悬停能跟上。

约束（修订）：
- 新开登录不再等待旧会话结束：waiting/running 的旧会话自动取消
  接管（各自独立 profile/display/VNC 端口，旧的后台收尾），
  verifying 的旧会话（已登上在保存）不打断、并行跑完；
  残留僵尸会话（过期未结束/线程已死）自动清理。
- 10 分钟超时自动关；成功 / 失败 / 超时 / 取消都立刻关浏览器、
  失败或取消时删掉临时 profile 目录；平时零开销（不常驻浏览器）。
- 密码 / cookie 绝不记日志、不进接口返回；cookie 只活在 Chromium
  profile 里（登录态写进最终的 profile 目录，和原来导入一样的落点）。

登录出口与派单出口一致（一期小修）：
- 调用方通过 proxy_provider（首选）或 proxy 把该技师的专属代理
  交进来；有代理登录浏览器就走代理、无代理直连，绝不因代理
  配置无效 / 预检不通而回退直连（回退正是触发风控的隐患）。
- 代理凭据现读不缓存：proxy_provider 在开窗前一刻才被调用
  （每次 resolve_proxy() 都重新调用，收尾验证也可再调一次现读），
  会话对象只存 provider 本身与出口类型，绝不存凭据；日志与
  接口返回只记有无代理 / 出口类型 / 预检延迟，不记凭据与代理地址。
- 开窗前预检 muse.ai 与 auth.meta.com 两域名（走同一代理或
  直连，单域名约 5 秒超时、两域名并行）；任一不通就不开窗，
  会话走 failed、detail 给明确中文提示（哪个域名不通、延迟数值），
  并触发 on_start_failed。

存量重登（mode="relogin"）：
- 复用该成员现有 account_id + profile 目录开窗，不新建账号、
  不清 profile；失败 / 取消 / 超时 / 预检不通一律保留原 profile
  （keep_profile，_cleanup_profile 直接跳过），只有登录窗的
  「清缓存重登」按钮（clear_profile_first）才在开窗前清掉
  profile 内容。
- 原 profile 里可能还留着已失效的 hatch_sess：开窗落稳后先
  快照旧值，cookie 值发生变化（新会话签发）才算登上，避免
  窗口一开就被旧 cookie 误判关闭。
- 同一 profile 已有会话时：waiting/running 的取消并等它关完
  再开新窗（同一 user-data-dir 不能两个 Chromium 同占）；
  verifying 的不打断、直接报忙。

本模块顶层只用标准库；Playwright 与 mh_proxy 只在工作线程里
lazy import，这样没装 Playwright 的环境也能 import 本模块、
跑注册桩测试，启动失败时会话走 failed，不把整个后台拖垮。
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import queue
import secrets
import shutil
import socket
import ssl
import threading
import time
from urllib.parse import quote, unquote, urlsplit

log = logging.getLogger("musehub-login-session")

SITE_URL = "https://muse.ai/"
LOGIN_TIMEOUT_S = 600  # 10 分钟
COOKIE_CHECK_INTERVAL_S = 2.0
# 登录浏览器视口：比派单的 1440x2400 小，截图小、直播不卡；
# 登录表单放得下。派单仍用 _launch 的默认 1440x2400，不动。
LOGIN_VIEWPORT = {"width": 1280, "height": 860}
# 登录前预检：登录页与认证域名都要通才开窗。单域名超时约 5 秒、
# 两域名并行探，正常登录最多多等约 5 秒，不通也不拖着。
PREFLIGHT_HOSTS = ("muse.ai", "auth.meta.com")
PREFLIGHT_TIMEOUT_S = 5.0


class LoginBusyError(RuntimeError):
    """已有登录会话进行中。"""


class LoginStartError(RuntimeError):
    """登录会话起不来（浏览器启动失败等）。"""


class LoginPreflightError(RuntimeError):
    """登录前预检未通过 / 代理配置无效：不开窗。str(e) 是可直接
    给用户看的中文提示（不含任何凭据）。"""


class _LoginCancelled(Exception):
    """开窗前（预检阶段）用户取消：窗口没打开过。"""


# ---------- 代理归一化（与 workers.json / 派单同口径） ----------
def normalize_login_proxy(raw):
    """把调用方给的代理归一化成派单同款
    {"server", "username", "password"}；None / 空 -> None（直连）。

    raw 可为 None、URL 字符串（含凭据的 http://user:pass@host:port
    也认，凭据拆到独立字段）、或 {"server", "username", "password"}
    dict（workers.json proxy 字段原样）。无效值抛 ValueError，
    报错文案不回显 raw（里面可能有凭据）。优先复用 mh_proxy 的
    split_proxy_url / normalize_server（与 quota_probe._normalize_proxy
    同口径），mh_proxy 不在时走等价的本地校验兜底。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        raw = {"server": raw}
    if not isinstance(raw, dict):
        raise ValueError("代理配置无效（应为 URL 字符串或对象）")
    try:
        from mh_proxy import normalize_server, split_proxy_url
    except ImportError:
        return _normalize_proxy_fallback(raw)
    try:
        d = split_proxy_url(dict(raw))
        server = (d.get("server") or "").strip()
        if not server:
            return None
        return {"server": normalize_server(server),
                "username": str(d.get("username") or ""),
                "password": str(d.get("password") or "")}
    except ValueError:
        # mh_proxy 的报错不含凭据，但统一换成中文且绝不回显原值。
        raise ValueError("代理配置无效（地址或凭据格式不对）") from None


def _normalize_proxy_fallback(raw):
    """mh_proxy 不可用时的等价校验（只认 http/socks5/socks5h）。"""
    server = raw.get("server")
    if not isinstance(server, str) or not server.strip():
        return None
    try:
        parsed = urlsplit(server.strip())
        port = parsed.port if parsed.port is not None else (
            1080 if parsed.scheme in ("socks5", "socks5h") else 80)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "socks5", "socks5h") or not host
                or parsed.path not in ("", "/") or parsed.query
                or parsed.fragment or not 1 <= port <= 65535
                or any(c.isspace() or ord(c) < 32 for c in server)):
            raise ValueError
        username = str(raw.get("username") or "")
        password = str(raw.get("password") or "")
        if parsed.username is not None or parsed.password is not None:
            username = unquote(parsed.username or "", errors="strict")
            password = unquote(parsed.password or "", errors="strict")
        host = f"[{host}]" if ":" in host else host.encode("idna").decode()
    except (ValueError, UnicodeError):
        raise ValueError("代理配置无效（地址或凭据格式不对）") from None
    return {"server": f"{parsed.scheme}://{host}:{port}",
            "username": username, "password": password}


def _exit_type(proxy):
    return "proxy" if proxy else "direct"


def _exit_label(proxy):
    return "专属代理" if proxy else "直连"


def _scrub(text, proxy):
    """把异常文案里可能带上的代理凭据抹掉再记日志（密码原文、
    URL 编码形、Basic 认证头形都抹）。"""
    out = str(text)
    if proxy:
        password = proxy.get("password") or ""
        username = proxy.get("username") or ""
        # 长的先抹（组合形先于单独密码/用户名），免得留下半截。
        secrets_to_hide = []
        if username or password:
            basic = base64.b64encode(
                f"{username}:{password}".encode()).decode()
            secrets_to_hide += [basic, f"{username}:{password}"]
        secrets_to_hide += [quote(password, safe=""), password, username]
        for s in secrets_to_hide:
            if s:
                out = out.replace(s, "***")
    return out


# ---------- 登录前预检（muse.ai + auth.meta.com） ----------
class _ProbeError(Exception):
    """预检单域名失败，str 是安全的中文短因（不含地址/凭据）。"""


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("probe deadline exceeded")
    return left


def _recv_until(sock, marker, deadline, limit=65536):
    buf = bytearray()
    while marker not in buf:
        sock.settimeout(_remaining(deadline))
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            break
    return bytes(buf)


def _recv_exact(sock, size, deadline):
    buf = bytearray()
    while len(buf) < size:
        sock.settimeout(_remaining(deadline))
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise _ProbeError("代理无响应")
        buf.extend(chunk)
    return bytes(buf)


def _connect_via_proxy(proxy, host, deadline):
    """经代理建到 host:443 的 TCP 隧道（HTTP CONNECT / SOCKS5）。
    失败抛 _ProbeError / TimeoutError / OSError，绝不回退直连。"""
    parsed = urlsplit(proxy["server"])
    sock = socket.create_connection(
        (parsed.hostname, parsed.port), timeout=_remaining(deadline))
    try:
        username = proxy.get("username") or ""
        password = proxy.get("password") or ""
        if parsed.scheme == "http":
            lines = [f"CONNECT {host}:443 HTTP/1.1",
                     f"Host: {host}:443"]
            if username or password:
                basic = base64.b64encode(
                    f"{username}:{password}".encode()).decode()
                lines.append(f"Proxy-Authorization: Basic {basic}")
            lines.append("Proxy-Connection: close")
            sock.settimeout(_remaining(deadline))
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            head = _recv_until(sock, b"\r\n\r\n", deadline)
            first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            parts = first.split(" ", 2)
            status = int(parts[1]) if len(parts) > 1 and \
                parts[1].isdigit() else 0
            if status == 407:
                raise _ProbeError("代理认证失败")
            if status != 200:
                raise _ProbeError(
                    f"代理拒绝连接（HTTP {status or '无响应'}）")
        else:  # socks5 / socks5h：域名交给代理解析（远端 DNS）
            user_b = username.encode()
            pass_b = password.encode()
            if len(user_b) > 255 or len(pass_b) > 255:
                raise _ProbeError("代理凭据过长")
            method = 2 if (username or password) else 0
            sock.settimeout(_remaining(deadline))
            sock.sendall(bytes((5, 1, method)))
            if _recv_exact(sock, 2, deadline) != bytes((5, method)):
                raise _ProbeError("代理认证方式被拒绝")
            if method == 2:
                sock.sendall(bytes((1, len(user_b))) + user_b
                             + bytes((len(pass_b),)) + pass_b)
                if _recv_exact(sock, 2, deadline) != bytes((1, 0)):
                    raise _ProbeError("代理认证失败")
            domain = host.encode("idna")
            sock.sendall(bytes((5, 1, 0, 3, len(domain))) + domain
                         + (443).to_bytes(2, "big"))
            reply = _recv_exact(sock, 4, deadline)
            if reply[:3] != bytes((5, 0, 0)):
                raise _ProbeError("代理拒绝连接")
            addr_len = {1: 4, 4: 16}.get(reply[3])
            if reply[3] == 3:
                addr_len = _recv_exact(sock, 1, deadline)[0]
            if addr_len is None:
                raise _ProbeError("代理响应无效")
            _recv_exact(sock, addr_len + 2, deadline)
        return sock
    except Exception:
        sock.close()
        raise


def _probe_host(host, proxy=None, timeout=PREFLIGHT_TIMEOUT_S):
    """探一个域名：经 proxy（None=直连）建 TLS 并发 HEAD，
    拿到任意 HTTP 状态码即算连通（404/302 也证明路通）。
    返回 {host, ok, latency_ms, status, error}；error 是中文短因。
    整体受 timeout 截止约束（连接/TLS/读响应共用一个 deadline）。"""
    t0 = time.monotonic()
    deadline = t0 + timeout
    sock = None
    try:
        if proxy:
            sock = _connect_via_proxy(proxy, host, deadline)
        else:
            sock = socket.create_connection(
                (host, 443), timeout=_remaining(deadline))
        sock.settimeout(_remaining(deadline))
        context = ssl.create_default_context()
        sock = context.wrap_socket(sock, server_hostname=host)
        sock.settimeout(_remaining(deadline))
        sock.sendall(
            f"HEAD / HTTP/1.1\r\nHost: {host}\r\n"
            "User-Agent: musehub-login-preflight\r\n"
            "Connection: close\r\n\r\n".encode())
        head = _recv_until(sock, b"\r\n", deadline)
        first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = first.split(" ", 2)
        status = int(parts[1]) if len(parts) > 1 and \
            parts[1].isdigit() else 0
        if not status:
            raise _ProbeError("目标无响应")
        return {"host": host, "ok": True,
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "status": status, "error": ""}
    except _ProbeError as e:
        error = str(e)
    except (TimeoutError, socket.timeout):
        error = "超时"
    except ssl.SSLError:
        error = "TLS 握手失败"
    except socket.gaierror:
        error = "域名解析失败"
    except OSError:
        error = "连接失败"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
    return {"host": host, "ok": False,
            "latency_ms": round((time.monotonic() - t0) * 1000),
            "status": 0, "error": error}


def preflight_login_exit(proxy=None, timeout=PREFLIGHT_TIMEOUT_S,
                         hosts=PREFLIGHT_HOSTS, probe_fn=None):
    """开窗前预检：两域名并行探（同一代理或直连），任一不通即
    整体不通过。返回 {ok, exit_type, results, detail}，detail 是
    可直接给用户看的中文（含哪个域名不通、各自延迟数值）。"""
    probe = probe_fn or _probe_host
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        results = list(pool.map(lambda h: probe(h, proxy, timeout), hosts))
    ok = all(r["ok"] for r in results)
    label = _exit_label(proxy)
    if ok:
        detail = "登录前预检通过（出口：%s）：%s" % (
            label, "，".join(f"{r['host']} {r['latency_ms']}ms"
                              for r in results))
    else:
        parts = []
        for r in results:
            if r["ok"]:
                parts.append(f"{r['host']} 正常（{r['latency_ms']}ms）")
            else:
                parts.append(
                    f"{r['host']} 不通（{r['error']}，{r['latency_ms']}ms）")
        hint = "请检查代理/网络后重试" if proxy else "请检查网络后重试"
        detail = ("登录前预检未通过，未打开登录窗口（出口：%s）：%s。%s。"
                  % (label, "；".join(parts), hint))
    return {"ok": ok, "exit_type": _exit_type(proxy),
            "results": results, "detail": detail}


class LoginSession:
    """一次登录会话的状态（只存元数据，不存 cookie / 密码）。"""

    __slots__ = ("session_id", "kind", "label", "role", "worker_label",
                 "token", "account_id", "profile_dir", "status", "detail",
                 "result", "created_at", "expires_at",
                 "cancel_requested", "cmd_queue", "last_focus",
                 "key_count", "viewport", "exit_type", "preflight",
                 "responsibilities", "position", "vnc_stack",
                 "thread", "superseded", "_proxy_provider",
                 "mode", "member_id", "keep_profile",
                 "clear_profile_first")

    def __init__(self, *, kind, label, role, worker_label, token=None,
                 account_id, profile_dir, proxy_provider=None,
                 responsibilities="", position="",
                 mode="new", member_id=None, keep_profile=False,
                 clear_profile_first=False):
        self.session_id = "login-" + secrets.token_hex(6)
        self.kind = kind  # "admin" (自用登录, )
        self.label = label
        self.role = role
        self.worker_label = worker_label
        self.token = token  # 兼容旧字段, 自用登录恒 None
        self.vnc_stack = None
        self.responsibilities = responsibilities or ""
        self.position = position or ""
        self.account_id = account_id
        self.profile_dir = profile_dir
        # mode: "new" 新账号登录（临时 profile，失败删）/
        # "relogin" 存量重登（复用现有 profile，永不删）。
        self.mode = mode
        self.member_id = member_id  # 重登的成员 id（技师 id / leader）
        self.keep_profile = bool(keep_profile)
        # 仅「清缓存重登」按钮置 True：开窗前清 profile 内容。
        self.clear_profile_first = bool(clear_profile_first)
        self.status = "waiting"  # waiting|running|verifying|done|failed|cancelled|timeout
        self.detail = ""
        self.result = None
        now = time.time()
        self.created_at = now
        self.expires_at = now + LOGIN_TIMEOUT_S
        self.cancel_requested = False
        self.thread = None
        self.superseded = False  # 被新登录接管取消
        self.cmd_queue = queue.Queue(maxsize=200)
        # last_focus: 最近一次点击后 document.activeElement 的
        # {tag, type, placeholder}，只含元素描述、不含任何值/输入内容。
        self.last_focus = None
        self.key_count = 0  # 本会话已处理的 key 指令条数（不记键值）
        # 登录浏览器视口（CSS 像素），点击坐标以此校验/钳制。
        self.viewport = {"width": 1440, "height": 2400}
        # 出口类型："proxy"（专属代理）/ "direct"（直连）；预检
        # 跑完才定，之前为 None。只存类型，绝不存代理地址/凭据。
        self.exit_type = None
        # 预检延迟 {域名: ms}，跑完才有；不含地址/凭据。
        self.preflight = None
        # 代理来源回调（现读不缓存）：只存回调本身，不存它返回的
        # 凭据。None = 直连。
        self._proxy_provider = proxy_provider

    def resolve_proxy(self):
        """现读一次代理并归一化：每次调用都重新问 provider
        （开窗前调一次，收尾验证/落盘时可再调，拿到的是当下
        配置）。无 provider 返回 None（直连）；配置无效抛
        ValueError（文案不含凭据），调用方不得回退直连。"""
        if self._proxy_provider is None:
            return None
        return normalize_login_proxy(self._proxy_provider())

    def public(self):
        """给前端的状态（不含 token / profile 路径 / cookie /
        代理地址与凭据；只给出口类型与预检延迟）。"""
        return {"session_id": self.session_id, "kind": self.kind,
                "label": self.label, "status": self.status,
                "mode": self.mode, "member_id": self.member_id,
                "detail": self.detail,
                "started_at": self.created_at,
                "expires_at": self.expires_at,
                "result": self.result,
                "last_focus": self.last_focus,
                "key_count": self.key_count,
                "exit_type": self.exit_type,
                "preflight": (dict(self.preflight)
                              if self.preflight else None)}


_ACTIVE = ("waiting", "running", "verifying")
_TERMINAL = ("done", "failed", "cancelled", "timeout")


class LoginSessionManager:
    """登录会话注册表：最新会话是 current（VNC/输入指向它），
    被接管的旧会话与 verifying 的旧会话在后台并行收尾。
    浏览器跑在独立的 daemon 线程里（Playwright 同步 API 必须在
    创建它的线程里用），每会话独立 profile/display/VNC 端口。"""

    def __init__(self, profiles_root, on_logged_in=None,
                 on_start_failed=None, proxy_provider=None,
                 preflight_fn=None):
        self.profiles_root = profiles_root
        # on_logged_in(session) -> (ok, detail, result_dict|None):
        #   在登录浏览器已完全关闭后调用，跑验证、写账号、入编。
        #   验证/落盘要走同一出口时，在回调里 session.resolve_proxy()
        #   现读一次（不缓存凭据）。
        self.on_logged_in = on_logged_in
        # on_start_failed(session): 窗口没打开就失败时调用（预检
        #   不通 / 代理配置无效 / 浏览器起不来 / 预检阶段取消），
        #   用于失败清理。
        self.on_start_failed = on_start_failed
        # 全局默认代理来源（可选）：start() 没单独给 proxy /
        # proxy_provider 时用它。回调无参，返回 raw 代理或 None；
        # 开窗前现读。按技师区分代理时请在 start() 里逐会话给。
        self.proxy_provider = proxy_provider
        # 预检实现（测试注入用）：preflight_fn(proxy) -> 与
        # preflight_login_exit 同形的 dict。None = 真预检。
        self.preflight_fn = preflight_fn
        self._lock = threading.Lock()
        self._session = None  # 最新会话（current 指向它）
        self._sessions = {}   # session_id -> LoginSession（全部未清理）
        self._last = None  # 最近一次已结束的会话（看最终结果用）

    def _reap_zombies_locked(self):
        """清理残留僵尸：已终态的移出注册表（保留 _last）；
        线程已死却还挂 active 的标 timeout；过期远超上限的
        waiting/running 强制取消。调用方须持锁。"""
        now = time.time()
        for sid, s in list(self._sessions.items()):
            if s.status in _TERMINAL:
                if s is not self._session:
                    del self._sessions[sid]
                continue
            thread_dead = s.thread is not None and not s.thread.is_alive()
            if thread_dead:
                s.status = "timeout"
                s.detail = "登录会话已中断，请重新开始登录"
                if s is not self._session:
                    del self._sessions[sid]
            elif s.status in ("waiting", "running") \
                    and now > s.expires_at + 180:
                s.cancel_requested = True
                s.superseded = True

    # ---------- 查询 ----------
    def current_vnc_stack(self):
        cur = self.current_full()
        return getattr(cur, "vnc_stack", None) if cur else None

    def current(self):
        """当前会话的公开状态；没有进行中的会话时返回 None。"""
        with self._lock:
            self._reap_zombies_locked()
            s = self._session
            if s is None or s.status in _TERMINAL:
                return None
            return s.public()

    def current_full(self):
        """当前会话对象（内部用）；没有进行中的会话时返回 None。"""
        with self._lock:
            self._reap_zombies_locked()
            s = self._session
            if s is None or s.status in _TERMINAL:
                return None
            return s


    def last(self):
        """最近一次已结束的会话公开状态（领队看最终结果用）；没有返回 None。"""
        with self._lock:
            return self._last.public() if self._last is not None else None

    # ---------- 启动 / 输入 / 截图 / 取消 ----------
    def start(self, *, kind, label, role, worker_label, token=None,
              proxy=None, proxy_provider=None,
              responsibilities="", position="",
              account_id=None, profile_dir=None,
              mode="new", member_id=None, clear_profile_first=False):
        """起一个登录会话（只建会话对象、拉起工作线程，不等浏览器；
        预检与开窗在工作线程里跑，结果看会话 status/detail）。
        已有未完成会话时自动接管：waiting/running 的旧会话取消
        后台收尾，verifying 的不打断并行保存，永不报忙等待。

        存量重登（mode="relogin"）：调用方给现有 account_id +
        profile_dir，复用原 profile 开窗、失败永不删 profile；
        同一 profile 的旧会话取消后等它关完再开（同目录不能
        两个 Chromium 同占），同一 profile 正在 verifying 的
        直接抛 LoginBusyError。clear_profile_first 仅「清缓存
        重登」按钮用，开窗前清 profile 内容。

        代理（二选一，都不给 = 用管理器默认 provider，再没有 = 直连）：
        - proxy_provider（首选）：无参回调，开窗前现读该技师代理
          （如每次读 workers.json），返回 raw 代理或 None。凭据
          不进会话对象、不缓存。
        - proxy：raw 代理快照（URL 字符串或 workers.json proxy
          dict）。来源本就是表单输入、无处现读时用它；只活在
          本次会话的闭包里，不记日志、不进接口返回。
        逐会话给的优先于管理器默认。"""
        if proxy_provider is not None and not callable(proxy_provider):
            raise TypeError("proxy_provider 必须是可调用对象")
        if proxy_provider is None and proxy is not None:
            snapshot = proxy
            proxy_provider = lambda: snapshot  # noqa: E731
        if proxy_provider is None:
            proxy_provider = self.proxy_provider
        relogin = mode == "relogin"
        if relogin and (not account_id or not profile_dir):
            raise ValueError("relogin 必须给现有 account_id + profile_dir")
        same_profile_threads = []
        with self._lock:
            self._reap_zombies_locked()
            for old in list(self._sessions.values()):
                same_profile = bool(profile_dir) and \
                    old.profile_dir == profile_dir
                if same_profile and old.status == "verifying":
                    # 同一 profile 正在验证保存：测试浏览器占着
                    # 目录，不能并行开窗，明示稍后再试。
                    raise LoginBusyError(
                        "该成员正在验证保存，请等它完成后再重新登录")
                if old.status in ("waiting", "running"):
                    # 接管：旧窗口自动取消、后台关浏览器清 profile，
                    # 新会话立刻开始，不等它收尾（独立 profile/
                    # display/VNC 端口，互不占用）。同一 profile
                    # 的例外：等它关完再开，见下方 join。
                    old.cancel_requested = True
                    old.superseded = True
                    old.detail = "已被新登录接管，正在关闭旧窗口…"
                    log.info("login session superseded by new start "
                             "old=%s status=%s",
                             old.session_id, old.status)
                    if same_profile and old.thread is not None:
                        same_profile_threads.append(old.thread)
                # verifying：已登上正在验证保存，不打断，并行跑完。
        # 同一 profile 的旧浏览器关完才能开新窗（SingletonLock）；
        # 在锁外等，最多 20 秒，超时也继续（启动失败会明示，
        # profile 保留）。
        for t in same_profile_threads:
            t.join(timeout=20)
        with self._lock:
            self._reap_zombies_locked()
            if not relogin:
                account_id = "mhub-" + secrets.token_hex(6)
                profile_dir = os.path.join(self.profiles_root, account_id)
            session = LoginSession(
                kind=kind, label=label, role=role,
                worker_label=worker_label, token=token,
                account_id=account_id,
                profile_dir=profile_dir,
                proxy_provider=proxy_provider,
                responsibilities=responsibilities,
                position=position,
                mode=mode, member_id=member_id,
                keep_profile=relogin,
                clear_profile_first=bool(clear_profile_first)
                and relogin)
            self._session = session
            self._sessions[session.session_id] = session
        t = threading.Thread(target=self._run, args=(session,),
                             daemon=True,
                             name=f"login-{session.session_id}")
        session.thread = t
        t.start()
        return session.public()

    def input(self, session_id, cmd):
        """把一条输入指令推进会话的队列。会话不对 / 不在进行中时报 KeyError。"""
        with self._lock:
            s = self._sessions.get(session_id)
        if s is None:
            raise KeyError("no active login session")
        if s.status not in ("waiting", "running"):
            raise KeyError("login session not running")
        try:
            s.cmd_queue.put_nowait(cmd)
        except queue.Full:
            pass
        return True


    def cancel(self, session_id):
        """请求取消（工作线程看到后关浏览器、清 profile）。"""
        with self._lock:
            s = self._sessions.get(session_id)
        if s is None or s.status in _TERMINAL:
            return False
        s.cancel_requested = True
        return True

    # ---------- 工作线程 ----------
    def _run(self, session):
        try:
            self._run_inner(session)
        finally:
            with self._lock:
                # 被接管的旧会话收尾不覆盖新会话的最终结果。
                if self._last is None or session.created_at \
                        >= self._last.created_at:
                    self._last = session
                if session is not self._session:
                    self._sessions.pop(session.session_id, None)
            # 只记条数，不记键值、不记输入内容。
            log.info("login session finished status=%s key_commands=%s",
                     session.status, session.key_count)

    def _run_inner(self, session):
        pw = context = None
        sender = None
        started_ok = False
        logged_in = False
        proxy = None  # 只活在本线程局部（开窗+日志脱敏用），不进会话
        try:
            # ---- 开窗前：现读代理 + 预检，不通不开窗、不回退直连 ----
            if session.cancel_requested:
                raise _LoginCancelled
            session.detail = "正在预检登录出口（muse.ai / auth.meta.com）…"
            try:
                proxy = session.resolve_proxy()
            except Exception:  # noqa: BLE001 - 配置无效一律不开窗
                # 不记异常原文（provider 报错可能带配置内容）。
                log.warning("login proxy config invalid; window not opened")
                raise LoginPreflightError(
                    "登录代理配置无效，未打开登录窗口（出口：专属代理）。"
                    "请检查代理配置后重试。") from None
            session.exit_type = _exit_type(proxy)
            if self.preflight_fn is not None:
                pre = self.preflight_fn(proxy)
            else:
                pre = preflight_login_exit(proxy)
            session.preflight = {r["host"]: r["latency_ms"]
                                 for r in pre["results"]}
            # 只记出口类型与各域名延迟/成败，不记代理地址与凭据。
            log.info("login preflight exit=%s ok=%s %s",
                     session.exit_type, pre["ok"],
                     " ".join("%s=%sms%s" % (r["host"], r["latency_ms"],
                                             "" if r["ok"] else "(failed)")
                              for r in pre["results"]))
            if session.cancel_requested:
                raise _LoginCancelled
            if not pre["ok"]:
                raise LoginPreflightError(pre["detail"])
            session.detail = ""
            if session.clear_profile_first:
                # 「清缓存重登」：唯一允许清存量 profile 的入口，
                # 预检通过、开窗前清内容（目录本身保留）。
                self._wipe_profile_contents(session.profile_dir)
                log.info("relogin clear-cache: profile wiped member=%s",
                         session.member_id)
            from pw_engine import PlaywrightSender
            sender = PlaywrightSender(login_wait=120)
            # 云端浏览器登录 (): 只走 noVNC
            # headed 画面流, 截图轮询已撤; VNC 起不来直接报错。
            session.vnc_stack = None
            _headed = {}
            try:
                from vnc_login import VncStack, headed_launch_kwargs
                _stack = VncStack(session_id=session.session_id,
                                  width=LOGIN_VIEWPORT["width"],
                                  height=LOGIN_VIEWPORT["height"])
                _stack.start()
                session.vnc_stack = _stack
                _hk = headed_launch_kwargs(_stack.display, LOGIN_VIEWPORT)
                _headed = {"headless": False, "env": _hk.get("env")}
                log.info("login vnc stack started display=%s",
                         _stack.display)
            except Exception as _ve:  # noqa: BLE001
                session.vnc_stack = None
                log.warning("login vnc unavailable: %s",
                            type(_ve).__name__)
                raise LoginPreflightError(
                    "云端浏览器画面启动失败，未打开登录窗口。"
                    "请检查容器 noVNC 组件后重试。") from None
            # 有专属代理走代理、无代理直连：与派单同一出口。
            pw, context = sender._launch(session.profile_dir, proxy,
                                         viewport=LOGIN_VIEWPORT,
                                         **_headed)
            started_ok = True
            session.status = "running"
            log.info("login window opened exit=%s", session.exit_type)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                vp = page.viewport_size
                if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
                    session.viewport = {"width": int(vp["width"]),
                                        "height": int(vp["height"])}
            except Exception:  # noqa: BLE001 - 拿不到就用默认 1440x2400
                pass
            # 页面加载失败自动重试一次（commit 即可，登录表单随后
            # 渲染；画面已直播，用户能看到进度）。两次都失败才报
            # 明确原因，不让会话挂死在空白页。
            _goto_err = None
            for _attempt in range(2):
                if session.cancel_requested:
                    break
                try:
                    page.goto(SITE_URL, wait_until="domcontentloaded",
                              timeout=60000)
                    _goto_err = None
                    break
                except Exception as _ge:  # noqa: BLE001
                    _goto_err = _ge
                    log.warning("login page goto attempt %s failed: %s",
                                _attempt + 1, type(_ge).__name__)
                    time.sleep(1.0)
            if _goto_err is not None and not session.cancel_requested:
                raise LoginPreflightError(
                    "登录页打开失败（网络或出口异常），请点重开浏览器"
                    "或重新开始登录。") from None
            # 存量重登：原 profile 可能留着已失效的 hatch_sess，
            # 落稳后快照旧值，值变了（新会话签发）才算登上；
            # 新账号 profile 是空的，快照为 None，行为不变。
            initial_sess = None
            if session.mode == "relogin":
                session.detail = (
                    "重新登录窗口已打开（复用原 profile，不清数据）；"
                    "在画面里登录，登上后自动验证保存。")
                for _ in range(20):
                    if session.cancel_requested:
                        break
                    time.sleep(0.1)
                try:
                    initial_sess = {c.get("name"): c.get("value")
                                    for c in context.cookies()
                                    }.get("hatch_sess")
                except Exception:  # noqa: BLE001
                    initial_sess = None
            last_cookie_check = 0.0
            while time.time() < session.expires_at:
                if session.cancel_requested:
                    break
                self._drain_commands(page, session)
                now = time.time()
                if now - last_cookie_check >= COOKIE_CHECK_INTERVAL_S:
                    last_cookie_check = now
                    try:
                        cookies = {c.get("name"): c.get("value")
                                   for c in context.cookies()}
                    except Exception:  # noqa: BLE001
                        cookies = {}
                    if cookies.get("hatch_sess") and \
                            cookies.get("hatch_sess") != initial_sess:
                        # 等 1.5 秒让同批 cookie 落全，再确认一次
                        # （重登时还要确认仍是新值，不是旧失效值）。
                        time.sleep(1.5)
                        try:
                            cookies = {c.get("name"): c.get("value")
                                       for c in context.cookies()}
                        except Exception:  # noqa: BLE001
                            cookies = {}
                        if cookies.get("hatch_sess") and \
                                cookies.get("hatch_sess") != initial_sess:
                            logged_in = True
                            break
                time.sleep(0.1)
        except _LoginCancelled:
            # 预检阶段取消：窗口从没打开过，按启动失败退还口令，
            # 会话立刻释放（可马上再开新登录）。
            session.status = "cancelled"
            session.detail = ("已被新登录接管" if session.superseded else "已取消")
            if self.on_start_failed is not None:
                try:
                    self.on_start_failed(session)
                except Exception:  # noqa: BLE001
                    pass
            self._cleanup_profile(session)
            return
        except LoginPreflightError as e:
            # 预检不通 / 代理配置无效：不开窗、不回退直连。
            # detail 是现成的中文提示（哪个域名不通、延迟数值）。
            session.status = "failed"
            session.detail = str(e)
            log.warning("login preflight blocked window exit=%s",
                        session.exit_type)
            if self.on_start_failed is not None:
                try:
                    self.on_start_failed(session)
                except Exception:  # noqa: BLE001
                    pass
            self._cleanup_profile(session)
            return
        except Exception as e:  # noqa: BLE001 - 启动失败 / 页面异常都走 failed
            session.status = "failed"
            session.detail = (f"登录浏览器启动失败（{type(e).__name__}），"
                              "请重新开始登录；反复失败检查代理/网络。")
            # 异常原文可能带代理凭据，脱敏后再记。
            log.warning("login session failed to start: %s",
                        _scrub(e, proxy))
            if not started_ok and self.on_start_failed is not None:
                try:
                    self.on_start_failed(session)
                except Exception:  # noqa: BLE001
                    pass
            self._cleanup_profile(session)
            return
        finally:
            proxy = None  # 凭据不留过开窗阶段（验证时现读）
            _stack = getattr(session, "vnc_stack", None)
            if _stack is not None:
                try:
                    _stack.stop()
                except Exception:  # noqa: BLE001
                    pass
                session.vnc_stack = None
            # 先彻底关掉登录浏览器（profile 写盘），再跑验证回调。
            # 验证会另起浏览器开同一个 profile，绝不能两个浏览器同时占着。
            if context is not None and sender is not None:
                try:
                    sender._close(pw, context)
                except Exception:  # noqa: BLE001
                    pass
        if session.cancel_requested:
            session.status = "cancelled"
            session.detail = ("已被新登录接管" if session.superseded else "已取消")
            self._cleanup_profile(session)
            return
        if not logged_in:
            session.status = "timeout"
            session.detail = ("10 分钟没登上，已自动关闭；原 profile "
                              "已保留，可再点重新登录"
                              if session.mode == "relogin" else
                              "10 分钟没登上，已自动关闭；请重新开始登录")
            self._cleanup_profile(session)
            return
        session.status = "verifying"
        session.detail = "已登录，正在验证并保存账号…"
        try:
            if self.on_logged_in is None:
                raise RuntimeError("no on_logged_in handler")
            ok, detail, result = self.on_logged_in(session)
        except Exception as e:  # noqa: BLE001
            ok, detail, result = False, f"保存账号失败：{e}", None
        if result and result.get("cancelled"):
            # 验证中用户点了取消：取消信号一路传进验证里了，
            # on_logged_in 已立刻中止、什么都没存。这里把会话置
            # cancelled（终端状态）并清临时 profile，start() 马上
            # 就能再开新登录，不再 409。
            session.status = "cancelled"
            session.detail = ("已被新登录接管" if session.superseded else "已取消")
            self._cleanup_profile(session)
            return
        if ok:
            session.status = "done"
            session.detail = detail or "已保存"
            session.result = result
        else:
            session.status = "failed"
            session.detail = detail or "登录测试未通过，账号未保存"
            self._cleanup_profile(session)

    @staticmethod
    def _clamp(session, x, y, kind):
        """坐标钳制到登录浏览器视口内；越界只记坐标数字。
        避免 Playwright 对越界坐标抛错导致整条指令丢掉。"""
        vw = (session.viewport or {}).get("width", 1440)
        vh = (session.viewport or {}).get("height", 2400)
        if x < 0 or y < 0 or x >= vw or y >= vh:
            log.warning("login %s out of viewport: x=%s y=%s "
                        "viewport=%sx%s", kind, x, y, vw, vh)
            return max(0, min(vw - 1, x)), max(0, min(vh - 1, y))
        return x, y

    def _drain_commands(self, page, session):
        """把队列里的输入指令转发进浏览器（点击 / 移动 / 按键 / 打字 / 滚轮）。"""
        while True:
            try:
                cmd = session.cmd_queue.get_nowait()
            except queue.Empty:
                return
            try:
                t = cmd.get("type")
                if t == "click":
                    x = int(cmd.get("x", 0))
                    y = int(cmd.get("y", 0))
                    cx, cy = self._clamp(session, x, y, "click")
                    page.mouse.click(cx, cy)
                    # 点完看焦点落在哪：只存元素的 tag/type/placeholder，
                    # 绝不存值 / 输入内容。前端据此提示用户是否点中了输入框。
                    try:
                        focus = page.evaluate(
                            "() => { const el = document.activeElement;"
                            " if (!el) return null;"
                            " return {tag: el.tagName || '',"
                            " type: el.getAttribute('type') || '',"
                            " placeholder: (el.getAttribute('placeholder')"
                            " || '').slice(0, 64)}; }")
                    except Exception:  # noqa: BLE001 - 拿不到焦点也不影响
                        focus = None
                    if isinstance(focus, dict):
                        session.last_focus = focus
                elif t == "move":
                    # 鼠标移动（前端 100ms 节流后发来）：只跟光标/悬停，
                    # 不读焦点、不计 key。
                    x = int(cmd.get("x", 0))
                    y = int(cmd.get("y", 0))
                    cx, cy = self._clamp(session, x, y, "move")
                    page.mouse.move(cx, cy)
                elif t == "key":
                    key = str(cmd.get("key", ""))
                    if key in ("Shift", "Control", "Alt", "Meta",
                               "CapsLock", "NumLock", "ScrollLock"):
                        continue
                    session.key_count += 1
                    if "+" in key:
                        # 组合键（Ctrl+A 之类）走 press。
                        page.keyboard.press(key)
                    elif len(key) == 1 and key.isprintable():
                        # 单个可打印字符走 type：press 对个别字符
                        # （如大小写、符号）在无焦点/布局下可能没效果，
                        # type 是更可靠的打字路径。
                        page.keyboard.type(key)
                    else:
                        # Enter / Backspace / Tab / 方向键 / Space 等特殊键。
                        page.keyboard.press(key)
                elif t == "text":
                    text = str(cmd.get("text", ""))
                    if text:
                        page.keyboard.type(text)
                elif t == "wheel":
                    page.mouse.wheel(0, float(cmd.get("deltaY", 0)))
            except Exception as e:  # noqa: BLE001 - 单条指令失败不中断会话
                # 只记指令类型，不记键值 / 输入内容。
                log.warning("login input failed (%s): %s", cmd.get("type"), e)

    @staticmethod
    def _cleanup_profile(session):
        """删掉本次登录的临时 profile 目录（失败 / 取消 / 超时时）。
        存量重登（keep_profile）永不删：原 profile 是该成员的
        登录态与数据，失败也原样保留。"""
        if getattr(session, "keep_profile", False):
            return
        try:
            shutil.rmtree(session.profile_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _wipe_profile_contents(profile_dir):
        """清掉 profile 目录内容、保留目录本身（清缓存重登专用）。"""
        try:
            for name in os.listdir(profile_dir):
                path = os.path.join(profile_dir, name)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        except OSError:
            pass
