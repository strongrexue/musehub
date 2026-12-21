"""军团扩展 (owner 2026-12-16 对齐参考项目同款同功能):
- 记忆维护: memory.reindex / memory.consolidate (单成员)
- 原生产物: artifacts.list/pin/share/remove (全队并发)
- 军团邮箱: email.mailbox.get/threads.list/threads.get/settings/
  owners/messages.delete/attachment.get (协议真读, 读不到明示)
验证码自动识别只回掩码, 明文不落日志不回前端。Cookie 现取现用。
"""
import base64
import concurrent.futures
import copy
import json
import uuid
import html
import logging
import hashlib
import hmac
import mimetypes
import os
import re
import secrets
import threading
import time

log = logging.getLogger("musehub.fleet_extras")


def _atomic_write_json_cache(path, cache, cache_lock, write_lock):
    """四缓存 (materials/panel/artifacts/email) 共用原子落盘。

    专用 write_lock 覆盖 snapshot/write/replace 全程: 并发多写
    串行化, 后写快照不被先写旧快照覆盖; snapshot 在 cache_lock
    下深拷贝 (artifacts/email 在其 RLock 内调用保存, 可重入);
    tmp 同目录唯一名 (pid+线程+uuid, .tmp 后缀), finally 清理,
    并发不撞名、不留 tmp、最终 JSON 合法。"""
    with write_lock:
        with cache_lock:
            snapshot = copy.deepcopy(cache)
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        tmp = os.path.join(
            parent,
            f".{os.path.basename(path)}.{os.getpid()}."
            f"{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

_CODE_RE = re.compile(
    r"(?:验证码|校验码|动态码|code|otp|verification)[^\dA-Za-z]{0,12}"
    r"([0-9]{4,8})\b", re.I)
_CODE_RE2 = re.compile(r"\b([0-9]{6})\b")


def _mask_code(text):
    """识别验证码 -> (掩码后文本, 掩码或 None)。明文不外泄。"""
    if not text:
        return text, None
    m = _CODE_RE.search(text) or (
        _CODE_RE2.search(text) if re.search(
            r"验证|校验|code|otp", text, re.I) else None)
    if not m:
        return text, None
    code = m.group(1)
    masked = code[:2] + "•" * max(len(code) - 4, 2) + code[-2:]
    return text.replace(code, masked), masked


def _lst(raw, *keys):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in keys:
            if isinstance(raw.get(k), list):
                return raw[k]
        for v in raw.values():
            if isinstance(v, list):
                return v
    return []


def _dict(raw):
    return raw if isinstance(raw, dict) else {}


def _addr(name, addr):
    name, addr = str(name or "").strip(), str(addr or "").strip()
    if name and addr and name != addr:
        return f"{name} <{addr}>"
    return addr or name


def _thread(item):
    last = item.get("last_message") if isinstance(
        item.get("last_message"), dict) else {}
    parts = item.get("participants") if isinstance(
        item.get("participants"), list) else []
    subject, code1 = _mask_code(str(
        item.get("subject") or item.get("title")
        or last.get("subject") or "(无主题)"))
    snippet, code2 = _mask_code(str(
        item.get("snippet") or item.get("preview")
        or item.get("summary") or last.get("preview") or ""))
    return {
        "id": str(item.get("id") or item.get("thread_id")
                  or item.get("threadId") or ""),
        "subject": subject, "snippet": snippet,
        "from": _addr(last.get("header_from_name"),
                      last.get("header_from"))
        or str(item.get("from") or item.get("sender")
               or (parts[0] if parts else "")),
        "updated_at": (item.get("updated_at") or item.get("updatedAt")
                       or item.get("date") or last.get("date")
                       or last.get("created_at")),
        "unread": bool(item.get("unread")),
        "code_masked": code1 or code2,
    }


def _message(item):
    body = (item.get("text_body") or item.get("extracted_text")
            or item.get("body") or item.get("text")
            or item.get("content") or item.get("preview")
            or item.get("html_body") or "")
    if isinstance(body, dict):
        body = body.get("text") or body.get("html") or ""
    body, code = _mask_code(str(body))
    subject, code2 = _mask_code(str(item.get("subject") or ""))
    raw_to = item.get("header_to") or item.get("to") or ""
    atts = []
    raw_atts = (item.get("attachments") or item.get("attachment_meta")
                or item.get("files"))
    if isinstance(raw_atts, list):
        for pos, e in enumerate(raw_atts):
            if not isinstance(e, dict):
                continue
            try:
                idx = int(e.get("index", e.get(
                    "attachment_index", e.get("id", pos))))
            except (TypeError, ValueError):
                idx = pos
            atts.append({
                "index": idx,
                "filename": str(e.get("filename") or e.get("name")
                                or e.get("file_name") or "附件"),
                "size": int(e.get("size") or e.get("size_bytes")
                            or e.get("byte_size") or 0),
                "mime_type": str(e.get("mime_type")
                                 or e.get("content_type")
                                 or e.get("type") or "")})
    return {
        "id": str(item.get("id") or item.get("message_id") or ""),
        "from": _addr(item.get("header_from_name"),
                      item.get("header_from"))
        or str(item.get("from") or item.get("sender") or ""),
        "to": (", ".join(str(x) for x in raw_to if x)
               if isinstance(raw_to, list) else str(raw_to)),
        "subject": subject, "body": body,
        "created_at": (item.get("date") or item.get("created_at")
                       or item.get("createdAt")),
        "attachments": atts, "code_masked": code or code2,
    }


_ART_KIND = {
    "document": ("document", "文档"), "doc": ("document", "文档"),
    "text": ("document", "文档"), "markdown": ("document", "文档"),
    "image": ("image", "图片"), "photo": ("image", "图片"),
    "video": ("video", "视频"), "audio": ("audio", "音频"),
    "web": ("web", "网页"), "html": ("web", "网页"),
    "app": ("web", "网页"), "slides": ("document", "文档"),
    "presentation": ("document", "文档"), "pdf": ("document", "文档"),
    "spreadsheet": ("document", "文档"),
}
_EXT_KIND = {}
for _exts, _kind in [
        (("png jpg jpeg gif webp bmp svg avif heic"), "image"),
        (("mp4 mov webm mkv avi m4v"), "video"),
        (("mp3 wav m4a ogg flac aac"), "audio"),
        (("pdf md txt doc docx xls xlsx ppt pptx csv json yml yaml"),
         "document"),
        (("html htm"), "web")]:
    for _e in _exts.split():
        _EXT_KIND[_e] = _kind


def _classify(raw_type, name=""):
    key = str(raw_type or "").strip().lower()
    if key in _ART_KIND:
        return _ART_KIND[key]
    ext = str(name).rsplit(".", 1)[-1].lower() if "." in str(name) else ""
    kind = _EXT_KIND.get(ext, "other")
    return kind, {"image": "图片", "video": "视频", "audio": "音频",
                  "document": "文档", "web": "网页"}.get(kind, "其他")


def _project_dir_for(path, node=None, target=None):
    """部署型产物的 project_dir (artifacts.remove/share 必填)。

    网关校验: 相对路径, 且须在 workspace/your_files/<项目> 或
    workspace/goals/<goal>/files/<项目> 之下 (2026-12-20 合成
    文件实测)。普通文件产物 (your_files 根下单文件) 没有项目
    目录, 返回空串, 删除走 fs.delete。
    """
    for src in (node or {}, target or {}):
        if isinstance(src, dict) and src.get("project_dir"):
            return str(src["project_dir"]).strip("/")
    parts = [p for p in str(path or "").split("/") if p]
    if len(parts) >= 4 and parts[:2] == ["workspace", "your_files"]:
        return "/".join(parts[:3])
    if (len(parts) >= 6 and parts[0] == "workspace"
            and parts[1] == "goals" and parts[3] == "files"):
        return "/".join(parts[:5])
    return ""


def _artifact(item, wid, label):
    # artifacts.list 真形状: {edges:[{cursor,node:{...}}]}
    node = item.get("node") if isinstance(item.get("node"), dict) else item
    ref = str(node.get("artifact_ref") or node.get("ref")
              or node.get("id") or node.get("slug") or "")
    title = str(node.get("display_name") or node.get("title")
                or node.get("name") or
                ref.rsplit("/", 1)[-1].removeprefix("file:")
                or "未命名产物")
    kind, kind_label = _classify(
        node.get("type") or node.get("kind") or node.get("format"),
        title)
    updated = (node.get("updated_at") or node.get("updatedAt")
               or node.get("modified_at"))
    if not updated and node.get("updated_at_ms"):
        updated = int(node["updated_at_ms"]) / 1000
    target = node.get("open_target") if isinstance(
        node.get("open_target"), dict) else {}
    caps = node.get("capabilities") if isinstance(
        node.get("capabilities"), dict) else {}
    return {
        "id": str(node.get("id") or ref), "artifact_ref": ref,
        "title": title, "kind": kind, "kind_label": kind_label,
        "format": str(node.get("format") or ""),
        "source": str(node.get("source") or ""),
        "path": str(target.get("path") or ""),
        "project_dir": _project_dir_for(
            target.get("path"), node, target),
        "updated_at": updated,
        "pinned": bool(node.get("is_pinned", node.get("pinned"))),
        "share_url": str(node.get("share_url") or node.get("url") or ""),
        "preview_url": str(node.get("preview_url") or ""),
        "can_share": bool(caps.get("can_share", True)),
        "can_pin": bool(caps.get("can_pin", True)),
        "can_delete": bool(caps.get("can_delete", True)),
        "worker_id": wid, "worker_label": label,
    }


_EMAIL_BODY = '\n<style>\n.em-shell{display:grid;grid-template-columns:300px minmax(0,1fr);min-height:520px;height:calc(92dvh - 120px);border:1px solid var(--border);border-radius:14px;overflow:hidden;background:var(--card)}\n.em-side{min-height:0;display:flex;flex-direction:column;border-right:1px solid var(--border)}\n.em-accounts{flex:0 0 auto;border-bottom:1px solid var(--border);padding:10px}\n.em-accounts h3,.em-list h3{margin:0 0 7px;font-size:12px;color:var(--muted);font-weight:600}\n.em-acct-list{max-height:150px;overflow:auto}\n.em-acct{display:flex;width:100%;align-items:center;gap:7px;padding:7px 8px;border:0;border-radius:8px;background:transparent;color:var(--text);text-align:left;min-height:36px}\n.em-acct.active{background:var(--bg);font-weight:600}.em-dot{width:7px;height:7px;border-radius:50%;background:#a1a1aa;flex:0 0 auto}.em-dot.on{background:#248a3d}.em-dot.wait{background:#b45309}.em-dot.err{background:#d70015}\n.em-acct .addr{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12.5px}.em-acct .n{font-size:11px;color:var(--muted)}\n.em-list{flex:1;min-height:0;overflow:auto;padding:10px}\n.em-thread{display:block;width:100%;text-align:left;padding:9px 10px;border:1px solid transparent;border-radius:10px;margin:0 0 6px;background:transparent;color:var(--text)}\n.em-thread:hover{background:var(--bg)}.em-thread.active{border-color:var(--text);background:var(--bg)}\n.em-thread .t{display:block;font-weight:600;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}\n.em-thread .from,.em-thread .snip{display:block;color:var(--muted);font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}\n.em-code{display:inline-block;background:#fff3cd;color:#7a5b00;border-radius:999px;padding:1px 8px;font-size:11px;margin-left:5px}\n.em-main{min-width:0;min-height:0;display:flex;flex-direction:column}\n.em-main-head{flex:0 0 auto;padding:11px 14px;border-bottom:1px solid var(--border)}\n.em-main-head h3{margin:0;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}\n.em-body{flex:1;min-height:0;overflow:auto;padding:12px 14px}\n.em-msg{border:1px solid var(--border);border-radius:12px;padding:11px 12px;margin:0 0 10px}\n.em-msg pre{white-space:pre-wrap;word-break:break-word;font:inherit;font-size:14px;margin:8px 0}\n.em-top{display:flex;align-items:center;gap:8px;margin:0 0 10px}.em-top .sub{flex:1}\n.em-back{display:none}\n.em-drawer-wrap{display:none;position:fixed;inset:0;z-index:500;background:rgba(0,0,0,.45)}\n.em-drawer-wrap.open{display:block}\n.em-drawer{position:absolute;right:0;top:0;height:100%;width:min(440px,100vw);background:var(--card);color:var(--text);box-shadow:-16px 0 40px rgba(0,0,0,.25);display:flex;flex-direction:column}\n.em-drawer-head{flex:0 0 auto;display:flex;align-items:flex-start;gap:10px;padding:15px 16px;border-bottom:1px solid var(--border)}\n.em-drawer-head h2{margin:0;font-size:15px}.em-drawer-head .sub{flex:1}\n.em-drawer-body{flex:1;min-height:0;overflow:auto;padding:14px 16px}\n.em-drawer-foot{flex:0 0 auto;border-top:1px solid var(--border);padding:12px 16px}\n.em-checks{display:flex;flex-direction:column;gap:9px;margin:10px 0}\n.em-checks label{display:flex;flex-direction:row;align-items:center;gap:8px;margin:0;color:var(--text)}\n.em-owner,.em-att{display:flex;align-items:center;gap:8px;border:1px solid var(--border);border-radius:10px;padding:9px 10px;margin:7px 0}\n.em-owner span,.em-att span{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}\n\n</style>\n<div class="card"><h2>军团邮箱与验证码</h2>\n<p class="sub">聚合所有已登录 Muse 邮箱 · 自动识别 4~8 位数字验证码（掩码展示）</p>\n<div class="em-top"><span class="sub" id="emStatus">正在拉取全军团邮箱…</span>\n<button id="emRefresh" type="button">刷新邮箱</button>\n<button id="emSettingsBtn" type="button" disabled>邮箱设置与附件</button></div>\n<div class="result hidden" id="emResult"></div>\n<div class="em-shell" id="emShell">\n<aside class="em-side">\n<div class="em-accounts"><h3 id="emReady">邮箱账号</h3><div class="em-acct-list" id="emAccounts"><p class="sub">加载中…</p></div></div>\n<div class="em-list"><h3>邮件列表</h3><div id="emThreads"><p class="sub">加载中…</p></div></div>\n</aside>\n<section class="em-main">\n<div class="em-main-head"><button class="em-back" id="emBack" type="button">← 返回列表</button>\n<h3 id="emSubject">选择邮件</h3><div class="sub" id="emMeta"></div></div>\n<div class="em-body" id="emBody"><p class="sub">正在读取…</p></div>\n</section></div></div>\n<div class="em-drawer-wrap" id="emDrawerWrap"><aside class="em-drawer" role="dialog" aria-label="邮箱设置">\n<div class="em-drawer-head"><div style="flex:1"><h2>邮箱设置</h2><div class="sub">签名、授权地址与附件管理</div></div>\n<button id="emDrawerClose" type="button" aria-label="关闭">✕</button></div>\n<div class="em-drawer-body" id="emDrawerBody"><p class="sub">加载中…</p></div>\n<div class="em-drawer-foot hidden" id="emDrawerFoot"></div>\n</aside></div>\n'

_EMAIL_JS = 'let emMembers=[], emActive=\'\', emThreadId=\'\', emMessages=[], emSeq=0, emThreadSeq=0;\nfunction emShow(ok,text){const el=$(\'#emResult\');el.textContent=text;el.className=\'result \'+(ok?\'ok\':\'bad\');}\nfunction emRow(){return emMembers.find(m=>m.worker_id===emActive)||null;}\nfunction emDot(m){return m.state===\'enabled\'?\'on\':(m.state===\'creatable\'||m.state===\'loading\')?\'wait\':(m.state===\'error\'?\'err\':\'\');}\nfunction emRender(){\n  const ready=emMembers.filter(m=>m.state===\'enabled\').length;\n  $(\'#emReady\').textContent=\'邮箱账号 · \'+ready+\'/\'+emMembers.length+\' 就绪\';\n  $(\'#emAccounts\').innerHTML=emMembers.length?emMembers.map(m=>\n    \'<button type="button" class="em-acct\'+(m.worker_id===emActive?\' active\':\'\')+\'" data-em-acct="\'+esc(m.worker_id)+\'">\'+\n    \'<span class="em-dot \'+emDot(m)+\'"></span><span class="addr" title="\'+esc(m.address||m.label)+\'">\'+esc(m.address||m.label)+\'</span>\'+\n    (m.state===\'creatable\'?\'<span class="n">未开通</span>\':m.state===\'loading\'?\'<span class="n">读取中</span>\':\'\')+\n    \'<span class="n">\'+((m.threads||[]).length)+\'</span></button>\').join(\'\')\n    :\'<p class="sub">暂无成员</p>\';\n  document.querySelectorAll(\'[data-em-acct]\').forEach(b=>b.addEventListener(\'click\',()=>emSelect(b.dataset.emAcct,true)));\n  const m=emRow(), threads=(m&&m.threads)||[];\n  $(\'#emThreads\').innerHTML=!m?\'<p class="sub">选择邮箱账号</p>\':\n    m.state===\'loading\'?\'<p class="sub">正在读取 \'+esc(m.label)+\' 邮箱…</p>\':\n    m.state!==\'enabled\'?\'<p class="sub">\'+esc(m.error||m.state_label||\'邮箱不可用\')+\'</p>\':\n    threads.length?threads.map(t=>\'<button type="button" class="em-thread\'+(t.id===emThreadId?\' active\':\'\')+\'" data-em-thread="\'+esc(t.id)+\'">\'+\n      \'<span class="t">\'+esc(t.subject||\'(无主题)\')+(t.unread?\' · 未读\':\'\')+\'</span>\'+\n      \'<span class="from">\'+esc(t.from||\'\')+\'</span><span class="snip">\'+esc(t.snippet||\'\')+\'</span></button>\').join(\'\')\n    :\'<p class="sub">这个邮箱还没有邮件</p>\';\n  document.querySelectorAll(\'[data-em-thread]\').forEach(b=>b.addEventListener(\'click\',()=>emOpenThread(b.dataset.emThread)));\n  $(\'#emSettingsBtn\').disabled=!m||m.state!==\'enabled\';\n}\nfunction emSelect(wid,detail){\n  emActive=wid; const m=emRow();\n  emThreadId=(m&&m.threads&&m.threads[0]&&m.threads[0].id)||\'\';\n  emMessages=[]; emRender();\n  if(detail) $(\'#emShell\').classList.add(\'detail\');\n  if(m&&m.state===\'enabled\'&&emThreadId) emOpenThread(emThreadId);\n  else emRenderBody();\n}\nfunction emRenderBody(){\n  const m=emRow(), t=m&&(m.threads||[]).find(x=>x.id===emThreadId);\n  $(\'#emSubject\').textContent=t?(t.subject||\'(无主题)\'):(m?m.label:\'选择邮件\');\n  $(\'#emMeta\').textContent=t?((t.from||\'\')+(t.updated_at?\' · \'+fmtLocalTime(t.updated_at):\'\')):(m?(m.address||m.state_label||\'\'):\'\');\n  if(!m){$(\'#emBody\').innerHTML=\'<p class="sub">选择邮箱账号</p>\';return;}\n  if(m.state===\'loading\'){$(\'#emBody\').innerHTML=\'<p class="sub">正在读取邮箱…</p>\';return;}\n  if(m.state===\'creatable\'){\n    $(\'#emBody\').innerHTML=\'<p>\'+esc(m.error||\'该账号可创建 Muse 邮箱\')+\'</p>\'+\n    \'<label>邮箱前缀<input id="emHandle" placeholder="3~32 位小写字母/数字/点/连字符"></label>\'+\n    \'<button class="primary" id="emCreate" type="button">开通邮箱</button>\';\n    $(\'#emCreate\').addEventListener(\'click\',emCreate); return;\n  }\n  if(m.state!==\'enabled\'){$(\'#emBody\').innerHTML=\'<p class="result bad">\'+esc(m.error||m.state_label||\'邮箱不可用\')+\'</p>\';return;}\n  if(!emMessages.length){$(\'#emBody\').innerHTML=\'<p class="sub">选择左侧邮件查看正文</p>\';return;}\n  $(\'#emBody\').innerHTML=emMessages.map(msg=>\'<div class="em-msg"><strong>\'+esc(msg.subject||\'(无主题)\')+\'</strong>\'+\n    (msg.code_masked?\'<span class="em-code">验证码 \'+esc(msg.code_masked)+\'</span>\':\'\')+\n    \'<div class="sub">\'+esc(msg.from||\'\')+\' → \'+esc(msg.to||\'\')+(msg.created_at?\' · \'+esc(fmtLocalTime(msg.created_at)):\'\')+\'</div>\'+\n    \'<pre>\'+esc(msg.body||\'\')+\'</pre>\'+\n    (msg.attachments||[]).map(a=>\'<button type="button" data-em-att="\'+esc(msg.id)+\':\'+a.index+\'">下载附件 \'+esc(a.filename)+\'</button>\').join(\' \')+\n    \'</div>\').join(\'\');\n  document.querySelectorAll(\'[data-em-att]\').forEach(b=>b.addEventListener(\'click\',()=>emDownload(b.dataset.emAtt)));\n}\nasync function emOpenThread(tid){\n  emThreadId=tid; $(\'#emShell\').classList.add(\'detail\'); emRender();\n  const seq=++emThreadSeq, wid=emActive;\n  $(\'#emBody\').innerHTML=\'<p class="sub">读取正文中…</p>\';\n  try{\n    const d=await api(\'/admin/api/email/\'+encodeURIComponent(wid)+\'/threads/\'+encodeURIComponent(tid),{timeout_ms:60000});\n    if(seq!==emThreadSeq||wid!==emActive||tid!==emThreadId)return;\n    if(d.ok===false)throw new Error(d.error||\'读取失败\');\n    emMessages=d.messages||[]; emRenderBody();\n  }catch(e){if(seq===emThreadSeq)$(\'#emBody\').innerHTML=\'<p class="result bad">\'+esc(e.message)+\'</p>\';}\n}\nasync function emLoad(refresh){\n  const seq=++emSeq;\n  $(\'#emStatus\').textContent=\'正在拉取全军团邮箱…\';\n  try{\n    let d=await api(\'/admin/api/email/members\'+(refresh?\'?refresh=1\':\'\'),{timeout_ms:30000});\n    while(true){\n      if(seq!==emSeq)return;\n      emMembers=d.members||[];\n      if(!emMembers.some(m=>m.worker_id===emActive)){\n        const first=emMembers.find(m=>m.state===\'enabled\')||emMembers[0];\n        emActive=first?first.worker_id:\'\';\n        emThreadId=(first&&first.threads&&first.threads[0]&&first.threads[0].id)||\'\';\n        if(first&&first.state===\'enabled\'&&emThreadId)emOpenThread(emThreadId);\n      }else if(!emThreadId){\n        const m=emRow(); emThreadId=(m&&m.threads&&m.threads[0]&&m.threads[0].id)||\'\';\n        if(m&&m.state===\'enabled\'&&emThreadId)emOpenThread(emThreadId);\n      }\n      emRender(); if(!emMessages.length)emRenderBody();\n      $(\'#emStatus\').textContent=d.finished===false?\n        (\'正在读取邮箱 \'+d.done_count+\'/\'+d.total+\'…\'):\n        (\'已就绪 \'+d.ready+\'/\'+d.total);\n      if(d.finished!==false||!d.job_id)break;\n      await new Promise(r=>setTimeout(r,1500));\n      d=await api(\'/admin/api/email/jobs/\'+encodeURIComponent(d.job_id),{timeout_ms:30000});\n    }\n  }catch(e){if(seq===emSeq){$(\'#emStatus\').textContent=\'读取失败\';emShow(false,e.message);}}\n}\nasync function emCreate(){\n  try{\n    const d=await api(\'/admin/api/email/\'+encodeURIComponent(emActive)+\'/mailbox\',\n      {method:\'POST\',timeout_ms:60000,body:JSON.stringify({handle:$(\'#emHandle\').value})});\n    if(d.ok===false)throw new Error(d.error||\'开通失败\');\n    emShow(true,\'邮箱已开通\'); emLoad(true);\n  }catch(e){emShow(false,e.message);}\n}\nasync function emDownload(spec){\n  const p=spec.split(\':\'), mid=p[0], idx=p[1];\n  try{\n    const d=await api(\'/admin/api/email/\'+encodeURIComponent(emActive)+\'/messages/\'+encodeURIComponent(mid)+\'/attachments/\'+idx,{timeout_ms:120000});\n    if(d.ok===false)throw new Error(d.error||\'附件读取失败\');\n    const bin=atob(d.data_base64||\'\'), bytes=new Uint8Array(bin.length);\n    for(let i=0;i<bin.length;i++)bytes[i]=bin.charCodeAt(i);\n    const url=URL.createObjectURL(new Blob([bytes],{type:d.mime_type||\'application/octet-stream\'}));\n    const a=document.createElement(\'a\');a.href=url;a.download=d.filename||\'attachment\';a.click();\n    setTimeout(()=>URL.revokeObjectURL(url),4000);\n  }catch(e){emShow(false,e.message);}\n}\nasync function emOpenSettings(){\n  const m=emRow(); if(!m||m.state!==\'enabled\')return;\n  $(\'#emDrawerWrap\').classList.add(\'open\');\n  $(\'#emDrawerBody\').innerHTML=\'<p class="sub">正在读取邮箱设置…</p>\';\n  $(\'#emDrawerFoot\').className=\'em-drawer-foot hidden\'; $(\'#emDrawerFoot\').innerHTML=\'\';\n  try{\n    const d=await api(\'/admin/api/email/\'+encodeURIComponent(emActive)+\'/settings\',{timeout_ms:60000});\n    if(d.ok===false)throw new Error(d.error||\'设置读取失败\');\n    const s=d.settings||{}, owners=d.owners||[], msg=emMessages[0]||null;\n    $(\'#emDrawerBody\').innerHTML=\n      \'<h3>邮件偏好</h3><div class="em-checks">\'+\n      \'<label><input type="checkbox" id="emIncludeSig"\'+(s.include_signature?\' checked\':\'\')+\'>自动附加签名</label>\'+\n      \'<label><input type="checkbox" id="emBgSync"\'+(s.background_sync?\' checked\':\'\')+\'>后台同步邮件</label></div>\'+\n      \'<label>签名内容<textarea id="emSignature" rows="4" placeholder="留空则不附加签名">\'+esc(s.signature||\'\')+\'</textarea></label>\'+\n      \'<button class="primary" id="emSaveSettings" type="button" style="width:100%">保存邮箱设置</button>\'+\n      \'<h3 style="margin-top:18px">授权邮箱 <span class="sub">\'+owners.length+\' 个</span></h3>\'+\n      (owners.length?owners.map(o=>\'<div class="em-owner"><span>\'+esc(o.address||o.id)+\'</span><button type="button" data-em-owner="\'+esc(o.id)+\'">撤销</button></div>\').join(\'\')\n        :\'<p class="sub">没有额外授权地址</p>\')+\n      \'<h3 style="margin-top:18px">邮件附件</h3>\'+\n      (msg&&(msg.attachments||[]).length?msg.attachments.map(a=>\'<div class="em-att"><span>\'+esc(a.filename)+\'</span><button type="button" data-em-att="\'+esc(msg.id)+\':\'+a.index+\'">下载</button></div>\').join(\'\')\n        :\'<p class="sub">当前邮件没有附件</p>\');\n    $(\'#emSaveSettings\').addEventListener(\'click\',async()=>{\n      try{\n        const r=await api(\'/admin/api/email/\'+encodeURIComponent(emActive)+\'/settings\',\n          {method:\'PATCH\',timeout_ms:60000,body:JSON.stringify({signature:$(\'#emSignature\').value,\n          include_signature:$(\'#emIncludeSig\').checked,background_sync:$(\'#emBgSync\').checked})});\n        if(r.ok===false)throw new Error(r.error||\'保存失败\');\n        emShow(true,\'邮箱设置已保存\');\n      }catch(e){emShow(false,e.message);}\n    });\n    document.querySelectorAll(\'[data-em-owner]\').forEach(b=>b.addEventListener(\'click\',async()=>{\n      if(!confirm(\'撤销该授权地址？\'))return;\n      try{\n        const r=await api(\'/admin/api/email/\'+encodeURIComponent(emActive)+\'/owners/\'+encodeURIComponent(b.dataset.emOwner),{method:\'DELETE\',timeout_ms:60000});\n        if(r.ok===false)throw new Error(r.error||\'撤销失败\');\n        emShow(true,\'已撤销授权\'); emOpenSettings();\n      }catch(e){emShow(false,e.message);}\n    }));\n    document.querySelectorAll(\'#emDrawerBody [data-em-att]\').forEach(b=>b.addEventListener(\'click\',()=>emDownload(b.dataset.emAtt)));\n    if(msg&&msg.id){\n      const foot=$(\'#emDrawerFoot\'); foot.className=\'em-drawer-foot\';\n      foot.innerHTML=\'<div class="sub">当前邮件：\'+esc(msg.subject||msg.id)+\'</div>\'+\n        \'<button id="emDeleteMsg" type="button" style="width:100%;color:var(--red);margin-top:8px">删除这封邮件</button>\';\n      $(\'#emDeleteMsg\').addEventListener(\'click\',async()=>{\n        if(!confirm(\'删除后无法恢复，确认删除？\'))return;\n        try{\n          const r=await api(\'/admin/api/email/\'+encodeURIComponent(emActive)+\'/messages/\'+encodeURIComponent(msg.id),{method:\'DELETE\',timeout_ms:60000});\n          if(r.ok===false)throw new Error(r.error||\'删除失败\');\n          $(\'#emDrawerWrap\').classList.remove(\'open\'); emShow(true,\'邮件已删除\'); emLoad(true);\n        }catch(e){emShow(false,e.message);}\n      });\n    }\n  }catch(e){$(\'#emDrawerBody\').innerHTML=\'<p class="result bad">\'+esc(e.message)+\'</p>\';}\n}\n$(\'#emRefresh\').addEventListener(\'click\',()=>emLoad(true));\n$(\'#emSettingsBtn\').addEventListener(\'click\',emOpenSettings);\n$(\'#emDrawerClose\').addEventListener(\'click\',()=>$(\'#emDrawerWrap\').classList.remove(\'open\'));\n$(\'#emDrawerWrap\').addEventListener(\'click\',e=>{if(e.target.id===\'emDrawerWrap\')e.currentTarget.classList.remove(\'open\');});\n$(\'#emBack\').addEventListener(\'click\',()=>$(\'#emShell\').classList.remove(\'detail\'));\nemLoad(false);\n'


def register_fleet_extras_admin(app, ctx):
    from fastapi import Header, HTTPException
    from fastapi.responses import HTMLResponse
    check = ctx["check_session"]
    get_workers = ctx["get_workers"]
    fetch_cookies = ctx.get("fetch_cookies")
    enabled_flag = ctx.get("enabled_flag")
    render_shell = ctx.get("render_shell")

    def members():
        workers = get_workers() or {}
        out = []
        if isinstance(workers, dict):
            for wid, cfg in workers.items():
                label = (cfg.get("label") if isinstance(cfg, dict)
                         else None) or str(wid)
                out.append((str(wid), str(label)))
        if not any(w == "leader" for w, _ in out):
            out.insert(0, ("leader", "领队"))
        else:
            out.sort(key=lambda x: 0 if x[0] == "leader" else 1)
        return out

    def label_of(wid):
        return dict(members()).get(str(wid), str(wid))

    def session_call(wid, fn):
        """单成员一次协议会话内连调多路由 (参考同款)。

        邮箱 mailbox+threads、settings+owners 必须同会话:
        分开调会逐次排队现取登录态, 全队同步等必超时。
        """
        wid = str(wid)
        if not callable(fetch_cookies):
            raise RuntimeError("协议未接入")
        if callable(enabled_flag) and not enabled_flag(wid):
            raise RuntimeError("协议已关闭")
        import proto_sidecar as ps
        cfg = (get_workers() or {}).get(wid) or {}
        proxy = __import__("global_proxy").effective_proxy(
            cfg if isinstance(cfg, dict) else {})
        with ps.gateway_session(wid, fetch_cookies=fetch_cookies,
                                proxy=proxy, enabled=True) as sess:
            if sess.err is not None:
                raise RuntimeError(sess.err.get("fallback_reason")
                                   or sess.err.get("status")
                                   or "协议连接失败")
            try:
                return fn(sess.gw)
            except Exception as e:  # noqa: BLE001
                sess.invalidate()
                raise RuntimeError(ps.sanitize(
                    f"{type(e).__name__}: {e}", sess.secrets)) from e

    def call(wid, route, body=None, path_params=None, timeout=30):
        return session_call(wid, lambda gw: gw.call_json(
            route, body=body, path_params=path_params, timeout=timeout))

    def call_many(fn, wids):
        out = {}
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(12, max(len(wids), 1))) as pool:
            futs = {pool.submit(fn, wid): wid for wid in wids}
            for fut in concurrent.futures.as_completed(futs):
                wid = futs[fut]
                try:
                    out[wid] = (True, fut.result())
                except Exception as e:  # noqa: BLE001
                    out[wid] = (False, str(e))
        return out

    # ---------- 记忆维护 ----------
    @app.post("/admin/api/memory/maintain")
    def memory_maintain(body: dict,
                        authorization: str | None = Header(default=None)):
        check(authorization)
        action = str((body or {}).get("action") or "")
        wid = str((body or {}).get("worker_id") or "")
        if action not in ("reindex", "consolidate"):
            raise HTTPException(status_code=400,
                                detail="action 须为 reindex/consolidate")
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        try:
            raw = call(wid, f"memory.{action}", body={},
                       timeout=60 if action == "consolidate" else 40)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "worker_id": wid,
                    "label": label_of(wid), "action": action,
                    "error": str(e)}
        return {"ok": True, "worker_id": wid, "label": label_of(wid),
                "action": action,
                "result": raw if isinstance(raw, dict) else {"ok": True}}

    # ---------- 素材库: 协议聚合各成员工作区文件 ----------
    # 落盘缓存先显 + 后台单飞刷新 (2026-12-17 owner: 素材库慢/
    # 读取失败没缓存)。旧版仅内存 300 秒, 冷启全队同步等
    # fs.library 必慢/504, 且失败空结果还被缓存毒化 5 分钟。
    # 现: 接口永远秒回落盘旧值, 过期/无缓存后台刷新, 失败保留
    # 旧值 + 60 秒退避; 票据 URL 每次现签不落盘。全队/新增同口径。
    _mat_cache = {}   # wid -> {rows,fetched_at,attempt_at,error}
    _mat_lock = threading.Lock()
    _mat_write_lock = threading.Lock()
    _mat_refreshing = set()
    _mat_cache_file = os.environ.get(
        "MUSEHUB_MATERIALS_CACHE_FILE", "/svcdata/materials-cache.json")
    try:
        with open(_mat_cache_file, encoding="utf-8") as _f:
            _loaded = json.load(_f)
        if isinstance(_loaded, dict):
            _mat_cache = {str(k): v for k, v in _loaded.items()
                          if isinstance(v, dict)
                          and isinstance(v.get("rows"), list)}
    except (OSError, ValueError):
        pass

    def _mat_save_cache():
        try:
            _atomic_write_json_cache(
                _mat_cache_file, _mat_cache, _mat_lock,
                _mat_write_lock)
        except OSError:
            log.warning("materials cache save failed",
                        exc_info=True)

    def _mat_secret():
        path = os.environ.get(
            "MUSEHUB_MATERIALS_TICKET_SECRET_FILE",
            "/svcdata/materials-ticket-secret.txt")
        try:
            with open(path, encoding="utf-8") as f:
                value = f.read().strip()
            if value:
                return value
        except OSError:
            pass
        value = secrets.token_hex(32)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(value)
            os.chmod(path, 0o600)
        except OSError:
            pass
        return value

    def _mat_ticket(wid, path):
        exp = int(time.time()) + 3600
        sig = hmac.new(_mat_secret().encode(),
                       f"{wid}\n{path}\n{exp}".encode(),
                       hashlib.sha256).hexdigest()[:32]
        return f"{exp}.{sig}"

    def _mat_url(wid, path, download=False):
        from urllib.parse import quote
        return ("/admin/api/materials/file?wid=" + quote(wid) +
                "&path=" + quote(path) +
                ("&download=1" if download else "") +
                "&ticket=" + _mat_ticket(wid, path))

    def _material_row(wid, label, name, path, size, modified,
                      raw_kind="", preview=""):
        kind, kind_label = _classify(raw_kind, name)
        rel = str(path or "").lstrip("/")
        return {"id": f"{wid}:{rel}", "filename": name,
                "name": name, "path": rel, "rel_path": rel,
                "size": int(size or 0), "kind": kind,
                "kind_label": kind_label,
                "worker_id": wid, "worker_label": label,
                "mtime": (modified / 1000 if isinstance(
                    modified, (int, float)) and modified > 1e11
                    else modified),
                "mtime_iso": None, "source": "protocol",
                "source_label": (
                    "工作区产出" if "your_files" in rel else
                    "对话上传素材" if "media_library" in rel else
                    "工作区文件"),
                "thumb_url": _mat_url(wid, rel).replace(
                    "/materials/file?", "/materials/thumb?"),
                "stream_url": _mat_url(wid, rel),
                "download_url": _mat_url(wid, rel, download=True)}

    def _fetch_member_materials(wid, label):
        """真读一成员素材; 失败抛错, 不拿空结果毒化缓存。"""
        rows, seen = [], set()
        media = _dict(call(wid, "fs.library",
                           body={"preset": "media", "limit": 200},
                           timeout=30))
        for e in media.get("entries") or []:
            if not isinstance(e, dict):
                continue
            m = e.get("media") if isinstance(e.get("media"), dict) else {}
            variants = m.get("variants") if isinstance(
                m.get("variants"), dict) else {}
            row = _material_row(
                wid, label, str(e.get("name") or ""),
                e.get("path"), e.get("size"), e.get("modified_ms"),
                m.get("kind"), str(variants.get("original") or ""))
            if row["path"] not in seen:
                seen.add(row["path"]); rows.append(row)
        rows = [r for r in rows if r["kind"] in
                ("image", "video", "document", "web")]
        rows.sort(key=lambda r: str(r.get("mtime") or ""),
                  reverse=True)
        rows = rows[:80]
        for r in rows:  # 票据 URL 现签, 不落盘
            r.pop("thumb_url", None); r.pop("stream_url", None)
            r.pop("download_url", None)
        return rows

    def _refresh_materials(wid, label):
        with _mat_lock:
            if wid in _mat_refreshing:
                return
            _mat_refreshing.add(wid)
        def run():
            try:
                rows = _fetch_member_materials(wid, label)
                with _mat_lock:
                    _mat_cache[wid] = {
                        "rows": rows, "fetched_at": time.time(),
                        "attempt_at": time.time(), "error": None}
            except Exception as e:  # noqa: BLE001 失败保留旧值
                with _mat_lock:
                    entry = _mat_cache.setdefault(
                        wid, {"rows": [], "fetched_at": 0})
                    entry["attempt_at"] = time.time()
                    entry["error"] = str(e)[:200]
            finally:
                _mat_save_cache()
                with _mat_lock:
                    _mat_refreshing.discard(wid)
        threading.Thread(target=run, daemon=True,
                         name=f"materials-{wid}").start()

    def _member_materials(wid, label, force=False):
        """秒回 (rows, refreshing, error): 落盘旧值先显。"""
        now = time.time()
        with _mat_lock:
            entry = _mat_cache.get(wid) or {}
            rows = entry.get("rows") or []
            fetched = float(entry.get("fetched_at") or 0)
            attempt = float(entry.get("attempt_at") or 0)
            error = entry.get("error")
            refreshing = wid in _mat_refreshing
        stale = now - fetched > 300
        if (force or stale) and not refreshing and (
                force or now - attempt > 60):
            _refresh_materials(wid, label)
            refreshing = True
        out = []
        for r in rows:
            row = dict(r)
            row["worker_label"] = label
            row["thumb_url"] = _mat_url(
                wid, row["path"]).replace(
                    "/materials/file?", "/materials/thumb?")
            row["stream_url"] = _mat_url(wid, row["path"])
            row["download_url"] = _mat_url(
                wid, row["path"], download=True)
            out.append(row)
        return out, refreshing, (error if not rows else None)

    @app.get("/admin/api/materials")
    def materials_list(workers: str = "", q: str = "",
                       kind: str = "", refresh: int = 0,
                       authorization: str | None = Header(default=None)):
        check(authorization)
        wanted = [w.strip() for w in workers.split(",") if w.strip()]
        all_members = members()
        if wanted:
            all_members = [(w, l) for w, l in all_members
                           if w in wanted]
        items, failed, counts, refreshing = [], [], {}, []
        for wid, label in all_members:
            rows, busy, error = _member_materials(
                wid, label, force=bool(refresh))
            counts[wid] = len(rows); items.extend(rows)
            if busy:
                refreshing.append(wid)
            if error and not busy:
                failed.append({"worker_id": wid, "label": label,
                               "error": "读取失败，稍后重试"})
        if q:
            needle = q.strip().lower()
            items = [r for r in items if needle in
                     (r["filename"] + " " + r["worker_label"] +
                      " " + r["path"]).lower()]
        if kind == "doc":
            items = [r for r in items if r["kind"] in
                     ("document", "web", "other")]
        elif kind:
            items = [r for r in items if r["kind"] == kind]
        items.sort(key=lambda r: str(r.get("mtime") or ""),
                   reverse=True)
        return {"ok": True, "items": items, "total": len(items),
                "counts": counts, "failed": failed,
                "refreshing": refreshing,
                "members": [{"worker_id": w, "label": l}
                            for w, l in members()]}

    @app.post("/admin/api/materials/delete")
    def materials_delete(body: dict,
                         authorization: str | None = Header(default=None)):
        """素材库删除 (成员工作区文件): 协议 fs.delete, 不递归。

        前端已二次确认; 服务端只认 workspace/ 下无 .. 的相对
        路径, 删后清素材缓存行与缩略图缓存, 列表不再出现。
        """
        check(authorization)
        body = body or {}
        wid = str(body.get("worker_id") or "")
        rel = str(body.get("path") or "").strip().replace("\\", "/")
        rel = rel.lstrip("/")
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        if (not rel.startswith("workspace/") or rel.endswith("/")
                or ".." in rel.split("/")):
            raise HTTPException(status_code=400, detail="path 不合法")
        try:
            call(wid, "fs.delete",
                 body={"path": rel, "recursive": False}, timeout=40)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        with _mat_lock:
            entry = _mat_cache.get(wid)
            if entry and isinstance(entry.get("rows"), list):
                entry["rows"] = [r for r in entry["rows"]
                                  if r.get("path") != rel]
        _mat_save_cache()
        try:
            os.remove(_thumb_cache_path(wid, rel))
        except OSError:
            pass
        return {"ok": True, "worker_id": wid, "path": rel,
                "removed": True}

    _thumb_refreshing = set()
    _thumb_lock = threading.Lock()

    def _thumb_cache_path(wid, rel):
        digest = hashlib.sha256(
            f"{wid}\n{rel}".encode()).hexdigest()
        base = os.environ.get(
            "MUSEHUB_MATERIALS_THUMB_CACHE",
            "/svcdata/materials-thumbs")
        return os.path.join(base, digest + ".bin")

    def _thumb_mime(data, rel):
        return ("image/webp" if data[:4] == b"RIFF"
                and data[8:12] == b"WEBP" else
                "image/jpeg" if data.startswith(b"\xff\xd8\xff")
                else "image/png" if data.startswith(b"\x89PNG")
                else mimetypes.guess_type(rel)[0] or "image/webp")

    def _thumb_fetch(wid, rel):
        import proto_sidecar as ps
        cfg = (get_workers() or {}).get(wid) or {}
        proxy = __import__("global_proxy").effective_proxy(
            cfg if isinstance(cfg, dict) else {})
        data = None
        with ps.gateway_session(wid, fetch_cookies=fetch_cookies,
                                proxy=proxy, enabled=True) as sess:
            if sess.err is None:
                for route in ("fs.thumbnail", "fs.raw"):
                    try:
                        data = sess.gw.request(
                            route, path_params={"*path": rel},
                            timeout=30)
                        if data:
                            break
                    except Exception:  # noqa: BLE001
                        data = None
        if not data:
            return None
        data = bytes(data)
        # 面板/素材缩略图落盘 (owner 2026-12-17 等加载):
        # 旧版每次协议现取, 票据每小时变浏览器缓存也失效。
        path = _thumb_cache_path(wid, rel)
        tmp = None
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = (f"{path}.{os.getpid()}."
                   f"{threading.get_ident()}."
                   f"{uuid.uuid4().hex}.part")
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            log.warning("materials thumb cache save failed",
                        exc_info=True)
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return data

    def _thumb_refresh_bg(wid, rel):
        key = (wid, rel)
        with _thumb_lock:
            if key in _thumb_refreshing:
                return
            _thumb_refreshing.add(key)
        def run():
            try:
                _thumb_fetch(wid, rel)
            except Exception:  # noqa: BLE001 保留旧缩略图
                pass
            finally:
                with _thumb_lock:
                    _thumb_refreshing.discard(key)
        threading.Thread(target=run, daemon=True,
                         name=f"thumb-{wid}").start()

    @app.get("/admin/api/materials/thumb")
    def materials_thumb(wid: str, path: str, ticket: str = ""):
        """缩略图落盘秒显: 缓存先回, 过期后台刷新。"""
        from fastapi.responses import Response
        rel = str(path or "").lstrip("/")
        if ".." in rel.split("/") or not rel:
            raise HTTPException(status_code=400, detail="bad path")
        try:
            exp_s, sig = ticket.split(".", 1); exp = int(exp_s)
        except Exception:
            raise HTTPException(status_code=401, detail="bad ticket")
        expect = hmac.new(_mat_secret().encode(),
                          f"{wid}\n{rel}\n{exp}".encode(),
                          hashlib.sha256).hexdigest()[:32]
        if exp < time.time() or not hmac.compare_digest(sig, expect):
            raise HTTPException(status_code=401, detail="ticket expired")
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        cache_path = _thumb_cache_path(wid, rel)
        data = None
        cache_state = "miss"
        try:
            st = os.stat(cache_path)
            with open(cache_path, "rb") as f:
                data = f.read()
            if data:
                cache_state = "hit"
                if time.time() - st.st_mtime > 7 * 86400:
                    cache_state = "stale"
                    _thumb_refresh_bg(wid, rel)
        except OSError:
            data = None
        if not data:
            data = _thumb_fetch(wid, rel)
        if not data:
            raise HTTPException(status_code=404, detail="缩略图不存在")
        return Response(
            content=data, media_type=_thumb_mime(data, rel),
            headers={"Cache-Control":
                     "private, max-age=604800, immutable",
                     "X-Thumb-Cache": cache_state,
                     "X-Content-Type-Options": "nosniff"})

    @app.get("/admin/api/materials/file")
    def materials_file(wid: str, path: str, ticket: str = "",
                       download: int = 0):
        from fastapi.responses import Response
        rel = str(path or "").lstrip("/")
        if ".." in rel.split("/") or rel.startswith("/") or not rel:
            raise HTTPException(status_code=400, detail="bad path")
        try:
            exp_s, sig = ticket.split(".", 1)
            exp = int(exp_s)
        except Exception:
            raise HTTPException(status_code=401, detail="bad ticket")
        expect = hmac.new(_mat_secret().encode(),
                          f"{wid}\n{rel}\n{exp}".encode(),
                          hashlib.sha256).hexdigest()[:32]
        if exp < time.time() or not hmac.compare_digest(sig, expect):
            raise HTTPException(status_code=401,
                                detail="ticket expired")
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        # 经协议 fs.raw 取字节 (成员工作区文件, 不落 服务器)
        import proto_sidecar as ps
        cfg = (get_workers() or {}).get(wid) or {}
        proxy = __import__("global_proxy").effective_proxy(
            cfg if isinstance(cfg, dict) else {})
        with ps.gateway_session(wid, fetch_cookies=fetch_cookies,
                                proxy=proxy, enabled=True) as sess:
            if sess.err is not None:
                raise HTTPException(status_code=502,
                                    detail="协议连接失败")
            try:
                data = sess.gw.download_file(rel, timeout=120)
            except Exception as e:  # noqa: BLE001
                sess.invalidate()
                raise HTTPException(
                    status_code=502,
                    detail=ps.sanitize(f"{type(e).__name__}: {e}",
                                       sess.secrets)) from e
        name = rel.rsplit("/", 1)[-1]
        mime = mimetypes.guess_type(name)[0] or \
            "application/octet-stream"
        disp = "attachment" if download else "inline"
        return Response(content=data, media_type=mime, headers={
            "Content-Disposition":
                f"{disp}; filename*=UTF-8''"
                + __import__("urllib.parse", fromlist=["quote"])
                .quote(name),
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff"})


    # ---------- 私聊文件面板: 主旁聊附件 + 工作区真实文件 ----------
    # 工作区聚合要串行拉 4 个协议源分页, 冷启同步等必撞网关
    # 504 (2026-12-17 领队实测)。改落盘缓存先显 + 后台单飞
    # 刷新, 接口永远秒回; 全队/新增成员同口径 (按 worker_id)。
    _panel_ws_cache = {}   # wid -> {rows,error,fetched_at,attempt_at}
    _panel_ws_lock = threading.Lock()
    _panel_write_lock = threading.Lock()
    _panel_refreshing = set()
    _panel_conv_cache = {}  # wid -> (sig, rows)
    _panel_cache_file = os.environ.get(
        "MUSEHUB_PANEL_FILES_CACHE_FILE",
        "/svcdata/panel-files-cache.json")
    try:
        with open(_panel_cache_file, encoding="utf-8") as _f:
            _loaded = json.load(_f)
        if isinstance(_loaded, dict):
            _panel_ws_cache = {
                str(k): v for k, v in _loaded.items()
                if isinstance(v, dict)
                and isinstance(v.get("rows"), list)}
    except (OSError, ValueError):
        pass

    def _panel_save_cache():
        try:
            _atomic_write_json_cache(
                _panel_cache_file, _panel_ws_cache,
                _panel_ws_lock, _panel_write_lock)
        except OSError:
            log.warning("panel files cache save failed",
                        exc_info=True)

    def _row_ts(at):
        if isinstance(at, (int, float)):
            return float(at)
        try:
            from datetime import datetime
            return datetime.fromisoformat(
                str(at).replace("Z", "+00:00")).timestamp()
        except Exception:  # noqa: BLE001
            return 0.0

    def _panel_kind(name):
        kind, _label = _classify("", name)
        return kind

    def _panel_row(wid, label, name, path, size, at, source,
                   source_label, session_id=None, seq=None,
                   sender=None):
        rel = str(path or "").lstrip("/")
        kind = _panel_kind(name)
        row = {"id": f"{wid}:{source}:{rel or name}:{seq or ''}",
               "name": name, "filename": name, "path": rel,
               "rel_path": rel, "size": int(size or 0),
               "kind": kind, "at": at, "mtime": at,
               "ts": _row_ts(at),
               "source": source, "source_label": source_label,
               "worker_id": wid, "worker_label": label,
               "session_id": session_id, "seq": seq,
               "sender": sender}
        if rel.startswith("workspace/"):
            row["stream_url"] = _mat_url(wid, rel)
            row["download_url"] = _mat_url(wid, rel, download=True)
            row["thumb_url"] = row["stream_url"].replace(
                "/materials/file?", "/materials/thumb?")
        return row

    def _conversation_files(wid, label):
        """主会话+全部旁聊历史缓存附件 (不止当前已加载 50 条)。"""
        import glob as _glob
        hist_dir = os.environ.get(
            "MUSEHUB_PROTO_HISTORY_DIR", "/svcdata/proto-history")
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(wid))
        titles = {}
        try:
            with open("/svcdata/side-chats-cache.json",
                      encoding="utf-8") as f:
                side = json.load(f)
            result = ((side.get(str(wid)) or {}).get("result")
                      or {})
            for chat in result.get("side_chats") or []:
                if chat.get("session_id"):
                    titles[str(chat["session_id"])] = str(
                        chat.get("title") or "旁聊")
        except Exception:  # noqa: BLE001
            pass
        paths = [os.path.join(hist_dir, safe + ".json")]
        paths += sorted(_glob.glob(os.path.join(
            hist_dir, safe + "--side-*.json")))
        # 历史文件没变就不重解析 (领队主旁聊数千条, 每请求
        # 全解析是面板慢的另一半); mtime/size 变了自动失效。
        sig_parts = [label]
        for _p in paths + ["/svcdata/side-chats-cache.json"]:
            try:
                _st = os.stat(_p)
                sig_parts.append((_p, _st.st_mtime_ns, _st.st_size))
            except OSError:
                sig_parts.append((_p, 0, 0))
        sig = tuple(sig_parts)
        with _panel_ws_lock:
            hit = _panel_conv_cache.get(wid)
            if hit and hit[0] == sig:
                return hit[1]
        rows, seen = [], set()
        marker_re = re.compile(
            r"(?:sandbox://)?(workspace/[\w\-.\u4e00-\u9fff/]+"
            r"\.(?:png|jpe?g|gif|webp|bmp|svg|mp4|mov|webm|mkv|"
            r"mp3|wav|m4a|pdf|zip|md|txt))", re.I)
        for path in paths:
            try:
                with open(path, encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:  # noqa: BLE001
                continue
            sid = payload.get("session_id") or None
            source_label = ("主会话" if not sid else
                            "旁聊：" + titles.get(str(sid), "旁聊"))
            for msg in payload.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                text = str(msg.get("text") or "")
                markers = marker_re.findall(text)
                found = []
                for att in msg.get("attachments") or []:
                    if not isinstance(att, dict):
                        continue
                    name = str(att.get("name")
                               or att.get("stored_name") or "")
                    stored = str(att.get("stored_name") or "")
                    rel = str(att.get("rel_path") or stored or "")
                    # 正文标记是唯一身份; 同消息无路径附件是
                    # 通用副本, 留着会把一张图数成两条。
                    if markers and not rel.startswith("workspace/"):
                        continue
                    if rel and not rel.startswith("workspace/") \
                            and "/" in rel:
                        rel = "workspace/" + rel.lstrip("/")
                    found.append((name or rel.rsplit("/", 1)[-1],
                                  rel, att.get("size")))
                if msg.get("file") and not markers:
                    name = str(msg["file"]).rsplit("/", 1)[-1]
                    found.append((name, "", None))
                for rel in markers:
                    found.append((rel.rsplit("/", 1)[-1], rel, None))
                for name, rel, size in found:
                    if not name:
                        continue
                    key = (str(sid or ""), msg.get("seq"),
                           (rel or name).lower())
                    if key in seen:
                        continue
                    seen.add(key)
                    rows.append(_panel_row(
                        wid, label, name, rel, size, msg.get("at"),
                        "conversation", source_label,
                        session_id=sid, seq=msg.get("seq"),
                        sender=("老板" if msg.get("kind") == "owner"
                                else label)))
        with _panel_ws_lock:
            _panel_conv_cache[wid] = (sig, rows)
        return rows

    def _workspace_files_fetch(wid, label):
        """真聚合 (后台线程跑, 不进请求路径)。"""
        rows, seen, errors = [], set(), []

        def add_entries(entries, source_label):
            for e in entries or []:
                if not isinstance(e, dict):
                    continue
                rel = str(e.get("path")
                          or e.get("sandbox_path") or "").lstrip("/")
                name = str(e.get("name")
                           or rel.rsplit("/", 1)[-1])
                if not name or name.startswith(".") or not rel:
                    continue
                if ".." in rel.split("/"):
                    continue
                if not rel.startswith("workspace/"):
                    rel = "workspace/" + rel
                if rel in seen:
                    continue
                seen.add(rel)
                media = e.get("media") if isinstance(
                    e.get("media"), dict) else {}
                modified = (e.get("modified_ms")
                            or e.get("modified_at")
                            or e.get("mtime"))
                if isinstance(modified, (int, float)) \
                        and modified > 1e11:
                    modified = modified / 1000
                rows.append(_panel_row(
                    wid, label, name, rel, e.get("size"), modified,
                    "workspace", source_label))

        # 参考 fs.library 三 preset + your_files 真实产出目录;
        # offset 分页拉满 (每源上限 1000, 防失控)。
        for preset in ("media", "artifacts", "recents"):
            try:
                offset = 0
                while offset < 1000:
                    raw = _dict(call(
                        wid, "fs.library",
                        body={"preset": preset, "limit": 200,
                              "offset": offset}, timeout=30))
                    entries = (raw.get("entries")
                               or raw.get("files")
                               or raw.get("items") or [])
                    add_entries(entries, "工作区文件")
                    if len(entries) < 200:
                        break
                    offset += len(entries)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{preset}: {e}")
        try:
            offset = 0
            while offset < 1000:
                raw = _dict(call(
                    wid, "fs.search",
                    body={"path": "workspace/your_files",
                          "limit": 200, "offset": offset},
                    timeout=30))
                entries = (raw.get("entries") or raw.get("files")
                           or raw.get("items") or [])
                add_entries(entries, "工作区产出")
                if len(entries) < 200:
                    break
                offset += len(entries)
        except Exception as e:  # noqa: BLE001
            errors.append(f"your_files: {e}")
        error = "; ".join(errors) if errors and not rows else None
        with _panel_ws_lock:
            old = _panel_ws_cache.get(wid) or {}
            if rows:
                _panel_ws_cache[wid] = {
                    "rows": rows, "error": None,
                    "fetched_at": time.time(),
                    "attempt_at": time.time()}
            elif old.get("rows"):
                # 刷新失败保留上次结果, 60 秒内不重试防打爆
                old["attempt_at"] = time.time()
                _panel_ws_cache[wid] = old
            else:
                _panel_ws_cache[wid] = {
                    "rows": [], "error": error or "工作区读取失败",
                    "fetched_at": 0,
                    "attempt_at": time.time()}
        _panel_save_cache()
        with _panel_ws_lock:
            _panel_refreshing.discard(wid)

    def _workspace_files(wid, label, refresh=False):
        """缓存先显: 缺失/过期/强制刷新只触发后台单飞, 秒回。"""
        now = time.time()
        with _panel_ws_lock:
            hit = _panel_ws_cache.get(wid) or {}
            rows = hit.get("rows") or []
            error = hit.get("error")
            fetched_at = float(hit.get("fetched_at") or 0)
            attempt_at = float(hit.get("attempt_at") or 0)
            refreshing = wid in _panel_refreshing
            stale = now - fetched_at >= 300
            backoff = bool(error or not rows) and \
                now - attempt_at < 60 and attempt_at > 0
            if (refresh or stale) and not refreshing \
                    and not (backoff and not refresh):
                _panel_refreshing.add(wid)
                refreshing = True

                def _run():
                    try:
                        _workspace_files_fetch(wid, label)
                    except Exception:  # noqa: BLE001
                        log.warning("panel files refresh failed %s",
                                    wid, exc_info=True)
                        with _panel_ws_lock:
                            cur = _panel_ws_cache.get(wid) or {}
                            cur["attempt_at"] = time.time()
                            if not cur.get("rows"):
                                cur.setdefault(
                                    "error", "工作区读取失败")
                            _panel_ws_cache[wid] = cur
                        _panel_save_cache()
                        with _panel_ws_lock:
                            _panel_refreshing.discard(wid)
                threading.Thread(target=_run, daemon=True,
                                 name=f"panel-files-{wid}").start()
        return rows, error, refreshing, fetched_at

    @app.get("/admin/api/panel-files")
    def panel_files(worker_id: str = "", page: int = 1,
                    page_size: int = 30, kind: str = "",
                    source: str = "", q: str = "",
                    refresh: int = 0,
                    authorization: str | None = Header(default=None)):
        check(authorization)
        labels = dict(members())
        wid = str(worker_id or "")
        if wid not in labels:
            raise HTTPException(status_code=404,
                                detail="成员不存在")
        label = labels[wid]
        conv = _conversation_files(wid, label)
        workspace, ws_error, refreshing, ws_fetched = \
            _workspace_files(wid, label, refresh=bool(refresh))
        # 同一工作区路径对话+工作区都有: 合并来源, 不重复计数
        by_path = {}
        merged = []
        for row in workspace + conv:
            path = row.get("path") or ""
            key = path or ("name:" + row["name"].lower()
                           + ":" + str(row["size"]))
            if key in by_path:
                idx, old = by_path[key]
                if path and row["source"] == "conversation" and \
                        old["source"] == "workspace":
                    keep = dict(row)
                    keep["size"] = row["size"] or old["size"]
                    keep["source_label"] = (
                        row["source_label"] + " · 工作区")
                    merged[idx] = keep
                    by_path[key] = (idx, keep)
                continue
            by_path[key] = (len(merged), row)
            merged.append(row)
        counts = {"all": len(merged),
                  "conversation": sum(
                      1 for r in merged
                      if r["source"] == "conversation"),
                  "workspace": sum(
                      1 for r in merged
                      if r["source"] == "workspace"),
                  "image": sum(1 for r in merged
                               if r["kind"] == "image"),
                  "media": sum(1 for r in merged
                               if r["kind"] in ("video", "audio")),
                  "file": sum(1 for r in merged
                              if r["kind"] not in
                              ("image", "video", "audio"))}
        items = merged
        if source in ("conversation", "workspace"):
            items = [r for r in items if r["source"] == source]
        if kind == "image":
            items = [r for r in items if r["kind"] == "image"]
        elif kind == "media":
            items = [r for r in items
                     if r["kind"] in ("video", "audio")]
        elif kind == "file":
            items = [r for r in items if r["kind"] not in
                     ("image", "video", "audio")]
        if q.strip():
            needle = q.strip().lower()
            items = [r for r in items if needle in (
                r["name"] + " " + r["path"] + " "
                + r["source_label"]).lower()]
        items.sort(key=lambda r: r.get("ts")
                   if isinstance(r.get("ts"), (int, float))
                   else _row_ts(r.get("at")), reverse=True)
        total = len(items)
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 30), 100))
        start = (page - 1) * page_size
        return {"ok": True, "worker_id": wid, "label": label,
                "items": items[start:start + page_size],
                "total": total, "page": page,
                "page_size": page_size,
                "has_more": start + page_size < total,
                "counts": counts, "workspace_error": ws_error,
                "refreshing": refreshing,
                "workspace_fetched_at": ws_fetched or None}

    # ---------- 原生产物: 缓存先显 + 后台逐人流式刷新 ----------
    # 同步等全队会撞 反向代理 网关超时整页 504; 改后台 job+轮询,
    # 并发限 4, 单人 45 秒降级只标该成员, 缓存落盘重启先显。
    # RLock: 保存常在锁内调用, 原子写 snapshot 需重入取深拷贝
    _art_lock = threading.RLock()
    _art_write_lock = threading.Lock()
    _art_cache = {}   # wid -> {items, fetched_at}
    _art_jobs = {}
    _art_cache_file = os.environ.get(
        "MUSEHUB_ARTIFACTS_CACHE_FILE", "/svcdata/artifacts-cache.json")
    try:
        with open(_art_cache_file, encoding="utf-8") as _f:
            _loaded = json.load(_f)
        if isinstance(_loaded, dict):
            _art_cache = {str(k): v for k, v in _loaded.items()
                          if isinstance(v, dict)}
    except (OSError, ValueError):
        pass

    def _art_save_cache():
        try:
            _atomic_write_json_cache(
                _art_cache_file, _art_cache, _art_lock,
                _art_write_lock)
        except OSError:
            log.warning("artifacts cache save failed", exc_info=True)

    def _art_snapshot(all_members):
        items, counts, fetched = [], {}, {}
        with _art_lock:
            cache = copy.deepcopy(_art_cache)
        for wid, _label in all_members:
            row = cache.get(wid) or {}
            rows = row.get("items") or []
            counts[wid] = len(rows)
            fetched[wid] = row.get("fetched_at")
            items.extend(rows)
        items.sort(key=lambda x: (not x.get("pinned"),
                                  str(x.get("updated_at") or "")))
        return items, counts, fetched

    def _art_start_job(all_members, force=False):
        """单飞启动后台刷新; 已有在跑 job 直接复用。"""
        wids = [w for w, _ in all_members]
        labels = dict(all_members)
        with _art_lock:
            for job in _art_jobs.values():
                if not job["finished"] and set(wids) <= set(
                        job["workers"]):
                    return job["id"]
            now = time.monotonic()
            for old in [k for k, v in _art_jobs.items()
                        if v["finished"]
                        and now - v["started_mono"] > 600]:
                _art_jobs.pop(old, None)
            job_id = uuid.uuid4().hex[:16]
            job = {"id": job_id, "workers": wids, "labels": labels,
                   "done": {}, "finished": False,
                   "started_mono": now, "elapsed_s": 0.0}
            _art_jobs[job_id] = job

        def run_one(wid):
            started = time.monotonic()
            try:
                raw = call(wid, "artifacts.list", timeout=45)
                rows = [_artifact(item, wid, labels[wid])
                        for item in _lst(raw, "artifacts", "items")
                        if isinstance(item, dict)]
                with _art_lock:
                    _art_cache[wid] = {"items": rows,
                                       "fetched_at": time.time()}
                    _art_save_cache()
                result = {"status": "done", "count": len(rows),
                          "error": None}
            except Exception:  # noqa: BLE001 - 单人降级, 不露原始错误
                log.warning("artifacts refresh failed worker=%s", wid)
                result = {"status": "error", "count": None,
                          "error": "读取超时或失败，已保留上次结果，稍后重试"}
            result["elapsed_s"] = round(
                time.monotonic() - started, 2)
            with _art_lock:
                job["done"][wid] = result

        def run_job():
            try:
                # 并发限流 4: 避免 12 人同时取登录态挤爆串行锁
                with concurrent.futures.ThreadPoolExecutor(
                        max_workers=4) as pool:
                    list(pool.map(run_one, wids))
            finally:
                with _art_lock:
                    job["finished"] = True
                    job["elapsed_s"] = round(
                        time.monotonic() - job["started_mono"], 2)

        threading.Thread(target=run_job, daemon=True,
                         name=f"artifacts-job-{job_id}").start()
        return job_id

    @app.get("/admin/api/artifacts")
    def artifacts_list(workers: str = "", refresh: int = 0,
                       authorization: str | None = Header(default=None)):
        check(authorization)
        wanted = [w.strip() for w in workers.split(",") if w.strip()]
        all_members = members()
        if wanted:
            all_members = [(w, l) for w, l in all_members
                           if w in wanted]
        items, counts, fetched = _art_snapshot(all_members)
        stale = bool(refresh) or any(
            not fetched.get(w)
            or time.time() - float(fetched[w]) > 300
            for w, _ in all_members)
        job_id = _art_start_job(all_members) if stale else None
        return {"ok": True, "items": items, "failed": [],
                "count": len(items), "counts": counts,
                "cached": bool(items), "stale": stale,
                "job_id": job_id,
                "members": [{"worker_id": w, "label": l}
                            for w, l in members()]}

    @app.get("/admin/api/artifacts/jobs/{job_id}")
    def artifacts_job(job_id: str,
                      authorization: str | None = Header(default=None)):
        check(authorization)
        with _art_lock:
            job = _art_jobs.get(job_id)
            if job is None:
                raise HTTPException(status_code=404,
                                    detail="刷新 job 已过期，请重新刷新")
            done = copy.deepcopy(job["done"])
            finished = job["finished"]
            workers_list = list(job["workers"])
            labels = dict(job["labels"])
            elapsed = round(time.monotonic()
                            - job["started_mono"], 2)
        all_members = [(w, labels[w]) for w in workers_list]
        items, counts, _fetched = _art_snapshot(all_members)
        failed = [{"worker_id": w, "label": labels[w],
                   "error": done[w]["error"]}
                  for w in workers_list
                  if done.get(w, {}).get("status") == "error"]
        return {"ok": True, "job_id": job_id, "finished": finished,
                "done": done, "done_count": len(done),
                "total": len(workers_list), "failed": failed,
                "items": items, "count": len(items),
                "counts": counts, "elapsed_s": elapsed,
                "members": [{"worker_id": w, "label": l}
                            for w, l in members()]}

    @app.post("/admin/api/artifacts/action")
    def artifacts_action(body: dict,
                         authorization: str | None = Header(default=None)):
        check(authorization)
        body = body or {}
        action = str(body.get("action") or "")
        wid = str(body.get("worker_id") or "")
        ref = str(body.get("artifact_ref") or "")
        if action not in ("pin", "share", "remove") or not ref:
            raise HTTPException(status_code=400,
                                detail="action/artifact_ref 不合法")
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        # 缓存行补 source/path/project_dir (旧缓存可能缺 project_dir,
        # 现场按 path 推导); 前端传的同名字段优先。
        cached = {}
        with _art_lock:
            for row in (_art_cache.get(wid) or {}).get("items") or []:
                if row.get("artifact_ref") == ref:
                    cached = row
                    break
        path = str(body.get("path") or cached.get("path") or "")
        project_dir = str(body.get("project_dir")
                          or cached.get("project_dir")
                          or _project_dir_for(path))
        payload = {"artifact_ref": ref}
        try:
            if action == "pin":
                payload["pinned"] = bool(body.get("pinned", True))
                raw = call(wid, "artifacts.pin", body=payload,
                           timeout=40)
            elif ref.startswith("file:") and action == "remove":
                # 普通文件产物没有 project_dir, artifacts.remove
                # 必报 missing field project_dir (2026-12-20 老板
                # 实测); 真删文件走 fs.delete (合成文件实测通)。
                rel = ref[len("file:"):].lstrip("/")
                if (not rel.startswith("workspace/")
                        or ".." in rel.split("/")):
                    return {"ok": False, "error": "产物路径不合法"}
                raw = call(wid, "fs.delete",
                           body={"path": rel, "recursive": False},
                           timeout=40)
            elif not project_dir:
                return {"ok": False, "error":
                        "该产物不是部署型项目产物，无法"
                        + ("删除" if action == "remove" else "分享")}
            else:
                payload["project_dir"] = project_dir
                raw = call(wid, f"artifacts.{action}", body=payload,
                           timeout=40)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        data = _dict(raw)
        with _art_lock:
            if wid in _art_cache:
                if action == "remove":
                    _art_cache[wid]["items"] = [
                        r for r in _art_cache[wid].get("items") or []
                        if r.get("artifact_ref") != ref]
                _art_cache[wid]["fetched_at"] = 0
                _art_save_cache()
        return {"ok": True, "artifact_ref": ref,
                "pinned": data.get("pinned", payload.get("pinned")),
                "removed": action == "remove",
                "share_url": str(data.get("share_url")
                                 or data.get("url") or "")}

    # ---------- 军团邮箱 ----------
    @app.get("/admin/email", include_in_schema=False)
    def email_page(worker: str = ""):
        if render_shell is None:
            return HTMLResponse("<p>邮箱页壳未接入</p>")
        body, js, title = _EMAIL_BODY, _EMAIL_JS, "军团邮箱"
        worker = str(worker or "").strip()
        if worker:
            # 私聊更多菜单进邮箱: 只看当前账号 (2026-12-18),
            # 藏账号切换区, 成员列表只留这一位。
            label = label_of(worker)
            title = "邮箱 · " + label
            body = body.replace(
                "<h2>军团邮箱与验证码</h2>",
                "<h2>邮箱 · " + html.escape(label) + "</h2>")
            body = body.replace(
                "聚合所有已登录 Muse 邮箱",
                "当前账号 Muse 邮箱")
            body = body.replace(
                'id="emStatus">正在拉取全军团邮箱…',
                'id="emStatus">正在拉取邮箱…')
            body += ("<style>.em-accounts{display:none}</style>")
            js = ("const EM_ONLY=" + json.dumps(worker) + ";\n"
                  + js.replace(
                      "emMembers=d.members||[];",
                      "emMembers=(d.members||[]).filter("
                      "m=>m.worker_id===EM_ONLY);")
                  .replace("正在拉取全军团邮箱…", "正在拉取邮箱…")
                  .replace(
                      "('已就绪 '+d.ready+'/'+d.total)",
                      "('已就绪')")
                  .replace(
                      "('正在读取邮箱 '+d.done_count+'/'+d.total+'…')",
                      "('正在读取邮箱…')"))
        return HTMLResponse(render_shell(
            "email", title, body, js))

    # 邮箱缓存/后台 job: 现取登录态全队同步等必超时 (owner 2026-12-16
    # 一直取不到); 缓存先出、后台 4 并发逐人回填, 领队排第一。
    # RLock: 保存常在锁内调用, 原子写 snapshot 需重入取深拷贝
    _email_lock = threading.RLock()
    _email_write_lock = threading.Lock()
    _email_jobs = {}
    _email_cache_path = os.environ.get(
        "MUSEHUB_EMAIL_CACHE", "/svcdata/email-cache.json")

    def _email_load_cache():
        try:
            with open(_email_cache_path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    _email_cache = _email_load_cache()

    def _email_save_cache():
        try:
            _atomic_write_json_cache(
                _email_cache_path, _email_cache, _email_lock,
                _email_write_lock)
        except Exception:  # noqa: BLE001 保存失败不拖垮邮箱 job
            log.warning("email cache save failed", exc_info=True)

    def _mailbox_row(wid, label):
        def fetch(gw):
            mailbox = _dict(gw.call_json(
                "email.mailbox.get", body={}, timeout=15))
            threads_raw = gw.call_json(
                "email.threads.list", body={"limit": 50}, timeout=15)
            return mailbox, threads_raw
        try:
            mailbox, threads_raw = session_call(wid, fetch)
        except Exception as e:  # noqa: BLE001
            text = str(e)
            low = text.lower()
            if "email_not_enabled" in low or "not enabled" in low:
                state, state_label = "unavailable", "未开放"
                error = "该账号未由 Meta 开放 Muse Mail，无法在此开通"
            elif "emailmailboxnotfound" in low.replace("_", "") \
                    or "mailboxnotfound" in low.replace("_", ""):
                state, state_label = "creatable", "未开通"
                error = "该账号具备 Muse Mail 资格，可直接创建邮箱"
            else:
                state, state_label = "error", "读取失败"
                error = "读取失败，稍后重试"
            return {"worker_id": wid, "label": label, "state": state,
                    "state_label": state_label, "address": "",
                    "threads": [], "error": error,
                    "fetched_at": time.time()}
        address = ""
        for key in ("email_address", "address", "email", "mailbox"):
            val = mailbox.get(key)
            if isinstance(val, str) and "@" in val:
                address = val
                break
            if isinstance(val, dict):
                for k2 in ("email_address", "address", "email"):
                    if isinstance(val.get(k2), str) and "@" in val[k2]:
                        address = val[k2]
                        break
        return {"worker_id": wid, "label": label,
                "state": "enabled", "state_label": "已开通",
                "address": address,
                "threads": [_thread(t) for t in
                            _lst(threads_raw, "threads", "data")
                            if isinstance(t, dict)][:50],
                "error": None, "fetched_at": time.time()}

    def _email_snapshot(job=None):
        rows = []
        for wid, label in members():
            row = _email_cache.get(wid)
            if isinstance(row, dict) and row.get("state"):
                rows.append({**row, "worker_id": wid, "label": label})
            else:
                rows.append({"worker_id": wid, "label": label,
                             "state": "loading",
                             "state_label": "读取中", "address": "",
                             "threads": [], "error": None})
        return {"ok": True, "members": rows,
                "ready": sum(1 for r in rows
                             if r["state"] == "enabled"),
                "total": len(rows),
                "job_id": (job or {}).get("id"),
                "done_count": (job or {}).get(
                    "done", sum(1 for r in rows
                                if r["state"] != "loading")),
                "finished": (job or {}).get("finished", True)}

    def _email_start_job(force=False):
        with _email_lock:
            for job in _email_jobs.values():
                if not job["finished"]:
                    return job
            stale = force or any(
                not isinstance(_email_cache.get(w), dict)
                or time.time() - float(
                    _email_cache[w].get("fetched_at") or 0) > 300
                for w, _ in members())
            if not stale:
                return None
            finished = [k for k, v in _email_jobs.items()
                        if v.get("finished")]
            for old in finished[:-19]:
                _email_jobs.pop(old, None)
            job = {"id": uuid.uuid4().hex[:12], "done": 0,
                   "finished": False}
            _email_jobs[job["id"]] = job

        def run():
            all_members = members()
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=4) as pool:
                futs = {pool.submit(_mailbox_row, w, label): w
                        for w, label in all_members}
                for fut in concurrent.futures.as_completed(futs):
                    wid = futs[fut]
                    try:
                        row = fut.result()
                    except Exception:  # noqa: BLE001
                        row = {"worker_id": wid,
                               "label": label_of(wid),
                               "state": "error",
                               "state_label": "读取失败",
                               "address": "", "threads": [],
                               "error": "读取失败，稍后重试",
                               "fetched_at": time.time()}
                    with _email_lock:
                        # 失败保留上次成功结果, 不把已有列表刷空
                        old = _email_cache.get(wid)
                        if row["state"] == "error" and isinstance(
                                old, dict) and old.get(
                                "state") == "enabled":
                            row = {**old, "fetched_at": time.time()}
                        _email_cache[wid] = row
                        _email_save_cache()
                        job["done"] += 1
            job["finished"] = True

        threading.Thread(target=run, daemon=True,
                         name="email-fetch").start()
        return job

    @app.get("/admin/api/email/members")
    def email_members(refresh: int = 0,
                      authorization: str | None = Header(default=None)):
        check(authorization)
        job = _email_start_job(force=bool(refresh))
        return _email_snapshot(job)

    @app.get("/admin/api/email/jobs/{job_id}")
    def email_job(job_id: str,
                  authorization: str | None = Header(default=None)):
        check(authorization)
        return _email_snapshot(_email_jobs.get(job_id))

    @app.post("/admin/api/email/{wid}/mailbox")
    def email_create(wid: str, body: dict,
                     authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        handle = str((body or {}).get("handle") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9.-]{3,32}", handle) \
                or not re.search(r"[a-z]", handle):
            raise HTTPException(
                status_code=400,
                detail="邮箱前缀需 3~32 位小写字母/数字/点/连字符")
        try:
            avail = _dict(call(
                wid, "email.mailbox.address_availability",
                path_params={"handle": handle}, timeout=15))
            if avail.get("available") is False:
                return {"ok": False, "error": "该邮箱前缀已被占用"}
            call(wid, "email.mailbox.create",
                 body={"handle": handle, "name": label_of(wid)},
                 timeout=30)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        with _email_lock:
            _email_cache.pop(wid, None)
            _email_save_cache()
        _email_start_job(force=True)
        return {"ok": True, "created": True}

    @app.get("/admin/api/email/{wid}/threads/{thread_id}")
    def email_thread(wid: str, thread_id: str,
                     authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        try:
            raw = call(wid, "email.threads.get",
                       path_params={"thread_id": thread_id}, timeout=15)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "messages": [],
                    "error": "邮件正文读取失败，稍后重试"}
        rows = _lst(raw, "messages", "data")
        if not rows and isinstance(raw, dict) and (
                raw.get("text_body") or raw.get("body")
                or raw.get("text")):
            rows = [raw]
        return {"ok": True,
                "messages": [_message(m) for m in rows
                             if isinstance(m, dict)]}

    @app.get("/admin/api/email/{wid}/settings")
    def email_settings(wid: str,
                       authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")

        def fetch(gw):
            return (gw.call_json("email.settings.get", timeout=15),
                    gw.call_json("email.owners.list", timeout=15))
        try:
            raw0, owners_raw = session_call(wid, fetch)
            raw = _dict(raw0)
            settings = raw.get("settings") if isinstance(
                raw.get("settings"), dict) else raw
            display = settings.get("display") if isinstance(
                settings.get("display"), dict) else {}
            owners = []
            for o in _lst(owners_raw, "owners", "data"):
                if isinstance(o, dict):
                    owners.append({
                        "id": str(o.get("id") or o.get("owner_id")
                                  or o.get("email_address") or ""),
                        "address": str(
                            o.get("email_address") or o.get("address")
                            or o.get("email") or "")})
            return {"ok": True, "settings": {
                "signature": str(settings.get("signature")
                                 or display.get("signature") or ""),
                "include_signature": bool(
                    settings.get("include_signature")),
                "background_sync": bool(
                    settings.get("background_sync"))},
                "owners": owners}
        except Exception:  # noqa: BLE001
            return {"ok": False, "settings": {}, "owners": [],
                    "error": "邮箱设置读取失败，稍后重试"}

    @app.patch("/admin/api/email/{wid}/settings")
    def email_settings_update(
            wid: str, body: dict,
            authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        payload = {k: (body or {})[k] for k in
                   ("include_signature", "background_sync", "signature")
                   if k in (body or {})}
        if not payload:
            raise HTTPException(status_code=400,
                                detail="没有需要保存的邮箱设置")
        if len(str(payload.get("signature") or "")) > 2000:
            raise HTTPException(status_code=400,
                                detail="签名不能超过 2000 字")
        try:
            call(wid, "email.settings.update", body=payload, timeout=20)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "邮箱设置保存失败，稍后重试"}
        return {"ok": True, "saved": True}

    @app.delete("/admin/api/email/{wid}/owners/{owner_id}")
    def email_owner_revoke(
            wid: str, owner_id: str,
            authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        try:
            call(wid, "email.owners.revoke",
                 path_params={"owner_id": owner_id}, timeout=20)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "撤销授权失败，稍后重试"}
        return {"ok": True, "revoked": True}

    @app.delete("/admin/api/email/{wid}/messages/{message_id}")
    def email_message_delete(
            wid: str, message_id: str,
            authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        try:
            call(wid, "email.messages.delete",
                 path_params={"message_id": message_id}, timeout=20)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "删除邮件失败，稍后重试"}
        return {"ok": True, "deleted": True}

    @app.get("/admin/api/email/{wid}/messages/{message_id}"
             "/attachments/{index}")
    def email_attachment(
            wid: str, message_id: str, index: int,
            authorization: str | None = Header(default=None)):
        check(authorization)
        if wid not in dict(members()):
            raise HTTPException(status_code=404, detail="成员不存在")
        try:
            raw = _dict(call(
                wid, "email.attachment.get",
                path_params={"message_id": message_id,
                             "index": str(index)}, timeout=120))
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "附件读取失败，稍后重试"}
        # 参考真实字段 content_base64/content + metadata
        meta = raw.get("metadata") if isinstance(
            raw.get("metadata"), dict) else {}
        data = (raw.get("content_base64") or raw.get("content")
                or raw.get("data_base64") or raw.get("base64")
                or raw.get("data") or "")
        if isinstance(data, str) and data.startswith("data:"):
            data = data.split(",", 1)[-1]
        try:
            base64.b64decode(str(data), validate=False)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "附件数据不可解码"}
        filename = re.sub(r"[\\/:*?\"<>|]", "_", str(
            raw.get("filename") or meta.get("filename")
            or raw.get("name") or f"attachment-{index}"))
        return {"ok": True, "data_base64": str(data),
                "filename": filename,
                "mime_type": str(raw.get("mime_type")
                                 or meta.get("mime_type")
                                 or raw.get("content_type") or "")}
