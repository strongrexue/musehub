#!/usr/bin/env python3
"""PMO 号主口吻派单常驻服务 (owner-voice dispatch service).

背景: 中转站派单会被工人 Muse 的平台安全检查拦, 因为任务是中转站
文件、属于外部指令; 但号主本人在工人自己对话里亲口说的指令是可信
来源, 不会被拦。本服务复用 muse2api 的引擎做法: 拿工人自己的会话
cookie 起常驻无头浏览器, 打开该工人账号的 muse.ai, 在与号主的主对
话里打字发送, 消息以号主本人身份出现在工人对话里。

关键定位 (2026-12-07 实测):
- 主号 ('muse') 的 muse.ai 侧边栏里没有工人对话; 每个工人都有自己
  独立的 muse.ai 会话 (独立账号、独立 Chrome 窗口)。
- 所以发给某工人, 必须用该工人自己的会话 (accounts.json 里对应
  label), 打开 https://muse.ai/ (首页即最近对话 = 与号主的主对话),
  再打字发送。消息在工人侧显示为 User message。

与一次性脚本 (send_owner_message.py) 的区别: 本服务常驻一个
Chromium, 浏览器只起一次; 发送串行加锁, 一次只发一条; 发完校验
输入框已空且消息已出现在对话里。浏览器崩了或会话失效时自动恢复
(重起浏览器、重注 cookie)。

接口 (调用方 = PMO leader):
  POST /send   {"worker": "88"|"1"|"2", "message": "..."}
               Header: Authorization: Bearer <PMO_SEND_KEY>
               返回 {"ok", "verified", "worker", "label", "detail"}
  POST /upload {"worker": "<label>", "filename": "...", "content_base64": "..."}
               Header: Authorization: Bearer <PMO_UPLOAD_KEY>
               工人交文件用; 落盘到 /vol1/1000/muse/<label>/, 返回绝对路径
  GET  /replies 领队取工人新回复 (轻量队列口, 见 RepliesWatcher)
               Header: Authorization: Bearer <PMO_SEND_KEY>
               返回 {"replies": [{"worker", "label", "text", "at", "id"}],
                     "watchers": {worker: {attached, last_event_at,
                                            last_forward_at, ...}}}
               服务端收回复是事件驱动的: 有任务在途的工人对话才挂一个
               MutationObserver (DOM 变化监听), 工人一发消息就触发,
               经 CDP console 事件进队列; /replies 只是领队来取。
               按需挂: 无任务时 0 页, 派单时自动挂, 宽限 15 分钟无活动
               自动摘, 重挂时补读摘页期间的新气泡, 不丢回单。
               平时不读 DOM, 有消息才动。只认工人侧 (assistant 气泡),
               不认领队自己发的号主消息 (user 气泡)。
               盯对话是只读, 不发消息; 与 /send 共用会话文件但用
               独立的浏览器与上下文, 互不干扰。
  POST /report {"worker": "<label>", "code": "<暗号>",
               "result": "<简短结果>", "file": "<文件名>" (可选)}
               Header: Authorization: Bearer <PMO_UPLOAD_KEY> (与 /upload 同 key)
               工人干完活自己推回单; 返回 {"ok", "id", "duplicate"}
  GET  /config/workers 领队取技师对照表 + 每技师代理 (面板「节点配置」
               的生效配置); Header: Authorization: Bearer <PMO_SEND_KEY>
  POST /config/workers 领队改技师对照表 + 每技师代理, 写后立即生效,
               不用重启容器; proxy 为空 = 直连
  POST /config/test-proxy {"worker": "88" (可选),
               "proxy": null | URL 字符串 | {"server","username","password"}}
               Header: Authorization: Bearer <PMO_SEND_KEY>
               测代理连通 (面板「技师配置」的「测试」按钮用, 领队代调);
               返回 {"ok", "worker", "proxy" (脱敏), "exit_ip",
                "latency_ms", "error", "error_detail", "tested_at"};
               代理不可用不回退直连。传了 worker 时结果存进
               proxy-test-state.json (GET /config/workers 的 proxy_test 用)。
  GET  /reports 领队取工人推回的回单 (与 /replies 同款语义:
               默认排空, ?peek=1 只读不排空)
               Header: Authorization: Bearer <PMO_SEND_KEY>
               返回 {"reports": [{"worker", "code", "result", "file",
                                  "at", "id"}]}
  GET  /health 服务与浏览器状态 (无需鉴权, 不含任何机密)
  GET  /      服务信息

部署: NAS Dockge 常驻容器, 复用 muse2api:latest 镜像 (内含 Chromium
和 MuseEngine, 不新编镜像、不动正在跑的 muse2api 容器), 端口 18611。
只读挂载会话数据 /nasdata/accounts.json, 只读、不写回、不做保活续期
(保活续期仍由 muse2api 自己做)。
中转站 (relay, 18700) 已于 2026-12-07 停用: start.sh 不再起它,
relay.db 与 relay 代码保留在磁盘上归档, 本服务不再依赖中转站。
绝不打印 cookie 值、绝不记录消息全文。
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app")
from config import Config
from engine import MuseEngine, MuseAuthError, MuseGenerationError, MuseProxyError
from proxy import normalize_server, split_proxy_url
from cdp import CDP

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("pmo-owner-dispatch")

SESSION_FILE = os.environ.get("PMO_SESSION_FILE", "/nasdata/accounts.json")
PORT = int(os.environ.get("PMO_SEND_PORT", "18611"))
# --- 发送 key (PMO_SEND_KEY): 文件是唯一事实来源 ---
# 解析: /svcdata/send-key.txt 有值就用它; 没有则用环境变量 PMO_SEND_KEY
# 落盘; 再没有则自动生成并落盘 (600 权限)。容器第一次启动没有 key
# 文件时自动生成, 领队直接从 NAS 上的 send-key.txt 读 (SSH 读文件),
# 不走 sender 接口, 避免旧 key 失效后读不到新 key。
# 轮换只改文件 + 内存, 鉴权每次动态读文件, 不用重启容器。
SEND_KEY_FILE = os.environ.get("PMO_SEND_KEY_FILE", "/svcdata/send-key.txt")


def _ensure_send_key_file():
    """保证 send-key 文件存在, 返回当前发送 key。
    文件有值 -> 用文件; 否则用环境变量落盘; 再没有则生成并落盘。"""
    try:
        with open(SEND_KEY_FILE, encoding="utf-8") as f:
            k = f.read().strip()
        if k:
            return k
    except Exception:  # noqa: BLE001
        pass
    k = os.environ.get("PMO_SEND_KEY", "").strip() or secrets.token_urlsafe(32)
    try:
        tmp = SEND_KEY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(k)
        os.chmod(tmp, 0o600)
        os.replace(tmp, SEND_KEY_FILE)
    except Exception as e:  # noqa: BLE001
        log.warning("send key file unwritable (%s): %s", SEND_KEY_FILE, e)
    return k


def get_send_key():
    """当前发送 key (动态读文件, 轮换后立即生效, 不用重启)。"""
    try:
        with open(SEND_KEY_FILE, encoding="utf-8") as f:
            k = f.read().strip()
        if k:
            return k
    except Exception:  # noqa: BLE001
        pass
    return os.environ.get("PMO_SEND_KEY", "").strip()


def get_send_key_source():
    """发送 key 的来源: file (已落盘) 或 env (仅环境变量)。"""
    try:
        with open(SEND_KEY_FILE, encoding="utf-8") as f:
            if f.read().strip():
                return "file"
    except Exception:  # noqa: BLE001
        pass
    return "env"


def rotate_send_key():
    """轮换发送 key: 生成新 key 写文件 (600), 返回新 key。
    调用方须是已鉴权的领队 (管理后台接口)。旧 key 立即失效,
    领队需从 NAS 的 send-key.txt 读新 key (SSH 读文件)。"""
    k = secrets.token_urlsafe(32)
    tmp = SEND_KEY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(k)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SEND_KEY_FILE)
    return k


API_KEY = _ensure_send_key_file()
# --- 技师对照表 + 每技师代理 (workers.json, 面板「节点配置」可改) ---
# 配置文件: NAS /vol1/1000/docker/musehub/data/workers.json
# (容器内 /svcdata/workers.json, 环境变量 PMO_WORKERS_FILE 可改路径),
# 格式 {"workers": [{"id": "88", "label": "88号技师",
#                    "proxy": null | {"server": "http://host:port",
#                                     "username": "", "password": ""},
#                    "personality": "性格", "position": "岗位",
#                    "responsibilities": "职责", "status": "待命",
#                    "notes": "交接备注"}]}。
# 档案字段 (personality/position/responsibilities/status/notes) 只做
# 展示与以后按岗位分工派单的依据; 派单只用 label + proxy, 不影响发送。
# status 三态: 待命/工作中/离线, 由系统自动算 (在途有单=工作中,
# 没单且能联系上=待命, 联系不上=离线), 不让手动改; 缺省待命。
# workers.json 里存的 status 只是遗留数据, 不显示也不影响。
# proxy 为空 = 直连; 有值 = 派给该技师时浏览器经该代理访问 muse.ai
# (复用 MuseEngine 自带的按页代理: proxy_resolver + HTTPProxyRelay,
# 代理失败报 MuseProxyError, 不回退直连)。
# 缺文件/坏文件/空配置时回退到下面的写死默认值, 现有派单不受影响。
# 配置每次使用时重新读文件, 面板改完立即生效, 不用重启容器。
# 注意: 代理密码存在 workers.json 里 (NAS 私有卷, 写时 600 权限),
# 与 muse2api 把账号代理存在 accounts.json 里的做法一致。
DEFAULT_WORKERS = {
    "88": {"label": "88号技师", "proxy": None, "upload_key": "",
           "personality": "", "position": "", "responsibilities": "",
           "status": "待命", "notes": ""},
    "1": {"label": "1号技师", "proxy": None, "upload_key": "",
          "personality": "", "position": "", "responsibilities": "",
          "status": "待命", "notes": ""},
    "2": {"label": "2号技师", "proxy": None, "upload_key": "",
          "personality": "", "position": "", "responsibilities": "",
          "status": "待命", "notes": ""},
}
# 上传 key: 全局 PMO_UPLOAD_KEY 是标准用法 (三个技师共用同一个,
# 后台显示和轮换的都是它)。workers.json 里若有某个技师自己的
# upload_key, /upload 与 /report 鉴权时也认 (向后兼容, 不中断);
# 但后台不再生成、不再显示、不再轮换单个技师的 key,
# 新入编的技师也不再自动生成专属 key。


def _new_upload_key():
    return "up_" + secrets.token_urlsafe(32)


def rotate_worker_upload_key(wid):
    """只轮换一个技师的专属上传 key, 返回新 key (调用方只返回打码版)。
    全局上传 key 与其他技师的 key 不受影响。
    注意: 后台已不再用这个函数 (上传 key 全局共用), 仅留作兼容。"""
    workers = get_workers()
    if wid not in workers:
        return None
    k = _new_upload_key()
    workers[wid]["upload_key"] = k
    save_workers_config(workers)
    return k
# 档案字段 (只做展示与以后按岗位分工派单的依据; 派单只用 label + proxy)。
PROFILE_FIELDS = ("personality", "position", "responsibilities",
                  "status", "notes")
# 状态只有三态, 由系统自动算, 不让手动改: 在途有单=工作中,
# 没单且能联系上=待命, 联系不上=离线。"休息"已拿掉——技师想休息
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
        uk = it.get("upload_key")
        aid = it.get("account_id")
        out[wid] = {"label": label, "proxy": proxy,
                    "upload_key": uk if isinstance(uk, str) else "",
                    "account_id": aid if isinstance(aid, str) else "",
                    **profile}
    return out or None


def get_workers():
    """当前技师对照表 {id: {"label", "proxy"}}; 每次都重新读文件,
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


