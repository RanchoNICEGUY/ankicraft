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
        "    ANKI_TOKEN=<token> .venv/bin/python scripts/test_e2e_topology.py"
    )

# 多课时测试材料（30 课时，约 300 词）
lessons = []
words = [
    ("abandon", "放弃"), ("ability", "能力"), ("abnormal", "反常的"),
    ("action", "行动"), ("active", "积极的"), ("actual", "实际的"),
    ("civil", "公民的"), ("civilian", "平民"), ("civilize", "使文明"),
    ("appear", "出现"), ("disappear", "消失"), ("appearance", "外貌"),
    ("care", "照顾"), ("careful", "仔细的"), ("careless", "粗心的"),
    ("bat", "蝙蝠"), ("battle", "战斗"), ("debate", "辩论"),
    ("before", "在之前"), ("former", "前者的"), ("forward", "向前"),
    ("cycle", "循环"), ("motorcycle", "摩托车"), ("recycle", "回收"),
    ("win", "赢得"), ("winner", "赢家"), ("victory", "胜利"),
    ("wind", "风/缠绕"), ("windy", "有风的"), ("rewind", "倒带"),
]

for idx, (en, zh) in enumerate(words, 1):
    lessons.append(f"课时{idx} {en.capitalize()}\n{en} - {zh}\n{en}ing - 进行中\n{en}ed - 过去式")

TEST_TEXT = "词汇测试手册 · 30课时\n\n" + "\n\n".join(lessons)

payload = {
    "text": TEST_TEXT,
    "card_type": "vocab",
    "count_mode": "ai",
    "detail_mode": "brief",
    "template_id": "elegant_vocab",
    "instruction": "这是多课时词汇手册，请严格全面覆盖每个课时，严禁偷懒省略",
}

print(f"==> 向生产环境发起并发制卡测试（输入包含 {len(lessons)} 个课时，共 {len(TEST_TEXT)} 字符）...")
t0 = time.time()

req = urllib.request.Request(
    URL,
    data=json.dumps(payload).encode("utf-8"),
    headers={
        "Content-Type": "application/json",
        "X-Auth-Token": TOKEN,
        "User-Agent": "E2E-Topology-Test/1.0",
    },
)

final_data = None
received_steps = []

try:
    with urllib.request.urlopen(req, timeout=120) as resp:
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data: "):
                continue
            data = json.loads(line_str[6:])
            step = data.get("step")
            pct = data.get("percent", 0)
            msg = data.get("message", "")
            received_steps.append(step)
            print(f"[{time.time()-t0:.1f}s] [{pct}%] step={step}: {msg}")
            if step == "pilot_done":
                pilot = data.get("pilot", {})
                print(f"   [领航 AI 确立规范] 模式={pilot.get('doc_type')}, 规划={pilot.get('workers_count')} 个 Worker, 正面={pilot.get('front_spec')}")
            elif step == "worker_done":
                print(f"   ⚡ Worker {data.get('worker_id')} 完成：产出 {data.get('cards_count')} 张（当前累计 {data.get('total_cards')} 张）")
            elif step == "done":
                final_data = data
                break
            elif step == "error":
                print(f"❌ 错误: {msg}")
                sys.exit(1)
except Exception as e:
    print(f"❌ 请求异常: {e}")
    sys.exit(1)

print("\n==> 结果校验：")
assert final_data is not None, "未收到 done 事件"
cards = final_data.get("cards", [])
print(f"   最终产出卡片总数: {len(cards)} 张 (耗时: {time.time()-t0:.1f}s)")
print(f"   经历了哪些阶段: {set(received_steps)}")
assert "pilot_done" in received_steps, "未经历 pilot_done 领航阶段"
assert "worker_done" in received_steps, "未经历 worker_done 并发提炼阶段"
assert len(cards) >= 20, f"产出卡片数量过少，实得 {len(cards)}"

print(f"   质量评分: {final_data.get('quality', {}).get('score')}")
print(f"   消耗积分: {final_data.get('cost')}")
print(f"   卡包标题: {final_data.get('deck_title')}")
print("\n✅ 生产环境 Orchestrator-Worker 并发流水线端到端验证大获全胜！")
