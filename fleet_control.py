"""能力与模型总控（参考 Mengv0320/muse-hub MIT）。

协议真读：model.get/config.get/skills.list/connectors.list/
custom_connectors.list/egress.*/permissions.settings/credentials.list/
spaces.list/node.list/voice.*/identity/avatar.assets/channels.status/
chat.themes。Cookie 现取现用不落库（proto_sidecar.gateway_session）；
单会话逐项读，单项失败只标该区 error 不拖垮整页；敏感键递归剔除。
"""
import json
import os
import threading
import time

# 落盘缓存先显 + 后台单飞刷新 (2026-12-17 全局盘查: 旧版仅
# 内存 60 秒, 过期/重启同步逐项协议读必慢; 失败保留旧值)
_CACHE = {}  # wid -> {data,fetched_at,attempt_at,error}
_TTL = 300
_LOCK = threading.Lock()
_REFRESHING = set()
_CACHE_FILE = os.environ.get(
    "MUSEHUB_FLEET_CACHE_FILE", "/svcdata/fleet-cache.json")
try:
    with open(_CACHE_FILE, encoding="utf-8") as _f:
        _loaded = json.load(_f)
    if isinstance(_loaded, dict):
        _CACHE = {str(k): v for k, v in _loaded.items()
                  if isinstance(v, dict)
                  and isinstance(v.get("data"), dict)}
except (OSError, ValueError):
    pass


def _save_cache():
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        tmp = _CACHE_FILE + ".tmp"
        with _LOCK:
            snapshot = json.loads(json.dumps(_CACHE))
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _CACHE_FILE)
    except OSError:
        pass
_SENSITIVE = ("cookie", "token", "secret", "password", "authorization",
              "hatch_sess", "api_key", "apikey", "private_key")


def _txt(v):
    return str(v).strip() if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""


def _lst(raw, *keys):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in (*keys, "items", "data", "results"):
            v = raw.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                got = _lst(v, *keys)
                if got:
                    return got
    return []


def _dict(raw):
    return raw if isinstance(raw, dict) else {"value": raw}


def _safe(v, depth=0):
    if depth > 4:
        return None
    if isinstance(v, dict):
        return {str(k)[:60]: _safe(x, depth + 1) for k, x in list(v.items())[:40]
                if not any(s in str(k).lower() for s in _SENSITIVE)}
    if isinstance(v, list):
        return [_safe(x, depth + 1) for x in v[:50]]
    if isinstance(v, str):
        return v[:300]
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    return str(v)[:120]


def _err(e):
    s = f"{type(e).__name__}: {e}"
    if "route not found" in s.lower() or getattr(e, "status", None) == 404:
        return "官方网关未开放此接口（route not found），该账号暂不支持"
    return s[:220]


def _model(raw):
    d = _dict(raw)
    sel = _txt(d.get("selected_model") or d.get("model") or d.get("id"))
    return {"selected": sel, "display_name": _txt(d.get("display_name")) or sel,
            "default": _txt(d.get("default_model")),
            "available": [{"id": _txt(r.get("id")),
                           "display_name": _txt(r.get("display_name")) or _txt(r.get("id")),
                           "context_window_tokens": r.get("context_window_tokens"),
                           "preview": bool(r.get("preview_model"))}
                          for r in _lst(d, "available_models") if isinstance(r, dict) and r.get("id")]}


def _reasoning(raw):
    d = _dict(raw)
    cfg = d.get("config") if isinstance(d.get("config"), dict) else d
    llm = cfg.get("llm") if isinstance(cfg, dict) else None
    node = llm.get("reasoning") if isinstance(llm, dict) else None
    node = node if isinstance(node, dict) else {}
    def eff(k):
        v = node.get(k)
        return _txt(v.get("effort") if isinstance(v, dict) else v).lower()
    return {"root_effort": eff("root_agent"), "subagent_effort": eff("subagent"),
            "available": bool(node)}


def _skills(raw):
    out = []
    for r in _lst(raw, "skills"):
        if not isinstance(r, dict):
            continue
        dis = r.get("disabled")
        if not isinstance(dis, bool):
            dis = (not r["enabled"]) if isinstance(r.get("enabled"), bool) else False
        sid = _txt(r.get("id") or r.get("skill_id") or r.get("slug") or r.get("name"))
        out.append({"id": sid, "name": _txt(r.get("name") or r.get("title")) or sid,
                    "description": _txt(r.get("description") or r.get("summary")),
                    "disabled": dis, "source": _txt(r.get("source"))})
    return out


