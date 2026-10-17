#!/usr/bin/env python3
"""Notion2API 子路径部署补丁（幂等，可重复执行）。

背景（为什么必须改前端，而不只是加一条反代）：
    Notion2API 的管理台是 Next.js **静态导出**，构建时就固定了
        basePath: '/admin'      assetPrefix: '/admin/'
    并且所有接口调用写的是**根绝对路径**：
        frontend/lib/services/core/api-client.ts
            const API_BASE = (process.env.NEXT_PUBLIC_BACKEND_BASE_URL || '')
            buildURL(path) => API_BASE + path
        frontend/lib/services/admin/admin.service.ts
            apiFetch('/admin/login') / '/admin/accounts' / '/admin/config' …
    Go 服务端也只在根路径上注册路由：/admin、/admin/*、/v1/*、/healthz。

    于是把它挂在 https://lanche.website/notion2api/ 下时，如果只加反代：
      · 浏览器打开 /notion2api/admin
      · HTML 里引用的是 /admin/_next/... → 浏览器去 la.../admin/... 取资源
        → 落到主站，404 / 拿到错的页面
    这和 /api-antigravity 那次是**同一类故障**（前端不感知前缀），
    区别在于：那边只有 5 处字面量，值得手改；这边是 Next 的构建期 basePath，
    正确解法是**构建期注入前缀**，而不是事后字符串替换。

本补丁做两件事：
    1. frontend/next.config.ts → basePath / assetPrefix 从
       NEXT_PUBLIC_BASE_PATH 读取（默认空 = 根路径部署，行为不变）。
    2. 生成 Dockerfile.subpath —— 去掉 Node 构建阶段的**仅 Go**构建文件。
       为什么要它：线上是 2 核 2G，同机还跑着 7 个生产容器。
       Next 构建峰值 ~1G，在那种机器上构建有把 anki-card-platform 一起 OOM 掉
       的先例（见 subpath-panel-gateway skill）。所以前端在**本机**构建，
       服务器只跑轻量的 Go 编译。

配对的构建命令（前缀取自 --prefix）：
    cd frontend
    NEXT_PUBLIC_BASE_PATH=<prefix> NEXT_PUBLIC_BACKEND_BASE_URL=<prefix> \
        npm run build:static          # 产出并同步到 ../static/admin

用法：
    python3 scripts/patch_notion2api_subpath.py <Notion2API 源码目录>
    python3 scripts/patch_notion2api_subpath.py <src> --prefix /notion2api --check
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DEFAULT_PREFIX = "/notion2api"

NEXT_CONFIG = """import type { NextConfig } from 'next';

/**
 * 子路径部署支持（由 scripts/patch_notion2api_subpath.py 注入）。
 *
 * NEXT_PUBLIC_BASE_PATH 为空 → basePath '/admin'、assetPrefix '/admin/'，
 * 与上游原始配置完全一致（根路径部署行为不变）。
 * 挂在反向代理子路径下时（如 /notion2api），传 '/notion2api' →
 *   basePath    '/notion2api/admin'
 *   assetPrefix '/notion2api/admin/'
 * 反代侧再用 handle_path 把 /notion2api 剥掉，交回服务端认得的 /admin/*。
 */
const prefix = process.env.NEXT_PUBLIC_BASE_PATH || '';

const nextConfig: NextConfig = {
  output: 'export',
  basePath: `${prefix}/admin`,
  assetPrefix: `${prefix}/admin/`,
  images: {
    unoptimized: true,
  },
};

