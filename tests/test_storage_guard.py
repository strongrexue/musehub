import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import storage_guard as sg


def _write(path, size, age_days, now):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)
    ts = now - age_days * sg.DAY
    os.utime(path, (ts, ts))


class StorageGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = self.tmp.name
        self.now = time.time()
        sg.STATE_FILE = os.path.join(self.data, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_hot_cache_kept_expired_and_over_cap_pruned(self):
        root = os.path.join(self.data, "chat-thumbs")
        _write(os.path.join(root, "hot.webp"), 100, 0, self.now)
        _write(os.path.join(root, "expired.webp"), 100, 31, self.now)
        state = sg.run_once(self.data, self.now)
        self.assertTrue(os.path.exists(os.path.join(root, "hot.webp")))
        self.assertFalse(
            os.path.exists(os.path.join(root, "expired.webp")))
        self.assertEqual(state["caches"]["chat-thumbs"]["after"], 100)

    def test_profile_only_cache_dirs_touched(self):
        prof = os.path.join(self.data, "profiles", "88", "Default")
        _write(os.path.join(prof, "Cache", "old"), 100, 8, self.now)
        _write(os.path.join(prof, "Cache", "hot"), 100, 0, self.now)
        _write(os.path.join(prof, "Cookies"), 100, 90, self.now)
        _write(os.path.join(prof, "Login Data"), 100, 90, self.now)
        sg.run_once(self.data, self.now)
        self.assertFalse(os.path.exists(os.path.join(prof, "Cache", "old")))
        self.assertTrue(os.path.exists(os.path.join(prof, "Cache", "hot")))
        self.assertTrue(os.path.exists(os.path.join(prof, "Cookies")))
        self.assertTrue(os.path.exists(os.path.join(prof, "Login Data")))

    def test_profile_cache_file_count_cap_and_dawn_dirs(self):
        prof = os.path.join(self.data, "profiles", "leader", "Default")
        for i in range(20):
            _write(os.path.join(prof, "Cache", f"f{i}"), 10,
                   i / 100, self.now)
        _write(os.path.join(prof, "DawnGraphiteCache", "old"),
               10, 8, self.now)
        _write(os.path.join(prof, "DawnWebGPUCache", "old"),
               10, 8, self.now)
        _write(os.path.join(prof, "Cookies"), 10, 90, self.now)
        old_cap = sg.PROFILE_CACHE_FILE_CAP
        sg.PROFILE_CACHE_FILE_CAP = 5
        try:
            stats = sg.run_profile_cache_once(self.data, self.now)
        finally:
            sg.PROFILE_CACHE_FILE_CAP = old_cap
        self.assertEqual(stats["after_files"], 5)
        self.assertFalse(os.path.exists(
            os.path.join(prof, "DawnGraphiteCache", "old")))
        self.assertFalse(os.path.exists(
            os.path.join(prof, "DawnWebGPUCache", "old")))
        self.assertTrue(os.path.exists(os.path.join(prof, "Cookies")))

    def test_backups_keep_newest(self):
        for i in range(25):
            _write(os.path.join(self.data, f"x.py.bak-{i}"),
                   10, i / 10, self.now)
        sg.run_once(self.data, self.now)
        left = [n for n in os.listdir(self.data) if ".bak-" in n]
        self.assertEqual(len(left), sg.BACKUP_KEEP)
        self.assertIn("x.py.bak-0", left)

    def test_history_trim_keeps_latest(self):
        hist = os.path.join(self.data, "proto-history")
        os.makedirs(hist)
        msgs = [{"seq": i, "text": "x" * 1000} for i in range(200)]
        path = os.path.join(hist, "88.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"messages": msgs, "worker_id": "88"}, f)
        old_cap, old_trim = sg.HISTORY_FILE_CAP, sg.HISTORY_TRIM_TO
        sg.HISTORY_FILE_CAP, sg.HISTORY_TRIM_TO = 100_000, 50_000
        try:
            trimmed, freed = sg._trim_history(self.data)
        finally:
            sg.HISTORY_FILE_CAP, sg.HISTORY_TRIM_TO = old_cap, old_trim
        self.assertEqual(trimmed, 1)
        self.assertGreater(freed, 0)
        with open(path, encoding="utf-8") as f:
            kept = json.load(f)["messages"]
        self.assertEqual(kept[-1]["seq"], 199)
        self.assertLess(len(kept), 200)


    def test_cache_defaults_align_with_guard_policies(self):
        # 缓存写入路径必须与守护策略目录对齐, 不许再写 /tmp
        here = os.path.join(os.path.dirname(__file__), "..")
        for name in ("private_chat.py", "works_wall.py"):
            src = open(os.path.join(here, name),
                       encoding="utf-8").read()
            self.assertNotIn("/tmp/musehub-", src, name)
        pc = open(os.path.join(here, "private_chat.py"),
                  encoding="utf-8").read()
        self.assertIn("/svcdata/chat-media-cache", pc)
        self.assertIn("/svcdata/chat-thumbs", pc)
        ww = open(os.path.join(here, "works_wall.py"),
                  encoding="utf-8").read()
        self.assertIn("/svcdata/works-thumbs", ww)
        rels = {rel for rel, _, _ in sg.CACHE_POLICIES}
        self.assertTrue({"chat-media-cache", "chat-thumbs",
                         "works-thumbs"} <= rels)

    def test_legacy_tmp_cache_migrated_and_capped(self):
        legacy = os.path.join(self.data, "legacy-media")
        _write(os.path.join(legacy, "w1", "new.png"), 100, 0,
               self.now)
        _write(os.path.join(legacy, "w1", "old.png"), 100, 30,
               self.now)
        old_legacy = dict(sg.LEGACY_CACHE_DIRS)
        sg.LEGACY_CACHE_DIRS["chat-media-cache"] = legacy
        try:
            state = sg.run_once(self.data, self.now)
        finally:
            sg.LEGACY_CACHE_DIRS.clear()
            sg.LEGACY_CACHE_DIRS.update(old_legacy)
        root = os.path.join(self.data, "chat-media-cache")
        self.assertTrue(os.path.exists(
            os.path.join(root, "w1", "new.png")))
        # 30 天超 7 天 TTL, 收编后按策略淘汰
        self.assertFalse(os.path.exists(
            os.path.join(root, "w1", "old.png")))
        self.assertFalse(os.path.exists(legacy))
        self.assertEqual(
            state["caches"]["chat-media-cache"]["after"], 100)

    def test_env_custom_cache_dir_is_pruned(self):
        custom = os.path.join(self.data, "custom-media")
        _write(os.path.join(custom, "hot.png"), 100, 0, self.now)
        _write(os.path.join(custom, "old.png"), 100, 30, self.now)
        os.environ["PMO_CHAT_MEDIA_CACHE"] = custom
        try:
            state = sg.run_once(self.data, self.now)
        finally:
            del os.environ["PMO_CHAT_MEDIA_CACHE"]
        self.assertTrue(os.path.exists(
            os.path.join(custom, "hot.png")))
        self.assertFalse(os.path.exists(
            os.path.join(custom, "old.png")))
        self.assertEqual(
            state["caches"]["chat-media-cache"]["after"], 100)


if __name__ == "__main__":
    unittest.main()
