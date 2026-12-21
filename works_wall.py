#!/usr/bin/env python3
"""musehub 作品墙（二期工作流 B）: 服务器交付目录索引 + 后台预览页。

只新增本模块，不改现有文件。协调者整合时在 admin.py 的
register_admin 里与 admin_shell 并列挂载:

    from works_wall import register_works_admin
    register_works_admin(app, {
        "check_session": _check_admin_session,   # 必填, 失败抛 401
        "render_shell": render_shell,            # admin_shell.render_shell
        "deliveries_dir": DELIVERIES_DIR,        # 容器内 /deliveries
        "get_workers": get_workers,              # 可选, {wid: {"label": ...}}
    })

注意路由冲突: admin_shell 一期占位页也注册了 GET /admin/works,
FastAPI 先注册先匹配。整合时须二选一: 删掉/停用占位路由, 或保证
本模块先于 admin_shell 注册。否则作品墙页面永远被占位页挡住
(API 路径不冲突, 只有页面冲突)。

数据与降级:
- 持久索引 JSON: env MUSEHUB_WORKS_INDEX_FILE, 默认 /svcdata/works-index.json。
  增量扫描 DELIVERIES_DIR/<label>/ (跳过 .chunks 等隐藏目录/文件、
  不跟随符号链接目录、符号链接逃逸的文件不入索引), 按
  rel_path+size+mtime 判断增/删/改, 只 stat 不读文件内容,
  大文件不整读内存。无变化时不重写索引文件。
- 页面打开时前端调列表 API, 服务端节流增量刷新 (默认 30 秒内不重扫,
  env MUSEHUB_WORKS_RESCAN_INTERVAL); POST reindex 手动强制重扫。
- 文件名可推断 task_code；association_source 为 filename/none。
- 缩略图: Pillow 生成并缓存到 env MUSEHUB_WORKS_THUMB_DIR
  (默认 /svcdata/works-thumbs, 按 id+mtime+size 命名)。容器镜像
  暂无 Pillow 时优雅降级: 返回占位 SVG (200, 带
  X-Works-Thumb 头说明原因), 非图片/坏图同样占位, 不报错。
  协调者给 Dockerfile 加 Pillow 后自动生效, 无需改本模块。

媒体票据 (<video>/<audio>/<img> 不能带 Bearer 头):
- POST /admin/api/works/{id}/ticket (check_session 后) 发短期
  HMAC 签名票据, 绑定 id+过期时间, 默认 10 分钟
  (env MUSEHUB_WORKS_TICKET_TTL 秒)。密钥 env MUSEHUB_WORKS_TICKET_SECRET,
  未设则随机生成存索引同目录 works-ticket-secret.txt (默认即
  /svcdata/works-ticket-secret.txt, 0600; 路径可由 env
  MUSEHUB_WORKS_TICKET_SECRET_FILE 改)。
- GET .../stream?ticket= / .../download?ticket= 验票后 FileResponse
  (支持 Range、正确 Content-Type、inline/attachment)。
  列表 API 顺带给每条附 ticket 与 stream/download/thumb URL
  (列表本身已鉴权, 票据短期且绑定单文件), 页面可直接用;
  过期后页面点「刷新」或重新 POST ticket 续票。
- 路径穿越防护: 只按 id 查索引取 rel_path, realpath 后校验在
  deliveries_dir 内, 符号链接逃逸拒绝 (403)。
- 删除走 POST .../delete (前端二次确认, 鉴权后真删文件); 无公开分享路由; stream/download/thumb 响应带
  CSP sandbox + nosniff, 防交付的 svg/html 在后台源下跑脚本。

新增路径清单 (供公网白名单对表; 后台路径外网仍须 404):
  GET  /admin/works                          作品墙页面 (壳无数据)
  GET  /admin/api/works                      列表/搜索/筛选/分页
  POST /admin/api/works/reindex              手动增量重扫
  POST /admin/api/works/{id}/delete          删除交付文件 (确认后)
  POST /admin/api/works/{id}/ticket          发媒体票据
  GET  /admin/api/works/{id}/thumb           缩略图 (Bearer 或 ticket)
  GET  /admin/api/works/{id}/stream          预览流 (ticket)
  GET  /admin/api/works/{id}/download        下载 (ticket, attachment)
  GET  /admin/api/works/{id}/text            文本预览 JSON (Bearer, 截断)
"""
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

log = logging.getLogger("musehub.works_wall")

WORKS_ROUTES = (
    "GET /admin/works",
    "GET /admin/api/works",
    "POST /admin/api/works/reindex",
    "POST /admin/api/works/{work_id}/delete",
    "POST /admin/api/works/{work_id}/ticket",
    "GET /admin/api/works/{work_id}/thumb",
    "GET /admin/api/works/{work_id}/stream",
    "GET /admin/api/works/{work_id}/download",
    "GET /admin/api/works/{work_id}/text",
)

DEFAULT_INDEX_FILE = "/svcdata/works-index.json"
DEFAULT_THUMB_DIR = "/svcdata/works-thumbs"
DEFAULT_TICKET_TTL = 600          # 10 分钟
DEFAULT_RESCAN_INTERVAL = 30      # 页面打开增量刷新节流 (秒)
DEFAULT_TEXT_LIMIT = 2 * 1024 * 1024
THUMB_MAX_EDGE = 480
THUMB_MAX_SOURCE_BYTES = 64 * 1024 * 1024  # 超大图不生成缩略图, 占位

_KIND_EXTS = {
    "image": {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "avif",
              "ico", "tif", "tiff", "heic", "heif"},
    "video": {"mp4", "mov", "webm", "mkv", "avi", "m4v", "mpg", "mpeg"},
    "audio": {"mp3", "wav", "m4a", "aac", "ogg", "flac", "opus"},
    "pdf": {"pdf"},
    "text": {"txt", "md", "markdown", "log", "json", "csv", "tsv",
             "html", "htm", "xml", "yaml", "yml", "toml", "ini",
             "py", "js", "ts", "css", "sh", "srt", "vtt", "ass"},
}
_EXT_KIND = {ext: kind for kind, exts in _KIND_EXTS.items() for ext in exts}
KINDS = ("image", "video", "audio", "pdf", "text", "other")

# stream 的 Content-Type: 常见媒体显式给准, html/xml 一律降为
# text/plain 防同源脚本执行 (预览走 /text, 下载走 attachment)。
_CONTENT_TYPES = {
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
    "mkv": "video/x-matroska", "m4v": "video/mp4",
    "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
    "aac": "audio/aac", "ogg": "audio/ogg", "flac": "audio/flac",
    "opus": "audio/opus",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
    "svg": "image/svg+xml", "avif": "image/avif",
    "pdf": "application/pdf",
    "html": "text/plain; charset=utf-8", "htm": "text/plain; charset=utf-8",
    "xml": "text/plain; charset=utf-8",
    "md": "text/plain; charset=utf-8", "markdown": "text/plain; charset=utf-8",
    "txt": "text/plain; charset=utf-8", "log": "text/plain; charset=utf-8",
    "json": "application/json", "csv": "text/csv; charset=utf-8",
}

# 文件名前缀推断任务号: 101-1 / 102-2, 可带 [88-55] 括号。
# 两段各 1-3 位: 排除 2026-12 这类日期开头; 12-16 这类仍可能误认,
# 有回单关联时以回单 code 为准覆盖。
_TASK_CODE_RE = re.compile(r"^[\[【]?\s*(\d{1,3})-(\d{1,3})(?![0-9])")
_TASK_CODE_FULL_RE = re.compile(r"^\d{1,3}-\d{1,3}$")


def kind_for_filename(filename):
    ext = os.path.splitext(filename or "")[1].lstrip(".").lower()
    return _EXT_KIND.get(ext, "other")


