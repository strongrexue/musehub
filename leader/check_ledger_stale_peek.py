#!/usr/bin/env python3
"""账本超时探测器（只读）。

读同目录 ledger.json，找出 status=sent 且超过阈值没回的单，逐行输出
  <单号>[\t<标记,逗号分隔>]
标记：long（长时/专业）、pinned（钉住）、exhausted（重派已满 2 次）。
不改账本、不发消息。唤醒后领队按 hook prompt 处理：先自动唤醒技师、
核对回单，再决定重派/轮换/报号主。

阈值（config.json 可调，缺省如下）：
  stale_secs       普通单 600 秒（10 分钟）
  long_stale_secs  长时单 14400 秒（4 小时）
单条任务可用 ledger.py add --stale-secs 自定义；--long 标记的单用长时
阈值；config.long_task_markers 里的关键词出现在任务内容里也按长时算
（给忘了打 --long 的创作类任务兜底，关键词由领队自己在 config 里维护，
包内不预置任何具体项目名）。

节流：普通单超时后领队会重派（sent_at 更新），不会反复输出；但
long/pinned/exhausted 单领队不自动轮换，只汇报——为免每分钟重复唤醒，
这类单输出一次后在 stale_remind_secs（默认 3600 秒）内不再输出，
状态记在 stale_woken.json。账本读不到/损坏时 exit 1。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

PMO_DIR = os.environ.get("PMO_DIR") or os.path.dirname(os.path.abspath(__file__))
LEDGER_PATH = os.path.join(PMO_DIR, "ledger.json")
CONFIG_PATH = os.path.join(PMO_DIR, "config.json")
WOKEN_PATH = os.path.join(PMO_DIR, "stale_woken.json")
MAX_RESENDS = 2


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


def is_long(task, markers):
    if task.get("long"):
        return True
    content = task.get("content") or ""
    return any(m and m in content for m in markers)


def main():
    cfg = load_json(CONFIG_PATH, {})
    if not isinstance(cfg, dict):
        cfg = {}
    stale_secs = int(cfg.get("stale_secs") or 600)
    long_secs = int(cfg.get("long_stale_secs") or 14400)
    remind_secs = int(cfg.get("stale_remind_secs") or 3600)
    markers = cfg.get("long_task_markers") or []
    try:
        with open(LEDGER_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        print(f"cannot read ledger: {e}", file=sys.stderr)
        return 1
    now_dt = datetime.now(timezone.utc)
    now = time.time()
    woken_raw = load_json(WOKEN_PATH, {})
    woken = dict(woken_raw) if isinstance(woken_raw, dict) else {}
    out = []
    for t in data.get("tasks", []):
        if t.get("status") != "sent":
            continue
        sent = parse_iso(t.get("sent_at"))
        if sent is None:
            continue
        long_task = is_long(t, markers)
        threshold = t.get("stale_secs") or (long_secs if long_task else stale_secs)
        if sent >= now_dt - timedelta(seconds=int(threshold)):
            continue
        flags = []
        if long_task:
            flags.append("long")
        if t.get("pinned"):
            flags.append("pinned")
        if len(t.get("resends", [])) >= MAX_RESENDS:
            flags.append("exhausted")
        if flags:
            # 不自动轮换的单：节流提醒，避免每轮重复唤醒领队。
            last = woken.get(t.get("id")) or 0
            if now - float(last) < remind_secs:
                continue
            woken[t.get("id")] = now
        out.append((t.get("sent_at") or "", t.get("id"), flags))
    # 清理已结单的节流记录
    live_ids = {t.get("id") for t in data.get("tasks", []) if t.get("status") == "sent"}
    woken = {k: v for k, v in woken.items() if k in live_ids}
    if woken != woken_raw:
        tmp = WOKEN_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(woken, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, WOKEN_PATH)
    out.sort()
    for _sent, tid, flags in out:
        print(tid + ("\t" + ",".join(flags) if flags else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
