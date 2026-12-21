#!/usr/bin/env python3
"""memory_hub 测试：钉选 CRUD、本地源联搜分组、技师源注入
成功/失败降级/限流/超时/安全熔断、脱敏、协议工厂假 gateway、
API 401。全假数据，不真连技师账号、不碰 服务器。

运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_memory_hub -v
"""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import memory_hub as mh  # noqa: E402

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

AUTH = {"Authorization": "Bearer <redacted>"}
FAKE_COOKIES = "hatch_sess=FAKESESSVALUE123; other=FAKEOTHER456"


def group_of(result, source, worker_id=None):
    for group in result["groups"]:
        if group["source"] == source and (
                worker_id is None
                or group.get("worker_id") == worker_id):
            return group
    raise AssertionError(f"no group {source}/{worker_id}: "
                         f"{result['groups']}")


class PinStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="memory-hub-pins-")
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))
        self.path = os.path.join(self.tmp, "svcdata", "project-pins.json")
        self.store = mh.PinStore(self.path)

    def test_crud_and_search(self):
        pin = self.store.create_pin(
            title="项目 · 交付口径",
            content="成片七分半，字幕与封面四件套一起交。",
            tags="电影,交付", source="leader")
        self.assertTrue(pin["id"].startswith("pin-"))
        self.assertEqual(pin["tags"], ["电影", "交付"])
        self.assertEqual(pin["source"], "leader")
        self.assertTrue(pin["created_at"])
        self.assertEqual(pin["created_at"], pin["updated_at"])
        self.assertEqual(self.store.get_pin(pin["id"])["title"],
                         pin["title"])
        self.assertEqual(len(self.store.list_pins()), 1)

        updated = self.store.update_pin(pin["id"], content="改后内容",
                                        tags=["电影"])
        self.assertEqual(updated["content"], "改后内容")
        self.assertEqual(updated["title"], pin["title"])  # 未传不改
        self.assertEqual(updated["tags"], ["电影"])

        hits = self.store.search_pins("交付")
        self.assertEqual([h["id"] for h in hits], [pin["id"]])
        self.assertGreater(hits[0]["score"], 0)
        self.assertEqual(self.store.search_pins("不存在的词xyz"), [])

        removed = self.store.delete_pin(pin["id"])
        self.assertEqual(removed["id"], pin["id"])
        self.assertIsNone(self.store.get_pin(pin["id"]))
        self.assertIsNone(self.store.delete_pin(pin["id"]))
        with self.assertRaises(mh.PinNotFound):
            self.store.update_pin(pin["id"], title="x")

    def test_file_mode_600_and_env_path(self):
        self.store.create_pin(title="t", content="c")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["pins"]), 1)
        with mock.patch.dict(os.environ, {mh.ENV_PINS_FILE: self.path}):
            self.assertEqual(mh.pins_path(), self.path)
            self.assertEqual(len(mh.list_pins()), 1)

    def test_title_from_content_and_validation(self):
        pin = self.store.create_pin(content="首行标题\n正文")
        self.assertEqual(pin["title"], "首行标题")
        self.assertEqual(pin["source"], "admin")
        with self.assertRaises(ValueError):
            self.store.create_pin(title="", content="")
        with self.assertRaises(ValueError):
            self.store.create_pin(title="x", tags=["t"] * 30)
        dup = self.store.create_pin(title="a", pin_id="pin-fixed")
        self.assertEqual(dup["id"], "pin-fixed")
        with self.assertRaises(mh.PinConflict):
            self.store.create_pin(title="b", pin_id="pin-fixed")

    def test_secret_not_persisted(self):
        pin = self.store.create_pin(
            title="轮换说明", content="旧 token=SECRETVALUE123 已作废")
        self.assertNotIn("SECRETVALUE123", pin["content"])
        with open(self.path, encoding="utf-8") as f:
            self.assertNotIn("SECRETVALUE123", f.read())

    def test_corrupt_file_raises_not_wiped(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{broken")
        with self.assertRaises(mh.PinStoreError):
            self.store.list_pins()
        with self.assertRaises(mh.PinStoreError):
            self.store.create_pin(title="x")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")


def local_ctx(tmp):
    """一套假本地源 ctx（钉选/作品 + leader + quota）。"""
    pins = mh.PinStore(os.path.join(tmp, "pins.json"))
    pins.create_pin(title="示例项目钉选", content="项目成片口径",
                    tags=["电影"], source="leader")

    class FakeWorks:
        def entries(self):
            return [{"id": "w1", "filename": "jie-erduo-final.mp4",
                     "rel_path": "11号技师/jie-erduo-final.mp4",
                     "worker_label": "11号技师", "worker_id": "11",
                     "task_code": "11-5", "kind": "video",
                     "filename": "示例项目成片.mp4",
                     "mtime_iso": "2026-12-14T01:00:00+00:00"}]

    return {
        "pin_store": pins,
        "works_index": FakeWorks(),
        "leader_memory_provider": lambda q, limit: [
            {"title": "领队精选", "content": f"关于{q}的领队记忆",
             "path": "MEMORY.md#L1", "score": 9,
             "updated_at": "2026-12-15T00:00:00+08:00"}],
        "quota_provider": lambda: {
            "88": {"weekly_pct": 42.0, "plan": "Free",
                   "fetched_at": "2026-12-16T00:00:00Z"}},
        "get_workers": lambda: {
            "88": {"label": "88号技师", "proxy": None},
            "1": {"label": "1号技师", "proxy": None},
            "2": {"label": "2号技师", "proxy": None}},
    }


class LocalSearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="memory-hub-local-")
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))
        self.ctx = local_ctx(self.tmp)

    def test_grouped_local_search(self):
        result = mh.search_all("示例", ctx=self.ctx)
        self.assertEqual(result["errors"], {})
        for source in ("pins", "works", "leader", "quota"):
            group = group_of(result, source)
            self.assertTrue(group["label"])
        pin_hit = group_of(result, "pins")["results"][0]
        self.assertIn("示例", pin_hit["title"])
        self.assertTrue(pin_hit["ref"].startswith("pin:"))
        self.assertEqual(pin_hit["path"], pin_hit["ref"])
        self.assertGreater(pin_hit["score"], 0)
        self.assertTrue(pin_hit["updated_at"])
        # 任务/角色源已删: 显式请求报 unknown source
        gone = mh.search_all("示例", sources=["tasks", "roles", "reports"],
                             ctx=self.ctx)
        self.assertEqual(set(gone["errors"]), {"tasks", "roles", "reports"})
        work_hit = group_of(result, "works")["results"][0]
        self.assertEqual(work_hit["ref"],
                         "11号技师/jie-erduo-final.mp4")
        # quota 默认源只因注入了 provider；查 88 应命中
        quota = mh.search_all("88", sources=["quota"], ctx=self.ctx)
        self.assertIn("42", group_of(quota, "quota")
                      ["results"][0]["snippet"])

    def test_snippet_sanitized_and_truncated(self):
        ctx = dict(self.ctx)
        ctx["pins_provider"] = lambda: [{
            "id": "p1", "title": "示例",
            "content": "password=<redacted> " + "长" * 1000,
            "tags": [], "source": "leader", "updated_at": None}]
        result = mh.search_all("示例", sources=["pins"], ctx=ctx)
        snippet = group_of(result, "pins")["results"][0]["snippet"]
        self.assertNotIn("hunter2secret", snippet)
        self.assertIn("[redacted]", snippet)
        self.assertLessEqual(len(snippet), mh.SNIPPET_MAX + 1)

    def test_source_failure_degrades(self):
        ctx = dict(self.ctx)

        def boom():
            raise RuntimeError("reports down token=SECRETVALUE123")
        ctx.pop("works_index", None)
        ctx["works_provider"] = boom
        result = mh.search_all("示例", ctx=ctx)
        self.assertIn("works", result["errors"])
        self.assertNotIn("SECRETVALUE123", result["errors"]["works"])
        self.assertTrue(group_of(result, "pins")["results"])
        self.assertEqual(group_of(result, "works")["results"], [])

    def test_unknown_source_and_empty_query(self):
        result = mh.search_all("", sources=["pins", "nope"],
                               ctx=self.ctx)
        self.assertIn("nope", result["errors"])
        self.assertTrue(group_of(result, "pins")["results"])

    def test_file_fallback_sources(self):
        # 无 provider 时走文件：作品/额度索引文件
        def write(name, data):
            path = os.path.join(self.tmp, name)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            return path
        ctx = {
            "pins_file": os.path.join(self.tmp, "pins2.json"),
            "works_index_file": write("works.json", {"entries": [
                {"filename": "示例封面.png",
                 "rel_path": "88号技师/示例封面.png"}]}),
            "quota_snapshots_file": write("quota.json", {
                "snapshots": {"5": {"weekly_pct": 10}}}),
        }
        result = mh.search_all(
            "示例",
            sources=["works", "quota"],
            ctx=ctx)
        self.assertEqual(result["errors"], {})
        for source in ("works",):
            self.assertTrue(group_of(result, source)["results"],
                            source)


