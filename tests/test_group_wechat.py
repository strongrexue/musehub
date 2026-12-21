#!/usr/bin/env python3
"""群聊 + 微信式聊天 + 手机只聊天入口回归。"""
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import group_chat  # noqa: E402
import private_chat  # noqa: E402


MEMBERS = {
    "leader": {"label": "领队", "role": "leader",
               "dispatch_enabled": False},
    "1": {"label": "1号技师", "role": "worker",
          "dispatch_enabled": True},
    "2": {"label": "2号技师", "role": "worker",
          "dispatch_enabled": True},
    "acc": {"label": "仅账号成员", "role": "account",
            "dispatch_enabled": False},
}


class GroupChatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MUSEHUB_GROUP_CHAT_FILE"] = os.path.join(
            self.tmp.name, "group-chats.json")
        os.environ["MUSEHUB_CHAT_PREFS_FILE"] = os.path.join(
            self.tmp.name, "chat-prefs.json")
        os.environ["MUSEHUB_GROUP_FOLLOWUP_POLL_S"] = "0.05"
        os.environ["MUSEHUB_GROUP_FOLLOWUP_TIMEOUT_S"] = "5"
        os.environ["MUSEHUB_GROUP_FOLLOWUP_RESUME"] = "0"
        self.history_items = []
        self.member_files = {}
        self.send_reply = None
        self.created = []
        self.archived = []
        self.sent = []
        self.dispatched = []
        self.create_failures = {}

        def create(wid, title):
            self.created.append((wid, title))
            if self.create_failures.get(wid, 0) > 0:
                self.create_failures[wid] -= 1
                return {"ok": False, "status": "pre_send_error",
                        "fallback_reason":
                            "pre_send_error: SSL handshake timed out"}
            return {"ok": True, "session_id": f"sess-{wid}"}

        def archive(wid, sid):
            self.archived.append((wid, sid))
            return {"ok": True}

        def send(wid, message, session_id):
            self.sent.append((wid, message, session_id))
            if self.send_reply is not None:
                return dict(self.send_reply)
            return {"ok": True, "reply_text": f"{wid} 群回复"}

        def history(wid, sync=True, session_id=None):
            return {"messages": list(self.history_items)}

        def fetch_file(wid, rel_path):
            return self.member_files.get(rel_path)

        def dispatch(wid, message, contract, idem):
            self.dispatched.append((wid, message, contract, idem))
            return {"ok": True}

        app = FastAPI()
        self.group_api = group_chat.register_group_chat_admin(app, {
            "check_session": lambda auth: None,
            "get_members": lambda: MEMBERS,
            "render_shell": lambda a, t, b, j="": b + j,
            "create_session_fn": create,
            "archive_session_fn": archive,
            "group_send_fn": send,
            "history_fn": history,
            "fetch_member_file_fn": fetch_file,
            "dispatch_task_fn": dispatch,
            "deliveries_dir": self.tmp.name,
        })
        self.client = TestClient(app)

    def tearDown(self):
        self.tmp.cleanup()

    def wait_for(self, fn, timeout=3):
        end = time.time() + timeout
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.05)
        return fn()

    def make_group(self):
        r = self.client.post("/admin/api/groups", json={
            "title": "测试群", "member_ids": ["1", "acc"]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["group"]["id"]

    def test_create_opens_dedicated_side_chats(self):
        gid = self.make_group()
        self.assertTrue(self.wait_for(
            lambda: len(self.created) == 2))
        self.assertEqual({w for w, _ in self.created}, {"1", "acc"})
        self.assertTrue(all("群聊：测试群" == t
                            for _, t in self.created))
        groups = self.client.get("/admin/api/groups").json()["groups"]
        g = groups[0]
        self.assertEqual(g["id"], gid)
        self.assertEqual(
            g["sessions"]["1"]["session_id"], "sess-1")

    def test_mention_shared_context_and_reply(self):
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.client.post(f"/admin/api/groups/{gid}/conclusions",
                         json={"text": "先做 A", "status": "done"})
        r = self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 看一下", "mentions": ["1"]})
        self.assertEqual(r.json()["mentions"], ["1"])
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        wid, prompt, sid = self.sent[0]
        self.assertEqual((wid, sid), ("1", "sess-1"))
        self.assertIn("共享上下文", prompt)
        self.assertIn("先做 A", prompt)
        self.assertIn("你已直通群聊", prompt)
        self.assertIn("不要让老板或领队复述", prompt)
        self.assertTrue(self.wait_for(lambda: any(
            m["kind"] == "member" and "群回复" in m["text"]
            for m in self.client.get("/admin/api/groups")
            .json()["groups"][0]["messages"])))

    def test_option_widget_reply_stores_buttons_not_token(self):
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.send_reply = {
            "ok": True,
            "reply_text": "请老板确认。\n"
                          "[[hatch_widget:widget-new]]",
            "reply_options": ["确认开始", "先暂停"],
            "reply_option_style": "dotted_lines",
        }
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 给确认卡", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            m.get("options") == ["确认开始", "先暂停"]
            for m in self._group_msgs(gid))))
        msg = [m for m in self._group_msgs(gid)
               if m.get("options")][0]
        self.assertEqual(msg["text"], "请老板确认。")
        self.assertNotIn("hatch_widget", msg["text"])
        self.assertEqual(msg["widget_ids"], ["widget-new"])

    def test_legacy_option_widget_backfilled_from_history(self):
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        path = os.environ["MUSEHUB_GROUP_CHAT_FILE"]
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        group = [g for g in data["groups"]
                 if g["id"] == gid][0]
        group["messages"].append({
            "id": "legacy-card", "kind": "member",
            "worker_id": "1", "label": "1号技师",
            "text": "旧确认卡\n[[hatch_widget:widget-old]]",
            "at": "2026-12-21T01:00:00+00:00",
            "ts": time.time(), "mentions": [], "quote": None,
            "attachments": [], "status": None,
        })
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        item = self._hist(
            99, "worker",
            "旧确认卡\n[[hatch_widget:widget-old]]")
        item["options"] = ["按这个细节重做", "先暂停"]
        item["option_style"] = "dotted_lines"
        self.history_items = [item]
        # 第一次 GET 只剥 token 并异步回填, 轮询后有按钮。
        first = [m for m in self._group_msgs(gid)
                 if m["id"] == "legacy-card"][0]
        self.assertNotIn("hatch_widget", first["text"])
        self.assertTrue(self.wait_for(lambda: any(
            m["id"] == "legacy-card"
            and m.get("options") == ["按这个细节重做", "先暂停"]
            for m in self._group_msgs(gid))))

    def test_async_option_card_after_normal_reply_syncs(self):
        # 全员: 直达先回普通文本, 选项卡随后单独发在专用
        # 旁聊, watcher 必须把卡同步进群 (领队同口径)。
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.send_reply = {"ok": True,
                           "reply_text": "验收完了，请确认。"}
        self.history_items = [
            self._hist(10, "owner", "群聊「测试群」增量：@1号"),
            self._hist(11, "worker", "验收完了，请确认。"),
        ]
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 验收", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            "验收完了" in m["text"]
            for m in self._group_msgs(gid))))
        card = self._hist(
            12, "worker",
            "按哪版走？\n[[hatch_widget:widget-late]]")
        card["options"] = ["按A版", "按B版"]
        card["complete"] = True
        self.history_items.append(card)
        self.assertTrue(self.wait_for(lambda: any(
            m.get("options") == ["按A版", "按B版"]
            for m in self._group_msgs(gid)), timeout=5))

    def test_missing_option_card_rescued_by_scan(self):
        # 卡只在专用旁聊、群里整条没有: 群列表扫描补入群。
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.send_reply = {"ok": True,
                           "reply_text": "先汇报一句。"}
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 汇报", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            "先汇报" in m["text"]
            for m in self._group_msgs(gid))))
        card = self._hist(
            20, "worker",
            "选哪个？\n[[hatch_widget:widget-missing]]")
        card["options"] = ["选甲", "选乙"]
        card["complete"] = True
        self.history_items = [card]
        self.assertTrue(self.wait_for(lambda: any(
            m.get("options") == ["选甲", "选乙"]
            for m in self._group_msgs(gid)), timeout=25))

    def test_private_option_choice_mirrored_to_group(self):
        # 老板在私聊点了卡: 选择镜像回群, 不与群脱节。
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.send_reply = {
            "ok": True,
            "reply_text": "请确认。\n"
                          "[[hatch_widget:widget-pick]]",
            "reply_options": ["确认开始", "先暂停"],
        }
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 给卡", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            m.get("options") == ["确认开始", "先暂停"]
            for m in self._group_msgs(gid))))
        self.assertTrue(
            self.group_api["mirror_private_option_choice"](
                "1", "sess-1", "确认开始"))
        self.assertTrue(self.wait_for(lambda: any(
            m["kind"] == "owner"
            and m["text"] == "确认开始"
            for m in self._group_msgs(gid)), timeout=5))

    def test_incremental_injection(self):
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 第一次", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        first = self.sent[0][1]
        self.assertIn("群成员", first)
        self.assertIn("共享上下文", first)
        # 不 @ 只沉淀, 无人回复
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "沉淀暗号青柠汽水"})
        time.sleep(0.2)
        self.assertEqual(len(self.sent), 1)
        # 第二次 @: 增量带沉淀内容, 不重复全量模板且更短
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 暗号是什么", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 2))
        second = self.sent[1][1]
        self.assertIn("青柠汽水", second)
        self.assertIn("增量", second)
        self.assertNotIn("共享上下文 · 最近群聊", second)
        self.assertLess(len(second), len(first))
        # 每轮自动带当前状态快照, 结论不用手动复述
        self.client.post(f"/admin/api/groups/{gid}/conclusions",
                         json={"text": "新结论 B", "status": "todo"})
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 第三次", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 3))
        self.assertIn("共享结论", self.sent[2][1])
        self.assertIn("新结论 B", self.sent[2][1])
        # 成员名单也在每轮状态快照里
        self.client.post(f"/admin/api/groups/{gid}/members",
                         json={"add": ["leader"]})
        self.wait_for(lambda: any(
            w == "leader" for w, _ in self.created))
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 第四次", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 4))
        self.assertIn("群成员：", self.sent[3][1])
        self.assertIn("领队", self.sent[3][1])
        self.assertTrue(self.wait_for(lambda: sum(
            1 for m in self.client.get("/admin/api/groups")
            .json()["groups"][0]["messages"]
            if m["kind"] == "member") >= 4))

    def test_create_failure_retry_and_error_detail(self):
        # 瞬时失败自动重试成功
        self.create_failures["1"] = 1
        gid = self.make_group()
        self.assertTrue(self.wait_for(lambda: (
            self.client.get("/admin/api/groups").json()
            ["groups"][0]["sessions"].get("1", {})
            .get("status") == "ready"), timeout=8))
        # 持续失败: 状态 failed 带真因, 重试接口可再开通
        self.create_failures["2"] = 99
        r = self.client.post("/admin/api/groups", json={
            "title": "失败群", "member_ids": ["2"]})
        gid2 = r.json()["group"]["id"]
        self.assertTrue(self.wait_for(lambda: (
            [g for g in self.client.get("/admin/api/groups")
             .json()["groups"] if g["id"] == gid2][0]
            ["sessions"].get("2", {}).get("status") == "failed"),
            timeout=15))
        sess = [g for g in self.client.get("/admin/api/groups")
                .json()["groups"] if g["id"] == gid2][0][
                    "sessions"]["2"]
        self.assertIn("SSL", sess["error"])
        self.create_failures["2"] = 0
        r = self.client.post(
            f"/admin/api/groups/{gid2}/sessions/2/retry", json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.wait_for(lambda: (
            [g for g in self.client.get("/admin/api/groups")
             .json()["groups"] if g["id"] == gid2][0]
            ["sessions"].get("2", {}).get("status") == "ready"),
            timeout=8))

    def test_no_mention_no_trigger(self):
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.client.post(f"/admin/api/groups/{gid}/send",
                         json={"text": "只沉淀上下文"})
        time.sleep(0.2)
        self.assertEqual(self.sent, [])

    def test_remove_archives_rejoin_restores(self):
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.client.post(f"/admin/api/groups/{gid}/members",
                         json={"remove": ["acc"]})
        self.assertTrue(self.wait_for(
            lambda: ("acc", "sess-acc") in self.archived))
        self.client.post(f"/admin/api/groups/{gid}/members",
                         json={"add": ["acc"]})
        g = self.client.get("/admin/api/groups").json()["groups"][0]
        self.assertIn("acc", g["member_ids"])
        self.assertFalse(g["sessions"]["acc"]["archived"])

    def test_dispatch_only_enrolled_with_contract(self):
        gid = self.make_group()
        r = self.client.post(f"/admin/api/groups/{gid}/dispatch",
                             json={"worker_ids": ["acc"],
                                   "text": "做事"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/admin/api/groups/{gid}/dispatch",
                             json={"worker_ids": ["1"],
                                   "text": "做事",
                                   "expected_output": "文件",
                                   "acceptance": "能打开"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        wid, message, contract, idem = self.dispatched[0]
        self.assertEqual(wid, "1")
        self.assertIn("转派单", message)
        self.assertEqual(contract["expected_output"], "文件")
        self.assertTrue(idem.startswith("group-"))

    def _hist(self, seq, kind, text, atts=None, age=0):
        from datetime import datetime, timezone, timedelta
        at = (datetime.now(timezone.utc)
              - timedelta(seconds=age)).isoformat()
        return {"seq": seq, "kind": kind, "text": text,
                "at": at, "attachments": atts or []}

    def _group_msgs(self, gid):
        groups = self.client.get("/admin/api/groups") \
            .json()["groups"]
        return [g for g in groups if g["id"] == gid][0][
            "messages"]

    def test_async_followup_syncs_video_presentation(self):
        # 先回「生成中」, 成品视频后续附在旁聊: watcher 同步
        # 进群, 呈现项 (标题≠文件名) 与正式稿合并成一条。
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.send_reply = {"ok": True,
                           "reply_text": "正在生成，好了直接发群里。"}
        self.history_items = [
            self._hist(10, "owner", "群聊「测试群」增量：@1号"),
            self._hist(11, "worker", "正在生成，好了直接发群里。"),
        ]
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 生成一段视频", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            "正在生成" in m["text"]
            for m in self._group_msgs(gid))))
        rel = "workspace/video-projects/x/dance.mp4"
        self.member_files[rel] = b"fake-mp4-bytes"
        self.history_items += [
            self._hist(12, "worker", "这段好了，30 秒。"),
            self._hist(13, "worker", "跳舞视频", atts=[
                {"name": "dance.mp4", "rel_path": rel}]),
        ]
        self.assertTrue(self.wait_for(lambda: any(
            m["kind"] == "member" and m.get("attachments")
            for m in self._group_msgs(gid)), timeout=5))
        msgs = [m for m in self._group_msgs(gid)
                if m.get("attachments")]
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], "这段好了，30 秒。")
        att = msgs[0]["attachments"][0]
        self.assertEqual(att["kind"], "video")
        self.assertTrue(att["stored_name"].endswith("dance.mp4"))
        path = os.path.join(self.tmp.name, "群聊", "测试群",
                            att["stored_name"])
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"fake-mp4-bytes")

    def test_async_followup_all_attachment_types(self):
        # 图片/音频/文档/表格/压缩包/文本同理: 异步后附同步
        # 进群, kind 正确 (媒体内联、文档文件卡), 不重复。
        import proto_sidecar
        for name in ("a.docx", "b.xlsx", "c.pptx", "d.csv"):
            rel = f"workspace/docs/{name}"
            ev = {"event_name": "message.assistant",
                  "payload": {"status": "completed",
                              "display_text": "好了",
                              "fallback_text":
                                  f"[x](sandbox://{rel})"}}
            atts = proto_sidecar._reply_event_attachments(ev)
            self.assertEqual([a["rel_path"] for a in atts],
                             [rel], name)
            marks = private_chat._marker_attachments(
                f"sandbox://{rel}")
            self.assertEqual([a["rel_path"] for a in marks],
                             [rel], name)
        cases = [("pic.png", "image"), ("song.mp3", "audio"),
                 ("doc.pdf", "file"), ("doc.docx", "file"),
                 ("sheet.xlsx", "file"), ("pack.zip", "file"),
                 ("note.md", "file")]
        seq = 100
        for name, kind in cases:
            with self.subTest(name=name):
                gid = self.make_group()
                self.wait_for(lambda: len(self.created) >= 2)
                interim = f"正在生成{name}，好了直接发群里。"
                self.send_reply = {"ok": True,
                                   "reply_text": interim}
                self.history_items = [
                    self._hist(seq, "owner",
                               "群聊「测试群」增量：@1号"),
                    self._hist(seq + 1, "worker", interim),
                ]
                self.client.post(
                    f"/admin/api/groups/{gid}/send", json={
                        "text": f"@1号技师 生成文件{name}",
                        "mentions": ["1"]})
                self.assertTrue(self.wait_for(lambda: any(
                    interim in m["text"]
                    for m in self._group_msgs(gid))))
                rel = f"workspace/out/{name}"
                self.member_files[rel] = b"data-" + name.encode()
                self.history_items += [
                    self._hist(seq + 2, "worker",
                               f"{name}好了。", atts=[
                                   {"name": name,
                                    "rel_path": rel}]),
                ]
                self.assertTrue(self.wait_for(lambda: any(
                    m.get("attachments")
                    for m in self._group_msgs(gid)), timeout=5))
                msgs = [m for m in self._group_msgs(gid)
                        if m.get("attachments")]
                self.assertEqual(len(msgs), 1)
                self.assertEqual(
                    msgs[0]["attachments"][0]["kind"], kind)
                self.assertTrue(
                    msgs[0]["attachments"][0]["stored_name"])
                seq += 10

    def test_multi_attachment_trickle_rescued_by_watcher(self):
        # 直达只带 part01, part02-05 后续逐个呈现: 已落
        # 附件也要挂 watcher 救援, 全部落盘无重复卡
        # (2026-12-21 一条消息多附件只落第一个)。
        os.environ["MUSEHUB_GROUP_FOLLOWUP_QUIET_S"] = "2"
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        for i in range(1, 6):
            self.member_files[f"workspace/out/part{i:02d}.zip"] = \
                f"synthetic-{i}".encode() * 20
        self.send_reply = {
            "ok": True, "reply_text": "分卷都附上了，请查收。",
            "reply_attachments": [{
                "name": "part01.zip",
                "rel_path": "workspace/out/part01.zip"}]}
        self.history_items = [
            self._hist(10, "owner", "群聊「测试群」增量：@1号"),
            self._hist(11, "worker", "分卷都附上了，请查收。"),
        ]
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 把分卷文件附回群里",
            "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            a["name"] == "part01.zip"
            for m in self._group_msgs(gid)
            for a in m.get("attachments") or [])))
        seq = 12
        for batch in ((2, 3), (4, 5)):
            time.sleep(0.4)
            for i in batch:
                item = self._hist(
                    seq, "worker", f"part{i:02d}.zip", atts=[{
                        "name": f"part{i:02d}.zip",
                        "rel_path":
                            f"workspace/out/part{i:02d}.zip"}])
                item["complete"] = True
                self.history_items.append(item)
                seq += 1

        def all_atts():
            return [a for m in self._group_msgs(gid)
                    for a in m.get("attachments") or []]
        self.assertTrue(self.wait_for(
            lambda: len({a["name"] for a in all_atts()}) >= 5,
            timeout=8))
        atts = all_atts()
        self.assertEqual(len(atts), 5)  # 无重复卡
        for a in atts:
            self.assertTrue(a.get("stored_name"), a)
            found = None
            for dirpath, _dirs, fns in os.walk(self.tmp.name):
                if a["stored_name"] in fns:
                    found = os.path.join(dirpath,
                                         a["stored_name"])
            self.assertIsNotNone(found, a)
            with open(found, "rb") as fh:
                self.assertEqual(
                    fh.read(), self.member_files[a["rel_path"]])

    def test_followup_stops_at_direct_owner_message(self):
        # 老板直聊专用旁聊后的回复不是群回复, 不串进群。
        gid = self.make_group()
        self.wait_for(lambda: len(self.created) == 2)
        self.send_reply = {"ok": True,
                           "reply_text": "正在生成，好了直接发群里。"}
        self.history_items = [
            self._hist(20, "owner", "群聊「测试群」增量：@1号"),
            self._hist(21, "worker", "正在生成，好了直接发群里。"),
            self._hist(22, "owner", "好像没有到群聊"),
            self._hist(23, "worker", "直聊回复。", atts=[
                {"name": "x.mp4",
                 "rel_path": "workspace/x.mp4"}]),
        ]
        self.member_files["workspace/x.mp4"] = b"x"
        self.client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "@1号技师 生成视频", "mentions": ["1"]})
        self.assertTrue(self.wait_for(lambda: any(
            "正在生成" in m["text"]
            for m in self._group_msgs(gid))))
        time.sleep(0.6)
        self.assertFalse(any(
            "直聊回复" in m["text"]
            for m in self._group_msgs(gid)))

    def test_group_page_wechat_gestures(self):
        # 旧群聊页整删; 群功能原生在私聊页
        r = self.client.get("/admin/groups")
        self.assertEqual(r.status_code, 404)
        import chats_page
        r_text = chats_page.CHATS_BODY + chats_page.CHATS_JS
        for needle in ("grp-back", "leaveGroup", "popstate",
                       "共享上下文",
                       "转派单", "@ 成员", "grp-emoji",
                       "已送达", "grpSideClose",
                       "grpSideScrim", "closeSide", "openSide",
                       "fitGroupViewport", "data-session-retry",
                       "重试开通", "开通超时",
                       "grpNewPill", "grp-newpill",
                       "grp-options", "data-gopt",
                       "updateGroupPill", "条新消息",
                       "条消息 ↓", "musehub-last-group",
                       "saveLastGroup", "lastGroupId"):
            self.assertIn(needle, r_text, needle)


class ChatPrefsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MUSEHUB_CHAT_PREFS_FILE"] = os.path.join(
            self.tmp.name, "chat-prefs.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pin_mute_read_persist(self):
        private_chat.update_chat_pref(
            "1", pinned=True, muted=True)
        private_chat.update_chat_pref(
            "group:g1", read_at=123.0)
        prefs = private_chat.chat_prefs()
        self.assertIn("1", prefs["pinned"])
        self.assertIn("1", prefs["muted"])
        self.assertEqual(prefs["read_at"]["group:g1"], 123.0)
        private_chat.update_chat_pref("1", pinned=False)
        self.assertNotIn("1", private_chat.chat_prefs()["pinned"])
        mode = os.stat(os.environ["MUSEHUB_CHAT_PREFS_FILE"]).st_mode
        self.assertEqual(mode & 0o777, 0o600)


class WechatPageTest(unittest.TestCase):
    def test_private_chat_wechat_features(self):
        with open(os.path.join(ROOT, "chats_page.py"),
                  encoding="utf-8") as f:
            src = f.read()
        for needle in ("data-list-menu",
                       "openForward", "setSelectMode", "emojiPanel", "已送达", "已读",
                       "leaveChatView", "popstate",
                       "微信式悬浮头", "quotaCapsule",
                       "im-online-dot", "data-voice-play"):
            self.assertIn(needle, src, needle)
        for needle in ("按住 说话", "上滑取消", "holdBtn",
                       "voiceToggleBtn", "grpVoiceBtn",
                       "im-worker-actions", "data-list-act", "swiped"):
            self.assertNotIn(needle, src, needle)

        for needle in ('data-more="pin"', 'data-more="mute"',
                       'data-more="clear"', "pinMenuItem",
                       "muteMenuItem", "清空聊天记录"):
            self.assertNotIn(needle, src, needle)
        menu = src.split('id="moreMenu"', 1)[1].split('id="switchMenu"', 1)[0]
        order = [menu.index('data-more="%s"' % x) for x in
                 ("member", "email", "ability", "soul",
                  "memory", "works", "export")]
        self.assertEqual(order, sorted(order))

    def test_phone_is_desktop_no_mobile_adaptation(self):
        with open(os.path.join(ROOT, "admin_shell.py"),
                  encoding="utf-8") as f:
            shell = f.read()
        # 桌面等比 viewport 已抽到 pwa.DESKTOP_VIEWPORT,
        # admin_shell 引用注入, 手机仍是桌面端等比缩放。
        self.assertIn("DESKTOP_VIEWPORT", shell)
        with open(os.path.join(ROOT, "pwa.py"),
                  encoding="utf-8") as f:
            pwa = f.read()
        self.assertIn("width=980, viewport-fit=cover", pwa)
        self.assertNotIn("width=device-width", shell)
        self.assertNotIn("width=device-width", pwa)
        self.assertNotIn("MOBILE_CHAT_BOOT_JS", shell)
        self.assertNotIn("from mobile_css", shell)
        self.assertFalse(os.path.exists(os.path.join(ROOT, "mobile_css.py")))
        with open(os.path.join(ROOT, "Dockerfile"),
                  encoding="utf-8") as f:
            docker = f.read()
        self.assertIn("group_chat.py", docker)
        self.assertNotIn("mobile_css.py", docker)

