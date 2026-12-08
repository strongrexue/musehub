# 账本 → 中控台同步口径（可选功能）

中控台是你自己的 Muse 面板（artifact，用来在主对话里看任务和成品），
不是 musehub 部署的必需品。没有它一样能派单、收回单。只有你建了中控台
才需要这份口径和 ledger_to_snapshot.py、musehub-dashboard-sync hook。

中控台（artifact slug `<你的中控台 slug>`）的改动由领队亲自做。
本文件只定口径：领队账本 `~/workspace/musehub/ledger.json` 里的单怎么填进
中控台现有的 syncsnapshot 字段。

## 单号映射（核心）

- 领队单号是每个技师各自的序列：`1-1`、`1-2`……（1号技师）、
  `2-1`、`2-2`……（2号技师）、`3-1`、`3-2`……（3号技师），从 1 开始。
  跨技师引用用“技师-序号”组合形式（例如 `1-1`），tab 内只看序号就行。
- 领队单号（字符串，例如 `"1-1"`）直接当 dashboard 任务 key。注意：中控台现有的
  syncsnapshot 字段 `relay_id` 如果是数字型，装不下 `"1-1"` 这种字符串；
  中控台改动（artifact edit）时要把任务 key 改成接受字符串的领队单号
  （字段名可沿用 `relay_id` 或改名，由 builder 定）。账本里另有 `source: "leader"` 字段
  注明来源（领队单）。

## 字段对照

| 中控台 syncsnapshot 字段 | 账本来源 | 说明 |
|---|---|---|
| 任务 key（`relay_id` 字段，改后接受字符串） | `id` | `"1-1"` → `"1-1"`（字符串，领队单号本身） |
| `title` | `content` | 任务内容原文；过长时截断，detail 留全文 |
| `detail` | `content` | 全文 |
| `result` | `result` | 回单原文；未结为空字符串 |
| `created_at` | `sent_at` | ISO UTC；重派后以最新一次 sent_at 为准 |
| `done_at` | `done_at` | ISO UTC；未结为空字符串 ""（syncsnapshot 的 done_at 是 string 型，不要用 null） |
| `status` | `status` | `sent` / `done`，与账本一致 |
| `assign_to` | `worker_id` | **定为 worker_id**（`worker-0`/`worker-1`/`worker-2`），不用 label。理由：label 只作展示时再由 worker_id 映射（worker-0=1号技师，worker-1=2号技师，worker-2=3号技师）。 |

## 同步时机

- 派单记账后（`ledger.py add`）推一条 `sent` 的 snapshot。
- 结单后（`ledger.py done`）再推一条 `done` 的 snapshot（带 result/filename/done_at）。
- 重派后（`ledger.py resend`）推一条更新（assign_to 变为新 worker，created_at 变为新 sent_at，relay_id 不变——同一单号继续走）。

## 任务页：每技师一个 tab

- 任务页不再是所有人混在一起的大列表，改成按技师分 tab：1号技师一个 tab、
  2号技师一个 tab、3号技师一个 tab，点哪个看哪个。
- tab 动态生成：从账本/中控台数据里有哪些技师（worker label）就生成几个 tab；
  以后新技师入编（账本里出现新 label）自动多一个 tab，不改代码。
- 每个 tab 只显示该技师的单，按该技师自己的序号排（tab 内看序号就行，
  例如 1-1、1-2……按 1、2 排；跨 tab 引用才用“技师-序号”组合形式）。
  状态、结果、文件和原来一样。

## 不同步的东西

- `resends` 数组不同步到中控台（只留在账本里备查）。
