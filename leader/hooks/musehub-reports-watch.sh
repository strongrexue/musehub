#!/usr/bin/env bash
# musehub 推回单探测 hook（推模式）：musehub /reports 有工人新回单才唤醒。
# 回单唯一通道是工人 POST /report（常驻脚本自动推）；对话回复不作回单。
# 只读探测：check_reports_peek.py 只 GET /reports?peek=1 并对照 reports_seen.json，
# 不改账本、不取文件；唤醒后领队在主对话里按 code 对账、结账本、取文件、发用户
#（中控台同步由另外的 hook 做，不挡通知）。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

out="$(python3 "$HOME/workspace/musehub/check_reports_peek.py" 2>/tmp/musehub-reports-watch-err.txt)" || {
  log "observation" "{\"reports\":\"fetch failed\"}"
  silent "reports check failed, will retry next poll"
  exit 0
}
if [ -z "$out" ]; then
  log "observation" '{"reports":"none new"}'
  silent "no new reports"
  exit 0
fi
count="$(echo "$out" | wc -l | tr -d ' ')"
payload="$(echo "$out" | python3 -c 'import json,sys; print(json.dumps({"reports":[json.loads(x) for x in sys.stdin.read().splitlines() if x.strip()]}))')"
log "observation" "{\"reports\":{\"new\":$count}}"
wake "new musehub reports" "$payload"
