#!/usr/bin/env bash
# 中控台同步 hook：领队账本有变化就唤醒，由 worker 按口径推 syncsnapshot + 成品库。
# 与回单处理解耦：回单处理只管对账结单、报结果，中控台同步另外做，不挡通知。
# 只读探测：算 ledger.json 的指纹，跟 state 里的上次同步指纹比；不同才唤醒。
# 防重复：同一指纹 10 分钟内只唤醒一次（首次全量同步慢，避免每分钟重复派 worker）。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

LEDGER="$HOME/workspace/musehub/ledger.json"
STATE="$HOME/hooks/state/musehub-dashboard-sync.json"
WAKE_STATE="$HOME/hooks/state/musehub-dashboard-sync-wake.json"

fp="$(sha256sum "$LEDGER" 2>/dev/null | awk '{print $1}')" || {
  log "observation" '{"dashboard-sync":"ledger read failed"}'
  silent "ledger read failed, will retry next poll"
  exit 0
}
if [ -z "$fp" ]; then
  log "observation" '{"dashboard-sync":"empty fingerprint"}'
  silent "empty fingerprint, will retry next poll"
  exit 0
fi
old="$(python3 -c "import json; print(json.load(open('$STATE')).get('fingerprint',''))" 2>/dev/null || echo "")"
if [ "$fp" = "$old" ]; then
  log "observation" '{"dashboard-sync":"no change"}'
  silent "ledger unchanged"
  exit 0
fi
if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ] && [ -f "$WAKE_STATE" ]; then
  last_fp="$(python3 -c "import json; print(json.load(open('$WAKE_STATE')).get('fingerprint',''))" 2>/dev/null || echo "")"
  last_at="$(python3 -c "import json; print(json.load(open('$WAKE_STATE')).get('at',0))" 2>/dev/null || echo 0)"
  now="$(date +%s)"
  if [ "$last_fp" = "$fp" ] && [ $((now - last_at)) -lt 600 ]; then
    log "observation" '{"dashboard-sync":"sync in flight, suppress"}'
    silent "sync already in flight for this fingerprint"
    exit 0
  fi
fi
if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
  printf '{"fingerprint":"%s","at":%s}' "$fp" "$(date +%s)" > "$WAKE_STATE"
fi
log "observation" '{"dashboard-sync":{"changed":true}}'
wake "ledger changed, sync dashboard" "{\"fingerprint\":\"$fp\"}"
