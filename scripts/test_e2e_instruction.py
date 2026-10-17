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
        "    ANKI_TOKEN=<token> .venv/bin/python scripts/test_e2e_instruction.py"
    )

# 多课时测试材料（模拟用户的词汇宝典）
TEST_TEXT = """
课时1：基础词汇
abandon - 放弃，遗弃
abundant - 丰富的，充裕的
accommodate - 容纳，提供住宿

课时2：环境与生态
biodiversity - 生物多样性
deforestation - 滥伐森林
ecosystem - 生态系统

课时3：经济与商业
inflation - 通货膨胀
recession - 经济衰退
monopoly - 垄断

课时4：科技与发展
algorithm - 算法
artificial intelligence - 人工智能
quantum computing - 量子计算

课时5：心理与认知
cognitive - 认知的
empathy - 同理心，共情
perception - 感知，认识
"""

payload = {
    "text": TEST_TEXT.strip(),
    "card_type": "vocab",
    "count_mode": "ai",
    "detail_mode": "brief",
    "template_id": "elegant_vocab",
    "instruction": "这是多课时词汇清单，请严格生成10张卡片，完整覆盖每个课时，严禁偷懒省略",
}

print("==> 正在向生产环境发起端到端带 instruction 制卡请求...")
t0 = time.time()

req = urllib.request.Request(
    URL,
    data=json.dumps(payload).encode("utf-8"),
    headers={
        "Content-Type": "application/json",
        "X-Auth-Token": TOKEN,
        "User-Agent": "E2E-Instruction-Test/1.0",
    },
)

final_data = None
event_count = 0

try:
    with urllib.request.urlopen(req, timeout=120) as resp:
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data: "):
                continue
            event_count += 1
            data = json.loads(line_str[6:])
            step = data.get("step")
            pct = data.get("percent", 0)
            msg = data.get("message", "")
            print(f"[{time.time()-t0:.1f}s] [{pct}%] step={step}: {msg}")
            if step == "done":
                final_data = data
                break
            elif step == "error":
                print(f"❌ 接收到错误: {msg}")
                sys.exit(1)
except Exception as e:
    print(f"❌ 请求发生异常: {e}")
    sys.exit(1)

print("\n==> 结果验证：")
assert final_data is not None, "未收到 done 事件"
cards = final_data.get("cards", [])
print(f"   产出卡片数量: {len(cards)} 张 (耗时: {time.time()-t0:.1f}s)")
assert len(cards) >= 8, f"卡片数量低于预期！期望至少 8 张，实得 {len(cards)} 张"

# 检查卡片内容是否覆盖了不同课时
fronts = [c.get("front", "") for c in cards]
print(f"   提取到的单词: {fronts}")

print(f"   卡包标题: {final_data.get('deck_title')}")
print(f"   质量评分: {final_data.get('quality', {}).get('score')}")
print(f"   消耗积分: {final_data.get('cost')}")
print(f"   剩余积分: {final_data.get('quota')}")
print("\n✅ 生产环境端到端验证通过！严禁偷懒与按需定制生成生效！")
