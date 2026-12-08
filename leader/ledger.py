#!/usr/bin/env python3
"""musehub 领队账本。

账本文件：~/workspace/musehub/ledger.json
格式：{"tasks": [...], "next": {"worker-0": 1, "worker-1": 1, "worker-2": 1}}
每单字段：
  id         领队单号，字符串，"技师号-序号"（每个技师各自单独编号，从 1 开始；
             例如 1号技师的单是 1-1、1-2……，2号是 2-1、2-2……；
             各自的账干净，跨技师引用用组合形式，tab 内只看序号就行）
  source     来源，固定 "leader"（领队单）
  worker     工人 label，例如 "1号技师"（在下面 WORKERS 里改成你自己的技师名）
  worker_id  "worker-0" / "worker-1" / "worker-2"，方便轮换
  content    任务内容原文（经 musehub /send 发出的号主消息原文）
  sent_at    ISO UTC（例如 2026-12-07T00:00:00Z），实际发出时间
  status     "sent"（已派未回）或 "done"（已结）
  result     回单原文/结果（未结为空字符串）
  filename   交货文件名（可空字符串；多个文件用逗号分隔）
  done_at    ISO UTC（未结为 null）
  resends    数组，记每次重发：{"at", "to_worker", "reason"}

工作流（领队在主对话里做，hook 只只读探测、不改账本）：
  1. 派单：经 musehub POST /send 发出号主消息后记一单
       ledger.py add --worker-label 1号技师 --worker-id worker-1 --content "任务原文"
       （单号自动编为该技师的下一个序号，例如 1-1）
  2. 回单：工人 POST /report 推回单后结单
       ledger.py done 1-1 --result "回单原文" [--filename xxx.png]
       ledger.py seen-report <report-id>...  # 把已处理的 report id 记入
       reports_seen.json，防重复唤醒
  3. 超时重派：账本单 sent 超 10 分钟没回，经 /send 重派给下一工人后记一笔
       ledger.py resend 1-1 --to-worker worker-2 --reason "10分钟无回复"
       （同一单号继续走，worker/worker_id/sent_at 更新为重派后的值；
        同一单最多重派 2 次，即 resends 满 2 条就停，报给用户等人处理；
        重派不消耗新工人的序号，单号不变）
  4. 查账：
       ledger.py pending [--stale-mins 10]  # 列未结单，标超时
       ledger.py list [--worker-id worker-1] [--status sent|done] [--json]
       ledger.py show 1-1

单号与中控台同步口径见 ~/workspace/musehub/ledger-dashboard-sync.md：
领队单号（"1-1" 这种字符串）直接当 dashboard 任务 key；
中控台每个技师的 tab 里按该技师自己的序号排。
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
# 领队工作目录：账本、回单 seen 清单都放这里。朋友的领队照这个布局放就行。
LEADER_DIR = os.path.join(HOME, "workspace", "musehub")
LEDGER_PATH = os.path.join(LEADER_DIR, "ledger.json")
SEEN_PATH = os.path.join(LEADER_DIR, "replies_seen.json")

# 技师对照表：worker-id -> 技师名字。← 改成你自己的技师，名字和数量都可以改。
# label 开头的数字会当作单号前缀（例如 "12号技师" 的单是 12-1、12-2……）；
# label 开头没数字时，用 worker-id 的数字部分当单号前缀（worker-0 -> "0"）。
# 改完这里，账本里 "next" 的 key 也要跟着改（ledger.json 里 worker-0/1/2 的序号）。
WORKERS = {
    "worker-0": "1号技师",
    "worker-1": "2号技师",
    "worker-2": "3号技师",
}
LABELS = {v: k for k, v in WORKERS.items()}
ROTATION = list(WORKERS)  # 轮换顺序：按 WORKERS 的顺序来
MAX_RESENDS = 2  # 同一单最多重派 2 次（原单 + 2 次 = 最多 3 次派出）


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def prefix_for_label(label):
    """从工人 label 取技师号前缀：取开头的数字（"1号技师"->"1"，"12号技师"->"12"）。
    label 开头没数字时回退到 worker_id 的数字部分，由调用方处理。"""
    m = re.match(r"\s*(\d+)", str(label))
    return m.group(1) if m else None


def load():
    try:
        with open(LEDGER_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        data = {"tasks": [], "next": {w: 1 for w in WORKERS}}
    data.setdefault("tasks", [])
    if "next" not in data or not isinstance(data["next"], dict):
        # 兼容旧格式（全局 next_id）：旧账本无实际任务，直接按新格式从 1 起
        data["next"] = {w: 1 for w in WORKERS}
    for w in WORKERS:
        data["next"].setdefault(w, 1)
    return data


def normalize_id(task_id):
    """单号归一化：接受 "88-1"（也接受旧写法 "L-88-1"，去 L- 前缀），返回 "88-1"。"""
    s = str(task_id).strip()
    if s[:2].upper() == "L-":
        s = s[2:]
    return s


def parse_id(task_id):
    """把单号拆成 (技师号 int, 序号 int)，供排序用；拆不出返回 (大数, 大数) 排最后。"""
    s = normalize_id(task_id)
    m = re.match(r"^(\d+)-(\d+)$", s)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (1 << 30, 1 << 30)


def save(data):
    tmp = LEDGER_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, LEDGER_PATH)


def find(data, task_id):
    task_id = normalize_id(task_id)
    for t in data["tasks"]:
        if normalize_id(t["id"]) == task_id:
            return t
    return None


def cmd_add(args):
    if args.worker_id not in WORKERS:
        print(f"worker-id 须为 worker-0/1/2，收到 {args.worker_id}", file=sys.stderr)
        return 1
    if args.worker_label not in LABELS:
        print(f"worker-label 须为 { '/'.join(WORKERS.values()) }，收到 {args.worker_label}",
              file=sys.stderr)
        return 1
    if LABELS[args.worker_label] != args.worker_id:
        print(f"worker-label 与 worker-id 不匹配：{args.worker_label} 应为 "
              f"{LABELS[args.worker_label]}，不是 {args.worker_id}", file=sys.stderr)
        return 1
    data = load()
    prefix = prefix_for_label(args.worker_label)
    if prefix is None:
        # label 开头没数字：用 worker_id 的数字部分当技师号
        prefix = args.worker_id.rsplit("-", 1)[-1]
    seq = data["next"].get(args.worker_id, 1)
    task_id = f"{prefix}-{seq}"
    data["next"][args.worker_id] = seq + 1
    task = {
        "id": task_id,
        "source": "leader",
        "worker": args.worker_label,
        "worker_id": args.worker_id,
        "content": args.content,
        "sent_at": args.sent_at or now_iso(),
        "status": "sent",
        "result": "",
        "filename": "",
        "done_at": None,
        "resends": [],
    }
    data["tasks"].append(task)
    save(data)
    print(task_id)
    return 0


def cmd_done(args):
    data = load()
    task = find(data, args.task_id)
    if task is None:
        print(f"找不到单 {args.task_id}", file=sys.stderr)
        return 1
    if task["status"] == "done":
        print(f"{args.task_id} 已结过（done_at {task.get('done_at')}），不重复结",
              file=sys.stderr)
        return 1
    task["status"] = "done"
    task["result"] = args.result
    if args.filename:
        task["filename"] = args.filename
    task["done_at"] = args.done_at or now_iso()
    save(data)
    print(f"{args.task_id} done")
    return 0


def cmd_resend(args):
    if args.to_worker not in WORKERS:
        print(f"to-worker 须为 worker-0/1/2，收到 {args.to_worker}", file=sys.stderr)
        return 1
    data = load()
    task = find(data, args.task_id)
    if task is None:
        print(f"找不到单 {args.task_id}", file=sys.stderr)
        return 1
    if task["status"] == "done":
        print(f"{args.task_id} 已结，不重派", file=sys.stderr)
        return 1
    if len(task["resends"]) >= MAX_RESENDS:
        print(f"{args.task_id} 已重派 {len(task['resends'])} 次，达到上限，不再重派，"
              f"请报给用户等人处理", file=sys.stderr)
        return 1
    task["resends"].append({
        "at": now_iso(),
        "to_worker": args.to_worker,
        "reason": args.reason,
    })
    task["worker_id"] = args.to_worker
    task["worker"] = WORKERS[args.to_worker]
    task["sent_at"] = now_iso()
    save(data)
    print(f"{args.task_id} resend {len(task['resends'])}/{MAX_RESENDS} -> {args.to_worker}")
    return 0


def cmd_pending(args):
    data = load()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=args.stale_mins)
    rows = []
    for t in data["tasks"]:
        if t["status"] != "sent":
            continue
        sent = parse_iso(t.get("sent_at"))
        age_min = (now - sent).total_seconds() / 60 if sent else None
        rows.append({
            "id": t["id"],
            "worker": t["worker"],
            "worker_id": t["worker_id"],
            "sent_at": t.get("sent_at"),
            "age_min": round(age_min, 1) if age_min is not None else None,
            "stale": bool(sent and sent < cutoff),
            "resends": len(t.get("resends", [])),
            "content": t.get("content", "")[:80],
        })
    rows.sort(key=lambda r: r.get("sent_at") or "")
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        if not rows:
            print("无未结单")
            return 0
        for r in rows:
            flag = "STALE" if r["stale"] else "     "
            print(f"{flag} {r['id']} {r['worker']} sent {r['sent_at']} "
                  f"({r['age_min']}min, 重派{r['resends']}次) {r['content']}")
    return 0


def cmd_list(args):
    data = load()
    rows = data["tasks"]
    if args.worker_id:
        rows = [t for t in rows if t["worker_id"] == args.worker_id]
    if args.worker_label:
        rows = [t for t in rows if t["worker"] == args.worker_label]
    if args.status:
        rows = [t for t in rows if t["status"] == args.status]
    # 按（技师号，序号）排：1-1、1-2、2-1、88-1……；拆不出的排最后
    rows = sorted(rows, key=lambda t: parse_id(t["id"]))
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        if not rows:
            print("无匹配的单")
            return 0
        for t in rows:
            extra = ""
            if t["status"] == "done":
                extra = f" done {t.get('done_at')} file={t.get('filename') or '-'}"
            print(f"{t['id']} [{t['status']}] {t['worker']} sent {t.get('sent_at')}"
                  f"{extra} 重派{len(t.get('resends', []))}次 {t.get('content', '')[:60]}")
    return 0


def cmd_show(args):
    data = load()
    task = find(data, args.task_id)
    if task is None:
        print(f"找不到单 {args.task_id}", file=sys.stderr)
        return 1
    print(json.dumps(task, ensure_ascii=False, indent=2))
    return 0


def cmd_seen(args):
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            seen = json.load(f)
        if not isinstance(seen, list):
            seen = []
    except (FileNotFoundError, ValueError):
        seen = []
    added = [r for r in args.reply_id if r not in seen]
    seen.extend(added)
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, SEEN_PATH)
    print(f"seen +{len(added)} (共 {len(seen)})")
    return 0


REPORTS_SEEN_PATH = os.path.join(LEADER_DIR, "reports_seen.json")


def cmd_seen_report(args):
    """把已处理的 report id 记入 reports_seen.json（推回单用，
    与 replies_seen.json 分开记）。"""
    try:
        with open(REPORTS_SEEN_PATH, encoding="utf-8") as f:
            seen = json.load(f)
        if not isinstance(seen, list):
            seen = []
    except (FileNotFoundError, ValueError):
        seen = []
    added = [r for r in args.report_id if r not in seen]
    seen.extend(added)
    tmp = REPORTS_SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, REPORTS_SEEN_PATH)
    print(f"seen-report +{len(added)} (共 {len(seen)})")
    return 0


def main():
    ap = argparse.ArgumentParser(description="musehub 领队账本")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add", help="记一单（/send 发出后记）")
    p.add_argument("--worker-label", required=True, help="技师名字，见 WORKERS")
    p.add_argument("--worker-id", required=True, help="worker-0/1/2")
    p.add_argument("--content", required=True, help="任务内容原文")
    p.add_argument("--sent-at", default=None, help="ISO UTC，默认现在")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("done", help="结一单（写回单原文/文件名/done_at）")
    p.add_argument("task_id", help="例如 1-1")
    p.add_argument("--result", required=True, help="回单原文")
    p.add_argument("--filename", default=None, help="交货文件名，多个用逗号分隔")
    p.add_argument("--done-at", default=None, help="ISO UTC，默认现在")
    p.set_defaults(func=cmd_done)

    p = sub.add_parser("resend", help="记一次重派（同一单号继续走，最多 2 次）")
    p.add_argument("task_id", help="例如 1-1")
    p.add_argument("--to-worker", required=True, help="worker-0/1/2")
    p.add_argument("--reason", required=True, help="重派原因，例如 10分钟无回复")
    p.set_defaults(func=cmd_resend)

    p = sub.add_parser("pending", help="列出未结单，含超时判断")
    p.add_argument("--stale-mins", type=int, default=10, help="超过多少分钟算超时，默认 10")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_pending)

    p = sub.add_parser("list", help="按工人/状态列账")
    p.add_argument("--worker-id", default=None)
    p.add_argument("--worker-label", default=None)
    p.add_argument("--status", default=None, choices=["sent", "done"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="看一单全文")
    p.add_argument("task_id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("seen", help="把已处理的 reply id 记入 replies_seen.json")
    p.add_argument("reply_id", nargs="+")
    p.set_defaults(func=cmd_seen)

    p = sub.add_parser("seen-report", help="把已处理的 report id 记入 reports_seen.json")
    p.add_argument("report_id", nargs="+")
    p.set_defaults(func=cmd_seen_report)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