def infer_task_code(filename):
    """从文件名前缀推断任务号 (101-1/102-2), 推不出返回 None。"""
    m = _TASK_CODE_RE.match(os.path.basename(filename or ""))
    if not m:
        return None
    return f"{int(m.group(1))}-{int(m.group(2))}"


def content_type_for(filename):
    ext = os.path.splitext(filename or "")[1].lstrip(".").lower()
    if ext in _CONTENT_TYPES:
        return _CONTENT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(filename or "")
    return guessed or "application/octet-stream"


def work_id_for(rel_path):
    """稳定 id: rel_path 的 sha256 前 24 位 (文件改名即新 id)。"""
    return hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:24]


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


class WorksPathError(Exception):
    """rel_path 逃出 deliveries_dir (穿越/符号链接逃逸)。"""


# ------------------------------------------------------------------
# 票据: v1.<exp>.<hmac-sha256(secret, "<id>.<exp>")>
# ------------------------------------------------------------------
def make_ticket(secret, work_id, ttl=DEFAULT_TICKET_TTL, now=None):
    exp = int((time.time() if now is None else now) + ttl)
    sig = hmac.new(str(secret).encode("utf-8"),
                   f"{work_id}.{exp}".encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return f"v1.{exp}.{sig}", exp


def verify_ticket(secret, work_id, ticket, now=None):
    """返回 (ok, reason); reason: ok/expired/invalid/missing。"""
    if not ticket:
        return False, "missing"
    parts = str(ticket).split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False, "invalid"
    try:
        exp = int(parts[1])
    except ValueError:
        return False, "invalid"
    expected = hmac.new(str(secret).encode("utf-8"),
                        f"{work_id}.{exp}".encode("utf-8"),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[2]):
        return False, "invalid"
    if exp <= (time.time() if now is None else now):
        return False, "expired"
    return True, "ok"


def _load_or_create_secret(path):
    """读已有密钥文件; 没有则随机生成并以 0600 落盘 (并发下只认先建的)。"""
    try:
        with open(path, encoding="utf-8") as f:
            value = f.read().strip()
        if value:
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


# ------------------------------------------------------------------
# 持久索引 + 增量扫描
# ------------------------------------------------------------------
class WorksIndex:
    """交付目录的持久索引。扫描只 stat; 条目以 rel_path 为键。"""

    def __init__(self, deliveries_dir, index_file,
                 get_workers=None,
                 rescan_interval=DEFAULT_RESCAN_INTERVAL,
                 private_chat_file=None):
        self.deliveries_dir = deliveries_dir
        self.index_file = index_file
        self.get_workers = get_workers
        self.rescan_interval = rescan_interval
        # inbox- 附件是否真发送过: 核私聊发送记录 (管理员
        # 2026-12-17 未发送孤儿误标「老板发给」)。全局口径。
        self.private_chat_file = (
            private_chat_file
            or os.environ.get("MUSEHUB_PRIVATE_CHAT_FILE")
            or "/svcdata/private-chat-log.json")
        self._lock = threading.RLock()
        self._entries = {}          # rel_path -> entry dict
        self._last_scan_mono = 0.0
        self.last_scan_at = None    # ISO 字符串, 供 API meta
        self.last_stats = None
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        try:
            with open(self.index_file, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return  # 首次/损坏: 空索引起步, 下次扫描重建并覆盖
        rows = data.get("entries") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return
        for row in rows:
            if isinstance(row, dict) and row.get("rel_path"):
                self._entries[row["rel_path"]] = row

    def _persist(self):
        parent = os.path.dirname(os.path.abspath(self.index_file))
        os.makedirs(parent, exist_ok=True)
        payload = {"version": 1, "updated_at": _now_iso(),
                   "entries": [self._entries[k]
                               for k in sorted(self._entries)]}
        tmp = (f"{self.index_file}.tmp-{os.getpid()}-"
               f"{threading.get_ident()}-{uuid.uuid4().hex}")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.index_file)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ---------- 关联辅助 ----------
    def _worker_id_by_label(self):
        """ctx get_workers 映射 label -> worker_id; 兼容 dict/list 两种形状。"""
        if not callable(self.get_workers):
            return {}
        try:
            workers = self.get_workers() or {}
        except Exception as e:  # noqa: BLE001 映射失败不拖垮扫描
            log.warning("works get_workers failed: %s", e)
            return {}
        out = {}
        if isinstance(workers, dict):
            items = workers.items()
        elif isinstance(workers, list):
            items = [(w.get("id"), w) for w in workers
                     if isinstance(w, dict)]
        else:
            return {}
        for wid, cfg in items:
            if wid is None or not isinstance(cfg, dict):
                continue
            label = cfg.get("label") or cfg.get("name")
            if label:
                out[str(label)] = str(wid)
        return out

    # ---------- 扫描 ----------
    def _iter_delivery_files(self):
        """产出 (label, rel_path, abs_path, stat)。跳过隐藏项与逃逸链接。"""
        base = os.path.realpath(self.deliveries_dir)
        try:
            labels = sorted(os.listdir(self.deliveries_dir))
        except OSError:
            return
        for label in labels:
            if label.startswith("."):
                continue
            label_dir = os.path.join(self.deliveries_dir, label)
            # 只扫 <label>/ 目录; 根目录散文件与符号链接目录不入索引
            if os.path.islink(label_dir) or not os.path.isdir(label_dir):
                continue
            for root, dirs, files in os.walk(label_dir, followlinks=False):
                dirs[:] = [d for d in dirs
                           if not d.startswith(".")
                           and not os.path.islink(os.path.join(root, d))]
                for name in sorted(files):
                    if name.startswith("."):
                        continue
                    abs_path = os.path.join(root, name)
                    try:
                        st = os.stat(abs_path)  # 只 stat, 不读内容
                    except OSError:
                        continue
                    if not os.path.isfile(abs_path):
                        continue
                    # 符号链接逃逸出交付根目录: 不入索引
                    real = os.path.realpath(abs_path)
                    if os.path.commonpath([base, real]) != base:
                        continue
                    rel = os.path.relpath(abs_path, self.deliveries_dir)
                    yield label, rel.replace(os.sep, "/"), abs_path, st


    def _sent_chat_attachments(self):
        """私聊日志里真发送成功的附件 -> (stored_name 集, rel_path 集)。"""
        names, rels = set(), set()
        try:
            with open(self.private_chat_file, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001 - 无日志按未发送处理
            return names, rels
        rows = data.get("records") if isinstance(data, dict) else data
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict) or r.get("kind") != "send":
                continue
            if not (r.get("ok") or r.get("status") == "sent"):
                continue
            for a in r.get("attachments") or []:
                if isinstance(a, dict):
                    if a.get("stored_name"):
                        names.add(str(a["stored_name"]))
                    if a.get("rel_path"):
                        rels.add(str(a["rel_path"]))
        return names, rels

    def scan(self, force=True):
        """增量扫描: 按 rel_path+size+mtime 判增/删/改。

        deliveries_dir 不存在 (挂载未就绪) 时保留旧索引不清空,
        stats 带 error, 避免一次挂载抖动把作品墙清零。"""
        with self._lock:
            if not os.path.isdir(self.deliveries_dir):
                stats = {"ok": False, "error": "deliveries_dir missing",
                         "added": 0, "updated": 0, "removed": 0,
                         "unchanged": len(self._entries),
                         "total": len(self._entries),
                         "scanned_at": _now_iso(), "throttled": False}
                self.last_stats = stats
                self._last_scan_mono = time.monotonic()
                return stats
            worker_ids = self._worker_id_by_label()
            sent_names, sent_rels = self._sent_chat_attachments()
            seen = {}
            added = updated = unchanged = 0
            for label, rel, _abs, st in self._iter_delivery_files():
                filename = os.path.basename(rel)
                old = self._entries.get(rel)
                same_file = (old is not None
                             and old.get("size") == st.st_size
                             and old.get("mtime") == st.st_mtime)
                task_code = infer_task_code(filename)
                source = "filename" if task_code else "none"
                entry = {
                    "id": work_id_for(rel),
                    "worker_label": label,
                    "worker_id": worker_ids.get(label),
                    "filename": filename,
                    "rel_path": rel,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "mtime_iso": _iso(st.st_mtime),
                    "kind": kind_for_filename(filename),
                    "task_code": task_code,
                    "status": "delivered",
                    "indexed_at": (old.get("indexed_at") if same_file
                                   else _now_iso()),
                    "association_source": source,
                    "chat_state": (
                        ("sent" if filename in sent_names
                         or rel in sent_rels else "unsent")
                        if filename.startswith("inbox-") else None),
                }
                seen[rel] = entry
                if old is None:
                    added += 1
                elif entry != old:
                    updated += 1
                else:
                    unchanged += 1
            removed = len(set(self._entries) - set(seen))
            changed = bool(added or updated or removed)
            self._entries = seen
            if changed or not os.path.exists(self.index_file):
                try:
                    self._persist()
                except OSError as e:
                    log.warning("works index persist failed: %s", e)
            self._last_scan_mono = time.monotonic()
            self.last_scan_at = _now_iso()
            stats = {"ok": True, "added": added, "updated": updated,
                     "removed": removed, "unchanged": unchanged,
                     "total": len(seen), "scanned_at": self.last_scan_at,
                     "throttled": False}
            self.last_stats = stats
            return stats

    def maybe_refresh(self):
        """节流增量刷新: rescan_interval 内不重扫 (页面打开时调)。"""
        with self._lock:
            if (self._last_scan_mono
                    and time.monotonic() - self._last_scan_mono
                    < self.rescan_interval):
                stats = dict(self.last_stats or {})
                stats.update({"throttled": True,
                              "total": len(self._entries)})
                return stats
            return self.scan()

    # ---------- 查询 ----------
    def entries(self):
        with self._lock:
            return [dict(e) for e in self._entries.values()]

    def get_by_id(self, work_id):
        with self._lock:
            for e in self._entries.values():
                if e.get("id") == work_id:
                    return dict(e)
        return None

    def worker_labels(self):
        labels = {e["worker_label"] for e in self.entries()}
        labels.update(self._worker_id_by_label().keys())
        return sorted(labels)

    def query(self, q=None, worker=None, kind=None, task_code=None,
              date_from=None, date_to=None, page=1, page_size=24):
        rows = self.entries()
        if q:
            needle = str(q).strip().lower()
            rows = [e for e in rows if needle in " ".join(
                str(e.get(k) or "") for k in
                ("filename", "rel_path", "worker_label",
                 "task_code")).lower()]
        if worker:
            rows = [e for e in rows
                    if e.get("worker_label") == worker
                    or (e.get("worker_id") is not None
                        and str(e["worker_id"]) == str(worker))]
        if kind == "doc":  # 参考素材库「文档」= pdf+文本+其他
            rows = [e for e in rows if e.get("kind")
                    in ("pdf", "text", "other")]
        elif kind:
            rows = [e for e in rows if e.get("kind") == kind]
        if task_code:
            rows = [e for e in rows if e.get("task_code") == task_code]
        lo = _parse_date_bound(date_from, end=False)
        hi = _parse_date_bound(date_to, end=True)
        if lo is not None:
            rows = [e for e in rows if e.get("mtime", 0) >= lo]
        if hi is not None:
            rows = [e for e in rows if e.get("mtime", 0) < hi]
        rows.sort(key=lambda e: (-(e.get("mtime") or 0), e["rel_path"]))
        total = len(rows)
        page = max(1, int(page or 1))
        page_size = min(100, max(1, int(page_size or 24)))
        start = (page - 1) * page_size
        return {"total": total, "page": page, "page_size": page_size,
                "pages": (total + page_size - 1) // page_size if total else 0,
                "items": rows[start:start + page_size]}

    def delete_by_id(self, work_id):
        """真删交付文件并移出索引; 返回 entry, 不存在返回 None。

        路径仍走 resolve_path 防穿越; 文件已不在也清索引行。
        """
        with self._lock:
            entry = self.get_by_id(work_id)
            if entry is None:
                return None
            path = self.resolve_path(entry)
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            self._entries.pop(entry.get("rel_path"), None)
            try:
                self._persist()
            except OSError as e:
                log.warning("works index persist failed: %s", e)
            return entry

    def resolve_path(self, entry):
        """id 查到的 rel_path -> 绝对路径; 逃逸抛 WorksPathError。"""
        base = os.path.realpath(self.deliveries_dir)
        candidate = os.path.realpath(
            os.path.join(base, entry.get("rel_path") or ""))
        if candidate == base or os.path.commonpath([base, candidate]) != base:
            raise WorksPathError(entry.get("rel_path") or "")
        return candidate


def _parse_date_bound(value, end):
    """YYYY-MM-DD / ISO 时间 -> 时间戳; date_to 的纯日期含当天全天。"""
    if not value:
        return None
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            dt = datetime.strptime(text, "%Y-%m-%d").astimezone()
            if end:
                dt += timedelta(days=1)
            return dt.timestamp()
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except ValueError:
        raise HTTPException(status_code=400,
                            detail=f"invalid date: {value}")


# ------------------------------------------------------------------
# 缩略图 (Pillow 可选, 缺失降级占位 SVG)
# ------------------------------------------------------------------
def _pillow_image_module():
    """返回 PIL.Image 模块; 未装 Pillow 返回 None (测试可 patch 本函数)。"""
    try:
        from PIL import Image
        return Image
    except Exception:  # noqa: BLE001 ImportError 或坏安装都降级
        return None


def _placeholder_svg(kind, reason):
    label = {"image": "图片", "video": "视频", "audio": "音频",
             "pdf": "PDF", "text": "文本"}.get(kind, "文件")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="300">'
        '<rect width="100%" height="100%" fill="#e8eaf2"/>'
        f'<text x="50%" y="46%" font-size="28" fill="#555a6e" '
        f'text-anchor="middle" font-family="sans-serif">{html.escape(label)}</text>'
        f'<text x="50%" y="60%" font-size="15" fill="#8a8fa3" '
        f'text-anchor="middle" font-family="sans-serif">'
        f'{html.escape(reason)}</text></svg>')
    return svg.encode("utf-8")


