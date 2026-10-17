#!/usr/bin/env python3
"""
服务器诊断脚本：查订单状态 + 测试面包多查单接口。

用法：
    SSH_PASSWORD=xxx .venv/bin/python scripts/diag_order.py [订单号]

诊断内容：
1. 服务器 /opt/ankicraft/data/app.db 的所有订单
2. 用给定订单号（order_id 或 out_order_id）调面包多 order-detail
"""
import os
import sys

import paramiko

HOST = "206.187.211.91"
USER = "root"
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"


def main():
    order_no = sys.argv[1] if len(sys.argv) > 1 else ""
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=30)

    def run(cmd):
        _, out, err = ssh.exec_command(cmd)
        return out.read().decode(), err.read().decode()

    print("=== 1. 服务器容器内 orders 表 ===")
    sql = (
        "SELECT out_order_id, order_id, product, state, quota_add, "
        "price, user_email, created_at FROM orders ORDER BY created_at DESC LIMIT 15;"
    )
    out, _ = run(
        f"cd {REMOTE_BASE} && docker compose exec -T web python -c "
        f"\"import sqlite3; c=sqlite3.connect('data/app.db'); "
        f"c.row_factory=sqlite3.Row; "
        f"[print(dict(r)) for r in c.execute('{sql}')]\""
    )
    print(out)

    print("=== 2. 服务器容器内 users 表（看有没有被盗刷积分） ===")
    out, _ = run(
        f"cd {REMOTE_BASE} && docker compose exec -T web python -c "
        f"\"import sqlite3; c=sqlite3.connect('data/app.db'); "
        f"c.row_factory=sqlite3.Row; "
        f"[print(dict(r)) for r in c.execute('SELECT email, quota, nickname, vip FROM users ORDER BY created_at DESC LIMIT 10')]\""
    )
    print(out)

    print("=== 3. 任务奖励记录 task_rewards ===")
    out, _ = run(
        f"cd {REMOTE_BASE} && docker compose exec -T web python -c "
        f"\"import sqlite3; c=sqlite3.connect('data/app.db'); "
        f"c.row_factory=sqlite3.Row; "
        f"[print(dict(r)) for r in c.execute('SELECT email, task_type, reward, created_at FROM task_rewards ORDER BY id DESC LIMIT 10')]\""
    )
    print(out)

    if order_no:
        print(f"=== 4. 用订单号 {order_no} 调面包多查单 ===")
        py = (
            "import os,httpx;"
            f"k={order_no!r};"
            "print('--- 当 out_order_id 查 ---');"
            "r=httpx.get('https://x.mbd.pub/api/order-detail',params={'out_order_id':k},"
            "headers={'x-token':os.getenv('MBD_DEV_KEY','')},timeout=15);"
            "print(r.status_code, r.text[:600]);"
            "print('--- 当 order_id 查 ---');"
            "r2=httpx.get('https://x.mbd.pub/api/order-detail',params={'order_id':k},"
            "headers={'x-token':os.getenv('MBD_DEV_KEY','')},timeout=15);"
            "print(r2.status_code, r2.text[:600])"
        )
        out, err = run(f"cd {REMOTE_BASE} && docker compose exec -T web python -c \"{py}\"")
        print(out)
        if err.strip():
            print("STDERR:", err[:500])

    ssh.close()


if __name__ == "__main__":
    main()