def save_workers_config(workers):
    """写 workers.json (原子写 + 600 权限)。workers:
    {id: {"label", "proxy", "upload_key", "account_id"}}，
    调用方须已校验过。
    upload_key 只在有专属 key 时才写进文件; 全局共用 (空) 时不写,
    不留空字符串 (空串 = 走全局 key, 写不写一个意思)。
    读的时候缺字段也认 (见 _workers_from_obj)。"""
    items = []
    for wid, v in workers.items():
        it = {"id": wid, "label": v["label"], "proxy": v["proxy"],
              "account_id": v.get("account_id") or "",
              **_normalize_profile(v)}
        if v.get("upload_key"):
            it["upload_key"] = v["upload_key"]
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
CST = timezone(timedelta(hours=8))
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


# --- 派单计数 (累计派单)：只放内存重启就清零，所以存盘 ---
# /svcdata/send-stats.json: {total, ok, last_at, last_worker}。
SEND_STATS_FILE = os.environ.get("PMO_SEND_STATS_FILE",
                                 "/svcdata/send-stats.json")


def _load_send_stats():
    """读盘恢复派单计数；读不到返回全零。"""
    try:
        with open(SEND_STATS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_send_stats(state):
    """原子写 send-stats.json (600 权限)。"""
    tmp = SEND_STATS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SEND_STATS_FILE)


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
WATCHDOG_INTERVAL = 30.0

# --- /upload (工人交文件) ---
DELIVERIES_DIR = os.environ.get("DELIVERIES_DIR", "/deliveries")
# 汇报给调用方的落盘绝对路径前缀 (宿主机视角); 容器内写盘用 DELIVERIES_DIR。
DELIVERIES_HOST_DIR = os.environ.get("DELIVERIES_HOST_DIR", "/vol1/1000/muse")
UPLOAD_KEY_FILE = os.environ.get("PMO_UPLOAD_KEY_FILE",
                                 "/svcdata/upload-key.txt")


