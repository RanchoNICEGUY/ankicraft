#!/usr/bin/env python3
"""
子路径门禁（/api/admin/gate）回归 —— 2026-10-12 起。

背景：Notion2API 管理台挂在 https://lanche.website/notion2api/admin 下，
Caddy 用 forward_auth 把每个请求先打到 /api/admin/gate 校验，通过后才反代到
面板容器（并覆写 X-N2A-Gate 头，面板据此免二次密码）。

本文件守的是**这条链路里我们自己的那半边**：
  A. 未登录的响应码分流 —— XHR 拿 401、浏览器导航拿 302 去 /status
  B. 开放重定向防护 —— ?next= 只接受站内相对路径
  C. 登录（密码 / passkey）都会写门禁 Cookie
  D. 有效 Cookie 放行、伪造/已登出的 Cookie 一律 401
  E. 登出清 Cookie
  F. 没有误伤：无关路径不受影响

隔离：DATABASE_PATH 指向临时库；ADMIN_PASS 由本测试设定。
passkey 用软件认证器跑真实密码学往返（与 test_webauthn.py 同一套构造）。
"""
import base64
import hashlib
import json
import os
import tempfile
import time

_tmp = os.path.join(tempfile.gettempdir(), f"test_admin_gate_{os.getpid()}_{int(time.time())}.db")
os.environ["DATABASE_PATH"] = _tmp
os.environ["ADMIN_USER"] = "admin"
os.environ["ADMIN_PASS"] = "testpass123"
os.environ["WEBAUTHN_RP_ID"] = "lanche.website"
os.environ["WEBAUTHN_ORIGINS"] = "https://www.lanche.website"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys
sys.path.insert(0, ROOT)

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

import main

RP_ID = "lanche.website"
ORIGIN = "https://www.lanche.website"
GATE = "/api/admin/gate"
COOKIE = "lanadm"

failures = []


def check(name, cond, extra=""):
    if cond:
        print(f"   ✅ {name}")
    else:
        print(f"   ❌ {name}  {extra}")
        failures.append(name)


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class VirtualAuthenticator:
    """符合 WebAuthn L2 的平台认证器（软件实现）。

    与 scripts/test_webauthn.py 里的同名类同源。测试夹具宁可重复一份，也不去
    import 那个模块 —— 它的断言写在 `with TestClient(...)` 顶层，一 import
    就会把整套测试连带跑起来。
    """

    def __init__(self):
        self.priv = ec.generate_private_key(ec.SECP256R1())
        nums = self.priv.public_key().public_numbers()
        self.x = nums.x.to_bytes(32, "big")
        self.y = nums.y.to_bytes(32, "big")
        self.cred_id = os.urandom(32)
        self.sign_count = 0

    def _client_data(self, ctype, challenge_b64u):
        return json.dumps({
            "type": ctype, "challenge": challenge_b64u,
            "origin": ORIGIN, "crossOrigin": False,
        }, separators=(",", ":")).encode()

    def _auth_data(self, *, attested, sign_count):
        flags = 0x45 if attested else 0x05      # UP|UV(|AT)
        out = hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) \
            + sign_count.to_bytes(4, "big")
        if attested:
            out += b"\x00" * 16
            out += len(self.cred_id).to_bytes(2, "big") + self.cred_id
            out += cbor2.dumps({1: 2, 3: -7, -1: 1, -2: self.x, -3: self.y})
        return out

    def register(self, challenge_b64u):
        client_data = self._client_data("webauthn.create", challenge_b64u)
        auth_data = self._auth_data(attested=True, sign_count=0)
        return {
            "id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
            "response": {
                "clientDataJSON": b64u(client_data),
                "attestationObject": b64u(cbor2.dumps(
                    {"fmt": "none", "attStmt": {}, "authData": auth_data})),
                "transports": ["internal"],
            },
            "clientExtensionResults": {},
        }

    def authenticate(self, challenge_b64u):
        self.sign_count += 1
        client_data = self._client_data("webauthn.get", challenge_b64u)
        auth_data = self._auth_data(attested=False, sign_count=self.sign_count)
        sig = self.priv.sign(auth_data + hashlib.sha256(client_data).digest(),
                             ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
            "response": {
                "clientDataJSON": b64u(client_data),
                "authenticatorData": b64u(auth_data),
                "signature": b64u(sig),
                "userHandle": None,
            },
            "clientExtensionResults": {},
        }


