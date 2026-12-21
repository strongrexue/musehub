"""全局代理：无专属代理成员/领队默认走全局，
专属优先。存 /svcdata/global-proxy.json（600），密码不回显不落日志。"""
import json
import os
import threading

_FILE = os.environ.get("MUSEHUB_GLOBAL_PROXY_FILE", "/svcdata/global-proxy.json")
_LOCK = threading.Lock()


def _norm(raw):
    if not raw:
        return None
    from login_session import normalize_login_proxy
    return normalize_login_proxy(raw)


def load_global_proxy():
    try:
        with open(_FILE, encoding="utf-8") as f:
            return _norm(json.load(f).get("proxy"))
    except Exception:  # noqa: BLE001 缺失/坏文件=未配置
        return None


def save_global_proxy(raw):
    proxy = _norm(raw)
    with _LOCK:
        if proxy is None:
            try:
                os.remove(_FILE)
            except FileNotFoundError:
                pass
            return None
        os.makedirs(os.path.dirname(_FILE) or ".", exist_ok=True)
        tmp = _FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"proxy": proxy}, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _FILE)
    return proxy


def public_view():
    p = load_global_proxy()
    if not p:
        return {"configured": False, "server": "", "username": "",
                "has_password": False}
    return {"configured": True, "server": p.get("server") or "",
            "username": p.get("username") or "",
            "has_password": bool(p.get("password"))}


def effective_proxy(cfg=None, dedicated=None):
    """专属优先，无专属走全局，都没有直连 None。"""
    d = dedicated
    if d is None and isinstance(cfg, dict):
        d = cfg.get("proxy")
    if isinstance(d, dict) and d.get("server"):
        return d
    if isinstance(d, str) and d.strip():
        return d
    return load_global_proxy()


def test_proxy(raw):
    """预检 muse.ai + auth.meta.com，不回显凭据。"""
    from login_session import preflight_login_exit
    proxy = _norm(raw)
    pre = preflight_login_exit(proxy)
    return {"ok": pre["ok"], "exit_type": pre["exit_type"],
            "hosts": pre.get("hosts") or pre.get("results") or [],
            "detail": pre.get("detail") or ""}
