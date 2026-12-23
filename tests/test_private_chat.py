#!/usr/bin/env python3
"""私聊聚合视图（private_chat）测试：聚合降级/旁聊解析/未读计算/
发送记录幂等/API 401。假 provider/dispatch，不真发消息、不取凭证；
临时目录，不碰真实环境。

运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_private_chat -v
"""
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import private_chat as pc

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    import admin_shell
    HAS_FASTAPI = True
except ImportError:  # 本地没装 fastapi 时只跳过 API 部分
    HAS_FASTAPI = False

WIDS = ["88", "1", "2", "3", "4", "5", "6", "8", "9", "10", "11"]
WORKERS = {wid: {"label": f"{wid}号技师"} for wid in WIDS}


class FakeDispatch:
    def __init__(self, ok=True, boom=False, channel="browser"):
        self.calls = []
        self.options = []
        self.ok = ok
        self.boom = boom
        self.channel = channel

    def __call__(self, worker_id, message, session_id=None,
                 options=None):
        self.calls.append((worker_id, message, session_id))
        self.options.append(options)
        if self.boom:
            raise RuntimeError("连接炸了 token=should-not-leak")
        if not self.ok:
            return {"ok": False, "channel": self.channel,
                    "detail": "session_expired"}
        return {"ok": True, "channel": self.channel,
                "detail": "sent", "session_id": session_id}


class PrivateChatTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "private-chat-log.json")
        self.dispatch = FakeDispatch()
        self._old_read_file = os.environ.get("PMO_CHAT_READ_FILE")
        os.environ["PMO_CHAT_READ_FILE"] = os.path.join(
            self.tmp.name, "chat-read.json")

    def tearDown(self):
        if self._old_read_file is None:
            os.environ.pop("PMO_CHAT_READ_FILE", None)
        else:
            os.environ["PMO_CHAT_READ_FILE"] = self._old_read_file
        self.tmp.cleanup()

    def ctx(self, **over):
        base = {"get_workers": lambda: dict(WORKERS),
                "dispatch_fn": self.dispatch,
                "private_chat_file": self.path}
        base.update(over)
        return base


class ParseSessionsTest(unittest.TestCase):
    def test_list_shape_main_extracted_and_sorted(self):
        raw = [
            {"session_id": "s-old", "title": "旧旁聊",
             "updated_at": "2026-12-15T10:00:00+08:00",
             "unread_count": 2},
            {"session_id": None, "title": "主对话", "unread": 3,
             "last_message": {"text": "主对话最近回复"},
             "updated_at": "2026-12-16T09:00:00+08:00"},
            {"id": "s-new", "name": "新旁聊",
             "last_message_at": 1797388200, "unread": True,
             "preview": "旁聊预览"},
            {"session_id": "s-arch", "title": "已归档",
             "archived": True,
             "updated_at": "2026-12-16T11:00:00+08:00"},
            {"session_id": "s-new", "title": "重复 id 应剔除"},
            {"title": "无 id 应剔除"},
            "不是 dict 应跳过",
        ]
        side = pc.parse_sessions(raw)
        self.assertEqual([s["session_id"] for s in side],
                         ["s-new", "s-old", "s-arch"])
        self.assertEqual(side[0]["title"], "新旁聊")
        self.assertEqual(side[0]["unread"], 1)
        self.assertEqual(side[0]["last_reply"], "旁聊预览")
        self.assertIn("T", side[0]["last_at"])  # epoch 已归一 ISO
        self.assertEqual(side[1]["unread"], 2)
        self.assertTrue(side[2]["archived"])

    def test_wrapped_shapes_and_garbage(self):
        entry = {"session_id": "s1", "title": "旁聊一"}
        for raw in ({"sessions": [entry]}, {"items": [entry]},
                    {"data": {"sessions": [entry]}},
                    {"result": [entry]}, entry):
            self.assertEqual(
                [s["session_id"] for s in pc.parse_sessions(raw)],
                ["s1"], repr(raw))
        for raw in (None, 42, "x", {}, {"sessions": "nope"}):
            self.assertEqual(pc.parse_sessions(raw), [], repr(raw))

    def test_secret_in_title_and_preview_redacted(self):
        side = pc.parse_sessions([{
            "session_id": "s1", "title": "token=abc123 旁聊",
            "preview": "Bearer abc.def.ghi 你好"}])
        self.assertNotIn("abc123", side[0]["title"])
        self.assertNotIn("abc.def.ghi", side[0]["last_reply"])


class SessionsFactoryTest(PrivateChatTestBase):
    def test_disabled_never_fetches_cookies(self):
        calls = []

        def fetch_cookies(wid):
            calls.append(wid)
            raise AssertionError("关时不该取凭证")

        fetch = pc.sessions_factory(
            fetch_cookies, get_workers=lambda: dict(WORKERS),
            gateway_factory=lambda cookies: self.fail("不该建 gateway"),
            enabled_flag=False)
        result = fetch("88")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["side_chats"], [])
        self.assertFalse(result["protocol_enabled"])
        self.assertEqual(calls, [])

    def test_enabled_calls_sessions_list_and_parses(self):
        seen = {}

        class FakeGateway:
            def __init__(self, cookies):
                seen["cookies"] = cookies

            def call_json(self, route, body=None):
                seen["route"] = route
                seen["body"] = body
                return {"sessions": [
                    {"session_id": "s1", "title": "旁聊一",
                     "unread_count": 1,
                     "updated_at": "2026-12-16T10:00:00+08:00"},
                    {"is_main": True, "unread": 2,
                     "last_message": "主回复"}]}

            def close(self):
                seen["closed"] = True

        fetch = pc.sessions_factory(
            lambda wid: "hatch_sess=fake-value; other=1",
            get_workers=lambda: {"88": {"label": "88号技师"}},
            gateway_factory=FakeGateway, enabled_flag=True,
            cache_file="")
        result = fetch("88")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(seen["route"], "sessions.list")
        self.assertTrue(seen["closed"])
        self.assertEqual([s["session_id"] for s in result["side_chats"]],
                         ["s1"])
        self.assertEqual(result["main"]["unread"], 2)
        self.assertNotIn("fake-value", json.dumps(result))

    def test_unknown_worker_and_gateway_error_degrade(self):
        calls = []
        fetch = pc.sessions_factory(
            lambda wid: calls.append(wid) or "hatch_sess=x",
            get_workers=lambda: {"88": {}},
            gateway_factory=object, enabled_flag=True)
        result = fetch("999")
        self.assertEqual(result["status"], "unknown_worker")
        self.assertEqual(calls, [])  # 名单外不取凭证

        class BoomGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                raise RuntimeError("boom hatch_sess=leak-me-not")

            def close(self):
                pass

        fetch = pc.sessions_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=BoomGateway, enabled_flag=lambda: True,
            cache_file="")
        result = fetch("88")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "proto_read_failed")
        self.assertNotIn("leak-me-not", result["error"])


    def test_disk_cache_survives_restart_and_failure_keeps_stale(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "side.json")

            class GoodGateway:
                def __init__(self, cookies):
                    pass

                def call_json(self, route, body=None):
                    return {"sessions": [
                        {"session_id": "s1", "title": "旁聊一"},
                        {"session_id": "s2", "title": "旁聊二"}]}

                def close(self):
                    pass

            fetch = pc.sessions_factory(
                lambda wid: "hatch_sess=fake",
                get_workers=lambda: {"88": {}},
                gateway_factory=GoodGateway, enabled_flag=True,
                cache_file=cache_file)
            self.assertEqual(len(fetch("88")["side_chats"]), 2)
            self.assertTrue(os.path.exists(cache_file))

            class BoomGateway:
                def __init__(self, cookies):
                    pass

                def call_json(self, route, body=None):
                    raise RuntimeError("boom")

                def close(self):
                    pass

            # 把落盘缓存做旧，模拟重启后过期需刷新
            with open(cache_file, encoding="utf-8") as f:
                disk = json.load(f)
            disk["88"]["ts"] = 0
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(disk, f)
            # 模拟容器重启：新工厂载入落盘缓存，刷新失败保留旧列表
            fetch2 = pc.sessions_factory(
                lambda wid: "hatch_sess=fake",
                get_workers=lambda: {"88": {}},
                gateway_factory=BoomGateway, enabled_flag=True,
                cache_file=cache_file)
            stale = fetch2("88", wait=False)
            self.assertEqual(len(stale["side_chats"]), 2)
            result = fetch2("88")
            self.assertEqual(result["status"], "stale")
            self.assertEqual(len(result["side_chats"]), 2)


class HistoryFactoryTest(PrivateChatTestBase):
    def test_before_seq_paging_cache_and_incremental_overlap(self):
        calls = []
        state = {"extra": False}

        def event(seq):
            return {"seq": seq,
                    "event_name": "message.user" if seq % 2
                    else "message.assistant",
                    "occurred_at_ms": 1797400000000 + seq * 1000,
                    "payload": {"display_text": f"消息{seq}",
                                "status": "completed"}}

        class FakeGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                self.route = route
                calls.append(dict(body or {}))
                before = (body or {}).get("before_seq")
                if state["extra"]:
                    return {"chat_events": [event(5), event(6)],
                            "has_more": False,
                            "transcript_revision": 6}
                if before is None:
                    return {"chat_events": [event(4), event(5)],
                            "has_more": True,
                            "transcript_revision": 5}
                if before == 4:
                    return {"chat_events": [event(2), event(3)],
                            "has_more": True,
                            "transcript_revision": 5}
                return {"chat_events": [event(1)],
                        "has_more": False,
                        "transcript_revision": 5}

            def close(self):
                pass

        directory = os.path.join(self.tmp.name, "history")
        fetch = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=FakeGateway, enabled_flag=True,
            directory=directory)
        result = fetch("88")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["count"], 5)
        self.assertEqual(result["pages"], 3)
        self.assertEqual([c.get("before_seq") for c in calls],
                         [None, 4, 2])
        self.assertEqual([m["seq"] for m in result["messages"]],
                         [1, 2, 3, 4, 5])
        # TTL 内只读缓存，不再取 Cookie/分页
        self.assertTrue(fetch("88")["cached"])
        self.assertEqual(len(calls), 3)
        # 过期后增量只拉最新页，seq 重叠即停并去重
        cache_path = os.path.join(directory, "88.json")
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
        cache["fetched_at"] = 0
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        state["extra"] = True
        result = fetch("88")
        self.assertEqual(result["pages"], 1)
        self.assertEqual([m["seq"] for m in result["messages"]],
                         [1, 2, 3, 4, 5, 6])

    def test_draft_truncation_repaired_by_final(self):
        # 私聊截断 (2026-12-18): 无 status 草稿落缓存后,
        # 增量游标须回退重拉同 seq 正式稿覆盖补全。
        calls = []
        state = {"final": False}

        def events():
            evs = [{"seq": 1, "event_name": "message.user",
                    "payload": {"display_text": "在吗"}}]
            if state["final"]:
                evs.append({"seq": 2,
                            "event_name": "message.assistant",
                            "payload": {
                                "display_text": "收到，老板，完整回复。",
                                "status": "completed"}})
            else:
                evs.append({"seq": 2,
                            "event_name": "message.assistant",
                            "payload": {"display_text": "收到，老"}})
            return evs

        class FakeGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                calls.append(dict(body or {}))
                after = (body or {}).get("after_seq")
                evs = [e for e in events()
                       if after is None or e["seq"] > after]
                return {"chat_events": evs, "has_more": False}

            def close(self):
                pass

        directory = os.path.join(self.tmp.name, "history-draft")
        fetch = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=FakeGateway, enabled_flag=True,
            directory=directory)
        result = fetch("88")
        draft = result["messages"][-1]
        self.assertTrue(draft["incomplete"])
        self.assertEqual(draft["text"], "收到，老")
        cache_path = os.path.join(directory, "88.json")
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
        cache["fetched_at"] = 0
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        state["final"] = True
        result = fetch("88")
        self.assertEqual(calls[-1].get("after_seq"), 1)
        final = result["messages"][-1]
        self.assertEqual(final["text"], "收到，老板，完整回复。")
        self.assertFalse(final["incomplete"])
        # 存量已截断缓存 (无完成标志/无修复标记): 最新页覆盖
        directory2 = os.path.join(self.tmp.name, "history-repair")
        os.makedirs(directory2)
        with open(os.path.join(directory2, "88.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"version": 1, "worker_id": "88",
                       "fetched_at": 0,
                       "messages": [{"seq": 2, "kind": "worker",
                                     "text": "收到，老"}]}, f)
        fetch2 = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=FakeGateway, enabled_flag=True,
            directory=directory2)
        result = fetch2("88")
        self.assertEqual(result["messages"][-1]["text"],
                         "收到，老板，完整回复。")
        # 长回复不被 4000 上限真截断
        long_text = "长" * 5000
        m = pc._normalize_history_event({
            "seq": 9, "event_name": "message.assistant",
            "payload": {"display_text": long_text,
                        "status": "completed"}})
        self.assertEqual(len(m["text"]), 5000)
        self.assertTrue(m["complete"])

    def test_worker_timeline_uses_proto_history(self):
        proto_messages = [{
            "id": "proto-1", "seq": 1, "kind": "owner",
            "source": "proto_history", "text": "旧派发全文",
            "at": "2026-12-10T10:00:00+08:00", "file": None,
            "attachments": [], "unread": False,
        }, {
            "id": "proto-2", "seq": 2, "kind": "worker",
            "source": "proto_history", "text": "旧回复全文",
            "at": "2026-12-10T10:01:00+08:00", "file": None,
            "attachments": [], "unread": False,
        }]
        conv = pc.worker_conversations(
            "88", self.ctx(
                history_provider=lambda wid, sync=True: {
                    "ok": True, "status": "ok", "count": 2,
                    "messages": proto_messages}))
        self.assertEqual([m["text"] for m in conv["messages"]],
                         ["旧派发全文", "旧回复全文"])
        self.assertEqual(conv["proto_history"]["count"], 2)
        self.assertNotIn("messages", conv["proto_history"])


