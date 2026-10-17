import sys, os, base64
sys.path.insert(0, 'scripts')
import deploy

src = '''
import os, time, json
from openai import OpenAI
base = os.getenv("NEWAPI_BASE_URL"); key = os.getenv("NEWAPI_API_KEY"); model = os.getenv("NEWAPI_MODEL")
print("线上 .env -> NEWAPI_MODEL =", model)
try:
    c = OpenAI(base_url=base, api_key=key, timeout=40, max_retries=0)
    m = c.models.list()
    print("models.list OK, 共", len(m.data), "模型:", [x.id for x in m.data])
except Exception as e:
    print("models.list ERR", str(e)[:200])
prompt = "请生成2张Anki卡片，严格输出JSON数组，每项含front和back：材料：细胞是生物体基本单位。"
for md in [model, "DeepSeek-V4-Flash[free]"]:
    t0 = time.time()
    try:
        r = c.chat.completions.create(model=md, messages=[{"role":"user","content":prompt}], max_tokens=600, temperature=0.3)
        body = (r.choices[0].message.content or "").strip()
        print(f"{md:24} fr={r.choices[0].finish_reason} {int((time.time()-t0)*1000)}ms len={len(body)}")
        print("   ", body[:80].replace(chr(10), " "))
    except Exception as e:
        print(f"{md:24} FAIL {int((time.time()-t0)*1000)}ms {str(e)[:160]}")
'''

b64 = base64.b64encode(src.encode()).decode()
cmd = 'docker exec anki-card-platform python -c ' + repr('import base64;exec(base64.b64decode(' + repr(b64) + ').decode())')
ssh = deploy._connect()
_, out, err = ssh.exec_command(cmd, timeout=90)
print(out.read().decode())
e = err.read().decode().strip()
if e:
    print('ERR', e[:300])
ssh.close()
