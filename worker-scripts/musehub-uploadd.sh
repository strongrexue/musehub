#!/usr/bin/env bash
# musehub 常驻传文件（含分片上传）: 盯 ~/.musehub/outbox/，有文件 + 同名 .json 说明就传，
# 传完再 POST /report 一条“已传完”确认（result 必须跟第一条回单不同，否则会被去重）。
# 说明 JSON（与文件同名，后缀 .json）：{"code":"回复","result":"<一句话>"}（code 可省略，缺省按“回复”推）
# 技师 agent 的流程：先写回单 JSON 到 report-queue（第一条回单，带 file 字段），
# 再把文件 + 说明 JSON 移到 outbox；脚本负责传文件 + 推“已传完”回单。
#
# 分片逻辑：文件 ≤2MB 走原单 POST /upload 不变；>2MB 走分片上传：
#   split -b 1MB 切片 -> POST /upload-chunk（每片 base64 后约 1.4MB JSON，
#   远低于普通单次上传的稳定上限）-> POST /upload-complete
#   （带全文件 sha256 校验；缺片只补缺的片再 complete 一次）。
# upload_id 形如 "<label>-<epoch>-<RANDOM>"，同 index 重发服务端直接覆盖，
# 所以中途断了下一轮从头再发也是安全的（已传的片被覆盖一次，不会重复落盘）。
# 部署：chmod +x，放 ~/.musehub/，用系统级 systemd 服务常驻（unit 原件放 ~/.musehub/，
# pmo-peek.sh 每 5 秒自检重装；不要用 systemd user 服务——这些 VM 没有 logind/dbus，--user 连不上 bus）。
set -u
LABEL="__WORKER_LABEL__"
KEY_FILE="$HOME/.musehub/upload-key.txt"
OUTBOX="$HOME/.musehub/outbox"
DONE="$OUTBOX/done"
FAILED="$OUTBOX/failed"
LOG="$HOME/.musehub/uploadd.log"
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
CHUNK_BYTES=1048576          # 分片大小 1MB 原始字节
SINGLE_MAX=2097152           # ≤2MB 走单 POST；>2MB 走分片
CHUNK_RETRIES=3              # 单片失败最多重试次数
mkdir -p "$OUTBOX" "$DONE" "$FAILED"
touch "$LOG"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

# post_json <url> <json-file> [max-time] -> 输出 HTTP 状态码（stdout）
post_json() {
  local url="$1" file="$2" maxtime="${3:-60}"
  refresh_proxy_args
  curl -s "${PROXY_ARGS[@]}" --max-time "$maxtime" -o /dev/null -w '%{http_code}' \
    -X POST "$url" -H "Authorization: Bearer $key" \
    -H "Content-Type: application/json" --data @"$file"
}

# 发一条分片，成功返回 0。内部重试 CHUNK_RETRIES 次。
# $1=upload_id $2=chunk_index $3=total_chunks $4=分片文件路径
send_chunk() {
  local upload_id="$1" idx="$2" total="$3" part="$4"
  local b64 tmp http attempt
  b64=$(mktemp); base64 -w0 "$part" > "$b64"
  tmp=$(mktemp)
  python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'filename':sys.argv[2],'upload_id':sys.argv[3],'chunk_index':int(sys.argv[4]),'total_chunks':int(sys.argv[5]),'content_base64':open(sys.argv[6]).read()},ensure_ascii=False))" \
    "$LABEL" "$base" "$upload_id" "$idx" "$total" "$b64" > "$tmp"
  rm -f "$b64"
  attempt=0
  while [ "$attempt" -lt "$CHUNK_RETRIES" ]; do
    attempt=$((attempt + 1))
    http=$(post_json "$SENDER/upload-chunk" "$tmp" 60)
    if [ "$http" = "200" ]; then rm -f "$tmp"; return 0; fi
    log "chunk $idx/$total attempt $attempt http=$http: $base"
    sleep 2
  done
  rm -f "$tmp"
  return 1
}

# 调 /upload-complete，成功返回 0；缺片时把缺的 index 写进 $2（空格分隔），返回 2；
# 其它失败返回 1。
# $1=upload_id $2=total_chunks $3=sha256 $4=missing 输出文件
call_complete() {
  local upload_id="$1" total="$2" sha="$3" missfile="$4"
  local tmp body
  tmp=$(mktemp)
  python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'filename':sys.argv[2],'upload_id':sys.argv[3],'total_chunks':int(sys.argv[4]),'sha256':sys.argv[5]},ensure_ascii=False))" \
    "$LABEL" "$base" "$upload_id" "$total" "$sha" > "$tmp"
  refresh_proxy_args
  body=$(curl -s "${PROXY_ARGS[@]}" --max-time 60 \
    -X POST "$SENDER/upload-complete" -H "Authorization: Bearer $key" \
    -H "Content-Type: application/json" --data @"$tmp")
  rm -f "$tmp"
  if [ -z "$body" ]; then return 1; fi
  if python3 -c "import sys,json; sys.exit(0 if json.loads(sys.argv[1]).get('ok') else 1)" "$body" 2>/dev/null; then
    return 0
  fi
  # 缺片：把 missing 列表写进文件
  python3 -c "import sys,json; print(' '.join(str(i) for i in json.loads(sys.argv[1]).get('missing',[])))" "$body" 2>/dev/null > "$missfile"
  if [ -s "$missfile" ]; then return 2; fi
  return 1
}

