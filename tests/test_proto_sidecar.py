#!/usr/bin/env python3
"""proto_sidecar 单元测试: 全 mock Gateway / fetch_cookies,
不真实连接、不碰浏览器、不碰 服务器。假 Cookie / 假代理凭据。

运行: cd ~/workspace/pmo/musehub && python3 -m unittest tests.test_proto_sidecar -v
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import proto_sidecar as ps  # noqa: E402

FAKE_COOKIES = "hatch_sess=FAKESESSVALUE123; other=FAKEOTHER456"
FAKE_PROXY = {"server": "http://proxy.example.invalid:20288",
              "username": "fakeuser", "password": "fakepass-xyz"}
MSG = "连通性小测试，看到回个好就行"


def user_ev(seq, text=MSG):
    return {"seq": seq, "event_name": "message.user",
            "payload": {"display_text": text}}


def asst_ev(seq, text="好", status="completed"):
    payload = {"display_text": text}
    if status is not None:
        payload["status"] = status
    return {"seq": seq, "event_name": "message.assistant",
            "payload": payload}


class FakeGateway:
    """mock muse_cli.gateway.Gateway: 只实现试点用到的三个方法。"""
    instances = []
    # 类级剧本, 每个用例 setUp 重置
    history_before = []
    history_after = []
    history_error = None      # 发送前 chat.history 抛错
    open_error = None         # chat.stream 发送抛错
    start_response = {"session_id": "side-123"}
    call_error = None         # session.* 抛错

    def __init__(self, cookies):
        self.cookies = cookies
        self.sent_body = None
        self.calls = []
        self.closed = False
        self.env_at_open = {k: os.environ.get(k)
                            for k in ps._PROXY_ENV_KEYS}
        FakeGateway.instances.append(self)

    def call_json(self, name, body=None, timeout=None):
        self.calls.append((name, body))
        if name == "chat.history":
            if self.sent_body is None:
                if FakeGateway.history_error:
                    raise FakeGateway.history_error
                return {"chat_events": list(FakeGateway.history_before)}
            return {"chat_events": list(FakeGateway.history_after)}
        if FakeGateway.call_error:
            raise FakeGateway.call_error
        if name == "session.start":
            return dict(FakeGateway.start_response)
        return {}

    def _open(self, name, body=None):
        if FakeGateway.open_error:
            raise FakeGateway.open_error
        self.sent_body = body

    def close(self):
        self.closed = True


def fetch_ok(worker_id):
    fetch_ok.calls.append(worker_id)
    return FAKE_COOKIES


fetch_ok.calls = []


class ProtoSidecarTest(unittest.TestCase):
    def setUp(self):
        FakeGateway.instances = []
        FakeGateway.history_before = [user_ev(1, "旧消息"), asst_ev(2, "旧回复")]
        FakeGateway.history_after = [user_ev(1, "旧消息"), asst_ev(2, "旧回复"),
                                     user_ev(3), asst_ev(4)]
        FakeGateway.history_error = None
        FakeGateway.open_error = None
        FakeGateway.start_response = {"session_id": "side-123"}
        FakeGateway.call_error = None
        fetch_ok.calls = []
        # 默认开开关; 开关用例自行覆盖
        env = mock.patch.dict(os.environ, {ps.ENV_SWITCH: "1"})
        env.start()
        self.addCleanup(env.stop)

    def send(self, **kw):
        kw.setdefault("fetch_cookies", fetch_ok)
        kw.setdefault("gateway_factory", FakeGateway)
        kw.setdefault("timeout_s", 2.0)
        kw.setdefault("poll_interval_s", 0.01)
        return ps.send_via_proto("88", MSG, **kw)

    # ---- 开关 ----
    def test_enabled_by_default_formal(self):
        # 正式默认开 (owner 2026-12-16): env 未设即全队走协议
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ps.ENV_SWITCH, None)
            self.assertTrue(ps.enabled())
            self.assertTrue(ps.enabled("leader"))
            self.assertTrue(ps.enabled("12"))  # 新成员自动在内
            r = self.send()
        self.assertTrue(r["ok"])
        self.assertEqual(r["channel"], "proto")

    def test_emergency_off_only(self):
        with mock.patch.dict(os.environ, {ps.ENV_SWITCH: "0"}):
            r = self.send()
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "disabled")
        self.assertTrue(r["safe_to_fallback"])
        self.assertEqual(fetch_ok.calls, [])

    def test_switch_requires_exactly_1(self):
        with mock.patch.dict(os.environ, {ps.ENV_SWITCH: "true"}):
            self.assertFalse(ps.enabled())
            self.assertEqual(self.send()["status"], "disabled")
        with mock.patch.dict(os.environ, {ps.ENV_SWITCH: "1"}):
            self.assertTrue(ps.enabled())

    def test_enabled_override(self):
        with mock.patch.dict(os.environ, {ps.ENV_SWITCH: "0"}):
            r = self.send(enabled=True)
        self.assertTrue(r["ok"])
        r = self.send(enabled=False)
        self.assertEqual(r["status"], "disabled")

    # ---- 成功路径 ----
    def test_send_success_echo_once(self):
        r = self.send()
        self.assertTrue(r["ok"])
        self.assertEqual(r["channel"], "proto")
        # wait_reply=False 只等回声; 回复恰好已到时状态为 sent_with_reply
        self.assertIn(r["status"], ("sent", "sent_with_reply"))
        self.assertEqual(r["echo_count"], 1)
        self.assertIsNone(r["fallback_reason"])
        self.assertFalse(r["safe_to_fallback"])
        self.assertIsNone(r["session_id"])
        gw = FakeGateway.instances[0]
        self.assertEqual(gw.cookies, FAKE_COOKIES)
        self.assertTrue(gw.closed)
        self.assertEqual(gw.sent_body["items"],
                         [{"type": "text", "text": MSG}])
        self.assertEqual(gw.sent_body["node_id"], ps.NODE_ID)
        self.assertNotIn("session_id", gw.sent_body)

    def test_send_side_session_and_wait_reply(self):
        r = self.send(session_id="side-9", wait_reply=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "sent_with_reply")
        self.assertEqual(r["reply_text"], "好")
        self.assertEqual(r["session_id"], "side-9")
        self.assertEqual(FakeGateway.instances[0].sent_body["session_id"],
                         "side-9")

    def test_wait_reply_extracts_option_widget(self):
        ev = asst_ev(
            4, "请确认。\n[[hatch_widget:widget-abc]]")
        ev["payload"]["widgets"] = [{
            "kind": "option",
            "data": {"button_style": "dotted_lines",
                     "options": ["确认开始", {"label": "先暂停"}]},
        }]
        FakeGateway.history_after = [user_ev(3), ev]
        r = self.send(session_id="side-9", wait_reply=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["reply_options"],
                         ["确认开始", "先暂停"])
        self.assertEqual(r["reply_option_style"],
                         "dotted_lines")

    def test_wait_reply_ignores_streaming_draft(self):
        # 还在写的回复无 status, display_text 是草稿; 不能当
        # 正式回复收下 (2026-12-17 群聊截断真因)。
        self.assertEqual(ps._assistant_reply(
            asst_ev(4, "收到，领队", status=None)), "")
        self.assertEqual(ps._assistant_reply(
            asst_ev(4, "完整回复。", status="completed")),
            "完整回复。")
        self.assertEqual(ps._assistant_reply(
            asst_ev(4, "Error", status="error")), "")
        FakeGateway.history_after = [
            user_ev(3), asst_ev(4, "收到，领队", status=None)]
        r = self.send(session_id="side-9", wait_reply=True,
                      timeout_s=0.2)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "sent_reply_timeout")
        self.assertFalse(r["reply_text"])

    def test_env_gate_fair_rotation(self):
        # 全局代理同 key 不断加入不能饿死专属代理 key:
        # B 已排队时, 后来的同 A key 必须等 B 先开场。
        import threading
        gate = ps._EnvGate()
        order = []
        a_proxy = {"server": "http://a.invalid:1",
                   "username": "", "password": ""}
        b_proxy = {"server": "http://b.invalid:2",
                   "username": "", "password": ""}
        entered_b = threading.Event()
        entered_a2 = threading.Event()

        def hold_b():
            with gate.hold(b_proxy, []):
                order.append("b")
                entered_b.set()

        def hold_a2():
            with gate.hold(a_proxy, []):
                order.append("a2")
                entered_a2.set()

        with gate.hold(a_proxy, []):
            tb = threading.Thread(target=hold_b)
            tb.start()
            # 等 B 真正进等待队列再放 A2 进来
            self.assertTrue(self._wait_until(
                lambda: len(gate._waiters) == 1))
            ta = threading.Thread(target=hold_a2)
            ta.start()
            self.assertFalse(entered_a2.wait(0.3),
                             "A2 插队加入了同 key 并发")
        tb.join(5)
        ta.join(5)
        self.assertEqual(order, ["b", "a2"])

    @staticmethod
    def _wait_until(fn, timeout=3):
        import time as _t
        end = _t.time() + timeout
        while _t.time() < end:
            if fn():
                return True
            _t.sleep(0.02)
        return fn()

    def test_no_pool_new_gateway_each_call(self):
        self.send()
        self.send()
        self.assertEqual(len(FakeGateway.instances), 2)
        self.assertIsNot(FakeGateway.instances[0], FakeGateway.instances[1])
        self.assertTrue(all(g.closed for g in FakeGateway.instances))

    def test_fetch_cookies_shapes(self):
        r = self.send(fetch_cookies=lambda: FAKE_COOKIES)  # 无参
        self.assertTrue(r["ok"])
        r = self.send(fetch_cookies=lambda wid: (FAKE_COOKIES, ["hatch_sess"]))
        self.assertTrue(r["ok"])
        r = self.send(fetch_cookies=lambda wid: {"cookies": FAKE_COOKIES})
        self.assertTrue(r["ok"])

    # ---- 回声校验 ----
    def test_duplicate_echo(self):
        FakeGateway.history_after = [user_ev(3), user_ev(5), asst_ev(6)]
        r = self.send()
        self.assertFalse(r["ok"])
        self.assertEqual(r["channel"], "proto")
        self.assertEqual(r["status"], "duplicate_suspected")
        self.assertTrue(r["duplicate_suspected"])
        self.assertEqual(r["echo_count"], 2)
        self.assertFalse(r["safe_to_fallback"])  # 不可自动重发
        self.assertEqual(len(FakeGateway.instances), 1)  # 没自动重发

    def test_no_echo_timeout_unconfirmed(self):
        FakeGateway.history_after = [asst_ev(3, "无关回复")]
        r = self.send(timeout_s=0.05)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "sent_unconfirmed")
        self.assertEqual(r["echo_count"], 0)
        self.assertFalse(r["safe_to_fallback"])

    def test_old_echo_before_base_seq_ignored(self):
        # 基线之前有同文旧消息, 发送后只有新回声 1 条 -> 不误判重复
        FakeGateway.history_before = [user_ev(1), asst_ev(2)]
        FakeGateway.history_after = [user_ev(1), asst_ev(2),
                                     user_ev(3), asst_ev(4)]
        r = self.send()
        self.assertTrue(r["ok"])
        self.assertEqual(r["echo_count"], 1)

    # ---- 异常回退 ----
    def test_pre_send_error_fallback_and_sanitized(self):
        FakeGateway.history_error = RuntimeError(
            f"bad session cookie={FAKE_COOKIES} hatch_sess=FAKESESSVALUE123")
        r = self.send()
        self.assertFalse(r["ok"])
        self.assertEqual(r["channel"], "fallback")
        self.assertEqual(r["status"], "pre_send_error")
        self.assertTrue(r["safe_to_fallback"])
        self.assertNotIn("FAKESESSVALUE123", str(r))
        self.assertTrue(FakeGateway.instances[0].closed)

    def test_transient_ssl_pre_send_retries_then_succeeds(self):
        calls = {"n": 0}
        orig = FakeGateway.call_json
        def flaky(self, name, body=None, timeout=None):
            if name == "chat.history" and self.sent_body is None:
                calls["n"] += 1
                if calls["n"] < 3:
                    raise RuntimeError("SSLError: BoringSSL connection closed abruptly")
            return orig(self, name, body=body, timeout=timeout)
        with mock.patch.object(FakeGateway, "call_json", flaky), \
                mock.patch.object(ps.time, "sleep", lambda *_: None):
            r = self.send(session_id="side-1")
        self.assertTrue(r["ok"])
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(len(FakeGateway.instances), 3)

    def test_transient_ssl_pre_send_exhausts_with_friendly_error(self):
        FakeGateway.history_error = RuntimeError(
            "SSLError: curl: (35) BoringSSL SSL_connect: Connection closed abruptly")
        with mock.patch.object(ps.time, "sleep", lambda *_: None):
            r = self.send(session_id="side-1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(len(FakeGateway.instances), 3)
        self.assertEqual(ps.friendly_send_error(r),
                         "网络连接中断，已自动重试仍未发送，请稍后再试")
        self.assertNotIn("BoringSSL", ps.friendly_send_error(r))

    def test_send_error_uncertain_not_safe_to_fallback(self):
        FakeGateway.open_error = ConnectionError("reset by peer")
        r = self.send()
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "send_error_uncertain")
        self.assertFalse(r["safe_to_fallback"])
        self.assertTrue(FakeGateway.instances[0].closed)
        self.assertEqual(r["attempts"], 1)
        self.assertEqual(len(FakeGateway.instances), 1)

    def test_import_missing_fallback(self):
        with mock.patch.object(
                ps, "_load_gateway_class",
                side_effect=ImportError("No module named 'muse_cli'")):
            r = ps.send_via_proto("88", MSG, fetch_cookies=fetch_ok)
        self.assertFalse(r["ok"])
        self.assertEqual(r["channel"], "fallback")
        self.assertEqual(r["status"], "import_missing")
        self.assertTrue(r["safe_to_fallback"])
        self.assertEqual(fetch_ok.calls, [])  # 包缺失不白开浏览器取 Cookie

    def test_fetch_cookies_failure_sanitized(self):
        def fetch_bad(worker_id):
            raise RuntimeError("profile locked hatch_sess=TOPSECRET999 "
                               "token=abc123")
        r = self.send(fetch_cookies=fetch_bad)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "cookie_fetch_failed")
        self.assertTrue(r["safe_to_fallback"])
        self.assertNotIn("TOPSECRET999", str(r))
        self.assertNotIn("abc123", str(r))
        self.assertEqual(FakeGateway.instances, [])

    def test_missing_hatch_sess_fallback(self):
        r = self.send(fetch_cookies=lambda wid: "other=xyz")
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "missing_session_cookie")
        self.assertTrue(r["safe_to_fallback"])
        self.assertEqual(FakeGateway.instances, [])

    def test_invalid_proxy_fallback_not_direct(self):
        r = self.send(proxy={"server": "ftp://nope.invalid:21"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "invalid_proxy")
        self.assertTrue(r["safe_to_fallback"])
        self.assertEqual(FakeGateway.instances, [])  # 没悄悄直连

    # ---- 代理环境 ----
    def test_proxy_env_set_during_and_restored_after(self):
        with mock.patch.dict(os.environ,
                             {"https_proxy": "http://ambient.invalid:1"}):
            r = self.send(proxy=FAKE_PROXY)
            self.assertEqual(os.environ["https_proxy"],
                             "http://ambient.invalid:1")  # 已恢复
        self.assertTrue(r["ok"])
        env_at_open = FakeGateway.instances[0].env_at_open
        self.assertEqual(
            env_at_open["https_proxy"],
            "http://fakeuser:fakepass-xyz@proxy.example.invalid:20288")
        self.assertNotIn("fakepass-xyz", str(r))  # 结果不带凭据

    def test_no_proxy_clears_ambient_env_during(self):
        with mock.patch.dict(os.environ,
                             {"https_proxy": "http://ambient.invalid:1",
                              "HTTP_PROXY": "http://ambient.invalid:1"}):
            r = self.send(proxy=None)
            self.assertEqual(os.environ["https_proxy"],
                             "http://ambient.invalid:1")  # 已恢复
        self.assertTrue(r["ok"])
        env_at_open = FakeGateway.instances[0].env_at_open
        self.assertTrue(all(v is None for v in env_at_open.values()))

    def test_proxy_url_string_with_credentials(self):
        r = self.send(proxy="http://u2:p2@proxy.example.invalid:20201")
        self.assertTrue(r["ok"])
        self.assertEqual(
            FakeGateway.instances[0].env_at_open["https_proxy"],
            "http://u2:p2@proxy.example.invalid:20201")

    # ---- 脱敏 ----
    def test_sanitize(self):
        s = ps.sanitize(
            "hatch_sess=AAA; token=BBB http://user:pass@host:1 "
            "Authorization: Bearer CCC.DDD password=EEE plain",
            secrets_to_hide=["plain"])
        for secret in ("AAA", "BBB", "user:pass", "CCC.DDD", "EEE", "plain"):
            self.assertNotIn(secret, s)
        self.assertIn("<redacted>", s)
        self.assertLessEqual(len(ps.sanitize("x" * 1000)), 300)

    # ---- 旁聊 ----
    def test_create_and_archive_session(self):
        r = ps.create_session("88", fetch_cookies=fetch_ok,
                              proxy=FAKE_PROXY, title="连通性测试",
                              gateway_factory=FakeGateway)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "session_created")
        self.assertEqual(r["session_id"], "side-123")
        gw = FakeGateway.instances[0]
        self.assertTrue(gw.closed)
        names = [c[0] for c in gw.calls]
        self.assertEqual(names, ["session.start", "session.rename"])

        r = ps.archive_session("88", "side-123", fetch_cookies=fetch_ok,
                               gateway_factory=FakeGateway)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "session_archived")
        self.assertEqual(FakeGateway.instances[1].calls[0][0],
                         "session.archive")

    def test_rename_session(self):
        r = ps.rename_session("88", "side-123", "新名字",
                              fetch_cookies=fetch_ok,
                              gateway_factory=FakeGateway)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "session_renamed")
        name, body = FakeGateway.instances[0].calls[0]
        self.assertEqual(name, "session.rename")
        self.assertEqual(body, {"session_id": "side-123",
                                "title": "新名字"})
        r = ps.rename_session("88", "", "x",
                              fetch_cookies=fetch_ok,
                              gateway_factory=FakeGateway)
        self.assertFalse(r["ok"])

    def test_create_session_disabled_and_failure(self):
        with mock.patch.dict(os.environ, {ps.ENV_SWITCH: "0"}):
            r = ps.create_session("88", fetch_cookies=fetch_ok,
                                  gateway_factory=FakeGateway)
        self.assertEqual(r["status"], "disabled")
        self.assertEqual(fetch_ok.calls, [])

        FakeGateway.call_error = RuntimeError(
            "auth failed hatch_sess=FAKESESSVALUE123")
        r = ps.create_session("88", fetch_cookies=fetch_ok,
                              gateway_factory=FakeGateway)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "create_session_failed")
        self.assertNotIn("FAKESESSVALUE123", str(r))
        self.assertTrue(FakeGateway.instances[0].closed)


    # ---- 多附件一条回复 (2026-12-21 只落第一个) ----
    def test_multi_attachment_trickle_all_collected(self):
        # 每文件一个呈现事件、逐个到达 (间隔 > 旧 1 秒
        # drain): 附件静默期收窗, 全部收集不丢。
        import time as _time

        def pres(seq, name):
            return {"seq": seq,
                    "event_name": "delta.presentation",
                    "payload": {"kind": "file",
                                "display_text": name,
                                "data": {"file": {
                                    "path": "sandbox://workspace/"
                                            f"out/{name}"}}}}

        class TrickleGateway(FakeGateway):
            def _open(self, name, body=None):
                super()._open(name, body)
                self.t0 = _time.monotonic()

            def call_json(self, name, body=None, timeout=None):
                if name == "chat.history" \
                        and self.sent_body is not None:
                    evs = [user_ev(1, "旧"), asst_ev(2, "旧回复"),
                           user_ev(3), pres(4, "part01.zip"),
                           asst_ev(5, "分卷都附上了。")]
                    elapsed = _time.monotonic() - self.t0
                    for i in range(2, 6):
                        if elapsed >= 0.3 * (i - 1):
                            evs.append(pres(4 + i,
                                            f"part{i:02d}.zip"))
                    return {"chat_events": evs}
                return super().call_json(name, body, timeout)

        with mock.patch.dict(os.environ,
                             {"PMO_PROTO_ATT_QUIET_S": "0.5"}):
            r = self.send(wait_reply=True, expect_attachments=True,
                          timeout_s=10.0,
                          gateway_factory=TrickleGateway)
        self.assertTrue(r["ok"], r)
        names = [a["name"] for a in r["reply_attachments"]]
        self.assertEqual(names, [f"part{i:02d}.zip"
                                 for i in range(1, 6)])

    def test_marker_subtitle_and_volume_extensions(self):
        for rel in ("workspace/out/sub.srt",
                    "workspace/out/pack.zip.001",
                    "workspace/out/pack.part003"):
            ev = {"event_name": "message.assistant",
                  "payload": {"status": "completed",
                              "display_text": "好了",
                              "fallback_text":
                                  f"[x](sandbox://{rel})"}}
            atts = ps._reply_event_attachments(ev)
            self.assertEqual([a["rel_path"] for a in atts],
                             [rel], rel)


if __name__ == "__main__":
    unittest.main()


class AvatarAssetsTest(unittest.TestCase):
    def test_fetch_avatar_assets_scenes(self):
        class AvatarGateway(FakeGateway):
            def call_json(self, name, body=None, timeout=None):
                self.calls.append((name, body))
                return {"assets": [{
                    "id": "status.idle",
                    "still": {"appearances": {"light": {"files": [
                        {"path": "workspace/avatars/idle.png"}]}}},
                    "video": {"playback": {"loop": True},
                              "appearances": {"light": {"files": [
                                  {"path": "workspace/avatars/idle.mp4"}]}}},
                }, {
                    "id": "status.working",
                    "still": {"appearances": {"dark": {"files": [
                        {"path": "assets/avatar/working.jpg"}]}}},
                    "video": {"appearances": {"alpha": {"files": [
                        {"path": "assets/avatar/working.webm"}]}}},
                }, {
                    "id": "call.idle@7:12",
                    "still": {"appearances": {"light": {"files": [
                        {"path": "assets/avatar/call-idle.png"}]}}},
                    "video": {"appearances": {"light": {"files": [
                        {"path": "assets/avatar/call-idle.mp4"}]}}},
                }, {
                    "id": "status.working@7:12",
                    "still": {},
                    "video": {"appearances": {"light": {"files": [
                        {"path": "assets/avatar/working-7x12.mp4"}]}}},
                }, {"id": "other", "still": {}, "video": {}}]}

            def request(self, name, path_params=None, timeout=None):
                # 现行走 fs.raw 拉原图再按魔数嗅探 still/video,
                # mock 须按扩展名回对应魔数 (旧 fs.thumbnail 口径已废)。
                assert name == "fs.raw", name
                path = (path_params or {}).get("*path", "")
                if path.endswith(".png"):
                    return b"\x89PNG\r\n\x1a\n" + path.encode()
                if path.endswith(".jpg"):
                    return b"\xff\xd8\xff" + path.encode()
                if path.endswith(".webm"):
                    return b"\x1aE\xdf\xa3" + path.encode()
                return b"\x00\x00\x00\x20ftypisom" + path.encode()

        FakeGateway.instances = []
        fetch_ok.calls = []
        with mock.patch.dict(os.environ, {ps.ENV_SWITCH: "0"}):
            r = ps.fetch_avatar_assets(
                "leader", fetch_cookies=fetch_ok, enabled=True,
                gateway_factory=AvatarGateway)
        self.assertTrue(r["ok"])
        self.assertEqual(sorted(r["scenes"]), ["idle", "working"])
        # 现行设计无全身变体映射 (AVATAR_FULLBODY 为空, 本地源同):
        # 空闲前端改用 activity 透明全身图, 不再用 call.idle 白底
        # 全身视频; 工作中用 status.working 的 alpha 透明 webm。
        # 故 call.idle@7:12 / status.working@7:12 不覆盖 status.*,
        # 头像保持账号自身形象素材。
        self.assertEqual(ps.AVATAR_FULLBODY, {})
        self.assertEqual(r["scenes"]["idle"]["video"]["ext"], "mp4")
        self.assertEqual(r["scenes"]["idle"]["still"]["ext"], "png")
        self.assertEqual(r["scenes"]["working"]["video"]["ext"], "webm")
        self.assertEqual(r["scenes"]["working"]["still"]["ext"], "jpg")
        self.assertIn(b"workspace/avatars/idle.png",
                      r["scenes"]["idle"]["still"]["data"])
        self.assertIn(b"workspace/avatars/idle.mp4",
                      r["scenes"]["idle"]["video"]["data"])
        self.assertNotIn(b"call-idle",
                         r["scenes"]["idle"]["still"]["data"])
        self.assertNotIn(b"call-idle",
                         r["scenes"]["idle"]["video"]["data"])
        self.assertIn(b"assets/avatar/working.webm",
                      r["scenes"]["working"]["video"]["data"])
        self.assertNotIn(b"working-7x12",
                         r["scenes"]["working"]["video"]["data"])
        self.assertIn(b"working.jpg",
                      r["scenes"]["working"]["still"]["data"])
        self.assertTrue(FakeGateway.instances[0].closed)
        self.assertNotIn("FAKESESSVALUE123", str(
            {k: v for k, v in r.items() if k != "scenes"}))


class SessionReuseTest(unittest.TestCase):
    """会话复用: 嵌套共用 / 热池 / 失效。"""

    def setUp(self):
        FakeGateway.instances = []
        fetch_ok.calls = []
        self.addCleanup(ps.invalidate_pool)
        env = mock.patch.dict(os.environ, {ps.ENV_SWITCH: "1"})
        env.start()
        self.addCleanup(env.stop)

    def test_nested_scope_reuses_one_fetch(self):
        with ps.gateway_session(
                "88", fetch_cookies=fetch_ok,
                gateway_factory=FakeGateway) as outer:
            with ps.gateway_session(
                    "88", fetch_cookies=fetch_ok,
                    gateway_factory=FakeGateway) as inner:
                self.assertIs(inner.gw, outer.gw)
                self.assertTrue(inner.reused)
            self.assertFalse(outer.gw.closed)
        self.assertEqual(fetch_ok.calls, ["88"])
        self.assertTrue(FakeGateway.instances[0].closed)

    def test_pool_reuse_and_invalidate(self):
        # 生产路径 (gateway_factory=None) 才进池: mock import
        with mock.patch.object(ps, "_load_gateway_class",
                               return_value=FakeGateway):
            with ps.gateway_session("88", fetch_cookies=fetch_ok) as a:
                gw1 = a.gw
                self.assertFalse(a.reused)
            self.assertFalse(gw1.closed)  # 池内保活
            with ps.gateway_session("88", fetch_cookies=fetch_ok) as b:
                self.assertIs(b.gw, gw1)
                self.assertTrue(b.reused)
                b.invalidate()
            self.assertTrue(gw1.closed)  # 失效即焚
            with ps.gateway_session("88", fetch_cookies=fetch_ok) as c:
                self.assertIsNot(c.gw, gw1)
        self.assertEqual(fetch_ok.calls, ["88", "88"])

    def test_pool_ttl_zero_disables(self):
        with mock.patch.dict(os.environ, {ps.ENV_POOL_TTL: "0"}), \
                mock.patch.object(ps, "_load_gateway_class",
                                  return_value=FakeGateway):
            with ps.gateway_session("88", fetch_cookies=fetch_ok) as a:
                gw1 = a.gw
            self.assertTrue(gw1.closed)

class WriteMemberFileTest(unittest.TestCase):
    def test_fs_path_is_home_relative_without_tilde(self):
        # 网关不展开 ~: 拼 ~/ 会落字面 ~/ 目录 (2026-12-18 实测),
        # fs.write/fs.stat 必须用相对 home 的 workspace/... 路径。
        calls = []

        class Gw:
            def call_json(self, name, body=None, timeout=None):
                calls.append((name, body))
                if name == "fs.stat":
                    return {"size": 3}
                return {"ok": True}

        class Sess:
            err = None
            gw = Gw()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(
                ps, "gateway_session",
                lambda *a, **kw: Sess()):
            out = ps.write_member_file(
                "leader", "workspace/user/files/forward-x.png",
                b"abc", fetch_cookies=fetch_ok)
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            [body["path"] for _name, body in calls],
            ["workspace/user/files/forward-x.png"] * 2)

    def _sess(self, gw):
        class Sess:
            err = None

            def __enter__(self):
                self.gw = gw
                return self

            def __exit__(self, *exc):
                return False
        return Sess()

    def test_stat_mismatch_fails_not_ok(self):
        # 2026-12-20: 截断落盘曾被报直传成功; stat 不一致
        # 重写后仍不一致必须失败。
        class Gw:
            def call_json(self, name, body=None, timeout=None):
                if name == "fs.stat":
                    return {"size": 2}
                return {"ok": True}

            def download_file(self, rel, timeout=None):
                return b"ab"

        with mock.patch.object(
                ps, "gateway_session",
                lambda *a, **kw: self._sess(Gw())):
            out = ps.write_member_file(
                "9", "workspace/user/files/inbox-x.mp4",
                b"abc", fetch_cookies=fetch_ok)
        self.assertFalse(out["ok"], out)

    def test_download_truncated_returns_none(self):
        class Gw:
            def download_file(self, rel, timeout=None):
                return b"ab"

        with mock.patch.object(
                ps, "gateway_session",
                lambda *a, **kw: self._sess(Gw())), \
                mock.patch.object(ps.time, "sleep",
                                  lambda *_: None):
            out = ps.download_member_file(
                "3", "workspace/user/files/act1-b.mp4",
                fetch_cookies=fetch_ok, expected_size=3)
        self.assertIsNone(out)


class DownloadStatSizeTest(unittest.TestCase):
    """download 先 fs.stat: 声明大小过时以 stat 为准。"""

    def _sess(self, gw):
        class Sess:
            err = None

            def __enter__(self):
                self.gw = gw
                return self

            def __exit__(self, *exc):
                return False
        return Sess()

    def test_stat_size_overrides_stale_expected(self):
        calls = []

        class Gw:
            def call_json(self, name, body=None, timeout=None):
                calls.append((name, body))
                return {"result": {"size": 2}}

            def download_file(self, rel, timeout=None):
                return b"ab"

        with mock.patch.object(
                ps, "gateway_session",
                lambda *a, **kw: self._sess(Gw())):
            out = ps.download_member_file(
                "3", "workspace/user/files/a.mp4",
                fetch_cookies=fetch_ok, expected_size=999)
        self.assertEqual(out, b"ab")
        self.assertEqual(
            calls, [("fs.stat",
                     {"path": "workspace/user/files/a.mp4"})])

    def test_stat_unavailable_falls_back_to_expected(self):
        class Gw:
            def call_json(self, name, body=None, timeout=None):
                raise RuntimeError("stat down")

            def download_file(self, rel, timeout=None):
                return b"abc"

        with mock.patch.object(
                ps, "gateway_session",
                lambda *a, **kw: self._sess(Gw())):
            out = ps.download_member_file(
                "3", "workspace/user/files/a.mp4",
                fetch_cookies=fetch_ok, expected_size=3)
        self.assertEqual(out, b"abc")

    def test_stat_truncated_still_rejected_after_retries(self):
        downloads = []

        class Gw:
            def call_json(self, name, body=None, timeout=None):
                return {"size": 5}

            def download_file(self, rel, timeout=None):
                downloads.append(rel)
                return b"ab"

        with mock.patch.object(
                ps, "gateway_session",
                lambda *a, **kw: self._sess(Gw())), \
                mock.patch.object(ps.time, "sleep",
                                  lambda *_: None):
            out = ps.download_member_file(
                "3", "workspace/user/files/a.mp4",
                fetch_cookies=fetch_ok, expected_size=2)
        self.assertIsNone(out)
        self.assertEqual(len(downloads), 3)
