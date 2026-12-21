#!/usr/bin/env python3
"""五件套编辑/diff/备份/回滚（five_files）测试：乐观锁、备份先行、
回读校验、回滚、密钥模式拒绝、API 401。Soul 提案审批已删。
临时目录，假 fs_client，不真连技师、不碰 服务器。

运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_five_files -v
"""
import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import five_files as ff

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FakeFsClient:
    """假 fs_client：内存文件表 + 调用流水，备份 ref 唯一可读回。"""

    def __init__(self, files=None):
        self.files = dict(files or {})  # {(wid, path): content}
        self.calls = []                 # [(op, wid, path)]
        self.fail_read = set()
        self.fail_write = set()
        self.fail_backup = set()
        self.corrupt_write = False      # 写后内容被改（回读不符）
        self.backup_counter = 0

    def read(self, wid, path):
        self.calls.append(("read", wid, path))
        if wid in self.fail_read:
            raise RuntimeError("read boom hatch_sess=SECRETVALUE999")
        return self.files.get((wid, path), "")

    def write(self, wid, path, content):
        self.calls.append(("write", wid, path))
        if wid in self.fail_write:
            raise RuntimeError("write boom")
        if self.corrupt_write:
            content = content + "\n（被写坏）"
        self.files[(wid, path)] = content
        return {"ok": True}

    def backup(self, wid, path):
        self.calls.append(("backup", wid, path))
        if wid in self.fail_backup:
            raise RuntimeError("backup boom")
        self.backup_counter += 1
        ref = f"{path}.bak-{self.backup_counter}"
        self.files[(wid, ref)] = self.files.get((wid, path), "")
        return ref

    def stat(self, wid, path):
        self.calls.append(("stat", wid, path))
        return {"size": len(self.files.get((wid, path), ""))}

    def ops(self):
        return [c[0] for c in self.calls]


class FiveFilesBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name,
                                 "five-files-versions.json")
        self.fs = FakeFsClient({
            ("88", "SOUL.md"): "# 灵魂\n\n温柔。\n",
            ("88", "AGENTS.md"): "# AGENTS\n\n守则。\n",
            ("88", "MEMORY.md"): "# 记忆\n",
            ("1", "SOUL.md"): "# 1号灵魂\n",
        })

    def tearDown(self):
        self.tmp.cleanup()

    def save_soul(self, new="# 灵魂\n\n更温柔。\n", **kw):
        base = sha(self.fs.files[("88", "SOUL.md")])
        return ff.save_file("88", "SOUL.md", new, base,
                            fs_client=self.fs, confirm=True,
                            path=self.path, **kw)


