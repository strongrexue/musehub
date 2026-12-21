#!/usr/bin/env python3
"""vnc_login 测试: 票据签发/过期/篡改、VncStack 假 subprocess、
二进制缺失回退、status/token 401、WS 无票 4403 与有效票透传
(假 websockify)、静态穿越拒绝、登录窗全流程（browse 已删）。
全假数据, 不真起 Xvfb/x11vnc、不碰 服务器。

运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_vnc_login -v
"""
import base64
import hashlib
import os
import shutil
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import vnc_login as vl  # noqa: E402

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

AUTH = {"Authorization": "Bearer good-session"}


def check_session(authorization):
    if authorization != "Bearer good-session":
        raise HTTPException(status_code=401, detail="bad session token")
    return True


# ------------------------------------------------------------------
# 票据
# ------------------------------------------------------------------
class TokenTest(unittest.TestCase):
    def setUp(self):
        self.issuer = vl.VncTokenIssuer(secret="test-secret", ttl=300)

    def test_issue_verify_bound_session(self):
        token, exp = self.issuer.issue_token("login-abc", now=1000)
        self.assertEqual(exp, 1300)
        self.assertEqual(self.issuer.verify_token(token, now=1100),
                         (True, "ok"))
        self.assertEqual(
            self.issuer.verify_token(token, session_id="login-abc",
                                     now=1100), (True, "ok"))
        self.assertEqual(vl.VncTokenIssuer.parse_token(token),
                         ("login-abc", 1300))

    def test_expired(self):
        token, _ = self.issuer.issue_token("login-abc", ttl=60, now=1000)
        self.assertEqual(self.issuer.verify_token(token, now=1061),
                         (False, "expired"))

    def test_tampered_and_wrong_session(self):
        token, _ = self.issuer.issue_token("login-abc", now=1000)
        bad = token[:-1] + ("0" if token[-1] != "0" else "1")
        self.assertEqual(self.issuer.verify_token(bad, now=1100),
                         (False, "invalid"))
        self.assertEqual(
            self.issuer.verify_token(token, session_id="login-other",
                                     now=1100), (False, "mismatch"))
        self.assertEqual(self.issuer.verify_token("", now=1100),
                         (False, "missing"))
        self.assertEqual(self.issuer.verify_token("garbage", now=1100),
                         (False, "invalid"))
        other = vl.VncTokenIssuer(secret="different", ttl=300)
        self.assertEqual(other.verify_token(token, now=1100),
                         (False, "invalid"))

    def test_secret_file_created_0600_and_reused(self):
        tmp = tempfile.mkdtemp(prefix="vnc-secret-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "svcdata", "vnc-token-secret.txt")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSEHUB_VNC_TOKEN_SECRET", None)
            first = vl.VncTokenIssuer(secret_file=path)
            token, _ = first.issue_token("login-abc")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            second = vl.VncTokenIssuer(secret_file=path)
            self.assertEqual(second.verify_token(token), (True, "ok"))


class HeadedKwargsTest(unittest.TestCase):
    def test_display_and_viewport_forms(self):
        kw = vl.headed_launch_kwargs(":99", {"width": 1280, "height": 860})
        self.assertFalse(kw["headless"])
        self.assertEqual(kw["env"], {"DISPLAY": ":99"})
        self.assertEqual(kw["viewport"], {"width": 1280, "height": 860})
        self.assertIn("--window-size=1280,860", kw["args"])
        self.assertIn("--window-position=0,0", kw["args"])
        kw2 = vl.headed_launch_kwargs(100, (1440, 900))
        self.assertEqual(kw2["env"]["DISPLAY"], ":100")
        self.assertIn("--window-size=1440,900", kw2["args"])
        with self.assertRaises(ValueError):
            vl.headed_launch_kwargs("bogus")