class AggregationTest(PrivateChatTestBase):
    def test_no_providers_degrades_to_main_only(self):
        conv = pc.worker_conversations("88", self.ctx())
        self.assertEqual(conv["worker_id"], "88")
        self.assertEqual(conv["label"], "88号技师")
        self.assertEqual(conv["main"], {
            "session_id": None, "title": "主对话",
            "last_reply": None, "last_at": None, "unread": 0})
        self.assertEqual(conv["side_chats"], [])
        self.assertEqual(conv["side_chats_status"], "disabled")
        self.assertIn("浏览器主对话", conv["side_chats_message"])
        self.assertNotIn("recent_tasks", conv)  # 任务/回单聚合已删
        self.assertNotIn("recent_reports", conv)
        self.assertEqual(conv["unread_total"], 0)
        self.assertFalse(conv["protocol_enabled"])
        self.assertEqual(conv["dispatch_mode"], "browser")
        self.assertEqual(conv["errors"], {})

    def test_provider_errors_degrade_not_raise(self):
        def boom(*args):
            raise RuntimeError("provider 炸了 token=hide-me")

        conv = pc.worker_conversations("88", self.ctx(
            sessions_provider=boom))
        self.assertEqual(conv["side_chats"], [])
        self.assertEqual(conv["side_chats_status"], "error")
        self.assertEqual(set(conv["errors"]), {"sessions"})
        self.assertNotIn("hide-me", json.dumps(conv, ensure_ascii=False))
        self.assertEqual(conv["main"]["title"], "主对话")

    def test_full_aggregation_unread_and_last_reply(self):
        sessions = lambda wid: {  # noqa: E731
            "ok": True, "status": "ok",
            "side_chats": [
                {"session_id": "s1", "title": "旁聊一", "unread": 2,
                 "archived": False,
                 "last_at": "2026-12-16T08:00:00+08:00",
                 "last_reply": "旁聊旧回复"}],
            "main": {"session_id": None, "title": "主对话",
                     "unread": 1, "archived": False,
                     "last_at": "2026-12-16T07:00:00+08:00",
                     "last_reply": "协议主回复"}}
        # 私聊回流：主对话一条未读（最新），旁聊 s1 一条未读。
        pc.record_reply("88", "私聊主回复", path=self.path,
                        at="2026-12-16T11:00:00+08:00")
        pc.record_reply("88", "私聊旁聊回复", session_id="s1",
                        path=self.path, at="2026-12-16T11:30:00+08:00")

        conv = pc.worker_conversations("88", self.ctx(
            sessions_provider=sessions, protocol_enabled=True))
        self.assertNotIn("recent_tasks", conv)
        self.assertNotIn("recent_reports", conv)
        # 打开主会话贴底清未读 (owner 2026-12-17 全局同理):
        # 回流/官方未读基线抵扣, 主未读归零
        self.assertEqual(conv["main"]["unread"], 0)
        self.assertEqual(conv["main"]["last_reply"], "私聊主回复")
        self.assertEqual(conv["main"]["last_at"],
                         "2026-12-16T11:00:00+08:00")
        # 旁聊未读 = provider 2 + 回流 1；最近回复被回流更新
        side = conv["side_chats"][0]
        self.assertEqual(side["unread"], 3)
        self.assertEqual(side["last_reply"], "私聊旁聊回复")
        # 总未读只剩未打开的旁聊 3
        self.assertEqual(conv["unread_total"], 3)
        self.assertEqual(conv["side_chats_status"], "ok")
        self.assertEqual(conv["dispatch_mode"], "proto")

    def test_peek_prefetch_does_not_clear_side_unread(self):
        # 切私聊默认打开主会话并预取旁聊: peek 只读,
        # 旁聊计数保留; 实际打开对应旁聊才清 (2026-12-17)。
        sessions = lambda wid: {  # noqa: E731
            "ok": True, "status": "ok",
            "side_chats": [{"session_id": "s1", "title": "旁聊",
                            "unread": 1, "archived": False}],
            "main": {"session_id": None, "unread": 0}}
        pc.record_reply("88", "旁聊新回复", session_id="s1",
                        path=self.path)
        peek = pc.worker_conversations("88", self.ctx(
            sessions_provider=sessions, _session_id="s1",
            _peek=True))
        self.assertEqual(peek["side_chats"][0]["unread"], 2)
        self.assertEqual(peek["unread_total"], 2)
        opened = pc.worker_conversations("88", self.ctx(
            sessions_provider=sessions, _session_id="s1"))
        self.assertEqual(opened["side_chats"][0]["unread"], 0)
        self.assertEqual(opened["unread_total"], 0)

    def test_summary_strips_recent_and_totals(self):
        pc.record_reply("1", "1号回复", path=self.path)
        summary = pc.all_worker_conversations(self.ctx())
        self.assertTrue(summary["ok"])
        # 打包源无自用名单顺序: 数字 id 数值升序 (88 在末)
        self.assertEqual([w["worker_id"] for w in summary["workers"]],
                         sorted(WIDS, key=int))
        one = summary["workers"][0]
        self.assertEqual(one["unread_total"], 1)
        self.assertEqual(one["last_reply"], "1号回复")
        self.assertNotIn("recent_tasks", one)
        self.assertEqual(summary["total_unread"], 1)

    def test_summary_empty_injected_workers(self):
        summary = pc.all_worker_conversations(
            self.ctx(get_workers=lambda: {}))
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["status"], "no_workers")
        self.assertEqual(summary["workers"], [])


