#!/usr/bin/env python3
"""PMO 号主口吻派单常驻服务 (owner-voice dispatch service).

背景: 中转站派单会被工人 Muse 的平台安全检查拦, 因为任务是中转站
文件、属于外部指令; 但号主本人在工人自己对话里亲口说的指令是可信
来源, 不会被拦。本服务拿工人自己的会话起无头浏览器, 打开该工人
账号的 muse.ai, 在与号主的主对话里打字发送, 消息以号主本人身份
出现在工人对话里。浏览器引擎是自带的 pw_engine.py (Playwright)，
每个技师一个 Chromium profile，不依赖 muse2api。

关键定位 (2026-12-07 实测):
- 主号 ('muse') 的 muse.ai 侧边栏里没有工人对话; 每个工人都有自己
  独立的 muse.ai 会话 (独立账号、独立 Chrome 窗口)。
- 所以发给某工人, 必须用该工人自己的会话 (该技师 profile 里的登录态),
  打开 https://muse.ai/ (首页即最近对话 = 与号主的主对话),
  再打字发送。消息在工人侧显示为 User message。

与一次性脚本 (send_owner_message.py) 的区别: 本服务常驻 FastAPI,
每次派单起一个带该技师 profile 的 Chromium, 用完即关; 发送串行
加锁, 一次只发一条; 发完校验输入框已空且消息已出现在对话里。
浏览器起不来或会话失效时返回明确错误 (不静默重试到别的号)。

接口 (调用方 = PMO leader):
  POST /send   {"worker": "88"|"1"|"2", "message": "..."}
               Header: Authorization: Bearer <PMO_SEND_KEY>
               返回 {"ok", "verified", "worker", "label", "detail"}
  POST /wake   {"worker": "88"|"1"|"2"|...} (自动唤醒用, 不发消息)
               Header: Authorization: Bearer <PMO_SEND_KEY>
               只唤醒该技师的云端 VM (HTTP 续签 + /api/hatch/vm/wake),
               不开对话页、不发可见消息、不动账本、不计派单; 同一技师
               5 分钟内只唤一次, 冻结名单 (PMO_FROZEN_WORKERS) 中的技师拒绝。返回 {"ok", "wake_ok",
               "wake_requested", "status", "detail", "ms"}
  POST /upload {"worker": "<label>", "filename": "...", "content_base64": "..."}
               Header: Authorization: Bearer <技师专属 upload key>
               工人交文件用; 落盘到 /vol1/1000/muse/<label>/, 返回绝对路径
  POST /upload-bin-init {"worker", "filename", "upload_id", "size", "sha256"}
  POST /upload-bin-chunk?worker=&upload_id=&offset=
               Header: X-Chunk-Sha256, body 原始字节 (上限 8MiB)
  POST /upload-bin-status {"worker", "upload_id"}
  POST /upload-bin-complete {"worker", "filename", "upload_id", "size", "sha256"}
               二进制并行分片 + 断点续传 (intervals 为 [start, end)
               半开区间); 旧 base64 /upload、/upload-chunk、
               /upload-complete 保留兼容。
  GET  /download?worker=<label>&filename=<name>
               Header: Authorization: Bearer <技师专属 upload key>
               工人取文件用 (拼片、跨技师取素材); 只读 /vol1/1000/muse/<label>/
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
  POST /report {"worker": "<label>", "code": "<参考值>" (可选),
               "result": "<简短结果>", "file": "<文件名>" (可选)}
               Header: Authorization: Bearer <技师专属 upload key> (与 /upload 同 key)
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
               默认排空, ?peek=1 只读不排空,
               ?archive=1 只读返回已排空归档供恢复丢失的响应)
               Header: Authorization: Bearer <PMO_SEND_KEY>
               返回 {"reports": [{"worker", "code", "result", "file",
                                  "at", "id"}]}
  POST /leader/bootstrap {"token": "<领队一次性口令>"}
               领队兑换配置: 发送 key + 配置包 (leader/ 打包, SHA256)
               + 脱敏名册; 口令哈希存储、绑定领队账号、单次、30 分钟
  POST /leader/confirm   Bearer <PMO_SEND_KEY> 领队装完确认/回报失败
  GET  /leader/package   Bearer <PMO_SEND_KEY> 下载领队配置包 zip
  GET  /leader/download  Bearer <PMO_SEND_KEY> 领队只读取交付文件
  GET  /leader/files     Bearer <PMO_SEND_KEY> 领队列交付目录
  GET  /health 服务与浏览器状态 (无需鉴权, 不含任何机密)
  GET  /      服务信息

部署: NAS Dockge 常驻容器, 自带镜像 (Python + Playwright + Chromium),
端口 18611。不依赖 muse2api：浏览器引擎是 pw_engine.py (Playwright)，
每个技师一个 Chromium profile（/svcdata/profiles/<worker-id>/），
登录态存在 profile 里；账号只登记在 /svcdata/accounts.json（id/label/
profile，不含 cookie）。发送前先 HTTP 续签会话 + 唤醒 VM。
中转站 (relay, 18700) 已于 2026-12-07 停用: start.sh 不再起它,
relay.db 与 relay 代码保留在磁盘上归档, 本服务不再依赖中转站。
绝不打印 cookie 值、绝不记录消息全文。
"""
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote_to_bytes, urlparse

from mh_proxy import normalize_server, split_proxy_url
from pw_engine import (
    MuseAuthError, MuseGenerationError, MuseProxyError,
    MuseSessionUnavailable, PlaywrightSender)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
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
# (PUBLIC_API_PORT, 默认 18612, 0=禁用) 只挂白名单 API, 供 Lucky
# 把公网 HTTPS 请求转发进来。两个 app 同进程、共享同一套 handler
# 与状态, 区别只在路由集合 + 公网守卫中间件 (见文件末尾)。
# 访问模式只保留 direct 公网连接 (2026-12-15 DBOND 定版撤掉
# Tailscale 线): 对外地址用 public_url (https), 不用任何隧道代理。
# access.json 只存 public_url; 旧文件里的 mode 字段忽略。
MIN_KEY_LEN = 32
PUBLIC_API_PORT = _env_int("PMO_PUBLIC_API_PORT", 18612, minimum=0)
ACCESS_FILE = os.environ.get("PMO_ACCESS_FILE", "/svcdata/access.json")
ACCESS_MODES = ("direct",)
# 单文件总量配额 (/upload 解码后 / 分片拼装后 / 二进制分片声明
# size), 默认 16GiB (2026-12-15 DBOND 批准大文件直连 NAS),
# 环境变量 PMO_MAX_FILE_BYTES 仍可调。
MAX_FILE_BYTES = _env_int("PMO_MAX_FILE_BYTES", 16 * 1024 * 1024 * 1024,
                          minimum=1)


def _valid_key(k):
    """key 是否达到最小长度 (短 key 视为未配置, 不认)。"""
    return isinstance(k, str) and len(k) >= MIN_KEY_LEN


def _validate_public_url(public_url, mode):
    """校验对外地址并返回归一化值 (去尾斜杠); 不合法抛 ValueError。
    必须 https (localhost/127.0.0.1/::1 允许 http, 供本地测);
    拒绝带账号密码/片段的地址 (凭据不该进配置与安装单)。"""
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
    不走隧道代理)。安装单/bootstrap/onboard 共用此口径。"""
    cfg = get_access_config()
    return {"mode": "direct", "url": cfg["public_url"], "proxy": "",
            "public_url": cfg["public_url"]}


# --- 发送 key (PMO_SEND_KEY): 文件是唯一事实来源 ---
# 解析: /svcdata/send-key.txt 有值就用它; 没有则用环境变量 PMO_SEND_KEY
# 落盘; 再没有则自动生成并落盘 (600 权限)。容器第一次启动没有 key
# 文件时自动生成, 领队直接从 NAS 上的 send-key.txt 读 (SSH 读文件),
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
# (Playwright 按上下文设代理，代理失败报 MuseProxyError，不回退直连)。
# 缺文件/坏文件/空配置时回退到下面的写死默认值, 现有派单不受影响。
# 配置每次使用时重新读文件, 面板改完立即生效, 不用重启容器。
# 注意: 代理密码存在 workers.json 里 (NAS 私有卷, 写时 600 权限)。
DEFAULT_WORKERS = {
    "88": {"label": "88号技师", "proxy": None, "upload_key": "",
           "upload_key_hash": "",
           "personality": "", "position": "", "responsibilities": "",
           "status": "待命", "notes": ""},
    "1": {"label": "1号技师", "proxy": None, "upload_key": "",
          "upload_key_hash": "",
          "personality": "", "position": "", "responsibilities": "",
          "status": "待命", "notes": ""},
    "2": {"label": "2号技师", "proxy": None, "upload_key": "",
          "upload_key_hash": "",
          "personality": "", "position": "", "responsibilities": "",
          "status": "待命", "notes": ""},
}
# 上传 key (直连硬化后): 每技师独立专属 key 是公网监听上唯一认的
# 上传凭据, workers.json 只存其 SHA-256 哈希 (upload_key_hash),
# 明文只在签发/兑换时返回一次。旧 upload_key 明文字段保留兼容读
# (存量技师不断), 签发新 key 时清掉。旧全局上传 key 已于
# 2026-12-15 作废: 内网与公网都不再认, 只认每技师专属 key。
# 哈希与明文绝不返回给领队
# (_public_worker 只给 has_upload_key 布尔)。
_WORKERS_LOCK = threading.RLock()
_UPLOAD_KEY_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _new_upload_key():
    return "up_" + secrets.token_urlsafe(32)


def _hash_upload_key(key):
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()


def _norm_upload_key_hash(raw):
    """upload_key_hash 归一化: 只认 64 位小写 hex, 其它视为无。"""
    if isinstance(raw, str):
        h = raw.strip().lower()
        if _UPLOAD_KEY_HASH_RE.match(h):
            return h
    return ""


def issue_worker_upload_key(wid):
    """给某技师签发新的专属上传 key: 只存哈希、清旧明文字段,
    返回明文一次 (调用方转交后不再可查)。技师不存在返回 None。
    旧专属 key (哈希/明文) 随即失效。"""
    with _WORKERS_LOCK:
        workers = get_workers()
        if wid not in workers:
            return None
        k = _new_upload_key()
        workers[wid]["upload_key_hash"] = _hash_upload_key(k)
        workers[wid]["upload_key"] = ""
        save_workers_config(workers)
        return k


def rotate_worker_upload_key(wid):
    """轮换一个技师的专属上传 key (与签发同义: 生成新 key、
    只存哈希、清旧明文、返回明文一次)。其他技师不受影响;
    技师不存在返回 None。"""
    return issue_worker_upload_key(wid)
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
                    "upload_key_hash": _norm_upload_key_hash(
                        it.get("upload_key_hash")),
                    "account_id": aid if isinstance(aid, str) else "",
                    "installed": bool(it.get("installed")),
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
    凭据保全: 调用方没带 upload_key_hash 时从现存文件保留
    (面板/后台 round-trip 不会把专属 key 洗掉); 调用方带了新
    哈希 (签发/轮换) 时以新哈希为准且不复活旧明文。明文
    upload_key 只在兼容期有值时写, 哈希有值时写哈希。"""
    with _WORKERS_LOCK:
        existing = _existing_worker_secrets()
        items = []
        for wid, v in workers.items():
            it = {"id": wid, "label": v["label"], "proxy": v["proxy"],
                  "account_id": v.get("account_id") or "",
                  **_normalize_profile(v)}
            new_hash = _norm_upload_key_hash(v.get("upload_key_hash"))
            old_hash, old_plain = existing.get(wid, ("", ""))
            final_hash = new_hash or old_hash
            if new_hash:
                # 签发/轮换: 明文以调用方给的为准 (签发时为空,
                # 即清掉旧明文, 绝不从旧文件复活)。
                final_plain = v.get("upload_key") or ""
            else:
                final_plain = v.get("upload_key") or old_plain
            if final_hash:
                it["upload_key_hash"] = final_hash
            if final_plain:
                it["upload_key"] = final_plain
            if v.get("installed"):
                it["installed"] = True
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
# 自动唤醒服务端护栏：同一技师两次唤醒至少间隔 5 分钟（领队侧另有
# 30 分钟限流；这里是底线，防止误调或循环调用反复起浏览器）。
WAKE_MIN_INTERVAL_S = 300.0
WATCHDOG_INTERVAL = 30.0


def _frozen_workers():
    """冻结名单 (拒绝自动唤醒的技师 id 集合): 环境变量
    PMO_FROZEN_WORKERS 逗号分隔; 默认空 = 无人冻结。
    需要冻结某位技师时在 compose 里显式写 PMO_FROZEN_WORKERS=<技师id>（逗号分隔多位）。"""
    raw = os.environ.get("PMO_FROZEN_WORKERS", "")
    return {w.strip() for w in raw.split(",") if w.strip()}

# --- /upload (工人交文件) ---
# 容器内交付目录 (compose volumes 映射到宿主机); 上传返回相对路径
# <label>/<filename>, 不暴露宿主机真实路径, 不需要 DELIVERIES_HOST_DIR。
DELIVERIES_DIR = os.environ.get("DELIVERIES_DIR", "/deliveries")
# 旧全局上传 key 已作废 (2026-12-15): 不再加载任何全局 key,
# /report /upload 等只认每技师专属 key (哈希/旧明文兼容读)。

