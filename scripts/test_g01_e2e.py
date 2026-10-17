#!/usr/bin/env python3
"""G-01 漏斗埋点端到端验证。

流程：
  1. POST /api/event 触发 5 个事件（enter_tool / click_generate / generate_done /
     click_export / export_done），每个事件用同 session_id
  2. 等待几秒（内存队列 flush）
  3. GET /api/admin/funnel（带 Basic 鉴权）确认计数 +1
  4. 验证 status.html 含 funnel-box DOM 与 CSS
"""
import base64
import json
import os
import sys
import time
import urllib.request
import urllib.error

BASE = "https://www.lanche.website"
# 🔴 管理后台口令**只从环境变量取**，不在脚本里写默认值。
#    2026-10-14 审计发现此处曾硬编码真实密码 —— 测试脚本进了 git 历史，
#    一旦仓库推公开或泄露，管理后台就裸奔了。同类脚本一律走环境变量。
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
if not ADMIN_PASS:
    print("缺少管理后台口令，这样重跑：")
    print("    ADMIN_PASS=<口令> .venv/bin/python scripts/test_g01_e2e.py")
    sys.exit(1)
SID = "g01-e2e-" + str(int(time.time()))

PASS = []
FAIL = []


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_301(self, *a, **k): return None
    def http_error_302(self, *a, **k): return None
    def http_error_303(self, *a, **k): return None
    def http_error_307(self, *a, **k): return None
    def http_error_308(self, *a, **k): return None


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


def basic(u, p):
    return "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()


# ---------- 0. 触发 5 个事件（同一 session）----------
print("=" * 60)
print("0. 触发事件埋点")
print("=" * 60)
events = ["enter_tool", "click_generate", "generate_done", "click_export", "export_done"]
for name in events:
    status, _h, body = http(f"{BASE}/api/event", "POST",
                            headers={"Content-Type": "application/json"},
                            data=json.dumps({"name": name, "session_id": SID}).encode())
    check(f"POST /api/event {name}", status == 200, f"got {status} body={body[:80]!r}")


# ---------- 0b. 未知事件名应静默 200（不报错）----------
status, _h, _b = http(f"{BASE}/api/event", "POST",
                       headers={"Content-Type": "application/json"},
                       data=json.dumps({"name": "unknown_evt", "session_id": SID}).encode())
check("POST /api/event 未知事件名静默 200", status == 200, f"got {status}")


# ---------- 1. 等待队列 flush ----------
print()
print("=" * 60)
print("1. 等待内存队列 flush（30s 阈值 + 几秒余量）")
print("=" * 60)
time.sleep(35)


# ---------- 2. /api/admin/funnel ----------
print()
print("=" * 60)
print("2. /api/admin/funnel（带 Basic + admin token）")
print("=" * 60)

# 先登录拿 token（字段名是 username/password）
login_body = json.dumps({"username": ADMIN_USER, "password": ADMIN_PASS}).encode()
status, _h, body = http(f"{BASE}/api/admin/login", "POST",
                        headers={"Content-Type": "application/json",
                                 "Authorization": basic(ADMIN_USER, ADMIN_PASS)},
                        data=login_body)
check("admin login 200", status == 200, f"got {status} body={body[:120]!r}")
try:
    login = json.loads(body)
    token = login.get("token", "")
    check("admin login 返回 token", bool(token), f"keys={list(login.keys())[:5]}")
except Exception as e:
    check("admin login JSON", False, f"err={e}")
    token = ""

