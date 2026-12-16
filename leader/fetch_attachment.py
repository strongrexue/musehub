#!/usr/bin/env python3
"""领队下载技师主对话附件（100MB 以内默认通道）。

POST /fetch-attachment {worker, filename} -> musehub 用技师 profile
浏览器下载到交付目录；再用 fetch_file.py 同款模板取回本地核对。
失败输出 fallback=upload，领队改让技师走 outbox 分片。
用法: fetch_attachment.py --worker 1 --filename x.bin --dest path
      [--expect-size N] [--expect-sha256 HEX]
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

PMO_DIR = os.environ.get("PMO_DIR") or os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PMO_DIR, "config.json")
KEY_PATH = os.path.join(PMO_DIR, "send-key.txt")


def _env_proxy():
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                 "ALL_PROXY", "all_proxy"):
        if os.environ.get(name):
            return os.environ[name]
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker", required=True)
    ap.add_argument("--filename", required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument("--expect-size", type=int)
    ap.add_argument("--expect-sha256", default="")
    args = ap.parse_args()
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    key = open(KEY_PATH, encoding="utf-8").read().strip()
    base = (cfg.get("musehub_url") or "").rstrip("/")
    proxy = _env_proxy()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy, "http": proxy})
        if proxy else urllib.request.ProxyHandler({}))
    t0 = time.time()
    body = {"worker": args.worker, "filename": args.filename}
    if args.expect_size:
        body["expect_size"] = args.expect_size
    if args.expect_sha256:
        body["expect_sha256"] = args.expect_sha256
    req = urllib.request.Request(
        base + "/fetch-attachment", data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    try:
        for _ in range(5):
            try:
                with opener.open(req, timeout=60) as r:
                    out = json.loads(r.read().decode())
                break
            except Exception:
                time.sleep(5)
    except urllib.error.HTTPError as e:
        out = json.loads(e.read().decode() or "{}")
    job_id = out.get("job_id")
    while job_id and out.get("state") == "running":
        time.sleep(5)
        req = urllib.request.Request(
            base + "/fetch-attachment-status?job_id=" + job_id,
            headers={"Authorization": "Bearer " + key})
        for _ in range(5):
            try:
                with opener.open(req, timeout=60) as r:
                    out = json.loads(r.read().decode())
                break
            except Exception:
                time.sleep(5)
    if not out.get("ok"):
        print(json.dumps(dict(out, ok=False), ensure_ascii=False))
        return 1
    template = cfg.get("file_url_template") or "{musehub_url}/files/{worker}/{filename}"
    url = template.format(
        musehub_url=base,
        worker=urllib.parse.quote(str(args.worker), safe=""),
        filename=urllib.parse.quote(args.filename, safe=""))
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    os.makedirs(os.path.dirname(os.path.abspath(args.dest)), exist_ok=True)
    with opener.open(req, timeout=300) as r, open(args.dest, "wb") as f:
        while True:
            chunk = r.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
    size = os.path.getsize(args.dest)
    ok = size > 0 and size == out.get("size")
    print(json.dumps({"ok": ok, "dest": args.dest, "size": size,
                      "sha256": out.get("sha256"),
                      "elapsed_s": round(time.time() - t0, 1),
                      "detail": out.get("detail", "")},
                     ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
