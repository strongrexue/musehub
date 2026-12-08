# musehub 领队安装包

这份是给朋友的 Muse（领队）用的：照着它把领队这边搭起来，就能派单、收回单、
对账、取文件、超时重派。先决条件是 musehub 已经部署好（muse2api + musehub
容器在跑，见仓库根目录的 README 和 docker-compose.yml）。

领队和技师是分开的：领队是你的主 Muse，技师是你另外的 Muse 账号。
后台（NAS 上的 musehub）伸不进任何一台 Muse 的 VM，领队和技师之间唯一的
联系就是发消息（musehub /send）。所以领队这边装的东西，都是领队自己 VM
里的工具 + 定时轮询（hook），不是后台远程装的。

## 领队是干什么的

一句话：记账本、派单、收回单、对账结单、取文件、超时重派。

- **记账本**：每派一单记一笔（ledger.py），每技师独立编号（1-1、2-1、3-1……），
  单号只存在账本里，不出现在发给技师的话里。
- **派单**：经 musehub POST /send，把号主口吻的任务消息发进技师对话。
  约 20 秒一单，发送器全局排队，多单同时发会等锁。
- **收回单**：技师干完活 POST /report 推回单（常驻脚本自动推），领队经
  hook 每 5 秒查 /reports，凭暗号对账。
- **对账结单**：回单到了先报结果给用户，再结账本、取文件、交付。
  文件类单子有两条回单：第一条带文件名（结单），第二条“已传完”确认（只登记）。
- **取文件**：文件在 NAS 交货目录里，领队用 nas_get.py（SSH/SFTP）取回，交给用户。
- **超时重派**：派单 10 分钟没回，先确认 /reports 里没有该单的回单，再重派
  （先同技师一次，再轮换），最多 2 次，超了停下来等人处理。
- **中控台同步（可选）**：账本变了就推全量快照到中控台面板，不挡汇报。

## 目录结构

领队把这些文件放在自己 VM 的 `~/workspace/musehub/` 里（和下面路径一致）：

| 文件 | 放哪里 | 干什么的 |
|---|---|---|
| `ledger.py` | `~/workspace/musehub/ledger.py` | 账本工具：add / done / resend / pending / list / show / seen-report |
| `ledger.json` | `~/workspace/musehub/ledger.json` | 账本（空模板，`{"tasks": [], "next": {...}}`，从 1 开始编号） |
| `dispatch-rules.md` | `~/workspace/musehub/dispatch-rules.md` | 派单措辞规则（必读：自然口吻、暗号、回单优先） |
| `check_reports_peek.py` | `~/workspace/musehub/check_reports_peek.py` | 回单探测器：只读查 /reports?peek=1，输出未见过的新回单 |
| `check_ledger_stale_peek.py` | `~/workspace/musehub/check_ledger_stale_peek.py` | 超时探测器：只读账本，输出 sent 超 10 分钟的单号 |
| `nas_get.py` | `~/workspace/musehub/nas_get.py` | 从 NAS 取文件（SFTP，密钥登录） |
| `install-task-template.md` | `~/workspace/musehub/install-task-template.md` | 技师安装单模板（后台自动入编照这份发；领队也可以照它手动派） |
| `ledger_to_snapshot.py`（可选） | `~/workspace/musehub/ledger_to_snapshot.py` | 账本 → 中控台快照生成器（只有建了中控台才需要） |
| `ledger-dashboard-sync.md`（可选） | `~/workspace/musehub/ledger-dashboard-sync.md` | 账本 → 中控台同步口径（只有建了中控台才需要） |
| `hooks/musehub-reports-watch.sh` | `~/hooks/scripts/musehub-reports-watch.sh` | 回单轮询脚本（5 秒） |
| `hooks/musehub-reports-watch.prompt.md` | 建 hook 时的 prompt（读这个文件填进去） | 回单处理指令 |
| `hooks/musehub-ledger-stale.sh` | `~/hooks/scripts/musehub-ledger-stale.sh` | 超时轮询脚本（60 秒） |
| `hooks/musehub-ledger-stale.prompt.md` | 建 hook 时的 prompt | 超时重派指令 |
| `hooks/musehub-dashboard-sync.sh`（可选） | `~/hooks/scripts/musehub-dashboard-sync.sh` | 中控台同步轮询脚本（60 秒） |
| `hooks/musehub-dashboard-sync.prompt.md`（可选） | 建 hook 时的 prompt | 中控台同步指令 |
| `owner-dispatch/service-key.txt`（自己建） | `~/workspace/musehub/owner-dispatch/service-key.txt`，权限 600 | 领队发单密钥（见下面“密钥怎么来”） |

