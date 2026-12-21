#!/usr/bin/env python3
"""登录会话接管测试（owner 2026-12-16）：新开不等待旧会话。

- waiting/running 旧会话被新 start 自动取消接管，不报 LoginBusyError；
- verifying 旧会话不打断、并行保存完成；
- 僵尸会话（线程已死挂 active）自动清理。
运行: python3 -m unittest tests.test_login_takeover -v
"""
import os
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import login_session as ls  # noqa: E402


def preflight_ok(proxy):
    return {"ok": True, "exit_type": "direct",
            "results": [{"host": "muse.ai", "ok": True,
                         "latency_ms": 1, "status": 200, "error": ""}],
            "detail": "ok"}


class FakePage:
    viewport_size = {"width": 1280, "height": 860}

    def goto(self, url, **kw):
        self.url = url


class FakeContext:
    def __init__(self):
        self.pages = [FakePage()]

    def cookies(self):
        return [{"name": "hatch_sess", "value": "fake"}]


class FakeSender:
    def __init__(self, login_wait=120):
        pass

    def _launch(self, profile_dir, proxy, viewport=None, **kw):
        os.makedirs(profile_dir, exist_ok=True)
        return object(), FakeContext()

    def _close(self, pw, context):
        pass


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        fake_pw = types.ModuleType("pw_engine")
        fake_pw.PlaywrightSender = FakeSender
        self._old_pw = sys.modules.get("pw_engine")
        sys.modules["pw_engine"] = fake_pw
        fake_vnc = types.ModuleType("vnc_login")

        class FakeStack:
            display = ":99"

            def __init__(self, **kw):
                pass

            def start(self):
                pass

            def stop(self):
                pass

        fake_vnc.VncStack = FakeStack
        fake_vnc.headed_launch_kwargs = lambda d, v=None: {"env": {}}
        self._old_vnc = sys.modules.get("vnc_login")
        sys.modules["vnc_login"] = fake_vnc
        self.td = tempfile.TemporaryDirectory()

    def tearDown(self):
        for name, old in (("pw_engine", self._old_pw),
                          ("vnc_login", self._old_vnc)):
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        self.td.cleanup()

    def wait_status(self, mgr, sid, statuses, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with mgr._lock:
                s = mgr._sessions.get(sid)
                st = s.status if s else None
                detail = s.detail if s else ""
            if st in statuses:
                return st, detail
            if s is None and mgr.last() \
                    and mgr.last()["session_id"] == sid:
                return mgr.last()["status"], mgr.last()["detail"]
            time.sleep(0.02)
        self.fail(f"session {sid} not in {statuses}")

    def test_new_start_supersedes_waiting(self):
        gate = threading.Event()
        calls = []

        def blocking_preflight(proxy):
            calls.append(1)
            if len(calls) == 1:
                gate.wait(10)  # 第一会话卡在预检（waiting）
            return preflight_ok(proxy)

        mgr = ls.LoginSessionManager(
            self.td.name,
            on_logged_in=lambda s: (True, "已保存", {"ok": True}),
            preflight_fn=blocking_preflight)
        first = mgr.start(kind="admin", label="a", role="worker",
                          worker_label="a")
        time.sleep(0.2)
        t0 = time.time()
        second = mgr.start(kind="admin", label="b", role="worker",
                           worker_label="b")  # 不应抛忙、不应等待
        self.assertLess(time.time() - t0, 2)
        self.assertEqual(mgr.current()["session_id"],
                         second["session_id"])
        gate.set()
        st, detail = self.wait_status(mgr, first["session_id"],
                                      ("cancelled",))
        self.assertIn("接管", detail)
        st, _ = self.wait_status(mgr, second["session_id"], ("done",))
        self.assertEqual(st, "done")

    def test_verifying_not_interrupted(self):
        gate = threading.Event()

        def slow_save(session):
            gate.wait(10)
            return True, "已保存", {"ok": True}

        mgr = ls.LoginSessionManager(
            self.td.name, on_logged_in=slow_save,
            preflight_fn=preflight_ok)
        first = mgr.start(kind="admin", label="a", role="worker",
                          worker_label="a")
        self.wait_status(mgr, first["session_id"], ("verifying",))
        second = mgr.start(kind="admin", label="b", role="worker",
                           worker_label="b")
        with mgr._lock:
            old = mgr._sessions[first["session_id"]]
        self.assertFalse(old.cancel_requested)
        gate.set()
        st, _ = self.wait_status(mgr, first["session_id"], ("done",))
        self.assertEqual(st, "done")
        self.wait_status(mgr, second["session_id"], ("done",))

    def test_zombie_reaped(self):
        mgr = ls.LoginSessionManager(
            self.td.name,
            on_logged_in=lambda s: (True, "已保存", {"ok": True}),
            preflight_fn=preflight_ok)
        zombie = ls.LoginSession(
            kind="admin", label="z", role="worker", worker_label="z",
            account_id="mhub-zombie",
            profile_dir=os.path.join(self.td.name, "mhub-zombie"))
        zombie.status = "running"
        zombie.thread = threading.Thread(target=lambda: None)
        zombie.thread.start()
        zombie.thread.join()
        with mgr._lock:
            mgr._session = zombie
            mgr._sessions[zombie.session_id] = zombie
        self.assertIsNone(mgr.current())
        self.assertEqual(zombie.status, "timeout")
        # 僵尸清理后可立刻开新会话
        pub = mgr.start(kind="admin", label="b", role="worker",
                        worker_label="b")
        self.wait_status(mgr, pub["session_id"], ("done",))


if __name__ == "__main__":
    unittest.main()