_SAFE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-store",
}


# ------------------------------------------------------------------
# 页面 (壳复用 admin_shell.render_shell; 数据走带 Bearer 的 API)
# ------------------------------------------------------------------
_WORKS_BODY = """
<style>
.works-filters{display:flex;gap:10px 8px;flex-wrap:wrap;align-items:end}
.works-filters label{flex:1 1 150px;margin:0;font-size:13px;color:var(--muted)}
.works-filters select,.works-filters input{width:100%;margin:0}
.works-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));
gap:10px;margin-top:10px}
.work-card{border:1px solid var(--border);border-radius:14px;overflow:hidden;
background:var(--card)}
.work-preview{background:rgba(120,120,128,.12);min-height:128px;
display:flex;align-items:center;justify-content:center}
.work-preview img,.work-preview video{width:100%;max-height:240px;
object-fit:contain;display:block}
.work-preview audio{width:92%}
.work-preview iframe{width:100%;height:260px;border:0}
.work-meta{padding:8px 10px;font-size:12.5px}
.work-name{font-weight:600;word-break:break-all}
.work-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
.work-actions a,.work-actions button{font-size:13.5px;text-decoration:none;
border:1px solid var(--border);border-radius:10px;padding:0 14px;
height:44px;min-height:44px;display:inline-flex;align-items:center;
justify-content:center;background:var(--card);color:var(--accent);cursor:pointer}
#worksModal{position:fixed;inset:0;background:rgba(0,0,0,.55);
display:none;align-items:center;justify-content:center;z-index:200}
#worksModal .box{background:var(--card);color:var(--text);max-width:860px;
width:94%;max-height:88vh;overflow:auto;border-radius:14px;padding:13px}
#worksModal pre{white-space:pre-wrap;word-break:break-word;font-size:13px}
.works-tabs{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:8px 0}
.works-tabs button{min-height:44px;padding:0 16px;border-radius:999px}
.works-tabs button.on{background:var(--text);color:var(--card)}
.works-count{margin-left:auto;color:var(--muted);font-size:13px}
.kind-pills{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.kind-pills button{min-height:40px;padding:0 14px;border-radius:999px}
.kind-pills button.on{background:var(--text);color:var(--card)}
</style>
<div class="card"><h2>全军团素材库</h2>
<p class="sub" id="worksSource">协议聚合各成员工作区文件 + 服务器交付，加载中…</p>
<div class="works-tabs">
<button type="button" id="tabGallery" class="on">素材库</button>
<button type="button" id="tabArtifacts">原生产物</button>
<span class="works-count" id="worksCount"></span></div>
<div id="galleryPane">
<div class="works-filters">
<label>搜索<input id="wQ" placeholder="文件名 / 成员" autocomplete="off"></label>
<label>技师<select id="wWorker"><option value="">全部技师</option></select></label>
<label>类型<select id="wKind"><option value="">全部类型</option>
<option value="image">图片</option><option value="video">视频</option>
<option value="audio">音频</option><option value="pdf">PDF</option>
<option value="text">文本</option><option value="other">其他</option></select></label>
<label>起始日期<input id="wFrom" type="date"></label>
<label>结束日期<input id="wTo" type="date"></label>
</div>
<div class="kind-pills" id="kindPills">
<button type="button" data-kind="" class="on">全部</button>
<button type="button" data-kind="image">图片</button>
<button type="button" data-kind="video">视频</button>
<button type="button" data-kind="doc">文档</button></div>
<div class="work-actions">
<button id="wSearchBtn" type="button">检索</button>
<button id="wResetBtn" type="button">重置</button>
<button id="wReindexBtn" type="button">重新扫描交付目录</button>
<button id="wRefreshBtn" type="button">刷新预览链接</button>
</div>
<div class="result" id="worksResult"></div>
<div class="works-grid" id="worksGrid"></div>
<div class="work-actions" style="margin-top:14px">
<button id="wPrevBtn" type="button">上一页</button>
<span class="sub" id="wPageInfo"></span>
<button id="wNextBtn" type="button">下一页</button>
</div>
<p class="sub">预览/下载链接为短期票据（默认 10 分钟），过期后点
「刷新预览链接」。素材可删除（二次确认，删后无法恢复）；置顶/分享在原生产物页。</p>
</div>
<div id="artifactsPane" class="hidden">
<div class="works-filters">
<label>搜索<input id="aQ" placeholder="产物名 / 成员" autocomplete="off"></label>
<label>成员<select id="aWorker"><option value="">全部成员</option></select></label>
<label>类型<select id="aKind"><option value="">全部类型</option>
<option value="image">图片</option><option value="video">视频</option>
<option value="document">文档</option><option value="web">网页</option>
<option value="other">其他</option></select></label>
</div>
<div class="work-actions">
<button id="aRefreshBtn" type="button">刷新</button></div>
<div class="result" id="artifactsResult"></div>
<div class="works-grid" id="artifactsGrid"></div>
</div>
</div>
<div id="worksModal"><div class="box">
<div class="work-actions" style="justify-content:space-between">
<strong id="worksModalTitle"></strong>
<button id="worksModalClose" type="button">关闭</button></div>
<div id="worksModalBody"></div></div></div>
"""