class SendPrivateTest(PrivateChatTestBase):
    def test_send_records_log_600_and_sanitizes(self):
        result = pc.send_private(
            "88", "你好 token=secret-value 看一下",
            dispatch_fn=self.dispatch, idempotency_key="k1",
            path=self.path)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["channel"], "browser")
        self.assertNotIn("task_id", result)  # 任务登记已删
        self.assertFalse(result["duplicate"])
        self.assertEqual(self.dispatch.calls,
                         [("88", "你好 token=secret-value 看一下", None)])
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)
        with open(self.path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("secret-value", raw)
        store = json.loads(raw)
        self.assertEqual(len(store["records"]), 1)
        self.assertEqual(store["records"][0]["status"], "sent")

    def test_idempotent_duplicate_and_conflict(self):
        first = pc.send_private("88", "同一条", dispatch_fn=self.dispatch,
                                idempotency_key="k1", path=self.path)
        again = pc.send_private("88", "同一条", dispatch_fn=self.dispatch,
                                idempotency_key="k1", path=self.path)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["record_id"], first["record_id"])
        self.assertEqual(len(self.dispatch.calls), 1)  # 不重复派发
        with self.assertRaises(pc.IdempotencyConflict):
            pc.send_private("88", "改了文本", dispatch_fn=self.dispatch,
                            idempotency_key="k1", path=self.path)
        with self.assertRaises(pc.IdempotencyConflict):
            pc.send_private("88", "同一条", session_id="s1",
                            dispatch_fn=self.dispatch,
                            idempotency_key="k1", path=self.path)
        self.assertEqual(len(self.dispatch.calls), 1)
        # 同 key 不同技师互不影响
        other = pc.send_private("1", "同一条", dispatch_fn=self.dispatch,
                                idempotency_key="k1", path=self.path)
        self.assertFalse(other["duplicate"])

    def test_dispatch_failure_and_missing_recorded(self):
        fail = FakeDispatch(ok=False)
        result = pc.send_private("88", "发不出去", dispatch_fn=fail,
                                 path=self.path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["detail"], "session_expired")

        boom = FakeDispatch(boom=True)
        result = pc.send_private("88", "会炸", dispatch_fn=boom,
                                 path=self.path)
        self.assertFalse(result["ok"])
        self.assertNotIn("should-not-leak", result["detail"])

        result = pc.send_private("88", "没通道", path=self.path)
        self.assertFalse(result["ok"])
        self.assertIn("未注入", result["detail"])
        records = pc.list_private_log("88", path=self.path)
        self.assertEqual([r["status"] for r in records],
                         ["failed", "uncertain", "failed"])

    def test_validation_and_corrupt_log_blocks_dispatch(self):
        for args in (("", "hi"), ("88", ""), ("88", "  "),
                     ("88", None), ("bad id!", "hi")):
            with self.assertRaises(ValueError, msg=repr(args)):
                pc.send_private(*args, dispatch_fn=self.dispatch,
                                path=self.path)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{损坏")
        with self.assertRaises(pc.PrivateChatStoreError):
            pc.send_private("88", "hi", dispatch_fn=self.dispatch,
                            path=self.path)
        self.assertEqual(self.dispatch.calls, [])  # 不发无记录消息

    def test_record_reply_unread_then_mark_read(self):
        rec = pc.record_reply("88", "回复来了", path=self.path,
                              idempotency_key="r1")
        again = pc.record_reply("88", "回复来了", path=self.path,
                                idempotency_key="r1")
        self.assertEqual(again["id"], rec["id"])  # 不重复计未读
        # 摘要视图不打开会话: 未读保留; 详情打开即清 (现行口径)
        conv = pc.worker_conversations("88", self.ctx(_summary=True))
        self.assertEqual(conv["main"]["unread"], 1)
        self.assertEqual(conv["main"]["last_reply"], "回复来了")
        self.assertEqual(pc.mark_read("88", path=self.path), 1)
        conv = pc.worker_conversations("88", self.ctx(_summary=True))
        self.assertEqual(conv["main"]["unread"], 0)
        self.assertEqual(pc.mark_read("88", path=self.path), 0)

    def test_clear_private_log_only_that_worker(self):
        pc.record_reply("88", "回复一", path=self.path,
                        idempotency_key="c1")
        pc.record_reply("2", "回复二", path=self.path,
                        idempotency_key="c2")
        self.assertEqual(pc.clear_private_log("88", path=self.path), 1)
        self.assertEqual(pc.list_private_log("88", path=self.path), [])
        self.assertEqual(
            len(pc.list_private_log("2", path=self.path)), 1)
        self.assertEqual(pc.clear_private_log("88", path=self.path), 0)

    def test_hub_rejects_side_chat_when_protocol_off(self):
        hub = pc.PrivateChatHub(self.ctx())  # protocol 缺省关
        with self.assertRaises(ValueError):
            hub.send_private("88", "hi", session_id="s1")
        self.assertEqual(self.dispatch.calls, [])
        hub_on = pc.PrivateChatHub(self.ctx(protocol_enabled=True))
        result = hub_on.send_private("88", "hi", session_id="s1")
        self.assertTrue(result["ok"])
        self.assertEqual(self.dispatch.calls, [("88", "hi", "s1")])


@unittest.skipUnless(HAS_FASTAPI, "fastapi unavailable")
class ApiTest(PrivateChatTestBase):
    def setUp(self):
        super().setUp()
        app = FastAPI()

        def check_session(authorization):
            if authorization != "Bearer good-token":
                raise HTTPException(status_code=401,
                                    detail="bad session token")
            return "good-token"

        self.deliveries = os.path.join(self.tmp.name, "deliveries")
        self.direct_writes = []

        def direct_write(wid, name, data):
            # 私聊上传直写成员工作区 (假通道)
            self.direct_writes.append((wid, name, data))
            rel = f"workspace/user/files/inbox-test-{name}"
            return {"ok": True, "file": {
                "name": name, "stored_name": rel.rsplit("/", 1)[-1],
                "rel_path": rel, "size": len(data), "direct": True}}

        self.hub = pc.register_private_chat_admin(app, self.ctx(
            check_session=check_session,
            deliveries_dir=self.deliveries,
            direct_write_fn=direct_write,
            render_shell=admin_shell.render_shell))
        self.client = TestClient(app)
        self.auth = {"Authorization": "Bearer good-token"}

    def test_api_requires_session_401(self):
        cases = [
            ("GET", "/admin/api/chats"),
            ("GET", "/admin/api/chats/88"),
            ("POST", "/admin/api/chats/88/send"),
            ("POST", "/admin/api/chats/88/upload"),
        ]
        for method, path in cases:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                r = self.client.request(method, path, json={},
                                        headers=headers)
                self.assertEqual(r.status_code, 401,
                                 f"{method} {path} {headers}")
        self.assertEqual(self.dispatch.calls, [])

    def test_page_shell_and_summary_detail(self):
        r = self.client.get("/admin/chats")
        self.assertEqual(r.status_code, 200)
        self.assertIn("私聊", r.text)
        self.assertIn("浏览器主对话", r.text)

        pc.record_reply("88", "88回复", path=self.path)
        r = self.client.get("/admin/api/chats", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual([w["worker_id"] for w in d["workers"]],
                         sorted(WIDS, key=int))
        row88 = next(w for w in d["workers"]
                     if w["worker_id"] == "88")
        self.assertEqual(row88["unread_total"], 1)
        self.assertFalse(d["protocol_enabled"])
        self.assertEqual(d["dispatch_mode"], "browser")

        r = self.client.get("/admin/api/chats/88", headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        conv = r.json()["conversation"]
        self.assertEqual(conv["main"]["title"], "主对话")
        self.assertEqual(conv["main"]["last_reply"], "88回复")
        self.assertEqual(conv["side_chats"], [])

        r = self.client.get("/admin/api/chats/999", headers=self.auth)
        self.assertEqual(r.status_code, 404)

    def test_send_via_api_and_idempotency(self):
        body = {"message": "后台私聊", "idempotency_key": "ui-1"}
        r = self.client.post("/admin/api/chats/88/send",
                             headers=self.auth, json=body)
        # 异步派发: 先落 dispatching 立即 202, 后台完成确认
        self.assertEqual(r.status_code, 202, r.text)
        d = r.json()
        self.assertTrue(d["accepted"])
        self.assertEqual(d["status"], "dispatching")
        for _ in range(50):
            r = self.client.get(
                "/admin/api/chats/88/send-status"
                "?idempotency_key=ui-1", headers=self.auth)
            if r.json().get("status") == "sent":
                break
            time.sleep(0.05)
        self.assertEqual(r.json()["status"], "sent", r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["channel"], "browser")
        r = self.client.post("/admin/api/chats/88/send",
                             headers=self.auth, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["duplicate"])
        self.assertEqual(len(self.dispatch.calls), 1)
        # 同 key 异文 409；空消息 400；名单外 404
        r = self.client.post("/admin/api/chats/88/send",
                             headers=self.auth,
                             json={"message": "改文",
                                   "idempotency_key": "ui-1"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/admin/api/chats/88/send",
                             headers=self.auth, json={"message": ""})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/admin/api/chats/999/send",
                             headers=self.auth, json={"message": "hi"})
        self.assertEqual(r.status_code, 404)

    def test_send_side_chat_rejected_when_protocol_off(self):
        r = self.client.post("/admin/api/chats/88/send",
                             headers=self.auth,
                             json={"message": "hi", "session_id": "s1"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("协议已关闭", r.json()["detail"])
        self.assertEqual(self.dispatch.calls, [])




    def test_upload_and_send_with_contract_via_api(self):
        r = self.client.post(
            "/admin/api/chats/88/upload", headers=self.auth,
            files={"file": ("大纲.md", b"# hi", "text/markdown")})
        self.assertEqual(r.status_code, 200, r.text)
        ref = r.json()["file"]
        self.assertTrue(ref["direct"])
        self.assertTrue(ref["rel_path"].startswith(
            "workspace/user/files/"))
        # 不落 服务器 交付目录
        self.assertFalse(os.path.exists(os.path.join(
            self.deliveries, ref["rel_path"])))
        self.assertEqual(self.direct_writes[0][2], b"# hi")
        r = self.client.post(
            "/admin/api/chats/88/send", headers=self.auth, json={
                "message": "看附件做", "idempotency_key": "ui-u1",
                "contract": {"expected_output": "剧本"},
                "attachments": [ref]})
        self.assertEqual(r.status_code, 202, r.text)
        for _ in range(50):
            if self.dispatch.calls:
                break
            time.sleep(0.05)
        self.assertIn(ref["stored_name"], self.dispatch.calls[0][1])
        # 页面带新 composer 标记
        page = self.client.get("/admin/chats")
        for marker in ("im-card", "派任务", "发送给"):
            self.assertIn(marker, page.text)

class ComposerToolsTest(PrivateChatTestBase):
    """composer 工具栏真功能：交付要求/敏感标记/附件引用。"""

    def test_contract_and_attachment_reach_dispatch(self):
        att = [{"name": "大纲.md", "stored_name": "inbox-1-大纲.md",
                "size": 12, "rel_path": "88号技师/inbox-1-大纲.md"}]
        r = pc.send_private(
            "88", "按这个做", dispatch_fn=self.dispatch,
            idempotency_key="ui-c1", path=self.path,
            contract={"expected_output": "完整剧本",
                      "acceptance": "十一场齐全"},
            attachments=att)
        self.assertTrue(r["ok"])
        sent = self.dispatch.calls[0][1]
        self.assertIn("【交付要求】", sent)
        self.assertNotIn("【任务契约】", sent)
        self.assertIn("期望产出：完整剧本", sent)
        self.assertIn("/files/88/inbox-1-大纲.md", sent)
        self.assertEqual(self.dispatch.options[0]["contract"]
                         ["acceptance"], "十一场齐全")
        rec = pc.list_private_log("88", path=self.path)[0]
        self.assertEqual(rec["attachments"][0]["name"], "大纲.md")
        # 同 key 改契约 = 异文冲突
        with self.assertRaises(pc.IdempotencyConflict):
            pc.send_private(
                "88", "按这个做", dispatch_fn=self.dispatch,
                idempotency_key="ui-c1", path=self.path,
                contract={"expected_output": "别的"})

    def test_sensitive_text_not_stored(self):
        pc.send_private("88", "口令是 hunter2secret",
                        dispatch_fn=self.dispatch,
                        idempotency_key="ui-s1", path=self.path,
                        sensitive=True)
        with open(self.path, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("hunter2secret", raw)
        rec = pc.list_private_log("88", path=self.path)[0]
        self.assertTrue(rec["sensitive"])
        self.assertIn("未存日志", rec["text"])
        # 派发通道收到原文
        self.assertIn("hunter2secret", self.dispatch.calls[0][1])

    def test_save_chat_upload_limits_and_safe_name(self):
        dest = os.path.join(self.tmp.name, "deliveries")
        ref = pc.save_chat_upload(
            "88", "88号技师", "../大纲 v1.md", [b"hello ", b"world"],
            deliveries_dir=dest)
        self.assertTrue(ref["stored_name"].startswith("inbox-"))
        self.assertNotIn("/", ref["stored_name"])
        saved = os.path.join(dest, ref["rel_path"])
        with open(saved, "rb") as fh:
            self.assertEqual(fh.read(), b"hello world")
        self.assertEqual(ref["fetch_path"],
                         "/files/88/" + ref["stored_name"])
        with self.assertRaises(ValueError):
            pc.save_chat_upload("88", "88号技师", "x.bin", [b""],
                                deliveries_dir=dest)


class TimelineTest(PrivateChatTestBase):
    """IM 时间线：私聊日志合并（任务/回单源已删）。"""

    def test_timeline_log_only_merge(self):
        pc.send_private("88", "帮我看一下剧本", dispatch_fn=self.dispatch,
                        idempotency_key="ui-t1", path=self.path)
        pc.record_reply("88", "看完了，没问题", path=self.path,
                        at="2026-12-16T10:05:00+08:00")
        conv = pc.worker_conversations("88", self.ctx())
        msgs = conv["messages"]
        kinds = [(m["kind"], m["source"]) for m in msgs]
        self.assertEqual(kinds.count(("owner", "admin_private_chat")), 1)
        self.assertNotIn("task", [src for _k, src in kinds])
        worker_msgs = [m for m in msgs if m["kind"] == "worker"]
        self.assertEqual(len(worker_msgs), 1)
        self.assertNotIn("in_flight", conv)
        ats = [m["at"] for m in msgs if m["at"]]
        self.assertEqual(ats, sorted(ats))

    def test_im_page_markers(self):
        import chats_page
        self.assertIn("im-workers", chats_page.CHATS_BODY)
        self.assertIn("im-msgs", chats_page.CHATS_BODY)
        self.assertIn("show-chat", chats_page.CHATS_JS)
        self.assertIn("data-retry", chats_page.CHATS_JS)
        self.assertIn("协议已关闭，旁聊暂不可见", chats_page.CHATS_JS)
        self.assertNotIn("data-proto-enable", chats_page.CHATS_JS)
        # composer 改造：胶囊输入框占满、发送钮紧凑不被撑宽；
        # 真机裁切修复：单行 48px 等高、line-height 24px 不裁字
        self.assertIn("border-radius:24px", chats_page.CHATS_CSS)
        self.assertIn("height:48px;min-height:48px", chats_page.CHATS_CSS)
        self.assertIn("line-height:24px", chats_page.CHATS_CSS)
        # 侧栏去掉最近对话摘要；额度双条「周/永」
        render = chats_page.CHATS_JS.split("function renderWorkers")[1]
        render = render.split("function renderTabs")[0]
        self.assertNotIn("last_message.text", render)
        self.assertIn("qBarRow('周'", chats_page.CHATS_JS)
        self.assertIn("qBarRow('永'", chats_page.CHATS_JS)
        # 永额度剩余额统一中文亿（31B -> （剩 310 亿））
        self.assertIn("fmtExtraLeft(snap.extra_left)", chats_page.CHATS_JS)
        self.assertIn("width:44px!important;height:44px",
                      chats_page.CHATS_CSS)
        self.assertIn("min-width:0", chats_page.CHATS_CSS)
        self.assertIn('class="im-card"', chats_page.CHATS_BODY)
        self.assertIn('id="plusBtn"', chats_page.CHATS_BODY)
        # 听写已删 (2026-12-23): 无麦克风钮/转写入口
        self.assertNotIn('id="micBtn"', chats_page.CHATS_BODY)
        self.assertNotIn("transcribe", chats_page.CHATS_JS)
        self.assertIn("发送给 ", chats_page.CHATS_JS)
        self.assertIn("autoGrow", chats_page.CHATS_JS)
        self.assertIn("updateComposer", chats_page.CHATS_JS)
        self.assertIn("visualViewport", chats_page.CHATS_JS)
        self.assertIn("isComposing", chats_page.CHATS_JS)
        self.assertIn("发送给 ", chats_page.CHATS_JS)
        # owner 2026-12-16：不要 composer 下方常驻提示行，
        # 派任务改弹窗输入、保存后小 chip，状态走 toast
        self.assertNotIn('id="sendResult"', chats_page.CHATS_BODY)
        self.assertNotIn("contractBox", chats_page.CHATS_BODY)
        self.assertNotIn("contractBox", chats_page.CHATS_JS)
        self.assertIn('id="contractModal"', chats_page.CHATS_BODY)
        self.assertIn("im-toast", chats_page.CHATS_CSS)
        self.assertIn("data-chip-task", chats_page.CHATS_JS)
        self.assertNotIn("data-unchip-secret", chats_page.CHATS_JS)
        self.assertNotIn("附件已上传：", chats_page.CHATS_JS)
        # owner 纠正：头部回退改前收窄形态（非中央大头像），
        # 气泡保持干净无逐条头像/名字
        self.assertNotIn("im-identity", chats_page.CHATS_CSS)
        self.assertIn("im-headmain", chats_page.CHATS_CSS)
        self.assertIn('id="headIdentity"', chats_page.CHATS_BODY)
        # 气泡每条挂头像+名字+时间，连续不合并，老板 AD
        self.assertIn("im-bavatar", chats_page.CHATS_JS)
        self.assertIn("im-bhead", chats_page.CHATS_JS)
        self.assertIn("'老板'", chats_page.CHATS_JS)
        self.assertIn("data-bat", chats_page.CHATS_JS)
        # 动态气泡头像：状态机场景 + 视频素材 + CSS 回退 +
        # reduced-motion 尊重；头部不动
        # 场景类现动态拼接 scene-<scene>, 视频走 loadAvatarMedia
        for marker in ("scene-' + scene", "'working'", "'idle'",
                       "'waking'", "mh-activity-bob",
                       "prefers-reduced-motion", "avatarScene",
                       "cachedAvatarVideo", "loadAvatarMedia"):
            self.assertIn(marker, chats_page.CHATS_CSS +
                          chats_page.CHATS_JS)
        self.assertIn("im-ctx-time", chats_page.CHATS_CSS)
        self.assertIn("max-width:86%", chats_page.CHATS_CSS)
        # 常用模板已删（owner 2026-12-18）
        self.assertNotIn("tplMenu", chats_page.CHATS_BODY)
        self.assertNotIn("常用模板", chats_page.CHATS_BODY)
        self.assertIn("#plusMenu{width:164px}",
                      chats_page.CHATS_CSS)
        self.assertIn("height:44px;min-height:44px",
                      chats_page.CHATS_CSS)
        # 面板锚点弹窗（不要底部 sheet）+ 定时 tab + 计数，
        # 任务 tab 无派单入口
        self.assertIn('data-dtab="scheduled"', chats_page.CHATS_BODY)
        self.assertIn('data-dcount="scheduled"',
                      chats_page.CHATS_BODY)
        self.assertNotIn("drawerNewTask", chats_page.CHATS_BODY)
        self.assertNotIn("drawerNewTask", chats_page.CHATS_JS)
        self.assertIn("position:absolute;top:56px;right:10px",
                      chats_page.CHATS_CSS)
        self.assertNotIn("height:80dvh", chats_page.CHATS_CSS)
        self.assertIn("renderDrawerScheduled", chats_page.CHATS_JS)


class LeaderChatTest(PrivateChatTestBase):
    def _ctx(self, calls):
        return {
            "get_workers": lambda: {"88": {"label": "88号技师"}},
            "get_leader": lambda: {"label": "领队",
                                   "account_id": "acc-leader",
                                   "status": "configured"},
            "dispatch_fn": lambda *a: {"ok": True,
                                       "channel": "browser"},
            "leader_dispatch_fn": lambda wid, msg, sid=None,
                options=None: (calls.append((wid, msg, options))
                               or {"ok": True,
                                       "channel": "browser"}),
            "private_chat_file": self.path,
        }

    def test_leader_pinned_and_send_no_task(self):
        calls = []
        ctx = self._ctx(calls)
        summary = pc.all_worker_conversations(ctx)
        self.assertEqual(summary["workers"][0]["worker_id"],
                         "leader")
        self.assertTrue(summary["workers"][0]["is_leader"])
        hub = pc.PrivateChatHub(ctx)
        r = hub.send_private("leader", "汇报一下进度",
                             idempotency_key="leader-1")
        self.assertTrue(r["ok"])
        self.assertNotIn("task_id", r)
        self.assertEqual(calls[0][2]["source"],
                         "admin_leader_chat")
        dup = hub.send_private("leader", "汇报一下进度",
                               idempotency_key="leader-1")
        self.assertTrue(dup["duplicate"])
        self.assertEqual(len(calls), 1)  # 幂等不重复发
        conv = pc.worker_conversations("leader", ctx)
        self.assertTrue(conv["is_leader"])
        self.assertEqual(conv["messages"][-1]["source"],
                         "admin_leader_chat")


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAS_FASTAPI, "fastapi unavailable")
class TranscribeRemovedTest(ApiTest):
    """听写/ASR 已删 (2026-12-23): 端点不存在, 页面无入口。"""

    def test_transcribe_endpoint_gone(self):
        r = self.client.post(
            "/admin/api/chats/transcribe", headers=self.auth,
            files={"file": ("voice.webm", b"x" * 100,
                            "audio/webm")})
        self.assertIn(r.status_code, (404, 405))

    def test_chats_page_no_mic_switcher_markers(self):
        import chats_page
        js = chats_page.CHATS_JS
        self.assertNotIn("micBtn", js)
        self.assertNotIn("SpeechRecognition", js)
        self.assertNotIn("startGroupRecorder", js)
        self.assertNotIn("holdBtn", js)
        # 点头像快速换私聊对象 (与听写无关, 保留)
        self.assertIn("data-switch", js)
        self.assertIn("toggleSwitch", js)
        self.assertIn('id="switchMenu"', chats_page.CHATS_BODY)


class LongPressMenuTest(unittest.TestCase):
    """官方长按菜单：长按/右键弹竖排卡，点按不弹，无建任务/表情/朗读。"""

    def test_long_press_menu_markers(self):
        import chats_page
        js, css = chats_page.CHATS_JS, chats_page.CHATS_CSS
        self.assertIn("imCtxMenu", js)
        self.assertIn("openCtx", js)
        self.assertIn("450", js)
        self.assertIn("contextmenu", js)
        for act in ("quote", "copy", "select", "pin", "del"):
            self.assertIn('data-act="%s"' % act, js)
        # 媒体(图/视频/语音/文件卡)在气泡外渲染, 长按/右键同款菜单
        self.assertIn("CTX_TARGET", js)
        for sel in (".im-filewrap", ".im-filemedia", ".im-filecard",
                    ".im-voicebar"):
            self.assertIn(sel, js)
        self.assertIn('data-act="forward"', js)
        # 转发选指定旁聊: 选人 -> 选会话 (默认主会话),
        # session_id 进发送 entry, 已归档旁聊不给选
        self.assertIn("data-forward-member", js)
        self.assertIn("data-forward-session", js)
        self.assertIn("renderForwardSessions", js)
        self.assertIn("session_id:sessionId || null", js)
        self.assertIn("!s.archived", js)
        self.assertIn('id="forwardBack"', chats_page.CHATS_BODY)
        self.assertIn("selectstart", js)
        self.assertIn("-webkit-user-select:none", css)
        self.assertIn("min-height:48px", css)
        self.assertIn(".im-ctxmenu", css)
        # 旧常驻/点按动作条已删
        self.assertNotIn("show-actions", js)
        self.assertNotIn("im-actions", js)
        self.assertNotIn("im-actions", css)


class AvatarMotionToggleTest(unittest.TestCase):
    """头像动效开关在技师页单按钮，气泡动态读开关实时静态。"""

    def test_toggle_on_members_and_bubble_dynamic(self):
        import chats_page
        import members_page
        shell_src = Path(ROOT, "admin_shell.py").read_text(
            encoding="utf-8")
        self.assertIn('id="avatarMotionBtn"', members_page.MEMBERS_BODY)
        self.assertIn('头像动效 开', members_page.MEMBERS_BODY)
        self.assertIn('setAvatarMotion(on)', members_page.MEMBERS_JS)
        self.assertNotIn('avatarMotionToggle', shell_src)
        self.assertNotIn('界面与动效', shell_src)
        self.assertNotIn('const AVATAR_MOTION', chats_page.CHATS_JS)
        self.assertIn('function avatarMotionOn()', chats_page.CHATS_JS)
        self.assertIn('function bubbleAvatarHtml(owner, isLastWorker)',
                      chats_page.CHATS_JS)
        self.assertIn('mh-avatar-motion', chats_page.CHATS_JS)

    def test_bubble_avatar_off_is_numbered_static(self):
        """关动效真测: 抽真实 bubbleAvatarHtml 在 node 里跑,
        关时编号静态 (无 mh-activity 浮动/无 video/无形象静图),
        开时 idle 仍 activity 浮动图。"""
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        import chats_page
        js = chats_page.CHATS_JS
        fn = js.split("function bubbleAvatarHtml")[1]
        fn = "function bubbleAvatarHtml" + fn.split(
            "\nfunction bubbleHtml")[0]
        harness = """
let MOTION = false;
let CURRENT = {worker_id: '1', label: '1号技师'};
let AVATAR_URL = 'still.png', AVATAR_WID = '1';
let AVATAR_VIDEO = {idle: 'v.mp4'};
function avatarMotionOn(){ return MOTION; }
function avatarScene(){ return 'idle'; }
function avatarSpec(){ return {gradient: ['#3b82f6','#7c3aed'],
  text: '1', image: ''}; }
function avatarStyle(s){ return 'background:linear-gradient(135deg,' +
  s.gradient[0] + ',' + s.gradient[1] + ')'; }
function esc(s){ return String(s); }
function cachedAvatarStill(w, scene){
  return scene === 'activity' ? 'act.png' : 'still.png'; }
function cachedAvatarVideo(){ return 'v.mp4'; }
""" + fn + """
const off = bubbleAvatarHtml(false, true);
MOTION = true;
const on = bubbleAvatarHtml(false, true);
console.log(JSON.stringify({off, on}));
"""
        out = subprocess.run([node, "-e", harness],
                             capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertIn(">1</div>", got["off"])
        self.assertIn("linear-gradient", got["off"])
        self.assertNotIn("mh-activity", got["off"])
        self.assertNotIn("<video", got["off"])
        self.assertNotIn("act.png", got["off"])
        self.assertNotIn("still.png", got["off"])
        self.assertIn('class="mh-activity"', got["on"])
        self.assertIn("act.png", got["on"])


class QuotaLongPressSyncTest(unittest.TestCase):
    """额度条长按同步（owner 2026-12-16）：单击不触发（留给切换
    技师），长按约 500ms / 右键才同步，私聊与技师卡同规格。"""

    def test_quota_long_press_markers(self):
        import chats_page
        import members_page
        for js in (chats_page.CHATS_JS, members_page.MEMBERS_JS):
            self.assertIn("长按额度条同步最新额度", js)
            self.assertNotIn("点额度条同步最新额度", js)
            self.assertIn("pointerdown", js)
            self.assertIn("contextmenu", js)
            self.assertIn(", 500)", js)
            self.assertIn("已触发额度同步", js)
            self.assertIn("navigator.vibrate(30)", js)
        # 私聊单击不再直达 syncQuota（旧 click 处理器已删）
        self.assertNotIn(
            "syncQuota(q.getAttribute('data-quota-sync'));\n  }\n}, true);",
            chats_page.CHATS_JS)


class ComposerHeightKeyboardTest(unittest.TestCase):
    """分屏对照官方（owner 2026-12-16）：正文 17px、composer
    高度收紧不虚高、键盘贴合算 offsetTop。"""

    def test_height_and_keyboard_markers(self):
        import chats_page
        js, css = chats_page.CHATS_JS, chats_page.CHATS_CSS
        self.assertIn(".im-bubble{font-size:17px;line-height:1.55", css)
        self.assertIn(".im-composer textarea{font-size:17px;"
                      "line-height:25px", css)
        self.assertIn(".im-card:not(.multiline){padding:3px 5px}", css)
        self.assertIn(".im-compose-tools{min-height:40px}", css)
        self.assertIn("visualViewport.addEventListener('scroll'", js)
        # 键盘平移 visualViewport 时壳跟随 offset, 输入栏贴键盘上方
        self.assertIn("top:var(--mh-vv-top,0px)", css)
        self.assertIn("left:var(--mh-vv-left,0px)", css)
        self.assertIn("position:fixed;top:var(--mh-vv-top", css)
        import pwa
        self.assertIn("interactive-widget=resizes-content",
                      pwa.DESKTOP_VIEWPORT)
        self.assertIn("--mh-vv-top", pwa.DESKTOP_VIEWPORT)
        self.assertIn('visualViewport.addEventListener('
                      '"scroll",setH)', pwa.DESKTOP_VIEWPORT)
        # 默认桌面等比不变; 原生缩放永久锁死 (user-scalable=no,
        # maximum=initial=默认倍率) 防点输入框自动放大, 放大改
        # 手动 transform 整页捏合+拖动 (2026-12-21 真机视频)。
        self.assertIn('initial-scale="+sc+', pwa.DESKTOP_VIEWPORT)
        self.assertIn('maximum-scale="+sc+', pwa.DESKTOP_VIEWPORT)
        self.assertIn('user-scalable=no', pwa.DESKTOP_VIEWPORT)
        self.assertNotIn('user-scalable=yes', pwa.DESKTOP_VIEWPORT)
        self.assertNotIn('maximum-scale=3', pwa.DESKTOP_VIEWPORT)
        self.assertIn('__mhManualZoom', pwa.DESKTOP_VIEWPORT)
        self.assertIn('e.touches.length===2', pwa.DESKTOP_VIEWPORT)
        self.assertIn('addEventListener("touchmove"', pwa.DESKTOP_VIEWPORT)
        self.assertIn('--mh-zoom', pwa.DESKTOP_VIEWPORT)
        self.assertIn('--mh-vv-width', pwa.DESKTOP_VIEWPORT)
        self.assertIn('width:var(--mh-vv-width,100%)', css)
        self.assertIn('scale(var(--mh-zoom,1))', css)
        self.assertIn('transform-origin:0 0', css)
        self.assertNotIn('pinch-zoom', css)
        self.assertIn('html.mh-zoomed', css)


class OfficialComposerTest(unittest.TestCase):
    """输入框还原官方：浅灰大圆角卡、文字上工具下、无蓝边无滚动条、
    引用 chip 不灌输入框、浅紫圆发送钮。"""

    def test_official_composer_markers(self):
        import chats_page
        js, css, body = (chats_page.CHATS_JS, chats_page.CHATS_CSS,
                         chats_page.CHATS_BODY)
        self.assertIn("im-compose-tools", body)
        self.assertIn("im-compose-tools", css)
        # textarea 在工具行之前（文字在上）
        self.assertLess(body.index('id="composer"'),
                        body.index('class="im-compose-tools"'))
        self.assertIn("scrollbar-width:none", css)
        self.assertIn("textarea::-webkit-scrollbar{display:none", css)
        self.assertIn("#sendBtn.im-send{background:#c9bdf0", css)
        self.assertIn("im-chip quote", js)
        self.assertIn("data-unquote", js)
        # 引用不再灌进输入框
        self.assertNotIn("t.value = '引用「'", js)
        # 发送时带引用并清空
        self.assertIn("QUOTE.slice(0, 300)", js)
        self.assertIn("QUOTE = null;", js)


class FileCardTest(unittest.TestCase):
    """附件文件卡（owner 2026-12-16）：独立卡+媒体预览+已传完去重。"""

    def test_file_card_markers(self):
        import chats_page
        js, css = chats_page.CHATS_JS, chats_page.CHATS_CSS
        for marker in ("im-filecard", "im-filebadge", "im-filename",
                       "im-filesize", "im-filedl", "im-filemedia"):
            self.assertIn(marker, js)
            self.assertIn("." + marker, css)
        self.assertIn("enrichFileCards", js)
        self.assertIn("/admin/api/works?q=", js)
        self.assertIn("w.stream_url", js)
        self.assertIn("w.download_url", js)
        self.assertIn("w.thumb_url", js)
        self.assertIn("<video src=", js)
        self.assertIn("<audio src=", js)
        self.assertIn("已传完[:：\\s]", js)
        self.assertNotIn("（作品墙查看）</div>", js)

    def test_media_preview_dedupes_attachment_cards(self):
        """图片/视频内联只留预览: 完整路径+纯文件名+m.file+
        【附件】同媒体只出一项, 预览 HTML 不再拼文件卡。"""
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        import chats_page
        js = chats_page.CHATS_JS
        files_fn = "function messageFiles" + js.split(
            "function messageFiles", 1)[1].split(
            "\nfunction cleanBubbleText", 1)[0]
        # mediaCardHtml 现依赖紧邻的 mediaDlBtn 下载钮 helper
        media_fn = "function mediaDlBtn" + js.split(
            "function mediaDlBtn", 1)[1].split(
            "\nasync function enrichFileCards", 1)[0]
        harness = """
function esc(s){ return String(s); }
""" + files_fn + media_fn + """
const image = messageFiles({
  text: 'goals.png\\n【附件】goals.png',
  file: 'goals.png',
  attachments: [
    {name: 'goals.png', stored_name: 'goals.png', size: 323645},
    {name: 'goals.png',
     stored_name: 'workspace/onboarding_tour/goals.png'},
    {name: 'image.png', stored_name: 'image.png'}]});
const video = messageFiles({
  text: '【附件】clip.mp4', file: 'clip.mp4',
  attachments: [
    {name: 'clip.mp4',
     stored_name: 'workspace/out/clip.mp4', size: 99},
    {name: 'clip.mp4', stored_name: 'clip.mp4'},
    {name: 'video.mp4', stored_name: 'video.mp4'}]});
const bare = messageFiles({text: '', file: 'a.png',
  attachments: [{name: 'a.png', stored_name: 'a.png'}]});
const ownerMulti = messageFiles({
  text: '这种不是吗？\\n\\n' +
    '【附件】干活动图2.webp（sandbox://workspace/user/files/' +
    'inbox-20261223204108-2dde93-干活动图2.webp）\\n\\n' +
    '【附件】photo.jpg（sandbox://workspace/user/files/' +
    'inbox-20261223204119-0e1946-photo.jpg）\\n\\n' +
    '【附件】clip.mp4（sandbox://workspace/user/files/' +
    'inbox-20261223204125-5f2a95-clip.mp4）\\n\\n' +
    '【附件】notes.pdf（sandbox://workspace/user/files/' +
    'inbox-20261223204131-aa11bb-notes.pdf）',
  file: 'inbox-20261223204108-2dde93-干活动图2.webp',
  attachments: [
    {name: 'inbox-20261223204108-2dde93-干活动图2.webp',
     stored_name: 'workspace/user/files/' +
       'inbox-20261223204108-2dde93-干活动图2.webp'},
    {name: 'inbox-20261223204119-0e1946-photo.jpg',
     stored_name: 'workspace/user/files/' +
       'inbox-20261223204119-0e1946-photo.jpg'},
    {name: 'inbox-20261223204125-5f2a95-clip.mp4',
     stored_name: 'workspace/user/files/' +
       'inbox-20261223204125-5f2a95-clip.mp4'},
    {name: 'inbox-20261223204131-aa11bb-notes.pdf',
     stored_name: 'workspace/user/files/' +
       'inbox-20261223204131-aa11bb-notes.pdf'}]});
console.log(JSON.stringify({image, video, bare, ownerMulti,
  imageHtml: mediaCardHtml('image', 'u', 'goals.png'),
  videoHtml: mediaCardHtml('video', 'u', 'clip.mp4', 'p')}));
"""
        out = subprocess.run([node, "-e", harness],
                             capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(len(got["image"]), 1, got)
        self.assertEqual(got["image"][0]["stored_name"],
                         "workspace/onboarding_tour/goals.png")
        self.assertEqual(len(got["video"]), 1, got)
        self.assertEqual(got["video"][0]["stored_name"],
                         "workspace/out/clip.mp4")
        self.assertEqual(len(got["bare"]), 1, got)
        # 文件入口多选上传回显: inbox 前缀路径份+【附件】原名
        # 份只留一条, 显示名恢复原名 (webp/jpg/视频/文件同口径)
        self.assertEqual(
            [f["name"] for f in got["ownerMulti"]],
            ["干活动图2.webp", "photo.jpg", "clip.mp4",
             "notes.pdf"], got)
        self.assertTrue(all(
            f["stored_name"].startswith("workspace/user/files/inbox-")
            for f in got["ownerMulti"]), got)
        # 文件/照片/视频入口均多选
        for fid in ("fileInput", "photoInput", "videoInput"):
            self.assertRegex(
                chats_page.CHATS_BODY,
                r'id="%s"[^>]*multiple' % fid)
        self.assertNotIn("im-filecard", got["imageHtml"])
        self.assertNotIn("im-filecard", got["videoHtml"])


class SideHistoryTest(PrivateChatTestBase):
    def test_side_session_history_tagged_and_cached_separately(self):
        calls = []

        class FakeGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                calls.append(dict(body or {}))
                return {"chat_events": [{
                    "seq": 1, "event_name": "message.user",
                    "occurred_at_ms": 1797400000000,
                    "payload": {"display_text": "旁聊问题"}}],
                    "has_more": False}

            def close(self):
                pass

        directory = os.path.join(self.tmp.name, "history")
        fetch = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=FakeGateway, enabled_flag=True,
            directory=directory)
        result = fetch("88", session_id="side-abc")
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls[0].get("session_id"), "side-abc")
        self.assertEqual(result["messages"][0]["session_id"],
                         "side-abc")
        self.assertFalse(os.path.exists(
            os.path.join(directory, "88.json")))


class AutoRecoverTest(PrivateChatTestBase):
    """节点恢复自动补齐 (owner 2026-12-16 19:35)。"""

    def _wait_until(self, pred, timeout=5):
        import time as _t
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            if pred():
                return True
            _t.sleep(0.05)
        return pred()

    def test_sessions_refresh_bg_missing_then_fresh_no_requeue(self):
        class GoodGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                return {"sessions": [
                    {"session_id": "s1", "title": "旁聊一"},
                    {"session_id": "s2", "title": "旁聊二"}]}

            def close(self):
                pass

        fetch = pc.sessions_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=GoodGateway, enabled_flag=True,
            cache_file="")
        self.assertIsNone(fetch.cache_age("88"))
        self.assertTrue(fetch.refresh_bg("88", min_age=1800))
        self.assertTrue(self._wait_until(
            lambda: fetch.cache_age("88") is not None))
        self.assertEqual(len(fetch("88", wait=False)["side_chats"]), 2)
        # 新鲜缓存不再入队
        self.assertFalse(fetch.refresh_bg("88", min_age=1800))

    def test_history_bg_failure_can_retry(self):
        state = {"fail": True, "calls": 0}

        class FlakyGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                state["calls"] += 1
                if state["fail"]:
                    raise RuntimeError("node down")
                return {"chat_events": [{
                    "seq": 1, "event_name": "message.user",
                    "occurred_at_ms": 1797400000000,
                    "payload": {"display_text": "你好"}}],
                    "has_more": False}

            def close(self):
                pass

        directory = os.path.join(self.tmp.name, "history-retry")
        fetch = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=FlakyGateway, enabled_flag=True,
            directory=directory)
        fetch("88", sync=False)  # 触发后台, 节点故障失败
        self.assertTrue(self._wait_until(
            lambda: state["calls"] >= 1))
        # 等单飞标记清除后, 恢复再触发必须能重试 (旧 bug 永不清)
        import time as _t
        _t.sleep(0.3)
        state["fail"] = False
        self.assertTrue(fetch.refresh_bg("88", min_age=3600))
        self.assertTrue(self._wait_until(
            lambda: fetch.cache_age("88") is not None))
        self.assertEqual(fetch("88", sync=False)["count"], 1)


class SideCacheFirstTest(PrivateChatTestBase):
    """旁聊老超时修复 (owner 2026-12-16 21:38/21:39)。"""

    def test_sync_history_single_flight(self):
        import threading
        import time as _t
        calls = {"n": 0}

        class SlowGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                calls["n"] += 1
                _t.sleep(0.4)
                return {"chat_events": [{
                    "seq": 1, "event_name": "message.user",
                    "occurred_at_ms": 1797400000000,
                    "payload": {"display_text": "旁聊问题"}}],
                    "has_more": False}

            def close(self):
                pass

        fetch = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {"88": {}},
            gateway_factory=SlowGateway, enabled_flag=True,
            directory=os.path.join(self.tmp.name, "history-sf"))
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(
                fetch("88", session_id="s1"))) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(calls["n"], 1)
        self.assertTrue(all(r["ok"] for r in results))

    def test_detail_cache_first_and_prefetch_markers(self):
        import chats_page
        for marker in ("DETAIL_CACHE", "prefetchSideDetails",
                       "timeout_ms: sync ? 4000 : 60000"):
            self.assertIn(marker, chats_page.CHATS_JS)
        with open(os.path.join(ROOT, "private_chat.py"),
                  encoding="utf-8") as f:
            src = f.read()
        self.assertIn("_prefetch_side_histories", src)
        # 进旁聊不再强制同步真拉
        self.assertNotIn('detail_ctx["_history_sync"] = True', src)


class CrossMemberUnreadProbeTests(PrivateChatTestBase):
    """切 88 时领队旁聊新消息没提示 (owner 2026-12-17)。"""

    def test_bg_min_age_bypasses_30s_ttl_for_probe(self):
        import time as _t
        calls = []

        class FakeGateway:
            def __init__(self, cookies):
                pass

            def call_json(self, route, body=None):
                calls.append(dict(body or {}))
                return {"chat_events": [{
                    "seq": 2, "event_name": "message.assistant",
                    "occurred_at_ms": 1797400001000,
                    "payload": {"display_text": "领队新回复"}}],
                    "has_more": False}

            def close(self):
                pass

        directory = os.path.join(self.tmp.name, "history-probe")
        os.makedirs(directory)
        # 缓存 10 秒前: 旧 30s TTL 不触发, 2s 探针必须触发
        path = pc._history_cache_path("leader", directory, "side-1")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "worker_id": "leader",
                       "session_id": "side-1",
                       "fetched_at": _t.time() - 10,
                       "messages": [{"seq": 1, "kind": "worker",
                                     "text": "旧回复"}]}, f)
        fetch = pc.history_factory(
            lambda wid: "hatch_sess=fake",
            get_workers=lambda: {},
            gateway_factory=FakeGateway, enabled_flag=True,
            directory=directory)
        fetch("leader", sync=False, session_id="side-1")
        _t.sleep(0.2)
        self.assertEqual(calls, [])  # 默认 TTL 仍挡
        fetch("leader", sync=False, session_id="side-1",
              bg_min_age=2)
        deadline = _t.time() + 5
        while _t.time() < deadline and not calls:
            _t.sleep(0.05)
        self.assertEqual(len(calls), 1)
        # 存量缓存首拉走最新页修复截断, after_seq 可空
        self.assertIn(calls[0].get("after_seq"), (None, 1))

    def test_frontend_poll_and_baseline_markers(self):
        import chats_page
        js = chats_page.CHATS_JS
        self.assertIn("UNREAD_SYNCING", js)
        self.assertIn("syncMessageBadges(); },\n  5000)", js)
        self.assertIn("if(!UNREAD_SEEN) UNREAD_SEEN", js)
        # 已读提示立即清 + 自动消失 + 预览最新
        self.assertIn(
            "hideToastFor(wid, 'message', sessionId || '')", js)
        self.assertIn("kind === 'message' ? 5000", js)
        self.assertIn("session_id: sid}", js)
        self.assertIn("loadDetail(r.worker_id, sid)", js)

    def test_unread_target_carries_side_session_id(self):
        # 提示点查看跳旁聊不跳主会话 (owner 2026-12-17)
        from unittest import mock
        directory = os.path.join(self.tmp.name, "history-target")
        os.makedirs(directory)
        marks = os.path.join(self.tmp.name, "chat-read.json")
        side_path = pc._history_cache_path(
            "leader", directory, "side-xyz")
        main_path = pc._history_cache_path("leader", directory)
        with open(side_path, "w", encoding="utf-8") as f:
            json.dump({"session_id": "side-xyz", "messages": [
                {"seq": 10, "kind": "worker", "text": "旁聊旧回复",
                 "at": "2026-12-17T00:10:00+08:00"},
                {"seq": 11, "kind": "worker", "text": "旁聊新回复",
                 "at": "2026-12-17T00:19:00+08:00"}]}, f)
        with open(main_path, "w", encoding="utf-8") as f:
            json.dump({"session_id": None, "messages": [
                {"seq": 5, "kind": "worker", "text": "主会话回复",
                 "at": "2026-12-17T00:05:00+08:00"}]}, f)
        with open(marks, "w", encoding="utf-8") as f:
            json.dump({os.path.basename(side_path)[:-5]: 10,
                       os.path.basename(main_path)[:-5]: 5}, f)
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            target = pc._cache_unread_target(
                "leader", directory,
                [{"session_id": "side-xyz", "title": "Muse Hub"}])
        self.assertEqual(target["session_id"], "side-xyz")
        self.assertEqual(target["session_title"], "Muse Hub")
        self.assertEqual(target["text"], "旁聊新回复")
        # 主会话未读时 session_id 为 None (跳主会话)
        with open(marks, "w", encoding="utf-8") as f:
            json.dump({os.path.basename(side_path)[:-5]: 11,
                       os.path.basename(main_path)[:-5]: 4}, f)
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            target = pc._cache_unread_target("leader", directory, [])
        self.assertIsNone(target["session_id"])
        self.assertEqual(target["text"], "主会话回复")

    def test_error_bubble_filtered_and_latest_preview(self):
        err = ("Error: It looks like you are using Playwright "
               "Sync API inside the asyncio loop. Please use "
               "the Async API instead.")
        self.assertTrue(pc._is_error_bubble_text(err))
        self.assertIsNone(pc._normalize_history_event({
            "seq": 9, "event_name": "message.assistant",
            "payload": {"display_text": err}}))
        directory = os.path.join(self.tmp.name, "history-latest")
        os.makedirs(directory)
        path = pc._history_cache_path("88", directory)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"messages": [
                {"seq": 1, "kind": "worker", "text": err,
                 "at": "2026-12-16T19:06:00+08:00"},
                {"seq": 2, "kind": "worker", "text": "最新回复",
                 "at": "2026-12-17T00:12:00+08:00"}]}, f)
        cache = pc._load_history_cache("88", directory)
        self.assertEqual([m["text"] for m in cache["messages"]],
                         ["最新回复"])
        latest = pc._cache_latest_worker_message("88", directory)
        self.assertEqual(latest["text"], "最新回复")


