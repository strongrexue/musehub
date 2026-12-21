#!/usr/bin/env python3
"""登录代理一致性 + 登录前预检测试（mock 网络与浏览器启动）。

运行: python3 -m unittest tests.test_login_proxy -v
不碰真实账号/网络/浏览器: pw_engine 用假模块顶替, 预检用注入
的假实现或 mock socket/ssl。假凭据只出现在本文件断言里,
用来验证它们不进日志/接口返回/会话对象。
"""
import base64
import logging
import os
import socket
import ssl
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import login_session as ls  # noqa: E402

FAKE_USER = "fake-login-user"
FAKE_PASS = "fake-login-pass-9f3"
FAKE_PROXY = {"server": "http://127.0.0.1:20288",
              "username": FAKE_USER, "password": FAKE_PASS}


def preflight_ok(proxy):
    return {"ok": True, "exit_type": "proxy" if proxy else "direct",
            "results": [{"host": "muse.ai", "ok": True,
                         "latency_ms": 123, "status": 200, "error": ""},
                        {"host": "auth.meta.com", "ok": True,
                         "latency_ms": 98, "status": 404, "error": ""}],
            "detail": "登录前预检通过"}


def preflight_fail_auth(proxy):
    detail = ("登录前预检未通过，未打开登录窗口（出口：%s）："
              "muse.ai 正常（123ms）；auth.meta.com 不通（超时，5003ms）。"
              "请检查代理/网络后重试。"
              % ("专属代理" if proxy else "直连"))
    return {"ok": False, "exit_type": "proxy" if proxy else "direct",
            "results": [{"host": "muse.ai", "ok": True,
                         "latency_ms": 123, "status": 200, "error": ""},
                        {"host": "auth.meta.com", "ok": False,
                         "latency_ms": 5003, "status": 0,
                         "error": "超时"}],
            "detail": detail}


class FakePage:
    viewport_size = {"width": 1280, "height": 860}

    def goto(self, url, **kw):
        self.url = url

    def screenshot(self, **kw):
        return b"\xff\xd8fake"


class FakeContext:
    def __init__(self):
        self.pages = [FakePage()]

    def cookies(self):
        return [{"name": "hatch_sess", "value": "fake-session"}]


