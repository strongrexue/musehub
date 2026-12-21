#!/usr/bin/env python3
"""仅账号全功能 + 私聊异步确认回归（合成数据，不真发）。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import private_chat as pc


class AsyncSendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "log.json")
        os.environ["MUSEHUB_CHAT_READ_FILE"] = os.path.join(
            self.tmp.name, "read.json")
        os.environ["MUSEHUB_CHAT_READ_FILE"] = os.environ[
            "MUSEHUB_CHAT_READ_FILE"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_async_dispatching_then_sent_no_duplicate(self):
        gate = threading.Event()
        calls = []

        def dispatch(wid, message, session_id=None, options=None):
            calls.append((wid, message, session_id))
            gate.wait(5)
            return {"ok": True, "channel": "proto", "task_id": None,
                    "session_id": session_id, "detail": "sent"}

        first = pc.send_private_async(
            "mhub-acct", "慢发送", dispatch_fn=dispatch,
            idempotency_key="slow-1", path=self.path)
        self.assertEqual(first["status"], "dispatching")
        self.assertTrue(first["accepted"])
        dup = pc.send_private_async(
            "mhub-acct", "慢发送", dispatch_fn=dispatch,
            idempotency_key="slow-1", path=self.path)
        self.assertTrue(dup["duplicate"])
        self.assertEqual(
            pc.send_status("mhub-acct", "slow-1", path=self.path)["status"],
            "dispatching")
        gate.set()
        for _ in range(50):
            status = pc.send_status(
                "mhub-acct", "slow-1", path=self.path)
            if status and status["status"] == "sent":
                break
            time.sleep(0.05)
        self.assertEqual(status["status"], "sent")
        self.assertEqual(len(calls), 1)

    def test_safe_failed_retry_only_with_flag(self):
        calls = []

        def dispatch(wid, message, session_id=None, options=None):
            calls.append(message)
            if len(calls) == 1:
                return {"ok": False, "channel": None, "task_id": None,
                        "error": "session_expired",
                        "status": "session_expired",
                        "safe_to_retry": True, "uncertain": False,
                        "detail": "登录失效，未发送"}
            return {"ok": True, "channel": "proto", "task_id": None,
                    "detail": "sent"}

        first = pc.send_private(
            "mhub-acct", "重试我", dispatch_fn=dispatch,
            idempotency_key="retry-1", path=self.path)
        self.assertEqual(first["status"], "failed")
        self.assertTrue(first["safe_to_retry"])
        dup = pc.send_private(
            "mhub-acct", "重试我", dispatch_fn=dispatch,
            idempotency_key="retry-1", path=self.path)
        self.assertTrue(dup["duplicate"])
        self.assertEqual(len(calls), 1)
        retried = pc.send_private(
            "mhub-acct", "重试我", dispatch_fn=dispatch,
            idempotency_key="retry-1", path=self.path,
            retry_failed=True)
        self.assertEqual(retried["status"], "sent")
        self.assertEqual(retried["attempts"], 2)
        self.assertEqual(len(calls), 2)

    def test_uncertain_never_retries_and_history_reconciles(self):
        calls = []

        def dispatch(wid, message, session_id=None, options=None):
            calls.append(message)
            return {"ok": False, "channel": "proto", "task_id": None,
                    "error": "proto_uncertain",
                    "status": "proto_uncertain",
                    "safe_to_retry": False, "uncertain": True,
                    "detail": "发送结果不确定，可能已发出"}

        first = pc.send_private(
            "mhub-acct", "可能已发", dispatch_fn=dispatch,
            idempotency_key="uncertain-1", path=self.path)
        self.assertEqual(first["status"], "uncertain")
        dup = pc.send_private(
            "mhub-acct", "可能已发", dispatch_fn=dispatch,
            idempotency_key="uncertain-1", path=self.path,
            retry_failed=True)
        self.assertTrue(dup["duplicate"])
        self.assertEqual(len(calls), 1)
        changed = pc.reconcile_send_records(
            "mhub-acct",
            [{"role": "user", "text": "可能已发",
              "at": first["created_at"]}],
            session_id=None, path=self.path)
        self.assertEqual(changed, 1)
        self.assertEqual(
            pc.send_status("mhub-acct", "uncertain-1",
                           path=self.path)["status"], "sent")

    def test_stale_dispatching_becomes_uncertain(self):
        gate = threading.Event()

        def dispatch(wid, message, session_id=None, options=None):
            gate.wait(5)
            return {"ok": True, "channel": "proto", "detail": "sent"}

        pc.send_private_async(
            "mhub-acct", "卡住", dispatch_fn=dispatch,
            idempotency_key="stale-1", path=self.path)
        with open(self.path, encoding="utf-8") as fh:
            store = json.load(fh)
        store["records"][0]["updated_at"] = "2020-01-01T00:00:00+00:00"
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(store, fh)
        status = pc.send_status("mhub-acct", "stale-1", path=self.path)
        self.assertEqual(status["status"], "uncertain")
        self.assertFalse(status["safe_to_retry"])
        gate.set()
        for _ in range(50):
            if pc.send_status("mhub-acct", "stale-1",
                              path=self.path)["status"] == "sent":
                break
            time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