class GlobalUnreadConsistencyTests(PrivateChatTestBase):
    """提示跳转计数全队+新增成员一致 (owner 2026-12-17)。"""

    def test_probe_batch_fair_and_new_member_first(self):
        pc._PROBE_KNOWN.clear(); pc._PROBE_CURSOR[0] = 0
        ids = ["leader", "88", "1", "2", "3", "4",
               "5", "6", "8", "9", "10", "11"]
        first = pc._probe_batch(ids)
        second = pc._probe_batch(ids)
        self.assertEqual(set(first) | set(second), set(ids))
        self.assertEqual(len(first), 6)
        self.assertEqual(len(second), 6)
        # 领队不再每轮都探
        self.assertFalse("leader" in first and "leader" in second)
        # 新增成员首轮优先
        batch = pc._probe_batch(ids + ["12"])
        self.assertIn("12", batch)

    def test_all_summary_new_member_unread_target_and_prewarm(self):
        from unittest import mock
        directory = os.path.join(self.tmp.name, "history-global")
        os.makedirs(directory)
        marks = os.path.join(self.tmp.name, "chat-read-global.json")
        side_path = pc._history_cache_path("12", directory, "side-new")
        with open(side_path, "w", encoding="utf-8") as f:
            json.dump({"session_id": "side-new", "messages": [
                {"seq": 1, "kind": "worker", "text": "旧",
                 "at": "2026-12-17T00:20:00+08:00"},
                {"seq": 2, "kind": "worker", "text": None,
                 "file": "result.png",
                 "at": "2026-12-17T00:21:00+08:00"}]}, f)
        with open(marks, "w", encoding="utf-8") as f:
            json.dump({os.path.basename(side_path)[:-5]: 1}, f)
        workers = {"88": {"label": "88号技师"},
                   "12": {"label": "12号技师"}}
        prewarmed = []
        ctx = {"get_workers": lambda: dict(workers),
               "dispatch_fn": self.dispatch,
               "private_chat_file": self.path,
               "proto_history_dir": directory,
               "protocol_enabled": True,
               "_event_prewarm": prewarmed.append,
               "leader_info": {"label": "领队"}}
        # leader_info 形状以 _leader_info 为准时可能不认; 不影响新成员断言
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            result = pc.all_worker_conversations(ctx)
        row = next(w for w in result["workers"]
                   if w["worker_id"] == "12")
        self.assertEqual(row["label"], "12号技师")
        self.assertEqual(row["unread_total"], 1)
        self.assertEqual(row["unread_target"]["session_id"],
                         "side-new")
        self.assertEqual(row["unread_target"]["text"],
                         "[附件] result.png")
        self.assertIn("12", prewarmed)
        self.assertIn("88", prewarmed)

    def test_opened_official_unread_baseline_clears_globally(self):
        # 88 打开贴底未读1不消: 官方未读基线抵扣, 全队同理
        from unittest import mock
        directory = os.path.join(self.tmp.name, "history-off")
        os.makedirs(directory)
        marks = os.path.join(self.tmp.name, "chat-read-off.json")
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            pc._mark_read("88", None, 3710, directory,
                          official_unread=1)
            self.assertEqual(
                pc._official_unread_effective(
                    "88", None, 1, directory), 0)
            # 官方再涨 = 新消息
            self.assertEqual(
                pc._official_unread_effective(
                    "88", None, 2, directory), 1)
            # 官方端已读回落, 基线跟随, 下一条不被吞
            self.assertEqual(
                pc._official_unread_effective(
                    "88", None, 0, directory), 0)
            self.assertEqual(
                pc._official_unread_effective(
                    "88", None, 1, directory), 1)
            # 新增成员同理
            pc._mark_read("12", "side-x", 9, directory,
                          official_unread=3)
            self.assertEqual(
                pc._official_unread_effective(
                    "12", "side-x", 3, directory), 0)

    def test_main_history_side_copy_not_unread(self):
        # delta 带主会话真实 id 另存旁聊副本: 手动打开主
        # 会话后副本不顶未读 (3/4/5/6号实测同文同 seq)。
        from unittest import mock
        directory = os.path.join(self.tmp.name, "history-dup")
        os.makedirs(directory)
        marks = os.path.join(self.tmp.name, "chat-read-dup.json")
        main_path = pc._history_cache_path("6", directory)
        side_path = pc._history_cache_path("6", directory, "main-raw")
        msgs = [{"seq": 338, "kind": "owner", "text": "测试"},
                {"seq": 339, "kind": "worker", "text": "收到了"}]
        for path, sid in ((main_path, None), (side_path, "main-raw")):
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"session_id": sid, "messages": msgs}, f)
        with open(marks, "w", encoding="utf-8") as f:
            json.dump({os.path.basename(main_path)[:-5]: 339,
                       os.path.basename(side_path)[:-5]: 337}, f)
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            self.assertEqual(pc._cache_unread("6", directory), 0)
            self.assertIsNone(
                pc._cache_unread_target("6", directory, []))
        # 真旁聊新消息仍计未读
        with open(side_path, "w", encoding="utf-8") as f:
            json.dump({"session_id": "side-real", "messages": msgs + [
                {"seq": 340, "kind": "worker",
                 "text": "旁聊新回复"}]}, f)
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            self.assertEqual(pc._cache_unread("6", directory), 1)

    def test_main_history_side_copy_not_unread(self):
        # delta 带主会话真实 id 另存旁聊副本: 手动打开主
        # 会话后副本不顶未读 (3/4/5/6号实测同文同 seq)。
        from unittest import mock
        directory = os.path.join(self.tmp.name, "history-dup")
        os.makedirs(directory)
        marks = os.path.join(self.tmp.name, "chat-read-dup.json")
        main_path = pc._history_cache_path("6", directory)
        side_path = pc._history_cache_path("6", directory, "main-raw")
        msgs = [{"seq": 338, "kind": "owner", "text": "测试"},
                {"seq": 339, "kind": "worker", "text": "收到了"}]
        for path, sid in ((main_path, None), (side_path, "main-raw")):
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"session_id": sid, "messages": msgs}, f)
        with open(marks, "w", encoding="utf-8") as f:
            json.dump({os.path.basename(main_path)[:-5]: 339,
                       os.path.basename(side_path)[:-5]: 337}, f)
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            self.assertEqual(pc._cache_unread("6", directory), 0)
            self.assertIsNone(
                pc._cache_unread_target("6", directory, []))
        # 真旁聊新消息仍计未读
        with open(side_path, "w", encoding="utf-8") as f:
            json.dump({"session_id": "side-real", "messages": msgs + [
                {"seq": 340, "kind": "worker",
                 "text": "旁聊新回复"}]}, f)
        with mock.patch.dict(os.environ,
                             {"PMO_CHAT_READ_FILE": marks}):
            self.assertEqual(pc._cache_unread("6", directory), 1)

    def test_frontend_global_markers(self):
        import chats_page
        js = chats_page.CHATS_JS
        # 新增成员自动入列、多成员提示排队、会话级隐藏
        self.assertIn("新增成员自动入列", js)
        self.assertIn("TOAST_QUEUE", js)
        self.assertIn("fresh.forEach", js)
        self.assertIn("hideToastFor(wid, 'message', sessionId || '')", js)
        # 对话框内不累计假计数
        self.assertNotIn("SYNC_NEW", js)
        # 总览点入定位对应会话
        self.assertIn("params0.get('worker')", js)
        self.assertIn("params0.get('session')", js)
        # 手动点技师/快速切换同未读查看直达对应会话
        self.assertIn("TARGET = unreadTargetSid(wid)", js)
        self.assertIn("currentRemainingUnread", js)
        # 手动点技师/快速切换同未读查看直达对应会话
        self.assertIn("TARGET = unreadTargetSid(wid)", js)
        self.assertIn("currentRemainingUnread", js)


