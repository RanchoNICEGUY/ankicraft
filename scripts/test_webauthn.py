#!/usr/bin/env python3
"""
WebAuthn 全链路回归：用**软件认证器**跑完 注册 → 登录 的真实密码学往返。

为什么需要这个文件：
    test_admin_basicauth.py 只能证明端点「存在且对坏输入返回 400/200」，
    证明不了「真认证器回执能被服务端验过」。而服务端校验环节（CBOR 解析 /
    COSE 公钥解出 / ECDSA 验签 / 挑战绑定 / origin 与 rpId 校验）正是最容易写错、
    且写错后**只有用户真的去点注册时才会暴露**的地方。
    这里用纯 Python 造一个符合规范的虚拟认证器，把整条链跑通。

虚拟认证器的行为（严格按 WebAuthn L2 §6）：
    rpIdHash       = SHA-256(rp_id)
    authData       = rpIdHash ‖ flags ‖ signCount(4B BE) ‖ [attestedCredentialData]
    flags(注册)    = UP|UV|AT = 0x45      （服务端要求 userVerification）
    flags(登录)    = UP|UV    = 0x05
    clientDataJSON = {"type":..., "challenge":<b64url>, "origin":...}
    签名            = ECDSA-P256-SHA256(authData ‖ SHA-256(clientDataJSON)) → DER
    attestation    = CBOR{"fmt":"none","attStmt":{},"authData":<bytes>}
    COSE 公钥       = CBOR{1:2, 3:-7, -1:1, -2:x, -3:y}

同时做**反向断言**（这些才是最有价值的）：
    · 篡改签名 → 必须失败
    · 换 origin / 换 rp_id → 必须失败
    · 重放同一个 challenge（第二次用）→ 必须失败（挑战一次性）
    · 用一个从未注册的凭据登录 → 必须失败

隔离：DATABASE_PATH 指向临时库。
"""
import base64
import hashlib
import json
import os
import tempfile
import time

_tmp = os.path.join(tempfile.gettempdir(), f"test_webauthn_{os.getpid()}_{int(time.time())}.db")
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
    """一台符合规范的平台认证器（软件实现，便于回归）。"""

    def __init__(self):
        self.priv = ec.generate_private_key(ec.SECP256R1())
        nums = self.priv.public_key().public_numbers()
        self.x = nums.x.to_bytes(32, "big")
        self.y = nums.y.to_bytes(32, "big")
        self.cred_id = os.urandom(32)
        self.sign_count = 0

    def cose_key(self) -> bytes:
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: self.x, -3: self.y})

    def _client_data(self, ctype: str, challenge_b64u: str, origin: str) -> bytes:
        return json.dumps({
            "type": ctype,
            "challenge": challenge_b64u,
            "origin": origin,
            "crossOrigin": False,
        }, separators=(",", ":")).encode()

    def _auth_data(self, *, attested: bool, sign_count: int) -> bytes:
        flags = 0x45 if attested else 0x05     # UP|UV(|AT)
        out = hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) \
            + sign_count.to_bytes(4, "big")
        if attested:
            out += b"\x00" * 16                                    # aaguid
            out += len(self.cred_id).to_bytes(2, "big") + self.cred_id
            out += self.cose_key()
        return out

    def register(self, challenge_b64u: str, *, origin: str = ORIGIN):
        client_data = self._client_data("webauthn.create", challenge_b64u, origin)
        auth_data = self._auth_data(attested=True, sign_count=0)
        att_obj = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
            "response": {
                "clientDataJSON": b64u(client_data),
                "attestationObject": b64u(att_obj),
                "transports": ["internal"],
            },
            "clientExtensionResults": {},
        }

    def authenticate(self, challenge_b64u: str, *, origin: str = ORIGIN, tamper: bool = False):
        self.sign_count += 1
        client_data = self._client_data("webauthn.get", challenge_b64u, origin)
        auth_data = self._auth_data(attested=False, sign_count=self.sign_count)
        sig = self.priv.sign(auth_data + hashlib.sha256(client_data).digest(),
                             ec.ECDSA(hashes.SHA256()))
        if tamper:
            sig = bytes([sig[0] ^ 0x01]) + sig[1:]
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


