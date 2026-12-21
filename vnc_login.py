#!/usr/bin/env python3
"""musehub 五期工作流 K: noVNC 登录窗 + browse 模式基础。

只新增本模块, 不改现有文件。协调者整合时:

1. 容器装包 (Dockerfile + 服务器 现行容器 apt): xvfb 已有, 另装
   x11vnc / novnc / websockify (可选 xdotool, browse 中文注入用)。
   novnc 的静态文件在 /usr/share/novnc (core/rfb.js 等)。
2. login_session 接 headed: 登录会话开窗前先起 VncStack, 把
   headed_launch_kwargs(stack.display, LOGIN_VIEWPORT) 合并进
   pw_engine._launch 的 launch_persistent_context 参数
   (headless=False + env DISPLAY + args window-size/position,
   合并时去掉 _launch 原有的 --window-size 避免重复);
   cookie 检测 / on_logged_in / 超时 / 取消逻辑全不变, 会话结束
   (done/failed/cancelled/timeout) 时 stack.stop()。VncStack.start
   抛 VncUnavailable 时回退现行 headless + 截图轮询, 不要让登录
   整体失败 (owner 保守默认: 失败重试云端登录)。
3. admin.py register_admin 里与其它域模块并列挂载:

       from vnc_login import register_vnc_admin
       register_vnc_admin(app, {
           "check_session": _check_admin_session,  # 必填, 失败抛 401
           "render_shell": render_shell,           # admin_shell 的
           "get_vnc_stack": lambda: _login_manager.current_vnc_stack(),
               # 返回当前登录会话的 VncStack 或 None; stack.session_id
               # 应等于登录 session_id, 票据绑它
           "get_login_session_id": lambda: (
               _login_manager.current_full().session_id
               if _login_manager.current_full() else None),  # 可选
           "browse_manager": _browse_manager,      # 可选, 见下
       })

   browse_manager 契约 (协调者用登录会话同栈打开技师 profile 的
   官方页面): 对象或 dict, 含 start(worker_id)->dict /
   status()->dict / stop()->dict; status 至少给
   {running, worker_id, session_id}, 并能拿到它的 VncStack
   (get_stack() 方法或 .stack 属性, 或 status 里带
   websockify_port + session_id)。可选 input_text(text) /
   input_key(key) 供中文快捷输入条 (内部可用 stack.inject_text
   走 xdotool)。未注入时 browse 三个 API 返回 503 明示。

安全口径 (保守默认):
- x11vnc -localhost -nopw: 无 VNC 密码, 只绑 127.0.0.1; websockify
  同样只绑 127.0.0.1。外网唯一入口是后台 WS 路由, 先 check_session
  发短期 HMAC 票据 (绑 session + 过期, 默认 300 秒), WS 验票后才
  双向代理字节到 websockify; 票无效以 4403 关闭。
- 本模块全部路由都是后台路径, 不进公网白名单 (owner_send_service
  的白名单不要加这些路径, 外网仍须 404)。
- 票据密钥 env MUSEHUB_VNC_TOKEN_SECRET, 未设则随机生成存
  /svcdata/vnc-token-secret.txt (0600, 路径可由 env
  MUSEHUB_VNC_TOKEN_SECRET_FILE 改); /svcdata 不可写时退化为进程内
  随机密钥并告警 (重启后旧票失效, 不影响功能)。
- 发票响应同时种一个 HttpOnly + SameSite=Strict 的短期 cookie
  (Path=/admin): noVNC 的 rfb.js 会相对 import 一串模块, 那些
  请求带不了 Bearer 头也带不了 ?token=, 靠 cookie 里的票据过
  静态路由鉴权。cookie 与票据同寿命、同绑定。
- 日志只记 display / 端口 / 尺寸 / session_id / 文本长度, 不记
  票据、密码、输入内容 (x11vnc 本就无密码)。

新增路径清单 (供公网白名单对表; 全部不放行, 外网仍须 404):
  GET  /admin/login/vnc                  noVNC 登录窗页面 (壳无数据)
  GET  /admin/api/login/vnc/status       登录 VNC 栈状态/回退提示
  POST /admin/api/login/vnc/token        发短期票据 {scope: login|browse}
  WS   /admin/api/login/vnc/ws?token=    验票后代理到 websockify
  GET  /admin/novnc/{path}               noVNC 静态文件 (session 或票据)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import logging
import mimetypes
import os
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
from urllib.parse import unquote

from fastapi import Header, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.websockets import WebSocketDisconnect

log = logging.getLogger("musehub.vnc_login")

VNC_ROUTES = (
    "GET /admin/login/vnc",
    "GET /admin/api/login/vnc/status",
    "POST /admin/api/login/vnc/token",
    "WS /admin/api/login/vnc/ws",
    "GET /admin/novnc/{path}",
)

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 860
DEFAULT_TOKEN_TTL = 300          # 5 分钟
DEFAULT_NOVNC_DIR = "/usr/share/novnc"
DEFAULT_SECRET_FILE = "/svcdata/vnc-token-secret.txt"
TOKEN_COOKIE = "musehub-vnc-token"
# stack 没带 session_id 时的兜底绑定值 (协调者应传真 session_id;
# 兜底时 status 会标 session_bound=False 提醒)。
_FALLBACK_SESSION = "login-current"

_BIN_ENV = {
    "Xvfb": "MUSEHUB_VNC_XVFB_BIN",
    "x11vnc": "MUSEHUB_VNC_X11VNC_BIN",
    "websockify": "MUSEHUB_VNC_WEBSOCKIFY_BIN",
    "xdotool": "MUSEHUB_VNC_XDOTOOL_BIN",
}
_REQUIRED_BINS = ("Xvfb", "x11vnc", "websockify")


class VncUnavailable(RuntimeError):
    """VNC 栈不可用 (二进制缺失等): 调用方应报错重试。"""


class VncStartError(VncUnavailable):
    """VNC 栈进程起不来 / 就绪超时: 同样报错重试。"""


# ------------------------------------------------------------------
# 二进制探测
# ------------------------------------------------------------------
def _resolve_bin(name, overrides=None, which=None):
    """把二进制名解析成可执行路径; 找不到返回 None。

    overrides: {name: path} 优先; 其次 env MUSEHUB_VNC_*_BIN; 最后
    shutil.which。带 / 的值直接查可执行位。"""
    which = which or shutil.which
    candidate = None
    if overrides and overrides.get(name):
        candidate = str(overrides[name])
    elif os.environ.get(_BIN_ENV.get(name, "")):
        candidate = os.environ[_BIN_ENV[name]]
    if candidate:
        if "/" in candidate:
            return candidate if os.access(candidate, os.X_OK) else None
        return which(candidate)
    return which(name)


def binaries_available(overrides=None, which=None):
    """{二进制名: 路径或 None}, 含可选的 xdotool。"""
    return {name: _resolve_bin(name, overrides, which)
            for name in _REQUIRED_BINS + ("xdotool",)}


def missing_binaries(overrides=None, which=None):
    """缺失的必需二进制名列表 (Xvfb/x11vnc/websockify)。"""
    found = binaries_available(overrides, which)
    return [name for name in _REQUIRED_BINS if not found.get(name)]


def novnc_client_available(novnc_dir=None):
    """noVNC 前端模块 (core/rfb.js) 是否在。"""
    root = novnc_dir or os.environ.get("MUSEHUB_NOVNC_DIR") \
        or DEFAULT_NOVNC_DIR
    return os.path.isfile(os.path.join(root, "core", "rfb.js"))


# ------------------------------------------------------------------
# 短期票据: v1.<exp>.<b64url(session_id)>.<hmac-sha256 hex>
# HMAC 覆盖 "vnc.<session_id>.<exp>", 绑 session + 过期。
# ------------------------------------------------------------------
def _load_or_create_secret(path):
    """读已有密钥文件; 没有则随机生成并以 0600 落盘。
    落盘失败 (目录不可写等) 返回 None, 调用方退化进程内随机。"""
    try:
        with open(path, encoding="utf-8") as f:
            value = f.read().strip()
        if value:
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None
    except OSError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


class VncTokenIssuer:
    """短期票据签发/校验。secret 显式给 > env > 密钥文件 > 进程内随机。"""

    def __init__(self, secret=None, secret_file=None, ttl=DEFAULT_TOKEN_TTL):
        self.ttl = min(3600, max(10, int(ttl or DEFAULT_TOKEN_TTL)))
        self._secret = secret or os.environ.get("MUSEHUB_VNC_TOKEN_SECRET")
        if not self._secret:
            path = secret_file \
                or os.environ.get("MUSEHUB_VNC_TOKEN_SECRET_FILE") \
                or DEFAULT_SECRET_FILE
            self._secret = _load_or_create_secret(path)
            if not self._secret:
                log.warning("vnc token secret file %s unwritable; "
                            "using in-process random secret "
                            "(tokens die on restart)", path)
                self._secret = secrets.token_hex(32)

    def _sign(self, session_id, exp):
        return hmac.new(str(self._secret).encode("utf-8"),
                        f"vnc.{session_id}.{exp}".encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def issue_token(self, session_id, ttl=None, now=None):
        """发一张绑 session_id 的票, 返回 (token, expires_at)。"""
        session_id = str(session_id or "")
        if not session_id:
            raise ValueError("session_id required")
        exp = int((time.time() if now is None else now)
                  + (self.ttl if ttl is None else ttl))
        sid_b64 = base64.urlsafe_b64encode(
            session_id.encode("utf-8")).decode("ascii").rstrip("=")
        return f"v1.{exp}.{sid_b64}.{self._sign(session_id, exp)}", exp

    @staticmethod
    def parse_token(token):
        """只拆票不验签: 返回 (session_id, exp) 或 (None, None)。"""
        if not token:
            return None, None
        parts = str(token).split(".")
        if len(parts) != 4 or parts[0] != "v1":
            return None, None
        try:
            exp = int(parts[1])
            pad = "=" * (-len(parts[2]) % 4)
            session_id = base64.urlsafe_b64decode(
                parts[2] + pad).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None, None
        return session_id, exp

    def verify_token(self, token, session_id=None, now=None):
        """返回 (ok, reason); reason: ok/expired/invalid/missing/mismatch。
        session_id 给了就必须与票绑定的 session 一致。"""
        if not token:
            return False, "missing"
        bound, exp = self.parse_token(token)
        if bound is None:
            return False, "invalid"
        sig = str(token).rsplit(".", 1)[-1]
        if not hmac.compare_digest(self._sign(bound, exp), sig):
            return False, "invalid"
        if session_id is not None and bound != str(session_id):
            return False, "mismatch"
        if exp <= (time.time() if now is None else now):
            return False, "expired"
        return True, "ok"


_default_issuer = None
_default_issuer_lock = threading.Lock()


def _get_default_issuer():
    global _default_issuer
    with _default_issuer_lock:
        if _default_issuer is None:
            _default_issuer = VncTokenIssuer()
        return _default_issuer


def issue_token(session_id, ttl=DEFAULT_TOKEN_TTL, now=None):
    """模块级发票 (默认 issuer): 返回 (token, expires_at)。"""
    return _get_default_issuer().issue_token(session_id, ttl=ttl, now=now)


def verify_token(token, session_id=None, now=None):
    """模块级验票 (默认 issuer): 返回 (ok, reason)。"""
    return _get_default_issuer().verify_token(
        token, session_id=session_id, now=now)


# ------------------------------------------------------------------
# headed 启动参数 (供协调者改 pw_engine._launch / login_session)
# ------------------------------------------------------------------
def _normalize_display(display):
    """99 / ':99' / '99' -> ':99'; 非法抛 ValueError。"""
    if isinstance(display, int):
        num = display
    else:
        text = str(display or "").strip()
        if text.startswith(":"):
            text = text[1:]
        # 容忍 ':99.0' 形式, 只取 display 号。
        text = text.split(".", 1)[0]
        if not text.isdigit():
            raise ValueError(f"invalid display: {display!r}")
        num = int(text)
    if not 0 <= num <= 9999:
        raise ValueError(f"invalid display: {display!r}")
    return f":{num}"


def _normalize_viewport(viewport):
    if viewport is None:
        return {"width": DEFAULT_WIDTH, "height": DEFAULT_HEIGHT}
    if isinstance(viewport, dict):
        width, height = viewport.get("width"), viewport.get("height")
    elif isinstance(viewport, (tuple, list)) and len(viewport) == 2:
        width, height = viewport
    else:
        raise ValueError("viewport must be {width,height} or (width,height)")
    width, height = int(width), int(height)
    if not (200 <= width <= 7680 and 200 <= height <= 4320):
        raise ValueError("viewport out of range")
    return {"width": width, "height": height}


def headed_launch_kwargs(display, viewport=None, xauthority=None):
    """Playwright launch_persistent_context 的 headed 增量参数。

    协调者合并方式 (pw_engine._launch 现有参数之上):
        kw = headed_launch_kwargs(stack.display, viewport)
        args = [a for a in base_args
                if not a.startswith("--window-size")] + kw["args"]
        context = pw.chromium.launch_persistent_context(
            ..., headless=kw["headless"], env=kw["env"],
            viewport=kw["viewport"], args=args)
    env 只给 DISPLAY (Playwright 与进程 env 合并, 不用整份拷贝,
    免得把环境变量带进日志)。"""
    disp = _normalize_display(display)
    vp = _normalize_viewport(viewport)
    env = {"DISPLAY": disp}
    if xauthority:
        env["XAUTHORITY"] = str(xauthority)
    return {
        "headless": False,
        "env": env,
        "viewport": vp,
        "args": [
            f"--window-size={vp['width']},{vp['height']}",
            "--window-position=0,0",
        ],
    }


# ------------------------------------------------------------------
# VncStack: Xvfb + x11vnc + websockify, 全绑 127.0.0.1
# ------------------------------------------------------------------
def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _display_taken(num):
    return os.path.exists(f"/tmp/.X{num}-lock") or os.path.exists(
        f"/tmp/.X11-unix/X{num}")


class VncStack:
    """一个登录/browse 会话的 VNC 栈。

    start() 起 Xvfb (自动找空闲 display) + x11vnc (-localhost
    -nopw -forever -shared) + websockify (127.0.0.1 -> vnc 端口,
    novnc 目录在时带 --web); stop() 按进程组干净杀掉 (每个进程
    start_new_session 独立成组)。二进制缺失抛 VncUnavailable,
    进程起不来抛 VncStartError (子类), 调用方统一报错重试。

    Xvfb 带 -nolisten tcp (只走 unix socket) + -ac (关 X 访问
    控制): 容器内同用户进程 (Chromium/x11vnc/xdotool) 免 xauth
    直连; 对外暴露面只有经票据代理的 WS, VNC 本身只绑 localhost。
    """

    def __init__(self, session_id=None, width=DEFAULT_WIDTH,
                 height=DEFAULT_HEIGHT, display=None, vnc_port=None,
                 websockify_port=None, novnc_dir=None, binaries=None,
                 log_dir=None, startup_timeout=8.0,
                 popen_factory=None, which=None, ready_probe=None):
        self.session_id = str(session_id) if session_id else None
        self.width = int(width)
        self.height = int(height)
        self._display_num = None
        if display is not None:
            self._display_num = int(_normalize_display(display)[1:])
        self._fixed_vnc_port = int(vnc_port) if vnc_port else None
        self._fixed_ws_port = (int(websockify_port)
                               if websockify_port else None)
        self.novnc_dir = novnc_dir or os.environ.get("MUSEHUB_NOVNC_DIR") \
            or DEFAULT_NOVNC_DIR
        self._bin_overrides = binaries
        self._log_dir = log_dir or os.environ.get("MUSEHUB_VNC_LOG_DIR")
        self._startup_timeout = float(startup_timeout)
        self._popen = popen_factory or subprocess.Popen
        self._which = which
        # ready_probe(stack)->bool: 测试注入用, 替代真就绪探测。
        self._ready_probe = ready_probe
        self._lock = threading.Lock()
        self._procs = {}          # name -> Popen
        self._log_files = []
        self.display = None       # ':99'
        self.vnc_port = None
        self.websockify_port = None
        self.started_at = None
        self.last_error = ""

    # ---------- 状态 ----------
    @property
    def running(self):
        return bool(self._procs) and all(
            p.poll() is None for p in self._procs.values())

    def status(self):
        bins = binaries_available(self._bin_overrides, self._which)
        return {
            "running": self.running,
            "session_id": self.session_id,
            "session_bound": bool(self.session_id),
            "display": self.display,
            "width": self.width,
            "height": self.height,
            "vnc_port": self.vnc_port,
            "websockify_port": self.websockify_port,
            "pids": {name: getattr(p, "pid", None)
                     for name, p in self._procs.items()},
            "started_at": self.started_at,
            "binaries": {name: bool(path) for name, path in bins.items()},
            "missing_binaries": [n for n in _REQUIRED_BINS
                                 if not bins.get(n)],
            "novnc_dir": self.novnc_dir,
            "novnc_client": novnc_client_available(self.novnc_dir),
            "error": self.last_error,
        }

    # ---------- 起停 ----------
    def start(self, width=None, height=None):
        """起栈并等就绪; 返回 status()。已在跑则直接返回状态。
        width 可传 (w, h) 元组。失败抛 VncUnavailable 子类且
        不留半截进程。"""
        if isinstance(width, (tuple, list)):
            width, height = width
        with self._lock:
            if self.running:
                return self.status()
            if width:
                self.width = int(width)
            if height:
                self.height = int(height)
            bins = binaries_available(self._bin_overrides, self._which)
            missing = [n for n in _REQUIRED_BINS if not bins.get(n)]
            if missing:
                self.last_error = (
                    "VNC 组件未安装: " + ", ".join(missing)
                    + " (需 apt 装 x11vnc/novnc/websockify), "
                      "请重试云端登录")
                raise VncUnavailable(self.last_error)
            try:
                self._start_locked(bins)
            except Exception as e:  # noqa: BLE001 - 清理后统一抛
                self._stop_locked()
                if isinstance(e, VncUnavailable):
                    self.last_error = str(e)
                    raise
                self.last_error = f"VNC 栈启动失败: {type(e).__name__}"
                raise VncStartError(self.last_error) from None
            self.last_error = ""
            self.started_at = time.time()
            log.info("vnc stack up display=%s size=%sx%s vnc=127.0.0.1:%s "
                     "ws=127.0.0.1:%s session=%s",
                     self.display, self.width, self.height,
                     self.vnc_port, self.websockify_port,
                     self.session_id or "-")
            return self.status()

    def _spawn(self, name, argv, env_extra=None):
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        stdout = subprocess.DEVNULL
        if self._log_dir:
            # 进程日志落文件 (0600) 便于 服务器 上排查; 命令行不含
            # 密码/票据, x11vnc 本就 -nopw。默认不落盘。
            os.makedirs(self._log_dir, exist_ok=True)
            path = os.path.join(
                self._log_dir,
                f"vnc-{self.session_id or 'stack'}-{name}.log")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                         0o600)
            stdout = os.fdopen(fd, "ab")
            self._log_files.append(stdout)
        proc = self._popen(argv, env=env, stdin=subprocess.DEVNULL,
                           stdout=stdout, stderr=subprocess.STDOUT,
                           start_new_session=True)
        self._procs[name] = proc
        return proc

    def _start_locked(self, bins):
        # Xvfb: 指定 display 或从 99 起找空闲号; 撞号 (进程秒退)
        # 时换下一个号重试, 最多 10 个。
        candidates = []
        if self._display_num is not None:
            candidates = [self._display_num]
        else:
            candidates = [n for n in range(99, 199)
                          if not _display_taken(n)][:10]
            if not candidates:
                raise VncStartError("没有空闲的 X display 号, 请报错重试")
        last_exc = None
        for num in candidates:
            self.display = f":{num}"
            try:
                self._spawn("Xvfb", [
                    bins["Xvfb"], self.display,
                    "-screen", "0", f"{self.width}x{self.height}x24",
                    "-nolisten", "tcp", "-ac",
                ])
                self._wait_xvfb(num)
                break
            except VncStartError as e:
                last_exc = e
                proc = self._procs.pop("Xvfb", None)
                if proc is not None:
                    self._kill_proc(proc)
                self.display = None
                if self._display_num is not None:
                    raise
        else:
            raise last_exc or VncStartError("Xvfb 启动失败, 请报错重试")

        self.vnc_port = self._fixed_vnc_port or _free_port()
        self.websockify_port = self._fixed_ws_port or _free_port()
        self._spawn("x11vnc", [
            bins["x11vnc"],
            "-display", self.display,
            "-localhost", "-nopw", "-forever", "-shared",
            "-rfbport", str(self.vnc_port),
            "-quiet",
        ], env_extra={"DISPLAY": self.display})
        self._wait_tcp(self.vnc_port, "x11vnc")

        ws_argv = [bins["websockify"]]
        if os.path.isdir(self.novnc_dir):
            ws_argv.append(f"--web={self.novnc_dir}")
        ws_argv += [f"127.0.0.1:{self.websockify_port}",
                    f"127.0.0.1:{self.vnc_port}"]
        self._spawn("websockify", ws_argv)
        self._wait_tcp(self.websockify_port, "websockify")
        if self._ready_probe is not None and not self._ready_probe(self):
            raise VncStartError("VNC 栈就绪探测未通过, 请报错重试")

    def _wait_xvfb(self, num):
        if self._ready_probe is not None:
            proc = self._procs.get("Xvfb")
            if proc is not None and proc.poll() is not None:
                raise VncStartError(
                    f"Xvfb :{num} 启动后退出 (rc={proc.poll()})")
            return
        deadline = time.monotonic() + self._startup_timeout
        sock_path = f"/tmp/.X11-unix/X{num}"
        while time.monotonic() < deadline:
            proc = self._procs.get("Xvfb")
            if proc is not None and proc.poll() is not None:
                raise VncStartError(
                    f"Xvfb :{num} 启动后退出 (rc={proc.poll()})")
            if os.path.exists(sock_path):
                return
            time.sleep(0.05)
        raise VncStartError(f"Xvfb :{num} 就绪超时, 请报错重试")

    def _wait_tcp(self, port, name):
        if self._ready_probe is not None:
            proc = self._procs.get(name)
            if proc is not None and proc.poll() is not None:
                raise VncStartError(
                    f"{name} 启动后退出 (rc={proc.poll()}), 请报错重试")
            return
        deadline = time.monotonic() + self._startup_timeout
        while time.monotonic() < deadline:
            proc = self._procs.get(name)
            if proc is not None and proc.poll() is not None:
                raise VncStartError(
                    f"{name} 启动后退出 (rc={proc.poll()}), 请报错重试")
            try:
                with socket.create_connection(("127.0.0.1", port),
                                              timeout=0.5):
                    return
            except OSError:
                time.sleep(0.05)
        raise VncStartError(f"{name} 就绪超时, 请报错重试")

    @staticmethod
    def _kill_proc(proc, grace=3.0):
        """按进程组 SIGTERM, 超时 SIGKILL; 已退出的直接收尸。"""
        if proc is None or proc.poll() is not None:
            return
        pid = getattr(proc, "pid", None)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                if pid:
                    os.killpg(pid, sig)
                else:
                    proc.terminate()
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate() if sig == signal.SIGTERM \
                        else proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            try:
                proc.wait(timeout=grace)
                return
            except Exception:  # noqa: BLE001 - 超时/假 proc 都继续
                if proc.poll() is not None:
                    return
                continue

    def _stop_locked(self):
        for name in ("websockify", "x11vnc", "Xvfb"):
            self._kill_proc(self._procs.pop(name, None))
        for name in list(self._procs):
            self._kill_proc(self._procs.pop(name, None))
        for f in self._log_files:
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass
        self._log_files = []
        self.display = None
        self.vnc_port = None
        self.websockify_port = None
        self.started_at = None

    def stop(self):
        """干净停栈 (幂等): 逆序杀 websockify/x11vnc/Xvfb 进程组。"""
        with self._lock:
            was = bool(self._procs)
            self._stop_locked()
            if was:
                log.info("vnc stack stopped session=%s",
                         self.session_id or "-")
            return self.status()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # ---------- 中文注入 (browse 快捷输入条的 xdotool 路径) ----------
    def inject_text(self, text):
        """用 xdotool 把文本打进当前 X 焦点 (中文走 --file - 从
        stdin 读, 不进 argv/ps)。xdotool 缺失抛 VncUnavailable。
        登录窗优先走现有 login-session/input 通道, 本方法主要给
        browse 模式 (没有 Playwright 键盘通道时) 用。"""
        text = str(text or "")
        if not text:
            return False
        if len(text) > 2000:
            raise ValueError("text too long")
        if not self.running or not self.display:
            raise VncUnavailable("VNC 栈未运行, 无法注入文本")
        xdotool = _resolve_bin("xdotool", self._bin_overrides,
                               self._which)
        if not xdotool:
            raise VncUnavailable(
                "xdotool 未安装, 中文快捷输入暂不可用 "
                "(apt 装 xdotool 后生效)")
        env = dict(os.environ, DISPLAY=self.display)
        subprocess.run([xdotool, "type", "--clearmodifiers",
                        "--delay", "10", "--file", "-"],
                       input=text.encode("utf-8"), env=env,
                       stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=15,
                       check=True)
        log.info("vnc inject_text len=%s session=%s",
                 len(text), self.session_id or "-")
        return True


# ------------------------------------------------------------------
# 到 websockify 的 WS 客户端 (手写最小帧协议, 不依赖 websockets 包)
# 浏览器 -> FastAPI (终止 WS) -> 本客户端 -> websockify -> x11vnc。
# RFB 是字节流: 帧边界不重要, 分片/合并都按 payload 透传。
# ------------------------------------------------------------------
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME = 16 * 1024 * 1024


class _UpstreamWS:
    def __init__(self, reader, writer):
        self._reader = reader
        self._writer = writer
        self._send_lock = asyncio.Lock()

    @classmethod
    async def connect(cls, port, host="127.0.0.1", timeout=5.0):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout)
        try:
            key = base64.b64encode(secrets.token_bytes(16)).decode()
            req = (
                "GET / HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Protocol: binary\r\n"
                "\r\n")
            writer.write(req.encode("ascii"))
            await writer.drain()
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=timeout)
            lines = head.decode("latin-1", "replace").split("\r\n")
            if " 101" not in (lines[0] if lines else ""):
                raise ConnectionError(
                    f"websockify handshake rejected: {lines[0][:80]}")
            expected = base64.b64encode(hashlib.sha1(
                (key + _WS_GUID).encode()).digest()).decode()
            accept = ""
            for line in lines[1:]:
                if line.lower().startswith("sec-websocket-accept:"):
                    accept = line.split(":", 1)[1].strip()
            if accept and not hmac.compare_digest(accept, expected):
                raise ConnectionError("websockify handshake accept mismatch")
        except Exception:
            writer.close()
            raise
        return cls(reader, writer)

    async def send_frame(self, opcode, payload):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        mask = secrets.token_bytes(4)
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n <= 0xFFFF:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        async with self._send_lock:
            self._writer.write(bytes(header) + mask + masked)
            await self._writer.drain()

    async def recv_frame(self):
        """返回 (opcode, payload bytes); 连接关闭抛 ConnectionError。"""
        head = await self._reader.readexactly(2)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(
                "!H", await self._reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack(
                "!Q", await self._reader.readexactly(8))[0]
        if length > _MAX_FRAME:
            raise ConnectionError("websockify frame too large")
        mask = await self._reader.readexactly(4) if masked else None
        payload = await self._reader.readexactly(length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4]
                            for i, b in enumerate(payload))
        return opcode, payload

    async def close(self):
        try:
            await self.send_frame(0x8, b"")
        except Exception:  # noqa: BLE001
            pass
        try:
            self._writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _proxy_ws(websocket, upstream):
    """浏览器 WS <-> websockify 双向透传, 任一侧断开即收尾。"""
    async def client_to_upstream():
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            data = msg.get("bytes")
            if data is not None:
                await upstream.send_frame(0x2, data)
            elif msg.get("text") is not None:
                await upstream.send_frame(0x1, msg["text"])

    async def upstream_to_client():
        while True:
            opcode, payload = await upstream.recv_frame()
            if opcode == 0x8:            # close
                return
            if opcode == 0x9:            # ping -> pong
                await upstream.send_frame(0xA, payload)
            elif opcode == 0xA:          # pong, 忽略
                continue
            elif opcode == 0x1:          # text
                await websocket.send_text(
                    payload.decode("utf-8", "replace"))
            else:                        # binary / continuation
                if payload:
                    await websocket.send_bytes(payload)

    tasks = [asyncio.ensure_future(client_to_upstream()),
             asyncio.ensure_future(upstream_to_client())]
    try:
        done, pending = await asyncio.wait(
            tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc is not None and not isinstance(
                    exc, (WebSocketDisconnect, ConnectionError,
                          asyncio.IncompleteReadError)):
                log.warning("vnc ws proxy ended: %s", type(exc).__name__)
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await upstream.close()


# ------------------------------------------------------------------
# 页面 (壳无数据; 鉴权在前端 session + 带 Bearer 的 API, 与
# admin_shell 同模式)。noVNC 客户端经 /admin/novnc/core/rfb.js
# 动态 import, 加载失败/栈未起时明示报错重试。
# ------------------------------------------------------------------
def _vnc_body(mode):
    browse_controls = """
