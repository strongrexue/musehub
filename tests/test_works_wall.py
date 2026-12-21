#!/usr/bin/env python3
"""作品墙 (works_wall) 测试: 增量索引、筛选搜索、task_code 推断、
票据签发/过期/篡改、Range 206、路径穿越、无 Pillow 降级、鉴权 401。
临时目录造假交付文件, 不碰真实环境/网络/服务器。

运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_works_wall -v
"""
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    import works_wall
except ImportError as e:  # 本地没装 fastapi 时跳过（容器镜像里有）
    raise unittest.SkipTest(f"fastapi unavailable: {e}")

AUTH = {"Authorization": "Bearer good-token"}
SECRET = "test-ticket-secret-not-real"
def _minimal_png():
    """程序构造合法 1x1 PNG (不依赖 Pillow 生成假数据)。"""
    import struct
    import zlib

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)  # 1x1 RGB
    idat = zlib.compress(b"\x00\xff\x00\x00")             # 红像素
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


PNG_BYTES = _minimal_png()
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 200
PDF_BYTES = b"%PDF-1.4 fake\n" + b"0" * 100


def write_file(path, data, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class WorksEnv:
    """一套假交付目录 + 已挂载作品墙的 TestClient。"""

    def __init__(self, test, **ctx_over):
        self.tmp = tempfile.mkdtemp(prefix="works-wall-test-")
        test.addCleanup(lambda: __import__("shutil").rmtree(
            self.tmp, ignore_errors=True))
        self.deliveries = os.path.join(self.tmp, "deliveries")
        self.index_file = os.path.join(self.tmp, "svcdata",
                                       "works-index.json")
        self.thumb_dir = os.path.join(self.tmp, "svcdata", "works-thumbs")
        # 固定 mtime 便于日期筛选断言 (本地时区无关: 用正午时间戳)
        self.t_old = time.mktime((2026, 12, 10, 12, 0, 0, 0, 0, -1))
        self.t_new = time.mktime((2026, 12, 16, 12, 0, 0, 0, 0, -1))
        write_file(os.path.join(self.deliveries, "88号技师",
                                "88-55-cover.png"), PNG_BYTES, self.t_new)
        write_file(os.path.join(self.deliveries, "88号技师",
                                "88-55-story.md"),
                   "# 项目\n正文。\n".encode(), self.t_new)
        write_file(os.path.join(self.deliveries, "88号技师", "sub",
                                "extra.jpg"), b"not-a-jpeg", self.t_old)
        write_file(os.path.join(self.deliveries, "11号技师",
                                "11-2-final.mp4"), MP4_BYTES, self.t_new)
        write_file(os.path.join(self.deliveries, "11号技师", "notes.txt"),
                   b"hello works\n", self.t_old)
        write_file(os.path.join(self.deliveries, "2号技师",
                                "report.pdf"), PDF_BYTES, self.t_old)
        # 大文件 sparse: 只占逻辑大小, 索引只 stat 不读内容
        big = os.path.join(self.deliveries, "2号技师", "big-pack.zip")
        os.makedirs(os.path.dirname(big), exist_ok=True)
        with open(big, "wb") as f:
            f.truncate(50 * 1024 * 1024)
        os.utime(big, (self.t_old, self.t_old))
        # 隐藏目录/文件不入索引
        write_file(os.path.join(self.deliveries, "88号技师", ".chunks",
                                "u1", "part0"), b"chunk")
        write_file(os.path.join(self.deliveries, "88号技师", ".hidden.txt"),
                   b"hidden")
        # 符号链接逃逸: 不入索引
        self.outside = write_file(os.path.join(self.tmp, "outside.txt"),
                                  b"outside-secret")
        try:
            os.symlink(self.outside, os.path.join(
                self.deliveries, "88号技师", "evil-link.txt"))
        except OSError:
            pass

        def check_session(authorization):
            if authorization != "Bearer good-token":
                raise HTTPException(status_code=401,
                                    detail="bad session token")
            return "good-token"

        def render_shell(active, title, body_html, script_js=""):
            return (f"<html><body data-active='{active}'>{title}"
                    f"{body_html}<script>{script_js}</script></body></html>")

        ctx = {
            "check_session": check_session,
            "render_shell": render_shell,
            "deliveries_dir": self.deliveries,
            "index_file": self.index_file,
            "thumb_dir": self.thumb_dir,
            "ticket_secret": SECRET,
            "get_workers": lambda: {
                "88": {"label": "88号技师"},
                "11": {"label": "11号技师"},
                "2": {"label": "2号技师"}},
        }
        ctx.update(ctx_over)
        app = FastAPI()
        self.index = works_wall.register_works_admin(app, ctx)
        self.client = TestClient(app)

    def list_items(self, **params):
        r = self.client.get("/admin/api/works", params=params, headers=AUTH)
        assert r.status_code == 200, r.text
        return r.json()

    def by_name(self, filename):
        for item in self.list_items(page_size=100)["items"]:
            if item["filename"] == filename:
                return item
        raise AssertionError(f"not indexed: {filename}")


class InferTest(unittest.TestCase):
    def test_task_code_inference(self):
        cases = {
            "88-55-cover.png": "88-55",
            "11-2-final.mp4": "11-2",
            "88-55.md": "88-55",
            "[3-8] shot.mp4": "3-8",
            "jie-erduo-final.mp4": None,
            "2026-12-16-report.md": None,   # 日期开头不误认
            "protagonist-scene-assets-9.zip": None,
            "notes.txt": None,
        }
        for name, expected in cases.items():
            self.assertEqual(works_wall.infer_task_code(name), expected, name)

    def test_kind_mapping(self):
        for name, kind in [("a.PNG", "image"), ("a.mp4", "video"),
                           ("a.mp3", "audio"), ("a.pdf", "pdf"),
                           ("a.md", "text"), ("a.zip", "other"),
                           ("noext", "other")]:
            self.assertEqual(works_wall.kind_for_filename(name), kind, name)


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.env = WorksEnv(self)

    def test_scan_incremental_add_update_remove(self):
        env = self.env
        stats = env.index.scan()
        # 7 件: png/md/extra.jpg/mp4/txt/pdf/zip; 隐藏与逃逸链接不算
        self.assertEqual((stats["added"], stats["total"]), (7, 7))
        names = {e["filename"] for e in env.index.entries()}
        self.assertNotIn("part0", names)
        self.assertNotIn(".hidden.txt", names)
        self.assertNotIn("evil-link.txt", names)
        # 第二次扫描: 全 unchanged, 索引文件不重写
        mtime_before = os.stat(env.index_file).st_mtime_ns
        stats = env.index.scan()
        self.assertEqual((stats["added"], stats["updated"],
                          stats["removed"], stats["unchanged"]),
                         (0, 0, 0, 7))
        self.assertEqual(os.stat(env.index_file).st_mtime_ns, mtime_before)
        # 改一件 (大小+mtime 变) -> updated 1
        target = os.path.join(env.deliveries, "11号技师", "notes.txt")
        write_file(target, b"hello works, longer\n", env.t_new)
        stats = env.index.scan()
        self.assertEqual((stats["added"], stats["updated"],
                          stats["removed"]), (0, 1, 0))
        # 加一件 -> added 1; 删一件 -> removed 1
        write_file(os.path.join(env.deliveries, "2号技师", "6-1-song.mp3"),
                   b"ID3fake", env.t_new)
        stats = env.index.scan()
        self.assertEqual((stats["added"], stats["total"]), (1, 8))
        os.remove(os.path.join(env.deliveries, "2号技师", "report.pdf"))
        stats = env.index.scan()
        self.assertEqual((stats["removed"], stats["total"]), (1, 7))

    def test_index_persisted_and_reloaded(self):
        env = self.env
        env.index.scan()
        with open(env.index_file, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["entries"]), 7)
        entry = next(e for e in data["entries"]
                     if e["filename"] == "88-55-cover.png")
        for key in ("id", "worker_label", "worker_id", "filename",
                    "rel_path", "size", "mtime", "kind", "task_code",
                    "status", "indexed_at"):
            self.assertIn(key, entry)
        self.assertEqual(entry["worker_id"], "88")
        self.assertEqual(entry["task_code"], "88-55")
        self.assertEqual(entry["status"], "delivered")
        self.assertEqual(entry["id"],
                         works_wall.work_id_for(entry["rel_path"]))
        # 新实例从持久索引加载, id 稳定
        reloaded = works_wall.WorksIndex(env.deliveries, env.index_file)
        self.assertEqual({e["id"] for e in reloaded.entries()},
                         {e["id"] for e in env.index.entries()})

    def test_filename_association(self):
        env = self.env
        env.index.scan()
        cover = env.by_name("88-55-cover.png")
        self.assertEqual(cover["association_source"], "filename")
        self.assertNotIn("report_id", cover)
        self.assertNotIn("task_summary", cover)
        notes = env.by_name("notes.txt")
        self.assertEqual(notes["association_source"], "none")
        self.assertIsNone(notes["task_code"])
        self.assertEqual(env.by_name("big-pack.zip")["size"],
                         50 * 1024 * 1024)
        meta = env.list_items()["meta"]
        self.assertNotIn("reports_provider", meta)
        self.assertEqual(meta["source_note"], "服务器 交付目录索引")

    def test_maybe_refresh_throttled(self):
        env = WorksEnv(self, rescan_interval=3600)
        first = env.index.maybe_refresh()
        self.assertFalse(first["throttled"])
        self.assertEqual(first["total"], 7)
        write_file(os.path.join(env.deliveries, "2号技师", "late.txt"),
                   b"late")
        second = env.index.maybe_refresh()
        self.assertTrue(second["throttled"])
        self.assertEqual(second["total"], 7)  # 节流期内不重扫
        forced = env.index.scan(force=True)
        self.assertEqual(forced["total"], 8)

    def test_missing_deliveries_dir_keeps_index(self):
        env = self.env
        env.index.scan()
        env.index.deliveries_dir = os.path.join(env.tmp, "gone")
        stats = env.index.scan()
        self.assertFalse(stats["ok"])
        self.assertEqual(stats["total"], 7)  # 挂载抖动不清零


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.env = WorksEnv(self)

    def test_api_requires_session_401(self):
        env = self.env
        env.index.scan()
        work_id = env.by_name("notes.txt")["id"]
        for method, path in [
                ("GET", "/admin/api/works"),
                ("POST", "/admin/api/works/reindex"),
                ("POST", f"/admin/api/works/{work_id}/ticket"),
                ("GET", f"/admin/api/works/{work_id}/text"),
                ("GET", f"/admin/api/works/{work_id}/thumb")]:
            r = env.client.request(method, path)
            self.assertEqual(r.status_code, 401, path)
            r = env.client.request(
                method, path, headers={"Authorization": "Bearer nope"})
            self.assertEqual(r.status_code, 401, path)

    def test_works_page_shell(self):
        r = self.env.client.get("/admin/works")
        self.assertEqual(r.status_code, 200)
        self.assertIn("data-active='works'", r.text)  # 用了 ctx render_shell
        # 现行页面已改「全军团素材库」(素材库/原生产物双 tab),
        # 素材可删除 (二次确认), 旧「作品墙/不能删除」文案已废。
        for needle in ("全军团素材库", "原生产物",
                       "wQ", "wWorker", "wKind", "wFrom", "wTo",
                       "worksGrid", "/admin/api/works",
                       "/admin/api/works/reindex",
                       "重新扫描",
                       "素材可删除"):
            self.assertIn(needle, r.text)
        self.assertNotIn("不能删除", r.text)

    def test_list_filter_search_pagination(self):
        env = self.env
        env.index.scan()
        d = env.list_items()
        self.assertEqual(d["total"], 7)
        self.assertIn("88号技师", d["workers"])
        # 每条带短期票据与预览/下载 URL
        self.assertIn("ticket=", d["items"][0]["stream_url"])
        # 搜索
        self.assertEqual(env.list_items(q="cover")["total"], 1)
        self.assertEqual(env.list_items(q="88-55")["total"], 2)
        # 技师 (label 与 worker_id 都可)
        self.assertEqual(env.list_items(worker="11号技师")["total"], 2)
        self.assertEqual(env.list_items(worker="11")["total"], 2)
        # 类型
        self.assertEqual(env.list_items(kind="image")["total"], 2)
        self.assertEqual(env.list_items(kind="video")["total"], 1)
        self.assertEqual(
            env.client.get("/admin/api/works", params={"kind": "bogus"},
                           headers=AUTH).status_code, 400)
        # 任务号
        self.assertEqual(env.list_items(task_code="11-2")["total"], 1)
        # 日期 (mtime 12-10 三件+zip 共 4, 12-16 三件)
        self.assertEqual(env.list_items(date_from="2026-12-16")["total"], 3)
        self.assertEqual(env.list_items(date_to="2026-12-10")["total"], 4)
        self.assertEqual(env.list_items(
            date_from="2026-12-11", date_to="2026-12-15")["total"], 0)
        # 分页
        page1 = env.list_items(page=1, page_size=3)
        page3 = env.list_items(page=3, page_size=3)
        self.assertEqual((len(page1["items"]), page1["pages"]), (3, 3))
        self.assertEqual(len(page3["items"]), 1)
        ids = {i["id"] for i in page1["items"]}
        self.assertFalse(ids & {i["id"] for i in page3["items"]})

    def test_reindex_endpoint(self):
        env = self.env
        write_file(os.path.join(env.deliveries, "2号技师", "new-one.txt"),
                   b"new")
        r = env.client.post("/admin/api/works/reindex", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["stats"]["added"], 8)
        self.assertEqual(env.list_items(q="new-one")["total"], 1)

    def test_delete_route_requires_auth_and_removes_file(self):
        env = self.env
        env.index.scan()
        item = env.by_name("notes.txt")
        work_id = item["id"]
        # 未鉴权不能删, 文件还在
        r = env.client.post(f"/admin/api/works/{work_id}/delete")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(env.list_items(q="notes.txt")["total"], 1)
        # 鉴权后真删文件 + 移出索引; 重复删 404
        r = env.client.post(f"/admin/api/works/{work_id}/delete",
                            headers=AUTH)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["removed"])
        self.assertFalse(os.path.exists(os.path.join(
            env.deliveries, item["rel_path"])))
        self.assertEqual(env.list_items(q="notes.txt")["total"], 0)
        r = env.client.post(f"/admin/api/works/{work_id}/delete",
                            headers=AUTH)
        self.assertEqual(r.status_code, 404)
        # 前端删除入口带二次确认; 路由清单与实际注册对得上
        self.assertIn("data-wdel", works_wall._WORKS_JS)
        self.assertIn("删除后无法恢复", works_wall._WORKS_JS)
        app_paths = {getattr(rt, "path", "") for rt in env.client.app.routes}
        for entry in works_wall.WORKS_ROUTES:
            self.assertIn(entry.split(" ", 1)[1], app_paths, entry)


