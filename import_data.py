#!/usr/bin/env python3
"""把已有的账号台账 / 会话 / key 导入面板数据库。

用法：
    python import_data.py --src ./legacy --db ./panel.db

--src 目录下支持以下文件（存在即导入）：
    accounts.jsonl        每行 {"email":..,"uid":..,"balance":..,"google":..}
    accounts_*.jsonl      同上（批量注册工具产出的多份台账）
    sessions/*.json       每行 {"email":..,"cookies":[{"name","value","domain"}]}
    keys.jsonl            每行 {"email":..,"key":"ep_..."}
    keys_valid.jsonl      key 白名单（标记为有效）
    keys_dead.jsonl       key 黑名单（标记为失效）
"""
import argparse, glob, json, os, sys

ap = argparse.ArgumentParser()
ap.add_argument("--src", default="./legacy")
ap.add_argument("--db", default=os.environ.get("PG_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel.db")))
a = ap.parse_args()
os.environ["PG_DB"] = a.db
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as A

A.init_db()
SRC = a.src

status_map = {}
for name, st in (("keys_valid.jsonl", "ok"), ("keys_dead.jsonl", "dead")):
    f = os.path.join(SRC, name)
    if os.path.exists(f):
        for line in open(f, encoding="utf-8"):
            line = line.strip()
            if line:
                try:
                    status_map[json.loads(line)["key"]] = st
                except Exception:
                    pass


def ensure_account(email, balance=None, gemini=None, uid=None):
    row = A.q("SELECT * FROM accounts WHERE email=?", (email,), one=True)
    if row:
        return row["id"]
    return A.x("INSERT INTO accounts(email,uid,balance,gemini,status,created_at) VALUES(?,?,?,?,?,?)",
               (email, uid, balance or 0, gemini or 0, "ok", int(__import__("time").time())))


n_acc = n_sess = n_key = 0
for path in sorted(glob.glob(os.path.join(SRC, "accounts*.jsonl"))):
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        em = d.get("email")
        if not em:
            continue
        ensure_account(em, d.get("balance"), d.get("google"), d.get("uid"))
        n_acc += 1

for f in glob.glob(os.path.join(SRC, "sessions", "*.json")):
    try:
        d = json.load(open(f, encoding="utf-8"))
        em = d.get("email")
        if not em:
            continue
        row = A.q("SELECT id FROM accounts WHERE email=?", (em,), one=True)
        aid = row["id"] if row else ensure_account(em)
        A.x("UPDATE accounts SET cookies=? WHERE id=?", (json.dumps(d.get("cookies") or []), aid))
        n_sess += 1
    except Exception:
        pass

kf = os.path.join(SRC, "keys.jsonl")
if os.path.exists(kf):
    seen = set()
    for line in open(kf, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        k = d.get("key")
        if not k or k in seen:
            continue
        seen.add(k)
        row = A.q("SELECT id FROM accounts WHERE email=?", (d.get("email"),), one=True)
        try:
            A.x("INSERT OR IGNORE INTO keys(account_id,key,alias,status,created_at) VALUES(?,?,?,?,?)",
                (row["id"] if row else None, k, (d.get("email") or "").split("@")[0][:24],
                 status_map.get(k, "unknown"), int(__import__("time").time())))
            n_key += 1
        except Exception:
            pass

print(f"导入完成：账号 {n_acc} 条 · 会话 {n_sess} 个 · key {n_key} 条")
print("库内 key 状态:", A.q("SELECT status, COUNT(*) n FROM keys GROUP BY status"))