def _load_upload_key():
    """PMO_UPLOAD_KEY: 环境变量优先, 否则读 600 密钥文件; 都没有则返回 ''。"""
    env_key = os.environ.get("PMO_UPLOAD_KEY", "").strip()
    if env_key:
        return env_key
    try:
        with open(UPLOAD_KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception as e:  # noqa: BLE001
        log.warning("upload key file unreadable (%s): %s", UPLOAD_KEY_FILE, e)
        return ""


UPLOAD_KEY = _load_upload_key()
if not UPLOAD_KEY:
    log.warning("PMO_UPLOAD_KEY not configured; /upload will answer 503")

# --- 一次性入编口令 (技师取上传 key 用) ---
# 新入编技师没有上传 key, key 不能发聊天。后台生成一个一次性口令
# (10 分钟有效、用一次作废), 领队把口令 (不是 key) 发在安装单里,
# 技师凭口令 POST /onboard 取一次 key, 存进自己那个只有自己能读的
# 文件里, 口令随即作废。口令进聊天没事, key 不进聊天。
ONBOARD_TOKENS_FILE = os.environ.get("PMO_ONBOARD_TOKENS_FILE",
                                     "/svcdata/onboard-tokens.json")
ONBOARD_TOKEN_TTL_S = 600  # 10 分钟
_onboard_tokens_lock = threading.Lock()


def _load_onboard_tokens():
    """读一次性口令表: {token: {worker, label, created_at, expires_at, used}}。
    读不到/坏了返回 {}。"""
    try:
        with open(ONBOARD_TOKENS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_onboard_tokens(tokens):
    """原子写口令表 (tmp + replace, 600 权限)。"""
    tmp = ONBOARD_TOKENS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tokens, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, ONBOARD_TOKENS_FILE)


def _issue_onboard_token(worker, label, ttl_s=ONBOARD_TOKEN_TTL_S):
    """生成一个一次性入编口令, 存表, 返回口令原文 (只返回一次, 调用方负责转交)。
    顺手清掉已过期/已用的, 表不无限长大。"""
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _onboard_tokens_lock:
        tokens = _load_onboard_tokens()
        tokens = {t: r for t, r in tokens.items()
                  if not r.get("used") and r.get("expires_at", 0) > now}
        tokens[token] = {"worker": worker, "label": label,
                         "created_at": now, "expires_at": now + ttl_s,
                         "used": False}
        _save_onboard_tokens(tokens)
    return token


def _redeem_onboard_token(token):
    """校验并核销一次性口令: 存在、未用、未过期才返回记录 (并标为已用),
    否则返回 None。口令本身不记日志。"""
    if not isinstance(token, str) or not token.strip():
        return None
    token = token.strip()
    with _onboard_tokens_lock:
        tokens = _load_onboard_tokens()
        rec = tokens.get(token)
        if not rec:
            return None
        now = time.time()
        if rec.get("used") or rec.get("expires_at", 0) <= now:
            return None
        rec["used"] = True
        rec["used_at"] = now
        _save_onboard_tokens(tokens)
        return rec

# --- /replies (盯工人对话, 事件驱动, 见 RepliesWatcher) ---
# 一个独立浏览器 (CDP 19215, profile /svcdata/profiles-watch), 三个
# 隔离上下文各开一个工人对话, 每页挂一个 MutationObserver。
WATCHER_CDP_PORT = int(os.environ.get("PMO_WATCHER_CDP_PORT", "19215"))
WATCHER_PROFILE_ROOT = os.environ.get(
    "PMO_WATCHER_PROFILE_ROOT", "/svcdata/profiles-watch")
REPLIES_STATE_FILE = os.environ.get("PMO_REPLIES_STATE_FILE",
                                    "/svcdata/replies-state.json")
REPLIES_TAIL_N = 20          # (重)挂 observer 时补读最后 N 条助手气泡
REPLIES_MAX_TEXT = 8000      # 单条回复返回给领队的最大字符数
REPLIES_QUEUE_MAX = 200      # 未取走的回复队列上限 (超了丢最旧的)
REPLIES_SEEN_MAX = 300       # 每工人保留的已见 id 数 (去重用)
REPLIES_QUIET_S = 5.0        # 气泡 5 秒没再变才算发完, 转发
REPLIES_CHECK_S = 60.0       # observer 存活检查间隔 (读个小状态, 不扫 DOM)
REPLIES_EVENT_PREFIX = "PMO_REPLY|"

# 按需挂 + 宽限 (2026-12-07): 工人页只在有任务在途 (或刚完成不久) 时
# 才开; 启动时 0 页, /send 派单时 mark_needed 挂页, 宽限内无新活动
# (无新派单、无新回单) 才摘页。15 分钟的理由: 工人通常 1–5 分钟回,
# 15 分钟是 3 倍余量; 且领队侧 stale hook 是 10 分钟无回单就重派,
# 宽限必须大于 10 分钟, 否则回得慢的工人会被提前摘页、回单收不到、
# 领队误以为没回而重派 (工人会收到重复任务)。15 分钟盖住 stale
# 阈值还有 5 分钟缓冲, 同时仍把空闲页的存活封顶在 15 分钟。
# 摘页后重挂时 _catch_up (prime=False) 会补读摘页期间的新气泡,
# 去重靠 seen, 不丢回单。
REPLIES_GRACE_S = 15 * 60

# --- watcher 总开关 ---
# 2026-12-07 全切推模式时关掉 (WATCHER_ENABLED=False): /send 不挂页,
# 启动时 watcher 浏览器也不起, CPU/内存回到空闲水平。
# 2026-12-08 重开: 只靠 POST /report 回单太慢 (工人先回话、过会儿才推
# 回单, 领队要晚一两分钟才知道)。重开后 /send 派单时 mark_needed 挂页,
# 15 分钟宽限内无活动自动摘页, 空闲仍接近 0 CPU; /report 照常对账结单。
# 2026-12-08 撤掉 (WATCHER_ENABLED=False): 实测回单比观察器早到约 8 秒
# (并行测试甲/乙/丙 + 88-29 四次), 文本单观察器纯属多余开销; 文件类
# 单子改走常驻脚本——传完文件后脚本再推一条“已传完”回单, 领队凭回单
# 取文件, 不再需要观察器收“传完了”对话信号。/send 的 watch 参数保留
# 但已不起作用 (总开关关着); 要恢复观察器只需把这里改回 True。
WATCHER_ENABLED = False

# --- /report (工人推回单: 干完活自己报回来, 替代 watcher 盯对话收回单) ---
# 推模式: 派单后 watcher 不必开页等回话; 工人干完用 curl POST /report,
# 领队 GET /reports 取。鉴权与 /upload 同 key (工人已有, 不新发 key)。
# 队列与已见 id 持久化到 REPORTS_STATE_FILE, 重启不丢、不重发。
REPORTS_STATE_FILE = os.environ.get("PMO_REPORTS_STATE_FILE",
                                    "/svcdata/reports-state.json")
REPORTS_QUEUE_MAX = 200      # 未取走的回单队列上限 (超了丢最旧的)
REPORTS_SEEN_MAX = 300       # 已见 id 保留数 (去重用)
REPORTS_MAX_CODE = 200       # 暗号长度上限
REPORTS_MAX_RESULT = 4000    # result 文本上限

if not API_KEY:
    raise SystemExit("PMO_SEND_KEY is not set; refusing to run without an API key")

JS_CHAT_STATE = r"""
(() => {
  const bodyText = document.body ? document.body.innerText : '';
  const ta = document.querySelector('textarea');
  let header = '';
  const h = document.querySelector('main h1, main [class*="title" i]');
  if (h) header = (h.innerText || '').trim().slice(0, 120);
  return JSON.stringify({
    url: location.href,
    title: document.title,
    header: header,
    body_len: bodyText.length,
    has_user_msg: bodyText.includes('User message'),
    has_asst_msg: bodyText.includes('Assistant message'),
    textarea_empty: ta ? !(ta.value || '').trim() : null,
    tail: bodyText.slice(-600),
  });
})()
"""

JS_CLICK_MAIN_CHAT = r"""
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


JS_ATTACH_OBSERVER = r"""
(() => {
  if (window.__pmoObs && window.__pmoObs.alive) return 'already-attached';
  // 消息列表容器: 语义稳定的 role=log (aria-label "Chat messages"),
  // 2026-12-07 实测; 没有 <main>, 别绑具体 class。找不到才退到 body。
  const scope = document.querySelector('div[role="log"]') || document.body;
  const state = window.__pmoObs = {
    attachedAt: Date.now(), eventsSent: 0, lastEventAt: 0, alive: true,
    scopeDesc: scope.tagName + '[role=' + (scope.getAttribute('role') || '') +
               '] aria=' + (scope.getAttribute('aria-label') || '') + ']',
    scope: scope, obs: null, nextKey: 0, keyByBubble: new WeakMap(),
    timer: null, pending: new Set(),
  };
  const isAgent = (b) => /hatch-agent-bubble-bg/.test(b.className || '');
  // 气泡序号: 按首次见到顺序编 (WeakMap, 元素走了自动回收), 代替原来每批
  // 都做全量 querySelectorAll 再 indexOf。序号单调递增, 服务端用它认
  // “最新气泡”和合并同一气泡的流式更新, 语义和原来下标一致。
  const bubbleKey = (b) => {
    let k = state.keyByBubble.get(b);
    if (k === undefined) { k = state.nextKey++; state.keyByBubble.set(b, k); }
    return k;
  };
  const closestBubble = (node) => {
    let el = node;
    while (el && el !== scope) {
      if (el.nodeType === 1 && /hatch-chat-groupable-bubble/.test(el.className || '')) return el;
      el = el.parentNode;
    }
    return null;
  };
  // 注意: characterData 必须留着。工人回复是流式生成的, 同一个气泡的文本
  // 会多次变化; 只看 childList 的话只能看到气泡刚出现时的半截文本, 服务端
  // 5 秒安静后会把半截当完整转发, 完整文本永远到不了领队。CPU 的问题不在
  // 观察本身 (浏览器批量派发 mutation 记录很便宜), 而在回调里每批都做
  // 全量 querySelectorAll + innerText (强制 layout/reflow) + console.log。
  // 所以回调只做廉价的 Set 记账, 真正的读文本和发送由 500ms 节流的 flush
  // 统一做, 且用 textContent (不触发 reflow) 代替 innerText; generating
  // 标志每批只查一次 (页面级状态, 各气泡共用)。
  const flush = () => {
    state.timer = null;
    if (!state.pending.size) return;
    const generating = !!document.querySelector(
      '[data-testid="hatch-composer-stop-button"]');
    state.pending.forEach((b) => {
      if (!isAgent(b) || !document.contains(b)) return;
      const t = (b.textContent || '').trim();
      if (!t) return;
      console.log('PMO_REPLY|' + JSON.stringify({
        key: bubbleKey(b), text: t.slice(0, 8000), generating: generating}));
      state.eventsSent++;
      state.lastEventAt = Date.now();
    });
    state.pending.clear();
  };
  const scheduleFlush = () => {
    if (!state.timer) state.timer = setTimeout(flush, 500);
  };
  const obs = new MutationObserver((muts) => {
    for (const m of muts) {
      if (m.type === 'childList') {
        m.addedNodes.forEach((n) => {
          if (n.nodeType !== 1) return;
          if (n.matches && n.matches('div[class*="hatch-chat-groupable-bubble"]')) {
            if (isAgent(n)) state.pending.add(n);
          }
          if (n.querySelectorAll) n.querySelectorAll(
            'div[class*="hatch-chat-groupable-bubble"]').forEach((x) => {
              if (isAgent(x)) state.pending.add(x);
            });
        });
      } else if (m.type === 'characterData') {
        const b = closestBubble(m.target);
        if (b && isAgent(b)) state.pending.add(b);
      }
    }
    if (state.pending.size) scheduleFlush();
  });
  obs.observe(scope, {childList: true, subtree: true, characterData: true});
  state.obs = obs;
  return 'attached to ' + state.scopeDesc;
})()
"""

JS_OBSERVER_STATUS = r"""
(() => {
  const s = window.__pmoObs;
  if (!s || !s.obs) return JSON.stringify({alive: false});
  return JSON.stringify({alive: true, attachedAt: s.attachedAt,
    eventsSent: s.eventsSent, lastEventAt: s.lastEventAt,
    scopeConnected: s.scope ? document.contains(s.scope) : false,
    scopeDesc: s.scopeDesc});
})()
"""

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


# --- musehub 本地账号 (管理后台导入的账号) ---
# muse2api 的 accounts.json 是只读挂载 (/nasdata:ro), 后台导入的账号写
# 不进去, 所以后台导入的账号存在 /svcdata/accounts.json (NAS 数据卷,
# 0600)。会话查找两边都查: muse2api 的优先 (它会续期), 本地的补位。
LOCAL_ACCOUNTS_FILE = os.environ.get("PMO_LOCAL_ACCOUNTS_FILE",
                                     "/svcdata/accounts.json")


def _load_accounts_file(path):
    """读一个账号文件, 返回记录列表; 读不到返回 [] (不抛错)。"""
    try:
        with open(path, encoding="utf-8") as f:
            accs = json.load(f)
        return [a for a in accs if isinstance(a, dict)]
    except Exception:  # noqa: BLE001
        return []


def _save_local_accounts(accs):
    """写本地账号文件 (原子写 + 600 权限)。只含后台导入的账号。"""
    tmp = LOCAL_ACCOUNTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(accs, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, LOCAL_ACCOUNTS_FILE)


def list_all_accounts():
    """全部账号 (不含 cookie): muse2api 的 + 后台导入的。
    每项 {id, label, source: muse2api|musehub, enabled}。
    label 冲突时 muse2api 的优先。"""
    out = []
    seen_labels = set()
    for a in _load_accounts_file(SESSION_FILE):
        label = a.get("label")
        if not label or label in seen_labels:
            continue
        seen_labels.add(label)
        out.append({"id": a.get("id") or "", "label": label,
                    "source": "muse2api",
                    "enabled": bool(a.get("enabled", True))})
    for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE):
        label = a.get("label")
        if not label or label in seen_labels:
            continue
        seen_labels.add(label)
        out.append({"id": a.get("id") or "", "label": label,
                    "source": "musehub",
                    "enabled": bool(a.get("enabled", True))})
    return out


def load_session(label):
    """只读读取 accounts.json, 返回指定 label 的账号记录 (cookie 仅在内存里用)。
    先查 muse2api 的 (会续期), 再查后台导入的本地文件。"""
    for accs in (_load_accounts_file(SESSION_FILE),
                 _load_accounts_file(LOCAL_ACCOUNTS_FILE)):
        hit = next((a for a in accs if a.get("label") == label), None)
        if hit is not None:
            return hit
    return None


def load_session_by_id(account_id):
    """按账号 ID 找会话记录 (两边文件都查, muse2api 的优先)。"""
    if not account_id:
        return None
    for accs in (_load_accounts_file(SESSION_FILE),
                 _load_accounts_file(LOCAL_ACCOUNTS_FILE)):
        hit = next((a for a in accs if a.get("id") == account_id), None)
        if hit is not None:
            return hit
    return None


def load_session_for_worker(wid, cfg):
    """取某技师的会话记录: 优先按 workers.json 里的 account_id 找
    (技师改名不影响派单, 账号改名也不影响); 没有 account_id 的旧配置
    回退到按 label 找 (兼容)。"""
    cfg = cfg or {}
    acc = load_session_by_id(cfg.get("account_id"))
    if acc is not None:
        return acc
    return load_session(cfg.get("label"))


def list_session_presence():
    """只返回各工人会话是否存在 (不含任何 cookie 数据)。
    有 account_id 的按 ID 查, 没有的按 label 查 (兼容旧配置)。"""
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            accs = json.load(f)
        labels = {a.get("label") for a in accs if isinstance(a, dict)}
        enabled = {a.get("label") for a in accs
                   if isinstance(a, dict) and a.get("enabled", True)}
        ids = {a.get("id") for a in accs if isinstance(a, dict)}
        enabled_ids = {a.get("id") for a in accs
                       if isinstance(a, dict) and a.get("enabled", True)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"accounts.json unreadable: {type(e).__name__}"}
    for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE):
        if a.get("label"):
            labels.add(a.get("label"))
            if a.get("enabled", True):
                enabled.add(a.get("label"))
        if a.get("id"):
            ids.add(a.get("id"))
            if a.get("enabled", True):
                enabled_ids.add(a.get("id"))
    out = {}
    for w, cfg in get_workers().items():
        aid = cfg.get("account_id")
        if aid:
            out[w] = {"label": cfg["label"], "present": aid in ids,
                      "enabled": aid in enabled_ids}
        else:
            out[w] = {"label": cfg["label"],
                      "present": cfg["label"] in labels,
                      "enabled": cfg["label"] in enabled}
    return out


class BrowserManager:
    """常驻 Chromium + MuseEngine。所有引擎操作共用一把锁, 串行执行。"""

    def __init__(self):
        self.cfg = Config()
        self.eng = MuseEngine(self.cfg)
        self.lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.started_at = time.time()
        self.browser_up = False
        self.browser_started_at = None
        self.browser_restarts = 0
        self.last_error = None
        _stats = _load_send_stats()
        self.sends_total = int(_stats.get("total", 0) or 0)
        self.sends_ok = int(_stats.get("ok", 0) or 0)
        self.last_send_at = _stats.get("last_at")
        self.last_send_worker = _stats.get("last_worker")
        self._stop_watchdog = threading.Event()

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
                "browser_restarts": self.browser_restarts,
                "last_error": self.last_error,
                "sends_total": self.sends_total,
                "sends_ok": self.sends_ok,
                "last_send_at": self.last_send_at,
                "last_send_worker": self.last_send_worker,
            }

    def _persist_send_stats(self):
        """计数变化后写盘；写盘失败只记日志，不影响派单。"""
        with self.state_lock:
            state = {"total": self.sends_total, "ok": self.sends_ok,
                     "last_at": self.last_send_at,
                     "last_worker": self.last_send_worker}
        try:
            _save_send_stats(state)
        except Exception as e:  # noqa: BLE001
            log.warning("send stats persist failed: %s", e)

    # ---------- 浏览器生命周期 ----------
    def cdp_ok(self):
        try:
            url = f"http://127.0.0.1:{self.cfg.cdp_port}/json/version"
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.status == 200
        except Exception:  # noqa: BLE001
            return False

    def start_browser(self):
        """起 (或重起) Chromium。调用方须持有 self.lock。"""
        try:
            self.eng.stop()
        except Exception:  # noqa: BLE001
            pass
        self.eng.start()
        self._set(browser_up=True, browser_started_at=time.time(),
                  browser_restarts=self.browser_restarts + 1, last_error=None)
        log.info("chromium (re)started, cdp_port=%s", self.cfg.cdp_port)

    def ensure_browser(self):
        """确认浏览器活着; 死了就重起。调用方须持有 self.lock。"""
        if self.browser_up and self.cdp_ok():
            return
        log.warning("browser not responding (up=%s); restarting ...",
                    self.browser_up)
        self._set(browser_up=False)
        self.start_browser()

    def watchdog(self):
        while not self._stop_watchdog.wait(WATCHDOG_INTERVAL):
            try:
                alive = self.cdp_ok()
                if not alive and self.browser_up:
                    log.warning("watchdog: browser CDP unreachable; restarting")
                    with self.lock:
                        self._set(browser_up=False)
                        try:
                            self.start_browser()
                        except Exception as e:  # noqa: BLE001
                            self._set(last_error=f"watchdog restart failed: {e}"[:300])
                            log.error("watchdog restart failed: %s", e)
                elif alive and not self.browser_up:
                    self._set(browser_up=True)
            except Exception as e:  # noqa: BLE001
                log.error("watchdog error: %s", e)

    def start_background(self):
        t = threading.Thread(target=self._boot_browser, daemon=True,
                             name="browser-boot")
        t.start()
        w = threading.Thread(target=self.watchdog, daemon=True,
                             name="browser-watchdog")
        w.start()

    def _boot_browser(self):
        with self.lock:
            try:
                self.start_browser()
            except Exception as e:  # noqa: BLE001
                self._set(browser_up=False, last_error=f"boot failed: {e}"[:300])
                log.error("initial browser start failed: %s", e)

    def stop(self):
        self._stop_watchdog.set()
        with self.lock:
            try:
                self.eng.stop()
            except Exception:  # noqa: BLE001
                pass
            self._set(browser_up=False)

    # ---------- 发送 ----------
    def _chat_state(self, page):
        return json.loads(page.js(JS_CHAT_STATE))

    def _ensure_main_chat(self, page):
        """回首页并确认落在与号主的主对话里; 否则点 Main chat 重试一次。"""
        page.send("Page.navigate", {"url": "https://muse.ai/"})
        time.sleep(6)
        st = self._chat_state(page)
        if st["body_len"] >= 800 and (st["has_user_msg"] or st["has_asst_msg"]):
            return st
        log.info("home looks empty (body_len=%s); clicking Main chat",
                 st["body_len"])
        page.js(JS_CLICK_MAIN_CHAT)
        time.sleep(5)
        st = self._chat_state(page)
        if st["body_len"] < 800:
            raise MuseGenerationError(
                f"not in main chat (body_len={st['body_len']})")
        return st

    def _send_once(self, worker, label, message):
        """单次发送尝试 (不含浏览器级重试)。调用方须持有 self.lock。"""
        acc = load_session_for_worker(worker, get_workers().get(worker))
        if not acc:
            raise MuseAuthError(f"account not found label={label}")
        cookies = acc.get("cookies") or {}
        expires = acc.get("cookies_exp") or {}
        # 按技师走代理: 引擎在 ensure_page 里按 account_id 调
        # proxy_resolver 取代理 (无代理返回 None = 直连); 发送串行
        # (同一把锁), 按本次派单设 resolver 是安全的。代理失败时
        # 引擎报 MuseProxyError, 不回退直连。
        proxy = get_workers().get(worker, {}).get("proxy")
        account_id = acc.get("id")
        self.eng.proxy_resolver = (
            lambda aid, _proxy=proxy, _aid=account_id:
            _proxy if aid == _aid else None)
        log.info("send worker=%s label=%s cookie_count=%d msg_len=%d proxy=%s",
                 worker, label, len(cookies), len(message),
                 (proxy or {}).get("server") if proxy else "direct")
        self.ensure_browser()
        page = self.eng.ensure_page(cookies, expires,
                                    account_id=acc.get("id"))
        self._ensure_main_chat(page)
        res = self.eng._send(message)
        time.sleep(8)
        st = self._chat_state(page)
        probe = message[:60]
        tail_all = page.js(
            "document.body ? document.body.innerText.slice(-3000) : ''")
        appeared = probe in (st["tail"] or "") or probe in tail_all
        log.info("send result=%s textarea_empty=%s msg_appeared=%s",
                 res, st["textarea_empty"], appeared)
        if res in ("clicked", "enter-sent") and st["textarea_empty"]:
            # 发完就关页面: 发送器平时不需要留对话页, 留着每页 ~15% CPU
            # 一直烧, 且切号时旧页可能关不干净而越积越多。发完即关,
            # 下次发送 ensure_page 会重新开 (发送不频繁, 重开可接受)。
            try:
                self.eng.close_current_page()
            except Exception:  # noqa: BLE001
                pass
            if appeared:
                return {"ok": True, "verified": True,
                        "detail": "sent and verified in conversation tail"}
            return {"ok": True, "verified": False,
                    "detail": "sent (textarea empty) but text not seen in tail"}
        raise MuseGenerationError(
            f"send failed res={res} textarea_empty={st['textarea_empty']}")

    def send(self, worker, message):
        """串行发送一次, 浏览器级失败时重起浏览器再试一次。"""
        cfg = get_workers().get(worker)
        if not cfg:
            return {"ok": False, "verified": False, "error": "unknown_worker",
                    "detail": f"worker {worker} not in workers config"}
        label = cfg["label"]
        t0 = time.time()
        acquired = self.lock.acquire(timeout=SEND_LOCK_TIMEOUT)
        if not acquired:
            return {"ok": False, "verified": False, "error": "busy",
                    "detail": "another send in progress (lock timeout)"}
        try:
            with self.state_lock:
                self.sends_total += 1
            self._persist_send_stats()
            try:
                out = self._send_once(worker, label, message)
            except MuseProxyError as e:
                # 代理本身坏了 (节点挂了/认证失败): 重起浏览器再试也没用,
                # 直接失败, 不重试、不回退直连 (回退会让账号 IP 乱跳)。
                err = f"MuseProxyError: {e}"[:300]
                self._set(last_error=err)
                return {"ok": False, "verified": False,
                        "error": "proxy_failed", "detail": err}
            except (MuseAuthError, MuseGenerationError) as e:
                err = f"{type(e).__name__}: {e}"[:300]
                # 浏览器级问题 (非鉴权) 才值得重起再试一次。
                if isinstance(e, MuseAuthError) or "not in main chat" in str(e):
                    self._set(last_error=err)
                    return {"ok": False, "verified": False,
                            "error": "session_expired" if isinstance(e, MuseAuthError)
                            else "not_in_main_chat",
                            "detail": err}
                log.warning("send failed (%s); restarting browser and retrying once",
                            err)
                try:
                    self.start_browser()
                except Exception as e2:  # noqa: BLE001
                    self._set(browser_up=False, last_error=f"restart failed: {e2}"[:300])
                    return {"ok": False, "verified": False,
                            "error": "browser_restart_failed",
                            "detail": f"restart failed: {e2}"[:300]}
                try:
                    out = self._send_once(worker, label, message)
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
                            "detail": f"retry failed: {type(e2).__name__}: {e2}"[:300]}
            with self.state_lock:
                self.sends_ok += 1
                self.last_send_at = time.time()
                self.last_send_worker = worker
                self.last_error = None
            self._persist_send_stats()
            out["elapsed_s"] = round(time.time() - t0, 1)
            return out
        finally:
            self.lock.release()


    # ---------- 账号登录测试 (管理后台「测试」按钮用) ----------
    def test_account(self, cookies, expires, account_id, proxy):
        """测一个账号的登录状态: 用它的 cookie 开一页、进主对话、
        确认能正常加载, 不发消息 (只读)。返回 {"ok", "error", "detail",
        "ms"}。走 MANAGER 的锁, 与 /send 串行。"""
        t0 = time.time()
        acquired = self.lock.acquire(timeout=120)
        if not acquired:
            return {"ok": False, "error": "busy",
                    "detail": "另一条发送正在进行, 请稍后再测",
                    "ms": round((time.time() - t0) * 1000)}
        try:
            self.eng.proxy_resolver = (
                lambda aid, _proxy=proxy, _aid=account_id:
                _proxy if aid == _aid else None)
            self.ensure_browser()
            page = self.eng.ensure_page(cookies, expires or {},
                                        account_id=account_id)
            try:
                self._ensure_main_chat(page)
            finally:
                try:
                    self.eng.close_current_page()
                except Exception:  # noqa: BLE001
                    pass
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
            self.lock.release()


MANAGER = BrowserManager()


class ReplyWatcher:
    """事件驱动盯对话 (2026-12-07, 替代每 30 秒扫 DOM 的轮询版)。
    按需挂 (2026-12-07): 工人页只在有任务在途 (或刚完成不久) 时
    才开; 启动时 0 页, /send 派单时 mark_needed 挂页, 宽限
    REPLIES_GRACE_S 无活动后摘页。无任务时 0 页、CPU 接近 0。
    摘页后重挂时 _catch_up (prime=False) 补读摘页期间的新气泡,
    去重靠 seen, 不丢回单。后台节流 (hidden) 已放弃: 此 Chromium
    构建拒绝 Page.setWebLifecycleState("hidden") (-32000)。

    结构: 一个独立浏览器 (与 /send 的浏览器分开, 互不干扰),
    有需要的工人各开一个隔离 BrowserContext + 对话页, 每页挂一个
    MutationObserver (监听消息列表容器 div[role=log])。
    收: observer (页内) --console.log('PMO_REPLY|...')-->
        独立 CDP 事件连接 (Runtime.consoleAPICalled, pump 循环) -->
        pending (按气泡序号归并流式更新) -->
        安静 REPLIES_QUIET_S 或被更新序号的气泡顶替 --> 队列 (持久化)。
    取: GET /replies 排空队列 (领队轮询取; 服务端平时不读 DOM)。
    补: (重)挂 observer 时补读最后 20 条气泡, 未见过的进队列
        (跳过正在生成中的最后一条, 避免半截文本; 首次运行无
        状态文件时只打基线, 不把旧历史当新回复)。
    活: 每 REPLIES_CHECK_S 读一次 window.__pmoObs 小状态 (不扫 DOM);
        死了 / 容器脱离文档 / 页面导航就重挂; 浏览器死了就重起。
    只认工人侧 (assistant 气泡, hatch-agent-bubble-bg), 不认领队
    的号主消息 (user 气泡, chat-user-bubble)。只读, 不发消息。
    去重 id = sha256(工人 label + 上一条已转发文本 + 本条文本)[:16];
    队列与已见 id 持久化到 REPLIES_STATE_FILE, 重启不丢、不重发。
    """

    def __init__(self):
        self.eng = MuseEngine(Config(
            cdp_port=WATCHER_CDP_PORT, profile_root=WATCHER_PROFILE_ROOT,
            home_dir="/svcdata", base_dir="/svcdata", login_wait=120))
        self._stop = threading.Event()
        self._threads = []
        self._browser_lock = threading.Lock()
        self._qlock = threading.Lock()
        self._state_lock = threading.Lock()
        self.queue = []          # 未取走的回复 [{worker,label,text,at,id}]
        self.started_at = time.time()
        self.browser_up = False
        self.browser_restarts = 0
        self.workers = {}
        # 对照表在容器启动时读一次 (watcher 按需挂页: 派单时 mark_needed,
        # 15 分钟宽限内无活动自动摘页; 空闲时不挂页)。
        for w, cfg in get_workers().items():
            self.workers[w] = {
                "label": cfg["label"], "page": None, "ctx": None, "ev": None,
                "attached": False, "last_event_at": None,
                "last_forward_at": None, "last_check_at": None,
                "last_error": None, "pending": {}, "last_text": "",
                "seen": set(), "primed": False,
                # 按需挂: needed=False 表示没任务在途, 循环不挂页;
                # last_activity_at = 最后一次派单/回单时间, 宽限从它起算。
                "needed": False, "last_activity_at": None,
            }
        self._primed_from_file = self._load_state()

    # ---------- 按需挂 ----------
    def mark_needed(self, w):
        """派单时标为需要: 该工人的循环会挂上对话页 (若还没挂)。
        先写时间戳再置标志, 避免循环读到 needed=True 但时间还是旧的
        (挂页要十几秒, 时间戳早已写好, 实际上不会读到旧值)。
        dict 单键读写在 GIL 下是原子的, 不用锁。
        失败的派单也会留一个宽限窗口, 无害 (宽限到了自动摘页)。"""
        ws = self.workers[w]
        ws["last_activity_at"] = time.time()
        ws["needed"] = True
        log.info("watcher worker=%s marked needed", w)

    def _touch_activity(self, w):
        """工人有动静 (收到气泡事件 / 转发一条新回复) 时刷新最后
        活动时间; 宽限从最后一次活动起算, 避免回得慢的工人被提前摘页。"""
        self.workers[w]["last_activity_at"] = time.time()

    # ---------- 状态持久化 ----------
    def _load_state(self):
        try:
            with open(REPLIES_STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
        except Exception:  # noqa: BLE001
            return False
        with self._qlock:
            self.queue = [q for q in st.get("queue", []) if isinstance(q, dict)]
        for w, ws in (st.get("workers") or {}).items():
            if w in self.workers:
                self.workers[w]["seen"] = set(
                    sorted(ws.get("seen", []))[-REPLIES_SEEN_MAX:])
                self.workers[w]["last_text"] = ws.get("last_text", "")
                self.workers[w]["primed"] = True
        return True

    def _save_state(self):
        with self._state_lock:
            st = {"workers": {}, "queue": []}
            with self._qlock:
                st["queue"] = list(self.queue)
            for w, ws in self.workers.items():
                st["workers"][w] = {
                    "seen": sorted(ws["seen"])[-REPLIES_SEEN_MAX:],
                    "last_text": ws["last_text"],
                }
            tmp = REPLIES_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, REPLIES_STATE_FILE)

    # ---------- 队列 ----------
    def _forward(self, w, text, source, prev=None):
        """一条已完成的工人回复进队列 (去重后)。
        prev: 去重 id 用的上一条文本; 缺省用上一次转发过的文本。
        补读时按列表顺序传 prev, 保证 id 与列表顺序一致。
        返回 True 表示新回复进了队列。"""
        ws = self.workers[w]
        text = (text or "").strip()
        if not text:
            return False
        text = text[:REPLIES_MAX_TEXT]
        if prev is None:
            prev = ws["last_text"]
        rid = hashlib.sha256(
            f"{ws['label']}\n{prev}\n{text}".encode("utf-8")).hexdigest()[:16]
        if rid in ws["seen"]:
            return False
        self._touch_activity(w)  # 新回复: 刷新活动时间, 宽限顺延
        with self._qlock:
            self.queue.append({
                "worker": w, "label": ws["label"], "text": text,
                "at": datetime.now(timezone.utc).isoformat(),
                "id": rid,
            })
            while len(self.queue) > REPLIES_QUEUE_MAX:
                self.queue.pop(0)
        ws["seen"].add(rid)
        if len(ws["seen"]) > REPLIES_SEEN_MAX:
            ws["seen"] = set(sorted(ws["seen"])[-REPLIES_SEEN_MAX:])
        ws["last_text"] = text
        ws["last_forward_at"] = time.time()
        self._save_state()
        log.info("reply queued worker=%s source=%s id=%s len=%d",
                 w, source, rid, len(text))
        return True

    def drain(self):
        """GET /replies 取走全部新回复 (取完清空, 已持久化)。"""
        with self._qlock:
            out = list(self.queue)
            self.queue = []
        if out:
            self._save_state()
        return out

    def peek(self):
        """只读看一眼队列, 不排空 (供探测器用; 否则探测轮询会把原文取走丢掉)。"""
        with self._qlock:
            return list(self.queue)

    def snapshot(self):
        now = time.time()
        snap = {"browser_up": self.browser_up,
                "browser_restarts": self.browser_restarts,
                "uptime_s": round(now - self.started_at, 1),
                "queued": len(self.queue), "workers": {}}
        for w, ws in self.workers.items():
            last = ws["last_activity_at"]
            detach_in = None
            if ws["needed"] and ws["attached"] and last:
                detach_in = max(0, round(REPLIES_GRACE_S - (now - last), 1))
            snap["workers"][w] = {
                "label": ws["label"], "attached": ws["attached"],
                "needed": ws["needed"], "last_activity_at": last,
                "detach_in_s": detach_in,
                "pending": len(ws["pending"]),
                "seen": len(ws["seen"]),
                "last_event_at": ws["last_event_at"],
                "last_forward_at": ws["last_forward_at"],
                "last_check_at": ws["last_check_at"],
                "last_error": ws["last_error"],
            }
        return snap

    # ---------- 浏览器 ----------
    def _cdp_ok(self):
        try:
            url = f"http://127.0.0.1:{WATCHER_CDP_PORT}/json/version"
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.status == 200
        except Exception:  # noqa: BLE001
            return False

    def _ensure_browser(self):
        """确认 watcher 浏览器活着; 死了就重起 (调用方须持有 _browser_lock)。"""
        if self.browser_up and self._cdp_ok():
            return
        log.warning("watcher browser down; (re)starting ...")
        try:
            self.eng.stop()
        except Exception:  # noqa: BLE001
            pass
        self.browser_up = False
        self.eng.start()
        self.browser_up = True
        self.browser_restarts += 1
        log.info("watcher chromium (re)started, cdp_port=%s", WATCHER_CDP_PORT)

    # ---------- 每路 setup / teardown ----------
    def _setup_worker(self, w):
        """开上下文、进主对话、挂 observer、补读、建事件连接。"""
        self._teardown_worker(w)  # 先清掉上一路的残留 (重挂/导航后)
        ws = self.workers[w]
        label = ws["label"]
        with self._browser_lock:
            self._ensure_browser()
        acc = load_session_for_worker(w, get_workers().get(w))
        if not acc:
            raise MuseAuthError(f"account not found label={label}")
        cookies = acc.get("cookies") or {}
        expires = acc.get("cookies_exp") or {}
        page = self.eng._open_page()
        ctx = self.eng.current_context_id
        ws["page"], ws["ctx"] = page, ctx
        try:
            self.eng._apply_cookies(page, cookies, expires)
            page.send("Page.navigate", {"url": "https://muse.ai/"})
            if not self.eng._wait_ws_ready(page, timeout=120):
                raise MuseGenerationError("watcher page not ready")
            MANAGER._ensure_main_chat(page)
            time.sleep(2)
            res = page.js(JS_ATTACH_OBSERVER)
            log.info("watcher worker=%s observer: %s", w, res)
            # prime 只在冷启动、无任务在途、且从未打过基线时才用。
            # 任务触发的挂接 (needed=True) 绝不用 prime: 工人可能已回,
            # 必须用 user 气泡锚点把派单后的新回复转发出来, 不能当旧历史吞掉
            # (2026-12-07 实测: 1号/2号都在 ~26 秒内回了"1", 全被 prime 吞掉)。
            prime = (not ws["needed"]) and (not ws["primed"])
            self._catch_up(w, prime=prime)
            ws["primed"] = True
            ev = self._event_conn(ctx)
            ws["ev"] = ev
            ws["attached"] = True
            ws["last_error"] = None
            ws["last_check_at"] = time.time()
            # 后台节流 (hidden) 已放弃 2026-12-07: 此 Chromium 构建拒绝
            # Page.setWebLifecycleState("hidden"), 报错 -32000
            # "Unidentified lifecycle state"。只留按需挂, 空闲 CPU
            # 已到 0.44%, 不再折腾节流。
        except Exception:
            self._teardown_worker(w)
            raise

    def _event_conn(self, ctx):
        """同一 target 的第二条 CDP 连接, 专收 console 事件。

        不能复用命令连接: CDP.send() 会丢弃收到的事件消息, 所以
        事件必须走独立 websocket (pump 循环), 命令走原连接。
        """
        res = self.eng.browser.send("Target.getTargets")
        infos = res.get("result", {}).get("targetInfos", [])
        tgt = next((t for t in infos
                    if t.get("browserContextId") == ctx
                    and t.get("type") == "page"), None)
        if not tgt:
            raise MuseGenerationError("watcher target not found")
        ev = CDP(f"ws://127.0.0.1:{WATCHER_CDP_PORT}/devtools/page/"
                 f"{tgt['targetId']}", timeout=30)
        ev.send("Runtime.enable")
        ev.send("Page.enable")
        return ev

    def _teardown_worker(self, w):
        ws = self.workers[w]
        ws["attached"] = False
        ws["pending"] = {}
        ev, page, ctx = ws["ev"], ws["page"], ws["ctx"]
        ws["ev"], ws["page"], ws["ctx"] = None, None, None
        if ev:
            try:
                ev.close()
            except Exception:  # noqa: BLE001
                pass
        if page:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        if ctx and self.browser_up:
            try:
                self.eng.browser.send("Target.disposeBrowserContext",
                                      {"browserContextId": ctx})
            except Exception:  # noqa: BLE001
                pass

    # ---------- 补读 ----------
    def _catch_up(self, w, prime):
        """(重)挂 observer 后补读当前气泡。
        prime=True (冷启动、无任务在途、从未打基线): 只打基线不进队列,
            把旧历史记为已见, 避免首跑把整段历史当新回单转发。
        prime=False (任务触发的挂接): 不打基线。用最后一条 user 气泡
            (即刚派出的任务) 作锚点: 只转发它之后的 assistant 气泡
            (派单后到的新回复); 锚点之前的 assistant 气泡记为已见
            (旧历史, 不转发)。这样工人回得比挂 observer 快 (派单后
            ~26 秒内已回) 也不会被吞掉。锚点找不到时全部打基线
            (宁可漏一条, 不把整段旧历史当新回单刷给领队)。
        生成中的最后一条 assistant 气泡不取 (半截, 等 observer 收完整版)。
        """
        ws = self.workers[w]
        raw = ws["page"].js(JS_CATCH_UP)
        try:
            d = json.loads(raw)
        except Exception:  # noqa: BLE001
            log.warning("watcher worker=%s catch-up parse failed", w)
            return
        generating = bool(d.get("generating"))
        items = d.get("items")
        if items is None:
            # 旧版 JS (只有 texts, 无 role): 退回旧逻辑, 靠 seen 去重。
            texts = [t for t in (d.get("texts") or []) if t]
            if generating and texts:
                texts = texts[:-1]
            queued = 0
            prev = ws["last_text"]
            for text in texts:
                if prime:
                    rid = hashlib.sha256(
                        f"{ws['label']}\n{prev}\n{text[:REPLIES_MAX_TEXT]}"
                        .encode("utf-8")).hexdigest()[:16]
                    ws["seen"].add(rid)
                else:
                    if self._forward(w, text, source="catch-up", prev=prev):
                        queued += 1
                prev = text[:REPLIES_MAX_TEXT]
            if prime:
                ws["last_text"] = texts[-1][:REPLIES_MAX_TEXT] if texts else ws["last_text"]
                self._save_state()
            log.info("watcher worker=%s catch-up prime=%s queued=%d total=%d (legacy)",
                     w, prime, queued, len(texts))
            return
        # 新版 items: 按 DOM 顺序, 带 role。
        items = [it for it in items if isinstance(it, dict)
                 and (it.get("text") or "").strip()]
        # 生成中: 去掉最后一条 assistant 气泡 (半截, 等 observer 收完整版)。
        if generating:
            for i in range(len(items) - 1, -1, -1):
                if items[i].get("role") == "assistant":
                    items = items[:i] + items[i + 1:]
                    break
        # 锚点: 最后一条 user 气泡 (即刚派出的任务)。
        anchor = -1
        for i in range(len(items) - 1, -1, -1):
            if items[i].get("role") == "user":
                anchor = i
                break
        # 新回复 = prime=False 且锚点之后 (idx > anchor) 的 assistant 气泡。
        # prime=True 或锚点找不到 (anchor==-1) 时, 全部当旧历史打基线。
        queued = 0
        prev = ws["last_text"]
        last_asst = None
        for idx, it in enumerate(items):
            if it.get("role") != "assistant":
                continue
            text = (it.get("text") or "").strip()[:REPLIES_MAX_TEXT]
            if not text:
                continue
            last_asst = text
            is_new = (not prime) and anchor >= 0 and idx > anchor
            if is_new:
                if self._forward(w, text, source="catch-up", prev=prev):
                    queued += 1
            else:
                rid = hashlib.sha256(
                    f"{ws['label']}\n{prev}\n{text}".encode("utf-8")).hexdigest()[:16]
                ws["seen"].add(rid)
            prev = text
        if last_asst:
            ws["last_text"] = last_asst
        self._save_state()
        log.info("watcher worker=%s catch-up prime=%s anchor=%d queued=%d total=%d",
                 w, prime, anchor, queued, len(items))

    # ---------- 事件处理 ----------
    def _on_event(self, w, ev):
        ws = self.workers[w]
        if ev.get("method") == "Page.frameNavigated":
            ws["last_error"] = "page navigated; observer stale"
            ws["attached"] = False
            return
        if ev.get("method") != "Runtime.consoleAPICalled":
            return
        for arg in ev.get("params", {}).get("args", []):
            val = arg.get("value", "")
            if isinstance(val, str) and val.startswith(REPLIES_EVENT_PREFIX):
                try:
                    d = json.loads(val[len(REPLIES_EVENT_PREFIX):])
                except Exception:  # noqa: BLE001
                    continue
                text = (d.get("text") or "").strip()
                if not text:
                    continue
                key = d.get("key")
                ws["pending"][key] = {
                    "text": text, "updated": time.time(),
                    "generating": bool(d.get("generating")),
                }
                ws["last_event_at"] = time.time()
                self._touch_activity(w)  # 工人在回消息: 刷新活动时间

    def _flush_pending(self, w):
        """安静满 5 秒, 或被更新序号气泡顶替的气泡, 转发。"""
        ws = self.workers[w]
        if not ws["pending"]:
            return
        now = time.time()
        keys = sorted(ws["pending"].keys(), key=lambda k: (k is None, k))
        newest = keys[-1]
        for k in list(keys):
            p = ws["pending"].get(k)
            if not p:
                continue
            if k != newest or now - p["updated"] >= REPLIES_QUIET_S:
                del ws["pending"][k]
                self._forward(w, p["text"], source="observer")

    # ---------- 存活检查 ----------
    def _liveness_check(self, w):
        # 工人回消息流式输出时页面正忙, 单次 js() 可能超时/失败; 连失败
        # 3 次才认定 observer 真死了 (避免一次抖动就拆路重建、反复开新
        # renderer)。重试之间等 2 秒, 让页面喘口气。
        ws = self.workers[w]
        last_err = None
        for _ in range(3):
            try:
                raw = ws["page"].js(JS_OBSERVER_STATUS)
                ws["last_check_at"] = time.time()
                d = json.loads(raw)
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(2)
                continue
            if d.get("alive") and d.get("scopeConnected", True):
                return
            last_err = MuseGenerationError(
                f"observer dead (alive={d.get('alive')} "
                f"scopeConnected={d.get('scopeConnected')})")
            time.sleep(2)
        raise MuseGenerationError(
            f"observer status unreadable/dead after 3 tries: {last_err}")

    # ---------- 每路主循环 ----------
    def _worker_loop(self, w):
        ws = self.workers[w]
        backoff = 5.0
        while not self._stop.is_set():
            try:
                if not ws["needed"]:
                    # 没任务在途、也没最近活动: 不挂页, 停在这等派单
                    # (mark_needed)。watcher 浏览器也不起,
                    # 等需要时 _setup_worker 里的 _ensure_browser 再起。
                    self._stop.wait(2.0)
                    continue
                if not ws["attached"]:
                    self._setup_worker(w)
                    backoff = 5.0
                # 宽限: 自最后一次活动 (派单/回单) 起超过宽限仍无动静,
                # 摘页, 回到不挂页状态。下次派单 mark_needed 会重新挂,
                # 重挂时 _catch_up 会补读摘页期间的新气泡, 不丢回单。
                last = ws["last_activity_at"] or 0
                if time.time() - last >= REPLIES_GRACE_S:
                    log.info("watcher worker=%s idle %.0fs > grace %.0fs; "
                             "detaching", w, time.time() - last,
                             REPLIES_GRACE_S)
                    self._teardown_worker(w)
                    ws["needed"] = False
                    continue
                ev = ws["ev"]
                if ev is None:
                    raise MuseGenerationError("no event connection")
                ev.pump(2.0, on_event=lambda e, _w=w: self._on_event(_w, e))
                self._flush_pending(w)
                if time.time() - (ws["last_check_at"] or 0) >= REPLIES_CHECK_S:
                    self._liveness_check(w)
            except Exception as e:  # noqa: BLE001
                ws["last_error"] = f"{type(e).__name__}: {e}"[:200]
                log.warning("watcher worker=%s error: %s; retry in %.0fs",
                            w, ws["last_error"], backoff)
                self._teardown_worker(w)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)
        self._teardown_worker(w)

    # ---------- 启停 ----------
    def start(self):
        log.info("reply watcher starting (primed_from_file=%s)",
                 self._primed_from_file)
        for w in self.workers:
            t = threading.Thread(target=self._worker_loop, args=(w,),
                                 daemon=True, name=f"watch-{w}")
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=10)
        try:
            self.eng.stop()
        except Exception:  # noqa: BLE001
            pass
        self.browser_up = False
        log.info("reply watcher stopped")


WATCHER = ReplyWatcher()


class ReportStore:
    """工人推回单的轻量队列 (POST /report 进, GET /reports 取)。
    与 ReplyWatcher 的队列同款语义: peek 只读不排空, drain 取走清空;
    id = sha256(worker label + code + result)[:16] 去重; 队列与已见 id
    持久化到 REPORTS_STATE_FILE, 重启不丢、不重发。
    注意: _save_state() 自己拿锁, 调用方 (add/drain) 不要在持
    _lock 时调它, 否则 threading.Lock 不可重入会死锁。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.queue = []
        self.seen = set()
        self._load_state()

    def _load_state(self):
        try:
            with open(REPORTS_STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
        except Exception:  # noqa: BLE001
            return
        with self._lock:
            self.queue = [q for q in st.get("queue", []) if isinstance(q, dict)]
            self.seen = set(sorted(st.get("seen", []))[-REPORTS_SEEN_MAX:])

    def _save_state(self):
        with self._state_lock:
            with self._lock:
                st = {"queue": list(self.queue),
                      "seen": sorted(self.seen)[-REPORTS_SEEN_MAX:]}
            tmp = REPORTS_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, REPORTS_STATE_FILE)

    def add(self, label, code, result, filename=None):
        """进一条回单。重复 (同 worker + code + result) 只记一次,
        返回 (id, is_new)。"""
        rid = hashlib.sha256(
            f"{label}\n{code}\n{result}".encode("utf-8")).hexdigest()[:16]
        with self._lock:
            if rid in self.seen:
                return rid, False
            self.queue.append({
                "worker": label, "code": code, "result": result,
                "file": filename or "",
                "at": datetime.now(timezone.utc).isoformat(),
                "id": rid,
            })
            while len(self.queue) > REPORTS_QUEUE_MAX:
                self.queue.pop(0)
            self.seen.add(rid)
            if len(self.seen) > REPORTS_SEEN_MAX:
                self.seen = set(sorted(self.seen)[-REPORTS_SEEN_MAX:])
        self._save_state()
        log.info("report queued worker=%s code=%s id=%s", label, code, rid)
        return rid, True

    def drain(self):
        """GET /reports 取走全部新回单 (取完清空, 已持久化)。"""
        with self._lock:
            out = list(self.queue)
            self.queue = []
        if out:
            self._save_state()
        return out

    def peek(self):
        """只读看一眼队列, 不排空 (供探测器用)。"""
        with self._lock:
            return list(self.queue)

    def queued_count(self):
        with self._lock:
            return len(self.queue)


REPORTS = ReportStore()

# ---- 在途任务 (供后台算"工作中"状态) ----
# 派单成功后该技师在途 +1, 回单到达后 -1 (只对新回单减, 重复回单不减)。
# 状态由系统自动算, 不让手动改: 在途有单=工作中, 没单且能联系上=待命,
# 联系不上(session 缺失)=离线。账本在领队 VM 上, sender 这里用在途数
# 近似账本的未结单数; 重派到别人名下时, 原技师的在途数要等他回单才清,
# 超过 2 小时没动静的在途不计入 (视为已过期), 避免一直显示工作中。
# 注意: 在途状态只在内存里, sender 重启后清零, 下次派单重建。
_IN_FLIGHT = {}  # {worker_id: {"count": int, "last_sent_at": float}}
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_STALE_S = 2 * 3600


def _mark_task_sent(worker_id):
    with _IN_FLIGHT_LOCK:
        e = _IN_FLIGHT.setdefault(worker_id, {"count": 0, "last_sent_at": 0})
        e["count"] += 1
        e["last_sent_at"] = time.time()


def _mark_task_reported(label):
    """按回单的 worker 标签找技师, 在途 -1 (不低于 0)。
    标签对不上任何技师时不做事。"""
    wid = None
    for k, cfg in get_workers().items():
        if cfg.get("label") == label:
            wid = k
            break
    if wid is None:
        return
    with _IN_FLIGHT_LOCK:
        e = _IN_FLIGHT.get(wid)
        if e and e["count"] > 0:
            e["count"] -= 1


def get_in_flight():
    """当前各技师的在途任务数 {wid: count} (后台算状态用)。
    只算最近 2 小时内派出的, 更早的视为已过期。"""
    now = time.time()
    out = {}
    with _IN_FLIGHT_LOCK:
        for wid, e in _IN_FLIGHT.items():
            if e["count"] > 0 and now - e["last_sent_at"] <= _IN_FLIGHT_STALE_S:
                out[wid] = e["count"]
    return out


# ---- HTTP API (FastAPI; 与 muse2api 同镜像, fastapi/uvicorn 已装) ----
from fastapi import FastAPI, Header, HTTPException, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

app = FastAPI(title="pmo-owner-dispatch", version="2.3")


def _check_auth(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    key = get_send_key()
    if not key:
        raise HTTPException(status_code=401, detail="send key not configured")
    if not secrets.compare_digest(authorization[7:], key):
        raise HTTPException(status_code=401, detail="bad bearer token")


def _check_upload_auth(authorization: str | None, label: str | None = None):
    """上传/回单鉴权: 全局 PMO_UPLOAD_KEY 能用; workers.json 里某个
    技师自己的 upload_key 也能用 (label 是请求体里的 worker 标签,
    仅向后兼容, 后台不再生成单个 key)。全局 key 与所有技师 key
    都没配时才报 503。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[7:]
    if UPLOAD_KEY and secrets.compare_digest(token, UPLOAD_KEY):
        return
    if label:
        for cfg in get_workers().values():
            if cfg["label"] == label:
                uk = cfg.get("upload_key") or ""
                if uk and secrets.compare_digest(token, uk):
                    return
    if not UPLOAD_KEY and not any(
            c.get("upload_key") for c in get_workers().values()):
        raise HTTPException(status_code=503, detail="upload not configured")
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
    return {"service": "pmo-owner-dispatch", "version": "2.3",
            "endpoints": ["/send", "/upload", "/report", "/replies",
                          "/reports", "/config/workers", "/health",
                          "/admin"]}


@app.get("/health")
def health():
    snap = MANAGER.snapshot()
    presence = list_session_presence()
    workers = []
    if isinstance(presence, dict) and "error" not in presence:
        for w, cfg in get_workers().items():
            p = presence.get(w, {})
            proxy = cfg.get("proxy")
            workers.append({"worker": w, "label": cfg["label"],
                            "proxy": proxy.get("server") if proxy else None,
                            "session_present": bool(p.get("present")),
                            "session_enabled": bool(p.get("enabled"))})
    if snap["browser_up"]:
        status = "ok"
    elif snap["browser_started_at"] is None and snap["browser_restarts"] == 0:
        status = "starting"
    else:
        status = "down"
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
        "upload": {"configured": bool(UPLOAD_KEY),
                   "deliveries_dir": DELIVERIES_DIR,
                   "deliveries_host_dir": DELIVERIES_HOST_DIR},
        "reports": {"queued": REPORTS.queued_count()},
        "watchers": WATCHER.snapshot(),
    }


@app.post("/upload")
def upload(body: dict, authorization: str | None = Header(default=None)):
    """工人交文件: {"worker": "<label>", "filename": "...",
    "content_base64": "..."} -> {"ok": true, "path": 宿主机绝对路径}。
    只要文件口, 不要任务 ID、不要回单逻辑、不要底账。"""
    label = body.get("worker", "")
    _check_upload_auth(authorization, label)
    if label not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")
    filename = _safe_filename(body.get("filename", ""))
    if not filename:
        raise HTTPException(status_code=400, detail="bad filename")
    content_b64 = body.get("content_base64", "")
    if not isinstance(content_b64, str) or not content_b64:
        raise HTTPException(status_code=400, detail="content_base64 required")
    try:
        data = base64.b64decode(content_b64, validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="bad base64")
    dest_dir = os.path.join(DELIVERIES_DIR, label)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, filename)
        tmp = dest + f".tmp-{os.getpid()}-{threading.get_ident()}"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except Exception as e:  # noqa: BLE001
        log.error("upload failed worker=%s file=%s: %s", label, filename, e)
        raise HTTPException(status_code=500, detail="write failed")
    host_path = f"{DELIVERIES_HOST_DIR}/{label}/{filename}"
    log.info("upload ok worker=%s file=%s size=%d", label, filename, len(data))
    return {"ok": True, "path": host_path}


@app.get("/replies")
def replies(authorization: str | None = Header(default=None),
            peek: bool = False):
    """领队取工人新回复。服务端收回复是事件驱动的
    (MutationObserver -> CDP console 事件 -> 队列), 本口只是取,
    平时不读 DOM。空列表表示暂无新回复, 不是口坏了;
    各路存活与最后转发时间见 watchers (也在 /health 里)。
    默认排空队列 (领队处理时取走); ?peek=1 只读不排空,
    供探测器轮询用——否则探测会把原文取走, 领队再取就没了,
    同一工人连发两条时前一条原文永久丢失。"""
    _check_auth(authorization)
    out = WATCHER.peek() if peek else WATCHER.drain()
    return {"replies": out,
            "watchers": WATCHER.snapshot()["workers"]}


@app.post("/onboard")
def onboard(body: dict):
    """技师凭一次性入编口令取上传 key: {"token": "<口令>"}
    -> {"ok": true, "upload_key": "<key>", "worker": "<label>"}。
    口令 10 分钟有效、用一次作废 (核销后立即失效)。不用 Bearer 鉴权,
    口令本身就是凭证 (高熵、一次性、短有效期)。key 只返回一次,
    技师拿到就存进 ~/.musehub/upload-key.txt (600 权限), 不要发聊天。
    口令本身不记日志; 失败时统一报 invalid or expired, 不区分原因。"""
    token = body.get("token", "")
    rec = _redeem_onboard_token(token)
    if not rec:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    key = _load_upload_key()
    if not key:
        raise HTTPException(status_code=503, detail="upload key not configured")
    log.info("onboard token redeemed for worker %s", rec.get("label"))
    return {"ok": True, "upload_key": key, "worker": rec.get("label")}


@app.post("/report")
def report(body: dict, authorization: str | None = Header(default=None)):
    """工人推回单: {"worker": "<label>", "code": "<暗号>",
    "result": "<简短结果>", "file": "<文件名>" (可选)}
    -> {"ok": true, "id": "<report id>", "duplicate": false}。
    鉴权与 /upload 同 key (PMO_UPLOAD_KEY, 工人已有, 不新发 key)。
    code 是派单里给的暗号, 领队凭它对账; 同一 (worker, code, result)
    重复推只记一次 (id 去重, duplicate=true)。
    只要回单口, 不要任务 ID、不要底账。"""
    label = body.get("worker", "")
    _check_upload_auth(authorization, label)
    if label not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")
    code = body.get("code", "")
    if not isinstance(code, str) or not code.strip():
        raise HTTPException(status_code=400, detail="code required")
    code = code.strip()[:REPORTS_MAX_CODE]
    result = body.get("result", "")
    if not isinstance(result, str) or not result.strip():
        raise HTTPException(status_code=400, detail="result required")
    result = result.strip()[:REPORTS_MAX_RESULT]
    filename = body.get("file", "")
    if filename:
        filename = _safe_filename(filename)
        if not filename:
            raise HTTPException(status_code=400, detail="bad file name")
    rid, is_new = REPORTS.add(label, code, result, filename or None)
    if is_new:
        _mark_task_reported(label)  # 新回单才减在途, 重复回单不减
    return {"ok": True, "id": rid, "duplicate": not is_new}


@app.get("/reports")
def reports(authorization: str | None = Header(default=None),
            peek: bool = False):
    """领队取工人推回的回单。默认排空队列 (领队处理时取走);
    ?peek=1 只读不排空, 供探测器轮询用 (与 /replies 同款语义,
    否则探测会把回单取走, 领队再取就没了)。"""
    _check_auth(authorization)
    out = REPORTS.peek() if peek else REPORTS.drain()
    return {"reports": out}


def _public_worker(wid, cfg, tests=None):
    """返回给领队的单个技师配置 (含档案字段 + 最近一次代理测试结果)。
    只返回与当前生效代理相符的测试结果 (测的是别的代理时不显示)。
    account_id 也返回 (不是机密, 面板/后台 round-trip 时靠它保住
    技师与账号的关联); upload_key 绝不在此返回 (只走管理后台的
    打码显示与复制接口)。"""
    if tests is None:
        tests = _load_proxy_tests()
    test = tests.get(wid)
    eff_server = ((cfg.get("proxy") or {}).get("server")
                  if isinstance(cfg.get("proxy"), dict) else None) or "direct"
    if test is not None and test.get("proxy") != eff_server:
        test = None
    return {"id": wid, "label": cfg["label"], "proxy": cfg["proxy"],
            "proxy_test": test, "account_id": cfg.get("account_id") or "",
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
        # account_id / upload_key 不在旧接口的 payload 里时, 从现存配置
        # 里保留 (面板 round-trip 不会把它们洗掉); payload 里给了就用给的。
        existing = get_workers().get(wid, {})
        aid = it.get("account_id")
        uk = it.get("upload_key")
        workers[wid] = {"label": label, "proxy": proxy, **profile,
                        "account_id": aid if isinstance(aid, str) and aid
                        else existing.get("account_id", ""),
                        "upload_key": uk if isinstance(uk, str) and uk
                        else existing.get("upload_key", "")}
    save_workers_config(workers)
    # 代理换了, 针对旧代理的测试结果作废; 但若存的测试结果正是针对
    # 新代理测的 (面板保存前先点了测试), 保留它, 快照区直接显示。
    tests = _load_proxy_tests()
    stale = []
    for wid, cfg in workers.items():
        if wid not in tests:
            continue
        new_server = ((cfg.get("proxy") or {}).get("server")
                      if isinstance(cfg.get("proxy"), dict) else None) or "direct"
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
    鉴权用 PMO_SEND_KEY。入参 {"worker": "88" (可选),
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


@app.post("/send")
def send(body: dict, authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    message = body.get("message", "")
    if worker not in get_workers():
        raise HTTPException(status_code=400,
                            detail="worker must be one of 88, 1, 2")
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=400, detail="message must be non-empty text")
    message = message.strip()
    if len(message) > MAX_MESSAGE_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"message too long (max {MAX_MESSAGE_LEN} chars)")
    # 观察器已撤 (2026-12-08): WATCHER_ENABLED=False, 这里不再挂页。
    # watch 参数保留兼容, 但总开关关着时不起作用。回单只走 POST /report;
    # 文件类单子传完后由常驻脚本再推一条“已传完”回单, 领队凭回单取文件。
    if WATCHER_ENABLED and body.get("watch"):
        WATCHER.mark_needed(worker)
    out = MANAGER.send(worker, message)
    if out.get("ok"):
        _mark_task_sent(worker)  # 派单成功, 该技师在途 +1 (后台算"工作中")
        return JSONResponse({"ok": True, "verified": out.get("verified", False),
                             "worker": worker,
                             "label": get_workers()[worker]["label"],
                             "detail": out.get("detail", ""),
                             "elapsed_s": out.get("elapsed_s")})
    err = out.get("error", "send_failed")
    status = 502 if err in ("session_expired", "send_failed",
                            "browser_restart_failed", "proxy_failed") else 503
    if err == "not_in_main_chat":
        status = 502
    return JSONResponse({"ok": False, "verified": False, "worker": worker,
                         "label": get_workers()[worker]["label"], "error": err,
                         "detail": out.get("detail", "")},
                        status_code=status)


@app.on_event("startup")
async def startup():
    MANAGER.start_background()
    if WATCHER_ENABLED:
        WATCHER.start()
    log.info("pmo-owner-dispatch starting; browser boot in background")


@app.on_event("shutdown")
async def shutdown():
    if WATCHER_ENABLED:
        WATCHER.stop()
    MANAGER.stop()
    log.info("pmo-owner-dispatch stopped")


# --- musehub 自带管理后台 (/admin, 见 admin.py) ---
# 后台是 sender 服务的一部分 (同进程、同端口 18611, 不另起容器、
# 不动 muse2api)。注册失败不影响派单主流程 (只记错误日志),
# 避免后台 bug 拖垮 sender。
try:
    from admin import register_admin
    register_admin(app, globals())
except Exception as e:  # noqa: BLE001
    log.error("admin backend failed to register: %s", e)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