# --- 一次性入编口令 (技师取上传 key 用) ---
# 新入编技师没有上传 key, key 不能发聊天。后台生成一个一次性口令
# (10 分钟有效、用一次作废), 领队把口令 (不是 key) 发在安装单里,
# 技师凭口令 POST /onboard 取一次 key, 存进自己那个只有自己能读的
# 文件里, 口令随即作废。口令进聊天没事, key 不进聊天。
ONBOARD_TOKENS_FILE = os.environ.get("PMO_ONBOARD_TOKENS_FILE",
                                     "/svcdata/onboard-tokens.json")
ONBOARD_TOKEN_TTL_S = 600  # 10 分钟
# RLock: /onboard 兑换时要整段持锁 (校验+核销+发专属 key 原子化),
# 内部 _peek/_redeem 还会再拿同一把锁。
_onboard_tokens_lock = threading.RLock()


def _hash_onboard_token(token):
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def _load_onboard_tokens():
    """读一次性口令表: {sha256_hex: {worker, label, created_at,
    expires_at, used}}。只存哈希 (与领队口令同款), 明文只在签发
    时返回一次; 旧版明文条目兼容兑换一次后删除。读不到返回 {}。"""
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
    """生成一个一次性入编口令, 只存哈希, 返回口令原文 (只返回
    一次, 调用方负责转交)。签发新口令作废该技师之前未用的旧
    口令 (与领队口令同款: 以最新一条安装单为准, 旧单里的口令
    随之失效); 顺手清掉已过期/已用的, 表不无限长大。"""
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _onboard_tokens_lock:
        tokens = {t: r for t, r in _load_onboard_tokens().items()
                  if isinstance(r, dict) and not r.get("used")
                  and r.get("expires_at", 0) > now
                  and r.get("worker") != worker}
        tokens[_hash_onboard_token(token)] = {
            "worker": worker, "label": label,
            "created_at": now, "expires_at": now + ttl_s, "used": False}
        _save_onboard_tokens(tokens)
    return token


def _find_onboard_token(tokens, token):
    """在口令表里找条目, 返回 (表内键, 记录, 是否旧明文条目)。
    先按哈希查 (现行格式), 再按明文查 (旧版兼容)。"""
    h = _hash_onboard_token(token)
    rec = tokens.get(h)
    if isinstance(rec, dict):
        return h, rec, False
    rec = tokens.get(token.strip())
    if isinstance(rec, dict):
        return token.strip(), rec, True
    return None, None, False


def _peek_onboard_token(token):
    """只校验不核销: 存在、未用、未过期才返回记录副本。
    /onboard 先用它确认技师还在, 技师已不存在时报 409 且
    不核销 (有效期内把技师加回来, 同一口令还能再兑)。"""
    if not isinstance(token, str) or not token.strip():
        return None
    with _onboard_tokens_lock:
        _key, rec, _legacy = _find_onboard_token(
            _load_onboard_tokens(), token)
        if not rec or rec.get("used") \
                or rec.get("expires_at", 0) <= time.time():
            return None
        return dict(rec)


def _redeem_onboard_token(token):
    """校验并核销一次性口令: 存在、未用、未过期才返回记录,
    否则返回 None。哈希条目标已用; 旧明文条目兑换一次后
    直接删除 (明文不再留在盘上)。口令本身不记日志。"""
    if not isinstance(token, str) or not token.strip():
        return None
    with _onboard_tokens_lock:
        tokens = _load_onboard_tokens()
        key, rec, legacy = _find_onboard_token(tokens, token)
        if not rec:
            return None
        now = time.time()
        if rec.get("used") or rec.get("expires_at", 0) <= now:
            return None
        if legacy:
            del tokens[key]
        else:
            rec["used"] = True
            rec["used_at"] = now
        _save_onboard_tokens(tokens)
        return dict(rec)


# --- 领队自动配置 (bootstrap 一次性口令 + 配置包 + 确认) ---
# 与技师入编同款思路, 作用域完全分开: 技师口令走 /onboard 取上传 key,
# 领队口令走 /leader/bootstrap 取发送 key + 领队配置包 + 脱敏名册。
# 领队口令只存 SHA-256 哈希 (不存明文), 绑定领队账号, 短时、单次;
# 签发新口令时作废该账号之前没用过的旧口令 (重试每次换新口令,
# 旧安装单里的口令随之失效, 以最新一条安装单为准)。
# 领队状态存在 leader.json 的 config_* 字段里 (与 admin.py 共用同一文件):
#   unconfigured       未配置 (存量领队部署后默认此态, 不自动发单)
#   install_dispatched 安装单已派 (派送中/已送达, 等领队兑换+确认)
#   configured         已配置 (领队调 /leader/confirm 确认完成)
#   failed             失败 (派送多次失败/包缺失/领队回报失败)
# 领队配置包从代码目录下 leader/ 子目录读取并打包 (部署时随代码上 NAS,
# 容器内 /work/leader); PMO_LEADER_PACKAGE_DIR 可改路径。包目录约定:
#   leader/VERSION        可选, 一行版本号 (没有则用包 SHA 前 12 位)
#   leader/<任意文件>      递归打包, 相对路径进 zip; 跳过 __pycache__、
#                         .git、*.pyc、.DS_Store 与符号链接
# 包缺失/为空时 bootstrap 与派单都明确报错, 绝不发空包、绝不核销口令。
LEADER_FILE = os.environ.get("PMO_LEADER_FILE", "/svcdata/leader.json")
LEADER_TOKENS_FILE = os.environ.get(
    "PMO_LEADER_TOKENS_FILE", "/svcdata/leader-tokens.json")
LEADER_TOKEN_TTL_S = 1800  # 30 分钟 (领队要下包+装+确认, 比技师口令宽一点)
LEADER_TOKEN_SCOPE = "leader-bootstrap"
LEADER_PACKAGE_DIR = os.environ.get(
    "PMO_LEADER_PACKAGE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "leader"))
LEADER_PACKAGE_FILENAME = "musehub-leader-package.zip"
LEADER_PACKAGE_MAX_BYTES = 50 * 1024 * 1024   # 包总大小上限, 超了报错不发
LEADER_PACKAGE_INLINE_MAX = 4 * 1024 * 1024   # 小于此值 bootstrap 内联 base64
LEADER_CONFIG_STATUSES = ("unconfigured", "install_dispatched",
                          "configured", "failed")
LEADER_CONFIG_STATUS_LABELS = {"unconfigured": "未配置",
                               "install_dispatched": "安装单已派",
                               "configured": "已配置",
                               "failed": "失败"}
_leader_tokens_lock = threading.Lock()
_leader_record_lock = threading.Lock()


def _leader_public_url():
    """musehub 对外地址 (领队调接口用): direct 公网地址
    public_url。没配返回空串 (安装单里会有占位提醒, 不猜地址)。"""
    return effective_access()["url"]


def load_leader_record():
    """读 leader.json 全记录 (含 config_* 状态字段); 没文件/坏了返回 {}。
    存量领队没有 config_status 字段时由调用方按 unconfigured 处理,
    部署上线不会因此自动给存量领队发单 (没有任何启动时触发)。"""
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


def get_leader_config_state(record=None):
    """领队配置状态视图: {config_status, config_status_label, config_detail,
    package_version, config_updated_at, confirmed_at}。未知/缺失一律未配置。"""
    d = load_leader_record() if record is None else record
    status = d.get("config_status")
    if status not in LEADER_CONFIG_STATUSES:
        status = "unconfigured"
    return {"config_status": status,
            "config_status_label": LEADER_CONFIG_STATUS_LABELS[status],
            "config_detail": d.get("config_detail") or "",
            "package_version": d.get("package_version") or "",
            "config_updated_at": d.get("config_updated_at"),
            "confirmed_at": d.get("confirmed_at")}


def set_leader_config_state(status, detail="", package_version=None,
                            account_id=None):
    """更新领队配置状态 (只改 config_* 字段, 不动 account_id/label)。
    account_id 给了且与现任领队不一致时不写 (换领队后旧派单线程的
    结果不能污染新领队状态), 返回 None; 写成功返回状态视图。"""
    if status not in LEADER_CONFIG_STATUSES:
        raise ValueError(f"bad leader config status: {status}")
    with _leader_record_lock:
        d = load_leader_record()
        if account_id is not None and d.get("account_id") != account_id:
            return None
        d["config_status"] = status
        d["config_detail"] = str(detail or "")[:500]
        d["config_updated_at"] = time.time()
        if package_version is not None:
            d["package_version"] = str(package_version)[:100]
        if status == "configured":
            d["confirmed_at"] = time.time()
        elif status in ("unconfigured", "install_dispatched"):
            d.pop("confirmed_at", None)
            if status == "unconfigured":
                d.pop("package_version", None)
        _save_leader_record(d)
        return get_leader_config_state(d)


def _hash_leader_token(token):
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def _load_leader_tokens():
    """读领队口令表: {sha256_hex: {scope, account_id, label, created_at,
    expires_at, used}}。只存哈希, 明文只在签发时返回一次。"""
    try:
        with open(LEADER_TOKENS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_leader_tokens(tokens):
    tmp = LEADER_TOKENS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tokens, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, LEADER_TOKENS_FILE)


def _issue_leader_token(account_id, label, ttl_s=LEADER_TOKEN_TTL_S):
    """签发领队 bootstrap 一次性口令, 返回明文 (只返回一次)。
    作废该账号之前没用过的旧口令 + 清掉过期/已用的, 表不无限长大。"""
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _leader_tokens_lock:
        tokens = {h: r for h, r in _load_leader_tokens().items()
                  if not r.get("used") and r.get("expires_at", 0) > now
                  and r.get("account_id") != account_id}
        tokens[_hash_leader_token(token)] = {
            "scope": LEADER_TOKEN_SCOPE, "account_id": account_id,
            "label": label, "created_at": now,
            "expires_at": now + ttl_s, "used": False}
        _save_leader_tokens(tokens)
    return token


def _peek_leader_token(token):
    """只校验不核销: 存在、作用域对、未用、未过期才返回记录。
    bootstrap 先用它校验 + 打包, 包缺失等错误时口令不被吃掉,
    修好后同一口令还能再兑换 (有效期内)。"""
    if not isinstance(token, str) or not token.strip():
        return None
    with _leader_tokens_lock:
        rec = _load_leader_tokens().get(_hash_leader_token(token))
        if not rec or rec.get("scope") != LEADER_TOKEN_SCOPE:
            return None
        if rec.get("used") or rec.get("expires_at", 0) <= time.time():
            return None
        return dict(rec)


def _consume_leader_token(token):
    """核销领队口令 (单次): 与 _peek 同校验, 通过才标已用并返回记录。
    并发兑换同一口令只有一个能成功。口令本身不记日志。"""
    if not isinstance(token, str) or not token.strip():
        return None
    with _leader_tokens_lock:
        tokens = _load_leader_tokens()
        rec = tokens.get(_hash_leader_token(token))
        if not rec or rec.get("scope") != LEADER_TOKEN_SCOPE:
            return None
        now = time.time()
        if rec.get("used") or rec.get("expires_at", 0) <= now:
            return None
        rec["used"] = True
        rec["used_at"] = now
        _save_leader_tokens(tokens)
        return dict(rec)


class LeaderPackageError(RuntimeError):
    """领队配置包缺失/为空/过大。detail 给后台与 bootstrap 明说。"""


def _leader_package_files():
    """列配置包文件 [(绝对路径, zip 内相对路径)], 已排序。
    跳过 __pycache__/.git/*.pyc/.DS_Store/符号链接; 目录不存在返回 []。"""
    root = LEADER_PACKAGE_DIR
    if not os.path.isdir(root):
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in ("__pycache__", ".git"))
        for name in sorted(filenames):
            if name.endswith(".pyc") or name == ".DS_Store":
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            out.append((full, os.path.relpath(full, root)))
    return sorted(out, key=lambda x: x[1])


def leader_package_info():
    """配置包概况 {available, version, files, total_bytes, detail}。
    不打包, 供派单前预检与后台展示; 缺失时 available=False 并说明。"""
    files = _leader_package_files()
    if not files:
        return {"available": False, "version": "", "files": 0,
                "total_bytes": 0,
                "detail": "领队配置包缺失或为空 (代码目录 leader/ 下没有文件), "
                          "请先随代码部署配置包再重派"}
    total = sum(os.path.getsize(p) for p, _ in files)
    version = ""
    for full, rel in files:
        if rel == "VERSION":
            try:
                with open(full, encoding="utf-8") as f:
                    lines = f.read().strip().splitlines()
                version = lines[0][:100] if lines else ""
            except Exception:  # noqa: BLE001
                version = ""
            break
    if total > LEADER_PACKAGE_MAX_BYTES:
        return {"available": False, "version": version,
                "files": len(files), "total_bytes": total,
                "detail": f"领队配置包过大 ({total} 字节, 上限 "
                          f"{LEADER_PACKAGE_MAX_BYTES}), 不下发"}
    return {"available": True, "version": version, "files": len(files),
            "total_bytes": total, "detail": ""}


