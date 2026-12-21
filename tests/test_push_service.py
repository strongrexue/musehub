import json
import pathlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import push_service as ps


class PushServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ps.DATA_DIR = self.tmp.name
        ps.SUBS_FILE = os.path.join(self.tmp.name, "subs.json")
        ps.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        ps.DIAG_FILE = os.path.join(self.tmp.name, "diag.json")
        ps.VAPID_FILE = os.path.join(self.tmp.name, "vapid.pem")

    def tearDown(self):
        self.tmp.cleanup()

    def test_subscribe_cap_and_unsubscribe(self):
        for i in range(12):
            ps.subscribe({"endpoint": f"https://push.example/{i}",
                          "keys": {"p256dh": "a", "auth": "b"}})
        self.assertEqual(len(ps._subs()), ps.MAX_SUBS)
        ps.unsubscribe("https://push.example/11")
        self.assertEqual(len(ps._subs()), ps.MAX_SUBS - 1)
        with self.assertRaises(ValueError):
            ps.subscribe({"endpoint": "http://x", "keys": {}})

    def test_poll_baseline_then_new_unread(self):
        items = [{"kind": "unread", "label": "88号技师", "count": 1,
                  "seq": 1, "key": "88|", "text": "旧消息",
                  "url": "/admin/chats?worker=88"}]
        sent = []
        orig_send, orig_collect = ps.send_push, ps._collect_current
        ps.send_push = lambda *a, **kw: sent.append((a, kw)) or 1
        ps._collect_current = lambda: list(items)
        try:
            self.assertEqual(ps.poll_once(), 0)  # 首轮基线不补推
            items[0] = {**items[0], "count": 2, "seq": 2,
                        "text": "新消息"}
            self.assertEqual(ps.poll_once(), 1)
            self.assertEqual(ps.poll_once(), 0)  # 去重
        finally:
            ps.send_push, ps._collect_current = orig_send, orig_collect
        self.assertEqual(len(sent), 1)
        args, kwargs = sent[0]
        self.assertIn("2 条新消息", args[0])
        self.assertIn("新消息", args[1])
        self.assertEqual(args[2], "/admin/chats?worker=88")
        self.assertEqual(args[3], "musehub-summary")
        self.assertEqual(kwargs["extra"]["total"], 2)
        self.assertTrue(kwargs["extra"]["actions"])

    def test_summary_one_card_unread_only(self):
        unread = [
            {"kind": "unread", "label": "领队", "count": 3,
             "text": "好。", "url": "/admin/chats?worker=leader"},
            {"kind": "unread", "label": "88号技师", "count": 1,
             "text": "收到", "url": "/admin/chats?worker=88"},
        ]
        title, body, url, extra = ps._summary_payload(
            unread, unread[1])
        self.assertIn("4 条新消息", title)
        self.assertEqual(body.count(chr(10)), 1)
        self.assertEqual(url, "/admin/chats?worker=88")
        self.assertEqual(extra["items"][0]["url"],
                         "/admin/chats?worker=88")
        self.assertEqual(extra["total"], 4)
        self.assertEqual(
            list(extra["action_urls"].values()),
            ["/admin/chats?worker=88",
             "/admin/chats?worker=leader"])

    def test_sw_push_click_direct(self):
        import pwa
        self.assertIn("addEventListener('push'", pwa.SERVICE_WORKER_JS)
        self.assertIn("notificationclick", pwa.SERVICE_WORKER_JS)
        # 冷启绝对深链开窗；热启 await navigate，失败 postMessage
        # 页面自己跳（iOS PWA navigate 可能不生效）
        self.assertIn("clients.openWindow(target)",
                      pwa.SERVICE_WORKER_JS)
        self.assertIn("await client.navigate(target)",
                      pwa.SERVICE_WORKER_JS)
        self.assertIn("musehub-open", pwa.SERVICE_WORKER_JS)
        self.assertIn("musehub-open", pwa.PWA_SCRIPT)
        self.assertIn("location.assign(u.href)", pwa.PWA_SCRIPT)
        self.assertIn("pushManager.subscribe", pwa.PWA_SCRIPT)
        self.assertIn("开启系统通知", pwa.PWA_SCRIPT)
        # 开启后立即测试 + 已授权留测试入口, 当场确认手机能收到
        self.assertIn("/admin/api/push/test", pwa.PWA_SCRIPT)
        self.assertIn("测试通知", pwa.PWA_SCRIPT)
        self.assertIn("vibrate", pwa.SERVICE_WORKER_JS)
        import inspect
        self.assertIn('"Urgency": "high"',
                      inspect.getsource(ps.send_push))
        self.assertIn('"Topic": topic', inspect.getsource(ps.send_push))
        self.assertIn("/admin/api/push/ack", pwa.SERVICE_WORKER_JS)
        self.assertIn("pushsubscriptionchange", pwa.SERVICE_WORKER_JS)
        self.assertIn("手机未回执", pwa.PWA_SCRIPT)
        # iOS 三态分开: 未装主屏幕 / 已装未授权 / Apple 拒绝
        self.assertIn("iPhone 通知需先安装", pwa.PWA_SCRIPT)
        self.assertIn("分享 → 添加到主屏幕", pwa.PWA_SCRIPT)
        self.assertIn("已从主屏幕打开，但通知未授权", pwa.PWA_SCRIPT)
        self.assertIn("Apple 推送拒绝", pwa.PWA_SCRIPT)
        self.assertIn("web.push.apple.com", pwa.PWA_SCRIPT)
        # 合并一张卡：同 tag 替换、关旧单条卡、展开按钮直达
        self.assertIn("musehub-summary", pwa.SERVICE_WORKER_JS)
        self.assertIn("getNotifications", pwa.SERVICE_WORKER_JS)
        self.assertIn("action_urls", pwa.SERVICE_WORKER_JS)
        self.assertIn("actions: actions", pwa.SERVICE_WORKER_JS)

    def test_ack_and_diagnostics(self):
        ps.subscribe(
            {"endpoint": "https://fcm.googleapis.com/x",
             "keys": {"p256dh": "a", "auth": "b"}},
            {"standalone": True, "platform": "Android",
             "browser": "Edge"})
        diag = ps.diagnostics()
        self.assertEqual(diag["devices"][0]["host"],
                         "fcm.googleapis.com")
        self.assertTrue(diag["devices"][0]["standalone"])
        self.assertFalse(ps.record_ack("a1", "bad", "push-test"))
        self.assertTrue(ps.record_ack(
            "a1", ps._ack_token("a1"), "push-test"))
        self.assertEqual(ps.diagnostics()["last_ack_tag"], "push-test")


