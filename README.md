# musehub

给自己的多个 Muse 账号派单、收回单、传文件的服务。跑在一个 Docker 容器里，复用
`muse2api:latest` 镜像（自带 Chromium + MuseEngine），不用另外打镜像，也不用动
正在跑的 muse2api 容器（它管账号会话保活）。

## 里面有什么

| 文件 | 干什么 |
| --- | --- |
| `owner_send_service.py` | 发送器：`POST /send` 派单、`POST /upload` 收文件、`POST /report` 收回单、`POST /onboard` 一次性口令取 key、`GET /health` |
| `admin.py` | 容器管理后台：领队/技师、导入账号、测试、密钥管理（Liquid Glass 风格）；入编时自动派安装单，`POST /admin/api/onboard-token` 生成一次性口令 |
| `leader/` | 领队安装包：账本、回单/超时 hook、派单规则、安装说明，见 `leader/README.md` |
| `start.sh` | 容器启动脚本，只监管 sender 一个进程 |
| `docker-compose.yml` | 通用部署文件，相对路径，普通 Docker Compose 就能跑 |
| `worker-scripts/musehub-reportd.sh` | 技师 VM 常驻脚本：盯 `~/.musehub/report-queue/`，推回单 |
| `worker-scripts/musehub-uploadd.sh` | 技师 VM 常驻脚本：盯 `~/.musehub/outbox/`，传文件，传完再推“已传完”回单 |

中转站（relay）已于 2026-12-07 停用，不在这个包里；对话观察器（watcher）已于
2026-12-08 撤掉，回单只走 `/report`。

## 部署前要改的几处

1. **`docker-compose.yml` 里的 `PMO_SEND_KEY`**：第一次部署自己生成一串随机字符填进去，
   领队调派单接口用的鉴权。不要用别人的。
2. **两个常驻脚本里的 `SENDER` 和 `PROXY`**：改成你自己 NAS 的 tailnet 地址和你自己
   的隧道代理。没有隧道代理就去掉 `--proxy` 参数。
   也可以在 `docker-compose.yml` 里填 `PMO_SENDER_URL` 和 `PMO_TUNNEL_PROXY`，
   入编时后台自动派安装单会直接用这两个值填进脚本里。
3. **管理后台默认账号**：`admin` / `admin`，第一次登录后在右上角设置里改掉。
4. **领队这边**：部署完按 `leader/README.md` 把账本、回单 hook、派单规则装好；
   技师入编后后台会自动派安装单（脚本 + 一次性口令），技师自己装、自己取 key、自己测。

## 运行方式

- 前置：muse2api 已经在跑（账号池），它的 `accounts.json` 挂只读进来给发送器用。
- 代码放 `./musehub-code`（只读挂载），数据放 `./musehub-data`，成品放 `./deliveries`。
- `docker compose up -d`，后台在 `:18611`，`/admin` 进管理页。

详细部署流程见部署文档（另外发）。
