"""订阅时长端到端回归测试（走真实 orders/auth 代码路径，只替换「面包多返回」）。

为什么必须留着这个测试：
    用户明确要求「不要买了 3 个月显示你一个月后过期」。而线上真实订阅单极少，
    靠等真实订单来验证计费是不现实的。这里用模拟 payload 把时长判定的
    **三级回退**全部跑穿，任何一次改动把链路改坏都会在这里当场暴露。

三级回退（mark_paid 里）：
    1) 面包多 order-detail 给了 rounds/months 等周期字段 → 直接用
    2) 没给 → 用「实付金额 ÷ 单价(¥25)」的整数倍兜底
    3) 都拿不到 → 保守按 1 个月

用法：
    .venv/bin/python scripts/test_subscription.py
退出码 0 = 全部通过，1 = 有失败项。

隔离保证：
    · DATABASE_PATH 指向临时目录，绝不碰 data/app.db
    · DINGTALK_WEBHOOK 置空，绝不推真实通知
    · MBD_DEV_KEY 置空，绝不真发请求
"""
import datetime
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

# 项目根目录（本文件在 <root>/scripts/ 下）
ROOT = Path(__file__).resolve().parent.parent

_TMP = tempfile.mkdtemp(prefix="subtest_")
_DB = str(Path(_TMP) / "test.db")
os.environ["DATABASE_PATH"] = _DB
os.environ["DINGTALK_WEBHOOK"] = ""
os.environ["MBD_DEV_KEY"] = ""

sys.path.insert(0, str(ROOT))

from app import auth, orders, payment  # noqa: E402

auth.init_db()
orders.init_db()

EMAIL = "sub@example.com"
NOW = int(time.time())
FAILS = []


# ---------------------------------------------------------------- 工具函数
def fmt(ts):
    return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d") if ts else "(无)"


def months_between(a, b):
    """粗略月差（30.44 天/月），用于断言。"""
    return round((b - a) / (30.44 * 86400), 1)


def seed_user(email=EMAIL, vip=0, expires=0, quota=0.0):
    c = sqlite3.connect(_DB)
    c.execute(
        "INSERT OR REPLACE INTO users (email, quota, vip, vip_expires_at, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (email, quota, vip, expires, NOW),
    )
    c.commit()
    c.close()


def read_user(email=EMAIL):
    c = sqlite3.connect(_DB)
    c.row_factory = sqlite3.Row
    r = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    c.close()
    return dict(r) if r else None


def place(product, out_id, amount, rounds=None, expire_at=None, email=EMAIL):
    """下一单并模拟面包多支付成功回执。"""
    p = orders.PRODUCTS[product]
    orders.create_local_order(out_id, product, p[1], p[2], user_email=email, notify=False)
    result = {"state": "success", "orderamount": amount, "urlkey": p[3], "paytime": NOW}
    if rounds is not None:
        result["rounds"] = rounds
    if expire_at is not None:
        result["expire_at"] = expire_at
    return orders.mark_paid(out_id, order_id="x" * 32, mbd_result=result)


def check(label, got, expect, tol=0.6):
    """expect 为具体值时按容差比较；为 (lo, hi) 时按区间。"""
    if isinstance(expect, tuple):
        ok = expect[0] <= got <= expect[1]
        exp_s = f"{expect[0]}~{expect[1]}"
    else:
        ok = abs(got - expect) <= tol
        exp_s = str(expect)
    print(f"  {'✅' if ok else '❌'} {label}: 实际={got} 期望={exp_s}")
    if not ok:
        FAILS.append(label)


# ---------------------------------------------------------------- 场景
def s1_multiplier_fallback():
    print("=" * 70)
    print("场景 1：买 3 个月（付 ¥75，面包多**不给** rounds → 走金额倍数兜底）")
    print("=" * 70)
    seed_user()
    o = place("subscribe25", "t1", amount=75.0)  # 75/25 = 3
    u = read_user()
    exp1 = int(u["vip_expires_at"])
    check("会员时长（月）", months_between(NOW, exp1), (2.8, 3.2))
    check("订单记录 vip_months", int(o.get("vip_months") or 0), 3)
    check("积分按 3 倍发放", float(o.get("quota_granted") or 0), 30000.0, tol=1)
    print(f"     到期日：{fmt(exp1)}")


def s2_rounds_priority():
    print("\n" + "=" * 70)
    print("场景 2：买 6 个月（付 ¥150，面包多**给了** rounds=6 → 优先用 rounds）")
    print("=" * 70)
    seed_user()
    o = place("subscribe25", "t2", amount=150.0, rounds=6)
    u = read_user()
    check("会员时长（月）", months_between(NOW, int(u["vip_expires_at"])), (5.8, 6.2))
    check("订单记录 vip_months", int(o.get("vip_months") or 0), 6)