class MentionParseTest(unittest.TestCase):
    """@ 误触回归: @11 不触 1, @88 不触 8 (2026-12-18)。"""

    MEMBERS = {
        "leader": {"label": "领队"},
        "1": {"label": "1号技师"}, "11": {"label": "11号技师"},
        "8": {"label": "8号技师"}, "88": {"label": "88号技师"},
        "7号": {"label": "7号技师", "name": "百合"},
    }
    IDS = list(MEMBERS)

    def parse(self, text, preset=None):
        return group_chat._parse_mentions(
            text, self.IDS, self.MEMBERS, preset=preset)

    def test_11_does_not_trigger_1(self):
        self.assertEqual(self.parse("@11号技师 看看"), ["11"])
        self.assertEqual(self.parse("@11 看看"), ["11"])

    def test_88_does_not_trigger_8(self):
        self.assertEqual(self.parse("@88号技师 看看"), ["88"])
        self.assertEqual(self.parse("@88 看看"), ["88"])

    def test_1_and_8_still_work(self):
        self.assertEqual(self.parse("@1号技师 看看"), ["1"])
        self.assertEqual(self.parse("@1 看看"), ["1"])
        self.assertEqual(self.parse("@1，看看"), ["1"])
        self.assertEqual(self.parse("@8号技师看看"), ["8"])

    def test_owner_copy_case(self):
        # 2026-12-18 宫廷戏原话: 只 @11 不带 1
        text = ("@4号技师 @5号技师 @6号技师 @3号技师 "
                "@11号技师 @7号技师 成果发群里")
        members = dict(self.MEMBERS)
        for w in ("3", "4", "5", "6"):
            members[w] = {"label": f"{w}号技师"}
        got = group_chat._parse_mentions(
            text, list(members), members)
        self.assertEqual(
            set(got), {"3", "4", "5", "6", "11", "7号"})

    def test_all_and_name_and_leader(self):
        self.assertEqual(self.parse("@所有人 开工"), self.IDS)
        self.assertEqual(self.parse("@百合 来一下"), ["7号"])
        self.assertEqual(self.parse("@领队 看一下"), ["leader"])

    def test_no_mention_and_preset(self):
        self.assertEqual(self.parse("大家看看"), [])
        self.assertEqual(
            self.parse("看看", preset=["1", "不存在"]), ["1"])
        self.assertEqual(self.parse("@1x 看看"), [])


