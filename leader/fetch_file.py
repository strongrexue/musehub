#!/usr/bin/env python3
"""取文件 + 核对（文件两步交付的第二步工具）。

第一步回单（kind=first）只汇报结果、不取文件；第二条"已传完"回单
（kind=second）到了才取文件。取回后必须核对：本地大小 >0，且与
期望大小一致（给了 --expect-size 时）。核对不过重取一次；仍不过
exit 1，领队不要把坏文件交给号主，在汇报里写明取文件失败。

两种取法：
  1. --src <本地或挂载路径>：从该路径复制（文件已在共享存储上时）。
  2. --worker <技师id或名> --filename <文件名>：按 config.json 的
     file_url_template 下载，模板可用占位符 {musehub_url} {worker}
     {filename}，请求带 Authorization: Bearer <send key>。
     模板由 bootstrap 注入或领队按部署方式填；没配模板时明确报错，
     不猜地址。只走 direct 公网 HTTPS 地址；VM 出公网走
     环境出口代理，旧 config 里的 proxy 字段忽略。
用法：
  fetch_file.py --src <path> --dest <path> [--expect-size N]
  fetch_file.py --worker <id> --filename <name> --dest <path> [--expect-size N]
输出 JSON：{"ok": bool, "dest": ..., "size": N, "detail": "..."}
"""
import argparse
import json
import os
import shutil
import sys
import urllib.parse
import urllib.request

PMO_DIR = os.environ.get("PMO_DIR") or os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PMO_DIR, "config.json")
KEY_PATH = os.path.join(PMO_DIR, "send-key.txt")



def _env_proxy():
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                 "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name)
        if value:
            return value
    return ""


def _effective_proxy(proxy=""):
    # 只走 direct 公网地址: 旧 config/参数里的隧道代理一律忽略;
    # Muse VM 出公网走环境出口代理 (HTTPS_PROXY 等)。
    return _env_proxy()


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def fetch_once(args, cfg):
    os.makedirs(os.path.dirname(os.path.abspath(args.dest)), exist_ok=True)
    if args.src:
        shutil.copyfile(args.src, args.dest)
        return
    template = cfg.get("file_url_template") or ""
    if not template:
        raise ValueError(
            "config.json 没配 file_url_template，无法按 worker/filename 取文件；"
            "请用 --src 指定文件路径，或先在 config 里填模板")
    url = template.format(
        musehub_url=(cfg.get("musehub_url") or "").rstrip("/"),
        worker=urllib.parse.quote(str(args.worker), safe=""),
        filename=urllib.parse.quote(str(args.filename), safe=""))
    req = urllib.request.Request(url)
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            req.add_header("Authorization", "Bearer " + key)
    except FileNotFoundError:
        pass
    proxy = _effective_proxy()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    with opener.open(req, timeout=120) as resp, open(args.dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def verify(dest, expect_size):
    try:
        size = os.path.getsize(dest)
    except OSError:
        return 0, "文件不存在"
    if size <= 0:
        return size, "大小为 0"
    if expect_size is not None and size != expect_size:
        return size, f"大小不一致：本地 {size}，期望 {expect_size}"
    return size, ""


def main():
    ap = argparse.ArgumentParser(description="取文件并核对大小")
    ap.add_argument("--src", default=None, help="源文件路径（复制模式）")
    ap.add_argument("--worker", default=None, help="技师 id 或名（下载模式）")
    ap.add_argument("--filename", default=None, help="文件名（下载模式）")
    ap.add_argument("--dest", required=True, help="落到本地的路径")
    ap.add_argument("--expect-size", type=int, default=None, help="期望字节数")
    args = ap.parse_args()
    if not args.src and not (args.worker and args.filename):
        print(json.dumps({"ok": False, "dest": args.dest, "size": 0,
                          "detail": "需要 --src，或 --worker + --filename"},
                         ensure_ascii=False))
        return 1
    cfg = load_config()
    last_detail = ""
    for _attempt in range(2):  # 核对不过重取一次
        try:
            fetch_once(args, cfg)
        except Exception as e:  # noqa: BLE001
            last_detail = f"取文件失败：{type(e).__name__}: {e}"
            continue
        size, problem = verify(args.dest, args.expect_size)
        if not problem:
            print(json.dumps({"ok": True, "dest": args.dest, "size": size,
                              "detail": "核对通过"}, ensure_ascii=False))
            return 0
        last_detail = problem
    size, _ = verify(args.dest, args.expect_size)
    print(json.dumps({"ok": False, "dest": args.dest, "size": size,
                      "detail": last_detail + "（已重取一次仍不对，不要交付）"},
                     ensure_ascii=False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
