#!/usr/bin/env bash
# 推回单探测 hook：musehub /reports 有技师新回单才唤醒领队。
# 只读探测：check_reports_peek.py 只 GET /reports?peek=1 并对照
# reports_seen.json，不改账本、不取文件；唤醒后领队按 prompt 处理。
# __PMO_DIR__ 由 install.py 安装时替换为领队实际目录。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

out="$(python3 "__PMO_DIR__/check_reports_peek.py" 2>/tmp/musehub-reports-watch-err.txt)" || {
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