def build_leader_package():
    """把 leader/ 打成确定性 zip (排序 + 固定时间戳, 同内容同 SHA)。
    返回 {filename, version, sha256, size, data(bytes)}。
    缺失/为空/过大抛 LeaderPackageError, 绝不返回空包。"""
    info = leader_package_info()
    if not info["available"]:
        raise LeaderPackageError(info["detail"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for full, rel in _leader_package_files():
            zi = zipfile.ZipInfo(rel.replace(os.sep, "/"),
                                 date_time=(1980, 1, 1, 0, 0, 0))
            zi.external_attr = 0o644 << 16
            with open(full, "rb") as f:
                zf.writestr(zi, f.read())
    data = buf.getvalue()
    sha = hashlib.sha256(data).hexdigest()
    return {"filename": LEADER_PACKAGE_FILENAME,
            "version": info["version"] or sha[:12],
            "sha256": sha, "size": len(data), "data": data}


def leader_roster():
    """脱敏技师名册: 只给 ID + 名字, 不含代理/账号/key 等任何凭据。
    id 是 /send、/wake 用的 worker 标识; name 与 label 同值 (包约定 name,
    后台口径 label, 两个都给免得领队侧再猜)。"""
    return [{"id": wid, "name": cfg.get("label") or wid,
             "label": cfg.get("label") or wid}
            for wid, cfg in get_workers().items()]


def _resolve_worker_label(worker):
    """领队取文件时 worker 可传技师 id 或名字, 统一解析成 label; 无效 None。"""
    workers = get_workers()
    if worker in workers:
        return workers[worker].get("label") or worker
    for cfg in workers.values():
        if cfg.get("label") == worker:
            return worker
    return None


def resolve_leader_delivery_path(rel_path):
    """把领队取文件的相对路径解析到交付目录内的真实文件。
    rel_path 形如 <技师label>/<文件名> (可带子目录)。防路径穿越:
    拒绝绝对路径/.. /反斜杠/NUL/.chunks 段, 真实路径必须落在
    DELIVERIES_DIR/<已注册label>/ 内 (符号链接逃逸同样拒绝)。
    不合法或不存在返回 None。"""
    if not isinstance(rel_path, str):
        return None
    rel = rel_path.strip()
    if (not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel):
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if len(parts) < 2 or any(p == ".." for p in parts):
        return None
    if ".chunks" in parts:
        return None
    label = parts[0]
    if label not in {c["label"] for c in get_workers().values()}:
        return None
    base = os.path.realpath(os.path.join(DELIVERIES_DIR, label))
    target = os.path.realpath(os.path.join(base, *parts[1:]))
    if os.path.commonpath([base, target]) != base or target == base:
        return None
    if not os.path.isfile(target):
        return None
    return target


# --- /replies (盯工人对话, 事件驱动, 见 RepliesWatcher) ---
# 已于 2026-12-08 撤掉 (WATCHER_ENABLED=False)：/send 不挂页，回单只走
# POST /report。ReplyWatcher 类保留作归档，不再实例化引擎、不启动。
# 下面常量仅供归档代码引用，不再生效。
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
REPORTS_ARCHIVE_MAX = 200    # 已排空回单归档上限 (环形, 超了丢最旧的)
REPORTS_MAX_CODE = 200       # 回单 code 参考值长度上限
REPORTS_MAX_RESULT = 4000    # result 文本上限

if not API_KEY:
    raise SystemExit("PMO_SEND_KEY is not set; refusing to run without an API key")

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


# --- 账号登记 (管理后台导入的账号) ---
# 账号只登记在 /svcdata/accounts.json（NAS 数据卷，0600），记录只有
# {id, label, enabled, profile}，不含 cookie。cookie 只活在 Chromium
# profile 里（PROFILES_ROOT/<profile>/），由浏览器自己持久化；
# 发送前从 live context 里读出来续签，不再有任何账号文件可读。
# 旧的 muse2api accounts.json（/nasdata）已不用。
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
    for w, cfg in get_workers().items():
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
        _stats = _load_send_stats()
        self.sends_total = int(_stats.get("total", 0) or 0)
        self.sends_ok = int(_stats.get("ok", 0) or 0)
        self.last_send_at = _stats.get("last_at")
        self.last_send_worker = _stats.get("last_worker")
        self._last_wake = {}  # worker -> 上次唤醒成功时间戳 (自动唤醒护栏)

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
            return self.sender.send_message(
                profile_dir, proxy, message, account_id=acc.get("id"))
        except Exception:
            self._set(browser_up=_chromium_available())
            raise

    def _send_once(self, worker, label, message):
        """单次发送尝试 (技师)。调用方须持有 self.lock。"""
        acc = load_session_for_worker(worker, get_workers().get(worker))
        proxy = get_workers().get(worker, {}).get("proxy")
        return self._send_once_account(acc, label, message, proxy,
                                       target=f"worker:{worker}")

    def _send_with_retry(self, once_fn, on_acquired=None):
        """持锁串行发送 + 浏览器级失败再试一次 (每次新起浏览器)。
        返回引擎结果或 {ok: False, error, detail}; 不做任何计数,
        计数由调用方决定 (技师派单计, 领队安装单不计);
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
            self._persist_send_stats()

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
            self._persist_send_stats()
            out["elapsed_s"] = round(time.time() - t0, 1)
        return out

    def send_to_leader(self, account_id, label, message):
        """给领队本人发一条 (领队安装单专用): 用已保存的领队 profile
        进其主对话, 与技师发送共用串行锁; 不进技师列表、不登记在途、
        不计派单计数。领队直连, 不走代理。"""
        acc = load_session_by_id(account_id)
        if not acc:
            return {"ok": False, "verified": False,
                    "error": "session_expired",
                    "detail": "领队账号的会话找不到了 (可能已被删)"}
        t0 = time.time()
        out = self._send_with_retry(
            lambda: self._send_once_account(
                acc, label, message, None, target="leader"))
        if out.get("ok"):
            self._set(last_error=None, browser_up=True)
            out["elapsed_s"] = round(time.time() - t0, 1)
        return out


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
        调用方改走 outbox 分片上传。"""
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
        proxy = cfg.get("proxy")
        dest_dir = os.path.join(DELIVERIES_DIR, label)
        t0 = time.time()
        acquired = self.lock.acquire(timeout=SEND_LOCK_TIMEOUT)
        if not acquired:
            return {"ok": False, "error": "busy",
                    "detail": "another browser task in progress",
                    "fallback": "upload",
                    "ms": round((time.time() - t0) * 1000)}
        try:
            out = self.sender.fetch_attachment(
                profile_dir, proxy, filename, dest_dir,
                account_id=acc.get("id"))
        except MuseAuthError as e:
            return {"ok": False, "error": "session_expired",
                    "detail": f"登录已失效: {e}"[:300],
                    "fallback": "upload",
                    "ms": round((time.time() - t0) * 1000)}
        except MuseProxyError as e:
            return {"ok": False, "error": "proxy_failed",
                    "detail": f"代理失败: {e}"[:300],
                    "fallback": "upload",
                    "ms": round((time.time() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "fetch_failed",
                    "detail": f"{type(e).__name__}: {e}"[:300],
                    "fallback": "upload",
                    "ms": round((time.time() - t0) * 1000)}
        finally:
            self.lock.release()
        out["worker"] = worker
        out["label"] = label
        out["filename"] = filename
        return out

    # ---------- 自动唤醒 (只唤醒 VM，不发消息) ----------
    def wake_account(self, worker):
        """唤醒某技师的云端工作区 VM，不发可见消息、不开对话页、
        不动账本、不计派单。用途：任务 pending 一段时间没回单时，
        领队自动唤醒，让该技师 VM 上常驻的回单/上传脚本把积压的
        回单和文件推上来（VM 闲置休眠时这些脚本是停的）。
        走 MANAGER 的锁，与 /send 串行；同一技师 5 分钟内只唤
        一次（服务端护栏；领队侧另有 30 分钟限流）。冻结名单
        (PMO_FROZEN_WORKERS) 中的技师拒绝唤醒。
        返回 {"ok", "wake_ok", "wake_requested", "status", "detail",
        "ms"}；ok=False 时 error 字段说明原因。"""
        t0 = time.time()
        cfg = get_workers().get(worker)
        if not cfg:
            return {"ok": False, "error": "unknown_worker",
                    "detail": f"worker {worker} not in workers config",
                    "ms": 0}
        if worker in _frozen_workers():
            # 冻结名单中的技师不碰 (见 _frozen_workers)。
            return {"ok": False, "error": "worker_frozen",
                    "detail": f"worker {worker} is frozen",
                    "ms": 0}
        now = time.time()
        last = self._last_wake.get(worker, 0)
        if now - last < WAKE_MIN_INTERVAL_S:
            return {"ok": False, "error": "rate_limited",
                    "wake_ok": False, "wake_requested": False,
                    "detail": ("last wake %.0f seconds ago, "
                               "min interval %.0f" % (now - last,
                                                      WAKE_MIN_INTERVAL_S)),
                    "ms": round((time.time() - t0) * 1000)}
        acc = load_session_for_worker(worker, cfg)
        if not acc:
            return {"ok": False, "error": "session_expired",
                    "detail": f"account not found label={cfg.get('label')}",
                    "ms": round((time.time() - t0) * 1000)}
        profile_dir = profile_dir_for_account(acc)
        if not profile_dir:
            return {"ok": False, "error": "session_expired",
                    "detail": f"account {cfg.get('label')} has no profile",
                    "ms": round((time.time() - t0) * 1000)}
        proxy = cfg.get("proxy")
        acquired = self.lock.acquire(timeout=120)
        if not acquired:
            return {"ok": False, "error": "busy",
                    "detail": "另一条发送正在进行, 请稍后再唤醒",
                    "ms": round((time.time() - t0) * 1000)}
        try:
            out = self.sender.wake_account(
                profile_dir, proxy, account_id=acc.get("id"))
        except MuseAuthError as e:
            return {"ok": False, "error": "session_expired",
                    "detail": f"登录已失效: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except MuseProxyError as e:
            return {"ok": False, "error": "proxy_failed",
                    "detail": f"代理失败: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except MuseSessionUnavailable as e:
            return {"ok": False, "error": "session_unavailable",
                    "wake_ok": False, "wake_requested": False,
                    "detail": f"工作区暂时不可解析: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except MuseGenerationError as e:
            return {"ok": False, "error": "wake_failed",
                    "detail": f"唤醒失败: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "wake_failed",
                    "detail": f"唤醒失败: {type(e).__name__}: {e}"[:300],
                    "ms": round((time.time() - t0) * 1000)}
        finally:
            self.lock.release()
        if out.get("ok"):
            self._set(browser_up=True, last_error=None)
        # 无论成败都记一次：护栏防的是反复起浏览器，不只防成功。
        self._last_wake[worker] = time.time()
        out["ms"] = round((time.time() - t0) * 1000)
        return out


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
        # 观察器已撤 (2026-12-08, WATCHER_ENABLED=False)：不再建引擎。
        # 类保留作归档；start() 被调到时直接报错，绝不静默建一个旧引擎。
        self.eng = None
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
        # 观察器已撤 (2026-12-08)：没有引擎可启动，直接报错，
        # 绝不静默建一个旧引擎。正常流程下 WATCHER_ENABLED=False，
        # startup 钩子根本不会调到这里。
        raise MuseGenerationError("reply watcher is disabled in this build")

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=10)
        self.browser_up = False
        log.info("reply watcher stopped")


WATCHER = ReplyWatcher()


class ReportStore:
    """工人推回单的轻量队列 (POST /report 进, GET /reports 取)。
    与 ReplyWatcher 的队列同款语义: peek 只读不排空, drain 取走清空;
    id = sha256(worker label + code + result)[:16] 去重; 队列与已见 id
    持久化到 REPORTS_STATE_FILE, 重启不丢、不重发。
    drain 取走的回单同时进 archive 环形归档 (上限
    REPORTS_ARCHIVE_MAX, 按 id 去重, 一并持久化): drain 先清队列
    落盘再返回响应, 响应在路上丢了 (2026-12-16 2号技师回单实测)
    正文就永久没了且 seen 挡住同文重推; 有归档后领队可用
    GET /reports?archive=1 只读取回正文恢复。
    注意: code 现在只是通用参考值 (过渡期固定"回复"), 不再是匹配键,
    去重键仍是 (worker, code, result)。小口子: 同一技师两条回单
    文字完全相同时会并成一条 (实际回单基本都带任务内容, 撞上概率很低)。
    注意: _save_state() 自己拿锁, 调用方 (add/drain) 不要在持
    _lock 时调它, 否则 threading.Lock 不可重入会死锁。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.queue = []
        self.seen = set()
        self.archive = []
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
            # 旧 state 文件无 archive 字段: 缺省空归档, 兼容加载。
            arch = [a for a in st.get("archive", []) if isinstance(a, dict)]
            deduped = {}
            for a in arch:
                deduped[a.get("id")] = a
            self.archive = list(deduped.values())[-REPORTS_ARCHIVE_MAX:]

    def _save_state(self):
        with self._state_lock:
            with self._lock:
                st = {"queue": list(self.queue),
                      "seen": sorted(self.seen)[-REPORTS_SEEN_MAX:],
                      "archive": list(self.archive)[-REPORTS_ARCHIVE_MAX:]}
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
        """GET /reports 取走全部新回单 (取完清空, 已持久化)。
        取走的回单同时进 archive 归档 (按 id 去重, 环形截断),
        与清空后的队列在同一次落盘里持久化: 即使响应在路上丢了,
        正文也能从归档取回。"""
        with self._lock:
            out = list(self.queue)
            self.queue = []
            if out:
                ids = {a.get("id") for a in out}
                self.archive = [a for a in self.archive
                                if a.get("id") not in ids] + out
                self.archive = self.archive[-REPORTS_ARCHIVE_MAX:]
        if out:
            self._save_state()
        return out

    def peek(self):
        """只读看一眼队列, 不排空 (供探测器用)。不进归档。"""
        with self._lock:
            return list(self.queue)

    def archived(self):
        """只读返回已排空回单归档, 不排空队列、不改状态
        (供 GET /reports?archive=1 恢复丢失的 drain 响应)。"""
        with self._lock:
            return list(self.archive)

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
# 在途任务按单记, 不按次数记: {worker_id: {key: sent_at}},
# key 是任务暗号 (派单 /send 的 code 字段, 回单 /report 的 code),
# 没暗号的老派单用一次性 token 占位。同一暗号重发不重复加;
# 回单按暗号精确销掉那一单; 超时重派换技师时把在途从原技师名下
# 挪过来; 每单一过期 (2 小时) 各自失效, 不会因为后来又派单就续命。
# 2026-12-08 1-46 教训: 旧的纯计数 +1/-1, 一次对不上 (重试多加 /
# 回单晚到 / 切换容器时两边各记一半) 就会留下一个永远减不掉的 1,
# 而过期是按最后一次派单算的, 忙的技师身上的多余计数永不过期,
# 一直显示"工作中", 只能靠重启清内存。
_IN_FLIGHT = {}
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_STALE_S = 2 * 3600


def _norm_code(code):
    """暗号归一化: 派单 /send 传的是“山楂片 1208”, 回单 /report
    里技师常驻脚本取的是“暗号：山楂片 1208” (带前缀), 两边必须
    归一成同一个 key 才能精确销单, 否则永远走 FIFO, 多单时销错。
    2026-12-08 1-48 教训: 回单 code 带“暗号：”前缀, 与派单的
    key 对不上, 精确销单从未命中。"""
    c = (code or "").strip()
    for p in ("暗号：", "暗号:", "暗号"):
        if c.startswith(p):
            c = c[len(p):].strip()
            break
    return c


def _prune_in_flight_locked(now):
    """清掉超过 2 小时的在途项 (按每一单自己的派出时间算)。
    调用方须已持有 _IN_FLIGHT_LOCK。"""
    for wid in list(_IN_FLIGHT):
        entries = _IN_FLIGHT[wid]
        for key in [k for k, t in entries.items()
                    if now - t > _IN_FLIGHT_STALE_S]:
            del entries[key]
        if not entries:
            del _IN_FLIGHT[wid]


def _mark_task_sent(worker_id, code=None):
    """派单成功后登记在途。同一暗号重复派 (重试) 不重复加;
    暗号换了技师 (超时重派) 时从原技师名下挪过来。
    返回 True 表示新登记了一单, False 表示已记过。"""
    has_code = bool(_norm_code(code))
    key = _norm_code(code) if has_code else f"__noid_{secrets.token_hex(4)}"
    now = time.time()
    with _IN_FLIGHT_LOCK:
        _prune_in_flight_locked(now)
        if has_code:
            for wid in list(_IN_FLIGHT):
                if wid != worker_id and key in _IN_FLIGHT[wid]:
                    del _IN_FLIGHT[wid][key]
                    if not _IN_FLIGHT[wid]:
                        del _IN_FLIGHT[wid]
            if key in _IN_FLIGHT.get(worker_id, {}):
                log.info("inflight dup worker=%s key=%s state=%s",
                         worker_id, key, {w: sorted(e) for w, e in _IN_FLIGHT.items()})
                return False
        _IN_FLIGHT.setdefault(worker_id, {})[key] = now
        log.info("inflight sent worker=%s key=%s state=%s",
                 worker_id, key, {w: sorted(e) for w, e in _IN_FLIGHT.items()})
        return True


def _unmark_task_sent(worker_id, code=None):
    """派单失败时撤掉刚登记的在途 (没发出去就不会有回单来销)。
    2026-12-08 1-50 教训: 回单比派单的 _mark_task_sent 还早到
    (技师 22 秒就回了, sender 还在等尾部校验), 回单来时在途
    还是空的, 销了个寂寞, 随后 _mark_task_sent 才把单子记上,
    变成没人能销掉的孤儿, 一直显示工作中。根治办法是派单前
    就先登记在途, 发失败再撤掉, 而不是发成功后才登记。"""
    key = _norm_code(code)
    if not key:
        return
    with _IN_FLIGHT_LOCK:
        entries = _IN_FLIGHT.get(worker_id)
        if entries and key in entries:
            del entries[key]
            if not entries:
                del _IN_FLIGHT[worker_id]


def _mark_task_reported(label, code=None):
    """回单到达后销在途: 有暗号就精确销那一单, 没暗号 (老派单)
    就按先进先出销最早的一单。标签对不上任何技师时不做事。"""
    wid = None
    for k, cfg in get_workers().items():
        if cfg.get("label") == label:
            wid = k
            break
    if wid is None:
        return
    key = _norm_code(code)
    with _IN_FLIGHT_LOCK:
        entries = _IN_FLIGHT.get(wid)
        if not entries:
            log.info("inflight reported label=%s code=%s normkey=%s wid=%s NOENTRIES state=%s",
                     label, code, key, wid, {w: sorted(e) for w, e in _IN_FLIGHT.items()})
            return
        if key and key in entries:
            del entries[key]
            log.info("inflight reported label=%s code=%s normkey=%s wid=%s EXACT state=%s",
                     label, code, key, wid, {w: sorted(e) for w, e in _IN_FLIGHT.items()})
        else:
            oldest = min(entries, key=entries.get)
            del entries[oldest]
            log.info("inflight reported label=%s code=%s normkey=%s wid=%s FIFO-removed=%s state=%s",
                     label, code, key, wid, oldest, {w: sorted(e) for w, e in _IN_FLIGHT.items()})
        if not entries:
            del _IN_FLIGHT[wid]


def get_in_flight():
    """当前各技师的在途任务数 {wid: count} (后台算状态用)。
    只算 2 小时内派出的单, 每单按自己的派出时间过期。"""
    now = time.time()
    with _IN_FLIGHT_LOCK:
        _prune_in_flight_locked(now)
        return {wid: len(entries)
                for wid, entries in _IN_FLIGHT.items() if entries}


# ---- HTTP API (FastAPI; 与 muse2api 同镜像, fastapi/uvicorn 已装) ----
from fastapi import Body, FastAPI, Header, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402

# --- 硬化中间件: 限流 + body 上限 (两 app 都挂) / 公网守卫 (只挂
# public_app)。纯 ASGI 实现, 不用 BaseHTTPMiddleware: 要看
# raw_path 原始字节判绕过、要流式数 body (Content-Length 缺失
# 也拦得住)、要看响应状态码记鉴权失败。
# 限流参数放模块级 dict, 测试可调小: 值可为 (次数, 窗口秒)、
# 单个次数 (窗口 60s) 或 {"limit": n, "window": s}。
RATE_LIMITS = {
    "onboard_ip": (20, 60),          # /onboard 按 IP
    "leader_bootstrap_ip": (20, 60),  # /leader/bootstrap 按 IP
    "send_key": (60, 60),            # /send 按 key 哈希
    "auth_fail_ip_path": (60, 60),   # 401 按 IP+路径 (共享出口
    # 防误封, 阈值不设太低; 超了后续请求 429 一段时间)
}
# body 上限 (字节): 超限 413。只列 API 口; 后台等内网口不设
# (内网可信, 且后台有自己的入参校验)。
BODY_LIMITS = {
    "/report": 64 * 1024,
    "/onboard": 64 * 1024,
    "/leader/bootstrap": 64 * 1024,
    "/leader/confirm": 64 * 1024,
    "/wake": 64 * 1024,
    "/upload-complete": 64 * 1024,
    "/upload-bin-init": 64 * 1024,
    "/upload-bin-status": 64 * 1024,
    "/upload-bin-complete": 64 * 1024,
    "/send": 512 * 1024,
    "/upload": 8 * 1024 * 1024,
    "/upload-chunk": 4 * 1024 * 1024,
    # 二进制分片原始字节上限 8MiB (与 BIN_CHUNK_MAX 一致)。
    "/upload-bin-chunk": 8 * 1024 * 1024,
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
    """限流 + body 上限 + HEAD 排空防护 (内网/公网都挂)。
    - HEAD /reports、/replies 一律 405: 这两个口默认排空队列,
      HEAD 不该有副作用 (公网侧守卫更严, HEAD 一律 404)。
    - /onboard、/leader/bootstrap 按 IP 限流; /send 按 key
      哈希限流 (无 key 时按 IP, 避免所有无 key 请求挤一个桶)。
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
        if method == "HEAD" and path in ("/reports", "/replies"):
            await _send_json_error(send, 405, "method not allowed")
            return
        client = scope.get("client") or ("unknown", 0)
        ip = str(client[0]) if client else "unknown"
        auth_fail_key = f"authfail:{ip}:{path}"
        retry = _rate_peek(auth_fail_key, "auth_fail_ip_path")
        if retry is not None:
            await _send_json_error(
                send, 429, "too many failed attempts",
                {"Retry-After": retry})
            return
        if method == "POST" and path == "/onboard":
            retry = _rate_check(f"onboard:{ip}", "onboard_ip")
        elif method == "POST" and path == "/leader/bootstrap":
            retry = _rate_check(f"bootstrap:{ip}",
                                "leader_bootstrap_ip")
        elif method == "POST" and path == "/send":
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


# 公网白名单: 17 条 API + 瘦身 health。方法+路径精确匹配,
# 其余 (含 /admin、/config/*、/docs、根路径) 一律 404,
# 不泄露内网路由存在与否。
PUBLIC_ROUTES = {
    ("POST", "/send"),
    ("POST", "/fetch-attachment"),
    ("GET", "/fetch-attachment-status"),
    ("POST", "/wake"),
    ("GET", "/reports"),
    ("POST", "/report"),
    ("POST", "/upload"),
    ("POST", "/upload-chunk"),
    ("POST", "/upload-complete"),
    ("POST", "/upload-bin-init"),
    ("POST", "/upload-bin-chunk"),
    ("POST", "/upload-bin-status"),
    ("POST", "/upload-bin-complete"),
    ("GET", "/download"),
    ("POST", "/onboard"),
    ("POST", "/leader/bootstrap"),
    ("GET", "/leader/package"),
    ("POST", "/leader/confirm"),
    ("GET", "/health"),
}
_PUBLIC_FILES_ROUTE = ("GET", "/files/{worker}/{filename}")
_HEX = set(b"0123456789abcdefABCDEF")


def _valid_public_files_path(raw, path):
    """校验 /files/<worker>/<filename> 的原始路径: 恰好两段、
    非空、无点段; 百分号编码只放行非 ASCII (中文名) 与确需
    编码的标点 (空格、% 等), 编码的字母/数字/斜杠/反斜杠/
    点/连字符等一律拒 (规范编码, 防绕过)。解码后与 ASGI
    path 一致才放行。"""
    parts = raw.split(b"/")
    if len(parts) != 4 or parts[0] != b"" or parts[1] != b"files":
        return False
    decoded = []
    for seg in parts[2:]:
        if not seg:
            return False
        i = 0
        while i < len(seg):
            c = seg[i]
            if c == 0x25:  # %
                if i + 2 >= len(seg) or seg[i + 1] not in _HEX \
                        or seg[i + 2] not in _HEX:
                    return False
                val = int(seg[i + 1:i + 3], 16)
                if val < 128 and (chr(val).isalnum()
                                  or chr(val) in "/\\.-_~"):
                    return False
                if val < 32 or val == 127:
                    return False
                i += 3
            else:
                if c < 33 or c == 127 or c in b"\\?#":
                    return False
                i += 1
        try:
            text = unquote_to_bytes(seg).decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            return False
        if text in (".", "..") or "/" in text or "\\" in text \
                or "\x00" in text:
            return False
        decoded.append(text)
    return path == "/files/" + "/".join(decoded)


def _public_request_allowed(method, raw, path):
    """公网守卫判定: 方法+raw_path 精确匹配白名单才放行。
    raw_path 是未解码原始字节, 用它判绕过: %2f/%5c/%2e
    (不分大小写)、//、反斜杠、尾斜杠、大小写不符、前缀
    误匹配 (/sendXYZ)、点段、编码字母 (/\u0073end 式) 全拒;
    中文文件名正常百分号编码放行。HEAD 一律拒 (尤其
    /reports 不得被 HEAD 排空)。"""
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
    if method == "GET" and path.startswith("/files/"):
        return _valid_public_files_path(raw, path)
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


def _check_upload_auth(authorization: str | None,
                       label: str | None = None,
                       public: bool = False,
                       allow_cross_worker: bool = False):
    """上传/回单鉴权, 返回身份 {wid, label, kind}:
    - 技师专属 key (哈希或旧明文): kind=worker, 只认本人。
      写口 (report/upload/chunk/complete) 的 body worker 必须
      等于本人 label, 否则 403 (不能冒充别人写); download
      传 allow_cross_worker=True 时允许凭专属 key 按精确
      文件名跨技师取素材 (现有受控规则, 记日志), 但仍不能
      冒充写。
    - 旧全局上传 key 已作废, 内网与公网都不认 (public 参数
      保留签名兼容, 不再区分)。
    - 无人有专属 key 时报 503, 保留旧语义; 其余情况 401。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[7:]
    workers = get_workers()
    token_hash = _hash_upload_key(token)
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
                log.info("cross-worker download by %s for %s",
                         cfg["label"], label)
            return {"wid": wid, "label": cfg["label"], "kind": "worker"}
    if not any(c.get("upload_key_hash") or c.get("upload_key")
               for c in workers.values()):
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
    if name == ".chunks":
        # 与分片暂存根目录同名, 落盘会撞目录, 直接拒。
        return None
    if len(name.encode("utf-8")) > 200:
        return None
    return name


@app.get("/")
def root():
    return {"service": "pmo-owner-dispatch", "version": "2.4",
            "endpoints": ["/send", "/upload", "/upload-bin-init",
                          "/upload-bin-chunk", "/upload-bin-status",
                          "/upload-bin-complete", "/download", "/report",
                          "/replies", "/reports", "/config/workers",
                          "/leader/bootstrap", "/leader/confirm",
                          "/leader/package", "/leader/download",
                          "/leader/files", "/health", "/admin"]}


@app.get("/health")
def health(request: Request,
           authorization: str | None = Header(default=None)):
    """健康检查: 公网监听或无有效 send key 时只回 {status,
    service} 瘦身版 (不含名单/代理/计数/路径); 内网带有效
    send key 才回详细版。"""
    snap = MANAGER.snapshot()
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
            proxy = cfg.get("proxy")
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
        "upload": {"configured": any(
                       c.get("upload_key_hash") or c.get("upload_key")
                       for c in get_workers().values()),
                   "deliveries_dir": DELIVERIES_DIR},
        "reports": {"queued": REPORTS.queued_count()},
        "watchers": WATCHER.snapshot(),
    }


@app.get("/debug/inflight")
def debug_inflight(authorization: str | None = Header(default=None)):
    """调试用: 看当前各技师的在途 (按暗号记的 key + 派出时间)。
    需 send key。2026-12-08 1-48 排障临时加, 稳定后可删。"""
    _check_auth(authorization)
    with _IN_FLIGHT_LOCK:
        _prune_in_flight_locked(time.time())
        return {"in_flight": {wid: sorted(entries.keys())
                              for wid, entries in _IN_FLIGHT.items()}}


@app.post("/upload")
def upload(body: dict, request: Request,
           authorization: str | None = Header(default=None)):
    """工人交文件: {"worker": "<label>", "filename": "...",
    "content_base64": "..."} -> {"ok": true, "path": 宿主机绝对路径}。
    只要文件口, 不要任务 ID、不要回单逻辑、不要底账。"""
    label = body.get("worker", "")
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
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
    if len(data) > _max_file_bytes():
        raise HTTPException(status_code=413, detail="file too large")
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
    host_path = f"{label}/{filename}"
    log.info("upload ok worker=%s file=%s size=%d", label, filename, len(data))
    return {"ok": True, "path": host_path}


# --- 分片上传 (/upload-chunk + /upload-complete) ---
# 背景: 旧隧道代理会丢大 POST。2026-12-12 实测:
# 2.6MB 文件 (约 3.5MB JSON 体) 能过, 更大的 MP4 在约 50 分钟重试里一次
# 都到不了 NAS, 服务端无任何痕迹。分片 1MB 原始字节, 单片 base64 后
# 约 1.4MB JSON, 远低于已验证能过的体量, 留足余量。
# /upload 原接口一字不动, 小文件继续走它。
CHUNK_SIZE_MAX = 2 * 1024 * 1024   # 单分片解码后上限 2MB (硬拒)
CHUNK_TTL_S = 7 * 24 * 3600        # 未完成的暂存目录保留 7 天
                                   # (二进制断点续传窗口, 旧分片同享)
BIN_CHUNK_MAX = 8 * 1024 * 1024   # 二进制单片原始字节上限 8MiB
UPLOAD_ID_MAX_LEN = 128            # upload_id 长度上限 (ASCII)
# intervals 条数上限: 防客户端用大量 1 字节碎片把 meta 撑爆。
# 16GiB 按每片至少 256KiB 估算最多 65536 个不相交区间, 留 2 倍。
BIN_INTERVALS_MAX = 131072


def _max_file_bytes():
    """单文件总量配额 (可被测试调小模块级 MAX_FILE_BYTES)。"""
    try:
        v = int(MAX_FILE_BYTES)
    except (TypeError, ValueError):
        return 16 * 1024 * 1024 * 1024
    return v if v > 0 else 16 * 1024 * 1024 * 1024


def _chunk_total_max():
    """total_chunks 上限随总量配额收紧: 按每片至少 256KiB
    估算 (标准客户端 1MiB/片, 留 4 倍余量给小片客户端),
    封顶 65536 (16GiB / 256KiB, 随默认配额放大); 下限 1024
    保证小配额配置下正常分片流程仍走得通 (真正的总量拦截
    在 upload-complete 拼装处)。"""
    return max(1024, min(65536, math.ceil(
        _max_file_bytes() / (256 * 1024))))


CHUNK_TOTAL_MAX = _chunk_total_max()
# 首字符必须字母数字: 拒 "."/".."/".hidden" 这类点段, 防暂存
# 目录穿到 .chunks 之外; 其余仍是 [A-Za-z0-9._-] 纯 ASCII。
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _chunk_dir(label, upload_id):
    """分片暂存目录: DELIVERIES_DIR/<label>/.chunks/<upload_id>/。"""
    return os.path.join(DELIVERIES_DIR, label, ".chunks", upload_id)


def _valid_upload_id(upload_id):
    return (isinstance(upload_id, str)
            and 1 <= len(upload_id) <= UPLOAD_ID_MAX_LEN
            and bool(_UPLOAD_ID_RE.match(upload_id)))


# 二进制上传 per-upload 锁: 同一 (label, upload_id) 的 init/
# chunk/status/complete/prune 串行, 不同 upload 互不阻塞,
# 并行分片靠它保护 meta intervals 与 data.part 写入不打架。
_BIN_LOCKS = {}
_BIN_LOCKS_GUARD = threading.Lock()


def _bin_lock(label, upload_id):
    key = (label, upload_id)
    with _BIN_LOCKS_GUARD:
        lock = _BIN_LOCKS.get(key)
        if lock is None:
            lock = _BIN_LOCKS[key] = threading.Lock()
        return lock


def _valid_chunk_counts(chunk_index, total_chunks):
    """chunk_index/total_chunks 须为整数 (bool 不算), total_chunks
    1..CHUNK_TOTAL_MAX, chunk_index 在 [0, total_chunks) 内。"""
    if (isinstance(chunk_index, bool) or isinstance(total_chunks, bool)
            or not isinstance(chunk_index, int)
            or not isinstance(total_chunks, int)):
        return False
    if total_chunks < 1 or total_chunks > _chunk_total_max():
        return False
    return 0 <= chunk_index < total_chunks


def _prune_old_chunks():
    """best-effort: 清掉 .chunks 下超过 CHUNK_TTL_S (7 天) 的
    旧暂存目录 (旧 base64 分片与二进制暂存同享)。二进制暂存
    以 meta.json 的 mtime 为准 (每收一片 meta 原子重写, mtime
    即最后活动时间), 旧分片看目录 mtime。每次 /upload-chunk
    与 /upload-bin-init 时顺手跑一次; 正在被写的 upload (锁
    被占用) 跳过不删; 失败只记日志, 不影响本次上传。"""
    try:
        for label in os.listdir(DELIVERIES_DIR):
            chunks_root = os.path.join(DELIVERIES_DIR, label, ".chunks")
            if not os.path.isdir(chunks_root):
                continue
            now = time.time()
            for uid in os.listdir(chunks_root):
                d = os.path.join(chunks_root, uid)
                try:
                    if os.path.islink(d) or not os.path.isdir(d):
                        continue
                    meta_path = os.path.join(d, "meta.json")
                    stamp = os.path.getmtime(
                        meta_path if os.path.isfile(meta_path) else d)
                    if now - stamp <= CHUNK_TTL_S:
                        continue
                    lock = _bin_lock(label, uid)
                    if not lock.acquire(blocking=False):
                        continue  # 正在写, 本轮不删
                    try:
                        # 拿锁后复查: 等锁期间可能刚收了新片。
                        stamp = os.path.getmtime(
                            meta_path if os.path.isfile(meta_path) else d)
                        if now - stamp > CHUNK_TTL_S:
                            shutil.rmtree(d)
                            log.info("chunk prune label=%s upload_id=%s",
                                     label, uid)
                    finally:
                        lock.release()
                except Exception as e:  # noqa: BLE001
                    log.warning("chunk prune failed %s: %s", d, e)
    except Exception as e:  # noqa: BLE001
        log.warning("chunk prune failed: %s", e)


@app.post("/upload-chunk")
def upload_chunk(body: dict, request: Request,
                 authorization: str | None = Header(default=None)):
    """收一个分片: {"worker", "filename", "upload_id", "chunk_index",
    "total_chunks", "content_base64"} -> {"ok": true, "chunk_index", "size"}。
    鉴权与 /upload 同 key。分片写 DELIVERIES_DIR/<label>/.chunks/
    <upload_id>/NNNNNN.part; 同 index 重发直接覆盖 (幂等, 可断点续传)。
    单分片解码后超过 2MB 拒绝。"""
    label = body.get("worker", "")
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    if label not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")
    filename = _safe_filename(body.get("filename", ""))
    if not filename:
        raise HTTPException(status_code=400, detail="bad filename")
    upload_id = body.get("upload_id", "")
    if not _valid_upload_id(upload_id):
        raise HTTPException(status_code=400, detail="bad upload_id")
    chunk_index = body.get("chunk_index")
    total_chunks = body.get("total_chunks")
    if not _valid_chunk_counts(chunk_index, total_chunks):
        raise HTTPException(
            status_code=400,
            detail="bad chunk_index/total_chunks")
    content_b64 = body.get("content_base64", "")
    if not isinstance(content_b64, str) or not content_b64:
        raise HTTPException(status_code=400, detail="content_base64 required")
    try:
        data = base64.b64decode(content_b64, validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="bad base64")
    if len(data) > CHUNK_SIZE_MAX:
        raise HTTPException(status_code=400, detail="chunk too large")
    cdir = _chunk_dir(label, upload_id)
    if os.path.isfile(os.path.join(cdir, "meta.json")):
        # 该 upload_id 已被二进制上传占用, 两种协议不许混写。
        raise HTTPException(
            status_code=409,
            detail="upload_id in use by binary upload")
    try:
        os.makedirs(cdir, exist_ok=True)
        part = os.path.join(cdir, f"{chunk_index:06d}.part")
        tmp = part + f".tmp-{os.getpid()}-{threading.get_ident()}"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, part)
        _prune_old_chunks()
    except Exception as e:  # noqa: BLE001
        log.error("upload-chunk failed worker=%s file=%s upload_id=%s "
                  "chunk=%d: %s", label, filename, upload_id, chunk_index, e)
        raise HTTPException(status_code=500, detail="write failed")
    log.info("upload-chunk ok worker=%s file=%s upload_id=%s chunk=%d/%d "
             "size=%d", label, filename, upload_id, chunk_index,
             total_chunks, len(data))
    return {"ok": True, "chunk_index": chunk_index, "size": len(data)}


@app.post("/upload-complete")
def upload_complete(body: dict, request: Request,
                    authorization: str | None = Header(default=None)):
    """合片: {"worker", "filename", "upload_id", "total_chunks", "sha256"}。
    缺片时返回 {"ok": false, "missing": [...]} (HTTP 200, 客户端只补缺的
    片再调一次 complete); 齐了就按序拼成 tmp 文件、算 sha256 校验 (不对
    就删文件报 400)、os.replace 原子落盘 (与 /upload 同写法)、清掉
    chunk 目录, 返回 {"ok": true, "path", "size"}, 并打一条与 /upload
    同格式的 "upload ok" 日志。"""
    label = body.get("worker", "")
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    if label not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")
    filename = _safe_filename(body.get("filename", ""))
    if not filename:
        raise HTTPException(status_code=400, detail="bad filename")
    upload_id = body.get("upload_id", "")
    if not _valid_upload_id(upload_id):
        raise HTTPException(status_code=400, detail="bad upload_id")
    total_chunks = body.get("total_chunks")
    if (isinstance(total_chunks, bool)
            or not isinstance(total_chunks, int)
            or total_chunks < 1 or total_chunks > _chunk_total_max()):
        raise HTTPException(status_code=400, detail="bad total_chunks")
    sha256 = body.get("sha256", "")
    if (not isinstance(sha256, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256)):
        raise HTTPException(status_code=400, detail="bad sha256")
    cdir = _chunk_dir(label, upload_id)
    if os.path.isfile(os.path.join(cdir, "meta.json")):
        raise HTTPException(
            status_code=409,
            detail="upload_id in use by binary upload")
    missing = [i for i in range(total_chunks)
               if not os.path.isfile(os.path.join(cdir, f"{i:06d}.part"))]
    # 总量配额: 已到分片总和超配额就拒绝并清理暂存 (哪怕还缺
    # 片, 拼出来也必然超配额, 留着只占盘)。
    missing_set = set(missing)
    staged = sum(os.path.getsize(os.path.join(cdir, f"{i:06d}.part"))
                 for i in range(total_chunks) if i not in missing_set)
    if staged > _max_file_bytes():
        shutil.rmtree(cdir, ignore_errors=True)
        raise HTTPException(status_code=413, detail="file too large")
    if missing:
        return {"ok": False, "missing": missing}
    dest_dir = os.path.join(DELIVERIES_DIR, label)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, filename)
        tmp = dest + f".tmp-{os.getpid()}-{threading.get_ident()}"
        h = hashlib.sha256()
        written = 0
        with open(tmp, "wb") as out:
            for i in range(total_chunks):
                with open(os.path.join(cdir, f"{i:06d}.part"), "rb") as pf:
                    while True:
                        block = pf.read(1024 * 1024)
                        if not block:
                            break
                        written += len(block)
                        if written > _max_file_bytes():
                            # 拼装途中超配额 (分片被并发改大等):
                            # 删 tmp + 清暂存, 报 413。
                            out.close()
                            os.remove(tmp)
                            shutil.rmtree(cdir, ignore_errors=True)
                            raise HTTPException(
                                status_code=413, detail="file too large")
                        h.update(block)
                        out.write(block)
        if h.hexdigest() != sha256.lower():
            os.remove(tmp)
            raise HTTPException(status_code=400, detail="sha256 mismatch")
        os.replace(tmp, dest)
        size = os.path.getsize(dest)
        shutil.rmtree(cdir, ignore_errors=True)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.error("upload-complete failed worker=%s file=%s upload_id=%s: %s",
                  label, filename, upload_id, e)
        raise HTTPException(status_code=500, detail="write failed")
    host_path = f"{label}/{filename}"
    log.info("upload ok worker=%s file=%s size=%d", label, filename, size)
    return {"ok": True, "path": host_path, "size": size}


# --- 二进制并行分片上传 (/upload-bin-*) ---
# 背景: base64 JSON 分片有 33% 膨胀且只能串行小片, 大文件
# (成片原片等) 太慢。2026-12-15 DBOND 批准二进制并行分片 +
# 断点续传直连 NAS: 客户端先 init 声明 size/sha256, 再并行
# 按 offset 发原始字节片 (单片上限 8MiB, 每片带 X-Chunk-Sha256
# 先验后写), 服务端把片直接写进预分配的 sparse data.part 并
# 在 meta.json 里记已收 intervals ([start, end) 半开区间,
# 已合并排序); 断线重连同参数再 init 即拿到 intervals, 只补
# 缺口; complete 缺片回 missing intervals, 齐了流式验全文件
# SHA256 后 os.replace 原子落盘。暂存复用旧分片目录
# DELIVERIES_DIR/<label>/.chunks/<upload_id>/ (内含 meta.json +
# data.part), 与旧协议靠 meta.json 存在与否互斥 (同 upload_id
# 混用报 409)。旧 /upload、/upload-chunk、/upload-complete
# 一字不动保留兼容。鉴权与 /upload 同: 专属 key 只认本人。


def _require_registered_label(label):
    if label not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")


def _valid_sha256_hex(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9a-fA-F]{64}", value))


def _parse_bin_fields(body):
    """校验 init/complete 共用字段, 返回 (filename, upload_id,
    size, sha256小写)。size 超配额 413, 其余不合法 400。"""
    filename = _safe_filename(body.get("filename", ""))
    if not filename:
        raise HTTPException(status_code=400, detail="bad filename")
    upload_id = body.get("upload_id", "")
    if not _valid_upload_id(upload_id):
        raise HTTPException(status_code=400, detail="bad upload_id")
    size = body.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise HTTPException(status_code=400, detail="bad size")
    if size > _max_file_bytes():
        raise HTTPException(status_code=413, detail="file too large")
    sha256 = body.get("sha256", "")
    if not _valid_sha256_hex(sha256):
        raise HTTPException(status_code=400, detail="bad sha256")
    return filename, upload_id, size, sha256.lower()


def _merge_intervals(intervals, size):
    """校验并合并 intervals: 每条须 [start, end) 整数半开区间
    且 0 <= start < end <= size, 条数不超 BIN_INTERVALS_MAX;
    排序后合并重叠/相邻。任何伪造/越界条目抛 ValueError,
    调用方据此拒收, 不让坏 meta 把 complete 骗过去。"""
    if not isinstance(intervals, (list, tuple)) \
            or len(intervals) > BIN_INTERVALS_MAX:
        raise ValueError("bad intervals")
    norm = []
    for iv in intervals:
        if not isinstance(iv, (list, tuple)) or len(iv) != 2:
            raise ValueError("bad interval")
        start, end = iv
        if (isinstance(start, bool) or isinstance(end, bool)
                or not isinstance(start, int)
                or not isinstance(end, int)
                or start < 0 or end <= start or end > size):
            raise ValueError("bad interval")
        norm.append((start, end))
    norm.sort()
    merged = []
    for start, end in norm:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return merged


def _received_bytes(received):
    return sum(end - start for start, end in received)


def _missing_intervals(received, size):
    """received (已合并) 的补集, 同样 [start, end) 半开区间。"""
    missing = []
    cursor = 0
    for start, end in received:
        if start > cursor:
            missing.append([cursor, start])
        cursor = max(cursor, end)
    if cursor < size:
        missing.append([cursor, size])
    return missing


def _bin_meta_path(cdir):
    return os.path.join(cdir, "meta.json")


def _bin_data_path(cdir):
    return os.path.join(cdir, "data.part")


def _read_bin_meta(cdir):
    """读 meta.json 并全量校验归一化; 不存在返回 None, 内容
    损坏/被伪造抛 ValueError (调用方报 409, 客户端换新
    upload_id 重传, 不拿坏状态继续)。"""
    path = _bin_meta_path(cdir)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception as e:  # noqa: BLE001
        raise ValueError("corrupt meta") from e
    if not isinstance(meta, dict):
        raise ValueError("corrupt meta")
    filename = _safe_filename(meta.get("filename", ""))
    size = meta.get("size")
    sha256 = meta.get("sha256", "")
    if (not filename or filename != meta.get("filename")
            or isinstance(size, bool) or not isinstance(size, int)
            or size < 1 or not _valid_sha256_hex(sha256)):
        raise ValueError("corrupt meta")
    received = _merge_intervals(meta.get("received"), size)
    created = meta.get("created")
    return {
        "filename": filename,
        "size": size,
        "sha256": sha256.lower(),
        "received": received,
        "created": created if isinstance(created, (int, float))
        and not isinstance(created, bool) else time.time(),
        "updated": meta.get("updated")
        if isinstance(meta.get("updated"), (int, float))
        and not isinstance(meta.get("updated"), bool) else time.time(),
    }


def _fsync_dir(path):
    """best-effort fsync 目录, 让 rename 落盘更稳; 不支持就跳过。"""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _write_bin_meta(cdir, meta):
    """meta 原子写: tmp 写满 + fsync 后 os.replace, 并刷新
    updated (prune 看 meta mtime 判活动)。调用方须持 per-upload
    锁。"""
    meta["updated"] = time.time()
    path = _bin_meta_path(cdir)
    tmp = path + f".tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(cdir)


def _disk_free_bytes(path):
    """path 所在文件系统剩余字节; path 不存在时向上找已存在
    的祖先。取不到返回 None (不拦, 真写失败时再报)。"""
    p = os.path.abspath(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def _check_disk_space(label, needed):
    """剩余空间装不下还差的字节数就 507, 别传到一半才爆盘。
    sparse 预分配不占实盘, 所以按未收字节数估。"""
    free = _disk_free_bytes(os.path.join(DELIVERIES_DIR, label))
    if free is not None and free < needed:
        raise HTTPException(
            status_code=507, detail="insufficient storage")


def _bin_meta_or_404(cdir):
    try:
        meta = _read_bin_meta(cdir)
    except ValueError:
        raise HTTPException(
            status_code=409, detail="upload staging corrupt")
    if meta is None:
        raise HTTPException(status_code=404, detail="upload not found")
    return meta


@app.post("/upload-bin-init")
def upload_bin_init(body: dict, request: Request,
                    authorization: str | None = Header(default=None)):
    """开/续一个二进制上传: {"worker", "filename", "upload_id",
    "size", "sha256"} -> {"ok", "received": [[s, e), ...],
    "size", "received_bytes"}。幂等: 同参数重 init 返回已收
    intervals (断点续传只补缺口); 同 upload_id 参数冲突 409;
    size 超配额 413; 磁盘装不下 507。新开时 data.part 预分配
    sparse 到 size, meta.json 记声明与 intervals。"""
    label = body.get("worker", "") if isinstance(body, dict) else ""
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    _require_registered_label(label)
    filename, upload_id, size, sha256 = _parse_bin_fields(body)
    _prune_old_chunks()
    cdir = _chunk_dir(label, upload_id)
    with _bin_lock(label, upload_id):
        try:
            meta = _read_bin_meta(cdir)
        except ValueError:
            raise HTTPException(
                status_code=409, detail="upload staging corrupt")
        if meta is not None:
            if (meta["filename"] != filename or meta["size"] != size
                    or meta["sha256"] != sha256):
                raise HTTPException(
                    status_code=409,
                    detail="upload_id already used with other params")
            data_path = _bin_data_path(cdir)
            if not os.path.isfile(data_path) \
                    or os.path.getsize(data_path) != size:
                raise HTTPException(
                    status_code=409, detail="upload staging corrupt")
            _check_disk_space(
                label, size - _received_bytes(meta["received"]))
            try:
                _write_bin_meta(cdir, meta)  # 刷新活动时间防 prune
            except OSError as e:
                log.error("upload-bin-init failed worker=%s file=%s "
                          "upload_id=%s: %s",
                          label, filename, upload_id, e)
                raise HTTPException(
                    status_code=500, detail="write failed")
            log.info("upload-bin-init resume worker=%s file=%s "
                     "upload_id=%s size=%d received=%d",
                     label, filename, upload_id, size,
                     _received_bytes(meta["received"]))
            return {"ok": True, "received": meta["received"],
                    "size": size,
                    "received_bytes": _received_bytes(meta["received"])}
        if os.path.isdir(cdir) and os.listdir(cdir):
            # 无 meta 但目录里有东西: 旧 base64 分片占着这个
            # upload_id (或上次 init 半途崩了留的 data.part,
            # 那种只有 data.part 一个文件, 允许覆盖重开)。
            if os.listdir(cdir) != ["data.part"]:
                raise HTTPException(
                    status_code=409,
                    detail="upload_id already in use")
        _check_disk_space(label, size)
        now = time.time()
        meta = {"filename": filename, "size": size, "sha256": sha256,
                "received": [], "created": now, "updated": now}
        try:
            os.makedirs(cdir, exist_ok=True)
            # 先建 data.part 再写 meta: 崩在中间只留孤儿
            # data.part, 重 init 可覆盖; 反过来 meta 指向
            # 不存在的数据文件就只能报 corrupt 了。
            with open(_bin_data_path(cdir), "wb") as f:
                f.truncate(size)  # sparse 预分配, 不占实盘
            _write_bin_meta(cdir, meta)
        except OSError as e:
            shutil.rmtree(cdir, ignore_errors=True)
            log.error("upload-bin-init failed worker=%s file=%s "
                      "upload_id=%s: %s", label, filename, upload_id, e)
            if e.errno == 28:  # ENOSPC
                raise HTTPException(
                    status_code=507, detail="insufficient storage")
            raise HTTPException(status_code=500, detail="write failed")
        log.info("upload-bin-init ok worker=%s file=%s upload_id=%s "
                 "size=%d", label, filename, upload_id, size)
        return {"ok": True, "received": [], "size": size,
                "received_bytes": 0}


@app.post("/upload-bin-status")
def upload_bin_status(body: dict, request: Request,
                      authorization: str | None = Header(default=None)):
    """查进度: {"worker", "upload_id"} -> {"ok", "received",
    "size", "received_bytes", "filename", "sha256"}; 不存在 404。"""
    label = body.get("worker", "") if isinstance(body, dict) else ""
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    _require_registered_label(label)
    upload_id = body.get("upload_id", "")
    if not _valid_upload_id(upload_id):
        raise HTTPException(status_code=400, detail="bad upload_id")
    cdir = _chunk_dir(label, upload_id)
    with _bin_lock(label, upload_id):
        meta = _bin_meta_or_404(cdir)
        return {"ok": True, "received": meta["received"],
                "size": meta["size"],
                "received_bytes": _received_bytes(meta["received"]),
                "filename": meta["filename"],
                "sha256": meta["sha256"]}


@app.post("/upload-bin-chunk")
def upload_bin_chunk(request: Request,
                     payload: bytes = Body(default=b""),
                     worker: str = "", upload_id: str = "",
                     offset: str = "",
                     authorization: str | None = Header(default=None),
                     x_chunk_sha256: str | None = Header(default=None)):
    """收一个二进制片: POST /upload-bin-chunk?worker=<label>
    &upload_id=&offset=, header X-Chunk-Sha256, body 原始字节
    (上限 8MiB, BODY_LIMITS 中间件先拦)。片哈希对不上 400
    不落盘; offset/length 超出声明 size 400; 验过才按 offset
    写 data.part 并合并 intervals 更新 meta (同 upload 串行
    加锁, 不同 upload 并行)。同区间重发直接覆盖 (幂等)。
    -> {"ok", "offset", "length", "received_bytes"}。"""
    label = worker
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    _require_registered_label(label)
    if not _valid_upload_id(upload_id):
        raise HTTPException(status_code=400, detail="bad upload_id")
    # offset 只收纯十进制且限长: 防负数/科学计数/超长数字串。
    if not re.fullmatch(r"[0-9]{1,20}", offset or ""):
        raise HTTPException(status_code=400, detail="bad offset")
    offset_int = int(offset)
    if not _valid_sha256_hex(x_chunk_sha256 or ""):
        raise HTTPException(
            status_code=400, detail="bad X-Chunk-Sha256")
    if not payload:
        raise HTTPException(status_code=400, detail="empty chunk")
    if len(payload) > BIN_CHUNK_MAX:
        raise HTTPException(status_code=413, detail="chunk too large")
    # 写盘前先验片哈希: 坏片不进 data.part, intervals 不记。
    if not secrets.compare_digest(
            hashlib.sha256(payload).hexdigest(),
            x_chunk_sha256.lower()):
        raise HTTPException(
            status_code=400, detail="chunk sha256 mismatch")
    cdir = _chunk_dir(label, upload_id)
    with _bin_lock(label, upload_id):
        meta = _bin_meta_or_404(cdir)
        size = meta["size"]
        # 防溢出: 先比 offset 再比剩余长度, 不做可能溢出的加法
        # (Python int 不溢出, 但语义上把越界挡在写盘前)。
        if offset_int > size or len(payload) > size - offset_int:
            raise HTTPException(
                status_code=400, detail="chunk out of range")
        try:
            received = _merge_intervals(
                meta["received"] + [[offset_int,
                                      offset_int + len(payload)]],
                size)
        except ValueError:
            raise HTTPException(
                status_code=400, detail="too many intervals")
        try:
            with open(_bin_data_path(cdir), "r+b") as f:
                f.seek(offset_int)
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            # 数据落盘后才记 intervals: meta 记了就必须真有。
            meta["received"] = received
            _write_bin_meta(cdir, meta)
        except OSError as e:
            log.error("upload-bin-chunk failed worker=%s upload_id=%s "
                      "offset=%d: %s", label, upload_id, offset_int, e)
            if e.errno == 28:  # ENOSPC
                raise HTTPException(
                    status_code=507, detail="insufficient storage")
            raise HTTPException(status_code=500, detail="write failed")
        received_bytes = _received_bytes(received)
    log.info("upload-bin-chunk ok worker=%s upload_id=%s offset=%d "
             "length=%d received=%d/%d",
             label, upload_id, offset_int, len(payload),
             received_bytes, size)
    return {"ok": True, "offset": offset_int,
            "length": len(payload), "received_bytes": received_bytes}


@app.post("/upload-bin-complete")
def upload_bin_complete(body: dict, request: Request,
                        authorization: str | None = Header(default=None)):
    """收尾: {"worker", "filename", "upload_id", "size",
    "sha256"}。缺片返回 {"ok": false, "missing": [[s, e), ...]}
    (HTTP 200, 客户端只补缺口再调); 参数与 init 声明不一致
    409; 齐了流式算全文件 SHA256, 对不上 400 且保留暂存
    (可重发坏片覆盖); 对上 os.replace 原子落盘到
    DELIVERIES_DIR/<label>/<filename>, 清暂存, 返回
    {"ok", "path", "size"} 并打与 /upload 同格式的 upload ok
    日志。per-upload 锁串行 complete, 并发重复 complete
    只有一个成功, 其余见暂存已清报 404。"""
    label = body.get("worker", "") if isinstance(body, dict) else ""
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    _require_registered_label(label)
    filename, upload_id, size, sha256 = _parse_bin_fields(body)
    cdir = _chunk_dir(label, upload_id)
    with _bin_lock(label, upload_id):
        meta = _bin_meta_or_404(cdir)
        if (meta["filename"] != filename or meta["size"] != size
                or meta["sha256"] != sha256):
            raise HTTPException(
                status_code=409,
                detail="params differ from upload-bin-init")
        missing = _missing_intervals(meta["received"], size)
        if missing:
            return {"ok": False, "missing": missing,
                    "received_bytes": _received_bytes(meta["received"]),
                    "size": size}
        data_path = _bin_data_path(cdir)
        dest_dir = os.path.join(DELIVERIES_DIR, label)
        dest = os.path.join(dest_dir, filename)
        try:
            if not os.path.isfile(data_path) \
                    or os.path.getsize(data_path) != size:
                raise HTTPException(
                    status_code=409, detail="upload staging corrupt")
            h = hashlib.sha256()
            with open(data_path, "rb") as f:
                while True:
                    block = f.read(1024 * 1024)
                    if not block:
                        break
                    h.update(block)
            if not secrets.compare_digest(h.hexdigest(), sha256):
                raise HTTPException(
                    status_code=400, detail="sha256 mismatch")
            os.makedirs(dest_dir, exist_ok=True)
            if os.path.isdir(dest):
                raise HTTPException(
                    status_code=409,
                    detail="filename is an existing directory")
            os.replace(data_path, dest)
            _fsync_dir(dest_dir)
            shutil.rmtree(cdir, ignore_errors=True)
        except HTTPException:
            raise
        except OSError as e:
            log.error("upload-bin-complete failed worker=%s file=%s "
                      "upload_id=%s: %s",
                      label, filename, upload_id, e)
            if e.errno == 28:  # ENOSPC
                raise HTTPException(
                    status_code=507, detail="insufficient storage")
            raise HTTPException(status_code=500, detail="write failed")
        # 暂存已清, 锁条目一并回收 (仍持锁时摘, 后来者新建锁
        # 只会看到暂存不存在报 404, 不会与本次落盘打架)。
        with _BIN_LOCKS_GUARD:
            _BIN_LOCKS.pop((label, upload_id), None)
    host_path = f"{label}/{filename}"
    log.info("upload ok worker=%s file=%s size=%d", label, filename, size)
    return {"ok": True, "path": host_path, "size": size}


@app.get("/download")
def download(request: Request, worker: str = "", filename: str = "",
             authorization: str | None = Header(default=None)):
    """技师取文件: GET /download?worker=<label>&filename=<name>
    -> 文件本身 (FileResponse)。鉴权与 /upload 同 key (全局上传 key,
    技师已有, 不新发 key)。只读 /deliveries/<label>/ 下的文件,
    文件名经 _safe_filename 清洗, 防穿目录。
    拼片、跨技师取素材就靠这个口 (2026-12-08 刑天成片 1-57 卡住:
    汇合技师下不来别家技师的镜头文件, /download 当时是 404)。"""
    # 专属 key 允许跨技师按精确文件名取素材 (受控规则, 鉴权
    # 处记日志); 全局 key 只在内网可用。
    _check_upload_auth(authorization, worker,
                       public=_is_public_request(request),
                       allow_cross_worker=True)
    if worker not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")
    fname = _safe_filename(filename)
    if not fname:
        raise HTTPException(status_code=400, detail="bad filename")
    path = os.path.join(DELIVERIES_DIR, worker, fname)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="file not found")
    log.info("download ok worker=%s file=%s size=%d", worker, fname,
             os.path.getsize(path))
    return FileResponse(path, filename=fname)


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
    """技师凭一次性入编口令取专属上传 key: {"token": "<口令>"}
    -> {"ok": true, "upload_key": "<专属 key>", "worker": "<label>",
    "access_mode", "musehub_url", "proxy"}。
    口令 10 分钟有效、用一次作废, 服务端只存哈希。不用 Bearer
    鉴权, 口令本身就是凭证 (高熵、一次性、短有效期)。兑换时
    现签发该技师的专属 key (只存哈希, 明文只返回这一次),
    不再返回全局 key; 旧专属 key 随即失效。技师存进
    ~/.musehub/upload-key.txt (600 权限), 不要发聊天。
    技师已不存在时报 409 且不核销口令 (有效期内把技师加回来
    还能再兑); 核销与发 key 在同一把锁内完成, 并发兑换同一
    口令只有一个能成功。口令本身不记日志; 无效统一报
    invalid or expired, 不区分原因。"""
    token = body.get("token", "")
    with _onboard_tokens_lock:
        rec = _peek_onboard_token(token)
        if not rec:
            raise HTTPException(status_code=401,
                                detail="invalid or expired token")
        workers = get_workers()
        wid = rec.get("worker")
        if wid not in workers:
            # 兼容旧记录 worker 存的是 label 的情况
            wid = next((w for w, c in workers.items()
                        if c.get("label") == rec.get("label")), None)
        if wid is None:
            raise HTTPException(status_code=409,
                                detail="worker no longer exists")
        if not _redeem_onboard_token(token):
            raise HTTPException(status_code=401,
                                detail="invalid or expired token")
        key = issue_worker_upload_key(wid)
        if not key:
            # 极小概率: 核销后技师被并发删除。口令已核销,
            # 需后台重新签发口令 (技师加回来后走新口令)。
            raise HTTPException(status_code=409,
                                detail="worker no longer exists")
        label = get_workers()[wid]["label"]
    eff = effective_access()
    log.info("onboard token redeemed for worker %s", label)
    return {"ok": True, "upload_key": key, "worker": label,
            "worker_id": wid, "access_mode": eff["mode"],
            "musehub_url": eff["url"], "proxy": eff["proxy"]}


@app.post("/leader/bootstrap")
def leader_bootstrap(body: dict):
    """领队凭一次性口令兑换配置: {"token": "<口令>"} 一次返回
    {send_key, musehub_url, package{filename, version, sha256, size,
    download_path, content_base64(小包内联)}, workers(脱敏名册, 仅
    ID/名字), dashboard_enabled: false, confirm_path, download_path}。
    口令 30 分钟有效、用一次作废、绑定领队账号、与技师口令分作用域;
    服务端只存哈希。兑换即失效。发送 key 只经本口返回一次,
    不进安装单文本、不记日志。包缺失时报 503 且不核销口令。
    不含天上人间 (dashboard_enabled 恒 false)。"""
    # 包约定 body {"code": ...}; token 作别名兼容。
    token = body.get("code") or body.get("token", "")
    rec = _peek_leader_token(token)
    if not rec:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    leader = load_leader_record()
    if not leader.get("account_id") \
            or leader.get("account_id") != rec.get("account_id"):
        raise HTTPException(
            status_code=401,
            detail="token does not match current leader")
    try:
        pkg = build_leader_package()
    except LeaderPackageError as e:
        log.warning("leader bootstrap refused: %s", e)
        raise HTTPException(status_code=503, detail=str(e))
    key = get_send_key()
    if not key:
        raise HTTPException(status_code=503, detail="send key not configured")
    # 一切就绪才核销; 并发兑换同一口令只有一个能走到返回。
    if not _consume_leader_token(token):
        raise HTTPException(status_code=401, detail="invalid or expired token")
    log.info("leader bootstrap token redeemed for %s", rec.get("label"))
    package = {"filename": pkg["filename"], "version": pkg["version"],
               "sha256": pkg["sha256"], "size": pkg["size"],
               "download_path": "/leader/package",
               "content_base64": (
                   base64.b64encode(pkg["data"]).decode("ascii")
                   if pkg["size"] <= LEADER_PACKAGE_INLINE_MAX else None)}
    eff = effective_access()
    musehub_url = eff["url"]
    roster = leader_roster()
    return {"ok": True,
            "leader": {"account_id": rec.get("account_id"),
                       "label": leader.get("label") or rec.get("label")},
            "send_key": key,
            "musehub_url": musehub_url,
            "access_mode": eff["mode"],
            "roster": roster,
            "workers": roster,
            "dashboard": False,
            "dashboard_enabled": False,
            "package_version": pkg["version"],
            "package": package,
            # 领队 VM 访问 musehub 的代理: 恒为空串
            # (直连公网地址, 不走隧道代理)。
            "proxy": eff["proxy"],
            # fetch_file.py 用: {worker} 可填 roster id 或名字, {filename} 文件名。
            "file_url_template":
                "{musehub_url}/files/{worker}/{filename}",
            "confirm_path": "/leader/confirm",
            "download_path": "/leader/download"}


@app.post("/leader/confirm")
def leader_confirm(body: dict,
                   authorization: str | None = Header(default=None)):
    """领队装完确认: Header Bearer <send_key>,
    {"account_id"(可选), "version"/"package_version"(可选),
     "result": "ok"|"failed", "detail"(可选)}。
    ok -> 后台状态变已配置; failed -> 失败 (可重派安装单)。"""
    _check_auth(authorization)
    leader = load_leader_record()
    aid = leader.get("account_id")
    if not aid:
        raise HTTPException(status_code=409, detail="no leader configured")
    given = str(body.get("account_id") or "").strip()
    if given and given != aid:
        raise HTTPException(
            status_code=403, detail="account_id does not match leader")
    # 包约定 body {"version", "ok", "detail"}; result 作别名兼容。
    if isinstance(body.get("ok"), bool):
        result = "ok" if body["ok"] else "failed"
    else:
        result = str(body.get("result") or "ok").strip().lower()
    if result not in ("ok", "failed"):
        raise HTTPException(
            status_code=400, detail="result must be ok or failed")
    version = body.get("package_version") or body.get("version") or ""
    if not isinstance(version, str):
        version = str(version)
    detail = body.get("detail") or ""
    if not isinstance(detail, str):
        detail = str(detail)
    state = set_leader_config_state(
        "configured" if result == "ok" else "failed",
        detail=detail or ("领队已确认配置完成" if result == "ok"
                          else "领队回报配置失败"),
        package_version=version[:100] or None, account_id=aid)
    if state is None:
        raise HTTPException(status_code=409, detail="leader changed")
    log.info("leader confirm result=%s version=%s", result, version[:100])
    return {"ok": True, "leader": {"account_id": aid,
                                   "label": leader.get("label")},
            **state}


@app.get("/leader/package")
def leader_package(authorization: str | None = Header(default=None),
                   x_leader_code: str | None = Header(default=None)):
    """领队下载配置包 zip。两种鉴权:
    - Header Bearer <send_key> (已配置领队更新包);
    - Header X-Leader-Code: <一次性口令> (安装第一步拉包用, 只校验
      不核销, 口令留给 install.py 随后 bootstrap 兑换; 口令走 header
      不进 URL, 避免落进访问日志)。
    与 bootstrap/安装单里的 sha256 对应 (确定性打包); 包缺失报 503。"""
    if x_leader_code:
        rec = _peek_leader_token(x_leader_code)
        leader = load_leader_record()
        if not rec or leader.get("account_id") != rec.get("account_id"):
            raise HTTPException(status_code=401,
                                detail="invalid or expired code")
    else:
        _check_auth(authorization)
    try:
        pkg = build_leader_package()
    except LeaderPackageError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return Response(content=pkg["data"], media_type="application/zip",
                    headers={
                        "Content-Disposition":
                            f'attachment; filename="{pkg["filename"]}"',
                        "X-Package-Sha256": pkg["sha256"],
                        "X-Package-Version": pkg["version"]})


@app.get("/leader/download")
def leader_download(worker: str = "", filename: str = "", path: str = "",
                    authorization: str | None = Header(default=None)):
    """领队取交付文件: Header Bearer <send_key> (技师 /download 不变)。
    两种问法: ?worker=<label>&filename=<name> (与技师口同款), 或
    ?path=<label>/<文件名> (可带子目录)。只读交付目录, 防路径穿越。"""
    _check_auth(authorization)
    if path:
        target = resolve_leader_delivery_path(path)
        if not target:
            raise HTTPException(status_code=404, detail="file not found")
        return FileResponse(target, filename=os.path.basename(target))
    label = _resolve_worker_label(worker)
    if not label:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered worker id or label")
    fname = _safe_filename(filename)
    if not fname:
        raise HTTPException(status_code=400, detail="bad filename")
    target = resolve_leader_delivery_path(f"{label}/{fname}")
    if not target:
        raise HTTPException(status_code=404, detail="file not found")
    log.info("leader download ok worker=%s file=%s size=%d",
             label, fname, os.path.getsize(target))
    return FileResponse(target, filename=fname)


@app.get("/leader/files")
def leader_files(worker: str = "",
                 authorization: str | None = Header(default=None)):
    """领队列某技师交付目录: Header Bearer <send_key>,
    ?worker=<label> -> {files: [{filename, size, mtime}]} (只列顶层,
    不含 .chunks 暂存)。"""
    _check_auth(authorization)
    label = _resolve_worker_label(worker)
    if not label:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered worker id or label")
    base = os.path.join(DELIVERIES_DIR, label)
    files = []
    try:
        for name in sorted(os.listdir(base)):
            full = os.path.join(base, name)
            if name == ".chunks" or not os.path.isfile(full) \
                    or os.path.islink(full):
                continue
            st = os.stat(full)
            files.append({"filename": name, "size": st.st_size,
                          "mtime": st.st_mtime})
    except FileNotFoundError:
        files = []
    return {"ok": True, "worker": label, "files": files}


@app.get("/files/{worker}/{filename}")
def leader_file_by_path(worker: str, filename: str,
                        authorization: str | None = Header(default=None)):
    """领队取交付文件 (路径版): GET /files/<worker id或名字>/<文件名>,
    Header Bearer <send_key>。bootstrap 下发的 file_url_template 指向
    这里, fetch_file.py 据此取文件核大小。只读交付目录, 防穿越。"""
    _check_auth(authorization)
    label = _resolve_worker_label(worker)
    if not label:
        raise HTTPException(status_code=404, detail="file not found")
    fname = _safe_filename(filename)
    if not fname:
        raise HTTPException(status_code=400, detail="bad filename")
    target = resolve_leader_delivery_path(f"{label}/{fname}")
    if not target:
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(target, filename=fname)


def _maybe_mark_installed(label, code, result, filename):
    """安装单自测完成时记 installed: 传完 resident-test.txt 且结果
    以“已传完”开头, 说明两个常驻脚本已装好并跑通。code 不再参与
    判断 (暗号已从流程里拿掉, code 只是参考值)。写 workers.json
    的 installed 标记 (按 wid, 改名不受影响); 写失败只记日志,
    绝不影响回单本身。"""
    try:
        if filename == "resident-test.txt" \
                and (result or "").startswith("已传完"):
            workers = get_workers()
            wid = next((w for w, c in workers.items()
                        if c.get("label") == label), None)
            if wid and not workers[wid].get("installed"):
                workers[wid]["installed"] = True
                save_workers_config(workers)
                log.info("worker %s install verified, marked installed", label)
    except Exception as e:  # noqa: BLE001
        log.warning("mark installed failed for %s: %s", label, e)


@app.post("/report")
def report(body: dict, request: Request,
           authorization: str | None = Header(default=None)):
    """工人推回单: {"worker": "<label>", "code": "<参考值>" (可选),
    "result": "<简短结果>", "file": "<文件名>" (可选)}
    -> {"ok": true, "id": "<report id>", "duplicate": false}。
    鉴权与 /upload 同 key (技师专属 upload key, 工人已有)。
    code 不再是匹配键, 只是参考值 (过渡期固定"回复", 缺了/空了也收,
    默认记"回复"); 回单按人 (worker label) 匹配。同一 (worker, code, result)
    重复推只记一次 (id 去重, duplicate=true)。
    只要回单口, 不要任务 ID、不要底账。"""
    label = body.get("worker", "")
    _check_upload_auth(authorization, label,
                       public=_is_public_request(request))
    if label not in {c["label"] for c in get_workers().values()}:
        raise HTTPException(
            status_code=400,
            detail="worker must be a registered label (e.g. 88号技师)")
    code = body.get("code", "")
    if not isinstance(code, str) or not code.strip():
        code = "回复"
    else:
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
        _mark_task_reported(label, code)  # 新回单才销在途, 重复回单不销
        _maybe_mark_installed(label, code, result, filename or None)
    return {"ok": True, "id": rid, "duplicate": not is_new}


@app.get("/reports")
def reports(authorization: str | None = Header(default=None),
            peek: bool = False, archive: bool = False):
    """领队取工人推回的回单。默认排空队列 (领队处理时取走);
    ?peek=1 只读不排空, 供探测器轮询用 (与 /replies 同款语义,
    否则探测会把回单取走, 领队再取就没了)。
    ?archive=1 只读返回已排空回单归档 (不排空、不改状态),
    供 drain 响应在路上丢失时取回正文恢复; 与 peek 同传时
    archive 优先。公网白名单只认方法+路径, query 参数不影响放行。"""
    _check_auth(authorization)
    if archive:
        out = REPORTS.archived()
    elif peek:
        out = REPORTS.peek()
    else:
        out = REPORTS.drain()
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
            "installed": bool(cfg.get("installed")),
            # 只给布尔, 哈希/明文绝不返回给领队。
            "has_upload_key": bool(cfg.get("upload_key_hash")
                                   or cfg.get("upload_key")),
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
        # account_id / installed 不在 payload 里时从现存配置保留
        # (面板 round-trip 不洗掉关联与安装标记)。专属 key 的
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
            "installed": bool(it["installed"]) if "installed" in it
            else bool(existing.get("installed"))}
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


# /send 幂等缓存: {(worker, idempotency_key): {state, expires_at,
# message_hash, status, body}}。10 分钟内同 key+worker 重复请求
# 返回缓存结果不重复发 (含失败结果, 幂等语义); 进行中的重复
# 请求等第一条完成再返回同一结果。无 idempotency_key 行为不变。
SEND_IDEMPOTENCY_TTL_S = 600
_send_idem = {}
_send_idem_cond = threading.Condition()


def _do_send(worker, message, body):
    """实际发送一遍, 返回 (status, dict)。"""
    # 观察器已撤 (2026-12-08): WATCHER_ENABLED=False, 这里不再挂页。
    # watch 参数保留兼容, 但总开关关着时不起作用。回单只走 POST /report;
    # 文件类单子传完后由常驻脚本再推一条"已传完"回单, 领队凭回单取文件。
    if WATCHER_ENABLED and body.get("watch"):
        WATCHER.mark_needed(worker)
    # 先登记在途再发: 技师回得比 sender 的尾部校验还快时, 回单
    # 到达时在途里必须已经有这一单, 否则回单销不掉、单子变孤儿
    # (2026-12-08 1-50: 回单 14:50:44 到, _mark_task_sent 14:50:45
    # 才跑, 回单撞上空在途)。发失败则撤掉登记。
    _code = body.get("code") if isinstance(body.get("code"), str) else None
    _mark_task_sent(worker, _code)
    out = MANAGER.send(worker, message)
    if out.get("ok"):
        return 200, {"ok": True, "verified": out.get("verified", False),
                     "worker": worker,
                     "label": get_workers()[worker]["label"],
                     "detail": out.get("detail", ""),
                     "elapsed_s": out.get("elapsed_s")}
    _unmark_task_sent(worker, _code)  # 没发出去, 撤掉刚登记的在途
    err = out.get("error", "send_failed")
    status = 502 if err in ("session_expired", "send_failed",
                            "browser_restart_failed", "proxy_failed") else 503
    if err == "not_in_main_chat":
        status = 502
    return status, {"ok": False, "verified": False, "worker": worker,
                    "label": get_workers()[worker]["label"], "error": err,
                    "detail": out.get("detail", "")}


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
        status, out = _do_send(worker, message, body)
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
        status, out = _do_send(worker, message, body)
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


@app.post("/fetch-attachment")
def fetch_attachment(body: dict,
                     authorization: str | None = Header(default=None)):
    """领队下载技师主对话附件: {worker, filename, expect_size?,
    expect_sha256?}。100MB 以内默认通道；失败返回 fallback=upload，
    领队改让技师走 outbox 分片。send key 鉴权。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers():
        raise HTTPException(status_code=400,
                            detail="worker not in workers config")
    filename = _safe_filename(body.get("filename", ""))
    if not filename:
        raise HTTPException(status_code=400, detail="bad filename")
    # 异步任务: 浏览器下载常超 Lucky 网关超时, 同步等会 504。
    job_id = uuid.uuid4().hex[:16]
    expect_size = body.get("expect_size")
    expect_sha = str(body.get("expect_sha256") or "").strip().lower()
    with _fetch_jobs_lock:
        _fetch_jobs[job_id] = {"state": "running", "worker": worker,
                               "filename": filename, "started_at": time.time()}
    def _run():
        out = MANAGER.fetch_attachment(worker, filename)
        if out.get("ok") and expect_size is not None \
                and int(expect_size) != out["size"]:
            out = dict(out, ok=False, error="size_mismatch",
                       detail=f"size {out['size']} != expect {expect_size}",
                       fallback="upload")
        if out.get("ok") and expect_sha and expect_sha != out["sha256"]:
            out = dict(out, ok=False, error="sha_mismatch",
                       detail="sha256 mismatch", fallback="upload")
        with _fetch_jobs_lock:
            _fetch_jobs[job_id] = dict(out, state="done", job_id=job_id)
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "state": "running", "job_id": job_id}


_fetch_jobs = {}
_fetch_jobs_lock = threading.Lock()


@app.get("/fetch-attachment-status")
def fetch_attachment_status(job_id: str = "",
                            authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    with _fetch_jobs_lock:
        job = _fetch_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@app.post("/wake")
def wake(body: dict, authorization: str | None = Header(default=None)):
    """只唤醒某技师的云端 VM，不发可见消息。领队自动唤醒用：
    任务 pending 一段时间没回单时唤醒，让该技师 VM 上常驻的回单/
    上传脚本把积压的回单和文件推上来（VM 闲置休眠时这些脚本停了，
    回单/文件积在队列里）。不动账本、不计派单、不登记在途、
    不碰对话内容。冻结名单中的技师拒绝唤醒。"""
    _check_auth(authorization)
    worker = str(body.get("worker", "")).strip()
    if worker not in get_workers():
        raise HTTPException(status_code=400,
                            detail="worker not in workers config")
    out = MANAGER.wake_account(worker)
    if out.get("ok"):
        return JSONResponse({"ok": True, "worker": worker,
                             "label": get_workers()[worker]["label"],
                             "wake_ok": out.get("wake_ok", False),
                             "wake_requested": out.get("wake_requested", False),
                             "status": out.get("status"),
                             "detail": out.get("detail", ""),
                             "ms": out.get("ms")})
    err = out.get("error", "wake_failed")
    status = 502 if err in ("session_expired", "wake_failed",
                            "proxy_failed", "session_unavailable") else 503
    if err == "rate_limited":
        status = 429
    elif err == "worker_frozen":
        status = 403
    return JSONResponse({"ok": False, "worker": worker,
                         "label": get_workers()[worker]["label"],
                         "error": err, "detail": out.get("detail", ""),
                         "ms": out.get("ms")},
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


# --- 公网 app (双监听隔离) ---
# public_app 只含白名单 17 条 API + 瘦身 health, handler 与内网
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
    if (_path == _PUBLIC_FILES_ROUTE[1]
            and _PUBLIC_FILES_ROUTE[0] in _methods) or any(
                (m, _path) in PUBLIC_ROUTES for m in _methods):
        public_app.router.routes.append(_route)
public_app.add_middleware(_HardeningMiddleware)
# 后加的中间件在最外层: 守卫先判白名单, 再进限流/body 上限。
public_app.add_middleware(_PublicGuardMiddleware)


if __name__ == "__main__":
    import asyncio

    import uvicorn

    async def _serve():
        servers = [uvicorn.Server(uvicorn.Config(
            app, host="0.0.0.0", port=PORT, log_level="info"))]
        if PUBLIC_API_PORT:
            if PUBLIC_API_PORT == PORT:
                raise SystemExit(
                    "PMO_PUBLIC_API_PORT must differ from PMO_SEND_PORT "
                    "(or be 0 to disable the public listener)")
            servers.append(uvicorn.Server(uvicorn.Config(
                public_app, host="0.0.0.0", port=PUBLIC_API_PORT,
                log_level="info", lifespan="off")))
            log.info("public API listener on port %d (whitelist only)",
                     PUBLIC_API_PORT)
        await asyncio.gather(*(srv.serve() for srv in servers))

    asyncio.run(_serve())
