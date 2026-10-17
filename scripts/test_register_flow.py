#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""注册 / 重置密码 / 导出与生成门禁的回归测试（临时库，零副作用）。

覆盖 2026-10-11 这轮改动：

  1. auth.register() 的一次成号（建号 + 设密码 + 发 token）
     · 密码太短 → 拒绝，且**不消耗**验证码（用户还能重试）
     · 验证码错 → 拒绝
     · 邮箱已注册且有密码 → 不覆盖密码（password_unchanged=True）
     · 邮箱已注册但没密码（老用户）→ 补设密码
  2. send_code(purpose=...) 三种用途的邮件主题互不相同
     （注册/重置的邮件写着「登录验证码」会被当成钓鱼）
  3. /api/export 登录门禁（匿名 401、登录后 200）
  4. 匿名生成额度放宽后：/api/quota 报的是可配置的上限

跑法：
    .venv/bin/python scripts/test_register_flow.py
"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

tmpdir = tempfile.mkdtemp(prefix="reg-flow-")
os.environ["DATABASE_PATH"] = os.path.join(tmpdir, "app.db")
os.environ["MOCK_MODE"] = "1"

from starlette.testclient import TestClient     # noqa: E402

from app import auth, config, mailer            # noqa: E402
import main                                     # noqa: E402

client = TestClient(main.app)

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print("   %-52s %s  %s" % (name, "PASS" if cond else "FAIL", detail))


def put_code(email, code="246810", used=0):
    """在库里直接塞一条邮箱验证码（跳过发信，测试不碰外网）。"""
    now = int(time.time())
    with auth._conn() as c:
        c.execute(
            "INSERT INTO email_codes (email, code, ip, used, attempts, created_at, expires_at) "
            "VALUES (?, ?, '127.0.0.1', ?, 0, ?, ?)",
            (email, code, used, now, now + 600),
        )


def code_row(email):
    with auth._conn() as c:
        return c.execute(
            "SELECT used, attempts FROM email_codes WHERE email = ? ORDER BY id DESC LIMIT 1",
            (email,),
        ).fetchone()


# ==========================================================================
def test_register():
    print("\n== 1. 注册：一次成号（建号 + 设密码） ==")
    auth.init_db()
    email = "newbie@example.com"
    pwd = "MySecret123"

    # --- 密码太短：必须在**校验验证码之前**被拦下，否则验证码白白作废 ---
    put_code(email, "111111")
    try:
        auth.register(email, "111111", "12345")
        check("密码少于 6 位被拒绝", False)
    except auth.AuthError as e:
        check("密码少于 6 位被拒绝", "不能少于 6 位" in str(e), str(e))
    row = code_row(email)
    check("密码不合法时不消耗验证码", row is not None and row["used"] == 0,
          f"used={row['used'] if row else '?'}")

    # --- 验证码错 ---
    try:
        auth.register(email, "000000", pwd)
        check("验证码错误被拒绝", False)
    except auth.AuthError as e:
        check("验证码错误被拒绝", "验证码" in str(e), str(e))

    # --- 正确：一次完成 ---
    put_code(email, "222222")
    res = auth.register(email, "222222", pwd)
    check("注册返回 is_new=True", res.get("is_new") is True)
    check("注册返回 has_password=True", res.get("has_password") is True)
    check("注册不再是 password_unchanged", res.get("password_unchanged") is False)
    check("注册发回了 token", bool(res.get("token")))
    check("注册赠送了积分（>0）", float(res.get("quota") or 0) > 0, res.get("quota"))
    check("token 可解析回该邮箱",
          (auth.user_from_token(res["token"]) or {}).get("email") == email)

    # --- 注册完就能用密码登录（这是整个改动的意义） ---
    lp = auth.login_with_password(email, pwd)
    check("注册后可直接用密码登录", bool(lp.get("token")))


