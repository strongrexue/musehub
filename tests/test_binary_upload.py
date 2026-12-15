#!/usr/bin/env python3
"""二进制并行分片上传本地测试: /upload-bin-init/chunk/status/
complete (intervals 为 [start, end) 半开区间) + 旧 base64 接口
兼容。假账号/假 key, 临时目录, 不碰真实环境。
运行: PYTHONPATH=/tmp/pylibs:$PWD python3 -m unittest tests.test_binary_upload -v
(与 test_direct_mode 各自独立进程跑: 两边都在 import 前设 env
搭临时环境, 同进程同跑会互相串环境。)
"""
import base64
import hashlib
import json
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

TMP = tempfile.mkdtemp(prefix="musehub-binup-test-")
PKG = os.path.join(TMP, "leader")
os.makedirs(PKG)
with open(os.path.join(PKG, "VERSION"), "w") as f:
    f.write("9.9.9-test\n")
with open(os.path.join(PKG, "install.py"), "w") as f:
    f.write("# dummy\n")
DELIVERIES = os.path.join(TMP, "deliveries")
for label in ("1号技师", "88号技师"):
    os.makedirs(os.path.join(DELIVERIES, label))
SCRIPTS = os.path.join(TMP, "worker-scripts")
os.makedirs(SCRIPTS)
for name in ("musehub-reportd.sh", "musehub-uploadd.sh", "pmo-peek.sh"):
    with open(os.path.join(SCRIPTS, name), "w") as f:
        f.write('#!/bin/bash\nSENDER="__MUSEHUB_URL__"\n'
                'PROXY=""\n# __WORKER_LABEL__\n')

SEND_KEY = "test-send-key-not-real-0123456789abcdef"
GLOBAL_KEY = "test-global-key-not-real-0123456789abcd"
PUBLIC_URL = "https://musehub.example.invalid:18443"
for k, v in {
    "PMO_SEND_KEY_FILE": os.path.join(TMP, "send-key.txt"),
    "PMO_UPLOAD_KEY_FILE": os.path.join(TMP, "upload-key.txt"),
    "PMO_WORKERS_FILE": os.path.join(TMP, "workers.json"),
    "PMO_ACCOUNTS_FILE": os.path.join(TMP, "accounts.json"),
    "PMO_LEADER_FILE": os.path.join(TMP, "leader.json"),
    "PMO_LEADER_TOKENS_FILE": os.path.join(TMP, "leader-tokens.json"),
    "PMO_ONBOARD_TOKENS_FILE": os.path.join(TMP, "onboard-tokens.json"),
    "PMO_ACCESS_FILE": os.path.join(TMP, "access.json"),
    "PMO_LEADER_PACKAGE_DIR": PKG,
    "DELIVERIES_DIR": DELIVERIES,
    "PMO_SENDER_URL": "http://musehub-tailnet.test:18611",
    "PMO_TUNNEL_PROXY": "http://proxy.test:3130",
    "PMO_ACCESS_MODE": "direct",
    "PMO_PUBLIC_URL": PUBLIC_URL,
    "PMO_ADMIN_SETTINGS_FILE": os.path.join(TMP, "admin-settings.json"),
    "PMO_LOGIN_TOKENS_FILE": os.path.join(TMP, "login-tokens.json"),
    "PMO_PROXY_TEST_FILE": os.path.join(TMP, "proxy-test.json"),
    "PMO_SEND_STATS_FILE": os.path.join(TMP, "send-stats.json"),
    "PMO_REPORTS_STATE_FILE": os.path.join(TMP, "reports-state.json"),
    "PMO_REPLIES_STATE_FILE": os.path.join(TMP, "replies-state.json"),
    "PMO_WORKER_SCRIPTS_DIR": SCRIPTS,
}.items():
    os.environ[k] = v
with open(os.environ["PMO_SEND_KEY_FILE"], "w") as f:
    f.write(SEND_KEY)
with open(os.environ["PMO_UPLOAD_KEY_FILE"], "w") as f:
    f.write(GLOBAL_KEY)
