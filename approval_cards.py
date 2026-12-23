#!/usr/bin/env python3
"""审批卡渲染与决定转发（owner 2026-12-18 加回，12-19 瘦身删，
2026-12-22 按老板要求只加回私聊，群聊不加）。

背景：审批功能 2026-12-17 整移除后，成员合成/外发等系统
审批卡只在成员官方对话弹，musehub 私聊不渲染，老板没法批。
本模块经协议 egress.approvals 拉待批、egress.approval.decide
转发老板手动决定；绝不自动批准。Cookie 现取现用不落库
（proto_sidecar.gateway_session），摘要/详情脱敏后才出前端。
"""
import logging
import re
import threading
import time

log = logging.getLogger("musehub.approval_cards")

_CACHE = {}  # wid -> (ts, result)
_CACHE_TTL = 3.0
_LOCK = threading.Lock()

_LABEL_ZH = {
    "allow_once": "允许一次",
    "allow_always": "一直允许",
    "deny": "拒绝",
}
_SECRET_RE = re.compile(
    r"(?i)(bearer\s+)[^\s\"']+|"
    r"(https?://)[^/@\s:]+:[^/@\s]+@|"
    r"((?:api[_-]?key|token|secret|password)\s*[:=]\s*)[^\s\"',}]+")
_WID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _txt(v, limit=600):
    if not isinstance(v, str):
        return ""
    s = _SECRET_RE.sub(
        lambda m: (m.group(1) or m.group(2) or m.group(3) or "")
        + "<redacted>", v)
    s = s.replace("⁨", "").replace("⁩", "").strip()
    return s[:limit]


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    return None


def _option(x):
    if isinstance(x, str):
        kind, scope, label = x, None, ""
    elif isinstance(x, dict):
        kind = x.get("kind") or x.get("decision") or ""
        scope = x.get("scope")
        if not isinstance(scope, str) or not scope:
            lab = x.get("label")
            scope = lab.get("scope") if isinstance(lab, dict) else None
        label = x.get("label_text") or x.get("label") or ""
        if isinstance(label, dict):
            label = label.get("kind") or ""
    else:
        return None
    kind = str(kind).strip()
    if not kind:
        return None
    return {"kind": kind,
            "scope": scope if isinstance(scope, str) and scope else None,
            "label": _LABEL_ZH.get(kind) or _txt(str(label), 60) or kind}


def normalize_approvals(raw, worker_id, label="", now_ms=None):
    """egress.approvals 返回体 -> 待批卡列表（过期/已决剔除）。"""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    if not isinstance(raw, dict):
        return []
    rows = raw.get("pending_approvals")
    if not isinstance(rows, list):
        rows = raw.get("pending")
    if not isinstance(rows, list):
        return []
    newest = {}
    for a in rows:
        if not isinstance(a, dict):
            continue
        aid = _txt(a.get("approval_id"), 200)
        if not aid:
            continue
        at = _num(a.get("requested_at_ms")) or 0
        if aid not in newest or at >= newest[aid][0]:
            newest[aid] = (at, a)
    out = []
    for _, a in sorted(newest.values(), key=lambda x: x[0]):
        if a.get("status") not in (None, "pending"):
            continue
        exp = _num(a.get("request_expires_at_ms")
                   or a.get("expires_at_ms"))
        if exp and exp <= now_ms:
            continue
        display = a.get("display") if isinstance(
            a.get("display"), dict) else {}
        scope = a.get("scope") if isinstance(a.get("scope"), dict) else {}
        summary = _txt(display.get("short_explanation")
                       or display.get("purpose_summary")
                       or display.get("scope_summary")
                       or a.get("purpose_summary") or "")
        question = display.get("permission_question")
        title = ""
        if isinstance(question, dict):
            title = _txt(question.get("text"), 200).replace(
                "{assistant}", label or "成员")
        title = title or _txt(display.get("summary_title"), 200) \
            or _txt(display.get("display_name"), 200) or "需要批准"
        details = []
        for r in display.get("detail_rows") or []:
            if isinstance(r, dict) and r.get("label"):
                details.append({"label": _txt(str(r["label"]), 60),
                                "value": _txt(str(r.get("value") or ""),
                                              300)})
        opts, seen = [], set()
        raw_opts = a.get("decision_options")
        if isinstance(raw_opts, list):
            for x in raw_opts:
                o = _option(x)
                if o and (o["kind"], o["scope"]) not in seen:
                    seen.add((o["kind"], o["scope"]))
                    opts.append(o)
        if not opts:
            opts = [_option("allow_once"), _option("deny")]
        rev = _num(a.get("message_revision"))
        out.append({
            "id": aid,
            "worker_id": str(worker_id),
            "label": label or str(worker_id),
            "session_id": _txt(scope.get("thread_id")
                               or a.get("session_id"), 120) or None,
            "title": title,
            "summary": summary,
            "details": details[:8],
            "expires_at_ms": exp,
            "revision": rev if rev is not None and rev >= 0 else None,
            "options": opts,
        })
    return out


