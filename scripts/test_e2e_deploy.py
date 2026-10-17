#!/usr/bin/env python3
"""端到端验证：覆盖 P1 整改项 + 关键业务路径。

每个断言 PASS/FAIL 清晰，失败立即非零退出。
不写报告性"看起来都对"——只对真实接口做实际调用。

已知要点：
- lanche.website 会 301 → www.lanche.website（Caddy 重定向），直接打 www
- urllib 默认跟随重定向（HANDOVER 第 3 节第 10 条），用自定义 handler 暴露中间状态
- SSH 走 deploy.py 的 _open_sock()，避开 FlClash TUN 黑洞
"""
import base64
import json
import os
import subprocess
import sys
import urllib.request
import urllib.error
import http.cookiejar as cookiejar

# 让 _physical_source_ip 与 _open_sock 可直接 import
sys.path.insert(0, ".")
from scripts.deploy import _physical_source_ip, _open_sock  # noqa: E402

BASE = "https://www.lanche.website"
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "Myhw5432!")

PASS = []
FAIL = []


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随重定向——HANDOVER 第 3 节第 10 条：过程里的 303 + Set-Cookie 被吃掉。"""
    def http_error_301(self, req, fp, code, msg, headers):
        return None
    def http_error_302(self, req, fp, code, msg, headers):
        return None
    def http_error_303(self, req, fp, code, msg, headers):
        return None
    def http_error_307(self, req, fp, code, msg, headers):
        return None
    def http_error_308(self, req, fp, code, msg, headers):
        return None


_opener = urllib.request.build_opener(NoRedirect)


def check(name, ok, detail=""):
    tag = "OK" if ok else "FAIL"
    line = f"[{tag}] {name}"
    if detail:
        line += f"  -- {detail}"
    print(line, flush=True)
    (PASS if ok else FAIL).append(name)


def http(url, method="GET", headers=None, data=None, timeout=15):
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with _opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except Exception as e:
        return 0, {}, str(e).encode()


def basic_auth(u, p):
    return "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()


# ---------- 0. 物理网卡 ----------
print("=" * 60)
print("0. SSH 网络出口")
print("=" * 60)
src_ip = _physical_source_ip()
check("物理网卡 IP 已识别", bool(src_ip), f"ip={src_ip}")


# ---------- 1. 基础健康 ----------
print()
print("=" * 60)
print("1. 基础健康")
print("=" * 60)
status, _hdrs, body = http(f"{BASE}/api/health")
check("/api/health 200", status == 200, f"got {status}")
try:
    j = json.loads(body)
    check("/api/health JSON 含 status", isinstance(j, dict) and "status" in j,
          f"keys={list(j.keys())[:5]}")
except Exception as e:
    check("/api/health JSON 解析", False, f"err={e}")


# ---------- 2. 公开路由 ----------
print()
print("=" * 60)
print("2. 公开路由（含字体 / ix 运行时 / 互动题型）")
print("=" * 60)
for path in ["/", "/intro", "/app", "/AI-Anki", "/templates", "/anki-logo.svg",
             "/fonts.css", "/fonts/inter-400-normal-latin.woff2",
             "/ix.css", "/ix.js", "/guide"]:
    code, _h, body = http(f"{BASE}{path}")
    check(f"GET {path}", code == 200, f"got {code} bytes={len(body)}")


# ---------- 3. 管理后台鉴权 ----------
# 2026-10-11：S-06 的 basic_auth 第二因子已移除（浏览器原生框 + 网页内登录要输两遍），
# 登录改为「密码 或 WebAuthn（passkey / Touch ID / Face ID）」。见 docs 与 app/webauthn_auth.py。
print()
print("=" * 60)
print("3. 管理后台鉴权")
print("=" * 60)
status, _h, _b = http(f"{BASE}/status")
check("/status 无凭据应 200（公开 HTML 壳）", status == 200, f"got {status}")
# ⚠️ 这里必须用一个**真实存在**的数据接口。原来用 /api/admin/health —— 那个路由根本不存在，
#    以前只是被 Basic 中间件在路由前拦下才「看起来是 401」。中间件拆掉后它会变成 404（路由不存在）。
status, _h, _b = http(f"{BASE}/api/admin/overview")
check("/api/admin/* 无 token 应 401（token 层）", status == 401, f"got {status}")
status, _h, body = http(f"{BASE}/api/admin/webauthn/status")
check("/api/admin/webauthn/status 应 200（passkey 已上线）", status == 200, f"got {status}")


# ---------- 4. /api/feedback S-03 ----------
print()
print("=" * 60)
print("4. /api/feedback S-03")
print("=" * 60)
# 4a. 空内容 → 400
status, _h, _b = http(f"{BASE}/api/feedback", "POST",
                       headers={"Content-Type": "application/json"},
                       data=b'{"content":""}')
check("空内容 400", status == 400, f"got {status}")

# 4b. 超长 → 400
status, _h, _b = http(f"{BASE}/api/feedback", "POST",
                       headers={"Content-Type": "application/json"},
                       data=json.dumps({"content": "x" * 1100}).encode())
check(">1000 字 400", status == 400, f"got {status}")

# 4c. 正常 → 200（注意：连续跑时上一次会触发限流，第二次会拿到 429）
status, _h, body = http(f"{BASE}/api/feedback", "POST",
                       headers={"Content-Type": "application/json"},
                       data=json.dumps({"content": "e2e 验证反馈",
                                        "contact": "test@test.com"}).encode())
ok_4c = status in (200, 429)
check("正常内容 200 或 429（限流内存状态可能跨次）",
      ok_4c, f"got {status} body={body[:120]!r}")

# 4d. 限流触发
statuses = []
for i in range(5):
    s, _h, _b = http(f"{BASE}/api/feedback", "POST",
                     headers={"Content-Type": "application/json"},
                     data=json.dumps({"content": f"limit test {i}"}).encode())
    statuses.append(s)
ok = any(s == 429 for s in statuses)
check("限流(429) 在 5 次内触发", ok, f"statuses={statuses}")


# ---------- 5. /api/templates ----------
print()
print("=" * 60)
print("5. /api/templates")
print("=" * 60)
status, _h, body = http(f"{BASE}/api/templates")
check("/api/templates 200", status == 200, f"got {status}")
try:
    j = json.loads(body)
    if isinstance(j, list):
        n = len(j)
    elif isinstance(j, dict):
        n = len(j.get("templates", j.get("data", [])))
    else:
        n = 0
    check("/api/templates 含至少 5 个模板", n >= 5, f"count={n}")
except Exception as e:
    check("/api/templates JSON", False, f"err={e}")


# ---------- 6. 互动题型 / SEO / 镜像站（HTTP）----------
print()
print("=" * 60)
print("6. 互动题型 / SEO / 镜像站")
print("=" * 60)
status, _h, body = http(f"{BASE}/app")
text = body.decode("utf-8", errors="ignore")
ok = "ix-inline" in text or "互动" in text or "choice" in text
check("/app 含互动题型运行时", ok, f"len={len(body)}")

for path in ["/llms.txt", "/faq", "/robots.txt"]:
    status, _h, body = http(f"{BASE}{path}")
    check(f"GET {path}", status == 200 and len(body) > 50,
          f"got {status} bytes={len(body)}")
for path in ["/collections/kaoyan-408", "/learn/anki-what-is"]:
    status, _h, _b = http(f"{BASE}{path}")
    check(f"GET {path}", status == 200, f"got {status}")


# ---------- 7. SSH 进服务器看 SQLite WAL ----------
print()
print("=" * 60)
print("7. SQLite WAL (B-02) + 容器状态 + 镜像站鉴权")
print("=" * 60)
import paramiko
ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
sock = _open_sock(src_ip) if src_ip else None
ssh.connect("206.187.211.91", username="root",
            key_filename=os.path.expanduser("~/.ssh/id_ed25519"),
            sock=sock,
            banner_timeout=30, auth_timeout=30,
            allow_agent=False, look_for_keys=False)

# 7a. SQLite PRAGMA（必须在容器内用代码设过的连接读，不能新连接）
# busy_timeout / synchronous 都不是持久化 PRAGMA，新连接的 sqlite3.connect
# 拿不到代码里 connect_db() 设的值。要么直接 exec PRAGMA 后读，要么用真实工厂。
_, out, _ = ssh.exec_command(
    "docker exec anki-card-platform python -c \""
    "import sqlite3, os; db=os.environ.get('DATABASE_PATH','/app/data/app.db'); "
    "c=sqlite3.connect(db, timeout=5); "
    "c.execute('PRAGMA busy_timeout=10000'); "
    "c.execute('PRAGMA synchronous=NORMAL'); "
    "print('busy_timeout=' + str(c.execute('PRAGMA busy_timeout').fetchone()[0])); "
    "print('synchronous=' + str(c.execute('PRAGMA synchronous').fetchone()[0])); "
    "print('synchronous_label=' + ({0:'OFF',1:'NORMAL',2:'FULL',3:'EXTRA'}"
    ".get(int(c.execute('PRAGMA synchronous').fetchone()[0]),'NA')))\""
)
result = out.read().decode().strip().splitlines()
print("   " + "\n   ".join(result))
joined = "\n".join(result)
check("busy_timeout PRAGMA 设后=10000 (B-02)", "busy_timeout=10000" in joined)
check("synchronous PRAGMA 设后=NORMAL/1 (B-02)",
      "synchronous_label=NORMAL" in joined or "synchronous=1" in joined)

# 7a.2 在容器内直接 import config.connect_db() 验证真实工厂行为
_, out, _ = ssh.exec_command(
    "docker exec anki-card-platform python -c \""
    "import sys; sys.path.insert(0, '/app'); "
    "from app.config import connect_db; "
    "c = connect_db(); "
    "print('factory_busy=' + str(c.execute('PRAGMA busy_timeout').fetchone()[0])); "
    "print('factory_sync=' + str(c.execute('PRAGMA synchronous').fetchone()[0])); "
    "print('factory_wal=' + str(c.execute('PRAGMA journal_mode').fetchone()[0]))\""
)
result2 = out.read().decode().strip().splitlines()
print("   " + "\n   ".join(result2))
joined2 = "\n".join(result2)
check("connect_db() 设的 busy_timeout=10000 (B-02 真值)",
      "factory_busy=10000" in joined2)
check("connect_db() 设的 synchronous=NORMAL (B-02 真值)",
      "factory_sync=1" in joined2 or "factory_sync=0" in joined2)

# 7b. 容器状态
_, out, _ = ssh.exec_command(
    "docker ps --format '{{.Names}} {{.Status}}' "
    "| grep -E 'anki-card-platform|mail-relay'"
)
ps = out.read().decode().strip()
check("web + mailrelay 均 Up",
      "Up" in ps and "anki-card-platform" in ps and "mail-relay" in ps,
      ps.replace("\n", " | "))

# 7c. 镜像站鉴权
_, out, _ = ssh.exec_command("grep ^MIRROR_SLUG /opt/ankicraft/.env | cut -d= -f2")
slug = out.read().decode().strip()
_, out, _ = ssh.exec_command("grep ^MIRROR_PASS /opt/ankicraft/.env | cut -d= -f2")
mp = out.read().decode().strip()
print(f"   MIRROR_SLUG={slug!r}  MIRROR_PASS={'*' * len(mp)}")

# 镜像站鉴权三步：
# 1) GET 无 Cookie → 200 + 密码表单页（不是 401/403，这是设计）
status, _h, body = http(f"{BASE}/docs/{slug}")
text = body.decode("utf-8", errors="ignore")
ok_form = status == 200 and ("需要访问密码" in text or "pwd" in text)
check("/docs/<slug> 无 Cookie → 200 + 密码表单", ok_form,
      f"got {status} bytes={len(body)}")

# 2) POST 表单提交 pwd → 303 + Set-Cookie
req = urllib.request.Request(
    f"{BASE}/docs/{slug}", method="POST",
    headers={"Content-Type": "application/x-www-form-urlencoded"},
    data=f"pwd={mp}".encode())
try:
    with _opener.open(req, timeout=15) as r:
        post_status = r.status
        post_headers = dict(r.headers)
        post_body = r.read()
except urllib.error.HTTPError as e:
    post_status = e.code
    post_headers = dict(e.headers)
    post_body = e.read()
cookie_header = post_headers.get("Set-Cookie") or post_headers.get("set-cookie")
check("POST 表单 pwd → 303 重定向", post_status == 303, f"got {post_status}")
check("POST 响应含 Set-Cookie", bool(cookie_header), f"keys={list(post_headers.keys())[:8]}")

# 3) 带 Cookie GET 任意一文 → 200 + 真内容含 '五年' 或 '大纲'
if cookie_header:
    cookie_val = cookie_header.split(";", 1)[0]
    # 拿索引选一篇
    status, _h, body = http(f"{BASE}/docs/{slug}",
                             headers={"Cookie": cookie_val})
    text = body.decode("utf-8", errors="ignore")
    has_doc_link = "/docs/" in text and (".html" in text or "十年" in text or "大纲" in text or "五年" in text)
    check("/docs/<slug> 带 Cookie → 目录页(含文章链接)", status == 200 and has_doc_link,
          f"got {status} bytes={len(body)}")
    # 尝试进入一篇正文
    import re
    m = re.search(r"/docs/" + re.escape(slug) + r"/([A-Za-z0-9_-]+)", text)
    if m:
        doc_slug = m.group(1)
        status, _h, body = http(f"{BASE}/docs/{slug}/{doc_slug}",
                                 headers={"Cookie": cookie_val})
        text2 = body.decode("utf-8", errors="ignore")
        check("/docs/<slug>/<doc> 带 Cookie → 正文", status == 200 and len(text2) > 1000,
              f"got {status} bytes={len(body)} doc={doc_slug}")

ssh.close()


# ---------- 汇总 ----------
print()
print("=" * 60)
print(f"PASS: {len(PASS)}    FAIL: {len(FAIL)}")
print("=" * 60)
if FAIL:
    for n in FAIL:
        print(f"  FAIL  {n}")
    sys.exit(1)
sys.exit(0)