def set_cookie_of(resp) -> str:
    return resp.headers.get("set-cookie", "") or ""


with TestClient(main.app) as client:
    # ---------------- A. 未登录时的响应码分流 ----------------
    print("\n--- A. 未登录：XHR 拿 401，浏览器导航拿 302 ---")
    r = client.get(GATE, headers={"Accept": "application/json"}, follow_redirects=False)
    check("无 Cookie + Accept: json → 401", r.status_code == 401, f"code={r.status_code}")
    check("401 响应不带 WWW-Authenticate（否则浏览器弹原生框）",
          "www-authenticate" not in {k.lower() for k in r.headers})

    r = client.get(GATE, headers={"Accept": "text/html"},
                   params={"next": "/notion2api/admin"}, follow_redirects=False)
    check("无 Cookie + Accept: html → 302", r.status_code == 302, f"code={r.status_code}")
    loc = r.headers.get("location", "")
    check("302 指向 /status 且带回跳参数",
          loc.startswith("/status?next=/notion2api/admin"), f"location={loc}")

    r = client.get(GATE, headers={"Accept": "text/html"}, follow_redirects=False)
    check("没带 next 时回落到站内根路径",
          r.headers.get("location", "") == "/status?next=/",
          f"location={r.headers.get('location')}")

    # ---------------- B. 开放重定向防护 ----------------
    print("\n--- B. ?next= 只接受站内相对路径 ---")
    for evil in ("//evil.com", "https://evil.com", "http://evil.com/x", "javascript:alert(1)"):
        r = client.get(GATE, headers={"Accept": "text/html"},
                       params={"next": evil}, follow_redirects=False)
        loc = r.headers.get("location", "")
        check(f"next={evil!r} 被拒（不回显到 Location）",
              "evil.com" not in loc and "javascript" not in loc, f"location={loc}")

    # ---------------- B2. 裸域门禁端点不被 www 中间件 301 劫持 ----------------
    print("\n--- B2. 裸域打 /api/admin/gate 不再 301 到 www（修复重定向环）---")
    r = client.get(GATE, headers={"Accept": "text/html", "Host": "lanche.website"},
                   params={"next": "/notion2api/admin"}, follow_redirects=False)
    check("裸域 Host + 未登录 → 302（不是 301 跳 www）",
          r.status_code == 302, f"code={r.status_code} loc={r.headers.get('location')}")
    check("裸域 Host 的 Location 不指向 www.lanche.website",
          "www.lanche.website" not in (r.headers.get("location") or ""),
          f"location={r.headers.get('location')}")

    # ---------------- C. 密码登录写门禁 Cookie ----------------
    print("\n--- C. 密码登录同时写 Cookie ---")
    r = client.post("/api/admin/login", json={"username": "admin", "password": "testpass123"})
    check("密码登录 → 200", r.status_code == 200, f"code={r.status_code} {r.text[:120]}")
    token = r.json().get("token", "")
    sc = set_cookie_of(r)
    check("响应体仍带 token（原有契约不变）", bool(token))
    check(f"Set-Cookie 写了 {COOKIE}=<token>", f"{COOKIE}={token}" in sc, f"set-cookie={sc}")
    check("Cookie 是 HttpOnly", "httponly" in sc.lower(), f"set-cookie={sc}")
    check("Cookie 是 Secure", "secure" in sc.lower(), f"set-cookie={sc}")
    check("Cookie 是 SameSite=Lax", "samesite=lax" in sc.lower(), f"set-cookie={sc}")
    check("Cookie Path=/", "path=/" in sc.lower(), f"set-cookie={sc}")
    check("Cookie 带 domain=.lanche.website（裸域↔www 共享会话，防 /status 重定向环）",
          "domain=.lanche.website" in sc.lower(), f"set-cookie={sc}")

    # ---------------- D. 有效 / 伪造 Cookie ----------------
    print("\n--- D. 门禁校验 ---")
    client.cookies.set(COOKIE, token, domain="testserver.local", path="/")
    r = client.get(GATE, headers={"Accept": "application/json"}, follow_redirects=False)
    check("带有效 Cookie → 200", r.status_code == 200, f"code={r.status_code}")

    client.cookies.set(COOKIE, "forged.deadbeef.0000", domain="testserver.local", path="/")
    r = client.get(GATE, headers={"Accept": "application/json"}, follow_redirects=False)
    check("伪造 Cookie → 401", r.status_code == 401, f"code={r.status_code}")

    # ---------------- F. passkey 登录也写 Cookie ----------------
    print("\n--- F. passkey 登录同样写 Cookie（软件认证器全链路）---")
    client.cookies.clear()
    auth_ = VirtualAuthenticator()
    H = {"X-Admin-Token": token}
    rb = client.post("/api/admin/webauthn/register/begin", headers=H)
    check("register/begin → 200", rb.status_code == 200, f"code={rb.status_code}")
    db = rb.json()
    rc = client.post("/api/admin/webauthn/register/complete", headers=H, json={
        "challenge_id": db["challenge_id"], "nickname": "软件认证器",
        "credential": auth_.register(db["options"]["challenge"]),
    })
    check("register/complete → 200（真回执验签通过）", rc.status_code == 200,
          f"code={rc.status_code} {rc.text[:160]}")

    lb = client.post("/api/admin/webauthn/login/begin", json={"mode": "passkey"})
    check("login/begin → 200", lb.status_code == 200, f"code={lb.status_code}")
    ld = lb.json()
    lc = client.post("/api/admin/webauthn/login/complete", json={
        "challenge_id": ld["challenge_id"],
        "credential": auth_.authenticate(ld["options"]["challenge"]),
    })
    check("login/complete → 200", lc.status_code == 200, f"code={lc.status_code} {lc.text[:160]}")
    pk_token = lc.json().get("token", "") if lc.status_code == 200 else ""
    sc2 = set_cookie_of(lc)
    check("passkey 登录也写了门禁 Cookie", f"{COOKIE}={pk_token}" in sc2 and bool(pk_token),
          f"set-cookie={sc2[:160]}")

    client.cookies.set(COOKIE, pk_token, domain="testserver.local", path="/")
    r = client.get(GATE, headers={"Accept": "application/json"}, follow_redirects=False)
    check("passkey 换来的 Cookie 也能过门禁 → 200",
          r.status_code == 200, f"code={r.status_code}")

    # ---------------- E. 登出清 Cookie ----------------
    print("\n--- E. 登出清门禁 Cookie ---")
    r = client.post("/api/admin/logout", headers={"X-Admin-Token": pk_token})
    check("logout → 200", r.status_code == 200, f"code={r.status_code}")
    sc3 = set_cookie_of(r)
    check("Set-Cookie 把门禁 Cookie 置空 / Max-Age=0",
          COOKIE in sc3 and ("max-age=0" in sc3.lower() or f'{COOKIE}=""' in sc3),
          f"set-cookie={sc3}")
    r = client.get(GATE, headers={"Accept": "application/json"}, follow_redirects=False)
    check("登出后的 Cookie 立刻失效 → 401", r.status_code == 401, f"code={r.status_code}")

    # ---------------- G. 没有误伤 ----------------
    print("\n--- G. 无关路径不受影响 ---")
    r = client.get("/status")
    check("/status 无凭据仍 200（公开 HTML 壳）", r.status_code == 200, f"code={r.status_code}")

print()
if failures:
    print(f"❌ 失败 {len(failures)} 项：")
    for f in failures:
        print("   · " + f)
    sys.exit(1)
print("✅ 子路径门禁回归全部通过")