def s3_renewal_extends():
    print("\n" + "=" * 70)
    print("场景 3：续费顺延 —— 已有剩余 3 个月，再买 6 个月，应得约 9 个月")
    print("=" * 70)
    three_m = auth._add_months(NOW, 3)
    seed_user(expires=three_m, vip=1)
    o = place("subscribe25", "t3", amount=150.0, rounds=6)
    u = read_user()
    exp3 = int(u["vip_expires_at"])
    check("顺延后总时长（月）", months_between(NOW, exp3), (8.8, 9.2))
    check("确实在原到期日之后", 1 if exp3 > three_m else 0, 1, tol=0)
    print(f"     原到期 {fmt(three_m)} → 续费后 {fmt(exp3)}")
    print(f"     vip_prev（本单授予前到期时间）：{fmt(int(o.get('vip_prev') or 0))}")
    return three_m


def s4_refund_restores(three_m):
    print("\n" + "=" * 70)
    print("场景 4：退款还原 —— 退掉后一笔，应回到前一笔的到期日（不清零）")
    print("=" * 70)
    orders.mark_refunded("t3")
    u = read_user()
    exp4 = int(u["vip_expires_at"])
    check("退款后到期日 == 原 3 个月", abs(exp4 - three_m), 0, tol=60)
    check("退款后 vip 仍为 1（未误删）", int(u["vip"] or 0), 1, tol=0)
    print(f"     还原为 {fmt(exp4)}（原 {fmt(three_m)}）")


def s5_permanent_not_downgraded():
    print("\n" + "=" * 70)
    print("场景 5：永久会员不降级 —— vip=1 且 expires_at=0 时买订阅不应被改成有限期")
    print("=" * 70)
    seed_user(vip=1, expires=0)
    place("subscribe25", "t5", amount=25.0, rounds=1)
    u = read_user()
    check("expires_at 仍为 0（永久）", int(u["vip_expires_at"] or 0), 0, tol=0)
    print(f"     vip={u['vip']} expires={fmt(u['vip_expires_at'])}")


def s6_expire_at_authoritative():
    print("\n" + "=" * 70)
    print("场景 6：面包多直接给 expire_at 时，以它为权威值")
    print("=" * 70)
    seed_user()
    mbd_exp = auth._add_months(NOW, 12)
    place("subscribe25", "t6", amount=25.0, expire_at=mbd_exp)
    u = read_user()
    check("以 expire_at 为准（月）", months_between(NOW, int(u["vip_expires_at"])), (11.8, 12.2))
    print(f"     到期日：{fmt(u['vip_expires_at'])}（面包多给的是 {fmt(mbd_exp)}）")


def s7_non_subscription():
    print("\n" + "=" * 70)
    print("场景 7：非订阅单不受影响（9.9 卡券包不应产生会员）")
    print("=" * 70)
    seed_user()
    o = place("coupon9.9", "t7", amount=9.9)
    u = read_user()
    check("非订阅单不授予会员", int(u["vip_expires_at"] or 0), 0, tol=0)
    check("非订阅单积分 = 1000", float(o.get("quota_granted") or 0), 1000.0, tol=1)


def s8_dirty_amount_guard():
    print("\n" + "=" * 70)
    print("场景 8：金额脏数据防护 —— 付 ¥37.5（1.5 倍）不应放大成 2 个月")
    print("=" * 70)
    seed_user()
    o = place("subscribe25", "t8", amount=37.5)
    m8 = int(o.get("vip_months") or 0)
    check("非整数倍回退为 1 个月", m8, 1, tol=0)
    print(f"     vip_months={m8}（37.5/25=1.5，非整数 → 保守按 1 份）")


def s9_field_probe():
    print("\n" + "=" * 70)
    print("场景 9：payment.subscription_info 字段探测（模拟面包多各种可能字段名）")
    print("=" * 70)
    month_cases = [({"rounds": 3}, "rounds", "rounds"), ({"month": 6}, "month", "month"),
                   ({"duration": 12}, "duration", "duration"), ({"period": 2}, "period", "period"),
                   ({"cycles": 6}, "cycles", "cycles")]
    for payload, label, key in month_cases:
        info = payment.subscription_info(payload)
        ok = info["months"] == payload[key]
        print(f"  {'✅' if ok else '❌'} {label:12} → months={info['months']} source={info['source']}")
        if not ok:
            FAILS.append(f"字段探测 {label}")
    exp_cases = [({"expire_at": NOW + 90 * 86400}, "expire_at 秒"),
                 ({"expireAt": (NOW + 90 * 86400) * 1000}, "expireAt 毫秒"),
                 ({"end_time": NOW + 180 * 86400}, "end_time")]
    for payload, label in exp_cases:
        info = payment.subscription_info(payload)
        ok = info["expire_at"] > 0
        print(f"  {'✅' if ok else '❌'} {label:12} → expire_at={fmt(info['expire_at'])} source={info['source']}")
        if not ok:
            FAILS.append(f"字段探测 {label}")


def main():
    s1_multiplier_fallback()
    s2_rounds_priority()
    three_m = s3_renewal_extends()
    s4_refund_restores(three_m)
    s5_permanent_not_downgraded()
    s6_expire_at_authoritative()
    s7_non_subscription()
    s8_dirty_amount_guard()
    s9_field_probe()
    print("\n" + "=" * 70)
    if FAILS:
        print("❌ 失败项：" + str(FAILS))
        print("=" * 70)
        return 1
    print("✅ 9 个场景全部通过 —— 订阅时长判定与续费/退款链路正确")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
