"""
API Key 连通性测试脚本

逐个测试 .env 里配置的各家模型 API 是否可用。
只输出「成功/失败 + 延迟 + 返回模型名」，绝不打印 API Key 本身。

用法：
    python scripts/test_api.py
"""
import os
import sys
import time
import urllib.request
import json

from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config  # noqa: E402  读 UA 等与线上完全一致的 provider 设定

# 要测试的列表：(名称, base_url, api_key, model)
# ⚠️ 必须与 app/config.py 的 GENERATION_PROVIDERS / QUALITY_PROVIDERS 对齐。
#    曾经这里的 121628 一行错写成 QIANWEN_MODEL，于是拿一个该平台不存在的
#    模型名去请求 → 返回 403 / error code 1010，看起来像「key 被封」，
#    实际是探针自己传错了型号。探针报的故障一定要先怀疑探针。
TARGETS = [
    ("千问-主",   os.getenv("QIANWEN_BASE_URL"),   os.getenv("QIANWEN_API_KEY"),   os.getenv("QIANWEN_MODEL")),
    ("千问-备",   os.getenv("QIANWEN_BASE_URL"),   os.getenv("QIANWEN_API_KEY"),   os.getenv("QIANWEN_MODEL_ALT")),
    ("七牛",      os.getenv("QINIU_BASE_URL"),     os.getenv("QINIU_API_KEY"),     os.getenv("QINIU_MODEL")),
    ("121628",    os.getenv("A121628_BASE_URL"),   os.getenv("A121628_API_KEY"),   os.getenv("A121628_MODEL")),
    ("讯飞星火",  os.getenv("SPARK_BASE_URL"),     os.getenv("SPARK_API_KEY"),     os.getenv("SPARK_MODEL")),
    ("智谱",      os.getenv("ZHIPU_BASE_URL"),     os.getenv("ZHIPU_API_KEY"),     os.getenv("ZHIPU_MODEL")),
    ("vsllm-glm", os.getenv("VSLGLM_BASE_URL"),    os.getenv("VSLGLM_API_KEY"),    os.getenv("VSLGLM_MODEL")),
    # Kimi 目前**没有**接进 app/config.py 的任何 provider 列表，属预留配置。
    # 探针仍打它，好让型号过期能早点发现；失败不影响线上。
    ("Kimi(预留)", os.getenv("KIMI_BASE_URL"),     os.getenv("KIMI_API_KEY"),      os.getenv("KIMI_MODEL")),
]


def test_one(name, base_url, api_key, model):
    if not base_url or not api_key:
        print(f"[跳过] {name}: 缺少配置")
        return
    # 统一走 /chat/completions（OpenAI 兼容）
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"

    body = {
        "model": model,
        "messages": [{"role": "user", "content": "你好，请只回复两个字：收到"}],
        # 🔴 不能给 10：推理模型会把预算全花在思维链上，content 回来是空串，
        #    探针于是报「成功但回复为空」，看起来像模型坏了，其实是预算太小。
        #    256 是「够推理模型边说边写完这一句」的下限（实测 64 时 glm-4.5-air
        #    只有思维链、没有正文，会误报）。
        "max_tokens": 256,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    # 🔴 网关（vsllm 等）按 UA 指纹拦截：urllib 默认的 Python-urllib UA
    #    命中拦截后会**挂起直到读超时**（不是 403，是 TimeoutError），
    #    而线上 OpenAISDK 默认 UA 同样会被拦。必须带浏览器 UA——
    #    与 app/config.py 里 ModelProvider.user_agent 的设定一致，
    #    否则探针因为 UA 被 Cloudflare 拦而报超时，而线上其实是通的。
    ua = next((p.user_agent for p in
               config.GENERATION_PROVIDERS + config.QUALITY_PROVIDERS
               if p.name.startswith(name.split("(")[0]) and p.user_agent),
              config.BROWSER_UA)
    if ua:
        headers["User-Agent"] = ua
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            elapsed = (time.time() - start) * 1000
            choice = data["choices"][0]
            msg = choice.get("message", {}) or {}
            content = msg.get("content") or ""
            # 有些平台把思维链放在 reasoning_content，正文空不代表模型没用
            if not content.strip() and msg.get("reasoning_content"):
                content = "[仅思维链] " + str(msg["reasoning_content"])
            used_model = data.get("model", model)
            fin = choice.get("finish_reason", "?")
            if not content.strip():
                print(f"[空回复] {name} ({used_model}) | {elapsed:.0f}ms | finish={fin}"
                      f" | 用量={data.get('usage')}")
            elif content.startswith("[仅思维链]"):
                print(f"[警告·仅思维链] {name} ({used_model}) | {elapsed:.0f}ms | "
                      f"finish={fin} —— 线上会把这种响应当失败并切备用，见 llm_client._call_one")
            else:
                print(f"[成功] {name} ({used_model}) | {elapsed:.0f}ms | "
                      f"回复: {content.strip()[:20]}")
    except urllib.error.HTTPError as e:
        elapsed = (time.time() - start) * 1000
        err = e.read().decode("utf-8", errors="ignore")[:120]
        print(f"[失败] {name} | HTTP {e.code} | {elapsed:.0f}ms | {err}")
    except Exception as e:
        elapsed = (time.time() - start) * 1000
        print(f"[失败] {name} | {type(e).__name__}: {str(e)[:100]} | {elapsed:.0f}ms")


if __name__ == "__main__":
    print("=" * 60)
    print("API Key 连通性测试（不打印任何 Key）")
    print("=" * 60)
    for name, base, key, model in TARGETS:
        test_one(name, base, key, model)
    print("=" * 60)