def _connectors(raw):
    out = []
    for r in _lst(raw, "connectors"):
        if not isinstance(r, dict):
            continue
        state = _txt(r.get("state") or r.get("status"))
        conn = r.get("connected")
        if not isinstance(conn, bool):
            conn = state.lower() in ("connected", "active", "linked") or bool(r.get("ok"))
        out.append({"id": _txt(r.get("id") or r.get("connector_id") or r.get("name")),
                    "name": _txt(r.get("name") or r.get("title")),
                    "status": state, "connected": conn,
                    "needs_reauth": bool(r.get("needs_reauth")),
                    "description": _txt(r.get("description")),
                    "accounts": [{"id": _txt(a.get("id") or a.get("account_id")),
                                  "label": _txt(a.get("label") or a.get("name")),
                                  "status": _txt(a.get("status")),
                                  "connected": bool(a.get("connected", a.get("ok", False)))}
                                 for a in (r.get("accounts") or []) if isinstance(a, dict)]})
    return out


def _spaces(raw):
    return [{"slug": _txt(r.get("slug") or r.get("id") or r.get("name")),
             "name": _txt(r.get("name") or r.get("title")),
             "description": _txt(r.get("description")),
             "updated_at": r.get("updated_at") or r.get("updatedAt"),
             "visibility": _txt(r.get("visibility")),
             "construction_status": _txt(r.get("construction_status"))}
            for r in _lst(raw, "spaces") if isinstance(r, dict)]


def _nodes(raw):
    out = []
    for r in _lst(raw, "nodes"):
        if not isinstance(r, dict):
            continue
        state = _txt(r.get("connection_state") or r.get("state"))
        online = r.get("online")
        if not isinstance(online, bool):
            online = state.lower() in ("online", "connected", "active")
        cmds = r.get("commands_v2")
        names = []
        if isinstance(cmds, list):
            for c in cmds:
                n = _txt(c.get("name") or c.get("command") or c.get("id")) if isinstance(c, dict) else _txt(c)
                if n and n not in names:
                    names.append(n)
        elif isinstance(cmds, dict):
            names = [str(k) for k in cmds if k not in ("version", "schema_version")]
        out.append({"id": _txt(r.get("node_id") or r.get("id")),
                    "name": _txt(r.get("display_name") or r.get("name")),
                    "platform": _txt(r.get("platform")),
                    "model": _txt(r.get("model_id") or r.get("device_family")),
                    "online": online, "commands": names[:30]})
    return out


def _voice(active_raw, avail_raw):
    a = _dict(active_raw)
    aid = _txt(a.get("voice_id") or a.get("id"))
    opts = []
    for r in _lst(avail_raw, "voices", "available"):
        if isinstance(r, dict):
            vid = _txt(r.get("voice_id") or r.get("id"))
            opts.append({"id": vid, "name": _txt(r.get("voice_name") or r.get("name")) or vid,
                         "description": _txt(r.get("description")),
                         "sample_line": _txt(r.get("sample_line") or r.get("sample")),
                         "selected": bool(r.get("is_selected") or r.get("selected")) or vid == aid})
    return {"voice_id": aid, "voice_name": _txt(a.get("voice_name") or a.get("name")),
            "sample_line": _txt(a.get("sample_line") or a.get("sample")), "available": opts}


def _native(gw):
    out = {"errors": {}}
    specs = [("identity", "identity"), ("avatar", "avatar.assets"),
             ("channels", "channels.status"), ("themes", "chat.themes")]
    for key, method in specs:
        try:
            raw = _dict(gw.call_json(method, timeout=20))
            if key == "avatar":
                assets = [x for x in _lst(raw, "assets") if isinstance(x, dict)]
                out[key] = {"asset_count": len(assets),
                            "assets": [{"id": _txt(x.get("id") or x.get("asset_id")),
                                        "name": _txt(x.get("name") or x.get("label")),
                                        "kind": _txt(x.get("kind") or x.get("type"))}
                                       for x in assets[:50]]}
            elif key == "channels":
                out[key] = {"channels": [
                    {"provider": _txt(x.get("provider") or x.get("channel") or x.get("id")),
                     "label": _txt(x.get("label") or x.get("display_name")),
                     "enabled": bool(x.get("enabled")),
                     "linked": bool(x.get("linked") or x.get("connected")),
                     "running": bool(x.get("running") or x.get("active")),
                     "status": _txt(x.get("status") or x.get("state"))}
                    for x in _lst(raw, "channels", "providers") if isinstance(x, dict)]}
            elif key == "themes":
                out[key] = {"selected": _txt(raw.get("selected_theme_id") or raw.get("selected")),
                            "options": [{"id": _txt(x.get("id") or x.get("theme_id")) if isinstance(x, dict) else _txt(x),
                                         "name": _txt(x.get("name") or x.get("label")) if isinstance(x, dict) else _txt(x)}
                                        for x in _lst(raw, "options", "themes")]}
            else:
                inner = raw.get("identity") if isinstance(raw.get("identity"), dict) else raw
                out[key] = {"name": _txt(inner.get("name") or inner.get("display_name")),
                            "tagline": _txt(inner.get("tagline") or inner.get("bio")),
                            "description": _txt(inner.get("description"))}
        except Exception as e:  # noqa: BLE001 单区失败明示
            out[key] = None
            out["errors"][key] = _err(e)
    return out