class MarkerAttachmentIdentityTests(unittest.TestCase):
    def test_generic_image_name_uses_marker_path(self):
        ev = {"seq": 36088, "event_name": "message.user",
              "payload": {
                  "content": "[image:image/png workspace/user/"
                             "media_library/image/image-a4090ae7.png]\n问",
                  "metadata": {"attachments": [{"name": "image.png"}]}}}
        m = pc._normalize_history_event(ev)
        self.assertEqual(m["file"], "image-a4090ae7.png")
        self.assertEqual(len(m["attachments"]), 1)
        self.assertEqual(
            m["attachments"][0]["rel_path"],
            "workspace/user/media_library/image/image-a4090ae7.png")


class PresentationAttachmentTests(unittest.TestCase):
    """Muse 回复 PNG 只文件卡 (owner 2026-12-17 goals.png)。"""

    def test_presentation_image_path_kept(self):
        ev = {"seq": 379, "event_name": "delta.presentation",
              "payload": {
                  "kind": "image", "display_text": "goals.png",
                  "image_path": "workspace/onboarding_tour/goals.png",
                  "data": {"fallback_text":
                           "![](sandbox://workspace/onboarding_tour/"
                           "goals.png)",
                           "images": [{
                               "path": "sandbox://workspace/"
                                       "onboarding_tour/goals.png",
                               "byte_len": 323645,
                               "label": "goals.png"}]}}}
        m = pc._normalize_history_event(ev)
        self.assertEqual(m["file"], "goals.png")
        self.assertEqual(len(m["attachments"]), 1)
        self.assertEqual(
            m["attachments"][0]["rel_path"],
            "workspace/onboarding_tour/goals.png")
        self.assertEqual(m["attachments"][0]["size"], 323645)
        self.assertTrue(m["attachment_paths_checked"])

    def test_panel_thumb_disk_and_browser_cache(self):
        import chats_page
        self.assertIn("musehub-panel-thumb-v1", chats_page.CHATS_JS)
        self.assertIn("panelThumbUrl", chats_page.CHATS_JS)
        with open(os.path.join(
                os.path.dirname(pc.__file__), "fleet_extras.py"),
                encoding="utf-8") as f:
            src = f.read()
        self.assertIn("materials-thumbs", src)
        self.assertIn("X-Thumb-Cache", src)
        self.assertIn("_thumb_refresh_bg", src)


