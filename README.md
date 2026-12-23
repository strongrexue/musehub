# musehub

给自己的多个 Muse 账号派单、聊天、对话直传文件的服务。跑在一个 Docker 容器里，
自带浏览器引擎（Playwright + Chromium），不依赖第三方中转服务。每个账号一个
Chromium profile（登录态存在 profile 目录里），派单时现起浏览器、发完即关。

账号导入走管理后台的**云端 noVNC 登录窗**（部署者本人登录），不需要、也不要粘贴 cookie。

包内不预置任何成员、角色分工、声线或上游服务：成员在后台逐个添加，
岗位/职责自己填。

## 里面有什么

| 文件 | 干什么 |
| --- | --- |
| `owner_send_service.py` | 发送器：`POST /send` 直发成员、`GET /health`；任务与文件走对话直传+自动转发 |
| `admin.py` | 管理后台：领队/成员卡片墙、云端登录导入、账号/代理测试；成员统一全功能，领队单独保留 |
| `login_session.py` | 云端 noVNC 登录窗：临时 Chromium 登录、验证后把会话存进该账号 profile |
| `pw_engine.py` | 自带发送引擎：Playwright 起带 profile 的 Chromium，开对话页、打字、点发送、验尾巴；含 HTTP 预续签与自动唤醒 |
| `mh_proxy.py` | 代理工具（归一化、分流、SOCKS 中继） |
| `Dockerfile` | 自有镜像：Python + Playwright + Chromium，GitHub Actions 自动构建发布 `ghcr.io/strongrexue/musehub:latest` |
| `scheduled_hub.py` | Meta 原生定时：协议 `tasks.list` 真读、暂停/恢复/立即运行/删除真操作，落盘缓存先显+后台刷新 |
| `tts_service.py` | 可选 TTS 代理：部署者自备上游与声线映射，不配则 `/tts` 返回未配置 |
| `start.sh` | 容器启动脚本，只监管 sender 一个进程 |
| `docker-compose.yml` | 通用部署文件，相对路径，普通 Docker Compose 就能跑 |

## 成员与领队

添加成员即统一全功能，私聊/协议/额度/文件同口径，任务与文件对话直传，
不派安装单、不装常驻脚本。领队单独保留，负责协调与发送 Key 鉴权。
成果经对话直传/自动转发回交代的对话；文件走成员文件箱（每人
inbox/outbox，签名链接或本人令牌取传，服务端只存令牌哈希），
对话附件协议直写成员工作区。

## 部署

前提：**仅 amd64**（x86_64）Linux 主机 + Docker；ARM 主机（如 ARM NAS、
树莓派）镜像起不来。公网直连另需公网可达地址 + HTTPS 反代，见下节。

1. **先配防火墙，再启动**：18611（后台+内网 API）只放行局域网、
   18612 不直接暴露公网，只放行反代的高位端口。后台默认账号
   `admin` / `admin`，先启动后配防火墙会有公网暴露窗口，不要这样做。
2. 建目录、放 compose、改环境变量（见下）：

```bash
mkdir -p musehub/musehub-data musehub/deliveries
cd musehub
# 把本仓库的 docker-compose.yml 放到这里，按下面改环境变量
docker compose up -d
curl http://127.0.0.1:18611/health
```

3. 验收：局域网能开后台；从公网（手机流量）访问
   `http://<公网地址>:18611` 必须不通，通了先关端口再继续。
4. 局域网打开 `http://<主机局域网地址>:18611/admin`，默认账号
   `admin` / `admin`，第一次登录强制改密（新密码至少 10 字），
   改完才能用其他后台功能。

部署前要改的几处：

1. **`PMO_SEND_KEY`**（代码实际读取的环境变量名）：自己生成至少 32 字随机字符
   填进 compose，领队调派单接口用它鉴权；也可以留空，服务首次启动自动生成
   并写入 `musehub-data/send-key.txt`（600 权限），从该文件读。
   **文件优先于 compose**：`send-key.txt` 有值就用它，改 compose 里的
   `PMO_SEND_KEY` 不生效；换 key 删/改该文件后重启。不要用别人的，
   不要发进成员对话。
2. **`TZ`**：按所在地填时区，如 `TZ=Asia/Shanghai`；不填为 UTC。
   后台页面时间按浏览器本地时区显示，服务端日志/消息时间按 `TZ`。
3. **公网地址**：启动后在后台「公网地址设置」填（持久化保存，不用写 compose），
   见下节。成员附件签名链接使用该公网地址。
4. **可选 TTS**：在 compose 取消注释 `MUSEHUB_TTS_URL` / `MUSEHUB_TTS_KEY`
   （上游须为 OpenAI 兼容 `/v1/audio/speech` 服务），并在
   `musehub-data/tts-voices.json` 写声线映射
   `{"成员名": ["声线profile-id", "声线名"]}`。不配不影响其他功能。

## 添加账号（云端 noVNC 登录窗）

逐个账号重复下面步骤（领队和成员同口径，领队在表单里选身份）：

