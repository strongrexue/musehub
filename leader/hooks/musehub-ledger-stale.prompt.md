账本里有单 sent 超时没回，payload 是单号列表（每项含 id 与 flags）。领队目录：__PMO_DIR__（config.json 里有 musehub_url 与动态名册 roster，send-key.txt 是密钥，不要把密钥原值写进汇报）。超时口径：普通单 sent 超 10 分钟；长时/专业单（flags 含 long，或账本里 long=true）超 4 小时才算超时，不到阈值不会出现在这里。hook 脚本已经先自动唤醒过这些单的技师 VM（不发可见消息），让积压回单/文件推上来。

对每单按顺序处理：

1. 先核对回单：GET {musehub_url}/reports?peek=1（Authorization: Bearer <send-key.txt 内容>；config.json 的 proxy 非空时走该代理）看该技师是否已有回复；有就按回单流程处理（ledger.py match 匹配、确认/进度/卡点不结单、交货才 done、登记 seen-report），不要重派。刚唤醒的积压回单可能几分钟内陆续到达，核对时留意。
2. 确认无回复后看 flags：
   - flags 含 long 或 pinned（长时/专业/钉住）：不自动轮换、不换人。只在摘要里汇报号主：哪单、派给谁、等了多久、已自动唤醒；换人或催办等号主确认。
   - flags 含 exhausted（重派已满 2 次）：停，不再重派，汇报号主等人处理。
   - 无 flags 的普通单：重派。第一次重派发给同一技师（一句短自然话提醒，像号主本人说话，不带单号/暗号/系统头尾），第二次按名册顺序轮换到下一位（`python3 __PMO_DIR__/ledger.py next-worker --from <当前技师id>`，自动跳过冻结名单）。经 musehub POST /send 发出后，用 `ledger.py resend <单号> --to-worker <技师id> --reason <原因>` 记账（同一单号继续走，上限 2 次，ledger.py 会拦超限与长时/钉住轮换）。
3. 不要动已 done 的单。不要推任何 dashboard/中控台同步（默认无此功能）。
