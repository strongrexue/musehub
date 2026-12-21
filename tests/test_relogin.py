#!/usr/bin/env python3
"""存量重登测试 (owner 2026-12-16): 复用原 profile、永不删、
旧 cookie 不误判、清缓存才清、预检不通不开窗。

运行: python3 -m unittest tests.test_relogin -v
不碰真实账号/网络/浏览器: pw_engine/vnc_login 用假模块顶替,
预检注入假实现。假 cookie 值只验证变化检测, 不记日志。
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
    return {"ok": True, "exit_type": "proxy" if proxy else "direct",
            "results": [{"host": "muse.ai", "ok": True,
                         "latency_ms": 111, "status": 200, "error": ""},
                        {"host": "auth.meta.com", "ok": True,
                         "latency_ms": 99, "status": 404, "error": ""}],
            "detail": "登录前预检通过"}


def preflight_fail(proxy):
    return {"ok": False, "exit_type": "proxy" if proxy else "direct",
            "results": [{"host": "muse.ai", "ok": True,
                         "latency_ms": 111, "status": 200, "error": ""},
                        {"host": "auth.meta.com", "ok": False,
                         "latency_ms": 5001, "status": 0,
                         "error": "超时"}],
            "detail": "登录前预检未通过，未打开登录窗口（出口：%s）："
                      "muse.ai 正常（111ms）；auth.meta.com 不通"
                      "（超时，5001ms）。请检查代理/网络后重试。"
                      % ("专属代理" if proxy else "直连")}


class FakePage:
    viewport_size = {"width": 1280, "height": 860}

    def goto(self, url, **kw):
        self.url = url


class FakeContext:
    """cookie 值由类变量控制, 测试中途改值模拟重新登录签发。"""
    sess_value = None

    def __init__(self):
        self.pages = [FakePage()]

    def cookies(self):
        if FakeContext.sess_value:
            return [{"name": "hatch_sess",
                     "value": FakeContext.sess_value}]
        return []


class FakeSender:
    launches = []

    def __init__(self, login_wait=120):
        self.login_wait = login_wait

    def _launch(self, profile_dir, proxy, viewport=None, **kw):
        FakeSender.launches.append(
            {"profile_dir": profile_dir, "proxy": proxy})
        os.makedirs(profile_dir, exist_ok=True)
        return object(), FakeContext()

    def _close(self, pw, context):
        pass


class ReloginTest(unittest.TestCase):
    def setUp(self):
        FakeSender.launches = []
        FakeContext.sess_value = None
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
        fake_vnc.headed_launch_kwargs = (
            lambda display, viewport=None: {"env": {}})
        self._old_vnc = sys.modules.get("vnc_login")
        sys.modules["vnc_login"] = fake_vnc
        self.td = tempfile.TemporaryDirectory()
        # 存量 profile: 目录 + 标记文件 (模拟已有数据)
        self.profile = os.path.join(self.td.name, "acc-existing")
        os.makedirs(os.path.join(self.profile, "Default"))
        self.marker = os.path.join(self.profile, "Default", "marker.txt")
        with open(self.marker, "w") as f:
            f.write("keep-me")
        self.finalized = []

    def tearDown(self):
        for name, old in (("pw_engine", self._old_pw),
                          ("vnc_login", self._old_vnc)):
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        self.td.cleanup()

    def make_manager(self, preflight_fn=preflight_ok, finalize=None):
        def on_logged_in(session):
            self.finalized.append(session)
            if finalize is not None:
                return finalize(session)
            return True, "重新登录成功", {"relogin": True}
        return ls.LoginSessionManager(
            self.td.name, on_logged_in=on_logged_in,
            preflight_fn=preflight_fn)

    def start_relogin(self, mgr, **kw):
        return mgr.start(
            kind="admin", label="muse8", role="relogin",
            worker_label="8号技师", mode="relogin", member_id="8",
            account_id="acc-existing", profile_dir=self.profile, **kw)

    def wait_last(self, mgr, session_id, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            last = mgr.last()
            if last and last["session_id"] == session_id and \
                    last["status"] in ("done", "failed", "cancelled",
                                       "timeout"):
                return last
            time.sleep(0.02)
        self.fail("session did not finish: %r" % (mgr.current(),))

    def assert_marker_kept(self):
        with open(self.marker) as f:
            self.assertEqual(f.read(), "keep-me")

    # 旧失效 cookie 还在: 窗口不被误判关闭; 值变了才收尾
    def test_old_cookie_not_mistaken_then_new_value_finishes(self):
        FakeContext.sess_value = "old-expired-value"
        mgr = self.make_manager()
        pub = self.start_relogin(mgr)
        self.assertEqual(pub["mode"], "relogin")
        self.assertEqual(pub["member_id"], "8")
        # 等开窗+快照 (2 秒落稳) 后再观察: 仍 running, 没收尾
        time.sleep(4)
        cur = mgr.current()
        self.assertIsNotNone(cur)
        self.assertEqual(cur["status"], "running")
        self.assertIn("复用原 profile", cur["detail"])
        self.assertEqual(self.finalized, [])
        # 模拟用户登上: 新 cookie 签发
        FakeContext.sess_value = "new-value"
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "done")
        self.assertEqual(len(self.finalized), 1)
        self.assertEqual(self.finalized[0].account_id, "acc-existing")
        self.assertEqual(FakeSender.launches[0]["profile_dir"],
                         self.profile)
        self.assert_marker_kept()

    # 取消重登: profile 原样保留
    def test_cancel_keeps_profile(self):
        FakeContext.sess_value = "old-expired-value"
        mgr = self.make_manager()
        pub = self.start_relogin(mgr)
        time.sleep(3)
        self.assertTrue(mgr.cancel(pub["session_id"]))
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "cancelled")
        self.assert_marker_kept()
        self.assertEqual(self.finalized, [])

    # 预检不通: 不开窗, profile 保留, detail 明示域名
    def test_preflight_fail_no_window_keeps_profile(self):
        mgr = self.make_manager(preflight_fn=preflight_fail)
        pub = self.start_relogin(mgr)
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "failed")
        self.assertEqual(FakeSender.launches, [])
        self.assertIn("auth.meta.com 不通", last["detail"])
        self.assertIn("未打开登录窗口", last["detail"])
        self.assert_marker_kept()

    # 验证失败 (finalize 返回 False): profile 仍保留
    def test_finalize_fail_keeps_profile(self):
        FakeContext.sess_value = None
        mgr = self.make_manager(
            finalize=lambda s: (False, "验证未通过", None))
        pub = self.start_relogin(mgr)

        def login_later():
            time.sleep(3)
            FakeContext.sess_value = "new-value"
        threading.Thread(target=login_later, daemon=True).start()
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "failed")
        self.assert_marker_kept()

    # 清缓存重登: 唯一清 profile 内容的入口 (目录保留)
    def test_clear_profile_first_wipes_contents(self):
        FakeContext.sess_value = None
        mgr = self.make_manager()
        pub = self.start_relogin(mgr, clear_profile_first=True)

        def login_later():
            time.sleep(3)
            FakeContext.sess_value = "new-value"
        threading.Thread(target=login_later, daemon=True).start()
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "done")
        self.assertTrue(os.path.isdir(self.profile))
        self.assertFalse(os.path.exists(self.marker))

    # 重登代理传给 _launch (与派单同出口), public 不含凭据
    def test_relogin_proxy_passed_no_credentials_in_public(self):
        FakeContext.sess_value = None
        proxy = {"server": "http://127.0.0.1:20201",
                 "username": "fake-u", "password": "fake-p"}
        mgr = self.make_manager()
        pub = self.start_relogin(mgr, proxy=dict(proxy))

        def login_later():
            time.sleep(3)
            FakeContext.sess_value = "new-value"
        threading.Thread(target=login_later, daemon=True).start()
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "done")
        self.assertEqual(FakeSender.launches[0]["proxy"], proxy)
        self.assertEqual(last["exit_type"], "proxy")
        self.assertNotIn("fake-p", str(last))
        self.assertNotIn("fake-u", str(last))

    # 同一 profile 正在 verifying: 再开重登报忙, 不并行占目录
    def test_same_profile_verifying_busy(self):
        FakeContext.sess_value = None
        gate = threading.Event()

        def slow_finalize(session):
            gate.wait(timeout=15)
            return True, "ok", {"relogin": True}

        mgr = self.make_manager(finalize=slow_finalize)
        pub = self.start_relogin(mgr)

        def login_later():
            time.sleep(3)
            FakeContext.sess_value = "new-value"
        threading.Thread(target=login_later, daemon=True).start()
        deadline = time.time() + 15
        while time.time() < deadline:
            cur = mgr.current()
            if cur and cur["status"] == "verifying":
                break
            time.sleep(0.05)
        else:
            self.fail("never reached verifying")
        with self.assertRaises(ls.LoginBusyError):
            self.start_relogin(mgr)
        gate.set()
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "done")
        self.assert_marker_kept()

    # 新账号登录行为不变: 取消仍删临时 profile
    def test_new_login_cancel_still_cleans_temp_profile(self):
        FakeContext.sess_value = None
        mgr = self.make_manager()
        pub = mgr.start(kind="admin", label="新账号", role="worker",
                        worker_label="新技师")
        time.sleep(1)
        self.assertTrue(mgr.cancel(pub["session_id"]))
        last = self.wait_last(mgr, pub["session_id"])
        self.assertEqual(last["status"], "cancelled")
        # 只剩存量 profile, 新账号临时目录已删
        self.assertEqual(os.listdir(self.td.name), ["acc-existing"])


if __name__ == "__main__":
    unittest.main()