class WorkerSearchTest(unittest.TestCase):
    def setUp(self):
        mh._WORKER_CACHE.clear()
        mh._WORKER_INFLIGHT.clear()
        self.tmp = tempfile.mkdtemp(prefix="memory-hub-worker-")
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))
        self.ctx = local_ctx(self.tmp)

    def test_worker_success_grouped_per_worker(self):
        def fake(wid, query, limit):
            return [{"title": f"{wid} 的记忆", "content": f"查到{query}",
                     "path": "memory/2026-12-13.md#L3", "score": 7,
                     "updated_at": "2026-12-13T00:00:00+08:00"}]
        ctx = dict(self.ctx, proto_memory_search=fake)
        result = mh.search_all("示例", sources=["pins", "worker_memory"],
                               worker_ids=["88", "1"], ctx=ctx)
        self.assertEqual(result["errors"], {})
        g88 = group_of(result, "worker_memory", "88")
        self.assertEqual(g88["label"], "88号技师记忆")
        self.assertEqual(g88["results"][0]["score"], 7)
        self.assertEqual(g88["results"][0]["worker_id"], "88")
        self.assertTrue(group_of(result, "pins")["results"])

    def test_worker_not_injected_degrades(self):
        result = mh.search_all("示例", sources=["pins", "worker_memory"],
                               worker_ids=["88"], ctx=self.ctx)
        self.assertIn("worker_memory", result["errors"])
        self.assertTrue(group_of(result, "pins")["results"])
        # 没选技师不默认全队
        result = mh.search_all("示例", sources=["worker_memory"],
                               ctx=dict(self.ctx,
                                        proto_memory_search=lambda *a: []))
        self.assertIn("worker_memory", result["errors"])

    def test_worker_failure_and_disabled_dict_degrade(self):
        def fake(wid, query, limit):
            if wid == "88":
                raise RuntimeError("boom cookie=SECRETVALUE123")
            return {"ok": False, "status": "disabled",
                    "error": "proto_memory_disabled"}
        ctx = dict(self.ctx, proto_memory_search=fake)
        result = mh.search_all("示例", sources=["worker_memory"],
                               worker_ids=["88", "1"], ctx=ctx)
        self.assertIn("worker_memory:88", result["errors"])
        self.assertNotIn("SECRETVALUE123",
                         result["errors"]["worker_memory:88"])
        self.assertIn("disabled", result["errors"]["worker_memory:1"])

    def test_concurrency_limit(self):
        lock = threading.Lock()
        active = {"now": 0, "max": 0, "calls": []}

        def fake(wid, query, limit):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
                active["calls"].append(wid)
            time.sleep(0.06)
            with lock:
                active["now"] -= 1
            return []
        ctx = dict(self.ctx, proto_memory_search=fake)
        result = mh.search_all(
            "x", sources=["worker_memory"],
            worker_ids=["88", "1", "2", "3", "4", "5"], ctx=ctx,
            concurrency=2, timeout_s=5)
        self.assertEqual(result["errors"], {})
        self.assertEqual(sorted(active["calls"]),
                         ["1", "2", "3", "4", "5", "88"])
        self.assertLessEqual(active["max"], 2)
        self.assertEqual(active["max"], 2)  # 确实并发了

    def test_worker_timeout(self):
        def fake(wid, query, limit):
            if wid == "88":
                time.sleep(0.6)
            return [{"title": "快", "content": "示例"}]
        ctx = dict(self.ctx, proto_memory_search=fake)
        t0 = time.monotonic()
        result = mh.search_all("示例", sources=["worker_memory"],
                               worker_ids=["88", "1"], ctx=ctx,
                               concurrency=2, timeout_s=0.15)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.55)
        self.assertIn("timeout", result["errors"]["worker_memory:88"])
        self.assertTrue(group_of(result, "worker_memory", "1")
                        ["results"])

    def test_security_error_circuit_breaks_rest(self):
        calls = []

        def fake(wid, query, limit):
            calls.append(wid)
            raise RuntimeError(
                "security verification required token=SECRETVALUE123")
        ctx = dict(self.ctx, proto_memory_search=fake)
        result = mh.search_all("示例", sources=["pins", "worker_memory"],
                               worker_ids=["88", "1", "2"], ctx=ctx,
                               concurrency=1, timeout_s=5)
        self.assertEqual(calls, ["88"])  # 其余不再查询
        self.assertIn("worker_memory:88", result["errors"])
        self.assertNotIn("SECRETVALUE123",
                         result["errors"]["worker_memory:88"])
        for wid in ("1", "2"):
            self.assertIn("熔断", result["errors"][f"worker_memory:{wid}"])
            self.assertEqual(
                group_of(result, "worker_memory", wid)["results"], [])
        self.assertTrue(group_of(result, "pins")["results"])


