#!/usr/bin/env bash
# musehub 常驻传文件：盯 ~/.musehub/outbox/，有文件 + 同名 .json 说明就 POST /upload，
# 传完再 POST /report 一条“已传完”确认（result 必须跟第一条回单不同，否则会被去重）。
# 说明 JSON（与文件同名，后缀 .json）：{"code":"<暗号>","result":"<一句话>"}
# 技师 agent 的流程：先写回单 JSON 到 report-queue（第一条回单，带 file 字段），
# 再把文件 + 说明 JSON 移到 outbox；脚本负责传文件 + 推“已传完”回单。
# 部署：chmod +x，放 ~/.musehub/，用 systemd user 服务或 cron @reboot 常驻（VM 重启自动拉起）。
set -u
LABEL="__WORKER_LABEL__"
KEY_FILE="$HOME/.musehub/upload-key.txt"
OUTBOX="$HOME/.musehub/outbox"
DONE="$OUTBOX/done"
FAILED="$OUTBOX/failed"
LOG="$HOME/.musehub/uploadd.log"
SENDER="http://__YOUR_NAS_TAILNET__:18611"
PROXY="http://__YOUR_PROXY__:3130"
mkdir -p "$OUTBOX" "$DONE" "$FAILED"
touch "$LOG"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
log "uploadd started label=$LABEL"
while true; do
  for f in "$OUTBOX"/*; do
    [ -f "$f" ] || continue
    case "$f" in *.json) continue;; esac
    base=$(basename "$f")
    meta="$OUTBOX/$base.json"
    [ -f "$meta" ] || continue
    key=$(tr -d ' \n\r' < "$KEY_FILE" 2>/dev/null)
    if [ -z "$key" ]; then log "no key file, skip $base"; sleep 2; continue; fi
    code=$(python3 -c "import sys,json; print(json.load(open(sys.argv[1])).get('code',''))" "$meta")
    if [ -z "$code" ]; then log "no code in $meta, move to failed"; mv "$f" "$meta" "$FAILED/" 2>/dev/null; continue; fi
    tmp=$(mktemp); b64=$(mktemp)
    base64 -w0 "$f" > "$b64"
    python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'filename':sys.argv[2],'content_base64':open(sys.argv[3]).read()},ensure_ascii=False))" "$LABEL" "$base" "$b64" > "$tmp"
    rm -f "$b64"
    http=$(curl -s --proxy "$PROXY" --max-time 300 -o /dev/null -w '%{http_code}' \
      -X POST "$SENDER/upload" -H "Authorization: Bearer $key" \
      -H "Content-Type: application/json" --data @"$tmp")
    rm -f "$tmp"
    if [ "$http" = "200" ]; then
      rep=$(mktemp)
      python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'code':sys.argv[2],'result':'已传完：'+sys.argv[3],'file':sys.argv[3]},ensure_ascii=False))" "$LABEL" "$code" "$base" > "$rep"
      http2=$(curl -s --proxy "$PROXY" --max-time 20 -o /dev/null -w '%{http_code}' \
        -X POST "$SENDER/report" -H "Authorization: Bearer $key" \
        -H "Content-Type: application/json" --data @"$rep")
      rm -f "$rep"
      log "uploaded $base http=$http report http=$http2"
      mv "$f" "$meta" "$DONE/" 2>/dev/null
    elif [ "$http" = "400" ]; then
      log "upload bad request $base, move to failed"; mv "$f" "$meta" "$FAILED/" 2>/dev/null
    else
      log "upload failed http=$http: $base (retry later)"
    fi
    sleep 1
  done
  sleep 2
done
