"""Meta 原生定时测试（站内精准定时已删，只留原生）。

假协议调用，不真连技师；缓存落临时目录。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import scheduled_hub
from scheduled_hub import ScheduledHub


class StationScheduledGoneTest(unittest.TestCase):
    def test_no_station_crud_or_tick(self):
        # 站内定时（自有存储/后台线程/CRUD 代发）已删除
        self.assertFalse(hasattr(scheduled_hub, "compute_next"))
        hub = ScheduledHub({})
        for name in ("create", "list_items", "set_enabled",
                     "delete", "tick", "run_now"):
            self.assertFalse(hasattr(hub, name), name)


class NativeScheduledTest(unittest.TestCase):
    def test_normalize_excludes_heartbeat(self):
        items = ScheduledHub._normalize_native({"schedules": [
            {"id": "a", "title": "模型切换提醒",
             "schedule_key": "daily@09:00", "enabled": True,
             "next_run_at_utc": 1893456000},
            {"id": "hb", "is_heartbeat": True},
            {"title": "无 id"}]})
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["schedule_key"], "daily@09:00")

    def test_native_list_and_control_routes(self):
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            os.environ["MUSEHUB_NATIVE_SCHEDULED_CACHE_FILE"] = \
                os.path.join(td, "native.json")
            hub = ScheduledHub({})
            calls = []
            hub._proto_call = lambda wid, route, **kw: calls.append(
                (wid, route, kw)) or (
                {"schedules": [{"id": "j1", "title": "提醒",
                                "schedule_key": "daily@09:00"}]}
                if route == "tasks.list" else {"ok": True})
            # 缓存先显: 冷启秒回 refreshing, 后台补齐
            got = hub.native_items("leader")
            self.assertTrue(got["refreshing"])
            for _ in range(50):
                got = hub.native_items("leader")
                if got["available"] and not got["refreshing"]:
                    break
                _time.sleep(0.05)
            self.assertTrue(got["available"])
            self.assertEqual(got["items"][0]["job_id"], "j1")
            self.assertTrue(os.path.exists(
                os.environ["MUSEHUB_NATIVE_SCHEDULED_CACHE_FILE"]))
            # 失败保留旧值
            def boom(wid, route, **kw):
                raise RuntimeError("node down")
            hub._proto_call = boom
            hub.native_items("leader", refresh=True)
            for _ in range(50):
                got = hub.native_items("leader")
                if not got["refreshing"]:
                    break
                _time.sleep(0.05)
            self.assertEqual(got["items"][0]["job_id"], "j1")
            hub._proto_call = lambda wid, route, **kw: calls.append(
                (wid, route, kw)) or {"ok": True}
            hub.control_native("leader", "j1", "pause")
            pause = [c for c in calls if c[1] == "tasks.pause"]
            self.assertEqual(len(pause), 1)
            self.assertEqual(pause[0][2]["path_params"],
                             {"job_id": "j1"})
            with self.assertRaises(ValueError):
                hub.control_native("leader", "j1", "bogus")


if __name__ == "__main__":
    unittest.main()
