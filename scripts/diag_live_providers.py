#!/usr/bin/env python3
"""临时诊断脚本：连线上服务器，查看 api_health 表 + 模型 provider 可用性。"""
import base64
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy  # noqa: E402


def run_in_container(ssh, src: str) -> str:
    b64 = base64.b64encode(src.encode()).decode()
    cmd = ("docker exec anki-card-platform python -c "
           '"import base64;exec(base64.b64decode(\'%s\').decode())"' % b64)
    _, out, err = ssh.exec_command(cmd, timeout=120)
    body = out.read().decode()
    e = err.read().decode().strip()
    if e:
        body += "\n--- STDERR ---\n" + e[:500]
    return body


def main():
    ssh = deploy._connect()

    print("=== 线上 api_health 表 ===")
    src1 = (
        "import sqlite3, time\n"
        "c = sqlite3.connect('/app/data/app.db')\n"
        "now = time.time()\n"
        "for r in c.execute('SELECT name, ok, latency, detail, checked_at "
        "FROM api_health ORDER BY name'):\n"
        "    ago = int(now - r[4]) if r[4] else -1\n"
        "    print(r[0], 'ok=', r[1], 'lat=', int(r[2] or 0), "
        "'ago=', ago, 's', 'detail=', (r[3] or '')[:90])\n"
    )
    print(run_in_container(ssh, src1))

    print("\n=== 线上 provider 可用性 ===")
    src2 = (
        "import sys; sys.path.insert(0, '/app')\n"
        "from app import config as c\n"
        "for p in c.GENERATION_PROVIDERS + c.QUALITY_PROVIDERS:\n"
        "    print(p.name, 'available=', p.available, 'model=', p.model, "
        "'url=', p.base_url)\n"
    )
    print(run_in_container(ssh, src2))

    print("\n=== 线上 .env 中千问相关键 ===")
    _, out, _ = ssh.exec_command(
        "grep -E 'QIANWEN' /opt/ankicraft/.env", timeout=30)
    print(out.read().decode())

    ssh.close()


if __name__ == "__main__":
    main()