_WORKS_JS = r"""
let wPage = 1, wPages = 0, wWorkersLoaded = false;
const KIND_LABEL = {image:'图片', video:'视频', audio:'音频', pdf:'PDF',
  text:'文本', other:'文件'};
const SOURCE_LABEL = {filename:'文件名推断',
  none:'服务器交付', protocol:'工作区文件'};
function sourceLabel(w){
  if(/^inbox-/.test(w.filename || '')){
    if(w.chat_state === 'sent')
      return '对话附件（老板发给' + memberLabel(w) + '）';
    if(w.chat_state === 'unsent')
      return '未发送附件（未发出）';
    return '对话附件（发送状态未知）';
  }
  if(w.source_label) return w.source_label;
  if(w.source === 'nas') return '服务器交付（' + memberLabel(w) + '上传）';
  return SOURCE_LABEL[w.association_source] || w.association_source || '';
}
let wItems = [], wAllItems = [];
function memberLabel(w){
  if(String(w.worker_id) === 'leader' ||
     /leader/.test(String(w.worker_label || ''))) return '领队';
  return w.worker_label || (/^\d+$/.test(String(w.worker_id)) ? w.worker_id + '号技师' : '成员');
}
function memberRank(label, wid){
  if(label === '领队' || String(wid) === 'leader') return 0;
  const m = String(wid || label || '').match(/\d+/);
  return m ? Number(m[0]) + 1: 999;
}
function humanSize(n){
  if(n == null) return '—';
  const u = ['B','KB','MB','GB']; let i = 0;
  while(n >= 1024 && i < u.length - 1){ n /= 1024; i++; }
  return (i ? n.toFixed(1): n) + ' ' + u[i];
}
function fmtTime(iso){
  return iso ? fmtLocal(iso): '';
}
function previewHtml(w){
  if(w.kind === 'image'){
    return '<img loading="lazy" src="' + esc(w.thumb_url) +
      '" alt="' + esc(w.filename) + '" data-lb="' + esc(w.id) +
      '" data-retry="0" onerror="thumbRetry(this)" ' +
      'style="cursor:zoom-in">';
  }
  if(w.kind === 'video'){
    return '<video controls playsinline preload="metadata" src="' +
      esc(w.stream_url) + '"></video>' +
      '<button type="button" data-lb="' + esc(w.id) +
      '">灯箱播放</button>';
  }
  if(w.kind === 'audio'){
    return '<audio controls preload="metadata" src="' +
      esc(w.stream_url) + '"></audio>';
  }
  if(w.kind === 'pdf'){
    return '<button type="button" data-pdf="' + esc(w.stream_url) +
      '">预览 PDF</button>';
  }
  if(w.kind === 'text'){
    return '<button type="button" data-text="' + esc(w.id) +
      '" data-name="' + esc(w.filename) + '">预览文本</button>';
  }
  return '<span class="sub">' + esc(KIND_LABEL[w.kind] || '文件') +
    '（无预览，下载查看）</span>';
}
function thumbRetry(img){
  if(img.dataset.retry === '0'){
    img.dataset.retry = '1';
    img.src = img.src + (img.src.includes('?') ? '&': '?') +
      'r=' + Date.now();
  }else{
    const d = document.createElement('div');
    d.className = 'sub'; d.style.padding = '28px 8px';
    d.style.textAlign = 'center';
    d.textContent = '缩略图加载失败，点预览查看';
    img.replaceWith(d);
  }
}
function cardHtml(w){
  const member = esc(memberLabel(w));
  return '<div class="work-card"><div class="work-preview">' +
    previewHtml(w) + '</div><div class="work-meta">' +
    '<div class="work-name">' + esc(w.filename) + '</div>' +
    '<div class="sub">' + member + ' · ' +
      esc(KIND_LABEL[w.kind] || w.kind) + ' · ' + humanSize(w.size) +
      '</div>' +
    '<div class="sub">' +
      esc(fmtTime(w.delivered_at || w.mtime_iso)) +
      (w.delivered_at ? '（交付）': '（文件时间）') + ' · ' +
      esc(sourceLabel(w)) +
      '</div>' +
    '<div class="work-actions">' +
    '<a href="' + esc(w.download_url) + '">下载</a>' +
    (['image','video'].includes(w.kind)
      ? '<button type="button" data-lb="' + esc(w.id) +
        '">预览</button>'
     : '<button type="button" data-open="' + esc(w.id) +
        '">预览</button>') +
    '<button type="button" data-wdel="' + esc(w.id) +
      '">删除</button></div>' +
    '</div></div>';
}
async function loadWorks(){
  const q = $('#wQ').value.trim();
  const worker = $('#wWorker').value;
  const kind = (typeof paramsDoc !== 'undefined' && paramsDoc)
    ? 'doc': $('#wKind').value;
  $('#worksResult').textContent = '素材库聚合中（协议工作区 + 服务器交付）…';
  try{
    const wp = new URLSearchParams({page: 1, page_size: 100});
    if(q) wp.set('q', q);
    if(worker && worker !== '领队') wp.set('worker', worker);
    if(kind) wp.set('kind', kind);
    if($('#wFrom').value) wp.set('date_from', $('#wFrom').value);
    if($('#wTo').value) wp.set('date_to', $('#wTo').value);
    const mp = new URLSearchParams();
    if(q) mp.set('q', q);
    if(kind) mp.set('kind', kind);
    const [d, mat] = await Promise.all([
      api('/admin/api/works?' + wp.toString(),
        {timeout_ms: 60000}).catch(() => ({items: [], workers: []})),
      api('/admin/api/materials?' + mp.toString(),
        {timeout_ms: 20000}).catch(e => ({items: [], failed: [
          {label: '协议素材', error: e.message}]}))]);
    const nas = (d.items || []).map(w => Object.assign({}, w, {
      worker_label: memberLabel(w), source: 'nas'}));
    const proto = (mat.items || []).map(w => Object.assign({}, w, {
      worker_label: memberLabel(w),
      association_source: 'protocol'}));
    const seen = new Set();
    wAllItems = proto.concat(nas).filter(w => {
      const key = memberLabel(w) + '|' + w.filename;
      if(seen.has(key)) return false;
      seen.add(key); return true;
    });
    if(worker) wAllItems = wAllItems.filter(
      w => memberLabel(w) === worker);
    wAllItems.sort((a, b) => String(
      b.mtime_iso || b.mtime || '')
      .localeCompare(String(
        a.mtime_iso || a.mtime || '')));
    if(!wWorkersLoaded){
      const labels = [...new Set(wAllItems.map(memberLabel))]
        .sort((a, b) => memberRank(a) - memberRank(b));
      const sel = $('#wWorker');
      labels.forEach(label => {
        const o = document.createElement('option');
        o.value = label; o.textContent = label; sel.appendChild(o);
      });
      wWorkersLoaded = true;
    }
    const total = wAllItems.length;
    wPages = Math.max(1, Math.ceil(total / 24));
    if(wPage > wPages) wPage = wPages;
    wItems = wAllItems.slice((wPage - 1) * 24, wPage * 24);
    const counts = mat.counts || {};
    $('#worksSource').textContent =
      '协议聚合各成员工作区文件 + 服务器交付 · 领队 ' +
      (counts.leader ?? 0) + ' 个';
    $('#worksGrid').innerHTML = wItems.length ?
      wItems.map(cardHtml).join(''):
      '<p class="sub">没有符合条件的作品。</p>';
    $('#worksCount').textContent = total + ' 个文件';
    $('#wPageInfo').textContent = '第 ' + wPage + ' / ' +
      wPages + ' 页 · 共 ' + total + ' 件';
    if((mat.refreshing || []).length){
      $('#worksResult').innerHTML =
        '<span class="result">素材后台刷新中，先显示已有结果…</span>';
      if(!window._matPoll){ window._matPoll = setTimeout(
        () => { window._matPoll = null; loadWorks(); }, 8000); }
    } else
    $('#worksResult').innerHTML = (mat.failed || []).length ?
      '<span class="result bad">' + mat.failed.length +
      ' 位成员素材读取失败：' + mat.failed.map(f =>
        esc(f.label) + '（读取失败，稍后重试）').join('；') +
      '</span>': '';
    bindCardButtons();
  }catch(e){
    $('#worksResult').innerHTML = '<span class="result bad">' +
      esc(e.message) + '</span>';
  }
}
function bindCardButtons(){
  document.querySelectorAll('[data-lb]').forEach(el => {
    el.addEventListener('click', () => {
      const media = wAllItems.filter(w =>
        ['image','video'].includes(w.kind));
      const idx = media.findIndex(w =>
        String(w.id) === el.getAttribute('data-lb'));
      openLightbox(media.map(w => ({url: w.stream_url,
        kind: w.kind, name: w.filename,
        download: w.download_url})), Math.max(idx, 0));
    });
  });
  document.querySelectorAll('[data-open]').forEach(btn => {
    btn.addEventListener('click', () => {
      const w = wAllItems.find(x =>
        String(x.id) === btn.getAttribute('data-open'));
      if(!w) return;
      $('#worksModalTitle').textContent = w.filename;
      $('#worksModalBody').innerHTML = '<iframe src="' +
        esc(w.stream_url) + '" style="width:100%;height:76dvh;' +
        'border:0"></iframe>';
      $('#worksModal').style.display = 'flex';
    });
  });
  document.querySelectorAll('[data-pdf]').forEach(btn => {
    btn.addEventListener('click', () => {
      btn.parentElement.innerHTML = '<iframe src="' +
        esc(btn.getAttribute('data-pdf')) + '"></iframe>';
    });
  });
  document.querySelectorAll('[data-wdel]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const w = wAllItems.find(x =>
        String(x.id) === btn.getAttribute('data-wdel'));
      if(!w) return;
      if(!confirm('删除素材「' + w.filename + '」？\n' +
          '成员：' + memberLabel(w) + '\n删除后无法恢复。')) return;
      btn.disabled = true;
      try{
        const isProto = w.source === 'protocol' ||
          w.association_source === 'protocol';
        const d = isProto
          ? await api('/admin/api/materials/delete',
              {method:'POST', timeout_ms:60000, body: JSON.stringify(
                {worker_id: w.worker_id, path: w.path})})
          : await api('/admin/api/works/' +
              encodeURIComponent(w.id) + '/delete',
              {method:'POST', body:'{}'});
        if(d && d.ok === false) throw new Error(d.error || '删除失败');
        $('#worksResult').textContent = '已删除「' + w.filename + '」。';
        loadWorks();
      }catch(e){
        btn.disabled = false;
        $('#worksResult').innerHTML = '<span class="result bad">' +
          esc(e.message) + '</span>';
      }
    });
  });
  document.querySelectorAll('[data-text]').forEach(btn => {
    btn.addEventListener('click', async () => {
      $('#worksModalTitle').textContent = btn.getAttribute('data-name');
      $('#worksModalBody').innerHTML = '<p class="sub">加载中…</p>';
      $('#worksModal').style.display = 'flex';
      try{
        const d = await api('/admin/api/works/' +
          encodeURIComponent(btn.getAttribute('data-text')) + '/text');
        $('#worksModalBody').innerHTML =
          (d.truncated ? '<p class="result bad">文件较大，仅预览前 ' +
            humanSize(d.limit) + '（共 ' + humanSize(d.size) +
            '），全文请下载。</p>': '') +
          '<pre>' + esc(d.text) + '</pre>';
      }catch(e){
        $('#worksModalBody').innerHTML = '<p class="result bad">' +
          esc(e.message) + '</p>';
      }
    });
  });
}
$('#worksModalClose').addEventListener('click', () => {
  $('#worksModal').style.display = 'none';
});
$('#wSearchBtn').addEventListener('click', () => { wPage = 1; loadWorks(); });
$('#wQ').addEventListener('keydown', e => {
  if(e.key === 'Enter'){ wPage = 1; loadWorks(); }
});
['wWorker','wKind','wFrom','wTo'].forEach(id => {
  document.getElementById(id).addEventListener('change',
    () => { wPage = 1; loadWorks(); });
});
$('#wResetBtn').addEventListener('click', () => {
  ['wQ','wFrom','wTo'].forEach(id => {
    document.getElementById(id).value = '';
  });
  $('#wWorker').value = ''; $('#wKind').value = '';
  wPage = 1; loadWorks();
});
$('#wRefreshBtn').addEventListener('click', loadWorks);
$('#wPrevBtn').addEventListener('click', () => {
  if(wPage > 1){ wPage--; loadWorks(); }
});
$('#wNextBtn').addEventListener('click', () => {
  if(wPage < wPages){ wPage++; loadWorks(); }
});
$('#wReindexBtn').addEventListener('click', async () => {
  $('#worksResult').textContent = '扫描中…';
  try{
    const d = await api('/admin/api/works/reindex',
      {method:'POST', body:'{}'});
    const s = d.stats || {};
    $('#worksResult').textContent = '扫描完成：新增 ' + (s.added || 0) +
      ' · 更新 ' + (s.updated || 0) + ' · 移除 ' + (s.removed || 0) +
      ' · 共 ' + (s.total || 0) + ' 件';
    wPage = 1; loadWorks();
  }catch(e){
    $('#worksResult').innerHTML = '<span class="result bad">' +
      esc(e.message) + '</span>';
  }
});
document.querySelectorAll('#kindPills button').forEach(btn =>
  btn.addEventListener('click', () => {
    document.querySelectorAll('#kindPills button').forEach(b =>
      b.classList.toggle('on', b === btn));
    const k = btn.dataset.kind;
    $('#wKind').value = k === 'doc' ? '': k;
    wDocOnly = k === 'doc';
    if(wDocOnly) paramsDoc = true; else paramsDoc = false;
    wPage = 1; loadWorks();
  }));
let wDocOnly = false, paramsDoc = false;
let artifactsLoaded = false, artifactItems = [];
function switchWorksTab(which){
  $('#tabGallery').classList.toggle('on', which === 'gallery');
  $('#tabArtifacts').classList.toggle('on', which === 'artifacts');
  $('#galleryPane').classList.toggle('hidden', which !== 'gallery');
  $('#artifactsPane').classList.toggle('hidden', which !== 'artifacts');
  if(which === 'artifacts' && !artifactsLoaded) loadArtifacts();
}
$('#tabGallery').addEventListener('click', () => switchWorksTab('gallery'));
$('#tabArtifacts').addEventListener('click',
  () => switchWorksTab('artifacts'));
function renderArtifacts(){
  const q = $('#aQ').value.trim().toLowerCase();
  const wid = $('#aWorker').value, kind = $('#aKind').value;
  const list = artifactItems.filter(a =>
    (!wid || a.worker_id === wid) && (!kind || a.kind === kind) &&
    (!q || (a.title + ' ' + a.worker_label).toLowerCase().includes(q)));
  $('#worksCount').textContent = list.length + ' 个产物';
  $('#artifactsGrid').innerHTML = list.length ? list.map(a =>
    '<div class="work-card"><div class="work-meta">' +
    '<div class="work-name">' + (a.pinned ? '📌 ': '') +
    esc(a.title) + '</div>' +
    '<div class="sub">' + esc(a.worker_id === 'leader' ? '领队': a.worker_label) + ' · ' + esc(a.kind_label || a.kind) +
    (a.updated_at ? ' · ' + esc(fmtTime(a.updated_at)): '') + '</div>' +
    '<div class="work-actions">' +
    (a.preview_url ? '<button type="button" data-aprev="' +
      esc(a.preview_url) + '" data-akind="' + esc(a.kind) +
      '" data-aname="' + esc(a.title) + '">预览</button>': '') +
    '<button type="button" data-apin="' + esc(a.worker_id) + '|' +
      esc(a.artifact_ref) + '|' + (a.pinned ? '0': '1') + '">' +
      (a.pinned ? '取消置顶': '置顶') + '</button>' +
    '<button type="button" data-ashare="' + esc(a.worker_id) + '|' +
      esc(a.artifact_ref) + '">分享</button>' +
    '<button type="button" data-adel="' + esc(a.worker_id) + '|' +
      esc(a.artifact_ref) + '">删除</button>' +
    '</div><div class="sub" data-share-out></div></div></div>').join('')
   : '<p class="sub">没有符合条件的原生产物。</p>';
  const act = async (btn, action, extra) => {
    const [w, ref] = btn.dataset.apin ? btn.dataset.apin.split('|')
     : btn.dataset.ashare ? btn.dataset.ashare.split('|')
     : btn.dataset.adel.split('|');
    const item = artifactItems.find(a =>
      a.worker_id === w && a.artifact_ref === ref) || {};
    try{
      const d = await api('/admin/api/artifacts/action',
        {method:'POST', timeout_ms:60000, body: JSON.stringify(
          Object.assign({action: action, worker_id: w,
            artifact_ref: ref, path: item.path || '',
            project_dir: item.project_dir || ''}, extra || {}))});
      if(!d.ok) throw new Error(d.error || '操作失败');
      if(action === 'share'){
        const out = btn.closest('.work-card')
          .querySelector('[data-share-out]');
        out.textContent = d.share_url ? '分享链接：' + d.share_url
         : '已分享（上游未返回链接）。';
        if(d.share_url && navigator.clipboard)
          navigator.clipboard.writeText(d.share_url).catch(() => {});
      }else loadArtifacts(true);
    }catch(e){
      $('#artifactsResult').innerHTML = '<span class="result bad">' +
        esc(e.message) + '</span>';
    }
  };
  document.querySelectorAll('[data-aprev]').forEach(btn =>
    btn.addEventListener('click', () => {
      const kind = btn.dataset.akind;
      if(['image','video'].includes(kind)){
        const media = artifactItems.filter(a =>
          a.preview_url && ['image','video'].includes(a.kind));
        openLightbox(media.map(a => ({url: a.preview_url,
          kind: a.kind, name: a.title,
          download: a.download_url || a.preview_url})),
          Math.max(media.findIndex(a =>
            a.preview_url === btn.dataset.aprev), 0));
      }else{
        $('#worksModalTitle').textContent = btn.dataset.aname;
        $('#worksModalBody').innerHTML = '<iframe src="' +
          esc(btn.dataset.aprev) + '" style="width:100%;' +
          'height:76dvh;border:0"></iframe>';
        $('#worksModal').style.display = 'flex';
      }
    }));
  document.querySelectorAll('[data-apin]').forEach(btn =>
    btn.addEventListener('click', () =>
      act(btn, 'pin', {pinned: btn.dataset.apin.endsWith('|1')})));
  document.querySelectorAll('[data-ashare]').forEach(btn =>
    btn.addEventListener('click', () => act(btn, 'share')));
  document.querySelectorAll('[data-adel]').forEach(btn =>
    btn.addEventListener('click', () => {
      const item = artifactItems.find(a =>
        (a.worker_id + '|' + a.artifact_ref) === btn.dataset.adel);
      if(confirm('删除原生产物「' + (item ? item.title : '') +
          '」？\n删除后无法恢复。')) act(btn, 'remove');
    }));
}
let artifactsPoll = 0;
function artifactsProgress(done, total, failed, elapsed){
  const bad = (failed || []).length ?
    '；' + failed.map(f => esc(f.label) + '（' + esc(f.error) +
      '）').join('；'): '';
  $('#artifactsResult').innerHTML = done < total ?
    '原生产物逐人读取中 ' + done + '/' + total +
    '，已出先显…' + bad:
    (bad ? '<span class="result bad">' + failed.length +
      ' 位成员未更新' + bad + '</span>':
      '全队原生产物已更新（' + elapsed + ' 秒）。');
}
async function loadArtifacts(force){
  const seq = ++artifactsPoll;
  try{
    // 缓存先显: 接口立即回上次结果, 后台任务逐人回填轮询
    const d = await api('/admin/api/artifacts' +
      (force ? '?refresh=1': ''), {timeout_ms:20000});
    if(seq !== artifactsPoll) return;
    artifactsLoaded = true;
    artifactItems = d.items || [];
    const sel = $('#aWorker');
    if(sel.options.length <= 1)
      (d.members || []).forEach(m => {
        const o = document.createElement('option');
        o.value = m.worker_id;
        o.textContent = m.worker_id === 'leader' ? '领队': m.label;
        sel.appendChild(o);
      });
    renderArtifacts();
    if(!d.job_id){
      $('#artifactsResult').textContent = '';
      return;
    }
    artifactsProgress(0, (d.members || []).length, [], 0);
    for(let i = 0; i < 90; i++){
      await new Promise(r => setTimeout(r, 1000));
      if(seq !== artifactsPoll) return;
      let j;
      try{
        j = await api('/admin/api/artifacts/jobs/' + d.job_id,
          {timeout_ms:15000});
      }catch(e){ continue; }
      if(seq !== artifactsPoll) return;
      artifactItems = j.items || artifactItems;
      renderArtifacts();
      artifactsProgress(j.done_count, j.total, j.failed,
        j.elapsed_s);
      if(j.finished) return;
    }
    $('#artifactsResult').textContent =
      '部分成员读取较慢，已显示现有结果，稍后点刷新重试。';
  }catch(e){
    // 不整页报错: 有缓存继续看, 只给友好提示
    $('#artifactsResult').textContent = artifactItems.length ?
      '刷新未完成，已保留上次结果，稍后重试。':
      '原生产物读取未完成，稍后点刷新重试。';
    renderArtifacts();
  }
}
['aQ','aWorker','aKind'].forEach(id =>
  document.getElementById(id).addEventListener(
    id === 'aQ' ? 'input': 'change', renderArtifacts));
$('#aRefreshBtn').addEventListener('click', () => loadArtifacts(true));
loadWorks();
"""


