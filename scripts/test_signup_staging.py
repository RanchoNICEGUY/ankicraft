#!/usr/bin/env python3
"""
S-02 防刷回归测试。

S-02：分享奖励加门槛——账号未「建立」（bonus_unlocked=0）时拒发，建立后可领。
（S-04 积分锁仓已于 2026-10-17 撤除：注册即送全额 100，不再分批。）

隔离：DATABASE_PATH 指向 /tmp 临时库，不碰真实库。
"""
import importlib.util
import os
import sys
import tempfile
import time

# 必须在 import auth 之前把数据库指到临时文件
_tmp = os.path.join(tempfile.gettempdir(), f"test_signup_{os.getpid()}_{int(time.time())}.db")
os.environ["DATABASE_PATH"] = _tmp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app.credits as credits
import app.auth as auth

failures = []


def check(name, cond, extra=""):
    if cond:
        print(f"   ✅ {name}")
    else:
        print(f"   ❌ {name}  {extra}")
        failures.append(name)


# 1) 常量自洽：即时 + 分批 = 总额
immediate = credits.SIGNUP_BONUS_IMMEDIATE
staged = round(float(credits.FREE_CREDITS) - immediate, 2)
check("常量自洽 immediate+staged==FREE_CREDITS",
      abs(immediate + staged - credits.FREE_CREDITS) < 1e-6,
      f"({immediate}+{staged} vs {credits.FREE_CREDITS})")
check("即时 == 总额（注册即送 100）", abs(immediate - credits.FREE_CREDITS) < 1e-6)

auth.init_db()

now = int(time.time())


def new_user(email):
    """直接走真实注册路径：插验证码 → 调 login。"""
    with auth._conn() as c:
        c.execute(
            "INSERT INTO email_codes (email, code, ip, used, attempts, created_at, expires_at) "
            "VALUES (?, '123456', '', 0, 0, ?, ?)",
            (email, now, now + 600),
        )
    res = auth.login(email, "123456")
    return res


# 2) 新用户注册：即全额到账 100，无锁仓
r = new_user("s04_new@example.com")
check("新用户 is_new", r.get("is_new") is True)
check("新用户即时 quota == 100", abs(float(r["quota"]) - credits.FREE_CREDITS) < 1e-6,
      f"quota={r['quota']}")
with auth._conn() as c:
    row = c.execute(
        "SELECT signup_bonus_staged, bonus_unlocked FROM users WHERE email = ?",
        ("s04_new@example.com",),
    ).fetchone()
check("新用户 staged == 0", abs(float(row["signup_bonus_staged"])) < 1e-6,
      f"staged={row['signup_bonus_staged']}")
check("新用户 bonus_unlocked == 0", int(row["bonus_unlocked"]) == 0)

# 3) S-02：未建立的号领分享奖励 → 拒发
a = auth.award_task("s04_new@example.com", "share")
check("未建立账号领分享奖励被拒", a.get("ok") is False, str(a))
check("拒发时不加积分", a.get("quota_add") == 0)

# 4) 首次生成结算（reserved==actual，无退款） → 余额不变，账户「建立」解锁分享门
q = auth.settle_quota("s04_new@example.com", 5.0, 5.0)
check("settle 后余额仍为 100", abs(float(q) - credits.FREE_CREDITS) < 1e-6, f"q={q}")
with auth._conn() as c:
    row = c.execute(
        "SELECT signup_bonus_staged, bonus_unlocked FROM users WHERE email = ?",
        ("s04_new@example.com",),
    ).fetchone()
check("解锁后 staged == 0", abs(float(row["signup_bonus_staged"])) < 1e-6)
check("解锁后 bonus_unlocked == 1", int(row["bonus_unlocked"]) == 1)

# 5) 建立后的号领分享奖励 → 成功 +25
a2 = auth.award_task("s04_new@example.com", "share")
check("建立账号领分享奖励成功", a2.get("ok") is True, str(a2))
check("分享奖励 +25", abs(float(a2.get("quota_add", 0)) - credits.TASK_REWARD_CREDITS) < 1e-6)
check("领取后余额 == 125", abs(float(a2.get("quota", 0)) - 125.0) < 1e-6,
      f"quota={a2.get('quota')}")

# 6) S-02：重复领取被拒（每任务每账号一次）
a3 = auth.award_task("s04_new@example.com", "share")
check("重复领取分享奖励被拒", a3.get("ok") is False)

# 7) 祖父化：存量老用户（bonus_unlocked=1）可直接领分享奖励
with auth._conn() as c:
    c.execute(
        "INSERT INTO users (email, quota, signup_bonus_staged, bonus_unlocked, created_at) "
        "VALUES (?, 200, 0, 1, ?)",
        ("s04_old@example.com", now),
    )
a4 = auth.award_task("s04_old@example.com", "share")
check("祖父化老用户可直接领分享奖励", a4.get("ok") is True, str(a4))

# 8) 迁移列存在（用真实库结构验证）
with auth._conn() as c:
    cols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
check("users 含 signup_bonus_staged 列", "signup_bonus_staged" in cols)
check("users 含 bonus_unlocked 列", "bonus_unlocked" in cols)

# 清理临时库
try:
    os.remove(_tmp)
except OSError:
    pass

print()
if failures:
    print(f"❌ 失败 {len(failures)} 项：{failures}")
    sys.exit(1)
print("✅ S-02 防刷 + 注册即送 100 回归全部通过")
