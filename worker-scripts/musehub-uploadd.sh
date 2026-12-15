#!/usr/bin/env bash
# musehub 常驻传文件（含分片上传）: 盯 ~/.musehub/outbox/，有文件 + 同名 .json 说明就传，
# 传完再 POST /report 一条“已传完”确认（result 必须跟第一条回单不同，否则会被去重）。
# 说明 JSON（与文件同名，后缀 .json）：{"code":"回复","result":"<一句话>"}（code 可省略，缺省按“回复”推）
# 技师 agent 的流程：先写回单 JSON 到 report-queue（第一条回单，带 file 字段），
# 再把文件 + 说明 JSON 移到 outbox；脚本负责传文件 + 推“已传完”回单。
#
# 分片逻辑：文件 ≤2MB 走原单 POST /upload 不变；>2MB 走二进制分片接口
# （内嵌 python3 上传器，仅标准库）：
#   POST /upload-bin-init     {worker,filename,upload_id,size,sha256}
#                             -> {ok,received:[[start,end],...],size}
#   POST /upload-bin-chunk?worker=<label>&upload_id=<id>&offset=<n>
#                             原始字节 body + X-Chunk-Sha256 头
#   POST /upload-bin-status   {worker,upload_id} -> {ok,received,size,received_bytes}
#   POST /upload-bin-complete {worker,filename,upload_id,size,sha256}
#                             -> {ok,path,size} 或 {ok:false,missing:[[s,e],...]}
# upload_id = "u-" + 全文件 sha256 前 40 位（纯 ASCII）：同一文件重跑同 id，
# init 拿 received intervals 只传缺失区间，天然断点续传。
# 片大小 512KB 起步探速：第一片单发，失败（且 status 确认未收到）自动降档
# 256/128/64KB；探速成功后 4 路并行，每线程复用一条连接
# （http.client；HTTPS 经 HTTP 代理 CONNECT 隧道，代理从 ~/.musehub/proxy.env
# 现读，凭证轮换导致连接失败时刷新重连；无代理直连；不发 Expect 头）。
# 单片失败先查 status 确认是否已收到（响应丢失不盲目重发）；未收到且片
# >64KB 拆半重试，64KB 最多试 5 次指数退避；400/401/403/413 不重试直接失败。
# complete 缺片则补传缺失区间再 complete。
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
# 生效，不需要重启服务。（内嵌 python 上传器同样现读 proxy.env，
# 连接失败时刷新重连。）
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
SINGLE_MAX=2097152           # ≤2MB 走单 POST；>2MB 走二进制分片（片大小/并行在内嵌 python 里）
mkdir -p "$OUTBOX" "$DONE" "$FAILED"
touch "$LOG"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

