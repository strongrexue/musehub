#!/usr/bin/env python3
"""直连模式 + 公网硬化本地测试: 模拟 反向代理 反代 (路径白名单+默认关闭)
转发到 public_app, 内网 app 作对照。假账号/假 key, 不碰真实环境。
运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_direct_mode -v
"""
import json
import os
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="musehub-direct-test-")
DELIVERIES = os.path.join(TMP, "deliveries")
for label in ("1号技师", "88号技师"):
    os.makedirs(os.path.join(DELIVERIES, label))
with open(os.path.join(DELIVERIES, "1号技师", "out.txt"), "w") as f:
    f.write("delivered-1")
with open(os.path.join(DELIVERIES, "88号技师", "素材.txt"), "w") as f:
    f.write("material-88")

SEND_KEY = "test-send-key-not-real-0123456789abcdef"
GLOBAL_KEY = "test-global-key-not-real-0123456789abcd"
PUBLIC_URL = "https://musehub.example.invalid:18443"
for k, v in {
    "PMO_SEND_KEY_FILE": os.path.join(TMP, "send-key.txt"),
    "PMO_UPLOAD_KEY_FILE": os.path.join(TMP, "upload-key.txt"),
    "PMO_WORKERS_FILE": os.path.join(TMP, "workers.json"),
    "PMO_ACCOUNTS_FILE": os.path.join(TMP, "accounts.json"),
    "PMO_LEADER_FILE": os.path.join(TMP, "leader.json"),
    "PMO_LEADER_TOKENS_FILE": os.path.join(TMP, "leader-tokens.json"),
    "PMO_ACCESS_FILE": os.path.join(TMP, "access.json"),
    "DELIVERIES_DIR": DELIVERIES,
    "PMO_SENDER_URL": "http://musehub-tailnet.test:18611",
    "PMO_TUNNEL_PROXY": "http://proxy.test:3130",
    "PMO_ACCESS_MODE": "direct",
    "PMO_PUBLIC_URL": PUBLIC_URL,
    "PMO_ADMIN_SETTINGS_FILE": os.path.join(TMP, "admin-settings.json"),
    "PMO_LOGIN_TOKENS_FILE": os.path.join(TMP, "login-tokens.json"),
    "PMO_PROXY_TEST_FILE": os.path.join(TMP, "proxy-test.json"),
    "PMO_REPORTS_STATE_FILE": os.path.join(TMP, "reports-state.json"),
    "PMO_REPLIES_STATE_FILE": os.path.join(TMP, "replies-state.json"),
    "MUSEHUB_GROUP_CHAT_FILE": os.path.join(TMP, "group-chats.json"),
    "PMO_GROUP_FILE_TOKEN_FILE": os.path.join(
        TMP, "group-file-tokens.json"),
}.items():
    os.environ[k] = v
with open(os.environ["PMO_SEND_KEY_FILE"], "w") as f:
    f.write(SEND_KEY)
with open(os.environ["PMO_UPLOAD_KEY_FILE"], "w") as f:
    f.write(GLOBAL_KEY)
with open(os.environ["PMO_ACCOUNTS_FILE"], "w") as f:
    json.dump([{"id": "acc-leader", "label": "leader-acc",
                "profile": "acc-leader", "enabled": True},
               {"id": "acc-w1", "label": "w1-acc",
                "profile": "acc-w1", "enabled": True}], f)
with open(os.environ["PMO_LEADER_FILE"], "w") as f:
    json.dump({"account_id": "acc-leader", "label": "leader-acc",
               "notes": ""}, f)


def write_workers(extra=None):
    workers = [{"id": "1", "label": "1号技师", "account_id": "acc-w1",
                "proxy": None},
               {"id": "88", "label": "88号技师", "account_id": "",
                "proxy": None}]
    if extra:
        for w in workers:
            w.update(extra.get(w["id"], {}))
    with open(os.environ["PMO_WORKERS_FILE"], "w") as f:
        json.dump({"workers": workers}, f)


write_workers()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 全量 discover 时别的测试文件可能已用其临时环境 import 过
# owner_send_service, 模块级路径常量已绑死; 重载绑本文件环境。
if "owner_send_service" in sys.modules:
    import importlib
    svc = importlib.reload(sys.modules["owner_send_service"])
else:
    import owner_send_service as svc  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

internal = TestClient(svc.app)
public = TestClient(svc.public_app)
SENT = []
LEADER_SENT = []
svc.MANAGER.send = lambda wid, msg: (
    SENT.append((wid, msg)) or
    {"ok": True, "verified": True, "detail": "mock", "elapsed_s": 0.1})