class NewMsgPillScrollAnchorTests(unittest.TestCase):
    """有新消息胶囊点不了 + 上翻被拽底 (owner 2026-12-16 23:09)。"""

    def test_pill_click_and_render_suppress(self):
        import chats_page
        js, css = chats_page.CHATS_JS, chats_page.CHATS_CSS
        self.assertIn("z-index:95;pointer-events:auto", css)
        self.assertIn("closest('#newMsgPill')", js)
        self.assertIn("chatGoBottom()", js)
        self.assertIn("CHAT_RENDERING = true", js)
        self.assertIn("CHAT_SCROLL_SUPPRESS_UNTIL", js)
        # 锚点按行序号, 不再按重复 bkey 命中同文气泡
        self.assertIn("anchorIdx", js)
        self.assertNotIn("anchorKey", js)
        # 离底快速回底 (23:36): 无新消息上翻也显示浅紫条数胶囊
        self.assertIn("background:#e6d7f8", css)
        self.assertIn("'下方 '+below+' 条 ↓'", js)
        self.assertNotIn("!(NEW_MSG_COUNT>0", js)
        # 贴底不计数、离底才累计 (owner 2026-12-17 计数 16)
        self.assertIn("function noteNewMessages(n)", js)
        self.assertIn("noteNewMessages(freshMsgs.length)", js)
        self.assertIn("noteNewMessages(1)", js)
        self.assertIn(
            "if(CHAT_STICK){ NEW_MSG_COUNT=0; pill.hidden=true;",
            js)
        self.assertIn("movedUp && chatDistBottom(box) > 160", js)
        self.assertNotIn("NEW_MSG_COUNT += freshMsgs.length", js)
        self.assertNotIn("NEW_MSG_COUNT += 1", js)

    def test_stick_only_from_user_intent(self):
        """上滑回底复发 (2026-12-23): 重渲染媒体塌陷让距底
        假性变小, updateNewPill/noteNewMessages 误开贴底,
        媒体撑高后拽回底。贴底只许用户意图改。"""
        import chats_page
        js = chats_page.CHATS_JS

        def body(name):
            i = js.index("function " + name + "(")
            j = js.index("{", i)
            depth = 0
            for k in range(j, len(js)):
                if js[k] == "{":
                    depth += 1
                elif js[k] == "}":
                    depth -= 1
                    if not depth:
                        return js[i:k + 1]
            raise AssertionError(name)

        for name in ("updateNewPill", "noteNewMessages"):
            self.assertNotIn("CHAT_STICK = true", body(name), name)
            self.assertNotIn("CHAT_STICK=true", body(name), name)
        # 到底判定只认距底, 不认塌陷时误报的末行 rect
        self.assertNotIn("getBoundingClientRect",
                         body("chatAtBottom"))
        # 点胶囊后的延迟贴底不带 force, 上滑后不拽回
        self.assertNotIn("chatStickBottom(true)",
                         body("chatGoBottom"))
        # 翻页只靠锚点恢复, 不二次按高度差改 scrollTop
        self.assertNotIn("pT + (box.scrollHeight", js)
        # 异步媒体撑高恢复锚点前查用户是否已继续上滑
        self.assertIn("CHAT_USER_SCROLL_AT <= renderAt", js)
        self.assertIn("CHAT_USER_SCROLL_AT = Date.now()", js)

    def test_attachment_placeholder_fixed_height(self):
        """附件慢加载推页面 (2026-12-23): 图片/视频/文件卡/
        语音占位与加载完成同高, 后到信息不改变高度。"""
        import chats_page
        css = chats_page.CHATS_CSS
        self.assertIn('.im-filewrap[data-kind="image"]', css)
        self.assertIn('.im-filewrap[data-kind="video"]{height:280px}',
                      css)
        self.assertIn('.im-filewrap[data-kind="audio"]{height:56px}',
                      css)
        self.assertIn(':not([data-kind="audio"]){height:64px}', css)
        self.assertIn('.im-filewrap .im-filemedia{height:100%', css)
        self.assertIn('.im-filemedia img,.im-filemedia video{'
                      'width:100%;height:100%', css)
        self.assertIn('object-fit:contain', css)
        # 灯箱按钮悬浮不占流内高度; 浏览器锚定关, 防双重补偿
        self.assertIn('.im-filemedia>button[data-lightbox]{'
                      'position:absolute', css)
        self.assertIn('.im-msgs{overflow-anchor:none}', css)

    def test_page_version_self_update_and_pill_counting(self):
        """部署后旧页面不更新 (2026-12-23 真机视频): 详情
        接口回带 page_version, 旧页面轮询发现新版自动
        刷新/提示, 锚点恢复; 胶囊只计真新消息。"""
        import chats_page
        js = chats_page.CHATS_JS
        # python/JS 版本同值, 接口回带
        self.assertIn(
            "const MH_PAGE_VERSION = '%s';" % chats_page.PAGE_VERSION,
            js)
        with open(os.path.join(
                os.path.dirname(pc.__file__), "private_chat.py"),
                encoding="utf-8") as f:
            src = f.read()
        self.assertIn('"page_version": _pv', src)
        self.assertIn("checkPageVersion(d)", js)
        self.assertIn("mhSaveAnchorAndReload", js)
        self.assertIn("restorePendingAnchor", js)
        self.assertIn("musehub-restore-anchor", js)
        # 上滑看历史不强刷: 只弹提示条
        self.assertIn("im-updatebar", js)
        self.assertIn("if(CHAT_STICK && !typing && !SENDING)", js)
        # 胶囊: 老板自己的消息不计, delta 与轮询不双计,
        # 翻历史 loadOlder 不计新消息
        self.assertIn("m.kind !== 'owner' && !prevIds.has", js)
        self.assertIn("countedDeltaText(m)", js)
        self.assertIn("COUNTED_DELTA.set(finalText", js)
        i = js.index("async function loadOlder()")
        j = js.index("function renderHead()", i)
        self.assertNotIn("noteNewMessages", js[i:j])
        # heic 等也是图片定高; 重渲染搬回已加载媒体节点,
        # enrich 跳过已 enrich 的附件, 不反复占位弹出
        self.assertIn("'heic','heif'", js)
        self.assertIn("savedWraps", js)
        self.assertIn("w.replaceWith(q.shift())", js)
        self.assertIn(
            ".filter(w => !w.querySelector('.im-filemedia'))", js)


    def test_anchor_neighbor_keys_no_index_fallback(self):
        """翻历史后锚点/底部横跳 (2026-12-23 真机复现):
        锚点行 mid 变化 (delta 换 seq) 时旧代码按行序号
        偏移兜底对到靠底行拽回底; 两段渲染各恢复一次
        锚点误差累积。全局共享逻辑, 无成员特判。"""
        import chats_page
        js = chats_page.CHATS_JS
        # 锚点带邻居多键, 找不到保位, 无序号偏移兜底
        self.assertIn("anchorPts", js)
        self.assertIn("[0, 1, -1, 2, -2, 3, -3]", js)
        self.assertNotIn("anchorIdx + Math.max(0", js)
        self.assertNotIn("oldRowCount", js)
        # 旧渲染迟到媒体回调作废
        self.assertIn("CHAT_RENDER_GEN", js)
        self.assertIn("renderGen !== CHAT_RENDER_GEN", js)
        # 同会话刷新保留旧段且只渲染一次
        self.assertIn("function applyDetailKeepOlder", js)
        self.assertIn("applyDetailKeepOlder(wid, sid, d)", js)
        self.assertIn("applyDetailKeepOlder(wid, TARGET, d)", js)
        self.assertIn("olderInfo.older.concat", js)
        # 翻历史后 SSE/轮询不许再以 MSG_OFFSET 守卫跳过刷新
        self.assertNotIn("MSG_OFFSET === 0) applyDetail", js)
        # wid 类型归一, 同会话不误判切会话重置贴底
        self.assertIn(
            "String(CURRENT.worker_id) !== String(wid)", js)


