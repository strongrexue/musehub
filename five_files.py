#!/usr/bin/env python3
"""musehub 五件套编辑/diff/备份/回滚 + Soul 提案收件箱。

定位（owner 保守默认，协调者整合时对表）:
- 整份编辑每一步都带护栏：编辑先 diff 预览（save 的 dry_run）、保存
  必须 confirm=true、乐观锁 base_sha256 防覆盖他人改动（冲突
  409）、先 backup 再 write、写后回读校验 sha256、版本记录
  落盘可回滚。疑似密钥内容拒绝保存（只报模式名，不回显命中
  文本）。目标文件只允许五件套 basename，内容上限 200KB。
- Soul 提案：技师只能提案改 SOUL.md / AGENTS.md，提交时生成
  diff 进收件箱；后台批准（confirm + 先备份 + 回读校验）才
  写入，拒绝只标状态。提案后文件又被改过（base sha 不符）
  批准返回 409、提案保持 pending，不硬覆盖。
- fs_client 未注入或协议开关关（proto_fs_unavailable）时一律
  明确 503 占位，绝不假装成功。例外：提案提交在 fs 不可用时
  仍可入箱，diff 以空文件为基线并标 current_unknown。

版本语义（重要）：一条 version 记录的是「一次写入前的快照」
——sha256 是备份内容（写入前状态）的哈希，backup_ref 指向那
份备份，result_sha256 是写入后的哈希。rollback(version_id)
就是把文件恢复到该快照；回滚前先再备份当前状态并生成一条
新 version，所以回滚本身也可被回滚（撤销回滚）。最新内容在
下一次写入/回滚时自然成为一条可恢复快照。版本记录不存全文，
只存 diff 摘要（added/removed + 截断 preview）。

存储: JSON，env MUSEHUB_FIVE_FILES_FILE，默认
/svcdata/five-files-versions.json，形状
{versions: [...], proposals: [...]}。原子写（同目录临时文件 +
fsync + rename）、权限 600、线程锁。文件损坏时抛错且不覆盖
（保住历史），不存在时视为空库、首次写入才落盘。提案记录含
full_text（批准写入要用），故整库 600；列表接口默认不回
full_text，单条 get 才回。

fs_client 接口（协调者注入）:
    read(worker_id, path) -> str       # 也兼容 dict 形状返回
    write(worker_id, path, content)    # dict ok=False 视为失败
    backup(worker_id, path) -> ref     # str 或含 ref/path 的 dict，
                                       # 必须非空且可被 read 读回
    stat(worker_id, path) -> dict      # 可选
backup_ref 会被原样传给 read 读回备份内容（协议客户端返回的
同目录 .bak- 路径即如此）；含 ".." 路径段的 ref 拒绝使用。

后台路由 register_five_files_admin(app, ctx)，ctx:
    check_session(authorization)  必填，失败抛 401（返回 False
                                  亦 401）
    get_workers() -> {wid: cfg}   可选，选人列表 + 协议代理来源
    fs_client / five_files_fs_client
                                  可选，已构造的 fs 客户端（或
                                  返回它的无参 callable，逐请求
                                  现取）
    fetch_cookies(worker_id)      可选，无 fs_client 时用它经
                                  proto_fs_client_factory
                                  构造协议 fs 客户端
    gateway_factory               可选，协议 Gateway 类（测试注入）
    proto_enabled / enabled_flag  可选，协议开关覆盖（None 读 env）
    fs_prefix   可选，协议路径前缀（如 "~"）
    fs_path_map                   可选，{文件名: 协议路径} 映射
    five_files_file / versions_file / store_path
                                  可选，覆盖版本库存储路径（测试用）
    check_worker_auth             可选，仅提案提交接口用：
                                  check_worker_auth(authorization,
                                  worker_id)（或一参 authorization）
                                  返回技师 id 字符串（与提交的
                                  worker_id 不符 403）或 True
                                  （通用放行）；返回 False/抛 401
                                  则回退 check_session。未注入时
                                  提案提交也走 check_session。
    actor                         可选，版本/提案记录的操作者名，
                                  默认 "admin"（不记录 session 值）
路由（全部 check_session，提案提交可 worker 鉴权放行）:
    GET  /admin/api/five-files                 选人/文件/fs 状态
    GET  /admin/api/five-files/{worker_id}     五件套列表+预览
    GET  /admin/api/five-files/{worker_id}/{file}
    POST /admin/api/five-files/{worker_id}/{file}/save
         {content, base_sha256, confirm}；{dry_run:true} 只回 diff
    GET  /admin/api/five-files/{worker_id}/{file}/versions
    GET  /admin/api/five-files/{worker_id}/versions   (?file= 过滤)
    POST /admin/api/five-files/{worker_id}/{file}/rollback
         {version_id, confirm}
    POST /admin/api/five-files/{worker_id}/rollback
         {file, version_id, confirm}（别名）
    GET  /admin/api/soul-proposals             (?status=&worker_id=)
    POST /admin/api/soul-proposals             提交提案
    GET  /admin/api/soul-proposals/{id}        单条（含 full_text）
    POST /admin/api/soul-proposals/{id}/approve  {confirm}
    POST /admin/api/soul-proposals/{id}/reject   {reason}
编辑 UI 在 soul_modal.py 弹窗（卡片/私聊灵魂/文件直接弹窗，
owner 2026-12-16 撤设置页五件套卡），本模块只留后端接口。
"""
# 注: 不用 from __future__ import annotations——FastAPI 要靠运行时
# 注解对象识别参数，字符串注解会让它误判。
import base64
import copy
import difflib
import hashlib
import inspect
import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

__all__ = [
    "DEFAULT_STORE_FILE", "FIVE_FILES", "PROPOSAL_TARGET_FILES",
    "MAX_CONTENT_BYTES", "FIVE_FILES_ROUTES",
    "FiveFilesError", "store_path", "load_store", "save_store",
    "sha256_text", "scan_secrets", "diff_summary",
    "get_file", "preview_save", "save_file",
    "list_versions", "get_version", "rollback",
    "submit_proposal", "list_proposals", "get_proposal",
    "approve_proposal", "reject_proposal",
    "ProtoFsClient", "proto_fs_client_factory",
    "register_five_files_admin",
]

DEFAULT_STORE_FILE = "/svcdata/five-files-versions.json"
FIVE_FILES = ("SOUL.md", "IDENTITY.md", "AGENTS.md", "USER.md",
              "MEMORY.md")
# 提案只许动 Soul / Agents 两份（owner 定）；其余三份只能后台直编。
PROPOSAL_TARGET_FILES = ("SOUL.md", "AGENTS.md")
_PROPOSAL_ALIASES = {"soul": "SOUL.md", "soul.md": "SOUL.md",
                     "agents": "AGENTS.md", "agents.md": "AGENTS.md"}
MAX_CONTENT_BYTES = 200 * 1024
_VERSIONS_CAP = 2000
_PROPOSALS_CAP = 1000
_DIFF_PREVIEW_CHARS = 2000       # 版本记录里 diff preview 上限
_PROPOSAL_DIFF_CHARS = 6000      # 提案 diff preview 上限
_LIST_PREVIEW_CHARS = 2000       # 列表接口每份文件预览上限

FIVE_FILES_ROUTES = (
    "GET /admin/api/five-files",
    "GET /admin/api/five-files/{worker_id}",
    "GET /admin/api/five-files/{worker_id}/{file}",
    "POST /admin/api/five-files/{worker_id}/{file}/save",
    "GET /admin/api/five-files/{worker_id}/{file}/versions",
    "GET /admin/api/five-files/{worker_id}/versions",
    "POST /admin/api/five-files/{worker_id}/{file}/rollback",
    "POST /admin/api/five-files/{worker_id}/rollback",
    "GET /admin/api/soul-proposals",
    "POST /admin/api/soul-proposals",
    "GET /admin/api/soul-proposals/{proposal_id}",
    "POST /admin/api/soul-proposals/{proposal_id}/approve",
    "POST /admin/api/soul-proposals/{proposal_id}/reject",
)

