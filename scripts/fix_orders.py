#!/usr/bin/env python3
"""
服务器数据修正脚本（一次性）。

用法：
    SSH_PASSWORD=xxx .venv/bin/python scripts/fix_orders.py           # 只读诊断
    SSH_PASSWORD=xxx .venv/bin/python scripts/fix_orders.py --apply   # 真正写入

做的事：
1. 打印当前 orders / users / task_rewards 全量。
2. 删除指定的已退款订单（用户自行退款，不补积分、不留记录）。
3. 修正历史订单 quota_add 脏值（旧算力值 → 现积分值，按 product 重算）。
4. 打印清理后的结果。
"""
import base64
import os
import sys

import paramiko

HOST = "206.187.211.91"
USER = "root"
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"

# 需要删除的已退款订单（order_id 或 out_order_id 匹配即删）
DROP_ORDER_IDS = ["21a585054a7c3643aae1fda947ff1b99"]

# 旧脏值 → 新值（按 product 重算标准积分）
PRODUCT_QUOTA = {"coupon9.9": 1000.0, "subscribe25": 10000.0}

REMOTE_TEMPLATE = '''# -*- coding: utf-8 -*-
import sqlite3, sys

db = sqlite3.connect("data/app.db")
db.row_factory = sqlite3.Row
apply = "--apply" in sys.argv

DROP_IDS = __DROP_IDS__
PRODUCT_QUOTA = __PRODUCT_QUOTA__

def dump(title, sql):
    print("=== " + title + " ===")
    try:
        rows = list(db.execute(sql))
        for r in rows:
            print(dict(r))
        if not rows:
            print("(empty)")
    except Exception as e:
        print("ERR:", e)

dump("orders (before)", "SELECT out_order_id, order_id, product, state, quota_add, price, user_email, created_at FROM orders ORDER BY created_at DESC")
dump("users", "SELECT email, quota, nickname, vip FROM users ORDER BY created_at DESC")
dump("task_rewards", "SELECT email, task_type, reward FROM task_rewards ORDER BY id DESC")

if apply:
    deleted = 0
    for oid in DROP_IDS:
        cur = db.execute("DELETE FROM orders WHERE order_id = ? OR out_order_id = ?", (oid, oid))
        deleted += cur.rowcount
    fixed = 0
    for prod, q in PRODUCT_QUOTA.items():
        cur = db.execute("UPDATE orders SET quota_add = ? WHERE product = ? AND quota_add != ?", (q, prod, q))
        fixed += cur.rowcount
    db.commit()
    print(">>> APPLIED  deleted=%d  quota_fixed=%d" % (deleted, fixed))
    dump("orders (after)", "SELECT out_order_id, order_id, product, state, quota_add, price, user_email FROM orders ORDER BY created_at DESC")
else:
    print(">>> DRY RUN (add --apply to write)")
'''


def main():
    if not PASSWORD:
        print("未设置 SSH_PASSWORD")
        sys.exit(1)

    apply_flag = "--apply" in sys.argv
    code = (REMOTE_TEMPLATE
            .replace("__DROP_IDS__", repr(DROP_ORDER_IDS))
            .replace("__PRODUCT_QUOTA__", repr(PRODUCT_QUOTA)))

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=30)

    args = " --apply" if apply_flag else ""
    # 用 base64 传脚本，避免引号转义问题
    b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
    py = ("import base64;"
          "exec(base64.b64decode('%s').decode('utf-8'))" % b64)
    cmd = (
        'cd %s && docker compose exec -T web python -c "%s"%s'
        % (REMOTE_BASE, py, args)
    )
    stdin, stdout, stderr = ssh.exec_command(cmd)
    print(stdout.read().decode())
    err = stderr.read().decode()
    if err.strip():
        print("STDERR:", err[:3000])
    ssh.close()


if __name__ == "__main__":
    main()
