import sys, os, base64
sys.path.insert(0, 'scripts')
import deploy

# 容器内：直连 999554 provider 一次（走 _call_one，自带健康埋点），再读表确认
src = '''
import sys, time
sys.path.insert(0, "/app")
from dotenv import load_dotenv
load_dotenv("/app/.env")
from app import config
from app import llm_client as lc
from app.llm_client import _call_one, _report_health

prov = None
for p in config.GENERATION_PROVIDERS:
    if "999554" in (p.base_url or ""):
        prov = p; break
print("provider:", prov.name if prov else None, "model:", prov.model if prov else None)

MSG = [{"role":"user","content":"请生成2张Anki卡片，严格输出JSON数组，每项含front和back：材料：细胞是生物体基本单位。"}]
t0 = time.time()
try:
    out, _ = _call_one(prov, MSG, 600, 0.3)
    ms = (time.time() - t0) * 1000
    _report_health(prov.name, True, ms, "")
    print(f"CALL OK {int(ms)}ms len={len(out.strip())}")
except Exception as e:
    ms = (time.time() - t0) * 1000
    _report_health(prov.name, False, ms, str(e)[:200])
    print(f"CALL FAIL {int(ms)}ms {str(e)[:150]}")

import sqlite3
c = sqlite3.connect("/app/data/app.db")
for r in c.execute("SELECT name, ok, latency, detail FROM api_health WHERE name LIKE \\"%999%\\" OR name LIKE \\"%newapi%\\" OR name LIKE \\"%NewAPI%\\""):
    print("HEALTH:", r[0], "ok=", r[1], "lat=", int(r[2] or 0), "detail=", str(r[3])[:80])
'''

b64 = base64.b64encode(src.encode()).decode()
cmd = 'docker exec anki-card-platform python -c ' + repr('import base64;exec(base64.b64decode(' + repr(b64) + ').decode())')
ssh = deploy._connect()
_, out, err = ssh.exec_command(cmd, timeout=120)
print(out.read().decode())
e = err.read().decode().strip()
if e:
    print('ERR', e[:400])
ssh.close()
