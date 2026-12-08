<!-- hook 定义（建 hook 时照这个填）
  hook id: musehub-reports-watch
  轮询脚本: ~/hooks/scripts/musehub-reports-watch.sh
  轮询间隔: 5 秒
  超时: 600 秒
  占位符说明：<你的 NAS tailnet 地址> = 你 NAS 的 tailnet 地址（例如 100.90.x.x）；
  <隧道代理> = 领队 VM 连 tailnet 用的隧道代理（Muse 的 VM 里一般是 hatch-egress-proxy:3130）；
  <NAS 交货目录> = NAS 上技师交货的目录（标准布局是 /vol1/1000/muse/，按你的挂载改）。
  PMO_SEND_KEY 是发送器的领队密钥名（不要改名，它是发送器认的那个变量）。
-->

musehub 推回单到了。musehub /reports 队列里有工人新发的回单（payload 里是 check_reports_peek.py 的输出：id、worker、code、at）。

处理流程（按顺序做，先报结果）：
1. GET /reports（不带 peek，排空队列；需要 PMO_SEND_KEY，走隧道代理 <隧道代理> 访问 http://<你的 NAS tailnet 地址>:18611/reports）。
2. 每条回单按 code（暗号）对账本 ~/workspace/musehub/ledger.json 里的单：code 对上就是该单的回单。
3. 按 code 找到账本里的单，先看它的状态：
   3a. 状态是 sent（首次回单）：ledger.py done <单号> --result <回单 result> --filename <回单 file>；然后 ledger.py seen-report <report id> 登记。再按第 4 步处理文件。
   3b. 状态已经是 done（文件类单子的第二条回单——常驻传文件脚本传完后推的“已传完”确认）：不要重复结单，不要覆盖账本结果。只登记 seen-report <report id>。如果回单有 file：快速查 NAS <NAS 交货目录>/<工人label>/ 里有没有这个文件；如果已经在，取回文件（多个文件并行取：后台并行跑多个 nas_get.py，用 & 后台 + wait 等全部完成），把取回的本地路径写进摘要，交给用户（这是文件交付）；如果还没在，不要报错、不要等——传文件脚本成功后会再推一条回单。同一轮里已经取过并汇报过的文件不要重复取、重复汇报。
4. 首次结单（第 3a 步）且回单有 file：先快速查一下 NAS <NAS 交货目录>/<工人label>/ 里有没有这个文件（ls 即可）。如果已经在，取回文件（多个文件并行取：后台并行跑多个 nas_get.py，用 & 后台 + wait 等全部完成），把取回的本地路径写进摘要，交给用户。如果还没在（工人先推回单、后传文件），不要等、不要报错，在摘要里写明“文件还在传，传完会另行通知”。
5. 对不上的回单（自测、确认类，无单可结）：只登记 seen-report，不动账本。
6. 立即在执行摘要里汇报（先报结果）：哪条回单、对应哪单、结了没有、文件取到没有（或还在传）。不要把密钥、token 原值写进摘要。不要推中控台 syncsnapshot、不要推成品库——中控台同步由另外的任务做。