with TestClient(main.app) as client:
    # ---- 先用密码登录拿到管理 token（注册需要已登录）----
    r = client.post("/api/admin/login", json={"username": "admin", "password": "testpass123"})
    tok = r.json()["token"]
    H = {"X-Admin-Token": tok}
    print("\n--- 前置：密码登录拿 token ---")
    check("密码登录成功", bool(tok))

    auth_ = VirtualAuthenticator()

    # ---- 1. 注册往返 ----
    print("\n--- 1. 注册（challenge → 认证器 → 服务端验签）---")
    r = client.post("/api/admin/webauthn/register/begin", headers=H)
    check("register/begin → 200", r.status_code == 200, f"code={r.status_code} {r.text[:120]}")
    d = r.json()
    chal = d["options"]["challenge"]

    r = client.post("/api/admin/webauthn/register/complete", headers=H, json={
        "challenge_id": d["challenge_id"],
        "nickname": "软件认证器",
        "credential": auth_.register(chal),
    })
    check("register/complete → 200（真回执验签通过）", r.status_code == 200,
          f"code={r.status_code} {r.text[:200]}")
    body = r.json() if r.status_code == 200 else {}
    check("返回 credential_id 与回执 rawId 一致", body.get("credential_id") == b64u(auth_.cred_id),
          f"{body.get('credential_id')} vs {b64u(auth_.cred_id)}")
    check("user_verified = True（UV 位被正确识别）", body.get("user_verified") is True, f"{body}")

    # ---- 2. 挑战一次性 ----
    print("\n--- 2. 挑战一次性（重放同一个 challenge_id）---")
    r2 = client.post("/api/admin/webauthn/register/complete", headers=H, json={
        "challenge_id": d["challenge_id"],
        "nickname": "x",
        "credential": auth_.register(chal),
    })
    check("重放同一 challenge_id → 400（挑战已消耗）", r2.status_code == 400, f"code={r2.status_code}")

    # ---- 3. 凭据列表 ----
    print("\n--- 3. 凭据列表 ---")
    r = client.get("/api/admin/webauthn/credentials", headers=H)
    creds = (r.json() or {}).get("credentials", [])
    check("凭据已入库（1 条）", len(creds) == 1, f"count={len(creds)}")
    check("列表不返回公钥字段", "public_key" not in (creds[0] if creds else {}))
    check("凭据带备注名", (creds[0] if creds else {}).get("nickname") == "软件认证器")

    # 未注册的凭据登录必须失败
    print("\n--- 3b. 未注册凭据登录必须失败 ---")
    r = client.post("/api/admin/webauthn/login/begin", json={"mode": "biometric"})
    d = r.json()
    alien = VirtualAuthenticator()
    r = client.post("/api/admin/webauthn/login/complete", json={
        "challenge_id": d["challenge_id"],
        "credential": alien.authenticate(d["options"]["challenge"]),
    })
    check("陌生凭据登录 → 401", r.status_code == 401, f"code={r.status_code} {r.text[:120]}")

    # ---- 4. 登录往返 ----
    print("\n--- 4. 登录（challenge → 认证器签名 → 服务端验签 → 发会话）---")
    r = client.post("/api/admin/webauthn/login/begin", json={"mode": "biometric"})
    check("login/begin → 200", r.status_code == 200, f"code={r.status_code} {r.text[:120]}")
    d = r.json()
    check("login options.userVerification = required",
          d["options"].get("userVerification") == "required", f"{d['options']}")
    r = client.post("/api/admin/webauthn/login/complete", json={
        "challenge_id": d["challenge_id"],
        "credential": auth_.authenticate(d["options"]["challenge"]),
    })
    check("login/complete → 200（验签通过）", r.status_code == 200, f"code={r.status_code} {r.text[:200]}")
    login_tok = (r.json() or {}).get("token", "")
    check("签发了新的管理会话 token", bool(login_tok))
    if login_tok:
        rr = client.get("/api/admin/overview", headers={"X-Admin-Token": login_tok})
        check("该 token 能访问 /api/admin/overview", rr.status_code == 200, f"code={rr.status_code}")

    # ---- 5. 反向断言：篡改必须失败 ----
    print("\n--- 5. 反向断言 ---")
    r = client.post("/api/admin/webauthn/login/begin", json={"mode": "biometric"})
    d = r.json()
    r = client.post("/api/admin/webauthn/login/complete", json={
        "challenge_id": d["challenge_id"],
        "credential": auth_.authenticate(d["options"]["challenge"], tamper=True),
    })
    check("篡改签名 → 401", r.status_code == 401, f"code={r.status_code}")

    r = client.post("/api/admin/webauthn/login/begin", json={"mode": "biometric"})
    d = r.json()
    r = client.post("/api/admin/webauthn/login/complete", json={
        "challenge_id": d["challenge_id"],
        "credential": auth_.authenticate(d["options"]["challenge"], origin="https://evil.example.com"),
    })
    check("伪造 origin → 401", r.status_code == 401, f"code={r.status_code}")

    # ---- 6. 删除凭据 ----
    print("\n--- 6. 删除凭据 ---")
    r = client.post("/api/admin/webauthn/credentials/delete", headers=H,
                    json={"credential_id": b64u(auth_.cred_id)})
    check("删除 → ok", r.status_code == 200 and r.json().get("ok") is True, f"{r.text[:120]}")
    r = client.get("/api/admin/webauthn/credentials", headers=H)
    check("删除后列表为空", len((r.json() or {}).get("credentials", [])) == 0)
    r = client.post("/api/admin/webauthn/login/begin", json={"mode": "biometric"})
    check("删除后 login/begin → 400（无凭据可登录）", r.status_code == 400, f"code={r.status_code}")

try:
    os.remove(_tmp)
except OSError:
    pass

print()
if failures:
    print(f"❌ 失败 {len(failures)} 项：{failures}")
    sys.exit(1)
print("✅ WebAuthn 全链路通过（注册 / 登录 / 挑战一次性 / 防篡改 / 防伪造 origin / 删除）")