<div class="card"><h2>Browse 技师页面</h2>
<p class="sub">用该技师已保存的 profile 在 服务器 浏览器里打开官方页面,
画面经 noVNC 直播到这里。一次只开一个 browse 会话。</p>
<label>技师 ID<input id="workerId" placeholder="如 worker-1"
autocomplete="off"></label>
<button class="primary" id="browseStartBtn" type="button">打开</button>
<button id="browseStopBtn" type="button">关闭</button>
<div class="result hidden" id="browseResult"></div></div>
""" if mode == "browse" else ""
    title = "Browse 技师页面" if mode == "browse" else "云端浏览器登录"
    toolbar = "" if mode == "browse" else """
<div style="display:flex;gap:7px;flex-wrap:wrap;margin:10px 0">
<button type="button" data-login-ctl="restart">重开浏览器</button>
<button type="button" data-login-ctl="clear">清缓存重登</button>
<button type="button" data-login-ctl="renew">静默续期</button>
<button type="button" id="vncFullscreenBtn">新标签全屏</button>
<button type="button" data-login-ctl="close">关闭</button>
</div>"""
    return browse_controls + f"""
<div class="card"><h2>{title}</h2>
<p class="sub" id="vncStatus">正在检查云端浏览器状态…</p>
{toolbar}
<div id="vncScreen" style="background:#111;border-radius:12px;
width:100%;aspect-ratio:1280/860;max-height:72vh;overflow:hidden;
touch-action:none"></div>
<p style="margin-top:10px">
<button class="primary" id="vncConnectBtn" type="button">连接 / 重连画面</button>
<a href="/admin/members" style="margin-left:10px">回技师页</a></p>
<p class="sub">画面自适应缩放；手机点画面操作，粘贴内容用下方填入框
（本地键盘打好整段转发，密码不保留）。</p></div>
<div class="card"><h2>粘贴填入</h2>
<p class="sub">先在画面里点中输入框，再在这里粘贴或打字填入。</p>
<label>要填入的文字<input id="quickText" autocomplete="off"
autocapitalize="off" autocorrect="off" spellcheck="false"
style="font-size:16px;min-height:48px"
placeholder="粘贴邮箱 / 密码 / 验证码"></label>
<div style="display:flex;gap:7px;flex-wrap:wrap;margin-top:8px">
<button class="primary" id="quickSendBtn" type="button">填入</button>
<button type="button" id="quickSendEnterBtn">填入并回车</button>
<button type="button" data-quick-key="Enter">回车</button>
<button type="button" data-quick-key="Backspace">退格</button>
<button type="button" data-quick-key="Tab">Tab</button>
</div>
<div class="result hidden" id="quickResult"></div></div>
"""


_VNC_JS = r"""
const MODE = __MODE__;
let rfb = null, rfbCtor = null;
/* 登录状态由 pollLogin 轮询说了算: 画面断开多半是已登上在验证
   保存 (浏览器先关), 不能拿「画面已断开」盖掉验证/成功/失败。 */