class GetAndSaveTest(FiveFilesBase):
    def test_get_file_content_and_sha(self):
        got = ff.get_file("88", "SOUL.md", self.fs)
        self.assertEqual(got["content"], "# 灵魂\n\n温柔。\n")
        self.assertEqual(got["sha256"], sha("# 灵魂\n\n温柔。\n"))
        self.assertEqual(got["size_chars"], len("# 灵魂\n\n温柔。\n"))

    def test_save_backup_before_write_readback_and_version(self):
        result = self.save_soul()
        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        # 顺序：读基线 -> 备份 -> 写 -> 回读
        self.assertEqual(self.fs.ops(),
                         ["read", "backup", "write", "read"])
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n更温柔。\n")
        # 备份是写入前原文
        self.assertEqual(self.fs.files[("88", result["backup_ref"])],
                         "# 灵魂\n\n温柔。\n")
        self.assertEqual(result["sha256"], sha("# 灵魂\n\n更温柔。\n"))
        self.assertEqual(result["prev_sha256"], sha("# 灵魂\n\n温柔。\n"))
        # 版本记录落盘：字段齐、不存全文、文件 600
        versions = ff.list_versions("88", "SOUL.md", path=self.path)
        self.assertEqual(len(versions), 1)
        version = versions[0]
        self.assertEqual(version["id"], result["version"]["id"])
        self.assertEqual(version["worker_id"], "88")
        self.assertEqual(version["file"], "SOUL.md")
        self.assertEqual(version["sha256"], sha("# 灵魂\n\n温柔。\n"))
        self.assertEqual(version["result_sha256"],
                         sha("# 灵魂\n\n更温柔。\n"))
        self.assertEqual(version["backup_ref"], result["backup_ref"])
        self.assertEqual(version["actor"], "admin")
        self.assertTrue(version["ts"])
        self.assertEqual(version["action"], "save")
        self.assertGreaterEqual(version["diff"]["added"], 1)
        self.assertNotIn("content", version)
        self.assertNotIn("full_text", version)
        self.assertLessEqual(len(version["diff"]["preview"]),
                             ff._DIFF_PREVIEW_CHARS + 100)
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_optimistic_lock_conflict_409_no_backup_no_write(self):
        stale_base = sha("# 灵魂\n\n温柔。\n")
        # 他人先改了文件
        self.fs.files[("88", "SOUL.md")] = "# 灵魂\n\n别人改的。\n"
        with self.assertRaises(ff.FiveFilesError) as ctx:
            ff.save_file("88", "SOUL.md", "# 我的版本\n", stale_base,
                         fs_client=self.fs, confirm=True, path=self.path)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["current_sha256"],
                         sha("# 灵魂\n\n别人改的。\n"))
        self.assertEqual(self.fs.ops(), ["read"])  # 不备份不写
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n别人改的。\n")
        self.assertEqual(ff.list_versions(path=self.path), [])
        # base 缺失/格式不对 400
        for bad_base in (None, "", "not-a-sha"):
            with self.assertRaises(ff.FiveFilesError) as ctx:
                ff.save_file("88", "SOUL.md", "x", bad_base,
                             fs_client=self.fs, confirm=True,
                             path=self.path)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_confirm_required_and_no_change_no_write(self):
        base = sha(self.fs.files[("88", "SOUL.md")])
        for confirm in (False, None, "yes", 1):
            with self.assertRaises(ff.FiveFilesError) as ctx:
                ff.save_file("88", "SOUL.md", "新内容", base,
                             fs_client=self.fs, confirm=confirm,
                             path=self.path)
            self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.fs.calls, [])  # 什么都没碰
        same = ff.save_file("88", "SOUL.md", "# 灵魂\n\n温柔。\n", base,
                            fs_client=self.fs, confirm=True,
                            path=self.path)
        self.assertTrue(same["ok"])
        self.assertFalse(same["changed"])
        self.assertEqual(self.fs.ops(), ["read"])
        self.assertEqual(ff.list_versions(path=self.path), [])

    def test_no_fs_client_503_placeholder(self):
        base = sha("x")
        calls = [
            lambda: ff.get_file("88", "SOUL.md", None),
            lambda: ff.preview_save("88", "SOUL.md", "x", None),
            lambda: ff.save_file("88", "SOUL.md", "x", base, None,
                                 confirm=True, path=self.path),
            lambda: ff.rollback("88", "SOUL.md", "ver-x", None,
                                confirm=True, path=self.path),
        ]
        for call in calls:
            with self.assertRaises(ff.FiveFilesError) as ctx:
                call()
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertIn("未注入", str(ctx.exception))

    def test_protocol_disabled_maps_to_503(self):
        class DisabledFs:
            def read(self, wid, path):
                raise RuntimeError(
                    "proto_fs_unavailable: disabled: 协议开关关")

            def write(self, wid, path, content):
                raise RuntimeError("proto_fs_unavailable: disabled")

            def backup(self, wid, path):
                raise RuntimeError("proto_fs_unavailable: disabled")

        with self.assertRaises(ff.FiveFilesError) as ctx:
            ff.get_file("88", "SOUL.md", DisabledFs())
        self.assertEqual(ctx.exception.status_code, 503)

    def test_invalid_file_worker_and_oversize(self):
        for bad_file in ("../SOUL.md", "NOTES.md", "soul.md",
                         "SOUL.md.bak-1", "", None):
            with self.assertRaises(ff.FiveFilesError) as ctx:
                ff.get_file("88", bad_file, self.fs)
            self.assertEqual(ctx.exception.status_code, 400, bad_file)
        with self.assertRaises(ff.FiveFilesError):
            ff.get_file("../88", "SOUL.md", self.fs)
        base = sha(self.fs.files[("88", "SOUL.md")])
        with self.assertRaises(ff.FiveFilesError) as ctx:
            ff.save_file("88", "SOUL.md",
                         "x" * (ff.MAX_CONTENT_BYTES + 1), base,
                         fs_client=self.fs, confirm=True, path=self.path)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.fs.calls, [])

    def test_secret_patterns_rejected_placeholder_allowed(self):
        base = sha(self.fs.files[("88", "SOUL.md")])
        secrets = [
            "key: sk-" + "a" * 32,
            "-----BEGIN RSA PRIVATE KEY-----\nabc",
            "hatch_sess=ABCDEFGH12345678",
            "Authorization: Bearer " + "t" * 32,
            "api_key = 'abcd1234efgh5678'",
            "password: hunter2hunter2",
            "https://user:s3cretpass@example.com/x",
            "AKIA" + "A" * 16,
            "ghp_" + "b" * 36,
        ]
        for content in secrets:
            with self.assertRaises(ff.FiveFilesError, msg=content) as ctx:
                ff.save_file("88", "SOUL.md", content, base,
                             fs_client=self.fs, confirm=True,
                             path=self.path)
            self.assertEqual(ctx.exception.status_code, 422, content)
            # 错误信息不回显密钥原文
            self.assertNotIn("a" * 32, str(ctx.exception))
        self.assertEqual(self.fs.calls, [])  # 拒绝在碰 fs 之前
        # 占位写法不误拦
        ok = ff.save_file(
            "88", "SOUL.md",
            "# 灵魂\n\napi_key = your-api-key-example\n", base,
            fs_client=self.fs, confirm=True, path=self.path)
        self.assertTrue(ok["ok"])
        self.assertEqual(ff.scan_secrets("普通文本，没有密钥。"), [])

    def test_backup_failure_prevents_write(self):
        self.fs.fail_backup = {"88"}
        with self.assertRaises(ff.FiveFilesError) as ctx:
            self.save_soul()
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertNotIn("write", self.fs.ops())
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n温柔。\n")
        self.assertEqual(ff.list_versions(path=self.path), [])

    def test_readback_mismatch_502_version_keeps_backup(self):
        self.fs.corrupt_write = True
        with self.assertRaises(ff.FiveFilesError) as ctx:
            self.save_soul()
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("回读校验失败", str(ctx.exception))
        versions = ff.list_versions("88", "SOUL.md", path=self.path)
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["status"], "readback_failed")
        self.assertEqual(versions[0]["id"],
                         ctx.exception.detail["version_id"])
        # 备份还在，可据此回滚恢复
        self.fs.corrupt_write = False
        rolled = ff.rollback("88", "SOUL.md", versions[0]["id"],
                             fs_client=self.fs, confirm=True,
                             path=self.path)
        self.assertTrue(rolled["changed"])
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n温柔。\n")

    def test_preview_save_diff_and_conflict_flag(self):
        base = sha(self.fs.files[("88", "SOUL.md")])
        preview = ff.preview_save("88", "SOUL.md", "# 灵魂\n\n新。\n",
                                  self.fs, base_sha256=base)
        self.assertTrue(preview["dry_run"])
        self.assertFalse(preview["conflict"])
        self.assertTrue(preview["changed"])
        self.assertIn("+新。", preview["diff"]["preview"])
        self.assertEqual(self.fs.ops(), ["read"])  # 预览不写
        stale = ff.preview_save("88", "SOUL.md", "x", self.fs,
                                base_sha256=sha("旧的"))
        self.assertTrue(stale["conflict"])


