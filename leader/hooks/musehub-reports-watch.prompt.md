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

处理流程（先报结果，再交付文件，分两步走）：

1. GET /reports（不带 peek，排空队列；需要 PMO_SEND_KEY，走隧道代理 <隧道代理> 访问 http://<你的 NAS tailnet 地址>:18611/reports）。
2. 每条回单按 code（暗号）对账本 ~/workspace/musehub/ledger.json 里的单。
3. 首次回单（账本状态是 sent）：
   - ledger.py done <单号> --result <回单 result> --filename <回单 file>；再 ledger.py seen-report <report id> 登记。
   - 立即在执行摘要里汇报结果，不要等文件：哪单、结果是什么、文件还在传（写明“文件还在传，传完发给你”）。不要在这一轮取文件——传文件是第二条回单的事。
4. 第二条回单（账本状态已经是 done，文件类单子的“已传完”确认）：
   - 不要重复结单，不要覆盖账本结果。只登记 seen-report <report id>。
   - 到 NAS <NAS 交货目录>/<工人label>/ 取回单 file 指明的文件。取回后校验：本地文件大小必须 >0 且与 NAS 上的大小一致；若为 0 或不一致，重取一次；仍不对就不要把坏文件交给用户，在摘要里写明取文件失败。
   - 把取回的本地路径写进摘要，交给用户（这是文件交付）。同一轮里已经取过并汇报过的文件不要重复取、重复汇报。
5. 对不上的回单（自测、确认类，无单可结）：只登记 seen-report，不动账本。
6. 不要把密钥、token 原值写进摘要。不要推中控台 syncsnapshot、不要推成品库——中控台同步由另外的任务做。