class PromptContextTest(unittest.TestCase):
    """成员直通群聊: 自动状态+足量增量+本次优先。"""

    def group(self, n_old=28):
        msgs = [{
            "id": f"m{i}", "kind": "owner", "label": "老板",
            "text": f"旧任务{i}", "ts": 1766000000 + i * 60,
        } for i in range(n_old)]
        msgs.append({
            "id": "cur", "kind": "owner", "label": "老板",
            "text": "@1号技师 新任务", "ts": 1766100000})
        return {"title": "群聊讨论", "member_ids": ["1"],
                "messages": msgs, "conclusions": [],
                "sessions": {"1": {
                    "session_id": "s1",
                    "injected": {"session_id": "s1",
                                 "last_msg_id": "m0",
                                 "members": [["1", "1号技师"]],
                                 "conclusions": []}}}}

    def test_incremental_time_cap_priority(self):
        members = {"1": {"label": "1号技师"}}
        prompt, _wm, full = group_chat._build_prompt(
            self.group(), members, "1", "@1号技师 新任务", "cur")
        self.assertFalse(full)
        # 旧版只带 20 条会丢旧任务1; 直通版足量带增量
        self.assertIn("旧任务1\n", prompt)
        self.assertIn("旧任务27", prompt)
        self.assertIn("你已直通群聊", prompt)
        self.assertRegex(prompt, r"\[\d{2}-\d{2} \d{2}:\d{2}\] ")
        self.assertIn("优先处理本次", prompt)
        self.assertIn("不要续做或", prompt)
        self.assertLess(prompt.index("优先处理本次"),
                        prompt.index("本次群里给你的任务"))

    def test_state_snapshot_for_nonleader(self):
        members = {"1": {"label": "1号技师"},
                   "leader": {"label": "领队",
                              "is_leader": True}}
        g = self.group(n_old=2)
        g["member_ids"] = ["leader", "1"]
        g["commander_project"] = {
            "phase": "executing", "brief": "确认单锚点"}
        g["conclusions"] = [{
            "id": "c1", "status": "done", "text": "结论锚点"}]
        g["messages"][1]["attachments"] = [{
            "name": "素材.mp4", "size": 123,
            "stored_name": "group-x.mp4"}]
        prompt, _wm, _full = group_chat._build_prompt(
            g, members, "1", "继续", "cur")
        for text in ("项目阶段：执行中", "确认单锚点",
                     "结论锚点", "素材.mp4（123字节）",
                     "不要说看不到群聊"):
            self.assertIn(text, prompt)

    def test_full_recent_time_priority(self):
        members = {"1": {"label": "1号技师"}}
        g = self.group()
        g["sessions"] = {}
        prompt, _wm, full = group_chat._build_prompt(
            g, members, "1", "@1号技师 新任务", "cur")
        self.assertTrue(full)
        self.assertRegex(prompt, r"\[\d{2}-\d{2} \d{2}:\d{2}\] ")
        self.assertIn("优先处理本次", prompt)


if __name__ == "__main__":
    unittest.main()
