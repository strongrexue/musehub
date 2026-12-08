#!/usr/bin/env python3
"""musehub 自带管理后台 (/admin)。

容器自带的基础配置后台 (iOS Liquid Glass 风格单页 + JSON API),
与 sender 同进程、同端口 (18611), 不另起容器、不动 muse2api。
注册方式: owner_send_service.py 末尾 register_admin(app, globals())。

分工 (与用户定好的):
- 容器后台管基础配置: 导账号、加技师/领队、配代理、管 Key、看状态。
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
  管理员密码只存哈希 (pbkdf2), 不存明文。
- sender 的 /send、/upload、/report 仍用原来的 key 鉴权, 不动;
  后台内部调服务端功能时直接走服务端函数/服务端存的 key,
  不把 key 发给前端。
- 代理密码在接口里只返回 has_password, 编辑时留空即保留原密码。
- 日志里绝不出现 key/密码/cookie。

账号模型:
- 账号 = muse.ai 登录会话 (accounts.json 里的记录, 含 cookie)。
  muse2api 的账号在 /nasdata/accounts.json (只读挂载);
  后台导入的账号在 /svcdata/accounts.json (本地文件)。
  两边都读, muse2api 的优先, 导入的账号在列表里标来源。
- 技师 = workers.json 里的一行: 名字、代理、档案字段,
  再加 account_id (关联到账号记录)。技师改名、账号改名互不影响,
  派单按 account_id 找会话 (没有 account_id 的旧配置回退按 label 找)。
  上传 Key 是全局共用的 (三个技师同一个, 不再每人一个);
  状态是算出来的 (在途有单=工作中, 没单且能联系上=待命,
  联系不上=离线), 不让手动改。
- 领队 = leader.json 里的一条记录 (只一个): 在领队区加的账号就是领队,
  位置决定身份。领队拿发送 key (能调派单接口); 领队账号不用非得
  在 muse2api 里 (派单只用技师的会话), 但可以留着。
- 角色称呼没有全局设置: "技师"只是我们的叫法, 想叫成员/助手/
  队员就直接改每个账号的名字 (每行都有"编辑"按钮), 不用统一设。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime

from fastapi import Header, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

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
ADMIN_SESSION_TTL = 12 * 3600  # 登录会话有效期 12 小时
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


def _new_admin_session():
    token = secrets.token_hex(32)
    _ADMIN_SESSIONS[token] = time.time()
    return token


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


def _load_leader(list_all_accounts):
    """领队记录 {account_id|None, label, notes}。
    没文件时默认指到 label 为 muse 的账号 (现网主号); 没有则为空领队。"""
    d = _read_json_file(LEADER_FILE)
    aid = d.get("account_id")
    label = d.get("label")
    if isinstance(aid, str) and aid:
        return {"account_id": aid,
                "label": label if isinstance(label, str) and label else aid,
                "notes": d.get("notes") if isinstance(d.get("notes"), str) else ""}
    if isinstance(label, str) and label:
        return {"account_id": None, "label": label, "notes": ""}
    for a in list_all_accounts():
        if a.get("label") == "muse":
            return {"account_id": a.get("id"), "label": "muse", "notes": ""}
    return {"account_id": None, "label": "领队", "notes": ""}


def _save_leader(d):
    _atomic_write_json(LEADER_FILE, d)


# ------------------------------------------------------------------
# Cookie 解析
# ------------------------------------------------------------------
def _parse_cookie_string(raw):
    """解析请求头 Cookie 字符串 -> dict。要求含 hatch_sess。
    形如 "hatch_sess=...; hatch_gw=...; hatch_vml=..."。
    注意: 粘请求头里的 cookie, 不是响应头的 set-cookie
    (响应头只有部分 cookie, 会缺东西)。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("cookie 不能为空")
    cookies = {}
    for part in raw.strip().split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        value = value.strip().strip('"')
        if name:
            cookies[name] = value
    if not cookies.get("hatch_sess"):
        raise ValueError(
            "cookie 里没有 hatch_sess (请粘请求头里的 cookie, 不是响应头的 set-cookie)")
    return cookies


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
    SESSION_FILE = g["SESSION_FILE"]
    list_session_presence = g["list_session_presence"]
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
    UPLOAD_KEY = g.get("UPLOAD_KEY", "")
    UPLOAD_KEY_FILE = g.get("UPLOAD_KEY_FILE", "/svcdata/upload-key.txt")
    get_in_flight = g["get_in_flight"]
    _issue_onboard_token = g["_issue_onboard_token"]
    MAX_MESSAGE_LEN = g.get("MAX_MESSAGE_LEN", 20000)

    # ---------- 全局上传 Key (三个技师共用同一个, 不再每人一个) ----------
    def _get_upload_key():
        """当前全局上传 Key: 动态读文件 (轮换后立即生效, 不用重启),
        读不到文件时回退环境变量, 再回退启动时读到的快照。"""
        try:
            with open(UPLOAD_KEY_FILE, encoding="utf-8") as f:
                k = f.read().strip()
            if k:
                return k
        except Exception:  # noqa: BLE001
            pass
        return os.environ.get("PMO_UPLOAD_KEY", "").strip() or UPLOAD_KEY

    def _rotate_upload_key():
        """轮换全局上传 Key: 生成新 key 写文件 (600, 原子写),
        同时更新 sender 进程内存里的值 (g["UPLOAD_KEY"]),
        让正在跑的 sender 立即认新 key, 不用重启容器。
        轮换后所有技师一起换, 技师需用一次性口令重新取 key。"""
        k = secrets.token_urlsafe(32)
        tmp = UPLOAD_KEY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(k)
        os.chmod(tmp, 0o600)
        os.replace(tmp, UPLOAD_KEY_FILE)
        g["UPLOAD_KEY"] = k
        return k

    # ---------- 一次性入编口令 + 自动派安装单 ----------
    # 技师入编后后台自动把安装单发过去 (脚本 + 一次性口令都带上),
    # 技师收到自己装、自己凭口令取 key、自己测。领队/朋友不用再手动写安装单。
    # 后台伸不进技师的 VM, 唯一通道就是发消息; 自动派单就是全自动的上限。
    # 安装单里的脚本从文件读 (改脚本不用改代码); 发送地址和代理走环境变量
    # (部署时在 compose 里填一次, 之后入编全自动)。
    SENDER_URL = os.environ.get("PMO_SENDER_URL", "").strip()
    TUNNEL_PROXY = os.environ.get("PMO_TUNNEL_PROXY", "").strip()
    WORKER_SCRIPTS_DIR = os.environ.get(
        "PMO_WORKER_SCRIPTS_DIR", "/work/worker-scripts")

    def _install_code(label):
        """安装单暗号: 入编 <名字> <月日> (CST), 如: 入编 88号技师 1208。
        领队凭它对账安装确认回单; 报告处理里“入编”开头的未匹配回单
        按安装确认交办, 不要直接丢掉。"""
        return f"入编 {label} {datetime.now(CST):%m%d}"

    def _read_worker_script(name):
        """读常驻脚本模板 (文件不存在返回 None, 调用方处理, 不派残单)。"""
        p = os.path.join(WORKER_SCRIPTS_DIR, name)
        try:
            with open(p, encoding="utf-8") as f:
                return f.read()
        except Exception as e:  # noqa: BLE001
            log.warning("worker script unreadable (%s): %s", p, e)
            return None

    def _fill_script(text, label):
        """把脚本模板里的占位换成这台技师的实际值。占位找不到就不换
        (文件里可能已经是实际值); 环境变量没配就留占位, 消息里会提醒技师自己填。"""
        if not text:
            return text
        out = text.replace("__WORKER_LABEL__", label)
        if SENDER_URL:
            out = out.replace("http://__YOUR_NAS_TAILNET__:18611", SENDER_URL)
        if TUNNEL_PROXY:
            out = out.replace("http://__YOUR_PROXY__:3130", TUNNEL_PROXY)
        return out

    def _compose_install_message(label, code, token):
        """拼安装单全文 (自然口吻, 带暗号、口令、两个脚本、常驻方法、自测)。
        脚本从文件读; 读不到脚本返回 None (不派残单)。
        口令只出现在消息里 (发给技师本人), 不记日志。"""
        reportd = _read_worker_script("musehub-reportd.sh")
        uploadd = _read_worker_script("musehub-uploadd.sh")
        if not reportd or not uploadd:
            return None
        reportd = _fill_script(reportd, label)
        uploadd = _fill_script(uploadd, label)
        sender = SENDER_URL or "http://<你 NAS 的 tailnet 地址>:18611"
        proxy = TUNNEL_PROXY or "http://<你的隧道代理>:3130"
        lines = [
            "装两个常驻脚本，以后回单和传文件不用你手动调接口了，脚本自动推、自动传。"
            f"暗号：{code}",
            "",
            "1. 先凭一次性口令取上传 key（10 分钟有效、用一次作废）：",
            f"   口令：{token}",
            "   取 key 的命令（把 <口令> 换成上面那个口令）：",
            f"   curl -s --proxy \"{proxy}\" -X POST \"{sender}/onboard\" -H 'Content-Type: application/json' -d '{{\"token\": \"<口令>\"}}'",
            "   把返回里的 upload_key 存到 ~/.musehub/upload-key.txt，权限 600。不要把 key 发在对话里。",
            "2. 建目录：mkdir -p ~/.musehub/report-queue/done ~/.musehub/report-queue/failed ~/.musehub/outbox/done ~/.musehub/outbox/failed",
            "",
            "【脚本 1：常驻推回单】",
            reportd.rstrip(),
            "",
            "【脚本 2：常驻传文件】",
            uploadd.rstrip(),
            "",
            "【常驻】两个脚本都 chmod +x，放 ~/.musehub/，用 systemd user 服务或 cron @reboot 常驻（VM 重启自动拉起）。",
            "  参考：musehub-report.service / musehub-upload.service（ExecStart 指向 ~/.musehub/musehub-reportd.sh / musehub-uploadd.sh），",
            "  或 crontab 里加 @reboot /home/<你>/.musehub/musehub-reportd.sh 和 @reboot /home/<你>/.musehub/musehub-uploadd.sh。",
            "",
            "【以后干活的新流程】",
            "  文字单：回话后写回单 JSON 到 ~/.musehub/report-queue/，脚本自动推。",
            "  文件单：先写回单 JSON（带 file）到队里列，再把文件 + 同名 .json 说明移到 ~/.musehub/outbox/，脚本自动传、传完再推一条“已传完”回单。",
            "  不用再手动调 /report、/upload，也不用在对话里说“传完了”。",
            "",
            "【装完自测】两个脚本都启动后，写一个测试文件验证整条链路：",
            "  echo ok > /tmp/resident-test.txt，",
            "  写回单 JSON 到队里列（code 用上面那个暗号，result 写“测试”，file 写 resident-test.txt），",
            "  再把 resident-test.txt + 同名 .json 说明移到 outbox，",
            "  等脚本传完、推了“已传完”回单，在对话里回我一声结果。",
        ]
        return "\n".join(lines)

    def _dispatch_install_task(wid, label):
        """给刚入编的技师派安装单 (后台线程, 不挡 HTTP 返回)。
        生成一次性口令、拼安装单、经 MANAGER.send 发过去。
        返回 (token, code, dispatched): dispatched 只表示已触发派单,
        实际发送结果记日志 (失败时领队可用 send-install 重派, 会生成新口令)。
        口令不记日志。"""
        token = _issue_onboard_token(wid, label)
        code = _install_code(label)
        message = _compose_install_message(label, code, token)
        if not message:
            log.warning("install task not composed for %s: worker scripts unreadable",
                        label)
            return token, code, False
        if len(message) > MAX_MESSAGE_LEN:
            log.warning("install task too long for %s (%d chars)",
                        label, len(message))
            return token, code, False

        def _run():
            try:
                out = MANAGER.send(wid, message)
                if out.get("ok"):
                    log.info("install task sent to %s (verified=%s)",
                             label, out.get("verified"))
                else:
                    log.warning("install task send failed for %s: %s",
                                label, out.get("detail"))
            except Exception as e:  # noqa: BLE001
                log.warning("install task send error for %s: %s", label, e)

        threading.Thread(target=_run, daemon=True).start()
        return token, code, True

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
        上传 key 只给打码版)。
        上传 Key 是全局共用的那一个 (三个技师显示同一个, 不再每人一个);
        状态是算出来的 (工作中/待命/离线), 不是 workers.json 里存的
        那个, 后台不让手动改。"""
        pub = _public_worker(wid, cfg, tests)
        proxy = pub.get("proxy")
        if isinstance(proxy, dict):
            pub["proxy"] = {"server": proxy.get("server"),
                            "username": proxy.get("username") or "",
                            "has_password": bool(proxy.get("password"))}
        uk = _get_upload_key()
        pub["upload_key_masked"] = _mask_key(uk)
        pub["has_upload_key"] = bool(uk)
        pub["account_id"] = cfg.get("account_id") or ""
        if session_present is None:
            presence = list_session_presence()
            p = presence.get(wid, {}) if isinstance(presence, dict) else {}
            session_present = bool(p.get("present"))
        pub["session_present"] = session_present
        pub["status"] = _compute_status(wid, session_present)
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
        return {"account_id": leader.get("account_id"),
                "label": leader.get("label"),
                "notes": leader.get("notes") or "",
                "account": ({"id": acc.get("id"), "label": acc.get("label"),
                             "source": acc.get("source"),
                             "enabled": bool(acc.get("enabled", True))}
                            if acc else None),
                "send_key_masked": _mask_key(get_send_key()),
                "send_key_source": get_send_key_source()}

    # ---------- 页面 ----------
    # 后台挂在根路径: 浏览器访问 http://IP:18611 直接打开后台登录页,
    # 不用再加 /admin。GET / 按 Accept 头区分: 要 HTML 的给后台页,
    # 要 JSON 的 (API 客户端、curl 默认) 走原来的服务信息接口,
    # 不把现有的 / 接口弄坏。/admin 留着, 跳转到根路径, 以前记的
    # 地址打不开的问题就没了。
    async def _root_admin_middleware(request, call_next):
        path = request.url.path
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
        return {"ok": True, "token": token, "username": username}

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
        新用户名/新密码留空表示不改那一项; 至少改一项。
        改完立即生效, 下次登录用新的; 已登录的会话继续有效到过期。"""
        _check_admin_session(authorization)
        current = body.get("current_password", "")
        new_user = body.get("new_username", "")
        new_pass = body.get("new_password", "")
        if not isinstance(current, str):
            current = ""
        if not _verify_password(current, _ensure_admin_password()):
            raise HTTPException(status_code=401, detail="当前密码不对")
        patch = {}
        if isinstance(new_user, str) and new_user.strip():
            new_user = new_user.strip()
            if len(new_user) > 32:
                raise HTTPException(
                    status_code=400, detail="用户名不超过 32 字")
            patch["admin_username"] = new_user
        if isinstance(new_pass, str) and new_pass:
            if len(new_pass) < 4 or len(new_pass) > 64:
                raise HTTPException(
                    status_code=400, detail="新密码 4–64 字")
            patch["admin_password_hash"] = _hash_password(new_pass)
        if not patch:
            raise HTTPException(
                status_code=400, detail="新用户名和新密码至少改一项")
        _save_settings(patch)
        return {"ok": True, "username": _get_admin_username()}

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
                "upload_key_configured": bool(_get_upload_key())}

    # ---------- 账号 ----------
    @app.get("/admin/api/accounts")
    def admin_accounts(authorization: str | None = Header(default=None)):
        _check_admin_session(authorization)
        return {"ok": True, "accounts": _accounts_view()}

    @app.post("/admin/api/accounts/import")
    def admin_import(body: dict,
                     authorization: str | None = Header(default=None)):
        """导入账号: 贴请求头 cookie + 标签, 选身份, 自动测登录状态。
        是技师就直接入编, 上传 Key 走全局共用的那一个, 不用入编口令。
        登录测试不过的账号不导入 (避免建一个用不了的账号)。"""
        _check_admin_session(authorization)
        raw_cookie = body.get("cookie", "")
        label = str(body.get("label", "")).strip()
        role = str(body.get("role", "worker")).strip()
        worker_label = str(body.get("worker_label", "")).strip() or label
        if not label or len(label) > 50:
            raise HTTPException(
                status_code=400, detail="账号标签不能为空且不超过 50 字")
        if role not in ("worker", "leader", "none"):
            raise HTTPException(
                status_code=400, detail="role 必须是 worker/leader/none")
        try:
            cookies = _parse_cookie_string(raw_cookie)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        existing_labels = {a["label"] for a in list_all_accounts()}
        if label in existing_labels:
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
        # 自动测试登录状态 (浏览器实测, 只读不发消息)。
        account_id = "mhub-" + secrets.token_hex(6)
        test = MANAGER.test_account(cookies, {}, account_id, None)
        if not test.get("ok"):
            return {"ok": False, "imported": False, "test": test,
                    "detail": "登录测试未通过, 账号未导入: "
                              + test.get("detail", "")}
        accs = _load_accounts_file(LOCAL_ACCOUNTS_FILE)
        accs.append({"id": account_id, "label": label, "cookies": cookies,
                     "cookies_exp": {}, "enabled": True})
        _save_local_accounts(accs)
        worker = None
        install = None
        if role == "worker":
            workers = get_workers()
            wid = _next_worker_id(workers)
            workers[wid] = {"label": worker_label, "proxy": None,
                            "upload_key": "",
                            "account_id": account_id,
                            "personality": "", "position": "",
                            "responsibilities": "", "status": "待命",
                            "notes": ""}
            save_workers_config(workers)
            worker = _admin_worker(wid, workers[wid])
            # 导入即入编, 自动派安装单 (脚本 + 一次性口令)。
            _token, code, dispatched = _dispatch_install_task(wid, worker_label)
            install = {"dispatched": dispatched, "code": code}
        elif role == "leader":
            _save_leader({"account_id": account_id, "label": label,
                          "notes": ""})
        return {"ok": True, "imported": True, "test": test,
                "account": {"id": account_id, "label": label,
                            "source": "musehub", "enabled": True,
                            "onboarded": role in ("worker", "leader"),
                            "role": role if role != "none" else None,
                            "worker_id": worker["id"] if worker else None},
                "worker": worker, "install": install}

    @app.post("/admin/api/accounts/{account_id}/onboard")
    def admin_onboard(account_id: str, body: dict,
                      authorization: str | None = Header(default=None)):
        """把 muse2api 同步过来的未入编账号设成技师: 起名字,
        写进 workers.json。上传 Key 走全局共用的那一个。账号本身不动。"""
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
                        "upload_key": "",
                        "account_id": account_id,
                        "personality": "", "position": "",
                        "responsibilities": "", "status": "待命", "notes": ""}
        save_workers_config(workers)
        # 入编即自动派安装单 (脚本 + 一次性口令), 技师收到自己装、自己取 key、自己测。
        _token, code, dispatched = _dispatch_install_task(wid, worker_label)
        return {"ok": True, "worker": _admin_worker(wid, workers[wid]),
                "install": {"dispatched": dispatched, "code": code}}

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
        _token, code, dispatched = _dispatch_install_task(wid, label)
        return {"ok": True, "worker": wid, "label": label,
                "install": {"dispatched": dispatched, "code": code}}

    @app.post("/admin/api/accounts/{account_id}/set-leader")
    def admin_set_leader(account_id: str,
                         authorization: str | None = Header(default=None)):
        """把一个账号设成领队 (领队区只放一个, 换领队就换掉这条记录)。"""
        _check_admin_session(authorization)
        acc = next((a for a in list_all_accounts()
                    if a.get("id") == account_id), None)
        if not acc:
            raise HTTPException(status_code=404, detail="account not found")
        _save_leader({"account_id": account_id, "label": acc["label"],
                      "notes": ""})
        return {"ok": True, "leader": _leader_view()}

    @app.delete("/admin/api/accounts/{account_id}")
    def admin_delete_account(account_id: str,
                             authorization: str | None = Header(default=None)):
        """删后台导入的账号 (muse2api 的账号请在 muse2api 后台删,
        这里删不掉)。若它已入编为技师, 技师一并移除 (账号与技师是两回事,
        删账号只删登录会话, 技师配置随它走); 若它是领队, 领队清空。"""
        _check_admin_session(authorization)
        acc = next((a for a in list_all_accounts()
                    if a.get("id") == account_id), None)
        if not acc:
            raise HTTPException(status_code=404, detail="account not found")
        if acc.get("source") != "musehub":
            raise HTTPException(
                status_code=400,
                detail="muse2api 的账号请在 muse2api 后台删, 这里删不掉")
        accs = [a for a in _load_accounts_file(LOCAL_ACCOUNTS_FILE)
                if a.get("id") != account_id]
        _save_local_accounts(accs)
        removed_worker = None
        workers = get_workers()
        links = _worker_links()
        wid = links.get(account_id)
        if wid and wid in workers:
            removed_worker = workers.pop(wid)["label"]
            save_workers_config(workers)
        leader = _load_leader(list_all_accounts)
        if leader.get("account_id") == account_id:
            _save_leader({"account_id": None, "label": "领队", "notes": ""})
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

    @app.post("/admin/api/rotate-upload-key")
    def admin_rotate_upload_key(authorization: str | None = Header(default=None)):
        """轮换全局上传 Key (三个技师共用同一个, 轮换后一起换)。
        旧 key 立即失效, 所有技师需用一次性口令重新取 key 后才能
        继续传文件/推回单。没有配全局 key 时点这个就是生成。"""
        _check_admin_session(authorization)
        new_key = _rotate_upload_key()
        return {"ok": True,
                "upload_key_masked": _mask_key(new_key)}

    @app.get("/admin/api/upload-key")
    def admin_upload_key(authorization: str | None = Header(default=None)):
        """取全局上传 Key 明文 (仅供前端"复制"用, 即取即贴,
        不写进页面 DOM、不进日志)。没有配全局 key 时报 404。"""
        _check_admin_session(authorization)
        uk = _get_upload_key()
        if not uk:
            raise HTTPException(
                status_code=404, detail="全局上传 key 还没有配")
        return {"ok": True, "key": uk}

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
        cookies = acc.get("cookies") or {}
        expires = acc.get("cookies_exp") or {}
        return MANAGER.test_account(cookies, expires, acc.get("id"),
                                    cfg.get("proxy"))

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
        _save_leader({"account_id": aid, "label": label, "notes": ""})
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
        acc = next((a for a in _load_accounts_file(SESSION_FILE)
                    + _load_accounts_file(LOCAL_ACCOUNTS_FILE)
                    if a.get("id") == aid), None)
        if not acc:
            return {"ok": False, "error": "no_session",
                    "detail": "领队账号的会话找不到了 (可能已被删)", "ms": 0}
        return MANAGER.test_account(acc.get("cookies") or {},
                                    acc.get("cookies_exp") or {},
                                    acc.get("id"), None)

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
.popover{position:absolute; z-index:60; width:min(360px, calc(100vw - 16px));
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
    <p>领队、技师、代理、Key 都在这一个页面里。上传 Key 全局共用一个，轮换后所有技师一起换；发送 Key 跟着领队走。页面永不显示 Key 明文。</p>
  </div>

  <div class="card hidden" id="keyGate">
    <h2>登录管理后台</h2>
    <p class="sub">用后台账号登录（默认账号 admin / 密码 admin，第一次登录后请在设置里改掉）。登录成功后本次会话不用再输。</p>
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

    <div class="card lead" id="leaderCard">
      <h2>领队账号 <span class="tag">只有一位</span></h2>
      <p class="sub">在这里加的账号就是领队，位置决定身份，不用再点“设为领队”。领队拿发送 Key，能调派单接口。领队账号不用非得在 muse2api 里（派单只用技师的会话），但可以留着。</p>
      <div id="leaderBody"></div>
    </div>

    <div class="card" id="workersCard">
      <h2>技师列表 <span class="tag green" id="workersCount"></span></h2>
      <p class="sub">账号、状态、代理、Key 都在同一行 —— 管理账号就是管理 Key。上传 Key 全局共用一个，三个技师同一个；轮换后所有技师一起换。代理分组用“最小时延优先”，不做负载均衡。</p>
      <div id="workersBody"></div>
      <h2 style="margin-top:22px">未入编账号 <span class="tag orange" id="unboardedCount"></span></h2>
      <p class="sub">muse2api 那边新加的账号会同步到这里显示（读同一份 accounts.json）。点一下就能设成技师，不用重新导。</p>
      <div id="unboardedBody"></div>
    </div>

    <div class="card" id="importCard">
      <h2>导入账号</h2>
      <p class="sub">导账号就是加技师，同一个动作，没有单独的“添加技师”按钮。</p>
      <div class="steps">
        <div class="step"><b>1</b>浏览器登录 muse.ai</div>
        <div class="step"><b>2</b>F12 → 网络 → 复制请求头里的 cookie</div>
        <div class="step"><b>3</b>粘到下面，点导入</div>
        <div class="step"><b>4</b>设为技师账号后，上传 Key 走全局共用的那一个（三个技师同一个）</div>
      </div>
      <div class="field">
        <label for="cookieInput">Cookie 字符串 —— 从 hatch_sess= 开始的那一整行</label>
        <textarea id="cookieInput" placeholder="hatch_sess=…; hatch_gw=…; hatch_vml=…"></textarea>
      </div>
      <div class="fields2">
        <div class="field">
          <label for="labelInput">账号标签</label>
          <input type="text" id="labelInput" placeholder="例如 muse-03" autocomplete="off">
        </div>
        <div class="field">
          <label for="roleInput">身份</label>
          <select id="roleInput">
            <option value="worker">技师账号（上传 Key 走全局共用的那一个）</option>
            <option value="leader">领队账号</option>
            <option value="none">仅导入账号（不设身份）</option>
          </select>
        </div>
      </div>
      <div class="field hidden" id="workerNameField">
        <label for="workerNameInput">技师名字</label>
        <input type="text" id="workerNameInput" placeholder="例如 88号技师" autocomplete="off">
        <div class="hint">不填就用账号标签当名字。名字和账号标签是分开的，靠账号 ID 关联，改一边不影响另一边。</div>
      </div>
      <p class="note">注意：粘请求头里的 cookie，不是「响应头」的 set-cookie —— 响应头只有部分 cookie，会缺东西。</p>
      <div class="btnrow">
        <button class="btn primary" id="importBtn" type="button">导入账号</button>
      </div>
      <div class="result hidden" id="importResult"></div>
      <p class="note gray" style="margin-top:10px">导入后自动测试登录状态；muse2api 那边有浏览器插件可以更快加入账号，导完这边自动就能看到。</p>
    </div>

    <footer>musehub · 在 muse2api 引擎之上加 musehub 接口（发送 / 上传 / 回单）。Key 永不以明文显示。<br>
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
let SESSION = sessionStorage.getItem('musehub-admin-session') || '';
let DATA = {status:null, accounts:[], workers:[], leader:null};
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
    SESSION = ''; sessionStorage.removeItem('musehub-admin-session');
    showGate('登录已过期，请重新登录'); throw new Error('unauthorized');
  }
  let data = {};
  try{ data = await res.json(); }catch(e){}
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
    SESSION = data.token; sessionStorage.setItem('musehub-admin-session', SESSION);
    $('#loginPass').value = '';
    await loadAll();
    enterMain();
  }catch(e){
    SESSION = ''; sessionStorage.removeItem('musehub-admin-session');
    err.textContent = e.message === '用户名或密码不对' ? '用户名或密码不对' : ('登录失败：' + e.message);
    err.classList.remove('hidden');
  }
}
async function doLogout(){
  try{ await api('/admin/api/logout', {method:'POST', body:'{}'}); }catch(e){}
  SESSION = ''; sessionStorage.removeItem('musehub-admin-session');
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
  const [st, acc, wk, ld] = await Promise.all([
    api('/admin/api/status'),
    api('/admin/api/accounts'),
    api('/admin/api/workers'),
    api('/admin/api/leader'),
  ]);
  DATA.status = st; DATA.accounts = acc.accounts; DATA.workers = wk.workers; DATA.leader = ld.leader;
  renderAll();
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
  renderLeader(); renderWorkers(); renderRun();
}
function renderLeader(){
  const ld = DATA.leader;
  const acc = ld.account;
  const el = $('#leaderBody');
  el.innerHTML =
    '<div class="arow"><div class="avatar lead">领</div><div class="ainfo">' +
    '<div class="aname">' + esc(ld.label) + ' <span class="tag">领队</span>' +
    (acc ? ' <span class="tag green">已关联账号</span>' : ' <span class="tag gray">未关联账号</span>') + '</div>' +
    '<div class="ameta">' + (acc ? ('账号 ' + esc(acc.label) + ' · 来源 ' + esc(acc.source) + ' · ' + (acc.enabled ? '已启用' : '已停用')) : '未关联任何账号（领队账号不用非得在 muse2api 里）') + ' · 不走代理（领队直连）</div>' +
    '<div class="akey">发送 Key <code title="点按复制">' + esc(ld.send_key_masked) + '</code>' +
    '<button class="btn sm" data-act="copy-send">复制</button>' +
    '<span class="tag gray">来源：' + (ld.send_key_source === 'file' ? 'NAS key 文件' : '环境变量') + '</span></div>' +
    '<div class="result" id="res-leader"></div>' +
    '</div><div class="abtns">' +
    (acc ? '<button class="btn sm" data-act="test-leader">测试</button>' : '') +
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
  el.querySelector('[data-act="rotate-send"]').addEventListener('click', rotateSendKey);
  el.querySelector('[data-act="edit-leader"]').addEventListener('click', e => editLeader(e.currentTarget));
  el.querySelector('[data-act="change-leader"]').addEventListener('click', e => changeLeader(e.currentTarget));
}
function workerRow(w){
  const proxy = w.proxy || null;
  const proxyLine = proxy ? ('代理 ' + esc(proxy.server) + (w.proxy_test && w.proxy_test.ok ? (' · 出口 ' + esc(w.proxy_test.exit_ip || '—')) : ' · 未测试')) : '直连（未配代理）';
  const sess = w.session_present === false ? '<span class="tag red">会话缺失</span>' : '<span class="tag green">已登录</span>';
  return '<div class="arow"><div class="avatar">' + esc(String(w.id).slice(0,2)) + '</div><div class="ainfo">' +
    '<div class="aname">' + esc(w.label) + ' <span class="tag ' + statusTag(w.status) + '">' + esc(w.status) + '</span> ' + sess + '</div>' +
    '<div class="ameta">账号 ' + esc(w.account_label || w.label) + (w.account_source ? ' · 来源 ' + esc(w.account_source) : '') + '</div>' +
    '<div class="ameta">' + proxyLine + '</div>' +
    '<div class="akey">上传 Key <code title="点按复制">' + esc(w.upload_key_masked) + '</code>' +
    '<button class="btn sm" data-act="copy-key" data-wid="' + esc(w.id) + '">复制</button>' +
    (w.has_upload_key ? '<span class="tag gray">全局共用</span>' : '<span class="tag orange">未设置</span>') + '</div>' +
    '<div class="result" id="res-' + esc(w.id) + '"></div>' +
    '</div><div class="abtns">' +
    '<button class="btn sm" data-act="test" data-wid="' + esc(w.id) + '">测试</button>' +
    '<button class="btn sm" data-act="test-proxy" data-wid="' + esc(w.id) + '">测试代理</button>' +
    '<button class="btn sm" data-act="edit" data-wid="' + esc(w.id) + '">编辑</button>' +
    '<button class="btn sm warn" data-act="rotate-key" data-wid="' + esc(w.id) + '">' + (w.has_upload_key ? '轮换' : '生成 Key') + '</button>' +
    '<span class="hint-inline">上传 Key 全局共用，轮换后所有技师一起换；只有 key 泄露、技师离队时才需要轮换，平时不用动。</span>' +
    '<button class="btn sm danger" data-act="remove" data-wid="' + esc(w.id) + '">移除</button>' +
    '</div></div>';
}
function renderWorkers(){
  const body = $('#workersBody');
  $('#workersCount').textContent = DATA.workers.length + ' 人';
  body.innerHTML = DATA.workers.length ? DATA.workers.map(workerRow).join('') : '<p class="sub">还没有技师，在下面导入账号设成技师即可。</p>';
  body.querySelectorAll('[data-act="copy-key"]').forEach(b => b.addEventListener('click', async () => {
    try{ const d = await api('/admin/api/upload-key');
      (await copyText(d.key)) ? toast('上传 Key 已复制（全局共用）') : toast('复制失败，请手动复制'); }
    catch(e){ toast('复制失败：' + e.message); }
  }));
  body.querySelectorAll('[data-act="test"]').forEach(b => b.addEventListener('click', () => testWorker(b.dataset.wid, b)));
  body.querySelectorAll('[data-act="test-proxy"]').forEach(b => b.addEventListener('click', () => testProxy(b.dataset.wid, b)));
  body.querySelectorAll('[data-act="edit"]').forEach(b => b.addEventListener('click', e => editWorker(b.dataset.wid, e.currentTarget)));
  body.querySelectorAll('[data-act="rotate-key"]').forEach(b => b.addEventListener('click', () => rotateUploadKey()));
  body.querySelectorAll('[data-act="remove"]').forEach(b => b.addEventListener('click', () => removeWorker(b.dataset.wid)));
  Object.keys(PROXY_TEST).forEach(applyProxyTest);
  const un = DATA.accounts.filter(a => !a.onboarded);
  $('#unboardedCount').textContent = un.length + ' 个';
  const ub = $('#unboardedBody');
  ub.innerHTML = un.length ? un.map(a =>
    '<div class="arow"><div class="avatar idle">' + esc(String(a.label).slice(0,1)) + '</div><div class="ainfo">' +
    '<div class="aname">' + esc(a.label) + ' <span class="tag orange">未入编</span> <span class="tag gray">来源 ' + esc(a.source) + '</span></div>' +
    '<div class="ameta">账号 ID ' + esc(a.id) + ' · ' + (a.enabled ? '已启用' : '已停用') + '</div>' +
    '</div><div class="abtns">' +
    '<button class="btn sm primary" data-act="onboard" data-aid="' + esc(a.id) + '">设为技师</button>' +
    '<button class="btn sm" data-act="mk-leader" data-aid="' + esc(a.id) + '">设为领队</button>' +
    (a.source === 'musehub' ? '<button class="btn sm danger" data-act="del-acc" data-aid="' + esc(a.id) + '">删除账号</button>' : '') +
    '</div></div>').join('') : '<p class="sub">没有未入编的账号。</p>';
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
function rotateUploadKey(){
  // 轮换全局上传 Key: 三个技师共用同一个, 轮换后一起换。
  const has = DATA.workers.length && DATA.workers[0].has_upload_key;
  openSheet((has ? '轮换' : '生成') + '上传 Key（全局）',
    '<p style="font-size:14px; line-height:1.7; margin:0">上传 Key 全局共用，轮换后所有技师一起换。旧 Key 立即失效，' +
    '所有技师需用一次性口令重新取 Key 后才能继续传文件、推回单。</p>' +
    '<p style="font-size:12.5px; color:var(--muted); line-height:1.6; margin:8px 0 0">只有 key 泄露、技师离队时才需要轮换，平时不用动。</p>',
    [{text:'确认轮换', kind:'warn', onClick: async () => {
      try{
        const r = await api('/admin/api/rotate-upload-key', {method:'POST', body:'{}'});
        closeSheet(); toast('已轮换，新 Key：' + r.upload_key_masked); await loadAll();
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
    '<div class="hint">不填就用账号标签当名字。名字和账号标签是分开的，靠账号 ID 关联，改一边不影响另一边。上传 Key 走全局共用的那一个。</div></div>',
    [{text:'设为技师并生成 Key', kind:'primary', onClick: async () => {
      try{
        const r = await api('/admin/api/accounts/' + aid + '/onboard', {method:'POST', body: JSON.stringify({label: $('#obName').value.trim()})});
        closePopover(); toast('已设为技师，上传 Key：' + r.worker.upload_key_masked); await loadAll();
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
    '<p style="font-size:14px; line-height:1.7; margin:0">只删后台导入的这个账号登录会话。若它已是技师，技师配置一并移除（账号变回未入编的说法不适用，账号本身就没了）。muse2api 的账号请在 muse2api 后台删。</p>',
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
async function importAccount(){
  const btn = $('#importBtn');
  const res = $('#importResult');
  const cookie = $('#cookieInput').value;
  const label = $('#labelInput').value.trim();
  const role = $('#roleInput').value;
  const workerLabel = $('#workerNameInput').value.trim();
  if(!cookie.trim() || !label){ res.textContent = '请把 cookie 和账号标签都填上'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  btn.disabled = true; btn.textContent = '导入并测试登录中…';
  res.textContent = '正在验证登录状态（浏览器实测，只读不发消息），请稍候…';
  res.className = 'result'; res.classList.remove('hidden');
  try{
    const r = await api('/admin/api/accounts/import', {method:'POST', body: JSON.stringify({
      cookie: cookie, label: label, role: role, worker_label: workerLabel})});
    if(r.ok && r.imported){
      res.textContent = '✓ 已导入' + (r.worker ? '，并设为技师，上传 Key：' + r.worker.upload_key_masked : '') + '，登录测试通过。';
      res.className = 'result ok';
      $('#cookieInput').value = ''; $('#labelInput').value = ''; $('#workerNameInput').value = '';
      await loadAll();
    }else{
      res.textContent = '✗ 未导入：' + (r.detail || (r.test && r.test.detail) || '未知原因');
      res.className = 'result bad';
    }
  }catch(e){
    res.textContent = '✗ 导入失败：' + e.message; res.className = 'result bad';
  }
  btn.disabled = false; btn.textContent = '导入账号';
}
$('#importBtn').addEventListener('click', importAccount);
async function saveCredentials(){
  const cur = $('#curPassInput').value;
  const nu = $('#newUserInput').value.trim();
  const np = $('#newPassInput').value;
  const np2 = $('#newPass2Input').value;
  const res = $('#credResult');
  if(!cur){ res.textContent = '请先输当前密码'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(!nu && !np){ res.textContent = '新用户名和新密码至少改一项'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  if(np && np !== np2){ res.textContent = '两次新密码不一致'; res.className = 'result bad'; res.classList.remove('hidden'); return; }
  try{
    const r = await api('/admin/api/change-credentials', {method:'POST', body: JSON.stringify({
      current_password: cur, new_username: nu, new_password: np})});
    res.textContent = '✓ 已保存，下次登录用新的用户名' + (r.username ? '（' + r.username + '）' : '') + '和密码';
    res.className = 'result ok'; res.classList.remove('hidden');
    $('#curPassInput').value = ''; $('#newUserInput').value = '';
    $('#newPassInput').value = ''; $('#newPass2Input').value = '';
  }catch(e){
    res.textContent = '✗ 保存失败：' + e.message; res.className = 'result bad'; res.classList.remove('hidden');
  }
}
$('#settingsBtn').addEventListener('click', e => {
  openPopover(e.currentTarget, '账号设置',
    '<p class="note gray" style="margin:0 0 12px">后台登录的用户名和密码，两个都能改。改完立即生效，下次登录用新的。只改一项就把另一项留空。</p>' +
    '<div class="field"><label>当前密码</label><input type="password" id="curPassInput" placeholder="输当前密码确认是本人" autocomplete="current-password"></div>' +
    '<div class="field"><label>新用户名（留空 = 不改）</label><input type="text" id="newUserInput" maxlength="32" placeholder="例如 admin" autocomplete="off"></div>' +
    '<div class="field"><label>新密码（留空 = 不改，4–64 字）</label><input type="password" id="newPassInput" placeholder="新密码" autocomplete="new-password"></div>' +
    '<div class="field"><label>再输一次新密码</label><input type="password" id="newPass2Input" placeholder="确认新密码" autocomplete="new-password"></div>' +
    '<div class="result hidden" id="credResult"></div>',
    [{text:'保存账号', kind:'primary', onClick: saveCredentials}]);
});
/* ---- 启动 ---- */
if(SESSION){
  loadAll().then(() => {
    enterMain();
  }).catch(() => { /* showGate 已处理 */ });
}else{
  showGate('');
}
/* ---- 定时刷新：每 30 秒拉一次最新状态（登录后、页面可见时才拉） ---- */
setInterval(() => {
  if(!SESSION || document.hidden) return;
  loadAll().catch(() => {});
}, 30000);
document.addEventListener('visibilitychange', () => {
  if(!document.hidden && SESSION) loadAll().catch(() => {});
});
</script>
</body>
</html>
'''