# ------------------------------------------------------------------
# VncStack (假 subprocess)
# ------------------------------------------------------------------
class FakeProc:
    _next_pid = 90000

    def __init__(self, argv):
        FakeProc._next_pid += 1
        self.pid = FakeProc._next_pid
        self.argv = argv
        self._rc = None

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        if self._rc is None:
            self._rc = 0
        return self._rc

    def terminate(self):
        self._rc = 0

    def kill(self):
        self._rc = -9


class VncStackTest(unittest.TestCase):
    def make_stack(self, **kw):
        self.spawned = []

        def fake_popen(argv, **kwargs):
            self.spawned.append((argv, kwargs))
            return FakeProc(argv)

        kw.setdefault("popen_factory", fake_popen)
        kw.setdefault("which", lambda name: f"/usr/bin/{name}")
        kw.setdefault("ready_probe", lambda stack: True)
        return vl.VncStack(session_id="login-abc", **kw)

    def test_missing_binary_raises_unavailable_for_fallback(self):
        stack = vl.VncStack(
            which=lambda name: "/usr/bin/Xvfb" if name == "Xvfb" else None,
            popen_factory=lambda *a, **k: self.fail("must not spawn"))
        with self.assertRaises(vl.VncUnavailable) as ctx:
            stack.start()
        self.assertIn("x11vnc", str(ctx.exception))
        self.assertIn("websockify", str(ctx.exception))
        self.assertIn("重试云端登录", str(ctx.exception))
        self.assertFalse(stack.running)

    def test_start_commands_and_stop_kills_groups(self):
        tmp = tempfile.mkdtemp(prefix="vnc-novnc-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stack = self.make_stack(novnc_dir=tmp, vnc_port=15900,
                                websockify_port=16080)
        status = stack.start(1280, 860)
        self.assertTrue(status["running"])
        self.assertTrue(status["display"].startswith(":"))
        self.assertEqual(status["vnc_port"], 15900)
        self.assertEqual(status["websockify_port"], 16080)
        argvs = [argv for argv, _ in self.spawned]
        self.assertEqual([a[0] for a in argvs],
                         ["/usr/bin/Xvfb", "/usr/bin/x11vnc",
                          "/usr/bin/websockify"])
        self.assertIn("1280x860x24", argvs[0])
        self.assertIn("-nolisten", argvs[0])
        for flag in ("-localhost", "-nopw", "-forever", "-shared"):
            self.assertIn(flag, argvs[1])
        self.assertEqual(argvs[1][argvs[1].index("-rfbport") + 1], "15900")
        self.assertIn(f"--web={tmp}", argvs[2])
        self.assertEqual(argvs[2][-2:], ["127.0.0.1:16080",
                                         "127.0.0.1:15900"])
        for _, kwargs in self.spawned:
            self.assertTrue(kwargs["start_new_session"])
        # 幂等 start: 不重复起进程。
        stack.start()
        self.assertEqual(len(self.spawned), 3)
        with mock.patch.object(vl.os, "killpg") as killpg:
            def fake_killpg(pid, sig):
                for proc in list(stack._procs.values()):
                    if proc.pid == pid:
                        proc._rc = 0
            killpg.side_effect = fake_killpg
            stopped = stack.stop()
            self.assertEqual(killpg.call_count, 3)
        self.assertFalse(stopped["running"])
        self.assertIsNone(stopped["display"])
        stack.stop()  # 幂等

    def test_inject_text_missing_xdotool(self):
        stack = self.make_stack(
            which=lambda name: None if name == "xdotool"
            else f"/usr/bin/{name}")
        stack.start()
        self.addCleanup(stack.stop)
        with self.assertRaises(vl.VncUnavailable):
            stack.inject_text("中文")


