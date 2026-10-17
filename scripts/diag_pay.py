#!/usr/bin/env python3
"""服务器诊断：检查服务器上实际运行的 PRODUCTS 值 + 面包多 key 状态。"""
import os

import paramiko

HOST, USER = "206.187.211.91", "root"
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"


def main():
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=30)

    def run(cmd):
        _, out, err = ssh.exec_command(cmd)
        return out.read().decode(), err.read().decode()

    print("=== 1. 服务器上运行的 PRODUCTS（容器内） ===")
    out, _ = run(
        f"cd {REMOTE_BASE} && docker compose exec -T web python -c "
        f"\"from app import orders; print(orders.PRODUCTS)\""
    )
    print(out)

    print("=== 2. 容器内 MBD_DEV_KEY 长度与前 8 位 ===")
    out, _ = run(
        f"cd {REMOTE_BASE} && docker compose exec -T web python -c "
        f"\"import os; k=os.getenv('MBD_DEV_KEY',''); print('len=',len(k),' head=',k[:8])\""
    )
    print(out)

    print("=== 3. 容器内 payment.is_configured() ===")
    out, _ = run(
        f"cd {REMOTE_BASE} && docker compose exec -T web python -c "
        f"\"from app import payment; print('configured:', payment.is_configured())\""
    )
    print(out)

    print("=== 4. 直接用 dev key 调一个已知接口（查我们真实订单） ===")
    py = (
        "import os,httpx;"
        "k=os.getenv('MBD_DEV_KEY','').strip();"
        "print('key len', len(k));"
        "r=httpx.get('https://x.mbd.pub/api/order-detail',"
        "params={'out_order_id':'ankicraft179007211467264097e'},"
        "headers={'x-token':k},timeout=15);"
        "print('HTTP', r.status_code);"
        "print(r.text[:800])"
    )
    out, err = run(f"cd {REMOTE_BASE} && docker compose exec -T web python -c \"{py}\"")
    print(out)
    if err.strip():
        print("STDERR:", err[:400])

    print("=== 5. 服务器 .env 里 MBD_DEV_KEY ===")
    out, _ = run(f"cd {REMOTE_BASE} && grep MBD_DEV_KEY .env")
    print(out)

    ssh.close()


if __name__ == "__main__":
    main()
