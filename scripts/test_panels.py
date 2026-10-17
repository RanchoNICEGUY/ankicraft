#!/usr/bin/env python3
"""旁挂服务（子路径网关）巡检。

检查 lanche.website 下三条子路径是否都还活着、路由有没有被后续改动带歪。
**不需要任何密钥**——只验路由与鉴权边界，避免把 API Key 写进会被
`docker env_file` 注进对外容器的 `.env`。

想跑带鉴权的完整检查，用环境变量临时传 key（不落盘）：
    PANEL_CA_KEY=xxx PANEL_AG_KEY=yyy PANEL_AG_PW=zzz \\
      .venv/bin/python scripts/test_panels.py

退出码 0 = 全绿，1 = 有失败项。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

# 🔴 必须用 www：裸域 lanche.website 被 Caddy 301 到 www.lanche.website，
#    而下面的 curl 不跟随重定向 → 所有请求拿到 301 → 整片假失败。
#    （HANDOVER 第 6 条：探针报的故障先怀疑探针。）
BASE = os.getenv("PANEL_BASE", "https://www.lanche.website")
if BASE.rstrip("/") == "https://lanche.website":
    BASE = "https://www.lanche.website"

# 子路径 → {宿主端口, 裸前缀的期望状态码}
# 裸前缀行为**不统一**，因为剥不剥前缀不统一：
#   · /api-manage    保留前缀，服务端 StripBasePathMiddleware 把裸前缀归一成 / → 200
#   · 其余两条       反代 handle_path 剥前缀，裸 /x 不匹配 /x/* → 必须 308 补斜杠
GATEWAYS = {
    "/api-manage": {"port": 7864, "bare": "200"},
    "/api-codearts": {"port": 7866, "bare": "308"},
    "/api-antigravity": {"port": 8088, "bare": "308"},
}

# 主站既有路由，必须零回归
# /status 的 S-06 basic_auth 第二因子已于 2026-10-11 移除（改为站点内 WebAuthn），
# 浏览器不再弹原生框 → 现在与主站同列，直接 200。
REGRESSION = ["/", "/status", "/abroad", "/gmail"]

# Antigravity 前端被构建期改写过，抽查几个模块确认前缀还在
AG_MODULES = [
    "app.js", "styles.css", "index.html",
    "core/store.js", "services/api.js", "components/login.js",
]

results: list[tuple[bool, str, str]] = []


def curl(url: str, *, headers: list[str] | None = None, timeout: int = 20,
         body: bool = False, data: str | None = None,
         post: bool = False) -> str:
    # 🔴 必须 --noproxy '*'：本机 FlClash 的 TUN 会劫持所有出站（含非标端口），
    #    走私代理时对外网端口一律回 502 → 「宿主端口不可达」这类断言会假失败。
    cmd = ["curl", "-s", "--noproxy", "*", "--max-time", str(timeout)]
    if not body:
        cmd += ["-o", "/dev/null", "-w", "%{http_code}"]
    if post:
        cmd += ["-X", "POST"]
    for h in headers or []:
        cmd += ["-H", h]
    if data is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", data]
    cmd.append(url)
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def rec(ok: bool, desc: str, detail: str) -> None:
    results.append((ok, desc, detail))


def main() -> int:
    print(f"目标：{BASE}\n")

    # ---- 1) 三条子路径的路由骨架 ----
    for path, meta in GATEWAYS.items():
        port, bare = meta["port"], meta["bare"]
        c = curl(f"{BASE}{path}")
        rec(c == bare, f"{path} 裸前缀 → {bare}", f"→ {c}")

        c = curl(f"{BASE}{path}/")
        rec(c == "200", f"{path}/ 面板 → 200", f"→ {c}")

        # 邻近路径不得被误吞（前缀不做词边界会吃掉 /api-xxx-y）
        c = curl(f"{BASE}{path}-nonexistent")
        rec(c == "404", f"{path}-nonexistent 不误吞 → 404", f"→ {c}")

        # 宿主端口不得对外可达（宿主无防火墙，绑定错了就是公网裸露）
        c = curl(f"http://{BASE.split('//')[-1].split('/')[0]}:{port}/", timeout=8)
        rec(c == "000", f":{port} 外网不可达", f"→ {c}")

    # ---- 2) codearts2api：鉴权边界 + 面板模板已渲染 ----
    c = curl(f"{BASE}/api-codearts/v1/models")
    rec(c in ("401", "403"), "/api-codearts/v1/models 无 key → 401", f"→ {c}")

    c = curl(f"{BASE}/api-codearts/v1/models",
             headers=["Authorization: Bearer definitely-wrong"])
    rec(c in ("401", "403"), "/api-codearts/v1/models 错 key → 401", f"→ {c}")

    body = curl(f"{BASE}/api-codearts/", body=True)
    rec("__SERVICE_NAME__" not in body, "codearts 面板模板占位符已替换",
        "无残留" if "__SERVICE_NAME__" not in body else "⚠ 残留 __SERVICE_NAME__")
    rec("const BASE = " in body, "codearts 面板带 BASE 推导（子路径原生）",
        "存在" if "const BASE = " in body else "⚠ 缺失 —— 上游可能改结构了")

    c = curl(f"{BASE}/api-codearts/healthz")
    rec(c == "200", "/api-codearts/healthz → 200", f"→ {c}")

    # ---- 3) antigravity：前端模块图 + 前缀改写仍在 ----
    bad = [f"{m}→{curl(f'{BASE}/api-antigravity/{m}')}"
           for m in AG_MODULES
           if curl(f"{BASE}/api-antigravity/{m}") != "200"]
    rec(not bad, f"antigravity {len(AG_MODULES)} 个前端模块全 200",
        "全部可用" if not bad else "失败: " + ", ".join(bad))

    api_js = curl(f"{BASE}/api-antigravity/services/api.js", body=True)
    rec("_AG_PREFIXES" in api_js, "antigravity api.js 子路径补丁仍在",
        "已注入" if "_AG_PREFIXES" in api_js else
        "⚠ 补丁丢失 —— 跑 scripts/patch_antigravity_subpath.py 后重建镜像")

    index_html = curl(f"{BASE}/api-antigravity/", body=True)
    rec("/api-antigravity/app.js" in index_html, "antigravity index.html 资源已带前缀",
        "已改写" if "/api-antigravity/app.js" in index_html else "⚠ 未改写")

    c = curl(f"{BASE}/api-antigravity/admin/dashboard")
    rec(c in ("401", "403"), "antigravity 未登录管理接口 → 401", f"→ {c}")

    c = curl(f"{BASE}/api-antigravity/health")
    rec(c == "200", "/api-antigravity/health → 200", f"→ {c}")

    # SPA 回落只在 Accept 含 text/html 时生效——必须带这个头测，否则必然误报
    c = curl(f"{BASE}/api-antigravity/oauth-callback",
             headers=["Accept: text/html,application/xhtml+xml"])
    rec(c == "200", "antigravity SPA 回落（浏览器导航）→ 200", f"→ {c}")

    # ---- 4) 主站无回归 ----
    for p in REGRESSION:
        c = curl(f"{BASE}{p}")
        rec(c == "200", f"回归 {p} → 200", f"→ {c}")

    # ---- 5) 可选：带鉴权的完整链路 ----
    ca_key = os.getenv("PANEL_CA_KEY", "")
    ag_key = os.getenv("PANEL_AG_KEY", "")
    ag_pw = os.getenv("PANEL_AG_PW", "")

    if ca_key:
        c = curl(f"{BASE}/api-codearts/v1/models",
                 headers=[f"Authorization: Bearer {ca_key}"])
        rec(c == "200", "[带 key] codearts /v1/models → 200", f"→ {c}")
    if ag_pw:
        out = curl(f"{BASE}/api-antigravity/admin/auth/login", post=True, body=True,
                   data=json.dumps({"password": ag_pw, "remember": True}))
        try:
            tok = json.loads(out).get("access_token")
        except Exception:
            tok = None
        rec(bool(tok), "[带密码] antigravity 登录换取 token",
            "拿到" if tok else f"响应 {out[:100]!r}")
        if tok:
            c = curl(f"{BASE}/api-antigravity/admin/dashboard",
                     headers=[f"Authorization: Bearer {tok}"])
            rec(c == "200", "[带 token] antigravity /admin/dashboard → 200", f"→ {c}")
    if ag_key:
        c = curl(f"{BASE}/api-antigravity/v1/models",
                 headers=[f"Authorization: Bearer {ag_key}"])
        rec(c in ("200", "404"), "[带 key] antigravity /v1/models", f"→ {c}")

    if not (ca_key or ag_key or ag_pw):
        print("（未提供 PANEL_CA_KEY / PANEL_AG_KEY / PANEL_AG_PW，跳过带鉴权检查）\n")

    n_fail = 0
    for ok, desc, detail in results:
        if not ok:
            n_fail += 1
        print(f"{'✅' if ok else '❌'} {desc:<44} {detail}")
    print(f"\n合计 {len(results)} 项，失败 {n_fail} 项")
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