if __name__ == "__main__":
    unittest.main()


class ApplePushCompatTests(unittest.TestCase):
    def test_topic_is_32_char_base64url(self):
        for tag in ("push-test", "musehub-summary", "unread-x"):
            topic = ps._push_topic(tag)
            self.assertEqual(len(topic), 32)
            self.assertRegex(topic, r"^[A-Za-z0-9_-]{32}$")
        self.assertEqual(ps._push_topic("push-test"),
                         ps._push_topic("push-test"))

    def test_vapid_subject_not_localhost(self):
        import unittest.mock as mock
        with mock.patch.dict(os.environ,
                             {"MUSEHUB_PUBLIC_URL": "https://hub.example.com:8888"}):
            ps.ACCESS_FILE = "/nonexistent/access.json"
            self.assertEqual(ps._vapid_subject(),
                             "mailto:admin@hub.example.com")


class PushBudgetRetryDiagTests(unittest.TestCase):
    """载荷预算/瞬时重试/诊断脱敏/并发原子写。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ps.DATA_DIR = self.tmp.name
        ps.SUBS_FILE = os.path.join(self.tmp.name, "subs.json")
        ps.STATE_FILE = os.path.join(self.tmp.name, "state.json")
        ps.DIAG_FILE = os.path.join(self.tmp.name, "diag.json")
        ps.VAPID_FILE = os.path.join(self.tmp.name, "vapid.pem")
        ps.ACCESS_FILE = os.path.join(self.tmp.name, "access.json")
        ps.subscribe(
            {"endpoint": "https://push.example.invalid/secret-ep",
             "keys": {"p256dh": "key-a", "auth": "key-b"}})
        self._orig_vapid = ps._vapid
        ps._vapid = lambda: (ps.VAPID_FILE, "pub")

    def tearDown(self):
        ps._vapid = self._orig_vapid
        self.tmp.cleanup()

    def _fake_pywebpush(self, behavior):
        import types
        calls = []

        class WebPushException(Exception):
            def __init__(self, response=None):
                super().__init__("webpush failed")
                self.response = response

        def webpush(**kw):
            calls.append(kw)
            return behavior(len(calls), kw)

        module = types.SimpleNamespace(
            WebPushException=WebPushException, webpush=webpush)
        return module, calls, WebPushException

    def test_payload_budget_trims_extra_keeps_core(self):
        import sys as _sys
        from unittest import mock

        class Resp:
            status_code = 201

        module, calls, _exc = self._fake_pywebpush(
            lambda n, kw: Resp())
        extra = {
            "items": [{"kind": "unread", "label": "技师" * 30,
                       "count": 9, "text": "长" * 500,
                       "url": "/admin/chats?worker=88"}
                      for _ in range(12)],
            "actions": [{"action": "open-0", "title": "看" * 50},
                        {"action": "open-1", "title": "看" * 50}],
            "action_urls": {"open-0": "/a", "open-1": "/b"},
            "total": 42,
            "blob": "x" * 5000,
        }
        with mock.patch.dict(_sys.modules,
                             {"pywebpush": module}):
            ok = ps.send_push("标题" * 100, "正文行\n" * 300,
                              "/admin/chats?worker=88",
                              "musehub-summary", extra=extra)
        self.assertEqual(ok, 1)
        payload = calls[0]["data"]
        self.assertLessEqual(len(payload.encode("utf-8")),
                             ps.PAYLOAD_BUDGET_BYTES)
        data = json.loads(payload)
        self.assertEqual(data["url"], "/admin/chats?worker=88")
        self.assertEqual(data["tag"], "musehub-summary")
        self.assertEqual(data["total"], 42)
        self.assertTrue(data["ack_id"] and data["ack_token"])
        self.assertTrue(data["title"] and data["body"])

    def test_transient_ssl_error_retries_once(self):
        import sys as _sys
        from unittest import mock

        class Resp:
            status_code = 201

        def behavior(n, kw):
            if n == 1:
                raise ConnectionError(
                    "SSL EOF https://push.example.invalid/secret-ep")
            return Resp()

        module, calls, _exc = self._fake_pywebpush(behavior)
        with mock.patch.dict(_sys.modules,
                             {"pywebpush": module}), \
                mock.patch.object(ps.time, "sleep",
                                  lambda *_: None):
            with self.assertLogs("musehub.push",
                                 level="INFO") as logs:
                ok = ps.send_push("t", "b", "/admin/chats",
                                  "musehub-summary")
        self.assertEqual(ok, 1)
        self.assertEqual(len(calls), 2)
        joined = "\n".join(logs.output)
        self.assertNotIn("secret-ep", joined)
        diag = pathlib.Path(ps.DIAG_FILE).read_text(
            encoding="utf-8")
        self.assertNotIn("secret-ep", diag)
        payload = json.loads(calls[0]["data"])
        self.assertNotIn(payload["ack_token"], diag)
        self.assertNotIn("key-a", diag)

    def test_generic_error_records_diag_without_secrets(self):
        import sys as _sys
        from unittest import mock

        def behavior(n, kw):
            raise ValueError(
                "bad https://push.example.invalid/secret-ep")

        module, calls, _exc = self._fake_pywebpush(behavior)
        with mock.patch.dict(_sys.modules,
                             {"pywebpush": module}):
            with self.assertLogs("musehub.push",
                                 level="WARNING") as logs:
                ok = ps.send_push("t", "b", "/admin/chats",
                                  "musehub-summary")
        self.assertEqual(ok, 0)
        self.assertEqual(len(calls), 1)  # 非瞬时不重试
        joined = "\n".join(logs.output)
        self.assertNotIn("secret-ep", joined)
        self.assertNotIn("Traceback", joined)
        diag = ps.diagnostics()
        self.assertEqual(diag["last_failure_reason"], "ValueError")
        self.assertEqual(diag["last_failure_host"],
                         "push.example.invalid")
        raw = pathlib.Path(ps.DIAG_FILE).read_text(
            encoding="utf-8")
        self.assertNotIn("secret-ep", raw)
        self.assertNotIn("key-a", raw)

    def test_atomic_json_concurrent_unique_tmp(self):
        import threading
        path = os.path.join(self.tmp.name, "shared.json")
        errors = []

        def write(i):
            try:
                for _ in range(20):
                    ps._atomic_json(path, {"i": i, "pad": "x" * 200})
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=write, args=(i,))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        data = json.loads(pathlib.Path(path).read_text(
            encoding="utf-8"))
        self.assertIn(data["i"], range(8))
        leftovers = [n for n in os.listdir(self.tmp.name)
                     if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])