_LOCK = threading.RLock()
# 五文件内存缓存 (owner 2026-12-16 加载慢优化): 只存 RAM 不落盘,
# 新鲜期直接回, 过期先回旧值后台刷新 (stale-while-revalidate),
# 保存/回滚清缓存。冷读走 fs_client.read_many 单会话并行五读。
_CACHE_FRESH_S = 300.0
_CACHE_STALE_S = 1800.0
_FILE_CACHE = {}        # wid -> {"ts": float, "files": {name: entry}}
_CACHE_INFLIGHT = set()  # 正在后台刷新的 wid
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class FiveFilesError(ValueError):
    """带 HTTP 状态码的业务错误；detail 是可程序读的附加字段。

    status_code 语义：400 校验/未 confirm、403 worker 鉴权不符、
    404 版本/提案不存在、409 乐观锁冲突/状态已决、422 疑似密钥、
    500 版本库损坏/落盘失败、502 fs 读写/回读校验失败、
    503 fs 未注入或协议已关闭（占位，不假装成功）。
    """

    def __init__(self, message, status_code=400, detail=None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.detail = dict(detail or {})


# ---------- 通用小工具 ----------
def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(content) -> str:
    return hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()


def _sanitize(text, secrets_to_hide=()) -> str:
    """脱敏任意文本/异常后截断（同 脱敏模式）。"""
    s = str(text)
    for sec in secrets_to_hide:
        if sec:
            s = s.replace(str(sec), "<redacted>")
    s = re.sub(r"hatch_sess=[^;\s\"']+", "hatch_sess=<redacted>", s)
    s = re.sub(r"(auth_token|access_token|token)=[^&\s\"']+",
               r"\1=<redacted>", s)
    s = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s\"']+@",
               r"\1<redacted>@", s)
    s = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+", "Bearer <redacted>", s)
    s = re.sub(r"(?i)\b(password|passwd|cookie)\s*[:=]\s*[^\s;\"']+",
               r"\1=<redacted>", s)
    return s[:300]


def _validate_worker_id(worker_id) -> str:
    wid = str(worker_id or "").strip()
    if not _WORKER_ID_RE.match(wid):
        raise FiveFilesError(f"worker_id 非法: {wid!r}", 400)
    return wid


def _validate_file(filename) -> str:
    name = str(filename or "").strip()
    if name not in FIVE_FILES:
        raise FiveFilesError(
            f"file 只允许五件套 basename {list(FIVE_FILES)}，"
            f"收到 {name!r}", 400)
    return name


def _validate_proposal_target(target_file) -> str:
    raw = str(target_file or "").strip()
    name = _PROPOSAL_ALIASES.get(raw.lower(), raw)
    if name not in PROPOSAL_TARGET_FILES:
        raise FiveFilesError(
            f"提案 target_file 只允许 Soul/Agents"
            f"（{list(PROPOSAL_TARGET_FILES)}），收到 {raw!r}", 400)
    return name


def _validate_content(content, field="content") -> str:
    if content is None:
        raise FiveFilesError(f"{field} 不能为空（缺失）", 400)
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="strict")
    if not isinstance(content, str):
        raise FiveFilesError(f"{field} 必须是文本", 400)
    size = len(content.encode("utf-8"))
    if size > MAX_CONTENT_BYTES:
        raise FiveFilesError(
            f"{field} 过长：{size} 字节，上限 {MAX_CONTENT_BYTES} 字节"
            "（200KB）", 400)
    return content


