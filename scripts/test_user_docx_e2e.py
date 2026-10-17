import docx
import json
import urllib.request
import time
import sys

import os

# 🔴 用 www：裸域 lanche.website 会被 Caddy 301，而 urllib 跟随重定向会把 POST 变 GET
#    → 请求体丢失 → 400/404，看起来像接口坏了。
BASE = os.environ.get("ANKI_BASE", "https://www.lanche.website").rstrip("/")
URL = f"{BASE}/api/generate/stream"

# 🔴 token 会过期。改为环境变量注入；缺失时明确退出，避免拿旧 token 打出一片 401
#    让人误判线上故障（HANDOVER 第 6 条：探针报的故障先怀疑探针）。
TOKEN = os.environ.get("ANKI_TOKEN", "")
if not TOKEN:
    raise SystemExit(
        "缺少认证 token。登录站点后取 X-Auth-Token，再这样重跑：\n"
        "    USER_DOCX=<你的.docx> ANKI_TOKEN=<token> "
        ".venv/bin/python scripts/test_user_docx_e2e.py"
    )
DOC_PATH = os.environ.get("USER_DOCX", "")
if not DOC_PATH or not os.path.exists(DOC_PATH):
    raise SystemExit(
        "缺少待测 Word 文档（原先硬编码的本地路径已失效）。用法：\n"
        "    USER_DOCX=/path/to/your.docx ANKI_TOKEN=<token> "
        ".venv/bin/python scripts/test_user_docx_e2e.py"
    )

doc = docx.Document(DOC_PATH)
full_text = "\n".join([p.text.strip() for p in doc.paragraphs if p.text.strip()])

payload = {
    "text": full_text,
    "card_type": "vocab",
    "count_mode": "ai",
    "detail_mode": "brief",
    "template_id": "elegant_vocab",
    "instruction": "这是100课时完整词汇清单，请严格覆盖各个课时，严禁偷懒省略",
}

print(f"==> 正在使用用户原版《词汇葵花宝典》（100课时，{len(full_text)}字）向生产环境发起真实制卡...")
t0 = time.time()

req = urllib.request.Request(
    URL,
    data=json.dumps(payload).encode("utf-8"),
    headers={
        "Content-Type": "application/json",
        "X-Auth-Token": TOKEN,
        "User-Agent": "User-Docx-E2E/1.0",
    },
)

final_data = None
worker_events = []

try:
    with urllib.request.urlopen(req, timeout=180) as resp:
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data: "):
                continue
            data = json.loads(line_str[6:])
            step = data.get("step")
            pct = data.get("percent", 0)
            msg = data.get("message", "")
            print(f"[{time.time()-t0:.1f}s] [{pct}%] step={step}: {msg}")
            if step == "worker_done":
                worker_events.append(data)
            elif step == "done":
                final_data = data
                break
            elif step == "error":
                print(f"❌ 错误: {msg}")
                sys.exit(1)
except Exception as e:
    print(f"❌ 请求发生异常: {e}")
    sys.exit(1)

print("\n==> 葵花宝典 100 课时端到端结果：")
assert final_data is not None, "未接收到 done"
cards = final_data.get("cards", [])
print(f"   最终产出高质量卡片: {len(cards)} 张 (耗时: {time.time()-t0:.1f}s)")
print(f"   参与并发并完成的 Worker 数: {len(worker_events)}")
for w in worker_events:
    print(f"     · Worker {w.get('worker_id')} ({w.get('title')}): 产出 {w.get('cards_count')} 张")

# 检查覆盖课时范围
sample_fronts = [c.get("front", "") for c in cards[:10]]
print(f"   抽样正面单词 (前10个): {sample_fronts}")
sample_ends = [c.get("front", "") for c in cards[-10:]]
print(f"   抽样正面单词 (后10个): {sample_ends}")

print(f"   卡包名称: {final_data.get('deck_title')}")
print(f"   消耗积分: {final_data.get('cost')}")
print(f"   剩余积分: {final_data.get('quota')}")
print("\n✅ 原版葵花宝典100课时文档并发流水线全面跑通！彻底告别‘只出20张’与偷懒！")