let LOGIN_STATE = '', SCREEN_DOWN = false;
let LOGIN_REDIRECTING = false, LOGIN_CTL_BUSY = false;
let pollLogin = null;
const statusEl = () => $('#vncStatus');
function setStatus(text, bad){
  const el = statusEl(); el.textContent = text;
  el.className = bad ? 'result bad' : 'sub';
}
function showQuick(ok, text){
  const el = $('#quickResult'); el.textContent = text;
  el.className = 'result ' + (ok ? 'ok' : 'bad');
}
async function loadRfb(){
  if(rfbCtor) return rfbCtor;
  const mod = await import('/admin/novnc/core/rfb.js');
  rfbCtor = mod.default;
  return rfbCtor;
}
function disconnect(){
  if(rfb){ try{ rfb.disconnect(); }catch(e){} rfb = null; }
}
async function connect(){
  disconnect();
  setStatus('正在检查 VNC 状态…');
  try{
    if(MODE === 'browse'){
      const b = st.browse || {};
      if(!b.running){
        setStatus('browse 会话未打开: 先填技师 ID 点「打开」。', true);
        return;
      }
    }else{
      const st = await api('/admin/api/login/vnc/status');
      if(!st.running){
        /* 画面栈停了多半是已登上在验证/已结束: 先确认登录
           状态, 验证/终态的提示归 pollLogin, 别用「未就绪」盖。 */
        if(!LOGIN_STATE && pollLogin) await pollLogin();
        if(['verifying','done','failed','timeout','cancelled']
            .includes(LOGIN_STATE))
          return;
        setStatus(st.detail || '云端浏览器未就绪：先在技师页点「+ 添加成员」开始登录。', true);
        return;
      }
    }
    setStatus('正在取票并连接画面…');
    const t = await api('/admin/api/login/vnc/token',
      {method:'POST', body: JSON.stringify({scope: MODE})});
    let RFB;
    try{ RFB = await loadRfb(); }
    catch(e){
      setStatus('noVNC 客户端加载失败 (容器可能未装 novnc)。', true);
      return;
    }
    const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    const url = proto + location.host + t.ws_url;
    rfb = new RFB($('#vncScreen'), url);
    rfb.scaleViewport = true;
    rfb.resizeSession = false;
    rfb.addEventListener('connect', () => {
      SCREEN_DOWN = false;
      if(!['verifying','done','failed','timeout','cancelled']
          .includes(LOGIN_STATE))
        setStatus('已连接, 直接在画面里操作。');
    });
    rfb.addEventListener('disconnect', ev => {
      SCREEN_DOWN = true;
      /* 验证中/已终态: 状态文字归 pollLogin, 断开是正常收尾。 */
      if(MODE !== 'browse' &&
         ['verifying','done','failed','timeout','cancelled']
           .includes(LOGIN_STATE)){
        if(pollLogin) pollLogin();
        return;
      }
      if(MODE !== 'browse'){
        /* 还没确认状态就断开: 先问后端真实状态再下结论,
           别直接报「会话可能已结束」吓人。 */
        setStatus('画面已断开, 正在确认登录状态…');
        if(pollLogin) pollLogin();
        return;
      }
      setStatus(ev.detail && ev.detail.clean
        ? '画面已断开 (会话可能已结束)。'
        : '画面连接中断, 点「连接 / 重连画面」重试。', true);
    });
    rfb.addEventListener('credentialsrequired', () => {
      setStatus('画面要求 VNC 密码 (不应出现, 本栈无密码)，请报障。', true);
      disconnect();
    });
    rfb.addEventListener('securityfailure', () => {
      setStatus('画面安全协商失败，请点重开浏览器。', true);
    });
  }catch(e){ setStatus(e.message, true); }
}
$('#vncConnectBtn').addEventListener('click', connect);
window.addEventListener('beforeunload', disconnect);
async function quickSend(payload){
  try{
    await api('/admin/api/login-session/input',
      {method:'POST', body: JSON.stringify(payload)});
    showQuick(true, '已发送。');
    return true;
  }catch(e){ showQuick(false, e.message); return false; }
}
async function pasteFill(withEnter){
  const input = $('#quickText');
  const text = input.value;
  if(!text){ showQuick(false, '先粘贴或打字再填入。'); return; }
  if(await quickSend({type:'text', text:text})){
    input.value = '';
    if(withEnter) await quickSend({type:'key', key:'Enter'});
  }
}
$('#quickSendBtn').addEventListener('click', () => pasteFill(false));
const enterBtn = $('#quickSendEnterBtn');
if(enterBtn) enterBtn.addEventListener('click', () => pasteFill(true));
const fsBtn = $('#vncFullscreenBtn');
if(fsBtn) fsBtn.addEventListener('click', () => {
  const el = $('#vncScreen');
  if(el.requestFullscreen) el.requestFullscreen().catch(() => {
    window.open(location.href, '_blank');
  });
  else window.open(location.href, '_blank');
});
let LOGIN_MODE = 'new', LOGIN_LABEL = '';
document.querySelectorAll('[data-login-ctl]').forEach(btn => {
  btn.addEventListener('click', async () => {
    const action = btn.dataset.loginCtl;
    const names = {restart:'重开浏览器', clear:'清缓存重登',
      renew:'静默续期', close:'关闭'};
    if(action === 'clear' && LOGIN_MODE === 'relogin' &&
       !confirm('清缓存会清掉 ' + (LOGIN_LABEL || '该成员') +
         ' 原 profile 的全部数据（登录态/缓存），确定继续？' +
         '一般重新登录不用清。'))
      return;
    btn.disabled = true;
    LOGIN_CTL_BUSY = true;
    setStatus('正在' + names[action] + '…');
    try{
      const d = await api('/admin/api/login-session/control',
        {method:'POST', body: JSON.stringify({action: action})});
      if(action === 'close'){
        disconnect();
        setStatus('登录窗已关闭, 正在返回技师页…');
        location.href = '/admin/members';
        return;
      }else if(action === 'renew'){
        setStatus(d.detail || '已静默续期。');
      }else{
        setStatus(names[action] + '完成，正在连接画面…');
        setTimeout(connect, 2500);
      }
    }catch(e){ setStatus(e.message, true); }
    LOGIN_CTL_BUSY = false;
    btn.disabled = false;
  });
});
if(MODE !== 'browse'){
  pollLogin = async () => {
    if(LOGIN_REDIRECTING) return;
    try{
      const d = await api('/admin/api/login-session');
      const s = d.session;
      if(!s) return;
      LOGIN_MODE = s.mode || 'new';
      LOGIN_LABEL = s.label || '';
      LOGIN_STATE = s.status || '';
      if(LOGIN_CTL_BUSY) return;
      if(s.status === 'done'){
        /* 成功自动回技师页 (带提示), 不用老板自己点。 */
        LOGIN_REDIRECTING = true;
        disconnect();
        setStatus('✓ ' + (s.detail || '登录成功') +
          '，正在返回技师页…');
        const q = '?login=done&label=' +
          encodeURIComponent(s.label || '');
        setTimeout(() => { location.href = '/admin/members' + q; },
          1500);
      }else if(['failed','cancelled','timeout'].includes(s.status)){
        /* 失败明示原因, 留在本页可重开/清缓存重登。 */
        setStatus('✗ ' + (s.detail || s.status), true);
      }else if(s.status === 'verifying'){
        setStatus('✓ 已登录，正在验证并保存账号…' +
          '画面断开是正常的，请稍等。');
      }else if(s.status === 'waiting'){
        setStatus(s.detail || '正在打开登录窗口…');
      }else if(SCREEN_DOWN){
        setStatus('画面已断开，但登录会话还在进行；' +
          '点「连接 / 重连画面」继续。', true);
      }else if(s.mode === 'relogin' && s.detail){
        setStatus('重新登录 · ' + (s.label || '') + '：' + s.detail);
      }
    }catch(e){}
  };
  pollLogin();
  setInterval(pollLogin, 2000);
}
$('#quickText').addEventListener('keydown', ev => {
  if(ev.key === 'Enter'){ ev.preventDefault(); $('#quickSendBtn').click(); }
});
document.querySelectorAll('[data-quick-key]').forEach(btn => {
  btn.addEventListener('click',
    () => quickSend({type:'key', key: btn.dataset.quickKey}));
});
connect();
"""


def _fallback_shell(active, title, body_html, script_js=""):
    """ctx 没给 render_shell 时的最小壳 (与 admin_shell 同名 JS 工具)。"""
    common = r"""
