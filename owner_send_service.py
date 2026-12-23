#!/usr/bin/env python3
"""PMO 号主口吻派单与成员服务。

保留能力: /send 直派 (协议优先、浏览器回退、幂等)、项目旁聊、
成果自动转发直传、成员配置/代理测试、协议会话/历史/记忆/五件套
抽查、额度、头像同步、附件签名下载、fetch-attachment、TTS、
管理后台与 PWA (admin 注册) 及公网白名单监听。

浏览器引擎是自带 pw_engine.py (Playwright), 每位成员一个
Chromium profile; 账号只登记 id/label/profile, 不保存 cookie。
绝不打印 cookie 值、绝不记录消息全文。
"""
import hashlib
import hmac
import json
import logging
import math
import os

# MUSEHUB_ 环境变量兼容打包源命名
for _k,_v in list(os.environ.items()):
    if _k.startswith("MUSEHUB_"):
        os.environ.setdefault("PMO_"+_k[8:],_v)
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

from mh_proxy import normalize_server, split_proxy_url
from global_proxy import effective_proxy, load_global_proxy
from pw_engine import (
    MuseAuthError, MuseGenerationError, MuseProxyError,
    PlaywrightSender)

def _log_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.environ.get("TZ") or "UTC")
    except Exception:  # noqa: BLE001
        return timezone.utc


class LocalFormatter(logging.Formatter):
    """日志时间按 TZ 环境变量时区 (默认 UTC)。"""
    converter = staticmethod(
        lambda secs: datetime.fromtimestamp(
            secs, _log_tz()).timetuple())



class QuietAccessFilter(logging.Filter):
    """高频轮询成功请求不刷终端日志 (owner 2026-12-17 开销/
    日志降噪): 私聊摘要/详情/媒体、作品、总览 KPI、
    health 的 GET 2xx/304 不记; 非 2xx (3xx 除 304、4xx/5xx)、
    状态码缺失/连接异常与写操作照记, 公网异常不被过滤吞掉。"""
    _QUIET_PREFIXES = (
        "/admin/api/chats", "/admin/api/works",
        "/admin/api/quota/snapshots", "/admin/api/avatars",
        "/health")

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        if '"GET ' not in msg:
            return True
        if not any(f'"GET {p}' in msg for p in self._QUIET_PREFIXES):
            return True
        # 状态码在请求行后: ... HTTP/1.1" 200
        tail = msg.rsplit('"', 1)[-1].strip().split()
        if tail and tail[0].isdigit():
            status = int(tail[0])
            return not (200 <= status < 300 or status == 304)
        return True


