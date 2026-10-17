#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""计费链路并发安全回归测试。

覆盖 2026-09-23 修掉的两个 check-then-act 竞态：

  1. orders.mark_paid   —— 同一笔订单被并发确认时，只能发一次积分 / 一张激活码
  2. orders.redeem_card —— 同一张激活码被并发兑换时，只能到账一次

这两条都是「先 SELECT 判定 → 再另开连接写」的经典写法，改成
`BEGIN IMMEDIATE` 事务 + 带条件的 UPDATE 之后应当只有一次能成功。

跑法：
    .venv/bin/python scripts/test_billing_atomic.py
"""

import importlib.util
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ---- 把两个模块的库文件都指到临时文件，绝不碰真实库 ----
tmpdir = tempfile.mkdtemp(prefix="billing-test-")
db = os.path.join(tmpdir, "test.db")

from app import config  # noqa: E402

config.database_path = lambda: db          # type: ignore[assignment]

from app import auth, orders  # noqa: E402

auth._DB_PATH = Path(db)                   # type: ignore[attr-defined]
orders._DB_PATH = Path(db)                 # type: ignore[attr-defined]

# 关掉钉钉通知，避免测试打真实外网
import app.notifier as _notifier  # noqa: E402

for _fn in ("notify_order_paid", "notify_order_created",
            "notify_order_failed", "notify_order_refunded"):
    if hasattr(_notifier, _fn):
        setattr(_notifier, _fn, lambda *a, **k: None)


def setup_db():
    auth.init_db()
    orders.init_db()
    # 建一个测试用户（积分起点 0，便于断言「恰好加了一份」）
    with auth._conn() as c:                # type: ignore[attr-defined]
        c.execute("INSERT OR REPLACE INTO users (email, quota, created_at) "
                  "VALUES (?, ?, ?)", ("t@example.com", 0.0, 0))


def run_threads(fn, n=8):
    """并发跑 n 次 fn，收集返回值。"""
    out, lock = [], threading.Lock()

    def wrap(i):
        try:
            r = fn(i)
        except Exception as e:                       # noqa: BLE001
            r = {"__error__": "%s: %s" % (type(e).__name__, e)}
        with lock:
            out.append(r)

    ts = [threading.Thread(target=wrap, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    return out


def test_mark_paid():
    oid = "TESTPAID" + os.urandom(4).hex()
    orders.create_local_order(oid, "coupon9.9", "9.90", 1000.0,
                              user_email="t@example.com", notify=False)

    results = run_threads(lambda i: orders.mark_paid(oid, order_id="MBDX"), n=8)
    errors = [r for r in results if isinstance(r, dict) and "__error__" in r]
    if errors:
        print("   thread errors:", errors[:3])

    quota = auth.get_quota("t@example.com")
    with orders._conn() as c:                        # type: ignore[attr-defined]
        n_log = c.execute("SELECT COUNT(*) n FROM recharge_log WHERE out_order_id=?",
                          (oid,)).fetchone()["n"]
        n_key = c.execute("SELECT COUNT(*) n FROM card_keys WHERE product='coupon9.9' "
                          "AND created_at > ?", (0,)).fetchone()["n"]
        st = c.execute("SELECT state FROM orders WHERE out_order_id=?",
                       (oid,)).fetchone()["state"]

    ok = (quota == 1000.0 and n_log == 1 and st == "paid")
    print("   mark_paid: 积分=%.0f（期望 1000） 充值流水=%d（期望 1） 状态=%s"
          % (quota, n_log, st))
    if not ok:
        print("   ❌ 有重复发放！")
    return ok


def test_redeem_card():
    # 造一张未使用的激活码
    key = "ANKI-TEST-" + os.urandom(2).hex().upper()
    with orders._conn() as c:                        # type: ignore[attr-defined]
        c.execute("INSERT INTO card_keys (card_key, product, quota, state, created_at) "
                  "VALUES (?, 'coupon9.9', 500.0, 'unused', ?)", (key, 0))

    before = auth.get_quota("t@example.com")
    results = run_threads(lambda i: orders.redeem_card(key, "t@example.com"), n=8)
    after = auth.get_quota("t@example.com")

    success = [r for r in results if isinstance(r, dict) and r.get("ok")]
    errors = [r for r in results if isinstance(r, dict) and "__error__" in r]
    if errors:
        print("   thread errors:", errors[:3])

    delta = after - before
    ok = (len(success) == 1 and delta == 500.0)
    print("   redeem_card: 成功次数=%d（期望 1） 到账=%.0f（期望 500）"
          % (len(success), delta))
    if not ok:
        print("   ❌ 同一张码被重复兑换！")
    return ok


def test_idempotent_replay():
    """顺序重复调用 mark_paid 也必须幂等（不只是并发）。"""
    oid = "TESTREPLAY" + os.urandom(4).hex()
    orders.create_local_order(oid, "subscribe25", "25.00", 10000.0,
                              user_email="t@example.com", notify=False)
    before = auth.get_quota("t@example.com")
    orders.mark_paid(oid, order_id="MBDY")
    orders.mark_paid(oid, order_id="MBDY")
    orders.mark_paid(oid, order_id="MBDY")
    after = auth.get_quota("t@example.com")
    ok = (after - before) == 10000.0
    print("   replay: 连调 3 次共到账 %.0f（期望 10000）" % (after - before))
    if not ok:
        print("   ❌ 重复调用重复发分！")
    return ok


def main():
    setup_db()
    print("== 计费链路并发安全回归 ==")
    results = [test_mark_paid(), test_redeem_card(), test_idempotent_replay()]
    print("-" * 60)
    if all(results):
        print("全部 %d 项通过" % len(results))
        return 0
    print("%d 项失败" % results.count(False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