技师那边的常驻脚本不在这个目录里，在仓库包的 `../worker-scripts/`：
`musehub-reportd.sh`（常驻推回单）、`musehub-uploadd.sh`（常驻传文件）。
领队要知道技师那边是什么流程（见“技师那边是干什么的”），但不用再放一份。

## 配置（占位符清单）

包里所有地址和 key 都是占位符，部署时换成你自己的。搜一遍下面这些，逐个填：

| 占位符 | 是什么 | 在哪里填 |
|---|---|---|
| `__YOUR_NAS_TAILNET__` | 你 NAS 的 tailnet 地址（例如 100.90.x.x） | `check_reports_peek.py`（或环境变量 `MUSEHUB_URL`）、`nas_get.py`、hook prompt 里的发送器地址 |
| `__YOUR_NAS_SSH_USER__` | NAS 上有权限读交货目录的 SSH 用户名 | `nas_get.py` |
| `__YOUR_PROXY__` / `<隧道代理>` | 领队 VM 连 tailnet 用的隧道代理（Muse 的 VM 里一般是 `hatch-egress-proxy:3130`，按你的环境改） | 派单/查回单的 curl 命令、hook prompt |
| `<NAS 交货目录>` | NAS 上技师交货的目录（标准布局是 `/vol1/1000/muse/`，按你的挂载改） | hook prompt（reports-watch、dashboard-sync） |
| `<你的中控台 slug>`（可选） | 你中控台 artifact 的 slug | dashboard-sync prompt、`ledger-dashboard-sync.md` |
| 技师名字 | 在 `ledger.py` 开头的 `WORKERS` 里改成你自己的技师名字和数量（例如 `{"worker-0": "1号技师", ...}`）。label 开头的数字会当作单号前缀（“12号技师”的单是 12-1），开头没数字时用 worker-id 的数字。 | `ledger.py`、`ledger.json` 里的 `next` |

## 密钥怎么来

- **领队发单密钥（PMO_SEND_KEY）**：发送器第一次启动时自动生成，写在 NAS 的
  `/svcdata/send-key.txt`（宿主机路径见你的 compose 里 `musehub-data` 的挂载）。
  部署完从 NAS 上读出来，存到领队 VM 的
  `~/workspace/musehub/owner-dispatch/service-key.txt`，权限 600。
  领队派单、查回单都用这个 key。不要把它发在聊天里，也不要写进仓库。
- **上传密钥（PMO_UPLOAD_KEY）**：技师推回单、传文件用的，全局一个。领队
  平时用不到它（领队读 /reports 用发单密钥，取文件走 SSH）。
  技师拿 key 的办法见“技师自动入编”——凭一次性口令去取，key 本身不进聊天。

## 安装步骤

1. 把 `leader/` 里的文件拷到领队 VM 的 `~/workspace/musehub/`（hook 脚本拷到
   `~/hooks/scripts/`），按上面“配置”一节把占位符换成你自己的。
2. 把发单密钥存到 `~/workspace/musehub/owner-dispatch/service-key.txt`（权限 600）。
3. 在 `ledger.py` 开头的 `WORKERS` 里改成你自己的技师名字和数量；
   `ledger.json` 里的 `next` 跟着改（每个 worker-id 从 1 开始）。
4. 领队 VM 上装好 SSH 密钥登录 NAS（`~/.ssh/id_ed25519`，`nas_get.py` 用它取文件），
   并确认 `HTTPS_PROXY` 环境变量指向隧道代理（`check_reports_peek.py` 和
   `nas_get.py` 靠它连 tailnet）。
