#!/usr/bin/env python3
"""musehub 推回单探测器（只读）。配合 musehub POST /report + GET /reports
（推模式：工人干完活自己推回单回来，替代盯对话收回单）。

定时 GET musehub GET /reports?peek=1（端口 18611，认证用领队已有的
PMO_SEND_KEY，即 ~/workspace/musehub/owner-dispatch/service-key.txt 那个，
Authorization: <redacted>
/reports 返回 {"reports": [{"worker","code","result","file","at","id"}]}，
服务端已去重（id = sha256(worker + code + result)[:16]）。

**关键：必须用 ?peek=1（只读不排空）。** 默认 GET /reports 会排空队列，
探测轮询会把回单取走丢掉（本脚本只打印 id/worker/code/at），领队再取
就没了；同一工人连推两条时前一条永久丢失。peek 只看不取，回单留
在队列里，等领队唤醒后用不带 peek 的 GET /reports 取走处理。

本脚本只做只读探测：对照 ~/workspace/musehub/reports_seen.json（已处理的
report id 清单，由领队在主对话里处理完回单后用 ledger.py seen 登记
——与 replies_seen.json 分开记），把未见过的 report 逐行打印为 JSON：
{"id","worker","code","at"}。
不改账本、不取文件、不写水位。唤醒后领队在主对话里做：GET /reports
（不带 peek，排空）取回单 -> 按 code 匹配领队单号 -> ledger.py done
结账本 -> 取文件 -> 发用户 -> 推中控台 -> ledger.py seen 登记 report id。

无新回单时无输出；取数失败时 exit 1（调用方记日志、保持 silent，下轮重试）。

**去重/节流（防重复唤醒堆积）：**
只对照 reports_seen.json 不够——领队处理完才登记 seen，处理耗时
几分钟时，5 秒一次的轮询会把同一条未见回单反复唤醒。本脚本另记一份
reports_woken.json（{report_id: 唤醒时间戳}）：唤醒过一次的 id，
在 TTL 内不再重复输出；TTL 过后仍未进 seen 才再次唤醒（防唤醒的
run 死了没处理）。TTL 默认 600 秒（10 分钟）。
"""
import hashlib
import json
import os
import sys
import time
import urllib.request

HOME = os.path.expanduser("~")
LEADER_DIR = os.path.join(HOME, "workspace", "musehub")
SEEN_PATH = os.path.join(LEADER_DIR, "reports_seen.json")
WOKEN_PATH = os.path.join(LEADER_DIR, "reports_woken.json")
KEY_PATH = os.path.join(LEADER_DIR, "owner-dispatch", "service-key.txt")
# musehub 地址：改成你自己 NAS 的 tailnet 地址 + 端口 18611。
# 也可以用环境变量 MUSEHUB_URL 覆盖（不改代码）。
MUSEHUB = os.environ.get("MUSEHUB_URL", "http://__YOUR_NAS_TAILNET__:18611")

# 已唤醒未结单的 id，超过这个时间仍未进 seen 就再次唤醒（兜底重唤）。
# 领队正常几分钟内处理完并登记 seen；10 分钟是给 run 排队/处理留的余量。
WOKEN_TTL_SECS = 600


def _tunnel_proxy():
    """隧道代理：从 HTTPS_PROXY 环境变量取代理地址，端口 3130。
    领队 VM 经这个代理才能连到 NAS 的 tailnet 地址；你的代理端口如果
    不是 3130，改这里。"""
    https_proxy = os.environ.get("HTTPS_PROXY", "")
    rest = https_proxy.split("://", 1)[-1]
    hostport = rest.split("@", 1)[-1]
    host = hostport.split(":", 1)[0] if hostport else ""
    return f"http://{host or 'hatch-egress-proxy'}:3130"


def _report_id(r):
    if r.get("id"):
        return str(r["id"])
    # 服务端未给 id 时的兜底：worker + code + result 的哈希（稳定、可复现）。
    raw = "|".join([str(r.get("worker", "")), str(r.get("code", "")),
                    str(r.get("result", ""))])
    return "hash-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _load_json_dict(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _load_seen():
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return set()


def _atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def main():
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            key = f.read().strip()
        if not key:
            raise ValueError("service-key.txt 为空")
    except Exception as e:
        print(f"cannot read PMO_SEND_KEY: {e}", file=sys.stderr)
        return 1
    seen = _load_seen()
    now = time.time()
    # 已唤醒表：{report_id: woken_at_epoch}。去掉已过期（超 TTL）和已进 seen 的，
    # 剩下的在本轮内不再重复唤醒。
    woken = _load_json_dict(WOKEN_PATH)
    woken = {rid: ts for rid, ts in woken.items()
             if isinstance(ts, (int, float))
             and rid not in seen
             and now - float(ts) < WOKEN_TTL_SECS}
    proxy = _tunnel_proxy()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    # ?peek=1 只读不排空：探测不能把队列取走，否则回单丢失。
    req = urllib.request.Request(MUSEHUB + "/reports?peek=1")
    req.add_header("Authorization", "Bearer " + key)
    last_err = None
    data = None
    for _ in range(3):
        try:
            with opener.open(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as e:
            last_err = e
            time.sleep(2)
    if data is None:
        print(f"musehub /reports unreachable: {last_err}", file=sys.stderr)
        return 1
    reports = data.get("reports", []) or []
    new = []
    for r in reports:
        rid = _report_id(r)
        # 已处理（seen）或已唤醒未过期（woken）都不再输出，杜绝重复唤醒。
        if rid in seen or rid in woken:
            continue
        new.append({"id": rid, "worker": r.get("worker", "?"),
                    "code": r.get("code", ""), "at": r.get("at", "")})
    # 按时间先后输出，领队按顺序处理。
    new.sort(key=lambda x: x.get("at") or "")
    if new:
        # 记下这次唤醒过的 id：下轮轮询在 TTL 内不再重复唤醒。
        # 若领队处理完登记 seen，下次清理时这条就从 woken 里去掉；
        # 若唤醒的 run 死了没处理，TTL 过后自动再次唤醒（兜底）。
        for item in new:
            woken[item["id"]] = now
        _atomic_write_json(WOKEN_PATH, woken)
    else:
        # 没新回单，但 woken 里可能有已过期/已进 seen 的脏项，顺手清理掉
        #（只有确实变了才写文件，避免每轮空写）。
        before = _load_json_dict(WOKEN_PATH)
        if before != woken:
            _atomic_write_json(WOKEN_PATH, woken)
    for item in new:
        print(json.dumps(item, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