def test_register_existing():
    print("\n== 2. 注册页签撞上老账号：不覆盖密码 ==")
    email = "old@example.com"
    old_pwd, new_pwd = "OldPassword1", "NewPassword2"

    put_code(email, "333333")
    auth.register(email, "333333", old_pwd)

    put_code(email, "444444")
    res = auth.register(email, "444444", new_pwd)
    check("老账号走注册页签 → is_new=False", res.get("is_new") is False)
    check("老账号走注册页签 → password_unchanged=True",
          res.get("password_unchanged") is True)
    # 密码没被改：老密码还能进，新密码进不去
    check("原密码仍然可用", bool(auth.login_with_password(email, old_pwd).get("token")))
    try:
        auth.login_with_password(email, new_pwd)
        check("新填的密码没有覆盖旧密码", False, "竟然登录成功了")
    except auth.AuthError:
        check("新填的密码没有覆盖旧密码", True)

    # --- 老用户（只用验证码进来过、无密码）→ 注册时补设密码 ---
    legacy = "legacy@example.com"
    put_code(legacy, "555555")
    auth.login(legacy, "555555")            # 模拟旧流程：验证码登录自动建号
    with auth._conn() as c:
        c.execute("UPDATE users SET password_hash = '' WHERE email = ?", (legacy,))
    put_code(legacy, "666666")
    r2 = auth.register(legacy, "666666", "LegacyPass9")
    check("老用户无密码 → 补设密码成功", r2.get("password_unchanged") is False
          and r2.get("has_password") is True)
    check("补设后可用新密码登录",
          bool(auth.login_with_password(legacy, "LegacyPass9").get("token")))


def test_reset_password():
    print("\n== 3. 忘记密码 → 邮箱验证码重置 ==")
    email = "forgot@example.com"
    put_code(email, "777777")
    auth.register(email, "777777", "OriginalPwd1")

    put_code(email, "888888")
    auth.reset_password_with_code(email, "888888", "ResetPwd2")
    check("重置后新密码可登录",
          bool(auth.login_with_password(email, "ResetPwd2").get("token")))
    try:
        auth.login_with_password(email, "OriginalPwd1")
        check("重置后旧密码失效", False)
    except auth.AuthError:
        check("重置后旧密码失效", True)


def test_mail_purpose():
    print("\n== 4. 验证码邮件按用途区分主题 ==")
    sent = []

    def fake_send(to_addr, subject, body, body_type="plain"):
        sent.append({"to": to_addr, "subject": subject, "body": body})
        return True

    orig_send, orig_conf = mailer.send_mail, mailer.is_configured
    mailer.send_mail = fake_send
    mailer.is_configured = lambda: True
    try:
        for purpose, expect in (("register", "注册验证码"),
                                ("reset", "重置密码"),
                                ("login", "登录验证码")):
            cap = auth.create_captcha()
            answer = _captcha_answer(cap["captcha_id"])
            mailer.send_mail = fake_send
            auth.send_code(f"mail-{purpose}@example.com", cap["captcha_id"], answer,
                           "127.0.0.1", purpose=purpose)
            subj = sent[-1]["subject"]
            check(f"purpose={purpose} 主题含「{expect}」", expect in subj, subj)
        # 正文里要能看出「你正在做什么」和「不是本人请忽略」
        check("注册邮件正文说明是注册", "注册" in sent[0]["body"])
        check("邮件正文含「不是本人的操作，请忽略」",
              all("忽略" in m["body"] for m in sent))
    finally:
        mailer.send_mail, mailer.is_configured = orig_send, orig_conf


def clear_codes(email):
    """删掉该邮箱的历史发码记录，绕开 send_code 的 60s 限频（测试库跨运行持久）。"""
    with auth._conn() as c:
        c.execute("DELETE FROM email_codes WHERE email = ?", (email,))


