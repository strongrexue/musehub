"""可选 TTS 代理: 成员 POST /tts {worker, text} + 本人专属 key。

默认未配置: 上游地址、Key、声线映射都由部署者自备, 包内不带
任何默认上游或声线。配置方式 (三选一组合):
- 上游: 环境变量 MUSEHUB_TTS_URL (兼容旧名 PMO_VOICESTUDIO_URL),
  指向 OpenAI 兼容 /v1/audio/speech 服务;
- Key: 环境变量 MUSEHUB_TTS_KEY (兼容 PMO_VOICESTUDIO_KEY),
  或文件 /svcdata/tts-key.txt (兼容旧名 voicestudio-key.txt, 600);
- 声线: /svcdata/tts-voices.json, 形状
  {"成员名": ["声线profile-id", "声线名"]} 或 {"成员名": "id"}。
声线按成员映射固定、忽略客户端 voice。Key 永不下发成员。
限流: 串行锁、单条文本 <=500 字、每人 6 条/分钟。
日志只记成员/字数/耗时/状态, 不记台词内容。
"""
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import deque

log = logging.getLogger("pmo-owner-dispatch")

VOICESTUDIO_URL = (os.environ.get("MUSEHUB_TTS_URL")
                   or os.environ.get("PMO_VOICESTUDIO_URL")
                   or "").rstrip("/")
KEY_FILE = os.environ.get(
    "PMO_VOICESTUDIO_KEY_FILE", "/svcdata/tts-key.txt")
VOICES_FILE = os.environ.get(
    "MUSEHUB_TTS_VOICES_FILE", "/svcdata/tts-voices.json")
TTS_KEYS_FILE = os.environ.get(
    "PMO_TTS_KEYS_FILE", "/svcdata/tts-keys.json")
MAX_TEXT = 500
RATE_LIMIT = (6, 60)  # 每人 6 条/60 秒
UPSTREAM_TIMEOUT = 180

# 声线映射: 部署者自备 tts-voices.json, 包内默认空。
def _load_voice_map():
    try:
        with open(VOICES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    if isinstance(data, dict):
        for label, v in data.items():
            if isinstance(v, (list, tuple)) and v:
                out[str(label)] = (str(v[0]),
                                   str(v[1]) if len(v) > 1 else "")
            elif isinstance(v, str) and v:
                out[str(label)] = (v, "")
    return out


VOICE_MAP = _load_voice_map()

_serial_lock = threading.Lock()
_rate_lock = threading.Lock()
_rate_store = {}


class TtsError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _load_key():
    key = (os.environ.get("MUSEHUB_TTS_KEY")
           or os.environ.get("PMO_VOICESTUDIO_KEY", "")).strip()
    if key:
        return key
    for path in (KEY_FILE, "/svcdata/voicestudio-key.txt"):
        try:
            with open(path, encoding="utf-8") as f:
                v = f.read().strip()
            if v:
                return v
        except OSError:
            continue
    return ""


def key_configured():
    return bool(_load_key())


def _hash_key(key):
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()


def check_tts_only_key(authorization, label):
    """成员 TTS key: tts-keys.json 存哈希。
    命中返回 True; 文件缺失/不命中返回 False (调用方再试
    upload key 鉴权)。"""
    if not authorization or not authorization.startswith("Bearer "):
        return False
    try:
        with open(TTS_KEYS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    entry = data.get(label) if isinstance(data, dict) else None
    h = entry.get("key_hash", "") if isinstance(entry, dict) else ""
    if not h:
        return False
    return secrets.compare_digest(_hash_key(authorization[7:]), h)


def issue_tts_only_key(label):
    """签发仅 TTS key: 只存哈希 (600), 返回明文一次。"""
    try:
        with open(TTS_KEYS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    key = "tts_" + secrets.token_urlsafe(32)
    data[label] = {"key_hash": _hash_key(key)}
    tmp = TTS_KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, TTS_KEYS_FILE)
    return key


def _rate_check(label):
    limit, window = RATE_LIMIT
    now = time.time()
    with _rate_lock:
        dq = _rate_store.setdefault(label, deque())
        while dq and dq[0] <= now - window:
            dq.popleft()
        if len(dq) >= limit:
            raise TtsError(429, "tts rate limited, retry later")
        dq.append(now)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def synthesize(label, text):
    """合成一条语音, 返回 mp3 bytes。失败抛 TtsError。"""
    voice = _load_voice_map().get(label) or VOICE_MAP.get(label)
    if not voice:
        raise TtsError(403, "no voice mapped for this member")
    if not isinstance(text, str) or not text.strip():
        raise TtsError(400, "text required")
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise TtsError(413, "text too long (max 500 chars)")
    if not VOICESTUDIO_URL:
        raise TtsError(503, "tts upstream not configured on server")
    key = _load_key()
    if not key:
        raise TtsError(503, "tts key not configured on server")
    _rate_check(label)
    payload = json.dumps({
        "model": "tts-1", "voice": voice[0], "input": text,
        "response_format": "mp3",
    }).encode("utf-8")
    req = urllib.request.Request(
        VOICESTUDIO_URL + "/v1/audio/speech", data=payload,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"},
        method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    started = time.time()
    with _serial_lock:  # GPU 串行排队
        # 上游间歇 URLError: 瞬断重试
        # 一次; HTTP 错误不重试 (声线/Key 问题重试无用)。
        for attempt in (1, 2):
            try:
                with opener.open(req, timeout=UPSTREAM_TIMEOUT) as resp:
                    audio = resp.read()
                break
            except urllib.error.HTTPError as e:
                log.info("tts upstream http %s member=%s chars=%d",
                         e.code, label, len(text))
                raise TtsError(502, "tts upstream error") from e
            except Exception as e:  # noqa: BLE001
                log.info("tts upstream fail member=%s chars=%d "
                         "err=%s attempt=%d",
                         label, len(text), type(e).__name__, attempt)
                if attempt == 2:
                    raise TtsError(
                        502, "tts upstream unreachable") from e
                time.sleep(1)
    if not audio:
        raise TtsError(502, "tts upstream returned empty audio")
    log.info("tts ok member=%s voice=%s chars=%d bytes=%d %.1fs",
             label, voice[1], len(text), len(audio),
             time.time() - started)
    return audio
