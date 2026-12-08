#!/usr/bin/env python3
"""musehub 账本超时探测器（只读）。

只读本地账本 ~/workspace/musehub/ledger.json，找出 status=sent 且 sent_at
超过 STALE_SECS（默认 600 秒 / 10 分钟）没回的单，逐行打印领队单号
（例如 1-1）。不改账本、不发消息。唤醒后领队在主对话里做：先核对
/reports 是否已有该工人的回单，再经 musehub /send 重派给下一个工人，
用 ledger.py resend 记一笔。

无超时单时无输出。账本读不到/损坏时 exit 1（调用方记日志、保持 silent）。
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
LEDGER_PATH = os.path.join(HOME, "workspace", "musehub", "ledger.json")
STALE_SECS = 600  # 10 分钟：sent 后无回复即超时（旧中转站规则是 5 分钟）。


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def main():
    try:
        with open(LEDGER_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"cannot read ledger: {e}", file=sys.stderr)
        return 1
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=STALE_SECS)
    stale = []
    for t in data.get("tasks", []):
        if t.get("status") != "sent":
            continue
        sent = parse_iso(t.get("sent_at"))
        if sent is None:
            continue
        if sent < cutoff:
            stale.append((t.get("sent_at") or "", t.get("id")))
    stale.sort()
    for _, tid in stale:
        print(tid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
