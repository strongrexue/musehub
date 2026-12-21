import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from auto_forward import AutoForwardWatcher


class AutoForwardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "watches.json")
        self.now = time.time()
        self.history = {"messages": [
            {"seq": 1, "kind": "worker", "complete": True,
             "at": "2020-01-01T00:00:00+08:00",
             "attachments": [{
                 "name": "old.png",
                 "rel_path": "workspace/old.png"}]},
        ]}
        self.direct_calls = []
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def watcher(self, direct=None):
        def history_fn(wid, sync=True, session_id=None):
            return self.history

        def direct_fn(src, target, rel, name):
            self.direct_calls.append((src, target, rel, name))
            if direct is not None:
                return direct
            return {"ok": True, "file": {
                "name": name,
                "rel_path": "workspace/user/files/forward-" + name}}

        def send_fn(origin, text):
            self.sent.append((origin, text))
            return {"ok": True}

        return AutoForwardWatcher(
            history_fn=history_fn, direct_forward_fn=direct_fn,
            send_origin_fn=send_fn,
            label_fn=lambda wid: f"{wid}号技师",
            path=self.path, poll_s=5)

    def register_active(self, watcher, chat_id="origin-chat"):
        reg = watcher.register(
            "88", "project-session", "转发测试",
            {"surface": "side_chat", "chat_id": chat_id})
        self.assertTrue(reg["ok"], reg)
        self.assertTrue(watcher.activate(reg["watch_id"]))
        return reg["watch_id"]

    def add_attachment(self, seq, name, rel=None):
        self.history["messages"].append({
            "seq": seq, "kind": "worker", "complete": True,
            "ts": time.time() + 1,
            "attachments": [{
                "name": name,
                "rel_path": rel or f"workspace/{name}"}]})

    def test_new_attachment_forwarded_once_old_ignored(self):
        watcher = self.watcher()
        self.register_active(watcher)
        self.add_attachment(2, "new.png")
        # 呈现项与正式稿同路径重复出现，只转一次。
        self.add_attachment(3, "new.png")
        results = watcher.poll_once()
        self.assertEqual([r["ok"] for r in results], [True])
        self.assertEqual(len(self.direct_calls), 1)
        self.assertEqual(self.direct_calls[0][1], "leader")
        self.assertEqual(self.sent[0][0]["chat_id"], "origin-chat")
        # 一行提示: 谁+项目+sandbox 路径, 无多行展示话术。
        self.assertEqual(
            self.sent[0][1],
            "88号技师「转发测试」成果已到："
            "sandbox://workspace/user/files/forward-new.png")
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(len(self.sent), 1)

    def test_multiple_files_each_forwarded(self):
        watcher = self.watcher()
        self.register_active(watcher)
        self.add_attachment(2, "clip1.mp4")
        self.add_attachment(3, "clip2.mp4")
        self.add_attachment(4, "clip3.mp4")
        results = watcher.poll_once()
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["ok"] for r in results))
        self.assertEqual(len(self.sent), 3)

    def test_failure_notified_to_origin_only(self):
        watcher = self.watcher(direct={
            "ok": False, "detail": "源文件取不到，未直传"})
        self.register_active(watcher)
        self.add_attachment(2, "bad.png")
        results = watcher.poll_once()
        self.assertFalse(results[0]["ok"])
        self.assertTrue(results[0]["notified"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0]["chat_id"], "origin-chat")
        self.assertIn("自动转发失败", self.sent[0][1])
        self.assertIn("未改发其他会话", self.sent[0][1])
        self.assertEqual(watcher.poll_once(), [])

    def test_latest_dispatch_supersedes_old_origin(self):
        watcher = self.watcher()
        self.register_active(watcher, chat_id="old-origin")
        self.register_active(watcher, chat_id="new-origin")
        self.add_attachment(2, "fresh.png")
        watcher.poll_once()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0]["chat_id"], "new-origin")

    def test_restart_recovers_active_watch_and_dedupe(self):
        watcher = self.watcher()
        self.register_active(watcher)
        self.add_attachment(2, "persist.png")
        watcher.poll_once()
        watcher2 = self.watcher()
        self.assertEqual(watcher2.snapshot()["active"], 1)
        self.assertEqual(watcher2.poll_once(), [])
        self.assertEqual(len(self.sent), 1)

    def test_side_chat_without_chat_id_rejected(self):
        watcher = self.watcher()
        reg = watcher.register(
            "88", "project-session", "转发测试",
            {"surface": "side_chat", "label": "某旁聊"})
        self.assertFalse(reg["ok"])
        self.assertIn("chat_id", reg["detail"])


if __name__ == "__main__":
    unittest.main()
