"""musehub 自带浏览器引擎 (Playwright)。只够派单用。

浏览器发送引擎。
- 每个技师一个 Chromium profile 目录（persistent context），
  登录态存在 profile 里，不再读 accounts.json。
- 代理按技师走（workers.json 里的配置），Playwright 原生支持，
  代理失败不回退直连。
- 发送前先 HTTP 续签会话 + 唤醒 VM（renew_session_http，
  纯 requests，不依赖浏览器）。

与 muse.ai 页面交互的 JS 片段（找输入框、点发送按钮、读对话状态、
等页面就绪）沿用已验证过的写法，只把驱动层从 raw-CDP 换成 Playwright。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid

import requests

from mh_proxy import request_proxy_context

log = logging.getLogger("musehub-pw-engine")

SITE_URL = "https://muse.ai/"
THREAD_NEW_URL = "https://muse.ai/thread/new"

# ------------------------------------------------------------------
# 错误类型（与原来 engine.py 同名同义，sender/admin 的 except 不用改）
# ------------------------------------------------------------------
class MuseAuthError(RuntimeError):
    """会话已失效（需重新导入 cookie）。"""


class MuseGenerationError(RuntimeError):
    """页面加载 / 发送失败（不一定是会话问题）。"""


class MuseProxyError(MuseGenerationError):
    """代理本身失败（节点挂了 / 认证失败），不回退直连。"""


class MuseSessionUnavailable(MuseGenerationError):
    """ /api/session 返回 200 但未返回 assigned 会话（工作区暂时不可解析，
    可能是服务端暂时的 VM 故障；健康账号也会在故障窗口内来回翻，
    不能拿它当“工作区没分配”的证据）。"""
    def __init__(self, message: str, cookies: dict | None = None,
                 cookies_exp: dict | None = None, rotated: bool = False):
        super().__init__(message)
        self.cookies = cookies or {}
        self.cookies_exp = cookies_exp or {}
        self.rotated = rotated


class LoginCancelledError(RuntimeError):
    """用户在登录验证中点了取消（不是会话问题，是主动中止）。

    注意：故意不继承 MuseGenerationError，否则 test_login 里
    "not in main chat" 的 except 会把它当成普通测试失败吞掉。
    只有传了 is_cancelled 的验证路径会抛它；派单不传，行为不变。"""


def _sleep_interruptible(seconds: float, is_cancelled=None,
                         slice_s: float = 0.25) -> bool:
    """可中断的 sleep：每 slice_s 检查一次 is_cancelled。
    被取消返回 True；睡满返回 False。is_cancelled 为 None 时就是
    普通 sleep（旧调用方行为不变）。"""
    deadline = time.time() + seconds
    while True:
        if is_cancelled is not None and is_cancelled():
            return True
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        time.sleep(min(slice_s, remaining))


def _reload_if_error_page(page, st, last_reload_ts: float,
                          min_interval: float = 10.0) -> float:
    """页面是服务报错页（"Something went wrong"）时立即重载一次，
    返回新的上次重载时间戳；不是报错页、或距上次重载不足
    min_interval 秒时返回原时间戳，不重载。
    应用自己不会从报错页恢复，只有重载才有机会；两次重载至少间隔
    min_interval 秒，避免在服务端故障窗口内高频刷新。
    报错页的识别在 JS 里（_auth_state/_chat_state 的 has_error_page）：
    只量 body_len 会把 30 字的报错页误判成“还在加载”，这是
    2026-12-11 6 号四轮登录的教训。调用方只在 st 带 has_error_page
    时才调它（旧桩测试的 fake 不带这个键时行为不变）。"""
    if not (st or {}).get("has_error_page"):
        return last_reload_ts
    if time.time() - last_reload_ts < min_interval:
        return last_reload_ts
    log.info("error page (Something went wrong); reloading immediately "
             "(body_len=%s)", (st or {}).get("body_len"))
    try:
        page.reload(wait_until="domcontentloaded", timeout=60000)
    except Exception:  # noqa: BLE001
        pass
    return time.time()


# ------------------------------------------------------------------
# 与页面交互的 JS（沿用已验证的写法）
# ------------------------------------------------------------------
_CHAT_STATE_JS = r"""
(() => {
  const bodyText = document.body ? document.body.innerText: '';
  const ta = document.querySelector('textarea');
  let header = '';
  const h = document.querySelector('main h1, main [class*="title" i]');
  if (h) header = (h.innerText || '').trim().slice(0, 120);
  return JSON.stringify({
    url: location.href,
    title: document.title,
    header: header,
    body_len: bodyText.length,
    // 服务报错页（"Something went wrong\nTry again"，正好 30 字）：
    // 只量 body_len 会把它误判成“还在加载”，2026-12-11 6 号的教训。
    has_error_page: /something went wrong/i.test(bodyText),
    // 当前 UI 里用户消息标 'You:'；老标记留着作 OR（实测老标记在现 UI
    // 的 innerText / outerHTML 里已不出现，第 5 轮补上 'You:'）。
    has_user_msg: bodyText.includes('User message') || bodyText.includes('You:'),
    has_asst_msg: bodyText.includes('Assistant message'),
    textarea_empty: ta ? !(ta.value || '').trim(): null,
    tail: bodyText.slice(-600),
  });
})()
"""

# 登录收尾的“空主对话”判断：新账号没有历史消息，_ensure_main_chat
# 的 history 要求永远过不了。只看“是不是已经登进应用了”：
# 有可用的聊天输入框（composer textarea）且没有登录表单，就是已登录。
# 绝不读输入框的值 / 任何消息内容。JS 里带 musehub-auth-check 标记，
# 供桩测试识别这段求值。
_AUTH_CHECK_JS = r"""
(() => {
  // musehub-auth-check
  const bodyText = document.body ? document.body.innerText: '';
  const ta = document.querySelector('textarea');
  const loginInput = document.querySelector(
    'input[placeholder*="Mobile number"], input[placeholder*="email" i]');
  const hasLoginText = /log in or create an account|use another account/i.test(bodyText);
  const hasLoginForm = !!loginInput || hasLoginText;
  const hasComposer = !!ta && !ta.disabled;
  return JSON.stringify({
    url: location.href,
    body_len: bodyText.length,
    // 服务报错页（"Something went wrong"，正好 30 字）：只量 body_len
    // 会把它误判成“还在加载”，2026-12-11 6 号的教训。
    has_error_page: /something went wrong/i.test(bodyText),
    has_login_form: hasLoginForm,
    has_composer: hasComposer,
    authenticated: hasComposer && !hasLoginForm,
  });
})()
"""

_CLICK_MAIN_CHAT_JS = r"""
(() => {
  const els = Array.from(document.querySelectorAll('a, button, [role="button"], div'));
  const el = els.find(e => (e.innerText || '').trim() === 'Main chat'
    && e.getClientRects().length > 0
    && !e.closest('main'));
  if (!el) return 'not-found';
  el.click();
  return 'clicked';
})()
"""

_WAIT_READY_JS = r"""(function(){
    if (document.readyState !== 'complete') return 'loading';
    if (!document.querySelector('textarea')) return 'no-ta';
    var h = document.querySelector('[data-hatch-shell-hydration-state]');
    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
    var b = document.body ? (document.body.innerText || ''): '';
    if (b.indexOf('Connecting...') !== -1) return 'connecting';
    if (document.querySelector('textarea').disabled) return 'input-disabled';
    return 'ready';
})()"""

_SEND_BUTTON_JS = r"""(function(){
    function visible(e){
        return e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden';
    }
    var ta = document.activeElement;
    if (!ta || !ta.matches('textarea') || !visible(ta)) {
        ta = Array.from(document.querySelectorAll('textarea')).find(visible);
    }
    if (!ta) return null;
    var label = /^(?:send(?:\s+message)?|发送(?:消息)?|發送(?:訊息)?|傳送(?:訊息)?|送出)$/i;
    var testId = /^(?:hatch-composer-send-button|composer-send-button|send-button)$/i;
    function isSend(b){
        if (!visible(b) || b.closest('aside,nav,[role="navigation"],'
            + 'div[class*="chat-user-bubble"],div[class*="group/msg"],'
            + 'div[class*="hatch-chat-groupable-bubble"]')) return false;
        return label.test((b.getAttribute('aria-label') || '').trim())
            || testId.test((b.getAttribute('data-testid') || '').trim())
            || label.test((b.innerText || '').trim());
    }
    for (var r = ta.parentElement; r && r !== document.body; r = r.parentElement) {
        var b = Array.from(r.querySelectorAll('button,[role="button"]')).find(isSend);
        if (b) return b;
        if (r.matches('form,main,[role="main"]')) break;
    }
    return null;
})()"""

_SEND_DISABLED_JS = (
    "b.disabled || b.matches(':disabled')"
    " || b.getAttribute('aria-disabled') === 'true' || b.closest('[inert]')"
)

_CLICK_SEND_JS = (
    "(function(){var b=" + _SEND_BUTTON_JS + ";"
    "if(!b)return 'no-button';"
    "if(" + _SEND_DISABLED_JS + ")return 'disabled';"
    "b.click();return 'clicked';})()"
)

_SETTER_JS = (
    "(function(t){var ta=document.querySelector('textarea');"
    "if(!ta) return 0;"
    "ta.focus();"
    "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
    "s.call(ta,t);"
    "ta.dispatchEvent(new Event('input',{bubbles:true}));"
    "ta.dispatchEvent(new Event('change',{bubbles:true}));"
    "return (ta.value||'').length;})(%s)")

_TEXTAREA_RECT_JS = (
    "(function(){var t=document.querySelector('textarea');if(!t)return null;"
    "var r=t.getBoundingClientRect();"
    "return JSON.stringify({x:Math.round(r.left+r.width/2),"
    "y:Math.round(r.top+r.height/2)});})()")

_FOCUS_TEXTAREA_JS = """(function(){
    var ta = document.querySelector('textarea');
    if (ta) {
        ta.scrollIntoView({block: 'center', inline: 'nearest'});
        ta.focus();
    }
})()"""

_INSERT_TEXT_JS = (
    "(function(t){var ta=document.querySelector('textarea');"
    "if(!ta)return;"
    "ta.focus();document.execCommand('insertText',false,t);})(%s)")


# ------------------------------------------------------------------
# HTTP 会话续签 + VM 唤醒
# ------------------------------------------------------------------
def renew_session_http(cookies: dict, expires: dict | None = None,
                       wake_vm: bool = True, proxy: dict | None = None) -> dict:
    """直接调用 muse.ai/api/session 续签 hatch_vml (+48h) / hatch_sess (+30d) /
    hatch_gw (+1y)，并按需调用 /api/hatch/vm/wake 唤醒云端工作区 VM。"""
    with request_proxy_context(proxy) as proxy_options:
        cur_cookies = dict(cookies or {})
        cur_exp = dict(expires or {})
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/thread/new",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Cookie": "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v),
        }
        try:
            r = requests.get("https://muse.ai/api/session", headers=headers,
                             timeout=12, allow_redirects=False, **proxy_options)
        except requests.RequestException as exc:
            # 不回显请求内容：异常可能包含带凭据的代理 URL。
            if proxy:
                raise MuseProxyError(
                    f"账号代理请求失败 ({type(exc).__name__})；请检查代理连接或认证，未回退直连") from None
            raise MuseGenerationError(
                f"/api/session 网络请求失败 ({type(exc).__name__})；请检查服务器网络/代理后重试") from None
        if proxy and r.status_code == 407:
            raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
        if r.status_code == 401:
            raise MuseAuthError("会话认证失败 (/api/session HTTP 401)，请在官网确认登录后重新导入 cookie")
        if r.status_code != 200:
            hint = ("访问被拒绝，请检查服务器出口/地区/访问限制；不能据此判定 Cookie 失效"
                    if r.status_code == 403 else "上游请求未成功，请稍后重试并检查服务器网络")
            raise MuseGenerationError(f"/api/session HTTP {r.status_code}：{hint}")
        try:
            sj = r.json()
        except ValueError:
            raise MuseGenerationError("/api/session HTTP 200 返回非 JSON；会话状态未确认") from None
        if not isinstance(sj, dict):
            raise MuseGenerationError("/api/session HTTP 200 未返回 assigned 会话；请在官网检查账号/工作区状态")
        # A genuine session answer may rotate credentials even when no workspace is
        # assigned. Harvest Set-Cookie before evaluating the workspace status.
        rotated = False
        for c in r.cookies:
            if c.value:
                if cur_cookies.get(c.name) != c.value:
                    rotated = True
                cur_cookies[c.name] = c.value
            if c.expires:
                cur_exp[c.name] = int(float(c.expires))
        if sj.get("status") != "assigned":
            status = sj.get("status")
            raise MuseSessionUnavailable(
                f"/api/session HTTP 200 未返回 assigned 会话（status={status}）；"
                f"工作区暂时不可解析（可能是服务端暂时故障），"
                f"已保留 muse.ai 轮换下发的新 cookie",
                cur_cookies, cur_exp, rotated)
        vm_id = sj.get("vm_id")
        vm_state = sj.get("vm_state")
        wake_ok = False
        wake_requested = False
        if wake_vm and vm_id and vm_state != "DISABLED":
            try:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                rw = requests.post("https://muse.ai/api/hatch/vm/wake", headers=headers, json={
                    "vm_id": vm_id,
                    "retry_count": 0,
                    "connect_attempt_id": str(uuid.uuid4()),
                }, timeout=8, allow_redirects=False, **proxy_options)
                if proxy and rw.status_code == 407:
                    raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成唤醒")
                wake_requested = rw.status_code == 200
                for c in rw.cookies:
                    if c.value:
                        cur_cookies[c.name] = c.value
                    if c.expires:
                        cur_exp[c.name] = int(float(c.expires))
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                if wake_requested:
                    # HTTP 200 acknowledges the request; only session state confirms the VM woke.
                    verify = requests.get("https://muse.ai/api/session", headers=headers,
                                          timeout=12, allow_redirects=False, **proxy_options)
                    if proxy and verify.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成状态确认")
                    for c in verify.cookies:
                        if c.value:
                            cur_cookies[c.name] = c.value
                        if c.expires:
                            cur_exp[c.name] = int(float(c.expires))
                    if verify.status_code == 200:
                        verified_session = verify.json()
                        if isinstance(verified_session, dict) and verified_session.get("status") == "assigned":
                            vm_state = verified_session.get("vm_state") or vm_state
                            # wake 已受理（200）且复查仍是 assigned，就算唤醒成功。
                            # vm_state 服务端恒报 UNKNOWN（连正常工作的账号也是），
                            # 拿它当健康信号会恒为 False，所以不拿它卡 wake_ok。
                            wake_ok = True
            except MuseProxyError:
                raise
            except requests.RequestException as exc:
                if proxy:
                    raise MuseProxyError(
                        f"经账号代理唤醒或确认失败 ({type(exc).__name__})；未回退直连") from None
            except Exception:
                pass
        return {
            "ok": sj.get("status") == "assigned",
            "status": sj.get("status"),
            "vm_id": vm_id,
            "vm_state": vm_state,
            "wake_ok": wake_ok,
            "wake_requested": wake_requested,
            "cookies": cur_cookies,
            "cookies_exp": cur_exp,
        }


# ------------------------------------------------------------------
# Playwright 发送器：每次派单起一个带 profile 的 Chromium，用完即关
# ------------------------------------------------------------------
class PlaywrightSender:
    """每次发送起一个 persistent context（该技师的 profile 目录），
    发完即关。发送串行（调用方持锁），同一时间最多一个浏览器在跑。"""

    def __init__(self, login_wait: int = 120):
        self.login_wait = login_wait
        self._last_renew: dict[str, float] = {}
        self.launches = 0

    # ---------- 浏览器 ----------
    def _launch(self, profile_dir: str, proxy: dict | None,
                viewport: dict | None = None, headless: bool = True,
                env: dict | None = None, locale: str | None = None):
        """起一个带 profile 的 Chromium。返回 (playwright, context)。
        viewport 默认 1440x2400（派单一直用的尺寸，不动）；内嵌登录
        浏览器传小一点的视口（1280x860），截图小、直播不卡。"""
        from playwright.sync_api import sync_playwright

        viewport = viewport or {"width": 1440, "height": 2400}
        os.makedirs(profile_dir, exist_ok=True)
        pw = sync_playwright().start()
        proxy_arg = None
        if proxy:
            proxy_arg = {"server": proxy["server"]}
            if proxy.get("username"):
                proxy_arg["username"] = proxy["username"]
            if proxy.get("password"):
                proxy_arg["password"] = proxy["password"]
        try:
            _kw = {}
            if env:
                _kw["env"] = env
            if locale:
                # 额度探针中文 locale: 官方剩余额显示精确亿数
                # (308亿/308.25亿), 英文只给整 B (30B/31B)。
                _kw["locale"] = locale
            context = pw.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                headless=headless, **_kw,
                accept_downloads=True,
                proxy=proxy_arg,
                viewport=viewport,
                args=[
                    "--no-sandbox", "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--disable-background-networking",
                    # 浏览器只作派单/探针通道，缓存可再生；小上限防
                    # 多个 profile 每轮额度刷新各长几百个小文件。
                    "--disk-cache-size=1048576",
                    "--media-cache-size=1048576",
                    "--v8-cache-options=off",
                    "--no-first-run", "--no-default-browser-check",
                    "--autoplay-policy=no-user-gesture-required",
                    "--window-size=%d,%d" % (viewport["width"],
                                             viewport["height"]),
                ],
            )
        except Exception as e:  # noqa: BLE001
            pw.stop()
            msg = str(e)
            if proxy and re.search(r"proxy|ERR_PROXY|ERR_TUNNEL|407", msg, re.I):
                raise MuseProxyError(
                    f"账号代理浏览器启动失败 ({type(e).__name__})；请检查节点或认证，未回退直连") from None
            raise MuseGenerationError(
                f"Chromium 启动失败 ({type(e).__name__}: {msg[:200]})") from None
        self.launches += 1
        return pw, context

    @staticmethod
    def _close(pw, context):
        try:
            context.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass

    # ---------- cookie ----------
    @staticmethod
    def _profile_cookies(context):
        """读 profile 里现存的 cookie。返回 ({name: value}, {name: expires})。"""
        cookies, expires = {}, {}
        try:
            for c in context.cookies():
                name = c.get("name")
                if not name or not c.get("value"):
                    continue
                cookies[name] = c["value"]
                exp = c.get("expires", -1)
                if exp and exp > 0:
                    expires[name] = int(exp)
        except Exception:  # noqa: BLE001
            pass
        return cookies, expires

    @staticmethod
    def _seed_cookies(context, cookies, expires):
        """把 cookie 写进 context（Chromium 会持久化到 profile 里）。
        绝不传入过去时间的 expires，防止 Chromium 丢弃 hatch_vml。
        注意：__Host- 前缀的 cookie 不允许带 Domain 属性（RFC 6265bis），
        必须用 url 定域，否则 Storage.setCookies 报 Invalid cookie fields。"""
        if not cookies:
            return
        now = time.time()
        items = []
        for name, value in cookies.items():
            if not value:
                continue
            exp = (expires or {}).get(name)
            try:
                exp_val = float(exp) if exp and float(exp) > now + 3600 else (now + 7 * 86400)
            except (TypeError, ValueError):
                exp_val = now + 7 * 86400
            if name.startswith("__Host-"):
                # url 和 path 二选一（两者同给会被拒）；__Host- 用 url 定域。
                items.append({"name": name, "value": value,
                              "url": "https://muse.ai/",
                              "secure": True,
                              "expires": int(exp_val)})
                continue
            for dom in (".muse.ai", "muse.ai"):
                items.append({"name": name, "value": value, "domain": dom,
                              "path": "/", "secure": True,
                              "expires": int(exp_val)})
        if items:
            context.add_cookies(items)

    # ---------- 会话续签（10 分钟节流） ----------
    def _renew(self, cookies, expires, account_id, proxy):
        now = time.time()
        if account_id and (now - self._last_renew.get(account_id, 0) <= 600):
            return cookies, expires
        try:
            renewed = renew_session_http(cookies, expires, wake_vm=True,
                                         proxy=proxy)
            if renewed.get("cookies"):
                cookies = renewed["cookies"]
            if renewed.get("cookies_exp"):
                expires = renewed["cookies_exp"]
            if account_id:
                self._last_renew[account_id] = now
        except (MuseAuthError, MuseProxyError):
            raise
        except MuseSessionUnavailable as e:
            if e.cookies:
                cookies = e.cookies
                expires = e.cookies_exp or expires
            if account_id:
                self._last_renew[account_id] = now
            log.warning("预续签 /api/session 工作区暂时不可解析（继续用%s cookie 加载页面）: %s",
                        "轮换后的新" if e.rotated else "现有", e)
        except Exception as e:  # noqa: BLE001
            log.warning("预续签 /api/session 失败（继续尝试浏览器加载）: %s", e)
        return cookies, expires

    # ---------- 页面 ----------
    @staticmethod
    def _wait_ws_ready(page, timeout: float, is_cancelled=None) -> bool:
        """等待 muse.ai 页面完成 React hydration 且不再处于 Connecting... 状态。
        is_cancelled 传了时每轮都检查，取消即抛 LoginCancelledError。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if is_cancelled is not None and is_cancelled():
                raise LoginCancelledError("用户取消了登录验证")
            try:
                if page.evaluate(_WAIT_READY_JS) == "ready":
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.1)
        return False

    @staticmethod
    def _chat_state(page):
        return json.loads(page.evaluate(_CHAT_STATE_JS))

    @staticmethod
    def _auth_state(page):
        """页面是不是已经登进应用（不要求主对话有历史）。
        返回 {"authenticated", "has_login_form", "has_composer",
        "body_len", "url"}；求值失败时当成还在加载（全 False）。"""
        try:
            st = json.loads(page.evaluate(_AUTH_CHECK_JS))
            if isinstance(st, dict):
                return st
        except Exception:  # noqa: BLE001
            pass
        return {"authenticated": False, "has_login_form": False,
                "has_composer": False, "body_len": 0, "url": ""}

    @staticmethod
    def _wait_auth_state(page, wait_s: float = 90, is_cancelled=None):
        """allow_empty 放宽路径：等新账号工作区分配完、页面从“近乎空白”
        变成已登录的应用壳。每 5 秒查一次 _auth_state；30 秒和 60 秒
        时各 reload 一次（工作区可能刚分配好，刷新才重新拉应用）。
        已登录（authenticated）或出现登录表单（has_login_form）时
        立刻返回；到时仍未加载返回最后一次状态（重载次数记在
        error_reloads 里）。
        服务报错页（"Something went wrong"，正文恰好 30 字）：应用自己
        不会恢复，只量 body_len 会误判成“还在加载”。一看到报错页就
        立即重载重试（两次至少间隔 10 秒），不要干等到 30/60 秒的
        重载点；故障窗口一过，下一次重载就能水合。
        is_cancelled 传了时每 5 秒检查一次，取消即立刻返回
        （带 cancelled=True 的状态，不再等满 90 秒）。"""
        t0 = time.time()
        reloads_at = (wait_s / 3.0, 2.0 * wait_s / 3.0)
        reloaded = set()
        st = PlaywrightSender._auth_state(page)
        error_reloads = 0
        last_error_reload = 0.0
        while time.time() - t0 < wait_s:
            if is_cancelled is not None and is_cancelled():
                return dict(st, cancelled=True)
            if st.get("authenticated") or st.get("has_login_form"):
                return st
            if st.get("has_error_page"):
                new_ts = _reload_if_error_page(page, st, last_error_reload)
                if new_ts != last_error_reload:
                    last_error_reload = new_ts
                    error_reloads += 1
                    st = PlaywrightSender._auth_state(page)
                    continue
            elapsed = time.time() - t0
            for mark in reloads_at:
                if mark not in reloaded and elapsed >= mark:
                    reloaded.add(mark)
                    log.info("wait_auth_state: reloading at %.0fs "
                             "(body_len=%s)", elapsed, st.get("body_len"))
                    try:
                        page.reload(wait_until="domcontentloaded",
                                    timeout=60000)
                    except Exception:  # noqa: BLE001
                        pass
                    break
            if _sleep_interruptible(5.0, is_cancelled):
                return dict(st, cancelled=True)
            st = PlaywrightSender._auth_state(page)
        st["error_reloads"] = error_reloads
        return st

    @staticmethod
    def _in_main_chat(st):
        """新版“在主对话里”判定（2026-12-11 第 5 轮）：
        只要求主对话页面已加载完成，不要求有历史消息。
        - 必须有 composer textarea：登录页没有、未加载完也没有；
        - 且 body_len >= 100：30 字左右的未加载态不算。
        满足这两条就接受：长历史（>=800）、短对话（'You:'）、
        已加载的空主对话（派第一条消息本来就是合法的）都算在内。
        登录页和未加载态照样拒绝。"""
        if not st or st.get("textarea_empty") is None:
            return False
        return (st.get("body_len") or 0) >= 100

    @staticmethod
    def _ensure_main_chat(page, is_cancelled=None):
        """回首页并确认落在与号主的主对话里；否则点 Main chat 重试一次。
        首页要拉整段对话历史，代理抖动时水合可能超过固定等待，所以
        轮询而不是只睡固定秒数。
        第 5 轮（2026-12-11）：判定不再要求历史消息——_in_main_chat
        只要求页面已加载（有输入框、body>=100）；新账号短对话和
        已加载的空主对话都算在主对话里。页面卡在未加载态
        （body<100）时 reload 一次再等，仍只有一次。
        服务报错页（"Something went wrong"）时不等满轮询：应用自己
        不会恢复，一看到就立即重载（两次至少间隔 10 秒），见
        _reload_if_error_page。
        is_cancelled 传了时每轮都检查，取消即抛 LoginCancelledError。"""
        page.goto(SITE_URL, wait_until="domcontentloaded", timeout=60000)
        deadline = time.time() + 30
        st = None
        last_error_reload = 0.0
        while time.time() < deadline:
            if is_cancelled is not None and is_cancelled():
                raise LoginCancelledError("用户取消了登录验证")
            st = PlaywrightSender._chat_state(page)
            if PlaywrightSender._in_main_chat(st):
                return st
            if st.get("has_error_page"):
                new_ts = _reload_if_error_page(page, st, last_error_reload)
                if new_ts != last_error_reload:
                    last_error_reload = new_ts
                    continue
            time.sleep(1.0)
        if (st or {}).get("body_len", 0) < 100:
            # 首页可能一直近乎空白（工作区尚未就绪或服务端报错页）：
            # 刷新一次再等。
            log.info("home stuck unloaded (body_len=%s); reloading once",
                     st["body_len"] if st else "?")
            try:
                page.reload(wait_until="domcontentloaded", timeout=60000)
            except Exception:  # noqa: BLE001
                pass
            deadline = time.time() + 15
            while time.time() < deadline:
                if is_cancelled is not None and is_cancelled():
                    raise LoginCancelledError("用户取消了登录验证")
                st = PlaywrightSender._chat_state(page)
                if PlaywrightSender._in_main_chat(st):
                    return st
                if st.get("has_error_page"):
                    new_ts = _reload_if_error_page(page, st, last_error_reload)
                    if new_ts != last_error_reload:
                        last_error_reload = new_ts
                        continue
                time.sleep(1.0)
        if is_cancelled is not None and is_cancelled():
            raise LoginCancelledError("用户取消了登录验证")
        log.info("home looks empty (body_len=%s); clicking Main chat",
                 st["body_len"] if st else "?")
        page.evaluate(_CLICK_MAIN_CHAT_JS)
        deadline = time.time() + 15
        while time.time() < deadline:
            if is_cancelled is not None and is_cancelled():
                raise LoginCancelledError("用户取消了登录验证")
            st = PlaywrightSender._chat_state(page)
            if PlaywrightSender._in_main_chat(st):
                return st
            if st.get("has_error_page"):
                new_ts = _reload_if_error_page(page, st, last_error_reload)
                if new_ts != last_error_reload:
                    last_error_reload = new_ts
                    continue
            time.sleep(1.0)
        raise MuseGenerationError(
            f"not in main chat (body_len={st['body_len'] if st else '?'})")

    @staticmethod
    def _click_send(page) -> str:
        try:
            return str(page.evaluate(_CLICK_SEND_JS))
        except Exception:  # noqa: BLE001
            return "error"

    @staticmethod
    def _send(page, prompt: str) -> str:
        # 1. 确保 textarea 滚动到视口中央并获得真实焦点
        try:
            page.evaluate(_FOCUS_TEXTAREA_JS)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.1)
        rect = page.evaluate(_TEXTAREA_RECT_JS)
        if not rect:
            raise MuseGenerationError("找不到聊天输入框")
        c = json.loads(rect)
        page.mouse.click(c["x"], c["y"])
        time.sleep(0.1)

        # 触发 React 18 原型 setter 以及 input/change 事件以同步发送按钮状态
        val_len = page.evaluate(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            try:
                page.evaluate(_INSERT_TEXT_JS % json.dumps(prompt))
            except Exception:  # noqa: BLE001
                pass
            val_len = page.evaluate(_SETTER_JS % json.dumps(prompt)) or 0

        # 等待发送按钮就绪并点击
        clicked = "no-button"
        deadline = time.time() + 3.0
        while time.time() < deadline:
            res = PlaywrightSender._click_send(page)
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            # 兜底：Ctrl+Enter 或普通 Enter
            for combo in ("Control+Enter", "Enter"):
                page.keyboard.press(combo)
                time.sleep(1.0)
                try:
                    if page.evaluate("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(0.3)
        return clicked

    @staticmethod
    def _diagnose_page_failure(body: str, proxy: dict | None):
        """页面没就绪时按正文判断原因（沿用原来的映射）。"""
        body = body or ""
        if proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body, re.I):
            return MuseProxyError("账号代理浏览器连接失败，请检查节点或认证；未回退直连")
        if "something went wrong" in body:
            # 服务报错页（应用已加载完但显示报错，不是“还在加载”）：
            # 2026-12-11 6 号的教训。不是登录失效，稍后重试可能通过。
            return MuseGenerationError("页面显示服务报错（Something went wrong），"
                                      "服务端可能暂时故障，请稍后重试；不是登录失效")
        if "connecting..." in body:
            return MuseGenerationError("页面网关连接超时 (Connecting...)，正在自动切换账号")
        if re.search(r"log in|sign in|create an account|登录|use another account", body, re.I):
            return MuseAuthError("会话已被 muse.ai 登出（可能被其它登录挤掉或触发风控），"
                                "请用浏览器扩展重新导入 cookie")
        return MuseGenerationError("muse.ai 页面加载超时（未出现聊天输入框），请检查服务器网络后重试；未确认会话失效")

    def _open_session_page(self, context, proxy, account_id, login_wait,
                           is_cancelled=None):
        """续签 + 进 thread/new + 等就绪。返回当前 page。"""
        page = context.pages[0] if context.pages else context.new_page()
        cookies, expires = self._profile_cookies(context)
        cookies, expires = self._renew(cookies, expires, account_id, proxy)
        if cookies:
            self._seed_cookies(context, cookies, expires)
        try:
            page.goto(THREAD_NEW_URL, wait_until="domcontentloaded",
                      timeout=login_wait * 1000)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if proxy and re.search(r"ERR_PROXY|ERR_TUNNEL|407", msg, re.I):
                raise MuseProxyError(
                    f"账号代理浏览器连接失败 ({type(e).__name__})；请检查节点或认证，未回退直连") from None
            raise MuseGenerationError(
                f"muse.ai 页面加载失败 ({type(e).__name__})；请检查服务器网络后重试") from None
        if self._wait_ws_ready(page, timeout=login_wait,
                               is_cancelled=is_cancelled):
            return page
        try:
            body = (page.evaluate(
                "document.body ? document.body.innerText.slice(0,1200): ''") or "").lower()
        except Exception:  # noqa: BLE001
            body = ""
        raise self._diagnose_page_failure(body, proxy)

    # ---------- 对外：发消息 / 测登录 ----------
    def send_message(self, profile_dir: str, proxy: dict | None,
                     message: str, account_id: str | None = None,
                     login_wait: int | None = None) -> dict:
        """发一条消息。成功返回 {"ok", "verified", "detail"}；
        失败抛 MuseAuthError / MuseProxyError / MuseGenerationError。"""
        login_wait = login_wait or self.login_wait
        log.info("pw send profile=%s proxy=%s msg_len=%d",
                 profile_dir, (proxy or {}).get("server") if proxy else "direct",
                 len(message))
        pw = context = None
        try:
            pw, context = self._launch(profile_dir, proxy)
            page = self._open_session_page(context, proxy, account_id, login_wait)
            self._ensure_main_chat(page)
            res = self._send(page, message)
            time.sleep(8)
            st = self._chat_state(page)
            probe = message[:60]
            try:
                tail_all = page.evaluate(
                    "document.body ? document.body.innerText.slice(-3000): ''") or ""
            except Exception:  # noqa: BLE001
                tail_all = ""
            appeared = probe in (st.get("tail") or "") or probe in tail_all
            log.info("pw send result=%s textarea_empty=%s msg_appeared=%s",
                     res, st.get("textarea_empty"), appeared)
            if res in ("clicked", "enter-sent") and st.get("textarea_empty"):
                if appeared:
                    return {"ok": True, "verified": True,
                            "detail": "sent and verified in conversation tail"}
                return {"ok": True, "verified": False,
                        "detail": "sent (textarea empty) but text not seen in tail"}
            raise MuseGenerationError(
                f"send failed res={res} textarea_empty={st.get('textarea_empty')}")
        finally:
            if context is not None:
                self._close(pw, context)

    def test_login(self, profile_dir: str, proxy: dict | None,
                   account_id: str | None = None,
                   seed_cookies: dict | None = None,
                   seed_expires: dict | None = None,
                   login_wait: int | None = None,
                   allow_empty: bool = False,
                   is_cancelled=None) -> dict:
        """测一个账号的登录状态：用它的 profile 开一页、进主对话、
        确认能正常加载，不发消息（只读）。返回 {"ok", "error", "detail", "ms"}。
        allow_empty 只给登录收尾用（默认 False）：新账号主对话没有历史，
        进不去主对话时不再直接判死刑——只要页面已登进应用（有输入框、
        无登录表单）就算登录有效，detail 注明“新账号，主对话暂无历史”。
        第 5 轮起 _ensure_main_chat 本身已不再要求历史消息；allow_empty
        只覆盖页面仍未加载完成（工作区尚未就绪或服务端报错页）时的区分。
        is_cancelled 只给登录收尾用：用户点了取消时立刻中止验证，
        返回 error="cancelled"（不算失败，不重试）；不传时行为不变。"""
        login_wait = login_wait or self.login_wait
        t0 = time.time()
        pw = context = None
        try:
            pw, context = self._launch(profile_dir, proxy)
            if seed_cookies:
                self._seed_cookies(context, seed_cookies, seed_expires or {})
            page = self._open_session_page(context, proxy, account_id,
                                           login_wait,
                                           is_cancelled=is_cancelled)
            if is_cancelled is not None and is_cancelled():
                return {"ok": False, "error": "cancelled",
                        "detail": "已取消登录验证",
                        "ms": round((time.time() - t0) * 1000)}
            try:
                self._ensure_main_chat(page, is_cancelled=is_cancelled)
            except LoginCancelledError:
                return {"ok": False, "error": "cancelled",
                        "detail": "已取消登录验证",
                        "ms": round((time.time() - t0) * 1000)}
            except MuseGenerationError as e:
                if "not in main chat" not in str(e) or not allow_empty:
                    raise
                # 放宽路径：只判断是不是已登录，不要求有历史消息。
                # 页面可能一直未加载完成（工作区尚未就绪或服务端报错页）：
                # 等它恢复再下结论（最多 90 秒，中途刷新两次，报错页
                # 立即重载），而不是立刻判死刑。
                st = self._wait_auth_state(page, wait_s=90,
                                           is_cancelled=is_cancelled)
                ms = round((time.time() - t0) * 1000)
                if st.get("cancelled"):
                    return {"ok": False, "error": "cancelled",
                            "detail": "已取消登录验证", "ms": ms}
                if st.get("authenticated"):
                    log.info("test_login allow_empty: authenticated empty "
                             "account (body_len=%s)",
                             st.get("body_len"))
                    return {"ok": True, "error": None,
                            "detail": "已登录（新账号，主对话暂无历史）",
                            "ms": ms}
                if st.get("has_login_form"):
                    return {"ok": False, "error": "session_expired",
                            "detail": "没能进入主对话, 登录可能已失效",
                            "ms": ms}
                if st.get("has_error_page"):
                    return {"ok": False, "error": "test_failed",
                            "detail": ("没能进入主对话：页面显示服务报错"
                                       "（Something went wrong），已重载"
                                       f"{st.get('error_reloads') or 0} 次仍未恢复；"
                                       "可能是服务端暂时故障，稍后重试可能通过"),
                            "ms": ms}
                return {"ok": False, "error": "test_failed",
                        "detail": ("没能进入主对话：页面还在加载，"
                                   "新账号工作区可能尚未就绪"),
                        "ms": ms}
            return {"ok": True, "error": None,
                    "detail": "登录状态有效, 主对话可正常打开",
                    "ms": round((time.time() - t0) * 1000)}
        except MuseAuthError as e:
            return {"ok": False, "error": "session_expired",
                    "detail": f"登录已失效: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except MuseProxyError as e:
            return {"ok": False, "error": "proxy_failed",
                    "detail": f"代理失败: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except MuseGenerationError as e:
            msg = str(e)
            if "not in main chat" in msg:
                return {"ok": False, "error": "session_expired",
                        "detail": "没能进入主对话, 登录可能已失效",
                        "ms": round((time.time() - t0) * 1000)}
            return {"ok": False, "error": "test_failed",
                    "detail": f"测试失败: {msg}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "test_failed",
                    "detail": f"测试失败: {type(e).__name__}: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        finally:
            if context is not None:
                self._close(pw, context)

    # ---------- 对外：下载主对话里的附件文件卡 ----------
    def fetch_attachment(self, profile_dir: str, proxy: dict | None,
                         filename: str, dest_dir: str,
                         account_id: str | None = None,
                         timeout_s: float = 600) -> dict:
        """用技师 profile 进主对话，定位最新同名文件卡并下载到
        dest_dir/filename。点卡先开预览时再点预览里的下载按钮。
        返回 {ok,size,sha256,ms,detail}；失败抛 Muse*Error，
        调用方回退 outbox 分片上传通道。不导出 cookie/session。"""
        t0 = time.time()
        pw = context = None
        try:
            pw, context = self._launch(profile_dir, proxy)
            t_launch = time.time()
            page = self._open_session_page(context, proxy, account_id,
                                           self.login_wait)
            t_open = time.time()
            self._ensure_main_chat(page)
            t_chat = time.time()
            handle = None
            deadline = time.time() + 60
            while time.time() < deadline:
                page.evaluate(
                    "document.querySelectorAll("
                    "'div[class*=hatch-chat-scrollbar]').forEach(e=>{"
                    "e.scrollTop=e.scrollHeight})")
                time.sleep(1.5)
                handle = page.evaluate_handle(_FIND_ATTACHMENT_JS, filename)
                if handle and handle.as_element():
                    break
                handle = None
            if not handle:
                raise MuseGenerationError(
                    f"主对话里找不到附件文件卡: {filename}")
            t_find = time.time()
            os.makedirs(dest_dir, exist_ok=True)
            tmp_path = os.path.join(dest_dir, filename + ".attach-tmp")
            # 竞速：点卡可能直接下载，也可能只开预览。旧版先
            # expect_download 干等满 30 秒超时才去点预览下载按钮，
            # 白白固定等约 37 秒。现监听 download 事件，同时轮询
            # 预览下载按钮，哪个先到处理哪个。
            downloads = []
            page.on("download", lambda d: downloads.append(d))
            handle.as_element().click()
            btn_clicked = False
            click_t = time.time()
            next_btn_t = click_t + 3
            deadline = click_t + timeout_s
            while time.time() < deadline and not downloads:
                # 给直接下载与预览渲染留 6 秒；之后点预览下载按钮，
                # 未触发则每 8 秒重试（旧版在 32 秒点一次成功）。
                if time.time() >= next_btn_t:
                    btn = page.evaluate_handle(_FIND_ANY_DOWNLOAD_BTN_JS)
                    if btn and btn.as_element():
                        btn.as_element().click()
                        btn_clicked = True
                    next_btn_t = time.time() + 4
                time.sleep(0.3)
            if not downloads:
                raise MuseGenerationError(
                    "点附件卡未触发下载，预览里也找不到下载按钮"
                    if not btn_clicked else
                    "点了预览下载按钮仍未触发下载")
            download = downloads[0]
            t_click = time.time()
            download.save_as(tmp_path)
            t_save = time.time()
            size = os.path.getsize(tmp_path)
            if size <= 0:
                os.unlink(tmp_path)
                raise MuseGenerationError("附件下载落盘为空文件")
            sha = _sha256_file(tmp_path)
            os.replace(tmp_path, os.path.join(dest_dir, filename))
            seg = {"launch_s": round(t_launch - t0, 1),
                   "open_s": round(t_open - t_launch, 1),
                   "chat_s": round(t_chat - t_open, 1),
                   "find_s": round(t_find - t_chat, 1),
                   "click_s": round(t_click - t_find, 1),
                   "download_s": round(t_save - t_click, 1)}
            log.info("fetch_attachment %s size=%d seg=%s",
                     filename, size, seg)
            return {"ok": True, "size": size, "sha256": sha,
                    "ms": round((time.time() - t0) * 1000),
                    "segments": seg,
                    "detail": "attachment downloaded from main chat"}
        finally:
            if context is not None:
                self._close(pw, context)

    # ---------- 对外：只唤醒 VM，不发消息、不开页面 ----------
    def wake_account(self, profile_dir: str, proxy: dict | None,
                     account_id: str | None = None) -> dict:
        """只唤醒技师的云端工作区 VM，不发消息、不开页面、不读对话。
        起带 profile 的 Chromium 读 cookie，调 renew_session_http
        (wake_vm=True) 唤醒 VM，轮换后的 cookie 写回 context（持久化
        进 profile），关浏览器。返回 {"ok", "wake_ok",
        "wake_requested", "status", "vm_id", "detail", "ms"}。
        绕开 _renew 的 10 分钟节流——唤醒本身就是目的；也绕开
        _open_session_page 的页面加载（登录页 goto 曾耗时 13-47 秒，
        唤醒不需要）。失败抛 MuseAuthError / MuseProxyError /
        MuseSessionUnavailable / MuseGenerationError；调用方按异常
        类型报 session_expired / proxy_failed / test_failed。
        常驻回单/上传脚本在 VM 醒后自己把队列里的回单和文件推出去，
        不需要这里再做什么。"""
        t0 = time.time()
        pw = context = None
        try:
            pw, context = self._launch(profile_dir, proxy)
            cookies, expires = self._profile_cookies(context)
            if not cookies:
                raise MuseAuthError("profile 里没有登录 cookie，请重新导入")
            try:
                renewed = renew_session_http(cookies, expires, wake_vm=True,
                                             proxy=proxy)
            except MuseSessionUnavailable as e:
                # 工作区暂时不可解析：保留轮换 cookie，唤醒未完成。
                if e.cookies:
                    self._seed_cookies(context, e.cookies,
                                       e.cookies_exp or expires)
                return {"ok": False, "wake_ok": False,
                        "wake_requested": False, "status": None,
                        "vm_id": None,
                        "detail": f"session unavailable: {e}"[:300],
                        "ms": round((time.time() - t0) * 1000)}
            if renewed.get("cookies"):
                self._seed_cookies(context, renewed["cookies"],
                                   renewed.get("cookies_exp") or {})
            wake_ok = bool(renewed.get("wake_ok"))
            return {"ok": bool(renewed.get("ok")), "wake_ok": wake_ok,
                    "wake_requested": bool(renewed.get("wake_requested")),
                    "status": renewed.get("status"),
                    "vm_id": renewed.get("vm_id"),
                    "detail": ("已唤醒" if wake_ok else
                               "wake 已受理但未确认已醒"),
                    "ms": round((time.time() - t0) * 1000)}
        finally:
            if context is not None:
                self._close(pw, context)

# ------------------------------------------------------------------
# 对话附件下载：技师把文件附在主对话，领队用其 profile 浏览器下载
# ------------------------------------------------------------------
_FIND_ATTACHMENT_JS = r"""
(filename) => {
  const visible = e => e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  const dlLabel = /download|下载|save|保存/i;
  // 1) 含文件名的卡片里找下载按钮（最新一张优先：DOM 顺序靠后）
  const inUser = e => !!e.closest('div[class*="chat-user-bubble"]')
    || /^You:/.test((e.innerText || '').trim());
  const cards = Array.from(document.querySelectorAll('div,a,li,section'))
    .filter(e => visible(e) && !inUser(e)
      && (e.innerText || '').includes(filename)
      && (e.innerText || '').length < 600);
  for (let i = cards.length - 1; i >= 0; i--) {
    const btns = Array.from(cards[i].querySelectorAll('button,[role="button"],a'));
    const b = btns.find(x => visible(x) && dlLabel.test(
      ((x.getAttribute('aria-label') || '') + ' ' + (x.innerText || ''))));
    if (b) return b;
  }
  // 2) 本身是链接/按钮且含文件名
  const clickables = Array.from(document.querySelectorAll('a,button,[role="button"]'))
    .filter(e => visible(e) && ((e.innerText || '').includes(filename)
      || (e.getAttribute('href') || '').includes(filename)
      || (e.getAttribute('download') || '') === filename));
  if (clickables.length) return clickables[clickables.length - 1];
  // 3) 最小的含文件名元素（点它开预览，再找下载按钮）
  const leaves = cards.sort((a, b) =>
    (a.innerText || '').length - (b.innerText || '').length);
  return leaves.length ? leaves[0]: null;
}
"""

_FIND_DOWNLOAD_BTN_JS = r"""
() => {
  const visible = e => e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  const dlLabel = /download|下载|save|保存/i;
  const isDl = e => visible(e) && dlLabel.test(
    ((e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')));
  // 优先预览弹窗/浮层里的下载按钮，避免误点聊天列表里其他卡的按钮
  const overlays = Array.from(document.querySelectorAll(
    '[role="dialog"],[aria-modal="true"]'));
  for (const o of overlays) {
    const b = Array.from(
      o.querySelectorAll('button,[role="button"],a')).find(isDl);
    if (b) return b;
  }
  const btns = Array.from(document.querySelectorAll('button,[role="button"],a'))
    .filter(e => isDl(e)
      && !e.closest('div[class*="hatch-chat-scrollbar"]'));
  return btns.length ? btns[btns.length - 1]: null;
}
"""

_FIND_ANY_DOWNLOAD_BTN_JS = r"""
() => {
  const visible = e => e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  const dlLabel = /download|下载|save|保存/i;
  const btns = Array.from(document.querySelectorAll('button,[role="button"],a'))
    .filter(e => visible(e) && dlLabel.test(
      ((e.getAttribute('aria-label') || '') + ' ' + (e.innerText || ''))));
  return btns.length ? btns[btns.length - 1]: null;
}
"""


def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
