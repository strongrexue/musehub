#!/usr/bin/env python3
"""musehub 自带管理后台 (/admin)。

容器自带的基础配置后台 (iOS Liquid Glass 风格单页 + JSON API),
与 sender 同进程、同端口 (18611), 不另起容器、不依赖第三方中转服务。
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
  get/save/effective_access 读写。直连只应经 反向代理 反代放行
  API 路径, 后台本身不公开。
- sender 的派单接口仍用原来的 key 鉴权, 不动;
  后台内部调服务端功能时直接走服务端函数/服务端存的 key,
  不把 key 发给前端。
- 代理密码在接口里只返回 has_password, 编辑时留空即保留原密码。
- 日志里绝不出现 key/密码/cookie。

账号模型:
- 账号 = muse.ai 登录会话，登记在 /svcdata/accounts.json（只含
  id/label/enabled/profile，不含 cookie）。登录态存在 Chromium
  profile 里（/svcdata/profiles/<profile>/），由浏览器自己持久化；
  加账号走内嵌网页登录：服务器 上临时起浏览器，用户直接在画面里登录，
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
import unicodedata
import uuid
from datetime import datetime
from urllib.parse import urlparse

from fastapi import Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from login_session import (LoginBusyError, LoginSessionManager,
                           normalize_login_proxy, preflight_login_exit)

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
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(
        parent,
        f".{os.path.basename(path)}.{os.getpid()}."
        f"{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# 中文标点中对路径安全的合理字符 (全角, 非分隔符/通配符)
_SAFE_FILENAME_PUNCT = "._-、，。；：？！·…—《》〈〉「」『』【】（）％＋＠＃＆～"


def _safe_member_filename(name, fallback="file", max_len=100):
    """直写成员工作区的安全文件名: 保留中文/Unicode 字母数字与
    中文标点 (如 参考视频.mp4.001 原样), 路径分隔符与危险字符
    折成单个下划线, 去首尾点/下划线/连字符。旧正则双重转义
    把中文全打成下划线, 故抽此共享 helper 供三处直写共用。"""
    base = unicodedata.normalize(
        "NFC", str(name or "")).replace("\\", "/").rsplit("/", 1)[-1]
    out = []
    pending_us = False
    for ch in base:
        if ch.isalnum() or ch in _SAFE_FILENAME_PUNCT:
            if pending_us and out:
                out.append("_")
            pending_us = False
            out.append(ch)
        else:
            pending_us = True
    return "".join(out)[:max_len].strip("._-") or fallback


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
SESSIONS_FILE = os.environ.get("PMO_ADMIN_SESSIONS_FILE",
                               "/svcdata/admin-sessions.json")
# sha256(token) -> 登录时间戳。落盘持久（600，只存哈希不存明文）：
# 容器重启/部署后登录不失效，原生壳后台轮询不用开页面重登
# （owner 2026-12-17：还是要开页面通知）。
_ADMIN_SESSIONS = {}
_SESSIONS_LOCK = threading.Lock()


def _session_hash(token):
    return hashlib.sha256(str(token or "").encode()).hexdigest()


def _persist_sessions():
    try:
        os.makedirs(os.path.dirname(os.path.abspath(SESSIONS_FILE)),
                    exist_ok=True)
        _atomic_write_json(SESSIONS_FILE, dict(_ADMIN_SESSIONS))
    except Exception:  # noqa: BLE001
        pass


def _load_sessions():
    now = time.time()
    data = _read_json_file(SESSIONS_FILE)
    for h, ts in data.items():
        try:
            ts = float(ts)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(h, str) and len(h) == 64 \
                and now - ts <= ADMIN_SESSION_TTL:
            _ADMIN_SESSIONS[h] = ts


_load_sessions()


def _session_ts(token):
    if not token:
        return None
    return _ADMIN_SESSIONS.get(_session_hash(token))


def _drop_session(token):
    if not token:
        return
    with _SESSIONS_LOCK:
        if _ADMIN_SESSIONS.pop(_session_hash(token), None) is not None:
            _persist_sessions()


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
    with _SESSIONS_LOCK:
        _ADMIN_SESSIONS[_session_hash(token)] = time.time()
        while len(_ADMIN_SESSIONS) > 32:
            oldest = min(_ADMIN_SESSIONS, key=_ADMIN_SESSIONS.get)
            _ADMIN_SESSIONS.pop(oldest, None)
        _persist_sessions()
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
                           retry_wait_s=60, is_cancelled=None, proxy=None):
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
    test = test_account_fn(profile_dir, account_id, proxy, allow_empty=True,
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
        test = test_account_fn(profile_dir, account_id, proxy,
                               allow_empty=True,
                               is_cancelled=is_cancelled)
    return test


def _check_admin_session(authorization: str | None):
    """全部 /admin/api/* 接口的鉴权: Bearer session token。
    与 sender 的 key 鉴权完全分开, 后台登录不再用 PMO_SEND_KEY。"""
    now = time.time()
    expired = [h for h, ts in _ADMIN_SESSIONS.items()
               if now - ts > ADMIN_SESSION_TTL]
    if expired:
        with _SESSIONS_LOCK:
            for h in expired:
                _ADMIN_SESSIONS.pop(h, None)
            _persist_sessions()
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[7:].strip()
    ts = _session_ts(token)
    if ts is None or now - ts > ADMIN_SESSION_TTL:
        _drop_session(token)
        raise HTTPException(status_code=401, detail="bad session token")
    return token


def _load_leader(list_all_accounts):
    """领队记录 {account_id|None, label, notes, proxy}。
    proxy 是领队专属代理 (重登时可改, 登录/验证/协议同出口;
    没配 = None 直连)。没文件时默认指到 label 为 muse 的账号
    (现网主号); 没有则为空领队。"""
    d = _read_json_file(LEADER_FILE)
    aid = d.get("account_id")
    label = d.get("label")
    proxy = d.get("proxy") if isinstance(d.get("proxy"), dict) \
        and d["proxy"].get("server") else None
    if isinstance(aid, str) and aid:
        return {"account_id": aid,
                "label": label if isinstance(label, str) and label else aid,
                "notes": d.get("notes") if isinstance(d.get("notes"), str) else "",
                "proxy": proxy}
    if isinstance(label, str) and label:
        return {"account_id": None, "label": label, "notes": "",
                "proxy": proxy}
    for a in list_all_accounts():
        if a.get("label") == "muse":
            return {"account_id": a.get("id"), "label": "muse",
                    "notes": "", "proxy": None}
    return {"account_id": None, "label": "领队", "notes": "",
            "proxy": None}


def _save_leader(d, reset_proxy=False):
    """写 leader.json。默认保留已有专属代理；换领队/清空时
    reset_proxy=True 清掉旧代理，d 显式给 proxy 则以 d 为准。"""
    old=_read_json_file(LEADER_FILE);out=dict(d)
    if "proxy" not in out and not reset_proxy and isinstance(old.get("proxy"),dict):out["proxy"]=old["proxy"]
    _atomic_write_json(LEADER_FILE,out);return out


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
    # 统一账号成员层: 账号功能用 get_all_members/get_account_members,
    # 派单仍只用 get_workers。旧测试假 g 缺失时回退。
    get_account_members = g.get("get_account_members") or (
        lambda include_leader=False: get_workers())
    get_all_members = g.get("get_all_members") or (
        lambda: get_account_members(include_leader=True))
    get_member_config = g.get("get_member_config") or (
        lambda wid: (get_all_members() or {}).get(str(wid)))
    get_worker_configs = g.get("get_worker_configs") or get_workers
    load_session_for_member = g.get("load_session_for_member")
    _member_dispatch_fn = g.get("_member_dispatch") or g.get("_channel_dispatch")
    _dispatch_meta_fn = g.get("_dispatch_meta") or (lambda data: {
        k: data.get(k) for k in ("error", "status", "safe_to_fallback",
        "safe_to_retry", "uncertain", "duplicate_suspected")
        if isinstance(data, dict) and k in data})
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
    _public_worker = g["_public_worker"]
    get_in_flight = g.get("get_in_flight") or (lambda: {})
    MAX_MESSAGE_LEN = g.get("MAX_MESSAGE_LEN", 20000)
    _project_chat_session = g.get("project_chat_session")
    def _dedicated_proxy(login_proxy):
        """登录代理等于全局代理时不存专属, 之后跟随全局。"""
        try:
            gp = __import__("global_proxy").load_global_proxy()
        except Exception:  # noqa: BLE001
            gp = None
        return None if login_proxy == gp else login_proxy

    def _update_account_record(account_id, patch):
        accs = _load_accounts_file(LOCAL_ACCOUNTS_FILE)
        hit = None
        for acc in accs:
            if acc.get("id") == account_id:
                acc.update(patch)
                hit = acc
                break
        if hit is not None:
            _save_local_accounts(accs)
        return hit

    def _member_for_account(account_id):
        for wid, cfg in (get_account_members() or {}).items():
            if str(cfg.get("account_id") or "") == str(account_id):
                return wid, cfg
        return None, None

    def _proxy_from_body(raw, old_proxy):
        if raw is None:
            return None
        try:
            proxy = _normalize_proxy(raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"bad proxy: {e}")
        if isinstance(raw, dict) and raw.get("password") == "" and proxy:
            old = old_proxy or {}
            if old.get("password"):
                proxy["password"] = old["password"]
        return proxy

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
        role = "leader" if cfg.get("role") == "leader" else "member"
        dispatch_enabled = role != "leader"
        pub["id"] = str(wid)
        pub["member_id"] = str(wid)
        pub["worker_id"] = str(wid)
        pub["role"] = role
        pub["dispatch_enabled"] = dispatch_enabled
        pub["capabilities"] = list(cfg.get("capabilities") or [])
        pub["role_name"] = cfg.get("role_name") or ""
        pub["quota_tier"] = cfg.get("quota_tier") or ""
        pub["account_id"] = cfg.get("account_id") or ""
        if session_present is None:
            presence = list_session_presence()
            p = presence.get(wid, {}) if isinstance(presence, dict) else {}
            session_present = bool(p.get("present"))
        pub["session_present"] = session_present
        pub["status"] = "待命" if session_present else "离线"
        pub["in_flight"] = 0
        return pub

    def _accounts_view():
        """账号列表: 领队 + 统一成员, 无入编区分。"""
        leader = _load_leader(list_all_accounts)
        links = _worker_links()
        members = get_account_members() or {}
        by_account = {str(cfg.get("account_id")): (wid, cfg)
                      for wid, cfg in members.items()
                      if cfg.get("account_id")}
        out = []
        for a in list_all_accounts():
            aid = a.get("id")
            if leader.get("account_id") and aid == leader["account_id"]:
                role, member_id = "leader", "leader"
                wid = links.get(aid)
            elif aid in links:
                wid = links[aid]
                role, member_id = "member", wid
            else:
                role, wid = "member", None
                member_id = (by_account.get(str(aid), (None, {}))[0]
                             or a.get("member_id") or aid)
            out.append({"id": aid, "label": a.get("label"),
                        "source": a.get("source"),
                        "enabled": bool(a.get("enabled", True)),
                        "dispatch_enabled": role != "leader",
                        "role": role, "member_id": member_id,
                        "worker_id": wid})
        return out

    def _leader_view():
        leader = _load_leader(list_all_accounts)
        acc = _account_map().get(leader.get("account_id") or "")
        # 重登入口用: 专属代理 (密码只给 has_password) + 会话在不在
        proxy = leader.get("proxy")
        session_present = False
        if acc:
            full = next((a for a in _load_accounts_file(
                LOCAL_ACCOUNTS_FILE)
                if a.get("id") == acc.get("id")), None)
            if full:
                d = profile_dir_for_account(full)
                try:
                    session_present = bool(d) and os.path.isdir(d) \
                        and bool(os.listdir(d))
                except Exception:  # noqa: BLE001
                    session_present = False
        # 测代理结果与技师同规格: 只显示与当前生效出口相符的
        _eff = __import__("global_proxy").effective_proxy(
            dedicated=proxy)
        _eff_server = (_eff.get("server")
                       if isinstance(_eff, dict) else None) or "direct"
        _ptest = _load_proxy_tests().get("leader")
        if _ptest is not None and _ptest.get("proxy") != _eff_server:
            _ptest = None
        return {"account_id": leader.get("account_id"),
                "label": leader.get("label"),
                "notes": leader.get("notes") or "",
                "proxy": ({"server": proxy.get("server"),
                           "username": proxy.get("username") or "",
                           "has_password": bool(proxy.get("password"))}
                          if isinstance(proxy, dict)
                          and proxy.get("server") else None),
                "proxy_test": _ptest,
                "in_flight": 0,
                "session_present": session_present,
                "account": ({"id": acc.get("id"), "label": acc.get("label"),
                             "source": acc.get("source"),
                             "enabled": bool(acc.get("enabled", True))}
                            if acc else None),
                "send_key_masked": _mask_key(get_send_key()),
                "send_key_source": get_send_key_source()}

    # ---------- 内嵌网页登录 (替代已删掉的 cookie 导入) ----------
    # 一次只允许一个自用登录会话 (owner 2026-12-16: 朋友一次性
    # 链接与截图轮询已撤, 只留云端浏览器 noVNC 登录)。浏览器是
    # login_session.py 里临时起的
    # Chromium (复用 pw_engine.PlaywrightSender._launch，登录用小视口
    # 1280x860，派单仍用默认 1440x2400)，按需起、用完即关，平时零开销；
    # 登录成功以 profile 里出现 hatch_sess 为准，成功后由 _login_finalize
    # 跑现成的 MANAGER.test_account 验证、写账号、入编
    # (和原来导入账号走同一条路，只是登录态从浏览器里直接取，
    # 不再让人粘 cookie)。验证对新账号放宽：主对话暂无历史也算登录有效
    # （allow_empty），失败且是“没能进入主对话”或服务报错时等 60 秒重试一次；
    # 这在角色分支之前跑，纯加账号（不设身份）同样生效。密码框本身
    # 是掩码显示；浏览器跑在领队 服务器 上，信任基础与派单会话相同。
    def _validate_login_form(body):
        """云端登录表单校验：备注名、身份、成员名、岗位/职责。
        校验不过直接报 400；通过返回 (label, role, worker_label,
        responsibilities, position)。"""
        label = str(body.get("label", "")).strip()
        role = str(body.get("role", "member")).strip()
        worker_label = str(body.get("worker_label", "")).strip() or label
        if not label or len(label) > 50:
            raise HTTPException(
                status_code=400, detail="账号标签不能为空且不超过 50 字")
        if role in ("worker", "none", "account"):
            role = "member"
        if role not in ("member", "leader"):
            raise HTTPException(
                status_code=400, detail="role 必须是 member/leader")
        if label in {a["label"] for a in list_all_accounts()}:
            raise HTTPException(
                status_code=400, detail=f"账号标签已存在: {label}")
        if role == "member":
            if len(worker_label) > 50:
                raise HTTPException(
                    status_code=400, detail="技师名字不超过 50 字")
            if any(c["label"] == worker_label
                   for c in get_workers().values()):
                raise HTTPException(
                    status_code=400, detail=f"成员名字已存在: {worker_label}")
        responsibilities = str(body.get("responsibilities", "")).strip()[:200]
        position = str(body.get("position", "")).strip()[:50]
        return label, role, worker_label, responsibilities, position

    def _relogin_finalize(session):
        """存量重登收尾 (owner 2026-12-16): 复用原 profile 登录后
        跑验证; 通过才保存 (可能改过的) 专属代理, 之后派单/协议
        与登录同出口, 并触发额度/头像/历史刷新 (入编自动化同款,
        幂等)。不过不存代理、不动账号与技师配置, 原 profile 由
        login_session 保留不删。返回 (ok, detail, result|None)。"""
        member_id = getattr(session, "member_id", None) or ""
        try:
            _login_proxy = session.resolve_proxy()
        except Exception as e:
            return False, ("重新登录代理配置无效，未保存；"
                           "原 profile 已保留：" + str(e)), None
        test = _login_test_with_retry(
            MANAGER.test_account, session.profile_dir,
            session.account_id,
            is_cancelled=lambda: session.cancel_requested,
            proxy=_login_proxy)
        if test.get("error") == "cancelled":
            return False, "已取消", {"cancelled": True}
        if not test.get("ok"):
            return False, ("重新登录验证未通过，未保存代理；"
                           "原 profile 已保留，可再点重新登录："
                           + test.get("detail", "")), None
        if session.cancel_requested:
            return False, "已取消", {"cancelled": True}
        if member_id == "leader":
            leader = _load_leader(list_all_accounts)
            if leader.get("account_id") != session.account_id:
                return False, ("领队账号已变更，重新登录结果未保存；"
                               "原 profile 已保留"), None
            _gp = __import__("global_proxy").load_global_proxy()
            _save_leader({"account_id": session.account_id,
                          "label": leader.get("label") or session.label,
                          "notes": leader.get("notes") or "",
                          "proxy": (leader.get("proxy")
                                    if _login_proxy == _gp
                                    else _login_proxy)})
        else:
            member_cfg = get_member_config(member_id)
            if not member_cfg or str(member_cfg.get("account_id") or "") \
                    != str(session.account_id):
                return False, ("成员已不存在或账号已变更，重新登录结果未保存；"
                               "原 profile 已保留"), None
            dedicated = _dedicated_proxy(_login_proxy)
            if member_cfg.get("dispatch_enabled"):
                workers = get_workers()
                cfg = dict(workers.get(member_id) or {})
                if not (dedicated is None and not cfg.get("proxy")):
                    cfg["proxy"] = dedicated
                cfg["account_id"] = session.account_id
                workers[member_id] = cfg
                save_workers_config(workers)
                _update_account_record(session.account_id,
                                       {"member_id": member_id})
            else:
                _update_account_record(session.account_id, {
                    "member_id": member_id, "proxy": dedicated})
        refreshed = False
        return True, ("重新登录成功，登录测试通过；代理已保存，"
                      "登录/验证/派单同出口"
                      + ("，已触发额度/头像/历史刷新" if refreshed
                         else "")), {
            "relogin": True, "member_id": member_id,
            "account": {"id": session.account_id,
                        "label": session.label},
            "refresh_triggered": refreshed}

    def _login_finalize(session):
        """登录浏览器已完全关闭后调用 (登录会话的工作线程里)：
        跑现成的 MANAGER.test_account 验证，通过才写账号记录、入编；
        不过的不存账号 (profile 目录由 login_session 删掉)。
        存量重登走 _relogin_finalize (复用 profile, 永不删)。
        返回 (ok, detail, result|None)。"""
        if getattr(session, "mode", "new") == "relogin":
            return _relogin_finalize(session)
        label, role, worker_label = (session.label, session.role,
                                     session.worker_label)
        if label in {a["label"] for a in list_all_accounts()}:
            return False, f"账号标签已存在: {label}", None
        if role == "worker" and any(
                c["label"] == worker_label
                for c in get_workers().values()):
            return False, f"成员名字已存在: {worker_label}", None
        # 测试跑在角色分支之前：纯加账号（不设身份）同样走放宽测试，
        # 新账号主对话暂无历史也能保存；失败且是“没能进入主对话”或
        # 服务报错时等 60 秒重试一次（服务端暂时的 VM 故障或工作区
        # 尚未就绪，不是账号本身的问题）。
        # 取消一路传进去：用户在验证中点了取消，测试立刻中止，
        # 这里返回带 cancelled 标记的三元组，login_session 收到后把
        # 会话置 cancelled 并清理临时 profile、释放会话（新登录不再 409）。
        try:
            _login_proxy = session.resolve_proxy()
        except Exception as e:
            return False, "登录代理配置无效，账号未保存：" + str(e), None
        test = _login_test_with_retry(MANAGER.test_account,
                                      session.profile_dir,
                                      session.account_id,
                                      is_cancelled=lambda: session.cancel_requested,
                                      proxy=_login_proxy)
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
        dedicated = _dedicated_proxy(_login_proxy)
        member_id = session.account_id
        worker = None
        if role == "member":
            workers = get_workers()
            member_id = _next_worker_id(workers)
        acc_record = {"id": session.account_id, "label": label,
                      "profile": session.account_id, "enabled": True,
                      "member_id": member_id, "proxy": dedicated,
                      "personality": "",
                      "position": getattr(session, "position", ""),
                      "responsibilities": getattr(
                          session, "responsibilities", ""),
                      "notes": ""}
        accs = _load_accounts_file(LOCAL_ACCOUNTS_FILE)
        accs.append(acc_record)
        _save_local_accounts(accs)
        if role == "member":
            workers[member_id] = {"label": worker_label,
                            "proxy": dedicated,
                            "account_id": session.account_id,
                            "personality": "",
                            "position": getattr(session, "position", ""),
                            "responsibilities": getattr(
                                session, "responsibilities", ""),
                            "status": "待命", "notes": ""}
            save_workers_config(workers)
            worker = _admin_worker(member_id, workers[member_id])
        elif role == "leader":
            _save_leader({"account_id": session.account_id,
                          "label": label, "notes": "",
                          "proxy": dedicated},
                         reset_proxy=True)
            member_id = "leader"
        return True, ok_detail, {
            "account": {"id": session.account_id, "label": label,
                        "source": "musehub", "enabled": True,
                        "dispatch_enabled": role != "leader",
                        "role": role,
                        "member_id": member_id,
                        "worker_id": worker["id"] if worker else None},
            "worker": worker}

    _login_manager = LoginSessionManager(
        PROFILES_ROOT, on_logged_in=_login_finalize,
        proxy_provider=lambda: __import__('global_proxy').load_global_proxy())

    # ---------- 页面 ----------
    # 后台入口直达聊天 (owner 2026-12-18): 浏览器访问根路径或
    # /admin 都进 /admin/chats; 未登录时聊天页再跳 /?login=1 登录门,
    # 登录成功回聊天。GET / 要 JSON 时仍走服务信息接口。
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
            ts = _session_ts(tok)
            if ts is not None and time.time() - ts <= ADMIN_SESSION_TTL \
                    and _must_change_password():
                return JSONResponse(status_code=403, content={
                    "detail": "当前仍是默认口令，请先在设置里改掉后台密码"
                              "（10–64 字）再继续",
                    "must_change_password": True})
        if path == "/admin":
            return RedirectResponse(url="/admin/chats", status_code=302)
        if path == "/" and request.method == "GET":
            accept = request.headers.get("accept", "")
            if "text/html" in accept.lower() and \
                    request.query_params.get("login") != "1":
                return RedirectResponse(url="/admin/chats",
                                        status_code=302)
            if "text/html" in accept.lower():
                from favicon_data import FAVICON_LINK, ICON_DATA_URI
                from pwa import DESKTOP_VIEWPORT, PWA_HEAD, PWA_SCRIPT
                return HTMLResponse(
                    ADMIN_HTML.replace("__FAVICON_LINK__", FAVICON_LINK)
                    .replace("__ICON_DATA_URI__", ICON_DATA_URI)
                    .replace("__DESKTOP_VIEWPORT__", DESKTOP_VIEWPORT)
                    .replace("__PWA_HEAD__", PWA_HEAD)
                    .replace("__PWA_SCRIPT__", PWA_SCRIPT),
                    headers={
                    "Cache-Control":
                    "no-store, no-cache, must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0",
                    "Clear-Site-Data": '"cache"'})
        resp = await call_next(request)
        # 后台页面内嵌 JS/CSS：禁止缓存旧版，避免改版后真机
        # 还跑旧脚本（owner 2026-12-16 三个点菜单点不动）
        if path.startswith("/admin") or path == "/":
            resp.headers["Cache-Control"] = \
                "no-store, no-cache, must-revalidate, max-age=0"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
            resp.headers["Clear-Site-Data"] = '"cache"'
        return resp

    app.add_middleware(BaseHTTPMiddleware, dispatch=_root_admin_middleware)

    from pwa import register_pwa
    register_pwa(app)
    try:
        from push_service import register_push_admin
        register_push_admin(app, {
            "check_session": _check_admin_session})
    except Exception as e:  # noqa: BLE001
        log.warning("webpush admin unavailable: %s", e)

    @app.get("/admin", include_in_schema=False)
    def admin_page():
        # /admin 直达聊天（owner 2026-12-18）。
        return RedirectResponse(url="/admin/chats", status_code=302)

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
        _drop_session(token)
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
                "workers_count": len(workers),
                "accounts_count": len(accounts),
                "members_count": len(get_all_members() or {}),
                "leader": _leader_view(),
                "send_key": {"masked": _mask_key(get_send_key()),
                             "source": get_send_key_source()},
                "must_change_password": _must_change_password(),
                "access": _access_view()}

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
        保存后立即生效。"""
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
        已有未完成会话自动接管取消，不等待、不报 409。"""
        _check_admin_session(authorization)
        (label, role, worker_label,
         responsibilities, position) = _validate_login_form(body)
        try:
            session = _login_manager.start(
                kind="admin", label=label, role=role,
                worker_label=worker_label, proxy=body.get("proxy"),
                responsibilities=responsibilities, position=position)
        except LoginBusyError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return {"ok": True, "session": session}

    @app.get("/admin/api/login-session")
    def admin_login_status(authorization: str | None = Header(default=None)):
        """当前自用登录会话状态。没有进行中的会话时返回最近一次
        已结束的会话，再没有就 session 为 null。"""
        _check_admin_session(authorization)
        session = _login_manager.current() or _login_manager.last()
        return {"ok": True, "session": session}

    @app.post("/admin/api/login-session/input")
    def admin_login_input(body: dict,
                          authorization: str | None = Header(default=None)):
        """把鼠标 / 键盘 / 滚轮指令转发进登录浏览器。
        body: {session_id, type: click|key|text|wheel, ...}。"""
        _check_admin_session(authorization)
        cur = _login_manager.current_full()
        if cur is None:
            raise HTTPException(status_code=404, detail="没有进行中的登录会话")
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

    @app.post("/admin/api/login-session/control")
    def admin_login_control(body: dict,
                            authorization: str | None = Header(default=None)):
        """登录窗工具栏: restart 重开浏览器 / clear 清缓存重登
        (新账号=新临时 profile; 存量重登=清原 profile 内容后
        复用同一目录, 这是唯一清存量数据的入口) / renew 静默
        续期 (延长会话, profile 保活不抓 Cookie) / close 关闭。
        重登会话的 restart/clear 保持同一成员/账号/profile。"""
        _check_admin_session(authorization)
        action = str((body or {}).get("action") or "").strip()
        cur = _login_manager.current_full()
        if action == "close":
            if cur is None:
                return {"ok": True, "closed": False}
            _login_manager.cancel(cur.session_id)
            return {"ok": True, "closed": True}
        if cur is None:
            raise HTTPException(status_code=404,
                                detail="没有进行中的登录会话")
        if action == "renew":
            cur.expires_at = max(cur.expires_at, time.time()) + 1800
            return {"ok": True, "action": action,
                    "expires_at": cur.expires_at,
                    "detail": "已静默续期 30 分钟（profile 保活）"}
        if action in ("restart", "clear"):
            label, role, worker_label = cur.label, cur.role, cur.worker_label
            responsibilities = getattr(cur, "responsibilities", "")
            position = getattr(cur, "position", "")
            proxy_provider = cur._proxy_provider
            # start 自动接管取消旧会话，不再等它收尾（最长曾等 30 秒）；
            # 同一 profile 的重登例外, start 内等旧浏览器关完再开。
            extra = {}
            if getattr(cur, "mode", "new") == "relogin":
                extra = {"mode": "relogin",
                         "member_id": cur.member_id,
                         "account_id": cur.account_id,
                         "profile_dir": cur.profile_dir,
                         "clear_profile_first": action == "clear"}
            try:
                session = _login_manager.start(
                    kind="admin", label=label, role=role,
                    worker_label=worker_label,
                    proxy_provider=proxy_provider,
                    responsibilities=responsibilities, position=position,
                    **extra)
            except LoginBusyError as e:
                raise HTTPException(status_code=409, detail=str(e))
            return {"ok": True, "action": action, "session": session}
        raise HTTPException(status_code=400,
                            detail="action 必须是 restart/clear/renew/close")

    # ---------- 存量重登 (登录失效/换专属代理时, owner 2026-12-16) ----------
    def _resolve_relogin(body):
        """解析重登目标: {member_id: 技师 id|"leader", proxy?}。
        proxy 缺省=用现有专属代理; null=直连; 对象=改后的代理
        (密码留空保留原密码)。返回 (member_id, label, acc,
        profile_dir, proxy)。找不到/格式不对抛 HTTPException。
        只解析不落盘: 代理成功验证后才保存 (见 _relogin_finalize)。"""
        body = body or {}
        member_id = str(body.get("member_id") or "").strip()
        if not member_id:
            raise HTTPException(status_code=400,
                                detail="member_id 不能为空")
        if member_id == "leader":
            leader = _load_leader(list_all_accounts)
            aid = leader.get("account_id")
            if not aid:
                raise HTTPException(
                    status_code=400,
                    detail="领队未关联任何账号，没法重新登录；"
                           "先用「添加技师」登录领队账号或更换领队")
            acc = next((a for a in _load_accounts_file(
                LOCAL_ACCOUNTS_FILE) if a.get("id") == aid), None)
            label = leader.get("label") or "领队"
            existing_proxy = leader.get("proxy")
        else:
            cfg = get_member_config(member_id)
            if cfg is None:
                raise HTTPException(status_code=404,
                                    detail="member not found")
            acc = (load_session_for_member(member_id, cfg)
                   if load_session_for_member else
                   load_session_for_worker(member_id, cfg))
            label = cfg.get("label") or member_id
            existing_proxy = cfg.get("proxy")
        if not acc or not acc.get("id"):
            raise HTTPException(
                status_code=400,
                detail="该成员没有可用的登录账号记录（账号可能已删），"
                       "没法重新登录")
        profile_dir = profile_dir_for_account(acc)
        if not profile_dir:
            raise HTTPException(status_code=400,
                                detail="该成员没有 profile 目录")
        if "proxy" not in body:
            proxy = existing_proxy or __import__(
                "global_proxy").load_global_proxy()
        elif body.get("proxy") is None:
            proxy = None
        else:
            raw = body.get("proxy")
            try:
                proxy = normalize_login_proxy(raw)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if proxy and isinstance(raw, dict) \
                    and raw.get("password") == "" \
                    and isinstance(existing_proxy, dict) \
                    and existing_proxy.get("password"):
                # 密码留空 = 保留原密码 (与编辑技师同口径)。
                proxy = {**proxy,
                         "password": existing_proxy["password"]}
        return member_id, label, acc, profile_dir, proxy

    @app.post("/admin/api/relogin/preflight")
    def admin_relogin_preflight(
            body: dict,
            authorization: str | None = Header(default=None)):
        """重登前预检: 走该成员 (可改后的) 专属代理或直连探
        muse.ai + auth.meta.com, 不开窗、不动 profile/登录态。
        任一不通 ok=False 并明示哪个域名。"""
        _check_admin_session(authorization)
        member_id, label, acc, profile_dir, proxy = \
            _resolve_relogin(body)
        pre = preflight_login_exit(proxy)
        return {"ok": pre["ok"], "member_id": member_id,
                "label": label, "exit_type": pre["exit_type"],
                "results": pre["results"], "detail": pre["detail"]}

    @app.post("/admin/api/relogin/start")
    def admin_relogin_start(
            body: dict,
            authorization: str | None = Header(default=None)):
        """打开存量重登登录窗: 复用原 profile (不清数据), 预检
        不通不开窗 (会话 failed 明示), 成功验证后保存代理并
        触发额度/头像/历史刷新。技师有在途任务时拒绝 (profile
        正被派单浏览器占用)。"""
        _check_admin_session(authorization)
        member_id, label, acc, profile_dir, proxy = \
            _resolve_relogin(body)
        if member_id != "leader" \
                and get_in_flight().get(member_id, 0) > 0:
            raise HTTPException(
                status_code=409,
                detail=f"{label} 有在途任务，profile 正被派单占用；"
                       "等任务结束后再重新登录")
        try:
            session = _login_manager.start(
                kind="admin", label=acc.get("label") or label,
                role="relogin", worker_label=label, proxy=proxy,
                mode="relogin", member_id=member_id,
                account_id=acc["id"], profile_dir=profile_dir)
        except LoginBusyError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return {"ok": True, "member_id": member_id, "label": label,
                "session": session}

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
        _mid, _mcfg = _member_for_account(account_id)
        _save_leader({"account_id": account_id, "label": acc["label"],
                      "notes": "",
                      "proxy": (_mcfg or {}).get("proxy")},
                     reset_proxy=changed)
        return {"ok": True, "leader": _leader_view()}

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
                         reset_proxy=True)
        return {"ok": True, "removed_worker": removed_worker}

    # ---------- 技师 ----------
    @app.get("/admin/api/workers")
    def admin_workers(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        tests = _load_proxy_tests()
        presence = list_session_presence()
        accounts = {a["id"]: a for a in list_all_accounts()}
        out = []
        for wid, cfg in (get_account_members() or {}).items():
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
        workers = get_worker_configs()
        if wid not in workers:
            cfg = get_member_config(wid)
            if not cfg or cfg.get("role") == "leader":
                raise HTTPException(status_code=404, detail="member not found")
            patch = {}
            if "label" in body:
                label = str(body["label"]).strip()
                if not label or len(label) > 50:
                    raise HTTPException(
                        status_code=400,
                        detail="成员名字不能为空且不超过 50 字")
                if any(a.get("id") != cfg.get("account_id")
                       and a.get("label") == label
                       for a in list_all_accounts()):
                    raise HTTPException(
                        status_code=400, detail=f"账号标签已存在: {label}")
                patch["label"] = label
            if "proxy" in body:
                patch["proxy"] = _proxy_from_body(body["proxy"],
                                                  cfg.get("proxy"))
            prof_patch = {k: body[k] for k in (
                "personality", "position", "responsibilities", "notes")
                if k in body}
            if prof_patch:
                patch.update(_normalize_profile({**cfg, **prof_patch}))
            for key in ("capabilities", "role_name", "quota_tier"):
                if key in body:
                    patch[key] = body[key]
            patch["member_id"] = wid
            if not _update_account_record(cfg.get("account_id"), patch):
                raise HTTPException(status_code=404,
                                    detail="account not found")
            return {"ok": True,
                    "worker": _admin_worker(wid, get_member_config(wid))}
        cur = dict(workers[wid])
        if "label" in body:
            label = str(body["label"]).strip()
            if not label or len(label) > 50:
                raise HTTPException(
                    status_code=400, detail="成员名字不能为空且不超过 50 字")
            if any(w != wid and c["label"] == label
                   for w, c in workers.items()):
                raise HTTPException(
                    status_code=400, detail=f"成员名字已存在: {label}")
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

    @app.post("/admin/api/workers/{wid}/test")
    def admin_worker_test(wid: str,
                          authorization: str | None = Header(default=None)):
        """测试一个技师的账号 (管理后台「测试」按钮): 用它的会话开一页、
        进主对话确认能正常加载, 不发消息。只读。"""
        _check_admin_session(authorization)
        cfg = get_member_config(wid)
        if cfg is None:
            raise HTTPException(status_code=404, detail="member not found")
        acc = (load_session_for_member(wid, cfg)
               if load_session_for_member else
               load_session_for_worker(wid, cfg))
        if not acc:
            return {"ok": False, "error": "no_session",
                    "detail": "该技师没有可用的登录会话 (账号可能未导入或已删)",
                    "ms": 0}
        return MANAGER.test_account(profile_dir_for_account(acc),
                                    acc.get("id"), __import__("global_proxy").effective_proxy(cfg))

    @app.post("/admin/api/workers/{wid}/test-proxy")
    def admin_worker_test_proxy(wid: str,
                                authorization: str | None = Header(default=None)):
        """测一个技师的代理 (管理后台「测试代理」按钮): 用它已存的代理
        (含密码, 不出服务端) 请求 generate_204 与 api.ipify.org。
        复用现有的 _run_curl_proxy_test, 结果同样存进
        proxy-test-state.json。代理不可用不回退直连。"""
        _check_admin_session(authorization)
        cfg = get_member_config(wid)
        if cfg is None:
            raise HTTPException(status_code=404, detail="member not found")
        proxy = __import__("global_proxy").effective_proxy(cfg)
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
        rec = {"account_id": aid, "label": label, "notes": ""}
        if "proxy" in body:
            # 领队编辑独立代理 (owner 2026-12-16 21:36, 与技师同
            # 规格): null=清专属走全局/直连; 密码留空保留原密码。
            # 保存进 leader.json, leader_proxy() 即时读, 登录/协议/
            # 额度/派单同出口。换账号未带 proxy 时 reset 清旧代理。
            raw = body["proxy"]
            if raw is None:
                rec["proxy"] = None
            else:
                try:
                    proxy = _normalize_proxy(raw)
                except ValueError as e:
                    raise HTTPException(
                        status_code=400, detail=f"bad proxy: {e}")
                if (isinstance(raw, dict)
                        and raw.get("password") == "" and proxy):
                    old_p = old_leader.get("proxy") or {}
                    if old_p.get("password"):
                        proxy["password"] = old_p["password"]
                rec["proxy"] = proxy
        _save_leader(rec, reset_proxy=changed)
        return {"ok": True, "leader": _leader_view()}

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
                                    acc.get("id"),
                                    __import__('global_proxy').effective_proxy(dedicated=leader.get('proxy')))

    @app.post("/admin/api/leader/test-proxy")
    def admin_leader_test_proxy(
            authorization: str | None = Header(default=None)):
        """测领队代理 (与技师 test-proxy 同款): 测当前生效出口
        (专属优先, 无专属走全局, 都没有直连), 结果存
        proxy-test-state.json 的 leader 项。不可用不回退。"""
        _check_admin_session(authorization)
        leader = _load_leader(list_all_accounts)
        proxy = __import__("global_proxy").effective_proxy(
            dedicated=leader.get("proxy"))
        result = _run_curl_proxy_test(proxy)
        out = {"ok": result["ok"], "worker": "leader",
               "proxy": proxy["server"] if proxy else "direct",
               "exit_ip": result.get("exit_ip"),
               "latency_ms": result.get("latency_ms"),
               "error": result.get("error"),
               "error_detail": result.get("error_detail"),
               "tested_at": datetime.now(CST).isoformat(
                   timespec="seconds")}
        state = _load_proxy_tests()
        state["leader"] = out
        _save_proxy_tests(state)
        return out

    # ---------- 自定义头像 (owner 2026-12-16, 参考设计) ----------
    @app.get("/admin/api/avatars")
    def admin_avatars_get(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        from custom_avatar import default_gradient, get_avatars
        return {"ok": True, "avatars": get_avatars(),
                "defaults": {wid: default_gradient(wid)
                             for wid in (get_all_members() or {})}}

    @app.post("/admin/api/avatars/{wid}")
    def admin_avatar_post(wid: str, body: dict,
                          authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        from custom_avatar import set_avatar
        try:
            avatar = set_avatar(wid, body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "worker_id": wid, "avatar": avatar}

    @app.delete("/admin/api/avatars/{wid}")
    def admin_avatar_delete(wid: str,
                            authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        from custom_avatar import reset_avatar
        return {"ok": True, "worker_id": wid,
                "reset": reset_avatar(wid)}

    @app.post("/admin/api/rotate-send-key")
    def admin_rotate_send_key(authorization: str | None = Header(default=None)):
        """轮换发送 key (领队的 key): 生成新 key 写进 服务器 的 send-key.txt,
        旧 key 立即失效。轮换后领队需从 服务器 文件直接读新 key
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

    # ---------- 额度快照 (一期, quota_service.py) ----------
    @app.get("/admin/api/quota/snapshots")
    def admin_quota_snapshots(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        qs = g.get("_quota_service")
        if qs is None:
            return {"ok": False, "snapshots": {}, "updated_at": None}
        store = qs.load_snapshots()
        snaps = store.get("snapshots") or {}
        return {"ok": True, "updated_at": store.get("updated_at"),
                "snapshots": snaps,
                "distribution": qs.distribution(snaps),
                "warnings": {wid: qs.quota_warning(snap)
                             for wid, snap in snaps.items()}}

    @app.post("/admin/api/quota/refresh")
    def admin_quota_refresh(body: dict | None = None,
                            authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        fn = g.get("_quota_refresh_once")
        if not callable(fn):
            return {"ok": False, "error": "quota unavailable"}
        only = (body or {}).get("worker_id") or None
        threading.Thread(target=fn, args=(only,),
                         daemon=True).start()
        return {"ok": True, "started": True, "worker_id": only}

    # ---------- 模块挂载 ----------
    # admin.py 只留基础配置与挂载点, 各域模块在这里挂载;
    # 任一模块缺失只告警, 不拖垮旧后台。
    def _phase2_ctx():
        from admin_shell import render_shell as _render_shell
        return {"check_session": _check_admin_session,
                "get_workers": get_workers,
                "get_dispatch_workers": get_workers,
                "get_account_members": get_account_members,
                "get_all_members": get_all_members,
                "render_shell": _render_shell}

    try:
        from works_wall import register_works_admin
        _ctx = _phase2_ctx()
        _ctx["get_workers"] = get_all_members
        _ctx["deliveries_dir"] = g.get("DELIVERIES_DIR")
        register_works_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("works admin unavailable: %s", e)
    # ---------- 记忆 ----------
    try:
        from memory_hub import (register_memory_admin,
                                proto_memory_search_factory)
        _ctx = _phase2_ctx()
        _ctx["get_workers"] = get_all_members
        _manager = g.get("MANAGER")
        if _manager is not None:
            _ctx["proto_memory_search"] = proto_memory_search_factory(
                fetch_cookies=lambda wid: _manager.fetch_cookies(wid),
                get_workers=get_all_members,
                enabled_flag=(lambda worker_id=None: g["_proto_enabled"](worker_id)
                              if callable(g.get("_proto_enabled"))
                              else False))
        register_memory_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("memory admin unavailable: %s", e)
    # ---------- 私聊/群聊 ----------
    try:
        from private_chat import register_private_chat_admin
        _ctx = _phase2_ctx()
        _ctx["get_workers"] = get_account_members
        _ctx["dispatch_fn"] = _member_dispatch_fn
        # 群选项卡私聊点选镜像: group_chat 注册后填 holder。
        g["_OPTION_MIRROR"] = {}
        _ctx["option_choice_fn"] = (
            lambda wid, sid, text:
            (g.get("_OPTION_MIRROR") or {}).get("fn")
            and g["_OPTION_MIRROR"]["fn"](wid, sid, text))
        _mgr = g.get("MANAGER")
        _ctx["leader_history_provider"] = (
            _mgr.read_leader_history if _mgr is not None else None)
        _ctx["deliveries_dir"] = g.get("DELIVERIES_DIR")
        # 领队进私聊列表（owner 2026-12-16）：置顶 1 对 1，
        # 发送走领队 profile，不登记任务/不计派单，防回环。
        def _chat_leader():
            view = _leader_view()
            if not view.get("account_id"):
                return None
            quota = None
            _qs = g.get("_quota_service")
            if _qs is not None:
                try:
                    quota = ((_qs.load_snapshots() or {}).get("snapshots") or {}).get("leader")
                except Exception:  # noqa: BLE001
                    quota = None
            return {"label": view.get("label") or "领队",
                    "account_id": view.get("account_id"),
                    "status": ("待命" if view.get("session_present")
                               else "离线"),
                    "quota": quota}
        def _leader_dispatch(wid, message, session_id=None,
                             options=None):
            if isinstance(options, dict) and options.get("contract"):
                return {"ok": False, "channel": None, "task_id": None,
                        "session_id": session_id, "error": "leader_not_dispatch_target",
                        "status": "leader_not_dispatch_target", "safe_to_retry": True,
                        "uncertain": False,
                        "detail": "领队不能派任务契约，本条未发送"}
            view = _leader_view()
            manager = g.get("MANAGER")
            if manager is None or not view.get("account_id"):
                return {"ok": False, "channel": None,
                        "detail": "领队账号未关联，无法发送"}
            if session_id:
                # 旁聊只能走协议进该旁聊，绝不回退浏览器主对话
                # (owner 2026-12-16: 旁聊消息串到主会话真因)。
                proto = g.get("_proto_sidecar")
                if proto is None or not (
                        callable(g.get("_proto_enabled"))
                        and g["_proto_enabled"]("leader")):
                    return {"ok": False, "channel": None,
                            "session_id": session_id,
                            "detail": "协议已关闭，旁聊未发送（未改发主会话）"}
                pres = proto.send_via_proto(
                    "leader", message, session_id=session_id,
                    fetch_cookies=lambda w: manager.fetch_cookies(w),
                    proxy=(g["leader_proxy"]()
                           if callable(g.get("leader_proxy")) else None),
                    enabled=True)
                return {"ok": bool(pres.get("ok")),
                        "channel": "proto", "task_id": None,
                        "session_id": pres.get("session_id") or session_id,
                        "detail": ("旁聊已发送（不登记任务）"
                                   if pres.get("ok") else
                                   "旁聊发送失败，未改发主会话："
                                   + proto.friendly_send_error(pres)),
                        **_dispatch_meta_fn(pres)}
            out = manager.send_to_leader(
                view["account_id"], view.get("label") or "领队",
                message)
            return {"ok": bool(out.get("ok")),
                    "channel": "browser", "task_id": None,
                    "detail": out.get("detail") or out.get("error")
                    or "领队主对话（不登记任务）",
                    **_dispatch_meta_fn(out)}
        _ctx["get_leader"] = _chat_leader
        _ctx["leader_dispatch_fn"] = _leader_dispatch
        _manager = g.get("MANAGER")
        if _manager is not None:
            _ctx["fetch_cookies"] = lambda wid: _manager.fetch_cookies(wid)
        # 文件直传转发 (owner 2026-12-18): 源成员 workspace
        # 字节经内存中转直写目标成员 workspace, 不落 服务器
        # 交付目录; 失败明确报错, 不拼文本路径假装转发。
        def _direct_forward(src_wid, target_wid, rel_path, name):
            proto = g.get("_proto_sidecar")
            manager = g.get("MANAGER")
            if proto is None or manager is None:
                return {"ok": False, "detail": "协议不可用，未直传"}

            def _proxy(wid):
                if str(wid) == "leader" and callable(
                        g.get("leader_proxy")):
                    return g["leader_proxy"]()
                cfg = (get_account_members() or {}).get(
                    str(wid)) or {}
                return __import__(
                    "global_proxy").effective_proxy(cfg)

            data = proto.download_member_file(
                src_wid, rel_path,
                fetch_cookies=lambda w: manager.fetch_cookies(w),
                proxy=_proxy(src_wid), enabled=True, timeout=300)
            if not data:
                return {"ok": False,
                        "detail": "源文件取不到，未直传"}
            if len(data) > 100 * 1024 * 1024:
                return {"ok": False, "detail": "文件超过直传上限"}
            import uuid as _uuid
            from datetime import datetime as _dt
            safe = _safe_member_filename(name)
            stamp = _dt.now().strftime("%Y%m%d%H%M%S")
            dest_rel = (f"workspace/user/files/forward-"
                        f"{stamp}-{_uuid.uuid4().hex[:6]}-{safe}")
            out = proto.write_member_file(
                target_wid, dest_rel, data,
                fetch_cookies=lambda w: manager.fetch_cookies(w),
                proxy=_proxy(target_wid), enabled=True)
            if not out.get("ok"):
                return out
            import hashlib as _hl
            digest = _hl.sha256(data).hexdigest()
            if out.get("size") != len(data) or (
                    out.get("sha256") and out["sha256"] != digest):
                return {"ok": False,
                        "detail": "直传后大小/哈希校验不一致"}
            return {"ok": True, "file": {
                "name": str(name or safe),
                "stored_name": dest_rel.rsplit("/", 1)[-1],
                "rel_path": dest_rel, "size": len(data),
                "sha256": digest, "direct": True}}
        _ctx["direct_forward_fn"] = _direct_forward

        # 字节直写成员工作区 (只留群聊文件落 服务器, 2026-12-18):
        # 私聊老板上传附件不再落交付目录, 经内存直写目标成员
        # workspace/user/files/, 返回 direct 引用随消息派发。
        def _direct_write(target_wid, name, data):
            proto = g.get("_proto_sidecar")
            manager = g.get("MANAGER")
            if proto is None or manager is None:
                return {"ok": False, "detail": "协议不可用，未直传"}
            if not data or len(data) > 100 * 1024 * 1024:
                return {"ok": False, "detail": "文件为空或超过直传上限"}
            import uuid as _uuid
            from datetime import datetime as _dt
            safe = _safe_member_filename(name)
            stamp = _dt.now().strftime("%Y%m%d%H%M%S")
            dest_rel = (f"workspace/user/files/inbox-"
                        f"{stamp}-{_uuid.uuid4().hex[:6]}-{safe}")
            if str(target_wid) == "leader" and callable(
                    g.get("leader_proxy")):
                _px = g["leader_proxy"]()
            else:
                _cfg = (get_account_members() or {}).get(
                    str(target_wid)) or {}
                _px = __import__(
                    "global_proxy").effective_proxy(_cfg)
            out = proto.write_member_file(
                target_wid, dest_rel, data,
                fetch_cookies=lambda w: manager.fetch_cookies(w),
                proxy=_px, enabled=True)
            if not out.get("ok"):
                return out
            import hashlib as _hl
            digest = _hl.sha256(data).hexdigest()
            if out.get("size") != len(data) or (
                    out.get("sha256") and out["sha256"] != digest):
                return {"ok": False,
                        "detail": "直传后大小/哈希校验不一致"}
            return {"ok": True, "file": {
                "name": str(name or safe),
                "stored_name": dest_rel.rsplit("/", 1)[-1],
                "rel_path": dest_rel, "size": len(data),
                "sha256": digest, "direct": True}}
        _ctx["direct_write_fn"] = _direct_write
        _ctx["protocol_enabled"] = (lambda worker_id=None: g["_proto_enabled"](worker_id)
                                    if callable(g.get("_proto_enabled"))
                                    else False)
        _ctx["enabled_flag"] = _ctx["protocol_enabled"]
        g["_PRIVATE_CHAT_HUB"] = register_private_chat_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("private chat admin unavailable: %s", e)

    # ---------- 群聊 (2026-12-17 owner: 入群自动专用旁聊
    # + @ 共享上下文 + 转派单; 群讨论不登记任务) ----------
    try:
        from group_chat import register_group_chat_admin
        _ctx = _phase2_ctx()
        _ctx["get_members"] = get_all_members
        _ctx["deliveries_dir"] = g.get("DELIVERIES_DIR")
        _gmanager = g.get("MANAGER")
        _gproto = g.get("_proto_sidecar")

        def _group_proxy(wid):
            if str(wid) == "leader" and callable(
                    g.get("leader_proxy")):
                return g["leader_proxy"]()
            cfg = (get_all_members() or {}).get(str(wid)) or {}
            return __import__("global_proxy").effective_proxy(cfg)

        def _group_create_session(wid, title):
            if _gproto is None or _gmanager is None:
                return {"ok": False, "detail": "协议不可用"}
            return _gproto.create_session(
                wid,
                fetch_cookies=lambda w: _gmanager.fetch_cookies(w),
                proxy=_group_proxy(wid), title=title, enabled=True,
                priority=1)

        def _group_archive_session(wid, session_id):
            if _gproto is None or _gmanager is None:
                return {"ok": False}
            return _gproto.archive_session(
                wid, session_id,
                fetch_cookies=lambda w: _gmanager.fetch_cookies(w),
                proxy=_group_proxy(wid), enabled=True)

        def _group_send(wid, message, session_id):
            if _gproto is None or _gmanager is None:
                return {"ok": False, "detail": "协议不可用"}
            expect_atts = any(k in str(message or "") for k in (
                "生成", "图片", "图", "视频", "音频", "文件",
                "附件", "海报", "封面"))
            return _gproto.send_via_proto(
                wid, message, session_id=session_id,
                fetch_cookies=lambda w: _gmanager.fetch_cookies(w),
                proxy=_group_proxy(wid), enabled=True,
                wait_reply=True, timeout_s=180.0, priority=1,
                expect_attachments=expect_atts)

        def _group_dispatch_task(wid, message, contract, idem):
            if isinstance(contract, dict):
                lines = []
                if contract.get("expected_output"):
                    lines.append("期望产出：" + contract["expected_output"])
                if contract.get("acceptance"):
                    lines.append("验收标准：" + contract["acceptance"])
                if lines:
                    message += chr(10)*2 + "【任务契约】" + chr(10) + chr(10).join(lines)
            body = {"worker": str(wid), "message": message,
                    "idempotency_key": idem}
            internal = g.get("_internal_send")
            if not callable(internal):
                return {"ok": False, "detail": "派单通道不可用"}
            _status, data = internal(body)
            return {"ok": bool(data.get("ok")),
                    "task_id": data.get("task_id"),
                    "detail": data.get("detail")
                    or data.get("error") or ""}

        def _group_fetch_member_file(wid, rel_path,
                                     expected_size=None):
            if _gproto is None or _gmanager is None:
                return None
            return _gproto.download_member_file(
                wid, rel_path,
                fetch_cookies=lambda w: _gmanager.fetch_cookies(w),
                proxy=_group_proxy(wid), enabled=True,
                timeout=300, expected_size=expected_size)

        def _group_direct_write(target_wid, name, data):
            # 群附件给成员用: 直写成员工作区, 不再复制进 服务器
            # 交付目录 (只留群聊文件本身落 服务器, 2026-12-18)。
            if _gproto is None or _gmanager is None:
                return {"ok": False, "detail": "协议不可用，未直传"}
            if not data or len(data) > 100 * 1024 * 1024:
                return {"ok": False, "detail": "文件为空或超过直传上限"}
            import uuid as _uuid
            from datetime import datetime as _dt
            safe = _safe_member_filename(name)
            stamp = _dt.now().strftime("%Y%m%d%H%M%S")
            dest_rel = (f"workspace/user/files/inbox-"
                        f"{stamp}-{_uuid.uuid4().hex[:6]}-{safe}")
            out = _gproto.write_member_file(
                target_wid, dest_rel, data,
                fetch_cookies=lambda w: _gmanager.fetch_cookies(w),
                proxy=_group_proxy(target_wid), enabled=True)
            if not out.get("ok"):
                return out
            import hashlib as _hl
            digest = _hl.sha256(data).hexdigest()
            if out.get("size") != len(data) or (
                    out.get("sha256") and out["sha256"] != digest):
                return {"ok": False,
                        "detail": "直传后大小/哈希校验不一致"}
            return {"ok": True, "file": {
                "name": str(name or safe),
                "stored_name": dest_rel.rsplit("/", 1)[-1],
                "rel_path": dest_rel, "size": len(data),
                "sha256": digest, "direct": True}}

        _ctx["direct_write_fn"] = _group_direct_write
        _ctx["group_file_access_fn"] = g.get(
            "_issue_group_file_access")
        _ctx["revoke_group_file_tokens_fn"] = g.get(
            "_revoke_group_file_tokens")
        _ctx["create_session_fn"] = _group_create_session
        _ctx["archive_session_fn"] = _group_archive_session
        _ctx["group_send_fn"] = _group_send
        _ctx["fetch_member_file_fn"] = _group_fetch_member_file
        _ctx["dispatch_task_fn"] = _group_dispatch_task
        if _gmanager is not None:
            try:
                from private_chat import (history_factory,
                                          sessions_factory)
                _ctx["history_fn"] = history_factory(
                    fetch_cookies=lambda wid: _gmanager.fetch_cookies(wid),
                    get_workers=get_all_members,
                    enabled_flag=(lambda worker_id=None: True))
                # 群专用旁聊建前先认领已有「群聊：群名」,
                # 只复用、不重复建、不建项目旁聊。
                _ctx["list_sessions_fn"] = sessions_factory(
                    fetch_cookies=lambda wid: _gmanager.fetch_cookies(wid),
                    get_workers=get_all_members,
                    enabled_flag=(lambda worker_id=None: True))
            except Exception:  # noqa: BLE001
                pass
        g["_GROUP_CHAT"] = register_group_chat_admin(app, _ctx)
        g.setdefault("_OPTION_MIRROR", {})["fn"] = (
            g["_GROUP_CHAT"].get(
                "mirror_private_option_choice"))
    except Exception as e:  # noqa: BLE001
        log.warning("group chat admin unavailable: %s", e)

    # ---------- Meta 原生定时 ----------
    # 站内定时已删: 只保留原生定时读取/操作所需的挂载与 ctx,
    # 不再注入 dispatch (站内到点发送无从触发)。
    try:
        from scheduled_hub import register_scheduled_admin
        _ctx = _phase2_ctx()
        _ctx["get_workers"] = get_account_members
        _ctx["protocol_enabled"] = (lambda worker_id=None: g["_proto_enabled"](worker_id)
                                    if callable(g.get("_proto_enabled"))
                                    else False)
        _manager = g.get("MANAGER")
        if _manager is not None:
            _ctx["fetch_cookies"] = (
                lambda wid: _manager.fetch_cookies(wid))
        g["_SCHEDULED_HUB"] = register_scheduled_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("scheduled admin unavailable: %s", e)
    # ---------- noVNC/五件套 ----------
    try:
        from vnc_login import register_vnc_admin
        _ctx = _phase2_ctx()
        def _get_vnc_stack():
            return _login_manager.current_vnc_stack()
        def _get_login_sid():
            cur = _login_manager.current_full()
            return cur.session_id if cur else None
        _ctx["get_vnc_stack"] = _get_vnc_stack
        _ctx["get_login_session_id"] = _get_login_sid
        _ctx["browse_manager"] = g.get("_browse_manager")
        register_vnc_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("vnc admin unavailable: %s", e)
    try:
        from five_files import register_five_files_admin
        _ctx = _phase2_ctx()
        # 领队五件套同弹窗 (owner 2026-12-16): get_workers 补领队
        # 条目, 协议 fs 出口跟领队专属代理 (没配则直连)。
        def _workers_with_leader():
            # 全局名单: 领队+统一成员。
            return get_all_members()
        _ctx["get_workers"] = _workers_with_leader
        _manager = g.get("MANAGER")
        if _manager is not None:
            _ctx["fetch_cookies"] = lambda wid: _manager.fetch_cookies(wid)
            _ctx["enabled_flag"] = (lambda worker_id=None: g["_proto_enabled"](worker_id)
                                    if callable(g.get("_proto_enabled"))
                                    else False)
        register_five_files_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("five files admin unavailable: %s", e)

    try:
        from fleet_control import register_fleet_admin
        _ctx = _phase2_ctx()
        _ctx["get_workers"] = _workers_with_leader
        _manager = g.get("MANAGER")
        if _manager is not None:
            _ctx["fetch_cookies"] = lambda wid: _manager.fetch_cookies(wid)
            _ctx["enabled_flag"] = (lambda worker_id=None: g["_proto_enabled"](worker_id)
                                    if callable(g.get("_proto_enabled"))
                                    else False)
        register_fleet_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("fleet control admin unavailable: %s", e)

    try:
        from fleet_extras import register_fleet_extras_admin
        _ctx = _phase2_ctx()
        _ctx["get_workers"] = _workers_with_leader
        _manager = g.get("MANAGER")
        if _manager is not None:
            _ctx["fetch_cookies"] = lambda wid: _manager.fetch_cookies(wid)
            _ctx["enabled_flag"] = (lambda worker_id=None: g["_proto_enabled"](worker_id)
                                    if callable(g.get("_proto_enabled"))
                                    else False)
        register_fleet_extras_admin(app, _ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("fleet extras admin unavailable: %s", e)

    try:
        from admin_shell import register_admin_shell
        register_admin_shell(app, {
            "check_session": _check_admin_session,
            "get_workers": get_all_members,
            "get_dispatch_workers": get_workers,
            "admin_worker": _admin_worker,
            "accounts_view": _accounts_view,
            "load_proxy_tests": _load_proxy_tests,
            "list_session_presence": list_session_presence,
            "list_all_accounts": list_all_accounts,
            "leader_view": _leader_view,
        })
    except ImportError:
        log.warning("admin_shell module missing; shell pages disabled, "
                    "legacy admin page unaffected")


# ------------------------------------------------------------------
# 页面 (单文件, iOS Liquid Glass 风格; 深浅色跟随系统 + 手动三档切换,
# 选择存 localStorage, 默认跟随系统)
# ------------------------------------------------------------------
ADMIN_HTML = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
__DESKTOP_VIEWPORT__
<title>musehub · 登录</title>__FAVICON_LINK____PWA_HEAD__
<script>(function(){try{var m=localStorage.getItem('musehub-theme');
if(m!=='light'&&m!=='dark'&&m!=='system')m='system';
var d=m==='dark'||(m==='system'&&window.matchMedia&&
matchMedia('(prefers-color-scheme: dark)').matches);
document.documentElement.dataset.themeMode=m;
document.documentElement.dataset.theme=d?'dark':'light';
}catch(e){document.documentElement.dataset.theme='light';}})();</script>
<style>
:root{--bg:#f4f4f7;--card:#fff;--text:#1c1c22;--muted:#8a8a96;
--border:#e6e6ee;--input-border:#d8d8e2;--label:#555;--btn:#17171d;
--btn-text:#fff;color-scheme:light}
html[data-theme="dark"]{--bg:#0b0d14;--card:#1c1c22;--text:#f5f5f7;
--muted:#9a9aad;--border:rgba(255,255,255,.14);
--input-border:rgba(255,255,255,.22);--label:#c7c7d1;--btn:#f5f5f7;
--btn-text:#17171d;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
background:var(--bg);color:var(--text);display:flex;min-height:100dvh;align-items:center;justify-content:center;padding:20px}
.card{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:30px 24px 26px;width:min(380px,100%);
box-shadow:0 10px 34px rgba(20,20,40,.08)}.head{text-align:center;margin-bottom:20px}
.head img{width:72px;height:72px;border-radius:18px;display:block;margin:0 auto 12px;
box-shadow:0 6px 20px rgba(60,80,220,.18)}
h1{font-size:20px;margin:0 0 4px}.sub{color:var(--muted);font-size:13px;margin:0}
label{display:block;font-size:13px;color:var(--label);margin:12px 0 5px}
input{width:100%;min-height:48px;border:1px solid var(--input-border);border-radius:12px;padding:10px 13px;font-size:16px;background:var(--card);color:var(--text)}
button{width:100%;min-height:50px;margin-top:18px;border:0;border-radius:13px;background:var(--btn);color:var(--btn-text);
font-size:16px;font-weight:600;cursor:pointer}button:disabled{opacity:.55}
.err{color:#b3261e;font-size:13px;min-height:18px;margin-top:10px}
</style></head><body>
<div class="card"><div class="head"><img src="__ICON_DATA_URI__" alt="">
<h1>musehub</h1><p class="sub">登录后进入 musehub。</p></div>
<label>用户名<input id="u" autocomplete="username"></label>
<label>密码<input id="p" type="password" autocomplete="current-password"></label>
<button id="go" type="button">登录</button>
<div class="err" id="err"></div></div>
<script>
const MH_THEME_LABEL = {system:'◐ 系统', light:'☀ 浅色', dark:'☾ 深色'};
function mhApplyTheme(){
  let m = 'system';
  try{ m = localStorage.getItem('musehub-theme') || 'system'; }catch(e){}
  if(m !== 'light' && m !== 'dark') m = 'system';
  const dark = m === 'dark' || (m === 'system' && window.matchMedia &&
    matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.themeMode = m;
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
}
if(window.matchMedia)
  matchMedia('(prefers-color-scheme: dark)')
    .addEventListener('change', mhApplyTheme);
mhApplyTheme();
const KEY = 'musehub-admin-session';
async function go(){
  const btn = document.getElementById('go');
  const err = document.getElementById('err');
  btn.disabled = true; err.textContent = '';
  try{
    const r = await fetch('/admin/api/login', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        username: document.getElementById('u').value.trim(),
        password: document.getElementById('p').value})});
    const d = await r.json().catch(() => ({}));
    if(!r.ok) throw new Error(d.detail || ('登录失败 ' + r.status));
    localStorage.setItem(KEY, d.token);
    location.href = d.must_change_password
      ? '/admin/settings?must_change=1'
      : '/admin/chats';
  }catch(e){ err.textContent = e.message; btn.disabled = false; }
}
document.getElementById('go').addEventListener('click', go);
document.getElementById('p').addEventListener('keydown', e => {
  if(e.key === 'Enter') go();
});
(async () => {
  const t = localStorage.getItem(KEY);
  if(!t) return;
  try{
    const r = await fetch('/admin/api/status',
      {headers:{Authorization:'Bearer ' + t}});
    const d = await r.json().catch(() => ({}));
    if(r.ok) location.href = d.must_change_password
      ? '/admin/settings?must_change=1'
      : '/admin/chats';
  }catch(e){}
})();
</script>__PWA_SCRIPT__</body></html>'''