def _workers(ctx):
    fn = (ctx or {}).get("get_workers")
    if callable(fn):
        try:
            w = fn() or {}
            if isinstance(w, dict):
                return w
            if isinstance(w, (list, tuple)):
                return {str(x.get("id") or x.get("worker_id")): x
                        for x in w if isinstance(x, dict)}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _gateway(ctx, wid, fn):
    """协议会话内执行 fn(gw)；失败抛错由调用方降级。"""
    import proto_sidecar as ps
    cfg = _workers(ctx).get(str(wid)) or {}
    proxy = cfg.get("proxy") if isinstance(cfg, dict) else None
    try:
        from global_proxy import effective_proxy
        proxy = effective_proxy(cfg if isinstance(cfg, dict) else {})
    except Exception:  # noqa: BLE001
        pass
    if wid == "leader" and callable((ctx or {}).get("leader_proxy")):
        proxy = ctx["leader_proxy"]()
    fetch = (ctx or {}).get("fetch_cookies")
    if not callable(fetch):
        raise RuntimeError("fetch_cookies unavailable")
    with ps.gateway_session(
            wid, fetch_cookies=fetch, proxy=proxy, enabled=True) as sess:
        if sess.err is not None:
            raise RuntimeError(str(sess.err.get("fallback_reason")
                                   or sess.err.get("status")
                                   or "proto_error")[:200])
        return fn(sess.gw)


def list_pending(ctx, wid, use_cache=True):
    wid = str(wid)
    if use_cache:
        with _LOCK:
            hit = _CACHE.get(wid)
            if hit and time.time() - hit[0] < _CACHE_TTL:
                return hit[1]
    cfg = _workers(ctx).get(wid) or {}
    label = (cfg.get("label") if isinstance(cfg, dict) else "") or wid
    if wid == "leader":
        label = "领队"
    try:
        raw = _gateway(ctx, wid, lambda gw: gw.call_json(
            "egress.approvals", body={}, timeout=15))
        result = {"ok": True, "worker_id": wid,
                  "approvals": normalize_approvals(raw, wid, label)}
    except Exception as e:  # noqa: BLE001 降级不拖垮聊天页
        result = {"ok": False, "worker_id": wid, "approvals": [],
                  "error": _txt(f"{type(e).__name__}: {e}", 200)}
    with _LOCK:
        _CACHE[wid] = (time.time(), result)
    return result


def decide(ctx, wid, approval_id, decision, scope=None, revision=None):
    """转发老板手动决定；先现拉待批校验选项/版本，绝不自动批。"""
    wid = str(wid)
    fresh = list_pending(ctx, wid, use_cache=False)
    if not fresh.get("ok"):
        return {"ok": False, "error": fresh.get("error")
                or "拉取待批失败"}
    row = next((r for r in fresh["approvals"]
                if r["id"] == approval_id), None)
    if row is None:
        return {"ok": False, "error": "这张审批卡已不在待批（可能已超时）"}
    if revision is not None and row.get("revision") != revision:
        return {"ok": False, "error": "审批卡已变化，请刷新后重新确认"}
    if not any(o["kind"] == decision and o.get("scope") == scope
               for o in row["options"]):
        return {"ok": False, "error": "决定选项不在卡上，请刷新后重试"}
    body = {"approval_id": approval_id, "decision": decision,
            "notification_channel": "ui"}
    if row.get("revision") is not None:
        body["expected_message_revision"] = row["revision"]
    if scope:
        body["always_scope"] = scope
        if decision == "allow_always":
            body["allow_always_scope"] = scope
    try:
        _gateway(ctx, wid, lambda gw: gw.call_json(
            "egress.approval.decide",
            path_params={"approval_id": approval_id},
            body=body, timeout=20))
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "unknown approval" in msg or "not_found" in msg:
            err = "这张审批卡已失效或已被处理，请刷新页面后重试"
        elif "expired" in msg:
            err = "这张审批卡已超时，请让技师重新触发"
        else:
            err = "批准失败，请稍后重试"
        log.warning("approval decide failed worker=%s err=%s",
                    wid, _txt(msg, 200))
        return {"ok": False, "error": err}
    with _LOCK:
        _CACHE.pop(wid, None)
    log.info("approval decided worker=%s decision=%s", wid, decision)
    return {"ok": True, "worker_id": wid, "approval_id": approval_id,
            "decision": decision}


