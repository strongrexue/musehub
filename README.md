# musehub

给自己的多个 Muse 账号派单、收回单、传文件的服务。跑在一个 Docker 容器里，
自带浏览器引擎（Playwright + Chromium），不依赖 muse2api。每个账号一个
Chromium profile（登录态存在 profile 目录里），派单时现起浏览器、发完即关。

账号导入走管理后台的**内嵌网页登录**（部署者本人登录，或给远程账号持有人
发一次性登录链接由本人登录），不需要、也不要粘贴 cookie。

## 里面有什么

| 文件 | 干什么 |
| --- | --- |
| `owner_send_service.py` | 发送器：`POST /send` 派单、`POST /upload` 收文件（含分片上传）、`POST /report` 收回单、`POST /onboard` 技师一次性口令取上传 key、`GET /leader/package` + `POST /leader/bootstrap` + `POST /leader/confirm` 领队自动配置、`GET /health` |
| `admin.py` | 容器管理后台：领队/技师卡片墙、内嵌登录导入账号、账号/代理测试、密钥管理；添加/设为领队后自动派领队安装单并显示配置状态（未配置/安装单已派/已配置/失败），带「重派领队安装单」按钮；设为技师时自动派技师安装单 |
| `login_session.py` | 内嵌网页登录会话：临时 Chromium 登录、一次性登录链接、验证后把会话存进该账号 profile |
| `pw_engine.py` | 自带发送引擎：Playwright 起带 profile 的 Chromium，开对话页、打字、点发送、验尾巴；含 HTTP 预续签与自动唤醒 |
| `mh_proxy.py` | 代理工具（归一化、分流、SOCKS 中继） |
| `Dockerfile` | 自有镜像：Python + Playwright + Chromium，GitHub Actions 自动构建发布 `ghcr.io/strongrexue/musehub:latest` |
| `migrate.py` | 迁移工具（仅旧部署迁移用）：在容器里跑，把种子 cookie 灌进各技师 profile 并验证登录，写 `accounts.json` 登记 |
| `extract_seed.py` | 迁移工具（仅旧部署迁移用）：在宿主机上跑，从旧的 muse2api `accounts.json` 里导出各技师 cookie 种子 |
| `leader/` | 领队配置包：账本、派单规则、回单/超时 hook、取文件核对、`install.py` 幂等安装器，见 `leader/README.md`。后端从代码目录的 `leader/` 子目录读它并打包下发（可用 `PMO_LEADER_PACKAGE_DIR` 改路径），不要把真实地址/密钥写进包里 |
| `start.sh` | 容器启动脚本，只监管 sender 一个进程 |
| `docker-compose.yml` | 通用部署文件，相对路径 + 占位符，普通 Docker Compose 就能跑 |
| `worker-scripts/musehub-reportd.sh` | 技师 VM 常驻脚本：盯 `~/.musehub/report-queue/`，推回单 |
| `worker-scripts/musehub-uploadd.sh` | 技师 VM 常驻脚本：盯 `~/.musehub/outbox/`，传文件（大文件分片），传完再推“已传完”回单 |
| `worker-scripts/pmo-peek.sh` | 技师 VM 自检脚本：每 5 秒跑一次，系统级 systemd unit 丢了从 `~/.musehub/` 原件重装、服务没活就拉起（后台派技师安装单时与上面两个脚本一起下发，缺一不派） |

中转站（relay）已于 2026-12-07 停用，不在这个包里；对话观察器（watcher）已于
2026-12-08 撤掉，回单只走 `/report`。天上人间式中控台不在这个包里，
领队配置默认不装任何 dashboard 同步。

## 领队自动配置（添加领队后自动派安装单）

领队不用手动装包、不用另行准备配置。流程：

1. **触发**：在管理后台添加领队账号、或把已有账号设为领队后，后台自动向
   领队主对话派发领队安装单，领队状态显示「安装单已派」。存量领队（升级前
   已在后台的）不会自动收到安装单，状态显示「未配置」，需要时点后台的
   「重派领队安装单」手动触发；已配置的领队也可以用这个按钮重派。
2. **口令**：安装单带一个一次性口令，30 分钟有效、只能兑换一次、绑定该
   领队账号；重派/重试会发新口令，旧口令作废，以最新一条安装单为准。
   send key 不进安装单文本，也不要把口令或 send key 发回对话或写进文件。
3. **第一步拉包**：领队按安装单里的指令凭口令直连公网 HTTPS 地址下载配置包并
   核对 SHA256（不一致就停下、不要装，回报重派）：

   ```bash
   curl -s "<公网地址>/leader/package" \
     -H "X-Leader-Code: <口令>" -o /tmp/musehub-leader-package.zip
   sha256sum /tmp/musehub-leader-package.zip   # 与安装单里给的 SHA256 对照
   mkdir -p ~/workspace/pmo/leader-package-src
   unzip -o /tmp/musehub-leader-package.zip -d ~/workspace/pmo/leader-package-src
   ```

   这一步的口令只校验、不核销，下载失败可以重试。
4. **第二步安装**：领队运行包内安装器，凭同一口令兑换配置：

   ```bash
   python3 ~/workspace/pmo/leader-package-src/install.py \
     --musehub-url <公网地址> --code=<口令>
   ```

   `install.py` 凭口令调 `POST /leader/bootstrap` 拿 send key 与脱敏名册
   （只有技师 ID 和名字），把账本、派单规则、回单/超时 hook、取文件工具
   装到领队 workspace 的 pmo 目录（幂等：重复运行不覆盖已有账本），做
   健康检查后调 `POST /leader/confirm` 回传确认。
