#!/usr/bin/env python3
"""
管理后台鉴权链回归（2026-10-11 起）。

历史：本文件原为 S-06「basic_auth 第二因子」的回归。2026-10-11 该层被**移除**
（浏览器原生账号密码框 + 网页内登录 = 要输两遍，用户明确要求去掉），
登录方式改为「密码 或 WebAuthn（passkey / Touch ID / Face ID）」。
本文件相应改写为**新鉴权链**的回归，文件名保留以免打断既有引用。

断言：
 A. /status 是公开 HTML 壳 → 无凭据也 200；带 Basic 也不会改变行为（层已拆）。
 B. /api/admin/* 数据接口仍只认 X-Admin-Token → 无/错 token 一律 401，
    且响应**不带** WWW-Authenticate（否则浏览器又会弹原生框）。
 C. 密码登录链路仍可用（/api/admin/login → token → overview 200）。
 D. WebAuthn 端点行为正确（status / register 需登录 / login 无凭据时拒绝）。

隔离：DATABASE_PATH 指向临时库；ADMIN_PASS/ADMIN_USER 由本测试设定。
"""
import base64
import os
import tempfile
import time

_tmp = os.path.join(tempfile.gettempdir(), f"test_admin_auth_{os.getpid()}_{int(time.time())}.db")
os.environ["DATABASE_PATH"] = _tmp
os.environ["ADMIN_USER"] = "admin"
os.environ["ADMIN_PASS"] = "testpass123"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient
import main

failures = []


def check(name, cond, extra=""):
    if cond:
        print(f"   ✅ {name}")
    else:
        print(f"   ❌ {name}  {extra}")
        failures.append(name)


def no_www_auth(r):
    return "www-authenticate" not in {k.lower() for k in r.headers}


def _b64(s):
    return base64.b64encode(s.encode()).decode()


with TestClient(main.app) as client:
    print("\n--- A. /status 现在是公开 HTML 壳（Basic 层已拆）---")
    r = client.get("/status")
    check("/status 无凭据 → 200", r.status_code == 200, f"code={r.status_code}")
    check("/status 响应不带 WWW-Authenticate", no_www_auth(r))

    r2 = client.get("/status", headers={"Authorization": "Basic " + _b64("admin:x")})
    check("/status 带 Basic 也不变（证明 Basic 层不存在）", r2.status_code == 200,
          f"code={r2.status_code}")

    print("\n--- B. /api/admin/* 只认 X-Admin-Token ---")
    r = client.get("/api/admin/overview")
    check("无 token 访问 /api/admin/overview → 401", r.status_code == 401, f"code={r.status_code}")
    check("该 401 不带 WWW-Authenticate（是 token 层，不是 Basic）", no_www_auth(r))

    r = client.get("/api/admin/overview", headers={"X-Admin-Token": "bogus.token.sig"})
    check("错 token → 401", r.status_code == 401, f"code={r.status_code}")
    check("错 token 401 同样不带 WWW-Authenticate", no_www_auth(r))

    print("\n--- C. 密码登录链路仍可用 ---")
    r = client.post("/api/admin/login", json={"username": "admin", "password": "testpass123"})
    check("密码登录 → 200", r.status_code == 200, f"code={r.status_code} body={r.text[:120]}")
    tok = (r.json() or {}).get("token", "") if r.status_code == 200 else ""
    check("登录返回 token", bool(tok))

    r = client.post("/api/admin/login", json={"username": "admin", "password": "wrong"})
    check("错误密码 → 401", r.status_code == 401, f"code={r.status_code}")

    if tok:
        r = client.get("/api/admin/overview", headers={"X-Admin-Token": tok})
        check("带有效 token → 200", r.status_code == 200, f"code={r.status_code}")

    print("\n--- D. WebAuthn 端点 ---")
    r = client.get("/api/admin/webauthn/status")
    check("webauthn/status → 200", r.status_code == 200, f"code={r.status_code}")
    if r.status_code == 200:
        d = r.json()
        check("status.enabled = True（依赖已装）", d.get("enabled") is True, f"{d}")
        check("status.count = 0（尚未注册）", d.get("count") == 0, f"{d}")
        check("status.rp_id = lanche.website", d.get("rp_id") == "lanche.website", f"{d}")

    r = client.post("/api/admin/webauthn/register/begin")
    check("register/begin 无 token → 401", r.status_code == 401, f"code={r.status_code}")

    if tok:
        r = client.post("/api/admin/webauthn/register/begin", headers={"X-Admin-Token": tok})
        check("register/begin 带 token → 200", r.status_code == 200,
              f"code={r.status_code} body={r.text[:160]}")
        if r.status_code == 200:
            d = r.json()
            opts = d.get("options") or {}
            check("options 含 challenge", bool(opts.get("challenge")))
            check("options.rp.id = lanche.website", (opts.get("rp") or {}).get("id") == "lanche.website",
                  f"{opts.get('rp')}")
            check("authenticatorAttachment = platform",
                  (opts.get("authenticatorSelection") or {}).get("authenticatorAttachment") == "platform",
                  f"{opts.get('authenticatorSelection')}")
            check("userVerification = required",
                  (opts.get("authenticatorSelection") or {}).get("userVerification") == "required",
                  f"{opts.get('authenticatorSelection')}")
            check("返回 challenge_id", bool(d.get("challenge_id")))
            # 用垃圾回执提交 → 必须被拒，且不能建出凭据
            r2 = client.post("/api/admin/webauthn/register/complete",
                             headers={"X-Admin-Token": tok},
                             json={"challenge_id": d["challenge_id"], "credential": {"id": "x"},
                                   "nickname": ""})
            check("register/complete 伪造回执 → 400", r2.status_code == 400, f"code={r2.status_code}")

    r = client.post("/api/admin/webauthn/login/begin", json={"mode": "biometric"})
    check("login/begin 无凭据时 → 400（尚无可登录凭据）", r.status_code == 400, f"code={r.status_code}")

    r = client.post("/api/admin/webauthn/login/complete",
                    json={"challenge_id": "nope", "credential": {"rawId": "x"}})
    check("login/complete 无挑战 → 非 200", r.status_code != 200, f"code={r.status_code}")

# 清理
try:
    os.remove(_tmp)
except OSError:
    pass

print()
if failures:
    print(f"❌ 失败 {len(failures)} 项：{failures}")
    sys.exit(1)
print("✅ 管理后台鉴权链回归全部通过（Basic 已拆 / token 层健在 / passkey 端点就绪）")