def register_approval_admin(app, ctx):
    from fastapi import Body, Header, HTTPException
    check = (ctx or {}).get("check_session")
    if not callable(check):
        raise ValueError("approval ctx requires check_session")

    def require(auth):
        if check(auth) is False:
            raise HTTPException(status_code=401,
                                detail="bad session token")

    def clean_wid(wid):
        wid = str(wid or "").strip()
        if not _WID_RE.match(wid):
            raise HTTPException(status_code=404,
                                detail=f"unknown worker: {wid}")
        return wid

    @app.get("/admin/api/approvals")
    def approvals_api(worker_id: str = "", worker_ids: str = "",
                      authorization: str | None = Header(default=None)):
        require(authorization)
        ids = [clean_wid(x) for x in
               (worker_ids or worker_id).split(",") if x.strip()]
        if not ids:
            raise HTTPException(status_code=400,
                                detail="worker_id required")
        if len(ids) == 1:
            return list_pending(ctx, ids[0])
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(
                lambda w: list_pending(ctx, w), ids[:20]))
        flat = [a for r in results for a in r.get("approvals") or []]
        return {"ok": any(r.get("ok") for r in results),
                "approvals": flat, "workers": results}

    @app.post("/admin/api/approvals/decide")
    def approvals_decide_api(
            body: dict | None = Body(default=None),
            authorization: str | None = Header(default=None)):
        require(authorization)
        body = body if isinstance(body, dict) else {}
        wid = clean_wid(body.get("worker_id"))
        aid = _txt(body.get("approval_id"), 200)
        decision = _txt(body.get("decision"), 40)
        scope = body.get("scope")
        scope = scope if isinstance(scope, str) and scope else None
        revision = _num(body.get("revision"))
        if not aid or not decision:
            raise HTTPException(status_code=400,
                                detail="approval_id/decision required")
        return decide(ctx, wid, aid, decision, scope, revision)


# ---------- 前端卡片（只挂私聊，容器 data-approval-bar） ----------
APPROVAL_CSS = """
.approval-bar{position:absolute;left:16px;right:16px;bottom:124px;
z-index:24;display:none;flex-direction:column;gap:8px;
padding:0;max-height:42dvh;overflow-y:auto}
.approval-bar.show{display:flex}
.approval-card{border:1px solid color-mix(in srgb,#e8912d 55%,transparent);
background:color-mix(in srgb,#e8912d 10%,var(--card));
border-radius:14px;padding:10px 12px;min-width:0}
.approval-card .ap-head{font-size:13px;font-weight:700;
display:flex;gap:8px;flex-wrap:wrap;align-items:baseline}
.approval-card .ap-who{color:#c96a00}
.approval-card .ap-sum{font-size:13px;line-height:1.55;
margin-top:4px;word-break:break-word}
.approval-card .ap-det{font-size:12px;color:var(--muted);
margin-top:4px;line-height:1.5;word-break:break-all}
.approval-card .ap-btns{display:flex;gap:8px;flex-wrap:wrap;
margin-top:9px}
.approval-card button{min-height:44px;padding:0 16px;
border-radius:999px;border:1px solid var(--border);
background:var(--card);color:var(--text);font-size:14px;
cursor:pointer;flex:1 1 auto}
.approval-card button.ap-allow{background:var(--accent);
border-color:var(--accent);color:#fff;font-weight:700}
.approval-card button:disabled{opacity:.55}
.approval-card .ap-err{display:none;margin-top:8px;font-size:13px;color:#c0392b;line-height:1.5}
.approval-card .ap-err.show{display:block}
@media (max-width:760px){.approval-bar{left:8px;right:8px;
max-height:40dvh}
.approval-card button{padding:0 10px;font-size:13px}}
"""