class OptionWidgetTests(unittest.TestCase):
    """官方选项按钮 (owner 2026-12-17): 后台只显文字。"""

    def test_normalize_extracts_options(self):
        ev = {
            "event_name": "message.assistant", "seq": 36615,
            "payload": {
                "content": "要一并处理吗？\n"
                           "[[hatch_widget:widget-2330ef26]]",
                "widgets": [{
                    "kind": "option",
                    "widget_id": "widget-2330ef26",
                    "data": {"button_style": "dotted_lines",
                             "options": ["归档并补齐", "先放着"]},
                }],
            },
        }
        m = pc._normalize_history_event(ev)
        self.assertEqual(m["options"], ["归档并补齐", "先放着"])
        self.assertEqual(m["option_style"], "dotted_lines")

    def test_frontend_renders_clickable_options(self):
        import chats_page
        js, css = chats_page.CHATS_JS, chats_page.CHATS_CSS
        self.assertIn("im-optbtn", css)
        self.assertIn("data-opt", js)
        self.assertIn("closest('[data-opt]')", js)
        self.assertIn("_pickedOption", js)


class PanelSessionBindingTests(unittest.TestCase):
    """面板串会话 (owner 2026-12-17): 切成员/会话异步不串。"""

    def test_panel_context_and_cache_keys(self):
        import chats_page
        js = chats_page.CHATS_JS
        self.assertIn("musehub-panel-cache-v2", js)
        self.assertNotIn("musehub-panel-cache-v1", js)
        self.assertIn("let PANEL_CTX = null", js)
        self.assertIn("function drawerStill(tab, wid, ctx)", js)
        self.assertIn("PANEL_CTX === ctx", js)
        # 动态 tab 已删 (owner 2026-12-18), 默认顺延定时
        self.assertIn("let DRAWER_TAB = 'scheduled';", js)
        self.assertNotIn("renderDrawerActivity", js)
        self.assertNotIn("activityMessages", js)
        self.assertNotIn('data-dtab="activity"',
                         chats_page.CHATS_BODY)
        self.assertIn('data-dtab="scheduled"',
                      chats_page.CHATS_BODY)
        self.assertIn("clearDrawerCounts();", js)
        # 动作绑定发起时成员, 不读切换后的 CURRENT
        self.assertIn("worker_id: wid, page:", js)
        self.assertIn("encodeURIComponent(wid) + '/' +", js)
        self.assertIn("directFileUrl(lookup, wid)", js)
        self.assertNotIn("exact[0]", js.split(
            "function paintDrawerFiles")[1].split(
            "function renderDrawerMemory")[0])
        self.assertNotIn("当前会话暂无动态", js)

    def test_panel_files_cache_first_background_refresh(self):
        """文件面板 504 (owner 2026-12-17): 聚合不进请求路径,
        落盘缓存先显 + 后台单飞 + 前端轮询到齐。"""
        import chats_page
        js = chats_page.CHATS_JS
        self.assertIn("function pollDrawerFiles(ctx, st, entry", js)
        self.assertIn("refreshing: !!d.refreshing", js)
        self.assertIn("工作区文件后台刷新中", js)
        self.assertNotIn("timeout_ms:90000", js.split(
            "async function fetchDrawerFilesView")[1].split(
            "let DRAWER_FILE_POLL")[0])
        src = open(os.path.join(
            os.path.dirname(__file__), "..", "fleet_extras.py"),
            encoding="utf-8").read()
        self.assertIn("panel-files-cache.json", src)
        self.assertIn("def _workspace_files_fetch(wid, label):", src)
        self.assertIn("_panel_refreshing.add(wid)", src)
        route = src.split('"/admin/api/panel-files"')[1].split(
            "# ---------- 原生产物")[0]
        self.assertNotIn("_workspace_files_fetch(", route)
        self.assertIn('"refreshing": refreshing', route)

    def test_avatar_alpha_activity_and_cache_markers(self):
        import chats_page
        js = chats_page.CHATS_JS
        self.assertIn("musehub-detail-cache-v1", js)
        self.assertIn("musehub-media-thumb-v1", js)
        self.assertIn("&thumb=1", js)
        self.assertIn("mh-activity", js)
        self.assertIn("panelFilesView(wid, st)", js)
        self.assertIn("entry.wid !== ctx.wid", js)
        shell = open(os.path.join(
            os.path.dirname(__file__), "..", "admin_shell.py"),
            encoding="utf-8").read()
        self.assertIn("alpha-activity1", shell)
        self.assertIn(".mh-avatar[data-avatar-wid]", shell)
        self.assertNotIn("background:#fff", shell.split(
            "function motionAvatarHtml")[1].split(
            "function setHtmlPreserving")[0])
        proto = open(os.path.join(
            os.path.dirname(__file__), "..", "proto_sidecar.py"),
            encoding="utf-8").read()
        self.assertIn('("alpha", "light", "dark")', proto)
        self.assertIn("AVATAR_ACTIVITY", proto)


