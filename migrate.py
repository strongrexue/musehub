#!/usr/bin/env python3
"""给每个技师的 profile 灌种子 cookie 并验证登录，写账号登记。

在新镜像容器里跑：
  docker exec musehub-test python3 /work/migrate.py
输入：/svcdata/profiles-seed/<worker-id>.json（种子，600）
      /svcdata/workers.json（技师代理）
输出：/svcdata/profiles/<worker-id>/（Chromium profile，登录态在里面）
      /svcdata/accounts.json（登记：{id, label, enabled, profile}，600）
成功后删除种子文件（cookie 不留盘）。
"""
import json
import os
import sys

from pw_engine import PlaywrightSender

DATA = os.environ.get("MUSEHUB_DATA", "/svcdata")
SEED_DIR = os.path.join(DATA, "profiles-seed")
PROFILES_ROOT = os.path.join(DATA, "profiles")
ACCOUNTS_FILE = os.path.join(DATA, "accounts.json")
WORKERS_FILE = os.path.join(DATA, "workers.json")
LOGIN_WAIT = int(os.environ.get("PMO_LOGIN_WAIT", "120"))


def load_workers():
    with open(WORKERS_FILE, encoding="utf-8") as f:
        return json.load(f)["workers"]


def main():
    sender = PlaywrightSender(login_wait=LOGIN_WAIT)
    workers = load_workers()
    # 已有登记先读进来：重试某一技师时不把已成功的登记抹掉。
    registry = {}
    if os.path.isfile(ACCOUNTS_FILE):
        try:
            with open(ACCOUNTS_FILE, encoding="utf-8") as f:
                for rec in json.load(f):
                    registry[rec.get("profile") or rec.get("id")] = rec
        except (OSError, ValueError, KeyError):
            pass
    ok = True
    for w in workers:
        wid = w["id"]
        label = w.get("label", wid)
        aid = w.get("account_id")
        seed_path = os.path.join(SEED_DIR, f"{wid}.json")
        if not os.path.isfile(seed_path):
            if wid in registry:
                print(f"{wid} {label}: already migrated, skip")
                continue
            print(f"{wid} {label}: no seed file, skip")
            ok = False
            continue
        with open(seed_path, encoding="utf-8") as f:
            seed = json.load(f)
        profile_dir = os.path.join(PROFILES_ROOT, wid)
        res = sender.test_login(
            profile_dir, w.get("proxy"),
            account_id=aid or seed.get("account_id"),
            seed_cookies=seed.get("cookies") or {},
            seed_expires=seed.get("cookies_exp") or {})
        print(f"{wid} {label}: test_login ok={res.get('ok')} "
              f"error={res.get('error') or ''} "
              f"detail={(res.get('detail') or '')[:120]} ms={res.get('ms')}")
        if res.get("ok"):
            registry[wid] = {"id": aid or seed.get("account_id") or wid,
                             "label": label, "profile": wid,
                             "enabled": True}
            os.unlink(seed_path)
        else:
            ok = False
    if registry:
        ordered = [registry[w["id"]] for w in workers if w["id"] in registry]
        tmp = ACCOUNTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ordered, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, ACCOUNTS_FILE)
        print(f"registry written: {len(ordered)} accounts")
    done = ok and len(registry) == len(workers)
    print("MIGRATE OK" if done else "MIGRATE INCOMPLETE")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