svc.MANAGER.send_to_leader = lambda aid, label, msg: (
    LEADER_SENT.append(msg) or {"ok": True, "verified": True})
svc.MANAGER.wake_account = lambda wid: {"ok": True, "wake_ok": True}

# 反向代理 模拟: 只为现行白名单路径建带路径子规则, 其余默认关闭
PROXY_RULES = {
    ("POST", "/send"), ("POST", "/group-session"),
    ("POST", "/project-chat"),
    ("POST", "/fetch-attachment"), ("GET", "/fetch-attachment-status"),
    ("POST", "/tts"), ("GET", "/health"),
}


def proxy_gate(method, path, **kw):
    base = path.split("?")[0]
    ok = (method, base) in PROXY_RULES
    if not ok:
        return None  # 默认关闭连接
    return public.request(method, path, **kw)


def bearer(key):
    return {"Authorization": "Bearer " + key}


class DirectModeTest(unittest.TestCase):
    def setUp(self):
        SENT.clear()
        LEADER_SENT.clear()
        svc._rate_store.clear()
        write_workers()
        svc.save_access_config("direct", PUBLIC_URL)
        for p in (os.environ["PMO_LEADER_TOKENS_FILE"],):
            if os.path.exists(p):
                os.remove(p)

    def test_effective_access_modes(self):
        eff = svc.effective_access()
        self.assertEqual(eff["mode"], "direct")
        self.assertEqual(eff["url"], PUBLIC_URL)
        self.assertEqual(eff["proxy"], "")
        # 只保留 direct: tailnet 模式拒绝保存
        with self.assertRaises(Exception):
            svc.save_access_config("tailnet", PUBLIC_URL)
        eff = svc.effective_access()
        self.assertEqual(eff["mode"], "direct")
        self.assertEqual(eff["proxy"], "")
        with self.assertRaises(Exception):
            svc.save_access_config("direct", "http://public.example.invalid")

    # ---------- 反向代理 白名单与拒绝 ----------
    def test_proxy_gate_whitelist_and_default_close(self):
        h = bearer(SEND_KEY)
        # 白名单逐条可达 (鉴权/参数错误也算到达后端, 不是被关连接)
        cases = [
            ("POST", "/send", dict(headers=h, json={"worker": "1", "message": "hi"}), 200),
            ("GET", "/health", {}, 200),
        ]
        for method, path, kw, want in cases:
            r = proxy_gate(method, path, **kw)
            self.assertIsNotNone(r, path)
            self.assertEqual(r.status_code, want, (path, r.text))
        # 非白名单: 反向代理 默认关闭, 且直连 public_app 也被守卫拒
        for method, path in [("GET", "/"), ("GET", "/admin"),
                             ("POST", "/admin/api/login"),
                             ("GET", "/login/abc"), ("GET", "/config/workers"),
                             ("POST", "/config/workers"),
                             ("GET", "/debug/inflight"), ("GET", "/replies"),
                             ("GET", "/leader/download"), ("GET", "/leader/files"),
                             ("GET", "/docs"), ("GET", "/redoc"),
                             ("GET", "/openapi.json"), ("GET", "/send"),
                             ("POST", "/reports"), ("HEAD", "/reports"),
                             ("DELETE", "/send"), ("POST", "/wake"),
                             ("GET", "/reports?peek=1"),
                             ("POST", "/ledger/sync"),
                             ("GET", "/leader/package"),
                             ("POST", "/report"), ("POST", "/upload"),
                             ("GET", "/files/1/out.txt"),
                             ("POST", "/onboard"),
                             ("POST", "/leader/bootstrap")]:
            self.assertIsNone(proxy_gate(method, path), path)
            r = public.request(method, path, headers=bearer(SEND_KEY))
            self.assertIn(r.status_code, (404, 405), (method, path))

    def test_public_guard_bypass_samples(self):
        h = bearer(SEND_KEY)
        for path in ["/sendXYZ", "/send/", "/SEND", "/%73end",
                     "//send", "/send//", "/files/1", "/files/1/a/b",
                     "/files/1/%2e%2e", "/files/1/..%2fsecret.txt"]:
            r = public.post(path, headers=h, json={"worker": "1", "message": "x"})
            self.assertIn(r.status_code, (404, 405), path)
        self.assertEqual(SENT, [])
        # 旧 /files 直读路径已不在公网白名单
        r = public.get("/files/88/%E7%B4%A0%E6%9D%90.txt", headers=h)
        self.assertEqual(r.status_code, 404, r.text)

    def test_health_slim_public_detailed_internal(self):
        r = public.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("workers", r.json())
        self.assertNotIn("1号技师", r.text)
        r = internal.get("/health")
        self.assertNotIn("workers", r.json())
        r = internal.get("/health", headers=bearer(SEND_KEY))
        self.assertIn("workers", r.json())
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(internal.get(path).status_code, 404)
            self.assertEqual(public.get(path).status_code, 404)

    def test_body_limits_and_rate_limit(self):
        # body 超限 413 (/tts 上限 64KB; /report 已删)
        r = internal.post("/tts", headers=bearer(SEND_KEY),
                        content=b"x" * (70 * 1024),
                        )
        self.assertEqual(r.status_code, 413)
        # 鉴权失败限流: 调小阈值后触发 429 + Retry-After
        old = dict(svc.RATE_LIMITS)
        try:
            for k in list(svc.RATE_LIMITS):
                svc.RATE_LIMITS[k] = (3, 60)
            svc._rate_store.clear()
            codes = [internal.post("/send", json={"worker":"1","message":"x"}).status_code
                     for _ in range(6)]
            self.assertIn(429, codes)
            r = internal.post("/send", json={"worker":"1","message":"x"})
            if r.status_code == 429:
                self.assertIn("retry-after", {k.lower() for k in r.headers})
        finally:
            svc.RATE_LIMITS.clear()
            svc.RATE_LIMITS.update(old)
            svc._rate_store.clear()

    def test_send_idempotency_and_long_timeout_shape(self):
        h = bearer(SEND_KEY)
        body = {"worker": "1", "message": "hello",
                "idempotency_key": "idem-1"}
        r1 = public.post("/send", headers=h, json=body)
        r2 = public.post("/send", headers=h, json=body)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(len(SENT), 1)  # 重试不重复派
        r3 = public.post("/send", headers=h, json=dict(body, message="other"))
        self.assertEqual(r3.status_code, 409)

    def test_private_dispatch_unified_to_group_commander(self):
        h = bearer(SEND_KEY)
        # 项目私聊派活拦截, 不发送
        r = public.post("/send", headers=h, json={
            "worker": "1", "message": "做视频", "project": "短剧",
            "session_id": "s1",
            "origin": {"surface": "group", "label": "短剧项目"}})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "use_group_commander")
        self.assertEqual(SENT, [])
        # 文件直传缺群确认拦截
        r = public.post("/send", headers=h, json={
            "worker": "1", "message": "文件 a.mp4 123字节",
            "mode": "file_transfer", "project": "短剧",
            "session_id": "s1",
            "origin": {"surface": "main"}})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"],
                         "group_confirmation_required")
        # 只复用群聊专用旁聊: 无 session / 项目旁聊 session
        # 都拦截, 不自动新建「项目：XXX」旁聊
        with open(os.environ["MUSEHUB_GROUP_CHAT_FILE"], "w") as f:
            json.dump({"groups": [{
                "id": "g1", "title": "短剧项目",
                "member_ids": ["leader", "1", "88"],
                "sessions": {"1": {
                    "session_id": "group-dedicated-1",
                    "title": "群聊：短剧项目",
                    "status": "ready", "archived": False}},
                "messages": []}]}, f)
        for sid in (None, "project-side-chat-1"):
            body = {
                "worker": "1",
                "message": "文件 a.mp4 123字节，核对后回群确认",
                "mode": "file_transfer", "project": "短剧",
                "origin": {"surface": "group",
                           "label": "短剧项目"}}
            if sid:
                body["session_id"] = sid
            r = public.post("/send", headers=h, json=body)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual(r.json()["error"],
                             "group_session_required")
        self.assertEqual(SENT, [])
        # /group-session 只回已有群专用旁聊, 不新建项目旁聊
        r = public.post("/group-session", headers=h, json={
            "worker": "1", "group_title": "短剧项目"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["session_id"],
                         "group-dedicated-1")
        self.assertEqual(r.json()["title"], "群聊：短剧项目")
        self.assertFalse(r.json()["created"])
        # 旧 /project-chat 明确停用, 不再建项目旁聊
        r = public.post("/project-chat", headers=h, json={
            "worker": "1", "project": "短剧"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "use_group_session")
        # 文件直传带群专用旁聊 session 放行
        r = public.post("/send", headers=h, json={
            "worker": "1", "message": "文件 a.mp4 123字节，核对后回群确认",
            "mode": "file_transfer", "project": "短剧",
            "session_id": "group-dedicated-1",
            "origin": {"surface": "group", "label": "短剧项目"}})
        # 本地无 muse_cli 时旁聊协议 502, 但守卫已放行且
        # session 是群专用旁聊, 不是项目旁聊
        self.assertIn(r.status_code, (200, 502), r.text)
        self.assertEqual(r.json().get("session_id"),
                         "group-dedicated-1")
        # 88暂停已解除: 无群专用旁聊 session 时与他人一样
        # 被 session 守卫拦 (409), 不再 403 暂停
        r = public.post("/send", headers=h, json={
            "worker": "88", "message": "文件 a.mp4",
            "mode": "file_transfer", "project": "短剧",
            "origin": {"surface": "group", "label": "短剧项目"}})
        self.assertNotEqual(r.status_code, 403, r.text)

    def test_group_file_token_manifest_download_and_isolation(self):
        group_dir = os.path.join(DELIVERIES, "群聊", "g1")
        os.makedirs(group_dir, exist_ok=True)
        payload = b"group-file-payload" * 1024
        with open(os.path.join(group_dir, "stored-a.bin"), "wb") as f:
            f.write(payload)
        with open(os.environ["MUSEHUB_GROUP_CHAT_FILE"], "w") as f:
            json.dump({"groups": [
                {"id": "g1", "title": "短剧项目",
                 "member_ids": ["leader", "1"],
                 "sessions": {}, "messages": [{
                     "attachments": [{
                         "name": "素材.bin",
                         "stored_name": "stored-a.bin",
                         "size": len(payload),
                         "worker_id": "1"}]}]},
                {"id": "g2", "title": "另一群",
                 "member_ids": ["leader", "88"],
                 "sessions": {}, "messages": []}]}, f)
        access = svc._issue_group_file_access("g1", "1")
        self.assertIsNotNone(access)
        self.assertTrue(access["manifest_url"].endswith(
            "/group-files/g1"))
        # 非本群成员不签发; 服务端只存哈希不存明文
        self.assertIsNone(svc._issue_group_file_access("g1", "88"))
        with open(os.environ["PMO_GROUP_FILE_TOKEN_FILE"]) as f:
            stored_tokens = f.read()
        self.assertNotIn(access["token"], stored_tokens)
        h = bearer(access["token"])
        r = public.get("/group-files/g1", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["files"][0]["name"], "素材.bin")
        self.assertEqual(r.json()["files"][0]["size"], len(payload))
        r = public.get("/group-files/g1/stored-a.bin", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.content, payload)
        # 令牌绑群: 拿 g1 令牌取 g2 拒绝; 无令牌/穿目录拒绝
        self.assertEqual(
            public.get("/group-files/g2", headers=h).status_code, 401)
        self.assertEqual(
            public.get("/group-files/g1").status_code, 401)
        self.assertIn(public.get(
            "/group-files/g1/%2e%2e%2fsecret", headers=h
        ).status_code, (404, 405))
        # 移出群后旧令牌立即失效
        with open(os.environ["MUSEHUB_GROUP_CHAT_FILE"], "w") as f:
            json.dump({"groups": [{
                "id": "g1", "title": "短剧项目",
                "member_ids": ["leader"], "sessions": {},
                "messages": []}]}, f)
        self.assertEqual(
            public.get("/group-files/g1", headers=h).status_code, 403)

    # ---------- 假领队 / 假技师全流程 ----------
    def test_leader_bootstrap_direct_flow(self):
        r = public.post("/leader/bootstrap", json={})
        self.assertIn(r.status_code, (404, 410))

    def test_admin_access_settings_and_install_gone(self):
        # 登录强制改密
        r = internal.post("/admin/api/login",
                          json={"username": "admin", "password": "admin"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json().get("must_change_password"))
        h = bearer(r.json()["token"])
        self.assertEqual(internal.get("/admin/api/workers", headers=h).status_code,
                         403)
        r = internal.post("/admin/api/change-credentials", headers=h, json={
            "current_password": "admin",
            "new_password": "test-admin-pass-0123456789"})
        self.assertEqual(r.status_code, 200, r.text)
        # access 设置: direct 校验
        r = internal.post("/admin/api/access", headers=h,
                          json={"mode": "direct", "public_url": "http://x.example.invalid"})
        self.assertEqual(r.status_code, 400)
        r = internal.post("/admin/api/access", headers=h,
                          json={"mode": "direct", "public_url": PUBLIC_URL})
        self.assertEqual(r.status_code, 200, r.text)
        r = internal.get("/admin/api/access", headers=h)
        self.assertEqual(r.json()["mode"], "direct")
        # 安装单入口已停用
        r = internal.post("/admin/api/workers/1/send-install", headers=h, json={})
        self.assertIn(r.status_code, (404, 410), r.text)
        self.assertEqual(SENT, [])


if __name__ == "__main__":
    unittest.main()