with open(os.environ["PMO_ACCOUNTS_FILE"], "w") as f:
    json.dump([{"id": "acc-leader", "label": "leader-acc",
                "profile": "acc-leader", "enabled": True},
               {"id": "acc-w1", "label": "w1-acc",
                "profile": "acc-w1", "enabled": True}], f)
with open(os.environ["PMO_LEADER_FILE"], "w") as f:
    json.dump({"account_id": "acc-leader", "label": "leader-acc",
               "notes": ""}, f)


def write_workers():
    workers = [{"id": "1", "label": "1号技师", "account_id": "acc-w1",
                "proxy": None},
               {"id": "88", "label": "88号技师", "account_id": "",
                "proxy": None}]
    with open(os.environ["PMO_WORKERS_FILE"], "w") as f:
        json.dump({"workers": workers}, f)


write_workers()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import owner_send_service as svc  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

internal = TestClient(svc.app)
public = TestClient(svc.public_app)
svc.MANAGER.send = lambda wid, msg: {"ok": True, "verified": True}
svc.MANAGER.send_to_leader = lambda aid, label, msg: {"ok": True}
svc.MANAGER.wake_account = lambda wid: {"ok": True, "wake_ok": True}

LABEL = "1号技师"
PIECE = 64 * 1024


def bearer(key):
    return {"Authorization": "Bearer " + key}


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def pieces_of(data, size=PIECE):
    return [(i, data[i:i + size]) for i in range(0, len(data), size)]