# 二进制分片上传整条链路（内嵌 python3，仅标准库），成功返回 0，
# 失败返回 1（文件留在 outbox，下一轮凭同一 upload_id 断点续传）。
# python 的日志直接追加进 $LOG（片大小档位/并行数/总耗时/有效吞吐都在里面）。
upload_chunked() {
  local size="$1" rc
  log "binary chunked upload start $base size=$size"
  python3 - "$f" "$base" "$LABEL" "$SENDER" "$KEY_FILE" "$PROXY" \
      "$HOME/.musehub/proxy.env" >>"$LOG" 2>&1 <<'PYEOF'
# musehub 二进制分片上传器（内嵌于 musehub-uploadd.sh，仅标准库）
# argv: <file> <filename> <worker-label> <sender-url> <key-file> <proxy-or-empty> <proxy.env 路径>
import base64
import concurrent.futures
import hashlib
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from datetime import datetime

MIN_CHUNK = 65536            # 最小片 64KB
START_CHUNK = 524288         # 起步探速片 512KB（失败降档 256/128/64KB）
PARALLEL = 4                 # 探速成功后并行路数
MAX_ATTEMPTS_MIN = 5         # 64KB 片最多试 5 次，指数退避
DETERMINISTIC = (400, 401, 403, 413)   # 不重试，直接失败
CONNECT_TIMEOUT = 15
SOCKET_TIMEOUT = 120

_log_lock = threading.Lock()


def log(msg):
    line = "%s [bin-upload] %s" % (datetime.now().strftime("%F %T"),
                                   str(msg).replace("\n", " ").replace("\r", " "))
    with _log_lock:
        print(line, flush=True)


class FatalError(Exception):
    """确定性错误（400/401/403/413 等），不重试。"""


class ConnectError(Exception):
    """连接建立阶段失败（请求没发出去）：不降档、不拆片，整轮失败等下一轮续传。"""


class TransientError(Exception):
    """整轮上传失败，文件留 outbox 下一轮断点续传。"""


class ChunkFailed(Exception):
    """单片发送失败（HTTP 非 200 / ok=false / 响应丢失等），需查 status 确认。"""


# ---------------- intervals 工具（[start, end) 半开区间） ----------------

def normalize(intervals, size):
    """裁剪到 [0,size]、排序、合并重叠/相邻区间。"""
    out = []
    for iv in intervals or []:
        try:
            s, e = int(iv[0]), int(iv[1])
        except (TypeError, ValueError, IndexError):
            continue
        s, e = max(0, s), min(size, e)
        if e > s:
            out.append((s, e))
    out.sort()
    merged = []
    for s, e in out:
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


def complement(received, size):
    """[0,size] 里 received 没覆盖的区间。"""
    missing, pos = [], 0
    for s, e in received:
        if s > pos:
            missing.append((pos, s))
        pos = max(pos, e)
    if pos < size:
        missing.append((pos, size))
    return missing


def subtract(intervals, cuts):
    """intervals 减去 cuts 覆盖的部分。"""
    result = list(intervals)
    for cs, ce in cuts:
        nxt = []
        for s, e in result:
            if ce <= s or cs >= e:
                nxt.append((s, e))
                continue
            if cs > s:
                nxt.append((s, cs))
            if ce < e:
                nxt.append((ce, e))
        result = nxt
    return result


def missing_within(piece, received):
    return subtract([piece], received)


def is_covered(piece, received):
    return not missing_within(piece, received)


def chunk_intervals(intervals, chunk_size):
    pieces = []
    for s, e in intervals:
        while s < e:
            pieces.append((s, min(e, s + chunk_size)))
            s += chunk_size
    return pieces


def intervals_bytes(intervals):
    return sum(e - s for s, e in intervals)


# ---------------- 代理（现读 proxy.env，凭证轮换刷新重连） ----------------

_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")


def _parse_proxy_env(path):
    values = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                values[k.strip()] = v
    except OSError:
        pass
    return values


def read_proxy(explicit, proxy_env_path):
    """与 bash refresh_proxy_args 同序：显式 PROXY > proxy.env > 环境变量。每次现读。"""
    if explicit:
        return explicit
    values = _parse_proxy_env(proxy_env_path)
    for k in _PROXY_KEYS:
        if values.get(k):
            return values[k]
    for k in _PROXY_KEYS:
        if os.environ.get(k):
            return os.environ[k]
    return ""


def _parse_url(url, default_scheme="http"):
    if "://" not in url:
        url = default_scheme + "://" + url
    return urllib.parse.urlparse(url)


def _authority(host, port):
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    return "%s:%d" % (host, port)


class _ProxyAuthError(Exception):
    pass


class Client:
    """一条可复用连接（每线程一个实例）。HTTPS 经 HTTP 代理 CONNECT 隧道，
    无代理直连；不发 Expect 头。连接失败时现读 proxy.env，凭证变了立刻
    用新凭证重连（轮换无感），没变则退避重试几次。"""

    def __init__(self, sender, label, key, explicit_proxy, proxy_env_path):
        u = _parse_url(sender.rstrip("/"))
        self.scheme = (u.scheme or "http").lower()
        self.host = u.hostname or ""
        self.port = u.port or (443 if self.scheme == "https" else 80)
        self.base_path = u.path.rstrip("/")
        self.label = label
        self.key = key
        self.explicit_proxy = explicit_proxy
        self.proxy_env_path = proxy_env_path
        self.conn = None
        self.conn_proxy = None      # 当前连接用的代理串（http 经代理时拼绝对 URI 用）

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
            self.conn_proxy = None

    def _connect_once(self, proxy):
        """建一条新连接。失败抛 OSError/ssl.SSLError/http.client.HTTPException/_ProxyAuthError。"""
        target_authority = _authority(self.host, self.port)
        if not proxy:
            if self.scheme == "https":
                conn = http.client.HTTPSConnection(
                    self.host, self.port, timeout=SOCKET_TIMEOUT,
                    context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(
                    self.host, self.port, timeout=SOCKET_TIMEOUT)
            conn.connect()
            return conn
        pu = _parse_url(proxy)
        phost = pu.hostname or ""
        pport = pu.port or (443 if (pu.scheme or "").lower() == "https" else 80)
        pauth = ""
        if pu.username:
            cred = urllib.parse.unquote(pu.username)
            if pu.password:
                cred += ":" + urllib.parse.unquote(pu.password)
            pauth = "Basic " + base64.b64encode(cred.encode()).decode()
        if self.scheme != "https":
            # http 目标经代理：连代理，请求行用绝对 URI（request() 里处理）
            conn = http.client.HTTPConnection(phost, pport, timeout=SOCKET_TIMEOUT)
            conn.connect()
            return conn
        # https 目标经代理：CONNECT 隧道 + TLS
        raw = socket.create_connection((phost, pport), timeout=CONNECT_TIMEOUT)
        try:
            raw.settimeout(SOCKET_TIMEOUT)
            if (pu.scheme or "").lower() == "https":
                raw = ssl.create_default_context().wrap_socket(
                    raw, server_hostname=phost)
            lines = ["CONNECT %s HTTP/1.1" % target_authority,
                     "Host: %s" % target_authority,
                     "Proxy-Connection: keep-alive"]
            if pauth:
                lines.append("Proxy-Authorization: " + pauth)
            raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                data = raw.recv(4096)
                if not data:
                    raise OSError("proxy closed during CONNECT")
                buf += data
                if len(buf) > 65536:
                    raise OSError("proxy CONNECT response too large")
            status_line = buf.split(b"\r\n", 1)[0].decode("latin-1")
            parts = status_line.split(" ", 2)
            code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            if code == 407:
                raise _ProxyAuthError("proxy auth rejected (407)")
            if code != 200:
                raise OSError("proxy CONNECT failed: %s" % status_line)
            tls = ssl.create_default_context().wrap_socket(
                raw, server_hostname=self.host)
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
            raise
        conn = http.client.HTTPSConnection(
            self.host, self.port, timeout=SOCKET_TIMEOUT,
            context=ssl.create_default_context())
        conn.sock = tls
        return conn

    def _ensure_connected(self):
        if self.conn is not None:
            return
        last_err = None
        for attempt in range(3):
            proxy = read_proxy(self.explicit_proxy, self.proxy_env_path)
            try:
                self.conn = self._connect_once(proxy)
                self.conn_proxy = proxy
                return
            except Exception as exc:    # 连接阶段失败：请求还没发出去
                last_err = exc
                self.close()
                fresh = read_proxy(self.explicit_proxy, self.proxy_env_path)
                if fresh != proxy:
                    log("connect failed (%s), proxy credentials rotated, "
                        "reconnecting with fresh proxy" % type(exc).__name__)
                    continue
                if attempt < 2:
                    time.sleep(1 << attempt)
        raise ConnectError("connect failed: %r" % (last_err,))

    def request(self, path, body, content_type, extra_headers=None):
        """POST 一次，返回 (http_status, 解析出的 JSON 或 None)。
        连接阶段失败抛 ConnectError；发送/收响应阶段失败抛 ChunkFailed
        （响应可能已到服务端，调用方须查 status 确认）。407 且代理凭证
        已轮换时刷新重连重发（407 的请求没被代理转发，重发安全）。"""
        for _ in range(3):
            self._ensure_connected()
            headers = {
                "Authorization": "Bearer " + self.key,
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
                "Connection": "keep-alive",
            }
            if extra_headers:
                headers.update(extra_headers)
            target = self.base_path + path
            if self.conn_proxy and self.scheme != "https":
                pu = _parse_url(self.conn_proxy)
                if pu.username:
                    cred = urllib.parse.unquote(pu.username)
                    if pu.password:
                        cred += ":" + urllib.parse.unquote(pu.password)
                    headers["Proxy-Authorization"] = (
                        "Basic " + base64.b64encode(cred.encode()).decode())
                headers["Host"] = _authority(self.host, self.port)
                target = "http://%s%s" % (_authority(self.host, self.port), target)
            try:
                self.conn.request("POST", target, body=body, headers=headers)
                resp = self.conn.getresponse()
                raw = resp.read()
                status, will_close = resp.status, resp.will_close
            except Exception as exc:
                self.close()
                raise ChunkFailed("transport error: %r" % (exc,))
            used = self.conn_proxy
            if will_close:
                self.close()
            if status == 407:
                self.close()
                fresh = read_proxy(self.explicit_proxy, self.proxy_env_path)
                if fresh != used:
                    log("proxy 407, credentials rotated, reconnecting")
                    continue
                raise ConnectError("proxy auth rejected (407)")
            parsed = None
            if raw:
                try:
                    parsed = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    parsed = None
            return status, parsed
        raise ConnectError("proxy auth rejected repeatedly (407)")

    def post_json(self, path, obj, retries=5):
        """JSON 接口调用：确定性错误抛 FatalError；5xx/传输错误退避重试；
        连接失败抛 ConnectError；200（哪怕 ok=false）直接返回给调用方判。"""
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        last = None
        for attempt in range(retries):
            try:
                status, parsed = self.request(path, body, "application/json")
            except ChunkFailed as exc:
                last = exc
                if attempt < retries - 1:
                    time.sleep(min(1 << attempt, 8))
                continue
            if status in DETERMINISTIC:
                raise FatalError("%s http=%d" % (path, status))
            if isinstance(parsed, dict) and (
                    status == 200 or (400 <= status < 500 and status != 429)):
                # 4xx 带 JSON 也交调用方判（如 complete 缺片可能用 409 返回 missing）
                return status, parsed
            last = TransientError("%s http=%d body=%r" % (path, status, parsed))
            if attempt < retries - 1:
                time.sleep(min(1 << attempt, 8))
        raise TransientError(str(last))


# ---------------- 上传器 ----------------

class Uploader:
    def __init__(self, filepath, filename, label, sender, key,
                 explicit_proxy, proxy_env_path):
        self.filepath = filepath
        self.filename = filename
        self.label = label
        self.sender = sender
        self.key = key
        self.explicit_proxy = explicit_proxy
        self.proxy_env_path = proxy_env_path
        self.size = os.path.getsize(filepath)
        self.tier = START_CHUNK
        self.max_parallel = 1
        self.acked_bytes = 0
        self._ack_lock = threading.Lock()
        self._local = threading.local()
        self.abort = threading.Event()
        self.sha256 = ""
        self.upload_id = ""

    def _client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            client = Client(self.sender, self.label, self.key,
                            self.explicit_proxy, self.proxy_env_path)
            self._local.client = client
        return client

    def _read_piece(self, piece):
        fh = getattr(self._local, "fh", None)
        if fh is None:
            fh = open(self.filepath, "rb")
            self._local.fh = fh
        fh.seek(piece[0])
        data = fh.read(piece[1] - piece[0])
        if len(data) != piece[1] - piece[0]:
            raise TransientError("short read at %d" % piece[0])
        return data

    def _ack(self, piece):
        with self._ack_lock:
            self.acked_bytes += piece[1] - piece[0]

    def _status_received(self, client):
        _, resp = client.post_json(
            "/upload-bin-status",
            {"worker": self.label, "upload_id": self.upload_id}, retries=3)
        if not resp.get("ok"):
            raise TransientError("status not ok: %r" % (resp,))
        return normalize(resp.get("received"), self.size)

    def send_piece(self, piece):
        """发一片。成功返回 None；未收到且 >64KB 返回拆分后的子片列表
        （调用方重新排队/降档）；确定性错误/连接失败/64KB 试满抛异常整轮失败。"""
        client = self._client()
        length = piece[1] - piece[0]
        attempt = 0
        while True:
            if self.abort.is_set():
                raise TransientError("aborted")
            attempt += 1
            data = self._read_piece(piece)
            query = urllib.parse.urlencode({
                "worker": self.label,
                "upload_id": self.upload_id,
                "offset": piece[0],
            })
            try:
                status, resp = client.request(
                    "/upload-bin-chunk?" + query, data,
                    "application/octet-stream",
                    {"X-Chunk-Sha256": hashlib.sha256(data).hexdigest()})
                if status in DETERMINISTIC:
                    raise FatalError("chunk offset=%d http=%d" % (piece[0], status))
                if status == 200 and isinstance(resp, dict) and resp.get("ok"):
                    self._ack(piece)
                    return None
                raise ChunkFailed("chunk offset=%d http=%d body=%r"
                                  % (piece[0], status, resp))
            except FatalError:
                raise
            except ConnectError:
                raise
            except ChunkFailed as exc:
                # 先查 status 确认是否已收到，响应丢失不盲目重发
                log("chunk [%d,%d) attempt %d failed (%s), checking status"
                    % (piece[0], piece[1], attempt, exc))
                received = self._status_received(client)
                if is_covered(piece, received):
                    log("chunk [%d,%d) already received (response lost), "
                        "not resending" % piece)
                    self._ack(piece)
                    return None
                if length > MIN_CHUNK:
                    miss = missing_within(piece, received)
                    if miss == [piece]:
                        mid = (piece[0] + piece[1]) // 2
                        miss = [(piece[0], mid), (mid, piece[1])]
                    log("chunk [%d,%d) not received, splitting into %s"
                        % (piece[0], piece[1], miss))
                    return miss
                if attempt >= MAX_ATTEMPTS_MIN:
                    raise TransientError(
                        "chunk [%d,%d) failed %d attempts"
                        % (piece[0], piece[1], attempt))
                backoff = min(1 << (attempt - 1), 30)
                log("chunk [%d,%d) retry in %ds (attempt %d/%d)"
                    % (piece[0], piece[1], backoff, attempt + 1, MAX_ATTEMPTS_MIN))
                time.sleep(backoff)

    def parallel_upload(self, intervals):
        """按当前档位切分 intervals，4 路并行发送；失败拆半的子片重新排队。"""
        pieces = chunk_intervals(intervals, self.tier)
        if not pieces:
            return
        workers = min(PARALLEL, len(pieces))
        self.max_parallel = max(self.max_parallel, workers)
        log("parallel upload: pieces=%d chunk_tier=%dKB workers=%d bytes=%d"
            % (len(pieces), self.tier // 1024, workers, intervals_bytes(intervals)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {pool.submit(self.send_piece, p): p for p in pieces}
            try:
                while pending:
                    done, _ = concurrent.futures.wait(
                        pending, return_when=concurrent.futures.FIRST_COMPLETED)
                    for fut in done:
                        pending.pop(fut)
                        subpieces = fut.result()    # 异常在此抛出
                        if subpieces:
                            for sub in subpieces:
                                pending[pool.submit(self.send_piece, sub)] = sub
            except BaseException:
                self.abort.set()
                for fut in pending:
                    fut.cancel()
                raise

    def probe_and_upload(self, missing):
        """512KB 起步单发探速：失败降档（256/128/64KB）再探，成功后并行传余下。"""
        remaining = list(missing)
        while remaining:
            piece = (remaining[0][0],
                     min(remaining[0][1], remaining[0][0] + self.tier))
            log("probe chunk [%d,%d) tier=%dKB single-threaded"
                % (piece[0], piece[1], self.tier // 1024))
            subpieces = self.send_piece(piece)
            if subpieces is None:
                remaining = subtract(remaining, [piece])
                break
            # 探速失败：降一档，缺失部分并回 remaining 用新档位再探第一片
            self.tier = max(MIN_CHUNK, self.tier // 2)
            remaining = normalize(subpieces + subtract(remaining, [piece]),
                                  self.size)
            log("probe failed, downgrading chunk tier to %dKB"
                % (self.tier // 1024))
        if remaining:
            self.parallel_upload(remaining)

    def complete_loop(self, client):
        for round_no in range(1, 6):
            _, resp = client.post_json("/upload-bin-complete", {
                "worker": self.label,
                "filename": self.filename,
                "upload_id": self.upload_id,
                "size": self.size,
                "sha256": self.sha256,
            })
            if resp.get("ok"):
                log("complete ok path=%s size=%s"
                    % (resp.get("path"), resp.get("size")))
                return
            missing = normalize(resp.get("missing"), self.size)
            if not missing:
                raise TransientError("complete not ok, no missing: %r" % (resp,))
            log("complete round %d missing %s (%d bytes), resending"
                % (round_no, missing, intervals_bytes(missing)))
            self.parallel_upload(missing)
        raise TransientError("complete still missing after 5 rounds")

    def run(self):
        started = time.monotonic()
        digest = hashlib.sha256()
        with open(self.filepath, "rb") as fh:
            while True:
                block = fh.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
        self.sha256 = digest.hexdigest()
        self.upload_id = "u-" + self.sha256[:40]
        log("start file=%s size=%d upload_id=%s chunk_tier=%dKB parallel=%d"
            % (self.filename, self.size, self.upload_id,
               self.tier // 1024, PARALLEL))
        client = self._client()
        _, resp = client.post_json("/upload-bin-init", {
            "worker": self.label,
            "filename": self.filename,
            "upload_id": self.upload_id,
            "size": self.size,
            "sha256": self.sha256,
        })
        if not resp.get("ok"):
            raise TransientError("init not ok: %r" % (resp,))
        received = normalize(resp.get("received"), self.size)
        missing = complement(received, self.size)
        log("init ok received=%d bytes missing=%d bytes (resume=%s)"
            % (intervals_bytes(received), intervals_bytes(missing),
               "yes" if received else "no"))
        if missing:
            self.probe_and_upload(missing)
        self.complete_loop(client)
        elapsed = max(time.monotonic() - started, 0.001)
        log("done file=%s size=%d chunk_tier=%dKB parallel=%d elapsed=%.2fs "
            "throughput=%.2fMiB/s sent=%d bytes sent_throughput=%.2fMiB/s"
            % (self.filename, self.size, self.tier // 1024, self.max_parallel,
               elapsed, self.size / elapsed / 1048576,
               self.acked_bytes, self.acked_bytes / elapsed / 1048576))


def main(argv):
    if len(argv) != 8:
        log("usage: uploader <file> <filename> <label> <sender> <key-file> "
            "<proxy> <proxy.env>")
        return 1
    _, filepath, filename, label, sender, key_file, proxy, proxy_env = argv
    try:
        with open(key_file, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
    except OSError as exc:
        log("cannot read key file: %r" % (exc,))
        return 1
    if not key:
        log("empty key file")
        return 1
    try:
        Uploader(filepath, filename, label, sender, key, proxy, proxy_env).run()
    except FatalError as exc:
        log("failed (deterministic, no retry): %s" % exc)
        return 1
    except (ConnectError, TransientError) as exc:
        log("failed (retry next round, resume by upload_id): %s" % exc)
        return 1
    except Exception as exc:
        log("failed (unexpected): %r" % (exc,))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
PYEOF
  rc=$?
  if [ "$rc" = "0" ]; then
    log "binary chunked upload ok $base size=$size"
  else
    log "binary chunked upload failed rc=$rc: $base (retry later, resume)"
  fi
  return "$rc"
}

# 单 POST 上传（原逻辑，一字不动），成功返回 0，400 返回 2，其它返回 1。
upload_single() {
  local tmp b64 http
  tmp=$(mktemp); b64=$(mktemp)
  base64 -w0 "$f" > "$b64"
  python3 -c "import sys,json; print(json.dumps({'worker':sys.argv[1],'filename':sys.argv[2],'content_base64':open(sys.argv[3]).read()},ensure_ascii=False))" "$LABEL" "$base" "$b64" > "$tmp"
  rm -f "$b64"
  refresh_proxy_args
  http=$(curl -s "${PROXY_ARGS[@]}" -H "Expect:" --max-time 300 -o /dev/null -w '%{http_code}' \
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
      http2=$(curl -s "${PROXY_ARGS[@]}" -H "Expect:" --max-time 20 -o /dev/null -w '%{http_code}' \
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