5. **状态**：确认成功后后台领队状态变「已配置」；派送多次失败、配置包
   缺失或领队回报失败时显示「失败」并带原因，处理后点「重派领队安装单」
   重新走一遍（新口令）。口令过期也走重派，不要反复试旧口令。

装完领队还需按 `leader/README.md` 把两个 hook 注册启用。整个流程不装
天上人间/dashboard 同步。

## 部署前要改的几处

1. **`docker-compose.yml` 里的 `PMO_SEND_KEY`**：第一次部署自己生成一串随机字符填进去
   （至少 32 字），领队调派单接口用的鉴权。不要用别人的。领队自动配置时
   send key 由 bootstrap 兑换下发给领队，不用手工抄给领队。
2. **公网直连（唯一模式）**：有公网 IPv6/IPv4 + Lucky（DDNS + ACME
   证书 + HTTPS 反代），不用 Tailscale、不用逐台审批入网。公网地址
   启动后在后台「公网地址设置」填（持久化保存，不用写 compose）。见下节。
3. **管理后台默认账号**：`admin` / `admin`，第一次登录会强制改密
   （新密码至少 10 字），改完才能用其他后台功能。
4. **技师这边**：设为技师后后台自动派安装单（常驻脚本 + 一次性口令），
   技师凭口令取**自己的专属上传 key**（每人一把、服务端只存哈希），
   自己装、自己测，不用手工发 key。上传只认专属 key，旧全局
   上传 key 已作废、内网与公网都不认。

## 直连模式（NAS + Lucky，无 Tailscale/CF/VPS）

前提：宽带给公网 IPv6（或真公网 IPv4），Lucky 做 DDNS 解析与 HTTPS 反代。

1. Lucky 给专用子域名加 DDNS（AAAA 为主，有公网 IPv4 再加 A），
   ACME DNS 验证签证书。
2. Lucky 建 Web 主规则：高位端口、开 TLS、**默认规则关闭连接**；
   只建一条反向代理子规则，前端填专用子域名（不带路径），后端指本机
   `http://127.0.0.1:18612`（末尾不加路径或 `{path}`，compose 已把公网
   API 口只绑回环）。13 条 API 路径白名单已内置在 18612 公网监听
   （`POST /send`、`POST /wake`、`GET /reports`、`POST /report`、
   `POST /upload`、`POST /upload-chunk`、`POST /upload-complete`、
   `GET /download`、`POST /onboard`、`POST /leader/bootstrap`、
   `GET /leader/package`、`POST /leader/confirm`、
   `GET /files/{worker}/{filename}`，另有瘦身版 `GET /health` 只回状态），
   后台/登录/配置路径在该监听不存在，公网摸不到，不必在 Lucky 逐条拼
   子规则。不要用 TCP 端口转发代替 Web 反代，否则不终止 TLS。
3. 路由器/光猫 IPv6 防火墙只放行 Lucky 的高位端口到 NAS；
   18611（后台+内网 API）与 18612（公网 API 原生口）都不直接暴露。
4. musehub 后台「公网地址设置」填公网地址
   （如 `https://子域名:高位端口`，持久化保存）。
   之后添加领队/技师的安装单自动带公网地址。
5. 服务端纵深防御已内置：公网监听只认白名单方法+路径、限流、
   请求体上限、健康检查瘦身、每技师独立 key、口令哈希存储；
   Lucky 一条反代是入口，服务端守卫是第二层。想在 Lucky 再按路径
   拦截可作可选纵深防御，不是必需。

远程登录链接（朋友一次性登录页）默认不进公网白名单，
请在局域网完成账号导入，或临时放行、用完关闭。

## 运行方式

- 先打镜像：GitHub Actions 自动构建发布 `ghcr.io/strongrexue/musehub:latest`（在放 `Dockerfile` 的目录里，
  代码含 `leader/` 与 `worker-scripts/` 全部打进镜像，不用挂载代码目录；
  升级靠拉新代码重新 build）。数据放 `./musehub-data`，成品放 `./deliveries`。
- 账号登录态：每个账号一个 profile 目录 `./musehub-data/profiles/<账号 id>/`，
  登记在 `./musehub-data/accounts.json`（`{id, label, profile, enabled}`，不存 cookie）。
  新账号在管理后台用内嵌网页登录导入（本人登录或一次性登录链接）；
  已有旧部署的可用 `extract_seed.py` + `migrate.py` 把会话搬过来，不用重新登录。
- `docker compose up -d`，后台在内网 `:18611`，`/admin` 进管理页；
  公网 API 口 `:18612` 只绑回环供 Lucky 反代，不要直接映射到公网。

## 入编被安全检查拦住怎么办

任何一位技师都可能遇到。按顺序处理：① 号主在该技师对话里本人确认后继续；
② 重置该对话，回后台点「重派安装单」（新口令，旧的作废）；
③ 只是自检 hook 装不上时先接受无 hook，用一单真实任务证明回单/传文件链路；
④ 还不行就后台「移除」该技师（账号变回未入编）或删账号后重新添加入编。
不要改措辞反复试探安全检查。冻结唤醒是可选开关 `PMO_FROZEN_WORKERS=<技师id>`，默认不写无人冻结。详见部署方案 6.4。

包内不含任何真实 key、账号、地址、代理或 workers 数据，也没有 data/profile；
compose 里全是占位符与相对路径，部署时填自己的值。

详细部署流程见 [docs/部署方案.md](docs/部署方案.md)（无天上人间最小版为
推荐默认：只装 musehub 容器与领队账本/hooks，不装中控台）。