def read_fleet(wid, *, fetch_cookies, proxy=None, enabled=True, gateway_factory=None):
    import proto_sidecar as ps
    sections = {}

    def sec(key, fn):
        try:
            sections[key] = {"data": fn(), "error": None}
        except Exception as e:  # noqa: BLE001
            sections[key] = {"data": None, "error": _err(e)}

    with ps.gateway_session(wid, fetch_cookies=fetch_cookies, proxy=proxy,
                            enabled=enabled, gateway_factory=gateway_factory) as sess:
        if sess.err is not None:
            return {"ok": False, "worker_id": str(wid),
                    "error": sess.err.get("fallback_reason") or sess.err.get("status")}
        gw = sess.gw
        sec("model", lambda: _model(gw.call_json("model.get", body={}, timeout=15)))
        sec("reasoning", lambda: _reasoning(gw.call_json("config.get", timeout=15)))
        sec("skills", lambda: _skills(gw.call_json("skills.list", timeout=15)))
        sec("connectors", lambda: _connectors(gw.call_json("connectors.list", timeout=15)))
        sec("custom_connectors", lambda: _safe(_lst(
            gw.call_json("custom_connectors.list", body={}, timeout=15), "connectors")))
        def security():
            out = {"errors": {}}
            for key, method in [("permissions", "egress.permissions"),
                                ("settings", "permissions.settings"),
                                ("active", "egress.permissions.active"),
                                ("credentials", "credentials.list")]:
                try:
                    raw = gw.call_json(method, body={}, timeout=30)
                    if key == "credentials":
                        out[key] = [{"name": _txt(x.get("name") or x.get("id")),
                                     "domains": x.get("domains") if isinstance(x.get("domains"), list) else [],
                                     "source": _txt(x.get("source") or x.get("origin")),
                                     "has_auth_file": bool(x.get("has_auth_file"))}
                                    for x in _lst(raw, "credentials") if isinstance(x, dict)]
                    elif key == "active":
                        out[key] = _safe(_lst(raw, "permissions", "active", "grants"))
                    else:
                        out[key] = _safe(_dict(raw))
                except Exception as e:  # noqa: BLE001
                    out[key] = None
                    out["errors"][key] = _err(e)
            return out
        sec("spaces", lambda: _spaces(gw.call_json("spaces.list", timeout=30)))
        sec("security", security)
        def device():
            out = {"errors": {}}
            try:
                out["nodes"] = _nodes(gw.call_json("node.list", body={}, timeout=20))
            except Exception as e:  # noqa: BLE001
                out["nodes"] = None
                out["errors"]["nodes"] = _err(e)
            active = avail = None
            try:
                active = gw.call_json("voice.active_voice", timeout=15)
            except Exception as e:  # noqa: BLE001
                out["errors"]["voice_active"] = _err(e)
            try:
                avail = gw.call_json("voice.available_voices", timeout=20)
            except Exception as e:  # noqa: BLE001
                out["errors"]["voice_available"] = _err(e)
            out["voice"] = _voice(active, avail)
            return out
        sec("device", device)
        sec("native", lambda: _native(gw))
    return {"ok": True, "worker_id": str(wid), "sections": sections,
            "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def fleet_action(wid, body, *, fetch_cookies, proxy=None, enabled=True):
    import proto_sidecar as ps
    action = _txt((body or {}).get("action"))
    with ps.gateway_session(wid, fetch_cookies=fetch_cookies, proxy=proxy,
                            enabled=enabled) as sess:
        if sess.err is not None:
            return {"ok": False, "error": sess.err.get("fallback_reason") or sess.err.get("status")}
        gw = sess.gw
        try:
            if action == "model_set":
                model = _txt(body.get("model"))
                if not model:
                    return {"ok": False, "error": "模型标识不能为空"}
                return {"ok": True, "model": _model(gw.call_json(
                    "model.set", body={"model": model}, timeout=15))}
            if action == "reasoning_set":
                patch = {}
                for src, dst in (("root_effort", "root_agent"),
                                 ("subagent_effort", "subagent")):
                    v = _txt(body.get(src)).lower()
                    if v:
                        if v not in ("low", "medium", "high"):
                            return {"ok": False, "error": "思考深度只能低/中/高"}
                        patch[dst] = {"effort": v}
                if not patch:
                    return {"ok": False, "error": "至少调整一个思考深度"}
                if not _reasoning(gw.call_json("config.get", timeout=15))["available"]:
                    return {"ok": False, "error": "网关未返回 llm.reasoning，暂不可修改"}
                gw.call_json("config.update", body={"llm": {"reasoning": patch}}, timeout=20)
                return {"ok": True, "reasoning": _reasoning(gw.call_json("config.get", timeout=15))}
            if action == "skill_toggle":
                sid = _txt(body.get("skill_id"))
                if not sid:
                    return {"ok": False, "error": "技能标识不能为空"}
                gw.call_json("skills.set_disabled",
                             body={"skill_id": sid, "disabled": bool(body.get("disabled"))},
                             timeout=15)
                return {"ok": True}
            if action == "voice_set":
                vid = _txt(body.get("voice_id"))
                if not vid:
                    return {"ok": False, "error": "音色标识不能为空"}
                gw.call_json("voice.active_voice.save", body={"voice_id": vid}, timeout=25)
                return {"ok": True, "voice_id": vid}
            return {"ok": False, "error": "未知操作"}
        except Exception as e:  # noqa: BLE001
            sess.invalidate()
            return {"ok": False, "error": _err(e)}


def register_fleet_admin(app, ctx):
    from fastapi import Header, HTTPException
    check = ctx["check_session"]
    get_workers = ctx["get_workers"]
    fetch_cookies = ctx.get("fetch_cookies")
    enabled_flag = ctx.get("enabled_flag")

    def _proxy(wid):
        cfg = (get_workers() or {}).get(str(wid)) or {}
        return __import__("global_proxy").effective_proxy(cfg)

    def _enabled(wid):
        return bool(enabled_flag(wid)) if callable(enabled_flag) else True

    def _refresh_fleet(wid):
        with _LOCK:
            if wid in _REFRESHING:
                return
            _REFRESHING.add(wid)
        def run():
            try:
                out = read_fleet(wid, fetch_cookies=fetch_cookies,
                                 proxy=_proxy(wid), enabled=True)
                with _LOCK:
                    if out.get("ok"):
                        _CACHE[wid] = {"data": out,
                                       "fetched_at": time.time(),
                                       "attempt_at": time.time(),
                                       "error": None}
                    else:
                        entry = _CACHE.setdefault(wid, {
                            "data": out, "fetched_at": 0})
                        entry["attempt_at"] = time.time()
                        entry["error"] = out.get("error")
            except Exception as e:  # noqa: BLE001 失败保留旧值
                with _LOCK:
                    entry = _CACHE.setdefault(wid, {
                        "data": {"ok": False, "worker_id": wid,
                                 "error": _err(e)},
                        "fetched_at": 0})
                    entry["attempt_at"] = time.time()
                    entry["error"] = _err(e)
            finally:
                _save_cache()
                with _LOCK:
                    _REFRESHING.discard(wid)
        threading.Thread(target=run, daemon=True,
                         name=f"fleet-{wid}").start()

    @app.get("/admin/api/fleet/{wid}")
    def fleet_get(wid: str, refresh: int = 0,
                  authorization: str | None = Header(default=None)):
        check(authorization)
        if wid != "leader" and wid not in (get_workers() or {}):
            raise HTTPException(status_code=404, detail="worker not found")
        if not callable(fetch_cookies):
            return {"ok": False, "worker_id": wid, "error": "协议未接入"}
        if not _enabled(wid):
            return {"ok": False, "worker_id": wid,
                    "error": "协议已关闭，总控数据不可读"}
        now = time.time()
        with _LOCK:
            entry = _CACHE.get(wid) or {}
            data = entry.get("data")
            fetched = float(entry.get("fetched_at") or 0)
            attempt = float(entry.get("attempt_at") or 0)
            busy = wid in _REFRESHING
        if (refresh or now - fetched > _TTL) and not busy and (
                refresh or now - attempt > 60):
            _refresh_fleet(wid)
            busy = True
        if data is None:
            return {"ok": True, "worker_id": wid, "sections": {},
                    "refreshing": busy, "loading": True}
        out = dict(data)
        out["refreshing"] = busy
        out["stale"] = bool(now - fetched > _TTL)
        return out

    @app.post("/admin/api/fleet/{wid}/action")
    def fleet_post(wid: str, body: dict,
                   authorization: str | None = Header(default=None)):
        check(authorization)
        if wid != "leader" and wid not in (get_workers() or {}):
            raise HTTPException(status_code=404, detail="worker not found")
        if not _enabled(wid):
            return {"ok": False, "error": "协议已关闭"}
        out = fleet_action(wid, body or {}, fetch_cookies=fetch_cookies,
                           proxy=_proxy(wid), enabled=True)
        if out.get("ok"):
            _refresh_fleet(wid)
        return out
