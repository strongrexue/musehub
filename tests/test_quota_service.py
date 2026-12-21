#!/usr/bin/env python3
"""额度批量快照服务测试 (工作流 C): 解析复用/快照原子读写/预警三态/
run_all 串行与单人失败不中断/排序分布。全部 mock, 不打开真实浏览器。
运行: python3 -m unittest tests.test_quota_service -v
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import quota_probe  # noqa: E402
import quota_service as qs  # noqa: E402

# 试点已知文案样本: Free / 周 0% / 额外 0% / 31B tokens left / Dec 22
SAMPLE_TEXT = """Settings
General
Usage
Free plan
Weekly usage
0% used
Resets Dec 22
Additional tokens
0% used
(31B tokens left)
Language
English"""

NOW = 1_766_000_000.0  # 固定 epoch, 预警/过期判断可复现


def snap(wid="1", weekly=10.0, extra=0.0, extra_left="31B tokens left",
         ok=True, error=None, fetched_at=None, plan="Free",
         reset_date="-12-22"):
    return {"worker_id": wid, "weekly_pct": weekly, "extra_pct": extra,
            "extra_left": extra_left, "plan": plan,
            "reset_date": reset_date,
            "fetched_at": fetched_at or qs._iso(NOW),
            "ok": ok, "error": error, "ms": 7100}


class FakePage:
    def __init__(self, evaluate_results):
        self._results = list(evaluate_results)
        self.goto_calls = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append((url, timeout))

    def evaluate(self, js):
        assert js == quota_probe.STEP_JS  # 复用探针步进脚本, 不复制
        if len(self._results) > 1:
            return self._results.pop(0)
        return self._results[0]


class FakeContext:
    def __init__(self, page):
        self.pages = [page]


class FakeSender:
    def __init__(self, page, auth=None):
        self.page = page
        self.auth = auth or {"authenticated": True, "has_login_form": False}
        self.launched = []
        self.closed = False

    def _launch(self, profile_dir, proxy, locale=None):
        self.launched.append((profile_dir, proxy, locale))
        return object(), FakeContext(self.page)

    def _close(self, pw, context):
        self.closed = True

    def _wait_ws_ready(self, page, timeout):
        return True

    def _auth_state(self, page):
        return self.auth


def ready(text=SAMPLE_TEXT):
    return json.dumps({"v": 1, "state": "ready", "text": text})


class ParseReuseTest(unittest.TestCase):
    def test_pilot_sample_parse(self):
        parsed = quota_probe.parse_quota_text(SAMPLE_TEXT)
        self.assertEqual(parsed["plan"], "Free")
        self.assertEqual(parsed["weekly_used_pct"], 0.0)
        self.assertEqual(parsed["topup_used_pct"], 0.0)
        self.assertEqual(parsed["topup_left_label"], "31B tokens left")
        self.assertEqual(parsed["reset_date"], "-12-22")

    def test_chinese_exact_yi_decimal(self):
        parsed = quota_probe.parse_quota_text(
            "Usage\nFree plan\n已使用 1%\n额外令牌\n"
            "已使用 0%（剩余 308.25 亿个词元）\n重置 12月23日")
        self.assertEqual(parsed["topup_left_yi"], 308.25)

    def test_probe_one_maps_fields(self):
        sender = FakeSender(FakePage([ready()]))
        got = qs.probe_one("88", "/profiles/88", None,
                           sender_factory=lambda: sender)
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["worker_id"], "88")
        self.assertEqual(got["weekly_pct"], 0.0)
        self.assertEqual(got["extra_pct"], 0.0)
        self.assertEqual(got["extra_left"], "31B tokens left")
        self.assertEqual(got["plan"], "Free")
        self.assertEqual(got["reset_date"], "-12-22")
        self.assertIsNone(got["error"])
        self.assertTrue(sender.closed)
        self.assertEqual(sender.launched, [("/profiles/88", None, "zh-CN")])

    def test_probe_one_waits_then_ready(self):
        waiting = json.dumps({"v": 1, "state": "waiting",
                              "detail": "clicked-menu"})
        sender = FakeSender(FakePage([waiting, waiting, ready()]))
        got = qs.probe_one("88", "/p", None, sender_factory=lambda: sender,
                           sleep=lambda s: None)
        self.assertTrue(got["ok"], got)

    def test_probe_one_session_expired(self):
        sender = FakeSender(FakePage([ready()]),
                            auth={"authenticated": False,
                                  "has_login_form": True})
        got = qs.probe_one("88", "/p", None, sender_factory=lambda: sender)
        self.assertFalse(got["ok"])
        self.assertIn("session_expired", got["error"])
        self.assertIsNone(got["weekly_pct"])  # 绝不猜数
        self.assertTrue(sender.closed)

    def test_probe_one_timeout(self):
        waiting = json.dumps({"v": 1, "state": "waiting",
                              "detail": "no-menu-entry"})
        sender = FakeSender(FakePage([waiting]))
        clock = [1000.0]
        got = qs.probe_one(
            "88", "/p", None, sender_factory=lambda: sender, timeout_s=3,
            clock=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        self.assertFalse(got["ok"])
        self.assertIn("probe_timeout", got["error"])
        self.assertTrue(sender.closed)

    def test_probe_one_exception_sanitized(self):
        def boom():
            raise RuntimeError(
                "connect http://user:s3cret@proxy.example:8080 failed"
                " password=hunter2")
        got = qs.probe_one("88", "/p", None, sender_factory=boom)
        self.assertFalse(got["ok"])
        self.assertNotIn("s3cret", got["error"])
        self.assertNotIn("hunter2", got["error"])


class SnapshotStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="quota-svc-test-")
        self.path = os.path.join(self.dir, "sub", "quota-snapshots.json")

    def test_missing_and_corrupt_return_empty(self):
        self.assertEqual(qs.load_snapshots(self.path), qs.empty_store())
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(qs.load_snapshots(self.path), qs.empty_store())
        with open(self.path, "w") as f:
            json.dump({"snapshots": "nope"}, f)
        self.assertEqual(qs.load_snapshots(self.path), qs.empty_store())

    def test_save_load_roundtrip_atomic(self):
        store = {"updated_at": qs._iso(NOW),
                 "snapshots": {"88": snap("88"), "1": snap("1", weekly=55)}}
        qs.save_snapshots(store, self.path)
        loaded = qs.load_snapshots(self.path)
        self.assertEqual(loaded["updated_at"], qs._iso(NOW))
        self.assertEqual(loaded["snapshots"]["88"]["weekly_pct"], 10.0)
        self.assertEqual(loaded["snapshots"]["1"]["weekly_pct"], 55)
        leftovers = [n for n in os.listdir(os.path.dirname(self.path))
                     if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_failed_write_keeps_old_file(self):
        qs.save_snapshots({"updated_at": qs._iso(NOW),
                           "snapshots": {"88": snap("88")}}, self.path)
        with open(self.path) as f:
            before = f.read()
        bad = {"snapshots": {"88": {"x": object()}}}  # 不可序列化
        with self.assertRaises(TypeError):
            qs.save_snapshots(bad, self.path)
        with open(self.path) as f:
            self.assertEqual(f.read(), before)
        leftovers = [n for n in os.listdir(os.path.dirname(self.path))
                     if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_update_merges(self):
        qs.update_snapshots({"88": snap("88")}, self.path, now=NOW)
        store = qs.update_snapshots({"1": snap("1")}, self.path, now=NOW)
        self.assertEqual(sorted(store["snapshots"]), ["1", "88"])
        self.assertEqual(qs.load_snapshots(self.path)["updated_at"],
                         qs._iso(NOW))

    def test_env_path(self):
        old = os.environ.get("MUSEHUB_QUOTA_SNAPSHOTS_FILE")
        os.environ["MUSEHUB_QUOTA_SNAPSHOTS_FILE"] = self.path
        try:
            self.assertEqual(qs.snapshots_path(), self.path)
            self.assertEqual(qs.snapshots_path("/x/y.json"), "/x/y.json")
        finally:
            if old is None:
                del os.environ["MUSEHUB_QUOTA_SNAPSHOTS_FILE"]
            else:
                os.environ["MUSEHUB_QUOTA_SNAPSHOTS_FILE"] = old


class WarningTest(unittest.TestCase):
    def test_normal_no_warning(self):
        self.assertIsNone(qs.quota_warning(snap(weekly=50), now=NOW))
        # 周满但额外还有余量 -> 不警告
        self.assertIsNone(qs.quota_warning(
            snap(weekly=100, extra=50), now=NOW))

    def test_exhausted_warning(self):
        w = qs.quota_warning(snap(weekly=100, extra=100), now=NOW)
        self.assertIn("耗尽", w)
        # 无额外额度区
        w = qs.quota_warning(
            snap(weekly=99.5, extra=None, extra_left=None), now=NOW)
        self.assertIn("耗尽", w)
        self.assertIn("无额外额度", w)
        # 额外剩余为 0
        w = qs.quota_warning(
            snap(weekly=100, extra=80, extra_left="0 tokens left"), now=NOW)
        self.assertIn("耗尽", w)
        # 额外还有剩余标签但百分比缺失 -> 不算耗尽
        self.assertIsNone(qs.quota_warning(
            snap(weekly=100, extra=None, extra_left="31B tokens left"),
            now=NOW))

    def test_stale_and_unknown_distinct_from_exhausted(self):
        stale = snap(weekly=100, extra=100,
                     fetched_at=qs._iso(NOW - 7 * 3600))
        w = qs.quota_warning(stale, now=NOW)
        self.assertIn("过期", w)
        self.assertNotIn("耗尽", w)
        failed = snap(ok=False, error="probe_timeout", weekly=None)
        w = qs.quota_warning(failed, now=NOW)
        self.assertIn("未知", w)
        self.assertIn("probe_timeout", w)
        self.assertIn("未知", qs.quota_warning(None, now=NOW))
        self.assertIn("未知", qs.quota_warning({}, now=NOW))
        # 自定义 stale 阈值
        fresh_enough = snap(fetched_at=qs._iso(NOW - 3600))
        self.assertIsNone(qs.quota_warning(fresh_enough, now=NOW))
        self.assertIn("过期", qs.quota_warning(
            fresh_enough, now=NOW, stale_after_s=1800))


class RunAllTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="quota-runall-test-")
        self.path = os.path.join(self.dir, "quota-snapshots.json")

    def test_serial_lock_gap_and_failure_not_interrupt(self):
        events = []
        lock = threading.Lock()
        orig_acquire, orig_release = lock.acquire, lock.release

        class RecordingLock:
            def acquire(self, timeout=-1):
                events.append("acquire")
                return orig_acquire(timeout=timeout)

            def release(self):
                events.append("release")
                orig_release()

        def probe_fn(wid, profile_dir, proxy):
            events.append(f"probe:{wid}")
            if wid == "2":
                raise RuntimeError("boom")
            if wid == "3":
                return snap(wid, ok=False, error="probe_timeout",
                            weekly=None)
            return snap(wid, weekly=20)

        targets = [{"worker_id": w, "profile_dir": f"/p/{w}", "proxy": None}
                   for w in ("1", "2", "3", "4")]
        summary = qs.run_all(targets, lock=RecordingLock(),
                             snapshots_file=self.path, probe_fn=probe_fn,
                             gap_s=2, sleep=lambda s: events.append(
                                 f"sleep:{s}"))
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["ok_count"], 2)
        self.assertEqual(summary["fail_count"], 2)
        self.assertTrue(summary["saved"])
        # 串行: 每人 acquire->probe->release, 间隔在锁外 (release 后 sleep)
        self.assertEqual(events, [
            "acquire", "probe:1", "release", "sleep:2",
            "acquire", "probe:2", "release", "sleep:2",
            "acquire", "probe:3", "release", "sleep:2",
            "acquire", "probe:4", "release"])
        store = qs.load_snapshots(self.path)
        self.assertEqual(sorted(store["snapshots"]), ["1", "2", "3", "4"])
        self.assertFalse(store["snapshots"]["2"]["ok"])
        self.assertIn("boom", store["snapshots"]["2"]["error"])

    def test_context_manager_lock_and_tuple_targets(self):
        class CMLock:
            def __init__(self):
                self.entered = 0

            def __enter__(self):
                self.entered += 1
                return self

            def __exit__(self, *a):
                return False

        cm = CMLock()
        summary = qs.run_all([("88", "/p/88", None)], lock=cm,
                             snapshots_file=self.path,
                             probe_fn=lambda w, p, x: snap(w), gap_s=0)
        self.assertEqual(cm.entered, 1)
        self.assertEqual(summary["ok_count"], 1)

    def test_lock_timeout_skips_person_not_round(self):
        lock = threading.Lock()
        lock.acquire()  # 模拟派单占用
        try:
            summary = qs.run_all(
                [{"worker_id": "1", "profile_dir": "/p/1"}],
                lock=lock, lock_timeout_s=0.05,
                snapshots_file=self.path,
                probe_fn=lambda w, p, x: snap(w), gap_s=0)
        finally:
            lock.release()
        self.assertEqual(summary["fail_count"], 1)
        self.assertIn("lock_timeout",
                      summary["snapshots"]["1"]["error"])

    def test_failure_carries_over_previous_good(self):
        qs.update_snapshots({"1": snap("1", weekly=42)}, self.path, now=NOW)
        summary = qs.run_all(
            [{"worker_id": "1", "profile_dir": "/p/1"},
             {"worker_id": "2", "profile_dir": "/p/2"}],
            snapshots_file=self.path, gap_s=0,
            probe_fn=lambda w, p, x: snap(w, ok=False, weekly=None,
                                          error="probe_timeout"))
        got = summary["snapshots"]["1"]
        self.assertFalse(got["ok"])
        self.assertEqual(got["weekly_pct"], 42)  # 上次成功值供展示
        self.assertEqual(got["last_ok_at"], qs._iso(NOW))
        # 带过来的旧值不触发耗尽警告 (先看 ok)
        self.assertIn("未知", qs.quota_warning(got, now=time.time()))
        self.assertIsNone(summary["snapshots"]["2"]["weekly_pct"])

    def test_malformed_targets_skipped(self):
        summary = qs.run_all([{"worker_id": "1"}, None, ("2", "/p/2", None)],
                             snapshots_file=self.path, gap_s=0,
                             probe_fn=lambda w, p, x: snap(w))
        self.assertEqual(summary["skipped"], 2)
        self.assertEqual(summary["total"], 1)

    def test_save_failure_keeps_results(self):
        blocker = os.path.join(self.dir, "blocker")
        with open(blocker, "w") as f:
            f.write("x")
        summary = qs.run_all(
            [{"worker_id": "1", "profile_dir": "/p/1"}],
            snapshots_file=os.path.join(blocker, "quota.json"), gap_s=0,
            probe_fn=lambda w, p, x: snap(w))
        self.assertFalse(summary["saved"])
        self.assertTrue(summary["save_error"])
        self.assertEqual(summary["ok_count"], 1)


class SortDistributionTest(unittest.TestCase):
    def setUp(self):
        self.snaps = {
            "88": snap("88", weekly=0),
            "1": snap("1", weekly=100),
            "2": snap("2", weekly=55),
            "3": snap("3", ok=False, weekly=99, error="probe_timeout"),
            "4": snap("4", weekly=None),
        }

    def test_sort_unknown_last(self):
        rows = qs.sort_by_weekly(self.snaps)
        self.assertEqual([r["worker_id"] for r in rows],
                         ["1", "2", "88", "3", "4"])
        rows = qs.sort_by_weekly(self.snaps, reverse=False)
        self.assertEqual([r["worker_id"] for r in rows],
                         ["88", "2", "1", "3", "4"])
        # 不改原数据
        self.assertNotIn("worker_id_extra", self.snaps["1"])

    def test_distribution_unknown_separate(self):
        d = qs.distribution(self.snaps)
        self.assertEqual(d["total"], 5)
        self.assertEqual(d["known"], 3)
        self.assertEqual(d["unknown"], 2)
        self.assertEqual(d["buckets"]["lt_50"], 1)
        self.assertEqual(d["buckets"]["50_80"], 1)
        self.assertEqual(d["buckets"]["ge_99"], 1)
        self.assertEqual(d["exhausted_count"], 1)
        self.assertEqual(d["avg_weekly_pct"], round((0 + 100 + 55) / 3, 2))
        self.assertEqual(d["max_weekly_pct"], 100)
        empty = qs.distribution({})
        self.assertEqual(empty["unknown"], 0)
        self.assertIsNone(empty["avg_weekly_pct"])


class ShouldRefreshTest(unittest.TestCase):
    def test_cases(self):
        self.assertTrue(qs.should_refresh(None, now=NOW))
        self.assertTrue(qs.should_refresh("garbage", now=NOW))
        self.assertFalse(qs.should_refresh(NOW - 3600, now=NOW))
        self.assertTrue(qs.should_refresh(NOW - 6 * 3600, now=NOW))
        self.assertFalse(qs.should_refresh(qs._iso(NOW - 60), now=NOW))
        self.assertTrue(qs.should_refresh(NOW - 120, interval_s=60, now=NOW))


if __name__ == "__main__":
    unittest.main()
