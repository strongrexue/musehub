# 领队配置包（leader-package-new）

添加领队后自动派安装单；领队凭一次性口令 bootstrap 拉配置与 send key，
自行装好账本 / hooks / 派单规则 / 回单监听 / 超时唤醒 / 取文件核对，
健康检查后回传确认，后台显示「已配置」。包内不含任何真实地址、账号、
密钥、代理或任务数据——全部由 bootstrap 响应注入。

**与天上人间无关**：本包默认不装任何 dashboard 同步（`dashboard: false`
写死在生成的 config 里），没有中控台、成品库、快照推送之类组件。

## 访问模式（只保留 direct 公网直连）

领队与技师只经公网 HTTPS 地址回连 NAS（经 Lucky 等反向代理只
放行 API 路径），`access_mode` 恒为 `direct`、`proxy` 恒为空，
不走任何隧道代理；VM 出公网走环境出口代理，HTTPS 正常校验证书。
安装单与 bootstrap 下发公网地址，领队包据此生成 `config.json`，
不要手工改地址。重派领队安装单时安装器更新已有 config 的
`musehub_url` / `proxy` / `access_mode`（proxy 清空），账本与
send key 不覆盖。

## 包内容

| 文件 | 用途 |
|---|---|
| `install.py` | 幂等安装器：bootstrap 兑换 → 落文件 → 健康检查 → 确认回传 |
| `install-task-template.md` | 添加领队后自动派发的安装单模板（占位符由后端替换） |
| `ledger.py` | 账本：add / match / done / resend / pending / list / show / next-worker / seen-report；动态名册、确认类不结单、重派上限 2、长时/钉住不轮换 |
| `check_reports_peek.py` | 回单探测（只读 peek）：系统小贴士过滤、seen/woken 去重节流 |
| `check_ledger_stale_peek.py` | 超时探测（只读）：普通 10 分钟 / 长时 4 小时，long/pinned/exhausted 标记与节流提醒 |
| `wake_stale_workers.py` | 超时先自动唤醒技师 VM（不发可见消息），每人 30 分钟最多一次 |
| `fetch_file.py` | 文件两步交付的取文件 + 大小核对（不对重取一次，仍不对拒绝交付） |
| `dispatch-rules.md` | 现行派单/回单规则（无暗号短自然句、按人匹配、确认不结单、两步交付、超时唤醒与轮换） |
| `hooks/*.sh` | 两个 hook 脚本模板（`__PMO_DIR__` 占位，安装时替换） |
| `hooks/*.prompt.md` | 两个 hook 的处理 prompt（同上） |
| `hooks/definitions/*.json` | 可直接注册的 hook 定义模板（`__HOME__`/`__PMO_DIR__` 占位，安装时渲染） |
| `config.example.json` | config 结构示例（占位值，勿直接使用） |
| `VERSION` | 包版本（bootstrap 未给 package_version 时的兜底） |
| `tests/test_package.py` | 自测：临时 HOME 首次/重复安装、不覆盖账本、match、确认不结单、语法与敏感扫描 |

## 期望接口（与后端约定）

后端子任务并行实现；路径常量集中在 `install.py` 顶部，后端若改名只改那里。

```
POST {musehub_url}/leader/bootstrap
  body: {"code": "<一次性口令>"}
  200:  {"send_key": "...", "musehub_url": "...",
         "roster": [{"id": "...", "name": "..."}],
         "dashboard": false, "package_version": "...",
         "access_mode": "direct", "proxy": "",
         "file_url_template": "...",
         可选 "stale_secs"/"long_stale_secs"/"long_task_markers"/
              "frozen_worker_ids"/"wake_min_interval_secs"/"stale_remind_secs"}
  口令一次性：兑换成功即失效；失败不泄露已用/未用状态细节。

GET  {musehub_url}/health
  200: 任意 JSON（健康检查）

GET  {musehub_url}/reports?peek=1
  Authorization: Bearer <send_key>
  200: {"reports": [...]}（只读不排空，健康检查 + 回单监听共用）

POST {musehub_url}/leader/confirm
  Authorization: Bearer <send_key>
  body: {"version": "...", "ok": true, "detail": "..."}
  200: 后台据此把该领队显示为「已配置」（ok=false 显示配置异常 + detail）
```