def _fallback_shell(active, title, body_html, script_js=""):
    """ctx 没给 render_shell 时的最小壳 (含与 admin_shell 同名 JS 工具)。"""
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
    return ("<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            + _vp
            + f"<title>musehub · {html.escape(title)}</title>{_fav}</head><body>"
            + body_html
            + f"<script>{common}\n{script_js}</script></body></html>")


def _ctx_get(ctx, key, default=None):
    if isinstance(ctx, dict):
        return ctx.get(key, default)
    return getattr(ctx, key, default)


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


# ------------------------------------------------------------------
# 路由注册
# ------------------------------------------------------------------
def register_works_admin(app, ctx):
    """把作品墙路由挂到 sender 的 FastAPI app 上, 返回 WorksIndex。

    ctx (dict): check_session 必填; render_shell/deliveries_dir/
    get_workers 可选; 测试/整合可
    另传 index_file/thumb_dir/ticket_secret/ticket_secret_file/
    ticket_ttl/rescan_interval/text_limit 覆盖 env 与默认。"""
    check_session = _ctx_get(ctx, "check_session")
    if not callable(check_session):
        raise ValueError("works_wall ctx requires check_session")
    render_shell = _ctx_get(ctx, "render_shell") or _fallback_shell
    deliveries_dir = (_ctx_get(ctx, "deliveries_dir")
                      or os.environ.get("DELIVERIES_DIR") or "/deliveries")
    index_file = (_ctx_get(ctx, "index_file")
                  or os.environ.get("MUSEHUB_WORKS_INDEX_FILE")
                  or DEFAULT_INDEX_FILE)
    thumb_dir = (_ctx_get(ctx, "thumb_dir")
                 or os.environ.get("MUSEHUB_WORKS_THUMB_DIR")
                 or DEFAULT_THUMB_DIR)
    ticket_ttl = int(_ctx_get(ctx, "ticket_ttl")
                     or _env_int("MUSEHUB_WORKS_TICKET_TTL", DEFAULT_TICKET_TTL))
    ticket_ttl = min(3600, max(10, ticket_ttl))
    rescan_interval = _ctx_get(ctx, "rescan_interval")
    if rescan_interval is None:
        rescan_interval = _env_int("MUSEHUB_WORKS_RESCAN_INTERVAL",
                                   DEFAULT_RESCAN_INTERVAL)
    text_limit = int(_ctx_get(ctx, "text_limit")
                     or _env_int("MUSEHUB_WORKS_TEXT_LIMIT", DEFAULT_TEXT_LIMIT))

    index = WorksIndex(
        deliveries_dir, index_file,
        get_workers=_ctx_get(ctx, "get_workers"),
        rescan_interval=rescan_interval,
        private_chat_file=_ctx_get(ctx, "private_chat_file"))

    _secret_cache = {}

    def ticket_secret():
        if "value" not in _secret_cache:
            value = (_ctx_get(ctx, "ticket_secret")
                     or os.environ.get("MUSEHUB_WORKS_TICKET_SECRET"))
            if not value:
                path = (_ctx_get(ctx, "ticket_secret_file")
                        or os.environ.get("MUSEHUB_WORKS_TICKET_SECRET_FILE")
                        or os.path.join(
                            os.path.dirname(os.path.abspath(index_file)),
                            "works-ticket-secret.txt"))
                value = _load_or_create_secret(path)
            _secret_cache["value"] = value
        return _secret_cache["value"]

    def require_session(authorization):
        if check_session(authorization) is False:
            raise HTTPException(status_code=401, detail="bad session token")

    def issue_ticket(work_id):
        ticket, exp = make_ticket(ticket_secret(), work_id, ttl=ticket_ttl)
        return ticket, exp

    def public_entry(entry):
        ticket, exp = issue_ticket(entry["id"])
        out = dict(entry)
        out["ticket"] = ticket
        out["ticket_expires_at"] = _iso(exp)
        out["stream_url"] = (f"/admin/api/works/{entry['id']}/stream"
                             f"?ticket={ticket}")
        out["download_url"] = (f"/admin/api/works/{entry['id']}/download"
                               f"?ticket={ticket}")
        out["thumb_url"] = (f"/admin/api/works/{entry['id']}/thumb"
                            f"?ticket={ticket}")
        return out

    def lookup(work_id):
        entry = index.get_by_id(work_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="work not found")
        return entry

    def resolve_or_403(entry):
        try:
            path = index.resolve_path(entry)
        except WorksPathError:
            raise HTTPException(status_code=403,
                                detail="path escapes deliveries dir")
        if not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="file missing")
        return path

    def require_ticket(work_id, ticket):
        ok, reason = verify_ticket(ticket_secret(), work_id, ticket)
        if not ok:
            raise HTTPException(
                status_code=403,
                detail=("ticket expired; refresh the works page"
                        if reason == "expired" else "invalid ticket"))

    # ---------- 页面 (壳无数据, 鉴权在前端 session + API) ----------
    @app.get("/admin/works", include_in_schema=False)
    def works_page():
        return HTMLResponse(render_shell(
            "works", "作品", _WORKS_BODY, _WORKS_JS))

    # ---------- 列表 / 重扫 ----------
    @app.get("/admin/api/works")
    def works_list(q: str | None = None, worker: str | None = None,
                   kind: str | None = None, task_code: str | None = None,
                   date_from: str | None = None, date_to: str | None = None,
                   page: int = 1, page_size: int = 24,
                   authorization: str | None = Header(default=None)):
        require_session(authorization)
        if kind and kind not in KINDS and kind != "doc":
            raise HTTPException(status_code=400, detail=f"invalid kind: {kind}")
        stats = index.maybe_refresh()  # 页面打开增量刷新 (节流)
        result = index.query(q=q, worker=worker, kind=kind,
                             task_code=task_code, date_from=date_from,
                             date_to=date_to, page=page,
                             page_size=page_size)
        result["items"] = [public_entry(e) for e in result["items"]]
        return {"ok": True, **result,
                "workers": index.worker_labels(),
                "kinds": list(KINDS),
                "meta": {"source_note": "服务器 交付目录索引",
                         "last_scan_at": index.last_scan_at,
                         "scan": stats,
                         "ticket_ttl": ticket_ttl}}

    @app.post("/admin/api/works/reindex")
    def works_reindex(authorization: str | None = Header(default=None)):
        require_session(authorization)
        stats = index.scan(force=True)
        return {"ok": stats.get("ok", True), "stats": stats,
                "total": stats.get("total", 0)}

    @app.post("/admin/api/works/{work_id}/delete")
    def works_delete(work_id: str,
                     authorization: str | None = Header(default=None)):
        require_session(authorization)
        try:
            entry = index.delete_by_id(work_id)
        except WorksPathError:
            raise HTTPException(status_code=403,
                                detail="path escapes deliveries dir")
        if entry is None:
            raise HTTPException(status_code=404, detail="work not found")
        return {"ok": True, "id": work_id,
                "filename": entry.get("filename"), "removed": True}

    # ---------- 票据 ----------
    @app.post("/admin/api/works/{work_id}/ticket")
    def works_ticket(work_id: str,
                     authorization: str | None = Header(default=None)):
        require_session(authorization)
        lookup(work_id)
        ticket, exp = issue_ticket(work_id)
        return {"ok": True, "id": work_id, "ticket": ticket,
                "expires_at": _iso(exp), "ttl": ticket_ttl,
                "stream_url": f"/admin/api/works/{work_id}/stream"
                              f"?ticket={ticket}",
                "download_url": f"/admin/api/works/{work_id}/download"
                                f"?ticket={ticket}",
                "thumb_url": f"/admin/api/works/{work_id}/thumb"
                             f"?ticket={ticket}"}

    # ---------- 缩略图 (Bearer 或 ticket; 无 Pillow 占位 SVG) ----------
    @app.get("/admin/api/works/{work_id}/thumb")
    def works_thumb(work_id: str, ticket: str | None = None,
                    authorization: str | None = Header(default=None)):
        if ticket:
            require_ticket(work_id, ticket)
        else:
            require_session(authorization)
        entry = lookup(work_id)

        def placeholder(reason, tag):
            return Response(
                content=_placeholder_svg(entry.get("kind"), reason),
                media_type="image/svg+xml",
                headers={**_SAFE_HEADERS, "X-Works-Thumb": tag})

        if entry.get("kind") != "image":
            return placeholder("非图片，无缩略图", "placeholder-non-image")
        path = resolve_or_403(entry)
        if entry.get("size", 0) > THUMB_MAX_SOURCE_BYTES:
            return placeholder("图片过大，未生成缩略图", "placeholder-too-large")
        Image = _pillow_image_module()
        if Image is None:
            return placeholder("未装 Pillow，暂无缩略图",
                               "placeholder-no-pillow")
        cache_name = (f"{entry['id']}-{int(entry.get('mtime') or 0)}"
                      f"-{entry.get('size') or 0}.jpg")
        cache_path = os.path.join(thumb_dir, cache_name)
        if os.path.isfile(cache_path):
            return FileResponse(cache_path, media_type="image/jpeg",
                                headers={**_SAFE_HEADERS,
                                         "X-Works-Thumb": "cache"})
        try:
            with Image.open(path) as img:
                img.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
                if img.mode in ("RGBA", "LA", "P"):
                    img = img.convert("RGBA")
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    bg.paste(img, mask=img.split()[-1])
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                tmp = None
                try:
                    os.makedirs(thumb_dir, exist_ok=True)
                    tmp = (f"{cache_path}.tmp-{os.getpid()}-"
                           f"{threading.get_ident()}-"
                           f"{uuid.uuid4().hex}")
                    img.save(tmp, "JPEG", quality=82)
                    os.replace(tmp, cache_path)
                except OSError:
                    if tmp:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
                    # 缓存目录不可写: 直接回生成的字节, 不报错
                    import io
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=82)
                    return Response(content=buf.getvalue(),
                                    media_type="image/jpeg",
                                    headers={**_SAFE_HEADERS,
                                             "X-Works-Thumb": "generated"})
        except Exception as e:  # noqa: BLE001 坏图/炸弹图都占位
            log.warning("works thumb failed for %s: %s",
                        entry.get("rel_path"), e)
            return placeholder("图片无法生成缩略图", "placeholder-error")
        return FileResponse(cache_path, media_type="image/jpeg",
                            headers={**_SAFE_HEADERS,
                                     "X-Works-Thumb": "generated"})

    # ---------- 媒体流 / 下载 (ticket; FileResponse 支持 Range) ----------
    def _file_response(entry, disposition):
        path = resolve_or_403(entry)
        if (disposition == "inline" and entry.get("kind") == "text"
                and entry.get("size", 0) > text_limit):
            # 文本预览限大小: 超限只回截断内容 + 提示, 全文走下载
            with open(path, "rb") as f:
                head = f.read(text_limit)
            text = head.decode("utf-8", errors="replace")
            text += (f"\n\n[已截断：文件共 {entry['size']} 字节，"
                     f"仅预览前 {text_limit} 字节，请下载查看全文]")
            return Response(content=text,
                            media_type="text/plain; charset=utf-8",
                            headers={**_SAFE_HEADERS,
                                     "X-Works-Truncated": "1"})
        return FileResponse(
            path,
            media_type=content_type_for(entry["filename"]),
            filename=entry["filename"],
            content_disposition_type=disposition,
            headers=dict(_SAFE_HEADERS))

    @app.get("/admin/api/works/{work_id}/stream")
    def works_stream(work_id: str, request: Request,
                     ticket: str | None = None):
        require_ticket(work_id, ticket)
        return _file_response(lookup(work_id), "inline")

    @app.get("/admin/api/works/{work_id}/download")
    def works_download(work_id: str, request: Request,
                       ticket: str | None = None):
        require_ticket(work_id, ticket)
        return _file_response(lookup(work_id), "attachment")

    # ---------- 文本预览 (Bearer; 截断 JSON) ----------
    @app.get("/admin/api/works/{work_id}/text")
    def works_text(work_id: str,
                   authorization: str | None = Header(default=None)):
        require_session(authorization)
        entry = lookup(work_id)
        if entry.get("kind") != "text":
            raise HTTPException(status_code=415,
                                detail="not a text work")
        path = resolve_or_403(entry)
        with open(path, "rb") as f:
            head = f.read(text_limit + 1)  # 只读上限+1, 不整读大文件
        truncated = len(head) > text_limit
        return {"ok": True, "id": entry["id"],
                "filename": entry["filename"], "size": entry.get("size"),
                "limit": text_limit, "truncated": truncated,
                "text": head[:text_limit].decode("utf-8",
                                                 errors="replace")}

    return index


__all__ = ["WORKS_ROUTES", "KINDS", "WorksIndex", "WorksPathError",
           "register_works_admin", "infer_task_code", "kind_for_filename",
           "content_type_for", "work_id_for", "make_ticket",
           "verify_ticket"]
