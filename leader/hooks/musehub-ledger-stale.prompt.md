<!-- hook 定义（建 hook 时照这个填）
  hook id: musehub-ledger-stale
  轮询脚本: ~/hooks/scripts/musehub-ledger-stale.sh
  轮询间隔: 60 秒
  超时: 600 秒
-->

账本里有单 sent 超 10 分钟没回，payload 是领队单号 [1-1 ...]。对每单：先 GET musehub /reports（peek=1）核对该工人是否已有回单（有就按回单流程结账本，不要重派）；确认无回单后，经 musehub POST /send 把同样内容重派给下一个工人（轮换 worker-0→worker-1→worker-2→worker-0，号主口吻纯文字，不带单号与系统头尾），再用 ledger.py resend 记一笔（--to-worker 新工人 --reason 原因）。同一单 resends 满 2 条就停，报给用户等人处理。不要动已 done 的单。
