"""清理 api_health 里已无对应 provider 的孤儿陈旧记录（千问-v3.2 / GitCode-GLM5 等）。"""
import sys, os, base64
sys.path.insert(0, "scripts")
import deploy

src = '''
import sqlite3
from app import config
active = {p.name for p in config.GENERATION_PROVIDERS} | {p.name for p in config.QUALITY_PROVIDERS}
c = sqlite3.connect("/app/data/app.db")
all_rows = [r[0] for r in c.execute("SELECT name FROM api_health")]
orphans = [n for n in all_rows if n not in active]
if orphans:
    q = ",".join("?" for _ in orphans)
    c.execute(f"DELETE FROM api_health WHERE name IN ({q})", orphans)
    print("已删除孤儿记录:", orphans)
else:
    print("无孤儿记录")
print("剩余 api_health 行:", [r[0] for r in c.execute("SELECT name FROM api_health ORDER BY name")])
c.commit(); c.close()
'''

b64 = base64.b64encode(src.encode()).decode()
cmd = 'docker exec anki-card-platform python -c ' + repr('import base64;exec(base64.b64decode(' + repr(b64) + ').decode())')
ssh = deploy._connect()
_, out, err = ssh.exec_command(cmd, timeout=60)
print(out.read().decode())
e = err.read().decode().strip()
if e:
    print("ERR:", e[:400])
ssh.close()
