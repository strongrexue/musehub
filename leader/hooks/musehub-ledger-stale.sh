#!/usr/bin/env bash
# musehub 账本超时探测 hook：账本单 sent 超 10 分钟没回才唤醒。
# 只读探测：check_ledger_stale_peek.py 只读本地 ledger.json，不改账本、
# 不发消息；唤醒后领队在主对话里核对 /reports、经 /send 重派、ledger.py resend 记账。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

ids="$(python3 "$HOME/workspace/musehub/check_ledger_stale_peek.py" 2>/tmp/musehub-ledger-stale-err.txt)" || {
  log "observation" "{\"ledger_stale\":\"check failed\"}"
  silent "ledger stale check failed, will retry next poll"
  exit 0
}
if [ -z "$ids" ]; then
  log "observation" '{"ledger_stale":"none"}'
  silent "no stale ledger tasks"
  exit 0
fi
count="$(echo "$ids" | wc -l | tr -d ' ')"
payload="$(echo "$ids" | python3 -c 'import json,sys; print(json.dumps({"task_ids":[x for x in sys.stdin.read().split()]}))')"
log "observation" "{\"ledger_stale\":{\"count\":$count}}"
wake "stale musehub ledger tasks need re-dispatch" "$payload"
