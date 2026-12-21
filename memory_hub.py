#!/usr/bin/env python3
"""musehub 三期工作流 E：全队记忆联搜 + 项目钉选。

只新增本模块，不改现有文件；协调者整合时在 admin.py 的
register_admin 里与其它二期模块并列挂载（须先于 admin_shell
注册，或移除 admin_shell 的 GET /admin/memory 占位路由，
否则占位页先匹配、真页面被挡住；导航「三期」角标同理在
admin_shell 侧去掉）：

    from memory_hub import (register_memory_admin,
                            proto_memory_search_factory)
    _ctx = _phase2_ctx()   # check_session / get_workers / render_shell
    _ctx.update({
        # 本地源（都可选，缺省走容器内默认文件，见下）
        "works_index": <WorksIndex 实例>,     # 或 works_index_file
        "quota_provider": <() -> {wid: snapshot}>,  # 可选额度源
        "leader_memory_provider": ...,       # 可选，领队精选条目
        # 技师记忆源（可选；协议开关默认关时不要注入，或注入
        # enabled_flag=False 的工厂函数，查询会以 disabled 降级）
        "proto_memory_search": proto_memory_search_factory(
            fetch_cookies=<BrowserManager 串行锁内现取 Cookie 的回调>,
            get_workers=get_workers,          # 取该技师 proxy
            enabled_flag=<None 读 PMO_PROTO_SIDECAR（部署侧 MUSEHUB_PROTO_SIDECAR 经桥接等价） / bool / callable>),
        # 可选调参
        "pins_file": ...,                    # 缺省 env/默认路径
        "worker_concurrency": 2,             # 技师记忆并发上限
        "worker_timeout_s": 20,              # 单技师超时秒数
    })
    register_memory_admin(app, _ctx)

数据源与降级（任一源失败只进 errors，不拖垮整体）：
- pins    项目钉选（本模块存储，见下）
- works   ctx works_index（entries()）/ works_provider /
          文件 env MUSEHUB_WORKS_INDEX_FILE 的 entries
- leader  ctx leader_memory_provider（可选）：领队记忆文件不在
          容器内，协调者把精选条目同步进来后注入；签名兼容
          (query, limit) / (query) / ()，或直接给 leader_memory
          列表。未注入时该源报错降级（默认不查，页面勾选才查）
- quota   ctx quota_provider / quota_snapshots / 文件
          env MUSEHUB_QUOTA_SNAPSHOTS_FILE（可选源，勾选才查，
          除非 ctx 注入了 provider 则进默认源）
- worker_memory  ctx proto_memory_search(worker_id, query, limit)
          注入函数（协调者用 proto_memory_search_factory 以协议
          实现）。未注入/失败/超时只降级该技师；并发信号量限流
          （默认同时 2 个技师，env MUSEHUB_MEMORY_WORKER_CONCURRENCY
          可改）；单技师超时（默认 20 秒，env
          MUSEHUB_MEMORY_WORKER_TIMEOUT_S）；任一技师触发安全验证类
          错误立即熔断：还没开始的技师不再查询并在 errors 里
          标注已熔断（已在途的无法强杀，等其自然结束/超时）。
          技师必须显式选择（worker_ids），不默认全队齐查，
          避免一次搜索惊动所有账号。

项目钉选存储：JSON 文件 env MUSEHUB_PINS_FILE，默认
/svcdata/project-pins.json；原子写（同目录 tmp + fsync +
os.replace）+ 600 权限 + 同路径进程内线程锁；每次操作重读
文件（同进程多实例不互相覆盖）。文件损坏时报错不静默清空，
避免覆盖掉已有钉选。字段 id/title/content/tags[]/
created_at/updated_at/source；写入时对 token/password/
cookie 等密钥模式打码，不把凭据落盘。

结果形状（search_all 与搜索 API 一致）：
  {"ok": True, "query": ..., "sources": [...], "worker_ids": [...],
   "groups": [{"source": "pins", "label": "项目钉选",
               "results": [{"title", "snippet", "path", "ref",
                            "score", "updated_at"}, ...]}, ...],
   "errors": {"<source 或 worker_memory:<wid>>": "<脱敏错误>"}}
技师记忆每人一组（source 均为 worker_memory，另带 worker_id，
label 为「X号技师记忆」）。limit 为每组条数上限。snippet
截断 240 字并脱敏（token/password/cookie/Bearer 等打码）。

后台路由（页面壳无数据，鉴权靠前端 session + API 401 跳登录，
与 admin_shell 其它分区一致；全部 API 先 check_session）：
  GET    /admin/memory                    真页面（搜索/勾选/钉选）
  GET    /admin/api/memory/search         ?q=&sources=&workers=&limit=
  GET    /admin/api/memory/pins           钉选列表（附 workers/sources 元数据）
  POST   /admin/api/memory/pins           新建钉选
  PUT    /admin/api/memory/pins/{id}      修改钉选
  DELETE /admin/api/memory/pins/{id}      删除钉选
"""
import copy
import html
import inspect
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
except Exception:  # noqa: BLE001 - 无 tzdata/时区名无效时退 UTC
    _TZ = timezone.utc

log = logging.getLogger("musehub.memory_hub")

ENV_PINS_FILE = "MUSEHUB_PINS_FILE"
DEFAULT_PINS_FILE = "/svcdata/project-pins.json"
ENV_WORKER_CONCURRENCY = "MUSEHUB_MEMORY_WORKER_CONCURRENCY"
ENV_WORKER_TIMEOUT = "MUSEHUB_MEMORY_WORKER_TIMEOUT_S"
DEFAULT_WORKER_CONCURRENCY = 12
DEFAULT_WORKER_TIMEOUT_S = 90.0
# 技师语义缓存/单飞 (owner 2026-12-16 21:57 记忆联搜超时):
# 同技师同词并发只真查一次, 结果缓存 10 分钟, 前端重试/重复
# 点击直接命中, 不再每人现取 Cookie 排队撞 20 秒前端超时。
_WORKER_CACHE_TTL_S = 600.0
_WORKER_CACHE = {}      # (wid, query, limit) -> (ts, raw)
_WORKER_INFLIGHT = {}   # key -> [Event, holder dict]
_WORKER_CACHE_LOCK = threading.Lock()
SNIPPET_MAX = 240
_TITLE_MAX = 200
_CONTENT_MAX = 20000
_SOURCE_MAX = 200
_TAG_MAX_LEN = 50
_TAGS_MAX = 20
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")

SOURCE_LABELS = {
    "pins": "项目钉选",
    "works": "作品索引",
    "leader": "领队精选记忆",
    "quota": "额度快照",
    "worker_memory": "技师记忆",
}
# 默认联搜的本地源；leader/quota 注入 provider 时自动加入，
# worker_memory 仅在显式给了 worker_ids 时加入。
DEFAULT_SOURCES = ("pins", "works")
_SOURCE_ALIASES = {
    "pin": "pins", "project_pins": "pins",
    "work": "works", "works_wall": "works", "works_index": "works",
    "leader_memory": "leader",
    "quota_snapshots": "quota",
    "memory": "worker_memory", "worker": "worker_memory",
    "workers": "worker_memory", "proto": "worker_memory",
    "proto_memory": "worker_memory",
}

MEMORY_ROUTES = (
    "GET /admin/memory",
    "GET /admin/api/memory/search",
    "POST /admin/api/memory/search-jobs",
    "GET /admin/api/memory/search-jobs/{job_id}",
    "POST /admin/api/memory/prewarm",
    "GET /admin/api/memory/pins",
    "POST /admin/api/memory/pins",
    "PUT /admin/api/memory/pins/{pin_id}",
    "DELETE /admin/api/memory/pins/{pin_id}",
)

__all__ = [
    "ENV_PINS_FILE", "DEFAULT_PINS_FILE", "SOURCE_LABELS",
    "DEFAULT_SOURCES", "MEMORY_ROUTES",
    "PinStore", "PinStoreError", "PinNotFound", "PinConflict",
    "MemorySearchError", "MemoryHub",
    "pins_path", "list_pins", "get_pin", "create_pin", "update_pin",
    "delete_pin", "search_pins",
    "search_all", "proto_memory_search_factory",
    "sanitize_text", "is_security_error", "register_memory_admin",
]


class PinStoreError(Exception):
    """钉选存储通用错误（文件损坏等）。"""


class PinNotFound(PinStoreError):
    """钉选 id 不存在（整合方映射 HTTP 404）。"""


class PinConflict(PinStoreError):
    """新建时指定 id 已存在（整合方映射 HTTP 409）。"""


