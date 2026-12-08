# 技师安装单模板（常驻推回单 + 常驻传文件脚本）

这份是领队派给新技师的安装单原文。自动入编（见 README）就是后台把这份
消息自动发过去；自动入编还没好之前，领队照这份手动派也行。

用法：
- 把下面全文当作一单派给新技师（经 musehub POST /send，号主口吻，见 dispatch-rules.md）。
- 暗号每单换一个（例如「暗号：常驻杏仁酥 1208」），回单凭暗号对账。
- 一次性口令：后台生成（10 分钟有效、用一次作废），填进下面 [一次性口令] 的位置。
  技师凭口令 POST /onboard 取 key，key 本身绝不写进这条消息。
- [粘贴 musehub-reportd.sh 全文]、[粘贴 musehub-uploadd.sh 全文]：把仓库包里
  worker-scripts/musehub-reportd.sh 和 musehub-uploadd.sh 的全文分别贴进来，
  并把里面的 __WORKER_LABEL__ 换成这个技师的 label（例如“1号技师”），
  把 __YOUR_NAS_TAILNET__、__YOUR_PROXY__ 换成你自己的 NAS tailnet 地址和隧道代理。
  也可以让技师自己从仓库 raw 链接下载这两个脚本，再按说明改占位符。

---

装两个常驻脚本，以后回单和传文件不用你手动调接口了，脚本自动推、自动传。暗号：[暗号，例如：常驻杏仁酥 1208]

先取上传 key：用一次性口令 [一次性口令] 去 POST /onboard 取一次 key（10 分钟内有效，用一次作废），存到 ~/.musehub/upload-key.txt，权限 600。不要把 key 发在对话里。

1. 建目录：mkdir -p ~/.musehub/report-queue/done ~/.musehub/report-queue/failed ~/.musehub/outbox/done ~/.musehub/outbox/failed
2. 把下面两个脚本分别存成 ~/.musehub/reportd.sh 和 ~/.musehub/uploadd.sh，chmod +x。
3. 常驻：用你平时常驻脚本的办法（systemd user service 或 cron @reboot）让它俩开机自启，VM 换机也不丢。

[粘贴 musehub-reportd.sh 全文]

[粘贴 musehub-uploadd.sh 全文]

以后干活的新流程：
- 文本单：回话后写一个回单 JSON 到 ~/.musehub/report-queue/，格式 {"worker":"<你的label>","code":"<暗号>","result":"<一句话结果>"}，常驻脚本会自动推。
- 文件单：先写第一条回单 JSON（带 "file":"<文件名>"），再把文件和同名 .json 说明（{"code":"<暗号>","result":"<一句话>"}）放进 ~/.musehub/outbox/，常驻脚本会自动传，传完再推一条“已传完”回单。
- 不用再手动调 /report、/upload，也不用在对话里说“传完了”。

装完自测：写一个 resident-test.txt（内容写 ok）放进 outbox 传一次，确认回单到了、文件到了。

---