# 疑似密钥模式（高置信，宁可误拦提示也不把密钥写进五件套）。
# 只报模式名，绝不回显命中文本。
_SECRET_PATTERNS = (
    ("private-key-header",
     re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("hatch-session-cookie",
     re.compile(r"hatch_sess=[A-Za-z0-9._\-]{8,}")),
    ("bearer-token",
     re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{20,}")),
    ("aws-access-key-id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token",
     re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|"
                r"github_pat_[A-Za-z0-9_]{20,})")),
    ("openai-style-key",
     re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\."
                       r"[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
    ("url-embedded-credentials",
     re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s\"':@]+:"
                r"[^/\s\"'@]{4,}@")),
    ("cookie-header",
     re.compile(r"(?i)\bcookie\s*:\s*[^\s;\"']+=[A-Za-z0-9._\-]{16,}")),
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|"
    r"auth[_-]?token|password|passwd|client[_-]?secret)\s*[:=]\s*"
    r"['\"]?([A-Za-z0-9][A-Za-z0-9._\-/+]{11,})")
_PLACEHOLDER_HINTS = ("example", "placeholder", "xxxx", "your-",
                      "your_", "redacted", "changeme", "todo")


def scan_secrets(content) -> list:
    """扫描疑似密钥，返回命中的模式名列表（不含命中文本）。

    占位写法（example/xxxx/your-... 等）不算命中，免得文档示例
    被误拦；真密钥形状一律命中，保存/提案提交据此拒绝。
    """
    text = str(content or "")
    hits = [name for name, pattern in _SECRET_PATTERNS
            if pattern.search(text)]
    for match in _SECRET_ASSIGNMENT_RE.finditer(text):
        value = match.group(2).lower()
        if any(hint in value for hint in _PLACEHOLDER_HINTS):
            continue
        hits.append("secret-assignment:" + match.group(1).lower())
        break
    return hits


def _reject_secrets(content, action="保存"):
    hits = scan_secrets(content)
    if hits:
        raise FiveFilesError(
            f"内容疑似包含密钥（模式：{', '.join(hits)}），拒绝{action}；"
            "请删掉密钥原文，五件套里不要放凭证", 422,
            detail={"secret_patterns": hits})


def diff_summary(old, new, max_lines=120,
                 max_chars=_PROPOSAL_DIFF_CHARS) -> dict:
    """行级 diff 摘要：{added, removed, changed, preview, diff,
    truncated}（同 diff 摘要形状）。"""
    old_lines = str(old or "").splitlines()
    new_lines = str(new or "").splitlines()
    diff_lines = list(difflib.unified_diff(
        old_lines, new_lines, fromfile="before", tofile="after",
        lineterm=""))
    added = sum(1 for ln in diff_lines
                if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines
                  if ln.startswith("-") and not ln.startswith("---"))
    truncated = False
    shown = diff_lines
    if len(shown) > max_lines:
        shown = shown[:max_lines]
        truncated = True
    preview = "\n".join(shown)
    if len(preview) > max_chars:
        preview = preview[:max_chars]
        truncated = True
    if truncated:
        preview += (f"\n...（diff 已截断，共 {len(diff_lines)} 行，"
                    f"+{added}/-{removed}）")
    return {"added": added, "removed": removed,
            "changed": old_lines != new_lines,
            "preview": preview, "diff": preview,
            "truncated": truncated}


def _version_diff(old, new) -> dict:
    """版本记录用的 diff 摘要：只存计数 + 截断 preview，不存全文。"""
    summary = diff_summary(old, new, max_lines=40,
                           max_chars=_DIFF_PREVIEW_CHARS)
    return {"added": summary["added"], "removed": summary["removed"],
            "changed": summary["changed"],
            "preview": summary["preview"],
            "truncated": summary["truncated"]}


# ---------- 存储 ----------
def store_path(path: str | None = None) -> str:
    return path or os.environ.get("MUSEHUB_FIVE_FILES_FILE",
                                  DEFAULT_STORE_FILE)


def _normalize_store(obj):
    if not isinstance(obj, dict):
        return None
    versions = obj.get("versions", [])
    proposals = obj.get("proposals", [])
    if not isinstance(versions, list) or not isinstance(proposals, list):
        return None
    return {
        "versions": [dict(v) for v in versions if isinstance(v, dict)],
        "proposals": [dict(p) for p in proposals
                      if isinstance(p, dict)],
    }


def _write_store(store: dict, path: str) -> str:
    """原子写 600：同目录临时文件 + fsync + rename。调用方须持锁。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".five-files-", suffix=".tmp",
                               dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2,
                      sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def load_store(path: str | None = None) -> dict:
    """加载版本库 {versions, proposals}（副本）。

    文件不存在视为空库（不落盘，读操作不造文件）；文件存在但
    损坏/结构不对抛 FiveFilesError(500) 且绝不覆盖——版本历史
    和待批提案不能被一次坏读清掉。
    """
    target = store_path(path)
    with _LOCK:
        try:
            with open(target, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return {"versions": [], "proposals": []}
        except (OSError, ValueError) as e:
            raise FiveFilesError(
                f"版本库读取失败（{target}）："
                f"{_sanitize(type(e).__name__)}；未做任何覆盖，"
                "请人工检查该文件", 500) from None
        store = _normalize_store(raw)
        if store is None:
            raise FiveFilesError(
                f"版本库结构不对（{target}，应为 "
                "{versions:[...], proposals:[...]}）；未做任何覆盖",
                500)
        return copy.deepcopy(store)


def save_store(store: dict, path: str | None = None) -> str:
    """整库落盘（归一化后原子写 600），返回实际路径。"""
    target = store_path(path)
    normalized = _normalize_store(store)
    if normalized is None:
        raise FiveFilesError(
            "版本库结构必须是 {versions: [...], proposals: [...]}", 400)
    with _LOCK:
        return _write_store(normalized, target)


def _append_version(entry: dict, path: str | None) -> dict:
    with _LOCK:
        store = load_store(path)
        store["versions"].append(copy.deepcopy(entry))
        store["versions"] = store["versions"][-_VERSIONS_CAP:]
        _write_store(store, store_path(path))
    return copy.deepcopy(entry)


# ---------- fs_client 归一化与错误映射 ----------
def _coerce_content(raw) -> str:
    """fs_client.read 返回值防御性归一化为文本。

    接受 str / bytes / None / dict（content/text/body/file_content/
    result，data 可再嵌一层）。dict 带 ok=False 或 error 抛
    RuntimeError。认不出的形状只报键名不报值。
    """
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        if raw.get("ok") is False or raw.get("error"):
            raise RuntimeError(_sanitize(
                raw.get("error") or "fs read failed"))
        for key in ("content", "text", "body", "file_content", "result"):
            value = raw.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, bytes):
                return value.decode("utf-8", errors="replace")
        data = raw.get("data")
        if isinstance(data, (str, bytes, dict)):
            return _coerce_content(data)
        raise ValueError(
            f"fs read 返回形状无法识别（键: {sorted(raw)[:8]}）")
    raise ValueError(f"fs read 返回类型无法识别: {type(raw).__name__}")


def _coerce_backup_ref(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw or None
    if isinstance(raw, dict):
        if raw.get("ok") is False or raw.get("error"):
            raise RuntimeError(_sanitize(
                raw.get("error") or "fs backup failed"))
        for key in ("backup_ref", "ref", "path", "backup_path", "name"):
            if raw.get(key):
                return str(raw[key])
        return None
    return str(raw)


def _check_write_result(raw) -> None:
    if isinstance(raw, dict) and (raw.get("ok") is False
                                  or raw.get("error")):
        raise RuntimeError(_sanitize(raw.get("error")
                                     or "fs write failed"))


_UNAVAILABLE_HINTS = ("proto_fs_unavailable", "proto_sidecar_disabled",
                      "fs_client 未注入", "未注入", "not configured")


def _fs_error(action, exc) -> FiveFilesError:
    """fs 异常映射：协议未开/未注入 -> 503 占位，其余 -> 502。"""
    message = _sanitize(f"{type(exc).__name__}: {exc}")
    if any(hint in message for hint in _UNAVAILABLE_HINTS):
        return FiveFilesError(
            f"{action}不可用：协议 fs 未开启或未注入（{message}）；"
            "未做任何写入", 503)
    return FiveFilesError(f"{action}失败：{message}", 502)


def _require_fs(fs_client, action="五件套编辑"):
    if fs_client is None:
        raise FiveFilesError(
            f"{action}不可用：fs_client 未注入（协调者需注入协议 fs "
            "客户端且开启协议开关）；未做任何写入", 503)
    return fs_client


def _fs_read(fs_client, worker_id, path, action="读取文件") -> str:
    try:
        return _coerce_content(fs_client.read(worker_id, path))
    except FiveFilesError:
        raise
    except Exception as e:  # noqa: BLE001 - 统一映射状态码
        raise _fs_error(action, e) from None


def _fs_backup(fs_client, worker_id, filename) -> str:
    """先备份并要求拿到可读回的非空 backup_ref，否则不许写。"""
    backup_fn = getattr(fs_client, "backup", None)
    if not callable(backup_fn):
        raise FiveFilesError(
            "fs_client 无 backup 方法，拒绝无备份写入", 503)
    try:
        ref = _coerce_backup_ref(backup_fn(worker_id, filename))
    except FiveFilesError:
        raise
    except Exception as e:  # noqa: BLE001
        raise _fs_error("备份", e) from None
    if not ref:
        raise FiveFilesError(
            "备份未返回 backup_ref，无法保证可回滚，拒绝写入", 502)
    _validate_backup_ref(ref)
    return ref


def _validate_backup_ref(ref) -> str:
    ref = str(ref)
    parts = re.split(r"[/\\]", ref)
    if not ref.strip() or ".." in parts or "\x00" in ref:
        raise FiveFilesError(f"backup_ref 非法，拒绝使用: {ref!r}", 502)
    return ref


def _fs_write(fs_client, worker_id, filename, content) -> None:
    try:
        _check_write_result(fs_client.write(worker_id, filename, content))
    except FiveFilesError:
        raise
    except Exception as e:  # noqa: BLE001
        raise _fs_error("写入文件", e) from None


def _require_confirm(confirm, action):
    if confirm is not True:
        raise FiveFilesError(
            f"{action}需显式 confirm=true；先看 diff 预览再确认", 400)


def _new_version_entry(worker_id, filename, before, after, backup_ref,
                       actor, action, extra=None) -> dict:
    entry = {
        "id": "ver-" + secrets.token_hex(6),
        "worker_id": worker_id,
        "file": filename,
        # sha256 = 备份（写入前）内容的哈希，即回滚目标；
        # result_sha256 = 写入后哈希。两者都记，UI 标注清楚。
        "sha256": sha256_text(before),
        "backup_sha256": sha256_text(before),
        "result_sha256": sha256_text(after),
        "backup_ref": backup_ref,
        "ts": _now_iso(),
        "actor": str(actor or "admin"),
        "action": action,
        "diff": _version_diff(before, after),
    }
    if extra:
        entry.update(extra)
    return entry


def _record_version(entry, path, written_note):
    """版本落盘；失败抛 500 并说明文件已写、备份在哪，不假装。"""
    try:
        return _append_version(entry, path)
    except FiveFilesError:
        raise
    except OSError as e:
        raise FiveFilesError(
            f"版本记录落盘失败（{_sanitize(type(e).__name__)}）；"
            f"{written_note}，backup_ref={entry.get('backup_ref')}",
            500, detail={"backup_ref": entry.get("backup_ref"),
                         "version_id": entry.get("id")}) from None


# ---------- 编辑服务 ----------
def get_file(worker_id, file, fs_client=None) -> dict:
    """读某技师一份五件套原文 + sha256（编辑基线）。

    fs 未注入/协议关抛 FiveFilesError(503)；读失败 502。
    返回 {worker_id, file, content, sha256, size_chars, size_bytes}。
    """
    wid = _validate_worker_id(worker_id)
    name = _validate_file(file)
    client = _require_fs(fs_client, "读取五件套")
    content = _fs_read(client, wid, name)
    return {"worker_id": wid, "file": name, "content": content,
            "sha256": sha256_text(content),
            "size_chars": len(content),
            "size_bytes": len(content.encode("utf-8"))}


def _entry_from_content(wid, name, content):
    return {"worker_id": wid, "file": name, "content": content,
            "sha256": sha256_text(content),
            "size_chars": len(content),
            "size_bytes": len(content.encode("utf-8"))}


def _read_all_uncached(wid, client):
    """五文件一次读全: read_many 单会话并行优先, 否则逐个读。"""
    read_many = getattr(client, "read_many", None)
    files = {}
    if callable(read_many):
        raw = read_many(wid, list(FIVE_FILES)) or {}
        for name in FIVE_FILES:
            item = raw.get(name)
            if isinstance(item, dict) and item.get("ok") is False:
                files[name] = {"file": name, "ok": False,
                               "error": _sanitize(item.get("error")
                                                  or "读取失败")}
            elif isinstance(item, dict) and "content" in item:
                files[name] = {"ok": True, **_entry_from_content(
                    wid, name, str(item["content"] or ""))}
            elif isinstance(item, str):
                files[name] = {"ok": True, **_entry_from_content(
                    wid, name, item)}
            else:
                files[name] = {"file": name, "ok": False,
                               "error": "读取返回形状无法识别"}
        return files
    for name in FIVE_FILES:
        try:
            files[name] = {"ok": True, **get_file(wid, name, client)}
        except FiveFilesError as e:
            files[name] = {"file": name, "ok": False, "error": str(e),
                           "status_code": e.status_code}
    return files


def _cache_store(wid, files):
    with _LOCK:
        _FILE_CACHE[wid] = {"ts": time.monotonic(), "files": files}


def invalidate_file_cache(worker_id=None):
    with _LOCK:
        if worker_id is None:
            _FILE_CACHE.clear()
        else:
            _FILE_CACHE.pop(str(worker_id), None)


def _refresh_cache_bg(wid, client):
    with _LOCK:
        if wid in _CACHE_INFLIGHT:
            return
        _CACHE_INFLIGHT.add(wid)

    def run():
        try:
            files = _read_all_uncached(wid, client)
            if any(f.get("ok") for f in files.values()):
                _cache_store(wid, files)
        except Exception:  # noqa: BLE001 - 后台刷新失败保留旧缓存
            pass
        finally:
            with _LOCK:
                _CACHE_INFLIGHT.discard(wid)

    threading.Thread(target=run, daemon=True,
                     name=f"five-files-refresh-{wid}").start()


def get_all_files(worker_id, fs_client=None, force=False) -> dict:
    """五文件一次返回 {files:{name:entry}, cached, stale, age_s}。

    新鲜缓存直回; 过期缓存先回旧值并后台刷新; 无缓存/force
    同步并行读全并写缓存。fs 未注入抛 503 (同 get_file)。
    """
    wid = _validate_worker_id(worker_id)
    client = _require_fs(fs_client, "读取五件套")
    now = time.monotonic()
    with _LOCK:
        hit = _FILE_CACHE.get(wid)
    if hit and not force:
        age = now - hit["ts"]
        if age < _CACHE_FRESH_S:
            return {"worker_id": wid, "files": hit["files"],
                    "cached": True, "stale": False, "age_s": round(age, 1)}
        if age < _CACHE_STALE_S:
            _refresh_cache_bg(wid, client)
            return {"worker_id": wid, "files": hit["files"],
                    "cached": True, "stale": True, "age_s": round(age, 1)}
    files = _read_all_uncached(wid, client)
    if any(f.get("ok") for f in files.values()):
        _cache_store(wid, files)
    return {"worker_id": wid, "files": files, "cached": False,
            "stale": False, "age_s": 0.0}


def preview_save(worker_id, file, new_content, fs_client=None,
                 base_sha256=None) -> dict:
    """保存前 diff 预览（不写、不备份）：当前 sha、是否与
    base_sha256 冲突、diff 摘要、新内容 sha。密钥模式在此也拦，
    让预览阶段就暴露问题。"""
    wid = _validate_worker_id(worker_id)
    name = _validate_file(file)
    content = _validate_content(new_content, "new_content")
    _reject_secrets(content, "保存")
    client = _require_fs(fs_client, "diff 预览")
    current = _fs_read(client, wid, name)
    current_sha = sha256_text(current)
    base = str(base_sha256 or "").strip().lower() or None
    return {"worker_id": wid, "file": name, "dry_run": True,
            "current_sha256": current_sha,
            "base_sha256": base,
            "conflict": bool(base and base != current_sha),
            "new_sha256": sha256_text(content),
            "changed": current != content,
            "diff": diff_summary(current, content)}


def save_file(worker_id, file, new_content, base_sha256,
              fs_client=None, confirm=False, *, path: str | None = None,
              actor="admin") -> dict:
    """整份保存一份五件套：乐观锁 + confirm + 备份先行 + 回读校验。

    - confirm 不是 True -> 400，什么都不碰。
    - 内容超 200KB / 疑似密钥 -> 400/422，什么都不碰。
    - fs 未注入/协议关 -> 503。
    - base_sha256 缺失 -> 400；与当前文件 sha 不符 -> 409
      （detail 带 current_sha256），不备份不写，防覆盖他人改动。
    - 内容与当前相同 -> ok 且 changed=False，不备份不写不记版本。
    - 备份失败/无 backup_ref -> 502/503，不写。
    - 写后回读 sha 不符 -> 记一条版本（保住 backup_ref 可回滚）
      后抛 502，detail 带 version_id/backup_ref/actual_sha256。
    成功返回 {ok, worker_id, file, changed, sha256（新）, 
    prev_sha256, backup_ref, version, diff}。
    """
    wid = _validate_worker_id(worker_id)
    name = _validate_file(file)
    content = _validate_content(new_content, "new_content")
    _reject_secrets(content, "保存")
    _require_confirm(confirm, "保存五件套")
    base = str(base_sha256 or "").strip().lower()
    if not _SHA256_RE.match(base):
        raise FiveFilesError(
            "base_sha256 必须是读文件时拿到的 64 位 sha256"
            "（乐观锁基线），缺失或格式不对拒绝保存", 400)
    client = _require_fs(fs_client, "保存五件套")
    # 读-查-备-写-回读-记版本全程持锁，防本进程内并发保存
    # 穿过乐观锁检查。
    with _LOCK:
        current = _fs_read(client, wid, name)
        current_sha = sha256_text(current)
        if base != current_sha:
            raise FiveFilesError(
                f"文件已被他人改动：base_sha256={base[:12]}… 与当前 "
                f"{current_sha[:12]}… 不符，拒绝覆盖；请重新读取、"
                "合并后再保存", 409,
                detail={"current_sha256": current_sha,
                        "base_sha256": base})
        if content == current:
            return {"ok": True, "worker_id": wid, "file": name,
                    "changed": False, "written": False,
                    "sha256": current_sha, "prev_sha256": current_sha,
                    "backup_ref": None, "version": None,
                    "diff": diff_summary(current, content),
                    "note": "内容与当前相同，未备份未写"}
        backup_ref = _fs_backup(client, wid, name)
        _fs_write(client, wid, name, content)
        readback = _fs_read(client, wid, name, action="回读校验")
        actual_sha = sha256_text(readback)
        expected_sha = sha256_text(content)
        entry = _new_version_entry(wid, name, current, content,
                                   backup_ref, actor, "save")
        if actual_sha != expected_sha:
            entry["status"] = "readback_failed"
            entry["actual_sha256"] = actual_sha
            _record_version(entry, path,
                            "文件已写入但回读校验不符")
            raise FiveFilesError(
                f"写后回读校验失败：期望 sha {expected_sha[:12]}…，"
                f"实际 {actual_sha[:12]}…；已记版本 {entry['id']}，"
                f"可用 backup_ref={backup_ref} 回滚", 502,
                detail={"version_id": entry["id"],
                        "backup_ref": backup_ref,
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha})
        entry["status"] = "ok"
        version = _record_version(entry, path, "文件已写入并回读校验通过")
        return {"ok": True, "worker_id": wid, "file": name,
                "changed": True, "written": True,
                "sha256": expected_sha, "prev_sha256": current_sha,
                "backup_ref": backup_ref, "version": version,
                "diff": diff_summary(current, content)}


def list_versions(worker_id=None, file=None, path: str | None = None,
                  limit=100) -> list:
    """版本记录（最新在前），可按 worker_id/file 过滤。"""
    wid = _validate_worker_id(worker_id) if worker_id else None
    name = _validate_file(file) if file else None
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(_VERSIONS_CAP, limit))
    versions = load_store(path)["versions"]
    out = [v for v in reversed(versions)
           if (wid is None or str(v.get("worker_id")) == wid)
           and (name is None or v.get("file") == name)]
    return out[:limit]


def get_version(version_id, path: str | None = None):
    vid = str(version_id or "").strip()
    for version in load_store(path)["versions"]:
        if str(version.get("id")) == vid:
            return version
    return None


def rollback(worker_id, file, version_id, fs_client=None,
             confirm=False, *, path: str | None = None,
             actor="admin") -> dict:
    """把文件恢复到某条 version 的备份快照（写入前状态）。

    - confirm 不是 True -> 400。fs 未注入/协议关 -> 503。
    - version 不存在或不属于该 worker/file -> 404。
    - 先读备份并校验 sha 与 version.sha256 一致，不一致（备份
      被改/丢失）-> 502 中止，当前文件不动。
    - 当前已是目标内容 -> ok 且 changed=False，不备份不写。
    - 恢复前先备份当前状态（新 version，action=rollback，
      source_version_id 指向来源），再写、回读校验。
    恢复的是既有快照，不做密钥扫描（快照来自文件原有内容）。
    返回 {ok, worker_id, file, changed, restored_sha256,
    prev_sha256, backup_ref（回滚前备份）, source_version_id,
    version（新记录）, diff}。
    """
    wid = _validate_worker_id(worker_id)
    name = _validate_file(file)
    _require_confirm(confirm, "回滚五件套")
    client = _require_fs(fs_client, "回滚五件套")
    vid = str(version_id or "").strip()
    with _LOCK:
        version = get_version(vid, path)
        if version is None or str(version.get("worker_id")) != wid \
                or version.get("file") != name:
            raise FiveFilesError(
                f"版本不存在或不属于 {wid}/{name}: {vid!r}", 404)
        backup_ref = version.get("backup_ref")
        if not backup_ref:
            raise FiveFilesError(
                f"版本 {vid} 无 backup_ref，无法回滚", 502)
        _validate_backup_ref(backup_ref)
        target = _fs_read(client, wid, str(backup_ref),
                          action="读取备份")
        target_sha = sha256_text(target)
        expected = str(version.get("sha256") or "").lower()
        if expected and target_sha != expected:
            raise FiveFilesError(
                f"备份内容校验失败：version sha {expected[:12]}… 与"
                f"备份实际 {target_sha[:12]}… 不符（备份可能被改或"
                "丢失），中止回滚，当前文件未动", 502,
                detail={"version_id": vid, "backup_ref": backup_ref,
                        "expected_sha256": expected,
                        "actual_sha256": target_sha})
        current = _fs_read(client, wid, name)
        current_sha = sha256_text(current)
        if current == target:
            return {"ok": True, "worker_id": wid, "file": name,
                    "changed": False, "written": False,
                    "restored_sha256": target_sha,
                    "prev_sha256": current_sha, "backup_ref": None,
                    "source_version_id": vid, "version": None,
                    "diff": diff_summary(current, target),
                    "note": "当前已是该版本内容，未备份未写"}
        pre_backup_ref = _fs_backup(client, wid, name)
        _fs_write(client, wid, name, target)
        readback = _fs_read(client, wid, name, action="回读校验")
        actual_sha = sha256_text(readback)
        entry = _new_version_entry(
            wid, name, current, target, pre_backup_ref, actor,
            "rollback", extra={"source_version_id": vid})
        if actual_sha != target_sha:
            entry["status"] = "readback_failed"
            entry["actual_sha256"] = actual_sha
            _record_version(entry, path, "回滚已写入但回读校验不符")
            raise FiveFilesError(
                f"回滚后回读校验失败：期望 {target_sha[:12]}…，实际 "
                f"{actual_sha[:12]}…；已记版本 {entry['id']}，可用 "
                f"backup_ref={pre_backup_ref} 恢复回滚前状态", 502,
                detail={"version_id": entry["id"],
                        "backup_ref": pre_backup_ref,
                        "expected_sha256": target_sha,
                        "actual_sha256": actual_sha})
        entry["status"] = "ok"
        new_version = _record_version(entry, path,
                                      "回滚已写入并回读校验通过")
        return {"ok": True, "worker_id": wid, "file": name,
                "changed": True, "written": True,
                "restored_sha256": target_sha,
                "prev_sha256": current_sha,
                "backup_ref": pre_backup_ref,
                "source_version_id": vid, "version": new_version,
                "diff": diff_summary(current, target)}


# ---------- Soul 提案 ----------
def _clean_text(value, field, max_len, required=True) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise FiveFilesError(f"{field} 不能为空", 400)
    if len(text) > max_len:
        raise FiveFilesError(f"{field} 过长（上限 {max_len} 字）", 400)
    return text


def _public_proposal(proposal: dict, include_text=False) -> dict:
    out = copy.deepcopy(proposal)
    full_text = out.pop("full_text", "")
    out["full_text_chars"] = len(full_text or "")
    if include_text:
        out["full_text"] = full_text
    return out


def submit_proposal(worker_id, title, reason, target_file, full_text,
                    fs_client=None, *, path: str | None = None,
                    actor=None) -> dict:
    """提交 Soul/Agents 修改提案进收件箱（不写文件）。

    - target_file 只允许 SOUL.md/AGENTS.md（soul/agents 别名
      可），其余五件套也拒绝 -> 400。
    - full_text 上限 200KB、疑似密钥 -> 422。
    - diff 对当前文件生成并记 base_sha256；fs 未注入或读失败
      时 diff 对空文件、标 current_unknown=True、base_sha256
      为 None，提案照样入箱（批准时无乐观锁基线，但仍先备份）。
    返回提案记录（含 diff，不含 full_text 回显字段之外的副本；
    full_text 本身在返回里，供提交方核对）。
    """
    wid = _validate_worker_id(worker_id)
    name = _validate_proposal_target(target_file)
    title = _clean_text(title, "title", 200)
    reason = _clean_text(reason, "reason", 2000, required=False)
    content = _validate_content(full_text, "full_text")
    _reject_secrets(content, "提交提案")
    current = ""
    base_sha = None
    current_unknown = True
    note = None
    if fs_client is not None:
        try:
            current = _coerce_content(fs_client.read(wid, name))
            base_sha = sha256_text(current)
            current_unknown = False
        except Exception as e:  # noqa: BLE001 - 读不到不挡提案入箱
            note = ("当前文件读取失败，diff 以空文件为基线："
                    + _sanitize(f"{type(e).__name__}: {e}"))
    else:
        note = "fs_client 未注入，diff 以空文件为基线"
    proposal = {
        "id": "prop-" + secrets.token_hex(6),
        "worker_id": wid,
        "title": title,
        "reason": reason,
        "target_file": name,
        "full_text": content,
        "diff": diff_summary(current, content),
        "base_sha256": base_sha,
        "current_unknown": current_unknown,
        "note": note,
        "status": "pending",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "submitted_by": str(actor or f"worker:{wid}"),
        "decided_at": None,
        "decided_by": None,
        "decision_reason": None,
        "approved_version_id": None,
        "backup_ref": None,
        "result_sha256": None,
    }
    with _LOCK:
        store = load_store(path)
        store["proposals"].append(copy.deepcopy(proposal))
        store["proposals"] = store["proposals"][-_PROPOSALS_CAP:]
        try:
            _write_store(store, store_path(path))
        except OSError as e:
            raise FiveFilesError(
                f"提案落盘失败（{_sanitize(type(e).__name__)}），"
                "提案未入箱", 500) from None
    return copy.deepcopy(proposal)


def list_proposals(status=None, worker_id=None,
                   path: str | None = None, include_text=False,
                   limit=200) -> list:
    """提案列表（最新在前），可按 status/worker_id 过滤。
    默认不回 full_text（只给 full_text_chars）。"""
    wid = _validate_worker_id(worker_id) if worker_id else None
    status = str(status or "").strip().lower() or None
    if status and status not in ("pending", "approved", "rejected"):
        raise FiveFilesError(f"status 非法: {status!r}", 400)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(_PROPOSALS_CAP, limit))
    proposals = load_store(path)["proposals"]
    out = [_public_proposal(p, include_text=include_text)
           for p in reversed(proposals)
           if (status is None or p.get("status") == status)
           and (wid is None or str(p.get("worker_id")) == wid)]
    return out[:limit]


def get_proposal(proposal_id, path: str | None = None,
                 include_text=True):
    pid = str(proposal_id or "").strip()
    for proposal in load_store(path)["proposals"]:
        if str(proposal.get("id")) == pid:
            return _public_proposal(proposal, include_text=include_text)
    return None


def _update_proposal(proposal_id, patch, path) -> dict:
    with _LOCK:
        store = load_store(path)
        for idx, proposal in enumerate(store["proposals"]):
            if str(proposal.get("id")) == str(proposal_id):
                merged = {**proposal, **patch,
                          "updated_at": _now_iso()}
                store["proposals"][idx] = merged
                _write_store(store, store_path(path))
                return copy.deepcopy(merged)
    raise FiveFilesError(f"提案不存在: {proposal_id!r}", 404)


def approve_proposal(proposal_id, fs_client=None, confirm=False, *,
                     path: str | None = None, actor="admin") -> dict:
    """批准提案并写入目标文件：confirm + 乐观锁 + 备份 + 回读。

    - 提案不存在 404；已批准/已拒绝 409（不重复写）。
    - confirm 不是 True -> 400。fs 未注入/协议关 -> 503，
      提案保持 pending。
    - 提交后文件被改过（base_sha256 已知且不符）-> 409，
      提案保持 pending，请重新提案或后台直编合并。
    - 备份失败不写；回读不符记版本后抛 502，提案保持 pending
      并记 last_error。成功标 approved 并关联 version_id。
    返回 {ok, proposal（不含 full_text）, version, backup_ref,
    sha256, prev_sha256, base_unknown}。
    """
    _require_confirm(confirm, "批准提案")
    client = _require_fs(fs_client, "批准提案写入")
    pid = str(proposal_id or "").strip()
    with _LOCK:
        proposal = get_proposal(pid, path, include_text=True)
        if proposal is None:
            raise FiveFilesError(f"提案不存在: {pid!r}", 404)
        if proposal.get("status") != "pending":
            raise FiveFilesError(
                f"提案已{proposal.get('status')}，不能重复批准", 409)
        wid = _validate_worker_id(proposal.get("worker_id"))
        name = _validate_proposal_target(proposal.get("target_file"))
        content = _validate_content(proposal.get("full_text"),
                                    "full_text")
        _reject_secrets(content, "批准写入")
        current = _fs_read(client, wid, name)
        current_sha = sha256_text(current)
        base_sha = proposal.get("base_sha256")
        base_unknown = not base_sha
        if base_sha and str(base_sha).lower() != current_sha:
            raise FiveFilesError(
                f"提案提交后 {name} 已被改动：base "
                f"{str(base_sha)[:12]}… 与当前 {current_sha[:12]}… "
                "不符，拒绝覆盖；提案保持 pending，请重新提案或"
                "后台直编合并", 409,
                detail={"proposal_id": pid,
                        "current_sha256": current_sha,
                        "base_sha256": base_sha})
        if content == current:
            updated = _update_proposal(pid, {
                "status": "approved", "decided_at": _now_iso(),
                "decided_by": str(actor or "admin"),
                "decision_reason": "内容与当前文件相同，无需写入",
                "result_sha256": current_sha}, path)
            return {"ok": True, "changed": False, "written": False,
                    "proposal": _public_proposal(updated),
                    "version": None, "backup_ref": None,
                    "sha256": current_sha, "prev_sha256": current_sha,
                    "base_unknown": base_unknown}
        backup_ref = _fs_backup(client, wid, name)
        _fs_write(client, wid, name, content)
        readback = _fs_read(client, wid, name, action="回读校验")
        actual_sha = sha256_text(readback)
        expected_sha = sha256_text(content)
        entry = _new_version_entry(
            wid, name, current, content, backup_ref, actor,
            "proposal_approve", extra={"proposal_id": pid})
        if actual_sha != expected_sha:
            entry["status"] = "readback_failed"
            entry["actual_sha256"] = actual_sha
            _record_version(entry, path, "提案已写入但回读校验不符")
            _update_proposal(pid, {
                "last_error": f"回读校验失败，版本 {entry['id']}，"
                              f"backup_ref={backup_ref}"}, path)
            raise FiveFilesError(
                f"批准写入后回读校验失败：期望 {expected_sha[:12]}…，"
                f"实际 {actual_sha[:12]}…；提案保持 pending，已记"
                f"版本 {entry['id']} 可回滚", 502,
                detail={"proposal_id": pid,
                        "version_id": entry["id"],
                        "backup_ref": backup_ref,
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha})
        entry["status"] = "ok"
        version = _record_version(entry, path,
                                  "提案已写入并回读校验通过")
        updated = _update_proposal(pid, {
            "status": "approved", "decided_at": _now_iso(),
            "decided_by": str(actor or "admin"),
            "approved_version_id": version["id"],
            "backup_ref": backup_ref,
            "result_sha256": expected_sha, "last_error": None}, path)
        return {"ok": True, "changed": True, "written": True,
                "proposal": _public_proposal(updated),
                "version": version, "backup_ref": backup_ref,
                "sha256": expected_sha, "prev_sha256": current_sha,
                "base_unknown": base_unknown}


def reject_proposal(proposal_id, reason="", *,
                    path: str | None = None, actor="admin") -> dict:
    """拒绝提案（只标状态，不写文件）。已决提案再拒 -> 409。"""
    pid = str(proposal_id or "").strip()
    reason = _clean_text(reason, "reason", 2000, required=False)
    with _LOCK:
        proposal = get_proposal(pid, path, include_text=False)
        if proposal is None:
            raise FiveFilesError(f"提案不存在: {pid!r}", 404)
        if proposal.get("status") != "pending":
            raise FiveFilesError(
                f"提案已{proposal.get('status')}，不能再拒绝", 409)
        updated = _update_proposal(pid, {
            "status": "rejected", "decided_at": _now_iso(),
            "decided_by": str(actor or "admin"),
            "decision_reason": reason or None}, path)
    return {"ok": True, "proposal": _public_proposal(updated)}


# ---------- 协议 fs 客户端 ----------
def _scrub(value):
    """递归去掉疑似凭证键，供 stat 等未知形状回显前清洗。"""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()
                if not re.search(r"(?i)cookie|token|password|secret|auth",
                                 str(k))}
    if isinstance(value, list):
        return [_scrub(v) for v in value[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value[:500] if isinstance(value, str) else value
    return str(value)[:200]


class ProtoFsClient:
    """协议 routes fs.read/fs.write/fs.stat 的 fs_client 实现。

    复用 proto_sidecar 会话复用模式：复合操作嵌套共用、跨操作
    短 TTL 热池，现取 Cookie 不落库不进日志，出错失效重建；
    代理取自 get_workers() 里该技师 cfg 的 proxy（无则直连，
    形状非法绝不悄悄直连——由 proto_sidecar._prepare 把关）。
    开关关（enabled_flag 假 / env PMO_PROTO_SIDECAR（部署侧 MUSEHUB_PROTO_SIDECAR 经桥接等价） 非 1）时在
    取 Cookie 之前就抛错。

    路径映射可配置：path_map {文件名: 协议路径} 优先；否则
    prefix 非空时拼 prefix/文件名（如 "~" -> "~/MEMORY.md"）；
    默认只传文件名。协议实测 body：fs.read {path,offset,len}、
    fs.write {path,content,overwrite,append}；响应仍防御性解析
    （str / {content|text|data|...} / {ok,error} 都认）。
    """

    def __init__(self, fetch_cookies, get_workers=None,
                 gateway_factory=None, enabled_flag=None,
                 prefix=None, path_map=None):
        self._fetch_cookies = fetch_cookies
        self._get_workers = get_workers
        self._gateway_factory = gateway_factory
        self._enabled_flag = enabled_flag
        if prefix is None:
            prefix = os.environ.get("MUSEHUB_FIVE_FILES_FS_PREFIX", "")
        self._prefix = str(prefix or "").rstrip("/")
        self._path_map = dict(path_map or {})

    def map_path(self, path) -> str:
        path = str(path)
        if path in self._path_map:
            return str(self._path_map[path])
        if self._prefix and "/" not in path:
            return f"{self._prefix}/{path}"
        return path

    def _proxy_for(self, worker_id):
        if not callable(self._get_workers):
            return None
        workers = self._get_workers() or {}
        cfg = None
        if isinstance(workers, dict):
            cfg = workers.get(str(worker_id))
            if cfg is None:
                cfg = workers.get(worker_id)
        elif isinstance(workers, (list, tuple)):
            for item in workers:
                if isinstance(item, dict) and str(
                        item.get("worker_id") or item.get("id")) == str(
                        worker_id):
                    cfg = item
                    break
        if isinstance(cfg, dict):
            return __import__("global_proxy").effective_proxy(cfg)
        return None

    @contextmanager
    def _session(self, worker_id):
        """一次协议会话：现取凭证 -> Gateway -> yield call(route, body)。

        backup 的读+写共用同一会话，只取一次 Cookie。异常一律
        脱敏后抛 RuntimeError，凭证不进错误信息。
        """
        import time as _time

        import proto_sidecar as ps

        enabled_flag = self._enabled_flag
        if callable(enabled_flag):
            try:
                enabled_flag = bool(enabled_flag(worker_id))
            except TypeError:
                enabled_flag = bool(enabled_flag())
        with ps.gateway_session(
                worker_id, fetch_cookies=self._fetch_cookies,
                proxy=self._proxy_for(worker_id),
                enabled=enabled_flag,
                gateway_factory=self._gateway_factory) as sess:
            if sess.err is not None:
                err = sess.err
                raise RuntimeError(
                    f"proto_fs_unavailable: {err['status']}: "
                    f"{err.get('fallback_reason') or ''}".strip())
            gw = sess.gw
            secrets_list = sess.secrets

            def call(route, body):
                try:
                    return gw.call_json(route, body=body)
                except Exception as e:  # noqa: BLE001
                    sess.invalidate()
                    raise RuntimeError(ps.sanitize(
                        f"{route} failed: "
                        f"{type(e).__name__}: {e}",
                        secrets_list)) from None

            yield call

    @staticmethod
    def _read_with_call(call, mapped_path) -> str:
        """fs.read 真协议形状（协议实测）：
        body 必须带 offset+len；响应 {text,data_base64,len,eof}。
        按字节 offset 分块读到 eof，data_base64 拼字节后统一解码，
        防中文在分块边界被截断；旧形状响应仍走 _coerce_content。"""
        offset = 0
        chunks = []
        total = 0
        for _ in range(128):
            raw = call("fs.read", {"path": mapped_path,
                                   "offset": offset,
                                   "len": 262144})
            if not isinstance(raw, dict) or "data_base64" not in raw:
                return _coerce_content(raw)
            if raw.get("ok") is False or raw.get("error"):
                raise RuntimeError(_sanitize(
                    raw.get("error") or "fs read failed"))
            try:
                data = base64.b64decode(raw.get("data_base64") or "",
                                        validate=False)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(
                    f"fs read data_base64 解码失败: {type(e).__name__}"
                ) from None
            chunks.append(data)
            total += len(data)
            if total > 16 * 1024 * 1024:
                raise RuntimeError("fs read 文件超过 16MB 上限")
            if raw.get("eof") or not data:
                break
            step = raw.get("len")
            offset += int(step) if isinstance(step, int) and step > 0 \
                else len(data)
        else:
            raise RuntimeError("fs read 分块过多，未读到 eof")
        return b"".join(chunks).decode("utf-8", errors="replace")

    @staticmethod
    def _write_with_call(call, mapped_path, content):
        # fs.write 真协议形状：overwrite+append+create_parent
        # 均为必填（协议逐字段实测）。
        raw = call("fs.write", {"path": mapped_path,
                                "text": str(content),
                                "overwrite": True,
                                "append": False,
                                "create_parent": True})
        _check_write_result(raw)
        return raw

    def read(self, worker_id, path) -> str:
        with self._session(worker_id) as call:
            return self._read_with_call(call, self.map_path(path))

    def read_many(self, worker_id, paths) -> dict:
        """单会话读多文件 {path: {ok, content|error}}。

        一次现取 Cookie/一个 Gateway 串行五读: 五路并行实测
        网关响应超时 (并行实测全超时), 串行同会话
        热池下每读约 0.15 秒, 冷读只付一次现取 Cookie。
        """
        paths = [str(x) for x in paths]
        out = {}
        with self._session(worker_id) as call:
            for path in paths:
                try:
                    out[path] = {"ok": True, "content":
                                 self._read_with_call(
                                     call, self.map_path(path))}
                except Exception as e:  # noqa: BLE001
                    out[path] = {"ok": False,
                                 "error": _sanitize(str(e))}
        return out

    def write(self, worker_id, path, content):
        with self._session(worker_id) as call:
            return self._write_with_call(
                call, self.map_path(path), content)

    def stat(self, worker_id, path):
        with self._session(worker_id) as call:
            raw = call("fs.stat", {"path": self.map_path(path)})
        if isinstance(raw, dict) and (raw.get("ok") is False
                                      or raw.get("error")):
            raise RuntimeError(_sanitize(raw.get("error")
                                         or "fs stat failed"))
        return _scrub(raw)

    def backup(self, worker_id, path) -> str:
        """读原文写到同目录 .bak-<UTC时间戳> 文件，返回备份路径。

        读失败则不写备份、直接抛错——上层据此拒绝写原文件。备份路径基于映射后的路径同目录生成。
        """
        mapped = self.map_path(path)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = f"{mapped}.bak-{stamp}"
        with self._session(worker_id) as call:
            original = self._read_with_call(call, mapped)
            self._write_with_call(call, backup_path, original)
        return backup_path


def proto_fs_client_factory(fetch_cookies, get_workers=None,
                            gateway_factory=None, enabled_flag=None,
                            prefix=None, path_map=None) -> ProtoFsClient:
    """构造协议 fs 客户端（五件套后台 ctx 用）。

    fetch_cookies(worker_id) 现取 Cookie 回调（同 proto_sidecar
    约定）；get_workers() 提供各技师 proxy；gateway_factory 是
    Gateway 类本身（callable(cookies)，同 proto_sidecar 约定，
    生产传 None 惰性 import muse_cli.gateway）；enabled_flag
    None 读 env PMO_PROTO_SIDECAR（部署侧 MUSEHUB_PROTO_SIDECAR 经桥接等价），bool/callable 显式覆盖；
    prefix/path_map 见 ProtoFsClient 路径映射。
    """
    return ProtoFsClient(fetch_cookies, get_workers=get_workers,
                         gateway_factory=gateway_factory,
                         enabled_flag=enabled_flag, prefix=prefix,
                         path_map=path_map)


# ---------- 后台路由 ----------
def _workers_view(get_workers) -> list:
    """get_workers() 防御性归一化为 [{worker_id, label}]（选人用）。"""
    if not callable(get_workers):
        return []
    try:
        workers = get_workers() or {}
    except Exception:  # noqa: BLE001 - 选人列表尽力而为
        return []
    out = []
    if isinstance(workers, dict):
        items = list(workers.items())
    elif isinstance(workers, (list, tuple)):
        items = [(item.get("worker_id") or item.get("id"), item)
                 for item in workers if isinstance(item, dict)]
    else:
        items = []
    for wid, cfg in items:
        if wid is None:
            continue
        label = cfg.get("label") if isinstance(cfg, dict) else None
        out.append({"worker_id": str(wid),
                    "label": str(label or f"{wid}号技师")})
    return out


def register_five_files_admin(app, ctx):
    """把五件套编辑 + Soul 提案路由挂到 sender 的 FastAPI app 上。

    ctx 见模块 docstring。fs 客户端解析顺序：ctx fs_client（实例
    或无参 callable 逐请求现取）> ctx fetch_cookies 经
    proto_fs_client_factory 构造协议客户端 > None
    （读/写/回滚/批准 503 占位，提案提交 diff 对空并标注，
    提案列表/拒绝不受影响）。返回 {store_file, fs_configured}。
    路由是同步 def，FastAPI 放线程池跑，不堵事件循环。
    """
    from fastapi import Body, Header, HTTPException

    check_session = ctx["check_session"]
    get_workers = ctx.get("get_workers")
    store = (ctx.get("five_files_file") or ctx.get("versions_file")
             or ctx.get("store_path"))
    actor = str(ctx.get("actor") or "admin")
    check_worker_auth = ctx.get("check_worker_auth")
    injected = ctx.get("fs_client") or ctx.get("five_files_fs_client")
    proto_client = None
    if injected is None and callable(ctx.get("fetch_cookies")):
        try:
            proto_client = proto_fs_client_factory(
                ctx["fetch_cookies"], get_workers=get_workers,
                gateway_factory=ctx.get("gateway_factory"),
                enabled_flag=ctx.get("proto_enabled",
                                     ctx.get("enabled_flag")),
                prefix=ctx.get("fs_prefix"),
                path_map=ctx.get("fs_path_map"))
        except Exception:  # noqa: BLE001 - 构造失败按未注入 503 占位
            proto_client = None

    def resolve_fs_client():
        if injected is not None:
            if hasattr(injected, "read"):
                return injected
            if callable(injected):
                return injected()
            return injected
        return proto_client

    def auth(authorization):
        if check_session(authorization) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    def fail(exc: FiveFilesError):
        raise HTTPException(status_code=exc.status_code,
                            detail=str(exc))

    def body_obj(payload):
        if payload is None:
            return {}
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400,
                                detail="请求体必须是 JSON 对象")
        return payload

    def proposal_submit_actor(authorization, worker_id):
        """提案提交鉴权：worker 鉴权优先，失败回退后台 session。

        返回 actor 名。check_worker_auth 返回技师 id 字符串时与
        提交的 worker_id 绑定校验（不符 403，不回退——身份明确
        但越权）；返回 True 通用放行；False/抛 401 回退 session。
        """
        if callable(check_worker_auth):
            try:
                params = inspect.signature(
                    check_worker_auth).parameters
                positional = [p for p in params.values()
                              if p.kind in (p.POSITIONAL_ONLY,
                                            p.POSITIONAL_OR_KEYWORD)]
                if len(positional) >= 2:
                    result = check_worker_auth(authorization, worker_id)
                else:
                    result = check_worker_auth(authorization)
            except HTTPException as e:
                if e.status_code != 401:
                    raise
                result = False
            if isinstance(result, str) and result:
                if str(result) != str(worker_id):
                    raise HTTPException(
                        status_code=403,
                        detail="worker 鉴权身份与提案 worker_id 不符")
                return f"worker:{result}"
            if result is True:
                return f"worker:{worker_id}"
        auth(authorization)
        return actor

    @app.get("/admin/api/five-files")
    def five_files_root(authorization: str | None = Header(
            default=None)):
        auth(authorization)
        return {"ok": True, "workers": _workers_view(get_workers),
                "files": list(FIVE_FILES),
                "proposal_target_files": list(PROPOSAL_TARGET_FILES),
                "max_content_bytes": MAX_CONTENT_BYTES,
                "fs_configured": resolve_fs_client() is not None}

    # versions 具体路径先于 {file} 注册，避免被参数路由抢匹配。
    @app.get("/admin/api/five-files/{worker_id}/versions")
    def five_files_worker_versions(
            worker_id: str, file: str | None = None, limit: int = 100,
            authorization: str | None = Header(default=None)):
        auth(authorization)
        try:
            versions = list_versions(worker_id, file, path=store,
                                     limit=limit)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, "worker_id": worker_id, "file": file,
                "versions": versions}

    @app.post("/admin/api/five-files/{worker_id}/rollback")
    def five_files_worker_rollback(
            worker_id: str, payload: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        auth(authorization)
        payload = body_obj(payload)
        try:
            result = rollback(worker_id, payload.get("file"),
                              payload.get("version_id"),
                              fs_client=resolve_fs_client(),
                              confirm=payload.get("confirm"),
                              path=store, actor=actor)
            invalidate_file_cache(worker_id)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, **result}

    @app.get("/admin/api/five-files/{worker_id}")
    def five_files_list(worker_id: str, full: int = 0,
                        force: int = 0,
                        authorization: str | None = Header(
                            default=None)):
        auth(authorization)
        try:
            wid = _validate_worker_id(worker_id)
        except FiveFilesError as e:
            fail(e)
        client = resolve_fs_client()
        if client is None:
            raise HTTPException(
                status_code=503,
                detail="fs_client 未注入，五件套预览不可用"
                       "（协调者需注入协议 fs 客户端并开启协议开关）")
        try:
            bulk = get_all_files(wid, client, force=bool(force))
        except FiveFilesError as e:
            fail(e)
        entries = []
        for name in FIVE_FILES:
            got = bulk["files"].get(name) or {}
            if got.get("ok"):
                entry = {
                    "file": name, "ok": True,
                    "sha256": got["sha256"],
                    "size_chars": got["size_chars"],
                    "size_bytes": got["size_bytes"],
                    "preview": got["content"][:_LIST_PREVIEW_CHARS],
                    "truncated": len(got["content"])
                    > _LIST_PREVIEW_CHARS,
                    "error": None}
                if full:
                    entry["content"] = got["content"]
                entries.append(entry)
            else:
                entries.append({"file": name, "ok": False,
                                "sha256": None, "size_chars": None,
                                "size_bytes": None, "preview": None,
                                "truncated": False,
                                "error": got.get("error") or "读取失败",
                                "status_code": got.get("status_code")})
        return {"ok": all(e["ok"] for e in entries),
                "worker_id": wid, "files": entries,
                "cached": bulk["cached"], "stale": bulk["stale"],
                "age_s": bulk["age_s"],
                "fs_configured": True}

    @app.get("/admin/api/five-files/{worker_id}/{file}/versions")
    def five_files_versions(
            worker_id: str, file: str, limit: int = 100,
            authorization: str | None = Header(default=None)):
        auth(authorization)
        try:
            versions = list_versions(worker_id, file, path=store,
                                     limit=limit)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, "worker_id": worker_id, "file": file,
                "versions": versions}

    @app.get("/admin/api/five-files/{worker_id}/{file}")
    def five_files_get(worker_id: str, file: str,
                       authorization: str | None = Header(
                           default=None)):
        auth(authorization)
        try:
            _validate_file(file)
            bulk = get_all_files(worker_id, resolve_fs_client())
            got = bulk["files"].get(file) or {}
            if not got.get("ok"):
                raise FiveFilesError(got.get("error") or "读取失败",
                                     got.get("status_code") or 502)
            result = {k: v for k, v in got.items() if k != "ok"}
            result["cached"] = bulk["cached"]
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, **result}

    @app.post("/admin/api/five-files/{worker_id}/{file}/save")
    def five_files_save(worker_id: str, file: str,
                        payload: dict | None = Body(default=None),
                        authorization: str | None = Header(
                            default=None)):
        auth(authorization)
        payload = body_obj(payload)
        content = payload.get("content", payload.get("new_content"))
        try:
            if payload.get("dry_run") is True:
                result = preview_save(
                    worker_id, file, content,
                    fs_client=resolve_fs_client(),
                    base_sha256=payload.get("base_sha256"))
            else:
                result = save_file(
                    worker_id, file, content,
                    payload.get("base_sha256"),
                    fs_client=resolve_fs_client(),
                    confirm=payload.get("confirm"),
                    path=store, actor=actor)
            if payload.get("dry_run") is not True:
                invalidate_file_cache(worker_id)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, **result}

    @app.post("/admin/api/five-files/{worker_id}/{file}/rollback")
    def five_files_rollback(
            worker_id: str, file: str,
            payload: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        auth(authorization)
        payload = body_obj(payload)
        try:
            result = rollback(worker_id, file,
                              payload.get("version_id"),
                              fs_client=resolve_fs_client(),
                              confirm=payload.get("confirm"),
                              path=store, actor=actor)
            invalidate_file_cache(worker_id)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, **result}

    @app.get("/admin/api/soul-proposals")
    def soul_proposals_list(status: str | None = None,
                            worker_id: str | None = None,
                            authorization: str | None = Header(
                                default=None)):
        auth(authorization)
        try:
            proposals = list_proposals(status=status,
                                       worker_id=worker_id, path=store)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, "proposals": proposals,
                "pending": sum(1 for p in proposals
                               if p.get("status") == "pending")}

    @app.post("/admin/api/soul-proposals")
    def soul_proposals_submit(
            payload: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        payload = body_obj(payload)
        submit_actor = proposal_submit_actor(
            authorization, payload.get("worker_id"))
        try:
            proposal = submit_proposal(
                payload.get("worker_id"), payload.get("title"),
                payload.get("reason"), payload.get("target_file"),
                payload.get("full_text", payload.get("content")),
                fs_client=resolve_fs_client(), path=store,
                actor=submit_actor)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True,
                "proposal": _public_proposal(proposal)}

    @app.get("/admin/api/soul-proposals/{proposal_id}")
    def soul_proposals_get(proposal_id: str,
                           authorization: str | None = Header(
                               default=None)):
        auth(authorization)
        proposal = get_proposal(proposal_id, path=store,
                                include_text=True)
        if proposal is None:
            raise HTTPException(status_code=404, detail="提案不存在")
        return {"ok": True, "proposal": proposal}

    @app.post("/admin/api/soul-proposals/{proposal_id}/approve")
    def soul_proposals_approve(
            proposal_id: str,
            payload: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        auth(authorization)
        payload = body_obj(payload)
        try:
            result = approve_proposal(
                proposal_id, fs_client=resolve_fs_client(),
                confirm=payload.get("confirm"), path=store,
                actor=actor)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, **result}

    @app.post("/admin/api/soul-proposals/{proposal_id}/reject")
    def soul_proposals_reject(
            proposal_id: str,
            payload: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        auth(authorization)
        payload = body_obj(payload)
        try:
            result = reject_proposal(proposal_id,
                                     payload.get("reason") or "",
                                     path=store, actor=actor)
        except FiveFilesError as e:
            fail(e)
        return {"ok": True, **result}

    return {"store_file": store_path(store),
            "fs_configured": resolve_fs_client() is not None}


# ---------- 后台 UI 片段 ----------