class BinaryUploadTest(unittest.TestCase):
    def setUp(self):
        svc._rate_store.clear()
        write_workers()
        svc.save_access_config("direct", PUBLIC_URL)
        for p in (os.environ["PMO_LEADER_TOKENS_FILE"],
                  os.environ["PMO_ONBOARD_TOKENS_FILE"]):
            if os.path.exists(p):
                os.remove(p)
        for label in ("1号技师", "88号技师"):
            d = os.path.join(DELIVERIES, label)
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)

    def onboard_key(self, wid="1", label=LABEL):
        token = svc._issue_onboard_token(wid, label)
        r = public.post("/onboard", json={"token": token})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["upload_key"]

    # ---- 二进制接口小封装 (默认走 public_app, 模拟公网直连) ----
    def bin_init(self, key, data, filename="movie.bin",
                 upload_id="bin-test-1", size=None, sha=None,
                 label=LABEL, client=None):
        return (client or public).post("/upload-bin-init",
                                       headers=bearer(key), json={
            "worker": label, "filename": filename,
            "upload_id": upload_id,
            "size": len(data) if size is None else size,
            "sha256": sha256_hex(data) if sha is None else sha})

    def bin_chunk(self, key, upload_id, offset, piece, sha=None,
                  label=LABEL, client=None, headers=None):
        h = bearer(key)
        h["Content-Type"] = "application/octet-stream"
        if sha is not False:
            h["X-Chunk-Sha256"] = sha256_hex(piece) if sha is None else sha
        if headers:
            h.update(headers)
        return (client or public).post(
            "/upload-bin-chunk", headers=h, content=piece,
            params={"worker": label, "upload_id": upload_id,
                    "offset": str(offset)})

    def bin_status(self, key, upload_id="bin-test-1", label=LABEL):
        return public.post("/upload-bin-status", headers=bearer(key),
                           json={"worker": label,
                                 "upload_id": upload_id})

    def bin_complete(self, key, data, filename="movie.bin",
                     upload_id="bin-test-1", label=LABEL):
        return public.post("/upload-bin-complete", headers=bearer(key),
                           json={"worker": label, "filename": filename,
                                 "upload_id": upload_id,
                                 "size": len(data),
                                 "sha256": sha256_hex(data)})

    def delivered(self, filename, label=LABEL):
        with open(os.path.join(DELIVERIES, label, filename), "rb") as f:
            return f.read()

    # ---------- 配额/TTL 默认值 ----------
    def test_quota_and_ttl_defaults(self):
        if "PMO_MAX_FILE_BYTES" not in os.environ:
            self.assertEqual(svc.MAX_FILE_BYTES, 16 * 1024 ** 3)
        self.assertEqual(svc.CHUNK_TTL_S, 7 * 24 * 3600)
        self.assertEqual(svc.BIN_CHUNK_MAX, 8 * 1024 * 1024)
        # 旧分片 total_chunks 封顶随 16GiB 配额放大到 65536
        self.assertEqual(svc._chunk_total_max(), 65536)
        for route in ("/upload-bin-init", "/upload-bin-chunk",
                      "/upload-bin-status", "/upload-bin-complete"):
            self.assertIn(("POST", route), svc.PUBLIC_ROUTES)
        self.assertEqual(svc.BODY_LIMITS["/upload-bin-chunk"],
                         8 * 1024 * 1024)
        for route in ("/upload-bin-init", "/upload-bin-status",
                      "/upload-bin-complete"):
            self.assertEqual(svc.BODY_LIMITS[route], 64 * 1024)

    # ---------- init + 乱序并行片 + complete 拼回一致 ----------
    def test_parallel_out_of_order_complete(self):
        key = self.onboard_key()
        data = random.Random(42).randbytes(PIECE * 9 + 12345)
        r = self.bin_init(key, data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"ok": True, "received": [],
                                    "size": len(data),
                                    "received_bytes": 0})
        # 暂存: meta.json + sparse data.part (逻辑大小 = size)
        cdir = svc._chunk_dir(LABEL, "bin-test-1")
        self.assertTrue(os.path.isfile(os.path.join(cdir, "meta.json")))
        self.assertEqual(os.path.getsize(os.path.join(cdir, "data.part")),
                         len(data))
        pieces = pieces_of(data)
        random.Random(7).shuffle(pieces)  # 乱序

        def send(piece):
            offset, blob = piece
            client = TestClient(svc.public_app)  # 每线程一个 client
            return self.bin_chunk(key, "bin-test-1", offset, blob,
                                  client=client)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for r in pool.map(send, pieces):
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["ok"])
        r = self.bin_status(key)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["received"], [[0, len(data)]])
        self.assertEqual(r.json()["received_bytes"], len(data))
        r = self.bin_complete(key, data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"ok": True,
                                    "path": LABEL + "/movie.bin",
                                    "size": len(data)})
        self.assertEqual(self.delivered("movie.bin"), data)
        self.assertFalse(os.path.exists(cdir))  # 暂存已清
        # 重复 complete: 暂存已清 -> 404, 不重复落盘
        r = self.bin_complete(key, data)
        self.assertEqual(r.status_code, 404)

    # ---------- 断点续传: 重 init 返回 intervals, 只补缺 ----------
    def test_resume_only_missing(self):
        key = self.onboard_key()
        data = random.Random(1).randbytes(PIECE * 6)
        pieces = pieces_of(data)
        self.assertEqual(self.bin_init(key, data).status_code, 200)
        # 先传第 0、1、3 片 (中间留缺口)
        for idx in (0, 1, 3):
            offset, blob = pieces[idx]
            r = self.bin_chunk(key, "bin-test-1", offset, blob)
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["received_bytes"], PIECE * 3)
        # "断线重连": 同参数重 init 拿 intervals
        r = self.bin_init(key, data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["received"],
                         [[0, PIECE * 2], [PIECE * 3, PIECE * 4]])
        self.assertEqual(r.json()["received_bytes"], PIECE * 3)
        # complete 缺片: 回 missing intervals, 不落盘
        r = self.bin_complete(key, data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["ok"])
        self.assertEqual(r.json()["missing"],
                         [[PIECE * 2, PIECE * 3], [PIECE * 4, PIECE * 6]])
        # 只补缺的片
        for idx in (2, 4, 5):
            offset, blob = pieces[idx]
            r = self.bin_chunk(key, "bin-test-1", offset, blob)
            self.assertEqual(r.status_code, 200, r.text)
        r = self.bin_complete(key, data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(self.delivered("movie.bin"), data)
        # 同 upload_id 参数冲突 -> 409 (新开一个再试冲突)
        self.assertEqual(self.bin_init(key, data,
                                       upload_id="bin-test-2").status_code,
                         200)
        r = self.bin_init(key, data, upload_id="bin-test-2",
                          sha=sha256_hex(b"other"))
        self.assertEqual(r.status_code, 409)
        r = self.bin_init(key, data, upload_id="bin-test-2",
                          filename="other.bin")
        self.assertEqual(r.status_code, 409)
        r = self.bin_init(key, data, upload_id="bin-test-2",
                          size=len(data) + 1)
        self.assertEqual(r.status_code, 409)

    # ---------- 片哈希错拒 / 缺哈希头拒 ----------
    def test_chunk_hash_mismatch_rejected(self):
        key = self.onboard_key()
        data = random.Random(2).randbytes(PIECE * 2)
        self.assertEqual(self.bin_init(key, data).status_code, 200)
        offset, blob = pieces_of(data)[0]
        r = self.bin_chunk(key, "bin-test-1", offset, blob,
                           sha=sha256_hex(b"not-this-piece"))
        self.assertEqual(r.status_code, 400)
        r = self.bin_chunk(key, "bin-test-1", offset, blob, sha=False)
        self.assertEqual(r.status_code, 400)
        r = self.bin_chunk(key, "bin-test-1", offset, blob, sha="zz")
        self.assertEqual(r.status_code, 400)
        # 坏片不记 intervals
        r = self.bin_status(key)
        self.assertEqual(r.json()["received"], [])
        self.assertEqual(r.json()["received_bytes"], 0)

    # ---------- offset 越界拒 ----------
    def test_offset_out_of_range_rejected(self):
        key = self.onboard_key()
        data = random.Random(3).randbytes(PIECE + 100)
        # 未 init 先发片 -> 404
        r = self.bin_chunk(key, "bin-nope", 0, data[:100])
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.bin_init(key, data).status_code, 200)
        cases = [
            (len(data), b"x"),            # offset == size
            (len(data) - 10, b"x" * 20),  # 尾部越界
            (len(data) + 10 ** 6, b"x"),  # offset 远超 size
        ]
        for offset, blob in cases:
            r = self.bin_chunk(key, "bin-test-1", offset, blob)
            self.assertEqual(r.status_code, 400, (offset, r.text))
        for bad_offset in ("-1", "abc", "1.5", "1e3", "9" * 30, ""):
            r = public.post("/upload-bin-chunk", headers={
                **bearer(key),
                "X-Chunk-Sha256": sha256_hex(b"x")},
                content=b"x",
                params={"worker": LABEL, "upload_id": "bin-test-1",
                        "offset": bad_offset})
            self.assertEqual(r.status_code, 400, bad_offset)
        # 空片拒
        r = self.bin_chunk(key, "bin-test-1", 0, b"")
        self.assertEqual(r.status_code, 400)
        # 全程没有记进 intervals
        self.assertEqual(self.bin_status(key).json()["received"], [])

    # ---------- 配额超限拒 / size 不合法 ----------
    def test_quota_exceeded_rejected(self):
        key = self.onboard_key()
        data = b"y" * 2048
        old = svc.MAX_FILE_BYTES
        try:
            svc.MAX_FILE_BYTES = 1024
            r = self.bin_init(key, data)
            self.assertEqual(r.status_code, 413, r.text)
            r = self.bin_init(key, data, size=0,
                              sha=sha256_hex(b""))
            self.assertEqual(r.status_code, 400)
            r = self.bin_init(key, data, size=-5)
            self.assertEqual(r.status_code, 400)
            r = self.bin_init(key, data, size="2048")
            self.assertEqual(r.status_code, 400)
        finally:
            svc.MAX_FILE_BYTES = old

    # ---------- 公网白名单可达 + 专属 key 只认本人 ----------
    def test_public_whitelist_and_worker_key_scope(self):
        key1 = self.onboard_key("1", LABEL)
        key88 = self.onboard_key("88", "88号技师")
        # 无 key 打公网: 到达后端报 401, 不是被守卫 404 关掉
        for route in ("/upload-bin-init", "/upload-bin-status",
                      "/upload-bin-complete"):
            r = public.post(route, json={"worker": LABEL})
            self.assertEqual(r.status_code, 401, route)
        r = public.post("/upload-bin-chunk", content=b"x",
                        params={"worker": LABEL, "upload_id": "u1",
                                "offset": "0"})
        self.assertEqual(r.status_code, 401)
        # 绕过样本仍被守卫拒
        for path in ("/upload-bin-init/", "/UPLOAD-BIN-INIT",
                     "/upload-bin-initXYZ"):
            r = public.post(path, headers=bearer(key1),
                            json={"worker": LABEL})
            self.assertEqual(r.status_code, 404, path)
        r = public.get("/upload-bin-status", headers=bearer(key1))
        self.assertIn(r.status_code, (404, 405))
        # 专属 key 只认本人: 88 的 key 冒充 1 号写 -> 403
        data = random.Random(4).randbytes(1000)
        r = self.bin_init(key88, data, label=LABEL)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.bin_init(key1, data).status_code, 200)
        r = self.bin_chunk(key88, "bin-test-1", 0, data, label=LABEL)
        self.assertEqual(r.status_code, 403)
        r = self.bin_status(key88, label=LABEL)
        self.assertEqual(r.status_code, 403)
        r = self.bin_complete(key88, data, label=LABEL)
        self.assertEqual(r.status_code, 403)
        # 旧全局 key 作废, 二进制口同样不认
        r = self.bin_init(GLOBAL_KEY, data, upload_id="bin-test-g")
        self.assertEqual(r.status_code, 401)
        # 内网口同样可用
        r = self.bin_status(key1)
        self.assertEqual(r.status_code, 200)
        r = internal.post("/upload-bin-status", headers=bearer(key1),
                          json={"worker": LABEL,
                                "upload_id": "bin-test-1"})
        self.assertEqual(r.status_code, 200)

    # ---------- complete 全文件哈希错: 拒 + 保留暂存可修正 ----------
    def test_complete_hash_mismatch_keeps_staging(self):
        key = self.onboard_key()
        data = random.Random(5).randbytes(PIECE * 2)
        pieces = pieces_of(data)
        self.assertEqual(self.bin_init(key, data).status_code, 200)
        # 第 0 片传错内容 (片哈希与错内容自洽, 服务端收下)
        wrong = bytes([pieces[0][1][0] ^ 0xFF]) + pieces[0][1][1:]
        self.assertEqual(self.bin_chunk(
            key, "bin-test-1", pieces[0][0], wrong).status_code, 200)
        self.assertEqual(self.bin_chunk(
            key, "bin-test-1", pieces[1][0], pieces[1][1]).status_code,
            200)
        r = self.bin_complete(key, data)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertFalse(os.path.exists(
            os.path.join(DELIVERIES, LABEL, "movie.bin")))
        # 暂存保留, 重发正确片覆盖后再 complete 成功
        self.assertEqual(self.bin_status(key).status_code, 200)
        self.assertEqual(self.bin_chunk(
            key, "bin-test-1", pieces[0][0], pieces[0][1]).status_code,
            200)
        r = self.bin_complete(key, data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.delivered("movie.bin"), data)

    # ---------- 磁盘空间不足 507 ----------
    def test_disk_full_507(self):
        key = self.onboard_key()
        data = b"z" * 4096
        fake = mock.Mock(free=0)
        with mock.patch.object(svc.shutil, "disk_usage",
                               return_value=fake):
            r = self.bin_init(key, data)
        self.assertEqual(r.status_code, 507, r.text)

    # ---------- upload_id / filename 清洗 ----------
    def test_upload_id_and_filename_validation(self):
        key = self.onboard_key()
        data = b"w" * 100
        for bad_id in ("../x", "..", ".hidden", "a" * 129, "中文id",
                       "a/b", ""):
            r = self.bin_init(key, data, upload_id=bad_id)
            self.assertEqual(r.status_code, 400, bad_id)
        for bad_name in ("../evil.bin", "a/b.bin", ".chunks", ""):
            r = self.bin_init(key, data, filename=bad_name)
            self.assertEqual(r.status_code, 400, bad_name)
        r = self.bin_init(key, data, sha="not-hex")
        self.assertEqual(r.status_code, 400)
        # status 不存在的 upload -> 404
        r = self.bin_status(key, upload_id="bin-missing")
        self.assertEqual(r.status_code, 404)

    # ---------- 单片超 8MiB body 上限 413 ----------
    def test_chunk_body_limit(self):
        key = self.onboard_key()
        blob = b"x" * (8 * 1024 * 1024 + 1)
        r = public.post("/upload-bin-chunk", headers={
            **bearer(key), "X-Chunk-Sha256": sha256_hex(blob)},
            content=blob,
            params={"worker": LABEL, "upload_id": "bin-test-1",
                    "offset": "0"})
        self.assertEqual(r.status_code, 413)

    # ---------- prune 覆盖二进制暂存 (meta mtime, 7 天) ----------
    def test_prune_covers_binary_staging(self):
        key = self.onboard_key()
        data = b"p" * 1000
        self.assertEqual(self.bin_init(key, data,
                                       upload_id="bin-old").status_code,
                         200)
        cdir = svc._chunk_dir(LABEL, "bin-old")
        old = time.time() - svc.CHUNK_TTL_S - 3600
        os.utime(os.path.join(cdir, "meta.json"), (old, old))
        # 新 init 顺手 prune: 过期暂存被清, 新的不受影响
        self.assertEqual(self.bin_init(key, data,
                                       upload_id="bin-new").status_code,
                         200)
        self.assertFalse(os.path.exists(cdir))
        self.assertEqual(self.bin_status(key, "bin-old").status_code,
                         404)
        self.assertEqual(self.bin_status(key, "bin-new").status_code,
                         200)

    # ---------- 与旧协议同 upload_id 互斥 ----------
    def test_legacy_and_binary_upload_id_exclusive(self):
        key = self.onboard_key()
        data = b"q" * 1000
        # 二进制占住 upload_id 后, 旧分片同 id -> 409
        self.assertEqual(self.bin_init(key, data).status_code, 200)
        r = public.post("/upload-chunk", headers=bearer(key), json={
            "worker": LABEL, "filename": "movie.bin",
            "upload_id": "bin-test-1", "chunk_index": 0,
            "total_chunks": 1,
            "content_base64": base64.b64encode(data).decode()})
        self.assertEqual(r.status_code, 409)
        # 旧分片占住后, 二进制 init 同 id -> 409
        r = public.post("/upload-chunk", headers=bearer(key), json={
            "worker": LABEL, "filename": "legacy.bin",
            "upload_id": "legacy-1", "chunk_index": 0,
            "total_chunks": 1,
            "content_base64": base64.b64encode(data).decode()})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.bin_init(key, data, filename="legacy.bin",
                          upload_id="legacy-1")
        self.assertEqual(r.status_code, 409)

    # ---------- 旧 base64 接口仍通 ----------
    def test_legacy_base64_still_works(self):
        key = self.onboard_key()
        # /upload 整文件
        r = public.post("/upload", headers=bearer(key), json={
            "worker": LABEL, "filename": "small.txt",
            "content_base64": base64.b64encode(b"hello").decode()})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.delivered("small.txt"), b"hello")
        # /upload-chunk + /upload-complete 分片
        data = random.Random(6).randbytes(1024 * 1024 + 777)
        chunks = [data[i:i + 1024 * 1024]
                  for i in range(0, len(data), 1024 * 1024)]
        for i, c in enumerate(chunks):
            r = public.post("/upload-chunk", headers=bearer(key), json={
                "worker": LABEL, "filename": "legacy-big.bin",
                "upload_id": "legacy-ok-1", "chunk_index": i,
                "total_chunks": len(chunks),
                "content_base64": base64.b64encode(c).decode()})
            self.assertEqual(r.status_code, 200, r.text)
        r = public.post("/upload-complete", headers=bearer(key), json={
            "worker": LABEL, "filename": "legacy-big.bin",
            "upload_id": "legacy-ok-1", "total_chunks": len(chunks),
            "sha256": sha256_hex(data)})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["size"], len(data))
        self.assertEqual(self.delivered("legacy-big.bin"), data)


if __name__ == "__main__":
    unittest.main()
