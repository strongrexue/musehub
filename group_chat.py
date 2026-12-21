"""群聊: 多成员房间 + 每人专用旁聊 + 自动群上下文 + 转派单。

各账号没有原生共同会话, 群专用旁聊只是后台通道。成员被
@ / 指挥官派活时, 系统自动带当前群状态、项目确认单、结论、
指挥官轮次、附件索引和其水位后的群消息, 老板/领队不用手动
复述上下文; 回复统一回填群里。不 @ 不触发任何人。
Cookie 现取现用不落盘, 本模块不接触 Cookie。
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone

log = logging.getLogger(__name__)

try:
    from fastapi import Body, Header, HTTPException, Request
    from fastapi.responses import FileResponse, HTMLResponse
except Exception:  # pragma: no cover - 纯逻辑测试无 fastapi
    Body = Header = HTTPException = Request = None  # type: ignore
    FileResponse = HTMLResponse = None  # type: ignore

_LOCK = threading.RLock()
_ENSURE_LOCKS = {}
_ENSURE_LOCKS_GUARD = threading.Lock()
_MAX_GROUPS = 100
_MAX_MESSAGES = 2000
_MAX_UPLOAD = 100 * 1024 * 1024
# 群媒体流式票据 (老板 2026-12-21 根治视频黑屏): img/video
# 不能带 Bearer, 旧版前端逐个整包下载 blob 才赋值, 群里
# 几百 MB 媒体排队把最新视频堵成黑屏 0:00。改短期 HMAC
# 票据直连 FileResponse (Range 流式), 只认本群文件。
_GROUP_TICKET_TTL = 6 * 3600
_GROUP_TICKET_SECRET = None


def _group_ticket_secret():
    global _GROUP_TICKET_SECRET
    if _GROUP_TICKET_SECRET:
        return _GROUP_TICKET_SECRET
    path = os.environ.get(
        "PMO_GROUP_TICKET_SECRET_FILE",
        "/svcdata/group-ticket-secret.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            _GROUP_TICKET_SECRET = value
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except FileExistsError:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip() or value
        except OSError:
            pass
    except OSError:
        pass  # 落盘失败用进程内密钥, 发票验票同进程仍通
    _GROUP_TICKET_SECRET = value
    return value


def make_group_file_ticket(gid, ttl=_GROUP_TICKET_TTL, now=None):
    exp = int((time.time() if now is None else now) + ttl)
    sig = hmac.new(_group_ticket_secret().encode(),
                   f"group-file\n{gid}\n{exp}".encode(),
                   hashlib.sha256).hexdigest()
    return f"v1.{exp}.{sig}", exp


def verify_group_file_ticket(gid, ticket, now=None):
    parts = str(ticket or "").split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    expected = hmac.new(_group_ticket_secret().encode(),
                        f"group-file\n{gid}\n{exp}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[2]):
        return False
    return exp > (time.time() if now is None else now)
# 成员直通群聊的自动上下文预算。旧版只带最近 20 条, 长项目
# 很容易丢掉前置决定; 现在按条数+字符双上限带足增量, 同时
# 每轮都附当前状态快照。专用旁聊保留已注入历史, 不必每轮
# 把整群从头重发。
_CONTEXT_MAX_MESSAGES = 120
_CONTEXT_MAX_CHARS = 36000
_CONTEXT_MSG_CHARS = 4000


def _store_path():
    return (os.environ.get("MUSEHUB_GROUP_CHAT_FILE")
            or os.environ.get("PMO_GROUP_CHAT_FILE")
            or "/svcdata/group-chats.json")


def _load():
    try:
        with open(_store_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(
                data.get("groups"), list):
            return data
    except Exception:
        pass
    return {"groups": []}


def _save(data):
    path = _store_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _find(data, gid):
    for g in data["groups"]:
        if g.get("id") == gid and not g.get("deleted"):
            return g
    return None


_WIDGET_TOKEN_RE = re.compile(
    r"\[\[hatch_widget:([^\]]*)\]\]")


def _widget_ids(text):
    return [m.strip() for m in _WIDGET_TOKEN_RE.findall(
        str(text or "")) if m.strip()]


def _clean_widget_text(text):
    """群正文永不露官方 widget 标记原文。

    选项标签单独存 message.options 渲染按钮; 标记只保留
    widget id 供历史回填匹配, 不进气泡/上下文/派单解析。
    """
    return _WIDGET_TOKEN_RE.sub("", str(text or "")).strip()


def _clean_options(options):
    out = []
    for opt in options or []:
        label = None
        if isinstance(opt, str):
            label = opt
        elif isinstance(opt, dict):
            label = (opt.get("label") or opt.get("text")
                     or opt.get("value"))
        if isinstance(label, str) and label.strip() \
                and label.strip() not in out:
            out.append(label.strip()[:2000])
    return out[:8]


# ── 群文件目录 (2026-12-20 老板定: 用群聊名, 不用群 ID) ──
# 服务器 落点 deliveries/群聊/<群聊名>/。目录名存群记录 file_dir,
# 同名群依次加「（2）」等后缀隔离; 群改名时目录随之迁移,
# 消息附件 nas_rel_path 同步更新。旧版 deliveries/群聊/<群ID>/
# 在服务启动/首次取目录时自动迁移合并, 不丢文件。
_GROUP_DIR_CACHE = {}


def _safe_group_dir_name(title):
    """群名 -> 可作目录名的名字 (保留中文/空格, 去路径危险字符)。"""
    name = str(title or "").strip()
    name = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|]+", "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:80].strip(" .") or "群聊"


def _legacy_group_dir(gid):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_",
                  str(gid or "")).strip("._")[:80]
    return safe or "unknown"


def _allocate_group_dir_name(title, used):
    base = _safe_group_dir_name(title)
    if base not in used:
        return base
    n = 2
    while f"{base}（{n}）" in used:
        n += 1
    return f"{base}（{n}）"


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _valid_dir_component(name):
    """单层目录名校验: 拒路径穿越/分隔符/空名 (file_dir 来自
    存量 JSON, 不能直接拼路径删/迁)。"""
    name = str(name or "")
    return bool(name) and name not in (".", "..") and \
        "/" not in name and "\\" not in name and \
        "\x00" not in name and \
        os.path.basename(name) == name


def _valid_stored_name(name):
    return _valid_dir_component(name) and \
        not str(name).startswith(".")


def _declared_sha(att):
    value = str((att or {}).get("sha256") or "").strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


_MEDIA_EXT_BY_KIND = {
    "image": ("png", "jpg", "jpeg", "gif", "webp", "bmp",
              "svg", "avif"),
    "video": ("mp4", "mov", "webm", "mkv", "m4v"),
    "audio": ("mp3", "wav", "m4a", "ogg", "flac", "aac",
              "opus"),
}


def _att_kind_name(name):
    if re.match(r"voice-\d+s\.", str(name or ""), re.I):
        return "audio"
    ext = str(name or "").rsplit(".", 1)[-1].lower() \
        if "." in str(name or "") else ""
    for kind, exts in _MEDIA_EXT_BY_KIND.items():
        if ext in exts:
            return kind
    return "file"


def _is_attachment_dict(node):
    if not isinstance(node, dict):
        return False
    if not (node.get("stored_name") or node.get("source_key")
            or node.get("nas_rel_path")):
        return False
    return bool(node.get("name") or node.get("stored_name")
                or node.get("rel_path"))


def _iter_attachment_dicts(node, _seen=None):
    """递归找群记录里所有附件引用 (消息/轮次 task_atts/
    attachment_orphans 等), 同一 dict 只出一次。"""
    if _seen is None:
        _seen = set()
    if isinstance(node, dict):
        if id(node) in _seen:
            return
        _seen.add(id(node))
        if _is_attachment_dict(node):
            yield node
        for value in node.values():
            yield from _iter_attachment_dicts(value, _seen)
    elif isinstance(node, (list, tuple)):
        if id(node) in _seen:
            return
        _seen.add(id(node))
        for value in node:
            yield from _iter_attachment_dicts(value, _seen)


def _group_stored_names(g):
    return {str(a.get("stored_name"))
            for a in _iter_attachment_dicts(g)
            if _valid_stored_name(a.get("stored_name"))}


def _att_rel_key(att):
    rel = str((att or {}).get("rel_path") or "").strip()
    rel = rel.replace("\\", "/")
    if rel.startswith("sandbox://"):
        rel = rel[len("sandbox://"):]
    rel = rel.lstrip("/")
    wid = str((att or {}).get("worker_id") or "")
    return (wid, rel.lower()) if wid and rel else None


def _repair_attachment_refs(g, good_items):
    """同 source_key/成员+rel_path/同 stored 的旧引用按已落盘
    真实元数据修复 (补 stored_name/size/sha, 清 stale error)。
    返回修复条数; 调用方负责保存 g 所在 data。"""
    good = [a for a in good_items or []
            if isinstance(a, dict) and a.get("stored_name")
            and not a.get("error")]
    if not good or not isinstance(g, dict):
        return 0
    gid = str(g.get("id") or "")
    changed = 0
    for ref in _iter_attachment_dicts(g):
        match = None
        for item in good:
            if ref is item:
                match = None
                break
            if item.get("source_key") and \
                    ref.get("source_key") == item["source_key"]:
                match = item
                break
            rel_key = _att_rel_key(item)
            if rel_key and _att_rel_key(ref) == rel_key:
                match = item
                break
            if ref.get("stored_name") == item["stored_name"] \
                    and str(ref.get("group_id") or "") in \
                    ("", gid):
                match = item
                break
        if not match:
            continue
        before = dict(ref)
        for key in ("stored_name", "size", "sha256",
                    "group_id", "nas_rel_path", "source_key"):
            if match.get(key) not in (None, ""):
                ref[key] = match[key]
        if not ref.get("name") and match.get("name"):
            ref["name"] = match["name"]
        if not ref.get("kind") and match.get("kind"):
            ref["kind"] = match["kind"]
        ref.pop("error", None)
        if ref != before:
            changed += 1
    return changed


def _copy_group_ref_files(src, dst, g):
    """共享目录迁移/改名时只复制本群引用文件, 不搬走共享目录。
    返回 {旧 stored: 新 stored} (同名异内容冲突时)。"""
    renamed = {}
    if not os.path.isdir(src) or os.path.islink(src):
        return renamed
    os.makedirs(dst, exist_ok=True)
    for name in sorted(_group_stored_names(g)):
        sp = os.path.join(src, name)
        if not os.path.isfile(sp) or os.path.islink(sp):
            continue
        dp = os.path.join(dst, name)
        if os.path.lexists(dp):
            if os.path.isfile(dp) and not os.path.islink(dp) \
                    and os.path.getsize(sp) == \
                    os.path.getsize(dp) and \
                    _file_sha256(sp) == _file_sha256(dp):
                continue
            stem, ext = os.path.splitext(name)
            cand = f"{stem}-冲突-{_file_sha256(sp)[:8]}{ext}"
            n = 2
            while os.path.lexists(os.path.join(dst, cand)):
                cand = f"{stem}-冲突-{_file_sha256(sp)[:8]}-{n}{ext}"
                n += 1
            dp = os.path.join(dst, cand)
            renamed[name] = cand
        part = dp + ".part-" + uuid.uuid4().hex[:6]
        with open(sp, "rb") as fh, open(part, "wb") as out:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                out.write(chunk)
        os.replace(part, dp)
        try:
            os.chmod(dp, 0o600)
        except OSError:
            pass
    return renamed


def _move_group_dir(src, dst):
    """把旧群目录迁到新目录; 同名冲突保留两份。

    返回 {旧 stored_name: 新 stored_name} (仅顶层文件改名时),
    供同步附件引用。内容相同的文件去重, 不覆盖不同内容。
    """
    renamed = {}
    if not src or not dst or os.path.abspath(src) == \
            os.path.abspath(dst) or not os.path.lexists(src):
        return renamed
    if not os.path.isdir(src) or os.path.islink(src):
        raise OSError(f"群目录源不是目录: {src}")
    if not os.path.lexists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(src, dst)
        return renamed
    if not os.path.isdir(dst) or os.path.islink(dst):
        raise OSError(f"群目录目标不是目录: {dst}")

    def merge(sdir, ddir, top=False):
        for name in sorted(os.listdir(sdir)):
            sp = os.path.join(sdir, name)
            dp = os.path.join(ddir, name)
            if os.path.isdir(sp) and not os.path.islink(sp):
                if os.path.lexists(dp) and (
                        not os.path.isdir(dp)
                        or os.path.islink(dp)):
                    stem, ext = os.path.splitext(name)
                    dp = os.path.join(ddir, f"{stem}-冲突{ext}")
                    n = 2
                    while os.path.lexists(dp):
                        dp = os.path.join(
                            ddir, f"{stem}-冲突{n}{ext}")
                        n += 1
                os.makedirs(dp, exist_ok=True)
                merge(sp, dp)
                os.rmdir(sp)
                continue
            if not os.path.lexists(dp):
                os.rename(sp, dp)
                continue
            if os.path.isfile(sp) and os.path.isfile(dp) \
                    and not os.path.islink(sp) \
                    and not os.path.islink(dp) \
                    and os.path.getsize(sp) == os.path.getsize(dp) \
                    and _file_sha256(sp) == _file_sha256(dp):
                os.unlink(sp)
                continue
            stem, ext = os.path.splitext(name)
            suffix = ""
            if os.path.isfile(sp) and not os.path.islink(sp):
                suffix = "-" + _file_sha256(sp)[:8]
            cand = f"{stem}-冲突{suffix}{ext}"
            n = 2
            while os.path.lexists(os.path.join(ddir, cand)):
                cand = f"{stem}-冲突{suffix}-{n}{ext}"
                n += 1
            os.rename(sp, os.path.join(ddir, cand))
            if top:
                renamed[name] = cand

    merge(src, dst, top=True)
    os.rmdir(src)
    return renamed


def _update_group_attachment_paths(g, dirname, renamed=None):
    renamed = renamed or {}
    gid = str(g.get("id") or "")

    def walk(node):
        if isinstance(node, dict):
            stored = os.path.basename(
                str(node.get("stored_name") or ""))
            owner = str(node.get("group_id") or "")
            rel = str(node.get("nas_rel_path") or "")
            if stored and (not owner or owner == gid) and (
                    owner == gid or rel.startswith("群聊/")):
                stored = renamed.get(stored, stored)
                node["stored_name"] = stored
                node["group_id"] = gid
                node["nas_rel_path"] = f"群聊/{dirname}/{stored}"
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(g)


def migrate_group_file_dirs(deliveries_dir):
    """旧群 ID 目录迁到群聊名目录; 返回 {gid: 目录名}。

    只处理现行群: 已 deleted 群由启动 purge / 解散接口硬
    清除, 迁移不给它占目录名、不搬它的文件 (旧版已删同名
    群占名, 现行群被挤到「（2）」)。两现行群已共享同一
    file_dir 时保留共享, 不把共享目录整体搬走。"""
    if not deliveries_dir:
        return {}
    root = os.path.join(deliveries_dir, "群聊")
    with _LOCK:
        data = _load()
        groups = [g for g in data.get("groups") or []
                  if isinstance(g, dict) and g.get("id")
                  and not g.get("deleted")]
        used, assigned = set(), {}
        for g in groups:
            cur = str(g.get("file_dir") or "")
            if cur and _valid_dir_component(cur) and \
                    cur == _safe_group_dir_name(cur):
                # 已有目录名 (含多群共享) 原样保留。
                assigned[str(g["id"])] = cur
                used.add(cur)
        for g in groups:
            gid = str(g["id"])
            if gid not in assigned:
                assigned[gid] = _allocate_group_dir_name(
                    g.get("title"), used)
                used.add(assigned[gid])
        changed = False
        for g in groups:
            gid = str(g["id"])
            dirname = assigned[gid]
            dst = os.path.join(root, dirname)
            shared_dirs = {d for other, d in assigned.items()
                           if other != gid}
            sources = []
            for old in (_legacy_group_dir(gid),
                        str(g.get("file_dir") or "")):
                if old and old != dirname and \
                        _valid_dir_component(old) and \
                        old not in sources:
                    sources.append(old)
            renamed = {}
            for old in sources:
                src = os.path.join(root, old)
                if old in shared_dirs:
                    # 源目录仍被其他群用: 只复制本群引用文件。
                    renamed.update(_copy_group_ref_files(
                        src, dst, g))
                else:
                    renamed.update(_move_group_dir(src, dst))
            os.makedirs(dst, exist_ok=True)
            if g.get("file_dir") != dirname:
                g["file_dir"] = dirname
                changed = True
            before = json.dumps(g, ensure_ascii=False,
                                sort_keys=True)
            _update_group_attachment_paths(g, dirname, renamed)
            if json.dumps(g, ensure_ascii=False,
                          sort_keys=True) != before:
                changed = True
        if changed:
            _save(data)
        return assigned


def group_file_dir_name(gid, deliveries_dir=None):
    """取群文件目录名; 有 deliveries_dir 时先完成旧目录迁移。"""
    gid = str(gid or "")
    if deliveries_dir:
        try:
            st = os.stat(_store_path())
            key = (_store_path(), str(deliveries_dir),
                   st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key and key in _GROUP_DIR_CACHE:
            return _GROUP_DIR_CACHE[key].get(
                gid, _legacy_group_dir(gid))
        assigned = migrate_group_file_dirs(deliveries_dir)
        if key:
            try:
                st = os.stat(_store_path())
                key = (_store_path(), str(deliveries_dir),
                       st.st_mtime_ns, st.st_size)
            except OSError:
                key = None
            if key:
                _GROUP_DIR_CACHE.clear()
                _GROUP_DIR_CACHE[key] = assigned
        if gid in assigned:
            return assigned[gid]
    data = _load()
    for g in data.get("groups") or []:
        if str(g.get("id") or "") == gid:
            cur = str(g.get("file_dir") or "")
            return cur if _valid_dir_component(cur) else \
                _safe_group_dir_name(g.get("title"))
    return _legacy_group_dir(gid)


def _rename_group_file_dir(data, g, deliveries_dir, new_title):
    """群改名时同步迁移文件目录 (调用方持 _LOCK 并负责保存)。

    旧目录被其他群共享时只复制本群引用文件到新目录, 共享
    目录与他群文件原地不动。"""
    if not deliveries_dir:
        g["file_dir"] = _safe_group_dir_name(new_title)
        return g["file_dir"]
    root = os.path.join(deliveries_dir, "群聊")
    others = [x for x in data.get("groups") or []
              if isinstance(x, dict) and x is not g]
    used = {str(x.get("file_dir") or "") for x in others}
    used.discard("")
    dirname = _allocate_group_dir_name(new_title, used)
    dst = os.path.join(root, dirname)
    shared_dirs = {str(x.get("file_dir") or "") for x in others}
    shared_dirs |= {_legacy_group_dir(x.get("id"))
                    for x in others if x.get("id")}
    renamed = {}
    for old in (_legacy_group_dir(g.get("id")),
                str(g.get("file_dir") or "")):
        if not old or old == dirname or \
                not _valid_dir_component(old):
            continue
        src = os.path.join(root, old)
        if old in shared_dirs:
            renamed.update(_copy_group_ref_files(src, dst, g))
        else:
            renamed.update(_move_group_dir(src, dst))
    os.makedirs(dst, exist_ok=True)
    g["file_dir"] = dirname
    _update_group_attachment_paths(g, dirname, renamed)
    _GROUP_DIR_CACHE.clear()
    return dirname


# ── 群硬清除 (老板 2026-12-21: 旧群只要解散就清除) ──
def _delete_tree_no_follow(path):
    """递归删目录树, 永不跟随 symlink (链接只删链接本身)。
    返回 (删文件数, 错误列表)。"""
    files, errors = 0, []
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            os.unlink(path)
            return 1, errors
        for entry in list(os.scandir(path)):
            sub_files, sub_errors = _delete_tree_no_follow(
                entry.path)
            files += sub_files
            errors.extend(sub_errors)
        os.rmdir(path)
    except OSError as e:
        errors.append(f"{path}: {e}")
    return files, errors


def _purge_group_dirs(targets, remaining, deliveries_dir):
    """删被清除群的 服务器 群目录 + legacy ID 目录。

    同名/共享 file_dir、或目录仍被其他群引用时, 绝不删整
    目录, 只删本群独有引用文件; 他群引用文件与无引用文件
    原地保留。非法目录名 (路径穿越) 与 symlink 根一律不碰
    目标。"""
    report = {"dirs_deleted": [], "files_deleted": 0,
              "shared_dirs": [], "skipped": []}
    if not deliveries_dir:
        report["skipped"].append(
            {"reason": "no_deliveries_dir"})
        return report
    root = os.path.join(deliveries_dir, "群聊")
    if os.path.islink(root):
        report["skipped"].append(
            {"dir": "群聊", "reason": "root_symlink"})
        return report
    protected_dirs = set()
    for g in remaining:
        cur = str(g.get("file_dir") or "")
        if _valid_dir_component(cur):
            protected_dirs.add(cur)
        if g.get("id"):
            protected_dirs.add(_legacy_group_dir(g["id"]))
    protected_stored = set()
    for g in remaining:
        protected_stored |= _group_stored_names(g)
    # 他群引用指向被删群目录的文件: 该目录按共享处理。
    target_ids = {str(g.get("id") or "") for g in targets}
    ref_protected_dirs = set()
    for g in remaining:
        for att in _iter_attachment_dicts(g):
            rel = str(att.get("nas_rel_path") or "")
            parts = rel.split("/")
            if len(parts) == 3 and parts[0] == "群聊" and \
                    _valid_dir_component(parts[1]):
                ref_protected_dirs.add(parts[1])
            if str(att.get("group_id") or "") in target_ids:
                for t in targets:
                    if str(t.get("id") or "") == \
                            str(att.get("group_id") or ""):
                        cur = str(t.get("file_dir") or "")
                        if _valid_dir_component(cur):
                            ref_protected_dirs.add(cur)
                        ref_protected_dirs.add(
                            _legacy_group_dir(t.get("id")))
    candidates = {}
    for g in targets:
        cur = str(g.get("file_dir") or "")
        if cur and not _valid_dir_component(cur):
            report["skipped"].append({
                "group_id": str(g.get("id") or ""),
                "dir": cur, "reason": "invalid_dir_name"})
        elif cur:
            candidates.setdefault(cur, []).append(g)
        legacy = _legacy_group_dir(g.get("id"))
        candidates.setdefault(legacy, []).append(g)
    for dirname, owners in candidates.items():
        path = os.path.join(root, dirname)
        if not os.path.lexists(path):
            continue
        shared = dirname in protected_dirs or \
            dirname in ref_protected_dirs
        if os.path.islink(path):
            if shared:
                report["shared_dirs"].append(dirname)
                continue
            try:
                os.unlink(path)  # 只删链接, 不碰目标
                report["dirs_deleted"].append(dirname)
            except OSError as e:
                report["skipped"].append(
                    {"dir": dirname, "reason": str(e)})
            continue
        if not os.path.isdir(path):
            if shared or dirname in protected_stored:
                report["shared_dirs"].append(dirname)
                continue
            try:
                os.unlink(path)
                report["files_deleted"] += 1
            except OSError as e:
                report["skipped"].append(
                    {"dir": dirname, "reason": str(e)})
            continue
        if shared:
            report["shared_dirs"].append(dirname)
            own = set()
            for g in owners:
                own |= _group_stored_names(g)
            for name in sorted(own - protected_stored):
                fp = os.path.join(path, name)
                if not os.path.lexists(fp):
                    continue
                if os.path.isdir(fp) and \
                        not os.path.islink(fp):
                    continue  # 子目录不按引用文件删
                try:
                    os.unlink(fp)
                    report["files_deleted"] += 1
                except OSError as e:
                    report["skipped"].append(
                        {"dir": dirname, "file": name,
                         "reason": str(e)})
            continue
        files, errors = _delete_tree_no_follow(path)
        report["files_deleted"] += files
        if errors:
            report["skipped"].extend(
                {"dir": dirname, "reason": e} for e in errors)
        if not os.path.lexists(path):
            report["dirs_deleted"].append(dirname)
    return report


def purge_groups(group_ids, deliveries_dir):
    """硬清除指定群: 先删 服务器 目录, 再删群记录/消息/附件
    元数据并落盘。返回报告 (含待归档专用旁聊 sessions);
    归档/prefs/token 撤销由 register 层按报告执行。"""
    wanted = {str(x) for x in group_ids or [] if str(x)}
    report = {"found": [], "purged": [], "sessions": [],
              "dirs_deleted": [], "files_deleted": 0,
              "shared_dirs": [], "skipped": []}
    if not wanted:
        return report
    with _LOCK:
        data = _load()
        groups = [g for g in data.get("groups") or []
                  if isinstance(g, dict)]
        targets = [g for g in groups
                   if str(g.get("id") or "") in wanted]
        if not targets:
            return report
        remaining = [g for g in groups
                     if str(g.get("id") or "") not in wanted]
        sessions = []
        for g in targets:
            for wid, sess in (g.get("sessions") or {}).items():
                sess = sess if isinstance(sess, dict) else {}
                if sess.get("session_id") and \
                        not sess.get("archived"):
                    sessions.append({
                        "group_id": str(g.get("id") or ""),
                        "worker_id": str(wid),
                        "session_id": sess["session_id"]})
        dir_report = _purge_group_dirs(
            targets, remaining, deliveries_dir)
        data["groups"] = remaining
        _save(data)
        _GROUP_DIR_CACHE.clear()
        report.update(dir_report)
        report["found"] = [str(g.get("id") or "")
                           for g in targets]
        report["purged"] = list(report["found"])
        report["sessions"] = sessions
        return report


def purge_deleted_groups(deliveries_dir):
    """启动时清除全部已 deleted 旧群 (先于目录迁移)。"""
    with _LOCK:
        data = _load()
        ids = [str(g.get("id")) for g in data.get("groups") or []
               if isinstance(g, dict) and g.get("deleted")
               and g.get("id")]
    return purge_groups(ids, deliveries_dir)


def _reconcile_candidate(ref, disk):
    """为一条附件引用在群目录磁盘文件里找本体。disk:
    {stored_name: {size, mtime}}。身份优先级: stored_name >
    nas_rel_path > source_key 前缀 (wav 等 stale 扩展名靠它
    找回) > 同名 > 唯一后缀同名。"""
    stored = str(ref.get("stored_name") or "")
    if _valid_stored_name(stored) and stored in disk:
        return stored
    rel = str(ref.get("nas_rel_path") or "")
    base = rel.rsplit("/", 1)[-1] if rel else ""
    if _valid_stored_name(base) and base in disk:
        return base
    key = str(ref.get("source_key") or "")
    if not key:
        rel_key = _att_rel_key(ref)
        if rel_key:
            key = hashlib.sha256(
                f"{rel_key[0]}|{rel_key[1]}".encode()
            ).hexdigest()[:16]
    if key:
        matches = [n for n in disk
                   if n.startswith(f"group-att-{key}-")]
        if matches:
            return max(matches,
                       key=lambda n: disk[n].get("mtime") or 0)
    name = os.path.basename(str(ref.get("name") or ""))
    if name and name in disk:
        return name
    if name:
        matches = [n for n in disk if n.endswith("-" + name)]
        if len(matches) == 1:
            return matches[0]
    return None


def reconcile_group_attachments(gid, deliveries_dir):
    """按群目录磁盘对账: 修复引用 stored_name/size/sha256/
    nas_rel_path 并清 stale error (md/wav 等以实际字节为
    准); 返回 orphan (无引用文件) / known_orphan (截断登记
    孤儿) / dangling (引用无本体) 报告。绝不自动删文件。"""
    gid = str(gid or "")
    report = {"ok": False, "group_id": gid, "repaired": 0,
              "orphans": [], "known_orphans": [],
              "dangling": [], "symlinks": []}
    if not deliveries_dir:
        report["error"] = "no_deliveries_dir"
        return report
    with _LOCK:
        data = _load()
        g = _find(data, gid)
        if not g:
            report["error"] = "group_not_found"
            return report
        cur = str(g.get("file_dir") or "")
        dirname = cur if _valid_dir_component(cur) else \
            _safe_group_dir_name(g.get("title"))
        root = os.path.join(deliveries_dir, "群聊")
        base = os.path.join(root, dirname)
        report["file_dir"] = dirname
        if os.path.islink(root) or os.path.islink(base):
            report["error"] = "group_dir_symlink"
            return report
        disk = {}
        try:
            entries = list(os.scandir(base))
        except OSError:
            entries = []
        for entry in entries:
            try:
                if entry.is_symlink():
                    report["symlinks"].append(entry.name)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    disk[entry.name] = {"size": st.st_size,
                                        "mtime": st.st_mtime}
            except OSError:
                continue
        sha_cache = {}

        def disk_sha(name):
            if name not in sha_cache:
                sha_cache[name] = _file_sha256(
                    os.path.join(base, name))
            return sha_cache[name]

        referenced = set()
        repaired = 0
        for ref in _iter_attachment_dicts(g):
            candidate = _reconcile_candidate(ref, disk)
            if not candidate:
                report["dangling"].append({
                    "name": ref.get("name"),
                    "stored_name": ref.get("stored_name"),
                    "source_key": ref.get("source_key"),
                    "rel_path": ref.get("rel_path"),
                    "worker_id": ref.get("worker_id"),
                    "error": ref.get("error")})
                continue
            referenced.add(candidate)
            before = dict(ref)
            ref["stored_name"] = candidate
            ref["size"] = disk[candidate]["size"]
            ref["sha256"] = disk_sha(candidate)
            ref["group_id"] = gid
            ref["nas_rel_path"] = f"群聊/{dirname}/{candidate}"
            if not ref.get("name"):
                ref["name"] = candidate
            if not ref.get("kind"):
                ref["kind"] = _att_kind_name(candidate)
            ref.pop("error", None)
            if ref != before:
                repaired += 1
        known = {}
        for item in g.get("attachment_orphans") or []:
            if isinstance(item, dict) and _valid_stored_name(
                    item.get("stored_name")):
                known[str(item["stored_name"])] = item
        for name, item in sorted(known.items()):
            report["known_orphans"].append({
                "stored_name": name,
                "name": item.get("name"),
                "exists": name in disk,
                "size": (disk[name]["size"] if name in disk
                         else item.get("size")),
                "sha256": (disk_sha(name) if name in disk
                           else item.get("sha256")),
                "reason": item.get("reason")})
        for name in sorted(disk):
            if name in referenced or name in known:
                continue
            report["orphans"].append({
                "stored_name": name,
                "size": disk[name]["size"],
                "tracked": False,
                "stale_part": ".part" in name})
        if repaired:
            _save(data)
        report.update({"ok": True, "repaired": repaired})
        return report


def _validate_group_attachments(g, gid, attachments,
                                deliveries_dir):
    """老板附件服务端校验: stored_name 必须是本群目录真实
    文件, 元数据一律按磁盘重写; 非法附件剔除并报告。
    返回 (valid, dropped)。"""
    gid = str(gid or "")
    cur = str((g or {}).get("file_dir") or "")
    dirname = cur if _valid_dir_component(cur) else \
        _safe_group_dir_name((g or {}).get("title"))
    root = os.path.join(deliveries_dir or "", "群聊")
    base = os.path.join(root, dirname)
    existing = {}
    for ref in _iter_attachment_dicts(g or {}):
        stored = str(ref.get("stored_name") or "")
        if _valid_stored_name(stored) and \
                stored not in existing:
            existing[stored] = ref
    valid, dropped, seen = [], [], set()
    for att in attachments or []:
        if not isinstance(att, dict):
            dropped.append({"name": None, "stored_name": None,
                            "reason": "not_a_dict"})
            continue
        stored = str(att.get("stored_name") or "")
        name = os.path.basename(
            str(att.get("name") or stored or "附件"))[:200]
        reason = None
        path = os.path.join(base, stored) \
            if _valid_stored_name(stored) else ""
        if not _valid_stored_name(stored):
            reason = "invalid_stored_name"
        elif stored in seen:
            reason = "duplicate"
        elif not deliveries_dir or os.path.islink(root) or \
                os.path.islink(base):
            reason = "group_dir_unavailable"
        elif not os.path.isfile(path) or os.path.islink(path):
            reason = "not_in_group_dir"
        if reason:
            dropped.append({"name": name,
                            "stored_name": stored or None,
                            "reason": reason})
            continue
        size = os.path.getsize(path)
        if size <= 0 or size > _MAX_UPLOAD:
            dropped.append({"name": name,
                            "stored_name": stored,
                            "reason": "bad_size"})
            continue
        digest = _file_sha256(path)
        declared = _declared_sha(att)
        if declared and declared != digest:
            dropped.append({"name": name,
                            "stored_name": stored,
                            "reason": "sha256_mismatch"})
            continue
        seen.add(stored)
        ref = existing.get(stored) or {}
        # name 按磁盘 canonical 重写: 已有引用名优先, 否则
        # 从 stored_name 还原上传原名, 不信客户端伪造名/扩展。
        canon = os.path.basename(
            str(ref.get("name") or ""))[:200]
        if not canon:
            m = re.match(
                r"group-(?:att-[A-Za-z0-9_\-]+|"
                r"\d{14}-[0-9a-f]{6})-(.+)$", stored)
            canon = m.group(1) if m else (
                name if os.path.splitext(name)[1].lower()
                == os.path.splitext(stored)[1].lower()
                else stored)
        item = {
            "name": canon,
            "stored_name": stored, "size": size,
            "sha256": digest, "group_id": gid,
            "nas_rel_path": f"群聊/{dirname}/{stored}",
            "kind": _att_kind_name(stored),
        }
        # 成员身份只从本群已有引用继承, 不信客户端伪造 rel。
        for key in ("worker_id", "rel_path", "source_key"):
            if ref.get(key):
                item[key] = ref[key]
        valid.append(item)
    return valid, dropped


def _member_label(members, wid):
    cfg = (members or {}).get(str(wid)) or {}
    label = str(cfg.get("label") or wid)
    if str(wid) == "leader" and "领队" not in label:
        label = "领队"
    return label


def _at_hits(text, token):
    """文本中 @token 的命中区间 [(start, end)]。

    token 后紧跟数字/英文字母/下划线不算命中: @11号技师 里的
    @1 后跟数字 1, 不是 @1号; @1号技师/@1 /@1, 才是。中文
    紧跟 (如 @1号技师看一下) 算命中, 中文无词边界。"""
    token = str(token or "").strip()
    if not token:
        return []
    needle = "@" + token
    hits, pos = [], 0
    while True:
        i = text.find(needle, pos)
        if i < 0:
            return hits
        end = i + len(needle)
        nxt = text[end:end + 1]
        if not (nxt.isdigit() or nxt.isascii() and
                (nxt.isalpha() or nxt == "_")):
            hits.append((i, end))
        pos = i + 1


def _parse_mentions(text, member_ids, members, preset=None):
    """解析群消息 @ 名单: 前端勾选 preset + 文本 @ 解析。

    同一 @ 处多个候选命中时只认最长者: @11号技师 只触发 11号
    不误触 1号, @88号技师 只触发 88号不误触 8号, 名字互为
    前缀时同理。@所有人 触发全体。"""
    text = str(text or "")
    member_ids = [str(w) for w in member_ids or []]
    if _at_hits(text, "所有人"):
        return list(member_ids)
    hits = []  # (start, end, wid)
    for wid in member_ids:
        cfg = (members or {}).get(wid) or {}
        tokens = {_member_label(members, wid), wid}
        for key in ("name", "persona_name", "display_name"):
            if cfg.get(key):
                tokens.add(str(cfg[key]))
        for token in tokens:
            hits += [(s, e, wid) for s, e in _at_hits(text, token)]
    kept = [(s, e, wid) for s, e, wid in hits
            if not any(s2 == s and e2 > e
                       for s2, e2, _w in hits)]
    mentions = [str(w) for w in preset or []
                if str(w) in member_ids]
    for wid in member_ids:
        if wid not in mentions and any(w == wid
                                       for _s, _e, w in kept):
            mentions.append(wid)
    return mentions


# ── 指挥官 (2026-12-20 老板定: 领队默认指挥官) ─────────────
# 老板群里发活没 @ 任何人时, 所有活先交领队拆派: 点名、
# 单一专长、复杂多步、长文一律先到领队, 不直派技师 (曾
# 「按剧本派活」被「剧本」专长词截走误派 8号)。领队回复里
# @ 谁系统就自动触发谁 (见 _reply_worker_locked)。
# 纯闲聊/沉淀不触发。老板手动 @
# 谁仍按手动走。群可关
# 指挥官 (g["commander"]=False), 关后恢复不 @ 只沉淀。
_COMMANDER_EXCLUDE = set()  # 无暂停成员
_COMMANDER_MAX = 12  # 同轮派单人数上限, 不静默截断
# 专长关键词组: 额度失败换人时, 按成员档案 (岗位/职责/能力)
# 里是否含同组关键词判定同专长, 不预置任何成员分工。
# 部署者在后台给成员填岗位/职责即可生效。
_COMMANDER_DOMAINS = [
    ("配音", "旁白", "念白", "语音合成", "音频"),
    ("配乐", "音乐", "音效", "bgm", "BGM", "歌曲", "伴奏"),
    ("分镜", "故事板", "预演"),
    ("剧本", "故事", "世界观", "文案", "台词", "写作"),
    ("剪辑", "拼接", "拼片", "合成成片", "烧字幕", "转码"),
    ("角色图", "场景图", "资产", "生图", "图片", "海报",
     "封面", "立绘", "设定图", "设计"),
    ("视频", "动画", "动态", "运镜", "镜头", "短视频", "竖屏"),
    ("代码", "开发", "编程", "脚本", "调试"),
    ("翻译", "本地化"),
    ("数据", "分析", "报表"),
    ("复核", "验收", "检查", "质检"),
]
_COMMANDER_COMPLEX = ("安排", "分工", "指挥", "流水线", "全流程",
                      "一起做", "大家", "成片", "项目", "方案",
                      "拆解", "统筹", "逐段", "一批", "派活",
                      "派单", "分派", "派下去", "派任务",
                      "按剧本", "照剧本", "按分镜", "按定稿",
                      "按方案", "按这个", "照这个", "按上面",
                      "照上面", "按刚才")
_COMMANDER_TASKY = ("做", "写", "生成", "弄", "搞", "查", "整理",
                    "帮我", "给我", "来一", "出一个", "出一",
                    "准备", "处理", "修", "改", "加", "派",
                    "开工", "开始", "继续", "接着", "推进",
                    "交付", "确认一下", "看看", "怎么样了",
                    # 老板问进度也是活: 须唤起领队指挥官汇报,
                    # 不能当闲聊沉淀 (2026-12-20 群里问两次
                    # 「汇报一下进度」没反应)。
                    "汇报", "进度", "进展", "还差", "到哪了",
                    "什么情况", "好了吗", "完成没")
_COMMANDER_SETTLE = ("沉淀", "记录一下", "记一下", "备注",
                     "先存着", "不用回", "别回")


def _commander_enabled(g):
    return bool(g.get("commander", True))


# ── 剧本评审模式 (2026-12-20 老板定: 主用指挥官, 剧本评审) ──
# 照串行评审流: 串行阶段, 第一人初稿, 中间逐个互审改稿,
# 最后一人汇总定稿; 后一阶段拿到前面全部产出; 前一阶段
# 失败/额度用满则停链不假装继续。老板 @ 谁就按 @ 顺序评审;
# 没 @ 人时按群成员顺序评审, 领队自动排到最后汇总定稿。
_REVIEW_DEFAULT_ORDER = []
_REVIEW_STOP_WORDS = ("停止评审", "停评审", "评审停", "别评审了")


def _group_mode(g):
    return "review" if g.get("mode") == "review" else "commander"


def _review_order(member_ids, members, mentions=None):
    member_ids = [str(w) for w in member_ids or []]
    leader = _leader_wid(member_ids, members)
    order = []
    for w in mentions or []:
        w = str(w)
        if w in member_ids and w not in order:
            order.append(w)
    if not order or order == [leader]:
        order = [w for w in _REVIEW_DEFAULT_ORDER
                 if w in member_ids] or \
            [w for w in member_ids if w != leader]
    if leader:
        if leader in order:
            order.remove(leader)
        order.append(leader)  # 领队永远最后汇总定稿
    return order


def _review_public(g):
    rv = g.get("review")
    if not isinstance(rv, dict) or not rv.get("order"):
        return None
    return {k: rv.get(k) for k in (
        "id", "topic", "order", "idx", "status",
        "source_msg_id", "started_ts", "done_ts")}


def _review_current(g):
    rv = g.get("review") or {}
    if rv.get("status") != "running":
        return None
    order = rv.get("order") or []
    idx = int(rv.get("idx") or 0)
    return str(order[idx]) if 0 <= idx < len(order) else None


def _review_start(g, topic, order, source_msg_id):
    rv = {
        "id": uuid.uuid4().hex[:16],
        "topic": str(topic or "")[:4000],
        "order": [str(w) for w in order],
        "idx": 0, "status": "running",
        "source_msg_id": source_msg_id,
        "outputs": [], "started_ts": time.time(),
    }
    g["review"] = rv
    return rv


def _review_stage_text(g, members, wid):
    """当前阶段给评审人的任务文案: 带前面全部产出。"""
    rv = g.get("review") or {}
    order = [str(w) for w in rv.get("order") or []]
    idx = int(rv.get("idx") or 0)
    total = len(order)
    chain = " → ".join(_member_label(members, w) for w in order)
    if total == 1 or idx == total - 1:
        role = ("汇总定稿：通读前面全部评审产出，吸收合理意见，"
                "直接给出可用的最终定稿全文；有分歧你拍板并"
                "一句话说明取舍。不要再派活、不要 @ 人。")
        head = "📝 剧本评审 · 汇总定稿"
    elif idx == 0:
        role = ("初稿：按老板要求写出完整初稿（世界观、"
                "结构、人物、台词、节奏齐全），不要只给"
                "大纲或提纲，后面还有人逐个互审。")
        head = "📝 剧本评审 · 初稿"
    else:
        role = ("互审改稿：通读前面全部产出，逐条挑问题"
                "（剧情连贯、人物动机、台词口型、场景衔接、"
                "可拍性），并直接给出改好的完整稿，不要只列"
                "意见不改稿；没问题的部分保留原文。")
        head = "📝 剧本评审 · 互审改稿"
    lines = [
        f"{head}（第{idx + 1}/{total}棒，评审链：{chain}）",
        f"老板要求：{rv.get('topic') or ''}",
        f"你的任务：{role}",
    ]
    for out in rv.get("outputs") or []:
        lines.append(
            f"\n【{_member_label(members, out.get('wid'))}的产出】\n"
            + str(out.get("text") or "")[:8000])
    lines.append(
        "\n直接在群里回复你的完整产出，文件可附在这条群回复里；"
        "系统会自动把你的产出交给下一棒，你不用 @ 下一位。")
    return "\n".join(lines)


def _review_advance(g, wid, reply, msg_id):
    """当前评审人交稿后推进一棒。

    返回 (next_wid 或 None, 是否全部完成); 不是当前评审人
    返回 (None, False) 不动状态。"""
    rv = g.get("review") or {}
    if _review_current(g) != str(wid):
        return None, False
    rv.setdefault("outputs", []).append({
        "wid": str(wid), "msg_id": msg_id,
        "text": _clean_widget_text(reply)[:12000],
        "ts": time.time()})
    rv["idx"] = int(rv.get("idx") or 0) + 1
    order = rv.get("order") or []
    if rv["idx"] >= len(order):
        rv["status"] = "done"
        rv["done_ts"] = time.time()
        return None, True
    return str(order[rv["idx"]]), False


def _review_fail(g, wid, reason):
    rv = g.get("review") or {}
    if _review_current(g) != str(wid):
        return False
    rv["status"] = "failed"
    rv["fail_wid"] = str(wid)
    rv["fail_reason"] = str(reason or "")[:300]
    rv["done_ts"] = time.time()
    return True


# ── 项目阶段 (2026-12-20 老板理想流程) ───────────────────
# 新项目建群后先跟指挥官确认细节, 老板确认才派活; 执行中
# 各技师在群里汇报/传文件, 全过程透明, 指挥官统一调度。
# 阶段: confirming(待确认细节) -> executing(派活执行验收)
# -> done(汇总完成)。旧群无此字段按 executing, 不打断在跑
# 项目; 老板说「新项目/重新确认」可重置回 confirming。
_PROJECT_CONFIRM_WORDS = ("确认开始", "确认，开始", "确认,开始",
                          "按确认单", "就这样做", "就按这个",
                          "开始派活", "开始吧", "开工吧")
_PROJECT_DIRECT_WORDS = ("直接做", "不用确认", "别确认",
                         "马上派", "直接派活", "不用等我确认")
_PROJECT_RESET_WORDS = ("新项目", "重新确认", "重新立项",
                        "换个项目", "新立项")


def _commander_project(g):
    proj = g.get("commander_project")
    if not isinstance(proj, dict):
        return {"phase": "executing", "brief": ""}
    phase = proj.get("phase")
    if phase not in ("confirming", "executing", "done"):
        phase = "executing"
    return {"phase": phase,
            "brief": str(proj.get("brief") or "")[:4000],
            "confirmed_ts": proj.get("confirmed_ts")}


def _project_phase(g):
    return _commander_project(g)["phase"]


def _project_set(g, phase, brief=None):
    proj = dict(g.get("commander_project") or {})
    proj["phase"] = phase
    if brief is not None:
        proj["brief"] = str(brief or "")[:4000]
    if phase == "executing":
        proj["confirmed_ts"] = time.time()
    g["commander_project"] = proj
    return proj


def _boss_confirms_project(text):
    t = str(text or "").strip()
    if any(w in t for w in ("不开工", "别开工", "不要开工",
                             "暂不开工", "先别开始",
                             "不要开始", "不急着派单",
                             "不急派单", "先不派")):
        return False
    if any(w in t for w in
           _PROJECT_CONFIRM_WORDS + _PROJECT_DIRECT_WORDS):
        return True
    # 老板口语确认: 「其他不变, 开工」「就开工」「开始做」
    # 都算确认; 「开工包」是名词不算。
    return bool(re.search(
        r"(?:^|[，。；;、\s])(?:就)?开工(?!包)"
        r"(?:吧|了)?(?:[，。；;！!？?\s]|$)"
        r"|开始(?:做|派|执行)(?:吧|了)?"
        r"|(?:^|[，。；;、\s])开干(?:吧|了)?", t))


def _boss_resets_project(text):
    t = str(text or "").strip()
    return any(w in t for w in _PROJECT_RESET_WORDS)


def _leader_project_brief(reply):
    """领队回复里的【项目确认单】段落, 存为项目确认单。"""
    t = _clean_widget_text(reply)
    idx = t.find("【项目确认单】")
    if idx < 0:
        return ""
    brief = t[idx:].strip()
    # 派单行不进确认单
    lines = [ln for ln in brief.splitlines()
             if not ln.strip().startswith("@")]
    return "\n".join(lines).strip()[:4000]


def _commander_dispatch_allowed(g):
    """待确认细节阶段不派活, 等老板确认开始。"""
    return _project_phase(g) != "confirming"


def _commander_route(text, member_ids, members):
    """指挥官自动派活路由, 返回 (targets, reason)。

    targets 为空 = 不自动派 (沉淀)。"""
    text = str(text or "").strip()
    member_ids = [str(w) for w in member_ids or []]
    pool = [w for w in member_ids
            if w not in _COMMANDER_EXCLUDE]
    if not text or not pool:
        return [], ""
    if any(text.startswith(s) for s in _COMMANDER_SETTLE):
        return [], "沉淀"
    leader = next((w for w in pool
                   if w == "leader" or ((members or {}).get(w)
                                         or {}).get("is_leader")),
                  None)
    # 1. 点名检测: X号 / 人名 / 领队 (点名也先交领队转派)
    named = []
    for wid in pool:
        cfg = (members or {}).get(wid) or {}
        tokens = []
        if wid.isdigit():
            tokens.append(wid + "号")
        for key in ("persona_name", "name", "display_name"):
            if cfg.get(key):
                tokens.append(str(cfg[key]))
        if wid == leader:
            tokens.append("领队")
        for tok in tokens:
            if tok and tok in text:
                # 「11号」不能误派 1号: 数字号前不能紧跟数字
                if tok[0].isdigit():
                    pat = r"(?<!\d)" + re.escape(tok)
                    if not re.search(pat, text):
                        continue
                named.append(wid)
                break
    # 2. 所有活先交领队指挥官拆派: 点名/专长/复杂/长文/像
    # 任务的话一律只触发领队, 领队回复 @ 谁再自动派谁。
    if not leader:
        return [], ""
    # 老板定 (2026-12-20): 群里直接说话等同 @指挥官, 不再
    # 按关键词猜是不是活; 执行中问进度/闲聊也唤起领队响应。
    # 只有明确「记录一下/沉淀」开头才只沉淀不唤起 (上已拦)。
    return [leader], "领队指挥官拆派"


def _commander_leader_targets(reply, member_ids, members):
    """领队结构化派单名单: 只认行首「@X号技师: 子任务」。

    叙述、下一步、验收汇总里顺带 @ 某人本不该触发真派活
    (2026-12-20 重复派单审计); 只有逐行结构化派单才触发。
    除领队, 最多 12 人 (88正常可派)。"""
    member_ids = [str(w) for w in member_ids or []]
    targets = []
    for raw in str(reply or "").splitlines():
        line = raw.strip().lstrip("-*•> ").strip()
        # 去掉有序列表前缀 1. / 1、 / 1)
        line = re.sub(r"^\d{1,2}[.、)]\s*", "", line)
        if not line.startswith("@"):
            continue
        best = None
        for wid in member_ids:
            cfg = (members or {}).get(wid) or {}
            tokens = {_member_label(members, wid), wid}
            for key in ("name", "persona_name", "display_name"):
                if cfg.get(key):
                    tokens.add(str(cfg[key]))
            for token in tokens:
                prefix = "@" + str(token)
                if not line.startswith(prefix):
                    continue
                rest = line[len(prefix):].lstrip()
                if rest[:1] in (":", "：") and (
                        best is None or len(token) > best[0]):
                    best = (len(token), wid)
        if not best:
            continue
        wid = best[1]
        if wid in _COMMANDER_EXCLUDE or wid == "leader" or \
                ((members or {}).get(wid) or {}).get("is_leader"):
            continue
        if wid not in targets:
            targets.append(wid)
    return targets[:_COMMANDER_MAX]


# ── 重复触发去重 (2026-12-20 审计) ─────────────────────────
# 重复触发: 同一回复被直达+followup watcher 双路同步、同一
# 验收被多轮次重复唤起、同一派单被领队重复回复建多轮。
# 本不该触发: 叙述 @、状态/确认回复记终态、旧 watcher 把
# 后续旁聊消息串进群、轮次外 @领队 在轮次执行中再唤起。
_COMMANDER_DEDUP_WINDOW_S = 7200
_MESSAGE_DEDUP_WINDOW_S = 900


def _norm_text(text):
    return re.sub(r"\s+", " ",
                  _clean_widget_text(text)).strip()


def _att_keys(atts):
    keys = set()
    for a in atts or []:
        if not isinstance(a, dict):
            continue
        key = a.get("source_key") or a.get("rel_path") or \
            a.get("stored_name")
        if key:
            keys.add(str(key).lower())
        elif a.get("name"):
            keys.add(f"name:{a.get('name')}:{a.get('size') or ''}"
                     .lower())
    return keys


def _find_duplicate_message(g, wid, text, atts, now=None,
                            owner_msg_id=None):
    """同成员近期已发完全相同文本, 且附件不比已发的多。

    直达回复无 source_seq、followup 同步同一条时靠这个拦;
    新附件不在已发集合里则不算重复 (成品不能丢)。
    带 owner_msg_id 时只拦同一触发的双路同步: 不同触发的
    同文短回复 (如每轮都回「收到」) 是新回复, 不能吞,
    否则不入群也不记轮次终态。无 source 的已发条 (选项卡
    补入) 只在它不早于本触发时才算同一条。"""
    now = float(now or time.time())
    norm = _norm_text(text)
    if not norm:
        return None
    new_keys = _att_keys(atts)
    owner_ts = None
    if owner_msg_id:
        owner_ts = next((
            float(m.get("ts") or 0)
            for m in g.get("messages") or []
            if m.get("id") == owner_msg_id), None)
    for m in reversed(g.get("messages") or []):
        if now - float(m.get("ts") or 0) > \
                _MESSAGE_DEDUP_WINDOW_S:
            break
        if m.get("kind") != "member" or \
                str(m.get("worker_id") or "") != str(wid):
            continue
        if _norm_text(m.get("text")) != norm:
            continue
        if owner_msg_id:
            src = m.get("source_owner_msg_id")
            if src and src != owner_msg_id:
                continue
            if not src and owner_ts is not None and \
                    float(m.get("ts") or 0) < owner_ts:
                continue
        if new_keys <= _att_keys(m.get("attachments")):
            return m
    return None


def _recent_duplicate_message(g, wid, text, atts, now=None):
    return _find_duplicate_message(
        g, wid, text, atts, now=now) is not None


def _merge_message_options(msg, options, option_style=None,
                           widget_ids=None):
    """重复入群被拦时, 选项卡不能跟着被吞。

    直达先到的是无按钮版、watcher/历史后到带按钮版 (或反之)
    时, 把按钮合并进已入群那条; 已有按钮不覆盖。"""
    if not isinstance(msg, dict):
        return False
    opts = _clean_options(options)
    changed = False
    if opts and not _clean_options(msg.get("options")):
        msg["options"] = opts
        if option_style:
            msg["option_style"] = str(option_style)[:40]
        changed = True
    ids = [str(x) for x in (widget_ids or []) if str(x).strip()]
    if ids and not msg.get("widget_ids"):
        msg["widget_ids"] = ids
        changed = True
    return changed


def _filter_duplicate_atts(g, wid, atts, now=None):
    """已在群里发过的同一附件不再重复发 (同 source_key/名+大小)。"""
    now = float(now or time.time())
    seen = set()
    for m in g.get("messages") or []:
        if now - float(m.get("ts") or 0) > \
                _COMMANDER_DEDUP_WINDOW_S:
            continue
        if m.get("kind") == "member" and \
                str(m.get("worker_id") or "") == str(wid):
            seen |= _att_keys(m.get("attachments"))
    out = []
    for a in atts or []:
        if _att_keys([a]) & seen:
            continue
        out.append(a)
        seen |= _att_keys([a])
    return out


def _merge_atts(*groups, limit=50):
    """附件合并去重 (source_key/rel_path/名+大小)。"""
    out, seen = [], set()
    for group in groups:
        for att in group or []:
            if not isinstance(att, dict):
                continue
            keys = _att_keys([att])
            if keys & seen:
                continue
            out.append(att)
            seen |= keys
            if len(out) >= limit:
                return out
    return out


def _referenced_group_atts(g, text, limit=50):
    """领队派活点名的近期群附件。

    回归 (2026-12-20 11号): 修订素材已由2/5/6号附回群,
    领队派11号重拼时只带了老板原消息附件 (空), 群附件
    本体没直写11号工作区, 只剩领队 sandbox 路径文字。
    派活文案点到文件名/路径即把对应群附件带上直传。
    """
    text = str(text or "")
    if not text:
        return []
    out = []
    for m in reversed(g.get("messages") or []):
        for att in m.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            names = {str(att.get("name") or ""),
                     os.path.basename(str(
                         att.get("rel_path") or "")),
                     os.path.basename(str(
                         att.get("stored_name") or ""))}
            names.discard("")
            if any(n in text for n in names):
                out.append(att)
                if len(out) >= limit:
                    return _merge_atts(out, limit=limit)
    return _merge_atts(out, limit=limit)


def _commander_dispatch_fingerprint(targets, tasks):
    payload = "\n".join(
        f"{w}:{_norm_text((tasks or {}).get(w))}"
        for w in sorted(str(x) for x in targets or []))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _commander_active_round(g):
    for rnd in reversed(g.get("commander_rounds") or []):
        if rnd.get("status") in ("running", "accepting"):
            return rnd
    return None


# 依赖串行 (2026-12-20 老板定): 不能并行的任务等上一步完成
# 再派, 有依赖串行、无依赖才并行。领队同轮列出依赖步时在
# 子任务写明「依赖：X号技师完成」, 系统挂起该步、不提前
# 触发, 上一步回群交付后自动派下一步。已误派且技师回
# 「补段还没到、到齐再拼」等待的, 依赖到齐后领队重新通知
# 同一任务必须重触发, 不能被同任务去重误拦 (11号补段2)。
_COMMANDER_WAITING_MARKERS = (
    "还没到", "没到", "未到", "只差", "就差", "还没齐",
    "没齐", "未落盘", "还没落盘", "等到齐", "到齐立刻",
    "到齐就", "齐了就", "等素材", "等文件", "等成品",
    "等补段", "卡在", "依赖未", "上一步没", "还没完成")
_COMMANDER_READY_MARKERS = (
    "已到", "到了", "到齐", "全齐", "素材全齐", "现在开始",
    "立刻开始", "不用再等", "重新通知", "再通知", "重新派",
    "重新开始", "再派一次", "上一步已完成", "依赖已完成",
    "附在这条", "拿这条附", "开拼")
_COMMANDER_RENOTIFY_MARKERS = (
    "重新通知", "再通知", "重新派", "重新开始", "再派一次")
_COMMANDER_RETRIGGER_GAP_S = 120


def _commander_member_tokens(wid, members):
    cfg = (members or {}).get(str(wid)) or {}
    # 裸数字 wid 不能作 token: 字节数/段号里的数字会被误认
    # 成该技师 (2026-12-21 seg02 任务「1,189,284字节）回群」
    # 误判依赖8号整步挂起漏派)。
    tokens = {_member_label(members, wid)}
    if not str(wid).isdigit():
        tokens.add(str(wid))
    for key in ("name", "persona_name", "display_name"):
        if cfg.get(key):
            tokens.add(str(cfg[key]))
    label = _member_label(members, wid)
    m = re.match(r"(\d+)号", label)
    if m:
        tokens.add(m.group(1) + "号")
    return {t for t in tokens if t}


def _commander_task_dependencies(task, wid, targets,
                                 members=None):
    """子任务依赖的上一步成员 wid 列表。

    显式「依赖：X号技师完成」最准; 启发式只认等待/接续
    措辞 + 点名同轮其他成员, 或「素材齐了就…」这类明显
    等同轮产出的说法, 避免把无依赖并行误挂起。"""
    task = str(task or "")
    wid = str(wid)
    targets = [str(w) for w in targets or []]
    pool = list(dict.fromkeys(
        targets + [str(w) for w in (members or {})]))
    deps = []
    explicit = re.search(r"依赖[：:\s]*([^，。；;）)]{0,40})",
                         task)
    if explicit:
        seg = explicit.group(1)
        for other in pool:
            if other == wid or other in _COMMANDER_EXCLUDE:
                continue
            if any(re.search(r"(?<!\d)" + re.escape(tok), seg)
                   for tok in
                   _commander_member_tokens(other, members)):
                deps.append(other)
        if deps:
            return deps
    wait_words = ("等", "拿到", "收到", "基于", "接", "齐了",
                  "到齐", "完成后", "交付后", "回群后",
                  "成品后", "上一步")
    if not any(k in task for k in wait_words):
        return []
    for other in targets:
        if other == wid or other in _COMMANDER_EXCLUDE:
            continue
        for tok in _commander_member_tokens(other, members):
            # 点名 + 完成/交付/到齐等接续词, 或等/拿到+点名
            if re.search(
                    r"(?<!\d)" + re.escape(tok) +
                    r"[^，。；;]{0,12}(完成|交付|回群|成品|"
                    r"到齐|齐了|之后|以后|后)", task) or \
                    re.search(
                        # 不认裸「接/等」: 「直接生成（按10号
                        # 段表」曾被误判依赖10号整步挂起漏派。
                        r"(等待|拿到|收到|基于|接续|承接|等到)"
                        r"[^，。；;]{0,12}(?<!\d)"
                        + re.escape(tok),
                        task):
                deps.append(other)
                break
    if deps:
        return deps
    # 「素材齐了就拼/到齐后合成」: 等同轮其他人的产出
    if len(targets) > 1 and re.search(
            r"(素材|文件|片段|补段|成品)[^，。；;]{0,8}"
            r"(齐了|到齐|全齐|齐全)", task):
        return [w for w in targets
                if w != wid and w not in _COMMANDER_EXCLUDE]
    if len(targets) > 1 and "上一步" in task and any(
            k in task for k in ("完成", "交付", "之后", "后")):
        return [w for w in targets
                if w != wid and w not in _COMMANDER_EXCLUDE]
    return []


def _commander_round_dependencies(targets, tasks, members=None,
                                  results=None):
    """本轮挂起表 {wid: [未完成的上一步]}。上一步已交付
    不挂起; 已失败时领队仍明确派这步, 视为依赖已另行
    解决, 不再挂起。"""
    targets = [str(w) for w in targets or []]
    results = results or {}
    blocked = {}
    for wid in targets:
        deps = [d for d in _commander_task_dependencies(
            (tasks or {}).get(wid), wid, targets, members)
            if ((results.get(d) or {}).get("status")
                not in ("done", "failed", "timeout"))]
        if deps:
            blocked[wid] = deps
    # 依赖成环时全挂起会死锁: 环上成员清依赖, 交领队验收
    # 时纠正, 不让整轮永久卡住。
    remaining = set(blocked)
    progressed = True
    while progressed:
        progressed = False
        for wid in list(remaining):
            if not (set(blocked.get(wid) or []) & remaining):
                remaining.discard(wid)
                progressed = True
    for wid in remaining:
        blocked.pop(wid, None)
    return blocked


def _commander_dependency_unlocks(g, rnd):
    """上一步终态后解锁挂起步, 返回 (可派名单, 依赖失败
    名单)。依赖失败的挂起步记失败交领队验收再派, 不假装
    执行。调用方负责真正触发可派名单。"""
    ready, failed = [], []
    if not rnd:
        return ready, failed
    blocked = rnd.get("blocked_by") or {}
    results = rnd.setdefault("results", {})
    for wid, prereqs in list(blocked.items()):
        if wid in results:
            blocked.pop(wid, None)
            continue
        statuses = [((results.get(p) or {}).get("status"))
                    for p in prereqs or []]
        if statuses and all(s == "done" for s in statuses):
            ready.append(wid)
            blocked.pop(wid, None)
        elif any(s in ("failed", "timeout") for s in statuses):
            failed.append(wid)
            blocked.pop(wid, None)
            results[wid] = {
                "status": "failed", "msg_id": None,
                "text": "依赖的上一步未完成，这步未提前派，"
                        "等领队验收后串行再派。",
                "attachments": [], "ts": time.time()}
            rnd["pending"] = [
                w for w in rnd.get("pending") or []
                if w != wid]
    rnd["blocked_by"] = blocked
    return ready, failed


def _commander_waiting_reply(g, wid):
    """该成员最新一条群回复是否在等依赖到齐。"""
    for m in reversed((g or {}).get("messages") or []):
        if m.get("kind") != "member" or \
                str(m.get("worker_id") or "") != str(wid):
            continue
        text = str(m.get("text") or "")
        if any(k in text for k in _COMMANDER_WAITING_MARKERS):
            return m
        return None
    return None


def _commander_retrigger_targets(g, rnd, targets, tasks, now):
    """依赖到齐后允许重触发的名单 (绕同任务去重)。

    条件: 技师曾回等待依赖/上次失败, 或领队明说重新通知;
    且新任务明说依赖已到/现在开始; 且距上次触发已过
    间隔, 防领队连发同文双触发。"""
    out = []
    if not rnd:
        return out
    results = rnd.get("results") or {}
    last = rnd.get("last_trigger_ts") or {}
    for wid in [str(w) for w in targets or []]:
        if ((results.get(wid) or {}).get("status") == "done"):
            continue
        task = str((tasks or {}).get(wid) or "")
        if not any(k in task for k in _COMMANDER_READY_MARKERS):
            continue
        waiting = _commander_waiting_reply(g, wid)
        prev_failed = ((results.get(wid) or {}).get("status")
                       in ("failed", "timeout"))
        renotify = any(k in task for k in
                       _COMMANDER_RENOTIFY_MARKERS)
        if not (waiting or prev_failed or renotify):
            continue
        if now - float(last.get(wid) or 0) < \
                _COMMANDER_RETRIGGER_GAP_S:
            continue
        out.append(wid)
    return out


def _commander_try_new_round(g, source_msg_id, targets, tasks,
                             round_no, chain, now=None,
                             members=None):
    """建轮次去重, 返回 (round, created, reason)。

    去重只拦真重复, 不吞派单 (2026-12-21 审计: 第2轮整轮
    被 active_overlap 吞掉):
    - 同 source 重复回复不建第二轮;
    - 同派单指纹且上一轮在执行/验收, 或已全部完成, 不重复;
      上一轮有失败/超时/未完成者, 同文补派只派未完成者;
    - 验收中 (accepting) 不是执行中: 领队验收时派下一轮
      必须建新轮, 旧轮结掉, 不能被 overlap 拦;
    - 执行中领队改派 (换人/改任务/失败重派/已回卡点) 更新
      本轮并触发相关人; 被移出名单的旧 pending 记 superseded
      终态, 不丢人、不卡等齐; 只有完全同文且人还在执行中
      才去重。
    有依赖的步挂起等上一步完成再派, 无依赖并行。"""
    now = float(now or time.time())
    targets = [str(w) for w in targets or []]
    tasks = {str(k): v for k, v in (tasks or {}).items()}
    fp = _commander_dispatch_fingerprint(targets, tasks)
    active = _commander_active_round(g)
    retrigger = _commander_retrigger_targets(
        g, active, targets, tasks, now) if active else []
    for rnd in reversed(g.get("commander_rounds") or []):
        if source_msg_id and (rnd.get("source_msg_id")
                              == source_msg_id or source_msg_id
                              in (rnd.get("source_msg_ids")
                                  or [])):
            return rnd, False, "same_source"
        old_fp = rnd.get("fingerprint") or \
            _commander_dispatch_fingerprint(
                rnd.get("targets"), rnd.get("tasks"))
        if old_fp == fp and now - float(
                rnd.get("created_ts") or 0) <= \
                _COMMANDER_DEDUP_WINDOW_S:
            if rnd is active and retrigger:
                continue
            if rnd is active and rnd.get("status") == \
                    "running":
                _res = rnd.get("results") or {}
                if any((( _res.get(w) or {}).get("status")
                        in ("failed", "timeout"))
                       for w in targets):
                    continue  # 有失败者同文重派走更新本轮
                return rnd, False, "active_overlap"
            if rnd.get("status") in ("done", "failed") and \
                    _commander_retrigger_targets(
                        g, rnd, targets, tasks, now):
                continue
            if rnd.get("status") in ("done", "failed"):
                # 同文补派: 已完成者不重做, 失败/超时/没
                # 结果者必须能再派, 不能整轮吞掉。
                results = rnd.get("results") or {}
                todo = [w for w in targets
                        if ((results.get(w) or {})
                            .get("status") != "done")]
                if todo and len(todo) < len(targets):
                    targets = todo
                    tasks = {w: tasks.get(w) for w in todo}
                    fp = _commander_dispatch_fingerprint(
                        targets, tasks)
                    break
                if todo:
                    break  # 全未完成: 放行整轮重派
            return rnd, False, "same_dispatch"
    if active and active.get("status") == "accepting":
        # 验收中派下一轮是正常追派, 不是重复: 结旧轮建新轮。
        active["status"] = "done"
        active["pending"] = []
        active["superseded_by_next"] = True
        active = None
        retrigger = []
    if active and active.get("status") == "running" and \
            set(active.get("targets") or []) & set(targets):
        old_targets = [str(w) for w in
                       active.get("targets") or []]
        old_tasks = active.get("tasks") or {}
        results = active.setdefault("results", {})
        replied = {
            str(m.get("worker_id") or "")
            for m in g.get("messages") or []
            if m.get("kind") == "member"
            and float(m.get("ts") or 0) >= float(
                active.get("created_ts") or 0)}
        changed = [w for w in targets
                   if w not in old_targets
                   or _norm_text(old_tasks.get(w)) !=
                   _norm_text(tasks.get(w))]
        failed = [w for w in targets
                  if ((results.get(w) or {}).get("status")
                      in ("failed", "timeout"))]
        waiting = [w for w in targets
                   if w in replied and w not in changed
                   and ((results.get(w) or {}).get("status")
                        != "done")]
        if not changed and not retrigger and not failed \
                and not waiting:
            return active, False, "active_overlap"
        for w in changed + failed:
            results.pop(w, None)
        for w in retrigger:
            if ((results.get(w) or {}).get("status")
                    in ("failed", "timeout")):
                results.pop(w, None)
        # 被领队移出名单的旧 pending 记终态, 不丢人卡等齐。
        for w in old_targets:
            if w not in targets and w not in results:
                results[w] = {
                    "status": "failed", "msg_id": None,
                    "text": "领队改派已移出本轮名单，"
                            "这步不再等。",
                    "attachments": [], "ts": now}
        merged = old_targets + [w for w in targets
                                if w not in old_targets]
        active["targets"] = merged
        active.setdefault("tasks", {}).update(tasks)
        src_ids = active.setdefault("source_msg_ids", [])
        if active.get("source_msg_id") and \
                active["source_msg_id"] not in src_ids:
            src_ids.append(active["source_msg_id"])
        if source_msg_id and source_msg_id not in src_ids:
            src_ids.append(source_msg_id)
        active["source_msg_id"] = source_msg_id
        active["fingerprint"] = fp
        blocked = _commander_round_dependencies(
            merged, active.get("tasks") or {}, members,
            results=results)
        active["blocked_by"] = blocked
        trigger = [w for w in targets
                   if w not in blocked and (
                       w in changed or w in retrigger
                       or w in failed or w in waiting)]
        for w in trigger:
            results.pop(w, None)
        active["pending"] = [w for w in merged
                             if w not in results]
        last = active.setdefault("last_trigger_ts", {})
        for w in trigger:
            last[w] = now
        active["_trigger_targets"] = trigger
        active["_held_targets"] = [w for w in targets
                                   if w in blocked]
        return active, True, "updated_active"
    rnd = _commander_new_round(
        g, source_msg_id, targets, tasks, round_no, chain,
        now=now)
    rnd["fingerprint"] = fp
    rnd["source_msg_ids"] = [source_msg_id] if source_msg_id \
        else []
    blocked = _commander_round_dependencies(
        targets, tasks, members)
    rnd["blocked_by"] = blocked
    trigger = [w for w in targets if w not in blocked]
    rnd["last_trigger_ts"] = {w: now for w in trigger}
    rnd["_trigger_targets"] = trigger
    rnd["_held_targets"] = [w for w in targets if w in blocked]
    return rnd, True, ""


_COMMANDER_STATUS_MARKERS = (
    "生成中", "正在生成", "制作中", "正在制作", "状态不变",
    "确认收到", "已收到", "收到，", "收到:", "收到：",
    "暂停", "等领队", "等你核", "等核过", "还没", "未落盘",
    "继续等", "上一条", "已开生成", "开生成", "生成线")
_COMMANDER_DONE_MARKERS = (
    "改完了", "改好了", "完成了", "做完了", "写好了",
    "交付了", "已交付", "已清零", "全部改成", "都改好了")
_COMMANDER_MEDIA_TASK_KEYS = (
    "生成", "视频", "图片", "图", "音频", "配音", "配乐",
    "文件", "附件", "附回", "交付", "成片", "剪辑", "字幕")



# 额度失败自动换人 (2026-12-20 老板定): 技师因额度上限
# 做不了, 指挥官自动换同专长备选; 无专长备选时按额度可用
# 派通用成员。换人带完整交接: 目标/进度/文件/
# 锚点/失败原因, 接手人不从零猜。
_COMMANDER_QUOTA_FAIL = (
    "额度已达上限", "额度用满", "额度不足", "额度耗尽",
    "额度上限", "视频额度", "生成额度", "没额度", "额度没了",
    "额度不够", "次数已用完", "已达上限", "达到上限",
    "quota", "rate limit", "429")
# 不限额度成员以档案 quota_tier 标记 (unlimited/不限额度),
# 不预置成员名单。
_COMMANDER_UNLIMITED_TIERS = ("unlimited", "不限", "不限额度")
# 生视频额度重点: 视频额度失败成员冷却 24 小时, 冷却期内
# 同类视频活不再派他, 自动换人; 冷却落群数据, 跨轮次生效。
_COMMANDER_VIDEO_KEYS = ("视频", "动画", "动态", "运镜",
                         "镜头", "短视频", "竖屏")
_COMMANDER_COOLDOWN_S = 24 * 3600


def _commander_quota_failed(text):
    t = str(text or "").lower()
    return any(k.lower() in t for k in _COMMANDER_QUOTA_FAIL)


def _commander_quota_snapshots():
    path = (os.environ.get("MUSEHUB_QUOTA_SNAPSHOTS_FILE")
            or "/svcdata/quota-snapshots.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        snaps = data.get("snapshots") if isinstance(
            data, dict) else None
        return snaps if isinstance(snaps, dict) else {}
    except Exception:
        return {}


def _commander_quota_score(wid, snapshots, members=None):
    """越小越可用: 不限额度优先, 其次周额度已用低者,
    未知居中, 耗尽最后。"""
    wid = str(wid)
    cfg = (members or {}).get(wid) or {}
    if str(cfg.get("quota_tier") or "").strip().lower() in \
            _COMMANDER_UNLIMITED_TIERS:
        return -10.0
    snap = (snapshots or {}).get(wid)
    if not isinstance(snap, dict) or not snap.get("ok"):
        return 50.0
    weekly = snap.get("weekly_pct")
    if not isinstance(weekly, (int, float)):
        return 50.0
    score = float(weekly)
    extra = snap.get("extra_pct")
    if isinstance(extra, (int, float)) and extra < 99:
        score -= 5.0  # 额外额度还有余量
    return score


def _commander_swap_candidate(g, rnd, wid, task, members,
                              snapshots=None):
    """同专长备选优先 (按额度可用排序), 无备选派通用成员
    (全群按额度可用排序)。排除领队/本轮已在执行/已试过
    的人。返回 (候选wid, 是否同专长) 或 (None, False)。"""
    wid = str(wid)
    tried = {str(w) for w in rnd.get("quota_tried") or []}
    busy = {str(w) for w in rnd.get("targets") or []}
    is_video = any(k in str(task or "")
                   for k in _COMMANDER_VIDEO_KEYS)
    cooling = g.get("quota_cooldown") or {}
    pool = []
    for w in g.get("member_ids") or []:
        w = str(w)
        cfg = (members or {}).get(w) or {}
        if w in _COMMANDER_EXCLUDE or w == wid or w in tried \
                or w in busy or w == "leader" \
                or cfg.get("is_leader"):
            continue
        if is_video and float((cooling.get(w) or {}).get(
                "until") or 0) > time.time():
            continue  # 视频额度冷却中, 不派视频活
        pool.append(w)
    if not pool:
        return None, False
    if snapshots is None:
        snapshots = _commander_quota_snapshots()
    # 专长判定: 任务命中关键词组, 且候选成员档案 (岗位/职责/
    # 能力) 含同组关键词; 任务无专长词时按原成员档案所属组找。
    def _profile_text(w):
        cfg = (members or {}).get(w) or {}
        caps = cfg.get("capabilities") or []
        return " ".join([str(cfg.get(k) or "") for k in
                         ("position", "responsibilities",
                          "personality", "label")]
                        + [str(c) for c in caps])
    task_text = str(task or "")
    groups = [keys for keys in _COMMANDER_DOMAINS
              if any(k in task_text for k in keys)]
    if not groups:
        mine = _profile_text(wid)
        groups = [keys for keys in _COMMANDER_DOMAINS
                  if any(k in mine for k in keys)]
    same = [w for w in pool
            if any(k in _profile_text(w)
                   for keys in groups for k in keys)]
    if same:
        same.sort(key=lambda w: _commander_quota_score(
            w, snapshots, members))
        return same[0], True
    pool.sort(key=lambda w: _commander_quota_score(
        w, snapshots, members))
    return pool[0], False


def _commander_quota_swap(g, rnd, wid, reason_text, members,
                          snapshots=None):
    """额度失败换人: 改轮次目标/pending, 返回接手派单
    {wid, task} 或 None (无人可换, 按失败终态走验收)。
    交接含目标/进度/文件/锚点/失败原因。"""
    wid = str(wid)
    if not rnd or rnd.get("status") != "running":
        return None
    if wid not in (rnd.get("targets") or []):
        return None
    task = str((rnd.get("tasks") or {}).get(wid) or "")
    cand, same_domain = _commander_swap_candidate(
        g, rnd, wid, task, members, snapshots)
    if not cand:
        return None
    rnd.setdefault("quota_tried", []).append(wid)
    if any(k in task for k in _COMMANDER_VIDEO_KEYS) or \
            "视频额度" in str(reason_text or ""):
        g.setdefault("quota_cooldown", {})[wid] = {
            "until": time.time() + _COMMANDER_COOLDOWN_S,
            "reason": str(reason_text or "")[:300]}
    swaps = rnd.setdefault("quota_swaps", [])
    swaps.append({"from": wid, "to": cand,
                  "same_domain": bool(same_domain),
                  "reason": str(reason_text or "")[:500],
                  "ts": time.time()})
    rnd["targets"] = [cand if str(w) == wid else w
                      for w in rnd.get("targets") or []]
    rnd["pending"] = [cand if str(w) == wid else w
                      for w in rnd.get("pending") or []]
    if cand not in rnd["pending"]:
        rnd["pending"].append(cand)
    (rnd.get("results") or {}).pop(wid, None)
    # 依赖关系跟随接手人: 等这步的下游改等接手人交付,
    # 这步本身若被挂起, 挂起关系转到接手人。
    blocked = rnd.get("blocked_by") or {}
    blocked.pop(wid, None)  # 接手人由换人链立即触发
    for dep_wid, prereqs in blocked.items():
        blocked[dep_wid] = [cand if str(p) == wid else p
                             for p in prereqs or []]
    rnd["blocked_by"] = blocked
    rnd.setdefault("last_trigger_ts", {})[cand] = time.time()
    # 完整交接
    done = []
    for w, r in (rnd.get("results") or {}).items():
        atts = "、".join(a.get("name") or "附件"
                         for a in r.get("attachments") or [])
        done.append(f"{_member_label(members, w)}已回"
                    f"[{r.get('status')}]"
                    + (f" 附件:{atts}" if atts else ""))
    files = [a.get("name") for a in rnd.get("task_atts") or []
             if isinstance(a, dict) and a.get("name")]
    handoff = (
        f"接手任务（{_member_label(members, wid)}额度失败自动"
        f"换人，{'同专长' if same_domain else '通用成员'}接手）：\n"
        f"【目标】{task}\n"
        f"【进度】指挥官第{rnd.get('round') or 1}轮；"
        + ("；".join(done) if done else "本轮其余人未回")
        + f"；还差{'、'.join(_member_label(members, w) for w in rnd['pending'])}。\n"
        f"【文件】" + ("、".join(files) if files
                       else "无随单附件，看群共享上下文/原任务引用")
        + "\n【锚点】严格按原任务的角色/服装/道具/台词/时长/"
          "规格锚点执行，不换装、不改词、不降效果；接续类任务"
          "用原任务指定的尾帧/参考图作首帧。\n"
        f"【失败原因】{_member_label(members, wid)}回复："
        f"{str(reason_text or '')[:500]}\n"
        "做完附回群里并报实际时长/文件名；额度也做不了就直说"
        "额度原因，系统会再自动换人。")
    rnd.setdefault("tasks", {})[cand] = handoff[:2000]
    return {"wid": cand, "task": handoff,
            "same_domain": bool(same_domain), "from": wid}


def _commander_result_is_final(g, rnd, wid, text, atts):
    """状态/确认回复不记终态, 防提前等齐验收。

    带附件=终态; 任务要文件/媒体而回复无附件, 除非该成员
    本轮已在群里发过附件 (状态条引用上一条成品), 否则等
    成品或超时, 不拿确认条触发验收。纯文本任务回复即终态。"""
    if atts:
        return True
    text = str(text or "")
    if _commander_quota_failed(text):
        return True  # 额度失败: 记终态走自动换人, 不等成品
    task = str(((rnd or {}).get("tasks") or {}).get(str(wid))
               or "")
    if any(k in text for k in _COMMANDER_STATUS_MARKERS):
        created = float((rnd or {}).get("created_ts") or 0)
        return any(
            m.get("kind") == "member"
            and str(m.get("worker_id") or "") == str(wid)
            and float(m.get("ts") or 0) >= created
            and m.get("attachments")
            for m in (g or {}).get("messages") or [])
    # 明说改完/做完的文本交付即终态: 任务含「字幕」等媒体
    # 词但本职是改文本、无附件也要记终态, 否则等齐永远差
    # 一人 (2026-12-20 11号改完字幕文本卡 4/5)。状态条
    # 已在上面拦掉 (「还没改完」含「还没」先走状态分支)。
    if any(k in text for k in _COMMANDER_DONE_MARKERS):
        return True
    if any(k in task for k in _COMMANDER_MEDIA_TASK_KEYS):
        return False
    return True


# 成员回复 @领队 -> 唤起指挥官接拆派 (2026-12-20 老板定:
# 指挥官在项目群应看到技师回复)。此前只认领队回复 @ 人,
# 技师 @领队 不连锁触发, 拆派建议 @领队 后链路就停了。
# 连锁上限防领队/技师互相 @ 乒乓。
_COMMANDER_MAX_CHAIN = 4
# 指挥官闭环 (2026-12-20): 领队结构化逐人派单 ->
# 并行执行 -> 等齐/超时 -> 自动交领队验收 -> 追派或汇总,
# 最多 3 轮; 轮次状态落群数据, 可停止/恢复/重试/重新汇总,
# 重启后恢复未完轮次。
# 自动追派上限按「连续无交付进展轮数」计 (老板 2026-12-21
# 定: 有进展不限轮、卡住才停): 每轮等齐结算, 有人交付
# (done) 就清零, 全员失败/超时才 +1; 连续 8 轮无进展
# 才停追派等老板确认。老板说话/手动继续也清零。旧口径
# 按老板未说话的自动轮数计, 长项目每轮都有交付也被
# 8 轮硬拦 (曾有整轮派单被拦)。
_COMMANDER_MAX_NO_PROGRESS_ROUNDS = 8


def _commander_no_progress_rounds(g):
    try:
        return int(g.get("commander_no_progress_rounds") or 0)
    except Exception:
        return 0


def _commander_auto_cap_reached(g):
    return _commander_no_progress_rounds(g) >= \
        _COMMANDER_MAX_NO_PROGRESS_ROUNDS
_COMMANDER_ROUND_TIMEOUT_S = 3600


def _commander_dispatch_tasks(reply, targets, members):
    """领队回复 -> {wid: 子任务}。逐人提取 @X 后到下一个
    @/换行前的片段; 提不到就整段兜底, 不串别人的任务。"""
    reply = str(reply or "").strip()
    targets = [str(w) for w in targets or []]
    # 全部 @ 命中位置 (含领队, 作片段边界)
    bounds = []
    for wid in list(members or {}) + targets:
        cfg = (members or {}).get(str(wid)) or {}
        tokens = {_member_label(members, wid), str(wid)}
        for key in ("name", "persona_name", "display_name"):
            if cfg.get(key):
                tokens.add(str(cfg[key]))
        for tok in tokens:
            bounds += [(s, e, str(wid))
                       for s, e in _at_hits(reply, tok)]
    bounds.sort()
    tasks = {}
    for wid in targets:
        seg = ""
        for i, (s, e, w) in enumerate(bounds):
            if w != wid:
                continue
            end = bounds[i + 1][0] if i + 1 < len(bounds) \
                else len(reply)
            seg = reply[e:end].strip(" ：:，,；;\n")
            # 片段跨行时只取首行后同段落, 防带入汇总行
            seg = seg.split("\n\n")[0].strip()
            if seg:
                break
        tasks[wid] = (seg[:2000] if len(seg) >= 4
                      else reply[:2000])
    return tasks


def _commander_new_round(g, source_msg_id, targets, tasks,
                         round_no, chain, now=None):
    now = float(now or time.time())
    rnd = {
        "id": uuid.uuid4().hex[:12],
        "round": int(round_no or 1),
        "source_msg_id": source_msg_id,
        "targets": [str(w) for w in targets],
        "tasks": {str(k): str(v)[:2000]
                  for k, v in (tasks or {}).items()},
        "pending": [str(w) for w in targets],
        "results": {},
        "status": "running",  # running/accepting/done/stopped/failed
        "chain": int(chain or 0),
        "created_ts": now,
        "deadline_ts": now + _COMMANDER_ROUND_TIMEOUT_S,
        "acceptance_msg_id": None,
        "acceptance_claimed_ts": None,
    }
    rounds = g.setdefault("commander_rounds", [])
    rounds.append(rnd)
    g["commander_rounds"] = rounds[-20:]
    return rnd


def _commander_find_round(g, source_msg_id=None, round_id=None):
    for rnd in reversed(g.get("commander_rounds") or []):
        if round_id and rnd.get("id") == round_id:
            return rnd
        if source_msg_id and (
                rnd.get("source_msg_id") == source_msg_id
                or source_msg_id in (
                    rnd.get("source_msg_ids") or [])):
            return rnd
    return None


def _commander_mark_result(g, source_msg_id, wid, status,
                           msg_id=None, text="", attachments=None):
    """记一位成员终态; 返回 (round, 是否刚等齐)。已停止/
    已验收的轮次不记, 防停止后回复又唤起验收。"""
    wid = str(wid or "")
    rnd = _commander_find_round(g, source_msg_id=source_msg_id)
    if not rnd or rnd.get("status") != "running":
        return None, False
    if wid not in (rnd.get("targets") or []):
        return rnd, False
    if wid in (rnd.get("results") or {}):
        return rnd, False
    rnd.setdefault("results", {})[wid] = {
        "status": status, "msg_id": msg_id,
        "text": str(text or "")[:4000],
        "attachments": [a for a in attachments or []
                        if isinstance(a, dict)][:10],
        "ts": time.time(),
    }
    rnd["pending"] = [w for w in rnd.get("pending") or []
                      if w != wid]
    return rnd, not rnd["pending"]


def _commander_claim_acceptance(g, rnd, timed_out=False):
    """等齐/超时后原子认领验收, 防多线程重复唤起领队。"""
    if not rnd or rnd.get("status") != "running":
        return False
    if rnd.get("pending") and not timed_out:
        return False
    if timed_out:
        for wid in list(rnd.get("pending") or []):
            rnd.setdefault("results", {})[wid] = {
                "status": "timeout", "msg_id": None,
                "text": "超时未回复", "attachments": [],
                "ts": time.time()}
        rnd["pending"] = []
    rnd["status"] = "accepting"
    rnd["acceptance_claimed_ts"] = time.time()
    # 无进展计数只在等齐结算时动: 有交付清零, 全员失败/
    # 超时 +1; 同一轮重开验收 (重新汇总/重试) 不重复计,
    # 重试后有交付仍清零。
    if any((r or {}).get("status") == "done"
           for r in (rnd.get("results") or {}).values()):
        g["commander_no_progress_rounds"] = 0
    elif not rnd.get("no_progress_counted"):
        rnd["no_progress_counted"] = True
        g["commander_no_progress_rounds"] = \
            _commander_no_progress_rounds(g) + 1
    return True


def _commander_acceptance_text(rnd, members):
    lines = [
        f"🎖 指挥官第{rnd.get('round') or 1}轮已等齐"
        f"（{len(rnd.get('targets') or [])}人），请验收汇总。",
        "逐人结果："]
    for wid in rnd.get("targets") or []:
        r = (rnd.get("results") or {}).get(wid) or {}
        label = _member_label(members, wid)
        task = (rnd.get("tasks") or {}).get(wid) or ""
        atts = "、".join(a.get("name") or "附件"
                         for a in r.get("attachments") or [])
        lines.append(
            f"- @{label} [{r.get('status') or 'missing'}] "
            f"任务：{task[:300]}；结果："
            f"{str(r.get('text') or '')[:1200]}"
            + (f"；附件：{atts}" if atts else ""))
    for sw in rnd.get("quota_swaps") or []:
        lines.append(
            f"- 额度换人：{_member_label(members, sw.get('from'))}"
            f" 额度失败 -> {_member_label(members, sw.get('to'))}"
            f"（{'同专长' if sw.get('same_domain') else '通用'}）"
            f"接手，原因：{str(sw.get('reason') or '')[:200]}")
    lines.append(
        "验收要求：齐全合格就直接汇总定稿给老板，不要 @ 任何人；"
        "缺项/不合格/失败才逐行写「@X号技师: 补做任务」追派，"
        "叙述里提到技师不要加 @ (只有行首结构化派单才触发)；"
        "不要重复派已完成或正在执行的任务。不能并行的依赖"
        "任务串行：上一步没完成不要提前派下一步，只派当前"
        "可执行步；确需同轮列出依赖步，在子任务里写明"
        "「依赖：X号技师完成」，系统挂起等上一步交付后自动"
        "派。无依赖才并行。一人一句具体补做任务"
        "和交付要求，系统触发后等齐再交你验收。"
        f"当前第{rnd.get('round') or 1}轮，缺项就追派下一轮，"
        "不要因为轮次多停派。"
        + "")
    return "\n".join(lines)


def _commander_round_public(rnd):
    if not rnd:
        return None
    return {k: rnd.get(k) for k in (
        "id", "round", "source_msg_id", "targets", "tasks",
        "pending", "blocked_by", "status", "created_ts",
        "deadline_ts", "acceptance_msg_id")}


def _leader_wid(member_ids, members):
    for w in member_ids or []:
        w = str(w)
        if w == "leader" or ((members or {}).get(w) or {}).get(
                "is_leader"):
            return w
    return None


_BOSS_STOP_WORDS = ("停下", "暂停", "先停", "不要继续", "别继续",
                    "停止推进", "停工", "不要派", "别派了",
                    "先不要做", "不用做了")


def _watchdog_last_activity(g):
    """看门狗活动水位: 老板/成员消息 (派单、交付、领队动作)。
    系统消息是派单/唤醒的后果, 不算活动, 否则看门狗自己的
    系统行会重置计时、永远唤不醒。"""
    ts = [float(m.get("ts") or 0)
          for m in g.get("messages") or []
          if m.get("kind") in ("owner", "member")]
    return max(ts) if ts else 0.0


def _watchdog_should_wake(g, now=None, threshold_s=300.0):
    """指挥官看门狗判定 (老板 2026-12-21: 5分钟没下一步就
    自查)。返回 (是否唤醒, 原因, 活动水位)。
    执行中且 threshold 内无派单/交付/领队动作才唤醒; 同一
    停滞 (同一活动水位) 只唤醒一次, 有新活动后水位推进、
    自动重置; 老板说停/待确认/已完成不唤醒。"""
    now = float(now or time.time())
    if not _commander_enabled(g):
        return False, "commander_off", 0.0
    if _group_mode(g) != "commander":
        return False, "not_commander_mode", 0.0
    phase = _project_phase(g)
    if phase != "executing":
        return False, "phase_" + phase, 0.0
    msgs = g.get("messages") or []
    if not msgs:
        return False, "no_messages", 0.0
    last = _watchdog_last_activity(g)
    if not last:
        return False, "no_activity", 0.0
    # 老板说停且之后无成员动作: 不唤醒。
    last_owner = next((m for m in reversed(msgs)
                       if m.get("kind") == "owner"), None)
    if last_owner and any(w in str(last_owner.get("text") or "")
                          for w in _BOSS_STOP_WORDS):
        owner_ts = float(last_owner.get("ts") or 0)
        if not any(m.get("kind") == "member"
                   and float(m.get("ts") or 0) > owner_ts
                   for m in msgs):
            return False, "boss_stopped", last
    rounds = g.get("commander_rounds") or []
    if rounds and rounds[-1].get("status") == "stopped":
        return False, "round_stopped", last
    if _commander_auto_cap_reached(g):
        return False, "no_progress_cap", last
    if now - last < float(threshold_s):
        return False, "active", last
    wd = g.get("commander_watchdog") or {}
    if float(wd.get("woken_for_ts") or 0) >= last:
        return False, "already_woken", last
    return True, "stalled", last


def _commander_member_escalation(reply, wid, member_ids, members):
    """技师回复 @领队 时返回领队 wid, 否则 None。

    领队自己回复走
    _commander_leader_targets, 不在这里。"""
    wid = str(wid or "")
    if not wid or wid in _COMMANDER_EXCLUDE:
        return None
    leader = _leader_wid(member_ids, members)
    if not leader or wid == leader:
        return None
    if leader in _parse_mentions(reply, member_ids, members):
        return leader
    return None


def _public_group(g, members, prefs):
    key = "group:" + g["id"]
    read_at = float((prefs.get("read_at") or {}).get(key) or 0)
    unread = sum(1 for m in g.get("messages") or []
                 if m.get("kind") == "member"
                 and float(m.get("ts") or 0) > read_at)
    last = (g.get("messages") or [{}])[-1]
    # 存量消息可能只有 widget 标记、options 还没回填:
    # 对外先剥标记, 前端下一轮轮询拿到回填按钮。
    messages = []
    for m in g.get("messages") or []:
        item = dict(m)
        item["text"] = _clean_widget_text(item.get("text"))
        item["options"] = _clean_options(item.get("options"))
        messages.append(item)
    return {
        "id": g["id"], "title": g.get("title") or "群聊",
        "file_dir": (str(g.get("file_dir") or "")
                     if _valid_dir_component(
                         g.get("file_dir"))
                     else _safe_group_dir_name(
                         g.get("title"))),
        "member_ids": list(g.get("member_ids") or []),
        "members": [{
            "worker_id": wid,
            "label": _member_label(members, wid),
            "is_leader": bool(((members or {}).get(wid) or {}).get("is_leader") or str(wid) == "leader"),
            "dispatch_enabled": bool(
                ((members or {}).get(wid) or {})
                .get("dispatch_enabled")),
            "session": (g.get("sessions") or {}).get(wid) or {},
        } for wid in g.get("member_ids") or []],
        "sessions": g.get("sessions") or {},
        "commander": _commander_enabled(g),
        "mode": _group_mode(g),
        "review": _review_public(g),
        "commander_project": _commander_project(g),
        "commander_round": _commander_round_public(
            (g.get("commander_rounds") or [None])[-1]),
        "messages": messages,
        "conclusions": g.get("conclusions") or [],
        "created_at": g.get("created_at"),
        "updated_at": g.get("updated_at"),
        "last_at": last.get("at"), "last_ts": last.get("ts"),
        "unread": unread,
        "pinned": key in (prefs.get("pinned") or {}),
        "pinned_at": (prefs.get("pinned") or {}).get(key),
        "muted": key in (prefs.get("muted") or {}),
    }


def _append_message(g, kind, text, worker_id=None, label=None,
                    mentions=None, quote=None, attachments=None,
                    status=None, options=None, option_style=None):
    msg = {
        "id": uuid.uuid4().hex[:16], "kind": kind,
        "worker_id": worker_id, "label": label,
        "text": _clean_widget_text(text)[:20000], "at": _now(),
        "ts": time.time(), "mentions": mentions or [],
        "quote": quote or None,
        "attachments": attachments or [],
        "status": status,
        "options": _clean_options(options),
        "option_style": (str(option_style)[:40]
                         if option_style else None),
        "widget_ids": _widget_ids(text),
    }
    msgs = g.setdefault("messages", [])
    msgs.append(msg)
    # 新消息重新引用了已登记孤儿: 销账, 它不再是孤儿。
    new_stored = {str(a.get("stored_name"))
                  for a in msg.get("attachments") or []
                  if isinstance(a, dict)
                  and _valid_stored_name(a.get("stored_name"))}
    if new_stored and g.get("attachment_orphans"):
        g["attachment_orphans"] = [
            o for o in g["attachment_orphans"]
            if not (isinstance(o, dict)
                    and str(o.get("stored_name") or "")
                    in new_stored)]
    if len(msgs) > _MAX_MESSAGES:
        dropped = msgs[:-_MAX_MESSAGES]
        retained = msgs[-_MAX_MESSAGES:]
        g["messages"] = retained
        # 截断只丢消息, 绝不删文件; 被丢消息独有引用的文件
        # 登记 attachment_orphans 供对账追踪, 仍被保留消息/
        # 轮次等引用的不登记。登记表封顶后溢出文件仍会在
        # reconcile 的 orphan 报告里出现, 不会不可追踪。
        retained_stored = set()
        for ref in _iter_attachment_dicts(retained):
            if _valid_stored_name(ref.get("stored_name")):
                retained_stored.add(str(ref["stored_name"]))
        for key, value in g.items():
            if key in ("messages", "attachment_orphans"):
                continue
            for ref in _iter_attachment_dicts(value):
                if _valid_stored_name(ref.get("stored_name")):
                    retained_stored.add(
                        str(ref["stored_name"]))
        orphans = {}
        for item in g.get("attachment_orphans") or []:
            if isinstance(item, dict) and _valid_stored_name(
                    item.get("stored_name")):
                orphans[str(item["stored_name"])] = item
        for old in dropped:
            for att in old.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                stored = str(att.get("stored_name") or "")
                if not _valid_stored_name(stored) or \
                        stored in retained_stored:
                    continue
                orphans[stored] = {
                    "stored_name": stored,
                    "name": att.get("name"),
                    "size": att.get("size"),
                    "sha256": att.get("sha256"),
                    "source_key": att.get("source_key"),
                    "group_id": att.get("group_id")
                    or str(g.get("id") or ""),
                    "nas_rel_path": att.get("nas_rel_path"),
                    "reason": "message_truncation",
                    "message_id": old.get("id"),
                    "orphaned_at": _now()}
        if orphans:
            g["attachment_orphans"] = \
                list(orphans.values())[-10000:]
    g["updated_at"] = msg["at"]
    return msg


def _msg_time(m):
    """消息时间 (TZ 环境变量时区, 默认 UTC) MM-DD HH:MM。"""
    try:
        ts = float(m.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    if not ts:
        return ""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(os.environ.get("TZ") or "UTC")
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    return datetime.fromtimestamp(ts, tz).strftime("%m-%d %H:%M")


def _msg_line(m):
    who = ("老板" if m.get("kind") == "owner"
           else m.get("label") or "系统")
    text = _clean_widget_text(m.get("text"))

    def _att_label(a):
        name = str(a.get("name") or "附件")
        size = a.get("size")
        return (f"{name}({int(size)}字节)"
                if isinstance(size, (int, float)) and size
                else name)
    atts = "、".join(_att_label(a)
                     for a in m.get("attachments") or []
                     if isinstance(a, dict))
    if atts:
        text = (text + f" [附件: {atts}]").strip()
    opts = _clean_options(m.get("options"))
    if opts:
        text = (text + " [老板可选: "
                + " / ".join(opts) + "]").strip()
    if not text:
        return ""
    when = _msg_time(m)
    return (f"[{when}] {who}：{text[:_CONTEXT_MSG_CHARS]}"
            if when else f"{who}：{text[:_CONTEXT_MSG_CHARS]}")


def _concl_snapshot(g):
    return [[c.get("id"), c.get("status"), c.get("text")]
            for c in g.get("conclusions") or []]


def _members_snapshot(g, members):
    return [[w, _member_label(members, w)]
            for w in g.get("member_ids") or []]


def _context_lines(messages):
    """按最近优先取上下文, 返回 (chronological lines, omitted)。

    条数与字符双上限防止长群把单次注入撑爆; 正常项目一轮
    增量远低于上限, 成员无需老板/领队再手动补背景。
    """
    picked, chars = [], 0
    for m in reversed(messages or []):
        line = _msg_line(m)
        if not line:
            continue
        if (len(picked) >= _CONTEXT_MAX_MESSAGES
                or chars + len(line) > _CONTEXT_MAX_CHARS):
            break
        picked.append(line)
        chars += len(line) + 1
    picked.reverse()
    total = sum(1 for m in messages or [] if _msg_line(m))
    return picked, max(0, total - len(picked))


def _group_state_lines(g, members, wid):
    """每位成员每轮都自动知道的当前群状态快照。"""
    title = g.get("title") or "群聊"
    lines = [
        f"你已直通群聊「{title}」，当前身份："
        f"{_member_label(members, wid)}。",
        "下面是系统自动同步的群状态与群消息；你就在这个群里，"
        "直接使用这些信息，不要说看不到群聊、没有上下文，"
        "也不要让老板或领队复述/转发群里已有内容。",
        "群成员：" + "、".join(
            _member_label(members, w)
            for w in g.get("member_ids") or []),
        "需要老板点选确认时可用官方选项卡，群里会渲染成"
        "可点按钮；不要把 widget 标记手写进正文。",
    ]
    if _group_mode(g) == "review":
        lines.append("群模式：📝剧本评审（串行互审，最后汇总定稿）")
        rv = g.get("review") or {}
        if rv.get("order"):
            order = [str(w) for w in rv["order"]]
            idx = int(rv.get("idx") or 0)
            st = {"running": "评审中", "done": "已汇总定稿",
                  "stopped": "已停止", "failed": "已中断"}.get(
                      rv.get("status"), rv.get("status"))
            cur = (_member_label(members, order[idx])
                   if rv.get("status") == "running"
                   and idx < len(order) else "无")
            lines.append(
                f"评审链：{' → '.join(_member_label(members, w) for w in order)}"
                f"；状态：{st}；当前第{min(idx + 1, len(order))}/"
                f"{len(order)}棒（{cur}）。")
    proj = _commander_project(g)
    phase = {"confirming": "待确认细节",
             "executing": "执行中",
             "done": "已汇总完成"}.get(
                 proj["phase"], proj["phase"])
    lines.append(f"项目阶段：{phase}")
    if proj["brief"]:
        lines.append("项目确认单：" + proj["brief"][:4000])
    concl = g.get("conclusions") or []
    if concl:
        lines.append("共享结论：")
        for c in concl:
            tag = "已定" if c.get("status") == "done" else "待定"
            lines.append(f"- [{tag}] {c.get('text')}")
    active = _commander_active_round(g)
    if active:
        results = active.get("results") or {}
        done = [w for w in active.get("targets") or []
                if (results.get(w) or {}).get("status") == "done"]
        pend = [str(w) for w in active.get("pending") or []]
        lines.append(
            f"指挥官第{active.get('round')}轮："
            f"已回{'、'.join(_member_label(members, w) for w in done) or '无'}；"
            f"还差{'、'.join(_member_label(members, w) for w in pend) or '无'}。")
        tasks = active.get("tasks") or {}
        if tasks:
            lines.append("本轮分工：")
            for w in active.get("targets") or []:
                if tasks.get(str(w)):
                    lines.append(
                        f"- {_member_label(members, w)}："
                        f"{str(tasks[str(w)])[:1000]}")
    # 最近附件索引: 成员先知道群里已有何文件; 真正需要取用
    # 的附件由系统二进制直写工作区并在任务后附落点/校验。
    atts = []
    seen = set()
    for m in reversed(g.get("messages") or []):
        for a in m.get("attachments") or []:
            if not isinstance(a, dict):
                continue
            name = str(a.get("name") or "附件")
            key = (name, a.get("size"), a.get("stored_name"))
            if key in seen:
                continue
            seen.add(key)
            size = a.get("size")
            suffix = (f"（{int(size)}字节）"
                      if isinstance(size, (int, float)) and size
                      else "")
            atts.append(f"{name}{suffix}")
            if len(atts) >= 30:
                break
        if len(atts) >= 30:
            break
    if atts:
        lines.append("群里最近附件：" + "、".join(reversed(atts)))
    return lines


def _commander_prompt_line(g, members, wid):
    """领队在群里是指挥官: 回复 @ 谁, 系统自动触发谁干活。"""
    cfg = (members or {}).get(str(wid)) or {}
    if not (str(wid) == "leader" or cfg.get("is_leader")):
        return ""
    if not _commander_enabled(g) or _group_mode(g) == "review":
        return ""
    status = ""
    active = _commander_active_round(g)
    if active:
        done = [w for w in active.get("targets") or []
                if ((active.get("results") or {}).get(w)
                    or {}).get("status") == "done"]
        pend = [str(w) for w in active.get("pending") or []]
        status = (
            f"当前指挥官第{active.get('round')}轮执行中："
            f"已回{'、'.join(_member_label(members, w) for w in done) or '无'}；"
            f"还差{'、'.join(_member_label(members, w) for w in pend) or '无'}。"
            "老板执行中问进度就按这个如实汇报还差谁、差什么，"
            "不要重复派已在执行的人，也不要等齐了才回。")
    proj = _commander_project(g)
    if proj["phase"] == "confirming":
        status += ("当前项目阶段：待确认细节。老板建群后先跟你"
                   "确认细节，你先回复【项目确认单】：目标、"
                   "交付物、规格/时长、约束锚点、拟分工、验收"
                   "标准、待老板确认项；细节不清就只问关键问题。"
                   "老板回「确认开始」前不要逐行 @ 派活，系统"
                   "会拦截。老板说直接做/不用确认则立即派活。")
    elif proj["brief"]:
        status += "项目确认单（老板已确认，按此调度）：" + \
            proj["brief"][:1500] + "。"
    return (status + "你是默认指挥官：群里所有活先交给你拆派，老板点名或单一专长也由你转派，不要让老板自己 @。"
            "需要派活就在回复里逐行写「@X号技师: 具体子任务+"
            "交付要求」，系统逐人提取子任务并行触发、等齐后"
            "自动交回你验收；验收齐全直接汇总定稿，缺项才"
            "@具体人追派，最多3轮。不能并行的依赖任务串行："
            "上一步没完成不要提前派下一步，只派当前可执行步；"
            "确需同轮列出依赖步，在子任务里写明「依赖：X号"
            "技师完成」，系统挂起等上一步回群交付后自动派"
            "下一步。无依赖的才并行全派。技师曾回等素材/"
            "等上一步的，依赖到齐后重新通知同一任务并写明"
            "已到/重新通知，系统会重触发、不被同任务去重拦。"
            "简单问题直接答、不要乱 @ 人。只有行首逐行"
            "「@X号技师: 子任务」才真触发派活，叙述/下一步/"
            "验收汇总里提到技师不要加 @；不要重复派已在执行"
            "或已完成的任务。技师额度失败系统自动换同专长备选、"
            "无备选按额度可用派通用成员并带完整交接，你不用"
            "手动换人，验收时核接手人交付即可。"
            "统一口径：派活、进度、交付、验收全在群聊指挥官里；"
            "私聊只许文件直传和文件名/字节核对，且只复用本群专用旁聊、不新建项目旁聊，"
            "传完必须回群确认，不在私聊派活或交付。"
            "派完一句话汇总。")



def _fit_prompt_bytes(prompt, max_bytes=20000):
    """协议帧上限 65535 字节: 全量上下文中文 1.5 万字就超帧,
    发送必失败且报不确定 (2026-12-21 2号两次漏派根因)。
    超限截中间历史, 保头部状态快照与尾部本次任务/令牌。
    上限按 20000 UTF-8 字节: 协议 JSON 转义中文后约膨胀
    2 倍, 36559 字节仍超帧实测。"""
    data = str(prompt or "").encode("utf-8")
    if len(data) <= max_bytes:
        return prompt
    marker = "\n（上下文过长已截断中间历史；以头部状态快照与尾部本次任务为准）\n".encode("utf-8")
    head = data[:3000].decode("utf-8", "ignore")
    tail = data[-(max_bytes - 3000 - len(marker)):].decode(
        "utf-8", "ignore")
    return head + marker.decode("utf-8") + tail


def _build_prompt(g, members, wid, current_text, current_msg_id):
    """组自动群上下文, 返回 (prompt, 待提交水位, 是否全量)。

    成员直通群聊 (2026-12-20): 首次/重建带最近群聊; 后续
    带水位后的全部新群消息 (含不 @ 沉淀的)。无论全量/增量,
    每轮都附当前群状态快照 (成员/阶段/确认单/结论/轮次/
    附件索引), 成员自己知道群里发生了什么, 不靠老板/领队
    手动带上下文。水位发送成功后才提交, 失败不丢上下文。"""
    sess = (g.get("sessions") or {}).get(wid) or {}
    injected = sess.get("injected") or {}
    messages = g.get("messages") or []
    watermark = {
        "session_id": sess.get("session_id"),
        "last_msg_id": current_msg_id,
        "members": _members_snapshot(g, members),
        "conclusions": _concl_snapshot(g),
    }
    full = (not injected
            or not sess.get("session_id")
            or injected.get("session_id") != sess.get("session_id"))
    new_msgs = []
    if not full:
        last_id = injected.get("last_msg_id")
        idx = next((i for i, m in enumerate(messages)
                    if m.get("id") == last_id), None)
        if idx is None:
            full = True  # 水位消息已被裁掉, 全量兜底不丢上下文
        else:
            new_msgs = [m for m in messages[idx + 1:]
                        if m.get("id") != current_msg_id]
    title = g.get("title") or "群聊"
    if full:
        lines = _group_state_lines(g, members, wid) + [""]
        recent, omitted = _context_lines(messages)
        if recent:
            lines.append("共享上下文 · 最近群聊（系统自动同步，"
                         "历史消息带时间）：")
            if omitted:
                lines.append(f"（更早的 {omitted} 条已超出本次"
                             "上下文预算；当前状态与结论以上面"
                             "快照为准，不要续做旧任务）")
            lines += recent
            lines.append("")
        lines.append("注意：以上是群聊背景；本次任务在下面，"
                     "优先处理本次。不要续做或重做历史里已完成/"
                     "已过时的旧任务，除非本次明确要求。")
        lines.append("本次群里给你的任务/消息是："
                     + str(current_text or ""))
        lines.append("请直接以群成员身份处理并回复：指挥官子任务"
                     "就执行交付，讨论就简洁说清观点/结论。"
                     "生成的图片/视频/文件直接附在这条群回复里，"
                     "会自动同步进群；不要走文件交付链，"
                     "不要上传交付目录，不要发到主会话。"
                     "统一口径：派活、进度、交付、验收全在群里；"
                     "私聊只许文件直传和文件名/字节核对，且只复用本群专用旁聊、不新建项目旁聊，"
                     "传完回群确认，不在私聊接活或交付。")
        cmd = _commander_prompt_line(g, members, wid)
        if cmd:
            lines.append(cmd)
        return _fit_prompt_bytes("\n".join(lines)), watermark, True
    lines = _group_state_lines(g, members, wid) + [
        "", f"群聊「{title}」增量（你上次发言后群里的新消息，"
        "系统自动同步，带时间）："]
    new_lines, omitted = _context_lines(new_msgs)
    if omitted:
        lines.append(f"（更早的 {omitted} 条增量已超出本次"
                     "上下文预算；当前状态与结论以上面快照为准，"
                     "不要据此续做旧任务）")
    lines += new_lines or ["（无新消息）"]
    lines.append("注意：以上是群聊背景；本次任务在下面，"
                 "优先处理本次。不要续做或重做历史里已完成/"
                 "已过时的旧任务，除非本次明确要求。")
    lines.append("本次群里给你的任务/消息是："
                 + str(current_text or ""))
    lines.append("请直接以群成员身份处理并回复：指挥官子任务"
                 "就执行交付，讨论就简洁说清观点/结论。"
                 "生成的图片/视频/文件直接附在这条群回复里，"
                 "会自动同步进群；不要走文件交付链，"
                 "不要发到主会话。统一口径：派活、进度、交付、"
                 "验收全在群里；私聊只许文件直传和文件名/字节"
                 "核对，传完回群确认。")
    cmd = _commander_prompt_line(g, members, wid)
    if cmd:
        lines.append(cmd)
    return _fit_prompt_bytes("\n".join(lines)), watermark, False


def _shared_context(g, members, current_text):
    """全量注入 (兼容旧调用/测试)。"""
    prompt, _wm, _full = _build_prompt(
        g, members, None, current_text, None)
    return prompt


def register_group_chat_admin(app, ctx):
    """挂载群聊页面与 API。ctx 注入成员/协议/派单/文件能力。"""
    check_session = ctx["check_session"]
    get_members = ctx["get_members"]
    render_shell = ctx["render_shell"]
    create_session_fn = ctx.get("create_session_fn")
    list_sessions_fn = ctx.get("list_sessions_fn")
    archive_session_fn = ctx.get("archive_session_fn")
    group_send_fn = ctx.get("group_send_fn")
    history_fn = ctx.get("history_fn")
    fetch_member_file_fn = ctx.get("fetch_member_file_fn")
    # 转派单只认 admin 注入的 dispatch_task_fn
    # (wid, message, contract, idem); 私聊 dispatch_fn
    # 签名/语义不同, 绝不 fallback (旧版读错名, 转派单
    # 恒报通道不可用)。
    dispatch_task_fn = ctx.get("dispatch_task_fn")
    deliveries_dir = ctx.get("deliveries_dir")
    group_file_access_fn = ctx.get("group_file_access_fn")
    revoke_group_file_tokens_fn = ctx.get(
        "revoke_group_file_tokens_fn")

    def _archive_sessions_async(sessions):
        """异步归档专用旁聊; sessions 为报告 dict 或
        (wid, session_id) 元组, 同会话只归档一次。"""
        seen = set()
        for item in sessions or []:
            if isinstance(item, dict):
                wid = str(item.get("worker_id") or "")
                sid = item.get("session_id")
            else:
                wid, sid = str(item[0]), item[1]
            if not sid or (wid, sid) in seen:
                continue
            seen.add((wid, sid))

            def run(wid=wid, sid=sid):
                if callable(archive_session_fn):
                    try:
                        archive_session_fn(wid, sid)
                    except Exception:  # noqa: BLE001
                        log.warning(
                            "group session archive failed "
                            "wid=%s", wid)
            threading.Thread(target=run, daemon=True).start()

    def _cleanup_purged_groups(report):
        _archive_sessions_async(report.get("sessions"))
        for gid in report.get("purged") or []:
            try:
                import private_chat
                remove_pref = getattr(
                    private_chat, "remove_chat_pref", None)
                if callable(remove_pref):
                    remove_pref("group:" + str(gid))
            except Exception:  # noqa: BLE001
                log.warning(
                    "group chat pref cleanup failed gid=%s",
                    gid)
            if callable(revoke_group_file_tokens_fn):
                try:
                    revoke_group_file_tokens_fn(gid)
                except Exception:  # noqa: BLE001
                    log.warning(
                        "group file token revoke failed "
                        "gid=%s", gid)

    def _purge_groups_and_cleanup(group_ids):
        report = purge_groups(group_ids, deliveries_dir)
        if report.get("purged"):
            _cleanup_purged_groups(report)
        return report

    def _purge_deleted_groups_and_cleanup():
        report = purge_deleted_groups(deliveries_dir)
        if report.get("purged"):
            _cleanup_purged_groups(report)
        return report

    def _record_group_upload_pending(ref, gid):
        """群上传登记 pending (未发送过期清理); private_chat
        扩展 group_id 参数后自动带上, 未扩展时兼容旧签名。"""
        try:
            import private_chat
            fn = getattr(private_chat,
                         "_record_chat_upload_pending", None)
            if not callable(fn):
                return
            try:
                params = inspect.signature(fn).parameters
            except (TypeError, ValueError):
                params = {}
            if "group_id" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in params.values()):
                fn(ref, "owner", deliveries_dir, group_id=gid)
            else:
                fn(ref, "owner", deliveries_dir)
        except Exception:  # noqa: BLE001 - 登记失败不丢已传文件
            log.warning(
                "group upload pending record failed gid=%s",
                gid)

    def _clear_group_upload_pending(stored_names, gid=None):
        try:
            import private_chat
            fn = getattr(private_chat,
                         "_clear_chat_upload_pending", None)
            if not callable(fn):
                return
            try:
                params = inspect.signature(fn).parameters
            except (TypeError, ValueError):
                params = {}
            if "group_id" in params:
                fn(list(stored_names or []), deliveries_dir,
                   group_id=gid)
            else:
                fn(list(stored_names or []), deliveries_dir)
        except Exception:  # noqa: BLE001
            log.warning(
                "group upload pending clear failed gid=%s",
                gid)

    # 启动先硬清除已 deleted 旧群, 再迁现行群目录。
    try:
        _purged = purge_deleted_groups(deliveries_dir)
        if _purged.get("purged"):
            log.info("purged deleted groups at startup: %s",
                     _purged["purged"])
            _cleanup_purged_groups(_purged)
    except Exception:  # noqa: BLE001 - 清除失败不挡服务启动
        log.exception("deleted group purge failed")
    if deliveries_dir:
        try:
            migrate_group_file_dirs(deliveries_dir)
        except Exception:  # noqa: BLE001 - 迁移失败不挡服务启动
            log.exception("group file dir migration failed")

    def prefs():
        try:
            import private_chat
            return private_chat.chat_prefs()
        except Exception:
            return {"pinned": {}, "muted": {}, "read_at": {}}

    _options_backfill_inflight = set()
    _options_backfill_attempts = {}

    def backfill_message_options_async(data):
        """选项卡安全扫描 (全员, 2026-12-21 老板定)。

        直达/watcher 任一环漏掉时, 群列表轮询兜底:
        1) 已入群但没按钮的卡按 widget id 回填;
        2) 只在专用旁聊、没推到群的待点选卡补入群;
        3) 老板已在私聊点选的, 选择镜像回群并唤起指挥官,
           不再私聊批完与群脱节。
        只扫有待点选卡/缺按钮/近 30 分钟回复过的成员会话,
        每会话 20 秒最多一次, 不猜选项。"""
        if not callable(history_fn):
            return
        jobs = {}
        now = time.time()
        for g in data.get("groups") or []:
            if g.get("deleted"):
                continue
            sessions = g.get("sessions") or {}
            msgs = g.get("messages") or []
            last_owner_ts = max(
                [float(m.get("ts") or 0) for m in msgs
                 if m.get("kind") == "owner"] or [0])
            for wid, sess in sessions.items():
                wid = str(wid)
                session_id = (sess or {}).get("session_id")
                if not session_id or (sess or {}).get("archived"):
                    continue
                mine = [m for m in msgs
                        if m.get("kind") == "member"
                        and str(m.get("worker_id") or "") == wid]
                pending_card = any(
                    _clean_options(m.get("options"))
                    and float(m.get("ts") or 0) >= last_owner_ts
                    for m in mine)
                missing_opts = any(
                    not _clean_options(m.get("options"))
                    and (m.get("widget_ids")
                         or _widget_ids(m.get("text")))
                    for m in mine)
                recent = any(
                    now - float(m.get("ts") or 0) < 1800
                    for m in mine)
                if not (pending_card or missing_opts or recent):
                    continue
                key = (g.get("id"), wid, session_id)
                if now - float(
                        _options_backfill_attempts.get(key)
                        or 0) < 20:
                    continue
                jobs[key] = True
        for key in jobs:
            with _ENSURE_LOCKS_GUARD:
                if key in _options_backfill_inflight:
                    continue
                _options_backfill_inflight.add(key)
                _options_backfill_attempts[key] = now

            def run(key=key):
                gid, wid, session_id = key
                wake = []
                try:
                    hist = history_fn(
                        wid, sync=True,
                        session_id=session_id) or {}
                    items = [it for it in
                             (hist.get("messages")
                              or hist.get("items") or [])
                             if isinstance(it, dict)]
                    members = get_members() or {}
                    label = _member_label(members, wid)
                    changed = rescued = mirrored = 0
                    with _LOCK:
                        latest = _load()
                        g = _find(latest, gid)
                        if not g:
                            return
                        msgs = g.get("messages") or []
                        known_widgets = {
                            str(x) for m in msgs
                            for x in (
                                list(m.get("widget_ids") or [])
                                + _widget_ids(m.get("text")))}
                        last_owner_ts = max(
                            [float(m.get("ts") or 0)
                             for m in msgs
                             if m.get("kind") == "owner"]
                            or [0])
                        # 1) 缺按钮回填 + 2) 漏推卡补入群
                        for item in items:
                            if item.get("kind") == "owner":
                                continue
                            opts = _clean_options(
                                item.get("options"))
                            if not opts:
                                continue
                            ids = _widget_ids(item.get("text"))
                            hit = next((
                                m for m in msgs
                                if m.get("kind") == "member"
                                and str(m.get("worker_id")
                                        or "") == wid
                                and ids and set(ids) & {
                                    str(x) for x in (
                                        list(m.get("widget_ids")
                                             or [])
                                        + _widget_ids(
                                            m.get("text")))}),
                                None)
                            if hit is not None:
                                if _merge_message_options(
                                        hit, opts,
                                        item.get("option_style"),
                                        ids):
                                    changed += 1
                                continue
                            ts = _item_ts(item)
                            if not ids or set(ids) & known_widgets:
                                continue
                            if item.get("complete") is False:
                                continue
                            if ts and (time.time() - ts > 21600
                                       or ts < last_owner_ts):
                                continue
                            text = _clean_widget_text(
                                item.get("text"))
                            if _recent_duplicate_message(
                                    g, wid, text, []):
                                continue
                            msg = _append_message(
                                g, "member", text,
                                worker_id=wid, label=label,
                                options=opts,
                                option_style=item.get(
                                    "option_style"))
                            msg["source_seq"] = item.get("seq")
                            msg["options_rescued"] = True
                            known_widgets.update(ids)
                            rescued += 1
                        # 3) 私聊点选镜像回群
                        msgs = g.get("messages") or []
                        last_owner_ts = max(
                            [float(m.get("ts") or 0)
                             for m in msgs
                             if m.get("kind") == "owner"]
                            or [0])
                        pending = [
                            m for m in msgs
                            if m.get("kind") == "member"
                            and str(m.get("worker_id")
                                    or "") == wid
                            and _clean_options(m.get("options"))
                            and float(m.get("ts") or 0)
                            >= last_owner_ts]
                        for card in pending:
                            opts = _clean_options(
                                card.get("options"))
                            choice = None
                            for item in items:
                                if item.get("kind") != "owner":
                                    continue
                                text = str(
                                    item.get("text")
                                    or "").strip()
                                if text not in opts:
                                    continue
                                ts = _item_ts(item)
                                if ts and ts < float(
                                        card.get("ts") or 0):
                                    continue
                                choice = text
                            if not choice:
                                continue
                            if any(
                                    m.get("kind") == "owner"
                                    and str(m.get("text")
                                            or "").strip()
                                    == choice
                                    and float(m.get("ts") or 0)
                                    >= float(card.get("ts")
                                             or 0)
                                    for m in msgs):
                                continue
                            if _commander_enabled(g) and \
                                    _project_phase(g) == \
                                    "confirming" and \
                                    _boss_confirms_project(
                                        choice):
                                _project_set(g, "executing")
                            msg = _append_message(
                                g, "owner", choice,
                                label="老板")
                            msg["mirrored_from_private"] = wid
                            g["commander_no_progress_rounds"] = 0
                            mirrored += 1
                            wake.append((choice, msg["id"]))
                            break
                        if changed or rescued or mirrored:
                            _save(latest)
                    if changed or rescued or mirrored:
                        log.info(
                            "group options scan gid=%s wid=%s "
                            "backfilled=%d rescued=%d "
                            "mirrored=%d",
                            gid, wid, changed, rescued,
                            mirrored)
                    for choice, msg_id in wake:
                        # 作者后续回复同步回群; 指挥官按群里
                        # 的选择继续, 不再与群脱节。
                        start_followup(
                            gid, wid, session_id, msg_id,
                            "", time.time(), label,
                            allow_text=True)
                        members = get_members() or {}
                        with _LOCK:
                            g = _find(_load(), gid)
                        leader = _leader_wid(
                            (g or {}).get("member_ids") or [],
                            members) if g else None
                        if leader:
                            threading.Thread(
                                target=reply_worker,
                                args=(gid, leader,
                                      "老板已点选确认（原在私聊"
                                      "点选，现已同步回群）："
                                      + choice
                                      + "\n请指挥官在群里继续"
                                      "推进/派活；若私聊里已"
                                      "执行同一动作不要重复。",
                                      msg_id, [], 1, 0),
                                daemon=True).start()
                except Exception:  # noqa: BLE001
                    log.exception(
                        "group options scan gid=%s wid=%s",
                        gid, wid)
                finally:
                    with _ENSURE_LOCKS_GUARD:
                        _options_backfill_inflight.discard(key)

            threading.Thread(target=run, daemon=True).start()

    def _ensure_lock(gid, wid):
        with _ENSURE_LOCKS_GUARD:
            return _ENSURE_LOCKS.setdefault(
                (gid, str(wid)), threading.Lock())

    # 专属代理节点晚间 TLS 抖动是瞬时错误, 换连接重试常能成
    # (2026-12-17 某成员: 建旁聊一次失败就永久 failed, 前端只
    # 显示「开通中/失败」无重试)。只重试瞬时网络类, 登录失效
    # 等确定性错误不重试。
    _TRANSIENT = ("ssl", "timeout", "timed out", "connection",
                  "curl", "eof", "reset", "refused", "unavailable",
                  "pre_send_error", "create_session_failed")

    def ensure_session(gid, wid):
        """确保成员有群专用旁聊; 已有且未归档直接复用。

        同 (群,成员) 串行去重: 入群开通与 @ 触发不再并发建
        两个。状态机 creating(带 started_at) -> ready/failed,
        前端据此显示开通中/超时/失败+重试, 不无限「开通中」。
        失败原因读 fallback_reason (协议层真因), 不再吞成
        笼统「建旁聊失败」。"""
        with _ensure_lock(gid, wid):
            with _LOCK:
                data = _load()
                g = _find(data, gid)
                if not g or wid not in (g.get("member_ids") or []):
                    return None
                sess = (g.get("sessions") or {}).get(wid) or {}
                if sess.get("session_id") \
                        and not sess.get("archived"):
                    return sess["session_id"]
                title = "群聊：" + str(g.get("title") or "群聊")
            # 只复用群聊专用旁聊: 本地映射丢了也先按精确
            # 标题认领账号里已有的「群聊：群名」, 不重复建,
            # 更不建「项目：XXX」旁聊。
            if callable(list_sessions_fn):
                try:
                    listed = list_sessions_fn(wid) or {}
                    for entry in listed.get("side_chats") or []:
                        if entry.get("title") == title and \
                                entry.get("session_id") and \
                                not entry.get("archived"):
                            _set_session(gid, wid, {
                                "session_id":
                                    entry["session_id"],
                                "title": title, "status": "ready",
                                "archived": False, "error": None,
                                "started_at": None})
                            log.info(
                                "group ensure_session gid=%s "
                                "wid=%s reuse existing dedicated",
                                gid, wid)
                            return entry["session_id"]
                except Exception:  # noqa: BLE001
                    pass
            if not callable(create_session_fn):
                _set_session(gid, wid, {"status": "failed",
                                        "error": "协议不可用"})
                return None
            _set_session(gid, wid, {
                "status": "creating", "error": None,
                "started_at": time.time()})
            last_err = "建旁聊失败"
            for attempt in range(1, 4):
                t0 = time.monotonic()
                try:
                    res = create_session_fn(wid, title) or {}
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False,
                           "detail": f"{type(e).__name__}: {e}"}
                if res.get("ok") and res.get("session_id"):
                    _set_session(gid, wid, {
                        "session_id": res["session_id"],
                        "title": title, "status": "ready",
                        "archived": False, "error": None,
                        "started_at": None})
                    log.info(
                        "group ensure_session gid=%s wid=%s ready "
                        "attempt=%d elapsed=%.1fs", gid, wid,
                        attempt, time.monotonic() - t0)
                    return res["session_id"]
                last_err = str(
                    res.get("fallback_reason")
                    or res.get("detail") or res.get("error")
                    or res.get("status") or "建旁聊失败")[:300]
                log.warning(
                    "group ensure_session gid=%s wid=%s attempt=%d "
                    "elapsed=%.1fs err=%s", gid, wid, attempt,
                    time.monotonic() - t0, last_err[:200])
                if attempt < 3 and any(
                        m in last_err.lower()
                        for m in _TRANSIENT):
                    _set_session(gid, wid, {
                        "status": "creating",
                        "error": f"第{attempt}次失败，重试中",
                        "started_at": time.time()})
                    time.sleep(4 * attempt)
                    continue
                break
            _set_session(gid, wid, {
                "status": "failed", "error": last_err,
                "started_at": None})
            return None

    def _set_session(gid, wid, patch):
        with _LOCK:
            data = _load()
            g = _find(data, gid)
            if not g:
                return
            cur = dict((g.get("sessions") or {}).get(wid) or {})
            cur.update(patch)
            g.setdefault("sessions", {})[wid] = cur
            _save(data)

    _ensure_inflight = set()

    def ensure_all_async(gid, wids):
        for wid in wids:
            if str(wid) in _COMMANDER_EXCLUDE:
                continue
            key = (gid, str(wid))
            with _ENSURE_LOCKS_GUARD:
                if key in _ensure_inflight:
                    continue
                _ensure_inflight.add(key)

            def run(key=key, wid=wid):
                try:
                    ensure_session(gid, wid)
                finally:
                    with _ENSURE_LOCKS_GUARD:
                        _ensure_inflight.discard(key)
            threading.Thread(target=run, daemon=True).start()

    def archive_async(gid, wid, session_id):
        _archive_sessions_async([(wid, session_id)])

    def _group_dir(gid):
        return group_file_dir_name(gid, deliveries_dir)

    def _group_base(gid):
        return os.path.join(deliveries_dir or "/deliveries",
                            "群聊", _group_dir(gid))

    def copy_attachment_to_member(att, wid, members, gid=None):
        """群附件二进制直写进成员工作区并校验。

        优先 服务器 群文件; 未落 服务器/落盘损坏时按附件身份
        (worker_id+rel_path) 从源成员工作区取字节再直写,
        绝不只发 sandbox 路径文字假装已给文件
        (2026-12-20 11号拿不到修订素材教训)。
        """
        att = att if isinstance(att, dict) else {}
        stored = str(att.get("stored_name") or "")
        if not _valid_stored_name(stored):
            stored = ""
        name = str(att.get("name") or stored or "附件")
        fn = ctx.get("direct_write_fn")
        if not callable(fn):
            return f"附件 {name}（直传不可用，未落盘）"
        want = att.get("size")
        want = int(want) if isinstance(want, (int, float)) and want else None
        data = None
        group_id = str(gid or att.get("group_id") or "")
        if group_id and stored:
            att["group_id"] = group_id
            att["nas_rel_path"] = (
                f"群聊/{_group_dir(group_id)}/{stored}")
        if stored and deliveries_dir:
            src = os.path.join(_group_base(group_id), stored) \
                if group_id else os.path.join(
                    deliveries_dir, "群聊", stored)
            legacy = os.path.join(deliveries_dir, "群聊", stored)
            root_link = os.path.islink(os.path.join(
                deliveries_dir, "群聊"))
            base_link = group_id and os.path.islink(
                os.path.dirname(src))
            if group_id and not root_link and not base_link \
                    and not os.path.isfile(src) \
                    and os.path.isfile(legacy) \
                    and not os.path.islink(legacy):
                # 旧共享目录文件只迁入引用它的本群目录;
                # 大小与声明不符不算截断 (源文件可能已变),
                # 只有声明 sha 不一致才不用这份。
                try:
                    os.makedirs(os.path.dirname(src), exist_ok=True)
                    with open(legacy, "rb") as fh:
                        blob = fh.read()
                    declared = _declared_sha(att)
                    if blob and (not declared or hashlib.sha256(
                            blob).hexdigest() == declared):
                        part = src + ".part-" + \
                            uuid.uuid4().hex[:6]
                        with open(part, "wb") as fh:
                            fh.write(blob)
                        os.replace(part, src)
                        os.chmod(src, 0o600)
                except OSError:
                    pass
            if not root_link and not base_link and \
                    os.path.isfile(src) and \
                    not os.path.islink(src):
                try:
                    with open(src, "rb") as fh:
                        data = fh.read()
                except OSError:
                    data = None
                declared = _declared_sha(att)
                if data and declared and hashlib.sha256(
                        data).hexdigest() != declared:
                    data = None  # 服务器 本体与声明哈希不符, 回源重取
                elif data:
                    # 实际字节为准: 回写真实 size/sha, 清旧错。
                    att["size"] = len(data)
                    att["sha256"] = hashlib.sha256(
                        data).hexdigest()
                    att.pop("error", None)
        if not data:
            src_wid = str(att.get("worker_id") or "")
            rel = str(att.get("rel_path") or "").strip()
            if rel.startswith("sandbox://"):
                rel = rel[len("sandbox://"):]
            rel = rel.lstrip("/")
            fetch = ctx.get("fetch_member_file_fn")
            if src_wid and rel.startswith("workspace/") and callable(fetch):
                try:
                    data = fetch(src_wid, rel, want)
                except TypeError:
                    try:
                        data = fetch(src_wid, rel)
                    except Exception:
                        data = None
                except Exception:
                    data = None
        if not data:
            return (f"附件 {name}（文件本体取不到，未直传；"
                    f"不要按路径文字找文件，请回群报卡点）")
        # 源文件大小变化不误判截断: 以实际字节为准,
        # 只有声明 sha256 与实际不一致才拒。
        digest = hashlib.sha256(data).hexdigest()
        declared = _declared_sha(att)
        if declared and declared != digest:
            return f"附件 {name}（源文件哈希不一致，未直传）"
        att["size"] = len(data)
        att["sha256"] = digest
        att.pop("error", None)
        out = fn(wid, name, data)
        if not (isinstance(out, dict) and out.get("ok")):
            return (f"附件 {name}（直传失败："
                    f"{(out or {}).get('detail') or '未知'}）")
        info = out.get("file") or {}
        rel = info.get("rel_path") or ""
        got = info.get("size")
        got_hash = str(info.get("sha256") or "").lower()
        if not rel or got is None or int(got) != len(data) or (
                got_hash and got_hash != digest):
            return (f"附件 {name}（直传校验失败：落盘 {got} / "
                    f"应 {len(data)} 字节，哈希 {got_hash or '未回'}）")
        return (f"附件 {name} 已二进制直传到你的工作区，"
                f"路径 {rel}，{len(data)} 字节，"
                f"SHA256 {digest}，请核对后取用。")

    # ---------- 成员回复附件同步 (2026-12-17) ----------
    # 成员在专用旁聊生成的图/视频/音频/文件在各自工作区,
    # 回复事件只带 rel_path 身份。同步时下载落盘到群文件
    # 目录 (deliveries/群聊), 群消息带 stored_name, 前端
    # 内联显示; 下载失败保留 rel_path 引用, 前端走私聊
    # 文件通道再试, 并如实标同步失败, 不假装已进群。
    _MEDIA_EXT = {
        "image": ("png", "jpg", "jpeg", "gif", "webp", "bmp",
                  "svg", "avif"),
        "video": ("mp4", "mov", "webm", "mkv", "m4v"),
        "audio": ("mp3", "wav", "m4a", "ogg", "flac", "aac",
                  "opus"),
    }

    def _att_kind(name):
        if re.match(r"voice-\d+s\.", str(name or ""), re.I):
            return "audio"
        ext = str(name or "").rsplit(".", 1)[-1].lower() \
            if "." in str(name or "") else ""
        for kind, exts in _MEDIA_EXT.items():
            if ext in exts:
                return kind
        return "file"

    def store_member_attachments(wid, atts, gid=None):
        """附件身份 -> 群消息附件表 (落盘/去重/上限/失败标注)。

        stored_name 由 (成员, rel_path) 哈希定名: 同一附件
        重试/回填多次只落一份。复用/下载后一律写真实
        size+sha256 并清 stale error; 源文件大小与声明不符
        不误判截断 (以实际字节为准), 只有声明 sha256 与
        实际不一致才拒。成功后同 source_key 的群内旧引用
        就地修复并落盘, 调用方保存前须重新 _load (现有
        调用方均如此)。"""
        out, seen = [], set()
        base = _group_base(gid)
        root = os.path.join(deliveries_dir or "", "群聊")
        base_unsafe = bool(deliveries_dir) and (
            os.path.islink(root) or os.path.islink(base))
        for att in atts or []:
            if not isinstance(att, dict):
                continue
            rel = str(att.get("rel_path") or att.get("stored_name")
                      or "").strip().replace("\\", "/")
            if rel.startswith("sandbox://"):
                rel = rel[len("sandbox://"):]
            rel = rel.lstrip("/")
            name = os.path.basename(str(
                att.get("name")
                or rel.rsplit("/", 1)[-1] or "附件"))[:200]
            if not rel or ".." in rel.split("/"):
                continue
            derived_key = hashlib.sha256(
                f"{wid}|{rel.lower()}".encode()).hexdigest()[:16]
            provided_key = str(att.get("source_key") or "")
            key = provided_key if re.fullmatch(
                r"[A-Za-z0-9_\-]{1,64}", provided_key) \
                else derived_key
            if key in seen:
                continue
            seen.add(key)
            declared_size = int(att["size"]) if isinstance(
                att.get("size"), (int, float)) and \
                att["size"] else None
            declared_sha = _declared_sha(att)
            safe = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_",
                          name)[:100].strip("._") or "file"
            derived_stored = f"group-att-{key}-{safe}"
            # 磁盘候选: 已有 stored_name / 定名文件 /
            # 同 source_key 前缀文件 (stale 扩展名找回本体)。
            candidates = []
            att_stored = str(att.get("stored_name") or "")
            if _valid_stored_name(att_stored):
                candidates.append(att_stored)
            candidates.append(derived_stored)
            if not base_unsafe:
                try:
                    prefix = [n for n in os.listdir(base)
                              if n.startswith(
                                  f"group-att-{key}-")]
                except OSError:
                    prefix = []
                prefix.sort(key=lambda n: os.path.getmtime(
                    os.path.join(base, n))
                    if os.path.lexists(os.path.join(base, n))
                    else 0, reverse=True)
                candidates.extend(prefix)
            candidate = None
            for cand in candidates:
                if not _valid_stored_name(cand):
                    continue
                cand_path = os.path.join(base, cand)
                if os.path.isfile(cand_path) and \
                        not os.path.islink(cand_path) and \
                        os.path.getsize(cand_path) > 0:
                    candidate = cand
                    break
            dest_name = candidate or derived_stored
            dest = os.path.join(base, dest_name)
            item = {"name": name, "rel_path": rel,
                    "worker_id": str(wid),
                    "kind": _att_kind(dest_name),
                    "source_key": key,
                    "group_id": str(gid or ""),
                    "nas_rel_path": (
                        f"群聊/{_group_dir(gid)}/{dest_name}")}
            if declared_size:
                item["size"] = declared_size
            if declared_sha:
                item["sha256"] = declared_sha
            if base_unsafe:
                item["error"] = "群文件目录不安全，未同步进群"
                out.append(item)
                continue
            disk_size = disk_sha = None
            if candidate:
                disk_size = os.path.getsize(dest)
                disk_sha = _file_sha256(dest)
                if declared_sha == disk_sha or (
                        not declared_sha and (
                            not declared_size
                            or declared_size == disk_size)):
                    item.update({
                        "stored_name": dest_name,
                        "size": disk_size, "sha256": disk_sha})
                    item.pop("error", None)
                    out.append(item)
                    continue
            data = None
            if callable(fetch_member_file_fn) \
                    and rel.startswith("workspace/"):
                try:
                    # expected_size 只是提示: 源端以 stat
                    # 实际大小为准, 大小变化不算截断。
                    data = fetch_member_file_fn(
                        wid, rel, declared_size)
                except TypeError:
                    try:
                        data = fetch_member_file_fn(wid, rel)
                    except Exception:  # noqa: BLE001
                        data = None
                except Exception:  # noqa: BLE001
                    data = None
            if data and len(data) > _MAX_UPLOAD:
                item["error"] = "附件超过 100MB，未同步进群"
            elif data and declared_sha and hashlib.sha256(
                    data).hexdigest() != declared_sha:
                item["error"] = "附件哈希不一致，未同步进群"
            elif data:
                try:
                    os.makedirs(base, exist_ok=True)
                    if os.path.islink(base):
                        raise OSError("group dir symlink")
                    part = dest + ".part-" + uuid.uuid4().hex[:6]
                    try:
                        with open(part, "wb") as fh:
                            fh.write(data)
                        os.replace(part, dest)
                    finally:
                        if os.path.lexists(part):
                            os.unlink(part)
                    os.chmod(dest, 0o600)
                    item.update({
                        "stored_name": dest_name,
                        "size": len(data),
                        "sha256": hashlib.sha256(
                            data).hexdigest()})
                    item.pop("error", None)
                except OSError:
                    item["error"] = "附件落盘失败"
            elif candidate and (not declared_sha
                                or declared_sha == disk_sha):
                # 取源失败但磁盘本体还在: 按真实元数据复用,
                # 不把已有文件报成同步失败。
                item.update({"stored_name": dest_name,
                             "size": disk_size,
                             "sha256": disk_sha})
                item.pop("error", None)
            elif candidate and declared_sha:
                item["error"] = "附件哈希不一致，未同步进群"
            else:
                item["error"] = "附件同步失败，点开再试"
            out.append(item)
        good = [a for a in out if a.get("stored_name")
                and not a.get("error")]
        if gid and good:
            try:
                with _LOCK:
                    data = _load()
                    g = _find(data, gid)
                    if g and _repair_attachment_refs(g, good):
                        _save(data)
            except Exception:  # noqa: BLE001
                log.warning(
                    "group attachment ref repair failed "
                    "gid=%s", gid)
        return out

    def _history_item_atts(items, idx):
        """历史回复项附件 + 相邻媒体呈现项附件 (去重)。

        生成图/视频有时是回复项自带 attachments, 有时是紧邻
        的 delta.presentation 归一化项。呈现项 text 是标题/
        alt (如「比基尼美女跳舞30秒」), 不是文件名, 旧逻辑
        按 text==文件名匹配永远合不上 (2026-12-17 视频没进
        群的一层)。本项无附件时, 相邻呈现项 (短标题、无句
        末标点) 的附件并入本项; 本项已有附件不抢相邻的,
        防串下一条的图。"""
        out, seen = [], set()

        def _presentation_like(j):
            # 呈现项: 带附件、标题短/即文件名, 非 owner 注入。
            if j < 0 or j >= len(items):
                return False
            item = items[j]
            atts = item.get("attachments") or []
            if not atts or item.get("kind") == "owner":
                return False
            text = str(item.get("text") or "").strip()
            names = [a.get("name") for a in atts
                     if isinstance(a, dict)]
            return text in names or (
                len(text) <= 60
                and not text.endswith(
                    ("。", "！", "？", ".", "!", "?")))

        # 多附件一条回复在历史里是正式稿 + 一串呈现项 (每
        # 文件一项)。旧逻辑只并 ±1 项、且本项已有附件就不
        # 并相邻项, 一串文件只剩第一个 (2026-12-21)。改
        # 为整串连续呈现项全并 (左右展开到非呈现项为止)。
        lo = idx
        while _presentation_like(lo - 1):
            lo -= 1
        hi = idx
        while _presentation_like(hi + 1):
            hi += 1
        for j in range(lo, hi + 1):
            item = items[j]
            atts = item.get("attachments") or []
            for att in atts:
                if not isinstance(att, dict):
                    continue
                rel = str(att.get("rel_path")
                          or att.get("stored_name") or "")
                if rel and rel.lower() not in seen:
                    seen.add(rel.lower())
                    out.append(att)
        return out

    # 瞬时错误 (网关 502/超时/EOF/连接中断) 发送前失败时
    # 消息确定未发出, 群层再退避重试, 不一次失败就未送达
    # (2026-12-17 @5号 502)。结果不确定的绝不自动重发。
    _SEND_TRANSIENT = (
        "502", "503", "504", "service unavailable",
        "bad gateway", "timeout", "timed out", "eof", "ssl",
        "connection", "curl", "reset", "refused", "unavailable",
        "websocketclosed", "pre_send_error")

    def _friendly_send_error(detail):
        """原始英文错误 -> 中文人话; 真因只记日志不露给老板。"""
        text = str(detail or "").lower()
        if any(m in text for m in (
                "service unavailable", "bad gateway", "502",
                "503", "504")):
            return "服务暂时不可用"
        if "timeout" in text or "timed out" in text:
            return "连接超时"
        if any(m in text for m in (
                "cookie", "login", "登录", "unauthorized", "401")):
            return "登录状态不可用，请重新登录后再试"
        if "disabled" in text or "协议" in text:
            return "协议通道未开启"
        if any(m in text for m in (
                "ssl", "eof", "connection", "curl", "reset",
                "websocket")):
            return "网络连接中断"
        return "发送失败"

    def _append_undelivered(g, wid, label, friendly,
                            owner_msg_id, current_text):
        msg = _append_message(
            g, "system",
            f"@{label}未送达：{friendly}，可点重发只补发给"
            f"{label}（群聊只走专用旁聊，未改发主会话）",
            worker_id=wid, label="系统")
        msg["resend_wid"] = wid
        msg["resend_owner_msg_id"] = owner_msg_id
        msg["resend_text"] = str(current_text or "")[:2000]
        return msg

    _reply_locks = {}

    def _reply_lock(gid, wid):
        with _ENSURE_LOCKS_GUARD:
            return _reply_locks.setdefault(
                (gid, str(wid)), threading.Lock())

    # ---------- 异步生成后续同步 (2026-12-17 视频没进群) ----------
    # 成员先回「生成中」再异步附成品时, 发送等待在静默上限
    # 就收走中间回复, 后续带附件消息没人再同步, 群里永远
    # 只有「生成中」(30 秒视频生成约 5 分钟, 图片快所以没
    # 暴露)。修法不是拉长等待堵群回复, 而是中间回复先入群,
    # 后台 watcher 轮询专用旁聊历史, 把后续正式回复/附件
    # 作为新群消息同步进来; 普通聊天不触发, 不变慢。
    _EXPECT_MEDIA_KEYS = ("生成", "图片", "图", "视频", "音频",
                          "文件", "附件", "海报", "封面", "文档",
                          "表格", "演示", "压缩包")
    _INTERIM_MARKERS = ("生成中", "正在生成", "生成好了直接",
                        "好了直接发", "好了直接附", "这就来生成",
                        "我来生成", "正在制作", "制作中")
    _FAIL_MARKERS = ("被安全检查拦", "没生成出来", "生成失败",
                     "无法生成", "生成不了", "额度已达上限",
                     "额度用满", "额度不足", "视频额度")
    _followup_inflight = {}

    def _item_ts(item):
        ts = item.get("ts")
        if isinstance(ts, (int, float)) and ts:
            return float(ts)
        at = str(item.get("at") or "")
        try:
            return datetime.fromisoformat(
                at.replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0

    def _is_group_injection(text):
        text = str(text or "").lstrip()
        return text.startswith("群聊「") or \
            text.startswith("你正在群聊") or \
            "共享上下文" in text[:80]

    def start_followup(gid, wid, session_id, owner_msg_id,
                       initial_text, started_ts, label,
                       allow_text=False,
                       already_synced_atts=False,
                       quiet_exit=False):
        if not callable(history_fn) or not session_id:
            return False
        # 同群同成员只留最新 watcher: 旧 watcher 继续跑会把
        # 后续旁聊消息按旧 owner 串进群并重复触发指挥官。
        key = (gid, str(wid))
        token = str(owner_msg_id or "")
        with _ENSURE_LOCKS_GUARD:
            if _followup_inflight.get(key) == token:
                return False
            _followup_inflight[key] = token

        def run():
            try:
                _followup_watcher(gid, wid, session_id,
                                  owner_msg_id, initial_text,
                                  started_ts, label, allow_text,
                                  already_synced_atts,
                                  quiet_exit)
            except Exception:  # noqa: BLE001 - watcher 不拖垮群聊
                log.exception("group followup gid=%s wid=%s",
                              gid, wid)
            finally:
                with _ENSURE_LOCKS_GUARD:
                    if _followup_inflight.get(key) == token:
                        _followup_inflight.pop(key, None)
        threading.Thread(target=run, daemon=True).start()
        return True

    def _followup_watcher(gid, wid, session_id, owner_msg_id,
                          initial_text, started_ts, label,
                          allow_text=False,
                          already_synced_atts=False,
                          quiet_exit=False):
        try:
            poll_s = max(0.05, float(os.environ.get(
                "MUSEHUB_GROUP_FOLLOWUP_POLL_S") or 20))
        except Exception:
            poll_s = 20.0
        try:
            timeout_s = max(poll_s, float(os.environ.get(
                "MUSEHUB_GROUP_FOLLOWUP_TIMEOUT_S") or 2400))
        except Exception:
            timeout_s = 2400.0
        started_ts = float(started_ts or time.time())
        deadline = started_ts + timeout_s
        fresh = time.time() <= deadline
        baseline_seq = None
        injection_seq = None
        seen_sig = {}
        synced_any = False
        # 多附件救援: 直达已落一部分时 watcher 仍要守到
        # 静默期满, 逐个到达的后续附件才不会丢。已同步
        # 过附件后 quiet 秒无新附件才退出; 还没同步到
        # 任何附件时按原 timeout 等生成 (最长 2400s)。
        try:
            quiet_s = max(0.0, float(os.environ.get(
                "MUSEHUB_GROUP_FOLLOWUP_QUIET_S")
                or os.environ.get(
                    "PMO_GROUP_FOLLOWUP_QUIET_S")
                or 150))
        except Exception:
            quiet_s = 150.0
        # quiet_exit: 直达已是正式回复, watcher 只守选项卡/
        # 附件救援静默期, 不守满 40 分钟 (全员每次注入都挂)。
        synced_atts = bool(already_synced_atts or quiet_exit)
        last_new_att_at = time.time()
        _watch_member_ids = []
        while True:
            with _ENSURE_LOCKS_GUARD:
                if _followup_inflight.get((gid, str(wid))) != \
                        str(owner_msg_id or ""):
                    return  # 已被新一轮 watcher 取代
            # 群/成员/会话还在才继续; 被移出或换会话就停。
            with _LOCK:
                g = _find(_load(), gid)
                if not g or wid not in (g.get("member_ids") or []):
                    return
                sess = (g.get("sessions") or {}).get(wid) or {}
                if sess.get("session_id") != session_id \
                        or sess.get("archived"):
                    return
                _watch_member_ids = list(
                    g.get("member_ids") or [])
            try:
                hist = history_fn(wid, sync=True,
                                  session_id=session_id) or {}
            except Exception:
                hist = {}
            items = [it for it in
                     (hist.get("messages") or hist.get("items")
                      or []) if isinstance(it, dict)
                     and isinstance(it.get("seq"), (int, float))]
            items.sort(key=lambda it: it["seq"])
            if items and baseline_seq is None:
                initial_text = str(initial_text or "").strip()
                match = None
                if initial_text:
                    for it in items:
                        if it.get("kind") == "owner":
                            continue
                        if str(it.get("text") or "").strip() \
                                != initial_text:
                            continue
                        ts = _item_ts(it)
                        if ts and ts < started_ts - 300:
                            continue
                        match = it
                        break  # 首条匹配, 不被同文状态条顶替
                if match is not None:
                    baseline_seq = int(match["seq"])
                    owners = [int(it["seq"]) for it in items
                              if it.get("kind") == "owner"
                              and it["seq"] < baseline_seq]
                    injection_seq = owners[-1] if owners else None
                else:
                    owners = [it for it in items
                              if it.get("kind") == "owner"]
                    if owners:
                        injection_seq = int(owners[-1]["seq"])
                        baseline_seq = injection_seq
                    else:
                        baseline_seq = int(items[-1]["seq"])
                log.info("group followup start gid=%s wid=%s "
                         "baseline=%s injection=%s",
                         gid, wid, baseline_seq, injection_seq)
            if items and baseline_seq is not None:
                # 窗口: 只到下一次注入之前。后续群 @/直聊的
                # 回复归新一轮直达或新 watcher, 旧 watcher
                # 本不该再同步, 否则同文/同附件重复入群。
                window_end = None
                if injection_seq is not None:
                    for it in items:
                        if it.get("kind") == "owner" \
                                and it["seq"] > injection_seq:
                            window_end = int(it["seq"])
                            break
                cands = []
                _watch_members = get_members() or {}
                _is_leader_w = str(wid) == "leader" or bool(
                    (_watch_members.get(str(wid))
                     or {}).get("is_leader"))
                for idx, it in enumerate(items):
                    seq = int(it["seq"])
                    if seq <= baseline_seq:
                        continue
                    # 选项卡是老板待点选的终稿, 即使下一轮注入
                    # 已进来也不能被窗口关在外面 (全员同口径);
                    # 过期卡前端会因后续老板消息自动禁用。
                    _dispatch_targets = (
                        _commander_leader_targets(
                            str(it.get("text") or ""),
                            _watch_member_ids,
                            _watch_members)
                        if _is_leader_w else [])
                    if window_end is not None \
                            and seq >= window_end \
                            and not _clean_options(
                                it.get("options")) \
                            and not _dispatch_targets:
                        continue
                    if it.get("kind") == "owner":
                        continue
                    text = str(it.get("text") or "").strip()
                    if not text or _is_group_injection(text):
                        continue
                    if text == str(initial_text or "").strip():
                        continue
                    ts = _item_ts(it)
                    if ts and ts < started_ts - 120:
                        continue
                    atts = _history_item_atts(items, idx)
                    # watcher 只同步异步成品/失败。状态、确认、
                    # 领队汇总等纯文本直达已处理, 再同步就是
                    # 重复回复; 仅无回复且非媒体任务才收文本终稿。
                    if not atts and not any(
                            m in text for m in _FAIL_MARKERS):
                        # allow_text 仅无回复非媒体/评审当前棒
                        # 时为真 (领队评审汇总终稿也要同步)。
                        # 选项卡是可点终稿, 即使纯文本也同步。
                        # 领队纯文本必同步 (2026-12-21 派单丢单
                        # 根治): 领队先回进度话被直达收走, 子
                        # agent 回传后的派单/汇报是同轮后续纯
                        # 文本, 旧逻辑当重复文本丢弃, 群里无单
                        # 可派。领队专用旁聊的回复本就全归群。
                        if not allow_text and not _is_leader_w \
                                and not _clean_options(
                                    it.get("options")):
                            continue
                    cands.append((seq, text, atts, it))
                for pos, (seq, text, atts, it) in enumerate(cands):
                    att_rels = tuple(sorted(
                        str(a.get("rel_path") or "").lower()
                        for a in atts if isinstance(a, dict)))
                    # 呈现项已被前一条正式稿合并附件, 不单发。
                    if atts and pos > 0 and set(att_rels) <= set(
                            str(a.get("rel_path") or "").lower()
                            for a in cands[pos - 1][2]
                            if isinstance(a, dict)):
                        continue
                    interim = any(m in text
                                  for m in _INTERIM_MARKERS)
                    if interim and not atts and not _clean_options(
                            it.get("options")):
                        continue
                    # 无附件的非末条多半是草稿/被后续稿取代;
                    # 带选项卡的是待点选终稿, 不按草稿丢。
                    if not atts and pos < len(cands) - 1 \
                            and not _is_leader_w \
                            and not _clean_options(
                                it.get("options")):
                        continue
                    sig = (text, att_rels)
                    age = time.time() - _item_ts(it) \
                        if _item_ts(it) else 9999
                    if _is_leader_w and _commander_leader_targets(
                            text, _watch_member_ids,
                            _watch_members) \
                            and not it.get("complete") \
                            and age < 120 \
                            and seen_sig.get(seq) != sig:
                        # 派单文本还在生成/未稳定: 等下一轮
                        # 同文确认再同步触发, 防截断派单。
                        seen_sig[seq] = sig
                        continue
                    if age < 45 and not it.get("complete") \
                            and seen_sig.get(seq) != sig:
                        seen_sig[seq] = sig
                        continue
                    seen_sig[seq] = sig
                    stored = store_member_attachments(wid, atts, gid) \
                        if atts else []
                    keys = {a.get("source_key") for a in stored
                            if a.get("source_key")}
                    with _LOCK:
                        data = _load(); g = _find(data, gid)
                        if not g:
                            return
                        dup_msg = _find_duplicate_message(
                            g, wid, text, stored,
                            owner_msg_id=owner_msg_id)
                        dup = dup_msg is not None
                        # 整串合并后同一正式稿会多次入选、
                        # 附件逐个变多: 只挂新增的, 已入群
                        # 的不重复挂卡。
                        stored_new = _filter_duplicate_atts(
                            g, wid, stored) if stored else []
                        if not dup and stored and not stored_new:
                            dup = True  # 同一成品已直达入群
                        if stored_new:
                            stored = stored_new
                        # 同 seq 已同步过但这次有新增附件
                        # (整串呈现项逐个到达) 不算重复。
                        if not dup and not stored_new:
                            for m in g.get("messages") or []:
                                if m.get("kind") == "member" \
                                        and m.get("worker_id") == wid \
                                        and m.get("source_seq") == seq:
                                    dup = True
                                    dup_msg = m
                                    break
                        if dup and dup_msg is not None and \
                                _merge_message_options(
                                    dup_msg, it.get("options"),
                                    it.get("option_style"),
                                    _widget_ids(text)):
                            _save(data)
                            log.info(
                                "group options merged into dup "
                                "gid=%s wid=%s seq=%d",
                                gid, wid, seq)
                        if not dup:
                            msg = _append_message(
                                g, "member", text, worker_id=wid,
                                label=label, attachments=stored,
                                options=it.get("options"),
                                option_style=it.get(
                                    "option_style"))
                            msg["source_owner_msg_id"] = \
                                owner_msg_id
                            msg["source_seq"] = seq
                            msg["followup"] = True
                            # 异步成品: 轮次内记终态等齐验收;
                            # 领队异步验收回复同样可追派建轮;
                            # 轮次外技师 @领队 唤起指挥官。
                            _members = get_members() or {}
                            _leader = None
                            _acc_job = None
                            _jobs = []
                            _jobs_atts = None
                            _timer = None
                            _review_job = None
                            if _group_mode(g) == "review" and _review_current(g) == str(wid):
                                if _commander_quota_failed(text) or any(k in text for k in _FAIL_MARKERS):
                                    if _review_fail(g, wid, text):
                                        _append_message(g, "system", f"📝 剧本评审中断：{label}这一棒失败/额度不足，后面不再继续。", label="系统")
                                else:
                                    _nxt, _fin = _review_advance(g, wid, text, msg["id"])
                                    if _fin:
                                        _append_message(g, "system", "📝 剧本评审完成：串行互审走完，汇总定稿在上面。", label="系统")
                                    elif _nxt:
                                        msg["mentions"] = [_nxt]
                                        _append_message(g, "system", f"📝 剧本评审：{label}已交稿，交@{_member_label(_members, _nxt)}下一棒。", label="系统", mentions=[_nxt])
                                        _review_job = (_nxt, _review_stage_text(g, _members, _nxt))
                            elif _commander_enabled(g):
                                _is_leader = str(wid) == "leader" or bool((_members.get(str(wid)) or {}).get("is_leader"))
                                _rnd = _commander_find_round(g, source_msg_id=owner_msg_id)
                                if _is_leader:
                                    # 领队异步派单必触发 (2026-12-21
                                    # 派单丢单根治): 直达只收第一条
                                    # 进度话, 子agent回传后的结构化
                                    # 派单经 watcher 进群, 旧逻辑明
                                    # 确不触发, 群里有派单行也无单
                                    # 可派。现与直达同口径建轮触发;
                                    # 去重/确认阶段/自动轮上限照拦,
                                    # 拦下也写系统行不静默吞单。
                                    _prev = next((r for r in g.get("commander_rounds") or [] if r.get("acceptance_msg_id") == owner_msg_id), None)
                                    if _prev and _prev.get("status") == "accepting":
                                        _prev["status"] = "done"
                                    _cmd_targets = _commander_leader_targets(text, g.get("member_ids") or [], _members)
                                    if _cmd_targets and not _commander_dispatch_allowed(g):
                                        msg["commander_dispatch_blocked"] = "confirming"
                                        _append_message(g, "system", "🎖 项目细节待老板确认，暂不派活。老板回「确认开始」后指挥官再统一派活。", label="系统")
                                    elif _cmd_targets and _commander_auto_cap_reached(g):
                                        msg["commander_dispatch_blocked"] = "auto_round_cap"
                                        _append_message(g, "system", "🎖 已连续" + str(_COMMANDER_MAX_NO_PROGRESS_ROUNDS) + "轮无交付进展，先停追派等老板确认；这条派单已记录，老板说话后可重放。", label="系统")
                                    elif _cmd_targets:
                                        _tasks = _commander_dispatch_tasks(text, _cmd_targets, _members)
                                        _next_round = max([int(r.get("round") or 0) for r in g.get("commander_rounds") or []]) + 1
                                        _rnd2, _created, _why = _commander_try_new_round(g, msg["id"], _cmd_targets, _tasks, _next_round, 1, members=_members)
                                        if not _created:
                                            msg["commander_dispatch_blocked"] = _why
                                            _append_message(g, "system", "🎖 这条派单与已在执行/已完成的同派单重复（" + _why + "），未重复触发；若技师没收到，领队改一句任务或回「重新派」即可重触发。", label="系统")
                                        else:
                                            _project_set(g, "executing")
                                            _trigger = _rnd2.pop("_trigger_targets", _cmd_targets)
                                            _held = _rnd2.pop("_held_targets", [])
                                            _dispatch_atts = _merge_atts(stored, _referenced_group_atts(g, text + "\n" + "\n".join(_tasks.values())))
                                            _rnd2["task_atts"] = _dispatch_atts
                                            _rnd2["deadline_ts"] = time.time() + _cmd_timeout_s()
                                            _timer = (_rnd2["id"], _cmd_timeout_s())
                                            _round_no = int(_rnd2.get("round") or _next_round)
                                            msg["mentions"] = _cmd_targets
                                            msg["commander_dispatched"] = _cmd_targets
                                            msg["commander_round"] = _round_no
                                            _append_message(g, "system", "🎖 指挥官第" + str(_round_no) + "轮" + ("已更新派活：" if _why == "updated_active" else "已结构化派活：") + ("；".join("@" + _member_label(_members, w) + " " + _tasks[w][:60] for w in _trigger) or "无可立即派的步") + ("。依赖串行挂起：" + "；".join("@" + _member_label(_members, w) for w in _held) + "等上一步完成后自动派" if _held else "") + "。等齐后领队验收。", label="系统", mentions=_cmd_targets)
                                            _jobs = [(w, _tasks[w]) for w in _trigger]
                                            _jobs_atts = _dispatch_atts
                                            log.info("commander dispatch via followup gid=%s round=%s targets=%s", gid, _round_no, _trigger)
                                elif _rnd and _rnd.get("status") == "running" and str(wid) in (_rnd.get("targets") or []):
                                    if _commander_result_is_final(g, _rnd, wid, text, stored):
                                        _acc_job = _cmd_mark_locked(g, owner_msg_id, wid, "done", msg["id"], text, stored, _members)
                                if not _is_leader and not _acc_job and (_commander_quota_failed(text) or any(k in text for k in _FAIL_MARKERS) or any(k in text for k in _COMMANDER_WAITING_MARKERS) or not (_rnd and _rnd.get("status") == "running" and _commander_result_is_final(g, _rnd, wid, text, stored))):
                                    _leader = _commander_member_escalation(text, wid, g.get("member_ids") or [], _members)
                            if _leader:
                                msg["mentions"] = [_leader]
                                msg["commander_escalated"] = _leader
                                _append_message(g, "system", f"🎖 {label}回复已同步指挥官，领队接拆派。", label="系统", mentions=[_leader])
                            _save(data)
                            if _timer:
                                _schedule_cmd_timer(gid, _timer[0], _timer[1])
                            _spawn_cmd_swaps(gid)
                            if _acc_job:
                                _spawn_cmd_acceptance(gid, _acc_job[0], _acc_job[1])
                            for _w, _task in _jobs:
                                threading.Thread(target=reply_worker, args=(gid, _w, "🎖 指挥官派给你的子任务：" + _task + "\n做完直接在群里回复结果，文件附在这条群回复里；回复末尾 @领队，系统等齐后自动交领队验收。私聊只许文件直传、传完回群确认，不在私聊接活/报进度/交付。", msg["id"], _jobs_atts if _jobs_atts is not None else stored, 1, 0), daemon=True).start()
                            if _review_job:
                                threading.Thread(target=reply_worker, args=(gid, _review_job[0], _review_job[1], msg["id"], stored, 1, 0), daemon=True).start()
                            if _leader:
                                threading.Thread(target=reply_worker, args=(gid, _leader, f"{label}在群里回复并 @领队，请指挥官接拆派：\n{text}", msg["id"], stored, 1), daemon=True).start()
                            synced_any = True
                            log.info(
                                "group followup synced gid=%s "
                                "wid=%s seq=%d atts=%d stored=%d",
                                gid, wid, seq, len(stored),
                                sum(1 for a in stored
                                    if a.get("stored_name")))
                        else:
                            synced_any = True
                    if any(m in text for m in _FAIL_MARKERS):
                        return
                    if (stored and not dup) or _clean_options(
                            it.get("options")):
                        synced_atts = True
                        last_new_att_at = time.time()
            if synced_atts and (
                    time.time() - last_new_att_at >= quiet_s):
                log.info("group followup quiet-exit gid=%s "
                         "wid=%s", gid, wid)
                return
            if time.time() >= deadline:
                if fresh and not synced_any:
                    with _LOCK:
                        data = _load(); g = _find(data, gid)
                        if g:
                            note = (f"{label}的生成还没同步到群，"
                                    "可去专用旁聊查看。")
                            if not any(
                                    m.get("kind") == "system"
                                    and m.get("text") == note
                                    for m in g.get("messages")
                                    or []):
                                _append_message(
                                    g, "system", note,
                                    worker_id=wid, label="系统")
                                _save(data)
                log.info("group followup timeout gid=%s wid=%s "
                         "synced=%s", gid, wid, synced_any)
                return
            time.sleep(poll_s)

    def resume_followups():
        """容器重启后恢复未完的异步生成同步。

        扫最近 2 小时无附件的「生成中」成员消息 (其后该成员
        还没有带附件消息), 重新挂 watcher; 成品已在旁聊的
        首轮就同步进来 (如领队 19:46 的视频)。"""
        if os.environ.get(
                "MUSEHUB_GROUP_FOLLOWUP_RESUME") == "0":
            return
        members = get_members() or {}
        now = time.time()
        with _LOCK:
            data = _load()
            jobs = []
            for g in data.get("groups") or []:
                if g.get("deleted"):
                    continue
                msgs = g.get("messages") or []
                for i, m in enumerate(msgs):
                    ts = float(m.get("ts") or 0)
                    if not ts or now - ts > 7200:
                        continue
                    wid = m.get("worker_id")
                    if not wid or m.get("attachments"):
                        continue
                    text = str(m.get("text") or "")
                    is_interim = (
                        m.get("kind") == "member" and any(
                            k in text for k in _INTERIM_MARKERS))
                    is_waiting = (
                        m.get("kind") == "system"
                        and "专用旁聊生成中" in text)
                    if not (is_interim or is_waiting):
                        continue
                    if any(x.get("kind") == "member"
                           and x.get("worker_id") == wid
                           and x.get("attachments")
                           for x in msgs[i + 1:]):
                        continue
                    sess = (g.get("sessions") or {}).get(wid) or {}
                    if not sess.get("session_id") \
                            or sess.get("archived"):
                        continue
                    jobs.append((
                        g["id"], wid, sess["session_id"],
                        m.get("source_owner_msg_id") or m.get("id"),
                        text if is_interim else "", ts,
                        _member_label(members, wid)))
        for job in jobs:
            if start_followup(*job):
                log.info("group followup resumed gid=%s wid=%s",
                         job[0], job[1])

    # ---------- 指挥官闭环: 等齐验收/追派/停止恢复 ----------
    def _cmd_timeout_s():
        try:
            return max(60.0, float(os.environ.get(
                "MUSEHUB_COMMANDER_TIMEOUT_S")
                or _COMMANDER_ROUND_TIMEOUT_S))
        except Exception:
            return float(_COMMANDER_ROUND_TIMEOUT_S)

    _acceptance_claims = set()

    def _spawn_cmd_acceptance(gid, rnd, acceptance_msg_id):
        # 同一轮次同一验收消息只唤起领队一次; 重新汇总会生成
        # 新 acceptance_msg_id, 不受影响。
        claim = (gid, str((rnd or {}).get("id") or ""),
                 str(acceptance_msg_id or ""))
        with _ENSURE_LOCKS_GUARD:
            if claim in _acceptance_claims:
                log.info("commander acceptance dup skipped "
                         "gid=%s round=%s", gid,
                         (rnd or {}).get("round"))
                return
            _acceptance_claims.add(claim)
        members = get_members() or {}
        leader = _leader_wid(
            list(members) + ["leader"], members) or "leader"
        atts = []
        for wid in rnd.get("targets") or []:
            atts += ((rnd.get("results") or {}).get(wid)
                     or {}).get("attachments") or []
        threading.Thread(
            target=reply_worker,
            args=(gid, leader,
                  _commander_acceptance_text(rnd, members),
                  acceptance_msg_id, atts[:10],
                  int(rnd.get("chain") or 0) + 1,
                  int(rnd.get("round") or 1)),
            daemon=True).start()
        log.info("commander acceptance gid=%s round=%s "
                 "targets=%s", gid, rnd.get("round"),
                 rnd.get("targets"))

    def _cmd_claim_locked(g, rnd, members, timed_out=False):
        """已持 _LOCK 时认领验收并写系统消息, 返回待启动 job。"""
        if not _commander_claim_acceptance(g, rnd, timed_out):
            return None
        failed = [w for w in rnd.get("targets") or []
                  if ((rnd.get("results") or {}).get(w)
                      or {}).get("status") != "done"]
        note = (f"🎖 指挥官第{rnd.get('round')}轮"
                + ("超时等齐" if timed_out else "已回齐")
                + f"（{len(rnd.get('targets') or [])}人"
                + (f"，未完成：{'、'.join(_member_label(members, w) for w in failed)}"
                   if failed else "")
                + "），领队验收汇总中。")
        sysmsg = _append_message(g, "system", note, label="系统")
        rnd["acceptance_msg_id"] = sysmsg["id"]
        return (dict(rnd), sysmsg["id"])

    _cmd_swap_jobs = []

    def _cmd_mark_locked(g, source_msg_id, wid, status,
                         msg_id, text, attachments, members):
        # 额度失败 (无成品附件) 先自动换人: 同专长备选优先,
        # 无备选按额度可用派通用成员; 换成则不记
        # 终态、不等齐验收, 接手人继续本轮 pending。
        if not attachments and _commander_quota_failed(text):
            rnd = _commander_find_round(
                g, source_msg_id=source_msg_id)
            swap = _commander_quota_swap(
                g, rnd, wid, text, members) if rnd else None
            if swap:
                _append_message(
                    g, "system",
                    f"🎖 {_member_label(members, wid)}额度失败，"
                    f"指挥官自动换"
                    f"{_member_label(members, swap['wid'])}"
                    f"（{'同专长' if swap['same_domain'] else '通用成员'}）"
                    "接手，已带完整交接（目标/进度/文件/锚点/"
                    "失败原因）。",
                    label="系统", mentions=[swap["wid"]])
                _cmd_swap_jobs.append({
                    "source_msg_id": source_msg_id,
                    "wid": swap["wid"], "task": swap["task"],
                    "atts": list(rnd.get("task_atts") or []),
                    "chain": int(rnd.get("chain") or 0)})
                log.info("commander quota swap %s -> %s "
                         "same_domain=%s", wid, swap["wid"],
                         swap["same_domain"])
                return None
        rnd, all_done = _commander_mark_result(
            g, source_msg_id, wid, status, msg_id, text,
            attachments)
        if rnd and rnd.get("status") == "running":
            # 依赖串行: 上一步交付后自动派挂起的下一步,
            # 带上一步附件; 上一步失败则下一步不提前派,
            # 记依赖失败交领队验收后串行再派。
            ready, dep_failed = _commander_dependency_unlocks(
                g, rnd)
            for dep_wid in ready:
                atts = list(rnd.get("task_atts") or [])
                for prereq in (rnd.get("targets") or []):
                    atts += ((rnd.get("results") or {})
                             .get(prereq) or {}).get(
                                 "attachments") or []
                _append_message(
                    g, "system",
                    f"🎖 依赖的上一步已完成，指挥官自动派"
                    f"下一步 @{_member_label(members, dep_wid)}"
                    "（依赖串行，不提前并行）。",
                    label="系统", mentions=[dep_wid])
                _cmd_swap_jobs.append({
                    "kind": "dependency",
                    "source_msg_id": rnd.get("source_msg_id"),
                    "wid": dep_wid,
                    "task": (rnd.get("tasks") or {}).get(
                        dep_wid) or "",
                    "atts": atts[:10],
                    "chain": int(rnd.get("chain") or 0)})
                rnd.setdefault("last_trigger_ts", {})[
                    dep_wid] = time.time()
                rnd["deadline_ts"] = time.time() \
                    + _cmd_timeout_s()
            for dep_wid in dep_failed:
                _append_message(
                    g, "system",
                    f"🎖 @{_member_label(members, dep_wid)}"
                    "依赖的上一步未完成，这步未提前派，"
                    "等领队验收后串行再派。",
                    label="系统", mentions=[dep_wid])
            all_done = not rnd.get("pending")
        if rnd and not all_done and status == "done" and \
                str(wid) in (rnd.get("results") or {}):
            # 全过程透明: 每人回群交付即出进度条, 还差谁一目了然
            atts = "、".join(a.get("name") or "附件"
                             for a in attachments or [])
            pend = "、".join(_member_label(members, w)
                             for w in rnd.get("pending") or [])
            _append_message(
                g, "system",
                f"🎖 指挥官第{rnd.get('round')}轮进度："
                f"{_member_label(members, wid)}已回群交付"
                + (f"（{atts}）" if atts else "")
                + f"，还差{pend or '无'}；等齐后领队验收。",
                label="系统")
        if rnd and all_done:
            return _cmd_claim_locked(g, rnd, members)
        return None

    def _spawn_cmd_swaps(gid):
        while _cmd_swap_jobs:
            job = _cmd_swap_jobs.pop(0)
            prefix = ("🎖 依赖的上一步已完成，现在派你这步："
                      if job.get("kind") == "dependency"
                      else "🎖 指挥官派给你的子任务：")
            threading.Thread(
                target=reply_worker,
                args=(gid, job["wid"],
                      prefix + job["task"]
                      + "\n做完直接在群里回复结果，文件附在这条"
                        "群回复里；回复末尾 @领队，系统等齐后自动交"
                        "领队验收。私聊只许文件直传、传完回群确认。",
                      job["source_msg_id"], job["atts"],
                      job["chain"] + 1, 0),
                daemon=True).start()

    _cmd_timers = {}

    def _schedule_cmd_timer(gid, round_id, delay):
        key = (gid, round_id)
        old = _cmd_timers.pop(key, None)
        if old:
            old.cancel()

        def fire():
            job = None
            with _LOCK:
                data = _load(); g = _find(data, gid)
                if not g:
                    return
                rnd = _commander_find_round(
                    g, round_id=round_id)
                if rnd and rnd.get("status") == "running":
                    # 依赖解锁会延长截止: 未到新截止不超时
                    # 验收, 按剩余时间重挂计时。
                    remain = float(rnd.get("deadline_ts")
                                   or 0) - time.time()
                    if remain > 1:
                        _schedule_cmd_timer(
                            gid, round_id, remain)
                        return
                    job = _cmd_claim_locked(
                        g, rnd, get_members() or {},
                        timed_out=True)
                    _save(data)
            if job:
                _spawn_cmd_acceptance(gid, job[0], job[1])
        timer = threading.Timer(max(0.1, delay), fire)
        timer.daemon = True
        _cmd_timers[key] = timer
        timer.start()

    def resume_commander_rounds():
        """重启恢复: 未完轮次续等/超时验收; 闭环上线前已
        回齐的旧派活补一轮验收 (只补最近一轮、防重复)。"""
        if os.environ.get(
                "MUSEHUB_COMMANDER_RESUME") == "0":
            return
        members = get_members() or {}
        now = time.time()
        jobs, timers, dispatch_jobs, verify_jobs = [], [], [], []
        with _LOCK:
            data = _load()
            changed = False
            for g in data.get("groups") or []:
                if g.get("deleted") or \
                        not _commander_enabled(g):
                    continue
                msgs = g.get("messages") or []
                # 重启先清重复轮次: 同 source/同派单指纹的旧轮
                # 直接结掉, 不再超时验收重复唤起领队。
                seen_round_keys = set()
                for rnd in g.get("commander_rounds") or []:
                    fp = rnd.get("fingerprint") or \
                        _commander_dispatch_fingerprint(
                            rnd.get("targets"), rnd.get("tasks"))
                    rnd["fingerprint"] = fp
                    keys = {("src", rnd.get("source_msg_id")),
                            ("fp", fp)}
                    if seen_round_keys & keys and rnd.get(
                            "status") in ("running", "accepting"):
                        rnd["status"] = "done"
                        rnd["pending"] = []
                        rnd["superseded"] = True
                        changed = True
                    seen_round_keys |= keys
                # 旧派活补轮: 最近一条领队 commander_dispatched,
                # 其后无领队新回复, 且无对应轮次状态。
                if not (g.get("commander_rounds") or []):
                    for i in range(len(msgs) - 1, -1, -1):
                        m = msgs[i]
                        targets = m.get("commander_dispatched")
                        if not targets:
                            continue
                        if now - float(m.get("ts") or 0) > 7200:
                            break
                        if any(x.get("kind") == "member"
                               and x.get("worker_id") == "leader"
                               for x in msgs[i + 1:]):
                            break
                        tasks = _commander_dispatch_tasks(
                            m.get("text"), targets, members)
                        rnd = _commander_new_round(
                            g, m["id"], targets, tasks, 1, 1,
                            now=float(m.get("ts") or now))
                        for x in msgs[i + 1:]:
                            if x.get("kind") == "member" and \
                                    x.get("worker_id") in targets:
                                _commander_mark_result(
                                    g, m["id"], x["worker_id"],
                                    "done", x.get("id"),
                                    x.get("text"),
                                    x.get("attachments"))
                        changed = True
                        break
                # 重放被确认阶段误拦的领队派单: 老板已口语
                # 确认 (如「其他不变, 开工」) 但旧确认词表没
                # 识别, 领队逐行派单被系统拦下、技师一个没
                # 收到。重启恢复时认回确认并补派这一轮。
                if _project_phase(g) == "confirming":
                    confirm_idx = None
                    for i, x in enumerate(msgs):
                        if x.get("kind") == "owner" and \
                                _boss_confirms_project(
                                    x.get("text")):
                            confirm_idx = i
                        if x.get("kind") == "owner" and \
                                _boss_resets_project(
                                    x.get("text")):
                            confirm_idx = None
                    if confirm_idx is not None:
                        for m in reversed(
                                msgs[confirm_idx + 1:]):
                            if m.get("kind") != "member" or \
                                    m.get("worker_id") != \
                                    "leader":
                                continue
                            if now - float(
                                    m.get("ts") or 0) > 7200:
                                break
                            if m.get("commander_dispatched"):
                                break
                            targets = \
                                _commander_leader_targets(
                                    m.get("text"),
                                    g.get("member_ids") or [],
                                    members)
                            if not targets:
                                break
                            tasks = _commander_dispatch_tasks(
                                m.get("text"), targets,
                                members)
                            rnd, created, _why = \
                                _commander_try_new_round(
                                    g, m["id"], targets,
                                    tasks, 1, 1, now=now,
                                    members=members)
                            if created:
                                _project_set(g, "executing")
                                trigger = rnd.pop(
                                    "_trigger_targets",
                                    targets)
                                held = rnd.pop(
                                    "_held_targets", [])
                                atts = _merge_atts(
                                    _referenced_group_atts(
                                        g,
                                        str(m.get("text") or "")
                                        + "\n" + "\n".join(
                                            tasks.values())))
                                rnd["task_atts"] = atts
                                rnd["deadline_ts"] = now + \
                                    _cmd_timeout_s()
                                m["mentions"] = targets
                                m["commander_dispatched"] = \
                                    targets
                                m["commander_round"] = int(
                                    rnd.get("round") or 1)
                                _append_message(
                                    g, "system",
                                    "🎖 老板已确认开工，"
                                    "指挥官补派第"
                                    f"{rnd.get('round')}轮："
                                    + "；".join(
                                        "@" + _member_label(
                                            members, w) + " "
                                        + tasks[w][:60]
                                        for w in trigger)
                                    + ((f"。依赖挂起："
                                        + "、".join(
                                            _member_label(
                                                members, w)
                                            for w in held)
                                        + "等上一步完成后"
                                        "自动派")
                                       if held else "")
                                    + "。技师直接回群，"
                                    "等齐后领队验收。",
                                    label="系统",
                                    mentions=targets)
                                dispatch_jobs.append((
                                    g["id"], m["id"], tasks,
                                    trigger, atts))
                                timers.append((
                                    g["id"], rnd["id"],
                                    _cmd_timeout_s()))
                                changed = True
                            break
                # 重放被去重/验收中误拦的领队派单: 扫最近
                # 领队结构化派单, 未真正 dispatched 且带被拦
                # 标记 (或紧跟旧版「同一派活」系统条), 且其后
                # 没有更新的已派派单覆盖, 重启时补派。旧逻辑
                # 只看最后一条领队消息且只在 running 时重放,
                # 验收中被拦的第2轮后跟汇总条就永久丢失
                # (2026-12-21 曾有整轮派单未派)。
                if _project_phase(g) != "confirming":
                    _replay = None
                    for _i in range(len(msgs) - 1, -1, -1):
                        m = msgs[_i]
                        if now - float(m.get("ts") or 0) > 7200:
                            break
                        if m.get("kind") != "member" or \
                                m.get("worker_id") != "leader":
                            continue
                        if m.get("commander_dispatched"):
                            break  # 更新的派单已派, 旧的不重放
                        _tg = _commander_leader_targets(
                            m.get("text"),
                            g.get("member_ids") or [], members)
                        if not _tg:
                            continue  # 汇总/进度条跳过继续往前找
                        _blocked = bool(m.get(
                            "commander_dispatch_blocked")) or any(
                            x.get("kind") == "system" and
                            "同一派活已在执行" in str(
                                x.get("text") or "")
                            for x in msgs[_i + 1:_i + 3])
                        if _blocked and not (
                                m.get(
                                    "commander_dispatch_blocked")
                                == "auto_round_cap"
                                and _commander_auto_cap_reached(g)):
                            _replay = (m, _tg)
                        break
                    if _replay:
                        m, targets = _replay
                        tasks = _commander_dispatch_tasks(
                            m.get("text"), targets, members)
                        _next = max(
                            [int(r.get("round") or 0)
                             for r in g.get(
                                 "commander_rounds") or []]
                            + [0]) + 1
                        rnd, created, why = \
                            _commander_try_new_round(
                                g, m["id"], targets, tasks,
                                _next, 1, now=now,
                                members=members)
                        if created:
                            trigger = rnd.pop(
                                "_trigger_targets", targets)
                            held = rnd.pop("_held_targets", [])
                            atts = _merge_atts(
                                _referenced_group_atts(
                                    g, str(m.get("text") or "")
                                    + "\n" + "\n".join(
                                        tasks.values())))
                            rnd["task_atts"] = atts
                            rnd["deadline_ts"] = now + \
                                _cmd_timeout_s()
                            m["mentions"] = targets
                            m["commander_dispatched"] = targets
                            m["commander_round"] = int(
                                rnd.get("round") or _next)
                            m.pop("commander_dispatch_blocked",
                                  None)
                            _project_set(g, "executing")
                            _append_message(
                                g, "system",
                                f"🎖 指挥官第{rnd.get('round')}轮"
                                "补派（此前被去重误拦、技师"
                                "未收到）："
                                + "；".join(
                                    "@" + _member_label(
                                        members, w) + " "
                                    + tasks[w][:60]
                                    for w in trigger)
                                + ((f"。依赖挂起："
                                    + "、".join(
                                        _member_label(
                                            members, w)
                                        for w in held)
                                    + "等上一步完成后自动派")
                                   if held else "")
                                + "。技师直接回群并 @领队，"
                                "等齐后领队验收。",
                                label="系统", mentions=trigger)
                            dispatch_jobs.append((
                                g["id"], m["id"], tasks,
                                trigger, atts))
                            timers.append((
                                g["id"], rnd["id"],
                                _cmd_timeout_s()))
                            changed = True
                for rnd in g.get("commander_rounds") or []:
                    if rnd.get("status") == "running":
                        # 从群消息补记终态 (重启丢线程时): 同
                        # owner, 或本轮开始后该成员已发成品附件。
                        for x in msgs:
                            if x.get("kind") != "member":
                                continue
                            same_owner = x.get(
                                "source_owner_msg_id") == \
                                rnd.get("source_msg_id")
                            later_att = bool(
                                x.get("attachments")) and float(
                                    x.get("ts") or 0) >= float(
                                        rnd.get("created_ts") or 0)
                            if same_owner or later_att:
                                if _commander_result_is_final(
                                        g, rnd, x.get("worker_id"),
                                        x.get("text"),
                                        x.get("attachments")):
                                    _commander_mark_result(
                                        g, rnd["source_msg_id"],
                                        x.get("worker_id"), "done",
                                        x.get("id"), x.get("text"),
                                        x.get("attachments"))
                        # 依赖挂起步: 上一步已交付则重启后
                        # 自动派下一步, 不等领队再通知。旧启发
                        # 式误挂起的步按现行规则复核, 无依赖
                        # 直接解锁补派, 不等上一步。
                        # 发送失败成员重启自动重派 (限2次):
                        # 派单根本没送到技师手里, 不能记失败
                        # 就结单漏掉 (2号超帧/超时两次)。
                        _send_redo = []
                        _retries = rnd.setdefault(
                            "send_retries", {})
                        for _w, _r in list(
                                (rnd.get("results")
                                 or {}).items()):
                            if (_r or {}).get("status") != \
                                    "failed":
                                continue
                            if not any(k in str(
                                    (_r or {}).get("text")
                                    or "") for k in (
                                    "发送失败", "连接超时",
                                    "发送结果不确定",
                                    "专用旁聊未就绪")):
                                continue
                            if int(_retries.get(_w) or 0) >= 2:
                                continue
                            if any(
                                    m.get("kind") == "member"
                                    and str(m.get("worker_id"))
                                    == str(_w)
                                    and float(m.get("ts") or 0)
                                    >= float(rnd.get(
                                        "created_ts") or 0)
                                    for m in msgs):
                                continue
                            _retries[_w] = int(
                                _retries.get(_w) or 0) + 1
                            (rnd.get("results")
                             or {}).pop(_w, None)
                            if _w not in (rnd.get("pending")
                                          or []):
                                rnd.setdefault(
                                    "pending", []).append(_w)
                            _send_redo.append(_w)
                        for _w in list(rnd.get("pending")
                                       or []):
                            if _w in _send_redo or _w in (
                                    rnd.get("results")
                                    or {}):
                                continue
                            if int(_retries.get(_w)
                                   or 0) >= 1 and int(
                                    _retries.get(_w)
                                    or 0) < 3:
                                _retries[_w] = int(
                                    _retries.get(_w) or 0) + 1
                                _send_redo.append(_w)
                        for _w in list(rnd.get("pending")
                                       or []):
                            if _w not in _send_redo and \
                                    _w not in (rnd.get(
                                        "blocked_by") or {}):
                                verify_jobs.append((
                                    g["id"], _w,
                                    rnd.get("source_msg_id"),
                                    (rnd.get("tasks")
                                     or {}).get(_w) or "",
                                    list(rnd.get("task_atts")
                                         or [])))
                        if _send_redo:
                            dispatch_jobs.append((
                                g["id"],
                                rnd.get("source_msg_id"),
                                rnd.get("tasks") or {},
                                _send_redo,
                                list(rnd.get("task_atts")
                                     or [])))
                            _append_message(
                                g, "system",
                                "🎖 发送失败自动重派："
                                + "、".join(
                                    "@" + _member_label(
                                        members, w)
                                    for w in _send_redo)
                                + "（此前派单未送达）。",
                                label="系统",
                                mentions=_send_redo)
                            changed = True
                        _false_blocked = []
                        for _bw in list(
                                (rnd.get("blocked_by")
                                 or {}).keys()):
                            if not _commander_task_dependencies(
                                    (rnd.get("tasks") or {}).get(
                                        _bw), _bw,
                                    rnd.get("targets") or [],
                                    members):
                                _false_blocked.append(_bw)
                                (rnd.get("blocked_by")
                                 or {}).pop(_bw, None)
                        ready, _dep_failed = \
                            _commander_dependency_unlocks(
                                g, rnd)
                        ready = _false_blocked + [
                            w for w in ready
                            if w not in _false_blocked]
                        if ready:
                            atts = list(
                                rnd.get("task_atts") or [])
                            for prereq in rnd.get(
                                    "targets") or []:
                                atts += ((rnd.get("results")
                                          or {}).get(prereq)
                                         or {}).get(
                                             "attachments") or []
                            for dep_wid in ready:
                                _append_message(
                                    g, "system",
                                    "🎖 依赖的上一步已完成，"
                                    "指挥官自动派下一步 @"
                                    + _member_label(
                                        members, dep_wid)
                                    + "（依赖串行）。",
                                    label="系统",
                                    mentions=[dep_wid])
                                rnd.setdefault(
                                    "last_trigger_ts", {})[
                                        dep_wid] = now
                            dispatch_jobs.append((
                                g["id"],
                                rnd.get("source_msg_id"),
                                rnd.get("tasks") or {},
                                ready, atts[:10]))
                            changed = True
                        deadline = max(
                            float(rnd.get("deadline_ts") or 0),
                            float(rnd.get("created_ts") or now)
                            + _cmd_timeout_s())
                        if ready:
                            deadline = now + _cmd_timeout_s()
                        rnd["deadline_ts"] = deadline
                        if not rnd.get("pending"):
                            job = _cmd_claim_locked(
                                g, rnd, members)
                            if job:
                                jobs.append((g["id"], job))
                                changed = True
                        elif now >= deadline:
                            job = _cmd_claim_locked(
                                g, rnd, members, timed_out=True)
                            if job:
                                jobs.append((g["id"], job))
                                changed = True
                        else:
                            timers.append((
                                g["id"], rnd["id"],
                                deadline - now))
                    elif rnd.get("status") == "accepting":
                        # 验收中重启: 领队回复已入群则结轮,
                        # 否则重新唤起验收 (不重复派技师)。
                        acc_id = rnd.get("acceptance_msg_id")
                        acc_idx = next((i for i, x in enumerate(msgs)
                                        if x.get("id") == acc_id),
                                       None)
                        done = any(
                            x.get("kind") == "member"
                            and x.get("worker_id") == "leader"
                            and (x.get("source_owner_msg_id")
                                 == acc_id or (
                                     acc_idx is not None
                                     and msgs.index(x) > acc_idx))
                            for x in msgs)
                        if done:
                            rnd["status"] = "done"
                            changed = True
                        elif acc_id:
                            jobs.append((g["id"],
                                         (dict(rnd), acc_id)))
            if changed:
                _save(data)
        for gid, round_id, delay in timers:
            _schedule_cmd_timer(gid, round_id, delay)
        for gid, (rnd, acc_id) in jobs:
            _spawn_cmd_acceptance(gid, rnd, acc_id)
        for gid, wid, src_id, task, atts in verify_jobs:
            def _verify_pending(gid=gid, wid=wid,
                                src_id=src_id, task=task,
                                atts=atts):
                # 重启丢在途线程: pending 成员先查专用旁聊
                # 历史, 派单已落下只挂 watcher 捞回复, 没落
                # 下才补派, 不重复派已在干活的人。
                session_id = ensure_session(gid, wid)
                landed = False
                if session_id and callable(history_fn):
                    snippet = _norm_text(task)[:40]
                    for _ in range(3):
                        try:
                            hist = history_fn(
                                wid, sync=True,
                                session_id=session_id) or {}
                        except Exception:
                            hist = {}
                        if any(
                                it.get("kind") == "owner"
                                and snippet
                                and snippet in _norm_text(
                                    it.get("text"))
                                for it in (
                                    hist.get("messages")
                                    or hist.get("items")
                                    or [])):
                            landed = True
                            break
                        time.sleep(5)
                log.info("commander resume verify gid=%s "
                         "wid=%s landed=%s", gid, wid, landed)
                if landed:
                    members = get_members() or {}
                    start_followup(
                        gid, wid, session_id, src_id, "",
                        time.time() - 3600,
                        _member_label(members, wid),
                        allow_text=True)
                else:
                    reply_worker(
                        gid, wid,
                        "🎖 指挥官派给你的子任务：" + task
                        + "\n做完直接回群并在回复末尾 @领队，"
                        "文件附在这条群回复里；系统等齐后"
                        "自动交领队验收。私聊只许文件直传、"
                        "传完回群确认；不在私聊接活、报进度"
                        "或交付。", src_id, atts, 1, 0)
            threading.Thread(target=_verify_pending,
                             daemon=True).start()
        for gid, msg_id, tasks, trigger, atts in dispatch_jobs:
            for wid in trigger:
                threading.Thread(
                    target=reply_worker,
                    args=(gid, wid,
                          "🎖 指挥官派给你的子任务：" +
                          tasks.get(wid, "") +
                          "\n做完直接回群并在回复末尾 @领队，"
                          "文件附在这条群回复里；系统等齐后"
                          "自动交领队验收。私聊只许文件直传、"
                          "传完回群确认；不在私聊接活、报进度"
                          "或交付。",
                          msg_id, atts, 1, 0),
                    daemon=True).start()

    _reply_claims = set()

    def reply_worker(gid, wid, current_text, owner_msg_id,
                     attachments=None, chain=0,
                     commander_round=0):
        # 同一触发只执行一次: 同 owner+同文+同轮次重复 spawn
        # (验收/派活双路) 直接丢弃; 重试/恢复文案不同不受影响。
        claim = (gid, str(wid), str(owner_msg_id or ""),
                 hashlib.sha256(str(current_text or "")
                                .encode()).hexdigest()[:16],
                 int(commander_round or 0))
        with _ENSURE_LOCKS_GUARD:
            if claim in _reply_claims:
                log.info("group reply dup trigger skipped "
                         "gid=%s wid=%s owner=%s",
                         gid, wid, owner_msg_id)
                return
            _reply_claims.add(claim)
        # 同成员 @ 串行: 增量水位按序推进, 不并发重复注入。
        try:
            with _reply_lock(gid, wid):
                _reply_worker_locked(
                    gid, wid, current_text, owner_msg_id,
                    attachments, chain, commander_round)
        finally:
            # claim 只防并发双触发, 完成后释放: 旧逻辑永不
            # 释放, 同文重试/补派在进程生命周期内被永久吞。
            with _ENSURE_LOCKS_GUARD:
                _reply_claims.discard(claim)

    def _reply_worker_locked(gid, wid, current_text, owner_msg_id,
                             attachments=None, chain=0,
                             commander_round=0):
        members = get_members() or {}
        label = _member_label(members, wid)
        session_id = ensure_session(gid, wid)
        if not session_id:
            acc_job = None
            with _LOCK:
                data = _load(); g = _find(data, gid)
                if g:
                    err = ((g.get("sessions") or {}).get(wid)
                           or {}).get("error") or "专用旁聊未就绪"
                    log.warning("group undelivered gid=%s wid=%s "
                                "ensure_session err=%s",
                                gid, wid, str(err)[:200])
                    _append_undelivered(
                        g, wid, label,
                        f"专用旁聊未就绪（{_friendly_send_error(err)}）",
                        owner_msg_id, current_text)
                    acc_job = _cmd_mark_locked(
                        g, owner_msg_id, wid, "failed", None,
                        f"专用旁聊未就绪（{_friendly_send_error(err)}）",
                        [], members)
                    if _review_fail(g, wid, "专用旁聊未就绪"):
                        _append_message(
                            g, "system",
                            f"📝 剧本评审中断：{label}专用旁聊"
                            "未就绪，后面不再继续。",
                            label="系统")
                    _save(data)
            _spawn_cmd_swaps(gid)
            if acc_job:
                _spawn_cmd_acceptance(gid, acc_job[0], acc_job[1])
            return
        if not callable(group_send_fn):
            acc_job = None
            with _LOCK:
                data = _load(); g = _find(data, gid)
                if g:
                    acc_job = _cmd_mark_locked(
                        g, owner_msg_id, wid, "failed", None,
                        "协议发送不可用", [], members)
                    if _review_fail(g, wid, "协议发送不可用"):
                        _append_message(
                            g, "system",
                            "📝 剧本评审中断：协议发送不可用，"
                            "后面不再继续。", label="系统")
                    _save(data)
            _spawn_cmd_swaps(gid)
            if acc_job:
                _spawn_cmd_acceptance(gid, acc_job[0], acc_job[1])
            return
        with _LOCK:
            g = _find(_load(), gid)
            if not g:
                return
            prompt, watermark, is_full = _build_prompt(
                g, members, wid, current_text, owner_msg_id)
        # 每成员每群只读令牌只随本人专用旁聊下发, 不进群消息。
        # 群附件已落 服务器 时成员经公网自动取, 不再逐个协议直写
        # 等领队; 未落盘/无令牌才回退二进制直写校验。
        access = None
        if callable(group_file_access_fn):
            try:
                access = group_file_access_fn(gid, wid)
            except Exception:  # noqa: BLE001 - 无令牌走直写回退
                access = None
        if isinstance(access, dict) and access.get("manifest_url") \
                and access.get("token"):
            prompt += (
                "\n【本群文件自动取】群目录清单："
                + str(access["manifest_url"])
                + "；请求头 Authorization: Bearer "
                + str(access["token"])
                + "。这是你本人本群只读令牌，勿转发、勿在群里"
                "贴出。需要群文件时先取清单，再按文件 download_path"
                " 拼清单同域名下载到 workspace/user/files/，"
                "逐个核对 size 与 sha256（如有）后取用；"
                "不要等领队协议直写。清单没有或校验失败，"
                "回群报具体文件名和卡点。")
        else:
            access = None
        for att in attachments or []:
            stored = os.path.basename(
                str((att or {}).get("stored_name") or ""))
            local = os.path.join(_group_base(gid), stored) \
                if stored else ""
            want = (att or {}).get("size")
            ready = bool(access and stored and local
                         and os.path.isfile(local)
                         and not os.path.islink(local)
                         and (not isinstance(want, (int, float))
                              or not want
                              or os.path.getsize(local) == int(want)))
            if ready:
                name = str((att or {}).get("name") or stored)
                prompt += (
                    f"\n附件 {name} 已在本群目录，请用上面令牌"
                    f"自动取：stored_name={stored}，"
                    f"{os.path.getsize(local)} 字节"
                    + (f"，SHA256 {att['sha256']}"
                       if (att or {}).get("sha256") else "")
                    + "；下载后核对再用。")
            else:
                prompt += "\n" + copy_attachment_to_member(
                    att, wid, members, gid)
        prompt = _fit_prompt_bytes(prompt)
        log.info("group inject gid=%s wid=%s full=%s chars=%d "
                 "bytes=%d", gid, wid, is_full, len(prompt),
                 len(prompt.encode("utf-8")))
        started = time.time()
        res = {}
        for attempt in range(1, 4):
            try:
                res = group_send_fn(wid, prompt, session_id) or {}
            except Exception as e:  # noqa: BLE001
                res = {"ok": False,
                       "detail": f"{type(e).__name__}: {e}"}
            if res.get("ok"):
                break
            detail = str(res.get("fallback_reason")
                         or res.get("detail")
                         or res.get("error") or "")
            # 只重试确定未发出的瞬时错误: 发送前阶段 /
            # safe_to_fallback; 结果不确定绝不自动重发。
            safe = (res.get("status") == "pre_send_error"
                    or res.get("safe_to_fallback"))
            transient = any(m in detail.lower()
                            for m in _SEND_TRANSIENT)
            log.warning("group send gid=%s wid=%s attempt=%d "
                        "ok=%s status=%s err=%s", gid, wid,
                        attempt, bool(res.get("ok")),
                        res.get("status"), detail[:200])
            if not (safe and transient and attempt < 3):
                break
            time.sleep(5 * attempt)
        if not res.get("ok") and res.get("status") in (
                "sent_unconfirmed", "send_error_uncertain") \
                and callable(history_fn):
            # 发送结果不确定 (2026-12-21 2号: 12人同时冷
            # 启动, 186秒无回显被记失败整轮漏掉): 先查专用
            # 旁聊历史核对注入是否真落下; 落下了按已送达
            # 走 watcher 捞回复, 没落才重发一次 (带防重复
            # 说明), 不再直接记失败吞单。
            _snippet = _norm_text(current_text)[:60]
            _landed = False
            for _ in range(6):
                time.sleep(5)
                try:
                    _hist = history_fn(
                        wid, sync=True,
                        session_id=session_id) or {}
                except Exception:
                    _hist = {}
                for _item in (_hist.get("messages")
                              or _hist.get("items") or []):
                    if _item.get("kind") != "owner":
                        continue
                    if _snippet and _snippet in _norm_text(
                            _item.get("text")):
                        _landed = True
                        break
                if _landed:
                    break
            log.warning(
                "group send uncertain verify gid=%s wid=%s "
                "landed=%s", gid, wid, _landed)
            if _landed:
                res = {"ok": True,
                       "status": "sent_verified_history",
                       "reply_text": "",
                       "reply_attachments": []}
            else:
                try:
                    res = group_send_fn(
                        wid,
                        prompt + "\n（上一条发送结果不确定且"
                        "核对未落下，这是重发；若你已收到过"
                        "同一任务，只做一次、以这条为准。）",
                        session_id) or {}
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False,
                           "detail": f"{type(e).__name__}: {e}"}
                log.warning(
                    "group send uncertain resend gid=%s "
                    "wid=%s ok=%s status=%s", gid, wid,
                    bool(res.get("ok")), res.get("status"))
        if res.get("ok"):
            # 注入已送达才推进水位; 失败下次 @ 重新带上增量。
            watermark["session_id"] = session_id
            _set_session(gid, wid, {"injected": watermark})
        reply = str(res.get("reply_text") or "").strip()
        reply_options = _clean_options(
            res.get("reply_options"))
        reply_option_style = res.get("reply_option_style")
        reply_atts = list(res.get("reply_attachments") or [])
        if res.get("ok") and not reply and callable(history_fn):
            # 发送成功但等回复超时: 轮询专用旁聊历史捞正式回复,
            # 不把注入的共享上下文回声当回复。历史归一化不带
            # 完成标志, 草稿也会进缓存, 故同一文本连续两轮
            # 不变才收 (防截断, 2026-12-17)。
            candidate = ""
            for _ in range(24):
                time.sleep(5)
                try:
                    hist = history_fn(wid, sync=True,
                                      session_id=session_id) or {}
                except Exception:
                    hist = {}
                items = hist.get("messages") or hist.get("items") or []
                found = ""
                found_atts = []
                found_options = []
                found_option_style = None
                for idx in range(len(items) - 1, -1, -1):
                    item = items[idx]
                    if item.get("kind") == "owner":
                        continue
                    text = str(item.get("text") or "").strip()
                    ts = float(item.get("ts") or 0)
                    if text and (not ts or ts >= started - 60) \
                            and "共享上下文" not in text[:80]:
                        found = text
                        found_atts = _history_item_atts(items, idx)
                        found_options = _clean_options(
                            item.get("options"))
                        found_option_style = item.get(
                            "option_style")
                        break
                if found and found == candidate and not (
                        "[[hatch_widget:" in found
                        and not found_options):
                    reply = found
                    reply_atts = found_atts
                    reply_options = found_options
                    reply_option_style = found_option_style
                    break
                candidate = found
        stored_atts = store_member_attachments(wid, reply_atts, gid) \
            if reply_atts else []
        if stored_atts and not reply:
            reply = str(stored_atts[0].get("name") or "附件")
        if stored_atts:
            log.info("group reply attachments gid=%s wid=%s n=%d "
                     "stored=%d", gid, wid, len(stored_atts),
                     sum(1 for a in stored_atts
                         if a.get("stored_name")))
        commander_jobs = []
        acc_job = None
        round_timer = None
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                return
            if reply:
                # 同一回复只入一次: 同 owner、同文 (直达与
                # watcher 双路)、同成品附件都去重; 新附件
                # 不在已发集合时不误杀。
                stored_atts = _filter_duplicate_atts(
                    g, wid, stored_atts)
                dup_msg = _find_duplicate_message(
                    g, wid, reply, stored_atts,
                    owner_msg_id=owner_msg_id)
                if dup_msg is None:
                    # 同 owner 已入群的中间回复不能吞掉后到的
                    # 正式稿/选项卡: 只有同文才算同一条重复。
                    dup_msg = next((
                        m for m in g.get("messages") or []
                        if m.get("kind") == "member"
                        and m.get("worker_id") == wid
                        and m.get("source_owner_msg_id")
                        == owner_msg_id
                        and _norm_text(m.get("text"))
                        == _norm_text(reply)), None)
                dup = dup_msg is not None
                if dup and _merge_message_options(
                        dup_msg, reply_options,
                        reply_option_style,
                        _widget_ids(reply)):
                    log.info(
                        "group options merged into dup "
                        "gid=%s wid=%s owner=%s",
                        gid, wid, owner_msg_id)
                if not dup:
                    msg = _append_message(
                        g, "member", reply, worker_id=wid,
                        label=label, attachments=stored_atts,
                        options=reply_options,
                        option_style=reply_option_style)
                    msg["source_owner_msg_id"] = owner_msg_id
                    # 指挥官闭环: 领队 @ 谁就结构化逐人派单
                    # 并建轮次等齐验收; 轮次内技师回复记终态,
                    # 回齐自动唤起领队, 不靠技师 @领队。轮次外
                    # 技师 @领队 仍唤起指挥官接拆派。
                    is_leader = (
                        str(wid) == "leader"
                        or bool((members.get(str(wid)) or {})
                                .get("is_leader")))
                    if is_leader and commander_round:
                        prev = _commander_find_round(
                            g, round_id=None) or {}
                        for r in g.get("commander_rounds") or []:
                            if int(r.get("round") or 0) == \
                                    int(commander_round) and \
                                    r.get("status") == "accepting":
                                r["status"] = "done"
                    if _group_mode(g) == "review" and \
                            _review_current(g) == str(wid):
                        # 剧本评审串行链: 当前棒交稿自动交下一
                        # 棒, 最后一棒汇总定稿; 失败/额度用满
                        # 停链。中间状态回复不算交稿, 等异步
                        # 终稿同步再推进。
                        interim = any(
                            k in reply for k in _INTERIM_MARKERS) \
                            and not stored_atts
                        if interim:
                            pass
                        elif _commander_quota_failed(reply) or \
                                any(k in reply
                                    for k in _FAIL_MARKERS):
                            if _review_fail(g, wid, reply):
                                _append_message(
                                    g, "system",
                                    f"📝 剧本评审中断：{label}"
                                    "这一棒失败/额度不足，后面"
                                    "不再继续。老板可换人重开"
                                    "一轮评审。",
                                    label="系统")
                        else:
                            nxt, finished = _review_advance(
                                g, wid, reply, msg["id"])
                            rv = g.get("review") or {}
                            if finished:
                                _append_message(
                                    g, "system",
                                    "📝 剧本评审完成：串行互审"
                                    "走完，汇总定稿在上面。",
                                    label="系统")
                            elif nxt:
                                msg["mentions"] = [nxt]
                                _append_message(
                                    g, "system",
                                    f"📝 剧本评审第"
                                    f"{int(rv.get('idx') or 0) + 1}"
                                    f"/{len(rv.get('order') or [])}"
                                    f"棒：{label}已交稿，交"
                                    f"@{_member_label(members, nxt)}"
                                    + ("汇总定稿。"
                                       if int(rv.get('idx') or 0)
                                       == len(rv.get('order')
                                              or []) - 1
                                       else "互审改稿。"),
                                    label="系统", mentions=[nxt])
                                commander_jobs.append({
                                    "msg_id": msg["id"],
                                    "text": _review_stage_text(
                                        g, members, nxt),
                                    "targets": [nxt],
                                    "atts": stored_atts,
                                    "round": 0})
                    elif _commander_enabled(g) and is_leader:
                        brief = _leader_project_brief(reply)
                        if brief:
                            _project_set(
                                g, _project_phase(g), brief=brief)
                        cmd_targets = _commander_leader_targets(
                            reply, g.get("member_ids") or [],
                            members)
                        next_round = max(
                            [int(r.get("round") or 0)
                             for r in g.get(
                                 "commander_rounds") or []]
                            + [int(commander_round or 0)]) + 1
                        stopped = any(
                            int(r.get("round") or 0)
                            == int(commander_round or 0)
                            and r.get("status") == "stopped"
                            for r in g.get("commander_rounds")
                            or [])
                        if cmd_targets and not \
                                _commander_dispatch_allowed(g):
                            msg["commander_dispatch_blocked"] = \
                                "confirming"
                            _append_message(
                                g, "system",
                                "🎖 项目细节待老板确认，暂不派活。"
                                "老板回「确认开始」后指挥官再"
                                "统一派活；也可改细节或说直接做。",
                                label="系统")
                        elif cmd_targets and stopped:
                            msg["commander_dispatch_blocked"] = \
                                "stopped"
                            _append_message(
                                g, "system",
                                "🎖 指挥官本轮已停止，不再追派。",
                                label="系统")
                        elif cmd_targets and \
                                _commander_auto_cap_reached(g):
                            msg["commander_dispatch_blocked"] = \
                                "auto_round_cap"
                            _append_message(
                                g, "system",
                                "🎖 已连续"
                                f"{_COMMANDER_MAX_NO_PROGRESS_ROUNDS}"
                                "轮无交付进展，先停追派等老板"
                                "确认；这条派单已记录，老板"
                                "说话后可重放。",
                                label="系统")
                        elif cmd_targets:
                            tasks = _commander_dispatch_tasks(
                                reply, cmd_targets, members)
                            rnd, created, why = \
                                _commander_try_new_round(
                                    g, msg["id"], cmd_targets,
                                    tasks, next_round, chain + 1,
                                    members=members)
                            if not created:
                                msg["commander_dispatch_blocked"] \
                                    = why
                                _append_message(
                                    g, "system",
                                    "🎖 这条派单与已在执行/"
                                    "已完成的同派单重复（"
                                    + why + "），未重复触发；"
                                    "若技师没收到，领队改一句"
                                    "任务或回「重新派」即可重触发。",
                                    label="系统")
                                log.info(
                                    "commander dispatch dup "
                                    "skipped gid=%s why=%s",
                                    gid, why)
                            else:
                                _project_set(g, "executing")
                                if why == "updated_active":
                                    next_round = int(
                                        rnd.get("round") or
                                        next_round)
                                trigger_targets = rnd.pop(
                                    "_trigger_targets",
                                    cmd_targets)
                                held_targets = rnd.pop(
                                    "_held_targets", [])
                                dispatch_atts = _merge_atts(
                                    attachments, stored_atts,
                                    _referenced_group_atts(
                                        g, reply + "\n" + "\n".join(
                                            tasks.values())))
                                rnd["task_atts"] = dispatch_atts
                                rnd["deadline_ts"] = time.time() \
                                    + _cmd_timeout_s()
                                round_timer = (rnd["id"],
                                               _cmd_timeout_s())
                                msg["mentions"] = cmd_targets
                                msg["commander_dispatched"] = \
                                    cmd_targets
                                msg["commander_round"] = next_round
                                _append_message(
                                    g, "system",
                                    f"🎖 指挥官第{next_round}轮"
                                    + ("已更新派活：" if why ==
                                       "updated_active" else
                                       "已结构化派活：")
                                    + ("；".join(
                                        "@" + _member_label(
                                            members, w) + " "
                                        + tasks[w][:60]
                                        for w in trigger_targets)
                                       or "无可立即派的步")
                                    + (("。依赖串行挂起：" + "；".join(
                                        "@" + _member_label(
                                            members, w) + "等"
                                        + "、".join(
                                            _member_label(
                                                members, p)
                                            for p in (
                                                rnd.get(
                                                    "blocked_by")
                                                or {}).get(w)
                                            or [])
                                        + "完成后自动派"
                                        for w in held_targets))
                                       if held_targets else "")
                                    + "。等齐后领队验收。",
                                    label="系统",
                                    mentions=cmd_targets)
                                commander_jobs.append({
                                    "msg_id": msg["id"],
                                    "tasks": tasks,
                                    "targets": trigger_targets,
                                    "atts": dispatch_atts,
                                    "round": next_round})
                        if commander_round and not cmd_targets:
                            _project_set(g, "done")
                    elif _commander_enabled(g):
                        in_round = _commander_find_round(
                            g, source_msg_id=owner_msg_id)
                        if in_round and in_round.get(
                                "status") == "running" \
                                and str(wid) in (
                                    in_round.get("targets")
                                    or []):
                            if _commander_result_is_final(
                                    g, in_round, wid, reply,
                                    stored_atts):
                                acc_job = _cmd_mark_locked(
                                    g, owner_msg_id, wid,
                                    "done", msg["id"], reply,
                                    stored_atts, members)
                        # 技师回群 @领队: 卡点/失败/额度/未终态
                        # 才唤起指挥官即时处理; 本轮正常交付
                        # 只记终态等齐验收, 不条条唤起领队刷
                        # 进度 (刷屏还会诱发验收中误派单)。
                        _blocker = (
                            _commander_quota_failed(reply)
                            or any(k in reply
                                   for k in _FAIL_MARKERS)
                            or any(k in reply for k in
                                   _COMMANDER_WAITING_MARKERS)
                            or not (in_round and in_round.get(
                                "status") == "running"
                                and _commander_result_is_final(
                                    g, in_round, wid, reply,
                                    stored_atts)))
                        if chain < _COMMANDER_MAX_CHAIN and \
                                not acc_job and _blocker:
                            leader = \
                                _commander_member_escalation(
                                    reply, wid,
                                    g.get("member_ids") or [],
                                    members)
                            if leader:
                                msg["mentions"] = [leader]
                                msg["commander_escalated"] = \
                                    leader
                                _append_message(
                                    g, "system",
                                    f"🎖 {label}回复已同步"
                                    "指挥官，领队接拆派。",
                                    label="系统",
                                    mentions=[leader])
                                commander_jobs.append({
                                    "msg_id": msg["id"],
                                    "text": f"{label}在群里回复并"
                                            f" @领队，请指挥官接"
                                            f"拆派：\n{reply}",
                                    "targets": [leader],
                                    "atts": stored_atts,
                                    "round": 0})
                else:
                    # 重复回复不入群、不记终态、不再触发验收;
                    # 首条已处理, 重复触发到此为止。
                    log.info("group reply dup skipped gid=%s "
                             "wid=%s owner=%s",
                             gid, wid, owner_msg_id)
            elif res.get("ok"):
                _append_message(
                    g, "system",
                    f"{label}已收到，回复还在专用旁聊生成中，"
                    "稍后刷新群聊查看。",
                    worker_id=wid, label="系统")
            else:
                detail = str(res.get("fallback_reason")
                             or res.get("detail")
                             or res.get("error")
                             or "发送失败")[:300]
                log.warning("group undelivered gid=%s wid=%s "
                            "status=%s err=%s", gid, wid,
                            res.get("status"), detail[:200])
                if res.get("status") in (
                        "send_error_uncertain",
                        "sent_unconfirmed",
                        "duplicate_suspected"):
                    friendly = "发送结果不确定，可能已发出，" \
                               "请先查看专用旁聊，不要重复发送"
                    _append_message(
                        g, "system", f"@{label}{friendly}",
                        worker_id=wid, label="系统")
                else:
                    _append_undelivered(
                        g, wid, label,
                        _friendly_send_error(detail),
                        owner_msg_id, current_text)
                acc_job = _cmd_mark_locked(
                    g, owner_msg_id, wid, "failed", None,
                    _friendly_send_error(detail), [], members)
                if _review_fail(g, wid, detail):
                    _append_message(
                        g, "system",
                        f"📝 剧本评审中断：{label}发送失败，"
                        "后面不再继续。", label="系统")
            _save(data)
        if round_timer:
            _schedule_cmd_timer(gid, round_timer[0],
                                round_timer[1])
        _spawn_cmd_swaps(gid)
        if acc_job:
            _spawn_cmd_acceptance(gid, acc_job[0], acc_job[1])
        for job in commander_jobs:
            for target in job["targets"]:
                if job.get("tasks"):
                    cmd_text = (
                        "🎖 指挥官派给你的子任务："
                        + job["tasks"].get(target, "")
                        + "\n做完直接在群里回复结果，文件附在"
                        "这条群回复里；回复末尾 @领队，系统等齐后"
                        "自动交领队验收。私聊只许文件直传、"
                        "传完回群确认；不在私聊接活、报进度或交付。")
                else:
                    cmd_text = job.get("text") or ""
                threading.Thread(
                    target=reply_worker,
                    args=(gid, target, cmd_text, job["msg_id"],
                          job.get("atts"), chain + 1, 0),
                    daemon=True).start()
        # 异步生成: 中间回复/无回复已先入群, 成品后续由
        # watcher 同步 (图片/视频/音频/文件/文档同理)。
        expect_media = any(k in str(current_text or "")
                           for k in _EXPECT_MEDIA_KEYS)
        interim_reply = bool(reply) and any(
            k in reply for k in _INTERIM_MARKERS) \
            and not stored_atts
        # 已落第一个附件也要挂 watcher: 多附件逐个到达,
        # 直达收窗后后面的靠 watcher 救援 (2026-12-21
        # 只落第一个的另一半真因)。
        # 全员每次成功注入都挂 watcher (2026-12-21 老板:
        # 领队选项卡有时没推到群、要去私聊批, 私聊批又与
        # 群脱节): 直达只收第一条正式回复, 成员随后单独发
        # 的选项卡/异步终稿此前无人同步。正式回复已入群时
        # watcher 只守静默期捞选项卡/附件, 纯文本不重复同步;
        # 无回复时领队终稿也同步, 不再排除领队。
        if res.get("ok"):
            # 领队 watcher 不静默早退 (2026-12-21 派单丢单):
            # 领队派子agent后数分钟才回派单, 150 秒静默退出
            # 会把派单关在群外; 领队守满 followup 窗口, 新一
            # 轮 watcher 会取代旧的, 不堆积。
            _is_leader_w = str(wid) == "leader" or bool(
                (members.get(str(wid)) or {}).get("is_leader"))
            start_followup(
                gid, wid, session_id, owner_msg_id,
                           reply, started, label,
                           allow_text=(_is_leader_w
                                       or (not reply
                                           and not expect_media)
                                       or _review_current(
                                           _find(_load(), gid)
                                           or {}) == str(wid)),
                           already_synced_atts=bool(
                               stored_atts),
                           quiet_exit=bool(
                               reply and not interim_reply
                               and not expect_media
                               and not _is_leader_w))

    @app.get("/admin/api/groups")
    def groups_list(authorization: str | None = Header(default=None)):
        check_session(authorization)
        members = get_members() or {}
        with _LOCK:
            data = _load()
        backfill_message_options_async(data)
        groups = [_public_group(g, members, prefs())
                  for g in data["groups"] if not g.get("deleted")]
        groups.sort(key=lambda g: (
            0 if g["pinned"] else 1,
            -(g["pinned_at"] or 0) if g["pinned"]
            else -(g["last_ts"] or 0)))
        roster = [{
            "worker_id": wid,
            "label": _member_label(members, wid),
            "is_leader": bool(cfg.get("is_leader") or wid == "leader"),
            "dispatch_enabled": bool(cfg.get("dispatch_enabled")),
        } for wid, cfg in members.items()]
        return {"ok": True, "groups": groups, "members": roster,
                "chat_prefs": prefs()}

    @app.post("/admin/api/groups")
    def groups_create(body: dict | None = Body(default=None),
                      authorization: str | None = Header(default=None)):
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        title = str(body.get("title") or "").strip()[:60]
        members = get_members() or {}
        wids = [str(w) for w in body.get("member_ids") or []
                if str(w) in members]
        wids = list(dict.fromkeys(wids))
        if not title:
            raise HTTPException(status_code=400,
                                detail="群名不能为空")
        if not wids:
            raise HTTPException(status_code=400,
                                detail="至少选一位成员")
        with _LOCK:
            data = _load()
            live = [g for g in data["groups"]
                    if not g.get("deleted")]
            if len(live) >= _MAX_GROUPS:
                raise HTTPException(status_code=400,
                                    detail="群聊数量已达上限")
            used_dirs = {str(x.get("file_dir") or "")
                         for x in data["groups"]
                         if isinstance(x, dict)}
            used_dirs.discard("")
            if deliveries_dir:
                try:
                    used_dirs.update(os.listdir(os.path.join(
                        deliveries_dir, "群聊")))
                except OSError:
                    pass
            g = {"id": uuid.uuid4().hex[:12], "title": title,
                 "file_dir": _allocate_group_dir_name(
                     title, used_dirs),
                 "member_ids": wids, "sessions": {},
                 "messages": [], "conclusions": [],
                 "commander_project": {
                     "phase": "confirming", "brief": ""},
                 "created_at": _now(), "updated_at": _now()}
            _append_message(
                g, "system",
                "群聊已创建，成员专用旁聊正在自动开通。"
                "🎖 领队默认指挥官：先在群里跟指挥官确认项目"
                "细节，指挥官出【项目确认单】，老板回「确认"
                "开始」后统一派活；各技师在群里汇报、传文件，"
                "全过程透明，指挥官等齐验收追派汇总。私聊只"
                "传文件、传完回群确认；手动 @ 谁谁回复。",
                label="系统")
            data["groups"].append(g)
            _save(data)
            _GROUP_DIR_CACHE.clear()
            if deliveries_dir:
                os.makedirs(os.path.join(
                    deliveries_dir, "群聊", g["file_dir"]),
                    exist_ok=True)
            out = _public_group(g, members, prefs())
        ensure_all_async(out["id"], wids)
        return {"ok": True, "group": out}

    @app.post("/admin/api/groups/{gid}/members")
    def groups_members(gid: str,
                       body: dict | None = Body(default=None),
                       authorization: str | None = Header(default=None)):
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        members = get_members() or {}
        add = [str(w) for w in body.get("add") or []
               if str(w) in members]
        remove = [str(w) for w in body.get("remove") or []]
        to_archive = []
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            cur = list(g.get("member_ids") or [])
            for wid in add:
                if wid not in cur:
                    cur.append(wid)
                    sess = (g.get("sessions") or {}).get(wid) or {}
                    if sess.get("archived"):
                        sess["archived"] = False
                        sess["status"] = "restoring"
                        g["sessions"][wid] = sess
                    _append_message(
                        g, "system",
                        f"{_member_label(members, wid)} 已入群，"
                        "专用旁聊自动开通。",
                        label="系统")
            for wid in remove:
                if wid in cur:
                    cur.remove(wid)
                    sess = (g.get("sessions") or {}).get(wid) or {}
                    if sess.get("session_id"):
                        sess["archived"] = True
                        sess["status"] = "archived"
                        g.setdefault("sessions", {})[wid] = sess
                        to_archive.append((wid, sess["session_id"]))
                    _append_message(
                        g, "system",
                        f"{_member_label(members, wid)} 已移出群聊，"
                        "专用旁聊已归档。",
                        label="系统")
            if not cur:
                raise HTTPException(status_code=400,
                                    detail="群里至少留一位成员")
            g["member_ids"] = cur
            _save(data)
            out = _public_group(g, members, prefs())
        for wid, sid in to_archive:
            archive_async(gid, wid, sid)
        ensure_all_async(gid, add)
        return {"ok": True, "group": out}

    @app.post("/admin/api/groups/{gid}/rename")
    def groups_rename(gid: str,
                      body: dict | None = Body(default=None),
                      authorization: str | None = Header(default=None)):
        check_session(authorization)
        title = str((body or {}).get("title") or "").strip()[:60]
        if not title:
            raise HTTPException(status_code=400,
                                detail="群名不能为空")
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            try:
                _rename_group_file_dir(
                    data, g, deliveries_dir, title)
            except OSError as e:
                raise HTTPException(
                    status_code=500,
                    detail=f"群文件目录迁移失败: {e}")
            g["title"] = title
            _save(data)
            return {"ok": True,
                    "group": _public_group(g, members, prefs())}

    @app.post("/admin/api/groups/{gid}/delete")
    def groups_delete(gid: str,
                      authorization: str | None = Header(default=None)):
        """解散即硬清除: 群记录/消息/附件元数据、服务器 群目录
        与 legacy 目录、chat prefs、群文件 token 全清, 专用
        旁聊异步归档。已 deleted 的旧群同样 purge; 不存在
        才 404。共享目录只删本群独有引用文件。"""
        check_session(authorization)
        report = _purge_groups_and_cleanup([gid])
        if not report.get("found"):
            raise HTTPException(status_code=404,
                                detail="群聊不存在")
        return {"ok": True, "purged": True, "group_id": gid,
                "dirs_deleted": report.get("dirs_deleted"),
                "files_deleted": report.get("files_deleted"),
                "shared_dirs": report.get("shared_dirs"),
                "skipped": report.get("skipped")}


    @app.post("/admin/api/groups/{gid}/sessions/{wid}/retry")
    def groups_session_retry(
            gid: str, wid: str,
            authorization: str | None = Header(default=None)):
        """开通失败/超时后手动重试建专用旁聊 (前端重试钮)。"""
        check_session(authorization)
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g or wid not in (g.get("member_ids") or []):
                raise HTTPException(status_code=404,
                                    detail="群聊或成员不存在")
            sess = (g.get("sessions") or {}).get(wid) or {}
            if sess.get("session_id") and not sess.get("archived"):
                return {"ok": True,
                        "group": _public_group(g, members, prefs())}
            sess.update({"status": "creating", "error": None,
                         "started_at": time.time()})
            g.setdefault("sessions", {})[wid] = sess
            _save(data)
            out = _public_group(g, members, prefs())
        ensure_all_async(gid, [wid])
        return {"ok": True, "group": out}

    @app.post("/admin/api/groups/{gid}/mark-read")
    def groups_mark_read(
            gid: str,
            authorization: str | None = Header(default=None)):
        check_session(authorization)
        try:
            import private_chat
            private_chat.update_chat_pref(
                "group:" + gid, read_at=time.time())
        except Exception:
            pass
        return {"ok": True}

    @app.post("/admin/api/groups/{gid}/upload")
    async def groups_upload(gid: str, request: Request,
                            authorization: str | None = Header(default=None)):
        check_session(authorization)
        with _LOCK:
            g = _find(_load(), gid)
        if not g:
            raise HTTPException(status_code=404, detail="群聊不存在")
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="缺少文件")
        raw = os.path.basename(str(upload.filename or "file"))
        safe = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_",
                      raw)[:120].strip("._") or "file"
        stored = ("group-" + datetime.now().strftime("%Y%m%d%H%M%S")
                  + "-" + uuid.uuid4().hex[:6] + "-" + safe)
        base = _group_base(gid)
        if os.path.islink(os.path.join(
                deliveries_dir or "", "群聊")) or \
                os.path.islink(base):
            raise HTTPException(status_code=400,
                                detail="群文件目录不安全")
        os.makedirs(base, exist_ok=True)
        if os.path.islink(base):
            raise HTTPException(status_code=400,
                                detail="群文件目录不安全")
        dest = os.path.join(base, stored)
        part = dest + ".part-" + uuid.uuid4().hex[:6]
        size = 0
        digest = hashlib.sha256()
        try:
            with open(part, "wb") as fh:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > _MAX_UPLOAD:
                        raise HTTPException(
                            status_code=400,
                            detail="文件超过 100MB")
                    digest.update(chunk)
                    fh.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400,
                                    detail="文件为空")
            os.replace(part, dest)
        finally:
            if os.path.lexists(part):
                os.unlink(part)
        os.chmod(dest, 0o600)
        nas_rel = f"群聊/{_group_dir(gid)}/{stored}"
        ref = {"name": raw, "stored_name": stored, "size": size,
               "sha256": digest.hexdigest(),
               "kind": _att_kind(stored),
               "group_id": gid, "nas_rel_path": nas_rel,
               "rel_path": nas_rel}
        _record_group_upload_pending(ref, gid)
        # 上传期间群被解散: 文件与 pending 一并清掉, 不留孤儿。
        with _LOCK:
            alive = _find(_load(), gid)
        if not alive or not os.path.isfile(dest):
            _clear_group_upload_pending([stored], gid)
            try:
                os.unlink(dest)
            except OSError:
                pass
            raise HTTPException(status_code=404,
                                detail="群聊不存在")
        return {"ok": True, "file": ref}

    @app.get("/admin/api/groups/{gid}/file-ticket")
    def groups_file_ticket(
            gid: str,
            authorization: str | None = Header(default=None)):
        check_session(authorization)
        with _LOCK:
            g = _find(_load(), gid)
        if not g:
            raise HTTPException(status_code=404,
                                detail="群聊不存在")
        ticket, exp = make_group_file_ticket(gid)
        return {"ok": True, "ticket": ticket, "expires_at": exp}

    @app.get("/admin/api/groups/{gid}/file/{stored}")
    def groups_file(gid: str, stored: str, download: int = 0,
                    ticket: str = "",
                    authorization: str | None = Header(default=None)):
        if not verify_group_file_ticket(gid, ticket):
            check_session(authorization)
        name = os.path.basename(stored)
        if name != stored or not _valid_stored_name(name):
            raise HTTPException(status_code=400, detail="文件名不合法")
        with _LOCK:
            alive = _find(_load(), gid)
        if not alive:
            raise HTTPException(status_code=404,
                                detail="群聊不存在")
        if os.path.islink(os.path.join(
                deliveries_dir or "", "群聊")) or \
                os.path.islink(_group_base(gid)):
            raise HTTPException(status_code=400,
                                detail="群文件目录不安全")
        path = os.path.join(_group_base(gid), name)
        if not os.path.isfile(path):
            with _LOCK:
                g = _find(_load(), gid)
            referenced = bool(g) and any(
                (a or {}).get("stored_name") == name
                for m in g.get("messages") or []
                for a in m.get("attachments") or [])
            legacy = os.path.join(
                deliveries_dir or "/deliveries", "群聊", name)
            if referenced and os.path.isfile(legacy) \
                    and not os.path.islink(legacy):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(legacy, "rb") as fh:
                    blob = fh.read()
                with open(path + ".part", "wb") as fh:
                    fh.write(blob)
                os.replace(path + ".part", path)
                os.chmod(path, 0o600)
        if not os.path.isfile(path) or os.path.islink(path):
            raise HTTPException(status_code=404, detail="文件不存在")
        import mimetypes
        media = mimetypes.guess_type(name)[0] or {
            ".webp": "image/webp", ".webm": "video/webm",
            ".m4a": "audio/mp4", ".opus": "audio/opus"}.get(
                os.path.splitext(name)[1].lower(),
                "application/octet-stream")
        if download:
            return FileResponse(
                path, filename=name, media_type=media,
                headers={"Cache-Control": "private, max-age=3600"})
        return FileResponse(
            path, filename=name, media_type=media,
            headers={"Content-Disposition": "inline",
                     "Cache-Control": "private, max-age=3600"})

    @app.post("/admin/api/groups/{gid}/send")
    def groups_send(gid: str,
                    body: dict | None = Body(default=None),
                    authorization: str | None = Header(default=None)):
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        text = str(body.get("text") or "").strip()
        attachments = [a for a in body.get("attachments") or []
                       if isinstance(a, dict)][:10]
        if not text and not attachments:
            raise HTTPException(status_code=400, detail="消息为空")
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            # 老板附件只认本群目录真实文件, 元数据按磁盘
            # 重写; 非法附件剔除, 纯附件且全非法直接 400,
            # 不把伪造 stored_name/size/sha 写进群记录。
            attachments, dropped_atts = \
                _validate_group_attachments(
                    g, gid, attachments, deliveries_dir)
            if not text and not attachments:
                raise HTTPException(
                    status_code=400,
                    detail="附件不合法或不在本群目录，未发送")
            # 老板连点/前端重试同文 5 秒内只发一次, 不重复触发。
            now = time.time()
            for m in reversed(g.get("messages") or []):
                if now - float(m.get("ts") or 0) > 5:
                    break
                if m.get("kind") == "owner" and \
                        _norm_text(m.get("text")) == _norm_text(text) \
                        and _att_keys(m.get("attachments")) == \
                        _att_keys(attachments):
                    _clear_group_upload_pending(
                        [a["stored_name"] for a in attachments],
                        gid)
                    return {"ok": True, "duplicate": True,
                            "group": _public_group(
                                g, members, prefs()),
                            "mentions": [],
                            "commander": None,
                            "dropped_attachments":
                                dropped_atts}
            member_ids = list(g.get("member_ids") or [])
            # 项目阶段: 新项目/重新确认回待确认; 待确认时老板
            # 确认开始/直接做才进执行; 已完成群老板再发活按
            # 执行跟进, 不重新卡确认 (新项目请明说)。
            if text and _commander_enabled(g) and \
                    _group_mode(g) != "review":
                if _boss_resets_project(text):
                    _project_set(g, "confirming", brief="")
                    _append_message(
                        g, "system",
                        "🎖 新项目待确认细节：先跟指挥官确认，"
                        "出确认单后老板回「确认开始」再派活。",
                        label="系统")
                elif _project_phase(g) == "confirming" and \
                        _boss_confirms_project(text):
                    _project_set(g, "executing")
                    _append_message(
                        g, "system",
                        "🎖 老板已确认，指挥官开始统一派活；"
                        "各技师群里汇报传文件，等齐验收汇总。",
                        label="系统")
                elif _project_phase(g) == "done":
                    _project_set(g, "executing")
            mentions = _parse_mentions(
                text, member_ids, members,
                preset=body.get("mentions") or [])
            # 领队默认指挥官: 老板没手动 @ 时所有活先交领队拆派;
            # 手动 @ 了就按手动走, 不插手。
            commander = None
            review = None
            trigger_text = text
            if _group_mode(g) == "review" and text:
                # 剧本评审: 发题即开串行链 (@谁按@顺序, 不@
                # 不@按群成员顺序, 领队汇总); 评审中老板补充
                # 只记录随上下文给下一棒, 不打断/不重开;
                # 「停止评审」停链; 沉淀开头只记录。
                if any(w in text for w in _REVIEW_STOP_WORDS):
                    rv = g.get("review") or {}
                    if rv.get("status") == "running":
                        rv["status"] = "stopped"
                        rv["done_ts"] = time.time()
                    mentions = []
                    review = {"stopped": True}
                elif any(text.startswith(w)
                         for w in _COMMANDER_SETTLE):
                    mentions = []
                elif (g.get("review") or {}).get(
                        "status") == "running":
                    mentions = []
                    review = {"running": True}
                else:
                    order = _review_order(
                        member_ids, members, mentions)
                    if order:
                        mentions = [order[0]]
                        review = {"order": order}
            elif not mentions and text and _commander_enabled(g):
                targets, reason = _commander_route(
                    text, member_ids, members)
                if targets:
                    mentions = targets
                    commander = {"targets": targets,
                                 "reason": reason}
            quote = str(body.get("quote") or "").strip()[:500] or None
            msg = _append_message(
                g, "owner", text, label="老板", mentions=mentions,
                quote=quote, attachments=attachments)
            g["commander_no_progress_rounds"] = 0
            if review and review.get("order"):
                rv = _review_start(g, text, review["order"],
                                   msg["id"])
                msg["review"] = {"order": review["order"]}
                trigger_text = _review_stage_text(
                    g, members, review["order"][0])
                _append_message(
                    g, "system",
                    "📝 剧本评审开始（串行互审）："
                    + " → ".join(
                        _member_label(members, w)
                        for w in review["order"])
                    + "。第一棒初稿，中间互审改稿，"
                    "最后一棒汇总定稿；评审中补充直接发，"
                    "说「停止评审」停链。",
                    label="系统", mentions=mentions)
            elif review and review.get("running"):
                _append_message(
                    g, "system",
                    "📝 评审进行中，补充已记录，下一棒会带上；"
                    "不打断当前评审。", label="系统")
            elif review and review.get("stopped"):
                _append_message(
                    g, "system", "📝 剧本评审已停止。",
                    label="系统")
            if commander:
                msg["commander"] = commander
                _append_message(
                    g, "system",
                    "🎖 指挥官已自动派活（" + commander["reason"]
                    + "）：" + " ".join(
                        "@" + _member_label(members, w)
                        for w in mentions),
                    label="系统", mentions=mentions)
            _save(data)
            out = _public_group(g, members, prefs())
        _clear_group_upload_pending(
            [a["stored_name"] for a in attachments], gid)
        # 指挥官关/纯沉淀时 mentions 为空不触发任何人, 消息留在
        # 群历史里, 下次 @ 时随增量注入带给被 @ 的成员。
        for wid in mentions:
            threading.Thread(
                target=reply_worker,
                args=(gid, wid, trigger_text, msg["id"],
                      attachments),
                daemon=True).start()
        return {"ok": True, "group": out, "mentions": mentions,
                "commander": commander, "review": review,
                "dropped_attachments": dropped_atts}

    @app.post("/admin/api/groups/{gid}/commander")
    def groups_commander(gid: str,
                         body: dict | None = Body(default=None),
                         authorization: str | None = Header(
                             default=None)):
        """指挥官开关: 开=不 @ 自动派活; 关=不 @ 只沉淀。"""
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            g["commander"] = bool(body.get("enabled", True))
            _append_message(
                g, "system",
                "🎖 领队指挥官已开启：发活不用 @，先交领队拆派。"
                if g["commander"] else
                "🎖 指挥官已关闭：不 @ 只沉淀，@ 谁谁回复。",
                label="系统")
            _save(data)
            return {"ok": True,
                    "group": _public_group(g, members, prefs())}

    @app.post("/admin/api/groups/{gid}/mode")
    def groups_mode(gid: str,
                    body: dict | None = Body(default=None),
                    authorization: str | None = Header(
                        default=None)):
        """群模式切换: commander 指挥官 / review 剧本评审。"""
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        mode = str(body.get("mode") or "").strip()
        if mode not in ("commander", "review"):
            raise HTTPException(status_code=400,
                                detail="未知群模式")
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            if _group_mode(g) != mode:
                g["mode"] = mode
                if mode == "review":
                    order = _review_order(
                        g.get("member_ids") or [], members)
                    _append_message(
                        g, "system",
                        "📝 已切剧本评审模式：发剧本要求即串行"
                        "互审（默认 "
                        + " → ".join(
                            _member_label(members, w)
                            for w in order)
                        + "；@ 谁按 @ 顺序，领队最后汇总）。"
                        "点 🎖 切回指挥官派活。",
                        label="系统")
                else:
                    rv = g.get("review") or {}
                    if rv.get("status") == "running":
                        rv["status"] = "stopped"
                        rv["done_ts"] = time.time()
                    _append_message(
                        g, "system",
                        "🎖 已切回指挥官模式：发活不用 @，"
                        "先交领队拆派。", label="系统")
            _save(data)
            return {"ok": True,
                    "group": _public_group(g, members, prefs())}

    @app.post("/admin/api/groups/{gid}/review/action")
    def groups_review_action(
            gid: str, body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        """剧本评审控制: stop 停链。"""
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        if str(body.get("action") or "") != "stop":
            raise HTTPException(status_code=400,
                                detail="未知评审动作")
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            rv = g.get("review") or {}
            if rv.get("status") == "running":
                rv["status"] = "stopped"
                rv["done_ts"] = time.time()
                _append_message(g, "system",
                                "📝 剧本评审已停止。",
                                label="系统")
            _save(data)
            return {"ok": True,
                    "group": _public_group(g, members, prefs())}

    @app.post("/admin/api/groups/{gid}/commander/action")
    def groups_commander_action(
            gid: str, body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        """指挥官轮次控制: stop/resume/retry_failed/
        resummarize (停止/继续指挥/重试/重新汇总)。"""
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        action = str(body.get("action") or "").strip()
        if action not in ("stop", "resume", "retry_failed",
                          "resummarize"):
            raise HTTPException(status_code=400,
                                detail="未知指挥官动作")
        members = get_members() or {}
        jobs, acc_job, timer = [], None, None
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            rounds = g.get("commander_rounds") or []
            rnd = rounds[-1] if rounds else None
            if not rnd:
                raise HTTPException(status_code=404,
                                    detail="暂无指挥官轮次")
            if action in ("resume", "retry_failed",
                          "resummarize"):
                # 老板手动介入 = 已确认, 无进展计数清零
                g["commander_no_progress_rounds"] = 0
            if action == "stop":
                stopped = [r for r in rounds if r.get("status")
                           in ("running", "accepting")]
                for r in stopped:
                    r["status"] = "stopped"
                    r["pending"] = []
                if stopped:
                    _append_message(
                        g, "system",
                        "🎖 指挥官已停止，不再等齐验收/追派。",
                        label="系统")
            elif action == "resummarize":
                if rnd.get("status") == "accepting":
                    pass  # 已在验收, 连点不重复唤起领队
                elif rnd.get("pending"):
                    raise HTTPException(
                        status_code=400,
                        detail="本轮还没等齐，不能重新汇总")
                else:
                    rnd["status"] = "running"
                    acc_job = _cmd_claim_locked(g, rnd, members)
            else:
                if action == "retry_failed":
                    redo = [w for w in rnd.get("targets") or []
                            if ((rnd.get("results") or {})
                                .get(w) or {}).get("status")
                            in ("failed", "timeout")]
                    if not redo:
                        raise HTTPException(
                            status_code=400,
                            detail="本轮没有失败/超时成员")
                    for w in redo:
                        (rnd.get("results") or {}).pop(w, None)
                    rnd["pending"] = redo + [
                        w for w in rnd.get("pending") or []
                        if w not in redo]
                else:  # resume
                    if rnd.get("status") == "accepting":
                        acc_job = (dict(rnd),
                                   rnd.get("acceptance_msg_id"))
                        rnd = None
                    elif rnd.get("status") not in (
                            "stopped", "running", "failed"):
                        raise HTTPException(
                            status_code=400,
                            detail="本轮已完成，用重新汇总")
                    elif not rnd.get("pending"):
                        rnd["status"] = "running"
                        acc_job = _cmd_claim_locked(
                            g, rnd, members)
                        rnd = None
                    else:
                        redo = list(rnd.get("pending") or [])
                if rnd is not None and action in (
                        "resume", "retry_failed"):
                    rnd["status"] = "running"
                    rnd["created_ts"] = time.time()
                    rnd["deadline_ts"] = time.time() \
                        + _cmd_timeout_s()
                    timer = (rnd["id"], _cmd_timeout_s())
                    # 依赖串行: 挂起步恢复/重试也不提前派,
                    # 等上一步完成后自动解锁。
                    blocked = rnd.get("blocked_by") or {}
                    trigger = [w for w in redo
                               if w not in blocked]
                    held = [w for w in redo if w in blocked]
                    for w in trigger:
                        rnd.setdefault(
                            "last_trigger_ts", {})[w] = \
                            time.time()
                    _append_message(
                        g, "system",
                        f"🎖 指挥官第{rnd.get('round')}轮"
                        + ("重试失败成员：" if action
                           == "retry_failed" else "已恢复：")
                        + ("、".join(_member_label(members, w)
                                     for w in trigger)
                           or "无可立即派的步")
                        + (("；依赖挂起：" + "、".join(
                            _member_label(members, w)
                            for w in held)
                            + "等上一步完成后自动派")
                           if held else ""),
                        label="系统", mentions=trigger)
                    jobs = [(w, (rnd.get("tasks") or {}).get(w)
                             or "继续完成上一轮子任务",
                             rnd.get("source_msg_id"))
                            for w in trigger]
            _save(data)
            out = _public_group(g, members, prefs())
        if timer:
            _schedule_cmd_timer(gid, timer[0], timer[1])
        if acc_job and acc_job[1]:
            _spawn_cmd_acceptance(gid, acc_job[0], acc_job[1])
        for wid, task, source_id in jobs:
            threading.Thread(
                target=reply_worker,
                args=(gid, wid,
                      "🎖 指挥官恢复/重试子任务：" + task
                      + "\n做完直接回群并在回复末尾 @领队，文件附在这条"
                      "群回复里；回复末尾 @领队，等齐自动验收。",
                      source_id, [], 1, 0),
                daemon=True).start()
        return {"ok": True, "group": out, "action": action}

    @app.post("/admin/api/groups/{gid}/resend")
    def groups_resend(gid: str,
                      body: dict | None = Body(default=None),
                      authorization: str | None = Header(default=None)):
        """未送达重发: 只补发给该成员, 不重复打扰已收到的人。"""
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            target = next(
                (m for m in g.get("messages") or []
                 if m.get("id") == body.get("message_id")
                 and m.get("resend_wid")), None)
            if not target:
                raise HTTPException(status_code=404,
                                    detail="这条没有可重发记录")
            wid = str(target["resend_wid"])
            owner_msg_id = target.get("resend_owner_msg_id")
            text = str(target.get("resend_text") or "")
            owner_msg = next(
                (m for m in g.get("messages") or []
                 if m.get("id") == owner_msg_id), None)
            atts = (owner_msg or {}).get("attachments") or []
            already = any(
                m.get("kind") == "member"
                and m.get("worker_id") == wid
                and m.get("source_owner_msg_id") == owner_msg_id
                for m in g.get("messages") or [])
            label = _member_label(members, wid)
        if already:
            return {"ok": True, "already": True,
                    "detail": f"{label}已回复，不重复发送"}
        threading.Thread(
            target=reply_worker,
            args=(gid, wid, text, owner_msg_id, atts),
            daemon=True).start()
        return {"ok": True, "already": False,
                "detail": f"已重发给{label}，等他回复"}

    @app.post("/admin/api/groups/{gid}/backfill-attachments")
    def groups_backfill_attachments(
            gid: str,
            authorization: str | None = Header(default=None)):
        """回填旧成员回复丢失的附件 (附件同步上线前)。

        扫最近成员消息中无附件的, 按成员拉专用旁聊历史,
        以回复原文匹配历史项 (含相邻媒体呈现项), 下载落盘
        后挂回原群消息。同一附件 source_key 去重, 可重复跑。
        """
        check_session(authorization)
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            sessions = dict(g.get("sessions") or {})
            targets = [
                (m["id"], str(m.get("worker_id")),
                 str(m.get("text") or "").strip())
                for m in (g.get("messages") or [])[-200:]
                if m.get("kind") == "member"
                and m.get("worker_id")]
        by_wid = {}
        for mid, wid, text in targets:
            by_wid.setdefault(wid, []).append((mid, text))
        filled = {}
        for wid, wants in by_wid.items():
            session_id = (sessions.get(wid) or {}).get("session_id")
            if not session_id or not callable(history_fn):
                continue
            try:
                hist = history_fn(wid, sync=True,
                                  session_id=session_id) or {}
            except Exception:  # noqa: BLE001
                continue
            items = hist.get("messages") or hist.get("items") or []
            used = set()
            for mid, text in wants:
                for idx in range(len(items) - 1, -1, -1):
                    if idx in used:
                        continue
                    item = items[idx]
                    if item.get("kind") == "owner":
                        continue
                    if str(item.get("text") or "").strip() != text:
                        continue
                    atts = _history_item_atts(items, idx)
                    if not atts:
                        continue
                    stored = store_member_attachments(wid, atts, gid)
                    if stored:
                        filled[mid] = stored
                        used.add(idx)
                    break
        if filled:
            with _LOCK:
                data = _load(); g = _find(data, gid)
                if g:
                    for m in g.get("messages") or []:
                        if m.get("id") in filled:
                            # 只补缺: 已挂的附件不重复挂。
                            have = {
                                a.get("source_key")
                                for a in m.get("attachments")
                                or [] if isinstance(a, dict)}
                            add = [a for a in filled[m["id"]]
                                   if a.get("source_key")
                                   not in have]
                            if add:
                                m["attachments"] = (
                                    list(m.get("attachments")
                                         or []) + add)
                    _save(data)
        log.info("group backfill gid=%s targets=%d filled=%d",
                 gid, len(targets), len(filled))
        return {"ok": True, "targets": len(targets),
                "filled": len(filled),
                "filled_ids": sorted(filled)}

    @app.post("/admin/api/groups/{gid}/conclusions")
    def groups_conclusion(
            gid: str, body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        members = get_members() or {}
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            cid = str(body.get("id") or "")
            if body.get("delete") and cid:
                g["conclusions"] = [
                    c for c in g.get("conclusions") or []
                    if c.get("id") != cid]
            elif cid:
                for c in g.get("conclusions") or []:
                    if c.get("id") == cid:
                        c["status"] = ("done" if body.get("status")
                                       == "done" else "todo")
            else:
                text = str(body.get("text") or "").strip()[:1000]
                if not text:
                    raise HTTPException(status_code=400,
                                        detail="结论为空")
                g.setdefault("conclusions", []).append({
                    "id": uuid.uuid4().hex[:12], "text": text,
                    "status": ("done" if body.get("status") == "done"
                               else "todo"),
                    "by": "老板", "at": _now()})
            _save(data)
            return {"ok": True,
                    "group": _public_group(g, members, prefs())}

    @app.post("/admin/api/groups/{gid}/dispatch")
    def groups_dispatch(gid: str,
                        body: dict | None = Body(default=None),
                        authorization: str | None = Header(default=None)):
        """群结论/消息一键转派单: 非领队成员直发, 契约随正文。"""
        check_session(authorization)
        body = body if isinstance(body, dict) else {}
        members = get_members() or {}
        targets = [str(w) for w in body.get("worker_ids") or []]
        text = str(body.get("text") or "").strip()
        if not targets or not text:
            raise HTTPException(status_code=400,
                                detail="选成员并填写派单内容")
        for wid in targets:
            if not (members.get(wid) or {}).get("dispatch_enabled"):
                raise HTTPException(
                    status_code=400,
                    detail=f"{_member_label(members, wid)} 不能作转派单对象（领队或成员不存在）")
        if not callable(dispatch_task_fn):
            raise HTTPException(status_code=503,
                                detail="派单通道不可用")
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if not g:
                raise HTTPException(status_code=404,
                                    detail="群聊不存在")
            context = _shared_context(g, members, text)
            attachments, dropped_atts = \
                _validate_group_attachments(
                    g, gid,
                    [a for a in body.get("attachments") or []
                     if isinstance(a, dict)][:10],
                    deliveries_dir)
        contract = {
            "expected_output": str(
                body.get("expected_output") or "").strip()[:1000],
            "acceptance": str(
                body.get("acceptance") or "").strip()[:1000],
        }
        results = []
        for wid in targets:
            message = ("群聊「" + str(g.get("title") or "群聊")
                       + "」结论转派单：\n" + text
                       + "\n\n群共享上下文：\n" + context)
            for att in attachments:
                message += "\n" + copy_attachment_to_member(
                    att, wid, members, gid)
            idem = ("group-" + gid + "-" + wid + "-"
                    + uuid.uuid4().hex[:10])
            try:
                res = dispatch_task_fn(wid, message, contract,
                                       idem) or {}
            except Exception as e:  # noqa: BLE001
                res = {"ok": False,
                       "detail": f"{type(e).__name__}: {e}"}
            results.append({"worker_id": wid,
                            "label": _member_label(members, wid),
                            "ok": bool(res.get("ok")),
                            "detail": res.get("detail") or ""})
        with _LOCK:
            data = _load(); g = _find(data, gid)
            if g:
                summary = "；".join(
                    f"{r['label']} {'已派单' if r['ok'] else '派单失败'}"
                    for r in results)
                _append_message(g, "system", "转派单：" + summary,
                                label="系统")
                _save(data)
                out = _public_group(g, members, prefs())
            else:
                out = None
        if any(r["ok"] for r in results):
            _clear_group_upload_pending(
                [a["stored_name"] for a in attachments], gid)
        return {"ok": all(r["ok"] for r in results),
                "results": results, "group": out,
                "dropped_attachments": dropped_atts}

    def mirror_private_option_choice(wid, session_id, text):
        """老板在私聊点选群选项卡时即时镜像回群。

        只认群专用旁聊 + 与待点选卡选项完全一致的文本;
        普通私聊不进群 (老板 2026-12-20: 私聊不自动同步)。
        镜像后唤起指挥官按群里的选择继续。"""
        choice = str(text or "").strip()
        if not choice or not session_id:
            return False
        wid = str(wid)
        members = get_members() or {}
        wake = None
        with _LOCK:
            data = _load()
            for g in data.get("groups") or []:
                if g.get("deleted"):
                    continue
                sess = (g.get("sessions") or {}).get(wid) or {}
                if sess.get("session_id") != session_id:
                    continue
                msgs = g.get("messages") or []
                last_owner_ts = max(
                    [float(m.get("ts") or 0) for m in msgs
                     if m.get("kind") == "owner"] or [0])
                card = next((
                    m for m in reversed(msgs)
                    if m.get("kind") == "member"
                    and str(m.get("worker_id") or "") == wid
                    and choice in _clean_options(
                        m.get("options"))
                    and float(m.get("ts") or 0)
                    >= last_owner_ts), None)
                if card is None:
                    continue
                if _commander_enabled(g) and \
                        _project_phase(g) == "confirming" and \
                        _boss_confirms_project(choice):
                    _project_set(g, "executing")
                msg = _append_message(
                    g, "owner", choice, label="老板")
                msg["mirrored_from_private"] = wid
                g["commander_no_progress_rounds"] = 0
                _save(data)
                wake = (g["id"], msg["id"],
                        _leader_wid(g.get("member_ids") or [],
                                    members))
                break
        if not wake:
            return False
        gid, msg_id, leader = wake
        start_followup(
            gid, wid, session_id, msg_id, "", time.time(),
            _member_label(members, wid), allow_text=True)
        if leader:
            threading.Thread(
                target=reply_worker,
                args=(gid, leader,
                      "老板已点选确认（原在私聊点选，现已同步"
                      "回群）：" + choice
                      + "\n请指挥官在群里继续推进/派活；若"
                      "私聊里已执行同一动作不要重复。",
                      msg_id, [], 1, 0),
                daemon=True).start()
        log.info("group option choice mirrored gid=%s wid=%s",
                 gid, wid)
        return True

    # ---------- 指挥官看门狗 (老板 2026-12-21) ----------
    # 执行中 5 分钟无新派单/交付/领队动作, 自动唤醒领队
    # 自查并在群里报进度、补派下一步。同一停滞只唤醒一次
    # (woken_for_ts 记活动水位), 有新活动自动重置; 老板说
    # 停/待确认/已完成不唤醒 (判定在 _watchdog_should_wake)。
    def _commander_watchdog_loop():
        try:
            threshold = max(10.0, float(os.environ.get(
                "MUSEHUB_COMMANDER_WATCHDOG_S") or 300))
        except Exception:
            threshold = 300.0
        try:
            poll_s = max(5.0, float(os.environ.get(
                "MUSEHUB_COMMANDER_WATCHDOG_POLL_S") or 30))
        except Exception:
            poll_s = 30.0
        while True:
            time.sleep(poll_s)
            try:
                wakes = []
                members = get_members() or {}
                with _LOCK:
                    data = _load()
                    changed = False
                    for g in data.get("groups") or []:
                        if g.get("deleted"):
                            continue
                        ok, reason, last = \
                            _watchdog_should_wake(
                                g, threshold_s=threshold)
                        if not ok:
                            continue
                        leader = _leader_wid(
                            g.get("member_ids") or [], members)
                        if not leader:
                            continue
                        # 领队正在跑一轮 (子agent/生成中) 时
                        # 不叠唤醒, 下轮再查, 不刷屏不排队。
                        lock = _reply_locks.get(
                            (g["id"], str(leader)))
                        if lock is not None and lock.locked():
                            continue
                        g["commander_watchdog"] = {
                            "woken_for_ts": last,
                            "woken_at": time.time()}
                        sysmsg = _append_message(
                            g, "system",
                            "🎖 看门狗：已"
                            + str(int(threshold // 60))
                            + "分钟无新派单/交付，唤醒领队"
                            "自查报进度、补派下一步。",
                            label="系统", mentions=[leader])
                        wakes.append((g["id"], leader,
                                      sysmsg["id"]))
                        changed = True
                        log.info(
                            "commander watchdog wake gid=%s "
                            "leader=%s idle_s=%d",
                            g["id"], leader,
                            int(time.time() - last))
                    if changed:
                        _save(data)
                for gid, leader, msg_id in wakes:
                    threading.Thread(
                        target=reply_worker,
                        args=(gid, leader,
                              "🎖 看门狗自查：项目执行中已"
                              "超过5分钟无新派单/技师交付/"
                              "领队下一步动作。请立刻在群里"
                              "报当前进度（已完成到哪、还差"
                              "谁差什么），卡住的补派下一步"
                              "（结构化逐行派单）；技师正在"
                              "执行的不要重复派，只报在等谁；"
                              "老板已说停或项目已完成就只报"
                              "状态不要派活。",
                              msg_id, [], 1, 0),
                        daemon=True).start()
            except Exception:  # noqa: BLE001 - 看门狗不拖垮群聊
                log.exception("commander watchdog loop")

    # 重启恢复未完的异步生成同步 (成品已在旁聊的首轮带回)。
    threading.Thread(target=resume_followups,
                     daemon=True).start()
    # 重启恢复指挥官轮次 (等齐/验收/旧回齐补验收)。
    threading.Thread(target=resume_commander_rounds,
                     daemon=True).start()
    threading.Thread(target=_commander_watchdog_loop,
                     daemon=True).start()
    return {"ensure_session": ensure_session,
            "store_member_attachments": store_member_attachments,
            "reconcile_group_attachments":
                lambda gid: reconcile_group_attachments(
                    gid, deliveries_dir),
            "purge_groups": _purge_groups_and_cleanup,
            "purge_deleted_groups":
                _purge_deleted_groups_and_cleanup,
            "resume_followups": resume_followups,
            "resume_commander_rounds": resume_commander_rounds,
            "start_followup": start_followup,
            "mirror_private_option_choice":
                mirror_private_option_choice}

