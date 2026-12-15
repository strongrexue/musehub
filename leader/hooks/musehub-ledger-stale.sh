#!/usr/bin/env bash
# 账本超时探测 hook：账本单 sent 超阈值没回才唤醒领队。
# 只读探测：check_ledger_stale_peek.py 只读本地 ledger.json，逐行输出
# "<单号>[\t<flags>]"，不改账本、不发消息。
# 超时先自动唤醒：有超时单时顺带调 wake_stale_workers.py 唤醒技师 VM
# （不发可见消息），让积压回单先推上来，再唤醒领队核对/重派。
# 唤醒失败只记日志，绝不挡住领队唤醒。
# __PMO_DIR__ 由 install.py 安装时替换为领队实际目录。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

ids="$(python3 "__PMO_DIR__/check_ledger_stale_peek.py" 2>/tmp/musehub-ledger-stale-err.txt)" || {
  log "observation" '{"ledger_stale":"check failed"}'
  silent "ledger stale check failed, will retry next poll"
  exit 0
}
if [ -z "$ids" ]; then
  log "observation" '{"ledger_stale":"none"}'
  silent "no stale ledger tasks"
  exit 0
fi
count="$(echo "$ids" | wc -l | tr -d ' ')"
payload="$(echo "$ids" | python3 -c 'import json,sys; items=[]
for line in sys.stdin.read().splitlines():
    if not line.strip(): continue
    parts=line.split("\t")
    items.append({"id":parts[0],"flags":parts[1].split(",") if len(parts)>1 and parts[1] else []})
print(json.dumps({"tasks":items}))')"
log "observation" "{\"ledger_stale\":{\"count\":$count}}"
wake_out="$(python3 "__PMO_DIR__/wake_stale_workers.py" 2>/tmp/musehub-wake-err.txt)" || wake_out=""
if [ -n "$wake_out" ]; then
  log "observation" "{\"wake_stale\":$wake_out}"
fi
wake "stale ledger tasks need attention" "$payload"