class FakeSender:
    """顶替 pw_engine.PlaywrightSender: 记录 _launch 的 proxy 入参。"""
    launches = []
    launch_error = None

    def __init__(self, login_wait=120):
        self.login_wait = login_wait

    def _launch(self, profile_dir, proxy, viewport=None, **kw):
        FakeSender.launches.append(
            {"profile_dir": profile_dir, "proxy": proxy,
             "viewport": viewport})
        os.makedirs(profile_dir, exist_ok=True)
        if FakeSender.launch_error is not None:
            raise FakeSender.launch_error
        return object(), FakeContext()

    def _close(self, pw, context):
        pass


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class LoginProxyFlowTest(unittest.TestCase):
    def setUp(self):
        FakeSender.launches = []
        FakeSender.launch_error = None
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
        self.logs = LogCapture()
        ls.log.addHandler(self.logs)
        ls.log.setLevel(logging.DEBUG)
        self.start_failed = []
        self.logged_in_sessions = []

    def tearDown(self):
        if getattr(self, "_old_vnc", None) is None:
            sys.modules.pop("vnc_login", None)
        else:
            sys.modules["vnc_login"] = self._old_vnc
        ls.log.removeHandler(self.logs)
        if self._old_pw is None:
            sys.modules.pop("pw_engine", None)
        else:
            sys.modules["pw_engine"] = self._old_pw
        self.td.cleanup()

    def make_manager(self, preflight_fn=preflight_ok, **kw):
        def on_logged_in(session):
            self.logged_in_sessions.append(session)
            return True, "已保存", {"ok": True}
        return ls.LoginSessionManager(
            self.td.name, on_logged_in=on_logged_in,
            on_start_failed=self.start_failed.append,
            preflight_fn=preflight_fn, **kw)

    def run_session(self, mgr, **start_kw):
        pub = mgr.start(kind="admin", label="测试账号", role="worker",
                        worker_label="测试技师", **start_kw)
        deadline = time.time() + 15
        while time.time() < deadline:
            last = mgr.last()
            if last and last["session_id"] == pub["session_id"] and \
                    last["status"] in ("done", "failed", "cancelled",
                                       "timeout"):
                return last
            time.sleep(0.02)
        self.fail("login session did not finish: %r" % (mgr.current(),))

    def assert_no_credentials(self, *texts):
        blob = "\n".join(str(t) for t in texts)
        self.assertNotIn(FAKE_PASS, blob)
        self.assertNotIn(FAKE_USER, blob)
        basic = base64.b64encode(
            f"{FAKE_USER}:{FAKE_PASS}".encode()).decode()
        self.assertNotIn(basic, blob)

    # ---- 有代理: 传参给 _launch, 出口类型/预检延迟进 public ----
    def test_proxy_passed_to_launch(self):
        mgr = self.make_manager()
        last = self.run_session(mgr, proxy=dict(FAKE_PROXY))
        self.assertEqual(last["status"], "done")
        self.assertEqual(len(FakeSender.launches), 1)
        self.assertEqual(FakeSender.launches[0]["proxy"], FAKE_PROXY)
        self.assertEqual(FakeSender.launches[0]["viewport"],
                         ls.LOGIN_VIEWPORT)
        self.assertEqual(last["exit_type"], "proxy")
        self.assertEqual(last["preflight"],
                         {"muse.ai": 123, "auth.meta.com": 98})
        self.assert_no_credentials(last, self.logs.lines)

    def test_proxy_url_string_normalized(self):
        mgr = self.make_manager()
        last = self.run_session(
            mgr, proxy=f"http://{FAKE_USER}:{FAKE_PASS}@127.0.0.1:20288")
        self.assertEqual(last["status"], "done")
        self.assertEqual(FakeSender.launches[0]["proxy"], FAKE_PROXY)
        self.assert_no_credentials(last, self.logs.lines)

    # ---- 无代理: 直连 (向后兼容旧调用签名) ----
    def test_no_proxy_direct(self):
        mgr = self.make_manager()
        last = self.run_session(mgr)
        self.assertEqual(last["status"], "done")
        self.assertIsNone(FakeSender.launches[0]["proxy"])
        self.assertEqual(last["exit_type"], "direct")

    def test_manager_default_provider(self):
        mgr = self.make_manager(proxy_provider=lambda: dict(FAKE_PROXY))
        last = self.run_session(mgr)
        self.assertEqual(last["status"], "done")
        self.assertEqual(FakeSender.launches[0]["proxy"], FAKE_PROXY)

    # ---- provider 现读不缓存: 每次 resolve 都重新问, 会话不存凭据 ----
    def test_provider_read_fresh_not_cached(self):
        source = {"proxy": dict(FAKE_PROXY)}
        calls = []

        def provider():
            calls.append(1)
            return dict(source["proxy"]) if source["proxy"] else None

        mgr = self.make_manager()
        last = self.run_session(mgr, proxy_provider=provider)
        self.assertEqual(last["status"], "done")
        session = self.logged_in_sessions[0]
        # 会话对象任何字段都不含凭据 (provider 闭包除外, 它读外部源)
        for slot in ls.LoginSession.__slots__:
            if slot == "_proxy_provider":
                continue
            self.assert_no_credentials(repr(getattr(session, slot)))
        # 收尾再现读: 源变了就拿到新的 (验证/落盘走当下配置)
        source["proxy"] = {"server": "socks5://127.0.0.1:20201",
                           "username": FAKE_USER, "password": FAKE_PASS}
        self.assertEqual(session.resolve_proxy()["server"],
                         "socks5://127.0.0.1:20201")
        source["proxy"] = None
        self.assertIsNone(session.resolve_proxy())
        self.assertGreaterEqual(len(calls), 3)

    # ---- 预检不通: 不开窗, 中文提示含域名与延迟, 退还口令 ----
    def test_preflight_fail_no_window(self):
        mgr = self.make_manager(preflight_fn=preflight_fail_auth)
        last = self.run_session(mgr, proxy=dict(FAKE_PROXY))
        self.assertEqual(last["status"], "failed")
        self.assertEqual(FakeSender.launches, [])
        self.assertIn("未打开登录窗口", last["detail"])
        self.assertIn("auth.meta.com 不通（超时，5003ms）", last["detail"])
        self.assertIn("muse.ai 正常（123ms）", last["detail"])
        self.assertIn("专属代理", last["detail"])
        self.assertEqual(len(self.start_failed), 1)
        self.assertEqual(last["exit_type"], "proxy")
        self.assert_no_credentials(last, self.logs.lines)
        # 临时 profile 已清, 且能马上再开新登录 (不 409)
        self.assertEqual(os.listdir(self.td.name), [])

    def test_preflight_fail_direct_wording(self):
        mgr = self.make_manager(preflight_fn=preflight_fail_auth)
        last = self.run_session(mgr)
        self.assertEqual(last["status"], "failed")
        self.assertIn("出口：直连", last["detail"])
        self.assertEqual(FakeSender.launches, [])

    # ---- 代理配置无效: 不开窗、不回退直连 ----
    def test_invalid_proxy_no_fallback(self):
        mgr = self.make_manager()
        last = self.run_session(
            mgr, proxy={"server": "ftp://127.0.0.1:21",
                        "username": FAKE_USER, "password": FAKE_PASS})
        self.assertEqual(last["status"], "failed")
        self.assertIn("代理配置无效", last["detail"])
        self.assertIn("未打开登录窗口", last["detail"])
        self.assertEqual(FakeSender.launches, [])
        self.assertEqual(len(self.start_failed), 1)
        self.assert_no_credentials(last, self.logs.lines)

    def test_provider_raising_no_fallback(self):
        def boom():
            raise RuntimeError(f"config broken {FAKE_PASS}")
        mgr = self.make_manager()
        last = self.run_session(mgr, proxy_provider=boom)
        self.assertEqual(last["status"], "failed")
        self.assertIn("代理配置无效", last["detail"])
        self.assertEqual(FakeSender.launches, [])
        self.assert_no_credentials(last, self.logs.lines)

    # ---- 预检阶段取消: 不开窗, cancelled, 退还口令 ----
    def test_cancel_during_preflight(self):
        holder = {}

        def cancelling_preflight(proxy):
            cur = holder["mgr"].current_full()
            cur.cancel_requested = True
            return preflight_ok(proxy)

        mgr = self.make_manager(preflight_fn=cancelling_preflight)
        holder["mgr"] = mgr
        last = self.run_session(mgr, proxy=dict(FAKE_PROXY))
        self.assertEqual(last["status"], "cancelled")
        self.assertEqual(FakeSender.launches, [])
        self.assertEqual(len(self.start_failed), 1)

    # ---- 浏览器启动异常带凭据: 日志脱敏 ----
    def test_launch_error_scrubbed_in_log(self):
        FakeSender.launch_error = RuntimeError(
            f"proxy auth {FAKE_USER}:{FAKE_PASS} rejected")
        mgr = self.make_manager()
        last = self.run_session(mgr, proxy=dict(FAKE_PROXY))
        self.assertEqual(last["status"], "failed")
        self.assertEqual(len(self.start_failed), 1)
        self.assert_no_credentials(last, self.logs.lines)
        self.assertIn("***", "\n".join(self.logs.lines))


