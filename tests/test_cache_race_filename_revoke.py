#!/usr/bin/env python3
"""真毛病修复 C targeted tests:
- fleet_extras 四缓存共享原子 JSON 写并发 (不报错/不留 tmp/JSON 合法)
- admin 中文文件名 helper (参考视频.mp4.001 不变下划线)
- works_wall 缩略图 tmp 唯一
- owner 群令牌撤销 / keepalive / 公网日志过滤 / health 非空
假数据临时目录, 不碰真实环境/网络/服务器。
运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest \
    tests.test_cache_race_filename_revoke -v
"""
import atexit
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="musehub-fixc-test-")
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
DELIVERIES = os.path.join(TMP, "deliveries")
os.makedirs(DELIVERIES, exist_ok=True)
for _k, _v in {
    "PMO_SEND_KEY_FILE": os.path.join(TMP, "send-key.txt"),
    "PMO_UPLOAD_KEY_FILE": os.path.join(TMP, "upload-key.txt"),
    "PMO_WORKERS_FILE": os.path.join(TMP, "workers.json"),
    "PMO_ACCOUNTS_FILE": os.path.join(TMP, "accounts.json"),
    "PMO_LEADER_FILE": os.path.join(TMP, "leader.json"),
    "PMO_ACCESS_FILE": os.path.join(TMP, "access.json"),
    "DELIVERIES_DIR": DELIVERIES,
    "PMO_ADMIN_SETTINGS_FILE": os.path.join(TMP, "admin-settings.json"),
    "PMO_ADMIN_SESSIONS_FILE": os.path.join(TMP, "admin-sessions.json"),
    "PMO_GROUP_FILE_TOKEN_FILE": os.path.join(TMP, "group-file-tokens.json"),
    "PMO_CHAT_FILE_TOKEN_FILE": os.path.join(TMP, "chat-file-tokens.json"),
    "MUSEHUB_GROUP_CHAT_FILE": os.path.join(TMP, "group-chats.json"),
    "PMO_PUBLIC_URL": "https://musehub.example.invalid:18443",
    "PMO_ACCESS_MODE": "direct",
}.items():
    os.environ.setdefault(_k, _v)
with open(os.environ["PMO_SEND_KEY_FILE"], "w") as f:
    f.write("test-send-key-not-real-0123456789abcdef")
with open(os.environ["PMO_WORKERS_FILE"], "w") as f:
    json.dump({"workers": []}, f)
with open(os.environ["PMO_ACCOUNTS_FILE"], "w") as f:
    json.dump([], f)

try:
    import admin
    import fleet_extras
    import owner_send_service as svc
    from fastapi.testclient import TestClient
except ImportError as e:  # 本地没装 fastapi 时跳过 (容器镜像里有)
    raise unittest.SkipTest(f"deps unavailable: {e}")


