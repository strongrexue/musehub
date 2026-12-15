#!/usr/bin/env python3
"""内嵌网页登录：一次一个登录会话（领队后台 / 朋友一次性链接共用名额）。

替代原来“粘贴 cookie 导入”的入口。流程：
- 后台（或朋友链接）点开始 -> 在 NAS 上临时起一个 Chromium
  （复用 pw_engine.PlaywrightSender._launch，和派单同一个启动参数），
  打开 https://muse.ai/ 登录页；
- 直播画面以约 1fps 的 JPEG 推给前端，鼠标点击 / 键盘 / 滚轮经接口
  转发进浏览器，用户直接在画面里登录；
- 检测到 profile 里出现 hatch_sess 就关浏览器，调 on_logged_in 回调
  （admin.py 里：跑现成的 MANAGER.test_account 验证，通过才写账号
  记录、入编；不过的不存账号）。登录浏览器用小视口 1280x860
  （LOGIN_VIEWPORT），截图比派单的 1440x2400 小得多，直播不卡；
  鼠标移动也转发（前端 100ms 节流），光标/悬停能跟上。

约束（用户定的）：
- 一次只允许一个登录会话；已有会话进行中时再开报 LoginBusyError。
- 10 分钟超时自动关；成功 / 失败 / 超时 / 取消都立刻关浏览器、
  失败或取消时删掉临时 profile 目录；平时零开销（不常驻浏览器）。
- 密码 / cookie 绝不记日志、不进接口返回；cookie 只活在 Chromium
  profile 里（登录态写进最终的 profile 目录，和原来导入一样的落点）。

本模块顶层只用标准库；Playwright 只在工作线程里 lazy import，
这样没装 Playwright 的环境也能 import 本模块、跑注册桩测试，
启动失败时会话走 failed，不把整个后台拖垮。
"""
from __future__ import annotations

import logging
import os
import queue
import secrets
import shutil
import threading
import time

log = logging.getLogger("musehub-login-session")

SITE_URL = "https://muse.ai/"
LOGIN_TIMEOUT_S = 600  # 10 分钟
SHOT_INTERVAL_S = 1.0
COOKIE_CHECK_INTERVAL_S = 2.0
# 登录浏览器视口：比派单的 1440x2400 小，截图小、直播不卡；
# 登录表单放得下。派单仍用 _launch 的默认 1440x2400，不动。
LOGIN_VIEWPORT = {"width": 1280, "height": 860}


class LoginBusyError(RuntimeError):
    """已有登录会话进行中。"""


class LoginStartError(RuntimeError):
    """登录会话起不来（浏览器启动失败等）。"""


class LoginSession:
    """一次登录会话的状态（只存元数据，不存 cookie / 密码）。"""

    __slots__ = ("session_id", "kind", "label", "role", "worker_label",
                 "token", "account_id", "profile_dir", "status", "detail",
                 "result", "created_at", "expires_at", "shot", "shot_at",
                 "cancel_requested", "cmd_queue", "last_focus",
                 "key_count", "viewport")

    def __init__(self, *, kind, label, role, worker_label, token,
                 account_id, profile_dir):
        self.session_id = "login-" + secrets.token_hex(6)
        self.kind = kind  # "admin" | "friend"
        self.label = label
        self.role = role
        self.worker_label = worker_label
        self.token = token  # 朋友链接的口令；领队会话为 None
        self.account_id = account_id
        self.profile_dir = profile_dir
        self.status = "waiting"  # waiting|running|verifying|done|failed|cancelled|timeout
        self.detail = ""
        self.result = None
        now = time.time()
        self.created_at = now
        self.expires_at = now + LOGIN_TIMEOUT_S
        self.shot = None  # 最新一帧 JPEG bytes
        self.shot_at = 0.0
        self.cancel_requested = False
        self.cmd_queue = queue.Queue(maxsize=200)
        # last_focus: 最近一次点击后 document.activeElement 的
        # {tag, type, placeholder}，只含元素描述、不含任何值/输入内容。
        self.last_focus = None
        self.key_count = 0  # 本会话已处理的 key 指令条数（不记键值）
        # 登录浏览器视口（CSS 像素），点击坐标以此校验/钳制。
        self.viewport = {"width": 1440, "height": 2400}

    def public(self):
        """给前端的状态（不含 token / profile 路径 / cookie）。"""
        return {"session_id": self.session_id, "kind": self.kind,
                "label": self.label, "status": self.status,
                "detail": self.detail,
                "started_at": self.created_at,
                "expires_at": self.expires_at,
                "result": self.result,
                "last_focus": self.last_focus,
                "key_count": self.key_count}