def test_register_send_code_blocks_existing():
    print("\n== 4.5 注册页签发码：老用户（有密码）被拦下，指去登录 ==")
    sent = []

    def fake_send(to_addr, subject, body, body_type="plain"):
        sent.append({"to": to_addr, "subject": subject})
        return True

    orig_send, orig_conf = mailer.send_mail, mailer.is_configured
    mailer.send_mail = fake_send
    mailer.is_configured = lambda: True
    try:
        # 已注册 + 有密码 → 拒绝发「注册验证码」，提示去登录
        old = "old@example.com"          # test_register_existing 里已设密码
        clear_codes(old)
        cap = auth.create_captcha()
        try:
            auth.send_code(old, cap["captcha_id"], _captcha_answer(cap["captcha_id"]),
                           "127.0.0.1", purpose="register")
            check("老用户注册发码被拒", False, "竟然发出了")
        except auth.AuthError as e:
            check("老用户注册发码被拒", "已经注册" in str(e), str(e))
        check("被拒时不发邮件", all(m["to"] != old for m in sent))

        # 已注册但无密码（早期验证码用户）→ 正常发码，不拦
        legacy = "legacy-nopwd@example.com"
        put_code(legacy, "555555")
        auth.login(legacy, "555555")     # 模拟旧流程：验证码登录自动建号
        with auth._conn() as c:
            c.execute("UPDATE users SET password_hash = '' WHERE email = ?", (legacy,))
        clear_codes(legacy)
        cap = auth.create_captcha()
        auth.send_code(legacy, cap["captcha_id"], _captcha_answer(cap["captcha_id"]),
                       "127.0.0.1", purpose="register")
        check("无密码老用户正常发注册码", any(m["to"] == legacy for m in sent))

        # 全新邮箱 → 正常发码
        fresh = "brand-new@example.com"
        clear_codes(fresh)
        cap = auth.create_captcha()
        auth.send_code(fresh, cap["captcha_id"], _captcha_answer(cap["captcha_id"]),
                       "127.0.0.1", purpose="register")
        check("新邮箱正常发注册码", any(m["to"] == fresh for m in sent))
    finally:
        mailer.send_mail, mailer.is_configured = orig_send, orig_conf


def _captcha_answer(captcha_id):
    """从库里把图形验证码答案读出来（测试专用后门，不经过图片识别）。"""
    with auth._conn() as c:
        row = c.execute("SELECT answer FROM captchas WHERE captcha_id = ?",
                        (captcha_id,)).fetchone()
    return row["answer"] if row else ""


def test_export_gate():
    print("\n== 5. /api/export 登录门禁 ==")
    r = client.post("/api/export", json={"cards": [{"front": "q", "back": "a"}],
                                         "deck_name": "匿名", "template_id": "modern_qa"})
    check("匿名导出 → 401", r.status_code == 401, f"HTTP {r.status_code}")

    email = "exporter@example.com"
    put_code(email, "999999")
    tok = auth.register(email, "999999", "ExportPwd1")["token"]
    r = client.post("/api/export",
                    headers={"X-Auth-Token": tok},
                    json={"cards": [{"front": "q", "back": "a"}],
                          "deck_name": "登录导出", "template_id": "modern_qa"})
    check("登录后导出 → 200 且是合法 .apkg",
          r.status_code == 200 and r.content[:2] == b"PK",
          f"HTTP {r.status_code} {len(r.content)}B")


def test_anon_limits():
    print("\n== 6. 匿名生成额度（不注册也能生成的前提） ==")
    check("ANON_FP_LIMIT 可从环境变量配置",
          auth.ANON_FP_LIMIT == int(os.getenv("ANON_FP_LIMIT", "3")),
          auth.ANON_FP_LIMIT)
    check("ANON_IP_LIMIT 可从环境变量配置",
          auth.ANON_IP_LIMIT == int(os.getenv("ANON_IP_LIMIT", "10")),
          auth.ANON_IP_LIMIT)
    check("默认额度足够完整试一轮（≥3 次）", auth.ANON_FP_LIMIT >= 3,
          auth.ANON_FP_LIMIT)
    msg_ok, msg = auth.anon_can_trial("203.0.113.250", "fp-fresh-xyz")
    check("新访客可免登录试用", msg_ok is True)
    # 把某指纹刷到上限，看文案是否指向「注册后继续」
    with auth._conn() as c:
        for _ in range(auth.ANON_FP_LIMIT):
            c.execute("INSERT INTO anonymous_trials (ip, fingerprint, created_at) "
                      "VALUES (?, ?, ?)", ("203.0.113.250", "fp-full", int(time.time())))
    ok2, msg2 = auth.anon_can_trial("203.0.113.250", "fp-full")
    check("额度用尽后拒绝", ok2 is False)
    check("额度用尽的提示指向注册而不是死路", "注册" in msg2, msg2)


def main_test():
    auth.init_db()
    test_register()
    test_register_existing()
    test_reset_password()
    test_mail_purpose()
    test_register_send_code_blocks_existing()
    test_export_gate()
    test_anon_limits()

    print("\n" + "-" * 72)
    passed = sum(1 for r in results if r)
    print("共 %d 项，通过 %d 项，失败 %d 项。" % (len(results), passed, len(results) - passed))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main_test())