class NormalizeProxyTest(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertIsNone(ls.normalize_login_proxy(None))
        self.assertIsNone(ls.normalize_login_proxy(""))
        self.assertIsNone(ls.normalize_login_proxy({"server": ""}))

    def test_dict_passthrough(self):
        self.assertEqual(ls.normalize_login_proxy(dict(FAKE_PROXY)),
                         FAKE_PROXY)

    def test_socks5(self):
        out = ls.normalize_login_proxy("socks5://127.0.0.1:1080")
        self.assertEqual(out, {"server": "socks5://127.0.0.1:1080",
                               "username": "", "password": ""})

    def test_invalid_raises_without_echo(self):
        with self.assertRaises(ValueError) as cm:
            ls.normalize_login_proxy(
                f"http://{FAKE_USER}:{FAKE_PASS}@bad host:99999")
        self.assertNotIn(FAKE_PASS, str(cm.exception))


class FakeSock:
    """内存 socket: recv 按预置字节流吐, sendall 记录。"""
    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.sent = bytearray()
        self.timeout = None
        self.closed = False

    def settimeout(self, value):
        self.timeout = value

    def sendall(self, data):
        self.sent.extend(data)

    def recv(self, size):
        if not self.incoming:
            return b""
        chunk = bytes(self.incoming[:size])
        del self.incoming[:size]
        return chunk

    def close(self):
        self.closed = True


class ProbeHostTest(unittest.TestCase):
    """真预检探针: mock socket/ssl, 不出网。"""

    def run_probe(self, host, proxy, connect_sock, tls_incoming):
        tls_sock = FakeSock(tls_incoming)
        ctx = mock.Mock()
        ctx.wrap_socket.return_value = tls_sock
        with mock.patch.object(ls.socket, "create_connection",
                               return_value=connect_sock) as cc, \
                mock.patch.object(ls.ssl, "create_default_context",
                                  return_value=ctx):
            result = ls._probe_host(host, proxy, timeout=5.0)
        return result, cc, ctx, tls_sock

    def test_direct_ok(self):
        raw = FakeSock()
        result, cc, ctx, tls_sock = self.run_probe(
            "muse.ai", None, raw, b"HTTP/1.1 302 Found\r\n\r\n")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], 302)
        self.assertEqual(cc.call_args[0][0], ("muse.ai", 443))
        self.assertEqual(ctx.wrap_socket.call_args[1]["server_hostname"],
                         "muse.ai")
        self.assertIn(b"HEAD / HTTP/1.1", bytes(tls_sock.sent))

    def test_http_proxy_connect_with_auth(self):
        raw = FakeSock(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        result, cc, ctx, tls_sock = self.run_probe(
            "auth.meta.com", dict(FAKE_PROXY), raw,
            b"HTTP/1.1 404 Not Found\r\n\r\n")
        self.assertTrue(result["ok"])  # 404 也证明路通
        self.assertEqual(cc.call_args[0][0], ("127.0.0.1", 20288))
        sent = bytes(raw.sent)
        self.assertIn(b"CONNECT auth.meta.com:443", sent)
        basic = base64.b64encode(
            f"{FAKE_USER}:{FAKE_PASS}".encode())
        self.assertIn(b"Proxy-Authorization: Basic " + basic, sent)

    def test_http_proxy_407(self):
        raw = FakeSock(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        result, *_ = self.run_probe(
            "muse.ai", dict(FAKE_PROXY), raw, b"")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "代理认证失败")
        self.assertNotIn(FAKE_PASS, str(result))

    def test_socks5_proxy(self):
        proxy = {"server": "socks5://127.0.0.1:20201",
                 "username": FAKE_USER, "password": FAKE_PASS}
        # 方法选择应答 + 认证应答 + 连接应答 (IPv4 地址形)
        raw = FakeSock(bytes((5, 2)) + bytes((1, 0))
                       + bytes((5, 0, 0, 1, 127, 0, 0, 1, 0, 80)))
        result, cc, ctx, tls_sock = self.run_probe(
            "muse.ai", proxy, raw, b"HTTP/1.1 200 OK\r\n\r\n")
        self.assertTrue(result["ok"])
        self.assertEqual(cc.call_args[0][0], ("127.0.0.1", 20201))
        self.assertIn(b"muse.ai", bytes(raw.sent))  # 域名形请求

    def test_timeout(self):
        with mock.patch.object(
                ls.socket, "create_connection",
                side_effect=socket.timeout("timed out")):
            result = ls._probe_host("auth.meta.com", None, timeout=5.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "超时")

    def test_tls_failure(self):
        raw = FakeSock(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        ctx = mock.Mock()
        ctx.wrap_socket.side_effect = ssl.SSLError("handshake failure")
        with mock.patch.object(ls.socket, "create_connection",
                               return_value=raw), \
                mock.patch.object(ls.ssl, "create_default_context",
                                  return_value=ctx):
            result = ls._probe_host("muse.ai", dict(FAKE_PROXY))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "TLS 握手失败")
        self.assertNotIn(FAKE_PASS, str(result))


class PreflightAggregateTest(unittest.TestCase):
    def test_both_ok_detail_has_latencies(self):
        def probe(host, proxy, timeout):
            return {"host": host, "ok": True,
                    "latency_ms": 111 if host == "muse.ai" else 222,
                    "status": 200, "error": ""}
        out = ls.preflight_login_exit(dict(FAKE_PROXY), probe_fn=probe)
        self.assertTrue(out["ok"])
        self.assertEqual(out["exit_type"], "proxy")
        self.assertIn("muse.ai 111ms", out["detail"])
        self.assertIn("auth.meta.com 222ms", out["detail"])
        self.assertNotIn(FAKE_PASS, out["detail"])

    def test_one_down_detail_names_host_and_latency(self):
        def probe(host, proxy, timeout):
            if host == "auth.meta.com":
                return {"host": host, "ok": False, "latency_ms": 5001,
                        "status": 0, "error": "超时"}
            return {"host": host, "ok": True, "latency_ms": 87,
                    "status": 200, "error": ""}
        out = ls.preflight_login_exit(None, probe_fn=probe)
        self.assertFalse(out["ok"])
        self.assertIn("auth.meta.com 不通（超时，5001ms）", out["detail"])
        self.assertIn("muse.ai 正常（87ms）", out["detail"])
        self.assertIn("未打开登录窗口", out["detail"])
        self.assertIn("出口：直连", out["detail"])

    def test_default_hosts_and_timeout(self):
        self.assertEqual(ls.PREFLIGHT_HOSTS,
                         ("muse.ai", "auth.meta.com"))
        self.assertEqual(ls.PREFLIGHT_TIMEOUT_S, 5.0)


if __name__ == "__main__":
    unittest.main()