5. 建两个 hook（必须）：
   - `musehub-reports-watch`：轮询脚本 `~/hooks/scripts/musehub-reports-watch.sh`，
     prompt 读 `hooks/musehub-reports-watch.prompt.md` 全文填进去，间隔 5 秒。
   - `musehub-ledger-stale`：轮询脚本 `~/hooks/scripts/musehub-ledger-stale.sh`，
     prompt 读 `hooks/musehub-ledger-stale.prompt.md` 全文填进去，间隔 60 秒。
   （可选）建了中控台面板再建 `musehub-dashboard-sync`：脚本
   `~/hooks/scripts/musehub-dashboard-sync.sh`，prompt 读
   `hooks/musehub-dashboard-sync.prompt.md`，间隔 60 秒。
6. 语法检查：`python3 -m py_compile ledger.py check_reports_peek.py check_ledger_stale_peek.py ledger_to_snapshot.py`，
   `bash -n hooks/*.sh`。
7. 派一单文本测试（见“日常流程”），确认回单能收到、账本能结单；再派一单图片
   测试，确认文件能取回、交付。

## 日常流程（派单 → 收回单 → 汇报）

1. **派单**：先 `ledger.py add --worker-label <技师名> --worker-id <worker-id> --content "<任务原文>"` 记一单（单号自动编），
   再经 musehub POST /send 把同样内容发进技师对话（见“常用命令”）。
   任务原文按 `dispatch-rules.md` 写：号主口吻、只写要做的事、带一个独立暗号。
2. **等回单**：`musehub-reports-watch` 每 5 秒查 /reports，有新回单就唤醒领队处理。
3. **收回单**：按 prompt 来——GET /reports 排空队列，按暗号对账本结单
   （`ledger.py done <单号> --result <回单> [--filename <文件>]`），
   登记 `ledger.py seen-report <report id>`。有文件就去 NAS 取（`nas_get.py`，
   多个文件并行取），取到了交给用户；文件还在传就先报“文件还在传”。
   第二条“已传完”回单只登记、不重复结单。
4. **汇报**：收到回单先告诉用户结果，对账结单、推中控台排在交付之后。
5. **超时**：`musehub-ledger-stale` 每 60 秒查账本，sent 超 10 分钟没回的单，
   先确认 /reports 里没有该单的回单，再重派（同技师一次，再轮换），
   `ledger.py resend <单号> --to-worker <新工人> --reason <原因>` 记一笔。
   同一单最多重派 2 次，超了停下来等人处理。
6. **中控台同步（可选）**：账本变了，`musehub-dashboard-sync` 每 60 秒
   轮询指纹，跑 `ledger_to_snapshot.py` 生成快照，原样推 syncsnapshot。
   不要手工转录账本。

## 派单规矩（要点，详见 dispatch-rules.md）

- 只写直白任务陈述句，不引第三方原文、不写元指令。
- 号主口吻：只写任务本身，不带系统前缀、不写单号、不提账本/回单/系统。
- 每单一个独立暗号，工人照抄进回单，领队凭暗号对账。
- 措辞救不了动作本身被拦的单，改通道（owner-message）才有用。
- 回单一个都不能漏：以实查 /reports 为准，不只等推送。
- 先报结果再推中控台；文件单先推回单再传文件。

## 技师那边是干什么的

技师收到任务后：干活 → 回话 → 写回单 JSON 到 `~/.musehub/report-queue/`，
常驻 `musehub-reportd.sh`（2 秒一轮）自动 POST /report；文件单先写第一条
回单（带文件名），再把文件 + 同名 `.json` 说明放进 `~/.musehub/outbox/`，
常驻 `musehub-uploadd.sh`（2 秒一轮）自动 POST /upload，传完再推一条
“已传完”回单。技师不用手动调接口，也不用在对话里说“传完了”。
脚本在仓库包的 `../worker-scripts/`，`__WORKER_LABEL__`、`__YOUR_NAS_TAILNET__`、
`__YOUR_PROXY__` 三个占位符按技师自己的改。

## 技师自动入编（已实现，2026-12-08）

朋友在后台点一下“设为技师”，后台就自动把安装单发过去（脚本 + 一次性口令
都带上），技师收到自己装、自己凭口令取 key、自己测。领队不用再手动写安装单。

- **一次性口令**：后台生成，10 分钟有效、用一次作废。领队把口令（不是 key）
  发在安装单消息里，口令进聊天没事。
- **取 key**：技师凭口令 `POST /onboard` 取一次上传 key，存进自己那个只有
  自己能读的文件（`~/.musehub/upload-key.txt`，权限 600），口令随即作废。
  key 本身绝不进聊天。
