#!/usr/bin/env python3
"""从 muse2api 的 accounts.json 里抽三个技师的 cookie，写种子文件（600）。

只在 NAS 主机上跑，cookie 不出 NAS、不打印。
用法：python3 extract_seed.py
输入：<旧 muse2api 数据目录>/accounts.json
      <musehub 数据目录>/workers.json
输出：./profiles-seed/<worker-id>.json
      每个文件 {"worker_id", "account_id", "label", "cookies", "cookies_exp"}
只打印每个技师的 cookie 数量和名字，不打印值。
"""
import json
import os

ACCOUNTS = os.environ.get("MUSE2API_ACCOUNTS", "./muse2api-data/accounts.json")
WORKERS = os.environ.get("MUSEHUB_WORKERS", "./musehub-data/workers.json")
OUTDIR = os.environ.get("SEED_OUTDIR", "./profiles-seed")


def main():
    with open(ACCOUNTS, encoding="utf-8") as f:
        accs = json.load(f)
    with open(WORKERS, encoding="utf-8") as f:
        workers = json.load(f)["workers"]
    by_id = {a.get("id"): a for a in accs if isinstance(a, dict)}
    os.makedirs(OUTDIR, exist_ok=True)
    for w in workers:
        wid = w["id"]
        aid = w.get("account_id")
        label = w.get("label", wid)
        acc = by_id.get(aid)
        if not acc:
            print(f"{wid} {label}: NO ACCOUNT for {aid}")
            continue
        cookies = acc.get("cookies") or {}
        expires = acc.get("cookies_exp") or {}
        out = {"worker_id": wid, "account_id": aid, "label": label,
               "cookies": cookies, "cookies_exp": expires}
        path = os.path.join(OUTDIR, f"{wid}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        print(f"{wid} {label}: seed written, {len(cookies)} cookies "
              f"({', '.join(sorted(cookies))})")


if __name__ == "__main__":
    main()