# ------------------------------------------------------------------
# 假 websockify: 最小 WS 服务端, binary 帧原样回显
# ------------------------------------------------------------------
class FakeWebsockify(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received = []

    def run(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            key = ""
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1(
                (key + vl._WS_GUID).encode()).digest()).decode()
            conn.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n"
                "Sec-WebSocket-Protocol: binary\r\n\r\n").encode())
            buf = head.split(b"\r\n\r\n", 1)[1]
            while True:
                frame, buf = self._read_frame(conn, buf)
                if frame is None:
                    return
                opcode, payload = frame
                if opcode == 0x8:
                    return
                if opcode in (0x1, 0x2):
                    self.received.append(payload)
                    conn.sendall(self._encode(opcode, payload))

    @staticmethod
    def _read_exact(conn, buf, n):
        while len(buf) < n:
            chunk = conn.recv(65536)
            if not chunk:
                return None, buf
            buf += chunk
        return buf[:n], buf[n:]

    def _read_frame(self, conn, buf):
        head, buf = self._read_exact(conn, buf, 2)
        if head is None:
            return None, buf
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            raw, buf = self._read_exact(conn, buf, 2)
            length = struct.unpack("!H", raw)[0]
        elif length == 127:
            raw, buf = self._read_exact(conn, buf, 8)
            length = struct.unpack("!Q", raw)[0]
        mask = None
        if masked:
            mask, buf = self._read_exact(conn, buf, 4)
        payload, buf = self._read_exact(conn, buf, length)
        if payload is None:
            return None, buf
        if mask:
            payload = bytes(b ^ mask[i % 4]
                            for i, b in enumerate(payload))
        return (opcode, payload), buf

    @staticmethod
    def _encode(opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n <= 0xFFFF:
            header.append(126)
            header += struct.pack("!H", n)
        else:
            header.append(127)
            header += struct.pack("!Q", n)
        return bytes(header) + payload

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class FakeStack:
    def __init__(self, session_id="login-abc", websockify_port=None,
                 running=True):
        self.session_id = session_id
        self.websockify_port = websockify_port
        self.running = running
        self.display = ":99"

    def status(self):
        return {"running": self.running, "session_id": self.session_id,
                "display": self.display,
                "websockify_port": self.websockify_port,
                "vnc_port": 15900, "width": 1280, "height": 860}


@unittest.skipUnless(HAS_FASTAPI, "fastapi not available")
class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vnc-api-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.novnc_dir = os.path.join(self.tmp, "novnc")
        os.makedirs(os.path.join(self.novnc_dir, "core"))
        with open(os.path.join(self.novnc_dir, "core", "rfb.js"),
                  "w", encoding="utf-8") as f:
            f.write("export default class RFB {}\n")
        with open(os.path.join(self.tmp, "secret-outside.txt"),
                  "w", encoding="utf-8") as f:
            f.write("outside\n")
        os.symlink(os.path.join(self.tmp, "secret-outside.txt"),
                   os.path.join(self.novnc_dir, "escape.txt"))
        self.fake_ws = FakeWebsockify()
        self.fake_ws.start()
        self.addCleanup(self.fake_ws.close)
        self.stack = FakeStack(websockify_port=self.fake_ws.port)
        self.current_stack = self.stack
        self.client = self.make_client()

    def make_client(self, get_stack=None):
        app = FastAPI()
        ctx = {
            "check_session": check_session,
            "get_vnc_stack": get_stack or (lambda: self.current_stack),
            "novnc_dir": self.novnc_dir,
            "token_secret": "api-test-secret",
        }
        vl.register_vnc_admin(app, ctx)
        return TestClient(app, raise_server_exceptions=False)

    # ---------- status / token ----------
    def test_status_and_token_require_session(self):
        self.assertEqual(
            self.client.get("/admin/api/login/vnc/status").status_code,
            401)
        self.assertEqual(
            self.client.post("/admin/api/login/vnc/token",
                             json={}).status_code, 401)
        resp = self.client.get("/admin/api/login/vnc/status", headers=AUTH)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["running"])
        self.assertEqual(data["session_id"], "login-abc")
        self.assertIsNone(data["fallback"])

    def test_token_issued_bound_and_cookie_set(self):
        resp = self.client.post("/admin/api/login/vnc/token",
                                json={}, headers=AUTH)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ws_url"].startswith(
            "/admin/api/login/vnc/ws?token="))
        self.assertIn(vl.TOKEN_COOKIE, resp.headers.get("set-cookie", ""))
        issuer = vl.VncTokenIssuer(secret="api-test-secret")
        self.assertEqual(
            issuer.verify_token(data["token"], session_id="login-abc"),
            (True, "ok"))

    def test_token_no_stack_409_fallback(self):
        self.current_stack = None
        resp = self.client.post("/admin/api/login/vnc/token",
                                json={}, headers=AUTH)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("重新添加", resp.json()["detail"])
        status = self.client.get("/admin/api/login/vnc/status",
                                 headers=AUTH).json()
        self.assertFalse(status["running"])
        self.assertIn("云端登录", status["detail"])

    # ---------- WS ----------
    def test_ws_without_or_bad_token_rejected_4403(self):
        # 服务端先 accept 再 close(4403) 才能把自定义码送到浏览器,
        # 所以 TestClient 在 receive 时才抛 disconnect。
        for url in ("/admin/api/login/vnc/ws",
                    "/admin/api/login/vnc/ws?token=garbage"):
            with self.client.websocket_connect(url) as ws:
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    ws.receive_bytes()
            self.assertEqual(ctx.exception.code, 4403)

    def test_ws_wrong_session_token_rejected_4404(self):
        # 票本身有效但绑定的 session 不是当前栈: 4404 (栈不存在),
        # 与票无效的 4403 区分, 便于前端提示会话已结束。
        issuer = vl.VncTokenIssuer(secret="api-test-secret")
        token, _ = issuer.issue_token("login-other")
        with self.client.websocket_connect(
                f"/admin/api/login/vnc/ws?token={token}") as ws:
            with self.assertRaises(WebSocketDisconnect) as ctx:
                ws.receive_bytes()
        self.assertEqual(ctx.exception.code, 4404)

    def test_ws_valid_token_proxies_bytes(self):
        token = self.client.post("/admin/api/login/vnc/token",
                                 json={}, headers=AUTH).json()["token"]
        with self.client.websocket_connect(
                f"/admin/api/login/vnc/ws?token={token}",
                subprotocols=["binary"]) as ws:
            ws.send_bytes(b"RFB 003.008\n")
            self.assertEqual(ws.receive_bytes(), b"RFB 003.008\n")
        self.assertIn(b"RFB 003.008\n", self.fake_ws.received)

    # ---------- 静态文件 ----------
    def test_static_requires_auth_and_serves_rfb(self):
        self.assertEqual(
            self.client.get("/admin/novnc/core/rfb.js").status_code, 401)
        resp = self.client.get("/admin/novnc/core/rfb.js", headers=AUTH)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("class RFB", resp.text)
        self.assertIn("javascript", resp.headers["content-type"])
        token = self.client.post("/admin/api/login/vnc/token",
                                 json={}, headers=AUTH).json()["token"]
        resp = self.client.get(f"/admin/novnc/core/rfb.js?token={token}")
        self.assertEqual(resp.status_code, 200)
        # cookie 里的票据同样放行 (rfb.js 相对 import 靠它)。
        resp = self.client.get("/admin/novnc/core/rfb.js")
        self.assertEqual(resp.status_code, 200)

    def test_static_traversal_and_symlink_escape_rejected(self):
        for path in ("/admin/novnc/%2e%2e/secret-outside.txt",
                     "/admin/novnc/core/%2e%2e/%2e%2e/secret-outside.txt",
                     "/admin/novnc/escape.txt",
                     "/admin/novnc/%2e%2e%2fsecret-outside.txt"):
            resp = self.client.get(path, headers=AUTH)
            self.assertIn(resp.status_code, (403, 404), path)
            self.assertNotIn("outside", resp.text)

    def test_pages_contain_client_and_quick_input(self):
        for path in ("/admin/login/vnc",):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("/admin/novnc/core/rfb.js", resp.text)
            self.assertIn("粘贴填入", resp.text)
            self.assertNotIn("截图轮询", resp.text)
        login_page = self.client.get("/admin/login/vnc").text
        self.assertIn("/admin/api/login-session/input", login_page)


if __name__ == "__main__":
    unittest.main()
