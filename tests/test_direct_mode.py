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
    "PMO_MEMBER_FILE_TOKEN_FILE": os.path.join(
        TMP, "member-file-tokens.json"),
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
    ("POST", "/send"),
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

    def test_private_dispatch_no_group_guard(self):
        # 删群聊后 /send 私聊派活不再被群守卫拦 (2026-12-22)
        h = bearer(SEND_KEY)
        r = public.post("/send", headers=h, json={
            "worker": "1", "message": "做视频", "project": "短剧",
            "origin": {"surface": "main"}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(SENT), 1)
        # 群路由已删: 公网白名单外 404
        for method, path in (("POST", "/group-session"),
                             ("POST", "/group-file-token"),
                             ("POST", "/group-file-sync"),
                             ("GET", "/group-files/g1")):
            r = public.request(method, path, headers=h, json={})
            self.assertEqual(r.status_code, 404, (method, path))
        # 旧 /project-chat 明确停用, 不再建项目旁聊
        r = public.post("/project-chat", headers=h, json={
            "worker": "1", "project": "短剧"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"],
                         "project_chat_disabled")

    def test_member_file_box_token_upload_download_isolation(self):
        import hashlib
        # 领队 send key 签发; 无 key/错成员拒绝; 只存哈希
        self.assertEqual(public.post(
            "/member-file-token", json={"worker": "1"}
        ).status_code, 401)
        r = public.post("/member-file-token", headers=bearer(SEND_KEY),
                        json={"worker": "1"})
        self.assertEqual(r.status_code, 200, r.text)
        access = r.json()
        self.assertTrue(access["manifest_url"].endswith(
            "/member-files/1"))
        with open(os.environ["PMO_MEMBER_FILE_TOKEN_FILE"]) as f:
            self.assertNotIn(access["token"], f.read())
        h = bearer(access["token"])
        # 领队放素材进 inbox, 技师清单/下载核字节+SHA, Range 可用
        payload = b"member-box-material" * 2048
        sha = hashlib.sha256(payload).hexdigest()
        r = public.post(
            "/member-files/1/upload?box=inbox&filename=素材.bin",
            headers={**bearer(SEND_KEY), "X-File-Sha256": sha},
            content=payload)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["sha256"], sha)
        self.assertTrue(os.path.isfile(os.path.join(
            DELIVERIES, "互联", "1号技师", "inbox", "素材.bin")))
        r = public.get("/member-files/1", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        item = r.json()["boxes"]["inbox"][0]
        self.assertEqual((item["size"], item["sha256"]),
                         (len(payload), sha))
        r = public.get(item["download_path"], headers=h)
        self.assertEqual(r.content, payload)
        r = public.get(item["download_path"],
                       headers={**h, "Range": "bytes=0-9"})
        self.assertEqual(r.status_code, 206, r.text)
        self.assertEqual(r.content, payload[:10])
        # 技师上传交付到 outbox; 同名不覆盖; SHA 不符拒绝
        out = b"delivery-bytes" * 512
        out_sha = hashlib.sha256(out).hexdigest()
        r = public.post(
            "/member-files/1/upload?filename=成片.mp4",
            headers={**h, "X-File-Sha256": out_sha}, content=out)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["box"], "outbox")
        self.assertEqual(public.post(
            "/member-files/1/upload?filename=成片.mp4",
            headers=h, content=out).status_code, 409)
        self.assertEqual(public.post(
            "/member-files/1/upload?filename=坏.bin",
            headers={**h, "X-File-Sha256": "0" * 64},
            content=out).status_code, 400)
        # 技师令牌不能写 inbox、不能开别人的箱; 无令牌拒绝
        self.assertEqual(public.post(
            "/member-files/1/upload?box=inbox&filename=x.bin",
            headers=h, content=b"x").status_code, 403)
        self.assertEqual(
            public.get("/member-files/88", headers=h).status_code, 401)
        self.assertEqual(
            public.get("/member-files/1").status_code, 401)
        self.assertIn(public.get(
            "/member-files/1/inbox/%2e%2e%2fsecret", headers=h
        ).status_code, (404, 405))
        # 领队取交付核对; 撤销后令牌失效
        r = public.get("/member-files/1/outbox/成片.mp4",
                       headers=bearer(SEND_KEY))
        self.assertEqual(r.content, out)
        r = public.post("/member-file-token/revoke",
                        headers=bearer(SEND_KEY),
                        json={"worker": "1"})
        self.assertEqual(r.json()["revoked"], 1)
        self.assertEqual(
            public.get("/member-files/1", headers=h).status_code, 401)

    def test_member_file_signed_url_download_upload(self):
        import hashlib
        from urllib.parse import urlparse
        payload = b"signed-url-material" * 1024
        sha = hashlib.sha256(payload).hexdigest()
        r = public.post(
            "/member-files/1/upload?box=inbox&filename=签名素材.bin",
            headers={**bearer(SEND_KEY), "X-File-Sha256": sha},
            content=payload)
        self.assertEqual(r.status_code, 200, r.text)
        # 无 send key 不能签; 签下载+上传 (上传绑 SHA)
        self.assertEqual(public.post(
            "/member-file-signed-url",
            json={"worker": "1",
                  "download_filename": "签名素材.bin"}
        ).status_code, 401)
        r = public.post(
            "/member-file-signed-url", headers=bearer(SEND_KEY),
            json={"worker": "1",
                  "download_filename": "签名素材.bin",
                  "upload_filename": "签名回传.bin",
                  "upload_sha256": sha})
        self.assertEqual(r.status_code, 200, r.text)
        access = r.json()
        dl = urlparse(access["download_url"])
        ul = urlparse(access["upload_url"])
        dl_path = dl.path + "?" + dl.query
        ul_path = ul.path + "?" + ul.query
        # 无 Authorization 头下载/Range; 篡改签名/串文件拒绝
        r = public.get(dl_path)
        self.assertEqual(r.content, payload)
        r = public.get(dl_path, headers={"Range": "bytes=0-9"})
        self.assertEqual((r.status_code, r.content),
                         (206, payload[:10]))
        bad = dl_path[:-1] + ("0" if dl_path[-1] != "0" else "1")
        self.assertEqual(public.get(bad).status_code, 401)
        self.assertEqual(public.get(
            dl_path.replace("inbox/", "outbox/")).status_code, 401)
        self.assertEqual(public.get(
            "/member-files/1/inbox/签名素材.bin").status_code, 401)
        # 上传绑 SHA: 错字节拒绝, 对字节落 outbox, 同名不覆盖
        self.assertEqual(public.post(
            ul_path, content=b"wrong").status_code, 400)
        r = public.post(ul_path, content=payload)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["box"], r.json()["sha256"]),
                         ("outbox", sha))
        self.assertEqual(public.post(
            ul_path, content=payload).status_code, 409)
        # 过期签名拒绝 (直接构造过期 exp 重签)
        import time as _time
        exp = int(_time.time()) - 10
        sig = svc._member_file_signature(
            "1", "download", "inbox", "签名素材.bin", exp)
        self.assertEqual(public.get(
            f"/member-files/1/inbox/签名素材.bin"
            f"?exp={exp}&sig={sig}").status_code, 401)
        # 清理本用例文件, 不污染同文件其他用例的清单断言
        for box, name in (("inbox", "签名素材.bin"),
                          ("outbox", "签名回传.bin")):
            os.remove(os.path.join(
                DELIVERIES, "互联", "1号技师", box, name))

    def test_member_file_chunk_upload_resume(self):
        import hashlib
        import time as _time
        from urllib.parse import urlparse
        payload = bytes(range(256)) * 3000  # 768000 字节
        sha = hashlib.sha256(payload).hexdigest()
        chunk_size = 262144
        total_chunks = -(-len(payload) // chunk_size)
        # 签不绑 SHA 的上传 URL, 分片参数带 file_sha256
        r = public.post(
            "/member-file-signed-url", headers=bearer(SEND_KEY),
            json={"worker": "1",
                  "upload_filename": "分片回传.bin"})
        self.assertEqual(r.status_code, 200, r.text)
        ul = urlparse(r.json()["upload_url"])
        base_q = (f"{ul.path}?{ul.query}&file_sha256={sha}"
                  f"&total_size={len(payload)}"
                  f"&chunk_size={chunk_size}"
                  f"&total_chunks={total_chunks}")
        def chunk(i):
            return payload[i * chunk_size:(i + 1) * chunk_size]
        # 篡改签名拒绝; 参数不合法拒绝
        bad = base_q.replace("sig=", "sig=0", 1)
        self.assertEqual(public.post(
            bad + "&action=status").status_code, 401)
        self.assertEqual(public.post(
            base_q + "&action=chunk&index=99",
            content=b"x").status_code, 400)
        self.assertEqual(public.post(
            base_q + "&action=chunk&index=0",
            content=b"short").status_code, 400)
        # 先传 0、2 两片 (模拟中途断), status 查已收/缺片
        for i in (0, 2):
            r = public.post(base_q + f"&action=chunk&index={i}",
                            content=chunk(i))
            self.assertEqual(r.status_code, 200, r.text)
        r = public.post(base_q + "&action=status")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["received"], [0, 2])
        self.assertEqual(r.json()["missing"], [1])
        self.assertFalse(r.json()["exists"])
        # 分片没齐 complete 拒绝; 补齐缺片 (重传已有片也行)
        self.assertEqual(public.post(
            base_q + "&action=complete").status_code, 409)
        r = public.post(base_q + "&action=chunk&index=0",
                        content=chunk(0))
        self.assertEqual(r.status_code, 200, r.text)
        r = public.post(base_q + "&action=chunk&index=1",
                        content=chunk(1))
        self.assertEqual(r.json()["received_count"], total_chunks)
        r = public.post(base_q + "&action=complete")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["size"], r.json()["sha256"]),
                         (len(payload), sha))
        target = os.path.join(
            DELIVERIES, "互联", "1号技师", "outbox", "分片回传.bin")
        with open(target, "rb") as f:
            self.assertEqual(f.read(), payload)
        # 同名不覆盖: status 报 exists, chunk/complete 409
        r = public.post(base_q + "&action=status")
        self.assertTrue(r.json()["exists"])
        self.assertEqual(public.post(
            base_q + "&action=chunk&index=0",
            content=chunk(0)).status_code, 409)
        # 合并 SHA 不符拒绝且不落盘
        wrong = "0" * 64
        r = public.post(
            "/member-file-signed-url", headers=bearer(SEND_KEY),
            json={"worker": "1",
                  "upload_filename": "分片坏.bin"})
        ul2 = urlparse(r.json()["upload_url"])
        q2 = (f"{ul2.path}?{ul2.query}&file_sha256={wrong}"
              f"&total_size={len(payload)}"
              f"&chunk_size={chunk_size}"
              f"&total_chunks={total_chunks}")
        for i in range(total_chunks):
            self.assertEqual(public.post(
                q2 + f"&action=chunk&index={i}",
                content=chunk(i)).status_code, 200)
        self.assertEqual(public.post(
            q2 + "&action=complete").status_code, 400)
        self.assertFalse(os.path.exists(os.path.join(
            DELIVERIES, "互联", "1号技师", "outbox", "分片坏.bin")))
        # 过期分片暂存被清理 (meta mtime 拨回 8 天前)
        chunks_root = os.path.join(
            DELIVERIES, "互联", "1号技师", "outbox", ".chunks")
        sessions = os.listdir(chunks_root)
        self.assertEqual(len(sessions), 1)
        old = _time.time() - 8 * 24 * 3600
        os.utime(os.path.join(
            chunks_root, sessions[0], "meta.json"), (old, old))
        self.assertEqual(public.post(
            base_q + "&action=status").status_code, 200)
        self.assertFalse(os.path.exists(chunks_root))
        os.remove(target)

    def test_member_file_copy_and_landed_notify(self):
        import hashlib as _hl
        payload = b"relay-copy-payload" * 4096
        sha = _hl.sha256(payload).hexdigest()
        # 落箱通知改只记日志 (删群聊后不再扫群唤醒)
        with self.assertLogs("pmo-owner-dispatch",
                             level="INFO") as cm:
            r = public.post(
                "/member-files/1/upload?box=outbox"
                "&filename=接力图.jpg",
                headers=bearer(SEND_KEY), content=payload)
        self.assertEqual(r.status_code, 200, r.text)
        joined = "\n".join(cm.output)
        self.assertIn("member file landed", joined)
        self.assertIn("接力图.jpg", joined)
        self.assertIn(sha, joined)
        # 箱间复制: 无 send key 401
        body = {"from_worker": "1", "filename": "接力图.jpg",
                "to_worker": "88"}
        self.assertEqual(public.post(
            "/member-file-copy", json=body).status_code, 401)
        r = public.post("/member-file-copy",
                        headers=bearer(SEND_KEY), json=body)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["size"], len(payload))
        self.assertEqual(d["sha256"], sha)
        self.assertIn("elapsed_ms", d)
        dst = os.path.join(DELIVERIES, "互联", "88号技师",
                           "inbox", "接力图.jpg")
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), payload)
        # 同名不覆盖 409; 源不存在 404; 未知技师 400
        self.assertEqual(public.post(
            "/member-file-copy", headers=bearer(SEND_KEY),
            json=body).status_code, 409)
        self.assertEqual(public.post(
            "/member-file-copy", headers=bearer(SEND_KEY),
            json={**body, "filename": "没有.jpg",
                  "to_filename": "x.jpg"}).status_code, 404)
        self.assertEqual(public.post(
            "/member-file-copy", headers=bearer(SEND_KEY),
            json={**body, "to_worker": "99"}).status_code, 400)
        os.remove(dst)
        os.remove(os.path.join(
            DELIVERIES, "互联", "1号技师", "outbox", "接力图.jpg"))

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