既有接口沿用：`POST /send`（派单）、`POST /report`（技师回单）、
`GET /reports`（排空取回单）、`POST /wake`（唤醒技师 VM）、文件上传通道。
`file_url_template` 若后端提供，格式如
`{musehub_url}/files/{worker}/{filename}`，`fetch_file.py` 按此下载并核对；
不提供时领队用 `fetch_file.py --src <共享存储路径>` 取文件。

## 安装步骤

前置：领队收到安装单（内含 musehub 地址与一次性口令）和本配置包。

```bash
python3 install.py --musehub-url <地址> --code <一次性口令>
# 可选：--target <领队目录>（默认 ~/workspace/pmo）
#       --hooks-dir <目录>（默认 ~/hooks）
#       --proxy <代理>（bootstrap 也可注入）
#       --force-config（已有 config/key 时也替换；账本永不覆盖）
#       --skip-network（只落文件，不做健康检查/确认）
# 离线注入：--config-file <bootstrap 响应 JSON 文件>
```

安装器依次：① bootstrap 兑换；② 落文件；③ `GET /health` +
`GET /reports?peek=1` 健康检查；④ `POST /leader/confirm` 回传
`{version, ok, detail}`。输出 JSON 摘要，不含密钥原值。
确认失败不丢安装结果：网络恢复后在已装目录无参数重跑 `install.py`
即可——沿用已有 config/send-key 重新落代码、健康检查并补确认，
不需要新口令。

装完还需领队按运行环境方式注册/启用两个 hook（定义已渲染到
`~/hooks/definitions/`）：`musehub-reports-watch`（5 秒查回单）、
`musehub-ledger-stale`（60 秒查超时，顺带自动唤醒）。

## 装到哪

领队目录（默认 `~/workspace/pmo/`）：

- 代码：`ledger.py`、`check_reports_peek.py`、`check_ledger_stale_peek.py`、
  `wake_stale_workers.py`、`fetch_file.py`、`dispatch-rules.md`、
  两个 hook prompt 的渲染副本
- 配置：`config.json`（600，musehub_url/动态名册/阈值，`dashboard:false`）、
  `send-key.txt`（600）
- 数据：`ledger.json`、`reports_seen.json`、`replies_seen.json`、
  `reports_woken.json`、`stale_woken.json`、`wake_state.json`

hooks 目录（默认 `~/hooks/`）：`scripts/musehub-*.sh`、
`definitions/musehub-*.json`（路径已替换为实际目录）。

## 幂等与不覆盖

- 重复安装：代码相同跳过、不同先备份 `<文件>.bak-<时间戳>` 再更新；
  `ledger.json` 与各 seen/state 文件已存在一律保留，永不覆盖；
  `config.json`/`send-key.txt` 已存在默认保留并在摘要里提示，
  `--force-config` 才替换（账本仍不覆盖）。
- 密钥文件权限恒为 600（含 --force-config 替换后）。

## 卸载 / 重装

- 卸载：停用/删除两个 hook（`~/hooks/definitions/musehub-*.json` 与
  `~/hooks/scripts/musehub-*.sh`），删除领队目录即可；账本
  `ledger.json` 是派单记录，删前请确认不再需要（建议先备份）。
  卸载后后台「已配置」状态由后台侧处理（本包不回传卸载）。
- 重装：重跑 `install.py`（新口令或 `--config-file`）；已有账本与
  配置默认保留，要换配置加 `--force-config`。彻底重来则先按卸载
  删干净再装。

## 自测

```bash
python3 tests/test_package.py
```

临时 HOME + 本地 stub 服务实测：首次安装、重复安装幂等、不覆盖已有
账本、密钥 600、账本 match（first/second/unmatched）、确认类不结单、
小贴士过滤、超时长时阈值、语法检查、敏感信息扫描（应 0 命中）。
