#!/usr/bin/env python3
"""修正服务器上的 MBD_DEV_KEY（fvs 写成了 vfs），并重新查用户的订单。"""
import os
import sys

import paramiko

HOST, USER = "206.187.211.91", "root"
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"
GOOD_KEY = os.getenv("MBD_KEY_CORRECT", "")


def main():
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=30)

    def run(cmd):
        _, out, err = ssh.exec_command(cmd)
        return out.read().decode(), err.read().decode()

    print("=== 修正前 ===")
    out, _ = run(f"cd {REMOTE_BASE} && grep MBD_DEV_KEY .env")
    print(out.strip())

    # 用 sed 精确替换坏 key
    bad = "XgDvfsRaS7"
    good = "XgDfvsRaS7"
    run(f"cd {REMOTE_BASE} && sed -i 's/{bad}/{good}/' .env")

    print("=== 修正后 ===")
    out, _ = run(f"cd {REMOTE_BASE} && grep MBD_DEV_KEY .env")
    print(out.strip())

    print("=== 重启容器让新 .env 生效 ===")
    out, err = run(f"cd {REMOTE_BASE} && docker compose up -d 2>&1 | tail -5")
    print(out, err)

    ssh.close()


if __name__ == "__main__":
    main()
