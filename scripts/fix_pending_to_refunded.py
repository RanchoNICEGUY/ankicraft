#!/usr/bin/env python3
"""
把测试期产生的 pending 订单批量修正为 refunded（一次性）。

背景（2026-09-22）：
支付链路存在 out_order_id 未被面包多记录的 bug（详见 docs/项目报告.md 8.6.1），
测试期间产生 7 笔 pending 订单，order_id 全为 None、quota_granted 全为 0。
用户确认这些订单均已退款，要求统一标记为 refunded。

安全性：
- 这些订单 quota_granted=0，mark_refunded 的扣积分分支（granted > 0）不会触发，
  **用户积分不会发生任何变化**。
- mark_refunded 幂等，重复执行安全。

用法：
    SSH_PASSWORD=xxx .venv/bin/python scripts/fix_pending_to_refunded.py          # 只读诊断
    SSH_PASSWORD=xxx .venv/bin/python scripts/fix_pending_to_refunded.py --apply  # 真正写入
"""
import base64
import os
import sys

import paramiko

HOST = "206.187.211.91"
USER = "root"
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"

# 是否限制在特定订单号（留空 = 处理所有 pending）
ONLY_IDS = []

REMOTE_TEMPLATE = r'''# -*- coding: utf-8 -*-
import sqlite3, sys, time

db = sqlite3.connect("data/app.db")
db.row_factory = sqlite3.Row
apply = "--apply" in sys.argv
ONLY_IDS = __ONLY_IDS__

def show(title, sql, args=()):
    print("=== " + title + " ===")
    rows = list(db.execute(sql, args))
    if not rows:
        print("(empty)")
    for r in rows:
        print("  ", dict(r))
    return rows

print("--- 修正前 ---")
before = show("待修正订单",
              "SELECT out_order_id, state, order_id, product, price, "
              "quota_granted, user_email FROM orders WHERE state='pending' ORDER BY created_at")

print()
print("--- 用户积分（修正前）---")
users_before = {r["email"]: r["quota"]
                for r in db.execute("SELECT email, quota FROM users")}
for e, q in users_before.items():
    print("   %s -> %s" % (e, q))

# 目标订单
targets = [r["out_order_id"] for r in before]
if ONLY_IDS:
    targets = [t for t in targets if t in ONLY_IDS]

print()
print("--- 将处理 %d 笔 ---" % len(targets))
for t in targets:
    print("   ", t)

if apply:
    now = int(time.time())
    changed = 0
    for oid in targets:
        # 二次确认：只动 pending，且 granted 必须为 0（绝不动已发积分的单）
        row = db.execute(
            "SELECT state, quota_granted FROM orders WHERE out_order_id=?", (oid,)
        ).fetchone()
        if row is None or row["state"] != "pending":
            print("   跳过（状态已变）:", oid)
            continue
        if float(row["quota_granted"] or 0) != 0:
            print("   ⚠️ 跳过（已发过积分，需人工核对）:", oid)
            continue
        db.execute(
            "UPDATE orders SET state='refunded', refunded_at=?, raw_state='refund' "
            "WHERE out_order_id=? AND state='pending' AND (quota_granted IS NULL OR quota_granted=0)",
            (now, oid),
        )
        changed += 1
    db.commit()
    print()
    print(">>> APPLIED  已修正 %d 笔" % changed)
else:
    print()
    print(">>> DRY RUN（加 --apply 才写入）")

print()
print("--- 修正后：订单状态分布 ---")
for r in db.execute("SELECT state, COUNT(*) n FROM orders GROUP BY state ORDER BY n DESC"):
    print("   %s: %d" % (r["state"], r["n"]))

print()
print("--- 用户积分（修正后，应与修正前完全一致）---")
users_after = {r["email"]: r["quota"]
               for r in db.execute("SELECT email, quota FROM users")}
for e, q in users_after.items():
    old = users_before.get(e)
    flag = "✅ 未变" if old == q else "❌ 变了！(%s -> %s)" % (old, q)
    print("   %s -> %s  %s" % (e, q, flag))

print()
print("--- 最近订单明细 ---")
for r in db.execute(
    "SELECT out_order_id, state, order_id, quota_granted, refunded_at, raw_state "
    "FROM orders ORDER BY created_at DESC LIMIT 10"
):
    print("  ", dict(r))
'''


def main():
    if not PASSWORD:
        print("未设置 SSH_PASSWORD")
        sys.exit(1)

    apply_flag = "--apply" in sys.argv
    code = REMOTE_TEMPLATE.replace("__ONLY_IDS__", repr(ONLY_IDS))

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    # 关键：禁用公钥认证，否则本机 OrbStack 密钥会导致 banner 超时
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=30,
                banner_timeout=45, auth_timeout=45,
                allow_agent=False, look_for_keys=False)

    args = " --apply" if apply_flag else ""
    b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
    py = ("import base64;"
          "exec(base64.b64decode('%s').decode('utf-8'))" % b64)
    cmd = ('cd %s && docker compose exec -T web python -c "%s"%s'
           % (REMOTE_BASE, py, args))

    _, stdout, stderr = ssh.exec_command(cmd)
    print(stdout.read().decode())
    err = stderr.read().decode()
    if err.strip():
        print("STDERR:", err[:3000])
    ssh.close()


if __name__ == "__main__":
    main()