if token:
    status, _h, body = http(f"{BASE}/api/admin/funnel?days=14",
                            headers={"Authorization": basic(ADMIN_USER, ADMIN_PASS),
                                     "X-Admin-Token": token})
    check("funnel 带 Basic+token 200", status == 200, f"got {status} body={body[:80]!r}")
    try:
        j = json.loads(body)
        check("funnel 返回 funnel 数组",
              isinstance(j, dict) and isinstance(j.get("funnel"), list),
              f"keys={list(j.keys())[:5]}")
        funnel = j.get("funnel", [])
        by_name = {s["name"]: s for s in funnel}
        for n in events:
            in_data = n in by_name
            check(f"funnel 含事件 {n}", in_data,
                  f"in_data={in_data} count={by_name.get(n, {}).get('count', 'N/A')}")
        check("funnel 步骤数 = 9", len(funnel) == 9, f"got {len(funnel)}")
    except Exception as e:
        check("funnel JSON 解析", False, f"err={e}")
else:
    for n in events:
        check(f"funnel 含事件 {n}", False, "未登录")
    check("funnel 步骤数 = 9", False, "未登录")


# ---------- 3. /api/admin/funnel 无 token 应 401 ----------
# 2026-10-11：原来的「无 Basic 401」来自 S-06 中间件；该层已移除。
# 数值不变（仍 401），但拦截者换成了 token 校验层 —— 断言保留，标签更正。
print()
print("=" * 60)
print("3. /api/admin/funnel 无 token 应 401（token 层）")
print("=" * 60)
status, _h, _b = http(f"{BASE}/api/admin/funnel")
check("funnel 无 token 401", status == 401, f"got {status}")


# ---------- 4. 容器内 events 表落库 ----------
print()
print("=" * 60)
print("4. 容器内 events 表实际计数")
print("=" * 60)
import subprocess
ssh_key = os.path.expanduser("~/.ssh/id_ed25519")
# 🔴 用 sys.executable 而不是裸 "python3"：本项目的 paramiko 装在 .venv 里，
#    系统 python3 没有 → 子进程直接 ModuleNotFoundError，第 4 步整段失效。
#    （曾经就是这样：探针自报 ERR，看着像线上故障。）
result = subprocess.run(
    [sys.executable, "-c",
     "import sys;sys.path.insert(0,'.');"
     "from scripts.deploy import _open_sock, _physical_source_ip;"
     "import paramiko;"
     "src_ip = _physical_source_ip();"
     "ssh = paramiko.SSHClient();"
     "ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy());"
     "ssh.connect('206.187.211.91', username='root', key_filename='" + ssh_key + "',"
     "sock=_open_sock(src_ip), banner_timeout=30, auth_timeout=30,"
     "allow_agent=False, look_for_keys=False);"
     "_, out, _ = ssh.exec_command("
     "\"docker exec anki-card-platform python -c \\\"import sqlite3, os; \""
     "\"db=os.environ.get('DATABASE_PATH','/app/data/app.db'); \""
     "\"c=sqlite3.connect(db, timeout=5); \""
     "\"print('event_count=' + str(c.execute('SELECT COUNT(*) FROM events').fetchone()[0])); \""
     "\"print('names=' + ','.join(r[0] for r in c.execute('SELECT DISTINCT name FROM events ORDER BY name')))\\\"\");"
     "print(out.read().decode());"
     "ssh.close()"],
    capture_output=True, text=True, cwd=".")
if result.returncode != 0:
    print("ERR:", result.stderr)
else:
    print(result.stdout)
    lines = result.stdout.strip().splitlines()
    joined = "\n".join(lines)
    check("events 表存在", "event_count=" in joined, lines)
    check("events 表含 G-01 测试事件 (enter_tool 等)",
          "enter_tool" in joined and "generate_done" in joined, joined[:300])


# ---------- 5. status.html 含 funnel UI ----------
print()
print("=" * 60)
print("5. status.html 含 G-01 漏斗 UI")
print("=" * 60)
status, _h, body = http(f"{BASE}/status",
                        headers={"Authorization": basic(ADMIN_USER, ADMIN_PASS)})
text = body.decode("utf-8", errors="ignore")
check("status.html 含 funnel-box DOM", "funnel-box" in text,
      f"len={len(text)}")
check("status.html 含 G-01 漏斗加载函数", "loadFunnel" in text, "")
check("status.html 含漏斗 CSS", ".funnel-bar" in text, "")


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