class LoginSessionManager:
    """一次只允许一个登录会话。浏览器跑在独立的 daemon 线程里
    （Playwright 同步 API 必须在创建它的线程里用）。"""

    def __init__(self, profiles_root, on_logged_in=None,
                 on_start_failed=None):
        self.profiles_root = profiles_root
        # on_logged_in(session) -> (ok, detail, result_dict|None):
        #   在登录浏览器已完全关闭后调用，跑验证、写账号、入编。
        self.on_logged_in = on_logged_in
        # on_start_failed(session): 浏览器起不来时调用（用于退还朋友口令）。
        self.on_start_failed = on_start_failed
        self._lock = threading.Lock()
        self._session = None
        self._last = None  # 最近一次已结束的会话（供朋友页看最终结果）

    # ---------- 查询 ----------
    def current(self):
        """当前会话的公开状态；没有进行中的会话时返回 None。"""
        with self._lock:
            s = self._session
            if s is None or s.status in ("done", "failed", "cancelled",
                                         "timeout"):
                return None
            return s.public()

    def current_full(self):
        """当前会话对象（内部用）；没有进行中的会话时返回 None。"""
        with self._lock:
            s = self._session
            if s is None or s.status in ("done", "failed", "cancelled",
                                         "timeout"):
                return None
            return s

    def last_for_token(self, token):
        """最近一次已结束、且属于该口令的会话公开状态；没有返回 None。"""
        with self._lock:
            s = self._last
            if s is not None and s.token == token:
                return s.public()
            return None

    def last(self):
        """最近一次已结束的会话公开状态（领队看最终结果用）；没有返回 None。"""
        with self._lock:
            return self._last.public() if self._last is not None else None

    # ---------- 启动 / 输入 / 截图 / 取消 ----------
    def start(self, *, kind, label, role, worker_label, token=None):
        """起一个登录会话（只建会话对象、拉起工作线程，不等浏览器）。
        已有会话进行中时报 LoginBusyError。"""
        with self._lock:
            s = self._session
            if s is not None and s.status in ("waiting", "running",
                                              "verifying"):
                raise LoginBusyError("已有登录进行中，请等它结束再开始")
            account_id = "mhub-" + secrets.token_hex(6)
            profile_dir = os.path.join(self.profiles_root, account_id)
            session = LoginSession(kind=kind, label=label, role=role,
                                   worker_label=worker_label, token=token,
                                   account_id=account_id,
                                   profile_dir=profile_dir)
            self._session = session
        t = threading.Thread(target=self._run, args=(session,),
                             daemon=True, name="login-session")
        t.start()
        return session.public()

    def input(self, session_id, cmd):
        """把一条输入指令推进会话的队列。会话不对 / 不在进行中时报 KeyError。"""
        s = self.current_full()
        if s is None or s.session_id != session_id:
            raise KeyError("no active login session")
        if s.status not in ("waiting", "running"):
            raise KeyError("login session not running")
        try:
            s.cmd_queue.put_nowait(cmd)
        except queue.Full:
            pass
        return True

    def shot(self, session_id):
        """最新一帧 JPEG；还没有时返回 None。"""
        s = self.current_full()
        if s is None or s.session_id != session_id:
            return None
        with self._lock:
            return s.shot

    def cancel(self, session_id):
        """请求取消（工作线程看到后关浏览器、清 profile）。"""
        s = self.current_full()
        if s is None or s.session_id != session_id:
            return False
        s.cancel_requested = True
        return True

    # ---------- 工作线程 ----------
    def _run(self, session):
        try:
            self._run_inner(session)
        finally:
            with self._lock:
                self._last = session
            # 只记条数，不记键值、不记输入内容。
            log.info("login session finished status=%s key_commands=%s",
                     session.status, session.key_count)

    def _run_inner(self, session):
        pw = context = None
        sender = None
        started_ok = False
        logged_in = False
        try:
            from pw_engine import PlaywrightSender
            sender = PlaywrightSender(login_wait=120)
            pw, context = sender._launch(session.profile_dir, None,
                                         viewport=LOGIN_VIEWPORT)
            started_ok = True
            session.status = "running"
            page = context.pages[0] if context.pages else context.new_page()
            try:
                vp = page.viewport_size
                if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
                    session.viewport = {"width": int(vp["width"]),
                                        "height": int(vp["height"])}
            except Exception:  # noqa: BLE001 - 拿不到就用默认 1440x2400
                pass
            page.goto(SITE_URL, wait_until="domcontentloaded", timeout=60000)
            last_shot = 0.0
            last_cookie_check = 0.0
            while time.time() < session.expires_at:
                if session.cancel_requested:
                    break
                self._drain_commands(page, session)
                now = time.time()
                if now - last_shot >= SHOT_INTERVAL_S:
                    last_shot = now
                    try:
                        shot = page.screenshot(type="jpeg", quality=55)
                        with self._lock:
                            session.shot = shot
                            session.shot_at = now
                    except Exception:  # noqa: BLE001 - 页面关了就下一轮再试
                        pass
                if now - last_cookie_check >= COOKIE_CHECK_INTERVAL_S:
                    last_cookie_check = now
                    try:
                        cookies = {c.get("name"): c.get("value")
                                   for c in context.cookies()}
                    except Exception:  # noqa: BLE001
                        cookies = {}
                    if cookies.get("hatch_sess"):
                        # 等 1.5 秒让同批 cookie 落全，再确认一次。
                        time.sleep(1.5)
                        try:
                            cookies = {c.get("name"): c.get("value")
                                       for c in context.cookies()}
                        except Exception:  # noqa: BLE001
                            cookies = {}
                        if cookies.get("hatch_sess"):
                            logged_in = True
                            break
                time.sleep(0.1)
        except Exception as e:  # noqa: BLE001 - 启动失败 / 页面异常都走 failed
            session.status = "failed"
            session.detail = f"登录浏览器启动失败：{type(e).__name__}"
            log.warning("login session failed to start: %s", e)
            if not started_ok and self.on_start_failed is not None:
                try:
                    self.on_start_failed(session)
                except Exception:  # noqa: BLE001
                    pass
            self._cleanup_profile(session)
            return
        finally:
            # 先彻底关掉登录浏览器（profile 写盘），再跑验证回调。
            # 验证会另起浏览器开同一个 profile，绝不能两个浏览器同时占着。
            if context is not None and sender is not None:
                try:
                    sender._close(pw, context)
                except Exception:  # noqa: BLE001
                    pass
        if session.cancel_requested:
            session.status = "cancelled"
            session.detail = "已取消"
            self._cleanup_profile(session)
            return
        if not logged_in:
            session.status = "timeout"
            session.detail = "10 分钟没登上，已自动关闭；请重新开始登录"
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
            session.detail = "已取消"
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
        """删掉本次登录的临时 profile 目录（失败 / 取消 / 超时时）。"""
        try:
            shutil.rmtree(session.profile_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