# 分片上传整条链路，成功返回 0，失败返回 1（文件留在 outbox 等下一轮）。
upload_chunked() {
  local size="$1"
  local upload_id sha total chunkdir missfile rc i
  upload_id="u-$(date +%s)-$RANDOM-$$"  # 必须纯 ASCII: 服务端 upload_id 只收 [A-Za-z0-9._-], 中文 label 会被 400 拒
  sha=$(sha256sum "$f" | cut -d' ' -f1)
  chunkdir=$(mktemp -d)
  split -b "$CHUNK_BYTES" -d -a 6 "$f" "$chunkdir/part-"
  total=$(ls "$chunkdir"/part-* | wc -l)
  log "chunked upload $base size=$size chunks=$total upload_id=$upload_id"
  for part in "$chunkdir"/part-*; do
    i=$(basename "$part" | sed 's/part-//; s/^0*//')
    [ -n "$i" ] || i=0
    if ! send_chunk "$upload_id" "$i" "$total" "$part"; then
      log "chunked upload failed chunk $i/$total: $base (retry later)"
      rm -rf "$chunkdir"
      return 1
    fi
  done
  missfile=$(mktemp)
  call_complete "$upload_id" "$total" "$sha" "$missfile"
  rc=$?
  if [ "$rc" = "2" ]; then
    # 缺片：只补缺的片，再 complete 一次
    log "chunked upload missing chunks: $(cat "$missfile") ($base)"
    for i in $(cat "$missfile"); do
      part=$(printf "%s/part-%06d" "$chunkdir" "$i")
      if ! send_chunk "$upload_id" "$i" "$total" "$part"; then
        log "chunked upload failed resending chunk $i: $base (retry later)"
        rm -f "$missfile"; rm -rf "$chunkdir"
        return 1
      fi
    done
    call_complete "$upload_id" "$total" "$sha" "$missfile"
    rc=$?
  fi
  rm -f "$missfile"; rm -rf "$chunkdir"
  if [ "$rc" = "0" ]; then
    log "chunked upload ok $base size=$size chunks=$total"
    return 0
  fi
  log "chunked upload complete failed rc=$rc: $base (retry later)"
  return 1
}

# 单 POST 上传（原逻辑，一字不动），成功返回 0，400 返回 2，其它返回 1。
upload_single() {
  local tmp b64 http
  tmp=$(mktemp); b64=$(mktemp)
  base64 -w0 "$f" > "$b64"
  python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'filename':sys.argv[2],'content_base64':open(sys.argv[3]).read()},ensure_ascii=False))" "$LABEL" "$base" "$b64" > "$tmp"
  rm -f "$b64"
  refresh_proxy_args
  http=$(curl -s "${PROXY_ARGS[@]}" --max-time 300 -o /dev/null -w '%{http_code}' \
    -X POST "$SENDER/upload" -H "Authorization: Bearer $key" \
    -H "Content-Type: application/json" --data @"$tmp")
  rm -f "$tmp"
  if [ "$http" = "200" ]; then return 0; fi
  if [ "$http" = "400" ]; then return 2; fi
  log "upload failed http=$http: $base (retry later)"
  return 1
}

log "uploadd started label=$LABEL (chunked)"
while true; do
  for f in "$OUTBOX"/*; do
    [ -f "$f" ] || continue
    case "$f" in *.json) continue;; esac
    base=$(basename "$f")
    meta="$OUTBOX/$base.json"
    [ -f "$meta" ] || continue
    key=$(tr -d ' \n\r' < "$KEY_FILE" 2>/dev/null)
    if [ -z "$key" ]; then log "no key file, skip $base"; sleep 2; continue; fi
    code=$(python3 -c "import sys,json; print(json.load(open(sys.argv[1])).get('code','') or '回复')" "$meta" 2>/dev/null)
    [ -n "$code" ] || code="回复"
    size=$(stat -c%s "$f")
    if [ "$size" -gt "$SINGLE_MAX" ]; then
      upload_chunked "$size"
      rc=$?
    else
      upload_single
      rc=$?
    fi
    if [ "$rc" = "0" ]; then
      rep=$(mktemp)
      python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'code':sys.argv[2],'result':'已传完：'+sys.argv[3],'file':sys.argv[3]},ensure_ascii=False))" "$LABEL" "$code" "$base" > "$rep"
      refresh_proxy_args
      http2=$(curl -s "${PROXY_ARGS[@]}" --max-time 20 -o /dev/null -w '%{http_code}' \
        -X POST "$SENDER/report" -H "Authorization: Bearer $key" \
        -H "Content-Type: application/json" --data @"$rep")
      rm -f "$rep"
      log "uploaded $base http=200 report http=$http2"
      mv "$f" "$meta" "$DONE/" 2>/dev/null
    elif [ "$rc" = "2" ]; then
      log "upload bad request $base, move to failed"; mv "$f" "$meta" "$FAILED/" 2>/dev/null
    else
      # rc=1：留在 outbox，下一轮重试（日志已在上传函数里记过）
      :
    fi
    sleep 1
  done
  sleep 2
done
