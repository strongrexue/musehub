#!/usr/bin/env python3
"""群硬清除 / 转派单通道 / 附件对账回归 (2026-12-21 真毛病修复 A)。"""
import hashlib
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

import chats_page  # noqa: E402
import group_chat as gc  # noqa: E402
import private_chat  # noqa: E402

MEMBERS = {
    "leader": {"label": "领队", "dispatch_enabled": False},
    "1": {"label": "1号技师", "dispatch_enabled": True},
    "2": {"label": "2号技师", "dispatch_enabled": True},
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class GroupPurgeReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = os.path.join(self.tmp.name, "groups.json")
        self.deliveries = os.path.join(self.tmp.name, "deliveries")
        self.pending = os.path.join(self.tmp.name, "pending.json")
        for key, value in (
                ("MUSEHUB_GROUP_CHAT_FILE", self.store),
                ("MUSEHUB_CHAT_PREFS_FILE",
                 os.path.join(self.tmp.name, "prefs.json")),
                ("PMO_CHAT_UPLOAD_PENDING_FILE", self.pending),
                ("MUSEHUB_GROUP_FOLLOWUP_RESUME", "0")):
            os.environ[key] = value
            self.addCleanup(os.environ.pop, key, None)
        gc._GROUP_DIR_CACHE.clear()
        self.archived = []
        self.dispatched = []
        self.decoy_dispatched = []
        self.revoked = []
        self.removed_prefs = []
        self.member_files = {}
        self._orig_remove_pref = getattr(
            private_chat, "remove_chat_pref", None)
        private_chat.remove_chat_pref = \
            lambda key: self.removed_prefs.append(key)
        self.addCleanup(self._restore_remove_pref)

    def _restore_remove_pref(self):
        if self._orig_remove_pref is None:
            if hasattr(private_chat, "remove_chat_pref"):
                del private_chat.remove_chat_pref
        else:
            private_chat.remove_chat_pref = \
                self._orig_remove_pref

    def write_groups(self, groups):
        with open(self.store, "w", encoding="utf-8") as fh:
            json.dump({"groups": groups}, fh, ensure_ascii=False)

    def read_groups(self):
        with open(self.store, encoding="utf-8") as fh:
            return json.load(fh)["groups"]

    def group_dir(self, dirname):
        return os.path.join(self.deliveries, "群聊", dirname)

    def put_file(self, dirname, name, data):
        path = os.path.join(self.group_dir(dirname), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def register(self, **extra):
        ctx = {
            "check_session": lambda auth: None,
            "get_members": lambda: MEMBERS,
            "render_shell": lambda a, t, b, j="": b + j,
            "create_session_fn": lambda wid, title: {
                "ok": True, "session_id": f"sess-{wid}"},
            "archive_session_fn": lambda wid, sid: (
                self.archived.append((wid, sid)),
                {"ok": True})[1],
            "group_send_fn": lambda wid, msg, sid: {
                "ok": True, "reply_text": "好"},
            "fetch_member_file_fn": (
                lambda wid, rel, expected=None:
                self.member_files.get(rel)),
            "dispatch_task_fn": lambda wid, msg, contract, idem: (
                self.dispatched.append(
                    (wid, msg, contract, idem)),
                {"ok": True, "task_id": "t1"})[1],
            "dispatch_fn": lambda *a: (
                self.decoy_dispatched.append(a),
                {"ok": True})[1],
            "revoke_group_file_tokens_fn":
                lambda gid: self.revoked.append(gid),
            "deliveries_dir": self.deliveries,
        }
        ctx.update(extra)
        app = FastAPI()
        api = gc.register_group_chat_admin(app, ctx)
        return TestClient(app), api

    def wait_for(self, fn, timeout=3):
        end = time.time() + timeout
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.02)
        return fn()

    # ── 1) 转派单只认 dispatch_task_fn ──
    def test_dispatch_uses_task_fn_not_private_dispatch(self):
        client, _ = self.register()
        gid = client.post("/admin/api/groups", json={
            "title": "派单群", "member_ids": ["1"]}
        ).json()["group"]["id"]
        r = client.post(f"/admin/api/groups/{gid}/dispatch",
                        json={"worker_ids": ["1"],
                              "text": "做事"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.dispatched), 1)
        self.assertEqual(self.decoy_dispatched, [])

    def test_dispatch_without_task_fn_is_503_no_fallback(self):
        client, _ = self.register(dispatch_task_fn=None)
        gid = client.post("/admin/api/groups", json={
            "title": "派单群", "member_ids": ["1"]}
        ).json()["group"]["id"]
        r = client.post(f"/admin/api/groups/{gid}/dispatch",
                        json={"worker_ids": ["1"],
                              "text": "做事"})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(self.decoy_dispatched, [])

    # ── 2) 硬清除 ──
    def test_startup_purges_deleted_before_migrate(self):
        self.write_groups([
            {"id": "dead1", "title": "同名群", "deleted": True,
             "file_dir": "同名群", "member_ids": ["1"],
             "sessions": {"1": {"session_id": "sess-dead"}},
             "messages": [{"attachments": [{
                 "name": "旧.mp4", "stored_name": "old.mp4",
                 "group_id": "dead1",
                 "nas_rel_path": "群聊/同名群/old.mp4"}]}]},
            {"id": "live1", "title": "同名群",
             "member_ids": ["1"], "sessions": {},
             "messages": [{"attachments": [{
                 "name": "新.mp4", "stored_name": "new.mp4",
                 "group_id": "live1",
                 "nas_rel_path": "群聊/live1/new.mp4"}]}]},
        ])
        self.put_file("同名群", "old.mp4", b"old")
        self.put_file("dead1", "legacy.mp4", b"legacy")
        self.put_file("live1", "new.mp4", b"new")

        self.register()

        groups = self.read_groups()
        self.assertEqual([g["id"] for g in groups], ["live1"])
        self.assertEqual(groups[0]["file_dir"], "同名群")
        self.assertFalse(os.path.exists(
            os.path.join(self.group_dir("同名群"), "old.mp4")))
        self.assertFalse(os.path.exists(self.group_dir("dead1")))
        with open(os.path.join(
                self.group_dir("同名群"), "new.mp4"), "rb") as fh:
            self.assertEqual(fh.read(), b"new")
        self.assertTrue(self.wait_for(
            lambda: ("1", "sess-dead") in self.archived))
        self.assertEqual(self.removed_prefs, ["group:dead1"])
        self.assertEqual(self.revoked, ["dead1"])

    def test_delete_live_deleted_and_missing(self):
        client, _ = self.register()
        gid = client.post("/admin/api/groups", json={
            "title": "要散的群", "member_ids": ["1"]}
        ).json()["group"]["id"]
        self.wait_for(lambda: self.read_groups()[0].get(
            "sessions", {}).get("1", {}).get("session_id"))
        up = client.post(
            f"/admin/api/groups/{gid}/upload",
            files={"file": ("a.txt", b"hello")})
        self.assertEqual(up.status_code, 200, up.text)
        stored = up.json()["file"]["stored_name"]
        self.assertTrue(os.path.isfile(os.path.join(
            self.group_dir("要散的群"), stored)))

        r = client.post(f"/admin/api/groups/{gid}/delete",
                        json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["purged"])
        self.assertEqual(self.read_groups(), [])
        self.assertFalse(os.path.exists(self.group_dir("要散的群")))
        self.assertTrue(self.wait_for(
            lambda: ("1", "sess-1") in self.archived))
        self.assertIn("group:" + gid, self.removed_prefs)
        self.assertIn(gid, self.revoked)

        # 已 deleted 旧群同样 purge; 不存在才 404。
        self.write_groups([{
            "id": "dead9", "title": "旧群", "deleted": True,
            "file_dir": "旧群", "member_ids": ["1"],
            "sessions": {}, "messages": []}])
        self.put_file("旧群", "x.txt", b"x")
        r = client.post("/admin/api/groups/dead9/delete",
                        json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.read_groups(), [])
        self.assertFalse(os.path.exists(self.group_dir("旧群")))
        r = client.post("/admin/api/groups/nope/delete", json={})
        self.assertEqual(r.status_code, 404)

    def test_purge_shared_dir_only_deletes_own_refs(self):
        self.write_groups([
            {"id": "g1", "title": "甲", "file_dir": "共享",
             "member_ids": ["1"], "sessions": {},
             "messages": [{"attachments": [{
                 "name": "a.txt", "stored_name": "a.txt",
                 "group_id": "g1",
                 "nas_rel_path": "群聊/共享/a.txt"}]}]},
            {"id": "g2", "title": "乙", "file_dir": "共享",
             "member_ids": ["2"], "sessions": {},
             "messages": [{"attachments": [{
                 "name": "b.txt", "stored_name": "b.txt",
                 "group_id": "g2",
                 "nas_rel_path": "群聊/共享/b.txt"}]}]},
        ])
        self.put_file("共享", "a.txt", b"a")
        self.put_file("共享", "b.txt", b"b")
        self.put_file("共享", "unref.txt", b"u")
        client, _ = self.register()
        # 启动迁移保留共享, 不把共享目录搬走。
        self.assertTrue(os.path.isfile(
            os.path.join(self.group_dir("共享"), "b.txt")))

        r = client.post("/admin/api/groups/g1/delete", json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("共享", r.json()["shared_dirs"])
        self.assertFalse(os.path.exists(
            os.path.join(self.group_dir("共享"), "a.txt")))
        for name in ("b.txt", "unref.txt"):
            self.assertTrue(os.path.isfile(
                os.path.join(self.group_dir("共享"), name)), name)
        self.assertEqual(
            [g["id"] for g in self.read_groups()], ["g2"])

    def test_purge_traversal_and_symlink_not_followed(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "keep.txt"), "wb") as fh:
            fh.write(b"keep")
        self.write_groups([
            {"id": "evil", "title": "x", "deleted": True,
             "file_dir": "../outside", "member_ids": [],
             "sessions": {}, "messages": []},
            {"id": "linkg", "title": "y", "deleted": True,
             "file_dir": "链接群", "member_ids": [],
             "sessions": {}, "messages": []},
        ])
        os.makedirs(self.group_dir(""), exist_ok=True)
        os.symlink(outside, self.group_dir("链接群"))

        report = gc.purge_deleted_groups(self.deliveries)

        self.assertEqual(sorted(report["purged"]),
                         ["evil", "linkg"])
        self.assertEqual(self.read_groups(), [])
        with open(os.path.join(outside, "keep.txt"), "rb") as fh:
            self.assertEqual(fh.read(), b"keep")
        self.assertFalse(os.path.lexists(self.group_dir("链接群")))

    def test_delete_confirm_copy(self):
        text = chats_page.CHATS_BODY + chats_page.CHATS_JS
        self.assertIn("清除群记录和群文件", text)
        self.assertIn("归档成员专用旁聊", text)
        self.assertIn("不可恢复", text)

    # ── 3) 附件对账 ──
    def _seed_live_group(self, messages=None, **kw):
        group = {"id": "g1", "title": "附件群",
                 "file_dir": "附件群", "member_ids": ["1"],
                 "sessions": {}, "messages": messages or []}
        group.update(kw)
        self.write_groups([group])
        return group

    def test_store_actual_bytes_and_repairs_old_ref(self):
        rel = "workspace/user/files/voice.wav"
        key = hashlib.sha256(
            f"1|{rel}".encode()).hexdigest()[:16]
        self._seed_live_group(messages=[{
            "id": "m1", "kind": "member", "worker_id": "1",
            "text": "语音", "attachments": [{
                "name": "voice.wav", "rel_path": rel,
                "worker_id": "1", "source_key": key,
                "size": 999, "error": "附件同步失败，点开再试"}]}])
        data = b"real-wav-bytes"
        self.member_files[rel] = data
        _, api = self.register()

        out = api["store_member_attachments"]("1", [{
            "name": "voice.wav", "rel_path": rel,
            "size": 999, "sha256": sha(data)}], "g1")

        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["size"], len(data))
        self.assertEqual(out[0]["sha256"], sha(data))
        self.assertNotIn("error", out[0])
        old = self.read_groups()[0]["messages"][0][
            "attachments"][0]
        self.assertEqual(old["stored_name"],
                         out[0]["stored_name"])
        self.assertEqual(old["size"], len(data))
        self.assertEqual(old["sha256"], sha(data))
        self.assertNotIn("error", old)

        # 复用: 源取不到、声明大小 stale, sha 对得上就复用
        # 磁盘本体并写真实元数据。
        self.member_files[rel] = None
        out2 = api["store_member_attachments"]("1", [{
            "name": "voice.wav", "rel_path": rel,
            "size": 12345, "sha256": sha(data)}], "g1")
        self.assertEqual(out2[0]["size"], len(data))
        self.assertNotIn("error", out2[0])

    def test_store_sha_mismatch_rejected(self):
        rel = "workspace/user/files/a.md"
        self._seed_live_group()
        self.member_files[rel] = b"actual"
        _, api = self.register()
        out = api["store_member_attachments"]("1", [{
            "name": "a.md", "rel_path": rel,
            "size": 6, "sha256": sha(b"other!")}], "g1")
        self.assertIn("error", out[0])
        self.assertNotIn("stored_name", out[0])

    def test_reconcile_repairs_and_reports(self):
        wav = b"wavdata"
        md = b"# hello world"
        self.put_file("附件群", "group-att-k1-voice.wav", wav)
        self.put_file("附件群", "note.md", md)
        self.put_file("附件群", "orphan.bin", b"orphan")
        self.put_file("附件群", "known.bin", b"known")
        self._seed_live_group(
            messages=[{"id": "m1", "kind": "member",
                       "worker_id": "1", "text": "x",
                       "attachments": [
                           {"name": "voice.wav",
                            "source_key": "k1", "size": 1,
                            "error": "附件同步失败"},
                           {"name": "note.md",
                            "stored_name": "note.md",
                            "size": 1, "sha256": sha(b"x"),
                            "error": "stale"},
                           {"name": "gone.mp4",
                            "stored_name": "gone.mp4",
                            "size": 10}]}],
            attachment_orphans=[{
                "stored_name": "known.bin", "name": "known.bin",
                "reason": "message_truncation"}])

        report = gc.reconcile_group_attachments(
            "g1", self.deliveries)

        self.assertTrue(report["ok"], report)
        self.assertGreaterEqual(report["repaired"], 2)
        atts = self.read_groups()[0]["messages"][0][
            "attachments"]
        self.assertEqual(atts[0]["stored_name"],
                         "group-att-k1-voice.wav")
        self.assertEqual(atts[0]["size"], len(wav))
        self.assertEqual(atts[0]["sha256"], sha(wav))
        self.assertNotIn("error", atts[0])
        self.assertEqual(atts[1]["size"], len(md))
        self.assertEqual(atts[1]["sha256"], sha(md))
        self.assertEqual(
            [d["stored_name"] for d in report["dangling"]],
            ["gone.mp4"])
        self.assertEqual(
            [o["stored_name"] for o in report["orphans"]],
            ["orphan.bin"])
        self.assertEqual(
            [o["stored_name"] for o in report["known_orphans"]],
            ["known.bin"])
        # 不自动删唯一本体。
        for name in ("orphan.bin", "known.bin", "note.md"):
            self.assertTrue(os.path.isfile(
                os.path.join(self.group_dir("附件群"), name)))

    def test_send_validates_owner_attachments_and_pending(self):
        client, _ = self.register()
        gid = client.post("/admin/api/groups", json={
            "title": "发送群", "member_ids": ["1"]}
        ).json()["group"]["id"]
        up = client.post(
            f"/admin/api/groups/{gid}/upload",
            files={"file": ("图.txt", b"hello")})
        self.assertEqual(up.status_code, 200, up.text)
        ref = up.json()["file"]
        self.assertEqual(ref["sha256"], sha(b"hello"))
        with open(self.pending, encoding="utf-8") as fh:
            rows = json.load(fh)["pending"]
        self.assertEqual(
            [r["stored_name"] for r in rows],
            [ref["stored_name"]])
        if "group_id" in rows[0]:
            self.assertEqual(rows[0]["group_id"], gid)

        forged = dict(ref, name="../../evil.mp4", size=99999,
                      sha256="", group_id="other",
                      nas_rel_path="群聊/别群/x")
        r = client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "看附件", "attachments": [
                forged,
                {"name": "x", "stored_name": "../secret.txt"},
                {"name": "y", "stored_name": "不存在.txt"}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["dropped_attachments"]), 2)
        msgs = r.json()["group"]["messages"]
        att = [m for m in msgs if m.get("attachments")][-1][
            "attachments"][0]
        self.assertEqual(att["name"], "图.txt")
        self.assertEqual(att["size"], 5)
        self.assertEqual(att["sha256"], sha(b"hello"))
        self.assertEqual(att["group_id"], gid)
        self.assertEqual(
            att["nas_rel_path"],
            f"群聊/发送群/{ref['stored_name']}")
        with open(self.pending, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["pending"], [])

        # 纯附件全非法 -> 400, 不入群。
        r = client.post(f"/admin/api/groups/{gid}/send", json={
            "text": "", "attachments": [
                {"name": "x", "stored_name": "不存在.txt"}]})
        self.assertEqual(r.status_code, 400)

    def test_truncation_records_orphan_not_delete(self):
        g = {"id": "g1", "title": "长群", "messages": [
            {"id": f"m{i}", "kind": "member", "text": "x",
             "ts": i, "attachments": (
                 [{"name": "old.txt",
                   "stored_name": "old.txt", "size": 3}]
                 if i == 0 else [])}
            for i in range(gc._MAX_MESSAGES)]}
        gc._append_message(g, "owner", "新消息", label="老板")
        self.assertEqual(len(g["messages"]), gc._MAX_MESSAGES)
        self.assertEqual(
            [o["stored_name"]
             for o in g.get("attachment_orphans") or []],
            ["old.txt"])
        # 仍被保留消息引用的不登记。
        g2 = {"id": "g2", "title": "长群", "messages": [
            {"id": f"m{i}", "kind": "member", "text": "x",
             "ts": i, "attachments": (
                 [{"name": "keep.txt",
                   "stored_name": "keep.txt"}]
                 if i in (0, gc._MAX_MESSAGES - 1) else [])}
            for i in range(gc._MAX_MESSAGES)]}
        gc._append_message(g2, "owner", "新消息", label="老板")
        self.assertFalse(g2.get("attachment_orphans"))


if __name__ == "__main__":
    unittest.main()
