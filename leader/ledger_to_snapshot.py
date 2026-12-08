#!/usr/bin/env python3
"""账本 -> 中控台快照生成器（2026-12-08，脚本生成全量，替代手工转录）。

读 ~/workspace/musehub/ledger.json，按 ~/workspace/musehub/ledger-dashboard-sync.md 的口径
生成 syncsnapshot 的 tasks 参数，写到 ~/workspace/musehub/dashboard-snapshot.json。
- relay_id = 账本 id（字符串，如 "88-1"）；assign_to = worker_id
- title = content 前 300 字；detail = content 前 4000 字；result = result 或 ""
- created_at = sent_at；done_at = done_at，未结为空字符串 ""（注意：口径文档
  写“未结为 null”，但 syncsnapshot 的 done_at 是 string 型，且中控台现存
  未结单存的就是 ""，故用 ""，不用 null）；status 与账本一致
- syncsnapshot 单次最多 100 条，超了按 100 一批分批（upsert 按 key，全量可自愈）
只生成、不推送；推送由 musehub-dashboard-sync 的 worker 拿着这个文件调 syncsnapshot。
"""
import json
import os
from datetime import datetime, timezone

# 领队工作目录下的账本和快照输出。朋友的领队照这个布局放就行。
_LEADER_DIR = os.path.join(os.path.expanduser("~"), "workspace", "musehub")
LEDGER = os.path.join(_LEADER_DIR, "ledger.json")
OUT = os.path.join(_LEADER_DIR, "dashboard-snapshot.json")
TITLE_MAX = 300
DETAIL_MAX = 4000
RESULT_MAX = 4000
BATCH_MAX = 100

# 可执行脚本标记：中控台 syncsnapshot 拒收含可执行脚本的内容（例如内含 bash 脚本
# 的安装单）。含这些标记的任务，title/detail/result 在第一个标记处截断并注明
# 省略，状态/结果照常同步。
SCRIPT_MARKERS = ('#!', '```bash', '```sh', '```shell')
OMIT_NOTE = '\n[以下为可执行脚本内容，已省略，详见账本]'


def sanitize(text, max_len):
    """去可执行脚本 + 截断。返回 (处理后文本, 是否因脚本标记截断)。"""
    cut = len(text)
    for m in SCRIPT_MARKERS:
        i = text.find(m)
        if i != -1:
            cut = min(cut, i)
    if cut < len(text):
        base = text[:cut].rstrip()
        base = base[:max(0, max_len - len(OMIT_NOTE))]
        return base + OMIT_NOTE, True
    return text[:max_len], False


def trunc(s, n):
    return s if len(s) <= n else s[:n]


def main():
    with open(LEDGER, encoding='utf-8') as f:
        ledger = json.load(f)
    tasks_in = ledger['tasks']
    tasks_out = []
    truncated = {'title': 0, 'detail': 0, 'result': 0, 'sanitized': 0}
    for t in tasks_in:
        for field in ('id', 'worker_id', 'content', 'sent_at', 'status'):
            if not t.get(field):
                raise ValueError(f"task {t.get('id')} 缺少 {field}")
        content = t['content']
        result = t.get('result') or ''
        title, s1 = sanitize(content, TITLE_MAX)
        detail, s2 = sanitize(content, DETAIL_MAX)
        result, s3 = sanitize(result, RESULT_MAX)
        if s1 or s2 or s3:
            truncated['sanitized'] += 1
        if len(title) < len(content) and not s1:
            truncated['title'] += 1
        if len(detail) < len(content) and not s2:
            truncated['detail'] += 1
        if len(result) < len(t.get('result') or '') and not s3:
            truncated['result'] += 1
        tasks_out.append({
            'relay_id': t['id'],
            'assign_to': t['worker_id'],
            'title': title,
            'detail': detail,
            'status': t['status'],
            'result': result,
            'created_at': t['sent_at'],
            'done_at': t.get('done_at') or '',
        })
    batches = [tasks_out[i:i + BATCH_MAX]
               for i in range(0, len(tasks_out), BATCH_MAX)]
    payload = {
        'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'ledger_tasks': len(tasks_out),
        'batches': [{'tasks': b} for b in batches],
        'truncated': truncated,
    }
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"tasks={len(tasks_out)} batches={len(batches)} "
          f"truncated={truncated} out={OUT}")
    print(f"first={tasks_out[0]['relay_id']} last={tasks_out[-1]['relay_id']}")


if __name__ == '__main__':
    main()