1. 后台技师页点右上「+ 添加成员」。
2. 填备注名、身份（领队/成员）、岗位/职责；该账号需要独立代理的
   在表单里填代理，不需要留空。登录前会预检出口，代理不通不开窗。
3. 点「打开云端登录窗」，在弹出的服务器浏览器里登录该 Muse 账号
   （部署者本人操作，不粘贴 cookie）。
4. 登录成功后自动保存并验证，跳回技师页即完成；卡片上能测代理、
   看额度即通。登录失效时点卡片「重新登录」复用原 profile 重登。

## 预期管理

- **TTS**：需自备 OpenAI 兼容上游服务和声线，不配 `/tts` 返回未配置，
  其他功能不受影响。
- **ASR（语音转文字）**：首次使用自动下载模型到 `musehub-data/`，
  首用慢、占磁盘，之后走本地缓存。
- **PWA 推送**：需 HTTPS 访问后台才可用；纯局域网 HTTP 没有推送。
- **fetch-attachment**：默认关闭，接口直接返回 403，文件改走成员
  文件箱/对话直传；确需开启时在 `musehub-data/` 放标志文件
  `allow-nas-upload` 或设环境变量 `PMO_ALLOW_NAS_UPLOAD=1`，用完删。

## 升级与回滚

- 升级：`docker compose pull && docker compose up -d`，
  升级后验 health、后台、私聊、文件箱。
- 镜像除 `latest` 外还有日期 tag（如 `ghcr.io/strongrexue/musehub:20261223`）
  和提交 SHA tag。回滚：把 compose 的 `image:` 改成上一个日期 tag，
  `docker compose pull && docker compose up -d`；确认稳定后再改回 `latest`。
- 升级前先备份（见下）。

## 备份与恢复

- 备份：停容器后打包 `musehub-data/`（含登录 profile，按凭据对待，
  加密备份）+ `deliveries/` + `docker-compose.yml`。
  profile 丢了等于全部账号重新登录。
- 恢复：新主机按上面部署步骤建目录、配防火墙，把备份的
  `musehub-data/`、`deliveries/`、compose 放回原位，
  `docker compose up -d` 后验 health、后台登录、成员额度；
  公网地址/反代变了同步改后台「公网地址设置」。

## 公网直连（HTTPS 反向代理）

前提：主机有公网可达地址（公网 IPv6，或真公网 IPv4），
用任意支持 DDNS + ACME 证书 + HTTPS 反代的工具（如 Lucky、Caddy、Nginx）。
无公网可达地址（CGNAT 且无 IPv6 入站）不能用直连模式。

1. 给专用子域名做 DDNS（AAAA 为主，有公网 IPv4 再加 A），ACME 签证书。
2. 反代只建一条规则：高位端口、开 TLS、默认关闭连接；前端填专用子域名，
   后端指本机 `http://127.0.0.1:18612`（末尾不加路径）。
   API 路径白名单已内置在 18612 公网监听
   （`POST /send`、`POST /project-chat`、`POST /fetch-attachment`、
   `GET /fetch-attachment-status`、`POST /tts`、
   `GET /chat-file/{token}`、`POST /member-file-token`、
   `POST /member-file-token/revoke`、`POST /member-file-signed-url`、
   `POST /member-file-copy`、`GET /member-files/{worker_id}`、
   `GET /member-files/{worker_id}/{box}/{stored_name}`、
   `POST /member-files/{worker_id}/upload`，
   另有瘦身版 `GET /health` 只回状态），
   后台/登录/配置路径在该监听不存在，公网摸不到。
   不要用 TCP 端口转发代替 Web 反代，否则不终止 TLS。
3. 防火墙只放行反代的高位端口；18611（后台+内网 API）与
   18612（公网 API 原生口）都不直接暴露公网。
4. 后台「公网地址设置」填 `https://子域名:高位端口`。
5. 外网验收：`/health` 只回状态；后台路径 404；API 错 key 401。

登录窗只在局域网后台使用，不进公网白名单。

## 运行方式

- 镜像由 GitHub Actions 自动构建发布 `ghcr.io/strongrexue/musehub:latest`，
  业务代码打进镜像，不用挂载代码目录；也可以本地 `docker build -t musehub .`
  后把 compose 的 `image:` 改成本地镜像名。数据放 `./musehub-data`，
  成员文件箱文件放 `./deliveries`。
- 账号登录态：每个账号一个 profile 目录 `./musehub-data/profiles/<账号 id>/`，
  登记在 `./musehub-data/accounts.json`（不存 cookie）。
  新账号在管理后台用云端 noVNC 登录窗导入（部署者本人登录）。
- 后台在内网 `:18611`，`/admin` 进管理页；公网 API 口 `:18612`
  只绑回环供反代，不要直接映射到公网。

## 安全检查拦住怎么办

号主在该成员对话里本人确认后继续；仍不行就删账号后重新添加。
不要改措辞反复试探安全检查。

包内不含任何真实 key、账号、地址、代理或成员数据，也没有 data/profile；
compose 里全是占位符与相对路径，部署时填自己的值。

## 许可证

MIT，见 [LICENSE](LICENSE)。
