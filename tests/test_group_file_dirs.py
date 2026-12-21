#!/usr/bin/env python3
"""群文件目录用群聊名 + 旧群 ID 目录迁移回归。"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

import group_chat as gc  # noqa: E402


class GroupFileDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = os.path.join(self.tmp.name, "groups.json")
        self.deliveries = os.path.join(self.tmp.name, "deliveries")
        os.environ["MUSEHUB_GROUP_CHAT_FILE"] = self.store
        self.addCleanup(
            os.environ.pop, "MUSEHUB_GROUP_CHAT_FILE", None)
        gc._GROUP_DIR_CACHE.clear()

    def write_groups(self, groups):
        with open(self.store, "w", encoding="utf-8") as fh:
            json.dump({"groups": groups}, fh, ensure_ascii=False)

    def read_groups(self):
        with open(self.store, encoding="utf-8") as fh:
            return json.load(fh)["groups"]

    def test_safe_name(self):
        self.assertEqual(
            gc._safe_group_dir_name(" 示例项目 商单 "), "示例项目 商单")
        self.assertEqual(
            gc._safe_group_dir_name("a/b:c"), "a_b_c")
        self.assertEqual(gc._safe_group_dir_name(".."), "群聊")

    def test_migrate_id_dir_to_title_and_duplicate_suffix(self):
        # 已 deleted 旧群不参与迁移: 不占群名目录、不搬文件,
        # 等启动 purge / 解散接口硬清除 (2026-12-21)。
        groups = [
            {"id": "old1", "title": "示例项目组", "deleted": True,
             "messages": []},
            {"id": "live1", "title": "示例项目组",
             "messages": [{"attachments": [{
                 "name": "成片.mp4", "stored_name": "a.mp4",
                 "group_id": "live1",
                 "nas_rel_path": "群聊/live1/a.mp4"}]}]},
            {"id": "live2", "title": "示例项目组",
             "messages": []},
        ]
        self.write_groups(groups)
        old = os.path.join(self.deliveries, "群聊", "live1")
        os.makedirs(old)
        with open(os.path.join(old, "a.mp4"), "wb") as fh:
            fh.write(b"video")
        dead = os.path.join(self.deliveries, "群聊", "old1")
        os.makedirs(dead)
        with open(os.path.join(dead, "dead.mp4"), "wb") as fh:
            fh.write(b"dead")

        assigned = gc.migrate_group_file_dirs(self.deliveries)

        self.assertEqual(assigned["live1"], "示例项目组")
        self.assertEqual(assigned["live2"], "示例项目组（2）")
        self.assertNotIn("old1", assigned)
        self.assertTrue(os.path.isfile(
            os.path.join(dead, "dead.mp4")))
        self.assertFalse(os.path.exists(old))
        with open(os.path.join(
                self.deliveries, "群聊", "示例项目组", "a.mp4"),
                "rb") as fh:
            self.assertEqual(fh.read(), b"video")
        live = [g for g in self.read_groups()
                if g["id"] == "live1"][0]
        self.assertEqual(live["file_dir"], "示例项目组")
        self.assertEqual(
            live["messages"][0]["attachments"][0]["nas_rel_path"],
            "群聊/示例项目组/a.mp4")

    def test_rename_moves_dir(self):
        group = {"id": "g1", "title": "旧群名",
                 "file_dir": "旧群名",
                 "messages": [{"attachments": [{
                     "stored_name": "a.txt", "group_id": "g1",
                     "nas_rel_path": "群聊/旧群名/a.txt"}]}]}
        data = {"groups": [group]}
        old = os.path.join(self.deliveries, "群聊", "旧群名")
        os.makedirs(old)
        with open(os.path.join(old, "a.txt"), "w") as fh:
            fh.write("ok")

        dirname = gc._rename_group_file_dir(
            data, group, self.deliveries, "新群名")

        self.assertEqual(dirname, "新群名")
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isfile(os.path.join(
            self.deliveries, "群聊", "新群名", "a.txt")))
        self.assertEqual(
            group["messages"][0]["attachments"][0]["nas_rel_path"],
            "群聊/新群名/a.txt")


if __name__ == "__main__":
    unittest.main()