APPROVAL_JS = r"""
(function(){
  var bars = document.querySelectorAll('[data-approval-bar]');
  if(!bars.length) return;
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,
    function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;',
      '"':'&quot;',"'":'&#39;'}[c];});}
  function memberIds(bar){
    try{
      if(typeof CURRENT !== 'undefined' && CURRENT
          && CURRENT.worker_id) return [CURRENT.worker_id];
    }catch(e){}
    return [];
  }
  /* 新消息胶囊固定 bottom 会压住审批按钮 (2026-12-18 手机查):
     卡片栏显示时把胶囊抬到卡片栏上方, 隐藏时恢复原位。 */
  function placePill(bar){
    var host = bar.parentElement;
    if(!host) return;
    var comp = host.querySelector('.im-composer');
    var compH = comp ? comp.offsetHeight : 110;
    /* 输入栏悬浮在消息层上: 卡片栏贴输入栏上方, 不挡输入框 */
    bar.style.bottom = (compH + 8) + 'px';
    var pill = host.querySelector('.im-newpill');
    if(!pill) return;
    if(!bar.classList.contains('show')){
      pill.style.bottom = ''; return;
    }
    pill.style.bottom = (compH + bar.offsetHeight + 16) + 'px';
  }
  function render(bar, rows){
    if(!rows.length){
      bar.classList.remove('show'); bar.innerHTML = '';
      bar._sig = ''; placePill(bar); return;
    }
    var sig = JSON.stringify(rows.map(function(r){
      return [r.worker_id, r.id, r.revision];}));
    if(sig === bar._sig) return;
    bar._sig = sig;
    bar.innerHTML = rows.map(function(r){
      var det = (r.details || []).map(function(d){
        return esc(d.label) + '：' + esc(d.value);
      }).join(' · ');
      var btns = (r.options || []).map(function(o){
        return '<button type="button" data-ap-decide="'
          + esc(o.kind) + '" data-ap-scope="'
          + esc(o.scope || '') + '" class="'
          + (o.kind.indexOf('allow') === 0 ? 'ap-allow' : '')
          + '">' + esc(o.label || o.kind) + '</button>';
      }).join('');
      return '<div class="approval-card" data-ap-id="' + esc(r.id)
        + '" data-ap-worker="' + esc(r.worker_id)
        + '" data-ap-rev="' + (r.revision == null ? '' : r.revision)
        + '"><div class="ap-head"><span class="ap-who">'
        + esc(r.label || r.worker_id) + ' 需要批准</span><span>'
        + esc(r.title || '') + '</span></div>'
        + (r.summary ? '<div class="ap-sum">' + esc(r.summary)
           + '</div>' : '')
        + (det ? '<div class="ap-det">' + det + '</div>' : '')
        + '<div class="ap-btns">' + btns + '</div>'
        + '<div class="ap-err" role="alert"></div></div>';
    }).join('');
    bar.classList.add('show');
    placePill(bar);
  }
  async function poll(bar){
    if(document.hidden || bar._busy) return;
    var ids = memberIds(bar);
    if(!ids.length){ render(bar, []); return; }
    bar._busy = true;
    try{
      var d = await api('/admin/api/approvals?worker_ids='
        + encodeURIComponent(ids.join(',')));
      render(bar, (d && d.approvals) || []);
    }catch(e){ /* 拉不到不打扰聊天 */ }
    bar._busy = false;
  }
  function showErr(card, msg){
    var el = card.querySelector('.ap-err');
    if(el){ el.textContent = msg; el.classList.add('show'); }
    card.querySelectorAll('button').forEach(function(b){
      b.disabled = false;});
  }
  bars.forEach(function(bar){
    bar.classList.add('approval-bar');
    bar.addEventListener('click', async function(ev){
      var btn = ev.target.closest('[data-ap-decide]');
      if(!btn || btn.disabled) return;
      var card = btn.closest('.approval-card');
      var body = {worker_id: card.dataset.apWorker,
        approval_id: card.dataset.apId,
        decision: btn.dataset.apDecide,
        scope: btn.dataset.apScope || null,
        revision: card.dataset.apRev === ''
          ? null : Number(card.dataset.apRev)};
      card.querySelectorAll('button').forEach(function(b){
        b.disabled = true;});
      try{
        var d = await api('/admin/api/approvals/decide',
          {method:'POST', body: JSON.stringify(body)});
        if(d && d.ok){
          bar._sig = ''; card.remove();
          if(!bar.children.length) bar.classList.remove('show');
          placePill(bar);
        }else{
          showErr(card, (d && d.error) || '批准失败，请重试');
        }
      }catch(e){
        showErr(card, '批准失败，网络异常，请稍后重试');
      }
      poll(bar);
    });
    poll(bar);
    setInterval(function(){ poll(bar); }, 4000);
  });
})();
"""


def approval_widget():
    """只挂私聊。返回 (body_html, js)。"""
    html = (f"<style>{APPROVAL_CSS}</style>"
            '<div data-approval-bar="private"></div>')
    return html, APPROVAL_JS
