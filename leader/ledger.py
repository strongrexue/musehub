#!/usr/bin/env python3
"""领队账本（动态名册版）。

账本文件：与本脚本同目录的 ledger.json（可用环境变量 PMO_DIR 改目录）。
名册：同目录 config.json 的 roster 字段，由 bootstrap 注入，格式
  {"roster": [{"id": "<技师id>", "name": "<技师名>"}, ...]}
名册人数不写死；config.json 不存在或 roster 为空时，add 接受任意
--worker-id/--worker-label 组合并记进账本的 workers 表，之后照常匹配。

账本格式：{"tasks": [...], "next": {"<技师id>": 1, ...}, "workers": {...}}
每单字段：
  id         单号 "<技师号>-<序号>"，每位技师各自从 1 编号；技师号取
             技师名开头的数字，没有则取技师 id 的数字部分，再没有用 id 本身。
  worker     技师名（回单匹配按这个名字走）
  worker_id  技师 id（名册里的 id）
  content    派单原文（经 musehub /send 发出的自然句原文）
  sent_at    ISO UTC，实际发出时间
  status     "sent"（已派未回）或 "done"（已结）
  result     回单原文（未结为空字符串）
  filename   交货文件名（可空；多个用逗号分隔）
  done_at    ISO UTC（未结为 null）
  resends    [{"at", "to_worker", "reason"}]，同一单最多 2 次
  long       长时/专业任务标记：超时阈值更长、不自动轮换
  pinned     钉住标记：只能重发给同一技师，不轮换
  stale_secs 自定义超时秒数（null = 用默认/长时阈值）

用法：
  ledger.py add --worker-id <id> [--worker-label <名>] --content "任务原文"
                [--long] [--pin] [--stale-secs N] [--sent-at ISO]
  ledger.py match --worker-label <名> --result "回单原文" [--filename xxx]
                # 只读匹配，不结单；输出 JSON {task, kind, score, reason}
                # kind: first（首次回单）/ second（已传完确认）/ unmatched
  ledger.py done <单号> --result "回单原文" [--filename xxx]
                # 确认/进度/卡点类回单会被拒绝结单（见 is_confirmation_only）
  ledger.py resend <单号> --to-worker <id> --reason "原因"
  ledger.py pending [--stale-mins 10] [--json]
  ledger.py list [--worker-id <id>] [--worker-label <名>] [--status sent|done] [--json]
  ledger.py show <单号>
  ledger.py next-worker --from <id>   # 按名册顺序给出轮换的下一位（跳过冻结名单）
  ledger.py seen-report <report id>...  # 登记已处理回单，防重复唤醒
  ledger.py seen <reply id>...          # 同上（对话回复兜底路）
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

PMO_DIR = os.environ.get("PMO_DIR") or os.path.dirname(os.path.abspath(__file__))
LEDGER_PATH = os.path.join(PMO_DIR, "ledger.json")
CONFIG_PATH = os.path.join(PMO_DIR, "config.json")
SEEN_PATH = os.path.join(PMO_DIR, "replies_seen.json")
REPORTS_SEEN_PATH = os.path.join(PMO_DIR, "reports_seen.json")
MAX_RESENDS = 2  # 同一单最多重派 2 次（原单 + 2 次 = 最多 3 次派出）


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def roster():
    """动态名册：[(id, name), ...]，顺序即轮换顺序。"""
    out = []
    for item in load_config().get("roster") or []:
        if isinstance(item, dict) and item.get("id") is not None:
            wid = str(item["id"])
            out.append((wid, str(item.get("name") or wid)))
    return out


def frozen_ids():
    return {str(x) for x in (load_config().get("frozen_worker_ids") or [])}


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def prefix_for(worker_id, label):
    m = re.match(r"\s*(\d+)", str(label or ""))
    if m:
        return m.group(1)
    digits = re.sub(r"\D", "", str(worker_id or ""))
    if digits:
        return digits
    return re.sub(r"[^A-Za-z0-9]+", "-", str(worker_id)).strip("-") or "w"


def load(path=None):
    path = path or LEDGER_PATH
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        data = {"tasks": [], "next": {}, "workers": {}}
    data.setdefault("tasks", [])
    if not isinstance(data.get("next"), dict):
        data["next"] = {}
    if not isinstance(data.get("workers"), dict):
        data["workers"] = {}
    for wid, _name in roster():
        data["next"].setdefault(wid, 1)
    return data


def save(data):
    os.makedirs(PMO_DIR, exist_ok=True)
    tmp = LEDGER_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, LEDGER_PATH)


def normalize_id(task_id):
    s = str(task_id).strip()
    if s[:2].upper() == "L-":
        s = s[2:]
    return s


def parse_id(task_id):
    m = re.match(r"^(\d+)-(\d+)$", normalize_id(task_id))
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (1 << 30, 1 << 30)


def find(data, task_id):
    task_id = normalize_id(task_id)
    for t in data["tasks"]:
        if normalize_id(t["id"]) == task_id:
            return t
    return None


def resolve_worker(data, worker_id, worker_label):
    """校验/补全技师 id 与名。返回 (id, label) 或 (None, 错误信息)。
    名册非空时 id 必须在名册里，label 缺省取 名册名、给了必须一致；
    名册为空时接受任意组合并记进账本 workers 表。"""
    ros = dict(roster())
    if ros:
        if worker_id is not None and str(worker_id) not in ros:
            return None, f"worker-id 不在名册里：{worker_id}（名册：{', '.join(ros)}）"
        if worker_id is None and worker_label:
            inv = {v: k for k, v in ros.items()}
            if worker_label not in inv:
                return None, f"worker-label 不在名册里：{worker_label}"
            worker_id = inv[worker_label]
        if worker_id is None:
            return None, "需要 --worker-id 或 --worker-label"
        label = ros[str(worker_id)]
        if worker_label and worker_label != label:
            return None, f"worker-label 与名册不一致：{worker_id} 应为 {label}，收到 {worker_label}"
        return (str(worker_id), label), None
    if not worker_id or not worker_label:
        return None, "名册为空时 --worker-id 与 --worker-label 都要给"
    data["workers"][str(worker_id)] = worker_label
    return (str(worker_id), worker_label), None


def label_for_id(data, worker_id):
    ros = dict(roster())
    if str(worker_id) in ros:
        return ros[str(worker_id)]
    return data.get("workers", {}).get(str(worker_id))


# ---------- 回单匹配（按人/文件名/内容/时间） ----------
def _match_tokens(text):
    s = (text or "").lower()
    tokens = set(re.findall(r"[a-z]{2,}", s))
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        for i in range(len(run) - 1):
            tokens.add(run[i:i + 2])
    return tokens


def _filename_stem(filename):
    base = (filename or "").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def _match_score(result_tokens, content, filename):
    score = len(result_tokens & _match_tokens(content))
    stem = _filename_stem(filename)
    if stem and stem.lower() in (content or "").lower():
        score += 5
    return score


def match_receipt(data, worker_label, result, filename):
    """按人匹配回单（只认单、不结单）。返回 (单号|None, kind, score, reason)。
    a. 有 filename 且该技师已有同 filename 的已结单（取最近结的）
       -> second（"已传完"确认，第一条回单已结过它）。
    b. 否则看该技师待回（sent）的单：只有一单直接对上（first）；
       多单按内容重叠分打分，最高分 >0 且严格大于第二名才对上，
       分数打平取最近派出的那单仍不算对上——不瞎猜，报 unmatched。
    c. 没有待回单 -> unmatched（领队要把内容报给号主，不许只登记了事）。"""
    tasks = [t for t in data["tasks"] if t.get("worker") == worker_label]
    result_tokens = _match_tokens(result)
    if filename:
        done = [t for t in tasks
                if t.get("status") == "done" and (t.get("filename") or "") == filename]
        if done:
            done.sort(key=lambda t: t.get("done_at") or "")
            t = done[-1]
            return (t["id"], "second",
                    _match_score(result_tokens, t.get("content", ""), filename),
                    f"已结单 {t['id']} 的 filename 与回单一致，是已传完确认")
    sent = [t for t in tasks if t.get("status") == "sent"]
    if not sent:
        return None, "unmatched", 0, "该技师没有待回单"
    if len(sent) == 1:
        return (sent[0]["id"], "first",
                _match_score(result_tokens, sent[0].get("content", ""), filename),
                "该技师只有一单待回，直接对上")
    scored = sorted(
        ((_match_score(result_tokens, t.get("content", ""), filename), t)
         for t in sent),
        key=lambda x: (x[0], x[1].get("sent_at") or ""), reverse=True)
    best, second = scored[0][0], scored[1][0]
    if best > 0 and best > second:
        return scored[0][1]["id"], "first", best, f"内容重叠分 {best}，高于第二名 {second}"
    return None, "unmatched", best, f"最高分 {best}，未严格高于第二名 {second}，不瞎猜"


def cmd_match(args):
    data = load(args.ledger)
    label = args.worker_label
    if not label and args.worker_id:
        label = label_for_id(data, args.worker_id)
        if not label:
            # 名册/账本里都查不到时，退回按 worker_id 在任务里找名字
            for t in data["tasks"]:
                if str(t.get("worker_id")) == str(args.worker_id):
                    label = t.get("worker")
                    break
    if not label:
        print("需要 --worker-label，或能在名册/账本里查到的 --worker-id", file=sys.stderr)
        return 1
    task_id, kind, score, reason = match_receipt(data, label, args.result, args.filename)
    print(json.dumps({"task": task_id, "kind": kind, "score": score,
                      "reason": reason}, ensure_ascii=False))
    return 0


# ---------- 确认类回单不结单 ----------
# 只看回单 result + filename，不看任务号。
# _NOT_YET：还没做完/卡在某处/在等别人——出现即拦，优先于完工措辞。
# _CONFIRM：确认收到/开始做/正在做——只有这类措辞且无完工措辞时拦。
# _COMPLETE：完工/交货/状态正常——出现即不拦（除非 _NOT_YET 已命中）。
# 带文件或含「已传完」一律不拦。往安全方向偏：误拦时单保持待回，
# 领队确认真交货后可手动结；漏结（把确认当交货）才是事故。
_NOT_YET = [
    "还没", "就差", "还差", "没做完", "没交", "没传", "没好", "没做",
    "没拿到", "未完成", "等你", "需要你", "得你", "批准超时", "再试一次",
    "注册", "邮箱", "验证码", "key", "密钥",
    "拨不了", "关不了", "做不了", "没法", "不能", "不了",
]
_CONFIRM = [
    "收到", "收到了", "已收到", "明白", "了解", "知道了", "记下了", "记住了",
    "找到", "找到了", "看到", "看到了", "看过", "读了", "看完",
    "马上", "这就", "立刻", "开始", "着手", "动手", "开工",
    "正在", "在做", "做着", "进行中", "尽快", "争取", "稍等", "等我",
    "待会儿", "晚点", "试试", "接着做", "接着注册", "马上接着",
    "我去取", "去取", "按剧本", "按要求", "照做",
]
_COMPLETE = [
    "完成", "做完", "写完", "画完", "录完", "剪完", "弄完",
    "交上", "交了", "传完", "发给你", "发你", "附这儿", "附上", "给你了",
    "齐了", "都好了", "已交", "已完成", "已做好", "已写完", "已录好",
    "已传", "做好了", "写好了", "画好了", "录好了", "剪好了", "弄好了",
    "查完", "查完了", "已查", "已恢复", "已重启", "已装好", "已装",
    "已撤", "已停", "已删除", "已报", "已回复", "已说明", "已给出",
    "已改", "已建", "已拉起", "已按", "已在线", "在线", "正常", "搞定",
    "验证通过", "已失效", "已接替", "学完了", "已传完", "已关", "关了",
]


def is_confirmation_only(result, filename):
    """回单是否只是确认/进度/卡点、没交货。返回 (是否确认类, 原因)。"""
    r = result or ""
    if (filename or "").strip():
        return False, "带文件"
    if "已传完" in r:
        return False, "已传完"
    low = r.lower()
    hit_ny = [m for m in _NOT_YET if m.lower() in low]
    if hit_ny:
        return True, f"未完成/卡点：{hit_ny}"
    hit_cf = [m for m in _CONFIRM if m in r]
    hit_cp = [m for m in _COMPLETE if m in r]
    if hit_cf and not hit_cp:
        return True, f"仅确认/进度：{hit_cf}"
    return False, ""


# ---------- 命令 ----------
def cmd_add(args):
    data = load()
    resolved, err = resolve_worker(data, args.worker_id, args.worker_label)
    if err:
        print(err, file=sys.stderr)
        return 1
    worker_id, label = resolved
    seq = data["next"].get(worker_id, 1)
    task_id = f"{prefix_for(worker_id, label)}-{seq}"
    data["next"][worker_id] = seq + 1
    data["tasks"].append({
        "id": task_id,
        "source": "leader",
        "worker": label,
        "worker_id": worker_id,
        "content": args.content,
        "sent_at": args.sent_at or now_iso(),
        "status": "sent",
        "result": "",
        "filename": "",
        "done_at": None,
        "resends": [],
        "long": bool(args.long),
        "pinned": bool(args.pin),
        "stale_secs": args.stale_secs,
    })
    save(data)
    print(task_id)
    return 0


def cmd_done(args):
    data = load()
    task = find(data, args.task_id)
    if task is None:
        print(f"找不到单 {args.task_id}", file=sys.stderr)
        return 1
    blocked, why = is_confirmation_only(args.result, args.filename)
    if blocked:
        print(f"{args.task_id} 是确认类回单（{why}），未交货，不结单；请只"
              f"登记 seen-report 并汇报内容，等交货回单再结", file=sys.stderr)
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
    data = load()
    task = find(data, args.task_id)
    if task is None:
        print(f"找不到单 {args.task_id}", file=sys.stderr)
        return 1
    if task["status"] == "done":
        print(f"{args.task_id} 已结，不重派", file=sys.stderr)
        return 1
    if len(task.get("resends", [])) >= MAX_RESENDS:
        print(f"{args.task_id} 已重派 {len(task['resends'])} 次，达到上限，不再重派，"
              f"请报给号主等人处理", file=sys.stderr)
        return 1
    to_id = str(args.to_worker)
    if (task.get("pinned") or task.get("long")) and to_id != str(task.get("worker_id")):
        kind = "钉住" if task.get("pinned") else "长时/专业"
        print(f"{args.task_id} 是{kind}任务，不自动轮换给别人；只能重发给同一技师，"
              f"或先请号主确认再换人", file=sys.stderr)
        return 1
    label = label_for_id(data, to_id)
    if label is None:
        ros = dict(roster())
        print(f"to-worker 不在名册里：{to_id}（名册：{', '.join(ros) or '空'}）",
              file=sys.stderr)
        return 1
    task["resends"].append({"at": now_iso(), "to_worker": to_id, "reason": args.reason})
    task["worker_id"] = to_id
    task["worker"] = label
    task["sent_at"] = now_iso()
    save(data)
    print(f"{args.task_id} resend {len(task['resends'])}/{MAX_RESENDS} -> {to_id}")
    return 0


def cmd_next_worker(args):
    ros = roster()
    if not ros:
        print("名册为空，无法轮换", file=sys.stderr)
        return 1
    ids = [wid for wid, _ in ros]
    frozen = frozen_ids()
    start = ids.index(str(args.from_id)) if str(args.from_id) in ids else -1
    for step in range(1, len(ids) + 1):
        cand = ids[(start + step) % len(ids)]
        if cand not in frozen:
            print(json.dumps({"worker_id": cand, "worker": dict(ros)[cand]},
                             ensure_ascii=False))
            return 0
    print("名册里没有可轮换的技师（全被冻结）", file=sys.stderr)
    return 1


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
            "id": t["id"], "worker": t["worker"], "worker_id": t["worker_id"],
            "sent_at": t.get("sent_at"),
            "age_min": round(age_min, 1) if age_min is not None else None,
            "stale": bool(sent and sent < cutoff),
            "resends": len(t.get("resends", [])),
            "long": bool(t.get("long")), "pinned": bool(t.get("pinned")),
            "content": (t.get("content") or "")[:80],
        })
    rows.sort(key=lambda r: r.get("sent_at") or "")
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif not rows:
        print("无未结单")
    else:
        for r in rows:
            flag = "STALE" if r["stale"] else "     "
            print(f"{flag} {r['id']} {r['worker']} sent {r['sent_at']} "
                  f"({r['age_min']}min, 重派{r['resends']}次) {r['content']}")
    return 0


def cmd_list(args):
    data = load()
    rows = data["tasks"]
    if args.worker_id:
        rows = [t for t in rows if str(t["worker_id"]) == str(args.worker_id)]
    if args.worker_label:
        rows = [t for t in rows if t["worker"] == args.worker_label]
    if args.status:
        rows = [t for t in rows if t["status"] == args.status]
    rows = sorted(rows, key=lambda t: parse_id(t["id"]))
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif not rows:
        print("无匹配的单")
    else:
        for t in rows:
            extra = ""
            if t["status"] == "done":
                extra = f" done {t.get('done_at')} file={t.get('filename') or '-'}"
            print(f"{t['id']} [{t['status']}] {t['worker']} sent {t.get('sent_at')}"
                  f"{extra} 重派{len(t.get('resends', []))}次 {(t.get('content') or '')[:60]}")
    return 0


def cmd_show(args):
    data = load()
    task = find(data, args.task_id)
    if task is None:
        print(f"找不到单 {args.task_id}", file=sys.stderr)
        return 1
    print(json.dumps(task, ensure_ascii=False, indent=2))
    return 0


def _cmd_seen(path, ids, label):
    try:
        with open(path, encoding="utf-8") as f:
            seen = json.load(f)
        if not isinstance(seen, list):
            seen = []
    except (FileNotFoundError, ValueError):
        seen = []
    added = [r for r in ids if r not in seen]
    seen.extend(added)
    os.makedirs(PMO_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    print(f"{label} +{len(added)} (共 {len(seen)})")
    return 0


def main():
    ap = argparse.ArgumentParser(description="领队账本（动态名册）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add", help="记一单（/send 发出后立即记）")
    p.add_argument("--worker-id", default=None, help="名册里的技师 id")
    p.add_argument("--worker-label", default=None, help="技师名（缺省按名册补）")
    p.add_argument("--content", required=True, help="派单原文")
    p.add_argument("--long", action="store_true", help="长时/专业任务：阈值更长、不轮换")
    p.add_argument("--pin", action="store_true", help="钉住：只能重发给同一技师")
    p.add_argument("--stale-secs", type=int, default=None, help="自定义超时秒数")
    p.add_argument("--sent-at", default=None, help="ISO UTC，默认现在")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("done", help="结一单（确认类回单会被拒绝）")
    p.add_argument("task_id")
    p.add_argument("--result", required=True, help="回单原文")
    p.add_argument("--filename", default=None, help="交货文件名，多个用逗号分隔")
    p.add_argument("--done-at", default=None)
    p.set_defaults(func=cmd_done)

    p = sub.add_parser("resend", help="记一次重派（同一单号，最多 2 次）")
    p.add_argument("task_id")
    p.add_argument("--to-worker", required=True, help="重派给的技师 id")
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_resend)

    p = sub.add_parser("match", help="按人匹配回单（只读，不结单）")
    p.add_argument("--worker-label", default=None, help="回单的技师名")
    p.add_argument("--worker-id", default=None, help="或技师 id")
    p.add_argument("--result", required=True, help="回单原文")
    p.add_argument("--filename", default=None, help="回单带的文件名")
    p.add_argument("--ledger", default=None, help="账本路径，默认同目录 ledger.json")
    p.set_defaults(func=cmd_match)

    p = sub.add_parser("next-worker", help="按名册顺序给出轮换的下一位")
    p.add_argument("--from", dest="from_id", required=True)
    p.set_defaults(func=cmd_next_worker)

    p = sub.add_parser("pending", help="列未结单，标超时")
    p.add_argument("--stale-mins", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_pending)

    p = sub.add_parser("list", help="列账")
    p.add_argument("--worker-id", default=None)
    p.add_argument("--worker-label", default=None)
    p.add_argument("--status", default=None, choices=["sent", "done"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="看一单全文")
    p.add_argument("task_id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("seen", help="登记已处理的 reply id")
    p.add_argument("reply_id", nargs="+")
    p.set_defaults(func=lambda a: _cmd_seen(SEEN_PATH, a.reply_id, "seen"))

    p = sub.add_parser("seen-report", help="登记已处理的 report id")
    p.add_argument("report_id", nargs="+")
    p.set_defaults(func=lambda a: _cmd_seen(REPORTS_SEEN_PATH, a.report_id, "seen-report"))

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
