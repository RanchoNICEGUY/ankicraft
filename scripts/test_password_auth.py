#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""密码认证与防爆破单元测试（在临时数据库上运行，零副作用）。"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

tmpdir = tempfile.mkdtemp(prefix="pwd-auth-test-")
os.environ["DATABASE_PATH"] = os.path.join(tmpdir, "app.db")
os.environ["MOCK_MODE"] = "1"

from starlette.testclient import TestClient

from app import auth, config
import main

client = TestClient(main.app)
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print("   %-48s %s  %s" % (name, "PASS" if cond else "FAIL", detail))


def test_password_lifecycle():
    print("\n== 密码认证功能与安全策略测试 ==")
    auth.init_db()

    email = "test_user@example.com"
    pwd = "secretPassword123"

    # 1. 未注册用户尝试密码登录
    try:
        auth.login_with_password(email, pwd)
        check("未注册用户密码登录被拒绝", False)
    except auth.AuthError as e:
        check("未注册用户密码登录被拒绝", "尚未注册" in str(e), str(e))

    # 2. 通过验证码登录自动注册该用户
    # 手动在库里模拟一条验证码
    with auth._conn() as c:
        now = int(time.time())
        c.execute(
            "INSERT INTO email_codes (email, code, ip, used, created_at, expires_at) "
            "VALUES (?, '123456', '127.0.0.1', 0, ?, ?)",
            (email, now, now + 600),
        )
    res = auth.login(email, "123456")
    check("验证码登录成功创建用户", res.get("email") == email)
    check("新注册用户 has_password 为 False", res.get("has_password") is False)

    # 3. 尚未设密码的用户尝试密码登录
    try:
        auth.login_with_password(email, pwd)
        check("未设密码用户密码登录提示先设密码", False)
    except auth.AuthError as e:
        check("未设密码用户密码登录提示先设密码", "尚未设置密码" in str(e), str(e))

    # 4. 设置短于 6 位的密码被拒绝
    try:
        auth.set_password(email, "12345")
        check("密码少于6位被拒绝", False)
    except auth.AuthError as e:
        check("密码少于6位被拒绝", "不能少于 6 位" in str(e), str(e))

    # 5. 首次设置合规密码成功
    set_res = auth.set_password(email, pwd)
    check("首次设置合规密码成功", set_res.get("ok") is True)

    # 6. 使用正确密码登录
    login_res = auth.login_with_password(email, pwd)
    check("正确密码登录成功", bool(login_res.get("token")), f"token={login_res.get('token')[:8]}...")
    check("登录结果带 has_password=True", login_res.get("has_password") is True)
    token = login_res["token"]

    # 7. user_from_token 与 /api/me 校验
    u = auth.user_from_token(token)
    check("user_from_token 包含 has_password=True", u.get("has_password") is True)

    me_resp = client.get("/api/me", headers={"X-Auth-Token": token})
    check("/api/me 返回 has_password=True", me_resp.status_code == 200 and me_resp.json().get("has_password") is True)

    # 8. 修改密码：原密码错误被拒绝
    try:
        auth.set_password(email, "newPassword456", old_password="wrongPassword")
        check("原密码错误修改被拒绝", False)
    except auth.AuthError as e:
        check("原密码错误修改被拒绝", "原密码不正确" in str(e), str(e))

    # 9. 修改密码：原密码正确修改成功
    new_pwd = "newPassword456"
    auth.set_password(email, new_pwd, old_password=pwd)
    # 用旧密码登录应该失败
    try:
        auth.login_with_password(email, pwd)
        check("旧密码已失效", False)
    except auth.AuthError as e:
        check("旧密码已失效", "密码不正确" in str(e), str(e))

    # 用新密码登录成功
    new_login = auth.login_with_password(email, new_pwd)
    check("新密码登录成功", bool(new_login.get("token")))

    # 10. 防爆破测试：连续输错 5 次被临时锁定 15 分钟
    for i in range(1, 5):
        try:
            auth.login_with_password(email, "wrongPassword")
        except auth.AuthError as e:
            check(f"输错第 {i} 次提示剩余次数", f"还可尝试 {5 - i} 次" in str(e), str(e))

    # 第 5 次输错
    try:
        auth.login_with_password(email, "wrongPassword")
        check("第5次输错触发锁定", False)
    except auth.AuthError as e:
        check("第5次输错触发锁定", "锁定 15 分钟" in str(e), str(e))

    # 锁定中即便输入正确密码也会被阻拦
    try:
        auth.login_with_password(email, new_pwd)
        check("锁定期间禁止密码登录", False)
    except auth.AuthError as e:
        check("锁定期间禁止密码登录", "临时锁定" in str(e), str(e))

    # 11. 验证码登录可直接解锁
    with auth._conn() as c:
        now = int(time.time())
        c.execute(
            "INSERT INTO email_codes (email, code, ip, used, created_at, expires_at) "
            "VALUES (?, '654321', '127.0.0.1', 0, ?, ?)",
            (email, now, now + 600),
        )
    unlock_res = auth.login(email, "654321")
    check("验证码登录成功突破锁定", bool(unlock_res.get("token")))

    # 验证码登录后，密码登录锁定被解除，且正确密码再次可登录
    unlocked_login = auth.login_with_password(email, new_pwd)
    check("验证码登录后密码锁定已自动解除", bool(unlocked_login.get("token")))

    # 12. HTTP 接口测试
    # POST /api/auth/login-password
    api_login_resp = client.post("/api/auth/login-password", json={"email": email, "password": new_pwd})
    check("POST /api/auth/login-password 接口 200", api_login_resp.status_code == 200 and "token" in api_login_resp.json())

    # POST /api/auth/set-password (带 token)
    api_set_resp = client.post(
        "/api/auth/set-password",
        json={"password": "apiNewPassword789", "old_password": new_pwd},
        headers={"X-Auth-Token": token},
    )
    check("POST /api/auth/set-password 接口 200", api_set_resp.status_code == 200 and api_set_resp.json().get("ok") is True)

    # 13. 重置密码 reset_password_with_code 测试
    with auth._conn() as c:
        now = int(time.time())
        c.execute(
            "INSERT INTO email_codes (email, code, ip, used, created_at, expires_at) "
            "VALUES (?, '888888', '127.0.0.1', 0, ?, ?)",
            (email, now, now + 600),
        )
    reset_resp = client.post(
        "/api/auth/reset-password",
        json={"email": email, "code": "888888", "new_password": "resetPassword999"},
    )
    check("POST /api/auth/reset-password 重置密码 200", reset_resp.status_code == 200 and reset_resp.json().get("ok") is True)

    # 用重置后的密码登录
    after_reset_login = auth.login_with_password(email, "resetPassword999")
    check("重置后新密码登录成功", bool(after_reset_login.get("token")))


if __name__ == "__main__":
    test_password_lifecycle()
    total = len(results)
    passed = sum(1 for r in results if r)
    print("\n" + "-" * 70)
    print(f"全部 {total} 项测试，通过 {passed} 项，失败 {total - passed} 项。")
    if passed != total:
        sys.exit(1)
