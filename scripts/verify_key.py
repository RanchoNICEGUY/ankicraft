#!/usr/bin/env python3
"""
验证正确的 dev key 能否查通订单，并查明用户那笔订单的真实状态。

用法：
    SSH_PASSWORD=xxx .venv/bin/python scripts/verify_key.py [面包多order_id或out_order_id]

会用正确的 key（通过环境变量 MBD_KEY_CORRECT 传入）替换测试，
对比错误 key 与正确 key 的返回差异。
"""
import os
import sys

import paramiko

HOST, USER = "206.187.211.91", "root"
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"


def main():
    order_no = sys.argv[1] if len(sys.argv) > 1 else ""
    correct_key = os.getenv("MBD_KEY_CORRECT", "")
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=30)

    def run(cmd):
        _, out, err = ssh.exec_command(cmd)
        return out.read().decode(), err.read().decode()

    py = (
        "import os,httpx;"
        "bad=os.getenv('MBD_DEV_KEY','').strip();"
        f"good={correct_key!r};"
        f"o={order_no!r};"
        "print('=== 用正确 key 查 out_order_id ===');"
        "r=httpx.get('https://x.mbd.pub/api/order-detail',params={'out_order_id':o},"
        "headers={'x-token':good},timeout=15);"
        "print('HTTP',r.status_code,r.text[:700]);"
        "print('=== 用正确 key 查 order_id ===');"
        "r2=httpx.get('https://x.mbd.pub/api/order-detail',params={'order_id':o},"
        "headers={'x-token':good},timeout=15);"
        "print('HTTP',r2.status_code,r2.text[:700]);"
        "print('=== 对比：错误 key 查同一订单 ===');"
        "r3=httpx.get('https://x.mbd.pub/api/order-detail',params={'out_order_id':o},"
        "headers={'x-token':bad},timeout=15);"
        "print('HTTP',r3.status_code,r3.text[:300])"
    )
    out, err = run(f"cd {REMOTE_BASE} && docker compose exec -T web python -c \"{py}\"")
    print(out)
    if err.strip():
        print("STDERR:", err[:400])
    ssh.close()


if __name__ == "__main__":
    main()