- **安装单内容**：见 `install-task-template.md`。自动入编就是后台照这份模板
  自动发；领队也可以照这份手动派（比如重派）。
- **自测**：技师装完传一个测试文件（内容写 `ok`），领队确认回单和文件都到了，
  入编就算完成。

## 常用命令

把 `<你的 NAS tailnet 地址>`、`<隧道代理>` 换成你自己的。发单密钥从
`~/workspace/musehub/owner-dispatch/service-key.txt` 读（不要写进命令历史里
的明文 key，用 `$(cat ...)`）。

```bash
# 派单（worker 是 "0"/"1"/"2"，按 worker-id 的数字；message 是任务原文）
curl -s --proxy http://<隧道代理> -X POST http://<你的 NAS tailnet 地址>:18611/send \
  -H "Authorization: Bearer $(cat ~/workspace/musehub/owner-dispatch/service-key.txt)" \
  -H 'Content-Type: application/json' \
  --data @/tmp/send.json
# /tmp/send.json 内容：{"worker": "0", "message": "<任务原文>"}
# 建议用 python json.dump 生成这个文件，别手拼 JSON（中文和换行容易错）

# 只读看回单队列（不排空）
curl -s --proxy http://<隧道代理> "http://<你的 NAS tailnet 地址>:18611/reports?peek=1" \
  -H "Authorization: Bearer $(cat ~/workspace/musehub/owner-dispatch/service-key.txt)"

# 排空回单队列（领队处理时用，不带 peek）
curl -s --proxy http://<隧道代理> http://<你的 NAS tailnet 地址>:18611/reports \
  -H "Authorization: Bearer $(cat ~/workspace/musehub/owner-dispatch/service-key.txt)"

# 健康检查（不用认证）
curl -s --proxy http://<隧道代理> http://<你的 NAS tailnet 地址>:18611/health

# 从 NAS 取文件（remote 是 NAS 上的路径，local 是领队 VM 上的路径）
python3 ~/workspace/musehub/nas_get.py <NAS 交货目录>/<技师label>/<文件名> ~/workspace/musehub/deliveries/<文件名>
```

发送说明：发送器全局排队，一次只发一单，约 20 秒；多单同时发会等锁。
`verified: false` 不一定是没发出去（长消息偶尔 tail 里没见到），以技师
那边是否收到、是否回单为准，不要只凭这个字段重发（重发可能发两遍）。

## 中控台面板（可选）

中控台是你自己的 Muse 面板（artifact），用来在主对话里看任务和成品，
不是 musehub 部署的必需品。没有它一样能派单、收回单。建了才需要
`ledger_to_snapshot.py`、`ledger-dashboard-sync.md` 和
`musehub-dashboard-sync` hook；没建就不用管这三样。
同步口径：`relay_id` = 账本单号字符串，`assign_to` = worker-id，
`title`/`detail` = 任务内容（300/4000 字截断），`result` = 回单，
`created_at` = sent_at，`done_at` = done_at（未结为空字符串 ""，不要用 null），
`status` 与账本一致。含可执行脚本的内容先脱敏（截到脚本标记处并注明省略），
状态/结果照常同步。

## 没覆盖到的缺口

- **自动派单还没整单实测过**：一次性口令接口（`POST /onboard`）已实测
  （生成、取 key、一次作废、错口令都通）。但“入编即自动派安装单”这条整链路
  还没对真技师跑过——三个技师都已入编，没有安全的测试目标，重派会打扰他们。
  朋友第一次真正入编新技师时就是实测，派单走的是已验证过的发送接口。
- **领队 VM 的 SSH 密钥登录 NAS**：`nas_get.py` 靠它取文件，部署时要先配好
  （NAS 上加领队 VM 的公钥，`~/.ssh/id_ed25519`）。
- **隧道代理**：领队 VM 连 NAS tailnet 地址要走隧道代理（`HTTPS_PROXY` 环境
  变量 + 3130 端口）。你的代理地址/端口如果和占位符不一样，`check_reports_peek.py`
  和 `nas_get.py` 里对应改。
- **技师状态**：后台按“有没有在途的单”自动算（有在途 = 工作中，有会话无在途 =
  待命，无会话 = 离线），不是手动改的；中控台面板上的技师状态如果是手动改的
  标签，同样改成自动显示才一致。
