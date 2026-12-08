#!/usr/bin/env bash
# musehub 常驻推回单：盯 ~/.musehub/report-queue/，有 JSON 就 POST /report。
# 回单 JSON 由技师 agent 做完活后写进队里列，格式：
#   {"worker":"<你的label>","code":"<暗号>","result":"<一句话结果>","file":"<文件名，有文件才加>"}
# 脚本只负责联网推：推成功移进 done，400（格式错）移进 failed，其它失败留着重试。
# 部署：chmod +x，放 ~/.musehub/，用 systemd user 服务或 cron @reboot 常驻（VM 重启自动拉起）。
set -u
LABEL="__WORKER_LABEL__"
KEY_FILE="$HOME/.musehub/upload-key.txt"
QUEUE="$HOME/.musehub/report-queue"
DONE="$QUEUE/done"
FAILED="$QUEUE/failed"
LOG="$HOME/.musehub/reportd.log"
SENDER="http://__YOUR_NAS_TAILNET__:18611"
PROXY="http://__YOUR_PROXY__:3130"
mkdir -p "$QUEUE" "$DONE" "$FAILED"
touch "$LOG"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
log "reportd started label=$LABEL"
while true; do
  for f in "$QUEUE"/*.json; do
    [ -e "$f" ] || continue
    key=$(tr -d ' \n\r' < "$KEY_FILE" 2>/dev/null)
    if [ -z "$key" ]; then log "no key file, skip $(basename "$f")"; sleep 2; continue; fi
    http=$(curl -s --proxy "$PROXY" --max-time 20 -o /dev/null -w '%{http_code}' \
      -X POST "$SENDER/report" -H "Authorization: Bearer $key" \
      -H "Content-Type: application/json" --data @"$f")
    if [ "$http" = "200" ]; then
      mv "$f" "$DONE/"
      log "reported ok: $(basename "$f")"
    elif [ "$http" = "400" ]; then
      mv "$f" "$FAILED/"
      log "bad report http=400, moved to failed: $(basename "$f")"
    else
      log "report failed http=$http: $(basename "$f") (retry later)"
    fi
    sleep 1
  done
  sleep 2
done
