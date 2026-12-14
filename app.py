#!/usr/bin/env python3
"""
Penguin Pool —— go.penguin.ooo 账号池管理面板 + OpenAI 兼容网关(MMSP 协议转换)

功能：
  · 账号池管理（单账号添加 / 批量导入 / 登录态维护）
  · API Key 管理（单条添加 / 批量导入 / 有效性校验 / 自动剔除失效）
  · 一键签到 / 批量签到 / 定时自动签到（会话过期可自动重新登录域名邮箱）
  · OpenAI 兼容接口：/v1/chat/completions、/v1/models（内部转 MMSP /api/v1/stream）
  · 余额与额度展示（Gemini 专用额度 / 通用余额）
  · 上游地址与错误详情对外不可见（只回 ref id，明细落本地日志）

开源：MIT License。配置全部走环境变量，无内置密钥。
"""
import hashlib
import hmac
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
import traceback
import uuid
from typing import Any, Optional

import requests
# 可选扩展点：本地部署可按需覆盖为真实实现
def pool_proxies(force: bool = False):
    return None


def PROXY_ON_ENABLED() -> bool:
    return False


def mark_proxy_bad(px) -> None:
    return None
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

# ────────────────────────────── 配置 ──────────────────────────────
BASE = os.environ.get("PG_BASE", "https://go.penguin.ooo")          # 上游（不对客户端暴露）
QY = os.environ.get("PG_QY", "https://qying.site")                   # OAuth 提供方
DB = os.environ.get("PG_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel.db"))
TOKEN = os.environ.get("PG_PANEL_TOKEN", "admin")                    # 面板登录令牌（默认 admin）
PORT = int(os.environ.get("PG_PANEL_PORT", "8810"))
GH_ID = os.environ.get("PG_GH_CLIENT_ID", "")
GH_SECRET = os.environ.get("PG_GH_SECRET", "")
GH_ALLOW = [u.strip().lower() for u in os.environ.get("PG_GH_ALLOW", "").split(",") if u.strip()]
PUBLIC_URL = os.environ.get("PG_PUBLIC_URL", "")
INVITE = os.environ.get("PG_INVITE", "")
MAIL_WORKER = os.environ.get("PG_MAIL_WORKER", "")                   # 可选：域名邮箱 Worker
MAIL_TOKEN = os.environ.get("PG_MAIL_TOKEN", "")
MAIL_DOMAINS = [d.strip() for d in os.environ.get("PG_MAIL_DOMAINS", "").split(",") if d.strip()]
OUTLOOK_INBOX = os.environ.get("PG_OUTLOOK_INBOX", "http://127.0.0.1:8791")   # Outlook 收信面板
OUTLOOK_PASS = os.environ.get("PG_OUTLOOK_PASS", "")
_RELOGIN_REASON = ""
_PWD_REASON = ""
DETAIL_LOG = os.environ.get("PG_DETAIL_LOG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "detail.log"))

MODELS = [
    "gemini-3.5-flash", "gemini-3.6-flash", "gemini-3.8-flash",
    "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.1-pro-preview",
    "gemini-4-argon", "gemini-4-hydrogen", "gemini-omni-1.2-flash",
]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

logging.basicConfig(filename=DETAIL_LOG, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
app = FastAPI(title="Penguin Pool", docs_url=None, redoc_url=None)
_lock = threading.Lock()


# ────────────────────────────── 存储 ──────────────────────────────
def db():
    conn = sqlite3.connect(DB, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_cols():
    c = db()
    try:
        acols = {r[1] for r in c.execute("PRAGMA table_info(accounts)").fetchall()}
        if acols and "last_alive" not in acols:
            c.execute("ALTER TABLE accounts ADD COLUMN last_alive INTEGER DEFAULT 0")
            c.commit()
    except Exception:
        pass
    cols = {r[1] for r in c.execute("PRAGMA table_info(gw_keys)").fetchall()}
    for name, ddl in (("rpm", "ALTER TABLE gw_keys ADD COLUMN rpm INTEGER DEFAULT 0"),
                      ("max_conc", "ALTER TABLE gw_keys ADD COLUMN max_conc INTEGER DEFAULT 0"),
                      ("pinned_key", "ALTER TABLE gw_keys ADD COLUMN pinned_key TEXT DEFAULT ''")):
        if name not in cols:
            try:
                c.execute(ddl)
            except Exception:
                pass
    c.commit()
    c.close()


def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS accounts(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE,
        uid TEXT,
        balance REAL DEFAULT 0,
        gemini REAL DEFAULT 0,
        status TEXT DEFAULT 'unknown',
        cookies TEXT,
        note TEXT,
        created_at INTEGER,
        checked_at INTEGER,
        checkin_date TEXT
    );
    CREATE TABLE IF NOT EXISTS keys(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER,
        key TEXT UNIQUE,
        alias TEXT,
        status TEXT DEFAULT 'unknown',
        created_at INTEGER,
        checked_at INTEGER,
        fail_count INTEGER DEFAULT 0,
        last_used INTEGER
    );
    CREATE TABLE IF NOT EXISTS settings(
        k TEXT PRIMARY KEY,
        v TEXT
    );
    CREATE TABLE IF NOT EXISTS checkin_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER,
        email TEXT,
        ts INTEGER,
        ok INTEGER,
        amount REAL,
        msg TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_keys_status ON keys(status);
    CREATE TABLE IF NOT EXISTS requests(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER,
        model TEXT,
        gw_key_id INTEGER,
        upstream_key_id INTEGER,
        ok INTEGER,
        status INTEGER,
        latency_ms INTEGER,
        prompt_tokens INTEGER DEFAULT 0,
        completion_tokens INTEGER DEFAULT 0,
        err_ref TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_req_ts ON requests(ts);
    CREATE TABLE IF NOT EXISTS gw_keys(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT UNIQUE,
        name TEXT,
        status TEXT DEFAULT 'active',
        created_at INTEGER,
        last_used INTEGER,
        use_count INTEGER DEFAULT 0,
        rpm INTEGER DEFAULT 0,
        max_conc INTEGER DEFAULT 0,
        pinned_key TEXT DEFAULT ''
    );
    """)
    c.commit()
    c.close()
    _ensure_cols()


def snapshot(tag="auto"):
    """删除类操作前自动备份数据库，最多保留最近 5 份。"""
    try:
        import glob as _g, shutil as _sh
        dst = DB + f".bak-{tag}-" + time.strftime("%m%d%H%M")
        _sh.copy2(DB, dst)
        for f in sorted(_g.glob(DB + ".bak-auto-*"))[:-5]:
            os.remove(f)
    except Exception:
        pass


def q(sql, args=(), one=False):
    c = db()
    rows = c.execute(sql, args).fetchall()
    c.close()
    out = [dict(r) for r in rows]
    return (out[0] if out else None) if one else out


def x(sql, args=()):
    c = db()
    cur = c.execute(sql, args)
    c.commit()
    rid = cur.lastrowid
    c.close()
    return rid


# ────────────────────────────── 鉴权 ──────────────────────────────
def _sign(v: str) -> str:
    return hmac.new(TOKEN.encode(), v.encode(), hashlib.sha256).hexdigest()


def authed(request: Request) -> bool:
    if not TOKEN:
        return False
    cookie = request.cookies.get("pg_auth") or ""
    hdr = request.headers.get("x-panel-token") or ""
    if hdr == TOKEN:
        return True
    return cookie == _sign("panel")


def guard(request: Request):
    if not authed(request):
        raise HTTPException(status_code=401, detail="unauthorized")


# ────────────────────────────── 上游交互 ──────────────────────────────


def platform_today() -> str:
    """上游按 UTC+8 计日，签到日期字段用它，避免与浏览器 UTC 日期错位。"""
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


def rid():
    return uuid.uuid4().hex[:12]


def sanitize(detail: str, ref: str) -> str:
    logging.warning("rid=%s detail=%s", ref, str(detail)[:800])
    return f"upstream_error (ref {ref})"


def mmsp_stream(key: str, model: str, prompt: str, max_tokens: int, temperature=None,
                timeout=(15, 600), use_proxy: bool = False):
    cfg: dict[str, Any] = {"max_tokens": max_tokens}
    if temperature is not None:
        cfg["temperature"] = temperature
    body = {"model": model,
            "messages": [{"role": "user", "content_items": [{"type": "text.done", "text": prompt}]}],
            "config": cfg}
    px = pool_proxies() if use_proxy else None
    return requests.post(BASE + "/api/v1/stream",
                         headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                  "Accept": "text/event-stream", "User-Agent": UA},
                         json=body, stream=True, timeout=timeout, proxies=px)


def iter_events(resp):
    for raw in resp.iter_lines():
        if not raw:
            continue
        line = raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else raw
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            yield {"event_type": "done"}
            return
        try:
            yield json.loads(data)
        except Exception:
            continue


def flatten(messages) -> str:
    parts = []
    for m in messages or []:
        role = m.get("role", "user")
        c = m.get("content")
        if isinstance(c, list):
            c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
        c = (c or "").strip()
        if not c:
            continue
        if role == "system":
            parts.append("【系统设定】" + c)
        elif role == "assistant":
            parts.append("【助手】" + c)
        else:
            parts.append(c if role == "user" else f"【{role}】{c}")
    return parts[0] if len(parts) == 1 else "\n\n".join(parts)


# ────────────────────────────── Key 池 ──────────────────────────────
def pick_key():
    row = q("SELECT * FROM keys WHERE status!='dead' ORDER BY RANDOM() LIMIT 1", one=True)
    return row


def key_candidates(gw: dict) -> list:
    """返回本次请求可用的上游 key 列表：绑定 key 优先，其后是全池随机。"""
    out = []
    pinned = (gw or {}).get("pinned_key") or ""
    if pinned:
        row = q("SELECT * FROM keys WHERE key=? AND status!='dead'", (pinned,), one=True)
        if row:
            out.append(row)
    for _ in range(6):
        row = pick_key()
        if row and all(r["id"] != row["id"] for r in out):
            out.append(row)
    return out


def mark_key_dead(kid: int, why=""):
    x("UPDATE keys SET status='dead', fail_count=fail_count+1, checked_at=? WHERE id=?", (int(time.time()), kid))
    logging.warning("key_dead id=%s why=%s", kid, why)


def probe_key(key: str):
    """探测上游 key，返回 (状态, 说明)。

    "ok"      key 可用
    "dead"    key 真失效（明确的 401/403 / invalid key）
    "unknown" 上游不可用（5xx / 超时）—— 不能据此判死
    """
    for use_proxy in (True, False):
        try:
            r = mmsp_stream(key, MODELS[0], "hi", 20, timeout=(10, 40), use_proxy=use_proxy)
            code = r.status_code
            body = "" if code == 200 else (r.text or "")[:300]
            r.close()
            if code == 200:
                return "ok", ""
            low = body.lower()
            if code in (401, 403) or "invalid" in low or "unauthorized" in low:
                return "dead", f"HTTP {code}"
            return "unknown", f"HTTP {code}: {body[:100]}"
        except requests.exceptions.RequestException as e:
            if not use_proxy:
                return "unknown", f"{type(e).__name__}"
            continue
    return "unknown", "unreachable"


# ────────────────────────────── 账号：签到 / 余额 ──────────────────────────────
def new_session(with_proxy: bool = True) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json"})
    return s




def s_from_cookies(cookies_json: Optional[str], use_proxy: bool = True):
    s = new_session(with_proxy=use_proxy)
    try:
        for c in json.loads(cookies_json or "[]"):
            s.cookies.set(c["name"], c["value"], domain=c.get("domain") or "")
    except Exception:
        pass
    return s


def refresh_balance(acc) -> dict:
    try:
        return _refresh_balance(acc, True)
    except requests.exceptions.RequestException:
        return _refresh_balance(acc, False)


def _refresh_balance(acc, use_proxy: bool) -> dict:
    s = s_from_cookies(acc.get("cookies"), use_proxy)
    r = s.get(BASE + "/api/me/balance", timeout=30)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code}
    d = r.json()
    gem = int(d.get("googleCreditUnits") or 0) / 1e12
    gen = int(d.get("accountUnits") or 0) / 1e12
    x("UPDATE accounts SET gemini=?, balance=?, status='ok' WHERE id=?", (gem, gen, acc["id"]))
    return {"ok": True, "gemini": gem, "balance": gen}


def do_checkin(acc) -> dict:
    try:
        return _do_checkin(acc, True)
    except requests.exceptions.RequestException:
        logging.warning("checkin via proxy failed, fallback to direct")
        return _do_checkin(acc, False)


def _do_checkin(acc, use_proxy: bool) -> dict:
    s = s_from_cookies(acc.get("cookies"), use_proxy)
    # 会话失效 → 尝试用域名邮箱自动重新登录
    if s.get(BASE + "/api/me/overview", timeout=30).status_code != 200:
        ck = relogin(acc["email"])
        if ck:
            x("UPDATE accounts SET cookies=?, status='ok' WHERE id=?", (json.dumps(ck), acc["id"]))
            acc = dict(acc); acc["cookies"] = json.dumps(ck)
            s = s_from_cookies(acc["cookies"])
            logging.info("relogin ok for %s", acc["email"])
    r = s.get(BASE + "/api/session", timeout=30)
    token = None
    if r.status_code == 200:
        token = (r.json() or {}).get("csrfToken")
    h = {"x-csrf-token": token} if token else {}
    r = s.post(BASE + "/api/me/daily-checkin", data="{}", headers=h, timeout=40)
    try:
        d = r.json()
    except Exception:
        d = {}
    ok = r.status_code == 200
    already = bool(d.get("alreadyClaimed"))
    today = str(d.get("date") or platform_today())
    if ok and already:
        msg, amount, credited = "该账号今日已签到，无需重复签到", 0, False
    elif ok:
        msg = "签到成功"
        amount = d.get("googleCreditAmount") or 0
        credited = True
        if d.get("generalAmount"):
            amount += d.get("generalAmount") or 0
    elif r.status_code == 401:
        msg, amount, credited = "登录态已失效，请用「导入账号 → 邮箱/密码」重新登录", 0, False
    else:
        msg, amount, credited = f"签到失败 HTTP {r.status_code}", 0, False
    if ok:
        x("UPDATE accounts SET checkin_date=?, checked_at=? WHERE id=?",
          (today, int(time.time()), acc["id"]))
    x("INSERT INTO checkin_log(account_id,email,ts,ok,amount,msg) VALUES(?,?,?,?,?,?)",
      (acc["id"], acc["email"], int(time.time()), 1 if ok else 0, amount, msg))
    return {"ok": ok, "already": already, "credited": credited,
            "amount": amount, "msg": msg, "date": today}


# ────────────────────────────── 自动重新登录（域名邮箱）──────────────────────────────
def _outlook_links(email: str, since_ms: int) -> list:
    """从 Outlook 收信面板取最近的 qying 登录链接。"""
    try:
        r = requests.post(OUTLOOK_INBOX + "/api/login", json={"password": OUTLOOK_PASS}, timeout=15)
        tok = (r.json() or {}).get("token")
        if not tok:
            return []
        h = {"X-Inbox-Token": tok}
        try:
            requests.post(OUTLOOK_INBOX + "/api/fetch", json={}, headers=h, timeout=40)
        except Exception:
            pass
        time.sleep(3)
        mails = (requests.get(OUTLOOK_INBOX + "/api/mails",
                              params={"email": email, "limit": 10}, headers=h, timeout=25).json() or {}).get("mails") or []
        out = []
        for m in mails:
            body = (m.get("body") or "") + " " + (m.get("preview") or "")
            mm = re.search(r"https://qying\.site/login/email-link\?token=[\w-]+", body)
            if mm:
                out.append(mm.group(0))
        return out
    except Exception as e:
        logging.warning("outlook fetch error %s", e)
        return []


def relogin_ex(email: str):
    """返回 (cookies|None, 失败原因)。原因用于前端精确提示。"""
    dom = email.split("@")[-1].lower()
    is_outlook = dom in ("outlook.com", "hotmail.com", "live.com")
    if dom in ("gmail.com", "googlemail.com"):
        return None, ("Gmail 需要在服务端配置 Gmail 应用专用密码（PG_GMAIL_USER / PG_GMAIL_PASS）才能自动收信，"
                      "未配置时请改用「Cookie 导入」")
    if not is_outlook and dom not in [d.lower() for d in MAIL_DOMAINS]:
        sup = "、".join(MAIL_DOMAINS) if MAIL_DOMAINS else "（未配置域名邮箱）"
        return None, f"该邮箱域名不在可自动收信列表内。支持：{sup}、outlook.com / hotmail.com / live.com"
    if is_outlook and not OUTLOOK_PASS:
        return None, "Outlook 收信面板未配置（PG_OUTLOOK_PASS），无法自动取信"
    ck = relogin(email)
    if ck:
        return ck, ""
    return None, _RELOGIN_REASON or "登录失败"


def relogin(email: str) -> Optional[list]:
    """会话过期后，用域名邮箱收魔术链接自动重登，返回新的 cookie 列表。"""
    global _RELOGIN_REASON
    dom = email.split("@")[-1].lower()
    is_outlook = dom in ("outlook.com", "hotmail.com", "live.com")
    if not is_outlook and not (MAIL_WORKER and MAIL_TOKEN and dom in [d.lower() for d in MAIL_DOMAINS]):
        return None
    if is_outlook and not OUTLOOK_PASS:
        logging.warning("outlook relogin 未配置 PG_OUTLOOK_PASS")
        return None
    s = new_session()
    try:
        r = s.get(f"{BASE}/api/auth/oauth/login" + (f"?invite={INVITE}" if INVITE else ""),
                  allow_redirects=False, timeout=40)
        authz = r.headers.get("location")
        if not authz:
            return None
        s.get(authz, timeout=40)
        r = s.get(f"{QY}/login", timeout=40)
        m = re.search(r'id="login-csrf"[^>]*value="([^"]+)"', r.text)
        if not m:
            return None
        csrf = m.group(1)
        r = s.post(f"{QY}/api/auth/email/login-link",
                   json={"email": email, "return_url": "", "turnstileToken": None},
                   headers={"x-csrf-token": csrf, "Origin": QY}, timeout=40)
        if r.status_code != 200:
            body = (r.text or "")[:200]
            logging.warning("relogin send-code failed %s %s", r.status_code, body)
            if "人机验证" in body or "turnstile" in body.lower():
                _RELOGIN_REASON = ("上游发信接口已启用 Turnstile 人机验证（返回“请完成人机验证”），"
                                   "纯接口方式发不出登录邮件，需要用浏览器登录或改用「Cookie 导入」")
            elif r.status_code == 502:
                _RELOGIN_REASON = "上游发信服务故障（502 发送登录邮件失败），等它恢复后会自动重试"
            else:
                _RELOGIN_REASON = f"上游拒绝发信（HTTP {r.status_code}）：{body[:80]}"
            return None
        t0 = int(time.time() * 1000)
        link = None
        for _ in range(24):
            time.sleep(5)
            try:
                if is_outlook:
                    links = _outlook_links(email, t0)
                    if links:
                        link = links[0]
                        break
                else:
                    d = requests.get(f"{MAIL_WORKER}/code", params={"to": email, "since": t0},
                                     headers={"Authorization": "Bearer " + MAIL_TOKEN}, timeout=25).json()
                    if d.get("ok") and d.get("link"):
                        link = d["link"]
                        break
            except Exception:
                continue
        if not link:
            _RELOGIN_REASON = "邮件已发出但没取到验证/登录链接（检查邮箱收信是否正常）"
            return None
        r = s.get(link, timeout=40)
        m1 = re.search(r'name="_csrf"[^>]*value="([^"]+)"', r.text)
        m2 = re.search(r'name="token"[^>]*value="([^"]+)"', r.text)
        if not (m1 and m2):
            return None
        s.post(f"{QY}/login/email-link", data={"_csrf": m1.group(1), "token": m2.group(1)},
               headers={"Origin": QY, "Referer": link}, timeout=40)
        r = s.get(authz, allow_redirects=False, timeout=40)
        cb = r.headers.get("location") or ""
        if not cb.startswith(BASE):
            return None
        s.get(cb, timeout=40)
        if s.get(BASE + "/api/me/overview", timeout=30).status_code != 200:
            return None
        return [{"name": c.name, "value": c.value, "domain": c.domain or ""} for c in s.cookies.jar]
    except Exception as e:
        logging.warning("relogin error %s", e)
        return None


def _save_session_account(email: str, ck: list) -> dict:
    """把新会话落到账号池，并顺手刷新额度。"""
    row = q("SELECT id FROM accounts WHERE email=?", (email,), one=True)
    if row:
        x("UPDATE accounts SET cookies=?, status='ok' WHERE id=?", (json.dumps(ck), row["id"]))
        aid = row["id"]
    else:
        aid = x("INSERT INTO accounts(email,status,cookies,created_at) VALUES(?,?,?,?)",
                (email, "ok", json.dumps(ck), int(time.time())))
    try:
        refresh_balance(q("SELECT * FROM accounts WHERE id=?", (aid,), one=True))
    except Exception:
        pass
    return {"ok": True, "id": aid, "msg": "登录成功，已导入账号池"}


def oauth_via_session(s: requests.Session) -> bool:
    """已持有 qying 登录态的 session，走一遍 penguin OAuth 拿到平台会话。"""
    r = s.get(f"{BASE}/api/auth/oauth/login" + (f"?invite={INVITE}" if INVITE else ""),
              allow_redirects=False, timeout=40)
    authz = r.headers.get("location")
    if not authz:
        return False
    r = s.get(authz, allow_redirects=False, timeout=40)
    cb = r.headers.get("location") or ""
    if not cb.startswith(BASE):
        # 已登录的 qying 会直接 302 回 callback
        r = s.get(authz, timeout=40)
        cb = r.headers.get("location") or cb
        if not cb.startswith(BASE):
            return False
    s.get(cb, timeout=40)
    return s.get(BASE + "/api/me/overview", timeout=30).status_code == 200


def parse_cookies(raw):
    """兼容多种 Cookie 导出格式：
    1) [{"name":..,"value":..,"domain":..}]      Cookie-Editor / 本面板导出
    2) {"a":"b","c":"d"}                          简单映射
    3) "a=b; c=d"                                 document.cookie / curl -b
    4) "sessionid=xxx; other=yyy"（含换行/空格混杂）
    """
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [{"name": k, "value": v, "domain": ""} for k, v in raw.items()]
    txt = (raw or "").strip()
    if not txt:
        return []
    try:
        d = json.loads(txt)
        return parse_cookies(d)
    except Exception:
        pass
    out = []
    for part in re.split(r"[;\n]+", txt):
        part = part.strip().strip("'\"")
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip().strip('"')
            if k and " " not in k and not k.startswith("{"):
                out.append({"name": k, "value": v, "domain": ""})
    return out


def login_with_code(email: str, code: str):
    """官方验证码登录：POST /api/auth/login/email {email, code}，成功后走 OAuth 换平台会话。

    返回 (cookies|None, 原因)
    """
    s = new_session()
    s.headers.update({"Origin": QY, "Referer": QY + "/"})
    try:
        r = s.post(f"{QY}/api/auth/login/email", json={"email": email, "code": code}, timeout=40)
        if r.status_code != 200:
            try:
                j = r.json()
            except Exception:
                j = {}
            msg = j.get("message") or f"HTTP {r.status_code}"
            if j.get("errors"):
                msg += "：" + "；".join(e.get("message", "") for e in j["errors"][:2])
            return None, f"验证码登录失败（{msg}）"
        if not oauth_via_session(s):
            return None, "验证码校验通过，但换取平台会话失败（可能该账号被限制）"
        return [{"name": c.name, "value": c.value, "domain": c.domain or ""} for c in s.cookies.jar], ""
    except Exception as e:
        logging.warning("login_with_code error %s", e)
        return None, f"请求异常：{type(e).__name__}"


def fetch_mail_code(email: str, since_ms: int, timeout: int = 90):
    """从自有邮箱渠道取 6 位验证码（域名邮箱走 Worker，Outlook 走收信面板）。"""
    dom = email.split("@")[-1].lower()
    deadline = time.time() + timeout
    is_outlook = dom in ("outlook.com", "hotmail.com", "live.com")
    if is_outlook and not OUTLOOK_PASS:
        return None, "Outlook 收信面板未配置，无法自动取验证码"
    if not is_outlook and not (MAIL_WORKER and MAIL_TOKEN and dom in [d.lower() for d in MAIL_DOMAINS]):
        return None, f"该域名不在可自动取信列表（{ '、'.join(MAIL_DOMAINS) or '未配置' }），请手动复制验证码"
    while time.time() < deadline:
        try:
            if is_outlook:
                for lk in _outlook_links(email, since_ms):
                    m = re.search(r"(\d{6})", lk)
                    if m:
                        return m.group(1), ""
                # 直接扫邮件正文里的 6 位数字
                r = requests.post(OUTLOOK_INBOX + "/api/login", json={"password": OUTLOOK_PASS}, timeout=15)
                tok = (r.json() or {}).get("token")
                if tok:
                    h = {"X-Inbox-Token": tok}
                    try:
                        requests.post(OUTLOOK_INBOX + "/api/fetch", json={}, headers=h, timeout=40)
                    except Exception:
                        pass
                    mails = (requests.get(OUTLOOK_INBOX + "/api/mails",
                                         params={"email": email, "limit": 5}, headers=h,
                                         timeout=25).json() or {}).get("mails") or []
                    for m in mails:
                        body = (m.get("body") or "") + " " + (m.get("preview") or "") + " " + (m.get("subject") or "")
                        c = re.search(r"(?<![0-9])(\d{6})(?![0-9])", body)
                        if c:
                            return c.group(1), ""
            else:
                d = requests.get(f"{MAIL_WORKER}/code", params={"to": email, "since": since_ms},
                                 headers={"Authorization": "Bearer " + MAIL_TOKEN}, timeout=25).json()
                if d.get("ok") and d.get("code"):
                    return str(d["code"]), ""
        except Exception:
            pass
        time.sleep(4)
    return None, "等待超时：邮箱里没有收到验证码（请先在官方页面点一次“获取验证码”）"


def login_password(username: str, password: str) -> Optional[list]:
    """官方密码登录：qying /api/auth/login/password → 再走 OAuth 换平台会话。"""
    global _PWD_REASON
    _PWD_REASON = ""
    s = new_session()
    s.headers.update({"Origin": QY, "Referer": QY + "/"})
    try:
        r = s.post(f"{QY}/api/auth/login/password",
                   json={"username": username, "password": password}, timeout=40)
        if r.status_code != 200:
            try:
                j = r.json()
            except Exception:
                j = {}
            msg = j.get("message") or f"HTTP {r.status_code}"
            code = j.get("code") or ""
            logging.warning("password login failed for %s: %s %s", username, r.status_code, msg)
            if code == "CAPTCHA_REQUIRED" or "人机验证" in msg:
                _PWD_REASON = "官方密码登录要求人机验证，纯接口过不去 → 请改用「验证码登录」或「Cookie 导入」"
            elif "密码错误" in msg or "用户名" in msg:
                _PWD_REASON = f"账号或密码错误（上游原话：{msg}）"
            elif r.status_code == 429:
                _PWD_REASON = "触发频率限制，请稍后再试"
            else:
                _PWD_REASON = f"上游拒绝（HTTP {r.status_code}）：{msg}"
            return None
        if not oauth_via_session(s):
            _PWD_REASON = "密码校验通过，但换取平台会话失败（账号可能被限制）"
            return None
        return [{"name": c.name, "value": c.value, "domain": c.domain or ""} for c in s.cookies.jar]
    except Exception as e:
        logging.warning("password login error %s", e)
        return None


# ────────────────────────────── 面板 API ──────────────────────────────
def _set_auth_cookie(resp):
    resp.set_cookie("pg_auth", _sign("panel"), max_age=7 * 86400, httponly=True, samesite="lax")


@app.get("/api/auth_mode")
def api_auth_mode():
    return {"token": True, "github": bool(GH_ID and GH_SECRET)}


@app.post("/api/login")
async def api_login(request: Request):
    body = await request.json()
    if not TOKEN or body.get("token") != TOKEN:
        raise HTTPException(status_code=401, detail="令牌错误")
    resp = JSONResponse({"ok": True})
    _set_auth_cookie(resp)
    return resp


@app.get("/oauth/github/login")
def oauth_github_login(request: Request):
    if not (GH_ID and GH_SECRET):
        raise HTTPException(400, "未配置 GitHub OAuth")
    base = PUBLIC_URL or str(request.base_url).rstrip("/")
    state = hmac.new(TOKEN.encode(), str(int(time.time())).encode(), hashlib.sha256).hexdigest()[:24]
    url = ("https://github.com/login/oauth/authorize"
           f"?client_id={GH_ID}&redirect_uri={base}/oauth/github/callback"
           f"&scope=read:user&state={state}")
    from fastapi.responses import RedirectResponse
    resp = RedirectResponse(url)
    resp.set_cookie("pg_state", state, max_age=600, httponly=True, samesite="lax")
    return resp


@app.get("/oauth/github/callback")
def oauth_github_callback(request: Request, code: str = "", state: str = ""):
    from fastapi.responses import RedirectResponse
    if not (GH_ID and GH_SECRET) or not code:
        raise HTTPException(400, "参数错误")
    if state != (request.cookies.get("pg_state") or ""):
        raise HTTPException(400, "state 校验失败")
    try:
        r = requests.post("https://github.com/login/oauth/access_token",
                          headers={"Accept": "application/json"},
                          data={"client_id": GH_ID, "client_secret": GH_SECRET, "code": code}, timeout=25)
        at = (r.json() or {}).get("access_token")
        if not at:
            raise HTTPException(401, "换取 token 失败")
        u = requests.get("https://api.github.com/user",
                         headers={"Authorization": f"Bearer {at}", "Accept": "application/vnd.github+json"},
                         timeout=20).json()
        login_name = (u.get("login") or "").lower()
        if GH_ALLOW and login_name not in GH_ALLOW:
            raise HTTPException(403, f"账号 {login_name} 不在白名单")
        logging.info("oauth login ok user=%s", login_name)
        resp = RedirectResponse("/")
        _set_auth_cookie(resp)
        return resp
    except HTTPException:
        raise
    except Exception as e:
        logging.warning("oauth error %s", e)
        raise HTTPException(500, "OAuth 登录失败")


@app.get("/api/overview")
def api_overview(request: Request):
    guard(request)
    accs = q("SELECT * FROM accounts")
    keys = q("SELECT status, COUNT(*) n FROM keys GROUP BY status")
    kmap = {r["status"]: r["n"] for r in keys}
    return {
        "accounts": len(accs),
        "keys_total": sum(kmap.values()),
        "keys_ok": kmap.get("ok", 0),
        "keys_dead": kmap.get("dead", 0),
        "gemini_total": round(sum(a["gemini"] or 0 for a in accs), 2),
        "balance_total": round(sum(a["balance"] or 0 for a in accs), 2),
        "checked_today": len([a for a in accs if a["checkin_date"] == platform_today()]),
        "today": platform_today(),
        "models": MODELS,
    }


@app.get("/api/accounts")
def api_accounts(request: Request, qs: str = "", status: str = "", page: int = 1, size: int = 50):
    guard(request)
    where, args = [], []
    if qs:
        where.append("email LIKE ?")
        args.append(f"%{qs}%")
    if status == "ok":
        where.append("checkin_date=?")
        args.append(platform_today())
    elif status == "pending":
        where.append("(checkin_date IS NULL OR checkin_date!=?) AND cookies!='[]'")
        args.append(platform_today())
    elif status == "keyonly":
        where.append("cookies='[]'")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    total = q(f"SELECT COUNT(*) n FROM accounts {w}", tuple(args), one=True)["n"]
    page = max(1, page)
    items = q(f"SELECT * FROM accounts {w} ORDER BY id DESC LIMIT ? OFFSET ?",
              tuple(args) + (size, (page - 1) * size))
    return {"ok": True, "total": total, "page": page, "size": size, "items": items,
            "today": platform_today()}


@app.post("/api/accounts/batch")
async def api_accounts_batch(request: Request):
    """批量删除：{"ids":[...]}"""
    guard(request)
    b = await request.json()
    ids = [int(i) for i in (b.get("ids") or [])]
    if ids:
        snapshot("batchdel")
    for i in ids:
        x("DELETE FROM keys WHERE account_id=?", (i,))
        x("DELETE FROM accounts WHERE id=?", (i,))
    return {"ok": True, "deleted": len(ids)}


@app.get("/api/models")
def api_models(request: Request):
    guard(request)
    rows = q("SELECT model, COUNT(*) n, SUM(ok) ok FROM requests GROUP BY model")
    used = {r["model"]: {"n": r["n"], "ok": r["ok"] or 0} for r in rows}
    return {"ok": True, "models": [{"id": m, **used.get(m, {"n": 0, "ok": 0})} for m in MODELS]}


@app.post("/api/accounts")
async def api_account_add(request: Request):
    guard(request)
    b = await request.json()
    email = (b.get("email") or "").strip()
    if not email:
        raise HTTPException(400, "email 必填")
    cookies = json.dumps(b.get("cookies") or [])
    try:
        aid = x("INSERT INTO accounts(email,uid,status,cookies,note,created_at) VALUES(?,?,?,?,?,?)",
                (email, b.get("uid"), "pending" if not b.get("cookies") else "ok",
                 cookies, b.get("note"), int(time.time())))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "账号已存在")
    key = (b.get("key") or "").strip()
    if key:
        x("INSERT OR IGNORE INTO keys(account_id,key,alias,status,created_at) VALUES(?,?,?,?,?)",
          (aid, key, email.split("@")[0], "unknown", int(time.time())))
    return {"ok": True, "id": aid}


@app.post("/api/accounts/import")
async def api_accounts_import(request: Request):
    """支持 JSONL（email/key/cookies）或纯 key 列表。"""
    guard(request)
    b = await request.json()
    text = b.get("text") or ""
    added = skipped = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            if line.startswith("{"):
                d = json.loads(line)
                email = d.get("email") or ("import-" + hashlib.md5(line.encode()).hexdigest()[:8])
                key = d.get("key")
                cookies = json.dumps(d.get("cookies") or [])
            elif line.startswith("ep_"):
                email = "import-" + hashlib.md5(line.encode()).hexdigest()[:10]
                key = line
                cookies = "[]"
            else:
                continue
            aid = x("INSERT OR IGNORE INTO accounts(email,status,cookies,created_at) VALUES(?,?,?,?)",
                    (email, "ok" if cookies != "[]" else "keyonly", cookies, int(time.time())))
            row = q("SELECT id FROM accounts WHERE email=?", (email,), one=True)
            if key:
                x("INSERT OR IGNORE INTO keys(account_id,key,alias,status,created_at) VALUES(?,?,?,?,?)",
                  (row["id"], key, email.split("@")[0], "unknown", int(time.time())))
            added += 1
        except Exception:
            skipped += 1
    return {"ok": True, "added": added, "skipped": skipped}


@app.post("/api/accounts/login_password")
async def api_account_login_password(request: Request):
    """官方密码登录导入：{"username":"...","password":"...","email":"可选"}"""
    guard(request)
    b = await request.json()
    u = (b.get("username") or "").strip()
    pw = b.get("password") or ""
    if not u or not pw:
        raise HTTPException(400, "用户名和密码必填")
    ck = login_password(u, pw)
    if not ck:
        return {"ok": False, "msg": _PWD_REASON or "登录失败（未知原因，详见本地日志）"}
    email = (b.get("email") or u).strip()
    row = q("SELECT id FROM accounts WHERE email=?", (email,), one=True)
    if row:
        x("UPDATE accounts SET cookies=?, status='ok' WHERE id=?", (json.dumps(ck), row["id"]))
        aid = row["id"]
    else:
        aid = x("INSERT INTO accounts(email,status,cookies,created_at) VALUES(?,?,?,?)",
                (email, "ok", json.dumps(ck), int(time.time())))
    try:
        refresh_balance(q("SELECT * FROM accounts WHERE id=?", (aid,), one=True))
    except Exception:
        pass
    return {"ok": True, "id": aid, "msg": "登录成功，已导入"}


@app.post("/api/accounts/login_code")
async def api_account_login_code(request: Request):
    """手动填验证码登录：{"email":"...","code":"123456"}"""
    guard(request)
    b = await request.json()
    email = (b.get("email") or "").strip()
    code = (b.get("code") or "").strip()
    if not email or not code:
        raise HTTPException(400, "邮箱和验证码必填")
    ck, why = login_with_code(email, code)
    if not ck:
        return {"ok": False, "msg": why}
    return _save_session_account(email, ck)


@app.post("/api/accounts/watch_code")
async def api_account_watch_code(request: Request):
    """自动等邮箱验证码并登录：{"email":"...","timeout":90}"""
    guard(request)
    b = await request.json()
    email = (b.get("email") or "").strip()
    if not email:
        raise HTTPException(400, "邮箱必填")
    tmo = int(b.get("timeout") or 90)
    since = int(time.time() * 1000)
    code, why = fetch_mail_code(email, since, timeout=tmo)
    if not code:
        return {"ok": False, "msg": why}
    ck, why2 = login_with_code(email, code)
    if not ck:
        return {"ok": False, "msg": f"已取到验证码 {code}，但{why2}"}
    res = _save_session_account(email, ck)
    res["code"] = code
    return res


@app.post("/api/accounts/login_cookie")
async def api_account_login_cookie(request: Request):
    """Cookie 导入：{"email":"...","cookies":"[{\"name\":..,\"value\":..}]" 或 字符串}"""
    guard(request)
    b = await request.json()
    email = (b.get("email") or "").strip()
    raw = b.get("cookies")
    if not email or not raw:
        raise HTTPException(400, "邮箱和 Cookie 必填")
    raw = parse_cookies(raw)
    row = q("SELECT id FROM accounts WHERE email=?", (email,), one=True)
    if row:
        x("UPDATE accounts SET cookies=?, status='ok' WHERE id=?", (json.dumps(raw), row["id"]))
        aid = row["id"]
    else:
        aid = x("INSERT INTO accounts(email,status,cookies,created_at) VALUES(?,?,?,?)",
                (email, "ok", json.dumps(raw), int(time.time())))
    if not raw:
        raise HTTPException(400, "Cookie 解析后为空，请检查格式")
    acc = q("SELECT * FROM accounts WHERE id=?", (aid,), one=True)
    ok = False
    try:
        ok = bool(refresh_balance(acc).get("ok"))
    except Exception:
        pass
    return {"ok": True, "id": aid, "valid": ok, "count": len(raw),
            "msg": ("Cookie 有效，已导入（%d 条）" % len(raw)) if ok
                   else ("已保存 %d 条 Cookie，但校验失败：登录态可能已过期或不是 go.penguin.ooo 的 Cookie" % len(raw))}


@app.post("/api/accounts/send_link")
async def api_account_send_link(request: Request):
    """官方邮箱链接登录：发送登录邮件并自动取信完成登录。"""
    guard(request)
    b = await request.json()
    email = (b.get("email") or "").strip()
    if not email:
        raise HTTPException(400, "邮箱必填")
    ck, why = relogin_ex(email)
    if not ck:
        return {"ok": False, "msg": why}
    row = q("SELECT id FROM accounts WHERE email=?", (email,), one=True)
    if row:
        x("UPDATE accounts SET cookies=?, status='ok' WHERE id=?", (json.dumps(ck), row["id"]))
        aid = row["id"]
    else:
        aid = x("INSERT INTO accounts(email,status,cookies,created_at) VALUES(?,?,?,?)",
                (email, "ok", json.dumps(ck), int(time.time())))
    try:
        refresh_balance(q("SELECT * FROM accounts WHERE id=?", (aid,), one=True))
    except Exception:
        pass
    return {"ok": True, "id": aid, "msg": "登录成功，已导入"}


@app.delete("/api/accounts/{aid}")
def api_account_del(aid: int, request: Request):
    guard(request)
    snapshot("del")
    x("DELETE FROM keys WHERE account_id=?", (aid,))
    x("DELETE FROM accounts WHERE id=?", (aid,))
    return {"ok": True}


@app.post("/api/accounts/{aid}/refresh")
def api_account_refresh(aid: int, request: Request):
    guard(request)
    acc = q("SELECT * FROM accounts WHERE id=?", (aid,), one=True)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, **refresh_balance(acc)}


@app.post("/api/accounts/{aid}/checkin")
def api_account_checkin(aid: int, request: Request):
    guard(request)
    acc = q("SELECT * FROM accounts WHERE id=?", (aid,), one=True)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies") or acc["cookies"] == "[]":
        return {"ok": False, "msg": "该账号只有 API Key，没有登录态，无法签到（请先用邮箱链接/密码/Cookie 登录导入）"}
    res = do_checkin(acc)
    try:
        refresh_balance(acc)
    except Exception:
        pass
    return {"ok": True, **res}


@app.post("/api/accounts/keepalive")
def api_accounts_keepalive(request: Request):
    """会话保活：对有 cookie 的账号发一次轻量请求，维持会话并标记是否还活着。"""
    guard(request)
    accs = q("SELECT * FROM accounts WHERE cookies IS NOT NULL AND cookies!='[]'")
    ok = fail = 0
    dead = []
    for a in accs:
        try:
            s = s_from_cookies(a["cookies"], use_proxy=False)
            r = s.get(BASE + "/api/me/overview", timeout=20)
            if r.status_code == 200:
                ok += 1
                x("UPDATE accounts SET last_alive=?, status='ok' WHERE id=?",
                  (int(time.time()), a["id"]))
            else:
                fail += 1
                dead.append(a["email"])
                x("UPDATE accounts SET last_alive=0 WHERE id=?", (a["id"],))
        except Exception:
            fail += 1
        time.sleep(0.6)
    return {"ok": True, "alive": ok, "dead": fail, "total": len(accs),
            "dead_list": dead[:20]}


@app.post("/api/accounts/refresh_all")
def api_accounts_refresh_all(request: Request):
    """批量刷新所有有会话账号的额度。"""
    guard(request)
    accs = q("SELECT * FROM accounts WHERE cookies IS NOT NULL AND cookies!='[]' AND status!='keyonly'")
    ok = fail = 0
    for a in accs:
        try:
            r = refresh_balance(a)
            ok += 1 if r.get("ok") else 0
            fail += 0 if r.get("ok") else 1
        except Exception:
            fail += 1
        time.sleep(0.4)
    return {"ok": True, "success": ok, "fail": fail, "total": len(accs)}


@app.post("/api/checkin/all")
def api_checkin_all(request: Request):
    guard(request)
    accs = q("SELECT * FROM accounts WHERE cookies IS NOT NULL AND cookies!='[]' AND status!='keyonly'")
    ok = fail = already = 0
    for a in accs:
        try:
            r = do_checkin(a)
            if r["ok"]:
                ok += 1
                already += 1 if r.get("already") else 0
            else:
                fail += 1
        except Exception:
            fail += 1
        time.sleep(1.2)
    return {"ok": True, "success": ok, "fail": fail, "already": already, "total": len(accs)}


@app.get("/api/checkin/logs")
def api_checkin_logs(request: Request, limit: int = 100):
    guard(request)
    return {"ok": True, "items": q("SELECT * FROM checkin_log ORDER BY id DESC LIMIT ?", (limit,))}


@app.get("/api/keys")
def api_keys(request: Request):
    guard(request)
    return {"ok": True, "items": q("SELECT id,account_id,key,alias,status,fail_count,created_at,checked_at FROM keys ORDER BY id DESC")}


@app.post("/api/keys")
async def api_key_add(request: Request):
    guard(request)
    b = await request.json()
    key = (b.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "key 必填")
    ok, _ = probe_key(key)
    try:
        x("INSERT INTO keys(account_id,key,alias,status,created_at,checked_at) VALUES(?,?,?,?,?,?)",
          (b.get("account_id"), key, b.get("alias"), "ok" if ok else "dead", int(time.time()), int(time.time())))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "key 已存在")
    return {"ok": True, "valid": ok}


@app.post("/api/keys/import")
async def api_keys_import(request: Request):
    guard(request)
    b = await request.json()
    text = b.get("text") or ""
    added = dup = dead = 0
    for line in re.split(r"[\s,]+", text):
        line = line.strip()
        if not line.startswith("ep_"):
            continue
        if q("SELECT id FROM keys WHERE key=?", (line,), one=True):
            dup += 1
            continue
        ok, _ = probe_key(line)
        if not ok:
            dead += 1
        x("INSERT OR IGNORE INTO keys(key,status,created_at,checked_at) VALUES(?,?,?,?)",
          (line, "ok" if ok else "dead", int(time.time()), int(time.time())))
        added += 1
    return {"ok": True, "added": added, "duplicate": dup, "invalid": dead}


@app.post("/api/keys/{kid}/validate")
def api_key_validate(kid: int, request: Request):
    guard(request)
    row = q("SELECT * FROM keys WHERE id=?", (kid,), one=True)
    if not row:
        raise HTTPException(404, "key 不存在")
    ok, why = probe_key(row["key"])
    x("UPDATE keys SET status=?, checked_at=? WHERE id=?", ("ok" if ok else "dead", int(time.time()), kid))
    return {"ok": True, "valid": ok}


@app.post("/api/keys/validate_all")
def api_keys_validate_all(request: Request):
    guard(request)
    rows = q("SELECT id,key FROM keys")   # 连 dead 一起复验，避免误判后救不回来
    ok = dead = unknown = 0
    for r in rows:
        st, _why = probe_key(r["key"])
        if st == "ok":
            x("UPDATE keys SET status='ok', checked_at=? WHERE id=?", (int(time.time()), r["id"])); ok += 1
        elif st == "dead":
            x("UPDATE keys SET status='dead', checked_at=? WHERE id=?", (int(time.time()), r["id"])); dead += 1
        else:
            x("UPDATE keys SET checked_at=? WHERE id=?", (int(time.time()), r["id"])); unknown += 1
    return {"ok": True, "valid": ok, "invalid": dead, "unknown": unknown}


@app.delete("/api/keys/{kid}")
def api_key_del(kid: int, request: Request):
    guard(request)
    x("DELETE FROM keys WHERE id=?", (kid,))
    return {"ok": True}


# ────────────────────────────── OpenAI 兼容层 ──────────────────────────────
def oa_usage(u):
    p = int(u.get("prompt_tokens") or 0)
    c = int(u.get("response_tokens") or 0)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def log_req(model, gw_id, up_id, ok, status, latency_ms, usage, ref=None):
    try:
        x("INSERT INTO requests(ts,model,gw_key_id,upstream_key_id,ok,status,latency_ms,prompt_tokens,completion_tokens,err_ref)"
          " VALUES(?,?,?,?,?,?,?,?,?,?)",
          (int(time.time()), model, gw_id, up_id, 1 if ok else 0, status, latency_ms,
           (usage or {}).get("prompt_tokens", 0), (usage or {}).get("completion_tokens", 0), ref))
    except Exception:
        pass


_rl: dict[int, list] = {}          # key_id -> [ts...]
_conc: dict[int, int] = {}         # key_id -> 当前并发
_rl_lock = threading.Lock()


def rl_check(gw: dict) -> Optional[tuple]:
    """返回 (ok, retry_after) ；rpm=0 表示不限制。"""
    kid = gw.get("id")
    if not kid:
        return True, 0
    rpm = int(gw.get("rpm") or 0)
    conc = int(gw.get("max_conc") or 0)
    with _rl_lock:
        if conc:
            if _conc.get(kid, 0) >= conc:
                return False, 1
        if rpm:
            now = time.time()
            arr = [t for t in _rl.get(kid, []) if now - t < 60]
            if len(arr) >= rpm:
                return False, max(1, int(60 - (now - arr[0])) + 1)
            arr.append(now)
            _rl[kid] = arr
        _conc[kid] = _conc.get(kid, 0) + 1
    return True, 0


def rl_release(gw: dict):
    kid = gw.get("id")
    if not kid:
        return
    with _rl_lock:
        _conc[kid] = max(0, _conc.get(kid, 1) - 1)


def gw_auth(request: Request) -> Optional[dict]:
    """校验调用方是否持有本服务签发的网关密钥。
    一条都没创建时放行（便于内网直连），创建后强制校验。"""
    rows = q("SELECT * FROM gw_keys WHERE status='active'")
    if not rows:
        return {"id": None}
    auth = (request.headers.get("authorization") or "").strip()
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else auth.strip()
    for r in rows:
        if hmac.compare_digest(r["key"], token):
            x("UPDATE gw_keys SET last_used=?, use_count=use_count+1 WHERE id=?", (int(time.time()), r["id"]))
            return r
    return None


@app.get("/api/upstream_health")
def api_upstream_health(request: Request):
    """探测上游可用性（对客户端隐藏具体地址，只回状态）。"""
    guard(request)
    t0 = time.time()
    try:
        r = requests.get(BASE + "/api/v1/models", headers={"User-Agent": UA}, timeout=12)
        code = r.status_code
    except Exception as e:
        return {"ok": False, "status": "unreachable", "ms": int((time.time() - t0) * 1000)}
    state = "up" if code in (200, 401) else "down"
    return {"ok": state == "up", "status": state, "code": code, "ms": int((time.time() - t0) * 1000)}


@app.get("/api/stats")
def api_stats(request: Request, hours: int = 24):
    guard(request)
    now = int(time.time())
    since = now - hours * 3600
    rows = q("SELECT * FROM requests WHERE ts>=? ORDER BY ts", (since,))
    tot = len(rows)
    ok = len([r for r in rows if r["ok"]])
    ptok = sum(r["prompt_tokens"] or 0 for r in rows)
    ctok = sum(r["completion_tokens"] or 0 for r in rows)
    lat = [r["latency_ms"] for r in rows if r["latency_ms"]]
    buckets = {}
    for r in rows:
        h = time.strftime("%m-%d %H:00", time.localtime(r["ts"] - r["ts"] % 3600))
        b = buckets.setdefault(h, {"n": 0, "tok": 0})
        b["n"] += 1
        b["tok"] += (r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0)
    series = [{"t": k, **v} for k, v in sorted(buckets.items())]
    models = {}
    for r in rows:
        models[r["model"]] = models.get(r["model"], 0) + 1
    return {"ok": True, "total": tot, "success": ok, "fail": tot - ok,
            "success_rate": round(ok / tot * 100, 1) if tot else 0,
            "prompt_tokens": ptok, "completion_tokens": ctok,
            "avg_latency": int(sum(lat) / len(lat)) if lat else 0,
            "series": series, "models": sorted(models.items(), key=lambda x: -x[1]),
            "hours": hours}


@app.get("/api/health/keys")
def api_health_keys(request: Request, hours: int = 24):
    """按上游 key 维度统计最近 N 小时的成败与延迟，并关联 new-api 渠道名。"""
    guard(request)
    since = int(time.time()) - hours * 3600
    rows = q("SELECT * FROM keys ORDER BY id")
    out = []
    for k in rows:
        st = q("""SELECT COUNT(*) n, SUM(ok) ok, AVG(latency_ms) lat, MAX(ts) last
                  FROM requests WHERE upstream_key_id=? AND ts>=?""",
               (k["id"], since), one=True) or {}
        n = st.get("n") or 0
        okn = st.get("ok") or 0
        fail_ts = q("""SELECT MAX(ts) t FROM requests WHERE upstream_key_id=? AND ok=0 AND ts>=?""",
                    (k["id"], since), one=True) or {}
        gw = q("SELECT name FROM gw_keys WHERE pinned_key=?", (k["key"],), one=True)
        out.append({
            "id": k["id"], "key": k["key"], "alias": k["alias"] or "",
            "status": k["status"], "channel": (gw or {}).get("name") or "",
            "req": n, "ok": okn, "fail": n - okn,
            "rate": round(okn / n * 100, 1) if n else None,
            "lat": int(st.get("lat") or 0),
            "last_used": st.get("last") or 0,
            "last_fail": fail_ts.get("t") or 0,
        })
    return {"ok": True, "hours": hours, "items": out}


@app.get("/api/health/timeline")
def api_health_timeline(request: Request, hours: int = 24):
    """整站按小时的成功率曲线 + 上游可用性探测结果。"""
    guard(request)
    now = int(time.time())
    since = now - hours * 3600
    rows = q("SELECT ts, ok, latency_ms FROM requests WHERE ts>=? ORDER BY ts", (since,))
    buckets = {}
    for r in rows:
        h = time.strftime("%m-%d %H:00", time.localtime(r["ts"] - r["ts"] % 3600))
        b = buckets.setdefault(h, {"n": 0, "ok": 0, "lat": []})
        b["n"] += 1
        b["ok"] += 1 if r["ok"] else 0
        if r["latency_ms"]:
            b["lat"].append(r["latency_ms"])
    series = []
    for h in sorted(buckets):
        b = buckets[h]
        series.append({"t": h, "n": b["n"], "ok": b["ok"],
                       "rate": round(b["ok"] / b["n"] * 100) if b["n"] else 0,
                       "lat": int(sum(b["lat"]) / len(b["lat"])) if b["lat"] else 0})
    return {"ok": True, "series": series, "hours": hours}


@app.get("/api/requests")
def api_requests(request: Request, page: int = 1, size: int = 30, model: str = "", only_fail: int = 0):
    guard(request)
    where, args = [], []
    if model:
        where.append("model=?")
        args.append(model)
    if only_fail:
        where.append("ok=0")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    total = q(f"SELECT COUNT(*) n FROM requests {w}", tuple(args), one=True)["n"]
    page = max(1, page)
    items = q(f"SELECT * FROM requests {w} ORDER BY id DESC LIMIT ? OFFSET ?",
              tuple(args) + (size, (page - 1) * size))
    return {"ok": True, "total": total, "page": page, "size": size, "items": items,
            "today": platform_today()}


def setting_get(k: str, default: str = "") -> str:
    row = q("SELECT v FROM settings WHERE k=?", (k,), one=True)
    return row["v"] if row else default


def setting_set(k: str, v: str):
    x("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=?", (k, v, v))




@app.get("/api/gwkeys")
def api_gwkeys(request: Request):
    guard(request)
    return {"ok": True, "items": q("SELECT * FROM gw_keys ORDER BY id DESC")}


@app.post("/api/gwkeys")
async def api_gwkey_add(request: Request):
    guard(request)
    b = await request.json()
    name = (b.get("name") or "default").strip()[:40]
    key = "sk-pg-" + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    kid = x("INSERT INTO gw_keys(key,name,status,created_at) VALUES(?,?,?,?)",
            (key, name, "active", int(time.time())))
    return {"ok": True, "id": kid, "key": key}


@app.patch("/api/gwkeys/{kid}")
async def api_gwkey_patch(kid: int, request: Request):
    """调整限流：{"rpm":60,"max_conc":5}，0 表示不限"""
    guard(request)
    b = await request.json()
    fields, args = [], []
    if "rpm" in b:
        fields.append("rpm=?"); args.append(int(b["rpm"] or 0))
    if "max_conc" in b:
        fields.append("max_conc=?"); args.append(int(b["max_conc"] or 0))
    if "name" in b:
        fields.append("name=?"); args.append(str(b["name"])[:40])
    if "pinned_key" in b:
        fields.append("pinned_key=?"); args.append(str(b["pinned_key"] or ""))
    if fields:
        args.append(kid)
        x(f"UPDATE gw_keys SET {','.join(fields)} WHERE id=?", tuple(args))
    return {"ok": True}


@app.get("/api/usage/accounts")
def api_usage_accounts(request: Request, hours: int = 24 * 7):
    guard(request)
    since = int(time.time()) - hours * 3600
    rows = q("""SELECT a.id, a.email, a.gemini, COUNT(r.id) n, SUM(r.ok) ok,
                       SUM(r.prompt_tokens+r.completion_tokens) tok, MAX(r.ts) last_ts
                FROM requests r
                JOIN keys k ON k.id = r.upstream_key_id
                JOIN accounts a ON a.id = k.account_id
                WHERE r.ts >= ?
                GROUP BY a.id ORDER BY n DESC""", (since,))
    return {"ok": True, "hours": hours, "items": rows}


@app.get("/api/export/requests.csv")
def api_export_requests(request: Request, hours: int = 24 * 7, token: str = ""):
    if token == TOKEN:
        pass
    else:
        guard(request)
    since = int(time.time()) - hours * 3600
    rows = q("SELECT * FROM requests WHERE ts>=? ORDER BY id DESC", (since,))
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["时间", "模型", "结果", "延迟ms", "prompt_tokens", "completion_tokens", "错误ref"])
    for r in rows:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), r["model"],
                    "成功" if r["ok"] else "失败", r["latency_ms"], r["prompt_tokens"],
                    r["completion_tokens"], r["err_ref"] or ""])
    return StreamingResponse(io.BytesIO(buf.getvalue().encode("utf-8-sig")), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="requests.csv"'})


@app.get("/api/export/accounts.csv")
def api_export_accounts(request: Request, token: str = ""):
    if token == TOKEN:
        pass
    else:
        guard(request)
    rows = q("SELECT * FROM accounts ORDER BY id DESC")
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["邮箱", "UID", "Gemini额度", "通用余额", "状态", "最后签到", "创建时间"])
    for a in rows:
        w.writerow([a["email"], a["uid"] or "", a["gemini"] or 0, a["balance"] or 0, a["status"] or "",
                    a["checkin_date"] or "", time.strftime("%Y-%m-%d %H:%M", time.localtime(a["created_at"] or 0))])
    return StreamingResponse(io.BytesIO(buf.getvalue().encode("utf-8-sig")), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="accounts.csv"'})


@app.delete("/api/gwkeys/{kid}")
def api_gwkey_del(kid: int, request: Request):
    guard(request)
    x("UPDATE gw_keys SET status='revoked' WHERE id=?", (kid,))
    return {"ok": True}


@app.get("/v1/models")
def v1_models(request: Request):
    if gw_auth(request) is None:
        return JSONResponse({"error": {"message": "invalid_api_key", "type": "auth_error"}}, status_code=401)
    return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "penguin"} for m in MODELS]}


@app.post("/v1/chat/completions")
async def v1_chat(request: Request):
    gw = gw_auth(request)
    if gw is None:
        return JSONResponse({"error": {"message": "invalid_api_key", "type": "auth_error"}}, status_code=401)
    ok_rl, wait = rl_check(gw)
    if not ok_rl:
        return JSONResponse({"error": {"message": "rate_limited", "type": "rate_limit",
                                       "retry_after": wait}},
                            status_code=429, headers={"Retry-After": str(wait)})
    body = await request.json()
    _t0 = time.time()
    model = body.get("model") or MODELS[0]
    prompt = flatten(body.get("messages"))
    mt = body.get("max_tokens") or body.get("max_completion_tokens") or 4096
    temp = body.get("temperature")
    stream = bool(body.get("stream"))

    def pick():
        row = pick_key()
        if not row:
            return None
        return row

    cands = key_candidates(gw)

    if stream:
        def gen():
            row = None
            for idx in range(len(cands) or 4):
                row = cands[idx] if idx < len(cands) else pick()
                if not row:
                    _hint = ("no_available_key：上游 key 池为空（全部被判失效）。"
                             "通常是账号会话失效或 key 被上游吊销，需要重新登录账号签发新 key")
                    yield "data: " + json.dumps({"error": {"message": _hint}}) + "\n\n"
                    yield "data: [DONE]\n\n"
                    return
                r = mmsp_stream(row["key"], model, prompt, mt, temp)
                if r.status_code in (401, 403):
                    mark_key_dead(row["id"], f"http {r.status_code}")
                    try: r.close()
                    except Exception: pass
                    row = None
                    continue
                break
            if row is None or r.status_code != 200:
                ref = rid()
                sanitize((r.text[:300] if r is not None else "no key"), ref)
                yield "data: " + json.dumps({"error": {"message": f"upstream_error (ref {ref})"}}) + "\n\n"
                yield "data: [DONE]\n\n"
                return
            cid = "chatcmpl-" + uuid.uuid4().hex[:16]
            try:
                for ev in iter_events(r):
                    et = ev.get("event_type")
                    if et == "delta":
                        chunk = ""
                        for ci in ev.get("content_items") or []:
                            if (ci.get("type") or "") == "text.delta":
                                chunk += ci.get("text") or ""
                        if chunk:
                            yield "data: " + json.dumps({
                                "id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                "model": model,
                                "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": None}]},
                                ensure_ascii=False) + "\n\n"
                    elif et == "stop":
                        yield "data: " + json.dumps({
                            "id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                            "model": model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": oa_usage(ev.get("usage_metadata") or {})}, ensure_ascii=False) + "\n\n"
                    elif et == "done":
                        break
                yield "data: [DONE]\n\n"
                log_req(model, gw.get("id"), (row or {}).get("id"), True, 200,
                        int((time.time() - _t0) * 1000), {})
            finally:
                try: r.close()
                except Exception: pass
                rl_release(gw)
        return StreamingResponse(gen(), media_type="text/event-stream")

    row = None
    r = None
    for idx in range(len(cands) or 4):
        row = cands[idx] if idx < len(cands) else pick()
        if not row:
            _hint = ("no_available_key：上游 key 池为空（全部被判失效）。"
                     "通常是账号会话失效或 key 被上游吊销，需要重新登录账号签发新 key")
            return JSONResponse({"error": {"message": _hint, "type": "bridge_error"}}, status_code=503)
        r = mmsp_stream(row["key"], model, prompt, mt, temp)
        if r.status_code in (401, 403):
            mark_key_dead(row["id"], f"http {r.status_code}")
            try: r.close()
            except Exception: pass
            row = None
            continue
        break
    if row is None or r.status_code != 200:
        ref = rid()
        sanitize((r.text[:300] if r is not None else "no key"), ref)
        log_req(model, gw.get("id"), (row or {}).get("id"), False, 502,
                int((time.time() - _t0) * 1000), {}, ref)
        rl_release(gw)
        return JSONResponse({"error": {"message": f"upstream_error (ref {ref})", "type": "upstream_error"}},
                            status_code=502)
    text, usage = "", {}
    done_text = ""
    try:
        for ev in iter_events(r):
            et = ev.get("event_type")
            if et == "delta":
                for ci in ev.get("content_items") or []:
                    t = ci.get("type") or ""
                    if t == "text.delta":
                        text += ci.get("text") or ""
                    elif t == "text.done":
                        done_text = ci.get("text") or done_text
            elif et == "stop":
                usage = ev.get("usage_metadata") or {}
                if not text and done_text:
                    text = done_text
    finally:
        try: r.close()
        except Exception:
            pass
    x("UPDATE keys SET last_used=? WHERE id=?", (int(time.time()), row["id"]))
    log_req(model, gw.get("id"), row["id"], True, 200, int((time.time() - _t0) * 1000), oa_usage(usage))
    rl_release(gw)
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:16], "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": oa_usage(usage)}


# ────────────────────────────── 静态页面 ──────────────────────────────
@app.get("/health")
def health():
    return {"ok": True, "accounts": len(q("SELECT id FROM accounts")),
            "keys": len(q("SELECT id FROM keys WHERE status!='dead'"))}


@app.get("/")
def index():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html"))


app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")), name="static")


if __name__ == "__main__":
    init_db()
    if TOKEN == "admin":
        logging.warning("使用默认面板令牌 admin，建议通过 PG_PANEL_TOKEN 修改")
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