def _src(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class FleetCacheRaceTest(unittest.TestCase):
    def test_four_caches_concurrent_writes(self):
        # materials/panel 保存 在缓存锁外; artifacts/email 在锁内
        # (RLock) —— 两种调用姿势都并发压。
        for name, in_lock in (("materials", False), ("panel", False),
                              ("artifacts", True), ("email", True)):
            with self.subTest(cache=name):
                d = os.path.join(TMP, name)
                os.makedirs(d, exist_ok=True)
                path = os.path.join(d, f"{name}-cache.json")
                cache = {}
                cache_lock = (threading.RLock() if in_lock
                              else threading.Lock())
                write_lock = threading.Lock()
                errors = []

                def worker(wid):
                    try:
                        for i in range(25):
                            with cache_lock:
                                cache[str(wid)] = {
                                    "rows": [{"i": i, "名": "素材"}],
                                    "fetched_at": i}
                                if in_lock:
                                    fleet_extras._atomic_write_json_cache(
                                        path, cache, cache_lock,
                                        write_lock)
                            if not in_lock:
                                fleet_extras._atomic_write_json_cache(
                                    path, cache, cache_lock, write_lock)
                    except Exception as e:  # noqa: BLE001
                        errors.append(e)

                threads = [threading.Thread(target=worker, args=(w,))
                           for w in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(30)
                self.assertFalse(any(t.is_alive() for t in threads),
                                 "deadlock")
                self.assertEqual(errors, [])
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)  # 最终 JSON 合法
                self.assertEqual(sorted(data), [str(w) for w in range(8)])
                leftovers = [n for n in os.listdir(d) if n.endswith(".tmp")]
                self.assertEqual(leftovers, [], "tmp 残留")
                self.assertEqual(
                    stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_snapshot_is_deepcopy(self):
        path = os.path.join(TMP, "snap", "c.json")
        cache = {"1": {"rows": [{"name": "原"}]}}
        fleet_extras._atomic_write_json_cache(
            path, cache, threading.Lock(), threading.Lock())
        cache["1"]["rows"][0]["name"] = "改"
        cache["2"] = {}
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f),
                             {"1": {"rows": [{"name": "原"}]}})

    def test_four_save_fns_wired_to_helper(self):
        src = _src("fleet_extras.py")
        for fn, lock in (("_mat_save_cache", "_mat_write_lock"),
                         ("_panel_save_cache", "_panel_write_lock"),
                         ("_art_save_cache", "_art_write_lock"),
                         ("_email_save_cache", "_email_write_lock")):
            self.assertIn(f"def {fn}():", src)
            self.assertIn(lock, src)
        # 四处保存 + helper 定义; 旧共享 tmp 名不再出现
        self.assertEqual(src.count("_atomic_write_json_cache("), 5)
        self.assertNotIn('_cache_file + ".tmp"', src)
        self.assertNotIn('_cache_path + ".tmp"', src)
        self.assertNotIn('path + ".part"', src)


class SafeFilenameTest(unittest.TestCase):
    def test_chinese_volume_name_preserved(self):
        f = admin._safe_member_filename
        self.assertEqual(f("参考视频.mp4.001"), "参考视频.mp4.001")
        self.assertEqual(f("示例项目：终版.mp4"),
                         "示例项目：终版.mp4")
        self.assertEqual(f("café-naïve_2.txt"), "café-naïve_2.txt")
        self.assertEqual(f("第3集、终章！.mkv"), "第3集、终章！.mkv")

    def test_path_danger_removed(self):
        f = admin._safe_member_filename
        self.assertEqual(f("../../参考视频.mp4.001"), "参考视频.mp4.001")
        self.assertEqual(f("..\\..\\evil.sh"), "evil.sh")
        self.assertEqual(f('a:b*c?"<>|.mp4'), "a_b_c_.mp4")
        self.assertEqual(f("..."), "file")
        self.assertEqual(f(""), "file")
        self.assertEqual(f(None), "file")
        self.assertNotIn("/", f("x/y/z.mp4"))
        self.assertLessEqual(len(f("长" * 200 + ".mp4")), 100)

    def test_no_double_escaped_regex_left(self):
        src = _src("admin.py")
        self.assertNotIn(r"\\u4e00", src)
        self.assertNotIn("u4e00", src)
        self.assertEqual(src.count("_safe_member_filename(name)"), 3)


class WorksThumbTmpTest(unittest.TestCase):
    def test_thumb_tmp_unique(self):
        src = _src("works_wall.py")
        self.assertIn('f"{cache_path}.tmp-{os.getpid()}-"', src)
        self.assertIn("uuid.uuid4().hex", src)
        self.assertNotIn('tmp = f"{cache_path}.tmp-{os.getpid()}"', src)


