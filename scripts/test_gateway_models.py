#!/usr/bin/env python3
"""旁挂网关模型烟测：验证 /api-codearts/v1 与 /api-antigravity/v1 上的模型真能调用。

密钥**不写在仓库里**：从 `~/.workbuddy/models.json` 按 base_url 反查（该文件权限 600）。
若尚未导入，也可用环境变量覆盖：`CA_KEY` / `AG_KEY`。

用法:
    .venv/bin/python scripts/test_gateway_models.py            # 全量烟测
    .venv/bin/python scripts/test_gateway_models.py --only GLM-5.2,gemini-2.5-flash
    .venv/bin/python scripts/test_gateway_models.py --no-wait  # 不等冷却
    .venv/bin/python scripts/test_gateway_models.py --image    # 追加图片输入测试

退出码: 0 = 全部通过, 1 = 有失败。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GATEWAYS = {
    "ca": ("/api-codearts", "CA_KEY", "codearts2api"),
    "ag": ("/api-antigravity", "AG_KEY", "antigravity"),
}
# 该账号上游限并发 5，且连续报错会把账号置入 10 分钟冷却 → 烟测并发压到 3。
WORKERS = 3
REASONING_FLOOR = 1024  # 推理型模型 max_tokens 给不足时正文为空（踩过）


def _opener() -> urllib.request.OpenerDirector:
    # FlClash TUN 会劫持本机代理设置 → 本地/回环请求必须绕开代理
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _load_keys() -> dict[str, str]:
    keys = {}
    for tag, (_prefix, env, label) in GATEWAYS.items():
        v = os.environ.get(env)
        if v:
            keys[tag] = v.strip()
            continue
        p = Path.home() / ".workbuddy" / "models.json"
        if p.exists():
            for e in json.loads(p.read_text(encoding="utf-8")):
                if label == "codearts2api" and "/api-codearts/v1" in str(e.get("url", "")):
                    keys[tag] = e["apiKey"]
                    break
                if label == "antigravity" and "/api-antigravity/v1" in str(e.get("url", "")):
                    keys[tag] = e["apiKey"]
                    break
    return keys


def _load_models() -> list[tuple[str, str, str]]:
    """[(tag, model_id, base_url)]，从 models.json 里属于这两个网关的条目推导。"""
    p = Path.home() / ".workbuddy" / "models.json"
    out = []
    if not p.exists():
        return out
    for e in json.loads(p.read_text(encoding="utf-8")):
        url = str(e.get("url", ""))
        for tag, (prefix, _env, _label) in GATEWAYS.items():
            if url.endswith(f"{prefix}/v1"):
                out.append((tag, e["id"], url))
    return out


def post(base: str, key: str, path: str, payload: dict, timeout: int = 120) -> tuple[int, str]:
    req = urllib.request.Request(
        f"{base}{path}", data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _opener().open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # 网络层
        return 0, f"{type(e).__name__}: {e}"


def get(base: str, key: str, path: str, timeout: int = 60) -> tuple[int, str]:
    req = urllib.request.Request(f"{base}{path}",
                                 headers={"Authorization": f"Bearer {key}"}, method="GET")
    try:
        with _opener().open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def smoke(tag_model: tuple[str, str, str], key: str, base: str) -> tuple[str, str, str, str]:
    tag, model, _ = tag_model
    tools = [{"type": "function",
              "function": {"name": "get_weather", "description": "查询城市天气",
                           "parameters": {"type": "object",
                                          "properties": {"city": {"type": "string"}},
                                          "required": ["city"]}}}]
    code, body = post(base, key, "/v1/chat/completions",
                      {"model": model,
                       "messages": [{"role": "user", "content": "北京天气？用工具查。"}],
                       "tools": tools, "tool_choice": "auto",
                       "max_tokens": REASONING_FLOOR, "stream": False})
    if code != 200:
        try:
            msg = (json.loads(body).get("error") or {}).get("message") or body
        except Exception:
            msg = body
        return model, "FAIL", f"HTTP {code}", str(msg)[:110]
    try:
        d = json.loads(body)
    except Exception:
        return model, "FAIL", "PARSE", body[:110]
    msg = ((d.get("choices") or [{}])[0].get("message") or {})
    if msg.get("tool_calls"):
        return model, "OK", "tool_calls", json.dumps(msg["tool_calls"][0]["function"],
                                                     ensure_ascii=False)[:70]
    if msg.get("content"):
        return model, "WARN", "无工具调用但有正文", str(msg["content"])[:70]
    return model, "FAIL", "空正文", "(Neither content nor tool_calls)"


def make_png(w: int = 8, h: int = 8, rgb=(220, 30, 30)) -> bytes:
    """手搓一张纯色 PNG，避免引入 Pillow。"""
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def image_test(model: str, key: str, base: str) -> tuple[str, str, str]:
    b64 = base64.b64encode(make_png()).decode()
    code, body = post(base, key, "/v1/chat/completions",
                      {"model": model,
                       "messages": [{"role": "user", "content": [
                           {"type": "text", "text": "这张图是什么颜色？只答颜色。"},
                           {"type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{b64}"}}]}],
                       "max_tokens": REASONING_FLOOR, "stream": False})
    if code != 200:
        return model, "FAIL", f"HTTP {code} {body[:90]}"
    try:
        d = json.loads(body)
        c = ((d.get("choices") or [{}])[0].get("message") or {}).get("content")
    except Exception:
        c = None
    if not c:
        return model, "FAIL", "空正文"
    ok = any(k in str(c) for k in ("红", "red", "Red"))
    return model, "OK" if ok else "WARN", str(c)[:70]


def wait_cooldown(base: str, key: str, cap: int = 420) -> None:
    """轮询 /admin/api/overview，等 cooling 解除。"""
    t0 = time.time()
    while time.time() - t0 < cap:
        code, body = get(base, key, "/admin/api/overview")
        if code == 200:
            try:
                accs = json.loads(body).get("accounts") or []
                if accs and not any(a.get("cooling") for a in accs):
                    print(f"  冷却已解除（等待 {int(time.time() - t0)}s）")
                    return
                until = next((a.get("until") for a in accs if a.get("cooling")), "?")
                print(f"  仍在冷却，until={until}（已等 {int(time.time() - t0)}s）")
            except Exception:
                pass
        time.sleep(20)
    print(f"  ⚠️ 等待 {cap}s 后仍未见解除，继续测试")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="逗号分隔的 model id 白名单")
    ap.add_argument("--no-wait", action="store_true", help="不等待账号冷却")
    ap.add_argument("--image", action="store_true", help="追加图片输入测试")
    ap.add_argument("--base", default=os.environ.get("GATEWAY_BASE", "https://lanche.website"))
    args = ap.parse_args()

    keys = _load_keys()
    models = _load_models()
    if not models:
        print("❌ 未从 ~/.workbuddy/models.json 读到这两个网关的模型条目")
        return 1
    if args.only:
        allow = {s.strip() for s in args.only.split(",") if s.strip()}
        models = [m for m in models if m[1] in allow]
    for tag, _prefix, env, _label in ((k, *v) for k, v in GATEWAYS.items()):
        if tag not in keys:
            print(f"❌ 缺少 {tag} 的密钥（{env} 未设且 models.json 里查不到）")
            return 1

    print(f"目标: {args.base}  待测 {len(models)} 个模型  并发 {WORKERS}")
    if not args.no_wait:
        print(f"\n[等待阶段] {GATEWAYS['ca'][2]} 账号冷却检查")
        wait_cooldown(args.base, keys["ca"])

    results = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {}
        for tag, model, url in models:
            base = url[: -len("/v1")]
            futs[ex.submit(smoke, (tag, model, url), keys[tag], base)] = (tag, model)
        for f in futs:
            t, m = futs[f]
            try:
                results.append((t, *f.result()))
            except Exception as e:
                results.append((t, m, "FAIL", "EXC", str(e)[:100]))

    print("\n[结果]")
    bad = []
    for tag, model, verdict, kind, detail in sorted(results):
        mark = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌"}[verdict]
        print(f"{mark} [{tag}] {model:<26} {kind:<20} {detail}")
        if verdict == "FAIL":
            bad.append(f"[{tag}] {model}: {kind} {detail}")

    if args.image:
        print("\n[图片输入]")
        picks = [("ag", "gemini-2.5-flash"), ("ag", "claude-sonnet-4-6")]
        for tag, model in picks:
            if not any(m[0] == tag and m[1] == model for m in models):
                continue
            url = next(m[2] for m in models if m[0] == tag and m[1] == model)
            _m, v, d = image_test(model, keys[tag], url[: -len("/v1")])
            print(f"{'✅' if v == 'OK' else '⚠️' if v == 'WARN' else '❌'} [{tag}] {model:<26} {v:<6} {d}")
            if v == "FAIL":
                bad.append(f"image [{tag}] {model}: {d}")

    print(f"\n通过 {len(results) - len([b for b in bad if not b.startswith('image')])} / {len(results)}")
    if bad:
        print("失败项:")
        for b in bad:
            print(f"  · {b}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
