<!-- hook 定义（建 hook 时照这个填；可选 hook——没有中控台面板就不用建）
  hook id: musehub-dashboard-sync
  轮询脚本: ~/hooks/scripts/musehub-dashboard-sync.sh
  轮询间隔: 60 秒
  超时: 600 秒
  可选：只有你建了中控台面板（Muse artifact，用来在主对话里看任务和成品）才需要这个 hook。
  占位符说明：<你的中控台 slug> = 你中控台 artifact 的 slug；<NAS 交货目录> 同 reports-watch。
-->

中控台同步：领队账本 ~/workspace/musehub/ledger.json 有变化（payload 里是新的指纹）。不要手工转录账本（手工抄会出错）。
1. 先跑 python3 ~/workspace/musehub/ledger_to_snapshot.py：它按 ~/workspace/musehub/ledger-dashboard-sync.md 的口径从账本生成快照，写到 ~/workspace/musehub/dashboard-snapshot.json，并打印条数/批次数/截断数。脚本会对含可执行脚本的内容做脱敏（截到脚本标记处并注明省略），所以快照里不应再有可执行脚本。
2. 读 dashboard-snapshot.json，按 batches 顺序调 syncsnapshot（artifact slug <你的中控台 slug>），每批一次，tasks 数组原样传，不要改任何字段、不要手抄、不要自己拼。
2b. 如果 syncsnapshot 拒收个别单（内容含可执行脚本等安全原因）：不要因此不更新指纹。先用 getdashboard 按 relay_id 查到这些单在中控台的数字 id，再调 setTaskStatus 只改它们的状态和 result（不推内容）；其余单正常推。并在摘要里注明哪些单走了 setTaskStatus。
3. 对已结单且有文件的单，检查中控台成品库是否已有该文件，没有就从 NAS <NAS 交货目录>/<工人label>/ 取回并推 uploaddelivery。
4. 全部成功后，把 ~/hooks/state/musehub-dashboard-sync.json 写成 {"fingerprint": "<payload 里的指纹>"}。
如果 syncsnapshot 整批失败（不是个别拒收），不要更新指纹（下次轮询会重试），在摘要里写明失败原因。只做同步，不要发消息给用户。
