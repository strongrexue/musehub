#!/usr/bin/env python3
"""回单归档防丢测试: drain 取走的回单进持久化 archive 环形缓冲,
GET /reports?archive=1 只读取回正文 (2026-12-16 drain 响应在路上
丢失、正文永久没了的修复)。假 key/临时目录, 不碰真实环境。
运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_reports_archive -v
"""
import json
import os
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="musehub-reports-archive-test-")
SEND_KEY = "test-send-key-not-real-0123456789abcdef"
for k, v in {
    "PMO_SEND_KEY_FILE": os.path.join(TMP, "send-key.txt"),
    "PMO_UPLOAD_KEY_FILE": os.path.join(TMP, "upload-key.txt"),
    "PMO_WORKERS_FILE": os.path.join(TMP, "workers.json"),
    "PMO_ACCOUNTS_FILE": os.path.join(TMP, "accounts.json"),
    "PMO_LEADER_FILE": os.path.join(TMP, "leader.json"),
    "PMO_LEADER_TOKENS_FILE": os.path.join(TMP, "leader-tokens.json"),
    "PMO_ONBOARD_TOKENS_FILE": os.path.join(TMP, "onboard-tokens.json"),
    "PMO_ACCESS_FILE": os.path.join(TMP, "access.json"),
    "PMO_ADMIN_SETTINGS_FILE": os.path.join(TMP, "admin-settings.json"),
    "PMO_LOGIN_TOKENS_FILE": os.path.join(TMP, "login-tokens.json"),
    "PMO_PROXY_TEST_FILE": os.path.join(TMP, "proxy-test.json"),
    "PMO_SEND_STATS_FILE": os.path.join(TMP, "send-stats.json"),
    "PMO_REPORTS_STATE_FILE": os.path.join(TMP, "reports-state.json"),
    "PMO_REPLIES_STATE_FILE": os.path.join(TMP, "replies-state.json"),
    "DELIVERIES_DIR": os.path.join(TMP, "deliveries"),
}.items():
    os.environ[k] = v
with open(os.environ["PMO_SEND_KEY_FILE"], "w") as f:
    f.write(SEND_KEY)
with open(os.environ["PMO_ACCOUNTS_FILE"], "w") as f:
    json.dump([], f)
with open(os.environ["PMO_WORKERS_FILE"], "w") as f:
    json.dump({"workers": []}, f)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import owner_send_service as svc  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class ReportsArchiveTest(unittest.TestCase):
    def setUp(self):
        self.state = os.path.join(
            tempfile.mkdtemp(prefix="reports-state-", dir=TMP),
            "reports-state.json")
        self._orig_state_file = svc.REPORTS_STATE_FILE
        svc.REPORTS_STATE_FILE = self.state
        self.store = svc.ReportStore()

    def tearDown(self):
        svc.REPORTS_STATE_FILE = self._orig_state_file

    def test_drain_archives_body_for_recovery(self):
        rid, is_new = self.store.add("2号技师", "回复", "正文内容甲")
        self.assertTrue(is_new)
        out = self.store.drain()
        self.assertEqual([r["id"] for r in out], [rid])
        self.assertEqual(self.store.peek(), [])
        arch = self.store.archived()
        self.assertEqual(len(arch), 1)
        self.assertEqual(arch[0]["id"], rid)
        self.assertEqual(arch[0]["result"], "正文内容甲")
        # 归档只读: 再取一次不变, 队列仍空
        self.assertEqual(self.store.archived(), arch)
        self.assertEqual(self.store.drain(), [])

    def test_archive_cap_truncates_oldest(self):
        total = svc.REPORTS_ARCHIVE_MAX + 5
        for i in range(total):
            self.store.add("1号技师", "回复", f"回单-{i}")
            self.store.drain()
        arch = self.store.archived()
        self.assertEqual(len(arch), svc.REPORTS_ARCHIVE_MAX)
        self.assertEqual(arch[0]["result"], "回单-5")
        self.assertEqual(arch[-1]["result"], f"回单-{total - 1}")
        # 落盘的 archive 同样截断
        with open(self.state, encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(len(st["archive"]), svc.REPORTS_ARCHIVE_MAX)

    def test_old_state_without_archive_loads(self):
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"queue": [{"worker": "1号技师", "code": "回复",
                                  "result": "旧队列回单", "file": "",
                                  "at": "2026-12-15T00:00:00+00:00",
                                  "id": "oldid00000000001"}],
                       "seen": ["oldid00000000001"]}, f)
        store = svc.ReportStore()
        self.assertEqual(store.archived(), [])
        out = store.drain()
        self.assertEqual(out[0]["result"], "旧队列回单")
        self.assertEqual(store.archived()[0]["result"], "旧队列回单")

    def test_archive_survives_restart(self):
        self.store.add("88号技师", "回复", "重启后还在")
        self.store.drain()
        # 重新实例化 = 模拟容器重启后从 state 文件加载
        store2 = svc.ReportStore()
        self.assertEqual(store2.peek(), [])
        arch = store2.archived()
        self.assertEqual(len(arch), 1)
        self.assertEqual(arch[0]["result"], "重启后还在")

    def test_peek_does_not_archive(self):
        self.store.add("1号技师", "回复", "只 peek 不排空")
        self.assertEqual(len(self.store.peek()), 1)
        self.assertEqual(self.store.archived(), [])
        # peek 不落盘归档: 重启后归档仍空, 队列还在
        store2 = svc.ReportStore()
        self.assertEqual(store2.archived(), [])
        self.assertEqual(len(store2.peek()), 1)

    def test_archive_dedup_by_id(self):
        # 同一 id 再次进归档只留一条 (drain 同批/重复恢复不堆叠)
        rid, _ = self.store.add("1号技师", "回复", "去重正文")
        self.store.drain()
        with self.store._lock:
            self.store.queue.append(dict(self.store.archive[0]))
        self.store.drain()
        arch = self.store.archived()
        self.assertEqual([a["id"] for a in arch], [rid])

    def test_reports_endpoint_archive_param(self):
        orig = svc.REPORTS
        svc.REPORTS = self.store
        try:
            client = TestClient(svc.app)
            public = TestClient(svc.public_app)
            auth = {"Authorization": "Bearer " + SEND_KEY}
            self.store.add("2号技师", "回复", "接口恢复正文")
            # peek 不排空、不进归档
            r = client.get("/reports?peek=1", headers=auth)
            self.assertEqual(len(r.json()["reports"]), 1)
            r = client.get("/reports?archive=1", headers=auth)
            self.assertEqual(r.json()["reports"], [])
            # 默认排空
            r = client.get("/reports", headers=auth)
            self.assertEqual(r.json()["reports"][0]["result"], "接口恢复正文")
            # archive 只读取回正文, 不改状态 (连取两次一致, 队列仍空)
            for _ in range(2):
                r = client.get("/reports?archive=1", headers=auth)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(
                    r.json()["reports"][0]["result"], "接口恢复正文")
            r = client.get("/reports?peek=1", headers=auth)
            self.assertEqual(r.json()["reports"], [])
            # 公网监听: 白名单只认方法+路径, ?archive=1 不影响放行
            r = public.get("/reports?archive=1", headers=auth)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                r.json()["reports"][0]["result"], "接口恢复正文")
            # 无鉴权仍 401
            r = public.get("/reports?archive=1")
            self.assertEqual(r.status_code, 401)
        finally:
            svc.REPORTS = orig


if __name__ == "__main__":
    unittest.main()
