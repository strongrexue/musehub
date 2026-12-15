#!/usr/bin/env bash
# musehub 常驻推回单：盯 ~/.musehub/report-queue/，有 JSON 就 POST /report。
# 回单 JSON 由技师 agent 做完活后写进队里列，格式：
#   {"worker":"<你的label>","code":"回复","result":"<一句话结果>","file":"<文件名，有文件才加>"}
# code 为空或缺失时脚本默认补"回复"再推（服务端 code 可选）。
# 脚本只负责联网推：推成功移进 done，400（格式错）移进 failed，其它失败留着重试。
# 部署：chmod +x，放 ~/.musehub/，用系统级 systemd 服务常驻（unit 原件放 ~/.musehub/，
# pmo-peek.sh 每 5 秒自检重装；不要用 systemd user 服务——这些 VM 没有 logind/dbus，--user 连不上 bus）。
set -u
LABEL="__WORKER_LABEL__"
KEY_FILE="$HOME/.musehub/upload-key.txt"
QUEUE="$HOME/.musehub/report-queue"
DONE="$QUEUE/done"
FAILED="$QUEUE/failed"
LOG="$HOME/.musehub/reportd.log"
SENDER="__MUSEHUB_URL__"
PROXY=""
# 只走 direct 公网 HTTPS：SENDER 是公网地址，PROXY 恒为空。
# VM 出公网走环境出口代理：systemd 服务拿不到 agent 环境变量，
# 安装单把当前 HTTPS_PROXY 写进 ~/.musehub/proxy.env（600），
# 这里现读它。不要手工把任何代理填进 PROXY。
# 出口代理凭证会轮换：每次请求前现读 proxy.env，凭证变化无感
# 生效，不需要重启服务。
refresh_proxy_args() {
  EFFECTIVE_PROXY="$PROXY"
  if [ -z "$EFFECTIVE_PROXY" ] && [ -f "$HOME/.musehub/proxy.env" ]; then
    EFFECTIVE_PROXY=$(set -a; . "$HOME/.musehub/proxy.env" 2>/dev/null; printf '%s' "${HTTPS_PROXY:-${https_proxy:-${HTTP_PROXY:-${http_proxy:-}}}}")
  fi
  if [ -z "$EFFECTIVE_PROXY" ]; then
    EFFECTIVE_PROXY="${HTTPS_PROXY:-${https_proxy:-${HTTP_PROXY:-${http_proxy:-}}}}"
  fi
  PROXY_ARGS=()
  if [ -n "$EFFECTIVE_PROXY" ]; then
    PROXY_ARGS=(--proxy "$EFFECTIVE_PROXY")
  fi
}
refresh_proxy_args
mkdir -p "$QUEUE" "$DONE" "$FAILED"
touch "$LOG"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
log "reportd started label=$LABEL"
while true; do
  for f in "$QUEUE"/*.json; do
    [ -e "$f" ] || continue
    key=$(tr -d ' \n\r' < "$KEY_FILE" 2>/dev/null)
    if [ -z "$key" ]; then log "no key file, skip $(basename "$f")"; sleep 2; continue; fi
    code=$(python3 -c "import sys,json; print(json.load(open(sys.argv[1])).get('code',''))" "$f")
    body="$f"
    if [ -z "$code" ]; then
      body=$(mktemp)
      python3 -c "import sys,json; d=json.load(open(sys.argv[1])); d['code']='回复'; print(json.dumps(d,ensure_ascii=False))" "$f" > "$body"
    fi
    refresh_proxy_args
    http=$(curl -s "${PROXY_ARGS[@]}" --max-time 20 -o /dev/null -w '%{http_code}' \
      -X POST "$SENDER/report" -H "Authorization: Bearer $key" \
      -H "Content-Type: application/json" --data @"$body")
    [ "$body" != "$f" ] && rm -f "$body"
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
