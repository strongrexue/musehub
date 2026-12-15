#!/usr/bin/env python3
"""领队配置包安装器（幂等）。

流程：凭一次性口令 bootstrap 兑换配置 -> 落文件 -> 健康检查 -> 确认回传。
装到领队 workspace 约定目录（默认 ~/workspace/pmo，hooks 默认 ~/hooks），
可用 --target / --hooks-dir 改。重复运行安全：
  - 代码文件（ledger.py 等）：内容相同跳过；不同则先备份为
    <文件>.bak-<时间戳> 再更新，绝不静默丢弃旧版。
  - 账本 ledger.json、seen/state 文件：已存在一律保留，永不覆盖。
  - config.json / send-key.txt：已存在默认保留并提示（--force-config
    才用本次 bootstrap 结果整体替换；账本仍永不覆盖）。例外：本次是
    新 bootstrap（口令/config-file）时，已有 config 的 musehub_url /
    proxy / access_mode 更新为本次结果（恒为 direct、proxy 清空），
    其余已有字段保留；
    send-key.txt 仍按原逻辑保留，--force-config 才替换。
  - 密钥文件 send-key.txt 与 config.json 权限 600。
  - 不装任何 dashboard 同步（dashboard 恒为 false）。

期望接口（与后端约定，细节见 README；路径常量在下方，后端若改名改这里）：
  POST {musehub_url}/leader/bootstrap   body {"code": "<一次性口令>"}
    -> 200 {"send_key": "...", "musehub_url": "...",
            "roster": [{"id": "...", "name": "..."}],
            "dashboard": false, "package_version": "...",
            "access_mode": "direct", "proxy": "",
            可选 "file_url_template": "..."}
    访问模式只保留 direct = 公网 HTTPS 直连（proxy 恒为空；
    VM 出公网走环境出口代理）。
  GET  {musehub_url}/health             -> 200（瘦身健康检查，只看
                                            HTTP status，不依赖其它字段）
  GET  {musehub_url}/reports?peek=1     Authorization: Bearer <send_key>
    -> 200 {"reports": [...]}（回单读取健康检查，只读不排空）
  POST {musehub_url}/leader/confirm     Authorization: Bearer <send_key>
    body {"version": "...", "ok": true/false, "detail": "..."}
    -> 200，后台据此显示该领队「已配置」

用法：
  install.py --musehub-url <地址> --code=<一次性口令>
  install.py --config-file <bootstrap响应JSON文件>   # 离线/测试注入
  可选 --target <目录> --hooks-dir <目录> --force-config
       --skip-network（不做健康检查与确认回传，仅落文件）
输出：JSON 摘要（不含密钥原值）。
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

BOOTSTRAP_PATH = "/leader/bootstrap"
CONFIRM_PATH = "/leader/confirm"
HEALTH_PATH = "/health"
REPORTS_PEEK_PATH = "/reports?peek=1"

CODE_FILES = [
    "ledger.py",
    "check_reports_peek.py",
    "check_ledger_stale_peek.py",
    "wake_stale_workers.py",
    "fetch_file.py",
    "dispatch-rules.md",
]
HOOK_SCRIPTS = ["musehub-reports-watch.sh", "musehub-ledger-stale.sh"]
HOOK_DEFS = ["musehub-reports-watch.json", "musehub-ledger-stale.json"]
HOOK_PROMPTS = ["musehub-reports-watch.prompt.md", "musehub-ledger-stale.prompt.md"]
# 只建不覆盖的状态文件
STATE_FILES = {
    "reports_seen.json": [],
    "replies_seen.json": [],
    "reports_woken.json": {},
    "stale_woken.json": {},
    "wake_state.json": {},
}


def _env_proxy():
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                 "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name)
        if value:
            return value
    return ""


def _effective_proxy(proxy=""):
    # 只走 direct 公网地址: 旧 config/参数里的隧道代理一律忽略;
    # Muse VM 出公网走环境出口代理 (HTTPS_PROXY 等)。
    return _env_proxy()


def http_json(method, url, body=None, key=None, proxy="", timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(
            {"http": ep, "https": ep} if (ep := _effective_proxy(proxy)) else {}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        if not raw.strip():
            return resp.status, {}
        try:
            return resp.status, json.loads(raw)
        except ValueError:
            # 瘦身 /health 等端点可能只回纯文本；健康检查只看 HTTP
            # status。bootstrap 等需要 JSON 的调用方会因缺字段自行报错。
            return resp.status, {}


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def install_code_file(src, dst, summary):
    with open(src, "rb") as f:
        new = f.read()
    if os.path.exists(dst):
        with open(dst, "rb") as f:
            old = f.read()
        if sha256_bytes(old) == sha256_bytes(new):
            summary["unchanged"].append(os.path.basename(dst))
            return
        bak = "%s.bak-%s" % (dst, time.strftime("%Y%m%d%H%M%S"))
        shutil.copyfile(dst, bak)
        summary["backed_up"].append(os.path.basename(bak))
    with open(dst, "wb") as f:
        f.write(new)
    if dst.endswith(".py") or dst.endswith(".sh"):
        os.chmod(dst, 0o755)
    summary["installed"].append(os.path.basename(dst))


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def render(text, pmo_dir, home):
    return text.replace("__PMO_DIR__", pmo_dir).replace("__HOME__", home)


def main():
    ap = argparse.ArgumentParser(description="领队配置包安装器（幂等）")
    ap.add_argument("--musehub-url", default=None, help="musehub 地址（bootstrap 入口）")
    ap.add_argument("--code", default=None, help="一次性口令")
    ap.add_argument("--config-file", default=None,
                    help="bootstrap 响应 JSON 文件（离线/测试注入，与 --code 二选一）")
    ap.add_argument("--target", default=os.path.join("~", "workspace", "pmo"),
                    help="领队目录，默认 ~/workspace/pmo")
    ap.add_argument("--hooks-dir", default=os.path.join("~", "hooks"),
                    help="hooks 目录，默认 ~/hooks")
    ap.add_argument("--proxy", default="", help="已废弃（只走 direct 公网地址，忽略此参数）")
    ap.add_argument("--force-config", action="store_true",
                    help="已有 config/send-key 时也用本次 bootstrap 结果替换（账本永不覆盖）")
    ap.add_argument("--skip-network", action="store_true",
                    help="跳过健康检查与确认回传（仅落文件）")
    args = ap.parse_args()

    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    target = os.path.abspath(os.path.expanduser(args.target))
    hooks_dir = os.path.abspath(os.path.expanduser(args.hooks_dir))
    home = os.path.expanduser("~")
    summary = {"ok": False, "target": target, "hooks_dir": hooks_dir,
               "installed": [], "unchanged": [], "backed_up": [],
               "kept_existing": [], "warnings": [], "health": {},
               "confirm": None, "version": None}

    # ---- 1. bootstrap 兑换（或离线注入）----
    boot = None
    fresh_bootstrap = False  # 本次拿到新配置（口令/config-file）才迁移地址
    if args.config_file:
        fresh_bootstrap = True
        with open(args.config_file, encoding="utf-8") as f:
            boot = json.load(f)
    elif args.musehub_url and args.code:
        fresh_bootstrap = True
        base = args.musehub_url.rstrip("/")
        try:
            _status, boot = http_json("POST", base + BOOTSTRAP_PATH,
                                      {"code": args.code})
        except Exception as e:  # noqa: BLE001
            summary["warnings"].append(f"bootstrap 失败：{type(e).__name__}: {e}")
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 1
    elif os.path.exists(os.path.join(target, "config.json")) and \
            os.path.exists(os.path.join(target, "send-key.txt")):
        # 已装过：无口令重跑 = 用已有配置重新落代码 + 健康检查 + 确认回传
        # （确认回传失败后补确认走这条，不需要新口令）。
        with open(os.path.join(target, "config.json"), encoding="utf-8") as f:
            existing = json.load(f)
        with open(os.path.join(target, "send-key.txt"), encoding="utf-8") as f:
            existing_key = f.read().strip()
        boot = {"send_key": existing_key,
                "musehub_url": existing.get("musehub_url"),
                "roster": existing.get("roster") or [],
                "dashboard": False,
                "package_version": None,  # 版本以包内 VERSION 为准
                "proxy": "",
                "access_mode": existing.get("access_mode") or "",
                "file_url_template": existing.get("file_url_template") or ""}
        summary["warnings"].append("未给口令，沿用已有 config/send-key 重新检查与确认")
    else:
        print("需要 --musehub-url + --code，或 --config-file"
              "（已装过的目录可无参数重跑补确认）", file=sys.stderr)
        return 2
    if not isinstance(boot, dict) or not boot.get("send_key") or not boot.get("musehub_url"):
        summary["warnings"].append("bootstrap 响应缺 send_key/musehub_url，未安装")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 1
    version = str(boot.get("package_version") or "")
    if not version:
        try:
            with open(os.path.join(pkg_dir, "VERSION"), encoding="utf-8") as f:
                version = f.read().strip()
        except OSError:
            version = "unknown"
    summary["version"] = version
    roster = boot.get("roster") or []
    # 只保留 direct 公网连接: proxy 恒为空, 旧 bootstrap/config
    # 里的隧道代理一律忽略 (VM 出公网走环境出口代理)。
    proxy = ""
    access_mode = "direct"
    summary["access_mode"] = access_mode
    config = {
        "musehub_url": str(boot["musehub_url"]).rstrip("/"),
        "access_mode": access_mode,
        "roster": [{"id": str(r["id"]), "name": str(r.get("name") or r["id"])}
                   for r in roster if isinstance(r, dict) and r.get("id") is not None],
        "dashboard": False,
        "package_version": version,
        "proxy": proxy,
        "file_url_template": boot.get("file_url_template") or "",
        "stale_secs": int(boot.get("stale_secs") or 600),
        "long_stale_secs": int(boot.get("long_stale_secs") or 14400),
        "stale_remind_secs": int(boot.get("stale_remind_secs") or 3600),
        "wake_min_interval_secs": int(boot.get("wake_min_interval_secs") or 1800),
        "long_task_markers": boot.get("long_task_markers") or [],
        "frozen_worker_ids": [str(x) for x in (boot.get("frozen_worker_ids") or [])],
    }

    # ---- 2. 落文件 ----
    os.makedirs(target, exist_ok=True)
    for name in CODE_FILES:
        install_code_file(os.path.join(pkg_dir, name), os.path.join(target, name), summary)

    config_path = os.path.join(target, "config.json")
    key_path = os.path.join(target, "send-key.txt")
    have_config = os.path.exists(config_path)
    have_key = os.path.exists(key_path)
    if (have_config or have_key) and not args.force_config:
        summary["kept_existing"].extend(
            [n for n, h in (("config.json", have_config), ("send-key.txt", have_key)) if h])
        summary["warnings"].append(
            "已有 config.json/send-key.txt，已保留未覆盖；"
            "如需用本次 bootstrap 结果整体替换，加 --force-config 重跑")
        # 已有 config：其余字段（名册/阈值/标记等）保留；但本次是新
        # bootstrap 时，地址/代理/模式以本次为准并写回——恒为
        # direct、proxy 清空，不能被旧值顶回去。
        try:
            with open(config_path, encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, dict):
                existing = {}
            if fresh_bootstrap:
                changed = []
                for field in ("musehub_url", "proxy", "access_mode"):
                    if existing.get(field) != config[field]:
                        changed.append(field)
                    existing[field] = config[field]
                # 取文件模板若本次给了也跟随新地址，避免还指向旧模式
                if boot.get("file_url_template"):
                    if existing.get("file_url_template") != config["file_url_template"]:
                        changed.append("file_url_template")
                    existing["file_url_template"] = config["file_url_template"]
                if changed:
                    write_private(config_path, json.dumps(
                        existing, ensure_ascii=False, indent=2) + "\n")
                    summary["updated_existing_config"] = changed
                    summary["warnings"].append(
                        "已有 config 的 %s 已按本次 bootstrap 更新"
                        "（access_mode=%s），其余字段与 send-key.txt 保留"
                        % ("/".join(changed), access_mode))
            # 健康检查/确认用合并后的配置：已有字段优先，地址三件套
            # 已在上面按本次 bootstrap 定版（或沿用重跑时本就是旧值）。
            merged = dict(config)
            merged.update(existing)
            merged["musehub_url"] = str(
                merged.get("musehub_url") or config["musehub_url"]).rstrip("/")
            merged["proxy"] = ""
            merged["access_mode"] = "direct"
            config = merged
        except Exception:  # noqa: BLE001
            pass
        try:
            with open(key_path, encoding="utf-8") as f:
                send_key = f.read().strip()
        except OSError:
            send_key = str(boot["send_key"])
    else:
        write_private(config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        write_private(key_path, str(boot["send_key"]) + "\n")
        summary["installed"].extend(["config.json", "send-key.txt"])
        send_key = str(boot["send_key"])

    ledger_path = os.path.join(target, "ledger.json")
    if os.path.exists(ledger_path):
        summary["kept_existing"].append("ledger.json")
    else:
        empty = {"tasks": [],
                 "next": {r["id"]: 1 for r in config["roster"]},
                 "workers": {}}
        with open(ledger_path, "w", encoding="utf-8") as f:
            json.dump(empty, f, ensure_ascii=False, indent=2)
            f.write("\n")
        summary["installed"].append("ledger.json")
    for name, default in STATE_FILES.items():
        path = os.path.join(target, name)
        if os.path.exists(path):
            summary["kept_existing"].append(name)
        else:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(default, f, ensure_ascii=False)
                f.write("\n")
            summary["installed"].append(name)

    # hooks：脚本 + 定义 + prompt，路径占位符替换为实际目录
    for sub in ("scripts", "definitions"):
        os.makedirs(os.path.join(hooks_dir, sub), exist_ok=True)
    for name in HOOK_SCRIPTS:
        with open(os.path.join(pkg_dir, "hooks", name), encoding="utf-8") as f:
            text = render(f.read(), target, home)
        dst = os.path.join(hooks_dir, "scripts", name)
        tmp_src = dst + ".new"
        with open(tmp_src, "w", encoding="utf-8") as f:
            f.write(text)
        install_code_file(tmp_src, dst, summary)
        os.remove(tmp_src)
    for name in HOOK_DEFS:
        with open(os.path.join(pkg_dir, "hooks", "definitions", name), encoding="utf-8") as f:
            text = render(f.read(), target, home)
        dst = os.path.join(hooks_dir, "definitions", name)
        tmp_src = dst + ".new"
        with open(tmp_src, "w", encoding="utf-8") as f:
            f.write(text)
        install_code_file(tmp_src, dst, summary)
        os.remove(tmp_src)
    for name in HOOK_PROMPTS:
        with open(os.path.join(pkg_dir, "hooks", name), encoding="utf-8") as f:
            text = render(f.read(), target, home)
        dst = os.path.join(target, name)
        tmp_src = dst + ".new"
        with open(tmp_src, "w", encoding="utf-8") as f:
            f.write(text)
        install_code_file(tmp_src, dst, summary)
        os.remove(tmp_src)
    summary["warnings"].append(
        "hook 定义已写入 hooks/definitions/，请按运行环境的方式注册/启用"
        " musehub-reports-watch（5 秒）与 musehub-ledger-stale（60 秒）")

    # ---- 3. 健康检查 + 确认回传 ----
    base = config["musehub_url"]
    health_ok = True
    if args.skip_network:
        summary["health"] = {"skipped": True}
        health_ok = None
    else:
        try:
            # 瘦身 /health：只看 HTTP status，不依赖响应体字段；
            # direct 公网地址, http_json 走环境出口代理、HTTPS 正常校验。
            status, _ = http_json("GET", base + HEALTH_PATH, proxy=config["proxy"])
            summary["health"]["health"] = status
            health_ok = health_ok and status == 200
        except Exception as e:  # noqa: BLE001
            summary["health"]["health"] = f"{type(e).__name__}: {e}"
            health_ok = False
        try:
            status, payload = http_json("GET", base + REPORTS_PEEK_PATH,
                                        key=send_key, proxy=config["proxy"])
            summary["health"]["reports_peek"] = status
            summary["health"]["reports_count"] = len(payload.get("reports", []) or [])
            health_ok = health_ok and status == 200
        except Exception as e:  # noqa: BLE001
            summary["health"]["reports_peek"] = f"{type(e).__name__}: {e}"
            health_ok = False
        detail = ("installed to %s; health=%s; roster=%d; dashboard=false"
                  % (target, summary["health"], len(config["roster"])))
        try:
            status, _ = http_json("POST", base + CONFIRM_PATH,
                                  {"version": version, "ok": bool(health_ok),
                                   "detail": detail},
                                  key=send_key, proxy=config["proxy"])
            summary["confirm"] = {"status": status, "ok": bool(health_ok)}
        except Exception as e:  # noqa: BLE001
            summary["confirm"] = {"error": f"{type(e).__name__}: {e}",
                                  "ok": bool(health_ok)}
            summary["warnings"].append("确认回传失败，后台可能未显示已配置；"
                                        "网络恢复后重跑 install.py 即可（幂等）")
    summary["ok"] = health_ok is not False
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