class MemorySearchError(Exception):
    """技师记忆查询失败；status 保留协议侧状态词（如 disabled）。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ---------- 脱敏 ----------
_SECRET_RES = (
    # 带引号的密钥值先处理，避免只打码第一个词
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token"
                r"|token|password|passwd|pwd|secret|cookie|authorization"
                r"|session[_-]?key)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*')"),
     r"\1\2[redacted]"),
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"hatch_sess=[^;\s\"']+"), "hatch_sess=[redacted]"),
    # Cookie/Authorization 整行打码（多对 cookie 一并盖住）
    (re.compile(r"(?i)\b(cookie|authorization)\s*:\s*[^\r\n]+"),
     r"\1: [redacted]"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token"
                r"|token|password|passwd|pwd|secret|cookie|authorization"
                r"|session[_-]?key)\b(\s*[:=]\s*)\S+"),
     r"\1\2[redacted]"),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s\"']+@"),
     r"\1[redacted]@"),
    (re.compile(r"\b(?:sk|ghp|gho|xox[baprs])-[A-Za-z0-9_\-]{8,}"),
     "[redacted]"),
)


def sanitize_text(text, max_len=None):
    """脱敏任意文本：token/password/cookie/Bearer/代理凭据等打码。

    max_len 给定时截断并以 … 结尾。None 返回空串。
    """
    if text is None:
        return ""
    s = str(text)
    for pattern, repl in _SECRET_RES:
        s = pattern.sub(repl, s)
    if max_len is not None and len(s) > max_len:
        s = s[:max(0, max_len - 1)].rstrip() + "…"
    return s


def _sanitize_error(text, max_len=300):
    return sanitize_text(text, max_len=max_len).strip() or "unknown error"


_SECURITY_MARKERS = (
    "安全验证", "人机验证", "身份验证", "登录验证", "二次验证",
    "风控", "验证码", "captcha", "security verification",
    "security check", "verify your identity", "identity verification",
    "challenge required", "bot check", "two-factor", "2fa required",
    "otp required", "suspicious activity",
)


def is_security_error(text):
    """是否安全验证类错误（触发后熔断其余技师查询）。"""
    s = str(text or "").lower()
    return any(marker in s for marker in _SECURITY_MARKERS)


def _now_iso():
    return datetime.now(_TZ).isoformat(timespec="seconds")


def _ctx_get(ctx, key, default=None):
    if ctx is None:
        return default
    if isinstance(ctx, dict):
        return ctx.get(key, default)
    return getattr(ctx, key, default)


def _ctx_first(ctx, keys, default=None):
    for key in keys:
        value = _ctx_get(ctx, key)
        if value is not None:
            return value
    return default


# ------------------------------------------------------------------
# 项目钉选存储
# ------------------------------------------------------------------
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path):
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def pins_path(path=None):
    """钉选文件路径：显式 path > env MUSEHUB_PINS_FILE > 默认。"""
    return path or os.environ.get(ENV_PINS_FILE) or DEFAULT_PINS_FILE


def _norm_tags(tags):
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = [t for t in re.split(r"[,，;；\s]+", tags) if t]
    if not isinstance(tags, (list, tuple)):
        raise ValueError("tags 必须是列表或逗号分隔字符串")
    if len(tags) > _TAGS_MAX:
        raise ValueError(f"tags 最多 {_TAGS_MAX} 个")
    out = []
    for tag in tags:
        tag = sanitize_text(str(tag).strip(), max_len=_TAG_MAX_LEN)
        if tag and tag not in out:
            out.append(tag)
    if len(out) > _TAGS_MAX:
        raise ValueError(f"tags 最多 {_TAGS_MAX} 个")
    return out


def _clean_pin_fields(title, content, tags, source, *, partial=False):
    """校验并清洗钉选字段；partial=True 时 None 表示不改该字段。"""
    out = {}
    if title is not None or not partial:
        title = sanitize_text(str(title or "").strip(),
                              max_len=_TITLE_MAX)
        if not title and not partial:
            # 没给标题时用正文首行兜底，仍为空才报错（见下方）
            first = str(content or "").strip().splitlines()
            title = sanitize_text(first[0].strip(),
                                  max_len=_TITLE_MAX) if first else ""
        if not title:
            raise ValueError("title 不能为空（或给 content 自动取首行）")
        out["title"] = title
    if content is not None or not partial:
        content = sanitize_text(str(content or ""))
        if len(content) > _CONTENT_MAX:
            raise ValueError(f"content 最长 {_CONTENT_MAX} 字")
        out["content"] = content
    if tags is not None or not partial:
        out["tags"] = _norm_tags(tags)
    if source is not None or not partial:
        out["source"] = (sanitize_text(str(source or "").strip(),
                                       max_len=_SOURCE_MAX) or "admin")
    return out


class PinStore:
    """项目钉选 JSON 存储。线程安全；所有返回均为副本。

    每次操作在锁内重读文件再写回，同进程多实例/外部改文件
    不互相覆盖；文件损坏抛 PinStoreError，绝不静默清空。
    """

    def __init__(self, path=None):
        self.path = pins_path(path)
        self._lock = _lock_for(self.path)

    # ---------- 持久化 ----------
    def _load_locked(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            raise PinStoreError(
                f"pins file unreadable: {self.path}: {e}") from e
        if isinstance(data, dict):
            rows = data.get("pins") or data.get("items") or []
        elif isinstance(data, list):
            rows = data
        else:
            rows = []
        pins = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            pins.append({
                "id": str(row["id"]),
                "title": str(row.get("title") or ""),
                "content": str(row.get("content") or ""),
                "tags": _norm_tags(row.get("tags")),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at")
                or row.get("created_at"),
                "source": str(row.get("source") or "admin"),
            })
        return pins

    def _save_locked(self, pins):
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        payload = {"version": 1, "updated_at": _now_iso(), "pins": pins}
        fd, tmp = tempfile.mkstemp(prefix=".project-pins-",
                                   suffix=".tmp", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:  # 目录 fsync 尽力而为
            dfd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    @staticmethod
    def _sorted(pins):
        return sorted(pins,
                      key=lambda p: (p.get("updated_at") or "",
                                     p.get("created_at") or ""),
                      reverse=True)

    # ---------- CRUD ----------
    def list_pins(self):
        with self._lock:
            return copy.deepcopy(self._sorted(self._load_locked()))

    def get_pin(self, pin_id):
        pin_id = str(pin_id or "").strip()
        with self._lock:
            for pin in self._load_locked():
                if pin["id"] == pin_id:
                    return copy.deepcopy(pin)
        return None

    def create_pin(self, title=None, content="", tags=None,
                   source=None, pin_id=None):
        fields = _clean_pin_fields(title, content, tags, source)
        if pin_id is not None:
            pin_id = str(pin_id).strip()
            if not _ID_RE.match(pin_id):
                raise ValueError(f"invalid pin id: {pin_id!r}")
        else:
            pin_id = "pin-" + uuid.uuid4().hex[:16]
        now = _now_iso()
        pin = {"id": pin_id, **fields,
               "created_at": now, "updated_at": now}
        # 字段顺序与约定一致: id/title/content/tags/created/updated/source
        pin = {"id": pin["id"], "title": pin["title"],
               "content": pin["content"], "tags": pin["tags"],
               "created_at": now, "updated_at": now,
               "source": pin["source"]}
        with self._lock:
            pins = self._load_locked()
            if any(p["id"] == pin_id for p in pins):
                raise PinConflict(f"pin already exists: {pin_id}")
            pins.append(pin)
            self._save_locked(pins)
        return copy.deepcopy(pin)

    def update_pin(self, pin_id, title=None, content=None, tags=None,
                   source=None):
        """部分更新：传 None 的字段不改。不存在抛 PinNotFound。"""
        pin_id = str(pin_id or "").strip()
        fields = _clean_pin_fields(title, content, tags, source,
                                   partial=True)
        with self._lock:
            pins = self._load_locked()
            for pin in pins:
                if pin["id"] == pin_id:
                    pin.update(fields)
                    pin["updated_at"] = _now_iso()
                    self._save_locked(pins)
                    return copy.deepcopy(pin)
        raise PinNotFound(f"pin not found: {pin_id}")

    def delete_pin(self, pin_id):
        """删除并返回被删钉选；不存在返回 None。"""
        pin_id = str(pin_id or "").strip()
        with self._lock:
            pins = self._load_locked()
            kept = [p for p in pins if p["id"] != pin_id]
            if len(kept) == len(pins):
                return None
            removed = next(p for p in pins if p["id"] == pin_id)
            self._save_locked(kept)
            return copy.deepcopy(removed)

    def search_pins(self, query, limit=20):
        """按标题/标签/正文/来源打分搜索，返回带 score 的钉选副本。"""
        limit = min(max(int(limit or 20), 1), 100)
        scored = []
        for pin in self.list_pins():
            score = _match_score(query, pin["title"],
                                 pin["content"] + " " + pin["source"],
                                 pin["id"], pin["tags"])
            if query and str(query).strip() and score <= 0:
                continue
            item = dict(pin)
            item["score"] = score
            scored.append(item)
        scored.sort(key=lambda p: (p["score"],
                                   p.get("updated_at") or ""),
                    reverse=True)
        return scored[:limit]


def _store_for(path=None, store=None):
    if store is not None:
        return store
    if isinstance(path, PinStore):
        return path
    return PinStore(path)


def list_pins(path=None, store=None):
    return _store_for(path, store).list_pins()


def get_pin(pin_id, path=None, store=None):
    return _store_for(path, store).get_pin(pin_id)


def create_pin(title=None, content="", tags=None, source=None,
               pin_id=None, path=None, store=None):
    return _store_for(path, store).create_pin(
        title=title, content=content, tags=tags, source=source,
        pin_id=pin_id)


def update_pin(pin_id, title=None, content=None, tags=None,
               source=None, path=None, store=None):
    return _store_for(path, store).update_pin(
        pin_id, title=title, content=content, tags=tags, source=source)


def delete_pin(pin_id, path=None, store=None):
    return _store_for(path, store).delete_pin(pin_id)


def search_pins(query, limit=20, path=None, store=None):
    return _store_for(path, store).search_pins(query, limit=limit)


# ------------------------------------------------------------------
# 联搜：打分 / snippet / 结果归一化
# ------------------------------------------------------------------
def _terms(query):
    return [t.lower() for t in re.split(r"\s+", str(query or "").strip())
            if t]


def _match_score(query, title, body, ref="", tags=None):
    """本地源相关性打分：标题 > 标签 > 正文 > ref；整句命中加成。

    空查询返回 0（调用方按最近更新展示）。任一词命中即 >0，
    多词查询不要求全部命中（联搜召回优先，排序靠分数）。
    """
    q = str(query or "").strip().lower()
    if not q:
        return 0
    title_l = str(title or "").lower()
    body_l = str(body or "").lower()
    ref_l = str(ref or "").lower()
    tags_l = " ".join(str(t) for t in (tags or [])).lower()
    score = 0
    if q in title_l:
        score += 10
    if q in tags_l:
        score += 6
    if q in body_l:
        score += 4
    if q in ref_l:
        score += 3
    for term in _terms(q):
        if term in title_l:
            score += 5
        if term in tags_l:
            score += 4
        if term in body_l:
            score += 1
        if term in ref_l:
            score += 2
    return score


def _snippet(body, query, max_len=SNIPPET_MAX):
    """脱敏后截取 snippet：优先截到第一个命中词附近。"""
    text = sanitize_text(re.sub(r"\s+", " ", str(body or "")).strip())
    if len(text) <= max_len:
        return text
    lower = text.lower()
    pos = -1
    for term in [str(query or "").strip().lower()] + _terms(query):
        if term:
            pos = lower.find(term)
            if pos >= 0:
                break
    if pos < 0:
        return text[:max_len - 1].rstrip() + "…"
    start = max(0, pos - max_len // 3)
    end = min(len(text), start + max_len)
    start = max(0, end - max_len)
    out = text[start:end].strip()
    if start > 0:
        out = "…" + out
    if end < len(text):
        out = out + "…"
    return out


def _result(title, snippet, ref, score, updated_at, **extra):
    ref = sanitize_text(str(ref or ""), max_len=500)
    out = {
        "title": sanitize_text(str(title or "").strip(),
                               max_len=_TITLE_MAX) or ref or "(无标题)",
        "snippet": sanitize_text(str(snippet or ""),
                                 max_len=SNIPPET_MAX),
        "path": ref,
        "ref": ref,
        "score": round(float(score or 0), 3),
        "updated_at": (str(updated_at) if updated_at else None),
    }
    out.update(extra)
    return out


def _candidates_to_results(candidates, query, limit):
    """候选 {title,body,ref,updated_at,tags?,extra?} -> 打分结果。"""
    scored = []
    for cand in candidates:
        score = _match_score(query, cand.get("title"), cand.get("body"),
                             cand.get("ref"), cand.get("tags"))
        if str(query or "").strip() and score <= 0:
            continue
        scored.append((score, cand))
    scored.sort(key=lambda sc: (sc[0],
                                str(sc[1].get("updated_at") or "")),
                reverse=True)
    return [_result(cand.get("title"),
                    _snippet(cand.get("body"), query),
                    cand.get("ref"), score, cand.get("updated_at"),
                    **(cand.get("extra") or {}))
            for score, cand in scored[:limit]]


def _read_json_file(path):
    """读 JSON 文件；缺失返回 None，损坏抛 ValueError。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ValueError(f"unreadable json file {path}: {e}") from e