const $ = s => document.querySelector(s);
let SESSION = localStorage.getItem('musehub-admin-session') || '';
if(!SESSION){ location.replace('/'); }
function esc(s){ return String(s ?? '').replace(/[&<>"']/g,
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
  if(!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
  return data;
}
"""
    from favicon_data import FAVICON_LINK as _fav
    from pwa import DESKTOP_VIEWPORT as _vp
    return ("<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            + _vp
            + f"<title>musehub · {html.escape(title)}</title>{_fav}</head><body>"
            + body_html
            + f"<script>{common}\n{script_js}</script></body></html>")


def _ctx_get(ctx, key, default=None):
    if isinstance(ctx, dict):
        return ctx.get(key, default)
    return getattr(ctx, key, default)


# ------------------------------------------------------------------
# 路由注册
# ------------------------------------------------------------------
def _stack_status(stack):
    if stack is None:
        return None
    status = getattr(stack, "status", None)
    if callable(status):
        try:
            return status()
        except Exception:  # noqa: BLE001
            return {"running": False, "error": "stack status failed"}
    if isinstance(stack, dict):
        return dict(stack)
    return {"running": bool(getattr(stack, "running", False))}


def _stack_session_id(stack, status=None):
    sid = getattr(stack, "session_id", None)
    if sid:
        return str(sid)
    if isinstance(stack, dict) and stack.get("session_id"):
        return str(stack["session_id"])
    if status and status.get("session_id"):
        return str(status["session_id"])
    return None


def _stack_ws_port(stack, status=None):
    for attr in ("websockify_port", "ws_port"):
        value = getattr(stack, attr, None)
        if value:
            return int(value)
    if isinstance(stack, dict):
        for key in ("websockify_port", "ws_port"):
            if stack.get(key):
                return int(stack[key])
    if status:
        for key in ("websockify_port", "ws_port"):
            if status.get(key):
                return int(status[key])
    return None


def _stack_running(stack, status=None):
    if stack is None:
        return False
    running = getattr(stack, "running", None)
    if running is not None:
        return bool(running() if callable(running) else running)
    if status is not None:
        return bool(status.get("running"))
    return False


def register_vnc_admin(app, ctx):
    """把 noVNC 登录窗 + browse 路由挂到 sender 的 FastAPI app 上。

    ctx (dict): check_session 必填 (失败抛 401 或返回 False);
    render_shell/get_vnc_stack/get_login_session_id/browse_manager
    可选; 测试/整合可另传 novnc_dir/token_secret/token_secret_file/
    token_ttl 覆盖 env 与默认。返回 issuer (供协调者/测试对表)。"""
    check_session = _ctx_get(ctx, "check_session")
    if not callable(check_session):
        raise ValueError("vnc_login ctx requires check_session")
    render_shell = _ctx_get(ctx, "render_shell")
    if render_shell is None:
        try:
            from admin_shell import render_shell as _rs
            render_shell = _rs
        except Exception:  # noqa: BLE001
            render_shell = _fallback_shell
    get_vnc_stack = _ctx_get(ctx, "get_vnc_stack")
    get_login_session_id = _ctx_get(ctx, "get_login_session_id")
    novnc_dir = _ctx_get(ctx, "novnc_dir") \
        or os.environ.get("MUSEHUB_NOVNC_DIR") or DEFAULT_NOVNC_DIR
    issuer = VncTokenIssuer(
        secret=_ctx_get(ctx, "token_secret"),
        secret_file=_ctx_get(ctx, "token_secret_file"),
        ttl=_ctx_get(ctx, "token_ttl") or DEFAULT_TOKEN_TTL)

    def require_session(authorization):
        if check_session(authorization) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    def session_ok(authorization):
        try:
            return check_session(authorization) is not False
        except Exception:  # noqa: BLE001 - 静态路由还要试票据
            return False

    # ---------- 栈解析: 登录栈 / browse 栈 ----------
    def login_stack():
        if not callable(get_vnc_stack):
            return None
        return get_vnc_stack()

    def resolve_scope(scope):
        """scope=login|browse -> (stack, session_id, status_dict)。
        session_id 拿不到真值时用兜底绑定值 (status 标明)。"""
        stack = login_stack()
        status = _stack_status(stack) or {}
        sid = _stack_session_id(stack, status)
        if not sid and callable(get_login_session_id):
            sid = get_login_session_id()
        return stack, (str(sid) if sid else None), status

    def find_stack_for_session(session_id):
        """WS 验票后按绑定的 session 找目标栈 (登录优先, 再 browse)。"""
        for scope in ("login",):
            try:
                stack, sid, status = resolve_scope(scope)
            except Exception:  # noqa: BLE001
                continue
            effective = sid or _FALLBACK_SESSION
            if effective == session_id and stack is not None:
                return stack, status
        return None, {}

    # ---------- 页面 (壳无数据, 鉴权在前端 session + API) ----------
    @app.get("/admin/login/vnc", include_in_schema=False)
    def vnc_login_page():
        return HTMLResponse(render_shell(
            "login-vnc", "noVNC 登录窗", _vnc_body("login"),
            _VNC_JS.replace("__MODE__", "'login'")))

    # ---------- 登录 VNC 状态 / 发票 ----------
    @app.get("/admin/api/login/vnc/status")
    def vnc_status(authorization: str | None = Header(default=None)):
        require_session(authorization)
        bins = binaries_available()
        missing = [n for n in _REQUIRED_BINS if not bins.get(n)]
        base = {
            "ok": True,
            "available": not missing and novnc_client_available(novnc_dir),
            "binaries": {n: bool(p) for n, p in bins.items()},
            "missing_binaries": missing,
            "novnc_client": novnc_client_available(novnc_dir),
            "fallback": None,
            "fallback_url": "/admin/members",
        }
        try:
            stack, sid, status = resolve_scope("login")
        except VncUnavailable as e:
            return {**base, "running": False, "session_id": None,
                    "detail": str(e)}
        except Exception:  # noqa: BLE001
            log.warning("get_vnc_stack failed", exc_info=True)
            return {**base, "running": False, "session_id": None,
                    "detail": "VNC 状态读取失败, 请重试云端登录。"}
        running = _stack_running(stack, status)
        if stack is None or not running:
            if missing:
                detail = ("VNC 组件未安装: " + ", ".join(missing)
                          + ", 请重试云端登录。")
            elif not base["novnc_client"]:
                detail = "noVNC 客户端未安装, 请重试云端登录。"
            else:
                detail = ("当前没有进行中的 noVNC 登录会话 "
                          "(先在技师页点「+ 添加技师」开始登录)。")
            return {**base, "running": False,
                    "session_id": sid, "stack": status or None,
                    "detail": detail}
        return {**base, "running": True, "session_id": sid,
                "session_bound": bool(sid), "stack": status,
                "detail": "noVNC 登录窗已就绪。"}

    @app.post("/admin/api/login/vnc/token")
    def vnc_token(body: dict | None = None,
                  authorization: str | None = Header(default=None)):
        """check_session 后发短期票据。scope=browse 发 browse 会话的
        票 (同一 WS 路由按 session 分流)。栈未运行报 409 并明示
        回退截图, 不发无用票。"""
        require_session(authorization)
        scope = str((body or {}).get("scope") or "login")
        if scope != "login":
            raise HTTPException(status_code=400, detail="invalid scope")
        try:
            stack, sid, status = resolve_scope(scope)
        except VncUnavailable as e:
            raise HTTPException(status_code=503, detail=str(e))
        if stack is None or not _stack_running(stack, status) \
                or not _stack_ws_port(stack, status):
            raise HTTPException(
                status_code=409,
                detail="VNC 会话未运行, 请先开始登录或在技师页重新添加。")
        bound = sid or _FALLBACK_SESSION
        token, exp = issuer.issue_token(bound)
        resp = JSONResponse({
            "ok": True, "scope": scope, "session_id": sid,
            "session_bound": bool(sid),
            "token": token, "expires_at": exp, "ttl": issuer.ttl,
            "ws_url": f"/admin/api/login/vnc/ws?token={token}",
        })
        # rfb.js 的相对 import 带不了 Bearer/?token=, 靠这个短期
        # HttpOnly cookie 过静态路由 (与票同寿命同绑定)。
        resp.set_cookie(TOKEN_COOKIE, token, max_age=issuer.ttl,
                        path="/admin", httponly=True,
                        samesite="strict")
        return resp

    # ---------- WS 代理 (验票后到 websockify; 不进公网白名单) ----------
    @app.websocket("/admin/api/login/vnc/ws")
    async def vnc_ws(websocket: WebSocket):
        token = websocket.query_params.get("token") \
            or websocket.cookies.get(TOKEN_COOKIE)
        bound, _exp = VncTokenIssuer.parse_token(token)
        ok, reason = issuer.verify_token(token)
        subprotocols = websocket.scope.get("subprotocols") or []
        accept_kw = {}
        if "binary" in subprotocols:
            accept_kw["subprotocol"] = "binary"

        async def reject(code):
            # 先 accept 再 close, 浏览器/测试才能拿到自定义关闭码
            # (未 accept 直接 close 在 uvicorn 下变 HTTP 403)。
            try:
                await websocket.accept(**accept_kw)
            except Exception:  # noqa: BLE001
                return
            try:
                await websocket.close(code=code)
            except Exception:  # noqa: BLE001
                pass

        if not ok or not bound:
            log.info("vnc ws rejected reason=%s", reason)
            await reject(4403)
            return
        stack, status = find_stack_for_session(bound)
        port = _stack_ws_port(stack, status) if stack is not None else None
        if stack is None or not _stack_running(stack, status) or not port:
            log.info("vnc ws no running stack for session")
            await reject(4404)
            return
        try:
            upstream = await _UpstreamWS.connect(port)
        except Exception as e:  # noqa: BLE001
            log.warning("vnc ws upstream connect failed: %s",
                        type(e).__name__)
            await reject(4503)
            return
        await websocket.accept(**accept_kw)
        log.info("vnc ws connected session=%s", bound)
        try:
            await _proxy_ws(websocket, upstream)
        finally:
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------- noVNC 静态文件 (check_session 或票据) ----------
    @app.get("/admin/novnc/{path:path}", include_in_schema=False)
    def novnc_static(path: str, request: Request,
                     token: str | None = None,
                     authorization: str | None = Header(default=None)):
        ticket = token or request.cookies.get(TOKEN_COOKIE)
        if not session_ok(authorization):
            ok, _reason = issuer.verify_token(ticket)
            if not ok:
                raise HTTPException(
                    status_code=401,
                    detail="需要后台登录或有效 VNC 票据")
        root = os.path.realpath(novnc_dir)
        rel = unquote(path or "").replace("\\", "/").lstrip("/")
        if not rel or "\x00" in rel:
            raise HTTPException(status_code=404, detail="not found")
        target = os.path.realpath(os.path.join(root, rel))
        if target != root and not target.startswith(root + os.sep):
            # 路径穿越 / 符号链接逃逸: 只 serve novnc 目录内文件。
            raise HTTPException(status_code=403,
                                detail="path escapes novnc dir")
        if not os.path.isfile(target):
            raise HTTPException(status_code=404, detail="not found")
        media = mimetypes.guess_type(target)[0] \
            or "application/octet-stream"
        if target.endswith((".js", ".mjs")):
            media = "text/javascript"
        return FileResponse(
            target, media_type=media,
            headers={"Cache-Control": "private, max-age=300",
                     "X-Content-Type-Options": "nosniff"})

    return issuer


__all__ = [
    "VNC_ROUTES", "VncStack", "VncUnavailable", "VncStartError",
    "VncTokenIssuer", "issue_token", "verify_token",
    "headed_launch_kwargs", "binaries_available", "missing_binaries",
    "novnc_client_available", "register_vnc_admin",
    "DEFAULT_TOKEN_TTL", "DEFAULT_NOVNC_DIR",
]
