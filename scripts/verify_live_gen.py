"""线上验证：在容器内跑一次真实生成+质检链，触发 api_health 埋点，再读表。"""
import sys, os, base64, time
sys.path.insert(0, "scripts")
import deploy

src = '''
import time, sqlite3
from app import config
from app.llm_client import generate

prompt_gen = [{"role":"user","content":"请生成2张英语单词 Anki 卡片，严格输出JSON数组，每项含front和back，不要多余文字。材料：ephemeral 意为短暂的。"}]
prompt_qa = [{"role":"user","content":"判断下面这张Anki卡片质量是否合格，只回复合格或不合格加一句理由。卡片：front=ephemeral back=lasting for a very short time"}]

print("=== 触发生成链 ===")
try:
    g = generate(prompt_gen, purpose="generation", max_tokens=800, temperature=0.3)
    print("GEN OK len=", len(g), "->", g[:60].replace(chr(10)," "))
except Exception as e:
    print("GEN FAIL", str(e)[:160])

print("=== 触发质检链 ===")
try:
    q = generate(prompt_qa, purpose="quality", max_tokens=400, temperature=0.2)
    print("QA OK len=", len(q), "->", q[:60].replace(chr(10)," "))
except Exception as e:
    print("QA FAIL", str(e)[:160])

time.sleep(1)
print("=== 最新 api_health ===")
c = sqlite3.connect("/app/data/app.db")
now = time.time()
for r in c.execute("SELECT name, ok, latency, detail, checked_at FROM api_health ORDER BY name"):
    ago = int(now - r[4]) if r[4] else -1
    print(f"{r[0]:12} ok={r[1]} lat={int(r[2] or 0)}ms ago={ago}s detail={(r[3] or '')[:60]}")
'''

b64 = base64.b64encode(src.encode()).decode()
cmd = 'docker exec anki-card-platform python -c ' + repr('import base64;exec(base64.b64decode(' + repr(b64) + ').decode())')

ssh = deploy._connect()
_, out, err = ssh.exec_command(cmd, timeout=180)
print(out.read().decode())
e = err.read().decode().strip()
if e:
    print("ERR:", e[:500])
ssh.close()