_log_handler = logging.StreamHandler()
_log_handler.setFormatter(LocalFormatter(
    "%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
log = logging.getLogger("pmo-owner-dispatch")

# --- 账号登记 + profile 根目录 ---
# 账号登记在 /svcdata/accounts.json（只含 id/label/enabled/profile，
# 不含 cookie；cookie 只活在 Chromium profile 里）。profile 是
# Chromium 的 user-data-dir，每技师一个，登录态由浏览器自己持久化。
# 兼容旧名：admin.py 读 g["LOCAL_ACCOUNTS_FILE"]，见下面定义。
ACCOUNTS_FILE = os.environ.get("PMO_ACCOUNTS_FILE", "/svcdata/accounts.json")
PROFILES_ROOT = os.environ.get("PMO_PROFILES_ROOT", "/svcdata/profiles")
# 页面就绪等待（MUSE2API_LOGIN_WAIT 是旧 compose 的名字，仍认）。
LOGIN_WAIT = int(os.environ.get(
    "PMO_LOGIN_WAIT", os.environ.get("MUSE2API_LOGIN_WAIT", "120")))
PORT = int(os.environ.get("PMO_SEND_PORT", "18611"))


def _env_int(name, default, minimum=None):
    """环境变量整数解析: 缺失/坏值/低于下限时回退 default, 不让
    一个写错的环境变量拖垮整个服务启动。"""
    try:
        v = int(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and v < minimum:
        return default
    return v


# --- 直连模式 / 公网监听 (双监听隔离) ---
# 内网 app (PORT, 默认 18611) 保留全部路由 (含 /admin); public_app
# (PUBLIC_API_PORT, 默认 18612, 0=禁用) 只挂白名单 API, 供 反向代理
# 把公网 HTTPS 请求转发进来。两个 app 同进程、共享同一套 handler
# 与状态, 区别只在路由集合 + 公网守卫中间件 (见文件末尾)。
# 访问模式只保留 direct 公网连接 (2026-12-15 owner 定版撤掉
# Tailscale 线): 对外地址用 public_url (https), 不用任何隧道代理。
# access.json 只存 public_url; 旧文件里的 mode 字段忽略。
MIN_KEY_LEN = 32
PUBLIC_API_PORT = _env_int("PMO_PUBLIC_API_PORT", 18612, minimum=0)
ACCESS_FILE = os.environ.get("PMO_ACCESS_FILE", "/svcdata/access.json")
ACCESS_MODES = ("direct",)


def _valid_key(k):
    """key 是否达到最小长度 (短 key 视为未配置, 不认)。"""
    return isinstance(k, str) and len(k) >= MIN_KEY_LEN


def _validate_public_url(public_url, mode):
    """校验对外地址并返回归一化值 (去尾斜杠); 不合法抛 ValueError。
    必须 https (localhost/127.0.0.1/::1 允许 http, 供本地测);
    拒绝带账号密码/片段的地址 (凭据不该进配置)。"""
    url = str(public_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("direct 模式必须填写公网地址 (https)")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("公网地址必须是完整的 http(s) 地址")
    if p.username or p.password or p.fragment:
        raise ValueError("公网地址不能带账号密码或 # 片段")
    if p.scheme != "https" \
            and p.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("direct 模式公网地址必须用 https")
    return url


def get_access_config():
    """当前访问配置 {mode, public_url}: mode 恒为 direct (只保留
    公网连接); public_url 先读 ACCESS_FILE, 文件无值回退环境
    PMO_PUBLIC_URL。旧 access.json 里的 mode 字段直接忽略。"""
    public_url = ""
    try:
        with open(ACCESS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            public_url = str(d.get("public_url") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    if not public_url:
        public_url = os.environ.get("PMO_PUBLIC_URL", "").strip()
    return {"mode": "direct", "public_url": public_url.rstrip("/")}


def save_access_config(mode, public_url):
    """保存访问配置到 ACCESS_FILE (原子写 + 600 权限), 返回保存值。
    mode/public_url 不合法抛 ValueError (调用方转 400)。"""
    mode = str(mode or "direct").strip()
    if mode not in ACCESS_MODES:
        raise ValueError("只保留 direct 公网连接, mode 只能是 direct")
    public_url = _validate_public_url(public_url, mode)
    cfg = {"mode": mode, "public_url": public_url}
    parent = os.path.dirname(os.path.abspath(ACCESS_FILE))
    os.makedirs(parent, exist_ok=True)
    tmp = ACCESS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, ACCESS_FILE)
    return cfg


def effective_access():
    """当前生效的对外访问方式 {mode, url, proxy, public_url}:
    恒为 direct: url=public_url, proxy="" (公网 HTTPS 直连,
    不走隧道代理)。"""
    cfg = get_access_config()
    return {"mode": "direct", "url": cfg["public_url"], "proxy": "",
            "public_url": cfg["public_url"]}


# --- 发送 key (PMO_SEND_KEY): 文件是唯一事实来源 ---
# 解析: /svcdata/send-key.txt 有值就用它; 没有则用环境变量 PMO_SEND_KEY
# 落盘; 再没有则自动生成并落盘 (600 权限)。容器第一次启动没有 key
# 文件时自动生成, 领队直接从 服务器 上的 send-key.txt 读 (SSH 读文件),
# 不走 sender 接口, 避免旧 key 失效后读不到新 key。
# 轮换只改文件 + 内存, 鉴权每次动态读文件, 不用重启容器。
SEND_KEY_FILE = os.environ.get("PMO_SEND_KEY_FILE", "/svcdata/send-key.txt")


def _read_send_key_file():
    try:
        with open(SEND_KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return ""


def _write_send_key_file(k):
    tmp = SEND_KEY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(k)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SEND_KEY_FILE)


def _ensure_send_key_file():
    """保证 send-key 文件存在且达标, 返回当前发送 key。
    文件 key 够长 -> 用文件; 否则用够长的环境变量落盘; 再没有
    (含文件/env 里的 key 短于 MIN_KEY_LEN, 视为未配置) 则生成
    新 key 落盘并警告 (日志绝不记 key 本身)。短 key 不再被认,
    避免弱 key 在公网监听上被爆破。"""
    k = _read_send_key_file()
    if _valid_key(k):
        return k
    if k:
        log.warning("send key in file too short (<%d chars); "
                    "treating as unconfigured and regenerating",
                    MIN_KEY_LEN)
    env_k = os.environ.get("PMO_SEND_KEY", "").strip()
    if _valid_key(env_k):
        k = env_k
    else:
        if env_k:
            log.warning("PMO_SEND_KEY too short (<%d chars); "
                        "treating as unconfigured and generating a new key",
                        MIN_KEY_LEN)
        k = secrets.token_urlsafe(32)
    try:
        _write_send_key_file(k)
    except Exception as e:  # noqa: BLE001
        log.warning("send key file unwritable (%s): %s", SEND_KEY_FILE, e)
    return k


def get_send_key():
    """当前发送 key (动态读文件, 轮换后立即生效, 不用重启)。
    文件/env 里的短 key (<MIN_KEY_LEN) 视为未配置, 返回空串;
    启动时 _ensure_send_key_file 已把短 key 换成生成的新 key。"""
    k = _read_send_key_file()
    if _valid_key(k):
        return k
    env_k = os.environ.get("PMO_SEND_KEY", "").strip()
    return env_k if _valid_key(env_k) else ""


def get_send_key_source():
    """发送 key 的来源: file (已落盘且达标) 或 env (仅环境变量)。"""
    if _valid_key(_read_send_key_file()):
        return "file"
    return "env"


def rotate_send_key():
    """轮换发送 key: 生成新 key 写文件 (600), 返回新 key。
    调用方须是已鉴权的领队 (管理后台接口)。旧 key 立即失效,
    领队需从 服务器 的 send-key.txt 读新 key (SSH 读文件)。"""
    k = secrets.token_urlsafe(32)
    tmp = SEND_KEY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(k)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SEND_KEY_FILE)
    return k


API_KEY = _ensure_send_key_file()
# --- 技师对照表 + 每技师代理 (workers.json, 面板「节点配置」可改) ---
# 配置文件: /svcdata/workers.json
# (容器内 /svcdata/workers.json, 环境变量 PMO_WORKERS_FILE 可改路径),
# 格式 {"workers": [{"id": "member-1", "label": "成员甲",
#                    "proxy": null | {"server": "http://host:port",
#                                     "username": "", "password": ""},
#                    "personality": "性格", "position": "岗位",
#                    "responsibilities": "职责", "status": "待命",
#                    "notes": "交接备注"}]}。
# 档案字段 (personality/position/responsibilities/status/notes) 只做
# 展示与以后按岗位分工派单的依据; 派单只用 label + proxy, 不影响发送。
# status 三态: 待命/工作中/离线, 由系统按联系状态自动算,
# 不让手动改; 缺省待命。
# workers.json 里存的 status 只是遗留数据, 不显示也不影响。
# proxy 为空 = 直连; 有值 = 派给该技师时浏览器经该代理访问 muse.ai
# (Playwright 按上下文设代理，代理失败报 MuseProxyError，不回退直连)。
# 缺文件/坏文件/空配置时成员表为空, 在后台添加成员后写入。
# 配置每次使用时重新读文件, 面板改完立即生效, 不用重启容器。
# 注意: 代理密码存在 workers.json 里 (服务器 私有卷, 写时 600 权限)。
DEFAULT_WORKERS = {}
# 成员专属 key: 现仅作 TTS 等成员接口的备用鉴权。workers.json
# 沿用 upload_key_hash/upload_key 存量字段名兼容读, 哈希与明文
# 绝不返回给领队 (_public_worker 只给 has_member_key 布尔)。
_WORKERS_LOCK = threading.RLock()
_UPLOAD_KEY_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _hash_member_key(key):
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()


def _norm_member_key_hash(raw):
    """成员 key 哈希归一化: 只认 64 位小写 hex, 其它视为无。"""
    if isinstance(raw, str):
        h = raw.strip().lower()
        if _UPLOAD_KEY_HASH_RE.match(h):
            return h
    return ""


# 档案字段 (只做展示与以后按岗位分工派单的依据; 派单只用 label + proxy)。
PROFILE_FIELDS = ("personality", "position", "responsibilities",
                  "status", "notes")
# 状态只有三态, 由系统自动算, 不让手动改。"休息"已拿掉——技师想休息
# 自己会在对话里说, 领队不派单给他就行, 不用在后台设状态。
PROFILE_STATUS = ("待命", "工作中", "离线")
PROFILE_LIMITS = {"personality": 200, "position": 200,
                  "responsibilities": 2000, "status": 20, "notes": 2000}
DEFAULT_PROFILE = {"personality": "", "position": "", "responsibilities": "",
                   "status": "待命", "notes": ""}
WORKERS_FILE = os.environ.get("PMO_WORKERS_FILE", "/svcdata/workers.json")


def _normalize_proxy(raw):
    """代理归一化: None/空 -> None; URL 字符串或 dict ->
    {"server", "username", "password"}。无效值抛 ValueError。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        raw = {"server": raw}
    if not isinstance(raw, dict):
        raise ValueError("proxy must be a URL string or an object")
    d = split_proxy_url(dict(raw))
    server = (d.get("server") or "").strip()
    if not server:
        return None
    server = normalize_server(server)  # 无效时抛 ValueError
    return {"server": server,
            "username": str(d.get("username") or ""),
            "password": str(d.get("password") or "")}


def _normalize_profile(raw):
    """档案字段归一化: 缺失 -> 默认值; 超长截断; status 为空 -> 待命。
    不抛错 (读文件时容错); POST 口另校验 status 是否在四态里。"""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for k, limit in PROFILE_LIMITS.items():
        v = raw.get(k, "")
        if v is None:
            v = ""
        if not isinstance(v, str):
            v = str(v)
        out[k] = v.strip()[:limit]
    if not out["status"]:
        out["status"] = "待命"
    return out


def _workers_from_obj(obj):
    """把 workers.json 的内容转成 {id: {"label", "proxy"}};
    格式不对的项跳过 (读文件时容错; POST 口另有严格校验)。"""
    items = obj.get("workers") if isinstance(obj, dict) else obj
    if not isinstance(items, list):
        return None
    out = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        wid = str(it.get("id", "")).strip()
        label = str(it.get("label", "")).strip()
        if not wid or not label:
            continue
        try:
            proxy = _normalize_proxy(it.get("proxy"))
        except ValueError:
            continue
        profile = _normalize_profile(it)
        caps = it.get("capabilities")
        caps = [str(c)[:64] for c in caps if isinstance(c, str)][:32] \
            if isinstance(caps, list) else []
        uk = it.get("upload_key")
        aid = it.get("account_id")
        out[wid] = {"label": label, "proxy": proxy,
                    "upload_key": uk if isinstance(uk, str) else "",
                    "upload_key_hash": _norm_member_key_hash(
                        it.get("upload_key_hash")),
                    "account_id": aid if isinstance(aid, str) else "",
                    "capabilities": caps,
                    "quota_tier": str(it.get("quota_tier") or "")[:32],
                    **profile}
    return out or None


def _get_worker_configs():
    """workers.json 原始成员配置表 {id: {"label", "proxy"}}; 每次都重新读文件,
    面板改完立即生效。缺文件/坏文件时回退默认值。"""
    try:
        with open(WORKERS_FILE, encoding="utf-8") as f:
            cfg = _workers_from_obj(json.load(f))
        if cfg:
            return cfg
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("workers config unreadable (%s): %s; using defaults",
                    WORKERS_FILE, e)
    return {w: dict(v) for w, v in DEFAULT_WORKERS.items()}


def _existing_worker_secrets():
    """现存 workers.json 里每技师的 (upload_key_hash, upload_key),
    供 save 时保住调用方没带上的凭据字段 (round-trip 不洗 key)。
    读不到返回 {}。"""
    try:
        with open(WORKERS_FILE, encoding="utf-8") as f:
            cfg = _workers_from_obj(json.load(f)) or {}
    except Exception:  # noqa: BLE001
        return {}
    return {wid: (c.get("upload_key_hash") or "",
                  c.get("upload_key") or "")
            for wid, c in cfg.items()}


def save_workers_config(workers):
    """写 workers.json (原子写 + 600 权限)。workers:
    {id: {"label", "proxy", "upload_key", "upload_key_hash",
    "account_id"}}, 调用方须已校验过。
    凭据保全: 调用方没带成员 key 哈希时从现存文件保留
    (面板/后台 round-trip 不会把专属 key 洗掉); 调用方带了新
    哈希时以新哈希为准且不复活旧明文。明文
    upload_key 只在兼容期有值时写, 哈希有值时写哈希。"""
    with _WORKERS_LOCK:
        existing = _existing_worker_secrets()
        items = []
        for wid, v in workers.items():
            it = {"id": wid, "label": v["label"], "proxy": v["proxy"],
                  "account_id": v.get("account_id") or "",
                  **_normalize_profile(v)}
            _caps = v.get("capabilities")
            if isinstance(_caps, list) and _caps:
                it["capabilities"] = [str(c)[:64] for c in _caps
                                      if isinstance(c, str)][:32]
            if v.get("quota_tier"):
                it["quota_tier"] = str(v["quota_tier"])[:32]
            new_hash = _norm_member_key_hash(v.get("upload_key_hash"))
            old_hash, old_plain = existing.get(wid, ("", ""))
            final_hash = new_hash or old_hash
            if new_hash:
                # 新哈希写入: 明文以调用方给的为准 (为空时
                # 即清掉旧明文, 绝不从旧文件复活)。
                final_plain = v.get("upload_key") or ""
            else:
                final_plain = v.get("upload_key") or old_plain
            if final_hash:
                it["upload_key_hash"] = final_hash
            if final_plain:
                it["upload_key"] = final_plain
            items.append(it)
        tmp = WORKERS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"workers": items}, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, WORKERS_FILE)
        return workers


# --- 代理连通性测试 (/config/test-proxy) ---
# 测代理走 curl (容器内有 curl 7.88, 支持 http/https/socks5/socks5h 与
# 代理认证; 纯 Python urllib 不支持 SOCKS5, 容器内又无 PySocks)。
# 探测分两步: generate_204 判连通 (+计时), api.ipify.org 取出口 IP。
# 代理不可用时绝不回退直连, 明确报失败。返回与日志里绝不出现代理密码。
PROXY_TEST_FILE = os.environ.get("PMO_PROXY_TEST_FILE",
                                 "/svcdata/proxy-test-state.json")
PROXY_TEST_TIMEOUT_S = 8  # 单次探测超时 (秒)
PROBE_URL_204 = "https://www.gstatic.com/generate_204"
PROBE_URL_IP = "https://api.ipify.org"
CST = _log_tz()  # TZ 环境变量时区 (默认 UTC)
_CURL_EXIT_REASONS = {
    6: "dns_failed", 7: "connect_failed", 28: "timeout",
    35: "ssl_failed", 47: "too_many_redirects", 52: "empty_reply",
    56: "recv_failed",
}
_IP_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$|^[0-9a-fA-F:]{3,}$")


def _load_proxy_tests():
    """最近一次代理测试结果 {worker_id: {...}}; 读不到返回 {}。"""
    try:
        with open(PROXY_TEST_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_proxy_tests(state):
    """原子写 proxy-test-state.json (600 权限)。"""
    tmp = PROXY_TEST_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PROXY_TEST_FILE)


def _curl_proxy_args(proxy, url, extra=None):
    """curl 参数 (list, 不拼 shell, 防注入)。proxy 为 None = 直连。
    SOCKS5 用 socks5h (远端解析域名, 出口 IP 才准); 认证走 -U, 不拼进 URL。
    注意: 本函数返回值可能含密码, 调用方绝不打印它。"""
    args = ["curl", "-s", "--max-time", str(PROXY_TEST_TIMEOUT_S)]
    if proxy is not None:
        server = proxy["server"]
        if server.startswith("socks5://"):
            server = "socks5h://" + server[len("socks5://"):]
        args += ["-x", server]
        if proxy.get("username"):
            args += ["-U", f"{proxy['username']}:{proxy.get('password', '')}"]
    if extra:
        args += extra
    args.append(url)
    return args


def _run_curl_proxy_test(proxy):
    """经 proxy (None=直连) 测连通性。返回 {ok, exit_ip, latency_ms,
    error, error_detail}。error 取值: None | timeout | connect_failed |
    dns_failed | ssl_failed | auth_failed | unexpected_http | curl_<code> |
    test_error。绝不回退直连; 绝不记录密码。"""
    t0 = time.monotonic()
    try:
        r = subprocess.run(
            _curl_proxy_args(
                proxy, PROBE_URL_204,
                ["-o", "/dev/null", "-w", "%{http_code} %{time_total}"]),
            capture_output=True, text=True,
            timeout=PROXY_TEST_TIMEOUT_S + 5)
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_ip": None, "latency_ms": None,
                "error": "timeout",
                "error_detail": f"探测超时 (>{PROXY_TEST_TIMEOUT_S}s)"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "exit_ip": None, "latency_ms": None,
                "error": "test_error", "error_detail": f"测试执行失败: {e}"}
    latency_ms = round((time.monotonic() - t0) * 1000)
    if r.returncode != 0:
        reason = _CURL_EXIT_REASONS.get(r.returncode, f"curl_{r.returncode}")
        detail = {
            "timeout": "连接代理/目标超时",
            "connect_failed": "连不上代理 (拒绝连接或不可达)",
            "dns_failed": "域名解析失败",
            "ssl_failed": "TLS 握手失败",
            "empty_reply": "代理无响应 (空回复)",
            "recv_failed": "接收数据失败",
        }.get(reason, f"curl 退出码 {r.returncode}")
        return {"ok": False, "exit_ip": None, "latency_ms": latency_ms,
                "error": reason, "error_detail": detail}
    parts = (r.stdout or "").strip().split()
    try:
        http_code = int(parts[0]) if parts else 0
        if len(parts) > 1:
            latency_ms = round(float(parts[1]) * 1000)
    except ValueError:
        http_code = 0
    if http_code == 407:
        return {"ok": False, "exit_ip": None, "latency_ms": latency_ms,
                "error": "auth_failed",
                "error_detail": "代理认证失败 (407, 用户名或密码不对)"}
    if http_code != 204:
        return {"ok": False, "exit_ip": None, "latency_ms": latency_ms,
                "error": "unexpected_http",
                "error_detail": f"代理返回异常状态 HTTP {http_code} (期望 204)"}
    # 连通; 再取出口 IP (尽力而为, 取不到也不影响 ok)。
    exit_ip = None
    try:
        r2 = subprocess.run(
            _curl_proxy_args(proxy, PROBE_URL_IP),
            capture_output=True, text=True,
            timeout=PROXY_TEST_TIMEOUT_S + 5)
        cand = (r2.stdout or "").strip()
        if r2.returncode == 0 and _IP_RE.match(cand):
            exit_ip = cand
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "exit_ip": exit_ip, "latency_ms": latency_ms,
            "error": None, "error_detail": ""}


MAX_MESSAGE_LEN = 20000
SEND_LOCK_TIMEOUT = 300.0
SEND_DEADLINE = 300.0


# 交付目录: 成员文件箱与签名附件的落盘根 (compose 映射宿主机)。
DELIVERIES_DIR = os.environ.get("DELIVERIES_DIR", "/deliveries")

# 文件落盘规矩 (owner 2026-12-18 19:29): 私聊派单成果/技师
# 交付/转发不落 服务器, 走对话附件 + 自动转发直传/对话交付;
# 互联派单文件走成员文件箱落交付目录。领队 fetch-attachment
# (下载附件落交付目录) 默认关闭, 接口直接 403 说明改走对话
# 交付; 仅老板逐次指定时领队临时开启: 在 服务器 放标志文件
# /svcdata/allow-nas-upload (用完删) 或设环境变量
# PMO_ALLOW_NAS_UPLOAD=1。成员文件箱不受影响。
NAS_UPLOAD_FLAG_FILE = os.environ.get(
    "PMO_NAS_UPLOAD_FLAG_FILE", "/svcdata/allow-nas-upload")


def _nas_upload_allowed():
    if os.environ.get("PMO_ALLOW_NAS_UPLOAD", "").strip().lower() \
            in ("1", "true", "yes"):
        return True
    try:
        return os.path.isfile(NAS_UPLOAD_FLAG_FILE)
    except OSError:
        return False


def _require_nas_upload_allowed():
    if not _nas_upload_allowed():
        raise HTTPException(
            status_code=403,
            detail="文件不落 服务器：请把成果附在项目旁聊对话交付"
                   "（自动转发直传）。仅老板逐次指定时领队"
                   "临时开启 服务器 上传。")


LEADER_FILE = os.environ.get("PMO_LEADER_FILE", "/svcdata/leader.json")
_leader_record_lock = threading.Lock()


def load_leader_record():
    """读 leader.json 全记录; 没文件/坏了返回 {}。"""
    try:
        with open(LEADER_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_leader_record(d):
    tmp = LEADER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, LEADER_FILE)
    return d


def leader_proxy():
    """领队专属代理 (leader.json 的 proxy): 登录/验证/协议取
    cookie/历史抓取全部同出口。没配返回 None (直连)。"""
    proxy = load_leader_record().get("proxy")
    return effective_proxy(dedicated=proxy)


if not API_KEY:
    raise SystemExit("PMO_SEND_KEY is not set; refusing to run without an API key")


JS_CATCH_UP = r"""
(() => {
  // 按 DOM 顺序取最近的气泡 (assistant + user), 带 role, 供补读锚点用:
  // 最后一条 user 气泡即刚派出的任务, 它之后的 assistant 气泡是
  // 派单后到的新回复 (工人回得比挂 observer 快时就靠它补, 不能打基线吞掉)。
  // user 气泡类名 chat-user-bubble (号主消息); assistant 气泡带
  // hatch-agent-bubble-bg。取最近 40 条 (约 20 条 assistant + 穿插的 user)。
  const els = [...document.querySelectorAll(
    'div[class*="hatch-chat-groupable-bubble"], [class*="chat-user-bubble"]')];
  const items = els.map((b) => {
    const cls = b.className || '';
    const role = /hatch-agent-bubble-bg/.test(cls) ? 'assistant'
      : /chat-user-bubble/.test(cls) ? 'user' : 'other';
    return {role: role, text: (b.innerText || '').trim()};
  }).filter((x) => x.text && x.role !== 'other');
  const generating = !!document.querySelector('[data-testid="hatch-composer-stop-button"]');
  return JSON.stringify({count: items.length, items: items.slice(-40), generating: generating});
})()
"""


# --- 账号登记 (管理后台导入的账号) ---
# 账号只登记在 /svcdata/accounts.json（服务器 数据卷，0600），记录只有
# {id, label, enabled, profile}，不含 cookie。cookie 只活在 Chromium
# profile 里（PROFILES_ROOT/<profile>/），由浏览器自己持久化；
# 发送前从 live context 里读出来续签，不再有任何账号文件可读。
# 旧版 accounts.json 路径已不用。
LOCAL_ACCOUNTS_FILE = ACCOUNTS_FILE


def _load_accounts_file(path):
    """读一个账号文件, 返回记录列表; 读不到返回 [] (不抛错)。"""
    try:
        with open(path, encoding="utf-8") as f:
            accs = json.load(f)
        return [a for a in accs if isinstance(a, dict)]
    except Exception:  # noqa: BLE001
        return []


def _save_local_accounts(accs):
    """写账号登记文件 (原子写 + 600 权限)。只含 id/label/enabled/profile。"""
    tmp = LOCAL_ACCOUNTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(accs, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, LOCAL_ACCOUNTS_FILE)


def profile_dir_for_account(acc):
    """账号的 Chromium profile 目录。profile 名优先用记录里的 profile，
    没有则用账号 id（老记录兼容：没有 profile 字段时以 id 为目录名）。"""
    name = (acc or {}).get("profile") or (acc or {}).get("id") or ""
    return os.path.join(PROFILES_ROOT, name) if name else ""


def list_all_accounts():
    """全部账号 (不含 cookie)。
    每项 {id, label, source: musehub, enabled}。"""
    out = []
    seen_labels = set()
    for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE):
        label = a.get("label")
        if not label or label in seen_labels:
            continue
        seen_labels.add(label)
        out.append({"id": a.get("id") or "", "label": label,
                    "source": "musehub",
                    "member_id": str(a.get("member_id") or ""),
                    "enabled": bool(a.get("enabled", True))})
    return out


def load_session(label):
    """按 label 找账号记录（不含 cookie）。"""
    for accs in (_load_accounts_file(LOCAL_ACCOUNTS_FILE),):
        hit = next((a for a in accs if a.get("label") == label), None)
        if hit is not None:
            return hit
    return None


def load_session_by_id(account_id):
    """按账号 ID 找账号记录（不含 cookie）。"""
    if not account_id:
        return None
    for accs in (_load_accounts_file(LOCAL_ACCOUNTS_FILE),):
        hit = next((a for a in accs if a.get("id") == account_id), None)
        if hit is not None:
            return hit
    return None


def load_session_for_worker(wid, cfg):
    """取某技师的账号记录: 优先按 workers.json 里的 account_id 找
    (技师改名不影响派单, 账号改名也不影响); 没有 account_id 的旧配置
    回退到按 label 找 (兼容)。记录里没有 cookie，只有 profile。"""
    cfg = cfg or {}
    acc = load_session_by_id(cfg.get("account_id"))
    if acc is not None:
        return acc
    return load_session(cfg.get("label"))


# ---------- 统一成员层 (owner 2026-12-18) ----------
# 除领队外全部成员同规格全功能、对话直传。member_id 稳定,
# 存量账号沿用原 id,
# 历史/额度/头像/缓存不丢。
_MEMBER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _account_proxy(raw):
    try:
        return _normalize_proxy(raw)
    except Exception:
        return None


def _member_cfg(member_id, label, account_id, is_leader, cfg=None):
    cfg = dict(cfg or {})
    for legacy in ("role", "onboarded", "installed", "role_name"):
        cfg.pop(legacy, None)
    profile = _normalize_profile(cfg)
    caps = cfg.get("capabilities")
    caps = [str(c)[:64] for c in caps if isinstance(c, str)][:32] \
        if isinstance(caps, list) else []
    return {
        **cfg,
        "id": str(member_id),
        "member_id": str(member_id),
        "worker_id": str(member_id),
        "label": str(label or member_id),
        "proxy": _account_proxy(cfg.get("proxy")),
        "account_id": str(account_id or ""),
        "is_leader": bool(is_leader),
        "dispatch_enabled": not is_leader,
        "capabilities": caps,
        "quota_tier": str(cfg.get("quota_tier") or "")[:32],
        **profile,
    }


def get_account_members(include_leader=False):
    """全部成员 {member_id: cfg} (+可选领队), 统一全功能。

    workers.json 与账号记录只是两种存量存储来源, 语义完全
    一致; get_workers() 返回全部非领队成员。"""
    workers = _get_worker_configs()
    accounts = _load_accounts_file(LOCAL_ACCOUNTS_FILE)
    leader = load_leader_record()
    leader_aid = str(leader.get("account_id") or "")
    by_account = {}
    by_label = {}
    for wid, cfg in workers.items():
        if cfg.get("account_id"):
            by_account[str(cfg["account_id"])] = wid
        if cfg.get("label"):
            by_label[str(cfg["label"])] = wid
    out = {}
    if include_leader and leader_aid:
        out["leader"] = _member_cfg(
            "leader", leader.get("label") or "领队", leader_aid,
            True, {"proxy": leader.get("proxy"),
                       "position": leader.get("position") or "",
                       "responsibilities": leader.get(
                           "responsibilities") or "",
                       "personality": leader.get("personality") or "",
                       "notes": leader.get("notes") or ""})
    # 存量成员保持 workers.json 顺序与原 id。
    for wid, cfg in workers.items():
        out[str(wid)] = _member_cfg(
            wid, cfg.get("label") or wid, cfg.get("account_id"),
            False, cfg)
    seen_labels = set()
    for acc in accounts:
        aid = str(acc.get("id") or "")
        label = str(acc.get("label") or "").strip()
        if not aid or not label or label in seen_labels:
            continue
        seen_labels.add(label)
        if aid == leader_aid or aid in by_account or label in by_label:
            continue
        member_id = str(acc.get("member_id") or aid).strip()
        if not _MEMBER_ID_RE.fullmatch(member_id) \
                or member_id == "leader" or member_id in out:
            member_id = aid
        if member_id in out:
            continue
        out[member_id] = _member_cfg(
            member_id, label, aid, False, acc)
    return out


def get_all_members():
    """领队 + 全部成员, 全局名单。"""
    return get_account_members(include_leader=True)


def get_workers():
    """全部非领队成员 (统一全功能; 旧名保留兼容调用方)。"""
    return get_account_members()


def get_worker_configs():
    """workers.json 原始配置 (仅存储层区分编辑落点)。"""
    return _get_worker_configs()


def get_member_config(member_id):
    return get_all_members().get(str(member_id or ""))


def is_dispatch_member(member_id):
    """全部非领队成员可接派单; 领队不作派单对象。"""
    cfg = get_member_config(member_id) or {}
    return bool(cfg) and not cfg.get("is_leader")


def load_session_for_member(member_id, cfg=None):
    cfg = cfg or get_member_config(member_id) or {}
    acc = load_session_by_id(cfg.get("account_id"))
    if acc is not None:
        return acc
    return load_session(cfg.get("label"))


def list_session_presence():
    """只返回各工人会话是否存在 (不含任何 cookie 数据)。
    存在 = 该技师的 Chromium profile 目录存在且非空。"""
    try:
        accs = _load_accounts_file(LOCAL_ACCOUNTS_FILE)
        by_id = {a.get("id"): a for a in accs if a.get("id")}
        by_label = {a.get("label"): a for a in accs if a.get("label")}
    except Exception as e:  # noqa: BLE001
        return {"error": f"accounts.json unreadable: {type(e).__name__}"}
    out = {}
    for w, cfg in get_all_members().items():
        acc = by_id.get(cfg.get("account_id")) or by_label.get(cfg.get("label"))
        present = False
        enabled = bool(acc.get("enabled", True)) if acc else False
        if acc:
            d = profile_dir_for_account(acc)
            try:
                present = bool(d) and os.path.isdir(d) and bool(os.listdir(d))
            except Exception:  # noqa: BLE001
                present = False
        out[w] = {"label": cfg["label"], "present": present,
                  "enabled": enabled}
    return out


def _chromium_available() -> bool:
    """Playwright 的 Chromium 是否可用（只解析路径，不起浏览器）。"""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return os.path.isfile(pw.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


# --- 直读 profile Cookie (owner 2026-12-16 重启冷启动根治) ---
# 现取 Cookie 原来每次起 Chromium 读 profile: 单人约 4 秒, 重启
# 全队预热 24 次启动互相抢 CPU/信号量, 订阅就绪实测 23-83 秒,
# 当前会话追赶被堵 67 秒。Chromium Linux basic 加密 (无
# os_crypt 密钥时 PBKDF2("peanuts","saltysalt",1) AES-128-CBC,
# 明文带 32 字节 SHA256(host_key) 前缀) 可直接读 profile 的
# Cookies 库解密, 毫秒级。纪律不变: 只从本人 profile 现取进
# 内存、绝不落盘/记日志/集中托管; 任一步失败回退起 Chromium
# 现取。PMO_COOKIE_DIRECT=0 可关直读。
_AES_LIB = None
_AES_LIB_LOCK = threading.Lock()


def _aes128_cbc_decrypt(key, iv, data):
    global _AES_LIB
    import ctypes
    import ctypes.util
    with _AES_LIB_LOCK:
        if _AES_LIB is None:
            lib = ctypes.CDLL(
                ctypes.util.find_library("crypto") or "libcrypto.so.3")
            vp = ctypes.c_void_p
            lib.EVP_CIPHER_CTX_new.restype = vp
            lib.EVP_aes_128_cbc.restype = vp
            lib.EVP_DecryptInit_ex.argtypes = [
                vp, vp, vp, ctypes.c_char_p, ctypes.c_char_p]
            lib.EVP_DecryptUpdate.argtypes = [
                vp, vp, ctypes.POINTER(ctypes.c_int),
                ctypes.c_char_p, ctypes.c_int]
            lib.EVP_DecryptFinal_ex.argtypes = [
                vp, vp, ctypes.POINTER(ctypes.c_int)]
            lib.EVP_CIPHER_CTX_free.argtypes = [vp]
            _AES_LIB = lib
        lib = _AES_LIB
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise RuntimeError("EVP_CIPHER_CTX_new failed")
    try:
        if lib.EVP_DecryptInit_ex(
                ctx, lib.EVP_aes_128_cbc(), None, key, iv) != 1:
            raise RuntimeError("EVP_DecryptInit_ex failed")
        out = ctypes.create_string_buffer(len(data) + 32)
        outlen = ctypes.c_int(0)
        finlen = ctypes.c_int(0)
        if lib.EVP_DecryptUpdate(
                ctx, out, ctypes.byref(outlen), data, len(data)) != 1:
            raise RuntimeError("EVP_DecryptUpdate failed")
        tail = ctypes.create_string_buffer(32)
        if lib.EVP_DecryptFinal_ex(
                ctx, tail, ctypes.byref(finlen)) != 1:
            raise RuntimeError("EVP_DecryptFinal_ex failed")
        return out.raw[:outlen.value] + tail.raw[:finlen.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _direct_profile_cookies(profile_dir):
    """直读 Chromium profile 的 Cookies 库解密 muse.ai 登录态。

    返回 Cookie 头字符串; 失败抛异常由调用方回退起浏览器现取。
    复制库文件到临时目录再读 (浏览器可能正占用/WAL), 读完即删,
    解密值只进内存返回。"""
    import sqlite3
    import tempfile
    db_path = None
    for rel in (os.path.join("Default", "Cookies"),
                os.path.join("Default", "Network", "Cookies")):
        cand = os.path.join(profile_dir, rel)
        if os.path.isfile(cand):
            db_path = cand
            break
    if not db_path:
        raise RuntimeError("no Cookies db in profile")
    key = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16)
    chrome_epoch_offset = 11644473600  # 1601 -> 1970 秒差
    now_chrome = (time.time() + chrome_epoch_offset) * 1_000_000
    best = {}  # name -> (host_rank, expires_utc, value)
    with tempfile.TemporaryDirectory(prefix="mh-cookies-") as td:
        tmp_db = os.path.join(td, "Cookies")
        shutil.copyfile(db_path, tmp_db)
        for suffix in ("-wal", "-shm"):
            if os.path.isfile(db_path + suffix):
                shutil.copyfile(db_path + suffix, tmp_db + suffix)
        con = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT host_key, name, value, encrypted_value,"
                " expires_utc FROM cookies"
                " WHERE host_key IN ('muse.ai', '.muse.ai')"
            ).fetchall()
        finally:
            con.close()
    for host, name, plain, enc, expires_utc in rows:
        if not name:
            continue
        if expires_utc and expires_utc < now_chrome:
            continue
        value = plain or ""
        if enc:
            if enc[:3] != b"v10":
                raise RuntimeError("unsupported cookie encryption")
            pt = _aes128_cbc_decrypt(key, b" " * 16, enc[3:])
            prefix = hashlib.sha256(host.encode()).digest()
            if pt[:32] == prefix:
                pt = pt[32:]
            value = pt.decode("utf-8")
        if not value:
            continue
        rank = 1 if host == ".muse.ai" else 0
        cur = best.get(name)
        if cur is None or (rank, expires_utc or 0) >= cur[:2]:
            best[name] = (rank, expires_utc or 0, value)
    if "hatch_sess" not in best:
        raise MuseAuthError("no hatch_sess in profile cookies")
    return "; ".join(f"{n}={v[2]}" for n, v in best.items())


class BrowserManager:
    """Playwright 发送器：每次派单起一个带 profile 的 Chromium，用完即关。
    没有常驻浏览器（没有 CDP 端口、没有 watchdog）；所有引擎操作共用
    一把锁，串行执行。browser_restarts 在这里计浏览器启动次数。"""

    def __init__(self):
        self.sender = PlaywrightSender(login_wait=LOGIN_WAIT)
        self.lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.started_at = time.time()
        self.browser_up = _chromium_available()
        self.browser_started_at = self.started_at if self.browser_up else None
        self.browser_restarts = 0
        self.last_error = None
        self.sends_total = 0
        self.sends_ok = 0
        self.last_send_at = None
        self.last_send_worker = None
        # Cookie 现取并发 (owner 2026-12-16 记忆联搜): 不同
        # profile 并发上限 4, 同 profile 锁防与派单撞 Chromium
        # profile 锁; 不再共用派单全局锁逐人排队。
        self._cookie_sem = threading.Semaphore(max(1, int(
            os.environ.get("PMO_COOKIE_FETCH_CONCURRENCY", "4"))))
        self._profile_locks = {}
        self._profile_locks_guard = threading.Lock()

    # ---------- 状态 ----------
    def _set(self, **kw):
        with self.state_lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def snapshot(self):
        with self.state_lock:
            return {
                "browser_up": self.browser_up,
                "browser_started_at": self.browser_started_at,
                "browser_restarts": self.sender.launches,
                "last_error": self.last_error,
                "sends_total": self.sends_total,
                "sends_ok": self.sends_ok,
                "last_send_at": self.last_send_at,
                "last_send_worker": self.last_send_worker,
            }

    # ---------- 浏览器（无常驻） ----------
    def cdp_ok(self):
        """兼容旧名：已没有 CDP 端口，这里表示“引擎可用”
        （Chromium 在 + 上次启动没报致命错）。"""
        return bool(self.browser_up)

    def browser_ok(self):
        return bool(self.browser_up)

    def start_background(self):
        """无常驻浏览器，不用后台启动。保留方法供 startup 钩子调用。"""
        if not self.browser_up:
            log.warning("playwright chromium not available at startup")
        else:
            log.info("playwright engine ready (no resident browser)")

    def stop(self):
        """无常驻浏览器，不用停。保留方法供 shutdown 钩子调用。"""
        pass

    def _profile_lock(self, profile_dir):
        with self._profile_locks_guard:
            return self._profile_locks.setdefault(
                str(profile_dir), threading.Lock())

    # ---------- 发送 ----------
    def _send_once_account(self, acc, label, message, proxy=None,
                           target="worker"):
        """单次发送尝试 (不含浏览器级重试)。调用方须持有 self.lock。
        用目标账号自己的 profile 起 Chromium, 进其主对话打字发送,
        用完即关。技师与领队共用这一条路, 区别只在账号与代理。"""
        if not acc:
            raise MuseAuthError(f"account not found label={label}")
        profile_dir = profile_dir_for_account(acc)
        if not profile_dir:
            raise MuseAuthError(f"account {label} has no profile")
        # 按目标走代理（无代理 = 直连）；代理失败时引擎报
        # MuseProxyError，不回退直连。
        log.info("send target=%s label=%s profile=%s msg_len=%d proxy=%s",
                 target, label, profile_dir, len(message),
                 (proxy or {}).get("server") if proxy else "direct")
        try:
            with self._profile_lock(profile_dir):
                return self.sender.send_message(
                    profile_dir, proxy, message,
                    account_id=acc.get("id"))
        except Exception:
            self._set(browser_up=_chromium_available())
            raise

    def _send_once(self, worker, label, message):
        """单次发送尝试 (技师)。调用方须持有 self.lock。"""
        acc = load_session_for_worker(worker, get_workers().get(worker))
        proxy = effective_proxy(get_workers().get(worker, {}))
        return self._send_once_account(acc, label, message, proxy,
                                       target=f"worker:{worker}")

    def _send_with_retry(self, once_fn, on_acquired=None):
        """持锁串行发送 + 浏览器级失败再试一次 (每次新起浏览器)。
        返回引擎结果或 {ok: False, error, detail}; 不做任何计数,
        计数由调用方决定;
        on_acquired 在拿到锁后调用 (派单计数放这里, busy 不计数)。"""
        acquired = self.lock.acquire(timeout=SEND_LOCK_TIMEOUT)
        if not acquired:
            return {"ok": False, "verified": False, "error": "busy",
                    "detail": "another send in progress (lock timeout)"}
        try:
            if on_acquired is not None:
                on_acquired()
            try:
                return once_fn()
            except MuseProxyError as e:
                # 代理本身坏了 (节点挂了/认证失败): 再试也没用,
                # 直接失败, 不重试、不回退直连 (回退会让账号 IP 乱跳)。
                err = f"MuseProxyError: {e}"[:300]
                self._set(last_error=err)
                return {"ok": False, "verified": False,
                        "error": "proxy_failed", "detail": err}
            except (MuseAuthError, MuseGenerationError) as e:
                err = f"{type(e).__name__}: {e}"[:300]
                # 鉴权问题（或进不了主对话）重试也没用，直接失败。
                if isinstance(e, MuseAuthError) or "not in main chat" in str(e):
                    self._set(last_error=err)
                    return {"ok": False, "verified": False,
                            "error": "session_expired"
                            if isinstance(e, MuseAuthError)
                            else "not_in_main_chat",
                            "detail": err}
                # 浏览器级问题（非鉴权）才值得再试一次。
                log.warning("send failed (%s); retrying once with a fresh "
                            "browser", err)
                try:
                    return once_fn()
                except MuseAuthError as e2:
                    self._set(last_error=f"retry session expired: {e2}"[:300])
                    return {"ok": False, "verified": False,
                            "error": "session_expired",
                            "detail": f"retry session expired: {e2}"[:300]}
                except MuseProxyError as e2:
                    self._set(last_error=f"retry proxy failed: {e2}"[:300])
                    return {"ok": False, "verified": False,
                            "error": "proxy_failed",
                            "detail": f"retry proxy failed: {e2}"[:300]}
                except Exception as e2:  # noqa: BLE001
                    self._set(last_error=f"retry failed: {e2}"[:300])
                    return {"ok": False, "verified": False,
                            "error": "send_failed",
                            "detail": f"retry failed: "
                                      f"{type(e2).__name__}: {e2}"[:300]}
        finally:
            self.lock.release()

    def send(self, worker, message):
        """给技师串行发送一次 (派单计数 +1)。"""
        cfg = get_workers().get(worker)
        if not cfg:
            return {"ok": False, "verified": False, "error": "unknown_worker",
                    "detail": f"worker {worker} not in workers config"}
        label = cfg["label"]
        t0 = time.time()

        def _count():
            with self.state_lock:
                self.sends_total += 1

        out = self._send_with_retry(
            lambda: self._send_once(worker, label, message),
            on_acquired=_count)
        if out.get("ok"):
            with self.state_lock:
                self.sends_ok += 1
                self.last_send_at = time.time()
                self.last_send_worker = worker
                self.last_error = None
                self.browser_up = True
            out["elapsed_s"] = round(time.time() - t0, 1)
        return out

    def send_to_account(self, account_id, label, message, proxy=None,
                        target="account"):
        """给任一账号成员发主对话: 不计派单。"""
        acc = load_session_by_id(account_id)
        if not acc:
            return {"ok": False, "verified": False,
                    "error": "session_expired",
                    "detail": "账号会话找不到了 (可能已被删)",
                    "safe_to_retry": True}
        t0 = time.time()
        out = self._send_with_retry(
            lambda: self._send_once_account(
                acc, label, message, proxy, target=target))
        if out.get("ok"):
            self._set(last_error=None, browser_up=True)
            out["elapsed_s"] = round(time.time() - t0, 1)
        return out

    def send_to_leader(self, account_id, label, message):
        """给领队本人发一条: 用已保存的领队 profile 进其主对话,
        与成员发送共用串行锁; 不计派单计数。出口与领队登录一致
        (专属代理或直连)。"""
        acc = load_session_by_id(account_id)
        if not acc:
            return {"ok": False, "verified": False,
                    "error": "session_expired",
                    "detail": "领队账号的会话找不到了 (可能已被删)"}
        t0 = time.time()
        out = self._send_with_retry(
            lambda: self._send_once_account(
                acc, label, message, leader_proxy(), target="leader"))
        if out.get("ok"):
            self._set(last_error=None, browser_up=True)
            out["elapsed_s"] = round(time.time() - t0, 1)
        return out


    # ---------- 领队主对话历史只读抓取 (owner 2026-12-16) ----------
    def _refresh_leader_history_bg(self):
        """单飞后台刷新领队历史缓存，不阻塞任何请求。"""
        lock = getattr(self, "_leader_hist_bg_lock", None)
        if lock is None:
            lock = self._leader_hist_bg_lock = threading.Lock()
        if not lock.acquire(blocking=False):
            return
        def _run():
            try:
                self.read_leader_history(force=True)
            except Exception:  # noqa: BLE001 - 后台刷新失败静默
                log.warning("leader history bg refresh failed",
                            exc_info=True)
            finally:
                lock.release()
        threading.Thread(target=_run, daemon=True,
                         name="leader-history-refresh").start()

    def read_leader_history(self, force=False):
        """领队 profile 只读打开主对话抓最近气泡（不发送、不耗
        生成、串行锁排队）。缓存 /svcdata/leader-history.json，
        120 秒内非 force 直接回缓存；抓不到回 ok=False+原因，
        有旧缓存时带旧缓存明示 stale。"""
        cache_file = os.environ.get(
            "PMO_LEADER_HISTORY_FILE", "/svcdata/leader-history.json")
        cached = {}
        try:
            with open(cache_file, encoding="utf-8") as f:
                cached = json.load(f) or {}
        except Exception:  # noqa: BLE001
            cached = {}
        age = time.time() - float(cached.get("fetched_at") or 0)
        if not force and cached.get("messages") and age < 120:
            return {"ok": True, "cached": True, **cached}
        if not force:
            # owner 2026-12-16 私聊加载不出来：摘要/详情绝不
            # 同步等浏览器抓取（锁 120s+页面等待拖死首屏）。
            # 缓存优先立即返回，过期只触发单飞后台刷新；
            # 显式 force（三个点重试同步）才同步抓。
            self._refresh_leader_history_bg()
            return {"ok": bool(cached.get("messages")),
                    "cached": True, "stale": True,
                    "refreshing": True,
                    "messages": cached.get("messages") or [],
                    "fetched_at": cached.get("fetched_at")}
        rec = load_leader_record()
        acc = load_session_by_id(rec.get("account_id"))
        if not acc:
            return {"ok": False, "error": "leader_unlinked",
                    "detail": "领队账号未关联，无法读主对话",
                    "messages": cached.get("messages") or [],
                    "fetched_at": cached.get("fetched_at")}
        profile_dir = profile_dir_for_account(acc)
        acquired = self.lock.acquire(timeout=120)
        if not acquired:
            return {"ok": False, "error": "busy",
                    "detail": "浏览器忙（派单中），稍后再同步",
                    "messages": cached.get("messages") or [],
                    "fetched_at": cached.get("fetched_at")}
        pw = context = None
        try:
            pw, context = self.sender._launch(profile_dir, leader_proxy())
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://muse.ai/",
                      wait_until="domcontentloaded", timeout=60_000)
            self.sender._wait_ws_ready(page, timeout=60)
            st = self.sender._auth_state(page)
            if st.get("has_login_form") or not st.get("authenticated"):
                return {"ok": False, "error": "session_expired",
                        "detail": "领队登录态失效，需重新登录领队账号",
                        "messages": cached.get("messages") or [],
                        "fetched_at": cached.get("fetched_at")}
            # 气泡虚拟列表晚渲染：等气泡出现再抓（实测约 3 秒）
            for _ in range(10):
                n = page.evaluate(
                    "document.querySelectorAll("
                    "'div[class*=hatch-chat-groupable-bubble]').length")
                if n:
                    break
                page.wait_for_timeout(2000)
            raw = page.evaluate(JS_CATCH_UP)
            data = json.loads(raw) if isinstance(raw, str) else raw
            msgs = [{"role": it.get("role"),
                     "text": str(it.get("text") or "")[:8000]}
                    for it in (data.get("items") or [])
                    if it.get("text")]
            out = {"ok": True, "cached": False, "messages": msgs,
                   "fetched_at": time.time(),
                   "generating": bool(data.get("generating"))}
            try:
                tmp = cache_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({k: out[k] for k in
                               ("messages", "fetched_at")}, f,
                              ensure_ascii=False)
                os.chmod(tmp, 0o600)
                os.replace(tmp, cache_file)
            except OSError:
                pass
            return out
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": type(e).__name__,
                    "detail": f"抓取失败：{e}"[:300],
                    "messages": cached.get("messages") or [],
                    "fetched_at": cached.get("fetched_at"),
                    "stale": bool(cached.get("messages"))}
        finally:
            if context is not None:
                self.sender._close(pw, context)
            self.lock.release()

    # ---------- 成员 Muse 自设头像抓取缓存 (owner 2026-12-16) ----------
    def fetch_member_avatar(self, wid):
        """打开成员 profile 只读抓 Muse 自设头像图，缓存落
        /svcdata/avatars/<wid>.png（不热链 blob 地址）。
        取不到回 ok=False，前端回退编号圆。"""
        if wid == "leader":
            rec = load_leader_record()
            acc = load_session_by_id(rec.get("account_id"))
            proxy = leader_proxy()
        else:
            cfg = get_workers().get(wid)
            if not cfg:
                return {"ok": False, "detail": "unknown worker"}
            acc = load_session_for_worker(wid, cfg)
            proxy = effective_proxy(cfg)
        if not acc:
            return {"ok": False, "detail": "account not found"}
        profile_dir = profile_dir_for_account(acc)
        acquired = self.lock.acquire(timeout=120)
        if not acquired:
            return {"ok": False, "detail": "busy"}
        pw = context = None
        try:
            pw, context = self.sender._launch(profile_dir, proxy)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://muse.ai/",
                      wait_until="domcontentloaded", timeout=60_000)
            self.sender._wait_ws_ready(page, timeout=60)
            for _ in range(10):
                n = page.evaluate(
                    "document.querySelectorAll('img').length")
                if n:
                    break
                page.wait_for_timeout(2000)
            b64 = page.evaluate("""async () => {
              const imgs = [...document.querySelectorAll('img')]
                .filter(i => i.naturalWidth >= 128 &&
                  (i.currentSrc || i.src || '').startsWith('blob:'));
              if (!imgs.length) return null;
              const res = await fetch(imgs[0].currentSrc || imgs[0].src);
              const buf = await res.arrayBuffer();
              let bin = '';
              const bytes = new Uint8Array(buf);
              for (let i = 0; i < bytes.length; i += 8192)
                bin += String.fromCharCode.apply(
                  null, bytes.subarray(i, i + 8192));
              return btoa(bin);
            }""")
            if not b64:
                return {"ok": False, "detail": "页面未找到自设头像图"}
            import base64 as _b64
            data = _b64.b64decode(b64)
            if len(data) < 500 or len(data) > 5 * 1024 * 1024:
                return {"ok": False, "detail": "头像图大小异常"}
            dest_dir = os.environ.get(
                "PMO_AVATAR_DIR", "/svcdata/avatars")
            os.makedirs(dest_dir, exist_ok=True)
            dest = os.path.join(dest_dir, f"{wid}.png")
            tmp = dest + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
            return {"ok": True, "bytes": len(data), "path": dest}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"{type(e).__name__}: {e}"[:200]}
        finally:
            if context is not None:
                self.sender._close(pw, context)
            self.lock.release()

    # ---------- 协议侧车取凭证 (一期, 现取现用不落库) ----------
    def fetch_cookies(self, worker):
        """串行锁内打开该技师 profile 现取 Cookie 头进内存, 取完关
        浏览器。只供 proto_sidecar 注入, 绝不落盘/记日志。"""
        if worker == "leader":
            rec = load_leader_record()
            acc = load_session_by_id(rec.get("account_id"))
            if not acc:
                raise MuseAuthError("account not found worker=leader")
            return self._fetch_cookies_account(
                acc, leader_proxy(), "leader")
        cfg = get_member_config(worker)
        if not cfg:
            raise MuseAuthError(f"worker {worker} not in members config")
        acc = load_session_for_member(worker, cfg)
        if not acc:
            raise MuseAuthError(f"account not found worker={worker}")
        return self._fetch_cookies_account(acc, effective_proxy(cfg), worker)

    def _fetch_cookies_account(self, acc, proxy, worker):
        """只读 profile 现存 Cookie, 不打开页面不等待应用加载。

        不同 profile 并发 (信号量限 4), 同 profile 与派单互斥。
        登录态是否仍有效由协议建连鉴权判定, 失效即报错回退,
        不在此白等页面。Cookie 只进内存返回, 不落盘不记日志。
        """
        profile_dir = profile_dir_for_account(acc)
        if not profile_dir:
            raise MuseAuthError(f"worker {worker} has no profile")
        # 直读优先: 毫秒级, 不起 Chromium、不占并发信号量,
        # 重启冷启动当前会话不被全队预热堵 (2026-12-16)。
        if os.environ.get("PMO_COOKIE_DIRECT", "1") != "0":
            _t0 = time.monotonic()
            try:
                header = _direct_profile_cookies(profile_dir)
                log.debug("cookie fetch wid=%s method=direct "
                         "elapsed=%.3fs", worker,
                         time.monotonic() - _t0)
                return header
            except MuseAuthError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("cookie direct read failed wid=%s "
                            "err=%s, fallback browser", worker,
                            type(e).__name__)
        if not self._cookie_sem.acquire(timeout=SEND_LOCK_TIMEOUT):
            raise RuntimeError("busy: cookie fetch queue timeout")
        pw = context = None
        try:
            with self._profile_lock(profile_dir):
                pw, context = self.sender._launch(
                    profile_dir, proxy,
                    viewport={"width": 800, "height": 600})
                cookies = context.cookies("https://muse.ai")
            pairs = [f"{c['name']}={c['value']}" for c in cookies
                     if c.get("name") and c.get("value")]
            if not any(c.get("name") == "hatch_sess" for c in cookies):
                raise MuseAuthError("no hatch_sess in profile cookies")
            return "; ".join(pairs)
        finally:
            if context is not None:
                self.sender._close(pw, context)
            self._cookie_sem.release()

    # ---------- 账号登录测试 (管理后台「测试」按钮用) ----------
    def test_account(self, profile_dir, account_id, proxy,
                     seed_cookies=None, seed_expires=None,
                     allow_empty=False, is_cancelled=None):
        """测一个账号的登录状态: 用它的 profile 开一页、进主对话、
        确认能正常加载, 不发消息 (只读)。返回 {"ok", "error", "detail",
        "ms"}。走 MANAGER 的锁, 与 /send 串行。
        seed_cookies 只在导入账号时用一次（把粘贴的 cookie 灌进
        profile）；平时 profile 里已有登录态，不用传。
        allow_empty 只给登录收尾用：新账号主对话没有历史时，
        已登进应用就算登录有效（见 pw_engine.test_login）；
        派单和后台「测试」按钮不传，仍走严格的主对话检查。
        is_cancelled 只给登录收尾用：用户点了取消时立刻中止验证，
        返回 error="cancelled"；不传时行为不变。"""
        t0 = time.time()
        acquired = self.lock.acquire(timeout=120)
        if not acquired:
            return {"ok": False, "error": "busy",
                    "detail": "另一条发送正在进行, 请稍后再测",
                    "ms": round((time.time() - t0) * 1000)}
        try:
            out = self.sender.test_login(
                profile_dir, proxy, account_id=account_id,
                seed_cookies=seed_cookies, seed_expires=seed_expires,
                allow_empty=allow_empty, is_cancelled=is_cancelled)
            if out.get("ok"):
                self._set(browser_up=True, last_error=None)
            return out
        finally:
            self.lock.release()

    # ---------- 对话附件下载 (100MB 以内默认通道) ----------
    def fetch_attachment(self, worker, filename):
        """用技师 profile 下载其主对话里的附件到交付目录。
        与 /send 共用串行锁；失败返回 ok=False + fallback 提示，
        调用方改走对话交付。"""
        cfg = get_workers().get(worker)
        if not cfg:
            return {"ok": False, "error": "unknown_worker",
                    "detail": f"worker {worker} not in workers config",
                    "ms": 0}
        label = cfg["label"]
        acc = load_session_for_worker(worker, cfg)
        if not acc:
            return {"ok": False, "error": "session_expired",
                    "detail": f"account not found label={label}", "ms": 0}
        profile_dir = profile_dir_for_account(acc)
        proxy = effective_proxy(cfg)
        dest_dir = os.path.join(DELIVERIES_DIR, label)
        t0 = time.time()
        acquired = self.lock.acquire(timeout=SEND_LOCK_TIMEOUT)
        if not acquired:
            return {"ok": False, "error": "busy",
                    "detail": "another browser task in progress",
                    "fallback": "dialogue",
                    "ms": round((time.time() - t0) * 1000)}
        try:
            out = self.sender.fetch_attachment(
                profile_dir, proxy, filename, dest_dir,
                account_id=acc.get("id"))
        except MuseAuthError as e:
            return {"ok": False, "error": "session_expired",
                    "detail": f"登录已失效: {e}"[:300],
                    "fallback": "dialogue",
                    "ms": round((time.time() - t0) * 1000)}
        except MuseProxyError as e:
            return {"ok": False, "error": "proxy_failed",
                    "detail": f"代理失败: {e}"[:300],
                    "fallback": "dialogue",
                    "ms": round((time.time() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "fetch_failed",
                    "detail": f"{type(e).__name__}: {e}"[:300],
                    "fallback": "dialogue",
                    "ms": round((time.time() - t0) * 1000)}
        finally:
            self.lock.release()
        out["worker"] = worker
        out["label"] = label
        out["filename"] = filename
        return out


MANAGER = BrowserManager()

# --- 协议侧车开关 + 额度快照 (模块缺失不拖垮派单) ---
try:
    import proto_sidecar as _proto_sidecar
except Exception as _e:  # noqa: BLE001
    _proto_sidecar = None
    log.warning("proto_sidecar unavailable: %s", _e)
try:
    import quota_service as _quota_service
except Exception as _e:  # noqa: BLE001
    _quota_service = None
    log.warning("quota_service unavailable: %s", _e)


def _internal_send(body):
    """内部派单: 复用 /send handler 全逻辑 (幂等/回退),
    不经 HTTP。返回 (status, dict)。"""
    import json as _json
    resp = send(body, authorization="Bearer " + get_send_key())
    try:
        data = _json.loads(resp.body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        data = {"ok": False, "error": "internal_send_parse"}
    return resp.status_code, data


def _dispatch_meta(data):
    data = data if isinstance(data, dict) else {}
    error = data.get("error") or data.get("status")
    uncertain = bool(data.get("uncertain")) or error in (
        "proto_uncertain", "send_error_uncertain", "sent_unconfirmed",
        "duplicate_suspected") or bool(data.get("duplicate_suspected"))
    safe = bool(data.get("safe_to_retry") or data.get("safe_to_fallback"))
    if not safe and not uncertain and error in (
            "busy", "browser_restart_failed", "dispatch_missing",
            "not_in_main_chat", "proxy_failed", "session_expired",
            "side_chat_proto_failed", "side_chat_proto_unavailable",
            "unknown_worker", "pre_send_error", "disabled",
            "missing_session_cookie", "cookie_fetch_failed"):
        safe = True
    return {"error": error, "status": data.get("status") or error,
            "safe_to_fallback": bool(data.get("safe_to_fallback")),
            "safe_to_retry": bool(safe and not uncertain),
            "uncertain": uncertain,
            "duplicate_suspected": bool(data.get("duplicate_suspected"))}


def _channel_dispatch(worker_id, message, session_id=None,
                      options=None):
    """成员直发通道: 对话交付。"""
    body = {"worker": str(worker_id), "message": message}
    if session_id:
        body["session_id"] = session_id
    if isinstance(options, dict) and options.get("idempotency_key"):
        body["idempotency_key"] = options["idempotency_key"]
    status, data = _internal_send(body)
    return {"ok": bool(data.get("ok")), "channel": data.get("channel"),
            "detail": data.get("detail") or data.get("error") or "",
            "session_id": data.get("session_id"),
            **_dispatch_meta(data)}


# 成员附件: 用一次性签名下载链接把 服务器 私聊附件交给该账号。
# 只存 token 哈希, 绑单个 inbox 文件, 24 小时过期。
_CHAT_FILE_TOKEN_FILE = os.environ.get(
    "PMO_CHAT_FILE_TOKEN_FILE", "/svcdata/chat-file-tokens.json")
_CHAT_FILE_TOKEN_TTL_S = 24 * 3600
_CHAT_FILE_TOKEN_LOCK = threading.Lock()


def _atomic_write_token_json(path, data):
    """令牌文件 (只存哈希) 原子落盘: 同目录唯一 tmp + finally
    清理, 并发保存不撞名、不留 tmp。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(
        parent,
        f".{os.path.basename(path)}.{os.getpid()}."
        f"{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _chat_file_tokens():
    try:
        with open(_CHAT_FILE_TOKEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_chat_file_tokens(data):
    _atomic_write_token_json(_CHAT_FILE_TOKEN_FILE, data)


def _issue_chat_file_url(member_id, attachment):
    public_url = str(effective_access().get("url") or "").rstrip("/")
    if not public_url:
        return None
    rel = str((attachment or {}).get("rel_path") or "").strip()
    stored = str((attachment or {}).get("stored_name") or "").strip()
    parts = rel.split("/")
    cfg = get_member_config(member_id) or {}
    safe_label = re.sub(r"[/\\]", "_",
                        str(cfg.get("label") or member_id)).strip()
    if safe_label in ("", ".", ".."):
        safe_label = str(member_id)
    if (len(parts) != 2 or parts[0] != safe_label
            or parts[1] != stored
            or not stored.startswith("inbox-")
            or stored.startswith(".") or "/" in stored
            or "\\" in rel):
        return None
    base = os.path.realpath(DELIVERIES_DIR)
    target = os.path.realpath(os.path.join(base, *parts))
    if (os.path.commonpath([base, target]) != base
            or not os.path.isfile(target) or os.path.islink(target)):
        return None
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _CHAT_FILE_TOKEN_LOCK:
        data = {k: v for k, v in _chat_file_tokens().items()
                if isinstance(v, dict)
                and float(v.get("expires_at") or 0) > now}
        data[digest] = {
            "member_id": str(member_id), "rel_path": rel,
            "filename": os.path.basename(
                str((attachment or {}).get("name") or stored)),
            "expires_at": now + _CHAT_FILE_TOKEN_TTL_S}
        _save_chat_file_tokens(data)
    return public_url + "/chat-file/" + token


def _resolve_chat_file_token(token):
    token = str(token or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,96}", token):
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _CHAT_FILE_TOKEN_LOCK:
        data = _chat_file_tokens()
        rec = data.get(digest)
        if not isinstance(rec, dict) \
                or float(rec.get("expires_at") or 0) <= time.time():
            if digest in data:
                data.pop(digest, None)
                _save_chat_file_tokens(data)
            return None
    rel = str(rec.get("rel_path") or "")
    parts = [x for x in rel.split("/") if x]
    if len(parts) != 2 or parts[1].startswith(".") \
            or not parts[1].startswith("inbox-"):
        return None
    base = os.path.realpath(DELIVERIES_DIR)
    target = os.path.realpath(os.path.join(base, *parts))
    if os.path.commonpath([base, target]) != base \
            or not os.path.isfile(target) or os.path.islink(target):
        return None
    return target, str(rec.get("filename") or parts[1])


# 成员文件箱 (owner 2026-12-22): 互联派单文件走 服务器, 不走
# 附件确认。每位技师一个文件箱 deliveries/互联/<技师>/
# inbox(素材)+outbox(交付); 令牌绑技师+读写范围, 7 天过期,
# 服务端只存哈希, 明文只随互联派单消息下发, 不写日志。
# 派单时现签现发, 过期重签。领队放素材/取交付走同一套口
# 带 send key。
_MEMBER_FILE_TOKEN_FILE = os.environ.get(
    "PMO_MEMBER_FILE_TOKEN_FILE", "/svcdata/member-file-tokens.json")
_MEMBER_FILE_TOKEN_TTL_S = 7 * 24 * 3600
_MEMBER_FILE_TOKEN_MAX_PER_WORKER = 8
_MEMBER_FILE_MAX_BYTES = _env_int(
    "PMO_MEMBER_FILE_MAX_BYTES", 500 * 1024 * 1024, minimum=1)
_MEMBER_FILE_TOKEN_LOCK = threading.Lock()
_MEMBER_FILE_SHA_CACHE = {}


def _member_file_tokens():
    try:
        with open(_MEMBER_FILE_TOKEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_member_file_tokens(data):
    _atomic_write_token_json(_MEMBER_FILE_TOKEN_FILE, data)


def _member_file_box_dir(worker_id, box):
    """技师文件箱目录; box 只认 inbox/outbox, 目录名用成员
    label 清洗后落盘, 不吃请求输入。未知成员返回 None。"""
    if box not in ("inbox", "outbox"):
        return None
    wid = str(worker_id or "").strip()
    cfg = get_member_config(wid)
    if not cfg or cfg.get("is_leader"):
        return None
    label = re.sub(r"[/\\]", "_", str(cfg.get("label") or wid)).strip()
    if label in ("", ".", ".."):
        label = wid
    dup = [w for w, c in get_workers().items()
           if w != wid and re.sub(
               r"[/\\]", "_", str(c.get("label") or w)).strip() == label]
    if dup:
        label = f"{label}-{wid}"
    return os.path.join(DELIVERIES_DIR, "互联", label, box)


def _issue_member_file_access(worker_id):
    """给技师签发本人文件箱读写令牌; 未知成员/无公网不签。"""
    wid = str(worker_id or "").strip()
    cfg = get_member_config(wid)
    public_url = str(effective_access().get("url") or "").rstrip("/")
    if not public_url or not cfg or cfg.get("is_leader"):
        return None
    token = "mft_" + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _MEMBER_FILE_TOKEN_LOCK:
        data = {k: v for k, v in _member_file_tokens().items()
                if isinstance(v, dict)
                and float(v.get("expires_at") or 0) > now}
        same = [(k, v) for k, v in data.items()
                if str(v.get("worker_id") or "") == wid]
        same.sort(key=lambda kv: float(
            kv[1].get("created_at") or 0), reverse=True)
        for old_digest, _rec in same[
                _MEMBER_FILE_TOKEN_MAX_PER_WORKER - 1:]:
            data.pop(old_digest, None)
        data[digest] = {
            "worker_id": wid, "scope": "readwrite",
            "created_at": now,
            "expires_at": now + _MEMBER_FILE_TOKEN_TTL_S}
        _save_member_file_tokens(data)
    base = public_url + "/member-files/" + quote(wid, safe="")
    return {"manifest_url": base, "upload_url": base + "/upload",
            "token": token,
            "expires_at": now + _MEMBER_FILE_TOKEN_TTL_S,
            "worker_id": wid, "label": cfg.get("label") or wid}


def _revoke_member_file_tokens(worker_id):
    """撤销某技师全部文件箱令牌; 日志只记成员 id 与条数。"""
    wid = str(worker_id or "").strip()
    with _MEMBER_FILE_TOKEN_LOCK:
        data = _member_file_tokens()
        doomed = [k for k, v in data.items()
                  if isinstance(v, dict)
                  and str(v.get("worker_id") or "") == wid]
        for k in doomed:
            data.pop(k, None)
        if doomed:
            _save_member_file_tokens(data)
    if doomed:
        log.info("revoked %d member file tokens for %s",
                 len(doomed), wid)
    return len(doomed)


def _check_member_file_access(authorization, worker_id):
    """文件箱鉴权: send key (领队) 或本人令牌 (技师)。
    返回 (kind, digest); 令牌只能开自己的箱。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401,
                            detail="missing bearer token")
    token = authorization[7:].strip()
    send_key = get_send_key()
    if send_key and secrets.compare_digest(
            token.encode("utf-8"), send_key.encode("utf-8")):
        return "send_key", None
    if not re.fullmatch(r"mft_[A-Za-z0-9_-]{32,96}", token):
        raise HTTPException(status_code=401,
                            detail="bad member file token")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _MEMBER_FILE_TOKEN_LOCK:
        rec = _member_file_tokens().get(digest)
    if not isinstance(rec, dict) \
            or float(rec.get("expires_at") or 0) <= time.time() \
            or str(rec.get("worker_id") or "") != str(worker_id or ""):
        raise HTTPException(status_code=401,
                            detail="bad member file token")
    cfg = get_member_config(worker_id)
    if not cfg or cfg.get("is_leader"):
        raise HTTPException(status_code=403,
                            detail="member file token revoked")
    return "token", digest


# 签名 URL (owner 2026-12-22): 带 Authorization 令牌头的
# 取传请求在技师侧逐请求弹审批卡且无一直允许; 改签名 URL
# (无令牌头) 试普通联网卡。签名绑技师+操作+箱+文件名+过期
# (+可选上传 SHA), HMAC 密钥由服务端 send key 派生 (或
# PMO_MEMBER_FILE_SIGNING_KEY 覆盖), 不落盘、不进聊天/日志;
# 旧令牌头方式保留兼容。签名 URL 本身即凭证, 只随互联派单
# 发给本人, 过期自动失效。
_MEMBER_FILE_SIGNED_TTL_S = 7 * 24 * 3600


def _member_file_signing_key():
    raw = os.environ.get("PMO_MEMBER_FILE_SIGNING_KEY") or ""
    if raw:
        return hashlib.sha256(
            ("musehub-member-file-signing-v1:" + raw)
            .encode("utf-8")).digest()
    send_key = get_send_key()
    if not send_key:
        return None
    return hashlib.sha256(
        ("musehub-member-file-signing-v1:" + send_key)
        .encode("utf-8")).digest()


def _member_file_signature(worker_id, op, box, filename, exp,
                           sha256=""):
    key = _member_file_signing_key()
    if not key:
        return None
    canonical = "\n".join([
        "v1", str(worker_id), op, box, filename, str(int(exp)),
        str(sha256 or "").lower()])
    return hmac.new(key, canonical.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _verify_member_file_signature(worker_id, op, box, filename,
                                  exp_raw, sig, sha256=""):
    """校验签名 URL 参数; 过期/篡改/串文件一律 False。"""
    try:
        exp = int(str(exp_raw or ""))
    except ValueError:
        return False
    if exp <= time.time() or not re.fullmatch(
            r"[0-9a-f]{64}", str(sig or "")):
        return False
    cfg = get_member_config(worker_id)
    if not cfg or cfg.get("is_leader"):
        return False
    expect = _member_file_signature(
        worker_id, op, box, filename, exp, sha256)
    return bool(expect) and secrets.compare_digest(expect, sig)


def _issue_member_file_signed_urls(worker_id, download_filename="",
                                   upload_filename="",
                                   upload_sha256="",
                                   ttl_seconds=None):
    """给技师签下载 inbox 指定文件 / 上传 outbox 指定文件名的
    签名 URL; 未知成员/无公网/文件名不合法返回 None。"""
    wid = str(worker_id or "").strip()
    cfg = get_member_config(wid)
    public_url = str(effective_access().get("url") or "").rstrip("/")
    if not public_url or not cfg or cfg.get("is_leader"):
        return None
    try:
        ttl = int(ttl_seconds) if ttl_seconds else \
            _MEMBER_FILE_SIGNED_TTL_S
    except (TypeError, ValueError):
        return None
    ttl = max(60, min(ttl, _MEMBER_FILE_SIGNED_TTL_S))
    exp = int(time.time()) + ttl
    out = {"worker_id": wid, "label": cfg.get("label") or wid,
           "expires_at": exp}
    base = public_url + "/member-files/" + quote(wid, safe="")
    if download_filename:
        name = _safe_filename(str(download_filename))
        if not name or name.startswith(".") \
                or name.endswith(".part"):
            return None
        sig = _member_file_signature(wid, "download", "inbox",
                                     name, exp)
        if not sig:
            return None
        out["download_url"] = (
            base + "/inbox/" + quote(name, safe="")
            + f"?exp={exp}&sig={sig}")
        out["download_filename"] = name
    if upload_filename:
        name = _safe_filename(str(upload_filename))
        if not name or name.startswith(".") \
                or name.endswith(".part"):
            return None
        sha = str(upload_sha256 or "").strip().lower()
        if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
            return None
        sig = _member_file_signature(wid, "upload", "outbox",
                                     name, exp, sha)
        if not sig:
            return None
        out["upload_url"] = (
            base + "/upload?filename=" + quote(name, safe="")
            + f"&exp={exp}&sig={sig}"
            + (f"&sha256={sha}" if sha else ""))
        out["upload_filename"] = name
        if sha:
            out["upload_sha256"] = sha
    if "download_url" not in out and "upload_url" not in out:
        return None
    return out


# 分片续传 (owner 2026-12-22): 公网上传链路慢且抖, 整文件
# 传一半撞超时就全废。分片走同一上传口 POST
# /member-files/<技师>/upload?action=chunk|status|complete,
# 鉴权同整文件 (签名 URL 绑技师+文件名+过期[+SHA] / 本人
# 令牌 / 领队 send key), 不新增公网路径。分片暂存
# <箱>/.chunks/<会话键>/, 会话键绑技师+箱+文件名+整文件
# SHA+总字节; status 查已收分片断点续传, complete 合并核
# 字节+SHA 后原子落盘、同名不覆盖; 暂存 7 天过期清理。
_MEMBER_FILE_CHUNK_MIN = 64 * 1024
_MEMBER_FILE_CHUNK_MAX = 1024 * 1024
_MEMBER_FILE_CHUNK_TTL_S = 7 * 24 * 3600
_MEMBER_FILE_CHUNK_LOCK = threading.Lock()


def _member_chunk_session_dir(base, worker_id, box, filename,
                              sha256, total_size):
    key = hashlib.sha256("\n".join([
        str(worker_id), box, filename, sha256,
        str(total_size)]).encode("utf-8")).hexdigest()[:32]
    return os.path.join(base, ".chunks", key)


def _member_chunk_sweep(base):
    """清掉本箱过期分片暂存 (meta mtime 超 TTL); 顺手清
    空 .chunks。只动 .chunks 下的会话目录。"""
    root = os.path.join(base, ".chunks")
    try:
        names = os.listdir(root)
    except OSError:
        return
    now = time.time()
    for name in names:
        path = os.path.join(root, name)
        if not re.fullmatch(r"[0-9a-f]{32}", name) \
                or not os.path.isdir(path) or os.path.islink(path):
            continue
        try:
            mtime = os.path.getmtime(os.path.join(path, "meta.json"))
        except OSError:
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
        if now - mtime > _MEMBER_FILE_CHUNK_TTL_S:
            shutil.rmtree(path, ignore_errors=True)
    try:
        os.rmdir(root)
    except OSError:
        pass


def _member_chunk_params(request, signed_sha):
    """解析/校验分片参数; 不合法抛 400。整文件 SHA 必填,
    签名绑了 SHA 时必须一致。"""
    q = request.query_params
    # 整文件 SHA 走 file_sha256, 不占用签名绑定的 sha256 参数,
    # 没绑 SHA 的现行签名 URL 也能直接分片传。
    sha = str(q.get("file_sha256") or "").strip().lower() \
        or signed_sha
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise HTTPException(status_code=400,
                            detail="chunk upload needs sha256")
    if signed_sha and not secrets.compare_digest(sha, signed_sha):
        raise HTTPException(status_code=400,
                            detail="sha256 mismatch")
    try:
        total_size = int(q.get("total_size") or "")
        chunk_size = int(q.get("chunk_size") or "")
        total_chunks = int(q.get("total_chunks") or "")
    except ValueError:
        raise HTTPException(status_code=400,
                            detail="bad chunk params")
    if total_size < 0 or total_size > _MEMBER_FILE_MAX_BYTES \
            or not (_MEMBER_FILE_CHUNK_MIN <= chunk_size
                    <= _MEMBER_FILE_CHUNK_MAX) \
            or total_chunks != max(
                1, -(-total_size // chunk_size)):
        raise HTTPException(status_code=400,
                            detail="bad chunk params")
    return sha, total_size, chunk_size, total_chunks


def _member_chunk_received(session_dir, total_chunks):
    got = []
    for i in range(total_chunks):
        if os.path.isfile(os.path.join(
                session_dir, f"{i:06d}.part")):
            got.append(i)
    return got


def _notify_member_file_landed(worker_id, box, filename, size,
                               sha256=""):
    """落箱通知 (2026-12-22 删群聊后): outbox 上传完成只记
    日志, 不再扫群唤醒领队; 领队靠互联回报+查文件箱核对。"""
    if box != "outbox":
        return
    log.info("member file landed worker=%s box=%s file=%s "
             "size=%s sha256=%s", worker_id, box, filename,
             size, sha256)


def _record_member_file_use(digest, byte_count=0, upload=False):
    if not digest:
        return
    with _MEMBER_FILE_TOKEN_LOCK:
        data = _member_file_tokens()
        rec = data.get(digest)
        if not isinstance(rec, dict):
            return
        rec["last_used_at"] = time.time()
        rec["uses"] = int(rec.get("uses") or 0) + 1
        if byte_count and upload:
            rec["upload_bytes"] = int(
                rec.get("upload_bytes") or 0) + int(byte_count)
            rec["uploads"] = int(rec.get("uploads") or 0) + 1
        elif byte_count:
            rec["download_bytes"] = int(
                rec.get("download_bytes") or 0) + int(byte_count)
            rec["downloads"] = int(rec.get("downloads") or 0) + 1
        data[digest] = rec
        _save_member_file_tokens(data)


def _file_sha256_cached(target):
    st = os.stat(target)
    key = (target, st.st_size, st.st_mtime_ns)
    sha = _MEMBER_FILE_SHA_CACHE.get(key)
    if sha:
        return sha
    h = hashlib.sha256()
    with open(target, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    sha = h.hexdigest()
    if len(_MEMBER_FILE_SHA_CACHE) > 512:
        _MEMBER_FILE_SHA_CACHE.clear()
    _MEMBER_FILE_SHA_CACHE[key] = sha
    return sha


def _member_dispatch(worker_id, message, session_id=None,
                     options=None):
    """私聊/定时统一直发: 全部非领队成员同口径, 交付要求随
    正文。非直传附件附一次性签名下载链接。"""
    wid = str(worker_id)
    cfg = get_member_config(wid)
    if not cfg or cfg.get("is_leader"):
        return {"ok": False, "channel": None,
                "session_id": session_id, "error": "unknown_worker",
                "status": "unknown_worker", "safe_to_retry": True,
                "uncertain": False,
                "detail": "成员不存在，未发送"}
    options = options if isinstance(options, dict) else {}
    attachments = options.get("attachments") or []
    links = []
    for att in attachments:
        if not isinstance(att, dict) or att.get("direct"):
            continue
        url = _issue_chat_file_url(wid, att)
        if url:
            links.append(f"附件下载（24 小时有效）：{url}")
    if links:
        message = str(message).rstrip() + chr(10)*2 + chr(10).join(links)
    return _channel_dispatch(wid, message, session_id, options)


# 协议正式默认开 (owner 2026-12-16): 后台/领队接口可手动关
# 总开关或单人排除, 落盘重启不回关。
_PROTO_RUNTIME_ENABLED = None
_QUOTA_REFRESH_STATE = {"running": False, "last_run": None,
                        "last_summary": None}
_QUOTA_STATE_LOCK = threading.Lock()


def _proto_enabled(worker_id=None):
    if _proto_sidecar is None:
        return False
    return _proto_sidecar.enabled(worker_id)


def sync_avatar_assets(only=None):
    """头像灰度同步（owner 2026-12-16 定）：协议仅为头像拉取开启，
    不改变派单协议开关。领队+11技师逐个 avatar.assets 拉场景
    still/video 落盘 /svcdata/avatars/，Cookie 现取现用不落库，
    拉完即关连接。返回逐人场景数报告。"""
    if _proto_sidecar is None:
        return {"ok": False, "error": "proto_sidecar unavailable",
                "members": {}}
    targets = []
    for wid, cfg in get_all_members().items():
        if only and wid != only:
            continue
        targets.append((wid, cfg.get("label") or wid, effective_proxy(cfg)))
    dest_dir = os.environ.get("PMO_AVATAR_DIR", "/svcdata/avatars")
    os.makedirs(dest_dir, exist_ok=True)
    members = {}
    for wid, label, proxy in targets:
        res = _proto_sidecar.fetch_avatar_assets(
            wid, fetch_cookies=lambda w: MANAGER.fetch_cookies(w),
            proxy=proxy, enabled=True)
        scenes = res.get("scenes") or {}
        saved = {}
        for scene, entry in scenes.items():
            saved[scene] = {}
            for kind in ("still", "video"):
                media = entry.get(kind)
                if not media:
                    continue
                ext = media["ext"]
                if kind == "still" and scene == "idle":
                    names = [f"{wid}.{scene}.{ext}", f"{wid}.png"]
                elif kind == "still":
                    names = [f"{wid}.{scene}.{ext}"]
                else:
                    names = [f"{wid}.{scene}.{ext}"]
                for name in names:
                    dest = os.path.join(dest_dir, name)
                    tmp = dest + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(media["data"])
                    os.chmod(tmp, 0o644)
                    os.replace(tmp, dest)
                saved[scene][kind] = {"ext": ext,
                                      "bytes": len(media["data"])}
        members[wid] = {"label": label, "ok": bool(res.get("ok")),
                        "status": res.get("status"),
                        "scene_count": len(saved),
                        "scenes": saved,
                        "detail": res.get("detail")}
        log.info("avatar sync worker=%s ok=%s scenes=%d",
                 wid, members[wid]["ok"], len(saved))
    return {"ok": any(m["ok"] for m in members.values()),
            "members": members}


def _quota_targets(only=None):
    targets = []
    for wid, cfg in get_all_members().items():
        if only and wid != only:
            continue
        acc = load_session_for_member(wid, cfg)
        if not acc:
            continue
        profile_dir = profile_dir_for_account(acc)
        if profile_dir:
            targets.append({"worker_id": wid, "profile_dir": profile_dir,
                            "proxy": effective_proxy(cfg)})
    return targets


def _quota_refresh_once(only=None):
    """跑一轮 11 人额度快照 (串行锁逐人持有, 派单可插队)。"""
    if _quota_service is None:
        return {"ok": False, "error": "quota_service unavailable"}
    with _QUOTA_STATE_LOCK:
        if _QUOTA_REFRESH_STATE["running"]:
            return {"ok": False, "error": "already_running"}
        _QUOTA_REFRESH_STATE["running"] = True
    try:
        summary = _quota_service.run_all(
            _quota_targets(only), lock=MANAGER.lock)
        # 额度探针逐个拉起浏览器，跑完顺带按文件数清 profile 缓存；
        # 持浏览器串行锁，避免与正在运行的派单浏览器同时删缓存。
        if MANAGER.lock.acquire(timeout=120):
            try:
                import storage_guard as _storage_guard
                _storage_guard.run_profile_cache_once()
            except Exception:  # noqa: BLE001 - 清理失败不拖垮额度刷新
                log.warning("profile cache guard after quota failed",
                            exc_info=True)
            finally:
                MANAGER.lock.release()
        else:
            log.warning("profile cache guard after quota skipped: "
                        "browser lock busy")
        with _QUOTA_STATE_LOCK:
            _QUOTA_REFRESH_STATE["last_run"] = time.time()
            _QUOTA_REFRESH_STATE["last_summary"] = {
                k: summary.get(k) for k in
                ("total", "ok_count", "fail_count", "saved")}
        log.info("quota refresh done total=%s ok=%s fail=%s",
                 summary.get("total"), summary.get("ok_count"),
                 summary.get("fail_count"))
        try:
            import mem_guard as _mem_guard
            _mem_guard.trim_memory("quota-refresh")
        except Exception:  # noqa: BLE001 - 回收不拖垮主流程
            pass
        return {"ok": True, **_QUOTA_REFRESH_STATE["last_summary"]}
    except Exception as e:  # noqa: BLE001
        log.warning("quota refresh failed: %s", type(e).__name__)
        return {"ok": False, "error": type(e).__name__}
    finally:
        with _QUOTA_STATE_LOCK:
            _QUOTA_REFRESH_STATE["running"] = False


def _quota_timer_loop():
    interval = _env_int("PMO_QUOTA_INTERVAL_S", 6 * 3600, minimum=300)
    # 启动后先等 5 分钟再看是否需要刷新, 不抢派单冷启动窗口。
    time.sleep(300)
    while True:
        try:
            if _quota_service is not None and _quota_service.should_refresh(
                    _QUOTA_REFRESH_STATE["last_run"], interval):
                _quota_refresh_once()
        except Exception:  # noqa: BLE001
            log.warning("quota timer tick failed", exc_info=False)
        time.sleep(300)


def _quota_warning_for(worker):
    if _quota_service is None:
        return None
    try:
        store = _quota_service.load_snapshots()
        snap = (store.get("snapshots") or {}).get(worker)
        return _quota_service.quota_warning(snap)
    except Exception:  # noqa: BLE001
        return None


# ---- HTTP API (FastAPI) ----
from fastapi import Body, FastAPI, Header, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402

# --- 硬化中间件: 限流 + body 上限 (两 app 都挂) / 公网守卫 (只挂
# public_app)。纯 ASGI 实现, 不用 BaseHTTPMiddleware: 要看
# raw_path 原始字节判绕过、要流式数 body (Content-Length 缺失
# 也拦得住)、要看响应状态码记鉴权失败。
# 限流参数放模块级 dict, 测试可调小: 值可为 (次数, 窗口秒)、
# 单个次数 (窗口 60s) 或 {"limit": n, "window": s}。
RATE_LIMITS = {
    "send_key": (60, 60),            # /send 按 key 哈希
    "auth_fail_ip_path": (60, 60),   # 401 按 IP+路径 (共享出口
    # 防误封, 阈值不设太低; 超了后续请求 429 一段时间)
}
# body 上限 (字节): 超限 413。只列 API 口; 后台等内网口不设
# (内网可信, 且后台有自己的入参校验)。
BODY_LIMITS = {
    "/tts": 64 * 1024,
    "/send": 512 * 1024,
}
_rate_store = {}
_rate_lock = threading.Lock()


def _rate_cfg(name):
    v = RATE_LIMITS.get(name, (60, 60))
    if isinstance(v, dict):
        return int(v.get("limit", 60)), float(v.get("window", 60))
    if isinstance(v, (tuple, list)):
        return int(v[0]), float(v[1]) if len(v) > 1 else 60.0
    return int(v), 60.0


def _rate_prune_locked(key, window, now):
    dq = _rate_store.get(key)
    if dq is None:
        dq = _rate_store[key] = deque()
    while dq and dq[0] <= now - window:
        dq.popleft()
    if len(_rate_store) > 10000:
        # 防攻击者喷大量不同 key/IP 把内存撑爆: 顺手清过期空桶。
        for k in list(_rate_store):
            q = _rate_store[k]
            while q and q[0] <= now - window:
                q.popleft()
            if not q and k != key:
                del _rate_store[k]
    return dq


def _rate_check(key, name):
    """滑动窗口限流: 允许返回 None 并记一次; 超限返回
    Retry-After 秒数 (不记本次)。"""
    limit, window = _rate_cfg(name)
    now = time.time()
    with _rate_lock:
        dq = _rate_prune_locked(key, window, now)
        if len(dq) >= limit:
            return max(1, math.ceil(dq[0] + window - now))
        dq.append(now)
        return None


def _rate_peek(key, name):
    """只看是否已超限 (不记次): 超限返回 Retry-After, 否则 None。
    鉴权失败限流用: 先 peek 拦, 响应 401 后再 record。"""
    limit, window = _rate_cfg(name)
    now = time.time()
    with _rate_lock:
        dq = _rate_prune_locked(key, window, now)
        if len(dq) >= limit:
            return max(1, math.ceil(dq[0] + window - now))
        return None


def _rate_record(key, name):
    _limit, window = _rate_cfg(name)
    now = time.time()
    with _rate_lock:
        _rate_prune_locked(key, window, now).append(now)


async def _send_json_error(send, status, detail, extra_headers=None):
    body = json.dumps({"detail": detail}).encode("utf-8")
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(body)).encode("ascii"))]
    for k, v in (extra_headers or {}).items():
        headers.append((k.lower().encode("ascii"),
                        str(v).encode("ascii")))
    await send({"type": "http.response.start", "status": status,
                "headers": headers})
    await send({"type": "http.response.body", "body": body})


class _HardeningMiddleware:
    """限流 + body 上限 (内网/公网都挂)。
    - /send 按 key 哈希限流 (无 key 时按 IP)。
    - 鉴权失败 (401) 按 IP+路径计数, 超阈值后 429。
    - body 上限: 先看 Content-Length, 再流式读计数 (chunked
      无长度也拦), 读完重放给下游。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "")
        path = scope.get("path", "")
        client = scope.get("client") or ("unknown", 0)
        ip = str(client[0]) if client else "unknown"
        auth_fail_key = f"authfail:{ip}:{path}"
        retry = _rate_peek(auth_fail_key, "auth_fail_ip_path")
        if retry is not None:
            await _send_json_error(
                send, 429, "too many failed attempts",
                {"Retry-After": retry})
            return
        if method == "POST" and path == "/send":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            auth = headers.get("authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            bucket = ("sendkey:" + hashlib.sha256(
                token.encode("utf-8")).hexdigest()) if token \
                else f"sendip:{ip}"
            retry = _rate_check(bucket, "send_key")
        else:
            retry = None
        if retry is not None:
            await _send_json_error(send, 429, "rate limited",
                                   {"Retry-After": retry})
            return
        limit = BODY_LIMITS.get(path) if method in (
            "POST", "PUT", "PATCH") else None
        if limit is not None:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            try:
                declared = int(headers.get("content-length") or "")
            except ValueError:
                declared = None
            if declared is not None and declared > limit:
                await _send_json_error(send, 413, "request body too large")
                return
            body = b""
            while True:
                msg = await receive()
                if msg.get("type") == "http.disconnect":
                    return
                if msg.get("type") != "http.request":
                    continue
                body += msg.get("body", b"")
                if len(body) > limit:
                    await _send_json_error(
                        send, 413, "request body too large")
                    return
                if not msg.get("more_body"):
                    break
            replayed = False

            async def replay_receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body,
                            "more_body": False}
                return {"type": "http.request", "body": b"",
                        "more_body": False}

            receive = replay_receive
        status_holder = {}

        async def send_wrapper(msg):
            if msg.get("type") == "http.response.start":
                status_holder["status"] = msg.get("status")
            await send(msg)

        await self.app(scope, receive, send_wrapper)
        if status_holder.get("status") == 401:
            _rate_record(auth_fail_key, "auth_fail_ip_path")


# 公网白名单: 派单/取附件/TTS + 瘦身 health。方法+路径精确
# 匹配, 其余 (含 /admin、/config/*、/docs、根路径) 一律 404,
# 不泄露内网路由存在与否。
PUBLIC_ROUTES = {
    ("POST", "/send"),
    ("POST", "/member-file-token"),
    ("POST", "/member-file-token/revoke"),
    ("POST", "/member-file-signed-url"),
    ("POST", "/member-file-copy"),
    ("POST", "/project-chat"),
    ("POST", "/fetch-attachment"),
    ("GET", "/fetch-attachment-status"),
    ("POST", "/tts"),
    ("GET", "/health"),
}
_PUBLIC_CHAT_FILE_ROUTE = ("GET", "/chat-file/{token}")
_PUBLIC_MEMBER_FILE_ROUTES = {
    ("GET", "/member-files/{worker_id}"),
    ("GET", "/member-files/{worker_id}/{box}/{stored_name}"),
    ("POST", "/member-files/{worker_id}/upload"),
}
_HEX = set(b"0123456789abcdefABCDEF")


def _public_request_allowed(method, raw, path):
    """公网守卫判定: 方法+raw_path 精确匹配白名单才放行。
    raw_path 是未解码原始字节, 用它判绕过: %2f/%5c/%2e
    (不分大小写)、//、反斜杠、尾斜杠、大小写不符、前缀
    误匹配 (/sendXYZ)、点段、编码字母 (/\u0073end 式) 全拒;
    HEAD 一律拒。"""
    if method == "HEAD" or not raw.startswith(b"/"):
        return False
    lower = raw.lower()
    if b"%2f" in lower or b"%5c" in lower or b"%2e" in lower:
        return False
    if b"\\" in raw or b"//" in raw:
        return False
    if len(raw) > 1 and raw.endswith(b"/"):
        return False
    if any(seg in (b".", b"..") for seg in raw.split(b"/")):
        return False
    if any(c < 33 or c == 127 or c in b"?#" for c in raw):
        return False
    if (method, path) in PUBLIC_ROUTES:
        # 固定路径必须与 raw 逐字节一致 (编码/大小写变体全拒)
        return raw == path.encode("ascii")
    if method == "GET" and re.fullmatch(
            r"/chat-file/[A-Za-z0-9_-]{32,96}", path):
        return raw == path.encode("ascii")
    if method == "GET" and re.fullmatch(
            r"/member-files/[A-Za-z0-9._-]{1,80}"
            r"(?:/(?:inbox|outbox)/[^/]{1,240})?", path):
        return raw.startswith(b"/member-files/")
    if method == "POST" and re.fullmatch(
            r"/member-files/[A-Za-z0-9._-]{1,80}/upload", path):
        return raw == path.encode("ascii")
    return False


class _PublicGuardMiddleware:
    """公网监听守卫 (只挂 public_app, 最外层): 给 scope 打
    musehub_public 标记 (handler 据此瘦身 health),
    白名单外统一 404。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 4404})
            return
        if scope.get("type") != "http":
            # lifespan 放行: public_app 没注册 startup/shutdown,
            # 真正的启停只在内网 app 触发一次。
            await self.app(scope, receive, send)
            return
        scope["musehub_public"] = True
        raw = scope.get("raw_path") or scope.get("path", "").encode(
            "utf-8", "replace")
        if not _public_request_allowed(scope.get("method", ""), raw,
                                       scope.get("path", "")):
            await _send_json_error(send, 404, "not found")
            return
        await self.app(scope, receive, send)


# FastAPI 文档全关 (内网/公网都不暴露接口清单)。
app = FastAPI(title="pmo-owner-dispatch", version="2.4",
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(_HardeningMiddleware)
from fastapi.middleware.gzip import GZipMiddleware as _GZip
app.add_middleware(_GZip, minimum_size=1024)


def _is_public_request(request):
    """请求是否来自公网监听 (守卫中间件打的 scope 标记,
    不看任何请求头, 伪造不了)。"""
    return bool(request is not None
                and request.scope.get("musehub_public"))


def _check_auth(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    key = get_send_key()
    if not key:
        raise HTTPException(status_code=401, detail="send key not configured")
    if not secrets.compare_digest(authorization[7:].encode("utf-8"),
                                  key.encode("utf-8")):
        raise HTTPException(status_code=401, detail="bad bearer token")


def _check_member_key_auth(authorization: str | None,
                       label: str | None = None,
                       public: bool = False,
                       allow_cross_worker: bool = False):
    """成员专属 key 鉴权 (TTS 备用), 返回身份 {wid, label, kind}。
    只认本人; 无人有专属 key 时报 503, 其余情况 401。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[7:]
    workers = get_workers()
    token_hash = _hash_member_key(token)
    for wid, cfg in workers.items():
        h = cfg.get("upload_key_hash") or ""
        legacy = cfg.get("upload_key") or ""
        if (h and secrets.compare_digest(token_hash, h)) or (
                legacy and secrets.compare_digest(
                    token.encode("utf-8"), legacy.encode("utf-8"))):
            if label is not None and label != cfg["label"] \
                    and not allow_cross_worker:
                raise HTTPException(
                    status_code=403,
                    detail="worker key can only act as its owner")
            if label is not None and label != cfg["label"]:
                log.info("cross-worker member-key use by %s for %s",
                         cfg["label"], label)
            return {"wid": wid, "label": cfg["label"], "kind": "worker"}
    if not any(c.get("upload_key_hash") or c.get("upload_key")
               for c in workers.values()):
        raise HTTPException(status_code=503, detail="member key not configured")
    raise HTTPException(status_code=401, detail="bad bearer token")


def _safe_filename(name):
    """文件名基本清洗: 防穿目录, 拒绝空名/. /.. /分隔符/NUL/超长。"""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name in (".", ".."):
        return None
    if "/" in name or "\\" in name or "\x00" in name:
        return None
    if len(name.encode("utf-8")) > 200:
        return None
    return name


@app.get("/")
def root():
    return {"service": "pmo-owner-dispatch", "version": "2.4",
            "endpoints": ["/send",
                          "/config/workers", "/config/test-proxy",
                          "/proto/session",
                          "/proto/archive", "/proto/rename",
                          "/proto/sessions", "/proto/history",
                          "/proto/memory", "/proto/five-files",
                          "/quota/snapshots", "/quota/refresh",
                          "/quota/warning", "/fetch-attachment",
                          "/fetch-attachment-status", "/tts",
                          "/chat-file/{token}",
                          "/member-files/{worker_id}",
                          "/member-files/{worker_id}/{box}/{stored_name}",
                          "/health", "/admin"]}


@app.get("/health")
def health(request: Request,
           authorization: str | None = Header(default=None)):
    """健康检查: 公网监听或无有效 send key 时只回 {status,
    service} 瘦身版 (不含名单/代理/计数/路径); 内网带有效
    send key 才回详细版。"""
    try:
        snap = MANAGER.snapshot()
    except Exception:  # noqa: BLE001 health 响应永不为空/500
        log.warning("health snapshot failed", exc_info=True)
        snap = {"browser_up": False, "browser_started_at": None,
                "browser_restarts": 0, "sends_total": 0,
                "sends_ok": 0, "last_error": None,
                "last_send_at": None, "last_send_worker": None}
    if snap["browser_up"]:
        status = "ok"
    elif snap["browser_started_at"] is None and snap["browser_restarts"] == 0:
        status = "starting"
    else:
        status = "down"
    send_key = get_send_key()
    detailed = (not _is_public_request(request) and bool(send_key)
                and authorization is not None
                and authorization.startswith("Bearer ")
                and secrets.compare_digest(
                    authorization[7:].encode("utf-8"),
                    send_key.encode("utf-8")))
    if not detailed:
        return {"status": status, "service": "pmo-owner-dispatch"}
    presence = list_session_presence()
    workers = []
    if isinstance(presence, dict) and "error" not in presence:
        for w, cfg in get_workers().items():
            p = presence.get(w, {})
            proxy = effective_proxy(cfg)
            workers.append({"worker": w, "label": cfg["label"],
                            "proxy": proxy.get("server") if proxy else None,
                            "session_present": bool(p.get("present")),
                            "session_enabled": bool(p.get("enabled"))})
    return {
        "status": status,
        "service": "pmo-owner-dispatch",
        "uptime_s": round(time.time() - MANAGER.started_at, 1),
        "browser": {
            "up": snap["browser_up"],
            "started_at": snap["browser_started_at"],
            "restarts": snap["browser_restarts"],
            "cdp_ok": MANAGER.cdp_ok(),
        },
        "sends": {
            "total": snap["sends_total"],
            "ok": snap["sends_ok"],
            "last_at": snap["last_send_at"],
            "last_worker": snap["last_send_worker"],
            "last_error": snap["last_error"],
        },
        "workers": workers,
        "session_file_error": presence.get("error") if isinstance(presence, dict) else None,
        "access_mode": effective_access()["mode"],
        "member_keys": {"configured": any(
                            c.get("upload_key_hash")
                            or c.get("upload_key")
                            for c in get_workers().values())},
        "deliveries_dir": DELIVERIES_DIR,
        "auto_forward": _get_auto_forward_watcher(
            start=False).snapshot(),
    }


@app.post("/tts")
def tts(body: dict, request: Request,
        authorization: str | None = Header(default=None)):
    """全队语音合成代理: {worker, text} + 本人专属成员 key
    (或 TTS key) -> mp3 二进制。声线服务端按成员
    固定, 忽略客户端 voice; TTS Key 只在服务端。"""
    import tts_service
    label = body.get("worker", "")
    if not tts_service.check_tts_only_key(authorization, label):
        _check_member_key_auth(authorization, label,
                           public=_is_public_request(request))
    try:
        audio = tts_service.synthesize(label, body.get("text", ""))
    except tts_service.TtsError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return Response(content=audio, media_type="audio/mpeg")


@app.get("/chat-file/{token}")
def chat_file_by_token(token: str):
    """成员私聊附件签名下载: token 只绑单个文件且会过期。"""
    resolved = _resolve_chat_file_token(token)
    if not resolved:
        raise HTTPException(status_code=404, detail="file not found")
    target, filename = resolved
    return FileResponse(
        target, filename=filename,
        headers={"Cache-Control": "private, no-store",
                 "X-Content-Type-Options": "nosniff"})


@app.get("/member-files/{worker_id}")
def member_files_manifest(
        worker_id: str,
        authorization: str | None = Header(default=None)):
    """技师凭本人令牌 (或领队 send key) 取文件箱清单。"""
    _kind, digest = _check_member_file_access(
        authorization, worker_id)
    _record_member_file_use(digest)
    cfg = get_member_config(worker_id) or {}
    boxes = {}
    for box in ("inbox", "outbox"):
        base = _member_file_box_dir(worker_id, box)
        files = []
        try:
            names = sorted(os.listdir(base)) if base else []
        except OSError:
            names = []
        real_base = os.path.realpath(base) if base else ""
        for stored in names:
            if stored.startswith(".") or stored.endswith(".part"):
                continue
            target = os.path.realpath(os.path.join(base, stored))
            if os.path.commonpath([real_base, target]) != real_base \
                    or not os.path.isfile(target) \
                    or os.path.islink(target):
                continue
            files.append({
                "name": stored,
                "box": box,
                "size": os.path.getsize(target),
                "sha256": _file_sha256_cached(target),
                "download_path": (
                    "/member-files/" + quote(str(worker_id), safe="")
                    + "/" + box + "/" + quote(stored, safe="")),
            })
        boxes[box] = files
    return {"ok": True, "worker_id": str(worker_id),
            "label": cfg.get("label") or str(worker_id),
            "boxes": boxes}


@app.get("/member-files/{worker_id}/{box}/{stored_name}")
def member_file_download(
        worker_id: str, box: str, stored_name: str,
        request: Request,
        authorization: str | None = Header(default=None)):
    """技师凭本人令牌或签名 URL 下载自己文件箱文件 (Range)。"""
    if authorization:
        _kind, digest = _check_member_file_access(
            authorization, worker_id)
    elif _verify_member_file_signature(
            worker_id, "download", box, stored_name,
            request.query_params.get("exp"),
            request.query_params.get("sig")):
        digest = None
    else:
        raise HTTPException(status_code=401,
                            detail="bad member file signature")
    stored = os.path.basename(str(stored_name or ""))
    base = _member_file_box_dir(worker_id, box)
    if not base or not stored or stored != stored_name \
            or stored.startswith(".") or stored.endswith(".part"):
        raise HTTPException(status_code=404, detail="file not found")
    real_base = os.path.realpath(base)
    target = os.path.realpath(os.path.join(base, stored))
    if os.path.commonpath([real_base, target]) != real_base \
            or not os.path.isfile(target) or os.path.islink(target):
        raise HTTPException(status_code=404, detail="file not found")
    _record_member_file_use(digest, os.path.getsize(target))
    return FileResponse(
        target, filename=stored,
        headers={"Cache-Control": "private, no-store",
                 "X-Content-Type-Options": "nosniff"})


async def _member_chunk_upload(worker_id, request, action, kind,
                               digest, box, filename, base,
                               target, signed_sha):
    """分片续传三动作 (同一上传口, 鉴权已在调用方完成):
    chunk 收一片 (原始字节流, index 走 query, 重传同片覆盖),
    status 查已收分片, complete 合并核字节+SHA 落盘。"""
    sha, total_size, chunk_size, total_chunks = \
        _member_chunk_params(request, signed_sha)
    session = _member_chunk_session_dir(
        base, worker_id, box, filename, sha, total_size)
    with _MEMBER_FILE_CHUNK_LOCK:
        _member_chunk_sweep(base)
    exists = os.path.lexists(target)
    if action == "status":
        received = _member_chunk_received(session, total_chunks)
        return {"ok": True, "worker_id": str(worker_id),
                "box": box, "name": filename, "exists": exists,
                "total_size": total_size,
                "total_chunks": total_chunks,
                "received": received,
                "missing": [i for i in range(total_chunks)
                            if i not in set(received)]}
    if exists:
        raise HTTPException(status_code=409,
                            detail="file already exists")
    if action == "chunk":
        try:
            index = int(request.query_params.get("index") or "")
        except ValueError:
            raise HTTPException(status_code=400,
                                detail="bad chunk index")
        if not 0 <= index < total_chunks:
            raise HTTPException(status_code=400,
                                detail="bad chunk index")
        expect_len = min(chunk_size,
                         total_size - index * chunk_size) \
            if total_size else 0
        os.makedirs(session, exist_ok=True)
        tmp = os.path.join(
            session, f".{index:06d}.{uuid.uuid4().hex}.tmp")
        size = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > _MEMBER_FILE_CHUNK_MAX:
                        raise HTTPException(
                            status_code=413,
                            detail="chunk too large")
                    f.write(chunk)
            if size != expect_len:
                raise HTTPException(
                    status_code=400,
                    detail="chunk size mismatch")
            with _MEMBER_FILE_CHUNK_LOCK:
                os.replace(tmp, os.path.join(
                    session, f"{index:06d}.part"))
                with open(os.path.join(session, "meta.json"),
                          "w", encoding="utf-8") as f:
                    json.dump({"worker_id": str(worker_id),
                               "box": box, "name": filename,
                               "sha256": sha,
                               "total_size": total_size,
                               "chunk_size": chunk_size,
                               "total_chunks": total_chunks,
                               "updated_at": time.time()}, f)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        received = _member_chunk_received(session, total_chunks)
        return {"ok": True, "worker_id": str(worker_id),
                "box": box, "name": filename, "index": index,
                "received_count": len(received),
                "total_chunks": total_chunks}
    # complete: 分片齐才合并, 核字节+SHA, 同名不覆盖
    received = _member_chunk_received(session, total_chunks)
    if len(received) != total_chunks:
        raise HTTPException(
            status_code=409,
            detail=f"chunks missing: {total_chunks - len(received)}")
    part = os.path.join(
        base, f".{filename}.{uuid.uuid4().hex}.part")
    h = hashlib.sha256()
    size = 0
    try:
        with open(part, "wb") as out:
            for i in range(total_chunks):
                with open(os.path.join(
                        session, f"{i:06d}.part"), "rb") as f:
                    for chunk in iter(
                            lambda: f.read(1024 * 1024), b""):
                        size += len(chunk)
                        h.update(chunk)
                        out.write(chunk)
        if size != total_size or not secrets.compare_digest(
                h.hexdigest(), sha):
            raise HTTPException(status_code=400,
                                detail="sha256 mismatch")
        try:
            os.link(part, target)
        except FileExistsError:
            raise HTTPException(status_code=409,
                                detail="file already exists")
    finally:
        try:
            os.remove(part)
        except OSError:
            pass
    with _MEMBER_FILE_CHUNK_LOCK:
        shutil.rmtree(session, ignore_errors=True)
        try:
            os.rmdir(os.path.join(base, ".chunks"))
        except OSError:
            pass
    _record_member_file_use(digest, size, upload=True)
    _notify_member_file_landed(worker_id, box, filename, size, sha)
    return {"ok": True, "worker_id": str(worker_id), "box": box,
            "name": filename, "size": size, "sha256": sha,
            "chunks": total_chunks}


@app.post("/member-files/{worker_id}/upload")
async def member_file_upload(
        worker_id: str, request: Request,
        authorization: str | None = Header(default=None)):
    """技师凭本人令牌或签名 URL 上传交付到 outbox; 领队
    send key 上传素材到 inbox (?box=inbox)。原始字节流,
    filename 走 query, 可选 X-File-Sha256 头 (签名 URL 可绑
    sha256 参数) 核对; 流式落 .part, 核字节+SHA 后原子
    改名, 同名不覆盖, 上限 500MB。分片续传加
    ?action=chunk|status|complete (见 _member_chunk_upload),
    鉴权与整文件相同, 旧整文件方式保留兼容。"""
    signed_sha = ""
    if authorization:
        kind, digest = _check_member_file_access(
            authorization, worker_id)
    else:
        filename_q = _safe_filename(
            str(request.query_params.get("filename") or ""))
        signed_sha = str(request.query_params.get(
            "sha256") or "").strip().lower()
        if not filename_q or not _verify_member_file_signature(
                worker_id, "upload", "outbox", filename_q,
                request.query_params.get("exp"),
                request.query_params.get("sig"), signed_sha):
            raise HTTPException(
                status_code=401,
                detail="bad member file signature")
        kind, digest = "signed", None
    box = str(request.query_params.get("box") or "").strip()
    if kind in ("token", "signed"):
        if box and box != "outbox":
            raise HTTPException(
                status_code=403,
                detail="member token can only upload to outbox")
        box = "outbox"
    elif box not in ("inbox", "outbox"):
        box = "inbox"
    filename = _safe_filename(
        str(request.query_params.get("filename") or ""))
    if not filename or filename.startswith(".") \
            or filename.endswith(".part"):
        raise HTTPException(status_code=400,
                            detail="bad filename")
    declared = request.headers.get("content-length")
    try:
        declared = int(declared) if declared else None
    except ValueError:
        declared = None
    if declared is not None and declared > _MEMBER_FILE_MAX_BYTES:
        raise HTTPException(status_code=413,
                            detail="file too large")
    expect_sha = str(request.headers.get(
        "x-file-sha256") or "").strip().lower() or signed_sha
    if expect_sha and not re.fullmatch(r"[0-9a-f]{64}", expect_sha):
        raise HTTPException(status_code=400,
                            detail="bad x-file-sha256")
    base = _member_file_box_dir(worker_id, box)
    if not base:
        raise HTTPException(status_code=404, detail="unknown worker")
    os.makedirs(base, exist_ok=True)
    target = os.path.join(base, filename)
    action = str(request.query_params.get("action") or "").strip()
    if action in ("chunk", "status", "complete"):
        return await _member_chunk_upload(
            worker_id, request, action, kind, digest, box,
            filename, base, target, signed_sha)
    if action:
        raise HTTPException(status_code=400, detail="bad action")
    if os.path.lexists(target):
        raise HTTPException(status_code=409,
                            detail="file already exists")
    part = os.path.join(
        base, f".{filename}.{uuid.uuid4().hex}.part")
    h = hashlib.sha256()
    size = 0
    try:
        with open(part, "wb") as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > _MEMBER_FILE_MAX_BYTES:
                    raise HTTPException(
                        status_code=413, detail="file too large")
                h.update(chunk)
                f.write(chunk)
        sha = h.hexdigest()
        if expect_sha and not secrets.compare_digest(
                sha, expect_sha):
            raise HTTPException(status_code=400,
                                detail="sha256 mismatch")
        try:
            os.link(part, target)
        except FileExistsError:
            raise HTTPException(status_code=409,
                                detail="file already exists")
    finally:
        try:
            os.remove(part)
        except OSError:
            pass
    _record_member_file_use(digest, size, upload=True)
    _notify_member_file_landed(worker_id, box, filename, size, sha)
    return {"ok": True, "worker_id": str(worker_id), "box": box,
            "name": filename, "size": size, "sha256": sha}


@app.post("/member-file-token")
def member_file_token(body: dict,
                      authorization: str | None = Header(default=None)):
    """领队为技师签发本人文件箱令牌 (派单时现签现发)。

    明文只回领队本次请求, 领队只经互联消息下发给本人,
    不得贴群里; 服务端只存哈希。"""
    _check_auth(authorization)
    worker = str(body.get("worker") or "").strip()
    if worker not in get_workers():
        raise HTTPException(status_code=400, detail="unknown worker")
    access = _issue_member_file_access(worker)
    if not access:
        return JSONResponse(
            {"ok": False, "error": "member_file_token_unavailable",
             "detail": "成员不存在或公网地址未配置"},
            status_code=409)
    return {"ok": True, **access}


@app.post("/member-file-token/revoke")
def member_file_token_revoke(
        body: dict,
        authorization: str | None = Header(default=None)):
    """领队撤销某技师全部文件箱令牌。"""
    _check_auth(authorization)
    worker = str(body.get("worker") or "").strip()
    if worker not in get_workers():
        raise HTTPException(status_code=400, detail="unknown worker")
    return {"ok": True, "worker_id": worker,
            "revoked": _revoke_member_file_tokens(worker)}


@app.post("/member-file-signed-url")
def member_file_signed_url(
        body: dict,
        authorization: str | None = Header(default=None)):
    """领队为技师签下载/上传签名 URL (派单时现签现发)。

    body: {worker, download_filename?, upload_filename?,
    upload_sha256?, ttl_seconds?}。URL 本身即凭证, 只回领队
    本次请求, 领队只经互联消息下发给本人, 不得贴群里。"""
    _check_auth(authorization)
    worker = str(body.get("worker") or "").strip()
    if worker not in get_workers():
        raise HTTPException(status_code=400, detail="unknown worker")
    access = _issue_member_file_signed_urls(
        worker,
        download_filename=body.get("download_filename") or "",
        upload_filename=body.get("upload_filename") or "",
        upload_sha256=body.get("upload_sha256") or "",
        ttl_seconds=body.get("ttl_seconds"))
    if not access:
        return JSONResponse(
            {"ok": False, "error": "member_file_signed_url_unavailable",
             "detail": "成员不存在、公网地址未配置或文件名不合法"},
            status_code=409)
    return {"ok": True, **access}


@app.post("/member-file-copy")
def member_file_copy(body: dict,
                     authorization: str | None = Header(default=None)):
    """箱间复制 (2026-12-22): 领队 send key 把某技师
    outbox 文件服务端本地复制到另一技师 inbox, 省一次
    慢速下载+上传。核字节/SHA, 同名不覆盖 (409)。
    body: {from_worker, filename, to_worker,
    to_filename?, from_box?=outbox, to_box?=inbox}。"""
    _check_auth(authorization)
    started = time.time()
    from_worker = str(body.get("from_worker") or "").strip()
    to_worker = str(body.get("to_worker") or "").strip()
    from_box = str(body.get("from_box") or "outbox").strip()
    to_box = str(body.get("to_box") or "inbox").strip()
    filename = _safe_filename(str(body.get("filename") or ""))
    to_filename = _safe_filename(
        str(body.get("to_filename") or filename or ""))
    if from_worker not in get_workers() \
            or to_worker not in get_workers():
        raise HTTPException(status_code=400, detail="unknown worker")
    if from_box not in ("inbox", "outbox") \
            or to_box not in ("inbox", "outbox") \
            or not filename or filename.startswith(".") \
            or filename.endswith(".part") \
            or not to_filename or to_filename.startswith(".") \
            or to_filename.endswith(".part"):
        raise HTTPException(status_code=400, detail="bad copy params")
    src_base = _member_file_box_dir(from_worker, from_box)
    dst_base = _member_file_box_dir(to_worker, to_box)
    if not src_base or not dst_base:
        raise HTTPException(status_code=404, detail="unknown worker")
    src = os.path.join(src_base, filename)
    real_src_base = os.path.realpath(src_base)
    real_src = os.path.realpath(src)
    if os.path.commonpath([real_src_base, real_src]) != real_src_base \
            or not os.path.isfile(real_src) \
            or os.path.islink(src):
        raise HTTPException(status_code=404, detail="file not found")
    os.makedirs(dst_base, exist_ok=True)
    dst = os.path.join(dst_base, to_filename)
    if os.path.lexists(dst):
        raise HTTPException(status_code=409,
                            detail="file already exists")
    src_size = os.path.getsize(real_src)
    src_sha = _file_sha256_cached(real_src)
    part = os.path.join(
        dst_base, f".{to_filename}.{uuid.uuid4().hex}.part")
    h = hashlib.sha256()
    size = 0
    try:
        with open(real_src, "rb") as fin, open(part, "wb") as fout:
            for chunk in iter(lambda: fin.read(1024 * 1024), b""):
                size += len(chunk)
                h.update(chunk)
                fout.write(chunk)
        sha = h.hexdigest()
        if size != src_size or not secrets.compare_digest(
                sha, src_sha):
            raise HTTPException(status_code=500,
                                detail="copy verify failed")
        try:
            os.link(part, dst)
        except FileExistsError:
            raise HTTPException(status_code=409,
                                detail="file already exists")
    finally:
        try:
            os.remove(part)
        except OSError:
            pass
    return {"ok": True, "from_worker": from_worker,
            "from_box": from_box, "to_worker": to_worker,
            "to_box": to_box, "name": to_filename,
            "size": size, "sha256": sha,
            "elapsed_ms": int((time.time() - started) * 1000)}


def _public_worker(wid, cfg, tests=None):
    """返回给领队的单个技师配置 (含档案字段 + 最近一次代理测试结果)。
    只返回与当前生效代理相符的测试结果 (测的是别的代理时不显示)。
    account_id 也返回 (不是机密, 面板/后台 round-trip 时靠它保住
    技师与账号的关联); 成员 key 绝不在此返回。"""
    if tests is None:
        tests = _load_proxy_tests()
    test = tests.get(wid)
    eff_server = ((effective_proxy(cfg) or {}).get("server")
                  if isinstance(effective_proxy(cfg), dict) else None) or "direct"
    if test is not None and test.get("proxy") != eff_server:
        test = None
    return {"id": wid, "label": cfg["label"], "proxy": cfg["proxy"],
            "proxy_test": test, "account_id": cfg.get("account_id") or "",
            # 只给布尔, 哈希/明文绝不返回给领队。
            "has_member_key": bool(cfg.get("upload_key_hash")
                                   or cfg.get("upload_key")),
            "capabilities": cfg.get("capabilities") or [],
            "quota_tier": cfg.get("quota_tier") or "",
            **_normalize_profile(cfg)}


@app.get("/config/workers")
def config_workers_get(authorization: str | None = Header(default=None)):
    """领队取技师对照表 + 每技师代理 (面板「节点配置」的生效配置)。
    鉴权用 PMO_SEND_KEY (与 /send 同 key)。代理密码原文只经本口
    (领队直调) 返回; 面板显示用的脱敏版由领队另外推。
    每技师另带 proxy_test (最近一次代理测试结果, 未测过为 null)。"""
    _check_auth(authorization)
    tests = _load_proxy_tests()
    return {"workers": [_public_worker(wid, cfg, tests)
                        for wid, cfg in get_workers().items()]}


@app.post("/config/workers")
def config_workers_post(body: dict, authorization: str | None = Header(default=None)):
    """领队改技师对照表 + 每技师代理 (面板「节点配置」保存后由领队同步
    到这里)。鉴权用 PMO_SEND_KEY。写后立即生效 (下次 /send 即用新配置),
    不用重启容器。proxy 可空 (直连)、URL 字符串或
    {"server", "username", "password"}; 无效代理报 400, 不写文件。"""
    _check_auth(authorization)
    items = body.get("workers")
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="workers must be a list")
    workers = {}
    for it in items:
        if not isinstance(it, dict):
            raise HTTPException(status_code=400,
                                detail="each worker must be an object")
        wid = str(it.get("id", "")).strip()
        label = str(it.get("label", "")).strip()
        if not wid or not label:
            raise HTTPException(status_code=400,
                                detail="each worker needs id and label")
        if wid in workers:
            raise HTTPException(status_code=400,
                                detail=f"duplicate worker id: {wid}")
        if any(c["label"] == label for c in workers.values()):
            raise HTTPException(status_code=400,
                                detail=f"duplicate worker label: {label}")
        try:
            proxy = _normalize_proxy(it.get("proxy"))
        except ValueError as e:
            raise HTTPException(status_code=400,
                                detail=f"worker {wid}: bad proxy: {e}")
        profile = _normalize_profile(it)
        if profile["status"] not in PROFILE_STATUS:
            raise HTTPException(status_code=400,
                                detail=f"worker {wid}: bad status: "
                                f"{profile['status']}")
        # account_id/能力/额度档不在 payload 里时从现存配置保留
        # (面板 round-trip 不洗掉)。专属 key 的
        # 哈希/明文绝不接受 payload 传入、也不返回: 一律从现存
        # 配置保留 (save_workers_config 另有一层保全)。
        existing = get_workers().get(wid, {})
        aid = it.get("account_id")
        workers[wid] = {
            "label": label, "proxy": proxy, **profile,
            "account_id": aid if isinstance(aid, str) and aid
            else existing.get("account_id", ""),
            "upload_key": existing.get("upload_key", ""),
            "upload_key_hash": existing.get("upload_key_hash", ""),
            "capabilities": it.get("capabilities")
            if isinstance(it.get("capabilities"), list)
            else existing.get("capabilities") or [],
            "quota_tier": str(it.get("quota_tier")
                              or existing.get("quota_tier") or "")[:32]}
    save_workers_config(workers)
    # 代理换了, 针对旧代理的测试结果作废; 但若存的测试结果正是针对
    # 新代理测的 (面板保存前先点了测试), 保留它, 快照区直接显示。
    tests = _load_proxy_tests()
    stale = []
    for wid, cfg in workers.items():
        if wid not in tests:
            continue
        new_server = ((effective_proxy(cfg) or {}).get("server")
                      if isinstance(effective_proxy(cfg), dict) else None) or "direct"
        if tests[wid].get("proxy") != new_server:
            stale.append(wid)
    if stale:
        for wid in stale:
            tests.pop(wid, None)
        _save_proxy_tests(tests)
    log.info("workers config updated: %s",
             {w: (c["proxy"] or {}).get("server") if c["proxy"] else "direct"
              for w, c in workers.items()})
    return {"ok": True,
            "workers": [_public_worker(wid, cfg, tests)
                        for wid, cfg in workers.items()]}


@app.post("/config/test-proxy")
def config_test_proxy(body: dict, authorization: str | None = Header(default=None)):
    """测一个代理是否连通 (面板「技师配置」的「测试」按钮用, 领队代调)。
    鉴权用 PMO_SEND_KEY。入参 {"worker": "member-1" (可选),
    "proxy": null | URL 字符串 | {"server","username","password"}}。
    proxy 为空 = 测直连。经该代理请求 generate_204 (连通+计时) 与
    api.ipify.org (出口 IP)。代理不可用时不回退直连, 明确报失败。
    返回与日志里绝不出现代理密码。传了 worker 时把结果存进
    proxy-test-state.json (GET /config/workers 的 proxy_test 展示用)。"""
    _check_auth(authorization)
    worker = str(body.get("worker") or "").strip() or None
    if worker is not None and worker not in get_workers():
        raise HTTPException(status_code=400,
                            detail=f"unknown worker: {worker}")
    try:
        proxy = _normalize_proxy(body.get("proxy"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"bad proxy: {e}")
    result = _run_curl_proxy_test(proxy)
    out = {"ok": result["ok"], "worker": worker,
           "proxy": proxy["server"] if proxy else "direct",
           "exit_ip": result.get("exit_ip"),
           "latency_ms": result.get("latency_ms"),
           "error": result.get("error"),
           "error_detail": result.get("error_detail"),
           "tested_at": datetime.now(CST).isoformat(timespec="seconds")}
    if worker is not None:
        state = _load_proxy_tests()
        state[worker] = out
        _save_proxy_tests(state)
        log.info("proxy test worker=%s proxy=%s ok=%s exit_ip=%s "
                 "latency_ms=%s error=%s", worker, out["proxy"], out["ok"],
                 out.get("exit_ip"), out.get("latency_ms"), out.get("error"))
    return out


# /send 幂等缓存: {(worker, idempotency_key): {state, expires_at,
# message_hash, status, body}}。10 分钟内同 key+worker 重复请求
# 返回缓存结果不重复发 (含失败结果, 幂等语义); 进行中的重复
# 请求等第一条完成再返回同一结果。无 idempotency_key 行为不变。
SEND_IDEMPOTENCY_TTL_S = 600
_send_idem = {}
_send_idem_cond = threading.Condition()


def _do_send(worker, message, body):
    """实际发送一遍, 返回 (status, dict)。"""
    quota_warning = _quota_warning_for(worker)
    # 协议侧车 (正式默认开): 先走协议, 安全回退才走浏览器;
    # 不确定态 (可能已发出) 不自动重发, 防重复派单。
    channel = "browser"
    fallback_reason = None
    session_id = body.get("session_id") or None
    if session_id and (not _proto_enabled(worker)
                       or body.get("channel") == "browser"):
        # 指定旁聊只能走协议；协议关/指定浏览器时拒绝发送，
        # 绝不落到浏览器主对话 (owner 2026-12-16 串话修复)。
        return 502, {"ok": False, "verified": False,
                     "worker": worker,
                     "label": get_workers()[worker]["label"],
                     "error": "side_chat_proto_unavailable",
                     "status": "side_chat_proto_unavailable",
                     "safe_to_retry": True, "uncertain": False,
                     "detail": "协议已关闭，旁聊未发送（未改发主会话）",
                     "channel": None, "session_id": session_id,
                     "quota_warning": quota_warning}
    if _proto_enabled(worker) and body.get("channel") != "browser":
        cfg = get_workers().get(worker) or {}
        pres = _proto_sidecar.send_via_proto(
            worker, message, session_id=session_id,
            fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
            proxy=(leader_proxy() if worker=="leader" else effective_proxy(cfg)), enabled=True,
            wait_reply=bool(body.get("wait_reply")))
        if pres.get("ok"):
            return 200, {"ok": True, "verified": True, "worker": worker,
                         "label": get_workers()[worker]["label"],
                         "detail": "proto echo confirmed",
                         "elapsed_s": pres.get("elapsed_s"),
                         "channel": "proto",
                         "session_id": pres.get("session_id"),
                         "quota_warning": quota_warning}
        if not pres.get("safe_to_fallback"):
            log.warning("proto send uncertain worker=%s status=%s",
                        worker, pres.get("status"))
            return 502, {"ok": False, "verified": False, "worker": worker,
                         "label": get_workers()[worker]["label"],
                         "error": "proto_uncertain",
                         "status": pres.get("status"),
                         "safe_to_fallback": False,
                         "safe_to_retry": False, "uncertain": True,
                         "duplicate_suspected": bool(
                             pres.get("duplicate_suspected")),
                         "detail": _proto_sidecar.friendly_send_error(pres),
                         "channel": "proto",
                         "quota_warning": quota_warning}
        if session_id:
            # 旁聊协议安全失败也不回退浏览器（浏览器只能进
            # 主对话，会串话）；如实报错等重试。
            return 502, {"ok": False, "verified": False,
                         "worker": worker,
                         "label": get_workers()[worker]["label"],
                         "error": "side_chat_proto_failed",
                         "status": pres.get("status"),
                         "safe_to_fallback": True,
                         "safe_to_retry": True, "uncertain": False,
                         "detail": "旁聊发送失败，未改发主会话："
                         + _proto_sidecar.friendly_send_error(pres),
                         "channel": "proto",
                         "session_id": session_id,
                         "quota_warning": quota_warning}
        fallback_reason = pres.get("fallback_reason") or pres.get("status")
        log.info("proto fallback to browser worker=%s reason=%s",
                 worker, fallback_reason)
    out = MANAGER.send(worker, message)
    if out.get("ok"):
        return 200, {"ok": True, "verified": out.get("verified", False),
                     "worker": worker,
                     "label": get_workers()[worker]["label"],
                     "detail": out.get("detail", ""),
                     "elapsed_s": out.get("elapsed_s"),
                     "channel": channel,
                     "fallback_reason": fallback_reason,
                     "quota_warning": quota_warning}
    err = out.get("error", "send_failed")
    status = 502 if err in ("session_expired", "send_failed",
                            "browser_restart_failed", "proxy_failed") else 503
    if err == "not_in_main_chat":
        status = 502
    meta = _dispatch_meta(out)
    return status, {"ok": False, "verified": False, "worker": worker,
                    "label": get_workers()[worker]["label"], "error": err,
                    "detail": out.get("detail", ""), **meta}


@app.post("/send")
def send(body: dict, authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    message = body.get("message", "")
    if worker not in get_workers():
        raise HTTPException(status_code=400,
                            detail="unknown member")
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=400, detail="message must be non-empty text")
    message = message.strip()
    if len(message) > MAX_MESSAGE_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"message too long (max {MAX_MESSAGE_LEN} chars)")
    idem_key = body.get("idempotency_key")
    if idem_key is not None and not isinstance(idem_key, str):
        raise HTTPException(status_code=400,
                            detail="idempotency_key must be a string")
    idem_key = (idem_key or "").strip()
    if len(idem_key) > 128:
        raise HTTPException(
            status_code=400,
            detail="idempotency_key too long (max 128 chars)")
    if not idem_key:
        status, out = _send_with_auto_forward(worker, message, body)
        return JSONResponse(out, status_code=status)
    cache_key = (worker, idem_key)
    msg_hash = hashlib.sha256(message.encode("utf-8")).hexdigest()
    deadline = time.time() + SEND_DEADLINE + 60
    with _send_idem_cond:
        while True:
            now = time.time()
            for k in [k for k, v in _send_idem.items()
                      if v.get("expires_at", 0) <= now
                      and v.get("state") == "done"]:
                del _send_idem[k]
            entry = _send_idem.get(cache_key)
            if entry is None:
                _send_idem[cache_key] = {
                    "state": "pending", "message_hash": msg_hash,
                    "expires_at": now + SEND_IDEMPOTENCY_TTL_S}
                break
            if entry.get("message_hash") != msg_hash:
                raise HTTPException(
                    status_code=409,
                    detail="idempotency_key already used with "
                           "a different message")
            if entry.get("state") == "done":
                return JSONResponse(dict(entry["body"]),
                                    status_code=entry["status"])
            # 第一条还在发: 等它完成, 不重复发。
            remaining = deadline - now
            if remaining <= 0:
                raise HTTPException(
                    status_code=409,
                    detail="idempotent request still in progress")
            _send_idem_cond.wait(timeout=min(remaining, 5.0))
    try:
        status, out = _send_with_auto_forward(worker, message, body)
    except Exception:
        with _send_idem_cond:
            _send_idem.pop(cache_key, None)
            _send_idem_cond.notify_all()
        raise
    with _send_idem_cond:
        _send_idem[cache_key] = {
            "state": "done", "message_hash": msg_hash,
            "expires_at": time.time() + SEND_IDEMPOTENCY_TTL_S,
            "status": status, "body": dict(out)}
        _send_idem_cond.notify_all()
    return JSONResponse(out, status_code=status)


@app.post("/proto/session")
def proto_session(body: dict,
                  authorization: str | None = Header(default=None)):
    """协议新建旁聊 (补测/二期用)。不在公网白名单。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    cfg = get_workers().get(worker) or {}
    return _proto_sidecar.create_session(
        worker, fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        proxy=(leader_proxy() if worker=="leader" else effective_proxy(cfg)), title=body.get("title"), enabled=True)


@app.post("/project-chat")
def project_chat(body: dict,
                 authorization: str | None = Header(default=None)):
    """旧项目旁聊口已停用 (owner 2026-12-20)。

    不再自动新建「项目：XXX」旁聊; 文件走成员文件箱。
    保留本口明确报错, 防旧脚本悄悄建新旁聊。"""
    _check_auth(authorization)
    return JSONResponse(
        {"ok": False, "error": "project_chat_disabled",
         "detail": "不再新建项目旁聊；文件走成员文件箱"},
        status_code=409)


# ---------- 派单成果自动转发 watcher (owner 2026-12-18) ----------
# /send 带 origin + 项目旁聊 session_id 时, 发送前登记基线,
# 发送成功激活; 项目旁聊新附件直传领队工作区并转发回 origin
# 对话。失败只提示 origin, 绝不改发主会话/其他旁聊。
_auto_forward_watcher = None
_auto_forward_lock = threading.Lock()
_auto_forward_history_fn = None


def _auto_forward_proxy(wid):
    if str(wid) == "leader":
        return leader_proxy()
    cfg = (get_account_members() or {}).get(str(wid)) or {}
    return effective_proxy(cfg)


def _auto_forward_history(worker, sync=True, session_id=None):
    global _auto_forward_history_fn
    if _auto_forward_history_fn is None:
        from private_chat import history_factory
        _auto_forward_history_fn = history_factory(
            fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
            get_workers=get_account_members,
            enabled_flag=lambda wid=None: True)
    return _auto_forward_history_fn(
        worker, sync=sync, session_id=session_id)


def _auto_forward_direct(src_wid, target_wid, rel_path, name):
    proto = _proto_sidecar
    if proto is None:
        return {"ok": False, "detail": "协议不可用，未直传"}
    data = proto.download_member_file(
        src_wid, rel_path,
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        proxy=_auto_forward_proxy(src_wid), enabled=True,
        timeout=300)
    if not data:
        return {"ok": False, "detail": "源文件取不到，未直传"}
    if len(data) > 100 * 1024 * 1024:
        return {"ok": False, "detail": "文件超过直传上限"}
    safe = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_",
                  str(name or "file"))[:100].strip("._") or "file"
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    dest_rel = (f"workspace/user/files/forward-{stamp}-"
                f"{uuid.uuid4().hex[:6]}-{safe}")
    out = proto.write_member_file(
        target_wid, dest_rel, data,
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        proxy=_auto_forward_proxy(target_wid), enabled=True)
    if not out.get("ok"):
        return out
    return {"ok": True, "file": {
        "name": str(name or safe),
        "stored_name": dest_rel.rsplit("/", 1)[-1],
        "rel_path": dest_rel, "size": len(data),
        "direct": True}}


def _auto_forward_send_origin(origin, message):
    surface = str((origin or {}).get("surface") or "")
    chat_id = str((origin or {}).get("chat_id") or "") or None
    if surface == "side_chat" and not chat_id:
        return {"ok": False,
                "detail": "旁聊 origin 缺 chat_id，未发送"}
    if surface not in ("main", "side_chat"):
        return {"ok": False,
                "detail": "origin 不支持自动转发，未改发其他会话"}
    session_id = chat_id if surface == "side_chat" else None
    if _proto_sidecar is not None and _proto_enabled("leader"):
        pres = _proto_sidecar.send_via_proto(
            "leader", message, session_id=session_id,
            fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
            proxy=leader_proxy(), enabled=True)
        if pres.get("ok"):
            return {"ok": True, "channel": "proto",
                    "session_id": pres.get("session_id")
                    or session_id}
        return {"ok": False, "channel": "proto",
                "detail": _proto_sidecar.friendly_send_error(pres)}
    if session_id:
        return {"ok": False,
                "detail": "协议已关闭，旁聊未发送（未改发主会话）"}
    rec = load_leader_record()
    if not rec.get("account_id"):
        return {"ok": False, "detail": "领队账号未关联，无法发送"}
    out = MANAGER.send_to_leader(
        rec["account_id"], rec.get("label") or "领队", message)
    return {"ok": bool(out.get("ok")), "channel": "browser",
            "detail": out.get("detail") or out.get("error") or ""}


def _get_auto_forward_watcher(start=True):
    global _auto_forward_watcher
    with _auto_forward_lock:
        if _auto_forward_watcher is None:
            from auto_forward import AutoForwardWatcher
            _auto_forward_watcher = AutoForwardWatcher(
                history_fn=_auto_forward_history,
                direct_forward_fn=_auto_forward_direct,
                send_origin_fn=_auto_forward_send_origin,
                label_fn=lambda wid: (
                    (get_workers().get(str(wid)) or {}).get("label")
                    or f"{wid}号技师"))
        if start:
            _auto_forward_watcher.start()
        return _auto_forward_watcher


def _send_with_auto_forward(worker, message, body):
    origin = body.get("origin") if isinstance(body, dict) else None
    session_id = body.get("session_id") if isinstance(
        body, dict) else None
    watch_id = None
    auto_info = None
    if isinstance(origin, dict) and session_id and str(
            origin.get("surface") or "") in ("main", "side_chat"):
        try:
            reg = _get_auto_forward_watcher().register(
                worker, session_id,
                body.get("project") or body.get("chat") or "",
                origin)
            auto_info = reg
            if reg.get("ok"):
                watch_id = reg.get("watch_id")
        except Exception as e:  # noqa: BLE001 - 不拖垮派单
            log.exception("auto-forward register failed")
            auto_info = {"ok": False,
                         "detail": f"自动转发登记失败：{e}"}
    try:
        status, out = _do_send(worker, message, body)
    except Exception:
        if watch_id:
            _get_auto_forward_watcher(start=False).cancel(
                watch_id, "dispatch_exception")
        raise
    if watch_id:
        watcher = _get_auto_forward_watcher(start=False)
        if out.get("ok"):
            watcher.activate(watch_id)
            auto_info = {"ok": True, "watch_id": watch_id,
                         "status": "active"}
        else:
            watcher.cancel(watch_id, "dispatch_failed")
            auto_info = {"ok": False, "watch_id": watch_id,
                         "status": "cancelled",
                         "detail": "派单未成功，自动转发未激活"}
    if auto_info is not None:
        out = dict(out, auto_forward=auto_info)
    return status, out


@app.post("/proto/archive")
def proto_archive(body: dict,
                  authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    cfg = get_workers().get(worker) or {}
    return _proto_sidecar.archive_session(
        worker, str(body.get("session_id") or ""),
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        proxy=(leader_proxy() if worker=="leader" else effective_proxy(cfg)), enabled=True)


@app.post("/proto/rename")
def proto_rename(body: dict,
                 authorization: str | None = Header(default=None)):
    """协议旁聊改名 (session.rename 真改官方名)。不在公网白名单。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    cfg = get_workers().get(worker) or {}
    return _proto_sidecar.rename_session(
        worker, str(body.get("session_id") or ""),
        str(body.get("title") or ""),
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        proxy=(leader_proxy() if worker=="leader" else effective_proxy(cfg)), enabled=True)


@app.post("/proto/sessions")
def proto_sessions(body: dict,
                   authorization: str | None = Header(default=None)):
    """协议旁聊列表 (sessions.list)。不在公网白名单。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    from private_chat import sessions_factory
    cfg = get_workers().get(worker) or {}
    fetch = sessions_factory(
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        get_workers=get_workers, enabled_flag=lambda wid=None: True)
    return fetch(worker)


@app.post("/proto/history")
def proto_history(body: dict,
                  authorization: str | None = Header(default=None)):
    """协议主对话历史增量同步 (领队+技师)。不在公网白名单。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    from private_chat import history_factory
    fetch = history_factory(
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        get_workers=get_workers, enabled_flag=lambda wid=None: True)
    out = fetch(worker, sync=True,
                session_id=body.get("session_id") or None)
    out = {k: v for k, v in out.items() if k != "messages"}
    return out


@app.post("/proto/memory")
def proto_memory(body: dict,
                 authorization: str | None = Header(default=None)):
    """协议记忆真搜抽查 (领队+技师)。不在公网白名单。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    from memory_hub import proto_memory_search_factory
    search = proto_memory_search_factory(
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        get_workers=get_workers, enabled_flag=lambda wid=None: True)
    out = search(worker, str(body.get("query") or ""),
                 int(body.get("limit") or 5))
    if isinstance(out, list):
        return {"ok": True, "count": len(out),
                "titles": [str(x.get("title") or "")[:60]
                           for x in out[:5] if isinstance(x, dict)]}
    return out


@app.post("/proto/five-files")
def proto_five_files(body: dict,
                     authorization: str | None = Header(default=None)):
    """协议五件套列表抽查 (只读大小, 领队+技师)。不在公网白名单。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers() and worker != "leader":
        raise HTTPException(status_code=400, detail="unknown worker")
    if not _proto_enabled(worker):
        return {"ok": False, "error": "proto_disabled"}
    from five_files import FIVE_FILES, get_file, proto_fs_client_factory
    client = proto_fs_client_factory(
        fetch_cookies=lambda wid: MANAGER.fetch_cookies(wid),
        get_workers=get_workers, enabled_flag=lambda wid=None: True)
    files = []
    for name in FIVE_FILES:
        try:
            got = get_file(worker, name, client)
            files.append({"file": name, "ok": True,
                          "size_chars": got.get("size_chars")})
        except Exception as e:  # noqa: BLE001
            files.append({"file": name, "ok": False,
                          "error": str(e)[:200]})
    return {"ok": all(f["ok"] for f in files), "worker": worker,
            "files": files}


@app.get("/quota/snapshots")
def quota_snapshots(authorization: str | None = Header(default=None)):
    """领队查额度快照。不在公网白名单。"""
    _check_auth(authorization)
    if _quota_service is None:
        return {"ok": False, "snapshots": {}, "updated_at": None}
    store = _quota_service.load_snapshots()
    return {"ok": True, "updated_at": store.get("updated_at"),
            "snapshots": store.get("snapshots") or {},
            "distribution": _quota_service.distribution(
                store.get("snapshots") or {}),
            "refresh": dict(_QUOTA_REFRESH_STATE)}


@app.post("/quota/refresh")
def quota_refresh(authorization: str | None = Header(default=None)):
    """手动触发一轮额度快照 (后台线程, 立即返回)。"""
    _check_auth(authorization)
    if _QUOTA_REFRESH_STATE["running"]:
        return {"ok": True, "already_running": True}
    threading.Thread(target=_quota_refresh_once, daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/quota/warning")
def quota_warning(worker: str = "",
                  authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    return {"ok": True, "worker": worker,
            "quota_warning": _quota_warning_for(worker)}


@app.post("/fetch-attachment")
def fetch_attachment(body: dict,
                     authorization: str | None = Header(default=None)):
    """领队下载技师主对话附件: {worker, filename, expect_size?,
    expect_sha256?}。失败返回 fallback=dialogue, 改走对话交付。
    send key 鉴权。"""
    _check_auth(authorization)
    _require_nas_upload_allowed()  # 私聊附件不落 服务器 (2026-12-18)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers():
        raise HTTPException(status_code=400,
                            detail="worker not in workers config")
    filename = _safe_filename(body.get("filename", ""))
    if not filename:
        raise HTTPException(status_code=400, detail="bad filename")
    # 异步 job: 浏览器下载常超 反向代理 网关超时, 同步等会 504。
    job_id = uuid.uuid4().hex[:16]
    expect_size = body.get("expect_size")
    expect_sha = str(body.get("expect_sha256") or "").strip().lower()
    with _fetch_jobs_lock:
        _prune_fetch_jobs()
        _fetch_jobs[job_id] = {"state": "running", "worker": worker,
                               "filename": filename, "started_at": time.time()}
    def _run():
        out = MANAGER.fetch_attachment(worker, filename)
        if out.get("ok") and expect_size is not None \
                and int(expect_size) != out["size"]:
            out = dict(out, ok=False, error="size_mismatch",
                       detail=f"size {out['size']} != expect {expect_size}",
                       fallback="dialogue")
        if out.get("ok") and expect_sha and expect_sha != out["sha256"]:
            out = dict(out, ok=False, error="sha_mismatch",
                       detail="sha256 mismatch", fallback="dialogue")
        with _fetch_jobs_lock:
            _fetch_jobs[job_id] = dict(
                out, state="done", job_id=job_id,
                finished_at=time.time())
            _prune_fetch_jobs()
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "state": "running", "job_id": job_id}


_fetch_jobs = {}
_fetch_jobs_lock = threading.Lock()


def _prune_fetch_jobs(now=None):
    """长期运行内存上限：完成 job 保留 1 小时/最新 50 个。"""
    now = time.time() if now is None else now
    done = [(j.get("finished_at") or j.get("started_at") or 0, k)
            for k, j in _fetch_jobs.items()
            if j.get("state") == "done"]
    done.sort()
    drop = {k for ts, k in done if now - ts > 3600}
    drop.update(k for _, k in done[:-50] if len(done) > 50)
    for k in drop:
        _fetch_jobs.pop(k, None)


@app.get("/fetch-attachment-status")
def fetch_attachment_status(job_id: str = "",
                            authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    with _fetch_jobs_lock:
        job = _fetch_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@app.on_event("startup")
async def startup():
    # 内存优化 (2026-12-23): 同步接口线程池封顶。anyio 默认
    # 40 线程放大 glibc arena 碎片; 13 成员私聊轮询 + 后台
    # 操作并发峰值远低于 20, 媒体/额度等重活走自有线程不占
    # 此池。env PMO_SYNC_THREAD_LIMIT 可调 (下限 4)。
    try:
        import anyio
        _limit = _env_int("PMO_SYNC_THREAD_LIMIT", 20, minimum=4)
        anyio.to_thread.current_default_thread_limiter(
        ).total_tokens = _limit
        log.info("sync threadpool limit=%d", _limit)
    except Exception as e:  # noqa: BLE001
        log.warning("threadpool limit unavailable: %s", e)
    try:
        import mem_guard as _mem_guard
        _mem_guard.start_background()
    except Exception as e:  # noqa: BLE001 - 回收不拖垮主流程
        log.warning("mem guard unavailable: %s", e)
    MANAGER.start_background()
    try:
        _get_auto_forward_watcher()
    except Exception as e:  # noqa: BLE001 - watcher 不拖垮主流程
        log.warning("auto-forward watcher unavailable: %s", e)
    threading.Thread(target=_quota_timer_loop, daemon=True).start()
    try:
        from storage_guard import start_background as _storage_start
        _storage_start()
    except Exception as e:  # noqa: BLE001 - 存储维护不拖垮主流程
        log.warning("storage guard unavailable: %s", e)
    try:
        from push_service import start_background as _push_start
        _push_start(get_all_members)
    except Exception as e:  # noqa: BLE001
        log.warning("webpush unavailable: %s", e)
    log.info("pmo-owner-dispatch starting; browser boot in background")


@app.on_event("shutdown")
async def shutdown():
    MANAGER.stop()
    log.info("pmo-owner-dispatch stopped")


# --- musehub 自带管理后台 (/admin, 见 admin.py) ---
# 后台是 sender 服务的一部分 (同进程、同端口 18611, 不另起容器、
# )。注册失败不影响派单主流程 (只记错误日志),
# 避免后台 bug 拖垮 sender。
try:
    from admin import register_admin
    register_admin(app, globals())
except Exception as e:  # noqa: BLE001
    log.error("admin backend failed to register: %s", e)


# --- 公网 app (双监听隔离) ---
# public_app 只含白名单 API + 瘦身 health, handler 与内网
# app 共用同一批函数/状态 (路由对象直接复用); /admin、/config、
# /debug、根路径、文档等一律不在公网路由表里, 再叠加公网守卫
# 中间件 (方法+raw_path 精确匹配, 白名单外统一 404)。
# startup/shutdown 只注册在内网 app, 公网 app 不触发 (见 __main__
# 里 public server lifespan="off")。
public_app = FastAPI(title="pmo-owner-dispatch-public", version="2.4",
                     docs_url=None, redoc_url=None, openapi_url=None)
for _route in list(app.routes):
    _path = getattr(_route, "path", None)
    _methods = getattr(_route, "methods", None) or set()
    if ((_path == _PUBLIC_CHAT_FILE_ROUTE[1]
         and _PUBLIC_CHAT_FILE_ROUTE[0] in _methods)) or any(
                (m, _path) in PUBLIC_ROUTES
                or (m, _path) in _PUBLIC_MEMBER_FILE_ROUTES
                for m in _methods):
        public_app.router.routes.append(_route)
public_app.add_middleware(_HardeningMiddleware)
public_app.add_middleware(_GZip, minimum_size=1024)
# 后加的中间件在最外层: 守卫先判白名单, 再进限流/body 上限。
public_app.add_middleware(_PublicGuardMiddleware)


if __name__ == "__main__":
    import asyncio

    import uvicorn

    _log_config = {
        "version": 1, "disable_existing_loggers": False,
        "formatters": {
            "default": {"()": f"{__name__}.LocalFormatter",
                        "fmt": "%(asctime)s %(levelname)s %(message)s",
                        "datefmt": "%Y-%m-%d %H:%M:%S"},
            "access": {"()": f"{__name__}.LocalFormatter",
                       "fmt": "%(asctime)s %(levelname)s %(message)s",
                       "datefmt": "%Y-%m-%d %H:%M:%S"},
        },
        "filters": {
            "quiet_access": {"()": f"{__name__}.QuietAccessFilter"},
        },
        "handlers": {
            "default": {"formatter": "default",
                        "class": "logging.StreamHandler",
                        "stream": "ext://sys.stderr"},
            "access": {"formatter": "access",
                       "class": "logging.StreamHandler",
                       "stream": "ext://sys.stdout",
                       "filters": ["quiet_access"]},
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO",
                        "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["access"], "level": "INFO",
                               "propagate": False},
        },
    }

    async def _serve():
        servers = [uvicorn.Server(uvicorn.Config(
            app, host="0.0.0.0", port=PORT, log_level="info",
            timeout_keep_alive=75,
            log_config=_log_config))]
        if PUBLIC_API_PORT:
            if PUBLIC_API_PORT == PORT:
                raise SystemExit(
                    "PMO_PUBLIC_API_PORT must differ from PMO_SEND_PORT "
                    "(or be 0 to disable the public listener)")
            servers.append(uvicorn.Server(uvicorn.Config(
                public_app, host="0.0.0.0", port=PUBLIC_API_PORT,
                log_level="info", lifespan="off",
                timeout_keep_alive=75,
                log_config=_log_config)))
            log.info("public API listener on port %d (whitelist only)",
                     PUBLIC_API_PORT)
        await asyncio.gather(*(srv.serve() for srv in servers))

    asyncio.run(_serve())
