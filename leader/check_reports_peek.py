#!/usr/bin/env python3
"""推回单探测器（只读）。

定时 GET {musehub_url}/reports?peek=1：peek 只看不排空，回单留在队列里，
等领队唤醒后用不带 peek 的 GET /reports 取走处理。探测若排空队列，
领队再取就没了，连推两条时前一条会永久丢失——所以这里必须带 peek。

配置（与本脚本同目录，bootstrap 注入，包内不写死任何地址/密钥）：
  config.json   {"musehub_url": "https://...", "access_mode": "direct", ...}
  send-key.txt  send key，权限 600
只走 direct 公网 HTTPS 地址；VM 出公网走环境出口代理
（HTTPS_PROXY 等），旧 config 里的 proxy 字段忽略。

输出：未见过的新回单逐行 JSON {"id","worker","code","at"}，按时间排序。
无新回单无输出；取数失败 exit 1（调用方记日志、保持 silent，下轮重试）。
不改账本、不取文件。

去重/节流：对照 reports_seen.json（领队处理完用 ledger.py seen-report
登记）；另记 reports_woken.json {id: 唤醒时间戳}，唤醒过的 id 在 TTL
（默认 600 秒）内不重复输出，TTL 过后仍未进 seen 才再唤醒（防处理
的 run 死了没人管）。

系统新手引导「小贴士」过滤：只认引导话术本身；带文件字段、或文本含
交付关键词时永不过滤，避免误伤真回单。命中的不输出、不唤醒，但仍留
在队列里，排空真回单时一并登记 seen。
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.request

PMO_DIR = os.environ.get("PMO_DIR") or os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PMO_DIR, "config.json")
KEY_PATH = os.path.join(PMO_DIR, "send-key.txt")
SEEN_PATH = os.path.join(PMO_DIR, "reports_seen.json")
WOKEN_PATH = os.path.join(PMO_DIR, "reports_woken.json")
WOKEN_TTL_SECS = 600

_TIP_PATTERNS = [
    re.compile(r"(小贴士|小技巧|提示)\s*3"),
    re.compile(r"我有自己的电脑.*(使用网站|用网站|上网站)"),
    re.compile(r"我(也)?(能|可以)直接上网站替你办事"),
    re.compile(r"我不只(会|能)搜网站[，,].*直接用网站"),
    re.compile(r"想(看看|让)我的浏览器"),
    re.compile(r"想让我的浏览器干点活"),
    # 小贴士 4 只认 Ideas + Feed 的明确新手引导组合，不泛化。
    re.compile(r"(小贴士|小技巧|提示)\s*4\s*[:：]\s*逛逛\s*Ideas\s*和\s*Feed", re.I),
    re.compile(r"(?:去)?逛逛[\s\S]{0,40}Ideas[\s\S]{0,40}Feed", re.I),
    re.compile(
        r"Ideas\s*标签页[\s\S]{0,80}"
        r"(?:自定义提示词[\s\S]{0,30}Feed|Feed[\s\S]{0,30}自定义提示词)",
        re.I,
    ),
    re.compile(
        r"自定义提示词[\s\S]{0,40}Feed[\s\S]{0,80}"
        r"(?:去逛逛|逛逛|Ideas\s*标签页)",
        re.I,
    ),
]
_DELIVERY = re.compile(
    r"已传完|传到 NAS|文件[:：]|回单|\.mp4|\.md|\.jpg|\.png|\.zip|\.mp3|\.srt"
)


def is_system_tip(report):
    if not isinstance(report, dict) or report.get("file"):
        return False
    text = str(report.get("result", "") or "")
    if not text or _DELIVERY.search(text):
        return False
    return any(p.search(text) for p in _TIP_PATTERNS)


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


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


def make_opener(cfg):
    proxy = _effective_proxy()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _report_id(r):
    if r.get("id"):
        return str(r["id"])
    raw = "|".join([str(r.get("worker", "")), str(r.get("code", "")),
                    str(r.get("result", ""))])
    return "hash-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def _atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def main():
    cfg = load_config()
    base = (cfg.get("musehub_url") or "").rstrip("/")
    if not base:
        print("config.json 缺 musehub_url（先跑 install.py bootstrap）", file=sys.stderr)
        return 1
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            key = f.read().strip()
        if not key:
            raise ValueError("send-key.txt 为空")
    except Exception as e:
        print(f"cannot read send key: {e}", file=sys.stderr)
        return 1
    seen_raw = _load_json(SEEN_PATH, [])
    seen = set(seen_raw) if isinstance(seen_raw, list) else set()
    now = time.time()
    woken_raw = _load_json(WOKEN_PATH, {})
    woken = {rid: ts for rid, ts in (woken_raw.items() if isinstance(woken_raw, dict) else [])
             if isinstance(ts, (int, float)) and rid not in seen
             and now - float(ts) < WOKEN_TTL_SECS}
    opener = make_opener(cfg)
    req = urllib.request.Request(base + "/reports?peek=1")
    req.add_header("Authorization", "Bearer " + key)
    data, last_err = None, None
    for _ in range(3):
        try:
            with opener.open(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(2)
    if data is None:
        print(f"musehub /reports unreachable: {last_err}", file=sys.stderr)
        return 1
    new = []
    for r in data.get("reports", []) or []:
        rid = _report_id(r)
        if rid in seen or rid in woken or is_system_tip(r):
            continue
        new.append({"id": rid, "worker": r.get("worker", "?"),
                    "code": r.get("code", ""), "at": r.get("at", "")})
    new.sort(key=lambda x: x.get("at") or "")
    if new:
        for item in new:
            woken[item["id"]] = now
        _atomic_write_json(WOKEN_PATH, woken)
    elif woken != woken_raw:
        _atomic_write_json(WOKEN_PATH, woken)
    for item in new:
        print(json.dumps(item, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
