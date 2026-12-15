#!/usr/bin/env python3
"""自动唤醒：账本里超时未回的单，先唤醒该技师的云端 VM。

技师 VM 闲置会休眠，常驻回单/上传脚本停了，回单和文件积在本地队列里
推不上来。超时处理的第一步永远是唤醒（POST {musehub_url}/wake，
不发可见消息、不改账本、不结单、不记 resend），让积压回单先推上来，
领队核对完再决定要不要重派——很多"超时"只是 VM 睡着了。

触发条件与 check_ledger_stale_peek.py 对齐：status=sent、超过阈值
（普通 stale_secs / 长时 long_stale_secs / 单条 stale_secs）、重派未满
2 次。config.frozen_worker_ids 里的技师永不唤醒。同一技师
wake_min_interval_secs（默认 1800 秒）内最多唤一次，状态记在
wake_state.json。由超时 hook 在有超时单时顺带调用（best-effort）；
出口永远是 0，失败只记日志，不挡领队唤醒。

配置同 check_reports_peek.py：config.json（musehub_url/阈值）
+ send-key.txt（600），全部 bootstrap 注入，包内无写死地址/密钥。
只走 direct 公网 HTTPS 地址；VM 出公网走环境出口代理。
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

PMO_DIR = os.environ.get("PMO_DIR") or os.path.dirname(os.path.abspath(__file__))
LEDGER_PATH = os.path.join(PMO_DIR, "ledger.json")
CONFIG_PATH = os.path.join(PMO_DIR, "config.json")
KEY_PATH = os.path.join(PMO_DIR, "send-key.txt")
STATE_PATH = os.path.join(PMO_DIR, "wake_state.json")
MAX_RESENDS = 2
WAKE_TIMEOUT_SECS = 90


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def sender_key(task):
    """账本任务 -> musehub sender 的 worker 标识：优先 worker_id，
    没有则取技师名开头的数字。"""
    wid = task.get("worker_id")
    if wid is not None and str(wid) != "":
        return str(wid)
    m = re.match(r"\s*(\d+)", str(task.get("worker") or ""))
    return m.group(1) if m else ""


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


def wake_worker(opener, base, key, worker):
    body = json.dumps({"worker": worker}).encode("utf-8")
    req = urllib.request.Request(base + "/wake", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + key)
    try:
        with opener.open(req, timeout=WAKE_TIMEOUT_SECS) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
        if payload.get("ok"):
            return True, "wake_ok=%s status=%s ms=%s" % (
                payload.get("wake_ok"), payload.get("status"), payload.get("ms"))
        return False, "server ok=false error=%s detail=%s" % (
            payload.get("error"), (payload.get("detail") or "")[:120])
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8") or "{}")
            return False, "HTTP %s error=%s detail=%s" % (
                e.code, payload.get("error"), (payload.get("detail") or "")[:120])
        except Exception:  # noqa: BLE001
            return False, "HTTP %s" % e.code
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, str(e)[:120])


def main():
    cfg = load_json(CONFIG_PATH, {})
    if not isinstance(cfg, dict):
        cfg = {}
    stale_secs = int(cfg.get("stale_secs") or 600)
    long_secs = int(cfg.get("long_stale_secs") or 14400)
    min_interval = int(cfg.get("wake_min_interval_secs") or 1800)
    markers = cfg.get("long_task_markers") or []
    frozen = {str(x) for x in (cfg.get("frozen_worker_ids") or [])}
    data = load_json(LEDGER_PATH, None)
    if not isinstance(data, dict):
        print("cannot read ledger", file=sys.stderr)
        return 0
    now_dt = datetime.now(timezone.utc)
    stale_workers = {}
    for t in data.get("tasks", []):
        if t.get("status") != "sent" or len(t.get("resends", [])) >= MAX_RESENDS:
            continue
        sent = parse_iso(t.get("sent_at"))
        if sent is None:
            continue
        long_task = bool(t.get("long")) or any(
            m and m in (t.get("content") or "") for m in markers)
        threshold = t.get("stale_secs") or (long_secs if long_task else stale_secs)
        if sent >= now_dt - timedelta(seconds=int(threshold)):
            continue
        worker = sender_key(t)
        if not worker or worker in frozen:
            continue
        stale_workers.setdefault(worker, t.get("id"))
    if not stale_workers:
        print(json.dumps({"woken": [], "skipped": [], "failed": []}, ensure_ascii=False))
        return 0
    base = (cfg.get("musehub_url") or "").rstrip("/")
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            key = f.read().strip()
        if not base or not key:
            raise ValueError("config 缺 musehub_url 或 send-key.txt 为空")
    except Exception as e:  # noqa: BLE001
        print(f"cannot wake: {e}", file=sys.stderr)
        return 0
    state_raw = load_json(STATE_PATH, {})
    state = dict(state_raw) if isinstance(state_raw, dict) else {}
    now = time.time()
    opener = make_opener(cfg)
    woken, skipped, failed = [], [], []
    for worker, task_id in sorted(stale_workers.items()):
        last = (state.get(worker) or {}).get("last_wake") or 0
        if now - float(last) < min_interval:
            skipped.append({"worker": worker, "task": task_id, "reason": "rate_limited"})
            continue
        ok, detail = wake_worker(opener, base, key, worker)
        state[worker] = {"last_wake": now, "last_ok": ok, "last_detail": detail,
                         "task": task_id}
        (woken if ok else failed).append(
            {"worker": worker, "task": task_id, "detail": detail})
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, STATE_PATH)
    except Exception as e:  # noqa: BLE001
        print(f"cannot write wake state: {e}", file=sys.stderr)
    print(json.dumps({"woken": woken, "skipped": skipped, "failed": failed},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