export default nextConfig;
"""


def patch_next_config(root: Path, prefix: str) -> str | None:
    cfg = root / "frontend" / "next.config.ts"
    if not cfg.exists():
        raise SystemExit(f"找不到 {cfg}")
    text = cfg.read_text(encoding="utf-8")
    if "NEXT_PUBLIC_BASE_PATH" in text:
        return None  # 已打过补丁
    cfg.write_text(NEXT_CONFIG, encoding="utf-8")
    return "frontend/next.config.ts → basePath/assetPrefix 改为读取 NEXT_PUBLIC_BASE_PATH"


def make_subpath_dockerfile(root: Path) -> str | None:
    """由上游 Dockerfile 派生仅 Go 的 Dockerfile.subpath。"""
    src = root / "Dockerfile"
    dst = root / "Dockerfile.subpath"
    if not src.exists():
        raise SystemExit(f"找不到 {src}")
    text = src.read_text(encoding="utf-8")

    if dst.exists() and "N2A 子路径部署专用" in dst.read_text(encoding="utf-8"):
        return None  # 已生成

    # 1) 砍掉 node 前端阶段：从 'FROM --platform=$BUILDPLATFORM node' 到
    #    下一个 'FROM --platform=$BUILDPLATFORM golang' 之前的全部内容。
    m = re.search(
        r"FROM --platform=\$BUILDPLATFORM node:[^\n]*\n.*?(?=FROM --platform=\$BUILDPLATFORM golang:)",
        text, re.S,
    )
    if not m:
        raise SystemExit(
            "Dockerfile 结构变了：找不到 node 前端构建阶段。\n"
            "上游可能重构了 Dockerfile —— 先人工核对，再决定如何派生，不要盲目改。"
        )
    derived = text[: m.start()] + text[m.end():]

    # 2) 去掉从 frontend-builder 复制产物的那一行（该阶段已被删除）。
    line = "COPY --from=frontend-builder /frontend/out /src/static/admin\n"
    if line not in derived:
        raise SystemExit(
            "Dockerfile 结构变了：找不到 'COPY --from=frontend-builder …' 那一行。"
        )
    derived = derived.replace(line, "")

    header = (
        "# ⚠️ 自动生成，勿手改 —— N2A 子路径部署专用（仅 Go 构建）。\n"
        "# 生成者：scripts/patch_notion2api_subpath.py\n"
        "# 与上游 Dockerfile 的唯一差异：删掉 node 前端阶段，直接使用仓库里\n"
        "# 已构建好的 static/admin（由本机 `npm run build:static` 产出，见脚本头部）。\n"
        "# 目的：让 2 核 2G 的服务器只跑 Go 编译，避免 Next 构建把生产容器 OOM 掉。\n"
    )
    dst.write_text(header + derived, encoding="utf-8")
    return "Dockerfile.subpath → 已由上游 Dockerfile 派生（仅 Go 构建）"


def selfcheck(root: Path, prefix: str) -> list[str]:
    """产物自检。

    🔴 不要用「扫裸 /admin 字面量」的办法 —— 会全线误报。
       接口路径在**源码里**就是裸的（apiFetch('/admin/login')），前缀由运行时
       buildURL() 拼上（NEXT_PUBLIC_BACKEND_BASE_URL 在构建期内联成
       `let e7="/notion2api".replace(/\\/$/,"")`）。所以「JS 里有裸 /admin」
       是**正常**的，不是缺陷。
       真正要断言的是下面三件事：
         1. HTML 里的资源引用全部带前缀（这是浏览器直接解析的，漏了就是 404）；
         2. 接口基址前缀真的被内联进了 bundle；
         3. 路由 basePath 真的被内联（否则客户端路由会跳回主站根路径）。
    """
    warn: list[str] = []
    admin = root / "static" / "admin"
    if not admin.is_dir():
        return [f"（跳过产物自检：{admin} 不存在，尚未执行 npm run build:static）"]

    # 1) HTML 资源引用
    for name in ("index.html", "404.html"):
        fp = admin / name
        if not fp.is_file():
            continue
        text = fp.read_text(encoding="utf-8")
        for m in re.finditer(r'(?:href|src)="(/[^"]*)"', text):
            url = m.group(1)
            if url.startswith(prefix + "/"):
                continue
            warn.append(f"{name}: 资源引用未加前缀 → {url}")

    # 2) 接口基址内联（api-client 的 API_BASE）
    chunks = list((admin / "_next" / "static" / "chunks").rglob("*.js"))
    if not chunks:
        return warn + ["（跳过 bundle 自检：没有找到 chunks）"]
    blob = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks)

    if f'"{prefix}".replace' not in blob:
        warn.append(
            "bundle 里没有找到内联的接口基址 "
            f'（期望 `"{prefix}".replace`）—— NEXT_PUBLIC_BACKEND_BASE_URL 是否漏传？')
    # 3) 路由 basePath 内联
    if f'basePath="{prefix}/admin"' not in blob:
        warn.append(
            f'bundle 里没有找到内联的路由 basePath（期望 basePath="{prefix}/admin"）')
    return warn


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", help="Notion2API 源码目录（含 frontend/ 与 Dockerfile）")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    ap.add_argument("--check", action="store_true",
                    help="同时对已构建的 static/admin 做收口自检")
    a = ap.parse_args()

    root = Path(a.src).resolve()
    if not (root / "frontend").is_dir():
        raise SystemExit(f"不是 Notion2API 源码目录（缺 {root / 'frontend'}）")

    changed = [c for c in (patch_next_config(root, a.prefix),
                           make_subpath_dockerfile(root)) if c]
    if changed:
        print("已改动：")
        for c in changed:
            print("  " + c)
    else:
        print("没有改动（已经打过补丁）")

    print(f"\n前缀 = {a.prefix}")
    print(f"构建命令： cd frontend && NEXT_PUBLIC_BASE_PATH={a.prefix} "
          f"NEXT_PUBLIC_BACKEND_BASE_URL={a.prefix} npm run build:static")

    if a.check:
        warn = selfcheck(root, a.prefix)
        if warn:
            print(f"\n⚠ 产物自检 {len(warn)} 项：")
            for w in warn[:40]:
                print("  " + w)
            if len(warn) > 40:
                print(f"  … 其余 {len(warn) - 40} 项省略")
            return 1
        print("\n✔ 产物自检通过：static/admin 内引用均已带前缀")
    return 0


if __name__ == "__main__":
    sys.exit(main())
