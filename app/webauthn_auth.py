"""管理后台 Passkey / 生物识别（WebAuthn）登录。

【背景 · 2026-10-11】
/status 原本有两层认证，用户要输两遍，很烦：
  层① 应用层 HTTP Basic（main.py 的 _admin_basic_auth_middleware，S-06 引入）
       → 触发**浏览器原生**账号密码弹窗
  层② 站点内账号密码登录（app/admin.py）→ 网页表单第二次
本次：**去掉层①**，并在层②之外增加 WebAuthn 通道（passkey / Touch ID / Face ID）。

【为什么「人脸」走 WebAuthn，而不是自建摄像头比对】
自建「摄像头拍一张、跟参考照片比相似度」的做法，把照片举到镜头前就能骗过；
在公网、服务器无防火墙的环境里等于没锁。WebAuthn 的认证器跑在**安全芯片**里，
用户验证（user verification）由操作系统完成、带活体检测，才是真正能关门的人脸/指纹。
macOS 上表现为 Touch ID，iPhone / 带 Face ID 的 iPad 上就是 Face ID。

【三条硬事实，决定了下面的实现形状】
1. 私钥只存在于用户认证器（安全芯片 / iCloud 钥匙串），**服务器永远拿不到**，
   服务端只存公钥。所以「添加一个 passkey」必须由用户在浏览器里点一下完成——
   服务端只能签发注册挑战并校验回执，**没有服务端代注册这条路**。
2. 挑战（challenge）必须服务端保存、**一次性**、绑定用途（注册 / 登录）。
   web 容器是**单进程 uvicorn**（与 main.py 的 _ADMIN_FAILS / _RATE_BUCKETS 同一前提），
   故挑战放进程内字典 + TTL 即可。若日后扩到多 worker / 多副本，
   这里必须换成共享存储，否则挑战校验会随机失败 —— 这条写在这里以免被遗忘。
3. rp_id 必须是调用页 origin 的**可注册域后缀**。后台走 https://www.lanche.website，
   故 rp_id = lanche.website（裸域），origin 白名单同时接受 www 与裸域。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from typing import Optional

from app import config

try:  # 依赖缺失时不让整个应用起不来，只把 passkey 功能降级关掉
    from webauthn import (
        generate_authentication_options,
        generate_registration_options,
        options_to_json,
        verify_authentication_response,
        verify_registration_response,
    )
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
    from webauthn.helpers.structs import (
        AuthenticatorAttachment,
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )
    _LIBS_OK = True
    _IMPORT_ERR = ""
except Exception as _e:  # pragma: no cover - 仅在依赖未装时触发
    _LIBS_OK = False
    _IMPORT_ERR = str(_e)


# ============ 配置 ============

def rp_id() -> str:
    return os.getenv("WEBAUTHN_RP_ID", "lanche.website").strip()


def rp_name() -> str:
    return os.getenv("WEBAUTHN_RP_NAME", "Anki 小工坊 · 管理后台").strip()


def allowed_origins() -> list:
    """允许的 origin 白名单（浏览器地址栏里的那个 origin，带 scheme）。"""
    raw = os.getenv(
        "WEBAUTHN_ORIGINS",
        "https://www.lanche.website,https://lanche.website,https://router.lanche.website",
    )
    return [o.strip() for o in raw.split(",") if o.strip()]


def enabled() -> bool:
    """WebAuthn 是否可用（依赖是否装齐）。"""
    return _LIBS_OK


class WebAuthnError(Exception):
    """面向用户的 WebAuthn 校验失败（文案直接回前端）。"""


# ============ 挑战存储（进程内、一次性、带 TTL） ============

_CHALLENGE_TTL = 5 * 60          # 5 分钟够走完一次系统弹窗
_CHALLENGES: dict = {}


def _purge_challenges() -> None:
    now = time.time()
    for k in [k for k, v in _CHALLENGES.items() if v["exp"] < now]:
        _CHALLENGES.pop(k, None)


def _put_challenge(challenge: bytes, purpose: str, *,
                   require_uv: bool = True, admin_token: str = "") -> str:
    _purge_challenges()
    if len(_CHALLENGES) > 2000:          # 防被刷爆内存
        _CHALLENGES.clear()
    cid = secrets.token_urlsafe(18)
    _CHALLENGES[cid] = {
        "challenge": challenge,
        "purpose": purpose,              # "register" | "login"
        "require_uv": bool(require_uv),
        "admin_token": admin_token,      # 注册挑战绑定当时的登录态
        "exp": time.time() + _CHALLENGE_TTL,
    }
    return cid


def _take_challenge(cid: str, purpose: str) -> dict:
    """取出即删（一次性）。用途不符 / 过期 / 不存在都当失败。"""
    _purge_challenges()
    rec = _CHALLENGES.pop((cid or "").strip(), None)
    if not rec or rec["purpose"] != purpose or rec["exp"] < time.time():
        raise WebAuthnError("本次验证已过期或不存在，请重新发起")
    return rec


# ============ 凭据存取 ============

def _parse_cred(credential):
    """回执可能是 JSON 字符串或 dict，统一成 dict。"""
    if isinstance(credential, (bytes, bytearray)):
        credential = credential.decode("utf-8", "ignore")
    if isinstance(credential, str):
        try:
            credential = json.loads(credential)
        except Exception:
            raise WebAuthnError("凭据回执格式不正确")
    if not isinstance(credential, dict):
        raise WebAuthnError("凭据回执格式不正确")
    return credential


def _raw_id(credential: dict) -> str:
    rid = credential.get("rawId") or credential.get("id") or ""
    return str(rid).strip()


def list_credentials() -> list:
    """凭据清单（**不返回公钥**，前端只需要 id 与展示信息）。"""
    with config.connect_db() as c:
        rows = c.execute(
            "SELECT credential_id, sign_count, device_type, backed_up, transports,"
            "       nickname, aaguid, created_at, last_used_at"
            "  FROM admin_webauthn_credentials ORDER BY created_at DESC"
        ).fetchall()
    return [{
        "credential_id": r["credential_id"],
        "sign_count": r["sign_count"],
        "device_type": r["device_type"],
        "backed_up": bool(r["backed_up"]),
        "transports": json.loads(r["transports"] or "[]"),
        "nickname": r["nickname"] or "",
        "aaguid": r["aaguid"] or "",
        "created_at": r["created_at"],
        "last_used_at": r["last_used_at"] or 0,
    } for r in rows]


def count_credentials() -> int:
    with config.connect_db() as c:
        return int(c.execute(
            "SELECT COUNT(*) FROM admin_webauthn_credentials").fetchone()[0])


def get_credential(credential_id: str) -> Optional[dict]:
    with config.connect_db() as c:
        r = c.execute(
            "SELECT * FROM admin_webauthn_credentials WHERE credential_id = ?",
            ((credential_id or "").strip(),),
        ).fetchone()
    if not r:
        return None
    d = dict(r)
    d["transports"] = json.loads(d.get("transports") or "[]")
    return d


def delete_credential(credential_id: str) -> bool:
    with config.connect_db() as c:
        cur = c.execute(
            "DELETE FROM admin_webauthn_credentials WHERE credential_id = ?",
            ((credential_id or "").strip(),),
        )
    return cur.rowcount > 0


def _store_credential(verification, nickname: str, transports: list) -> dict:
    cid = bytes_to_base64url(verification.credential_id)
    now = int(time.time())
    with config.connect_db() as c:
        c.execute(
            "INSERT INTO admin_webauthn_credentials"
            " (credential_id, public_key, sign_count, device_type, backed_up,"
            "  transports, nickname, aaguid, created_at, last_used_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                cid,
                verification.credential_public_key,
                int(verification.sign_count or 0),
                str(getattr(verification, "credential_device_type", "") or ""),
                1 if getattr(verification, "credential_backed_up", False) else 0,
                json.dumps(transports or [], ensure_ascii=False),
                (nickname or "").strip()[:40],
                str(getattr(verification, "aaguid", "") or ""),
                now,
            ),
        )
    return {"credential_id": cid, "created_at": now}


# ============ 注册 ============

def _admin_handle() -> bytes:
    """稳定的 user handle（≤64 字节）。用于把凭据归属到这个管理员。"""
    user = os.getenv("ADMIN_USER", "admin").strip() or "admin"
    return hashlib.sha256(("ankicraft-admin-handle:" + user).encode()).digest()[:16]


def begin_registration(admin_token: str) -> dict:
    """签发注册挑战。要求调用方已通过密码登录（见 main.py 的 _require_admin）。"""
    if not _LIBS_OK:
        raise WebAuthnError("服务端未安装 WebAuthn 依赖：%s" % _IMPORT_ERR)
    user = os.getenv("ADMIN_USER", "admin").strip() or "admin"
    existing = [
        PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]))
        for r in list_credentials()
    ]
    options = generate_registration_options(
        rp_id=rp_id(),
        rp_name=rp_name(),
        user_id=_admin_handle(),
        user_name=user,
        user_display_name="%s（管理后台）" % user,
        authenticator_selection=AuthenticatorSelectionCriteria(
            # platform = 本机认证器（Touch ID / Face ID / Windows Hello）；
            # resident_key required = 可发现凭据，登录时不必先输账号；
            # user_verification required = 必须做用户验证（生物识别或设备 PIN）。
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=existing,   # 同一个认证器不重复注册
    )
    cid = _put_challenge(options.challenge, "register",
                         require_uv=True, admin_token=admin_token)
    return {
        "challenge_id": cid,
        "options": json.loads(options_to_json(options)),
        "rp_id": rp_id(),
    }


def complete_registration(challenge_id: str, credential, nickname: str = "") -> dict:
    if not _LIBS_OK:
        raise WebAuthnError("服务端未安装 WebAuthn 依赖：%s" % _IMPORT_ERR)
    cred = _parse_cred(credential)
    rec = _take_challenge(challenge_id, "register")
    try:
        verification = verify_registration_response(
            credential=cred,
            expected_challenge=rec["challenge"],
            expected_rp_id=rp_id(),
            expected_origin=allowed_origins(),
            require_user_verification=True,
        )
    except Exception as e:
        raise WebAuthnError("注册校验未通过：%s" % e)

    transports = []
    try:
        transports = list((cred.get("response") or {}).get("transports") or [])
    except Exception:
        pass
    saved = _store_credential(verification, nickname, transports)
    saved["user_verified"] = bool(getattr(verification, "user_verified", False))
    saved["backed_up"] = bool(getattr(verification, "credential_backed_up", False))
    return saved


# ============ 登录 ============

def begin_authentication(mode: str = "biometric") -> dict:
    """签发登录挑战。

    mode:
      · "biometric"（默认）→ user_verification=required：必须做用户验证
        （macOS 上就是 Touch ID，Face ID 设备上就是刷脸；系统可回落到设备 PIN）。
      · "passkey"          → user_verification=preferred：由系统自行决定要不要验证。
    ⚠️ WebAuthn 没有「只要人脸、不许用 PIN」的开关，生物识别与设备 PIN 都算
       通过 user verification —— 这是协议层的能力边界，不是本实现的取舍。
    """
    if not _LIBS_OK:
        raise WebAuthnError("服务端未安装 WebAuthn 依赖：%s" % _IMPORT_ERR)
    require_uv = (mode != "passkey")
    options = generate_authentication_options(
        rp_id=rp_id(),
        # allow_credentials 留空 = 走可发现凭据（usernameless）：浏览器直接列出
        # 本机所有该 rp_id 的 passkey，不需要先输账号。
        allow_credentials=[],
        user_verification=(UserVerificationRequirement.REQUIRED if require_uv
                           else UserVerificationRequirement.PREFERRED),
    )
    cid = _put_challenge(options.challenge, "login", require_uv=require_uv)
    return {
        "challenge_id": cid,
        "options": json.loads(options_to_json(options)),
        "rp_id": rp_id(),
    }


def complete_authentication(challenge_id: str, credential) -> dict:
    """校验登录回执。成功返回被使用的凭据行（调用方据此签发管理会话）。"""
    if not _LIBS_OK:
        raise WebAuthnError("服务端未安装 WebAuthn 依赖：%s" % _IMPORT_ERR)
    cred = _parse_cred(credential)
    rec = _take_challenge(challenge_id, "login")

    credential_id = _raw_id(cred)
    if not credential_id:
        raise WebAuthnError("凭据回执缺少 rawId")
    row = get_credential(credential_id)
    if not row:
        raise WebAuthnError("该凭据未在本后台注册")

    try:
        verification = verify_authentication_response(
            credential=cred,
            expected_challenge=rec["challenge"],
            expected_rp_id=rp_id(),
            expected_origin=allowed_origins(),
            credential_public_key=row["public_key"],
            credential_current_sign_count=int(row["sign_count"] or 0),
            require_user_verification=bool(rec["require_uv"]),
        )
    except Exception as e:
        raise WebAuthnError("登录校验未通过：%s" % e)

    now = int(time.time())
    with config.connect_db() as c:
        c.execute(
            "UPDATE admin_webauthn_credentials"
            "   SET sign_count = ?, last_used_at = ?"
            " WHERE credential_id = ?",
            (int(verification.new_sign_count or 0), now, credential_id),
        )
    row = dict(row)
    row["user_verified"] = bool(getattr(verification, "user_verified", False))
    row["backed_up"] = bool(getattr(verification, "credential_backed_up", False))
    row["last_used_at"] = now
    return row