class FakeGateway:
    instances = []
    response = []
    error = None

    def __init__(self, cookies):
        self.cookies = cookies
        self.calls = []
        self.closed = False
        self.env_at_call = os.environ.get("https_proxy")
        FakeGateway.instances.append(self)

    def call_json(self, name, body=None, timeout=None):
        self.calls.append((name, body))
        if FakeGateway.error:
            raise FakeGateway.error
        return FakeGateway.response

    def close(self):
        self.closed = True


class ProtoFactoryTest(unittest.TestCase):
    def setUp(self):
        FakeGateway.instances = []
        FakeGateway.response = []
        FakeGateway.error = None
        self.fetch_calls = []

        def fetch(worker_id):
            self.fetch_calls.append(worker_id)
            return FAKE_COOKIES
        self.fetch = fetch
        self.workers = lambda: {
            "88": {"label": "88号技师",
                   "proxy": {"server": "http://proxy.example.invalid:20288",
                             "username": "fakeuser",
                             "password": "fakepass-xyz"}},
            "8": {"label": "8号技师", "proxy": None}}

    def make(self, **kw):
        kw.setdefault("gateway_factory", FakeGateway)
        return mh.proto_memory_search_factory(
            self.fetch, self.workers, **kw)

    def test_disabled_returns_disabled_without_fetch(self):
        search = self.make(enabled_flag=False)
        result = search("88", "示例", 5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(self.fetch_calls, [])
        self.assertEqual(FakeGateway.instances, [])
        # 正式默认开；env 显式 0 才关
        with mock.patch.dict(os.environ,
                             {"PMO_PROTO_SIDECAR": "0"}):
            result = self.make()("88", "示例", 5)
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(self.fetch_calls, [])

    def test_response_shapes(self):
        item = {"title": "记忆条目", "content": "示例剧本已定",
                "path": "memory/2026-12-13.md", "score": 3.5,
                "updated_at": "2026-12-13T00:00:00+08:00"}
        shapes = [
            [item],
            {"results": [item]},
            {"items": [item]},
            {"hits": [{"memory": item, "score": 8}]},
            {"data": {"results": [item]}},
            item,
            ["示例字符串条目"],
        ]
        search = self.make(enabled_flag=True)
        for shape in shapes:
            with self.subTest(shape=type(shape).__name__):
                FakeGateway.response = shape
                results = search("88", "示例", 5)
                self.assertEqual(len(results), 1)
                self.assertIn("示例", results[0]["title"]
                              + results[0]["snippet"])
                self.assertNotIn("FAKESESSVALUE123", str(results))
        gw = FakeGateway.instances[-1]
        self.assertEqual(gw.calls[-1],
                         ("memory.search",
                          {"query": "示例", "limit": 5}))
        self.assertTrue(all(g.closed for g in FakeGateway.instances))

    def test_proxy_env_set_and_restored(self):
        FakeGateway.response = []
        with mock.patch.dict(os.environ,
                             {"https_proxy": "http://orig.invalid:1"}):
            self.make(enabled_flag=True)("88", "x", 5)
            self.assertEqual(os.environ["https_proxy"],
                             "http://orig.invalid:1")
        env = FakeGateway.instances[-1].env_at_call
        self.assertIn("proxy.example.invalid:20288", env)
        # 无代理技师：环境代理被临时清掉（真直连）
        with mock.patch.dict(os.environ,
                             {"https_proxy": "http://orig.invalid:1"}):
            self.make(enabled_flag=True)("8", "x", 5)
        self.assertIsNone(FakeGateway.instances[-1].env_at_call)

    def test_gateway_error_sanitized_and_unknown_worker(self):
        FakeGateway.error = RuntimeError(
            f"failed cookie={FAKE_COOKIES} 安全验证")
        result = self.make(enabled_flag=True)("88", "x", 5)
        self.assertFalse(result["ok"])
        self.assertNotIn("FAKESESSVALUE123", result["error"])
        self.assertTrue(mh.is_security_error(result["error"]))
        self.assertTrue(FakeGateway.instances[-1].closed)
        result = self.make(enabled_flag=True)("99", "x", 5)
        self.assertEqual(result["status"], "unknown_worker")


@unittest.skipUnless(HAS_FASTAPI, "fastapi unavailable")
class AdminApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="memory-hub-api-")
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))
        ctx = local_ctx(self.tmp)

        def check_session(authorization):
            if authorization != "Bearer <redacted>":
                raise HTTPException(status_code=401,
                                    detail="bad session token")
            return "good-token"
        ctx["check_session"] = check_session
        ctx["render_shell"] = (
            lambda active, title, body, script="":
            f"<html><body data-active='{active}'>{title}{body}"
            f"<script>{script}</script></body></html>")
        ctx["proto_memory_search"] = lambda wid, q, limit: [
            {"title": f"{wid} 记忆", "content": q, "path": "MEMORY.md"}]
        app = FastAPI()
        self.hub = mh.register_memory_admin(app, ctx)
        self.client = TestClient(app)

    def test_page_shell(self):
        resp = self.client.get("/admin/memory")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("全军团语义联搜", resp.text)
        self.assertIn("项目钉选", resp.text)
        self.assertIn("memWorkers", resp.text)

    def test_api_401(self):
        for method, url in [
                ("GET", "/admin/api/memory/search?q=x"),
                ("GET", "/admin/api/memory/pins"),
                ("POST", "/admin/api/memory/pins"),
                ("PUT", "/admin/api/memory/pins/pin-x"),
                ("DELETE", "/admin/api/memory/pins/pin-x")]:
            resp = self.client.request(method, url, json={})
            self.assertEqual(resp.status_code, 401, url)

    def test_pins_crud_api(self):
        resp = self.client.post(
            "/admin/api/memory/pins", headers=AUTH,
            json={"title": "新钉选", "content": "示例要点",
                  "tags": ["电影"], "source": "admin"})
        self.assertEqual(resp.status_code, 201)
        pin = resp.json()["pin"]
        resp = self.client.get("/admin/api/memory/pins", headers=AUTH)
        body = resp.json()
        self.assertTrue(any(p["id"] == pin["id"] for p in body["pins"]))
        # 默认全队语义含领队, 领队排第一
        self.assertEqual({w["id"] for w in body["workers"]},
                         {"leader", "88", "1", "2"})
        self.assertEqual(body["workers"][0],
                         {"id": "leader", "label": "领队"})
        resp = self.client.put(
            f"/admin/api/memory/pins/{pin['id']}", headers=AUTH,
            json={"content": "改后"})
        self.assertEqual(resp.json()["pin"]["content"], "改后")
        self.assertEqual(resp.json()["pin"]["title"], "新钉选")
        resp = self.client.put("/admin/api/memory/pins/nope",
                               headers=AUTH, json={"title": "x"})
        self.assertEqual(resp.status_code, 404)
        resp = self.client.post("/admin/api/memory/pins", headers=AUTH,
                                json={"title": "", "content": ""})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.delete(
            f"/admin/api/memory/pins/{pin['id']}", headers=AUTH)
        self.assertTrue(resp.json()["ok"])
        resp = self.client.delete(
            f"/admin/api/memory/pins/{pin['id']}", headers=AUTH)
        self.assertEqual(resp.status_code, 404)

    def test_search_api(self):
        resp = self.client.get(
            "/admin/api/memory/search", headers=AUTH,
            params={"q": "示例", "sources": "pins,worker_memory",
                    "workers": "88,1", "limit": 5})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["errors"], {})
        self.assertTrue(group_of(body, "pins")["results"])
        self.assertTrue(group_of(body, "worker_memory", "88")
                        ["results"])
        self.assertGreater(body["total_results"], 0)


class SanitizeTest(unittest.TestCase):
    def test_patterns(self):
        cases = [
            "token=abc123", "password: abc123", "cookie=abc123",
            "Bearer abc.def", "hatch_sess=abc123; x=1",
            "https://user:pass@host.invalid/", "sk-abcdefgh12345678",
            'api_key="abc def"',
        ]
        for text in cases:
            out = mh.sanitize_text(text)
            self.assertNotIn("abc123", out, text)
            self.assertNotIn("pass@", out, text)
        self.assertTrue(mh.is_security_error("需要安全验证"))
        self.assertTrue(mh.is_security_error("Captcha required"))
        self.assertFalse(mh.is_security_error("connection reset"))


if __name__ == "__main__":
    unittest.main()