def _call_flexible(fn, *preferred_args):
    """按签名能吃几个参数就传几个（provider 签名不统一时兼容）。"""
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        variadic = any(p.kind == p.VAR_POSITIONAL
                       for p in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return fn(*preferred_args)
    if variadic:
        return fn(*preferred_args)
    return fn(*preferred_args[:len(params)])


def _as_list(raw, *dict_keys):
    """把 provider 返回归一化成列表（list / dict 包裹 / 单 dict）。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if isinstance(raw, dict):
        for key in dict_keys:
            value = raw.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
            if isinstance(value, dict):
                return _as_list(value, *dict_keys)
        return [raw]
    return [raw]


def _workers_map(ctx):
    """ctx get_workers -> {wid: cfg}；失败/缺失返回 {}（不拖垮搜索）。"""
    get_workers = _ctx_get(ctx, "get_workers")
    if not callable(get_workers):
        return {}
    try:
        workers = get_workers() or {}
    except Exception as e:  # noqa: BLE001
        log.warning("memory_hub get_workers failed: %s",
                    _sanitize_error(e))
        return {}
    if isinstance(workers, dict):
        return {str(wid): (cfg if isinstance(cfg, dict) else {})
                for wid, cfg in workers.items()}
    if isinstance(workers, (list, tuple)):
        out = {}
        for cfg in workers:
            if isinstance(cfg, dict) and cfg.get("id") is not None:
                out[str(cfg["id"])] = cfg
        return out
    return {}


def _worker_label(workers, wid):
    cfg = workers.get(str(wid)) or {}
    label = cfg.get("label") or cfg.get("name")
    if label:
        return str(label)
    return f"{wid}号技师" if str(wid).isdigit() else str(wid)


# ---------- 本地源候选 ----------
def _pin_store_from_ctx(ctx):
    store = _ctx_first(ctx, ("pin_store", "pins_store"))
    if store is not None:
        return store
    path = _ctx_first(ctx, ("pins_file", "pin_file", "pins_path"))
    return PinStore(path)


def _pins_candidates(ctx):
    provider = _ctx_get(ctx, "pins_provider")
    if callable(provider):
        rows = _as_list(_call_flexible(provider), "pins", "items")
    else:
        rows = _pin_store_from_ctx(ctx).list_pins()
    return [{"title": p.get("title"),
             "body": " ".join([str(p.get("content") or ""),
                               " ".join(p.get("tags") or []),
                               str(p.get("source") or "")]),
             "ref": f"pin:{p.get('id')}",
             "updated_at": p.get("updated_at"),
             "tags": p.get("tags") or [],
             "extra": {"id": p.get("id")}}
            for p in rows if isinstance(p, dict)]


def _works_rows(ctx):
    index = _ctx_first(ctx, ("works_index", "works_wall"))
    provider = _ctx_get(ctx, "works_provider")
    if index is not None and hasattr(index, "entries"):
        return _as_list(index.entries(), "entries", "items")
    if callable(provider):
        return _as_list(_call_flexible(provider), "entries", "items",
                        "works")
    if isinstance(index, (list, tuple, dict)):
        return _as_list(index, "entries", "items", "works")
    path = (_ctx_first(ctx, ("works_index_file", "works_file"))
            or os.environ.get("MUSEHUB_WORKS_INDEX_FILE")
            or "/svcdata/works-index.json")
    data = _read_json_file(path)
    if data is None:
        return []
    return _as_list(data, "entries", "items", "works")


def _works_candidates(ctx):
    out = []
    for work in _works_rows(ctx):
        if not isinstance(work, dict):
            continue
        body = " ".join(str(x) for x in [
            work.get("rel_path"), work.get("worker_label"), work.get("kind"), work.get("task_code"),
        ] if x)
        out.append({"title": work.get("filename")
                    or work.get("rel_path"),
                    "body": body,
                    "ref": work.get("rel_path") or work.get("id"),
                    "updated_at": work.get("mtime_iso") or work.get("indexed_at"),
                    "extra": {"id": work.get("id"),
                              "worker_id": work.get("worker_id")}})
    return out


def _fmt_extra_left(v, yi=None):
    """优先官方精确亿数保留小数，英文整 B 只兜底。"""
    if isinstance(yi, (int, float)):
        t = f"{yi:.4f}".rstrip("0").rstrip(".")
        return f"(剩{t}亿)"
    if v is None or v == "":
        return ""
    text = str(v).strip()
    m = re.match(r"^([\d,]+(?:\.\d+)?)\s*([BMK])?\s*(?:tokens?\s*left)?$",
                 text, re.I)
    if not m:
        return text
    n = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "").upper()
    yi = n * {"B": 10, "M": 0.01, "K": 0.00001}.get(unit, 0.00000001)
    t = f"{yi:.10f}".rstrip("0").rstrip(".")
    return f"(剩{t}亿)"


def _quota_candidates(ctx):
    provider = _ctx_first(ctx, ("quota_provider",
                                "quota_snapshots_provider"))
    if callable(provider):
        raw = _call_flexible(provider)
    else:
        raw = _ctx_first(ctx, ("quota_snapshots", "quota"))
    if raw is None:
        path = (_ctx_first(ctx, ("quota_snapshots_file", "quota_file"))
                or os.environ.get("MUSEHUB_QUOTA_SNAPSHOTS_FILE")
                or "/svcdata/quota-snapshots.json")
        raw = _read_json_file(path)
        if raw is None:
            return []
    if isinstance(raw, dict) and isinstance(raw.get("snapshots"), dict):
        snaps = raw["snapshots"]
    else:
        # provider 也可直接给 {wid: snapshot}
        snaps = raw
    if not isinstance(snaps, dict):
        return []
    workers = _workers_map(ctx)
    out = []
    for wid, snap in snaps.items():
        if not isinstance(snap, dict):
            continue
        label = _worker_label(workers, wid)
        parts = [label, str(wid)]
        if snap.get("weekly_pct") is not None:
            parts.append(f"周额度 {snap['weekly_pct']}%")
        if snap.get("extra_pct") is not None or snap.get("extra_left"):
            seg = "永 "
            if snap.get("extra_pct") is not None:
                seg += f"{snap['extra_pct']}% "
            if snap.get("extra_left"):
                seg += _fmt_extra_left(snap["extra_left"], snap.get("extra_left_yi"))
            parts.append(seg.strip())
        for key in ("reset_date", "error"):  # 套餐名不展示
            if snap.get(key):
                parts.append(str(snap[key]))
        out.append({"title": f"{label} 额度",
                    "body": " ".join(parts),
                    "ref": f"quota:{wid}",
                    "updated_at": snap.get("fetched_at")
                    or snap.get("last_ok_at"),
                    "extra": {"worker_id": str(wid)}})
    return out


def _generic_item_candidate(item):
    """领队精选/技师记忆等通用条目 -> 候选（字段名防御性兼容）。"""
    if isinstance(item, str):
        return {"title": item[:80], "body": item, "ref": "",
                "updated_at": None}
    if not isinstance(item, dict):
        return None
    for nest_key in ("memory", "item", "document", "record"):
        nested = item.get(nest_key)
        if isinstance(nested, dict):
            merged = dict(nested)
            for key in ("score", "relevance"):
                if item.get(key) is not None:
                    merged.setdefault(key, item[key])
            item = merged
            break
    body = ""
    for key in ("snippet", "content", "text", "summary", "body",
                "excerpt", "result", "detail"):
        value = item.get(key)
        if value:
            body = (value if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False))
            break
    ref = ""
    for key in ("path", "ref", "file", "uri", "url", "id", "key"):
        if item.get(key):
            ref = str(item[key])
            break
    title = ""
    for key in ("title", "name", "heading", "label"):
        if item.get(key):
            title = str(item[key])
            break
    if not title:
        title = ref or (body.splitlines()[0][:80] if body else "")
    updated = None
    for key in ("updated_at", "updated", "modified_at", "date",
                "time", "created_at", "at"):
        if item.get(key):
            updated = item[key]
            break
    score = item.get("score", item.get("relevance"))
    try:
        score = float(score) if score is not None else None
    except (TypeError, ValueError):
        score = None
    return {"title": title, "body": body, "ref": ref,
            "updated_at": updated, "tags": item.get("tags") or [],
            "given_score": score,
            "extra": {"id": item.get("id")} if item.get("id") else {}}


def _leader_candidates(ctx, query, limit):
    provider = _ctx_get(ctx, "leader_memory_provider")
    if callable(provider):
        raw = _call_flexible(provider, query, limit)
        # provider 吃了 query 视为已检索，不再本地过滤（语义召回）
        searched = True
        try:
            params = [p for p in inspect.signature(provider)
                      .parameters.values()
                      if p.kind in (p.POSITIONAL_ONLY,
                                    p.POSITIONAL_OR_KEYWORD,
                                    p.VAR_POSITIONAL)]
            searched = bool(params)
        except (TypeError, ValueError):
            pass
    else:
        raw = _ctx_get(ctx, "leader_memory")
        searched = False
    if raw is None:
        raise MemorySearchError(
            "leader_memory_provider not configured（领队精选未同步）")
    candidates = [c for c in (_generic_item_candidate(i)
                              for i in _as_list(
                                  raw, "results", "items", "hits",
                                  "memories", "entries", "data"))
                  if c]
    return candidates, searched


_LOCAL_BUILDERS = {
    "pins": lambda ctx, q, limit: (_pins_candidates(ctx), False),
    "works": lambda ctx, q, limit: (_works_candidates(ctx), False),
    "quota": lambda ctx, q, limit: (_quota_candidates(ctx), False),
    "leader": _leader_candidates,
}


# ---------- 技师记忆源：限流 / 超时 / 安全熔断 ----------
def _normalize_sources(sources, ctx, worker_ids):
    if sources is None:
        out = list(DEFAULT_SOURCES)
        if _ctx_get(ctx, "leader_memory_provider") is not None \
                or _ctx_get(ctx, "leader_memory") is not None:
            out.append("leader")
        if _ctx_first(ctx, ("quota_provider",
                            "quota_snapshots_provider",
                            "quota_snapshots")) is not None:
            out.append("quota")
        if worker_ids:
            out.append("worker_memory")
        return out, []
    if isinstance(sources, str):
        sources = [s for s in re.split(r"[,，\s]+", sources) if s]
    out, unknown = [], []
    for source in sources or []:
        key = str(source).strip().lower()
        key = _SOURCE_ALIASES.get(key, key)
        if key in SOURCE_LABELS:
            if key not in out:
                out.append(key)
        elif key and key not in unknown:
            unknown.append(key)
    return out, unknown


def _normalize_worker_ids(worker_ids):
    if worker_ids is None:
        return []
    if isinstance(worker_ids, str):
        worker_ids = [w for w in re.split(r"[,，\s]+", worker_ids) if w]
    out = []
    for wid in worker_ids or []:
        wid = str(wid).strip()
        if wid and wid not in out:
            out.append(wid)
    return out


def _worker_results_from_raw(raw, query, limit, wid):
    """注入函数返回 -> 结果列表；ok=False/error 抛 MemorySearchError。"""
    if isinstance(raw, dict) and (raw.get("ok") is False
                                  or raw.get("error")):
        message = str(raw.get("error") or raw.get("fallback_reason")
                      or raw.get("status") or "worker memory failed")
        raise MemorySearchError(_sanitize_error(message),
                                status=raw.get("status"))
    items = _as_list(raw, "results", "items", "hits", "memories",
                     "entries", "data")
    results = []
    for idx, item in enumerate(items[:limit]):
        cand = _generic_item_candidate(item)
        if not cand:
            continue
        # 技师侧已检索：不做本地过滤；无给定分数时按名次递减
        score = cand.get("given_score")
        if score is None:
            score = max(1.0, 10.0 - idx)
        extra = dict(cand.get("extra") or {})
        extra["worker_id"] = wid
        results.append(_result(cand.get("title"),
                               _snippet(cand.get("body"), query),
                               cand.get("ref"), score,
                               cand.get("updated_at"), **extra))
    return results


def _cached_provider_call(provider, wid, query, limit):
    """单飞+缓存包装 provider 调用；失败结果不缓存。"""
    key = (str(wid), str(query or "").strip().lower(), int(limit))
    while True:
        with _WORKER_CACHE_LOCK:
            hit = _WORKER_CACHE.get(key)
            if hit and time.monotonic() - hit[0] < _WORKER_CACHE_TTL_S:
                return hit[1]
            slot = _WORKER_INFLIGHT.get(key)
            if slot is None:
                slot = [threading.Event(), {}]
                _WORKER_INFLIGHT[key] = slot
                break
        slot[0].wait(timeout=180)
        if "raw" in slot[1]:
            return slot[1]["raw"]
        if "error" in slot[1]:
            raise slot[1]["error"]
        # 等待超时则自己重试成为执行者
    try:
        raw = provider(wid, query, limit)
        ok = not (isinstance(raw, dict) and raw.get("ok") is False)
        with _WORKER_CACHE_LOCK:
            if ok:
                now_m = time.monotonic()
                for old in [k for k, v in _WORKER_CACHE.items()
                            if now_m - v[0] >= _WORKER_CACHE_TTL_S]:
                    _WORKER_CACHE.pop(old, None)
                _WORKER_CACHE[key] = (now_m, raw)
                while len(_WORKER_CACHE) > 256:
                    oldest = min(_WORKER_CACHE,
                                 key=lambda k: _WORKER_CACHE[k][0])
                    _WORKER_CACHE.pop(oldest, None)
            slot[1]["raw"] = raw
        return raw
    except Exception as e:  # noqa: BLE001 - 原样抛给调用方降级
        slot[1]["error"] = e
        raise
    finally:
        with _WORKER_CACHE_LOCK:
            _WORKER_INFLIGHT.pop(key, None)
        slot[0].set()


def _search_worker_memory(ctx, query, worker_ids, limit,
                          concurrency, timeout_s, on_progress=None):
    """并发查技师记忆，返回 (groups, errors)。

    信号量限制同时在查的技师数；单技师执行超时只标记该技师
    （线程无法强杀，超时线程继续占信号量直至自然结束，其余
    排队者若因此迟迟无法开始会被标记 skipped 返回，不无限等）。
    安全验证类错误置熔断事件：还没开始的技师直接跳过并标注。
    """
    provider = _ctx_first(ctx, ("proto_memory_search",
                                "worker_memory_search",
                                "worker_memory_provider"))
    workers = _workers_map(ctx)
    groups = {}
    errors = {}
    for wid in worker_ids:
        groups[wid] = {"source": "worker_memory",
                       "label": f"{_worker_label(workers, wid)}记忆",
                       "worker_id": wid, "results": []}
    if not worker_ids:
        errors["worker_memory"] = "未选择技师（worker_ids 为空），未查询"
        return [{"source": "worker_memory", "label": "技师记忆",
                 "results": []}], errors
    if not callable(provider):
        errors["worker_memory"] = (
            "proto_memory_search not configured"
            "（技师记忆源未注入/协议开关未开）")
        return [groups[w] for w in worker_ids], errors

    concurrency = min(max(int(concurrency or 1), 1), 12)
    timeout_s = min(max(float(timeout_s or DEFAULT_WORKER_TIMEOUT_S),
                        0.05), 120.0)
    semaphore = threading.Semaphore(concurrency)
    stop_event = threading.Event()
    lock = threading.Lock()
    state = {}   # wid -> {status, started_at, results, error, security}
    for wid in worker_ids:
        state[wid] = {"status": "pending", "started_at": None}

    def resolve(wid, status, results=None, error=None, security=False):
        with lock:
            if state[wid]["status"] in ("done", "error", "timeout",
                                        "skipped"):
                return
            state[wid].update(status=status, results=results,
                              error=error, security=security)
            snapshot = dict(state[wid])
        if callable(on_progress):
            group = {"source": "worker_memory",
                     "label": groups[wid]["label"],
                     "worker_id": wid,
                     "results": snapshot.get("results") or []}
            try:
                on_progress(wid, group, snapshot.get("error"),
                            status)
            except Exception:  # noqa: BLE001 - 进度回调不拖垮搜索
                log.warning("memory progress callback failed",
                            exc_info=True)

    def run_one(wid):
        # 排队等信号量期间也响应熔断，不白占名额
        while not semaphore.acquire(timeout=0.02):
            if stop_event.is_set():
                resolve(wid, "skipped", error=(
                    "已熔断：其它技师触发安全验证，"
                    "其余技师记忆查询已停止"))
                return
            with lock:
                if state[wid]["status"] in ("timeout", "skipped"):
                    return
        try:
            if stop_event.is_set():
                resolve(wid, "skipped", error=(
                    "已熔断：其它技师触发安全验证，"
                    "其余技师记忆查询已停止"))
                return
            with lock:
                if state[wid]["status"] in ("timeout", "skipped"):
                    return
                state[wid]["status"] = "running"
                state[wid]["started_at"] = time.monotonic()
            try:
                raw = _cached_provider_call(provider, wid, query, limit)
                results = _worker_results_from_raw(raw, query, limit,
                                                   wid)
            except Exception as e:  # noqa: BLE001 - 单技师失败只降级自己
                message = _sanitize_error(
                    f"{type(e).__name__}: {e}"
                    if not isinstance(e, MemorySearchError) else str(e))
                security = is_security_error(message) or \
                    is_security_error(getattr(e, "status", ""))
                if security:
                    stop_event.set()
                    log.warning("memory_hub security stop worker=%s",
                                wid)
                resolve(wid, "error", error=message, security=security)
                return
            resolve(wid, "done", results=results)
        finally:
            semaphore.release()

    threads = []
    for wid in worker_ids:
        thread = threading.Thread(target=run_one, args=(wid,),
                                  name=f"memory-search-{wid}",
                                  daemon=True)
        thread.start()
        threads.append(thread)

    # 主线程等结果：执行超时标记 timeout；若在途全部超时/熔断
    # 且排队者无信号量可用超过一个超时周期，标记 skipped 返回。
    last_progress = time.monotonic()
    seen_resolved = 0
    while True:
        now = time.monotonic()
        with lock:
            snapshot = {w: dict(s) for w, s in state.items()}
        resolved = sum(1 for s in snapshot.values()
                       if s["status"] in ("done", "error", "timeout",
                                          "skipped"))
        if resolved > seen_resolved:
            seen_resolved = resolved
            last_progress = now
        if resolved >= len(worker_ids):
            break
        for wid, s in snapshot.items():
            if s["status"] == "running" and s["started_at"] \
                    and now - s["started_at"] > timeout_s:
                resolve(wid, "timeout", error=(
                    f"timeout after {timeout_s:g}s"
                    "（单技师记忆查询超时）"))
        running = [s for s in snapshot.values()
                   if s["status"] == "running"
                   and not (s["started_at"]
                            and now - s["started_at"] > timeout_s)]
        pending = [w for w, s in snapshot.items()
                   if s["status"] == "pending"]
        if pending and not running \
                and now - last_progress > timeout_s:
            for wid in pending:
                resolve(wid, "skipped", error=(
                    "skipped: 前序技师查询超时占用并发名额，"
                    "本次未查询"))
            break
        time.sleep(0.01)

    with lock:
        final = {w: dict(s) for w, s in state.items()}
    security_worker = next(
        (w for w in worker_ids if final[w].get("security")), None)
    for wid in worker_ids:
        s = final[wid]
        if s["status"] == "done":
            groups[wid]["results"] = s.get("results") or []
        else:
            error = s.get("error") or s["status"]
            if s["status"] == "skipped" and security_worker \
                    and "熔断" in error:
                error = (f"已熔断：技师 {security_worker} 触发安全验证，"
                         "其余技师记忆查询已停止")
            errors[f"worker_memory:{wid}"] = _sanitize_error(error)
    return [groups[w] for w in worker_ids], errors


def _env_number(name, default, cast):
    try:
        return cast(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


def search_all(query, sources=None, worker_ids=None, limit=20,
               ctx=None, concurrency=None, timeout_s=None,
               on_progress=None):
    """全队记忆联搜：聚合多源、按来源分组，单源失败只进 errors。

    query: 关键词（空串返回各源最近条目）。
    sources: None=默认本地源（+已注入的 leader/quota；
      worker_ids 非空时含 worker_memory）；或逗号字符串/列表，
      取值见 SOURCE_LABELS（别名 memory->worker_memory 等）。
    worker_ids: 要查记忆的技师 id 列表/逗号字符串；技师源
      必须显式给，不默认全队。
    limit: 每组条数上限（1..100）。
    ctx: 整合方注入的 provider dict（见模块 docstring）。
    concurrency/timeout_s: 技师源并发/单技师超时，缺省读
      ctx 或 env，默认 2 / 20 秒。
    """
    # 兼容 search_all(query, ctx_dict) 的误传
    if isinstance(sources, dict) and ctx is None:
        ctx, sources = sources, None
    ctx = ctx or {}
    query = str(query or "").strip()
    limit = min(max(int(limit or 20), 1), 100)
    worker_ids = _normalize_worker_ids(worker_ids)
    wanted, unknown = _normalize_sources(sources, ctx, worker_ids)
    if concurrency is None:
        concurrency = _ctx_first(
            ctx, ("worker_concurrency", "memory_worker_concurrency"))
    if concurrency is None:
        concurrency = _env_number(ENV_WORKER_CONCURRENCY,
                                  DEFAULT_WORKER_CONCURRENCY, int)
    if timeout_s is None:
        timeout_s = _ctx_first(
            ctx, ("worker_timeout_s", "proto_timeout_s",
                  "memory_worker_timeout_s"))
    if timeout_s is None:
        timeout_s = _env_number(ENV_WORKER_TIMEOUT,
                                DEFAULT_WORKER_TIMEOUT_S, float)

    groups, errors = [], {}
    for source in unknown:
        errors[source] = f"unknown source: {source}"
    for source in wanted:
        if source == "worker_memory":
            worker_groups, worker_errors = _search_worker_memory(
                ctx, query, worker_ids, limit, concurrency, timeout_s,
                on_progress=on_progress)
            groups.extend(worker_groups)
            errors.update(worker_errors)
            continue
        group = {"source": source, "label": SOURCE_LABELS[source],
                 "results": []}
        try:
            candidates, searched = _LOCAL_BUILDERS[source](
                ctx, query, limit)
            if searched:
                # provider 已按 query 检索：保留全部、按给定/本地分排序
                results = []
                for idx, cand in enumerate(candidates[:limit]):
                    score = cand.get("given_score")
                    if score is None:
                        score = _match_score(query, cand.get("title"),
                                             cand.get("body"),
                                             cand.get("ref"),
                                             cand.get("tags")) \
                            or max(1.0, 10.0 - idx)
                    results.append(_result(
                        cand.get("title"),
                        _snippet(cand.get("body"), query),
                        cand.get("ref"), score,
                        cand.get("updated_at"),
                        **(cand.get("extra") or {})))
                group["results"] = results
            else:
                group["results"] = _candidates_to_results(
                    candidates, query, limit)
        except Exception as e:  # noqa: BLE001 - 单源失败降级
            errors[source] = _sanitize_error(
                f"{type(e).__name__}: {e}")
            log.warning("memory_hub source=%s failed: %s",
                        source, errors[source])
        groups.append(group)
    return {"ok": True, "query": query, "sources": wanted,
            "worker_ids": worker_ids, "limit": limit,
            "groups": groups, "errors": errors,
            "total_results": sum(len(g["results"]) for g in groups)}


class MemoryHub:
    """绑定一份 ctx 的联搜/钉选门面（register_memory_admin 返回它）。"""

    def __init__(self, ctx=None):
        self.ctx = dict(ctx) if isinstance(ctx, dict) else (ctx or {})
        self.pin_store = _pin_store_from_ctx(self.ctx)

    def search_all(self, query, sources=None, worker_ids=None,
                   limit=20, **kwargs):
        return search_all(query, sources=sources,
                          worker_ids=worker_ids, limit=limit,
                          ctx=self.ctx, **kwargs)

    def list_pins(self):
        return self.pin_store.list_pins()

    def create_pin(self, **kwargs):
        return self.pin_store.create_pin(**kwargs)

    def update_pin(self, pin_id, **kwargs):
        return self.pin_store.update_pin(pin_id, **kwargs)

    def delete_pin(self, pin_id):
        return self.pin_store.delete_pin(pin_id)


# ------------------------------------------------------------------
# 协议记忆查询：复用 proto_sidecar 现取凭证模式
# ------------------------------------------------------------------
def _parse_memory_response(raw, limit):
    """memory.search 响应防御性解析 -> 归一化结果列表。

    兼容 list / {results|items|hits|memories|entries|data: [...]} /
    嵌套 data / 单条 dict / 字符串条目。响应带 error 或 ok=False
    时抛 MemorySearchError（消息已脱敏，安全验证词保留供熔断）。
    """
    if isinstance(raw, dict) and (raw.get("ok") is False
                                  or raw.get("error")):
        message = str(raw.get("error") or raw.get("message")
                      or raw.get("status") or "memory.search failed")
        raise MemorySearchError(_sanitize_error(message),
                                status=raw.get("status"))
    items = _as_list(raw, "results", "items", "hits", "memories",
                     "entries", "data")
    results = []
    for idx, item in enumerate(items[:limit]):
        cand = _generic_item_candidate(item)
        # {ok: true} 这类空响应归一化后无标题/正文/ref，跳过
        if not cand or not (cand.get("title") or cand.get("body")
                            or cand.get("ref")):
            continue
        score = cand.get("given_score")
        if score is None:
            score = max(1.0, 10.0 - idx)
        extra = dict(cand.get("extra") or {})
        results.append(_result(cand.get("title"),
                               _snippet(cand.get("body"), ""),
                               cand.get("ref"), score,
                               cand.get("updated_at"), **extra))
    return results


def proto_memory_search_factory(fetch_cookies, get_workers=None,
                                gateway_factory=None,
                                enabled_flag=None, **kwargs):
    """造一个 proto_memory_search(worker_id, query, limit) 函数。

    复用 proto_sidecar 的 _prepare（开关/import/代理归一化/现取
    Cookie）+ _ProxyEnv（代理凭据只进进程环境、用完恢复）+
    sanitize（错误脱敏），不复制大段逻辑。凭证现取现用：
    不落库、不进日志、不进返回值；Gateway 每次新建、用完即关；
    代理环境变量是进程全局的，调用在 proto_sidecar 的串行锁内
    进行（search_all 的信号量限流之上再串行，出口不串话）。

    fetch_cookies: 协调者注入，签名同 proto_sidecar 约定
      fetch_cookies(worker_id) -> Cookie 头字符串，在
      BrowserManager 串行锁内现取、取完关浏览器。
    get_workers: () -> {wid: {"label", "proxy"}}，取该技师代理；
      技师不在表里（表非空时）直接报错不取 Cookie。
    gateway_factory: 测试注入点（类或 cookies->Gateway 的
      callable），生产传 None 惰性 import muse_cli.gateway。
    enabled_flag: None=读 env PMO_PROTO_SIDECAR（部署侧 MUSEHUB_PROTO_SIDECAR 经桥接等价）（正式默认开）；
      bool 显式覆盖；callable 则每次调用求值。关时返回
      {"ok": False, "status": "disabled", ...}，不取 Cookie、
      不 import muse_cli。别名参数 enabled= 同义。

    返回函数成功时返回结果列表 [{title,snippet,path,ref,score,
    updated_at}]；失败返回 {"ok": False, "status", "error"}
    （已脱敏），search_all 据此降级/熔断，绝不抛异常。
    """
    if enabled_flag is None and "enabled" in kwargs:
        enabled_flag = kwargs.pop("enabled")
    if kwargs:
        raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")

    def _resolve(worker_id):
        """(ps, proxy, flag, error_dict)"""
        try:
            import proto_sidecar as ps
        except Exception as e:  # noqa: BLE001
            return None, None, None, {
                "ok": False, "status": "import_missing",
                "error": _sanitize_error(
                    f"proto_sidecar unavailable: {e}")}
        proxy = None
        if callable(get_workers):
            try:
                workers = get_workers() or {}
            except Exception as e:  # noqa: BLE001
                return ps, None, None, {
                    "ok": False, "status": "workers_unavailable",
                    "error": ps.sanitize(
                        f"get_workers failed: "
                        f"{type(e).__name__}: {e}")}
            cfg = None
            if isinstance(workers, dict):
                cfg = workers.get(worker_id)
                if cfg is None and workers and worker_id != "leader":
                    return ps, None, None, {
                        "ok": False, "status": "unknown_worker",
                        "error": f"unknown worker: {worker_id}"}
            elif isinstance(workers, (list, tuple)):
                cfg = next((c for c in workers if isinstance(c, dict)
                            and str(c.get("id")) == worker_id), None)
                if cfg is None and workers and worker_id != "leader":
                    return ps, None, None, {
                        "ok": False, "status": "unknown_worker",
                        "error": f"unknown worker: {worker_id}"}
            proxy = __import__("global_proxy").effective_proxy(
                cfg if isinstance(cfg, dict) else {})
        flag = enabled_flag() if callable(enabled_flag) else enabled_flag
        return ps, proxy, flag, None

    def proto_memory_search(worker_id, query, limit=20):
        worker_id = str(worker_id)
        limit = min(max(int(limit or 20), 1), 100)
        t0 = time.monotonic()
        ps, proxy, flag, err = _resolve(worker_id)
        if err is not None:
            return err
        with ps.gateway_session(
                worker_id, fetch_cookies=fetch_cookies, proxy=proxy,
                enabled=flag, gateway_factory=gateway_factory) as sess:
            if sess.err is not None:
                err = sess.err
                log.info("memory_hub proto worker=%s status=%s",
                         worker_id, err.get("status"))
                return {"ok": False, "status": err.get("status"),
                        "error": err.get("fallback_reason")
                        or err.get("status")}
            gw = sess.gw
            secrets_list = sess.secrets
            try:
                raw = gw.call_json(
                    "memory.search",
                    body={"query": str(query or ""),
                          "limit": limit}, timeout=30)
                results = _parse_memory_response(raw, limit)
                log.info("memory_hub proto worker=%s results=%d "
                         "elapsed=%.3fs reused=%s", worker_id,
                         len(results), time.monotonic() - t0,
                         sess.reused)
                return results
            except MemorySearchError as e:
                sess.invalidate()
                return {"ok": False,
                        "status": e.status or "memory_search_failed",
                        "error": ps.sanitize(str(e), secrets_list)}
            except Exception as e:  # noqa: BLE001 - 降级不抛
                sess.invalidate()
                return {"ok": False, "status": "memory_search_failed",
                        "error": ps.sanitize(
                            f"memory_search_failed: "
                            f"{type(e).__name__}: {e}", secrets_list)}

    def prewarm(worker_id):
        worker_id = str(worker_id)
        ps, proxy, flag, err = _resolve(worker_id)
        if err is not None:
            return {"ok": False, "error": err.get("error")}
        if gateway_factory is not None:
            return {"ok": True, "reused": False, "elapsed_s": 0}
        return ps.prewarm_gateway(
            worker_id, fetch_cookies=fetch_cookies, proxy=proxy,
            enabled=flag)

    proto_memory_search.prewarm = prewarm
    return proto_memory_search


# ------------------------------------------------------------------
# 后台页面 + 路由
# ------------------------------------------------------------------
_MEMORY_BODY = """
<style>
.mem-row{display:flex;gap:10px 8px;flex-wrap:wrap;align-items:end}
.mem-row label{flex:1 1 220px;margin:0;font-size:13px;color:var(--muted)}
.mem-row label:has(>input[type=number]){flex:0 1 120px}
.mem-row input[type=text],.mem-row input[type=number]{width:100%;margin:0}
.mem-row button{flex:0 0 auto;height:44px}
.mem-row label:has(>#pinTags),.mem-row label:has(>#pinSource){flex:1 1 130px}
.mem-checks{display:flex;gap:6px 16px;flex-wrap:wrap;align-items:center;margin:10px 0}
.mem-checks label{font-size:13.5px;display:flex;gap:5px;align-items:center}
.mem-checks input{width:20px;height:20px;margin:0;flex:0 0 auto}
textarea{margin:0}
.mem-group{border-top:1px solid var(--border);padding:8px 0}
.mem-group h3{margin:0 0 5px;font-size:14px}
.mem-hit{padding:6px 0;border-bottom:1px dashed var(--border)}
.mem-hit .t{font-weight:600}
.mem-hit .meta{color:var(--muted);font-size:12px;word-break:break-all}
.mem-pin{padding:7px 0;border-bottom:1px dashed var(--border)}
.mem-pin .tags{color:var(--muted);font-size:12px}
.mem-pin button{padding:0 14px;min-height:44px;margin-left:6px;vertical-align:middle}
.mem-advanced{margin:10px 0 2px;border-top:1px solid var(--border);padding-top:8px}
.mem-advanced summary{cursor:pointer;font-size:13px;color:var(--muted);
min-height:44px;display:flex;align-items:center}
.mem-tag{display:inline-block;background:#eef0ff;color:#4a4fd8;
border-radius:999px;padding:1px 9px;font-size:12px;margin-right:6px}
.mem-rel{color:var(--muted);font-size:12px;margin-left:6px}
.mem-hit mark{background:#fff0a6;color:inherit;padding:0 1px;border-radius:3px}
.mem-group-head{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.mem-group-head h3{flex:1;min-width:120px}
.mem-group-head button{min-height:40px;padding:0 12px}
.mem-foot{border-top:1px solid var(--border);padding-top:8px;margin-top:8px;
color:var(--muted);font-size:13px}
.mem-member-pills{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0}
.mem-member-pills label{display:flex;gap:5px;align-items:center;margin:0;
border:1px solid var(--border);border-radius:999px;padding:6px 12px;
font-size:13px;color:var(--text);cursor:pointer;min-height:40px}
.mem-member-pills input{width:18px;height:18px;margin:0}
@media (min-width:1024px){.mem-pin-advanced{grid-column:1/-1}}
</style>
<div class="card"><h2>全军团语义联搜</h2>
<p class="sub">全军团成员记忆语义联搜：并发真搜、单飞缓存，
本地源秒回先显，失败只降级该成员。</p>
<div class="mem-row">
<label>关键词<input type="text" id="memQ" size="34"
placeholder="如：项目名 / 分镜 / 额度"></label>
<label>每组条数<input type="number" id="memLimit" value="20"
min="1" max="100"></label>
<button class="primary" id="memSearchBtn" type="button">搜索</button>
</div>
<div class="sub">成员选择（默认全军团）：</div>
<div class="mem-member-pills" id="memWorkers"><span class="sub">加载中…</span></div>
<details class="mem-advanced"><summary>高级选项（本地聚合源 / 项目钉选）</summary>
<div class="mem-checks" id="memSources">
<label><input type="checkbox" value="pins">项目钉选</label>
<label><input type="checkbox" value="works">作品索引</label>
<label><input type="checkbox" value="leader">领队精选记忆</label>
<label><input type="checkbox" value="quota">额度快照</label>
<label><input type="checkbox" value="worker_memory" checked
id="memWorkerSource">技师记忆（全队语义）</label>
</div>
</details>
<div class="result hidden" id="memSearchResult"></div>
<div id="memResults"></div>
<div class="mem-foot hidden" id="memFoot"></div>
</div>

<details class="mem-advanced mem-pin-advanced"><summary>高级区：项目钉选</summary>
<div class="card"><h2>项目钉选</h2>
<p class="sub">把项目要点钉在这里，联搜时优先命中。不要钉任何
密钥/口令（写入时会自动打码）。</p>
<label>标题<input id="pinTitle" placeholder="如：项目名 · 交付口径"></label>
<label>内容<textarea id="pinContent" rows="4"
placeholder="要点、口径、链接说明…"></textarea></label>
<div class="mem-row">
<label>标签（逗号分隔）<input type="text" id="pinTags" size="26"
placeholder="电影,交付"></label>
<label>来源<input type="text" id="pinSource" size="18"
placeholder="admin"></label>
<button class="primary" id="pinSaveBtn" type="button">新增钉选</button>
<button id="pinCancelBtn" type="button" class="hidden">取消编辑</button>
</div>
<div class="result hidden" id="pinResult"></div>
<div id="pinList"><p class="sub">加载中…</p></div>
</div>
</details>
"""

_MEMORY_JS = r"""
let editingPinId = null;
function showMemResult(id, ok, text){
  const el = $(id); el.textContent = text;
  el.className = 'result ' + (ok ? 'ok' : 'bad');
}
function checkedValues(boxId){
  return Array.from(document.querySelectorAll(
    boxId + ' input[type=checkbox]:checked')).map(el => el.value);
}
async function loadPins(){
  const data = await api('/admin/api/memory/pins');
  const workers = data.workers || [];
  $('#memWorkers').innerHTML = workers.length ? workers.map(w =>
    '<label><input type="checkbox" checked value="' + esc(w.id) + '">' +
    esc(w.label) + '</label>').join('')
    : '<span class="sub">没有技师名单。</span>';
  document.querySelectorAll('#memWorkers input').forEach(el =>
    el.addEventListener('change', () => {
      if(el.checked) $('#memWorkerSource').checked = true;
    }));
  // 打开弹窗即后台预热全队热池, 搜时直接并发真查
  api('/admin/api/memory/prewarm', {method:'POST',
    body: JSON.stringify({workers: workers.map(w => w.id)})})
    .catch(() => {});
  const pins = data.pins || [];
  $('#pinList').innerHTML = pins.length ? pins.map(p =>
    '<div class="mem-pin"><strong>' + esc(p.title) + '</strong>' +
    '<button type="button" data-edit="' + esc(p.id) + '">编辑</button>' +
    '<button type="button" data-del="' + esc(p.id) + '">删除</button>' +
    '<div>' + esc(p.content || '') + '</div>' +
    '<div class="tags">' +
    (p.tags && p.tags.length ? '标签 ' + esc(p.tags.join('、')) + ' · ' : '') +
    '来源 ' + esc(p.source || 'admin') +
    (p.updated_at ? ' · 更新 ' + esc(fmtLocalTime(p.updated_at)) : '') +
    '</div></div>').join('')
    : '<p class="sub">还没有钉选。</p>';
  document.querySelectorAll('[data-edit]').forEach(btn =>
    btn.addEventListener('click', () => {
      const p = pins.find(x => x.id === btn.dataset.edit);
      if(!p) return;
      editingPinId = p.id;
      $('#pinTitle').value = p.title || '';
      $('#pinContent').value = p.content || '';
      $('#pinTags').value = (p.tags || []).join(',');
      $('#pinSource').value = p.source || '';
      $('#pinSaveBtn').textContent = '保存修改';
      $('#pinCancelBtn').classList.remove('hidden');
      $('#pinTitle').focus();
    }));
  document.querySelectorAll('[data-del]').forEach(btn =>
    btn.addEventListener('click', async () => {
      if(!confirm('删除这条钉选？')) return;
      try{
        await api('/admin/api/memory/pins/' +
          encodeURIComponent(btn.dataset.del), {method:'DELETE'});
        if(editingPinId === btn.dataset.del) resetPinForm();
        showMemResult('#pinResult', true, '已删除。');
        loadPins();
      }catch(e){ showMemResult('#pinResult', false, e.message); }
    }));
}
function resetPinForm(){
  editingPinId = null;
  $('#pinTitle').value = ''; $('#pinContent').value = '';
  $('#pinTags').value = ''; $('#pinSource').value = '';
  $('#pinSaveBtn').textContent = '新增钉选';
  $('#pinCancelBtn').classList.add('hidden');
}
$('#pinCancelBtn').addEventListener('click', resetPinForm);
$('#pinSaveBtn').addEventListener('click', async () => {
  const body = {title: $('#pinTitle').value.trim(),
    content: $('#pinContent').value,
    tags: $('#pinTags').value.split(/[,，]/).map(s => s.trim())
      .filter(Boolean),
    source: $('#pinSource').value.trim()};
  try{
    if(editingPinId){
      await api('/admin/api/memory/pins/' +
        encodeURIComponent(editingPinId),
        {method:'PUT', body: JSON.stringify(body)});
      showMemResult('#pinResult', true, '已保存修改。');
    }else{
      await api('/admin/api/memory/pins',
        {method:'POST', body: JSON.stringify(body)});
      showMemResult('#pinResult', true, '已新增钉选。');
    }
    resetPinForm(); loadPins();
  }catch(e){ showMemResult('#pinResult', false, e.message); }
});
function memHighlight(text, q){
  let out = esc(text || '');
  String(q || '').split(/\s+/).filter(t => t.length >= 2).forEach(t => {
    const et = esc(t).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    out = out.replace(new RegExp(et, 'gi'), m => '<mark>' + m + '</mark>');
  });
  return out;
}
function memGroupsHtml(data, q){
  const errors = (data && data.errors) || {};
  const errHtml = Object.entries(errors).map(([k, v]) =>
    '<div class="result bad">' + esc(k) + '：' + esc(v) + '</div>').join('');
  const groupsHtml = ((data && data.groups) || []).map(g => {
    const isWorker = g.source === 'worker_memory' && g.worker_id;
    const head = '<div class="mem-group-head"><h3>' + esc(g.label) +
      '（命中 ' + (g.results || []).length + '）</h3>' +
      (isWorker ?
        '<button type="button" data-maintain="reindex:' +
          esc(g.worker_id) + '">重索引</button>' +
        '<button type="button" data-maintain="consolidate:' +
          esc(g.worker_id) + '">整理压缩记忆</button>' : '') + '</div>';
    return '<div class="mem-group">' + head +
    ((g.results || []).length ? g.results.map(r => {
      const rel = (r.score == null || isNaN(Number(r.score))) ? '' :
        '<span class="mem-rel">相关度 ' +
        (Number(r.score) <= 1 ? Math.round(Number(r.score) * 100) + '%'
          : esc(r.score)) + '</span>';
      return '<div class="mem-hit"><span class="mem-tag">' +
      esc(isWorker ? 'memory' : (g.label || '本地')) +
      '</span><span class="t">' + memHighlight(r.title, q) + '</span>' +
      rel + '<div>' + memHighlight(r.snippet || '', q) + '</div>' +
      '<div class="meta">' + esc(r.ref || r.path || '') +
      (r.updated_at ? ' · ' + esc(fmtLocalTime(r.updated_at)) : '') +
      '</div></div>'; }).join('')
      : '<p class="sub">无命中。</p>') + '</div>'; }).join('');
  return errHtml + groupsHtml;
}
function bindMaintain(){
  document.querySelectorAll('[data-maintain]').forEach(btn =>
    btn.addEventListener('click', async () => {
      const [action, wid] = btn.dataset.maintain.split(':');
      const name = action === 'reindex' ? '重索引' : '整理压缩记忆';
      if(action === 'consolidate' &&
         !confirm('对该成员执行整理压缩记忆？')) return;
      btn.disabled = true; const old = btn.textContent;
      btn.textContent = name + '中…';
      try{
        const d = await api('/admin/api/memory/maintain',
          {method:'POST', timeout_ms:120000,
           body: JSON.stringify({action: action, worker_id: wid})});
        showMemResult('#memSearchResult', !!d.ok,
          (d.label || wid) + ' ' + name +
          (d.ok ? '完成。' : '失败：' + (d.error || '')));
      }catch(e){ showMemResult('#memSearchResult', false, e.message); }
      btn.disabled = false; btn.textContent = old;
    }));
}
async function runSearch(){
  // owner 2026-12-16 21:57: 本地源秒回先显, 技师语义后台
  // 并发补齐 (后端单飞缓存), 前端超时放宽到 180 秒并重试一次,
  // 不再整单撞 20 秒超时颗粒无收。
  const q = $('#memQ').value.trim();
  const sources = checkedValues('#memSources');
  const workers = checkedValues('#memWorkers');
  const localSources = sources.filter(x => x !== 'worker_memory');
  const wantWorker = sources.includes('worker_memory');
  if(wantWorker && !workers.length){
    showMemResult('#memSearchResult', false,
      '勾了技师记忆但没选技师：展开高级选项选技师。');
    return;
  }
  const limit = $('#memLimit').value || '20';
  $('#memSearchBtn').disabled = true;
  const t0 = Date.now();
  let localHtml = '', localTotal = 0, localErr = 0;
  try{
    if(localSources.length){
      showMemResult('#memSearchResult', true, '本地源联搜中…');
      const params = new URLSearchParams({q: q,
        sources: localSources.join(','), workers: '', limit: limit});
      const data = await api('/admin/api/memory/search?' + params,
        {timeout_ms: 30000});
      localHtml = memGroupsHtml(data, q);
      localTotal = data.total_results ?? 0;
      localErr = Object.keys(data.errors || {}).length;
      $('#memResults').innerHTML = localHtml +
        (wantWorker ? '<p class="sub">全队语义查询中（' +
          workers.length + ' 人并发，后台补齐）…</p>' : '');
      showMemResult('#memSearchResult', true,
        '本地源共 ' + localTotal + ' 条（' +
        ((Date.now() - t0) / 1000).toFixed(1) + ' 秒）' +
        (wantWorker ? '，全队语义查询中…' : '。'));
    }
    if(wantWorker){
      // 流式任务: 逐人出结果逐人渲染, 不再整单等/超时重试
      const created = await api('/admin/api/memory/search-jobs',
        {method:'POST', timeout_ms: 30000,
         body: JSON.stringify({q: q, workers: workers,
           limit: Number(limit)})});
      const labels = created.labels || {};
      let job = null;
      while(true){
        job = await api('/admin/api/memory/search-jobs/' +
          created.job_id, {timeout_ms: 30000});
        const groups = workers.filter(w => job.done[w])
          .map(w => job.done[w].group);
        const pending = workers.filter(w => !job.done[w])
          .map(w => labels[w] || w);
        $('#memResults').innerHTML = localHtml +
          memGroupsHtml({groups: groups, errors: {}}, q) +
          (pending.length ? '<p class="sub">已出 ' +
            job.done_count + '/' + job.total + ' 人 · ' +
            job.elapsed_s + ' 秒，等待：' +
            esc(pending.join('、')) + '…</p>' : '');
        bindMaintain();
        showMemResult('#memSearchResult', true,
          '全队语义已出 ' + job.done_count + '/' + job.total +
          ' 人 · ' + job.elapsed_s + ' 秒…');
        if(job.finished) break;
        await new Promise(r => setTimeout(r, 400));
      }
      const errN = localErr + Object.keys(job.errors || {}).length;
      const foot = $('#memFoot');
      foot.classList.remove('hidden');
      foot.textContent = '已检索 ' + workers.length + ' 位成员 · 共 ' +
        (localTotal + (job.total_results ?? 0)) + ' 条 · ' +
        ((Date.now() - t0) / 1000).toFixed(1) + ' 秒';
      showMemResult('#memSearchResult', true,
        '共 ' + (localTotal + (job.total_results ?? 0)) + ' 条（' +
        ((Date.now() - t0) / 1000).toFixed(1) + ' 秒）' +
        (errN ? '，' + errN + ' 人降级（见下）' : '') + '。');
      if(errN){
        $('#memResults').innerHTML += Object.entries(job.errors)
          .map(([k, v]) => '<div class="result bad">' + esc(k) +
            '：' + esc(v) + '</div>').join('');
      }
    }
  }catch(e){
    if(localHtml){
      $('#memResults').innerHTML = localHtml +
        '<div class="result bad">全队语义失败：' + esc(e.message) +
        '（本地结果在上）</div>';
      showMemResult('#memSearchResult', false,
        '本地源已出，全队语义失败：' + e.message);
    }else{
      showMemResult('#memSearchResult', false, e.message);
    }
  }finally{
    $('#memSearchBtn').disabled = false;
  }
}
$('#memSearchBtn').addEventListener('click', runSearch);
$('#memQ').addEventListener('keydown', e => {
  if(e.key === 'Enter') runSearch();
});
loadPins().catch(e => showMemResult('#pinResult', false, e.message));
"""


def _fallback_shell(active, title, body_html, script_js=""):
    """ctx 没给 render_shell 且 admin_shell 不可 import 时的最小壳。"""
    common = r"""
const $ = s => document.querySelector(s);
let SESSION = localStorage.getItem('musehub-admin-session') || '';
if(!SESSION){ location.replace('/'); }
function esc(s){ return String(s ?? '').replace(/[&<>\"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function api(path, opts){
  const res = await fetch(path, Object.assign({headers:{
    'Authorization':'Bearer ' + SESSION,
    'Content-Type':'application/json'}}, opts || {}));
  if(res.status === 401){
    localStorage.removeItem('musehub-admin-session');
    location.replace('/'); throw new Error('unauthorized');
  }
  let data = {}; try{ data = await res.json(); }catch(e){}
  if(!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
  return data;
}
"""
    from favicon_data import FAVICON_LINK as _fav
    from pwa import DESKTOP_VIEWPORT as _vp
    return ("<!doctype html>\n<html lang=\"zh-CN\"><head>"
            "<meta charset=\"utf-8\">"
            + _vp
            + f"<title>musehub · {html.escape(title)}</title>{_fav}</head><body>"
            + body_html
            + f"<script>{common}\n{script_js}</script></body></html>")


def register_memory_admin(app, ctx):
    """把记忆分区路由挂到 FastAPI app 上，返回 MemoryHub。

    ctx 见模块 docstring：check_session 必填（失败抛 401，或
    返回 False）；render_shell/get_workers 可选；其余 provider
    可选。页面壳无数据（与 admin_shell 同一模式），全部 API
    先 check_session。注意 admin_shell 的 GET /admin/memory
    占位页须让位（先挂本模块或移除占位路由）。
    """
    from fastapi import Header, HTTPException, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    ctx = ctx or {}
    check_session = _ctx_get(ctx, "check_session")
    if not callable(check_session):
        raise ValueError("memory_hub ctx requires check_session")
    render_shell = _ctx_get(ctx, "render_shell")
    if render_shell is None:
        try:
            from admin_shell import render_shell as _rs
            render_shell = _rs
        except Exception:  # noqa: BLE001
            render_shell = _fallback_shell
    hub = MemoryHub(ctx)

    def require_session(authorization):
        if check_session(authorization) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    def workers_meta():
        workers = _workers_map(ctx)
        out = [{"id": wid, "label": _worker_label(workers, wid)}
               for wid in workers]
        # 默认全队语义含领队 (owner 2026-12-16 21:57)
        if not any(w["id"] == "leader" for w in out):
            out.insert(0, {"id": "leader", "label": "领队"})
        return out

    def sources_meta():
        return [{"source": key, "label": label,
                 "default": key in DEFAULT_SOURCES}
                for key, label in SOURCE_LABELS.items()]

    # ---------- 页面（壳无数据） ----------
    @app.get("/admin/memory", include_in_schema=False)
    def memory_page():
        return HTMLResponse(render_shell(
            "memory", "记忆", _MEMORY_BODY, _MEMORY_JS))

    # ---------- 联搜 API ----------
    @app.get("/admin/api/memory/search")
    def memory_search_api(q: str = "", query: str = "",
                          sources: str = "", source: str = "",
                          workers: str = "", worker_ids: str = "",
                          limit: int = 20,
                          authorization: str | None = Header(
                              default=None)):
        require_session(authorization)
        result = hub.search_all(
            q or query,
            sources=(sources or source) or None,
            worker_ids=(workers or worker_ids) or None,
            limit=limit)
        result["workers"] = workers_meta()
        result["sources_meta"] = sources_meta()
        return result

    # ---------- 流式搜索任务: 逐人出结果, 前端轮询进度 ----------
    _jobs = {}
    _jobs_lock = threading.Lock()
    _prewarm_state = {"running": False, "done_at": 0.0}

    @app.post("/admin/api/memory/search-jobs")
    async def memory_search_job_create(
            request: Request,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        body = await _pin_body(request)
        query = str(body.get("q") or body.get("query") or "")
        workers = _normalize_worker_ids(
            body.get("workers") or body.get("worker_ids"))
        limit = min(max(int(body.get("limit") or 20), 1), 100)
        job_id = uuid.uuid4().hex[:16]
        labels = {w["id"]: w["label"] for w in workers_meta()}
        job = {"id": job_id, "query": query, "workers": workers,
               "labels": labels, "done": {}, "errors": {},
               "started_at": time.monotonic(), "finished": False,
               "total_results": 0}
        with _jobs_lock:
            # 清理 10 分钟前任务
            now = time.monotonic()
            for old in [k for k, v in _jobs.items()
                        if now - v["started_at"] > 600]:
                _jobs.pop(old, None)
            _jobs[job_id] = job

        def on_progress(wid, group, error, status):
            with _jobs_lock:
                job["done"][wid] = {
                    "group": group, "error": error,
                    "status": status,
                    "elapsed_s": round(
                        time.monotonic() - job["started_at"], 2)}
                if error:
                    job["errors"][f"worker_memory:{wid}"] = error
                job["total_results"] = sum(
                    len(v["group"].get("results") or [])
                    for v in job["done"].values())

        def run_job():
            try:
                hub.search_all(
                    query, sources=["worker_memory"],
                    worker_ids=workers, limit=limit,
                    on_progress=on_progress)
            except Exception as e:  # noqa: BLE001
                with _jobs_lock:
                    job["errors"]["worker_memory"] = _sanitize_error(e)
            finally:
                with _jobs_lock:
                    job["finished"] = True
                    job["elapsed_s"] = round(
                        time.monotonic() - job["started_at"], 2)

        threading.Thread(target=run_job, daemon=True,
                         name=f"memory-job-{job_id}").start()
        return {"ok": True, "job_id": job_id,
                "workers": workers, "labels": labels}

    @app.get("/admin/api/memory/search-jobs/{job_id}")
    def memory_search_job_get(
            job_id: str,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404,
                                    detail="job not found")
            done = copy.deepcopy(job["done"])
            return {"ok": True, "job_id": job_id,
                    "finished": job["finished"],
                    "workers": job["workers"],
                    "labels": job["labels"],
                    "done": done, "errors": dict(job["errors"]),
                    "done_count": len(done),
                    "total": len(job["workers"]),
                    "total_results": job["total_results"],
                    "elapsed_s": round(
                        time.monotonic() - job["started_at"], 2)}

    @app.post("/admin/api/memory/prewarm")
    async def memory_prewarm_api(
            request: Request,
            authorization: str | None = Header(default=None)):
        """打开记忆弹窗即后台预热全队热池 (单飞, 5 分钟内不重复)。"""
        require_session(authorization)
        body = await _pin_body(request)
        workers = _normalize_worker_ids(body.get("workers")) or [
            w["id"] for w in workers_meta()]
        provider = _ctx_first(ctx, ("proto_memory_search",))
        prewarm = getattr(provider, "prewarm", None)
        if not callable(prewarm):
            return {"ok": False, "error": "prewarm not configured"}
        with _jobs_lock:
            if _prewarm_state["running"] or                     time.monotonic() - _prewarm_state["done_at"] < 240:
                return {"ok": True, "skipped": True}
            _prewarm_state["running"] = True

        def run_prewarm():
            threads = [threading.Thread(
                target=lambda w=wid: prewarm(w), daemon=True)
                for wid in workers]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)
            with _jobs_lock:
                _prewarm_state["running"] = False
                _prewarm_state["done_at"] = time.monotonic()
            log.info("memory_hub prewarm done workers=%d",
                     len(workers))

        threading.Thread(target=run_prewarm, daemon=True,
                         name="memory-prewarm").start()
        return {"ok": True, "workers": workers}

    # ---------- 钉选 API ----------
    @app.get("/admin/api/memory/pins")
    def memory_pins_list_api(
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        try:
            pins = hub.list_pins()
        except PinStoreError as e:
            raise HTTPException(status_code=500,
                                detail=_sanitize_error(e)) from e
        return {"ok": True, "pins": pins, "workers": workers_meta(),
                "sources": sources_meta()}

    async def _pin_body(request):
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400,
                                detail="请求体必须是 JSON 对象")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400,
                                detail="请求体必须是 JSON 对象")
        return body

    @app.post("/admin/api/memory/pins")
    async def memory_pins_create_api(
            request: Request,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        body = await _pin_body(request)
        try:
            pin = hub.create_pin(
                title=body.get("title"), content=body.get("content", ""),
                tags=body.get("tags"), source=body.get("source"),
                pin_id=body.get("id"))
        except PinConflict as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except PinStoreError as e:
            raise HTTPException(status_code=500,
                                detail=_sanitize_error(e)) from e
        return JSONResponse({"ok": True, "pin": pin}, status_code=201)

    @app.put("/admin/api/memory/pins/{pin_id}")
    async def memory_pins_update_api(
            pin_id: str, request: Request,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        body = await _pin_body(request)
        try:
            pin = hub.update_pin(
                pin_id,
                title=body.get("title") if "title" in body else None,
                content=(body.get("content")
                         if "content" in body else None),
                tags=body.get("tags") if "tags" in body else None,
                source=body.get("source") if "source" in body else None)
        except PinNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except PinStoreError as e:
            raise HTTPException(status_code=500,
                                detail=_sanitize_error(e)) from e
        return {"ok": True, "pin": pin}

    @app.delete("/admin/api/memory/pins/{pin_id}")
    def memory_pins_delete_api(
            pin_id: str,
            authorization: str | None = Header(default=None)):
        require_session(authorization)
        try:
            removed = hub.delete_pin(pin_id)
        except PinStoreError as e:
            raise HTTPException(status_code=500,
                                detail=_sanitize_error(e)) from e
        if removed is None:
            raise HTTPException(status_code=404,
                                detail=f"pin not found: {pin_id}")
        return {"ok": True, "deleted": pin_id, "pin": removed}

    return hub
