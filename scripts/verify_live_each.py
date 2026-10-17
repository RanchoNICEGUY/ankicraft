"""线上逐一直连每个 provider（绕过主备链），测真实连通性并更新 api_health。"""
import sys, os, base64, time
sys.path.insert(0, "scripts")
import deploy

src = '''
import time, sqlite3
from app import config
from app.llm_client import _call_one, _report_health

PROMPT = [{"role":"user","content":"只回复两个字：正常"}]

def probe(p, tag):
    t0 = time.time()
    try:
        c, _ = _call_one(p, PROMPT, 200, 0.0)
        ms = int((time.time()-t0)*1000)
        print(f"{tag:9} {p.name:12} OK   {ms}ms -> {c.strip()[:20]!r}")
        _report_health(p.name, True, ms, "")
        return True
    except Exception as e:
        ms = int((time.time()-t0)*1000)
        print(f"{tag:9} {p.name:12} FAIL {ms}ms -> {str(e)[:90]}")
        _report_health(p.name, False, ms, str(e)[:200])
        return False

print("===== 生成链 provider 逐一直连 =====")
for p in config.GENERATION_PROVIDERS:
    if not p.available:
        print(f"gen       {p.name:12} SKIP(未配key)"); continue
    probe(p, "gen")

print("===== 质检链 provider 逐一直连 =====")
for p in config.QUALITY_PROVIDERS:
    if not p.available:
        print(f"qa        {p.name:12} SKIP(未配key)"); continue
    probe(p, "qa")

time.sleep(1)
print("===== 刷新后 api_health =====")
c = sqlite3.connect("/app/data/app.db")
now = time.time()
ok = bad = 0
for r in c.execute("SELECT name, ok, latency, checked_at FROM api_health ORDER BY name"):
    ago = int(now - r[2]) if r[2] else -1
    flag = "✅" if r[1] else "❌"
    if r[1]: ok += 1
    else: bad += 1
    print(f"{flag} {r[0]:12} lat={int(r[2] or 0)}ms ago={ago}s")
print(f">>> 汇总: 绿 {ok} / 红 {bad}")
'''

b64 = base64.b64encode(src.encode()).decode()
cmd = 'docker exec anki-card-platform python -c ' + repr('import base64;exec(base64.b64decode(' + repr(b64) + ').decode())')

ssh = deploy._connect()
_, out, err = ssh.exec_command(cmd, timeout=300)
print(out.read().decode())
e = err.read().decode().strip()
if e:
    print("ERR:", e[:500])
ssh.close()
