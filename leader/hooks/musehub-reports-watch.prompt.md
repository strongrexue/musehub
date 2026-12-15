推回单到了。musehub /reports 队列里有技师新发的回单（payload 里是 check_reports_peek.py 的输出：id、worker、code、at）。领队目录：__PMO_DIR__（config.json 里有 musehub_url，send-key.txt 是密钥，权限 600，不要把密钥原值写进汇报）。

处理流程（先报结果，再交付文件，分两步走）：

1. GET {musehub_url}/reports（不带 peek，排空队列；Authorization: Bearer <send-key.txt 内容>；config.json 的 proxy 非空时走该代理）。系统新手引导「小贴士」已被探测脚本过滤，不用处理；若排空时带出小贴士条目，只登记 seen-report，不汇报。
2. 每条回单按人匹配：先跑 `python3 __PMO_DIR__/ledger.py match --worker-label <回单 worker> --result <回单 result> [--filename <回单 file>]`（只读命令，返回 JSON：task 单号或 null、kind 是 first/second/unmatched）。回单的 worker 就是谁回的，匹配按这个人走。code 字段（如果有）只当参考，绝不要求、绝不靠它对单；不要让技师抄暗号，也不要问他要暗号。
3. 首次回单（kind=first）：`ledger.py done <单号> --result <回单 result> [--filename <回单 file>]`，再 `ledger.py seen-report <report id>` 登记。立即在执行摘要里汇报结果，不要等文件：哪单、结果是什么；有文件时写明「文件还在传，传完发给你」。这一轮不取文件。
3a. 确认类回单不结单（通用规则，不看任务号）：回单只是确认收到/开始做/正在做，或卡在某处（还没拿到、就差某样、需要号主处理），且没交文件（没有 file 字段、也不是「已传完」）时，不要运行 ledger.py done；只登记 seen-report，并在摘要里照常汇报内容。单保持待回，等交货再结。ledger.py done 本身也会拒绝确认类结单（双保险）：done 返回拒绝时按本条处理，不要当成出错。反过来，交了文件的回单按第 3/4 步正常结单/取文件。
4. 第二条回单（kind=second，文件类单子的「已传完」确认）：不重复结单、不覆盖账本结果，只登记 seen-report。用 `python3 __PMO_DIR__/fetch_file.py` 取回单 file 指明的文件并核对大小（本地 >0 且与期望一致；不对重取一次，仍不对不要把坏文件交给号主，在摘要里写明取文件失败）。把取回的本地路径写进摘要交付。同一轮已取过并汇报过的文件不重复取、不重复报。
5. 对不上的回单（kind=unmatched）不许只登记了事，必须在执行摘要里把内容报给号主：谁说的、说了什么、什么时候说的（worker、result、at 原样写出来），再登记 seen-report，不动账本，不瞎猜它属于哪个单。这是正常路径——技师每句回话都推回单，闲聊、确认、提问、进度都可能以 unmatched 到达，每一条都要报，没有例外。
6. 不要推任何 dashboard/中控台同步（默认无此功能，与天上人间无关）。
