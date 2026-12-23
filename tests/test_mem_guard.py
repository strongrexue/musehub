#!/usr/bin/env python3
"""内存优化回归 (2026-12-23): mem_guard trim 限频。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mem_guard  # noqa: E402


class TrimTest(unittest.TestCase):
    def setUp(self):
        mem_guard._last_trim_at = 0.0

    def test_trim_runs_and_rate_limits(self):
        self.assertTrue(mem_guard.trim_memory("test"))
        # 限频内第二次跳过
        self.assertFalse(mem_guard.trim_memory("test"))
        # force 绕过限频
        self.assertTrue(mem_guard.trim_memory("test", force=True))

    def test_rss_readable(self):
        rss = mem_guard.rss_mb()
        if os.path.exists("/proc/self/status"):
            self.assertIsInstance(rss, int)
            self.assertGreater(rss, 0)


if __name__ == "__main__":
    unittest.main()