class RollbackTest(FiveFilesBase):
    def test_rollback_restores_snapshot_and_backups_current(self):
        saved = self.save_soul()  # 温柔 -> 更温柔，快照=温柔
        version_id = saved["version"]["id"]
        self.fs.calls.clear()
        rolled = ff.rollback("88", "SOUL.md", version_id,
                             fs_client=self.fs, confirm=True,
                             path=self.path)
        self.assertTrue(rolled["changed"])
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n温柔。\n")
        # 顺序：读备份 -> 读当前 -> 备份当前 -> 写 -> 回读
        self.assertEqual(self.fs.ops(),
                         ["read", "read", "backup", "write", "read"])
        self.assertEqual(rolled["restored_sha256"],
                         sha("# 灵魂\n\n温柔。\n"))
        # 回滚前状态（更温柔）被备份成新版本，可撤销回滚
        self.assertEqual(
            self.fs.files[("88", rolled["backup_ref"])],
            "# 灵魂\n\n更温柔。\n")
        versions = ff.list_versions("88", "SOUL.md", path=self.path)
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0]["action"], "rollback")
        self.assertEqual(versions[0]["source_version_id"], version_id)
        undo = ff.rollback("88", "SOUL.md", versions[0]["id"],
                           fs_client=self.fs, confirm=True,
                           path=self.path)
        self.assertTrue(undo["changed"])
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n更温柔。\n")

    def test_rollback_guards(self):
        saved = self.save_soul()
        version_id = saved["version"]["id"]
        # 未 confirm
        with self.assertRaises(ff.FiveFilesError) as ctx:
            ff.rollback("88", "SOUL.md", version_id, self.fs,
                        confirm=False, path=self.path)
        self.assertEqual(ctx.exception.status_code, 400)
        # 版本不存在 / 不属于该 worker / 不属于该 file -> 404
        for wid, name, vid in (("88", "SOUL.md", "ver-nope"),
                               ("1", "SOUL.md", version_id),
                               ("88", "AGENTS.md", version_id)):
            with self.assertRaises(ff.FiveFilesError) as ctx:
                ff.rollback(wid, name, vid, self.fs, confirm=True,
                            path=self.path)
            self.assertEqual(ctx.exception.status_code, 404)
        # 当前已是快照内容：先回滚一次，再回滚同一版本无变化
        ff.rollback("88", "SOUL.md", version_id, self.fs,
                    confirm=True, path=self.path)
        self.fs.calls.clear()
        again = ff.rollback("88", "SOUL.md", version_id, self.fs,
                            confirm=True, path=self.path)
        self.assertFalse(again["changed"])
        self.assertNotIn("write", self.fs.ops())

    def test_rollback_tampered_backup_aborts(self):
        saved = self.save_soul()
        # 备份被改坏
        self.fs.files[("88", saved["backup_ref"])] = "被改坏的备份"
        self.fs.calls.clear()
        with self.assertRaises(ff.FiveFilesError) as ctx:
            ff.rollback("88", "SOUL.md", saved["version"]["id"],
                        self.fs, confirm=True, path=self.path)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("备份内容校验失败", str(ctx.exception))
        self.assertNotIn("write", self.fs.ops())
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n更温柔。\n")  # 当前未动