class TicketStreamTest(unittest.TestCase):
    def setUp(self):
        self.env = WorksEnv(self)
        self.env.index.scan()

    def _ticket(self, work_id):
        r = self.env.client.post(f"/admin/api/works/{work_id}/ticket",
                                 headers=AUTH)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_ticket_stream_download_and_range(self):
        env = self.env
        video = env.by_name("11-2-final.mp4")
        issued = self._ticket(video["id"])
        self.assertEqual(issued["ttl"], 600)
        # stream inline + 正确 Content-Type, 无需 Bearer
        r = env.client.get(issued["stream_url"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "video/mp4")
        self.assertIn("inline", r.headers["content-disposition"])
        self.assertEqual(r.content, MP4_BYTES)
        # Range 206
        r = env.client.get(issued["stream_url"],
                           headers={"Range": "bytes=4-11"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, MP4_BYTES[4:12])
        self.assertIn(f"bytes 4-11/{len(MP4_BYTES)}",
                      r.headers["content-range"])
        # download attachment
        r = env.client.get(issued["download_url"])
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["content-disposition"])
        self.assertIn("11-2-final.mp4", r.headers["content-disposition"])

    def test_ticket_tamper_expired_wrong_id_missing(self):
        env = self.env
        video = env.by_name("11-2-final.mp4")
        other = env.by_name("notes.txt")
        issued = self._ticket(video["id"])
        ticket = issued["ticket"]
        base = f"/admin/api/works/{video['id']}/stream"
        # 无票据 / 篡改签名 / 拿别的 id 的票据
        self.assertEqual(env.client.get(base).status_code, 403)
        tampered = ticket[:-1] + ("0" if ticket[-1] != "0" else "1")
        self.assertEqual(env.client.get(
            base, params={"ticket": tampered}).status_code, 403)
        self.assertEqual(env.client.get(
            f"/admin/api/works/{other['id']}/stream",
            params={"ticket": ticket}).status_code, 403)
        # 过期票据 (同密钥签发, ttl 为负)
        expired, _ = works_wall.make_ticket(SECRET, video["id"], ttl=-10)
        r = env.client.get(base, params={"ticket": expired})
        self.assertEqual(r.status_code, 403)
        self.assertIn("expired", r.json()["detail"])
        # 单元层验票
        ok, reason = works_wall.verify_ticket(SECRET, video["id"], ticket)
        self.assertTrue(ok)
        ok, reason = works_wall.verify_ticket(
            SECRET, video["id"], ticket, now=time.time() + 10000)
        self.assertEqual((ok, reason), (False, "expired"))

    def test_ticket_for_unknown_work_404(self):
        r = self.env.client.post("/admin/api/works/deadbeef/ticket",
                                 headers=AUTH)
        self.assertEqual(r.status_code, 404)

    def test_secret_file_generated_600_and_reused(self):
        env = WorksEnv(self, ticket_secret=None)
        env.index.scan()
        work_id = env.by_name("notes.txt")["id"]
        r = env.client.post(f"/admin/api/works/{work_id}/ticket",
                            headers=AUTH)
        self.assertEqual(r.status_code, 200)
        secret_file = os.path.join(env.tmp, "svcdata",
                                   "works-ticket-secret.txt")
        self.assertTrue(os.path.isfile(secret_file))
        self.assertEqual(stat.S_IMODE(os.stat(secret_file).st_mode), 0o600)
        # 同一密钥文件复用: 票据能验过 stream
        self.assertEqual(env.client.get(r.json()["stream_url"]).status_code,
                         200)


class TraversalTest(unittest.TestCase):
    def setUp(self):
        self.env = WorksEnv(self)
        self.env.index.scan()

    def test_crafted_index_entry_escaping_is_rejected(self):
        env = self.env
        # 模拟索引被写入逃逸 rel_path (穿越/符号链接逃逸同理)
        evil = {"id": works_wall.work_id_for("../outside.txt"),
                "worker_label": "88号技师", "worker_id": "88",
                "filename": "outside.txt", "rel_path": "../outside.txt",
                "size": 14, "mtime": env.t_new, "kind": "text",
                "task_code": None, "status": "delivered",
                "indexed_at": "2026-12-16T00:00:00+00:00"}
        env.index._entries["../outside.txt"] = evil
        with self.assertRaises(works_wall.WorksPathError):
            env.index.resolve_path(evil)
        issued = env.client.post(
            f"/admin/api/works/{evil['id']}/ticket", headers=AUTH).json()
        for url in (issued["stream_url"], issued["download_url"]):
            r = env.client.get(url)
            self.assertEqual(r.status_code, 403, url)
            self.assertNotIn(b"outside-secret", r.content)
        r = env.client.get(f"/admin/api/works/{evil['id']}/text",
                           headers=AUTH)
        self.assertEqual(r.status_code, 403)


class ThumbTest(unittest.TestCase):
    def setUp(self):
        self.env = WorksEnv(self)
        self.env.index.scan()

    def test_thumb_with_pillow_and_cache(self):
        if works_wall._pillow_image_module() is None:
            self.skipTest("Pillow not installed")
        env = self.env
        cover = env.by_name("88-55-cover.png")
        r = env.client.get(cover["thumb_url"])  # ticket 访问
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        self.assertTrue(r.content.startswith(b"\xff\xd8"))  # JPEG magic
        self.assertEqual(r.headers["x-works-thumb"], "generated")
        self.assertTrue(os.listdir(env.thumb_dir))  # 已缓存
        r = env.client.get(f"/admin/api/works/{cover['id']}/thumb",
                           headers=AUTH)  # Bearer 也可
        self.assertEqual(r.headers["x-works-thumb"], "cache")

    def test_thumb_without_pillow_placeholder_svg(self):
        env = self.env
        cover = env.by_name("88-55-cover.png")
        with mock.patch.object(works_wall, "_pillow_image_module",
                               return_value=None):
            r = env.client.get(cover["thumb_url"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/svg+xml")
        self.assertEqual(r.headers["x-works-thumb"], "placeholder-no-pillow")
        self.assertIn("Pillow", r.text)

    def test_thumb_non_image_and_corrupt_image_placeholder(self):
        env = self.env
        video = env.by_name("11-2-final.mp4")
        r = env.client.get(video["thumb_url"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["x-works-thumb"],
                         "placeholder-non-image")
        if works_wall._pillow_image_module() is not None:
            broken = env.by_name("extra.jpg")  # 假 jpg 字节
            r = env.client.get(broken["thumb_url"])
            self.assertEqual(r.headers["x-works-thumb"],
                             "placeholder-error")


class TextPreviewTest(unittest.TestCase):
    def test_text_endpoint_and_truncation(self):
        env = WorksEnv(self, text_limit=16)
        write_file(os.path.join(env.deliveries, "11号技师", "long.txt"),
                   b"a" * 100)
        env.index.scan()
        long_item = env.by_name("long.txt")
        r = env.client.get(f"/admin/api/works/{long_item['id']}/text",
                           headers=AUTH)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d["truncated"])
        self.assertEqual((d["size"], d["limit"], len(d["text"])),
                         (100, 16, 16))
        # stream 对超限文本只回截断内容 + 提示; download 给全文
        r = env.client.get(long_item["stream_url"])
        self.assertEqual(r.headers.get("x-works-truncated"), "1")
        self.assertIn("已截断", r.text)
        r = env.client.get(long_item["download_url"])
        self.assertEqual(r.content, b"a" * 100)
        # 未超限文本不截断; 非文本 415
        notes = env.by_name("notes.txt")
        d = env.client.get(f"/admin/api/works/{notes['id']}/text",
                           headers=AUTH).json()
        self.assertFalse(d["truncated"])
        self.assertEqual(d["text"], "hello works\n")
        video = env.by_name("11-2-final.mp4")
        self.assertEqual(env.client.get(
            f"/admin/api/works/{video['id']}/text",
            headers=AUTH).status_code, 415)


if __name__ == "__main__":
    unittest.main()


class ChatStateTest(unittest.TestCase):
    """inbox- 附件标注核发送记录: 真发 sent / 孤儿 unsent。"""

    def test_inbox_chat_state(self):
        tmp = tempfile.mkdtemp(prefix="works-chatstate-")
        self.addCleanup(lambda: __import__("shutil").rmtree(
            tmp, ignore_errors=True))
        deliveries = os.path.join(tmp, "deliveries")
        write_file(os.path.join(
            deliveries, "88号技师", "inbox-1-sent.png"), PNG_BYTES)
        write_file(os.path.join(
            deliveries, "88号技师", "inbox-2-orphan.png"), PNG_BYTES)
        write_file(os.path.join(
            deliveries, "88号技师", "88-55-cover.png"), PNG_BYTES)
        log_file = os.path.join(tmp, "private-chat-log.json")
        with open(log_file, "w", encoding="utf-8") as f:
            json.dump({"records": [{
                "kind": "send", "ok": True, "status": "sent",
                "attachments": [{
                    "stored_name": "inbox-1-sent.png",
                    "rel_path": "88号技师/inbox-1-sent.png"}]}]}, f)
        index = works_wall.WorksIndex(
            deliveries, os.path.join(tmp, "index.json"),
            private_chat_file=log_file)
        index.scan()
        by_name = {e["filename"]: e for e in index.entries()}
        self.assertEqual(by_name["inbox-1-sent.png"]["chat_state"],
                         "sent")
        self.assertEqual(by_name["inbox-2-orphan.png"]["chat_state"],
                         "unsent")
        self.assertIsNone(by_name["88-55-cover.png"]["chat_state"])