class ChatUploadOrphanTest(PrivateChatTestBase):
    """未发送附件孤儿清理: 登记/发送销账/过期删除 (2026-12-17)。"""

    def test_pending_lifecycle_and_expiry(self):
        dest = os.path.join(self.tmp.name, "deliveries")
        pending = os.path.join(self.tmp.name, "pending.json")
        ref = pc.save_chat_upload(
            "88", "88号技师", "a.png", [b"img"],
            deliveries_dir=dest, pending_file=pending)
        rows = pc._load_chat_upload_pending(pending)
        self.assertEqual([r["stored_name"] for r in rows],
                         [ref["stored_name"]])
        # 未过期不删
        self.assertEqual(pc.cleanup_expired_chat_uploads(
            dest, pending), 0)
        self.assertTrue(os.path.isfile(
            os.path.join(dest, ref["rel_path"])))
        # 过期删文件+销账
        import time as _t
        self.assertEqual(pc.cleanup_expired_chat_uploads(
            dest, pending, now=_t.time() + 25 * 3600), 1)
        self.assertFalse(os.path.exists(
            os.path.join(dest, ref["rel_path"])))
        self.assertEqual(pc._load_chat_upload_pending(pending), [])

    def test_send_success_clears_pending(self):
        dest = os.path.join(self.tmp.name, "deliveries")
        pending = os.path.join(self.tmp.name, "pending.json")
        ref = pc.save_chat_upload(
            "88", "88号技师", "b.png", [b"img"],
            deliveries_dir=dest, pending_file=pending)
        os.environ[pc.ENV_CHAT_UPLOAD_PENDING_FILE] = pending
        try:
            r = pc.send_private(
                "88", "看图", dispatch_fn=self.dispatch,
                idempotency_key="orphan-1", path=self.path,
                attachments=[ref],
                ctx={"deliveries_dir": dest})
        finally:
            os.environ.pop(pc.ENV_CHAT_UPLOAD_PENDING_FILE, None)
        self.assertTrue(r["ok"])
        self.assertEqual(pc._load_chat_upload_pending(pending), [])
        # 已发送文件不被过期清理误删 (登记已销)
        import time as _t
        self.assertEqual(pc.cleanup_expired_chat_uploads(
            dest, pending, now=_t.time() + 25 * 3600), 0)
        self.assertTrue(os.path.isfile(
            os.path.join(dest, ref["rel_path"])))


class DesktopChatEntryTests(unittest.TestCase):
    """桌面直达对话: 总览直达/恢复上次/返回列表。"""

    def test_entry_intent_markers(self):
        import chats_page
        js = chats_page.CHATS_JS
        load = js.split("async function loadAll")[1].split(
            "async function doSend")[0]
        self.assertIn("CHAT_ENTRY_PENDING", load)
        self.assertIn("let entryIntent", load)
        self.assertIn("hasWorker(qWorker0)", load)
        self.assertIn("validLast", load)
        self.assertIn("const locate = entryIntent && !!pick", load)
        self.assertIn("'/admin/chats?list=1'", js)
        # 总览显式主会话不能误带上次旁聊 sid
        self.assertIn("qWorker0 ? (params0.get('session') || '')",
                      load)


class VoiceBarTest(unittest.TestCase):
    """语音条可点播（2026-12-18 点不了）: audio 不嵌 button,
    播放/暂停图标+进度拖动+时长, 失败明示。"""

    def test_private_voicebar(self):
        import chats_page
        js, css = chats_page.CHATS_JS, chats_page.CHATS_CSS
        self.assertIn('data-voice-play', js)
        self.assertIn('voice-prog', js)
        self.assertIn('voice-time', js)
        self.assertIn('syncVoiceBar', js)
        self.assertIn('语音播放失败', js)
        self.assertNotIn("audio.play().catch(() => {})", js)
        # audio 不再嵌在 button 里
        media = js.split("function mediaCardHtml")[1].split(
            "async function enrichFileCards")[0]
        self.assertNotIn('<button type="button" \' +\n'
                         '    \'class="im-voicebar"', media)
        self.assertIn('.im-voicebar .voice-prog', css)
        self.assertIn("voice-\\d+s", js)  # voice-*.webm 认音频

@unittest.skipUnless(HAS_FASTAPI, "fastapi unavailable")
class MediaDownloadTest(PrivateChatTestBase):
    """语音/图片/视频下载 (老板 2026-12-18 无法下载): download=1
    attachment+中文文件名, 预览 inline, 无鉴权 401; 前端媒体/
    灯箱/长按菜单都有下载入口。合成文件用后删。"""

    def test_download_disposition_and_auth(self):
        app = FastAPI()

        def check_session(authorization):
            if authorization != "Bearer good-token":
                raise HTTPException(status_code=401, detail="bad")
            return "good-token"

        deliveries = os.path.join(self.tmp.name, "deliveries")
        os.makedirs(os.path.join(deliveries, "88号技师"))
        for name in ("语音测试.mp3", "图片测试.png", "视频测试.mp4"):
            with open(os.path.join(deliveries, "88号技师", name),
                      "wb") as fh:
                fh.write(b"synthetic-" + name.encode())
        pc.register_private_chat_admin(app, self.ctx(
            check_session=check_session,
            deliveries_dir=deliveries,
            render_shell=admin_shell.render_shell))
        client = TestClient(app)
        auth = {"Authorization": "Bearer good-token"}
        for name in ("语音测试.mp3", "图片测试.png", "视频测试.mp4"):
            r = client.get("/admin/api/chats/88/file",
                           params={"name": name, "download": 1},
                           headers=auth)
            self.assertEqual(r.status_code, 200, name)
            cd = r.headers.get("content-disposition", "")
            self.assertTrue(cd.startswith("attachment"), cd)
            self.assertIn("filename*=utf-8''", cd.lower())
            r2 = client.get("/admin/api/chats/88/file",
                            params={"name": name}, headers=auth)
            self.assertEqual(
                r2.headers.get("content-disposition"), "inline")
            r3 = client.get("/admin/api/chats/88/file",
                            params={"name": name, "download": 1})
            self.assertEqual(r3.status_code, 401)

    def test_frontend_download_entries(self):
        import chats_page
        js = chats_page.CHATS_JS
        self.assertIn("data-media-download", js)
        self.assertIn("data-lb-download", js)
        self.assertIn('data-act="download"', js)
        self.assertIn("window.mhDownload", js)
        shell = admin_shell._COMMON_JS
        self.assertIn("window.mhDownload", shell)
        self.assertIn("mh-lb-dl", shell)


class ChatPrefRemoveTest(PrivateChatTestBase):
    """remove_chat_pref 清会话偏好残留 (含旧群 key)。"""

    def test_remove_chat_pref_group_aliases(self):
        prefs_file = os.path.join(self.tmp.name, "prefs.json")
        ctx = {"chat_prefs_file": prefs_file}
        pc.update_chat_pref("group:g1", pinned=True, muted=True,
                            read_at=123.0, ctx=ctx)
        pc.update_chat_pref("88", pinned=True, ctx=ctx)
        pc.update_chat_order(["g:g1", "w:88"], ctx=ctx)
        prefs = pc.remove_chat_pref("g:g1", ctx=ctx)
        for field in ("pinned", "muted", "read_at"):
            self.assertNotIn("group:g1", prefs[field])
            self.assertNotIn("g:g1", prefs[field])
        self.assertEqual(prefs["order"], ["w:88"])
        self.assertIn("88", prefs["pinned"])  # 其它会话不动
        prefs = pc.remove_chat_pref("88", ctx=ctx)
        self.assertNotIn("88", prefs["pinned"])
        self.assertEqual(prefs["order"], [])
        with self.assertRaises(ValueError):
            pc.remove_chat_pref("g:../x", ctx=ctx)

class ChatEventHubReconnectTest(unittest.TestCase):
    """订阅通道: ready 语义/退避/正常到期/脱敏/建连限流。"""

    def _run_once(self, subscribe_raw, wid="88"):
        import queue as _queue
        import types
        from unittest import mock
        hub = pc._ChatEventHub({"fetch_cookies": lambda w: {}})
        q = _queue.Queue()
        # keepalive 已过期 + 无客户端: 一轮后即退出, 不真睡退避。
        ent = {"clients": {q}, "gw": None,
               "catchup_sids": set(), "keepalive_until": 0.0}
        order = []

        class Gw:
            def subscribe_raw(self, *a, **kw):
                order.append(("subscribe", kw))
                return subscribe_raw(kw.get("on_record"))

        class Sess:
            err = None
            gw = Gw()

            def __enter__(self):
                order.append(("gateway", q.empty()))
                return self

            def __exit__(self, *exc):
                return False

        fake = types.SimpleNamespace(
            gateway_session=lambda *a, **kw: Sess())
        hub._wait_reconnect = lambda e, d: False  # 只跑一轮
        with mock.patch.dict(sys.modules,
                             {"proto_sidecar": fake}):
            hub._run(wid, ent)
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        return hub, ent, events, order

    def test_ready_only_when_subscribe_starts(self):
        seen = {}

        def subscribe_raw(on_record):
            raise TimeoutError("idle timeout https://x.invalid/s")

        _hub, ent, events, order = self._run_once(subscribe_raw)
        self.assertEqual([o[0] for o in order],
                         ["gateway", "subscribe"])
        self.assertTrue(order[0][1])  # gateway 构造时未假报 ready
        self.assertEqual(order[1][1]["idle_timeout"], 600)
        ready = [e for e in events
                 if e.get("event") == "stream.ready"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["phase"], "subscribe_started")
        # 正常 idle 到期不记失败: 无 stream.error, 退避重置。
        self.assertNotIn("stream.error",
                         [e.get("event") for e in events])
        self.assertTrue(ent["normal_expiry"])
        self.assertEqual(ent["backoff_s"],
                         pc._ChatEventHub.BASE_BACKOFF_S)
        seen["ok"] = True
        self.assertTrue(seen["ok"])

    def test_failure_backoff_not_reset_by_gateway(self):
        def subscribe_raw(on_record):
            raise RuntimeError(
                "boom https://push.invalid/secret-token")

        with self.assertLogs("musehub.private_chat",
                             level="WARNING") as logs:
            _hub, ent, events, _order = self._run_once(
                subscribe_raw)
        joined = "\n".join(logs.output)
        self.assertNotIn("secret-token", joined)
        self.assertNotIn("push.invalid", joined)
        errors = [e for e in events
                  if e.get("event") == "stream.error"]
        self.assertEqual(errors[0]["detail"], "RuntimeError")
        # gateway 构造成功不重置: 退避进下一档。
        self.assertGreater(ent["backoff_s"],
                           pc._ChatEventHub.BASE_BACKOFF_S)
        self.assertFalse(ent["stable"])

    def test_stable_after_record_resets_backoff(self):
        def subscribe_raw(on_record):
            on_record(json.dumps(
                {"event": "delta.text",
                 "payload": {"text": "hi"}}))
            raise RuntimeError("dropped")

        _hub, ent, _events, _order = self._run_once(subscribe_raw)
        self.assertTrue(ent["stable"])
        self.assertEqual(ent["backoff_s"],
                         pc._ChatEventHub.BASE_BACKOFF_S)

    def test_backoff_jitter_and_connect_limit(self):
        hub = pc._ChatEventHub({})
        delays = {pc._ChatEventHub._backoff_delay(w, 40)
                  for w in ("88", "1", "2", "3", "4", "5")}
        self.assertGreater(len(delays), 1)  # 成员间错开
        self.assertTrue(all(30 <= d <= 50 for d in delays))
        self.assertEqual(
            pc._ChatEventHub._backoff_delay("88", 40),
            pc._ChatEventHub._backoff_delay("88", 40))
        # 建连名额占满时, 已过期 ent 不阻塞等名额。
        for _ in range(pc._ChatEventHub.CONNECT_LIMIT):
            self.assertTrue(hub._connect_sem.acquire(
                blocking=False))
        ent = {"clients": set(), "keepalive_until": 0.0}
        self.assertFalse(hub._acquire_connect(ent))