class StoreTest(FiveFilesBase):
    def test_env_path_and_missing_file_empty(self):
        env_path = os.path.join(self.tmp.name, "env-versions.json")
        old = os.environ.get("MUSEHUB_FIVE_FILES_FILE")
        os.environ["MUSEHUB_FIVE_FILES_FILE"] = env_path
        try:
            self.assertEqual(ff.store_path(), env_path)
            self.assertEqual(ff.load_store()["versions"], [])
            self.assertFalse(os.path.exists(env_path))  # 读不造文件
        finally:
            if old is None:
                os.environ.pop("MUSEHUB_FIVE_FILES_FILE", None)
            else:
                os.environ["MUSEHUB_FIVE_FILES_FILE"] = old
        self.assertEqual(ff.DEFAULT_STORE_FILE,
                         "/svcdata/five-files-versions.json")

    def test_corrupt_store_raises_and_not_overwritten(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{不是 JSON")
        with self.assertRaises(ff.FiveFilesError) as ctx:
            ff.list_versions(path=self.path)
        self.assertEqual(ctx.exception.status_code, 500)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{不是 JSON")  # 未被覆盖


@unittest.skipUnless(HAS_FASTAPI, "fastapi unavailable")
class ApiTest(FiveFilesBase):
    def make_client(self, fs="default", extra_ctx=None):
        app = FastAPI()

        def check_session(authorization):
            if authorization != "Bearer good-token":
                raise HTTPException(status_code=401,
                                    detail="bad session token")
            return "good-token"

        ctx = {"check_session": check_session,
               "get_workers": lambda: {
                   "88": {"label": "88号技师"},
                   "1": {"label": "1号技师"}},
               "fs_client": self.fs if fs == "default" else fs,
               "five_files_file": self.path}
        ctx.update(extra_ctx or {})
        info = ff.register_five_files_admin(app, ctx)
        return TestClient(app), info

    def setUp(self):
        super().setUp()
        self.client, self.info = self.make_client()
        self.auth = {"Authorization": "Bearer good-token"}

    def test_api_requires_session_401(self):
        for method, path in [
                ("GET", "/admin/api/five-files"),
                ("GET", "/admin/api/five-files/88"),
                ("GET", "/admin/api/five-files/88/SOUL.md"),
                ("POST", "/admin/api/five-files/88/SOUL.md/save"),
                ("GET", "/admin/api/five-files/88/SOUL.md/versions"),
                ("GET", "/admin/api/five-files/88/versions"),
                ("POST", "/admin/api/five-files/88/SOUL.md/rollback"),
                ("POST", "/admin/api/five-files/88/rollback")]:
            r = self.client.request(method, path, json={})
            self.assertEqual(r.status_code, 401, f"{method} {path}")
            r = self.client.request(
                method, path, json={},
                headers={"Authorization": "Bearer nope"})
            self.assertEqual(r.status_code, 401, f"{method} {path}")
        self.assertEqual(self.fs.calls, [])

    def test_list_preview_and_get_file_api(self):
        d = self.client.get("/admin/api/five-files",
                            headers=self.auth).json()
        self.assertEqual([w["worker_id"] for w in d["workers"]],
                         ["88", "1"])
        self.assertEqual(d["files"], list(ff.FIVE_FILES))
        self.assertTrue(d["fs_configured"])
        d = self.client.get("/admin/api/five-files/88",
                            headers=self.auth).json()
        self.assertEqual([f["file"] for f in d["files"]],
                         list(ff.FIVE_FILES))
        soul = d["files"][0]
        self.assertTrue(soul["ok"])
        self.assertEqual(soul["sha256"], sha("# 灵魂\n\n温柔。\n"))
        self.assertIn("温柔", soul["preview"])
        r = self.client.get("/admin/api/five-files/88/SOUL.md",
                            headers=self.auth)
        self.assertEqual(r.json()["content"], "# 灵魂\n\n温柔。\n")
        r = self.client.get("/admin/api/five-files/88/NOTES.md",
                            headers=self.auth)
        self.assertEqual(r.status_code, 400)

    def test_save_preview_confirm_conflict_versions_rollback_api(self):
        base = sha("# 灵魂\n\n温柔。\n")
        url = "/admin/api/five-files/88/SOUL.md/save"
        # dry_run 只回 diff
        r = self.client.post(url, headers=self.auth, json={
            "content": "# 灵魂\n\n更温柔。\n", "base_sha256": base,
            "dry_run": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["dry_run"])
        self.assertIn("+更温柔。", r.json()["diff"]["preview"])
        self.assertNotIn("write", self.fs.ops())
        # 未 confirm 400
        r = self.client.post(url, headers=self.auth, json={
            "content": "# 灵魂\n\n更温柔。\n", "base_sha256": base})
        self.assertEqual(r.status_code, 400)
        # confirm 保存
        r = self.client.post(url, headers=self.auth, json={
            "content": "# 灵魂\n\n更温柔。\n", "base_sha256": base,
            "confirm": True})
        self.assertEqual(r.status_code, 200)
        version_id = r.json()["version"]["id"]
        ops = self.fs.ops()
        self.assertLess(ops.index("backup"), ops.index("write"))
        # 旧 base 再存 -> 409
        r = self.client.post(url, headers=self.auth, json={
            "content": "# 覆盖\n", "base_sha256": base,
            "confirm": True})
        self.assertEqual(r.status_code, 409)
        # 密钥内容 -> 422
        r = self.client.post(url, headers=self.auth, json={
            "content": "sk-" + "a" * 32,
            "base_sha256": sha("# 灵魂\n\n更温柔。\n"),
            "confirm": True})
        self.assertEqual(r.status_code, 422)
        # versions 两条路径
        for path in ("/admin/api/five-files/88/SOUL.md/versions",
                     "/admin/api/five-files/88/versions?file=SOUL.md",
                     "/admin/api/five-files/88/versions"):
            d = self.client.get(path, headers=self.auth).json()
            self.assertEqual(len(d["versions"]), 1, path)
        # rollback
        r = self.client.post(
            "/admin/api/five-files/88/SOUL.md/rollback",
            headers=self.auth,
            json={"version_id": version_id, "confirm": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.fs.files[("88", "SOUL.md")],
                         "# 灵魂\n\n温柔。\n")

    def test_no_fs_api_503(self):
        client, info = self.make_client(fs=None)
        self.assertFalse(info["fs_configured"])
        for method, path, body in [
                ("GET", "/admin/api/five-files/88", None),
                ("GET", "/admin/api/five-files/88/SOUL.md", None),
                ("POST", "/admin/api/five-files/88/SOUL.md/save",
                 {"content": "x", "base_sha256": sha("x"),
                  "confirm": True}),
                ("POST", "/admin/api/five-files/88/SOUL.md/rollback",
                 {"version_id": "ver-x", "confirm": True})]:
            r = client.request(method, path, json=body,
                               headers=self.auth)
            self.assertEqual(r.status_code, 503, f"{method} {path}")
    def test_routes_registered_and_modal_fragment(self):
        # owner 2026-12-16: 设置页五件套卡已撤, 卡片/私聊直接弹窗
        # (soul_modal), 后端接口保留给弹窗用。
        app_paths = {getattr(rt, "path", "")
                     for rt in self.client.app.routes}
        for entry in ff.FIVE_FILES_ROUTES:
            _method, path = entry.split(" ", 1)
            self.assertIn(path, app_paths, entry)
        self.assertFalse(hasattr(ff, "render_five_files_card"))
        import soul_modal
        modal = soul_modal.render_soul_modal()
        for needle in ("灵魂与文件", "openSoulFiles", "soulOverlay",
                       "soulEditor", "保存", "版本历史", "重读",
                       "编辑", "预览", "对比",
                       "/admin/api/five-files",
                       "SOUL.md", "IDENTITY.md", "USER.md",
                       "AGENTS.md", "MEMORY.md", "dry_run",
                       # 桌面居中大弹窗 (手机端就是桌面端等比缩放, 无底部 sheet)
                       "height:min(86dvh,900px)", "align-items:center",
                       "max-width:880px"):
            self.assertIn(needle, modal)
        # 技师页与私聊页都嵌弹窗, 且不再跳转设置页五件套
        import chats_page
        import members_page
        for body, js in ((members_page.MEMBERS_BODY,
                          members_page.MEMBERS_JS),
                         (chats_page.CHATS_BODY, chats_page.CHATS_JS)):
            self.assertIn("soulOverlay", body)
            self.assertIn("openSoulFiles", js)
            self.assertNotIn("five_worker", js)
            self.assertNotIn("fiveFilesCard", body + js)



class SoulModalTest(unittest.TestCase):
    """弹窗片段与双页嵌入（不依赖 fastapi）。"""

    def test_modal_fragment_and_pages(self):
        self.assertFalse(hasattr(ff, "render_five_files_card"))
        import soul_modal
        modal = soul_modal.render_soul_modal()
        for needle in ("灵魂与文件", "openSoulFiles", "soulOverlay",
                       "soulEditor", "保存", "版本历史", "重读",
                       "/admin/api/five-files",
                       "SOUL.md", "MEMORY.md", "dry_run",
                       "height:min(86dvh,900px)", "align-items:center",
                       "max-width:880px"):
            self.assertIn(needle, modal)
        import chats_page
        import members_page
        for body, js in ((members_page.MEMBERS_BODY,
                          members_page.MEMBERS_JS),
                         (chats_page.CHATS_BODY, chats_page.CHATS_JS)):
            self.assertIn("soulOverlay", body)
            self.assertIn("openSoulFiles", js)
            self.assertNotIn("five_worker", js)
            self.assertNotIn("fiveFilesCard", body + js)


if __name__ == "__main__":
    unittest.main()
