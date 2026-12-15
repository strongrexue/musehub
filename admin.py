#!/usr/bin/env python3
"""musehub 自带管理后台 (/admin)。

容器自带的基础配置后台 (iOS Liquid Glass 风格单页 + JSON API),
与 sender 同进程、同端口 (18611), 不另起容器、不依赖 muse2api。
注册方式: owner_send_service.py 末尾 register_admin(app, globals())。

分工 (与用户定好的):
- 容器后台管基础配置: 加账号（网页登录）、加技师/领队、配代理、管 Key、看状态。
  装好就能用, 不用进容器、不用改文件、不用记路径。
- 可选扩展 (任务列表、成品库、自定义流程) 在主 Muse 里另做面板,
  不强求, 与本后台无关。

安全红线:
- 页面与接口绝不输出 key/密码/cookie 明文; Key 只显示打码版
  (首尾各 4 位), 复制与轮换走后端接口 (复制时前端即取即贴,
  不把 key 写进 DOM)。
- 后台登录用用户名+密码 (默认 admin/admin, 都能在设置里改),
  登录成功发 session token (Bearer), 全部 /admin/api/* 接口
  凭 session token 鉴权, 不再用 PMO_SEND_KEY 登录。
  管理员密码只存哈希 (pbkdf2), 不存明文。仍是默认口令时强制改密:
  除改密/退出/status/access GET 外的 /admin/api/* 一律 403。
- 访问模式只保留 direct 公网 HTTPS 直连 (2026-12-15 撤掉
  Tailscale 业务线, 无隧道代理)。公网地址经 owner 契约
  get/save/effective_access 读写。直连只应经 Lucky 反代放行
  API 路径, 后台本身不公开。
- sender 的 /send、/upload、/report 仍用原来的 key 鉴权, 不动;
  后台内部调服务端功能时直接走服务端函数/服务端存的 key,
  不把 key 发给前端。
- 代理密码在接口里只返回 has_password, 编辑时留空即保留原密码。
- 日志里绝不出现 key/密码/cookie。

账号模型:
- 账号 = muse.ai 登录会话，登记在 /svcdata/accounts.json（只含
  id/label/enabled/profile，不含 cookie）。登录态存在 Chromium
  profile 里（/svcdata/profiles/<profile>/），由浏览器自己持久化；
  加账号走内嵌网页登录：NAS 上临时起浏览器，用户直接在画面里登录，
  登录态直接写进 profile，不经过粘贴 cookie。
- 技师 = workers.json 里的一行: 名字、代理、档案字段,
  再加 account_id (关联到账号记录)。技师改名、账号改名互不影响,
  派单按 account_id 找账号，再按账号的 profile 起浏览器。
  上传 Key 只认每技师专属 key (服务端只存哈希); 旧全局 key
  已作废, 内网与公网都不认;
  状态是算出来的 (在途有单=工作中, 没单且能联系上=待命,
  联系不上=离线), 不让手动改。
- 领队 = leader.json 里的一条记录 (只一个): 在领队区加的账号就是领队,
  位置决定身份。领队拿发送 key (能调派单接口); 领队账号不用非得
  关联一个登录会话 (派单只用技师的会话)，但可以留着。
- 角色称呼没有全局设置: "技师"只是我们的叫法, 想叫成员/助手/
  队员就直接改每个账号的名字 (每行都有"编辑"按钮), 不用统一设。
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

from fastapi import Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from login_session import LoginBusyError, LoginSessionManager

log = logging.getLogger("musehub-admin")

ADMIN_VERSION = "1.0"
SETTINGS_FILE = os.environ.get("PMO_ADMIN_SETTINGS_FILE",
                               "/svcdata/admin-settings.json")
LEADER_FILE = os.environ.get("PMO_LEADER_FILE", "/svcdata/leader.json")


def _mask_key(k):
    """打码: 只留首尾各 4 位, 中间 6 个 •; 空返回 '未设置'。"""
    if not k:
        return "未设置"
    if len(k) <= 8:
        return "•" * 8
    return f"{k[:4]}{'•' * 6}{k[-4:]}"


def _atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ------------------------------------------------------------------
# 后台设置文件 (/svcdata/admin-settings.json, 600 权限):
# 只存管理员登录的用户名与密码哈希。角色称呼没有全局设置,
# 就是每个技师自己的名字, 想叫什么改名字就行。
# ------------------------------------------------------------------
def _save_settings(patch):
    """合并式保存: 读出现有内容, 用 patch 更新后写回, 避免保存一项时
    洗掉另一项。"""
    d = _read_json_file(SETTINGS_FILE)
    if not isinstance(d, dict):
        d = {}
    d.update(patch)
    _atomic_write_json(SETTINGS_FILE, d)


# ------------------------------------------------------------------
# 后台登录账号密码 (默认 admin/admin, 用户名密码都能在设置里改)
# 密码只存 pbkdf2 哈希, 格式 "salt_hex$hash_hex", 不存明文。
# ------------------------------------------------------------------
DEFAULT_ADMIN_USER = "admin"
DEFAULT_ADMIN_PASS = "admin"
ADMIN_SESSION_TTL = 30 * 24 * 3600  # 登录会话有效期 30 天（同设备记住登录，存 localStorage）
_ADMIN_SESSIONS = {}  # token -> 登录时间戳 (只在内存里, 服务重启即失效)


def _hash_password(password):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), 100000)
    return f"{salt}${dk.hex()}"


def _verify_password(password, stored):
    try:
        salt, h = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), 100000)
        return hmac.compare_digest(dk.hex(), h)
    except Exception:  # noqa: BLE001
        return False


def _get_admin_username():
    d = _read_json_file(SETTINGS_FILE)
    name = d.get("admin_username")
    if isinstance(name, str) and name.strip() and len(name.strip()) <= 32:
        return name.strip()
    return DEFAULT_ADMIN_USER


def _ensure_admin_password():
    """没存过密码哈希时, 默认密码就是 admin: 现算现存一份。"""
    d = _read_json_file(SETTINGS_FILE)
    stored = d.get("admin_password_hash")
    if isinstance(stored, str) and "$" in stored:
        return stored
    h = _hash_password(DEFAULT_ADMIN_PASS)
    _save_settings({"admin_password_hash": h})
    return h


def _verify_admin(username, password):
    """用户名+密码都对才放行。"""
    if not isinstance(username, str) or not isinstance(password, str):
        return False
    if not hmac.compare_digest(username.strip(), _get_admin_username()):
        return False
    return _verify_password(password, _ensure_admin_password())


def _must_change_password():
    """当前口令仍是默认 admin (或设置里标了强制改密) 时为 True。
    以实际校验默认口令为准, 标记只是辅助: 改掉默认口令后标记
    即使残留也不误拦 (change-credentials 会清标记)。"""
    stored = _ensure_admin_password()
    if _verify_password(DEFAULT_ADMIN_PASS, stored):
        return True
    return False


def _validate_access_config(mode, public_url):
    """校验访问模式配置, 返回 (mode, 规范化 public_url)。
    只保留 direct: 必须填 https 公网地址 (localhost 本地测试
    允许 http)。校验不过 raise ValueError(明确原因)。"""
    mode = str(mode or "direct").strip().lower()
    if mode != "direct":
        raise ValueError("只保留 direct 公网直连")
    url = str(public_url or "").strip()
    if not url:
        raise ValueError("公网直连必须填写公网地址（https:// 开头）")
    if any(c.isspace() for c in url):
        raise ValueError("公网地址不能含空格")
    try:
        u = urlparse(url)
        port = u.port  # 端口写错在这里抛 ValueError
    except ValueError:
        raise ValueError("公网地址端口不对，请检查地址格式")
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host:
        raise ValueError("公网地址必须是完整地址，如 https://你的域名（或带高位端口）")
    if u.username or u.password:
        raise ValueError("公网地址不能带用户名/密码")
    if u.query or u.fragment:
        raise ValueError("公网地址不能带 ?查询串或 #锚点，只填协议+域名+端口（可带路径前缀）")
    is_local = host in ("localhost", "127.0.0.1", "::1")
    if u.scheme != "https" and not is_local:
        raise ValueError("公网直连地址必须用 https（只有 localhost 本地测试可用 http）")
    netloc = u.netloc
    path = (u.path or "").rstrip("/")
    return mode, f"{u.scheme}://{netloc}{path}"


def _new_admin_session():
    token = secrets.token_hex(32)
    _ADMIN_SESSIONS[token] = time.time()
    return token


def _sleep_interruptible(seconds, is_cancelled=None, slice_s=0.25):
    """可中断的 sleep：每 slice_s 检查一次 is_cancelled。
    被取消返回 True；睡满返回 False。is_cancelled 为 None 时就是
    普通 sleep（旧调用方行为不变）。与 pw_engine._sleep_interruptible
    同款（admin.py 不直接 import pw_engine，各放一份）。"""
    deadline = time.time() + seconds
    while True:
        if is_cancelled is not None and is_cancelled():
            return True
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        time.sleep(min(slice_s, remaining))


def _login_test_with_retry(test_account_fn, profile_dir, account_id,
                           retry_wait_s=60, is_cancelled=None):
    """登录收尾的测试（含一次重试）：先测一次（新账号放宽到“已登进
    应用就算有效”，见 pw_engine.test_login 的 allow_empty）；如果因
    “没能进入主对话”或页面服务报错（Something went wrong）失败，
    等 retry_wait_s 秒再测一次（可能是服务端暂时的 VM 故障或工作区
    尚未就绪，第一次页面还没恢复）。返回最后一次的结果。
    间隔 60 秒：服务端故障恢复是分钟级的事，20 秒基本等不到变化。
    角色分支之前调用，对纯加账号（不设身份）同样生效。
    is_cancelled 只给登录收尾用：用户点了取消时立刻中止（第一次
    测试里、60 秒间隔里、第二次测试里都检查），返回
    error="cancelled" 且不再重试；不传时行为不变。"""
    if is_cancelled is not None and is_cancelled():
        return {"ok": False, "error": "cancelled",
                "detail": "已取消登录验证"}
    test = test_account_fn(profile_dir, account_id, None, allow_empty=True,
                           is_cancelled=is_cancelled)
    if test.get("error") == "cancelled":
        return test
    if not test.get("ok") and ("没能进入主对话" in (test.get("detail") or "")
                               or "Something went wrong" in (test.get("detail") or "")):
        log.info("login finalize test failed (%s); retry once in %ss",
                 test.get("detail", ""), retry_wait_s)
        if _sleep_interruptible(retry_wait_s, is_cancelled):
            return {"ok": False, "error": "cancelled",
                    "detail": "已取消登录验证"}
        test = test_account_fn(profile_dir, account_id, None,
                               allow_empty=True,
                               is_cancelled=is_cancelled)
    return test


def _check_admin_session(authorization: str | None):
    """全部 /admin/api/* 接口的鉴权: Bearer session token。
    与 sender 的 key 鉴权完全分开, 后台登录不再用 PMO_SEND_KEY。"""
    now = time.time()
    for t in [t for t, ts in _ADMIN_SESSIONS.items()
              if now - ts > ADMIN_SESSION_TTL]:
        _ADMIN_SESSIONS.pop(t, None)
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[7:].strip()
    ts = _ADMIN_SESSIONS.get(token)
    if ts is None or now - ts > ADMIN_SESSION_TTL:
        _ADMIN_SESSIONS.pop(token, None)
        raise HTTPException(status_code=401, detail="bad session token")
    return token


_LEADER_CONFIG_KEYS = ("config_status", "config_detail", "package_version",
                       "config_updated_at", "confirmed_at")
_LEADER_CONFIG_LABELS = {"unconfigured": "未配置",
                         "install_dispatched": "安装单已派",
                         "configured": "已配置", "failed": "失败"}


def _leader_config_view(d):
    """领队配置状态视图 (与 owner get_leader_config_state 同口径):
    存量领队没有 config_status 字段时按未配置显示, 部署上线不自动
    发单, 等后台重派或换领队才触发。"""
    status = (d or {}).get("config_status")
    if status not in _LEADER_CONFIG_LABELS:
        status = "unconfigured"
    return {"config_status": status,
            "config_status_label": _LEADER_CONFIG_LABELS[status],
            "config_detail": (d or {}).get("config_detail") or "",
            "package_version": (d or {}).get("package_version") or "",
            "config_updated_at": (d or {}).get("config_updated_at"),
            "confirmed_at": (d or {}).get("confirmed_at")}


def _load_leader(list_all_accounts):
    """领队记录 {account_id|None, label, notes, config_*}。
    没文件时默认指到 label 为 muse 的账号 (现网主号); 没有则为空领队。"""
    d = _read_json_file(LEADER_FILE)
    aid = d.get("account_id")
    label = d.get("label")
    cfg = {k: d.get(k) for k in _LEADER_CONFIG_KEYS if k in d}
    if isinstance(aid, str) and aid:
        return {"account_id": aid,
                "label": label if isinstance(label, str) and label else aid,
                "notes": d.get("notes") if isinstance(d.get("notes"), str) else "",
                **cfg}
    if isinstance(label, str) and label:
        return {"account_id": None, "label": label, "notes": "", **cfg}
    for a in list_all_accounts():
        if a.get("label") == "muse":
            return {"account_id": a.get("id"), "label": "muse", "notes": ""}
    return {"account_id": None, "label": "领队", "notes": ""}


def _save_leader(d, reset_config=False):
    """写 leader.json。默认保留已有 config_* 状态 (改名字不洗掉配置
    状态); reset_config=True 时状态回到未配置 (换领队/清空时用),
    d 里显式给了 config_* 则以 d 为准。"""
    old = _read_json_file(LEADER_FILE)
    out = dict(d)
    for k in _LEADER_CONFIG_KEYS:
        if k in out:
            continue
        if reset_config:
            if k == "config_status":
                out[k] = "unconfigured"
            elif k == "config_detail":
                out[k] = ""
        elif k in old:
            out[k] = old[k]
    _atomic_write_json(LEADER_FILE, out)
    return out


# ------------------------------------------------------------------
# 技师 id 分配
# ------------------------------------------------------------------
def _next_worker_id(workers):
    """新技师的 id: 从 3 起最小的未用整数; 用完则回退随机 id。"""
    for i in range(3, 100):
        if str(i) not in workers:
            return str(i)
    return "w-" + secrets.token_hex(4)


# ------------------------------------------------------------------
# 后台路由注册
# ------------------------------------------------------------------
def register_admin(app, g):
    """把管理后台挂到 sender 的 FastAPI app 上。g 是 owner 模块的 globals。"""
    get_workers = g["get_workers"]
    save_workers_config = g["save_workers_config"]
    _normalize_proxy = g["_normalize_proxy"]
    _normalize_profile = g["_normalize_profile"]
    _run_curl_proxy_test = g["_run_curl_proxy_test"]
    _load_proxy_tests = g["_load_proxy_tests"]
    _save_proxy_tests = g["_save_proxy_tests"]
    CST = g["CST"]
    list_session_presence = g["list_session_presence"]
    PROFILES_ROOT = g["PROFILES_ROOT"]
    profile_dir_for_account = g["profile_dir_for_account"]
    get_send_key = g["get_send_key"]
    get_send_key_source = g["get_send_key_source"]
    rotate_send_key = g["rotate_send_key"]
    list_all_accounts = g["list_all_accounts"]
    load_session_for_worker = g["load_session_for_worker"]
    _load_accounts_file = g["_load_accounts_file"]
    _save_local_accounts = g["_save_local_accounts"]
    LOCAL_ACCOUNTS_FILE = g["LOCAL_ACCOUNTS_FILE"]
    MANAGER = g["MANAGER"]
    REPORTS = g["REPORTS"]
    _public_worker = g["_public_worker"]
    get_in_flight = g["get_in_flight"]
    _issue_onboard_token = g["_issue_onboard_token"]
    MAX_MESSAGE_LEN = g.get("MAX_MESSAGE_LEN", 20000)
    # 领队自动配置 (owner 侧实现; 缺了也不拖垮后台, 只是不自动派单)
    _issue_leader_token = g.get("_issue_leader_token")
    _set_leader_config_state = g.get("set_leader_config_state")
    _leader_package_info = g.get("leader_package_info")
    _build_leader_package = g.get("build_leader_package")

    # ---------- 访问模式 (只保留 direct 公网直连) ----------
    # 契约 (owner_send_service.py 实现): g["get_access_config"]() ->
    # {mode, public_url}; g["save_access_config"](mode, public_url);
    # g["effective_access"]() -> {mode, url, proxy, public_url}。
    # mode 恒为 direct、proxy 恒为空; 缺失时回退后台设置文件。
    def _normalize_access(mode, url, proxy, public_url):
        url = str(url or public_url or "").strip().rstrip("/")
        return {"mode": "direct", "url": url, "proxy": "",
                "public_url": str(public_url or url).strip().rstrip("/")}

    def _fallback_access_config():
        d = _read_json_file(SETTINGS_FILE)
        return {"mode": "direct",
                "public_url": str(d.get("access_public_url") or "")}

    def _get_access_config():
        fn = g.get("get_access_config")
        if callable(fn):
            try:
                cfg = fn() or {}
                return {"mode": "direct",
                        "public_url": str(cfg.get("public_url") or "")}
            except Exception as e:  # noqa: BLE001
                log.warning("get_access_config failed, fallback: %s", e)
        return _fallback_access_config()

    def _save_access_config(mode, public_url):
        fn = g.get("save_access_config")
        if callable(fn):
            fn("direct", public_url)
            return
        _save_settings({"access_mode": "direct",
                        "access_public_url": public_url})

    def _effective_access():
        """当前生效的访问方式: 恒为 direct 公网 HTTPS、无代理。"""
        fn = g.get("effective_access")
        if callable(fn):
            try:
                eff = fn() or {}
                return _normalize_access("direct", eff.get("url"), "",
                                         eff.get("public_url"))
            except Exception as e:  # noqa: BLE001
                log.warning("effective_access failed, fallback: %s", e)
        cfg = _get_access_config()
        return _normalize_access("direct", cfg["public_url"], "",
                                 cfg["public_url"])

    # 旧全局上传 key 已作废 (2026-12-15): 无全局 key 入口,
    # 只认每技师专属 key (owner issue/rotate, 只存哈希)。

    # ---------- 一次性入编口令 + 自动派安装单 ----------
    # 技师入编后后台自动把安装单发过去 (脚本 + 一次性口令都带上),
    # 技师收到自己装、自己凭口令取 key、自己测。领队/朋友不用再手动写安装单。
    # 后台伸不进技师的 VM, 唯一通道就是发消息; 自动派单就是全自动的上限。
    # 安装单里的脚本从文件读 (改脚本不用改代码); 发送地址和代理每次
    # 拼单时取 effective_access() (模式在后台设置里切, 不闭包写死)。
    WORKER_SCRIPTS_DIR = os.environ.get(
        "PMO_WORKER_SCRIPTS_DIR", "/work/worker-scripts")

    def _read_worker_script(name):
        """读常驻脚本模板 (文件不存在返回 None, 调用方处理, 不派残单)。"""
        p = os.path.join(WORKER_SCRIPTS_DIR, name)
        try:
            with open(p, encoding="utf-8") as f:
                return f.read()
        except Exception as e:  # noqa: BLE001
            log.warning("worker script unreadable (%s): %s", p, e)
            return None

    def _fill_script(text, label, access=None):
        """把脚本模板里的占位换成 direct 公网地址。脚本模板
        PROXY 恒为空 (公网 HTTPS 直连, 出口代理走 proxy.env)。"""
        if not text:
            return text
        eff = access or _effective_access()
        out = text.replace("__WORKER_LABEL__", label)
        if eff["url"]:
            out = out.replace("__MUSEHUB_URL__", eff["url"])
        return out

    def _compose_install_message(label, token):
        """拼安装单全文 (自然口吻, 带口令、三个脚本、常驻方法、自测)。
        脚本从文件读; 读不到脚本返回 None (不派残单)。
        常驻按 1号技师标准: 系统级 systemd + pmo-peek.sh 每 5 秒自检重装,
        unit 原件放 ~/.musehub/; 不用 systemd user 服务或 cron。
        口令只出现在消息里 (发给技师本人), 不记日志。"""
        reportd = _read_worker_script("musehub-reportd.sh")
        uploadd = _read_worker_script("musehub-uploadd.sh")
        peek = _read_worker_script("pmo-peek.sh")
        if not reportd or not uploadd or not peek:
            return None
        eff = _effective_access()
        reportd = _fill_script(reportd, label, eff)
        uploadd = _fill_script(uploadd, label, eff)
        peek = _fill_script(peek, label, eff)
        sender = eff["url"] or "https://<你的公网地址>"
        curl_onboard = (
            f"   curl -s -X POST \"{sender}/onboard\" -H 'Content-Type: application/json' -d '{{\"token\": \"<口令>\"}}'")
        lines = [
            "装两个常驻脚本，以后回单和传文件不用你手动调接口了，脚本自动推、自动传。"
            "",
            "1. 先凭一次性口令取上传 key（10 分钟有效、用一次作废）：",
            f"   口令：{token}",
            "   取 key 的命令（把 <口令> 换成上面那个口令）：",
            curl_onboard,
            "   把返回里的 upload_key 存到 ~/.musehub/upload-key.txt，权限 600。不要把 key 发在对话里。",
            "2. 建目录：mkdir -p ~/.musehub/report-queue/done ~/.musehub/report-queue/failed ~/.musehub/outbox/done ~/.musehub/outbox/failed",
            "   再把当前环境出口代理写进 ~/.musehub/proxy.env（不要打印内容），权限 600；"
            "脚本里 PROXY 保持为空，不要手工填任何代理；脚本每次请求现读 proxy.env，凭证轮换不用重启服务：",
            "   if [ -n \"$HTTPS_PROXY\" ]; then printf 'HTTPS_PROXY=%s\\nHTTP_PROXY=%s\\n' \"$HTTPS_PROXY\" \"${HTTP_PROXY:-$HTTPS_PROXY}\" > ~/.musehub/proxy.env; chmod 600 ~/.musehub/proxy.env; fi",
            "",
            "【脚本 1：常驻推回单】",
            reportd.rstrip(),
            "",
            "【脚本 2：常驻传文件】",
            uploadd.rstrip(),
            "",
            "【常驻】按 1号技师实测的标准装（系统级 systemd + 自检重装，不要用 user 服务或 cron）：",
            "  这台 VM 的 /etc 是临时的，换机就清掉，装在 /etc/systemd/system/ 的 unit 会丢；家目录是持久的，换机不丢。",
            "  所以 unit 原件和自检脚本都放家目录，靠自检每 5 秒查一次、丢了就重装、死了就拉起。",
            "  注意：不要用 systemctl --user，这台 VM 没有 logind/dbus，--user 连不上 bus；也不要用 cron @reboot。",
            "",
            "  1) 把下面两个 unit 原件存到 ~/.musehub/musehub-report.service 和 ~/.musehub/musehub-upload.service：",
            "     （把 /home/<你的家目录> 换成你自己的家目录路径；ExecStart 必须用绝对路径；Environment=HOME=家目录必须写，",
            "      因为系统服务以 root 运行，脚本里用 $HOME 找队列和 key，不设就会找错地方。）",
            "     musehub-report.service：",
            "     [Unit]",
            "     Description=musehub report pusher",
            "     After=network-online.target",
            "     Wants=network-online.target",
            "     [Service]",
            "     Type=simple",
            "     ExecStart=/bin/bash /home/<你的家目录>/.musehub/musehub-reportd.sh",
            "     WorkingDirectory=/home/<你的家目录>/.musehub",
            "     Environment=HOME=/home/<你的家目录>",
            "     EnvironmentFile=-/home/<你的家目录>/.musehub/proxy.env",
            "     Restart=always",
            "     RestartSec=5",
            "     [Install]",
            "     WantedBy=default.target",
            "     musehub-upload.service：同上，只改两处：Description=musehub file uploader，",
            "     ExecStart=/bin/bash /home/<你的家目录>/.musehub/musehub-uploadd.sh。",
            "",
            "  2) 把 unit 装到 /etc 并启动：",
            "     cp ~/.musehub/musehub-report.service /etc/systemd/system/",
            "     cp ~/.musehub/musehub-upload.service /etc/systemd/system/",
            "     systemctl daemon-reload",
            "     systemctl enable musehub-report musehub-upload",
            "     systemctl start musehub-report musehub-upload",
            "     systemctl status musehub-report musehub-upload   # 确认都是 active (running)",
            "",
            "【脚本 3：自检重装 pmo-peek.sh】",
            peek.rstrip(),
            "",
            "  把它存到 ~/hooks/scripts/pmo-peek.sh，再建一个每 5 秒跑一次的 hook：",
            "  script_path=~/hooks/scripts/pmo-peek.sh，poll_interval_secs=5，enabled=true。",
            "  自检健康时静默、不唤醒；unit 丢了就从 ~/.musehub/ 原件重装、服务没活就拉起。",
            "  验证自检管用：systemctl stop musehub-report，等 6 秒，systemctl status musehub-report 应该自己又 active 了。",
            "",
            "【以后干活的新流程】",
            "  你在对话里回我的每句话，顺手往 ~/.musehub/report-queue/ 里写一条回单 JSON，把你说的话原样写进去，code 栏固定写“回复”就行，不用再抄暗号了。",
            "  回话只写一句简短自然话；有文件就直接附在对话里，NAS 那边照常传，机械细节别写进回话里。",
            "  文件单：先写回单 JSON（带 file）到队里列，再把文件 + 同名 .json 说明移到 ~/.musehub/outbox/，脚本自动传、传完再推一条“已传完”回单。",
            "  不用再手动调 /report、/upload，也不用在对话里说“传完了”。",
            "",
            "【装完自测】两个脚本都启动后，写一个测试文件验证整条链路：",
            "  echo ok > /tmp/resident-test.txt，",
            "  写回单 JSON 到队里列（result 写“测试”，file 写 resident-test.txt；code 栏如需填就固定写“回复”），",
            "  再把 resident-test.txt + 同名 .json 说明移到 outbox，",
            "  等脚本传完、推了“已传完”回单，在对话里回我一声结果。",
        ]
        return "\n".join(lines)

    # 可重试的发送失败: 新号工作区时好时坏, 主对话一时打不开
    # (not_in_main_chat body_len=30) 过几分钟就好, 值得隔段时间再试。
    # 代理坏/会话过期重试也没用, 直接失败。
    _INSTALL_RETRYABLE = ("not_in_main_chat", "busy", "send_failed")
    _INSTALL_RETRY_DELAYS = (0, 60, 180, 300)  # 秒; 每次重试换新口令

    def _dispatch_install_task(wid, label):
        """给刚入编的技师派安装单 (后台线程, 不挡 HTTP 返回)。
        生成一次性口令、拼安装单、经 MANAGER.send 发过去。
        新号主对话可能一时打不开 (工作区时好时坏), 失败时隔段时间
        再试, 最多 4 次 (约 9 分钟); 每次重试换新口令。
        返回 (token, dispatched): dispatched 只表示已触发派单,
        实际发送结果记日志 (多次重试都失败时领队可用 send-install 重派)。
        口令不记日志。"""
        token = _issue_onboard_token(wid, label)
        message = _compose_install_message(label, token)
        if not message:
            log.warning("install task not composed for %s: worker scripts unreadable",
                        label)
            return token, False
        if len(message) > MAX_MESSAGE_LEN:
            log.warning("install task too long for %s (%d chars)",
                        label, len(message))
            return token, False

        def _run():
            for attempt, wait in enumerate(_INSTALL_RETRY_DELAYS, start=1):
                if wait:
                    time.sleep(wait)
                # 每次重试换新口令 (10 分钟有效), 技师凭任一
                # 收到的口令都能取 key; 失败的尝试消息根本没发出去。
                token_i = token if attempt == 1 else _issue_onboard_token(wid, label)
                message_i = message if attempt == 1 else _compose_install_message(
                    label, token_i)
                if not message_i:
                    log.warning("install task not composed for %s on retry %d",
                                label, attempt)
                    return
                try:
                    out = MANAGER.send(wid, message_i)
                except Exception as e:  # noqa: BLE001
                    log.warning("install task send error for %s (attempt %d): %s",
                                label, attempt, e)
                    continue
                if out.get("ok"):
                    log.info("install task sent to %s (verified=%s, attempt=%d)",
                             label, out.get("verified"), attempt)
                    return
                err = out.get("error") or ""
                detail = out.get("detail") or err
                if err not in _INSTALL_RETRYABLE:
                    log.warning("install task send failed for %s: %s (no retry)",
                                label, detail)
                    return
                log.warning("install task send failed for %s (attempt %d/%d): %s",
                            label, attempt, len(_INSTALL_RETRY_DELAYS), detail)
            log.warning("install task send failed for %s after %d attempts",
                        label, len(_INSTALL_RETRY_DELAYS))

        threading.Thread(target=_run, daemon=True).start()
        return token, True

    # ---------- 领队自动配置: 自动派领队安装单 ----------
    # 添加/设为领队后像技师入编一样自动派安装单。送达方式 (与领队包
    # 约定对齐): 安装单带最小拉取指令, 领队先凭一次性口令 (header
    # X-Leader-Code, 只校验不核销) 下载配置包 zip 并核 SHA256, 解压后
    # 运行包内 install.py, 它再凭同一口令 POST /leader/bootstrap
    # 兑换 send key/名册并确认。存量领队不触发 (无启动时派单)。
    # 不含天上人间。发送 key 不进安装单文本。
    _leader_dispatch_inflight = set()
    _leader_dispatch_lock = threading.Lock()

    def _compose_leader_install_message(label, token, pkg_sha256="",
                                        pkg_version=""):
        """拼领队安装单全文: 透明说明装什么、装到哪、口令怎么用、
        装完怎么确认。无暗号、不冒充; 口令只出现在消息里, 不记日志。"""
        eff = _effective_access()
        sender = eff["url"] or "https://<你的公网地址>"
        curl_pkg = (
            f"   curl -s \"{sender}/leader/package\" -H \"X-Leader-Code: <口令>\" -o /tmp/musehub-leader-package.zip")
        install_cmd = (
            f"   python3 ~/workspace/pmo/leader-package-src/install.py --musehub-url {sender} --code=<口令>")
        sha_line = (f"   配置包 SHA256 应为 {pkg_sha256}"
                    + (f"（版本 {pkg_version}）" if pkg_version else "")
                    + "，下载后核对，不一致就停下别装，告诉我重派。"
                    if pkg_sha256 else
                    "   下载后 sha256sum 核对，并与 install.py 兑换回的包信息对照。")
        lines = [
            "你来当领队，负责给技师派活、收回单、交付文件。先把领队配置装好，这是自动配置的安装单。",
            "",
            "【装什么、装到哪】",
            "领队配置包：账本、派单规则、回单监听与超时唤醒两个 hook、取文件核对工具，装到你 workspace 的 pmo 目录。默认不装任何 dashboard 同步，不用管天上人间。",
            "",
            "【一次性口令】",
            f"口令：{token}",
            "30 分钟有效、只能兑换一次、绑定你的领队账号。发送 key 不在这条消息里，install.py 凭口令兑换时才拿到；不要把口令和 key 发回对话、写进汇报或文件。",
            "",
            "【第一步：拉配置包】（把 <口令> 换成上面的口令）",
            curl_pkg,
            sha_line,
            "   sha256sum /tmp/musehub-leader-package.zip",
            "   mkdir -p ~/workspace/pmo/leader-package-src && unzip -o /tmp/musehub-leader-package.zip -d ~/workspace/pmo/leader-package-src",
            "",
            "【第二步：运行安装器】",
            install_cmd,
            "它会凭口令换回配置和 send key（名册只有技师 ID 和名字），落文件、做健康检查并回传确认，后台领队状态会变成「已配置」。",
            "",
            "【装完】按包里 README 把两个 hook 注册启用，再读一遍装好的 dispatch-rules.md，之后派单收单都按那份规则来：派单一句短自然话、不带暗号；回单按人匹配；文件先汇报、传完再取；超时先唤醒再重派。",
            "如果 install.py 报错，把报错原样告诉我，不要自己改配置或密钥文件，也不要把口令和 send key 发出来。口令过期也别反复试，在后台点「重派领队安装单」会发新口令（旧口令作废，以最新一条安装单为准）。",
        ]
        return "\n".join(lines)

    def _dispatch_leader_install_task(account_id, label, force=False):
        """给领队派安装单 (后台线程, 不挡 HTTP 返回)。
        与技师安装单同款重试: 最多 4 次, 每次换新口令。
        返回 {"dispatched": bool, "reason": str}。
        状态: 触发即 install_dispatched(派送中) -> 送达仍
        install_dispatched(等兑换确认) / 多次失败或包缺失 failed。
        已配置且非 force 不重派; 同账号派送中不重复触发。"""
        if not account_id:
            return {"dispatched": False, "reason": "no_account"}
        if _issue_leader_token is None or _set_leader_config_state is None:
            log.warning("leader install dispatch unavailable: "
                        "owner helpers missing")
            return {"dispatched": False, "reason": "unavailable"}
        leader = _load_leader(list_all_accounts)
        if leader.get("account_id") != account_id:
            return {"dispatched": False, "reason": "not_leader"}
        # 存量领队可能只有账号文件里的默认指向、还没有 leader.json;
        # 派单前先把领队记录落盘 (保留 config_* 状态), 否则状态写入
        # 会因记录不存在被拒, 领队 bootstrap/confirm 也对不上账号。
        _save_leader({"account_id": account_id, "label": label,
                      "notes": leader.get("notes") or ""})
        if not force and _leader_config_view(leader)["config_status"] \
                == "configured":
            return {"dispatched": False, "reason": "already_configured"}
        pkg_sha256, pkg_version = "", ""
        if _build_leader_package is not None:
            try:
                pkg = _build_leader_package()
                pkg_sha256, pkg_version = pkg["sha256"], pkg["version"]
            except Exception as e:  # noqa: BLE001
                _set_leader_config_state(
                    "failed", f"领队配置包不可用: {e}",
                    account_id=account_id)
                log.warning("leader install not dispatched for %s: %s",
                            label, e)
                return {"dispatched": False, "reason": "package_missing"}
        with _leader_dispatch_lock:
            if account_id in _leader_dispatch_inflight:
                return {"dispatched": False,
                        "reason": "already_dispatching"}
            _leader_dispatch_inflight.add(account_id)
        _set_leader_config_state("install_dispatched", "安装单派送中",
                                 account_id=account_id)

        def _run():
            try:
                for attempt, wait in enumerate(_INSTALL_RETRY_DELAYS, start=1):
                    if wait:
                        time.sleep(wait)
                    # 每次重试换新口令; 旧口令签发时即作废。
                    token = _issue_leader_token(account_id, label)
                    message = _compose_leader_install_message(
                        label, token, pkg_sha256, pkg_version)
                    if len(message) > MAX_MESSAGE_LEN:
                        log.warning("leader install task too long for %s "
                                    "(%d chars)", label, len(message))
                        _set_leader_config_state(
                            "failed", "领队安装单过长, 未派送",
                            account_id=account_id)
                        return
                    try:
                        out = MANAGER.send_to_leader(account_id, label,
                                                     message)
                    except Exception as e:  # noqa: BLE001
                        log.warning("leader install send error for %s "
                                    "(attempt %d): %s", label, attempt, e)
                        continue
                    if out.get("ok"):
                        _set_leader_config_state(
                            "install_dispatched",
                            "安装单已送达, 等领队兑换口令并确认",
                            account_id=account_id)
                        log.info("leader install task sent to %s "
                                 "(verified=%s, attempt=%d)",
                                 label, out.get("verified"), attempt)
                        return
                    err = out.get("error") or ""
                    detail = out.get("detail") or err
                    if err not in _INSTALL_RETRYABLE:
                        _set_leader_config_state(
                            "failed", f"安装单派送失败: {detail}",
                            account_id=account_id)
                        log.warning("leader install send failed for %s: %s "
                                    "(no retry)", label, detail)
                        return
                    log.warning("leader install send failed for %s "
                                "(attempt %d/%d): %s",
                                label, attempt,
                                len(_INSTALL_RETRY_DELAYS), detail)
                _set_leader_config_state(
                    "failed",
                    f"安装单派送失败 (重试 {len(_INSTALL_RETRY_DELAYS)} 次)",
                    account_id=account_id)
                log.warning("leader install send failed for %s after %d "
                            "attempts", label, len(_INSTALL_RETRY_DELAYS))
            finally:
                with _leader_dispatch_lock:
                    _leader_dispatch_inflight.discard(account_id)

        threading.Thread(target=_run, daemon=True).start()
        return {"dispatched": True, "reason": "dispatched"}

    def _compute_status(wid, session_present):
        """技师状态自动算, 不让手动改:
        联系不上 (session 缺失) = 离线; 在途有单 = 工作中;
        没单且能联系上 = 待命。Komari 离线 sender 侧查不到,
        以 session 为准 (能打开对话发消息就是能联系上)。"""
        if not session_present:
            return "离线"
        if get_in_flight().get(wid, 0) > 0:
            return "工作中"
        return "待命"

    # ---------- 小工具 ----------
    def _account_map():
        """{account_id: account} (去重后的全部账号)。"""
        return {a["id"]: a for a in list_all_accounts() if a.get("id")}

    def _worker_links():
        """账号 -> 技师的关联: {account_id: worker_id}。
        按 account_id 关联; 没有 account_id 的旧配置按 label 关联。"""
        links = {}
        for wid, cfg in get_workers().items():
            aid = cfg.get("account_id")
            if aid:
                links[aid] = wid
                continue
            for a in list_all_accounts():
                if a.get("label") == cfg.get("label"):
                    links[a["id"]] = wid
                    break
        return links

    def _admin_worker(wid, cfg, tests=None, session_present=None):
        """给后台用的单个技师 (代理密码不返回原文, 只给 has_password;
        上传 key 只给打码/状态, 哈希与明文都不出服务端)。
        只认专属 key: cfg 有 upload_key_hash 显示专属已设置;
        旧明文 upload_key 显示打码 (worker-legacy); 都没有就是
        none (旧全局 key 已作废)。
        状态是算出来的 (工作中/待命/离线), 不是 workers.json 里存的
        那个, 后台不让手动改。"""
        pub = _public_worker(wid, cfg, tests)
        pub.pop("upload_key", None)
        pub.pop("upload_key_hash", None)
        proxy = pub.get("proxy")
        if isinstance(proxy, dict):
            pub["proxy"] = {"server": proxy.get("server"),
                            "username": proxy.get("username") or "",
                            "has_password": bool(proxy.get("password"))}
        cfg = cfg or {}
        if isinstance(cfg.get("upload_key_hash"), str) \
                and cfg["upload_key_hash"].strip():
            pub["upload_key_scope"] = "worker"
            pub["upload_key_masked"] = "专属已设置"
            pub["has_upload_key"] = True
        elif isinstance(cfg.get("upload_key"), str) \
                and cfg["upload_key"].strip():
            pub["upload_key_scope"] = "worker-legacy"
            pub["upload_key_masked"] = _mask_key(cfg["upload_key"].strip())
            pub["has_upload_key"] = True
        else:
            pub["upload_key_scope"] = "none"
            pub["upload_key_masked"] = "未设置"
            pub["has_upload_key"] = False
        pub["account_id"] = cfg.get("account_id") or ""
        if session_present is None:
            presence = list_session_presence()
            p = presence.get(wid, {}) if isinstance(presence, dict) else {}
            session_present = bool(p.get("present"))
        pub["session_present"] = session_present
        pub["status"] = _compute_status(wid, session_present)
        pub["in_flight"] = get_in_flight().get(wid, 0)
        return pub

    def _accounts_view():
        """账号列表 (不含 cookie): 每项带入编状态与角色。"""
        leader = _load_leader(list_all_accounts)
        links = _worker_links()
        out = []
        for a in list_all_accounts():
            role = None
            wid = None
            if leader.get("account_id") and a.get("id") == leader["account_id"]:
                role = "leader"
            elif a.get("id") in links:
                role = "worker"
                wid = links[a["id"]]
            out.append({"id": a.get("id"), "label": a.get("label"),
                        "source": a.get("source"),
                        "enabled": bool(a.get("enabled", True)),
                        "onboarded": role is not None,
                        "role": role, "worker_id": wid})
        return out

    def _leader_view():
        leader = _load_leader(list_all_accounts)
        acc = _account_map().get(leader.get("account_id") or "")
        pkg = {"available": False, "version": "", "detail": ""}
        if _leader_package_info is not None:
            try:
                pkg = _leader_package_info()
            except Exception:  # noqa: BLE001
                pass
        return {"account_id": leader.get("account_id"),
                "label": leader.get("label"),
                "notes": leader.get("notes") or "",
                "account": ({"id": acc.get("id"), "label": acc.get("label"),
                             "source": acc.get("source"),
                             "enabled": bool(acc.get("enabled", True))}
                            if acc else None),
                "send_key_masked": _mask_key(get_send_key()),
                "send_key_source": get_send_key_source(),
                **_leader_config_view(leader),
                "package_available": bool(pkg.get("available")),
                "package_info_version": pkg.get("version") or "",
                "package_detail": pkg.get("detail") or "",
                "can_send_install": bool(acc),
                "send_install_hint": ("" if acc else
                    "领队未关联账号: 先点「更换领队」选已导入账号, "
                    "或在下方用网页登录添加领队账号 (添加后自动派单), "
                    "关联后点「重派领队安装单」即可派送")}

    # ---------- 内嵌网页登录 (替代已删掉的 cookie 导入) ----------
    # 一次只允许一个登录会话 (领队后台登录 / 朋友一次性链接登录，
    # 共用这一个名额)。浏览器是 login_session.py 里临时起的
    # Chromium (复用 pw_engine.PlaywrightSender._launch，登录用小视口
    # 1280x860，派单仍用默认 1440x2400)，按需起、用完即关，平时零开销；
    # 登录成功以 profile 里出现 hatch_sess 为准，成功后由 _login_finalize
    # 跑现成的 MANAGER.test_account 验证、写账号、入编
    # (和原来导入账号走同一条路，只是登录态从浏览器里直接取，
    # 不再让人粘 cookie)。验证对新账号放宽：主对话暂无历史也算登录有效
    # （allow_empty），失败且是“没能进入主对话”或服务报错时等 60 秒重试一次；
    # 这在角色分支之前跑，纯加账号（不设身份）同样生效。朋友链接的口令
    # 单独存一份表 (和取上传 key 用的入编口令分开)：10 分钟有效、用一次
    # 作废；再生成新链接时旧的没用过的自动作废（朋友正用着的那条除外），
    # 也可以在后台点“撤销未使用的链接”手动作废，不用等过期。密码框本身
    # 是掩码显示；浏览器跑在领队 NAS 上，信任基础与派单会话相同。
    LOGIN_TOKENS_FILE = os.environ.get(
        "PMO_LOGIN_TOKENS_FILE", "/svcdata/login-tokens.json")
    LOGIN_TOKEN_TTL_S = 600  # 10 分钟
    _login_tokens_lock = threading.Lock()

    def _login_token_hash(token):
        return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

    def _load_login_tokens():
        """读一次性登录链接表: {sha256(token): {label, role,
        worker_label, created_at, expires_at, used}}。
        口令明文不落盘、不记日志; 旧版明文键条目兼容读, 用一次后删
        (见 friend_login_start)。读不到/坏了返回 {}。"""
        try:
            with open(LOGIN_TOKENS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _save_login_tokens(tokens):
        """原子写口令表 (600 权限)。"""
        with _login_tokens_lock:
            _atomic_write_json(LOGIN_TOKENS_FILE, tokens)

    def _pending_login_tokens(tokens, now):
        """还没用过、还没过期的一次性登录链接 [(存储键, rec)]。
        存储键是 sha256(口令) (旧条目可能是明文键)。"""
        return [(t, r) for t, r in tokens.items()
                if not r.get("used") and now <= r.get("expires_at", 0)]

    def _running_login_token():
        """正绑在进行中朋友登录会话上的口令（没有返回 None）。
        这条链接正在用，生成新链接 / 撤销时都不能作废它。"""
        cur = _login_manager.current_full()
        if cur is not None and cur.kind == "friend":
            return cur.token
        return None

    def _login_token_key_matches(key, token):
        """存储键是否对应这个口令 (哈希键或旧明文键)。"""
        if not token:
            return False
        return hmac.compare_digest(str(key), _login_token_hash(token)) \
            or hmac.compare_digest(str(key), str(token))

    def _find_login_token(tokens, token):
        """按口令找条目, 返回 (存储键, rec, 是否旧明文键)。"""
        h = _login_token_hash(token)
        if h in tokens:
            return h, tokens[h], False
        if token and token in tokens:
            return token, tokens[token], True
        return None, None, False

    def _validate_login_form(body):
        """领队登录 / 生成朋友链接共用的表单校验：标签、身份、技师名。
        校验不过直接报 400；通过返回 (label, role, worker_label)。"""
        label = str(body.get("label", "")).strip()
        role = str(body.get("role", "worker")).strip()
        worker_label = str(body.get("worker_label", "")).strip() or label
        if not label or len(label) > 50:
            raise HTTPException(
                status_code=400, detail="账号标签不能为空且不超过 50 字")
        if role not in ("worker", "leader", "none"):
            raise HTTPException(
                status_code=400, detail="role 必须是 worker/leader/none")
        if label in {a["label"] for a in list_all_accounts()}:
            raise HTTPException(
                status_code=400, detail=f"账号标签已存在: {label}")
        if role == "worker":
            if len(worker_label) > 50:
                raise HTTPException(
                    status_code=400, detail="技师名字不超过 50 字")
            if any(c["label"] == worker_label
                   for c in get_workers().values()):
                raise HTTPException(
                    status_code=400, detail=f"技师名字已存在: {worker_label}")
        return label, role, worker_label

    def _login_finalize(session):
        """登录浏览器已完全关闭后调用 (登录会话的工作线程里)：
        跑现成的 MANAGER.test_account 验证，通过才写账号记录、入编；
        不过的不存账号 (profile 目录由 login_session 删掉)。
        返回 (ok, detail, result|None)。"""
        label, role, worker_label = (session.label, session.role,
                                     session.worker_label)
        if label in {a["label"] for a in list_all_accounts()}:
            return False, f"账号标签已存在: {label}", None
        if role == "worker" and any(
                c["label"] == worker_label
                for c in get_workers().values()):
            return False, f"技师名字已存在: {worker_label}", None
        # 测试跑在角色分支之前：纯加账号（不设身份）同样走放宽测试，
        # 新账号主对话暂无历史也能保存；失败且是“没能进入主对话”或
        # 服务报错时等 60 秒重试一次（服务端暂时的 VM 故障或工作区
        # 尚未就绪，不是账号本身的问题）。
        # 取消一路传进去：用户在验证中点了取消，测试立刻中止，
        # 这里返回带 cancelled 标记的三元组，login_session 收到后把
        # 会话置 cancelled 并清理临时 profile、释放会话（新登录不再 409）。
        test = _login_test_with_retry(MANAGER.test_account,
                                      session.profile_dir,
                                      session.account_id,
                                      is_cancelled=lambda: session.cancel_requested)
        if test.get("error") == "cancelled":
            return False, "已取消", {"cancelled": True}
        if not test.get("ok"):
            return False, ("登录测试未通过，账号未保存："
                           + test.get("detail", "")), None
        # 测试刚通过、还没落盘的瞬间用户点了取消：也不存，当取消处理。
        if session.cancel_requested:
            return False, "已取消", {"cancelled": True}
        ok_detail = ("已保存，登录测试通过（新账号，主对话暂无历史）"
                     if "暂无历史" in (test.get("detail") or "")
                     else "已保存，登录测试通过")
        accs = _load_accounts_file(LOCAL_ACCOUNTS_FILE)
        accs.append({"id": session.account_id, "label": label,
                     "profile": session.account_id, "enabled": True})
        _save_local_accounts(accs)
        worker = None
        install = None
        if role == "worker":
            workers = get_workers()
            wid = _next_worker_id(workers)
            workers[wid] = {"label": worker_label, "proxy": None,
                            "account_id": session.account_id,
                            "personality": "", "position": "",
                            "responsibilities": "", "status": "待命",
                            "notes": ""}
            save_workers_config(workers)
            worker = _admin_worker(wid, workers[wid])
            _token, dispatched = _dispatch_install_task(
                wid, worker_label)
            install = {"dispatched": dispatched}
        elif role == "leader":
            _save_leader({"account_id": session.account_id,
                          "label": label, "notes": ""},
                         reset_config=True)
            install = _dispatch_leader_install_task(
                session.account_id, label)
        return True, ok_detail, {
            "account": {"id": session.account_id, "label": label,
                        "source": "musehub", "enabled": True,
                        "onboarded": role in ("worker", "leader"),
                        "role": role if role != "none" else None,
                        "worker_id": worker["id"] if worker else None},
            "worker": worker, "install": install}

    def _refund_login_token(session):
        """浏览器起不来时退还朋友口令（同一条链接可再点一次）。
        只在启动失败时调用；登录中途失败不退（口令已用过）。
        旧明文条目用掉时已删, 退还时按哈希键重建, 明文不再落盘。"""
        token = getattr(session, "token", None)
        if not token:
            return
        tokens = _load_login_tokens()
        key, rec, _legacy = _find_login_token(tokens, token)
        if rec is not None:
            if rec.get("used"):
                rec["used"] = False
                _save_login_tokens(tokens)
            return
        now = time.time()
        tokens[_login_token_hash(token)] = {
            "label": getattr(session, "label", ""),
            "role": getattr(session, "role", "none"),
            "worker_label": getattr(session, "worker_label", ""),
            "created_at": now, "expires_at": now + LOGIN_TOKEN_TTL_S,
            "used": False}
        _save_login_tokens(tokens)

    _login_manager = LoginSessionManager(
        PROFILES_ROOT, on_logged_in=_login_finalize,
        on_start_failed=_refund_login_token)

    # ---------- 页面 ----------
    # 后台挂在根路径: 浏览器访问 http://IP:18611 直接打开后台登录页,
    # 不用再加 /admin。GET / 按 Accept 头区分: 要 HTML 的给后台页,
    # 要 JSON 的 (API 客户端、curl 默认) 走原来的服务信息接口,
    # 不把现有的 / 接口弄坏。/admin 留着, 跳转到根路径, 以前记的
    # 地址打不开的问题就没了。
    async def _root_admin_middleware(request, call_next):
        path = request.url.path
        # 强制改默认口令: 已登录但仍是默认口令时, 除改密/退出/
        # status/access GET 外的 /admin/api/* 一律 403。登录本身
        # 不拦; 没登录/会话无效的不在这里拦, 交给各接口报 401。
        if path.startswith("/admin/api/") and path not in (
                "/admin/api/login", "/admin/api/logout",
                "/admin/api/change-credentials") and not (
                request.method == "GET" and path in (
                    "/admin/api/status", "/admin/api/access")):
            auth = request.headers.get("authorization", "")
            tok = auth[7:].strip() if auth.startswith("Bearer ") else ""
            ts = _ADMIN_SESSIONS.get(tok)
            if ts is not None and time.time() - ts <= ADMIN_SESSION_TTL \
                    and _must_change_password():
                return JSONResponse(status_code=403, content={
                    "detail": "当前仍是默认口令，请先在设置里改掉后台密码"
                              "（10–64 字）再继续",
                    "must_change_password": True})
        if path == "/admin":
            return RedirectResponse(url="/", status_code=302)
        if path == "/" and request.method == "GET":
            accept = request.headers.get("accept", "")
            if "text/html" in accept.lower():
                return HTMLResponse(ADMIN_HTML)
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=_root_admin_middleware)

    @app.get("/admin", include_in_schema=False)
    def admin_page():
        # 中间件已把 /admin 跳转到根路径, 这里只是兜底。
        return HTMLResponse(ADMIN_HTML)

    # ---------- 登录 (用户名+密码, 不用发送 key 登录) ----------
    @app.post("/admin/api/login")
    def admin_login(body: dict):
        """后台登录: {username, password}, 对了发 session token。
        这个口本身不用鉴权 (它就是鉴权入口)。"""
        username = str(body.get("username", "")).strip()
        password = body.get("password", "")
        if not isinstance(password, str):
            password = ""
        if not _verify_admin(username, password):
            raise HTTPException(status_code=401, detail="用户名或密码不对")
        token = _new_admin_session()
        return {"ok": True, "token": token, "username": username,
                "must_change_password": _must_change_password()}

    @app.post("/admin/api/logout")
    def admin_logout(authorization: str | None = Header(default=None)):
        token = (authorization or "")[7:].strip() if authorization else ""
        _ADMIN_SESSIONS.pop(token, None)
        return {"ok": True}

    @app.post("/admin/api/change-credentials")
    def admin_change_credentials(
            body: dict,
            authorization: str | None = Header(default=None)):
        """改后台登录的用户名和密码 (两个都能改): 须先输当前密码确认身份。
        新用户名/新密码留空表示不改那一项; 至少改一项。仍是默认口令时
        必须设新密码。新密码 10–64 字、不能是默认口令、不能与用户名相同。
        改完立即生效, 下次登录用新的; 已登录的会话继续有效到过期。"""
        _check_admin_session(authorization)
        current = body.get("current_password", "")
        new_user = body.get("new_username", "")
        new_pass = body.get("new_password", "")
        if not isinstance(current, str):
            current = ""
        if not _verify_password(current, _ensure_admin_password()):
            raise HTTPException(status_code=401, detail="当前密码不对")
        if new_user is not None and not isinstance(new_user, str):
            raise HTTPException(status_code=400, detail="新用户名格式不对")
        if new_pass is not None and not isinstance(new_pass, str):
            raise HTTPException(status_code=400, detail="新密码格式不对")
        must_change = _must_change_password()
        if must_change and not new_pass:
            raise HTTPException(
                status_code=400,
                detail="当前仍是默认口令，必须设置新密码（10–64 字）")
        patch = {}
        effective_user = _get_admin_username()
        if isinstance(new_user, str) and new_user.strip():
            new_user = new_user.strip()
            if len(new_user) > 32:
                raise HTTPException(
                    status_code=400, detail="用户名不超过 32 字")
            patch["admin_username"] = new_user
            effective_user = new_user
        if isinstance(new_pass, str) and new_pass:
            if len(new_pass) < 10 or len(new_pass) > 64:
                raise HTTPException(
                    status_code=400, detail="新密码 10–64 字")
            if new_pass == DEFAULT_ADMIN_PASS:
                raise HTTPException(
                    status_code=400, detail="新密码不能是默认口令")
            if new_pass == effective_user:
                raise HTTPException(
                    status_code=400, detail="新密码不能与用户名相同")
            patch["admin_password_hash"] = _hash_password(new_pass)
            patch["must_change_password"] = False
        if not patch:
            raise HTTPException(
                status_code=400, detail="新用户名和新密码至少改一项")
        _save_settings(patch)
        return {"ok": True, "username": _get_admin_username(),
                "must_change_password": _must_change_password()}

    # ---------- 状态 / 设置 ----------
    @app.get("/admin/api/status")
    def admin_status(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        snap = MANAGER.snapshot()
        workers = get_workers()
        accounts = _accounts_view()
        if snap["browser_up"]:
            status = "ok"
        elif snap["browser_started_at"] is None and snap["browser_restarts"] == 0:
            status = "starting"
        else:
            status = "down"
        return {"ok": True, "service": "pmo-owner-dispatch",
                "version": "2.3", "status": status,
                "uptime_s": round(time.time() - MANAGER.started_at, 1),
                "browser": {"up": snap["browser_up"],
                            "restarts": snap["browser_restarts"],
                            "cdp_ok": MANAGER.cdp_ok()},
                "sends": {"total": snap["sends_total"],
                          "ok": snap["sends_ok"],
                          "last_at": snap["last_send_at"],
                          "last_worker": snap["last_send_worker"],
                          "last_error": snap["last_error"]},
                "reports_queued": REPORTS.queued_count(),
                "workers_count": len(workers),
                "accounts_count": len(accounts),
                "unboarded_count": sum(1 for a in accounts
                                       if not a["onboarded"]),
                "leader": _leader_view(),
                "send_key": {"masked": _mask_key(get_send_key()),
                             "source": get_send_key_source()},
                "must_change_password": _must_change_password(),
                "access": _access_view(),
                "upload_key_configured": any(
                    c.get("upload_key_hash") or c.get("upload_key")
                    for c in get_workers().values())}

    def _access_view():
        cfg = _get_access_config()
        eff = _effective_access()
        return {"mode": eff["mode"], "public_url": cfg["public_url"]
                or eff["public_url"],
                "effective_url": eff["url"], "proxy": eff["proxy"]}

    @app.get("/admin/api/access")
    def admin_access_get(authorization: str | None = Header(default=None)):
        """公网地址设置: public_url / 当前生效地址 (固定 direct)。
        强制改密期间也允许 GET (先看清现状), POST 改设置要先改密。"""
        _check_admin_session(authorization)
        return {"ok": True, **_access_view()}

    @app.post("/admin/api/access")
    def admin_access_post(body: dict,
                          authorization: str | None = Header(default=None)):
        """保存公网地址 {public_url} (固定 direct 公网模式)。
        必须填 https 公网地址 (localhost 允许 http), 填错 400。
        保存后新安装单立即按新地址生成。"""
        _check_admin_session(authorization)
        body = body or {}
        try:
            mode, public_url = _validate_access_config(
                body.get("mode"), body.get("public_url"))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        try:
            _save_access_config(mode, public_url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, **_access_view()}

    # ---------- 账号 ----------
    @app.get("/admin/api/accounts")
    def admin_accounts(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        return {"ok": True, "accounts": _accounts_view()}

    # ---------- 内嵌网页登录 ----------
    @app.post("/admin/api/login-session/start")
    def admin_login_start(body: dict,
                          authorization: str | None = Header(default=None)):
        """领队开始网页登录：填标签、选身份，后台临时起浏览器，
        在直播画面里登录 muse.ai，登上后自动保存验证。
        一次只允许一个登录会话，已有会话进行中时报 409。"""
        _check_admin_session(authorization)
        label, role, worker_label = _validate_login_form(body)
        try:
            session = _login_manager.start(
                kind="admin", label=label, role=role,
                worker_label=worker_label)
        except LoginBusyError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return {"ok": True, "session": session}

    @app.get("/admin/api/login-session")
    def admin_login_status(authorization: str | None = Header(default=None)):
        """当前登录会话的状态（朋友在登时也只能看到进行状态，
        看不到画面）。没有进行中的会话时，返回最近一次已结束的
        会话（让领队能看到最终结果），再没有就 session 为 null。"""
        _check_admin_session(authorization)
        session = _login_manager.current() or _login_manager.last()
        return {"ok": True, "session": session}

    @app.get("/admin/api/login-session/shot")
    def admin_login_shot(authorization: str | None = Header(default=None)):
        """当前登录会话的最新一帧画面（JPEG）。朋友在登时不给后台看
        画面（隔离），报 403；没有画面时报 204。"""
        _check_admin_session(authorization)
        cur = _login_manager.current_full()
        if cur is None:
            return Response(status_code=204)
        if cur.kind == "friend":
            raise HTTPException(
                status_code=403, detail="朋友正在用自己的链接登录，画面不给后台看")
        shot = _login_manager.shot(cur.session_id)
        if not shot:
            return Response(status_code=204)
        return Response(content=shot, media_type="image/jpeg")

    @app.post("/admin/api/login-session/input")
    def admin_login_input(body: dict,
                          authorization: str | None = Header(default=None)):
        """把鼠标 / 键盘 / 滚轮指令转发进登录浏览器。
        body: {session_id, type: click|key|text|wheel, ...}。"""
        _check_admin_session(authorization)
        cur = _login_manager.current_full()
        if cur is None or cur.kind != "admin":
            raise HTTPException(status_code=404, detail="没有进行中的后台登录会话")
        try:
            _login_manager.input(cur.session_id, body or {})
        except KeyError:
            raise HTTPException(status_code=404, detail="登录会话已结束")
        return {"ok": True}

    @app.post("/admin/api/login-session/cancel")
    def admin_login_cancel(authorization: str | None = Header(default=None)):
        """取消当前登录会话（关浏览器、清临时 profile）。"""
        _check_admin_session(authorization)
        cur = _login_manager.current_full()
        if cur is None:
            return {"ok": True, "cancelled": False}
        _login_manager.cancel(cur.session_id)
        return {"ok": True, "cancelled": True}

    @app.post("/admin/api/login-link")
    def admin_login_link(body: dict,
                         authorization: str | None = Header(default=None)):
        """生成一条一次性登录链接：领队把链接发给要入编的人，对方自己
        点开、在 NAS 浏览器里登录，登上后账号自动保存为未入编。
        10 分钟有效、用一次作废。口令本身不进日志；链接只返回一次。
        已有没用过的链接时不再报 409：直接作废旧链接、发一条新的
        （并在返回里说明作废了哪几条）；只有朋友正用旧链接登录时
        才报 409，让他先登完。"""
        _check_admin_session(authorization)
        label, role, worker_label = _validate_login_form(body)
        tokens = _load_login_tokens()
        now = time.time()
        running_token = _running_login_token()
        replaced = []
        for tok, rec in _pending_login_tokens(tokens, now):
            if _login_token_key_matches(tok, running_token):
                raise HTTPException(
                    status_code=409,
                    detail="朋友正在用这条链接登录，先等他登完再生成新链接")
            rec["used"] = True  # 作废：_check_login_token 会把它当无效链接
            replaced.append(rec.get("label", ""))
        token = secrets.token_urlsafe(24)
        # 只存 sha256, 明文只在这次响应里返回一次, 不落盘不记日志。
        tokens[_login_token_hash(token)] = {"label": label, "role": role,
                         "worker_label": worker_label,
                         "created_at": now,
                         "expires_at": now + LOGIN_TOKEN_TTL_S,
                         "used": False}
        _save_login_tokens(tokens)
        return {"ok": True, "token": token,
                "path": "/login/" + token,
                "expires_in_s": LOGIN_TOKEN_TTL_S,
                "replaced": bool(replaced),
                "replaced_labels": replaced}

    @app.get("/admin/api/login-link")
    def admin_login_link_status(authorization: str | None = Header(default=None)):
        """当前还有没有没用过的一次性登录链接：有就返回它的标签和
        剩余有效期（以及朋友是不是正在用它登录），没有返回 null，
        免得领队被已发过的链接吓一跳。"""
        _check_admin_session(authorization)
        tokens = _load_login_tokens()
        now = time.time()
        running_token = _running_login_token()
        pend = _pending_login_tokens(tokens, now)
        if not pend:
            return {"ok": True, "pending": None}
        tok, rec = sorted(pend, key=lambda kv: kv[1].get("expires_at", 0))[0]
        return {"ok": True, "pending": {
            "label": rec.get("label", ""),
            "role": rec.get("role", ""),
            "expires_at": rec.get("expires_at", 0),
            "expires_in_s": max(0, int(rec.get("expires_at", 0) - now)),
            "running": _login_token_key_matches(tok, running_token)}}

    @app.post("/admin/api/login-link/revoke")
    def admin_login_link_revoke(authorization: str | None = Header(default=None)):
        """撤销所有没用过的一次性登录链接（朋友正用着的那条除外）。
        撤销后旧链接点开即报“登录链接无效或已过期”。"""
        _check_admin_session(authorization)
        tokens = _load_login_tokens()
        now = time.time()
        running_token = _running_login_token()
        revoked = []
        for tok, rec in _pending_login_tokens(tokens, now):
            if _login_token_key_matches(tok, running_token):
                continue
            rec["used"] = True
            revoked.append(rec.get("label", ""))
        if revoked:
            _save_login_tokens(tokens)
        return {"ok": True, "revoked": len(revoked),
                "revoked_labels": revoked,
                "running_kept": running_token is not None}

    # ---------- 朋友一次性登录链接（不走后台登录，凭链接里的口令鉴权） ----------
    def _check_login_token(token):
        """校验朋友登录链接的口令（按 sha256 查, 兼容旧明文键）：
        存在、没过期；没用过、或正绑在进行中的会话上、或刚结束的
        会话就是这条链接的（让朋友能看到最终结果）。其余情况报 401。
        旧明文条目在 friend_login_start 核销时删除, 这里只读不删
        (朋友页/状态/画面要多次校验同一条链接)。"""
        token = str(token or "")
        tokens = _load_login_tokens()
        _key, rec, _legacy = _find_login_token(tokens, token)
        cur = _login_manager.current_full()
        if cur is not None and token and cur.token == token:
            # 旧明文条目核销后已删, 会话进行中凭会话本身放行。
            return rec or {"label": cur.label, "role": cur.role,
                           "worker_label": cur.worker_label,
                           "expires_at": cur.expires_at, "used": True}
        if not rec or time.time() > rec.get("expires_at", 0):
            raise HTTPException(status_code=401, detail="登录链接无效或已过期")
        if not rec.get("used"):
            return rec
        if _login_manager.last_for_token(token) is not None:
            return rec
        raise HTTPException(status_code=401, detail="登录链接已用过")

    @app.post("/login/api/session/start")
    def friend_login_start(body: dict):
        """朋友点“开始登录”：核销口令（用一次作废）、起登录会话。
        已有会话进行中时报 409，口令不核销（可稍后再点）。
        浏览器起不来时口令退还（同一条链接可再点一次）。"""
        body = body or {}
        token = str(body.get("token", "")).strip()
        rec = _check_login_token(token)
        if rec.get("used"):
            raise HTTPException(status_code=401, detail="登录链接已用过")
        tokens = _load_login_tokens()
        key, stored, legacy = _find_login_token(tokens, token)
        if stored is None:
            raise HTTPException(status_code=401, detail="登录链接无效或已过期")
        if legacy:
            # 旧明文条目用一次后删: 明文键从盘上消失, 之后凭会话放行;
            # 启动失败退还时按哈希重建 (见 _refund_login_token)。
            del tokens[key]
        else:
            tokens[key]["used"] = True
        _save_login_tokens(tokens)
        try:
            session = _login_manager.start(
                kind="friend", label=rec["label"], role=rec["role"],
                worker_label=rec["worker_label"], token=token)
        except LoginBusyError as e:
            # 没核销成: 按哈希键退还 (旧明文也不再写回盘上)。
            tokens = _load_login_tokens()
            k2, r2, _l2 = _find_login_token(tokens, token)
            if r2 is not None:
                r2["used"] = False
            else:
                tokens[_login_token_hash(token)] = {**rec, "used": False}
            _save_login_tokens(tokens)
            raise HTTPException(status_code=409, detail=str(e))
        return {"ok": True, "session": session}

    @app.get("/login/api/session/status")
    def friend_login_status(token: str = ""):
        """朋友看自己的登录状态：进行中、刚结束的结果、或还没开始。"""
        _check_login_token(token)
        cur = _login_manager.current_full()
        if cur is not None:
            if cur.token != token:
                raise HTTPException(status_code=403, detail="不是你的登录会话")
            return {"ok": True, "session": cur.public()}
        last = _login_manager.last_for_token(token)
        if last is not None:
            return {"ok": True, "session": last}
        return {"ok": True,
                "session": {"session_id": None, "kind": "friend",
                            "label": "", "status": "idle", "detail": "",
                            "started_at": 0, "expires_at": 0,
                            "result": None}}

    @app.get("/login/api/session/shot")
    def friend_login_shot(token: str = ""):
        """朋友看自己的登录画面（JPEG）。"""
        _check_login_token(token)
        cur = _login_manager.current_full()
        if cur is None or cur.token != token:
            return Response(status_code=204)
        shot = _login_manager.shot(cur.session_id)
        if not shot:
            return Response(status_code=204)
        return Response(content=shot, media_type="image/jpeg")

    @app.post("/login/api/session/input")
    def friend_login_input(body: dict):
        """朋友把鼠标 / 键盘 / 滚轮指令转发进自己的登录浏览器。"""
        body = body or {}
        token = str(body.get("token", "")).strip()
        _check_login_token(token)
        cur = _login_manager.current_full()
        if cur is None or cur.token != token:
            raise HTTPException(status_code=404, detail="没有进行中的登录会话")
        try:
            _login_manager.input(cur.session_id, body)
        except KeyError:
            raise HTTPException(status_code=404, detail="登录会话已结束")
        return {"ok": True}

    @app.post("/login/api/session/cancel")
    def friend_login_cancel(body: dict):
        """朋友取消自己的登录会话。"""
        body = body or {}
        token = str(body.get("token", "")).strip()
        _check_login_token(token)
        cur = _login_manager.current_full()
        if cur is None or cur.token != token:
            return {"ok": True, "cancelled": False}
        _login_manager.cancel(cur.session_id)
        return {"ok": True, "cancelled": True}

    @app.get("/login/{token}", include_in_schema=False)
    def friend_login_page(token: str):
        """朋友登录页：不用后台登录，凭链接里的口令看。
        只给看自己的登录画面，不给看后台。"""
        _check_login_token(token)
        return HTMLResponse(LOGIN_HTML.replace("__LOGIN_TOKEN__", token))

    @app.post("/admin/api/accounts/{account_id}/onboard")
    def admin_onboard(account_id: str, body: dict,
                      authorization: str | None = Header(default=None)):
        """把未入编账号设成技师: 起名字, 写进 workers.json (不再写
        空 upload_key; 专属 key 由安装单口令兑换时签发、只存哈希)。
        账号本身不动。"""
        _check_admin_session(authorization)
        acc = next((a for a in list_all_accounts()
                    if a.get("id") == account_id), None)
        if not acc:
            raise HTTPException(status_code=404, detail="account not found")
        links = _worker_links()
        if account_id in links:
            raise HTTPException(status_code=400, detail="该账号已经是技师了")
        worker_label = str(body.get("label", "")).strip() or acc["label"]
        if len(worker_label) > 50:
            raise HTTPException(status_code=400, detail="技师名字不超过 50 字")
        if any(c["label"] == worker_label for c in get_workers().values()):
            raise HTTPException(
                status_code=400, detail=f"技师名字已存在: {worker_label}")
        workers = get_workers()
        wid = _next_worker_id(workers)
        workers[wid] = {"label": worker_label, "proxy": None,
                        "account_id": account_id,
                        "personality": "", "position": "",
                        "responsibilities": "", "status": "待命", "notes": ""}
        save_workers_config(workers)
        # 入编即自动派安装单 (脚本 + 一次性口令), 技师收到自己装、自己取 key、自己测。
        _token, dispatched = _dispatch_install_task(wid, worker_label)
        return {"ok": True, "worker": _admin_worker(wid, workers[wid]),
                "install": {"dispatched": dispatched}}

    @app.post("/admin/api/onboard-token")
    def admin_onboard_token(body: dict,
                            authorization: str | None = Header(default=None)):
        """给一个技师生成一次性入编口令 (10 分钟有效、用一次作废)。
        领队把口令发给技师, 技师凭口令 POST /onboard 取一次上传 key。
        用于: 入编时自动派单失败后手动补发、key 轮换后技师重新取 key。
        口令只返回一次, 不记日志。"""
        _check_admin_session(authorization)
        wid = str(body.get("worker", "")).strip()
        workers = get_workers()
        if wid not in workers:
            raise HTTPException(status_code=404, detail="worker not found")
        label = workers[wid].get("label", wid)
        token = _issue_onboard_token(wid, label)
        return {"ok": True, "worker": wid, "label": label,
                "token": token, "expires_in_s": 600}

    @app.post("/admin/api/workers/{wid}/send-install")
    def admin_send_install(wid: str,
                           authorization: str | None = Header(default=None)):
        """(重新)给技师派安装单: 生成新的一次性口令、拼安装单、后台线程发出。
        用于入编时自动派单失败后手动重派, 或技师重装脚本。
        口令不记日志、不返回 (在派出的消息里)。"""
        _check_admin_session(authorization)
        workers = get_workers()
        if wid not in workers:
            raise HTTPException(status_code=404, detail="worker not found")
        label = workers[wid].get("label", wid)
        _token, dispatched = _dispatch_install_task(wid, label)
        return {"ok": True, "worker": wid, "label": label,
                "install": {"dispatched": dispatched}}

    @app.post("/admin/api/accounts/{account_id}/set-leader")
    def admin_set_leader(account_id: str,
                         authorization: str | None = Header(default=None)):
        """把一个账号设成领队 (领队区只放一个, 换领队就换掉这条记录)。"""
        _check_admin_session(authorization)
        acc = next((a for a in list_all_accounts()
                    if a.get("id") == account_id), None)
        if not acc:
            raise HTTPException(status_code=404, detail="account not found")
        old_leader = _load_leader(list_all_accounts)
        changed = old_leader.get("account_id") != account_id
        _save_leader({"account_id": account_id, "label": acc["label"],
                      "notes": ""}, reset_config=changed)
        install = _dispatch_leader_install_task(account_id, acc["label"])
        return {"ok": True, "leader": _leader_view(), "install": install}

    @app.delete("/admin/api/accounts/{account_id}")
    def admin_delete_account(account_id: str,
                             authorization: str | None = Header(default=None)):
        """删账号。若它已入编为技师, 技师一并移除 (账号与技师是两回事,
        删账号只删登录会话, 技师配置随它走); 若它是领队, 领队清空。
        登录态（profile 目录）一并删掉。"""
        _check_admin_session(authorization)
        acc = next((a for a in list_all_accounts()
                    if a.get("id") == account_id), None)
        if not acc:
            raise HTTPException(status_code=404, detail="account not found")
        accs = [a for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE)
                if a.get("id") != account_id]
        # 先取完整登记记录（含 profile 字段），再删；删完就取不到了。
        full = next((a for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE)
                     if a.get("id") == account_id), None)
        _save_local_accounts(accs)
        # 登录态（profile 目录）一并删掉；目录不存在也不报错。
        if full:
            shutil.rmtree(profile_dir_for_account(full), ignore_errors=True)
        removed_worker = None
        workers = get_workers()
        links = _worker_links()
        wid = links.get(account_id)
        if wid and wid in workers:
            removed_worker = workers.pop(wid)["label"]
            save_workers_config(workers)
        leader = _load_leader(list_all_accounts)
        if leader.get("account_id") == account_id:
            _save_leader({"account_id": None, "label": "领队", "notes": ""},
                         reset_config=True)
        return {"ok": True, "removed_worker": removed_worker}

    # ---------- 技师 ----------
    @app.get("/admin/api/workers")
    def admin_workers(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        tests = _load_proxy_tests()
        presence = list_session_presence()
        accounts = {a["id"]: a for a in list_all_accounts()}
        out = []
        for wid, cfg in get_workers().items():
            p = presence.get(wid, {}) if isinstance(presence, dict) else {}
            w = _admin_worker(wid, cfg, tests,
                              session_present=bool(p.get("present")))
            w["session_enabled"] = bool(p.get("enabled"))
            acc = accounts.get(cfg.get("account_id") or "")
            if acc is None:
                acc = next((a for a in list_all_accounts()
                            if a.get("label") == cfg.get("label")), None)
            w["account_label"] = acc["label"] if acc else cfg["label"]
            w["account_source"] = acc["source"] if acc else ""
            out.append(w)
        return {"ok": True, "workers": out}

    @app.post("/admin/api/workers/{wid}")
    def admin_worker_update(wid: str, body: dict,
                            authorization: str | None = Header(default=None)):
        """改一个技师: 名字、代理、档案字段。
        状态不让手动改 (由系统自动算: 在途有单=工作中, 没单且能联系上=
        待命, 联系不上=离线), 传了 status 直接报 400。
        代理密码留空 = 保留原密码 (与面板一致); 代理改成 null = 直连。
        改名只改 workers.json 里的名字, 账号本身不动, 派单按 account_id
        找会话, 不受影响。"""
        _check_admin_session(authorization)
        if "status" in body:
            raise HTTPException(
                status_code=400,
                detail="状态由系统自动算 (工作中/待命/离线), 不能手动改")
        workers = get_workers()
        if wid not in workers:
            raise HTTPException(status_code=404, detail="worker not found")
        cur = dict(workers[wid])
        if "label" in body:
            label = str(body["label"]).strip()
            if not label or len(label) > 50:
                raise HTTPException(
                    status_code=400, detail="技师名字不能为空且不超过 50 字")
            if any(w != wid and c["label"] == label
                   for w, c in workers.items()):
                raise HTTPException(
                    status_code=400, detail=f"技师名字已存在: {label}")
            cur["label"] = label
        if "proxy" in body:
            raw = body["proxy"]
            if raw is None:
                cur["proxy"] = None
            else:
                try:
                    proxy = _normalize_proxy(raw)
                except ValueError as e:
                    raise HTTPException(
                        status_code=400, detail=f"bad proxy: {e}")
                if (isinstance(raw, dict) and raw.get("password") == ""
                        and proxy):
                    # 密码留空 = 保留原密码 (与面板一致, 不管服务器改没改)。
                    old = cur.get("proxy") or {}
                    if old.get("password"):
                        proxy["password"] = old["password"]
                cur["proxy"] = proxy
        patch = {k: body[k] for k in ("personality", "position",
                                     "responsibilities", "notes")
                 if k in body}
        if patch:
            # 注意: 这里不再校验 status——状态由系统自动算, 不让手动改;
            # workers.json 里存的旧 status ("休息"等) 只是遗留数据,
            # 不显示也不影响, 不能让它拦住正常的改名/改代理。
            prof = _normalize_profile({**cur, **patch})
            cur.update(prof)
        workers[wid] = cur
        save_workers_config(workers)
        return {"ok": True, "worker": _admin_worker(wid, cur)}

    @app.delete("/admin/api/workers/{wid}")
    def admin_worker_delete(wid: str,
                            authorization: str | None = Header(default=None)):
        """移除一个技师 (只删 workers.json 里的配置, 账号本身还在,
        会变回"未入编", 以后还能再设成技师)。"""
        _check_admin_session(authorization)
        workers = get_workers()
        if wid not in workers:
            raise HTTPException(status_code=404, detail="worker not found")
        label = workers.pop(wid)["label"]
        save_workers_config(workers)
        return {"ok": True, "removed": label}

    @app.post("/admin/api/workers/{wid}/rotate-upload-key")
    def admin_rotate_worker_upload_key(
            wid: str,
            authorization: str | None = Header(default=None)):
        """轮换单个技师的专属上传 Key (owner 只存哈希、明文只回一次,
        这里不回明文、不记日志, 只回打码/状态)。旧专属 key 立即失效,
        需重派安装单让技师凭一次性口令取新 key。owner 函数缺失时
        本地回退: 生成新 key 只存 sha256 到 cfg, 同样不回明文。"""
        _check_admin_session(authorization)
        workers = get_workers()
        if wid not in workers:
            raise HTTPException(status_code=404, detail="worker not found")
        fn = g.get("rotate_worker_upload_key") \
            or g.get("issue_worker_upload_key")
        if callable(fn):
            fn(wid)  # 明文返回值直接丢弃, 不回前端、不记日志
        else:
            cfg = dict(workers[wid])
            cfg["upload_key_hash"] = hashlib.sha256(
                secrets.token_urlsafe(32).encode("utf-8")).hexdigest()
            cfg.pop("upload_key", None)
            workers[wid] = cfg
            save_workers_config(workers)
        cfg = get_workers().get(wid) or workers[wid]
        return {"ok": True, "worker": wid,
                "has_upload_key": True, "upload_key_scope": "worker",
                "upload_key_masked": "专属已设置",
                "worker_view": _admin_worker(wid, cfg),
                "detail": "专属 Key 已轮换，旧 Key 立即失效；请重派安装单，"
                          "让技师凭一次性口令取新 Key"}

    @app.post("/admin/api/workers/{wid}/test")
    def admin_worker_test(wid: str,
                          authorization: str | None = Header(default=None)):
        """测试一个技师的账号 (管理后台「测试」按钮): 用它的会话开一页、
        进主对话确认能正常加载, 不发消息。只读。"""
        _check_admin_session(authorization)
        cfg = get_workers().get(wid)
        if cfg is None:
            raise HTTPException(status_code=404, detail="worker not found")
        acc = load_session_for_worker(wid, cfg)
        if not acc:
            return {"ok": False, "error": "no_session",
                    "detail": "该技师没有可用的登录会话 (账号可能未导入或已删)",
                    "ms": 0}
        return MANAGER.test_account(profile_dir_for_account(acc),
                                    acc.get("id"), cfg.get("proxy"))

    @app.post("/admin/api/workers/{wid}/test-proxy")
    def admin_worker_test_proxy(wid: str,
                                authorization: str | None = Header(default=None)):
        """测一个技师的代理 (管理后台「测试代理」按钮): 用它已存的代理
        (含密码, 不出服务端) 请求 generate_204 与 api.ipify.org。
        复用现有的 _run_curl_proxy_test, 结果同样存进
        proxy-test-state.json。代理不可用不回退直连。"""
        _check_admin_session(authorization)
        cfg = get_workers().get(wid)
        if cfg is None:
            raise HTTPException(status_code=404, detail="worker not found")
        proxy = cfg.get("proxy")
        result = _run_curl_proxy_test(proxy)
        out = {"ok": result["ok"], "worker": wid,
               "proxy": proxy["server"] if proxy else "direct",
               "exit_ip": result.get("exit_ip"),
               "latency_ms": result.get("latency_ms"),
               "error": result.get("error"),
               "error_detail": result.get("error_detail"),
               "tested_at": datetime.now(CST).isoformat(timespec="seconds")}
        state = _load_proxy_tests()
        state[wid] = out
        _save_proxy_tests(state)
        return out

    # ---------- 领队 / 发送 key ----------
    @app.get("/admin/api/leader")
    def admin_leader_get(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        return {"ok": True, "leader": _leader_view()}

    @app.post("/admin/api/leader")
    def admin_leader_post(body: dict,
                          authorization: str | None = Header(default=None)):
        """设领队: {account_id (可空), label}。有 account_id 时必须
        是已导入的账号; 空表示领队账号不在任何账号文件里 (只留个名字)。
        领队只有一个, 设了新的就换掉旧的。"""
        _check_admin_session(authorization)
        aid = body.get("account_id")
        label = str(body.get("label", "")).strip()
        if aid is not None:
            aid = str(aid).strip() or None
        if aid:
            acc = next((a for a in list_all_accounts()
                        if a.get("id") == aid), None)
            if not acc:
                raise HTTPException(
                    status_code=404, detail="account not found")
            label = label or acc["label"]
        if not label or len(label) > 50:
            raise HTTPException(
                status_code=400, detail="领队名字不能为空且不超过 50 字")
        old_leader = _load_leader(list_all_accounts)
        changed = old_leader.get("account_id") != aid
        _save_leader({"account_id": aid, "label": label, "notes": ""},
                     reset_config=changed)
        # 换了领队账号才自动派安装单; 只改名字不派; 不关联账号没法派。
        install = (_dispatch_leader_install_task(aid, label)
                   if changed and aid else
                   {"dispatched": False,
                    "reason": "unchanged" if not changed else "no_account"})
        return {"ok": True, "leader": _leader_view(), "install": install}

    @app.post("/admin/api/leader/test")
    def admin_leader_test(authorization: str | None = Header(default=None)):
        """测领队账号的登录状态 (只读, 与技师「测试」同款)。
        领队未关联账号时报 400。"""
        _check_admin_session(authorization)
        leader = _load_leader(list_all_accounts)
        aid = leader.get("account_id")
        if not aid:
            return {"ok": False, "error": "no_account",
                    "detail": "领队未关联任何账号, 没什么可测的", "ms": 0}
        acc = next((a for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE)
                    if a.get("id") == aid), None)
        if not acc:
            return {"ok": False, "error": "no_session",
                    "detail": "领队账号的会话找不到了 (可能已被删)", "ms": 0}
        return MANAGER.test_account(profile_dir_for_account(acc),
                                    acc.get("id"), None)

    @app.post("/admin/api/leader/send-install")
    def admin_leader_send_install(
            authorization: str | None = Header(default=None)):
        """重派领队安装单 (后台「重派领队安装单」按钮): 生成新一次性
        口令、拼安装单、后台线程发到领队主对话。存量领队部署后默认
        未配置, 靠这个按钮手动触发; 已配置也可重派 (force)。
        口令不记日志、不返回 (在派出的消息里)。"""
        _check_admin_session(authorization)
        leader = _load_leader(list_all_accounts)
        aid = leader.get("account_id")
        if not aid:
            raise HTTPException(
                status_code=400,
                detail="领队未关联任何账号, 没法派安装单: 先点「更换领队」"
                "选已导入账号, 或在下方用网页登录添加领队账号"
                " (添加后自动派单), 关联后再重派")
        install = _dispatch_leader_install_task(
            aid, leader.get("label") or "领队", force=True)
        return {"ok": True, "leader": _leader_view(), "install": install}

    @app.post("/admin/api/rotate-send-key")
    def admin_rotate_send_key(authorization: str | None = Header(default=None)):
        """轮换发送 key (领队的 key): 生成新 key 写进 NAS 的 send-key.txt,
        旧 key 立即失效。轮换后领队需从 NAS 文件直接读新 key
        (SSH 读文件), 面板里存的那份也要跟着换, 否则派单会报 401。"""
        _check_admin_session(authorization)
        new_key = rotate_send_key()
        return {"ok": True, "send_key_masked": _mask_key(new_key),
                "send_key_source": get_send_key_source()}

    @app.get("/admin/api/send-key")
    def admin_send_key(authorization: str | None = Header(default=None)):
        """取发送 key 明文 (仅供前端"复制"用, 即取即贴, 不写进页面 DOM、
        不进日志)。"""
        _check_admin_session(authorization)
        return {"ok": True, "key": get_send_key()}


# ------------------------------------------------------------------
# 页面 (单文件, iOS Liquid Glass 风格; 深浅色跟随系统 + 手动三档切换,
# 选择存 localStorage, 默认跟随系统)
# ------------------------------------------------------------------
ADMIN_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>musehub · 管理后台</title>
<style>
:root{
  --bg:#eef0f6; --text:#1c1c1e; --muted:#6b6b70; --faint:#8e8e93;
  --card:rgba(255,255,255,.66); --card-solid:#ffffff;
  --border:rgba(255,255,255,.75); --border-soft:rgba(120,120,128,.18);
  --shadow:0 10px 32px rgba(60,60,90,.14);
  --accent:#0a84ff; --accent-soft:rgba(10,132,255,.12);
  --green:#30d158; --green-soft:rgba(48,209,88,.14);
  --orange:#ff9500; --orange-soft:rgba(255,149,0,.14);
  --red:#ff3b30; --red-soft:rgba(255,59,48,.12);
  --input:rgba(255,255,255,.75);
  --glow1:rgba(120,140,255,.30); --glow2:rgba(120,220,200,.28); --glow3:rgba(255,170,120,.22);
  --sheet:rgba(255,255,255,.82);
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#0b0d14; --text:#f5f5f7; --muted:#9a9aad; --faint:#6e6e7a;
    --card:rgba(28,28,34,.58); --card-solid:#1c1c1e;
    --border:rgba(255,255,255,.14); --border-soft:rgba(255,255,255,.12);
    --shadow:0 10px 32px rgba(0,0,0,.45);
    --accent:#0a84ff; --accent-soft:rgba(10,132,255,.20);
    --green:#30d158; --green-soft:rgba(48,209,88,.18);
    --orange:#ff9f0a; --orange-soft:rgba(255,159,10,.18);
    --red:#ff453a; --red-soft:rgba(255,69,58,.16);
    --input:rgba(255,255,255,.08);
    --glow1:rgba(80,100,255,.20); --glow2:rgba(40,180,160,.16); --glow3:rgba(255,140,90,.12);
    --sheet:rgba(38,38,44,.88);
  }
}
:root[data-theme="dark"]{
  --bg:#0b0d14; --text:#f5f5f7; --muted:#9a9aad; --faint:#6e6e7a;
  --card:rgba(28,28,34,.58); --card-solid:#1c1c1e;
  --border:rgba(255,255,255,.14); --border-soft:rgba(255,255,255,.12);
  --shadow:0 10px 32px rgba(0,0,0,.45);
  --accent:#0a84ff; --accent-soft:rgba(10,132,255,.20);
  --green:#30d158; --green-soft:rgba(48,209,88,.18);
  --orange:#ff9f0a; --orange-soft:rgba(255,159,10,.18);
  --red:#ff453a; --red-soft:rgba(255,69,58,.16);
  --input:rgba(255,255,255,.08);
  --glow1:rgba(80,100,255,.20); --glow2:rgba(40,180,160,.16); --glow3:rgba(255,140,90,.12);
  --sheet:rgba(38,38,44,.88);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  background:var(--bg); color:var(--text); min-height:100vh;
  -webkit-font-smoothing:antialiased;
}
body::before{
  content:""; position:fixed; inset:0; z-index:-1; pointer-events:none;
  background:
    radial-gradient(560px 380px at 12% -4%, var(--glow1), transparent 70%),
    radial-gradient(520px 360px at 88% 6%, var(--glow2), transparent 70%),
    radial-gradient(640px 420px at 55% 110%, var(--glow3), transparent 70%);
}
.wrap{max-width:1060px; margin:0 auto; padding:18px 16px 48px}
a{color:var(--accent); text-decoration:none}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:12.5px}
/* 顶栏 */
.topbar{
  position:sticky; top:12px; z-index:30;
  display:flex; align-items:center; gap:12px; flex-wrap:wrap;
  padding:10px 14px; border-radius:999px;
  background:var(--card); border:1px solid var(--border);
  backdrop-filter:blur(22px) saturate(1.5); -webkit-backdrop-filter:blur(22px) saturate(1.5);
  box-shadow:var(--shadow);
}
.logo{width:34px; height:34px; border-radius:11px; flex:0 0 auto;
  display:flex; align-items:center; justify-content:center;
  font-weight:800; font-size:19px; color:#fff;
  background:linear-gradient(135deg,#0a84ff,#5e5ce6);}
.brand{font-weight:800; font-size:17px; letter-spacing:.2px}
.brand small{display:block; font-weight:500; font-size:11.5px; color:var(--muted)}
.spacer{flex:1}
.seg{display:flex; background:var(--border-soft); border-radius:999px; padding:3px; gap:2px}
.seg button{border:0; background:transparent; color:var(--muted); font-size:12.5px;
  padding:6px 11px; border-radius:999px; cursor:pointer; white-space:nowrap}
.seg button[aria-pressed="true"]{background:var(--card-solid); color:var(--text);
  box-shadow:0 2px 8px rgba(0,0,0,.12)}
.pill{font-size:12px; padding:5px 10px; border-radius:999px; background:var(--green-soft);
  color:var(--green); font-weight:600; white-space:nowrap}
.pill.off{background:var(--red-soft); color:var(--red)}
/* 按钮 */
.btn{border:1px solid var(--border-soft); background:var(--card); color:var(--text);
  font-size:13.5px; padding:8px 14px; border-radius:999px; cursor:pointer;
  backdrop-filter:blur(14px); -webkit-backdrop-filter:blur(14px)}
.btn:hover{filter:brightness(1.04)}
.btn:disabled{opacity:.5; cursor:wait}
.btn.primary{background:var(--accent); border-color:transparent; color:#fff; font-weight:600}
.btn.warn{background:var(--orange-soft); border-color:transparent; color:var(--orange); font-weight:600}
.btn.danger{background:var(--red-soft); border-color:transparent; color:var(--red); font-weight:600}
.btn.ghost{background:transparent}
.btn.sm{padding:5px 11px; font-size:12.5px}
.btnrow{display:flex; gap:8px; flex-wrap:wrap}
/* 卡片 */
.hero{padding:26px 6px 8px}
.hero h1{margin:0 0 8px; font-size:clamp(24px,4.5vw,34px); letter-spacing:-.5px}
.hero p{margin:0; color:var(--muted); font-size:14.5px; line-height:1.6; max-width:720px}
.grid4{display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin:16px 0}
@media (max-width:760px){ .grid4{grid-template-columns:repeat(2,1fr)} }
.stat{padding:16px 18px; border-radius:22px; background:var(--card);
  border:1px solid var(--border); box-shadow:var(--shadow);
  backdrop-filter:blur(20px) saturate(1.4); -webkit-backdrop-filter:blur(20px) saturate(1.4)}
.stat .k{font-size:12.5px; color:var(--muted); margin-bottom:6px}
.stat .v{font-size:21px; font-weight:800; letter-spacing:-.3px}
.stat .s{font-size:12px; color:var(--muted); margin-top:4px; line-height:1.5}
.dot{display:inline-block; width:8px; height:8px; border-radius:50%; background:var(--green);
  margin-right:6px; animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.card{margin:14px 0; padding:20px; border-radius:24px; background:var(--card);
  border:1px solid var(--border); box-shadow:var(--shadow);
  backdrop-filter:blur(20px) saturate(1.4); -webkit-backdrop-filter:blur(20px) saturate(1.4)}
.card h2{margin:0 0 4px; font-size:18px}
.card .sub{color:var(--muted); font-size:13px; line-height:1.6; margin:0 0 14px}
.card.lead{border:2px solid var(--accent-soft)}
.tag{display:inline-block; font-size:11.5px; font-weight:700; padding:3px 9px;
  border-radius:999px; background:var(--accent-soft); color:var(--accent); vertical-align:middle}
.tag.green{background:var(--green-soft); color:var(--green)}
.tag.orange{background:var(--orange-soft); color:var(--orange)}
.tag.gray{background:var(--border-soft); color:var(--muted)}
.tag.red{background:var(--red-soft); color:var(--red)}
/* 账号行 */
.arow{display:flex; gap:14px; align-items:flex-start; padding:15px 4px;
  border-top:1px solid var(--border-soft); flex-wrap:wrap}
.arow:first-of-type{border-top:0}
.avatar{width:44px; height:44px; border-radius:50%; flex:0 0 auto;
  display:flex; align-items:center; justify-content:center;
  font-weight:800; font-size:17px; color:#fff;
  background:linear-gradient(135deg,#5e5ce6,#bf5af2)}
.avatar.lead{background:linear-gradient(135deg,#0a84ff,#30b0c7)}
.avatar.idle{background:linear-gradient(135deg,#8e8e93,#636366)}
.ainfo{flex:1; min-width:230px}
.aname{font-weight:700; font-size:15.5px}
.aname .tag{margin-left:6px}
.ameta{color:var(--muted); font-size:12.5px; line-height:1.75; margin-top:3px; word-break:break-all}
.akey{display:flex; align-items:center; gap:8px; margin-top:6px; flex-wrap:wrap;
  font-size:13px}
.akey code{font-family:ui-monospace,Menlo,Consolas,monospace; font-size:13px;
  background:var(--border-soft); padding:4px 9px; border-radius:8px; cursor:pointer}
.abtns{display:flex; gap:7px; flex-wrap:wrap; align-items:center}
@media (max-width:560px){ .arow{flex-direction:column} .ainfo{min-width:0; width:100%}
  .leader-actions{width:100%} .leader-actions .btn{flex:1 1 42%}
  .leader-actions .btn.primary{flex:1 1 100%; padding:10px 18px; font-size:14px} }
.result{font-size:12.5px; margin-top:8px; line-height:1.6}
.result.ok{color:var(--green)} .result.bad{color:var(--red)}
/* 表单 */
.field{margin:0 0 12px}
.field label{display:block; font-size:13px; font-weight:600; margin-bottom:6px}
.field .hint{font-size:12px; color:var(--muted); margin-top:5px; line-height:1.6}
input[type=text],input[type=password],textarea,select{
  width:100%; padding:11px 13px; border-radius:14px; font-size:14px;
  border:1px solid var(--border-soft); background:var(--input); color:var(--text);
  font-family:inherit; outline:none}
input:focus,textarea:focus,select:focus{border-color:var(--accent)}
textarea{min-height:96px; resize:vertical; font-family:ui-monospace,Menlo,Consolas,monospace; font-size:12.5px}
.note{font-size:12.5px; color:var(--red); line-height:1.6}
.note.gray{color:var(--muted)}
.hint-inline{font-size:12px; color:var(--muted); line-height:1.5}
.steps{display:flex; gap:8px; flex-wrap:wrap; margin:0 0 14px}
.step{flex:1; min-width:150px; font-size:12.5px; line-height:1.55; color:var(--muted);
  background:var(--border-soft); border-radius:14px; padding:10px 12px}
.step b{color:var(--accent); margin-right:4px}
.fields2{display:grid; grid-template-columns:1fr 1fr; gap:0 12px}
@media (max-width:760px){ .fields2{grid-template-columns:1fr} }
/* 运行状态独立一行：桌面 4 项一排，手机 2×2 */
.rungrid{display:grid; grid-template-columns:repeat(4,1fr); gap:10px 18px}
@media (max-width:760px){ .rungrid{grid-template-columns:repeat(2,1fr)} }
.runitem{display:flex; flex-direction:column; gap:2px}
.runitem .k{font-size:12px; color:var(--muted)}
.runitem .v{font-size:15px; font-weight:700}
.runerr{grid-column:1 / -1; font-size:13px; color:var(--red)}
/* 锚点弹窗：跟在触发按钮下面，点外面或按 Esc 关 */
.banner{border-radius:16px; padding:14px 16px; margin:0 0 14px; background:var(--orange-soft); color:var(--text); font-size:14px; line-height:1.6; display:flex; gap:12px; align-items:center; flex-wrap:wrap}
.popover{position:absolute; z-index:60; width:min(360px, calc(100vw - 16px)); max-height:86vh; overflow:auto;
  background:var(--card-solid); border:1px solid var(--border); border-radius:18px;
  box-shadow:0 16px 48px rgba(0,0,0,.28); padding:16px;
  backdrop-filter:blur(24px) saturate(1.5); -webkit-backdrop-filter:blur(24px) saturate(1.5)}
.pop-title{display:flex; align-items:center; justify-content:space-between;
  font-size:15px; font-weight:800; margin-bottom:12px}
.pop-x{border:0; background:var(--border-soft); color:var(--muted);
  width:24px; height:24px; border-radius:50%; cursor:pointer; font-size:14px; line-height:1}
.pop-btns{margin-top:14px}
.kv{display:flex; justify-content:space-between; gap:10px; padding:9px 2px;
  border-top:1px solid var(--border-soft); font-size:13.5px}
.kv:first-of-type{border-top:0}
.kv .k{color:var(--muted)} .kv .v{text-align:right; word-break:break-all}
footer{color:var(--faint); font-size:12px; text-align:center; margin-top:26px; line-height:1.8}
/* 弹窗 */
.overlay{position:fixed; inset:0; z-index:50; background:rgba(0,0,0,.35);
  display:none; align-items:flex-end; justify-content:center;
  backdrop-filter:blur(4px); -webkit-backdrop-filter:blur(4px)}
.overlay.open{display:flex}
.sheet{width:min(560px,100%); max-height:86vh; overflow:auto;
  background:var(--sheet); border:1px solid var(--border); border-radius:28px 28px 0 0;
  padding:20px 20px calc(20px + env(safe-area-inset-bottom));
  backdrop-filter:blur(28px) saturate(1.5); -webkit-backdrop-filter:blur(28px) saturate(1.5)}
.sheet h3{margin:2px 0 12px; font-size:17px}
.sheet .grab{width:38px; height:4px; border-radius:99px; background:var(--border-soft); margin:0 auto 14px}
/* toast */
#toasts{position:fixed; left:50%; bottom:26px; transform:translateX(-50%);
  z-index:80; display:flex; flex-direction:column; gap:8px; align-items:center; pointer-events:none}
.toast{background:var(--card-solid); color:var(--text); border:1px solid var(--border);
  box-shadow:var(--shadow); border-radius:999px; padding:10px 18px; font-size:13.5px;
  max-width:92vw; text-align:center}
/* 技师卡片墙：宽屏 4 列，中屏 3 列，平板 2 列，手机 1 列 */
.toolbar{display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin:0 0 14px}
.toolbar input[type=text]{flex:1; min-width:180px}
.toolbar select{width:auto; min-width:130px}
.wgrid{display:grid; grid-template-columns:repeat(4,1fr); gap:12px}
@media (max-width:1100px){ .wgrid{grid-template-columns:repeat(3,1fr)} }
@media (max-width:860px){ .wgrid{grid-template-columns:repeat(2,1fr)} }
@media (max-width:560px){ .wgrid{grid-template-columns:1fr} }
.wcard{padding:16px 16px 14px; border-radius:20px; background:var(--card);
  border:1px solid var(--border); box-shadow:var(--shadow);
  backdrop-filter:blur(20px) saturate(1.4); -webkit-backdrop-filter:blur(20px) saturate(1.4)}
.wcard .whead{display:flex; gap:10px; align-items:flex-start}
.wcard .avatar{width:38px; height:38px; font-size:15px}
.wcard .ainfo{min-width:0}
.wcard .wname{font-weight:700; font-size:15px; line-height:1.35}
.wcard .wname .tag{margin-left:4px}
.wcard .wmeta{color:var(--muted); font-size:12.5px; line-height:1.7; margin-top:8px; word-break:break-all}
.wcard .abtns{margin-top:10px}
/* 内嵌登录直播画面 */
.loginshot{margin-top:12px; border-radius:16px; overflow:hidden; border:1px solid var(--border-soft);
  background:#000; outline:none}
.loginshot:focus{border-color:var(--accent)}
.loginshot img{display:block; width:100%; height:auto; cursor:crosshair}
/* 移动端打字转发框: 真 input 才能调起软键盘; 16px 防 iOS 聚焦自动缩放 */
.login-typebar{margin-top:10px}
.login-typebar input{font-size:16px}
.hidden{display:none !important}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="logo">m</div>
    <div class="brand">musehub<small>容器管理后台 · 派单服务</small></div>
    <div class="spacer"></div>
    <div class="seg" role="group" aria-label="外观模式">
      <button data-theme-btn="auto" aria-pressed="true">跟随系统</button>
      <button data-theme-btn="light" aria-pressed="false">浅色</button>
      <button data-theme-btn="dark" aria-pressed="false">深色</button>
    </div>
    <span class="pill off" id="keyPill">未登录</span>
    <button class="btn sm" id="refreshBtn" type="button">↻ 刷新</button>
    <button class="btn sm hidden" id="settingsBtn" type="button" title="账号设置">⚙️</button>
    <button class="btn sm ghost hidden" id="logoutBtn" type="button">退出</button>
  </div>

  <div class="hero">
    <p>领队、技师、代理、Key 都在这一个页面里。上传 Key 只认每位技师专属 Key（只存哈希、页面不显示明文）；发送 Key 跟着领队走。页面永不显示 Key 明文。</p>
  </div>

  <div class="card hidden" id="keyGate">
    <h2>登录管理后台</h2>
    <p class="sub">用后台账号登录（默认账号 admin / 密码 admin，第一次登录后必须改掉默认密码才能继续）。登录成功后本次会话不用再输。</p>
    <div class="field">
      <label for="loginUser">用户名</label>
      <input type="text" id="loginUser" placeholder="admin" autocomplete="username">
    </div>
    <div class="field">
      <label for="loginPass">密码</label>
      <input type="password" id="loginPass" placeholder="密码" autocomplete="current-password">
    </div>
    <div class="btnrow">
      <button class="btn primary" id="keyGoBtn" type="button">登录</button>
    </div>
    <div class="result bad hidden" id="keyErr"></div>
  </div>

  <div id="main" class="hidden">
    <div class="banner hidden" id="mustChangeBanner"><span>⚠️ 当前仍是默认口令，请先改掉后台密码（10–64 字）再继续使用。</span><button class="btn sm primary" id="mustChangeBtn" type="button">立即改密</button></div>
    <div class="grid4">
      <div class="stat"><div class="k">服务状态</div><div class="v" id="stService">—</div><div class="s" id="stServiceSub">—</div></div>
      <div class="stat"><div class="k">账号</div><div class="v" id="stAccounts">—</div><div class="s" id="stAccountsSub">—</div></div>
      <div class="stat"><div class="k">浏览器</div><div class="v" id="stBrowser">—</div><div class="s" id="stBrowserSub">—</div></div>
      <div class="stat"><div class="k">发送 Key · 领队</div><div class="v mono" id="stSendKey" style="font-size:16px">—</div><div class="s" id="stSendKeySub">—</div></div>
    </div>

    <div class="card" id="runCard">
      <h2>运行状态</h2>
      <div class="rungrid" id="runBody"></div>
    </div>

    <div class="card" id="accessCard">
      <h2>公网地址设置</h2>
      <p class="sub">技师/领队只经这个公网 HTTPS 地址回连。保存后新安装单立即按新地址生成。</p>
      <div class="fields2">
        <div class="field">
          <label for="accessPublicUrl">公网地址（必填，https）</label>
          <input type="text" id="accessPublicUrl" placeholder="https://你的域名:高位端口" autocomplete="off">
          <div class="hint" id="accessEffective">当前生效：—</div>
        </div>
      </div>
      <p class="note gray">公网直连需先在 Lucky 里做反向代理：只放行 API 路径（派单/上传/回单/入编/领队兑换等），后台页面与 /admin 接口不公开；防火墙只放行 Lucky 的端口，musehub 本身端口不要直接暴露公网。上传只认技师专属 Key。</p>
      <div class="btnrow">
        <button class="btn primary" id="accessSaveBtn" type="button">保存公网地址</button>
      </div>
      <div class="result hidden" id="accessResult"></div>
    </div>

    <div class="card lead" id="leaderCard">
      <h2>领队账号 <span class="tag">只有一位</span></h2>
      <p class="sub">在这里加的账号就是领队，位置决定身份。添加/设为领队后会自动派领队安装单，领队凭一次性口令拉配置包与发送 Key，装完确认后状态变「已配置」。存量领队不会自动收到安装单，需要时点「重派领队安装单」。</p>
      <div id="leaderBody"></div>
    </div>

    <div class="card" id="workersCard">
      <h2>技师列表 <span class="tag green" id="workersCount"></span></h2>
      <p class="sub">账号、状态、代理、Key 都在同一张卡片上。上传 Key 只认每位技师专属 Key，卡片上可轮换专属 Key。代理分组用“最小时延优先”，不做负载均衡。</p>
      <div class="toolbar">
        <input type="text" id="workerSearch" placeholder="搜名字 / 账号 / 代理" autocomplete="off">
        <select id="workerStatusFilter">
          <option value="">全部状态</option>
          <option value="工作中">工作中</option>
          <option value="待命">待命</option>
          <option value="离线">离线</option>
          <option value="未入编">未入编</option>
        </select>
        <span class="hint-inline" id="uploadKeyBar"></span>
      </div>
      <div class="wgrid" id="workersBody"></div>
      <h2 style="margin-top:22px">未入编账号 <span class="tag orange" id="unboardedCount"></span></h2>
      <p class="sub">用网页登录添加的账号会显示在这里。点一下就能设成技师，不用重新登录。</p>
      <div class="wgrid" id="unboardedBody"></div>
    </div>

    <div class="card" id="loginCard">
      <h2>添加账号 · 网页登录</h2>
      <p class="sub">加账号就是加技师，同一个动作，没有单独的“添加技师”按钮。不用再复制 cookie。</p>
      <div class="steps">
        <div class="step"><b>1</b>填账号标签、选身份</div>
        <div class="step"><b>2</b>点“开始网页登录”，后台在 NAS 上打开 muse.ai 登录页</div>
        <div class="step"><b>3</b>在下面的直播画面里直接登录</div>
        <div class="step"><b>4</b>登上后自动保存验证；设为技师后自动派安装单，技师凭一次性口令取自己的专属上传 Key</div>
      </div>
      <div class="fields2">
        <div class="field">
          <label for="labelInput">账号标签</label>
          <input type="text" id="labelInput" placeholder="例如 muse-03" autocomplete="off">
        </div>
        <div class="field">
          <label for="roleInput">身份</label>
          <select id="roleInput">
            <option value="worker">技师账号（专属上传 Key，安装单口令兑换）</option>
            <option value="leader">领队账号</option>
            <option value="none">仅添加账号（不设身份）</option>
          </select>
        </div>
      </div>
      <div class="field hidden" id="workerNameField">
        <label for="workerNameInput">技师名字</label>
        <input type="text" id="workerNameInput" placeholder="例如 88号技师" autocomplete="off">
        <div class="hint">不填就用账号标签当名字。名字和账号标签是分开的，靠账号 ID 关联，改一边不影响另一边。</div>
      </div>
      <div class="btnrow">
        <button class="btn primary" id="loginStartBtn" type="button">开始网页登录</button>
        <button class="btn" id="loginLinkBtn" type="button">生成一次性登录链接</button>
        <button class="btn hidden" id="loginLinkRevokeBtn" type="button">撤销未使用的链接</button>
      </div>
      <p class="sub hidden" id="loginLinkStatus"></p>
      <div class="result hidden" id="loginResult"></div>
      <div class="hidden" id="loginView">
        <p class="sub" id="loginStatus" style="margin-top:12px">正在打开 muse.ai 登录页…</p>
        <div class="loginshot" id="loginShotBox" tabindex="0"><img id="loginShot" alt="登录画面"></div>
        <div class="login-typebar"><input type="text" id="loginTypeInput" inputmode="text" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="enter" placeholder="点画面里的输入框后，在这里打字（手机点这里调键盘）" aria-label="登录输入转发"></div>
        <p class="hint-inline" id="loginFocusHint">还没点中输入框，请点一下画面里的输入框再打字</p>
        <div class="btnrow" style="margin-top:10px">
          <button class="btn danger" id="loginCancelBtn" type="button">取消登录</button>
        </div>
        <p class="hint-inline">点画面里的输入框，再在下方输入框打字（电脑也可直接打字）；点按钮用鼠标点。输入会立即转发到登录画面并清空，密码框自动掩码、不保留。一次只能登一个账号。</p>
      </div>
      <p class="note gray" style="margin-top:10px">登上后自动测试登录状态；登录态存在这个账号自己的浏览器 profile 里。10 分钟没登上会自动关闭。</p>
    </div>

    <footer>musehub · 派单 / 上传 / 回单。Key 永不以明文显示。<br>
    可选扩展（任务列表、成品库、自定义流程）按需在主 Muse 里另做，不强求。</footer>
  </div>
</div>

<div class="overlay" id="overlay"><div class="sheet" role="dialog" aria-modal="true">
  <div class="grab"></div>
  <h3 id="sheetTitle"></h3>
  <div id="sheetBody"></div>
  <div class="btnrow" id="sheetBtns" style="margin-top:16px"></div>
</div></div>
<div id="toasts"></div>

<script>
const $ = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));
let SESSION = localStorage.getItem('musehub-admin-session') || '';
let DATA = {status:null, accounts:[], workers:[], leader:null, access:null};
let MUST_CHANGE = false;
let ACCESS_DIRTY = false;
let PROXY_TEST = {}; // wid -> {ok, text, at}：代理测试结果常驻，直到下次测试或点 × 关闭

function esc(s){ return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function toast(msg){
  const t = document.createElement('div');
  t.className = 'toast'; t.textContent = msg;
  $('#toasts').appendChild(t);
  setTimeout(() => t.remove(), 3200);
}
async function api(path, opts){
  opts = opts || {};
  const res = await fetch(path, Object.assign({headers:{
    'Authorization': 'Bearer ' + SESSION, 'Content-Type': 'application/json'
  }}, opts));
  if(res.status === 401){
    SESSION = ''; localStorage.removeItem('musehub-admin-session');
    showGate('登录已过期，请重新登录'); throw new Error('unauthorized');
  }
  let data = {};
  try{ data = await res.json(); }catch(e){}
  if(res.status === 403 && data && data.must_change_password){
    showMustChange();
    throw new Error(data.detail || '请先改掉默认密码');
  }
  if(!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
  return data;
}
async function copyText(t){
  try{ await navigator.clipboard.writeText(t); return true; }
  catch(e){
    try{
      const ta = document.createElement('textarea');
      ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      const ok = document.execCommand('copy'); ta.remove(); return ok;
    }catch(e2){ return false; }
  }
}
/* ---- 外观：跟随系统 / 浅色 / 深色（默认跟随系统，存 localStorage） ---- */
function setTheme(mode){
  if(mode === 'dark') document.documentElement.setAttribute('data-theme','dark');
  else if(mode === 'light') document.documentElement.setAttribute('data-theme','light');
  else document.documentElement.removeAttribute('data-theme');
  localStorage.setItem('musehub-admin-theme', mode);
  $$('[data-theme-btn]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.themeBtn === mode)));
}
$$('[data-theme-btn]').forEach(b => b.addEventListener('click', () => {
  setTheme(b.dataset.themeBtn);
  if(b.dataset.themeBtn !== 'auto') toast('已切换' + b.textContent);
}));
setTheme(localStorage.getItem('musehub-admin-theme') || 'auto');
/* ---- 登录（用户名+密码） ---- */
function showGate(msg){
  $('#main').classList.add('hidden');
  $('#keyGate').classList.remove('hidden');
  $('#keyPill').textContent = '未登录';
  $('#keyPill').classList.add('off');
  $('#logoutBtn').classList.add('hidden');
  $('#settingsBtn').classList.add('hidden');
  if(msg){ const e = $('#keyErr'); e.textContent = msg; e.classList.remove('hidden'); }
}
function showMustChange(){
  MUST_CHANGE = true;
  enterMain();
  $('#mustChangeBanner').classList.remove('hidden');
  openCredentials($('#settingsBtn'));
}
function enterMain(){
  $('#keyGate').classList.add('hidden');
  $('#main').classList.remove('hidden');
  $('#keyPill').textContent = '已登录';
  $('#keyPill').classList.remove('off');
  $('#logoutBtn').classList.remove('hidden');
  $('#settingsBtn').classList.remove('hidden');
}
async function doLogin(){
  const user = $('#loginUser').value.trim();
  const pass = $('#loginPass').value;
  const err = $('#keyErr');
  if(!user || !pass){ err.textContent = '请把用户名和密码都填上'; err.classList.remove('hidden'); return; }
  err.classList.add('hidden');
  try{
    const res = await fetch('/admin/api/login', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({username: user, password: pass})});
    let data = {};
    try{ data = await res.json(); }catch(e){}
    if(!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
    SESSION = data.token; localStorage.setItem('musehub-admin-session', SESSION);
    $('#loginPass').value = '';
    if(data.must_change_password){ showMustChange(); return; }
    MUST_CHANGE = false;
    $('#mustChangeBanner').classList.add('hidden');
    await loadAll();
    enterMain();
  }catch(e){
    SESSION = ''; localStorage.removeItem('musehub-admin-session');
    err.textContent = e.message === '用户名或密码不对' ? '用户名或密码不对' : ('登录失败：' + e.message);
    err.classList.remove('hidden');
  }
}
async function doLogout(){
  try{ await api('/admin/api/logout', {method:'POST', body:'{}'}); }catch(e){}
  SESSION = ''; localStorage.removeItem('musehub-admin-session');
  showGate('');
  toast('已退出');
}
$('#keyGoBtn').addEventListener('click', doLogin);
$('#loginPass').addEventListener('keydown', e => { if(e.key === 'Enter') doLogin(); });
$('#loginUser').addEventListener('keydown', e => { if(e.key === 'Enter') doLogin(); });
$('#logoutBtn').addEventListener('click', doLogout);
$('#refreshBtn').addEventListener('click', () => loadAll().catch(()=>{}).then(()=>toast('已刷新')));
$('#roleInput').addEventListener('change', () => {
  $('#workerNameField').classList.toggle('hidden', $('#roleInput').value !== 'worker');
});
/* ---- 数据加载与渲染 ---- */
async function loadAll(){
  const [st, acc, wk, ld, ac] = await Promise.all([
    api('/admin/api/status'),
    api('/admin/api/accounts'),
    api('/admin/api/workers'),
    api('/admin/api/leader'),
    api('/admin/api/access'),
  ]);
  DATA.status = st; DATA.accounts = acc.accounts; DATA.workers = wk.workers; DATA.leader = ld.leader; DATA.access = ac;
  if(st.must_change_password){ showMustChange(); return; }
  renderAll();
  refreshLoginLinkStatus().catch(() => {});
}
function renderAccess(){
  const ac = DATA.access;
  if(!ac) return;
  if(!ACCESS_DIRTY){
    $('#accessPublicUrl').value = ac.public_url || '';
  }
  $('#accessEffective').textContent = '当前生效：公网直连 ' + (ac.effective_url || '未配置') + ' · 无代理';
}
async function saveAccess(){
  const res = $('#accessResult');
  try{
    const r = await api('/admin/api/access', {method:'POST', body: JSON.stringify({
      public_url: $('#accessPublicUrl').value.trim()})});
    DATA.access = r; ACCESS_DIRTY = false; renderAccess();
    res.textContent = '✓ 已保存，新安装单将按公网直连生成（生效地址：' + (r.effective_url || '未配置') + '）';
    res.className = 'result ok'; res.classList.remove('hidden');
    toast('公网地址已保存');
  }catch(e){
    res.textContent = '✗ 保存失败：' + e.message; res.className = 'result bad'; res.classList.remove('hidden');
  }
}
function statusTag(s){
  // 状态只有三态, 由系统自动算, 不让手动改: 工作中/待命/离线。
  return {'待命':'green','工作中':'orange','离线':'red'}[s] || 'gray';
}
function renderAll(){
  const st = DATA.status;
  $('#stService').innerHTML = st.status === 'ok' ? '<span class="dot"></span>正常' : (st.status === 'starting' ? '启动中' : '异常');
  $('#stServiceSub').textContent = '';
  $('#stAccounts').textContent = st.accounts_count + ' 个已导入';
  $('#stAccountsSub').textContent = '1 领队 + ' + st.workers_count + ' 技师 · ' + st.unboarded_count + ' 未入编';
  $('#stBrowser').textContent = st.browser.up ? '运行中' : '未启动';
  $('#stBrowserSub').textContent = st.browser.up ? 'Chromium · 按需附着页面' : '派单时自动启动';
  $('#stSendKey').textContent = st.send_key.masked;
  $('#stSendKeySub').textContent = '来源：' + (st.send_key.source === 'file' ? 'NAS key 文件' : '环境变量');
  renderLeader(); renderWorkers(); renderRun(); renderAccess();
}
function renderLeader(){
  const ld = DATA.leader;
  const acc = ld.account;
  const el = $('#leaderBody');
  el.innerHTML =
    '<div class="arow"><div class="avatar lead">领</div><div class="ainfo">' +
    '<div class="aname">' + esc(ld.label) + ' <span class="tag">领队</span>' +
    (acc ? ' <span class="tag green">已关联账号</span>' : ' <span class="tag gray">未关联账号</span>') +
    ' <span class="tag ' + ({'configured':'green','install_dispatched':'orange','failed':'red'}[ld.config_status] || 'gray') + '">' + esc(ld.config_status_label || '未配置') + '</span></div>' +
    (ld.config_detail ? '<div class="ameta">' + esc(ld.config_detail) + (ld.package_version ? ' · 包版本 ' + esc(ld.package_version) : '') + '</div>' : '') +
    (ld.package_available === false ? '<div class="ameta">领队配置包缺失：' + esc(ld.package_detail || '代码目录 leader/ 下没有文件') + '</div>' : '') +
    '<div class="ameta">' + (acc ? ('账号 ' + esc(acc.label) + ' · 来源 ' + esc(acc.source) + ' · ' + (acc.enabled ? '已启用' : '已停用')) : '未关联账号：先点「更换领队」选已导入账号，或在下方用网页登录添加领队账号（添加后自动派单），关联后才能派安装单') + ' · 不走代理（领队直连）</div>' +
    '<div class="akey">发送 Key <code title="点按复制">' + esc(ld.send_key_masked) + '</code>' +
    '<button class="btn sm" data-act="copy-send">复制</button>' +
    '<span class="tag gray">来源：' + (ld.send_key_source === 'file' ? 'NAS key 文件' : '环境变量') + '</span></div>' +
    '<div class="result" id="res-leader"></div>' +
    '</div><div class="abtns leader-actions">' +
    '<button class="btn primary" data-act="send-leader-install">重派领队安装单</button>' +
    (acc ? '<button class="btn sm" data-act="test-leader">测试</button>'
         : '<span class="hint-inline">未关联账号，关联后才能派送（点按钮看说明）</span>') +
    '<button class="btn sm warn" data-act="rotate-send">轮换</button>' +
    '<span class="hint-inline">只有 key 泄露、技师离队时才需要轮换，平时不用动。</span>' +
    '<button class="btn sm" data-act="edit-leader">编辑</button>' +
    '<button class="btn sm" data-act="change-leader">更换领队</button>' +
    '</div></div>';
  el.querySelector('[data-act="copy-send"]').addEventListener('click', async () => {
    try{ const d = await api('/admin/api/send-key'); (await copyText(d.key)) ? toast('发送 Key 已复制') : toast('复制失败，请手动复制'); }
    catch(e){ toast('复制失败：' + e.message); }
  });
  const t = el.querySelector('[data-act="test-leader"]');
  if(t) t.addEventListener('click', () => testLeader(t));
  const si = el.querySelector('[data-act="send-leader-install"]');
  if(si) si.addEventListener('click', async () => {
    const setRes = (ok, msg) => { const r = document.getElementById('res-leader');
      if(r){ r.className = 'result ' + (ok ? 'ok' : 'bad'); r.textContent = msg; } };
    if(!acc){
      const msg = ld.send_install_hint || '领队未关联账号，关联后才能派安装单';
      setRes(false, msg); toast(msg); return;
    }
    if(ld.config_status === 'configured' &&
       !confirm('领队已配置。重派会生成新口令（旧口令作废）并重新派安装单，确定重派？')) return;
    si.disabled = true; si.textContent = '派单中…';
    setRes(true, '正在派送领队安装单…');
    let ok = false, msg = '';
    try{
      const r = await api('/admin/api/leader/send-install', {method:'POST', body:'{}'});
      const reason = (r.install && r.install.reason) || '';
      ok = !!(r.install && r.install.dispatched);
      msg = ok ? '领队安装单已派，派送中；送达后状态为「安装单已派」，领队装完确认后变「已配置」'
        : '未派送：' + ({already_dispatching:'正在派送中，请稍候再看状态',
            already_configured:'领队已配置', not_leader:'当前领队已变更，请刷新后重试',
            no_account:'领队未关联账号，关联后才能派送',
            package_missing:'领队配置包缺失，补齐配置包后再重派',
            unavailable:'派单功能不可用（服务未就绪）'}[reason] || reason || '未知原因');
    }catch(e){ msg = '重派失败：' + e.message; }
    await loadAll().catch(()=>{});
    setRes(ok, msg); toast(msg);
  });
  el.querySelector('[data-act="rotate-send"]').addEventListener('click', rotateSendKey);
  el.querySelector('[data-act="edit-leader"]').addEventListener('click', e => editLeader(e.currentTarget));
  el.querySelector('[data-act="change-leader"]').addEventListener('click', e => changeLeader(e.currentTarget));
}
function workerCard(w){
  const proxy = w.proxy || null;
  const proxyLine = proxy ? ('代理 ' + esc(proxy.server) + (w.proxy_test && w.proxy_test.ok ? (' · 出口 ' + esc(w.proxy_test.exit_ip || '—')) : ' · 未测试')) : '直连（未配代理）';
  const sess = w.session_present === false ? '<span class="tag red">会话缺失</span>' : '<span class="tag green">已登录</span>';
  return '<div class="wcard"><div class="whead"><div class="avatar">' + esc(String(w.id).slice(0,2)) + '</div><div class="ainfo">' +
    '<div class="wname">' + esc(w.label) + ' <span class="tag ' + statusTag(w.status) + '">' + esc(w.status) + '</span> ' + sess + '</div>' +
    '<div class="wmeta">账号 ' + esc(w.account_label || w.label) + (w.account_source ? ' · 来源 ' + esc(w.account_source) : '') + (w.in_flight ? ' · 在途 ' + w.in_flight + ' 单' : '') + '</div>' +
    '<div class="wmeta">' + proxyLine + '</div>' +
    '<div class="akey">上传 Key <code>' + esc(w.upload_key_masked) + '</code>' +
    ({'worker':'<span class="tag green">专属 Key</span>','worker-legacy':'<span class="tag orange">专属 Key（旧明文）</span>','none':'<span class="tag orange">未设置</span>'}[w.upload_key_scope] || '<span class="tag orange">未设置</span>') + '</div>' +
    '<div class="result" id="res-' + esc(w.id) + '"></div>' +
    '</div></div><div class="abtns">' +
    '<button class="btn sm" data-act="test" data-wid="' + esc(w.id) + '">测试</button>' +
    '<button class="btn sm" data-act="test-proxy" data-wid="' + esc(w.id) + '">测试代理</button>' +
    (w.installed ? '<span class="tag green">已装好</span>' : '<button class="btn sm" data-act="send-install" data-wid="' + esc(w.id) + '">重派安装单</button>') +
    '<button class="btn sm" data-act="edit" data-wid="' + esc(w.id) + '">编辑</button>' +
    '<button class="btn sm warn" data-act="rotate-key" data-wid="' + esc(w.id) + '">' + (w.upload_key_scope === 'worker' ? '轮换专属 Key' : '生成专属 Key') + '</button>' +
    '<button class="btn sm danger" data-act="remove" data-wid="' + esc(w.id) + '">移除</button>' +
    '</div><div class="hint-inline" style="margin-top:8px">' + '专属 Key 只存哈希、页面不显示明文；轮换后需重派安装单让技师凭口令取新 Key。只有 key 泄露、技师离队时才需要轮换。' + '</div>' +
    (w.installed ? '' : '<div class="hint-inline" style="margin-top:8px">还没装好？安装单被安全检查拦住时按顺序处理：① 号主在该技师对话里本人确认后让他继续；② 还不行就重置该对话，再点「重派安装单」（新口令，旧的作废）；③ 仍装不上自检 hook，可先接受无 hook，用一单真实任务证明回单/传文件链路；④ 还不行就「移除」这位技师（账号变回未入编）或删账号后重新添加入编。不要改措辞反复试探安全检查。</div>') +
    '</div>';
}
function unboardedCard(a){
  return '<div class="wcard"><div class="whead"><div class="avatar idle">' + esc(String(a.label).slice(0,1)) + '</div><div class="ainfo">' +
    '<div class="wname">' + esc(a.label) + ' <span class="tag orange">未入编</span> <span class="tag gray">来源 ' + esc(a.source) + '</span></div>' +
    '<div class="wmeta">账号 ID ' + esc(a.id) + ' · ' + (a.enabled ? '已启用' : '已停用') + '</div>' +
    '</div></div><div class="abtns">' +
    '<button class="btn sm primary" data-act="onboard" data-aid="' + esc(a.id) + '">设为技师</button>' +
    '<button class="btn sm" data-act="mk-leader" data-aid="' + esc(a.id) + '">设为领队</button>' +
    (a.source === 'musehub' ? '<button class="btn sm danger" data-act="del-acc" data-aid="' + esc(a.id) + '">删除账号</button>' : '') +
    '</div></div>';
}
const STATUS_ORDER = {'工作中':0, '待命':1, '离线':2};
function renderWorkers(){
  const body = $('#workersBody');
  $('#workersCount').textContent = DATA.workers.length + ' 人';
  $('#uploadKeyBar').textContent = '只认专属 Key（卡片上轮换）';
  const q = ($('#workerSearch').value || '').trim().toLowerCase();
  const f = $('#workerStatusFilter').value;
  const matchQ = w => !q || [w.label, w.account_label, (w.proxy && w.proxy.server) || ''].join(' ').toLowerCase().indexOf(q) !== -1;
  let list = DATA.workers.slice();
  if(f && f !== '未入编') list = list.filter(w => w.status === f);
  if(f === '未入编') list = [];
  list = list.filter(matchQ);
  list.sort((a, b) => (STATUS_ORDER[a.status] ?? 9) - (STATUS_ORDER[b.status] ?? 9) || String(a.label).localeCompare(String(b.label), 'zh'));
  body.innerHTML = list.length ? list.map(workerCard).join('') : (DATA.workers.length ? '<p class="sub">没有符合筛选的技师。</p>' : '<p class="sub">还没有技师，在下面用网页登录添加账号，设成技师即可。</p>');
  body.querySelectorAll('[data-act="test"]').forEach(b => b.addEventListener('click', () => testWorker(b.dataset.wid, b)));
  body.querySelectorAll('[data-act="test-proxy"]').forEach(b => b.addEventListener('click', () => testProxy(b.dataset.wid, b)));
  body.querySelectorAll('[data-act="send-install"]').forEach(b => b.addEventListener('click', () => sendInstall(b.dataset.wid, b)));
  body.querySelectorAll('[data-act="edit"]').forEach(b => b.addEventListener('click', e => editWorker(b.dataset.wid, e.currentTarget)));
  body.querySelectorAll('[data-act="rotate-key"]').forEach(b => b.addEventListener('click', () => rotateWorkerUploadKey(b.dataset.wid)));
  body.querySelectorAll('[data-act="remove"]').forEach(b => b.addEventListener('click', () => removeWorker(b.dataset.wid)));
  Object.keys(PROXY_TEST).forEach(applyProxyTest);
  const un = DATA.accounts.filter(a => !a.onboarded);
  $('#unboardedCount').textContent = un.length + ' 个';
  const ub = $('#unboardedBody');
  const unList = (f === '' || f === '未入编') ? un.filter(a => !q || (a.label + ' ' + a.id).toLowerCase().indexOf(q) !== -1) : [];
  ub.innerHTML = unList.length ? unList.map(unboardedCard).join('') : (un.length ? '<p class="sub">没有符合筛选的未入编账号。</p>' : '<p class="sub">没有未入编的账号。</p>');
  ub.querySelectorAll('[data-act="onboard"]').forEach(b => b.addEventListener('click', e => onboardAccount(b.dataset.aid, e.currentTarget)));
  ub.querySelectorAll('[data-act="mk-leader"]').forEach(b => b.addEventListener('click', () => setLeaderByAccount(b.dataset.aid)));
  ub.querySelectorAll('[data-act="del-acc"]').forEach(b => b.addEventListener('click', () => deleteAccount(b.dataset.aid)));
}
function renderRun(){
  const st = DATA.status;
  $('#runBody').innerHTML =
    '<div class="runitem"><span class="k">sender 健康</span><span class="v">' + (st.status === 'ok' ? '正常' : esc(st.status)) + '</span></div>' +
    '<div class="runitem"><span class="k">回单队列</span><span class="v">待处理 ' + st.reports_queued + '</span></div>' +
    '<div class="runitem"><span class="k">累计派单</span><span class="v">已完成 ' + st.sends.ok + ' / 共 ' + st.sends.total + '</span></div>' +
    '<div class="runitem"><span class="k">运行时间</span><span class="v">' + Math.round(st.uptime_s/3600*10)/10 + ' 小时</span></div>' +
    (st.sends.last_error ? '<div class="runerr">最近错误：' + esc(st.sends.last_error) + '</div>' : '');
}
/* ---- 锚点弹窗（编辑类表单用，跟在按钮下面；确认类仍用底部 sheet） ---- */
let POP = null;
function openPopover(anchor, title, bodyHtml, buttons){
  closePopover();
  const el = document.createElement('div');
  el.className = 'popover';
  el.innerHTML = '<div class="pop-title"><span></span><button class="pop-x" type="button" aria-label="关闭">\u00d7</button></div><div class="pop-body"></div><div class="btnrow pop-btns"></div>';
  el.querySelector('.pop-title span').textContent = title;
  el.querySelector('.pop-body').innerHTML = bodyHtml;
  const bb = el.querySelector('.pop-btns');
  (buttons || []).forEach(b => {
    const btn = document.createElement('button');
    btn.className = 'btn ' + (b.kind || ''); btn.textContent = b.text; btn.type = 'button';
    btn.addEventListener('click', () => b.onClick && b.onClick());
    bb.appendChild(btn);
  });
  const cancel = document.createElement('button');
  cancel.className = 'btn ghost'; cancel.textContent = '取消'; cancel.type = 'button';
  cancel.addEventListener('click', closePopover);
  bb.appendChild(cancel);
  el.querySelector('.pop-x').addEventListener('click', closePopover);
  document.body.appendChild(el);
  const r = anchor.getBoundingClientRect();
  const w = el.offsetWidth;
  let left = r.right + window.scrollX - w;
  left = Math.max(8 + window.scrollX, Math.min(left, window.scrollX + window.innerWidth - w - 8));
  el.style.left = left + 'px';
  el.style.top = (r.bottom + window.scrollY + 8) + 'px';
  POP = {el: el, anchor: anchor};
}
function closePopover(){ if(POP){ POP.el.remove(); POP = null; } }
document.addEventListener('click', e => {
  if(POP && !POP.el.contains(e.target) && !POP.anchor.contains(e.target)) closePopover();
});
/* ---- 弹窗 ---- */
function openSheet(title, bodyHtml, buttons){
  $('#sheetTitle').textContent = title;
  $('#sheetBody').innerHTML = bodyHtml;
  const bb = $('#sheetBtns'); bb.innerHTML = '';
  (buttons || []).forEach(b => {
    const btn = document.createElement('button');
    btn.className = 'btn ' + (b.kind || ''); btn.textContent = b.text; btn.type = 'button';
    btn.addEventListener('click', () => b.onClick && b.onClick());
    bb.appendChild(btn);
  });
  const cancel = document.createElement('button');
  cancel.className = 'btn ghost'; cancel.textContent = '取消'; cancel.type = 'button';
  cancel.addEventListener('click', closeSheet);
  bb.appendChild(cancel);
  $('#overlay').classList.add('open');
}
function closeSheet(){ $('#overlay').classList.remove('open'); }
$('#overlay').addEventListener('click', e => { if(e.target.id === 'overlay') closeSheet(); });
document.addEventListener('keydown', e => { if(e.key === 'Escape'){ closePopover(); closeSheet(); } });
function setRowResult(wid, ok, text){
  const el = document.getElementById('res-' + wid);
  if(!el) return;
  el.textContent = text; el.className = 'result ' + (ok ? 'ok' : 'bad');
}
/* ---- 动作 ---- */
async function testWorker(wid, btn){
  delete PROXY_TEST[wid];
  btn.disabled = true; const old = btn.textContent; btn.textContent = '测试中…';
  setRowResult(wid, true, '正在用该账号开页验证登录状态（只读，不发消息），请稍候…');
  try{
    const r = await api('/admin/api/workers/' + wid + '/test', {method:'POST', body:'{}'});
    setRowResult(wid, !!r.ok, (r.ok ? '✓ ' : '✗ ') + (r.detail || '') + (r.ms ? ('（' + r.ms + 'ms）') : ''));
  }catch(e){ setRowResult(wid, false, '✗ ' + e.message); }
  btn.disabled = false; btn.textContent = old;
}
async function sendInstall(wid, btn){
  btn.disabled = true; const old = btn.textContent; btn.textContent = '派送中…';
  setRowResult(wid, true, '正在重派安装单（后台发出，需主对话已建好才派得出去），请稍候…');
  try{
    const r = await api('/admin/api/workers/' + wid + '/send-install', {method:'POST', body:'{}'});
    const inst = r.install || {};
    setRowResult(wid, !!inst.dispatched, (inst.dispatched ? '✓ 安装单已触发派送（后台线程发出，派没派成看日志；技师收到后按单装脚本）' : '✗ 安装单未触发：请看 NAS 日志'));
  }catch(e){ setRowResult(wid, false, '✗ ' + e.message); }
  btn.disabled = false; btn.textContent = old;
}
async function testLeader(btn){
  btn.disabled = true; const old = btn.textContent; btn.textContent = '测试中…';
  const el = document.getElementById('res-leader');
  el.textContent = '正在验证领队账号登录状态（只读），请稍候…'; el.className = 'result';
  try{
    const r = await api('/admin/api/leader/test', {method:'POST', body:'{}'});
    el.textContent = (r.ok ? '✓ ' : '✗ ') + (r.detail || '') + (r.ms ? ('（' + r.ms + 'ms）') : '');
    el.className = 'result ' + (r.ok ? 'ok' : 'bad');
  }catch(e){ el.textContent = '✗ ' + e.message; el.className = 'result bad'; }
  btn.disabled = false; btn.textContent = old;
}
function proxyTestTime(){
  return new Date().toLocaleTimeString('zh-CN', {hour:'2-digit', minute:'2-digit', hour12:false});
}
function applyProxyTest(wid){
  const t = PROXY_TEST[wid];
  const el = document.getElementById('res-' + wid);
  if(!el) return;
  if(!t){ el.innerHTML = ''; el.className = 'result'; return; }
  el.innerHTML = '<span style="color:' + (t.ok ? 'var(--green)' : 'var(--red)') + '">' + esc(t.text) + '</span>' +
    ' <span style="color:var(--muted)">· ' + esc(t.at) + '</span>' +
    ' <button class="btn sm ghost" data-act="dismiss-proxy" type="button" style="padding:2px 9px" title="关闭这条结果">\u00d7</button>';
  el.className = 'result';
  el.querySelector('[data-act="dismiss-proxy"]').addEventListener('click', () => {
    delete PROXY_TEST[wid]; applyProxyTest(wid);
  });
}
async function testProxy(wid, btn){
  btn.disabled = true; const old = btn.textContent; btn.textContent = '测速中…';
  setRowResult(wid, true, '正在经该代理测连通性…');
  try{
    const r = await api('/admin/api/workers/' + wid + '/test-proxy', {method:'POST', body:'{}'});
    PROXY_TEST[wid] = r.ok
      ? {ok: true, text: '✓ 代理可用，出口 ' + (r.exit_ip || '—') + '，延迟 ' + r.latency_ms + 'ms', at: proxyTestTime()}
      : {ok: false, text: '✗ 代理不可用：' + (r.error_detail || r.error || ''), at: proxyTestTime()};
    applyProxyTest(wid);
    await loadAll(); // 列表重绘后把结果贴回去，不会一闪而过
    applyProxyTest(wid);
  }catch(e){
    PROXY_TEST[wid] = {ok: false, text: '✗ ' + e.message, at: proxyTestTime()};
    applyProxyTest(wid);
  }
  btn.disabled = false; btn.textContent = old;
}
function editWorker(wid, anchor){
  // 编辑技师: 只改名字、代理。状态不让手动改 (由系统自动算:
  // 在途有单=工作中, 没单且能联系上=待命, 联系不上=离线),
  // 所以这里不放状态下拉框。
  const w = DATA.workers.find(x => String(x.id) === String(wid));
  if(!w) return;
  const p = w.proxy || {};
  openPopover(anchor, '编辑 · ' + w.label,
    '<div class="field"><label>名字</label><input type="text" id="edName" value="' + esc(w.label) + '" placeholder="88号技师"></div>' +
    '<div class="field"><label>代理地址</label><input type="text" id="pxServer" value="' + esc(p.server || '') + '" placeholder="http://<NAS IP>:20201（留空 = 直连）"></div>' +
    '<div class="field"><label>用户名</label><input type="text" id="pxUser" value="' + esc(p.username || '') + '" placeholder="DBOND"></div>' +
    '<div class="field"><label>密码</label><input type="password" id="pxPass" placeholder="' + (p.has_password ? '留空 = 保留原密码' : '无密码可留空') + '"><div class="hint">留空保留原密码；填了就换成新的。</div></div>' +
    '<div class="field"><p class="note gray" style="margin:0">状态不用改：系统按在途单子自动算（工作中/待命/离线）。</p></div>',
    [{text:'保存', kind:'primary', onClick: async () => {
      const server = $('#pxServer').value.trim();
      const body = {label: $('#edName').value.trim(),
        proxy: server ? {server: server, username: $('#pxUser').value.trim(), password: $('#pxPass').value} : null};
      try{
        await api('/admin/api/workers/' + wid, {method:'POST', body: JSON.stringify(body)});
        closePopover(); toast('已保存'); await loadAll();
      }catch(e){ toast('保存失败：' + e.message); }
    }}]);
}
function rotateWorkerUploadKey(wid){
  // 轮换单个技师专属 Key: 只存哈希、不回明文; 轮换后重派安装单取新 Key。
  const w = DATA.workers.find(x => String(x.id) === String(wid));
  openSheet('轮换专属 Key · ' + (w ? w.label : wid),
    '<p style="font-size:14px; line-height:1.7; margin:0">只轮换这位技师的专属上传 Key，其他技师不受影响。旧 Key 立即失效；新 Key 只存哈希、页面不显示明文。</p>' +
    '<p style="font-size:12.5px; color:var(--muted); line-height:1.6; margin:8px 0 0">轮换后请重派安装单，让技师凭一次性口令取新 Key，才能继续传文件、推回单。只有 key 泄露、技师离队时才需要轮换。</p>',
    [{text:'确认轮换专属 Key', kind:'warn', onClick: async () => {
      try{
        const r = await api('/admin/api/workers/' + wid + '/rotate-upload-key', {method:'POST', body:'{}'});
        closeSheet(); toast(r.detail || '专属 Key 已轮换，请重派安装单'); await loadAll();
      }catch(e){ toast('轮换失败：' + e.message); }
    }}]);
}
function rotateSendKey(){
  openSheet('轮换发送 Key（领队）',
    '<p style="font-size:14px; line-height:1.7; margin:0">旧 Key 立即失效。轮换后领队需从 NAS 的 send-key.txt 读新 Key（SSH 读文件），面板里存的那份也要跟着换，否则派单会报 401。</p>' +
    '<p style="font-size:12.5px; color:var(--muted); line-height:1.6; margin:8px 0 0">只有 key 泄露、技师离队时才需要轮换，平时不用动。</p>',
    [{text:'确认轮换', kind:'warn', onClick: async () => {
      try{
        const r = await api('/admin/api/rotate-send-key', {method:'POST', body:'{}'});
        closeSheet(); toast('已轮换，新 Key：' + r.send_key_masked + '，请及时更新领队侧'); await loadAll();
      }catch(e){ toast('轮换失败：' + e.message); }
    }}]);
}
function editLeader(anchor){
  // 只改领队名字，不换账号。换账号用“更换领队”。
  const ld = DATA.leader;
  openPopover(anchor, '编辑领队',
    '<div class="field"><label>领队名字</label><input type="text" id="ldEditName" value="' + esc(ld.label || '') + '"></div>' +
    '<div class="field"><p class="note gray" style="margin:0">只改显示名字，不换账号、不动发送 Key。</p></div>',
    [{text:'保存', kind:'primary', onClick: async () => {
      const label = $('#ldEditName').value.trim();
      if(!label){ toast('名字不能为空'); return; }
      try{
        await api('/admin/api/leader', {method:'POST', body: JSON.stringify({account_id: ld.account_id, label: label})});
        closePopover(); toast('领队名字已改'); await loadAll();
      }catch(e){ toast('保存失败：' + e.message); }
    }}]);
}
function changeLeader(anchor){
  const opts = DATA.accounts.map(a =>
    '<option value="' + esc(a.id) + '"' + (DATA.leader.account_id === a.id ? ' selected' : '') + '>' +
    esc(a.label) + '（来源 ' + esc(a.source) + (a.onboarded ? ' · ' + (a.role === 'leader' ? '现任领队' : '已是技师') : ' · 未入编') + '）</option>').join('');
  openPopover(anchor, '更换领队',
    '<div class="field"><label>领队账号</label><select id="ldAcc"><option value="">— 不关联账号（只留名字）—</option>' + opts + '</select></div>' +
    '<div class="field"><label>领队名字</label><input type="text" id="ldName" value="' + esc(DATA.leader.label || '') + '"></div>' +
    '<div class="field"><p class="note gray" style="margin:0">领队只有一个，换了就换掉旧的。发送 Key 跟着领队身份走，不跟着账号名走。</p></div>',
    [{text:'保存领队', kind:'primary', onClick: async () => {
      const aid = $('#ldAcc').value || null;
      const label = $('#ldName').value.trim();
      try{
        await api('/admin/api/leader', {method:'POST', body: JSON.stringify({account_id: aid, label: label})});
        closePopover(); toast('领队已更换'); await loadAll();
      }catch(e){ toast('保存失败：' + e.message); }
    }}]);
  $('#ldAcc').addEventListener('change', () => {
    const a = DATA.accounts.find(x => x.id === $('#ldAcc').value);
    if(a) $('#ldName').value = a.label;
  });
}
function onboardAccount(aid, anchor){
  const a = DATA.accounts.find(x => x.id === aid);
  if(!a) return;
  openPopover(anchor, '设为技师 · ' + a.label,
    '<div class="field"><label>' + '技师名字</label>' +
    '<input type="text" id="obName" value="' + esc(a.label) + '">' +
    '<div class="hint">不填就用账号标签当名字。名字和账号标签是分开的，靠账号 ID 关联，改一边不影响另一边。上传 Key 是这位技师专属的，凭安装单一次性口令兑换。</div></div>',
    [{text:'设为技师并派安装单', kind:'primary', onClick: async () => {
      try{
        const r = await api('/admin/api/accounts/' + aid + '/onboard', {method:'POST', body: JSON.stringify({label: $('#obName').value.trim()})});
        closePopover(); toast('已设为技师，安装单已派，技师凭口令取专属 Key'); await loadAll();
      }catch(e){ toast('失败：' + e.message); }
    }}]);
}
async function setLeaderByAccount(aid){
  try{
    await api('/admin/api/accounts/' + aid + '/set-leader', {method:'POST', body:'{}'});
    toast('已设为领队'); await loadAll();
  }catch(e){ toast('失败：' + e.message); }
}
async function deleteAccount(aid){
  const a = DATA.accounts.find(x => x.id === aid);
  openSheet('删除账号 · ' + (a ? a.label : aid),
    '<p style="font-size:14px; line-height:1.7; margin:0">只删这个账号的登录会话（profile 目录一并删掉）。若它已是技师，技师配置一并移除（账号变回未入编的说法不适用，账号本身就没了）。</p>',
    [{text:'确认删除', kind:'danger', onClick: async () => {
      try{
        const r = await api('/admin/api/accounts/' + aid, {method:'DELETE'});
        closeSheet(); toast('账号已删除' + (r.removed_worker ? '（同时移除了技师 ' + r.removed_worker + '）' : '')); await loadAll();
      }catch(e){ toast('删除失败：' + e.message); }
    }}]);
}
function removeWorker(wid){
  const w = DATA.workers.find(x => String(x.id) === String(wid));
  openSheet('移除技师 · ' + (w ? w.label : wid),
    '<p style="font-size:14px; line-height:1.7; margin:0">只删 workers.json 里的配置，账号本身还在，会变回“未入编”，以后还能再设成技师。</p>',
    [{text:'确认移除', kind:'danger', onClick: async () => {
      try{
        await api('/admin/api/workers/' + wid, {method:'DELETE'});
        closeSheet(); toast('已移除'); await loadAll();
      }catch(e){ toast('移除失败：' + e.message); }
    }}]);
}
/* ---- 内嵌网页登录 ---- */
let LOGIN = {active:false, sessionId:null, timer:null, shotTimer:null};
/* login-type-input:start */
/* 移动端打字转发: 截图画面不是真 input, 手机不弹软键盘。
   画面下方放真 input 调键盘, 输入立即转发到 NAS 浏览器并清空,
   本地不保留内容; 密码字段由 syncLoginTypeInput 切掩码。 */
function attachLoginTypeInput(input, send){
  if(!input) return null;
  let composing = false;
  function flush(){
    const text = input.value;
    if(!text) return;
    input.value = '';
    send({type:'text', text:text});
  }
  function sendKey(key){ send({type:'key', key:key}); }
  input.addEventListener('compositionstart', () => { composing = true; });
  input.addEventListener('compositionend', () => { composing = false; flush(); });
  input.addEventListener('input', e => {
    if(composing || e.isComposing) return;
    flush();
  });
  input.addEventListener('beforeinput', e => {
    if(composing || e.isComposing) return;
    if(e.inputType === 'deleteContentBackward' && !input.value){
      e.preventDefault(); sendKey('Backspace');
    }else if(e.inputType === 'deleteContentForward' && !input.value){
      e.preventDefault(); sendKey('Delete');
    }else if(e.inputType === 'insertLineBreak' || e.inputType === 'insertParagraph'){
      e.preventDefault(); flush(); sendKey('Enter');
    }
  });
  input.addEventListener('paste', e => {
    const cd = e.clipboardData;
    const text = cd ? cd.getData('text') : '';
    if(text){ e.preventDefault(); flush(); send({type:'text', text:text}); }
  });
  input.addEventListener('keydown', e => {
    if(composing || e.isComposing || e.key === 'Process') return;
    if((e.ctrlKey || e.metaKey) && e.key.length === 1){
      const k = e.key.toLowerCase();
      if(k === 'v') return; // 粘贴走 paste 事件整段转发
      e.preventDefault(); flush();
      sendKey((e.metaKey ? 'Meta' : 'Control') + '+' + k);
      return;
    }
    if(e.altKey && e.key.length === 1){
      e.preventDefault(); flush(); sendKey('Alt+' + e.key.toLowerCase()); return;
    }
    switch(e.key){
      case 'Enter': e.preventDefault(); flush(); sendKey('Enter'); break;
      case 'Backspace':
        if(!input.value){ e.preventDefault(); sendKey('Backspace'); } break;
      case 'Delete':
        if(!input.value){ e.preventDefault(); sendKey('Delete'); } break;
      case 'Tab': e.preventDefault(); flush(); sendKey('Tab'); break;
      case 'Escape': e.preventDefault(); sendKey('Escape'); break;
      case ' ': e.preventDefault(); flush(); sendKey('Space'); break;
      case 'ArrowLeft': case 'ArrowRight': case 'ArrowUp': case 'ArrowDown':
      case 'Home': case 'End': case 'PageUp': case 'PageDown':
        e.preventDefault(); flush(); sendKey(e.key); break;
    }
  });
  return {flush: flush, clear: function(){ input.value = ''; }};
}
function syncLoginTypeInput(input, focus){
  if(!input) return;
  const isPw = !!(focus && focus.type === 'password');
  const want = isPw ? 'password' : 'text';
  if(input.type !== want) input.type = want;
  const ph = (focus && focus.placeholder) || '';
  input.inputMode = (!isPw && /mail|邮箱/i.test(ph)) ? 'email' : 'text';
  input.placeholder = isPw
    ? '在这里输入密码（掩码显示，立即转发并清空）'
    : '点画面里的输入框后，在这里打字（手机点这里调键盘）';
}
/* login-type-input:end */
const loginTypeCtl = attachLoginTypeInput($('#loginTypeInput'), cmd => {
  if(!LOGIN.active || !LOGIN.sessionId) return;
  api('/admin/api/login-session/input', {method:'POST', body: JSON.stringify(cmd)}).catch(()=>{});
});
function loginForm(){
  return {label: $('#labelInput').value.trim(),
    role: $('#roleInput').value,
    worker_label: $('#workerNameInput').value.trim()};
}
function loginResult(ok, text){
  const res = $('#loginResult');
  res.textContent = text; res.className = 'result ' + (ok ? 'ok' : 'bad'); res.classList.remove('hidden');
}
function showLoginView(show){
  $('#loginView').classList.toggle('hidden', !show);
  if(!show){
    const img = $('#loginShot'); img.removeAttribute('src');
    if(loginTypeCtl) loginTypeCtl.clear();
    syncLoginTypeInput($('#loginTypeInput'), null);
  }
}
function stopLoginPoll(){
  LOGIN.active = false;
  if(LOGIN.timer){ clearInterval(LOGIN.timer); LOGIN.timer = null; }
  if(LOGIN.shotTimer){ clearInterval(LOGIN.shotTimer); LOGIN.shotTimer = null; }
}
async function pollLogin(){
  try{
    const r = await api('/admin/api/login-session');
    const s = r.session;
    if(!s){ stopLoginPoll(); showLoginView(false); return; }
    LOGIN.sessionId = s.session_id;
    const st = $('#loginStatus');
    const hint = $('#loginFocusHint');
    if(s.status === 'running' || s.status === 'waiting'){
      const left = Math.max(0, Math.round((s.expires_at - Date.now()/1000)/60));
      st.textContent = '登录进行中：在画面里登录 muse.ai（' + left + ' 分钟后自动关闭）';
      // 焦点提示：后端只回元素的 tag/type/placeholder，不回任何输入内容。
      if(hint){
        const f = s.last_focus;
        syncLoginTypeInput($('#loginTypeInput'), f);
        if(f && (f.tag === 'INPUT' || f.tag === 'TEXTAREA')){
          hint.textContent = '已点中输入框' + (f.placeholder ? '（' + f.placeholder + '）' : '') + '，在下方输入框打字';
        }else{
          hint.textContent = '还没点中输入框，请点一下画面里的输入框再打字';
        }
      }
    }else if(s.status === 'verifying'){
      st.textContent = '已登录，正在验证并保存账号…';
    }else if(s.status === 'done'){
      st.textContent = '✓ ' + (s.detail || '已保存');
      loginResult(true, '✓ ' + (s.detail || '已保存') + (s.result && s.result.worker ? '，已设为技师' : ''));
      stopLoginPoll(); showLoginView(false); await loadAll();
    }else{ // failed / cancelled / timeout
      st.textContent = '✗ ' + (s.detail || '登录结束');
      loginResult(false, '✗ ' + (s.detail || '登录结束'));
      stopLoginPoll(); showLoginView(false);
    }
  }catch(e){ /* 401 由 api() 处理跳登录；其它错误下一轮再试 */ }
}
async function refreshLoginShot(){
  if(!LOGIN.active) return;
  try{
    const res = await fetch('/admin/api/login-session/shot', {headers:{'Authorization':'Bearer ' + SESSION}});
    if(res.status === 204 || !res.ok) return;
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const img = $('#loginShot');
    const old = img.dataset.blobUrl;
    img.src = url; img.dataset.blobUrl = url;
    if(old) URL.revokeObjectURL(old);
  }catch(e){}
}
function startLoginPoll(){
  LOGIN.active = true;
  showLoginView(true);
  $('#loginStatus').textContent = '正在打开 muse.ai 登录页…';
  pollLogin();
  LOGIN.timer = setInterval(pollLogin, 1000);
  LOGIN.shotTimer = setInterval(refreshLoginShot, 1000);
  refreshLoginShot();
}
async function startLogin(){
  const f = loginForm();
  if(!f.label){ loginResult(false, '请先填账号标签'); return; }
  const btn = $('#loginStartBtn');
  btn.disabled = true; btn.textContent = '正在打开登录页…';
  try{
    const r = await api('/admin/api/login-session/start', {method:'POST', body: JSON.stringify(f)});
    LOGIN.sessionId = r.session.session_id;
    loginResult(true, '登录页已打开，在下面画面里登录 muse.ai。');
    startLoginPoll();
  }catch(e){ loginResult(false, '✗ 开始登录失败：' + e.message); }
  btn.disabled = false; btn.textContent = '开始网页登录';
}
async function createLoginLink(){
  const f = loginForm();
  if(!f.label){ loginResult(false, '请先填账号标签'); return; }
  const btn = $('#loginLinkBtn');
  btn.disabled = true; btn.textContent = '生成中…';
  try{
    const r = await api('/admin/api/login-link', {method:'POST', body: JSON.stringify(f)});
    const link = location.origin + r.path;
    let msg = '一次性登录链接已生成（10 分钟有效、用一次作废）：' + link + ' —— 把链接发给那个人，他自己点开登录。';
    if(r.replaced && r.replaced_labels && r.replaced_labels.length){
      msg += ' 旧链接已作废（' + r.replaced_labels.join('、') + '），不用等它过期。';
    }
    loginResult(true, msg);
    if(await copyText(link)) toast('登录链接已复制');
    refreshLoginLinkStatus();
  }catch(e){ loginResult(false, '✗ 生成链接失败：' + e.message); }
  btn.disabled = false; btn.textContent = '生成一次性登录链接';
}
async function refreshLoginLinkStatus(){
  const el = $('#loginLinkStatus'); const btn = $('#loginLinkRevokeBtn');
  if(!el || !btn) return;
  try{
    const r = await api('/admin/api/login-link');
    const p = r.pending;
    if(!p){ el.classList.add('hidden'); btn.classList.add('hidden'); return; }
    const left = Math.max(0, Math.round(p.expires_in_s / 60));
    el.textContent = '未使用的登录链接：' + p.label + '（还剩约 ' + left + ' 分钟' + (p.running ? '，朋友正在登录中' : '') + '）';
    el.classList.remove('hidden');
    if(p.running){ btn.classList.add('hidden'); } else { btn.classList.remove('hidden'); }
  }catch(e){ el.classList.add('hidden'); btn.classList.add('hidden'); }
}
async function revokeLoginLink(){
  const btn = $('#loginLinkRevokeBtn');
  btn.disabled = true;
  try{
    const r = await api('/admin/api/login-link/revoke', {method:'POST', body:'{}'});
    loginResult(true, r.revoked ? ('已撤销 ' + r.revoked + ' 条未使用的登录链接' + (r.revoked_labels && r.revoked_labels.length ? '（' + r.revoked_labels.join('、') + '）' : '') + '，旧链接点开即失效。') : '没有可撤销的未使用链接。');
  }catch(e){ loginResult(false, '✗ 撤销失败：' + e.message); }
  btn.disabled = false;
  refreshLoginLinkStatus();
}
async function cancelLogin(){
  try{ await api('/admin/api/login-session/cancel', {method:'POST', body:'{}'}); }catch(e){}
  stopLoginPoll(); showLoginView(false); loginResult(true, '已取消登录。');
}
$('#loginStartBtn').addEventListener('click', startLogin);
$('#loginLinkBtn').addEventListener('click', createLoginLink);
$('#loginLinkRevokeBtn').addEventListener('click', revokeLoginLink);
$('#loginCancelBtn').addEventListener('click', cancelLogin);
$('#loginShot').addEventListener('click', e => {
  if(!LOGIN.active || !LOGIN.sessionId) return;
  // 同步聚焦下方真输入框调起手机键盘; 桌面物理键盘也走它转发。
  const ti = $('#loginTypeInput');
  try{ ti.focus({preventScroll:true}); }catch(e){ ti.focus(); }
  const img = e.currentTarget;
  const r = img.getBoundingClientRect();
  const scaleX = img.naturalWidth / r.width, scaleY = img.naturalHeight / r.height;
  const x = Math.round((e.clientX - r.left) * scaleX);
  const y = Math.round((e.clientY - r.top) * scaleY);
  // 输入请求即发即忘：不等接口返回，打字不排队、不卡顿。
  api('/admin/api/login-session/input', {method:'POST', body: JSON.stringify({type:'click', x:x, y:y})}).catch(()=>{});
});
// 鼠标移动转发（100ms 节流，只发最新位置）：光标/悬停能跟上。
let loginMoveLast = 0;
$('#loginShotBox').addEventListener('mousemove', e => {
  if(!LOGIN.active || !LOGIN.sessionId) return;
  const now = Date.now();
  if(now - loginMoveLast < 100) return;
  loginMoveLast = now;
  const img = $('#loginShot');
  if(!img.naturalWidth) return;
  const r = img.getBoundingClientRect();
  if(!r.width || !r.height) return;
  const x = Math.round((e.clientX - r.left) * img.naturalWidth / r.width);
  const y = Math.round((e.clientY - r.top) * img.naturalHeight / r.height);
  api('/admin/api/login-session/input', {method:'POST', body: JSON.stringify({type:'move', x:x, y:y})}).catch(()=>{});
});
$('#loginShotBox').addEventListener('keydown', e => {
  if(!LOGIN.active || !LOGIN.sessionId) return;
  if(e.key === 'F5') return;
  e.preventDefault();
  const mods = [];
  if(e.ctrlKey) mods.push('Control');
  if(e.metaKey) mods.push('Meta');
  if(e.altKey) mods.push('Alt');
  if(e.shiftKey && e.key.length > 1) mods.push('Shift');
  const key = e.key === ' ' ? 'Space' : e.key;
  const combo = mods.length ? mods.join('+') + '+' + key : key;
  // 输入请求即发即忘：不等接口返回，打字不排队、不卡顿。
  api('/admin/api/login-session/input', {method:'POST', body: JSON.stringify({type:'key', key:combo})}).catch(()=>{});
});
$('#loginShotBox').addEventListener('wheel', e => {
  if(!LOGIN.active || !LOGIN.sessionId) return;
  e.preventDefault();
  api('/admin/api/login-session/input', {method:'POST', body: JSON.stringify({type:'wheel', deltaY: e.deltaY})}).catch(()=>{});
}, {passive:false});
$('#workerSearch').addEventListener('input', renderWorkers);
$('#workerStatusFilter').addEventListener('change', renderWorkers);
async function saveCredentials(){
  const cur = $('#curPassInput').value;
  const nu = $('#newUserInput').value.trim();
  const np = $('#newPassInput').value;
  const np2 = $('#newPass2Input').value;
  const res = $('#credResult');
  if(!cur){ res.textContent = '请先输当前密码'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(!nu && !np){ res.textContent = '新用户名和新密码至少改一项'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(np && np !== np2){ res.textContent = '两次新密码不一致'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(MUST_CHANGE && !np){ res.textContent = '当前仍是默认口令，必须设置新密码（10–64 字）'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(np && (np.length < 10 || np.length > 64)){ res.textContent = '新密码 10–64 字'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(np && np === 'admin'){ res.textContent = '新密码不能是默认口令'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(np && nu && np === nu){ res.textContent = '新密码不能与用户名相同'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  try{
    const r = await api('/admin/api/change-credentials', {method:'POST', body: JSON.stringify({
      current_password: cur, new_username: nu, new_password: np})});
    res.textContent = '✓ 已保存，下次登录用新的用户名' + (r.username ? '（' + r.username + '）' : '') + '和密码';
    res.className = 'result ok'; res.classList.remove('hidden');
    $('#curPassInput').value = ''; $('#newUserInput').value = '';
    $('#newPassInput').value = ''; $('#newPass2Input').value = '';
    if(!r.must_change_password){
      MUST_CHANGE = false;
      $('#mustChangeBanner').classList.add('hidden');
      closePopover(); toast('密码已改，可以继续使用');
      await loadAll().catch(() => {}); enterMain();
    }
  }catch(e){
    res.textContent = '✗ 保存失败：' + e.message; res.className = 'result bad'; res.classList.remove('hidden');
  }
}
function openCredentials(anchor){
  openPopover(anchor, '账号设置',
    (MUST_CHANGE ? '<p class="note" style="margin:0 0 12px">当前仍是默认口令，必须先设置新密码（10–64 字，不能是默认口令、不能与用户名相同）才能继续使用后台。</p>' : '') +
    '<p class="note gray" style="margin:0 0 12px">后台登录的用户名和密码，两个都能改。改完立即生效，下次登录用新的。只改一项就把另一项留空。</p>' +
    '<div class="field"><label>当前密码</label><input type="password" id="curPassInput" placeholder="输当前密码确认是本人" autocomplete="current-password"></div>' +
    '<div class="field"><label>新用户名（留空 = 不改）</label><input type="text" id="newUserInput" maxlength="32" placeholder="例如 admin" autocomplete="off"></div>' +
    '<div class="field"><label>新密码（留空 = 不改，10–64 字，不能是默认口令/用户名）</label><input type="password" id="newPassInput" placeholder="新密码" autocomplete="new-password"></div>' +
    '<div class="field"><label>再输一次新密码</label><input type="password" id="newPass2Input" placeholder="确认新密码" autocomplete="new-password"></div>' +
    '<div class="result hidden" id="credResult"></div>',
    [{text:'保存账号', kind:'primary', onClick: saveCredentials}]);
}
$('#settingsBtn').addEventListener('click', e => openCredentials(e.currentTarget));
$('#mustChangeBtn').addEventListener('click', () => openCredentials($('#settingsBtn')));
$('#accessSaveBtn').addEventListener('click', saveAccess);
$('#accessPublicUrl').addEventListener('input', () => { ACCESS_DIRTY = true; });
/* ---- 启动 ---- */
if(SESSION){
  api('/admin/api/status').then(st => {
    if(st.must_change_password){ showMustChange(); return; }
    return loadAll().then(() => enterMain());
  }).catch(() => { /* showGate 已处理 */ });
}else{
  showGate('');
}
/* ---- 定时刷新：每 30 秒拉一次最新状态（登录后、页面可见时才拉） ---- */
setInterval(() => {
  if(!SESSION || document.hidden || MUST_CHANGE) return;
  loadAll().catch(() => {});
}, 30000);
document.addEventListener('visibilitychange', () => {
  if(!document.hidden && SESSION && !MUST_CHANGE) loadAll().catch(() => {});
});
</script>
</body>
</html>
'''

# ------------------------------------------------------------------
# 朋友一次性登录页 (独立页，不走后台登录，凭链接里的口令鉴权；
# __LOGIN_TOKEN__ 由 friend_login_page 换成真实口令)
# 只给看自己的登录画面，不给看后台；密码框本身是掩码显示。
# ------------------------------------------------------------------
LOGIN_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>musehub · 登录账号</title>
<style>
*{box-sizing:border-box}
body{margin:0; padding:0; font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif; background:#eef0f6; color:#1c1c1e; min-height:100vh}
@media (prefers-color-scheme: dark){ body{background:#0b0d14; color:#f5f5f7} }
.wrap{max-width:760px; margin:0 auto; padding:22px 16px 48px}
h1{font-size:22px; margin:0 0 8px}
p{color:#6b6b70; font-size:14px; line-height:1.7; margin:0 0 14px}
@media (prefers-color-scheme: dark){ p{color:#9a9aad} }
.btn{border:1px solid rgba(120,120,128,.25); background:#fff; color:#1c1c1e; font-size:14px; padding:10px 18px; border-radius:999px; cursor:pointer}
.btn.primary{background:#0a84ff; border-color:transparent; color:#fff; font-weight:600}
.btn.danger{background:rgba(255,59,48,.12); border-color:transparent; color:#ff3b30; font-weight:600}
.btn:disabled{opacity:.5; cursor:wait}
.btnrow{display:flex; gap:8px; flex-wrap:wrap; margin-top:12px}
.shot{margin-top:12px; border-radius:16px; overflow:hidden; border:1px solid rgba(120,120,128,.25); background:#000; outline:none}
.shot:focus{border-color:#0a84ff}
.shot img{display:block; width:100%; height:auto; cursor:crosshair}
.typebar{margin-top:10px}
.typebar input{width:100%; padding:11px 13px; border-radius:14px; font-size:16px; border:1px solid rgba(120,120,128,.35); background:#fff; color:#1c1c1e; font-family:inherit; outline:none}
@media (prefers-color-scheme: dark){ .typebar input{background:#1c1c22; color:#f5f5f7} }
.typebar input:focus{border-color:#0a84ff}
.status{font-size:14px; line-height:1.7; margin-top:12px}
.status.ok{color:#30d158} .status.bad{color:#ff3b30}
.hint{font-size:12.5px; color:#8e8e93; line-height:1.6; margin-top:10px}
.hidden{display:none !important}
</style>
</head>
<body>
<div class="wrap">
  <h1>musehub · 登录你的 Muse 账号</h1>
  <p>领队发给你的入编登录链接，10 分钟有效、用一次作废。点“开始登录”，在下面的画面里直接登录 muse.ai，登上后你的账号会自动保存为未入编，领队再把你设为技师。密码框只显示 •••。</p>
  <div class="btnrow" id="startRow">
    <button class="btn primary" id="startBtn" type="button">开始登录</button>
  </div>
  <div class="status" id="status"></div>
  <div class="hidden" id="view">
    <div class="shot" id="shotBox" tabindex="0"><img id="shot" alt="登录画面"></div>
    <div class="typebar"><input type="text" id="typeInput" inputmode="text" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="enter" placeholder="点画面里的输入框后，在这里打字（手机点这里调键盘）" aria-label="登录输入转发"></div>
    <p class="hint" id="focusHint">还没点中输入框，请点一下画面里的输入框再打字</p>
    <div class="btnrow">
      <button class="btn danger" id="cancelBtn" type="button">取消登录</button>
    </div>
    <p class="hint">点画面里的输入框，再在下方输入框打字（电脑也可直接打字）；点按钮用鼠标点。输入会立即转发到登录画面并清空，密码框自动掩码、不保留。一次只能登一个账号，10 分钟没登上会自动关闭。</p>
  </div>
</div>
<script>
const TOKEN = '__LOGIN_TOKEN__';
const $ = s => document.querySelector(s);
let ACTIVE = false, TIMER = null, SHOT_TIMER = null;
async function jget(path){
  const r = await fetch(path);
  let d = {};
  try{ d = await r.json(); }catch(e){}
  if(!r.ok) throw new Error((d && d.detail) || ('HTTP ' + r.status));
  return d;
}
async function jpost(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body || {})});
  let d = {};
  try{ d = await r.json(); }catch(e){}
  if(!r.ok) throw new Error((d && d.detail) || ('HTTP ' + r.status));
  return d;
}
function setStatus(text, cls){
  const el = $('#status');
  el.textContent = text; el.className = 'status' + (cls ? ' ' + cls : '');
}
function stopPoll(){
  ACTIVE = false;
  if(typeof typeCtl !== 'undefined' && typeCtl) typeCtl.clear();
  if(TIMER){ clearInterval(TIMER); TIMER = null; }
  if(SHOT_TIMER){ clearInterval(SHOT_TIMER); SHOT_TIMER = null; }
}
async function poll(){
  try{
    const r = await jget('/login/api/session/status?token=' + encodeURIComponent(TOKEN));
    const s = r.session;
    if(!s || s.status === 'idle'){ return; }
    if(s.status === 'running' || s.status === 'waiting'){
      setStatus('登录进行中：在画面里登录 muse.ai。');
      // 焦点提示：后端只回元素的 tag/type/placeholder，不回任何输入内容。
      const hint = $('#focusHint');
      if(hint){
        const f = s.last_focus;
        syncLoginTypeInput($('#typeInput'), f);
        if(f && (f.tag === 'INPUT' || f.tag === 'TEXTAREA')){
          hint.textContent = '已点中输入框' + (f.placeholder ? '（' + f.placeholder + '）' : '') + '，在下方输入框打字';
        }else{
          hint.textContent = '还没点中输入框，请点一下画面里的输入框再打字';
        }
      }
    }else if(s.status === 'verifying'){
      setStatus('已登录，正在验证并保存账号…');
    }else if(s.status === 'done'){
      setStatus('✓ ' + (s.detail || '已保存'), 'ok');
      setStatus($('#status').textContent + ' 领队会把你设为技师，留意对话里的安装单。', 'ok');
      stopPoll(); $('#view').classList.add('hidden');
    }else{
      setStatus('✗ ' + (s.detail || '登录结束'), 'bad');
      stopPoll(); $('#view').classList.add('hidden');
    }
  }catch(e){ setStatus('✗ ' + e.message, 'bad'); stopPoll(); }
}
async function refreshShot(){
  if(!ACTIVE) return;
  try{
    const r = await fetch('/login/api/session/shot?token=' + encodeURIComponent(TOKEN));
    if(r.status === 204 || !r.ok) return;
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const img = $('#shot');
    const old = img.dataset.blobUrl;
    img.src = url; img.dataset.blobUrl = url;
    if(old) URL.revokeObjectURL(old);
  }catch(e){}
}
$('#startBtn').addEventListener('click', async () => {
  const btn = $('#startBtn');
  btn.disabled = true; btn.textContent = '正在打开登录页…';
  try{
    await jpost('/login/api/session/start', {token: TOKEN});
    $('#startRow').classList.add('hidden');
    $('#view').classList.remove('hidden');
    setStatus('正在打开 muse.ai 登录页…');
    ACTIVE = true;
    poll();
    TIMER = setInterval(poll, 1000);
    SHOT_TIMER = setInterval(refreshShot, 1000);
    refreshShot();
  }catch(e){
    setStatus('✗ 开始登录失败：' + e.message, 'bad');
    btn.disabled = false; btn.textContent = '开始登录';
  }
});
$('#cancelBtn').addEventListener('click', async () => {
  try{ await jpost('/login/api/session/cancel', {token: TOKEN}); }catch(e){}
  stopPoll(); $('#view').classList.add('hidden');
  setStatus('已取消登录。');
});
$('#shot').addEventListener('click', e => {
  if(!ACTIVE) return;
  // 同步聚焦下方真输入框调起手机键盘; 桌面物理键盘也走它转发。
  const ti = $('#typeInput');
  try{ ti.focus({preventScroll:true}); }catch(e){ ti.focus(); }
  const img = e.currentTarget;
  const r = img.getBoundingClientRect();
  const sx = img.naturalWidth / r.width, sy = img.naturalHeight / r.height;
  // 输入请求即发即忘：不等接口返回，打字不排队、不卡顿。
  jpost('/login/api/session/input', {token: TOKEN, type:'click', x: Math.round((e.clientX - r.left) * sx), y: Math.round((e.clientY - r.top) * sy)}).catch(()=>{});
});
// 鼠标移动转发（100ms 节流，只发最新位置）：光标/悬停能跟上。
let shotMoveLast = 0;
$('#shotBox').addEventListener('mousemove', e => {
  if(!ACTIVE) return;
  const now = Date.now();
  if(now - shotMoveLast < 100) return;
  shotMoveLast = now;
  const img = $('#shot');
  if(!img.naturalWidth) return;
  const r = img.getBoundingClientRect();
  if(!r.width || !r.height) return;
  const x = Math.round((e.clientX - r.left) * img.naturalWidth / r.width);
  const y = Math.round((e.clientY - r.top) * img.naturalHeight / r.height);
  jpost('/login/api/session/input', {token: TOKEN, type:'move', x: x, y: y}).catch(()=>{});
});
$('#shotBox').addEventListener('keydown', e => {
  if(!ACTIVE) return;
  if(e.key === 'F5') return;
  e.preventDefault();
  const mods = [];
  if(e.ctrlKey) mods.push('Control');
  if(e.metaKey) mods.push('Meta');
  if(e.altKey) mods.push('Alt');
  if(e.shiftKey && e.key.length > 1) mods.push('Shift');
  const key = e.key === ' ' ? 'Space' : e.key;
  const combo = mods.length ? mods.join('+') + '+' + key : key;
  // 输入请求即发即忘：不等接口返回，打字不排队、不卡顿。
  jpost('/login/api/session/input', {token: TOKEN, type:'key', key: combo}).catch(()=>{});
});
$('#shotBox').addEventListener('wheel', e => {
  if(!ACTIVE) return;
  e.preventDefault();
  jpost('/login/api/session/input', {token: TOKEN, type:'wheel', deltaY: e.deltaY}).catch(()=>{});
}, {passive:false});
/* login-type-input:start */
/* 移动端打字转发: 截图画面不是真 input, 手机不弹软键盘。
   画面下方放真 input 调键盘, 输入立即转发到 NAS 浏览器并清空,
   本地不保留内容; 密码字段由 syncLoginTypeInput 切掩码。 */
function attachLoginTypeInput(input, send){
  if(!input) return null;
  let composing = false;
  function flush(){
    const text = input.value;
    if(!text) return;
    input.value = '';
    send({type:'text', text:text});
  }
  function sendKey(key){ send({type:'key', key:key}); }
  input.addEventListener('compositionstart', () => { composing = true; });
  input.addEventListener('compositionend', () => { composing = false; flush(); });
  input.addEventListener('input', e => {
    if(composing || e.isComposing) return;
    flush();
  });
  input.addEventListener('beforeinput', e => {
    if(composing || e.isComposing) return;
    if(e.inputType === 'deleteContentBackward' && !input.value){
      e.preventDefault(); sendKey('Backspace');
    }else if(e.inputType === 'deleteContentForward' && !input.value){
      e.preventDefault(); sendKey('Delete');
    }else if(e.inputType === 'insertLineBreak' || e.inputType === 'insertParagraph'){
      e.preventDefault(); flush(); sendKey('Enter');
    }
  });
  input.addEventListener('paste', e => {
    const cd = e.clipboardData;
    const text = cd ? cd.getData('text') : '';
    if(text){ e.preventDefault(); flush(); send({type:'text', text:text}); }
  });
  input.addEventListener('keydown', e => {
    if(composing || e.isComposing || e.key === 'Process') return;
    if((e.ctrlKey || e.metaKey) && e.key.length === 1){
      const k = e.key.toLowerCase();
      if(k === 'v') return; // 粘贴走 paste 事件整段转发
      e.preventDefault(); flush();
      sendKey((e.metaKey ? 'Meta' : 'Control') + '+' + k);
      return;
    }
    if(e.altKey && e.key.length === 1){
      e.preventDefault(); flush(); sendKey('Alt+' + e.key.toLowerCase()); return;
    }
    switch(e.key){
      case 'Enter': e.preventDefault(); flush(); sendKey('Enter'); break;
      case 'Backspace':
        if(!input.value){ e.preventDefault(); sendKey('Backspace'); } break;
      case 'Delete':
        if(!input.value){ e.preventDefault(); sendKey('Delete'); } break;
      case 'Tab': e.preventDefault(); flush(); sendKey('Tab'); break;
      case 'Escape': e.preventDefault(); sendKey('Escape'); break;
      case ' ': e.preventDefault(); flush(); sendKey('Space'); break;
      case 'ArrowLeft': case 'ArrowRight': case 'ArrowUp': case 'ArrowDown':
      case 'Home': case 'End': case 'PageUp': case 'PageDown':
        e.preventDefault(); flush(); sendKey(e.key); break;
    }
  });
  return {flush: flush, clear: function(){ input.value = ''; }};
}
function syncLoginTypeInput(input, focus){
  if(!input) return;
  const isPw = !!(focus && focus.type === 'password');
  const want = isPw ? 'password' : 'text';
  if(input.type !== want) input.type = want;
  const ph = (focus && focus.placeholder) || '';
  input.inputMode = (!isPw && /mail|邮箱/i.test(ph)) ? 'email' : 'text';
  input.placeholder = isPw
    ? '在这里输入密码（掩码显示，立即转发并清空）'
    : '点画面里的输入框后，在这里打字（手机点这里调键盘）';
}
/* login-type-input:end */
const typeCtl = attachLoginTypeInput($('#typeInput'), cmd => {
  if(!ACTIVE) return;
  jpost('/login/api/session/input', Object.assign({token: TOKEN}, cmd)).catch(()=>{});
});
poll(); // 打开页先看一次状态（刚结束的会话也能看到结果）
</script>
</body>
</html>
'''