class OwnerRevokeKeepaliveLogTest(unittest.TestCase):
    def setUp(self):
        self._old_token_file = svc._GROUP_FILE_TOKEN_FILE
        self.token_file = os.path.join(TMP, "revoke-tokens.json")
        svc._GROUP_FILE_TOKEN_FILE = self.token_file
        self.addCleanup(
            setattr, svc, "_GROUP_FILE_TOKEN_FILE", self._old_token_file)

    def test_revoke_group_file_tokens(self):
        seed = {
            "a" * 64: {"group_id": "g1", "worker_id": "1",
                       "expires_at": 9999999999},
            "b" * 64: {"group_id": "g1", "worker_id": "2",
                       "expires_at": 9999999999},
            "c" * 64: {"group_id": "g2", "worker_id": "1",
                       "expires_at": 9999999999},
            "d" * 64: "malformed",
        }
        with open(self.token_file, "w") as f:
            json.dump(seed, f)
        with self.assertLogs("pmo-owner-dispatch", level="INFO") as cm:
            self.assertEqual(svc._revoke_group_file_tokens("g1"), 2)
        joined = "\n".join(cm.output)
        self.assertNotIn("a" * 64, joined)  # 日志不记哈希/token
        self.assertNotIn("b" * 64, joined)
        with open(self.token_file) as f:
            left = json.load(f)
        self.assertEqual(sorted(left), ["c" * 64, "d" * 64])
        self.assertEqual(svc._revoke_group_file_tokens("g1"), 0)
        self.assertEqual(svc._revoke_group_file_tokens(""), 0)
        self.assertEqual(svc._revoke_group_file_tokens(None), 0)
        with open(self.token_file) as f:  # 空撤销不误删
            self.assertEqual(sorted(json.load(f)), ["c" * 64, "d" * 64])
        leftovers = [n for n in os.listdir(TMP) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_admin_injects_revoke_fn(self):
        self.assertIn('_ctx["revoke_group_file_tokens_fn"]',
                      _src("admin.py"))

    def test_keepalive_both_listeners(self):
        self.assertEqual(_src("owner_send_service.py").count(
            "timeout_keep_alive=75"), 2)
        import uvicorn
        cfg = uvicorn.Config(svc.app, timeout_keep_alive=75)
        self.assertEqual(cfg.timeout_keep_alive, 75)

    def test_quiet_access_filter(self):
        flt = svc.QuietAccessFilter()

        def rec(msg):
            return logging.LogRecord(
                "uvicorn.access", logging.INFO, __file__, 1, msg, (), None)

        base = '127.0.0.1:1 - "GET %s HTTP/1.1" %s'
        # health/轮询成功过滤不破
        self.assertFalse(flt.filter(rec(base % ("/health", "200 OK"))))
        self.assertFalse(flt.filter(rec(base % ("/health", "304 Not Modified"))))
        self.assertFalse(flt.filter(rec(base % ("/admin/api/works", "200 OK"))))
        # 公网非 2xx / 连接异常保留
        for status in ("301 Moved", "302 Found", "401 Unauthorized",
                       "404 Not Found", "500 Internal Server Error", "-"):
            self.assertTrue(
                flt.filter(rec(base % ("/health", status))), status)
        # 写操作与非轮询路径照记
        self.assertTrue(flt.filter(rec(
            '127.0.0.1:1 - "POST /send HTTP/1.1" 200 OK')))
        self.assertTrue(flt.filter(rec(base % ("/send", "200 OK"))))

    def test_health_nonempty_even_on_snapshot_failure(self):
        public = TestClient(svc.public_app)
        r = public.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content)
        self.assertEqual(r.json().get("service"), "pmo-owner-dispatch")
        self.assertIn("status", r.json())
        orig = svc.MANAGER.snapshot
        svc.MANAGER.snapshot = lambda: (_ for _ in ()).throw(
            RuntimeError("boom"))
        try:
            r = public.get("/health")
        finally:
            svc.MANAGER.snapshot = orig
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content)
        self.assertIn(r.json().get("status"), ("ok", "starting", "down"))


if __name__ == "__main__":
    unittest.main()
