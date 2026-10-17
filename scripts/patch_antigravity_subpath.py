#!/usr/bin/env python3
"""Antigravity-Proxy 子路径部署补丁（可重复执行，幂等）。

为什么需要这个：
    Antigravity-Proxy 的前端用**绝对路径**引用资源与 API（/app.js、/admin/...），
    它本身不感知反向代理前缀。挂到 https://lanche.website/api-antigravity/ 下时，
    浏览器会去 /app.js、/admin/... 找资源 —— 那落到 Anki 平台，全部 404/拿错内容。
    它的模块之间用的是相对 import（./core/store.js），会跟着模块 URL 解析，
    所以**只有 5 处**需要改写，不必动整个前端。

改哪 5 处：
    backend/public/index.html     3 处静态资源（favicon.svg / styles.css / app.js）
    backend/public/services/api.js
        · 注入 _AG_PREFIXES / _AG_BASE / _agUrl
        · _doFetch 里的 fetch(path, ...)        → fetch(_agUrl(path), ...)
        · _refreshToken 里裸 fetch('/admin/auth/refresh') → 包一层 _agUrl

收口策略：api.js 里 13 个绝对路径字面量（'/admin/accounts' 等）都是
`request()` 的入参，全部经 _doFetch 一个出口 → 只在这一处加前缀即可。
不要在 13 个调用点各加一次 —— 上游加一个接口就会漏一个。

用法：
    python3 scripts/patch_antigravity_subpath.py <Antigravity-Proxy 源码目录>
    # 默认前缀 /api-antigravity，可用 --prefix 覆盖

改完自检：任何 fetch() 首参都不得是裸绝对路径；href/src 不得是无前缀的 /x。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DEFAULT_PREFIX = "/api-antigravity"


def patch_public(root: Path, prefix: str) -> tuple[list[str], list[str]]:
    """返回 (改动记录, 未收口告警)。"""
    changed: list[str] = []

    # ---- 1) index.html：3 处静态资源 ----
    idx = root / "index.html"
    if not idx.exists():
        raise SystemExit(f"找不到 {idx}")
    t = idx.read_text(encoding="utf-8")
    for name in ("favicon.svg", "styles.css", "app.js"):
        before = t
        t = re.sub(rf'(["\'])/{re.escape(name)}(\?[^"\']*)?(["\'])',
                   rf'\g<1>{prefix}/{name}\g<2>\g<3>', t)
        if t != before:
            changed.append(f"index.html → {prefix}/{name}")
    idx.write_text(t, encoding="utf-8")

    # ---- 2) services/api.js：注入前缀推导 + 两处 fetch 收口 ----
    api = root / "services" / "api.js"
    if not api.exists():
        raise SystemExit(f"找不到 {api}")
    t = api.read_text(encoding="utf-8")

    if "_AG_BASE" not in t:
        anchor = "class ApiService {"
        if anchor not in t:
            raise SystemExit(
                "api.js 里找不到 'class ApiService {' 锚点。\n"
                "上游可能重构了前端结构 —— 先核对 backend/public/services/api.js，"
                "再决定新的注入点，不要盲目改。"
            )
        t = t.replace(anchor, (
            "/**\n"
            " * 子路径部署支持：面板挂在反向代理子路径下时，拼前缀到绝对路径请求前。\n"
            " * 前缀用白名单判定 —— 否则 /oauth-callback（Google 授权回调）会被误判成\n"
            " * 前缀，导致所有 API 请求打到 /oauth-callback/admin/... 。\n"
            " * 根路径部署（直接跑 localhost:PORT）返回空串，行为不变。\n"
            " */\n"
            f"const _AG_PREFIXES = ['{prefix}'];\n"
            "const _AG_BASE = (() => {\n"
            "  const p = location.pathname;\n"
            "  for (const pre of _AG_PREFIXES) {\n"
            "    if (p === pre || p.startsWith(pre + \"/\")) return pre;\n"
            "  }\n"
            "  return \"\";\n"
            "})();\n"
            "\n"
            "function _agUrl(path) {\n"
            "  if (/^https?:/i.test(path)) return path;\n"
            "  return _AG_BASE + path;\n"
            "}\n\n"
            "class ApiService {"
        ), 1)
        changed.append("api.js → 注入 _AG_PREFIXES / _AG_BASE / _agUrl")

    t, n1 = re.subn(r"await fetch\(path, \{", "await fetch(_agUrl(path), {", t)
    if n1:
        changed.append(f"api.js → _doFetch 走 _agUrl（{n1} 处）")

    t, n2 = re.subn(r"await fetch\('/admin/auth/refresh'",
                    "await fetch(_agUrl('/admin/auth/refresh')", t)
    if n2:
        changed.append(f"api.js → refresh 走 _agUrl（{n2} 处）")

    api.write_text(t, encoding="utf-8")

    # ---- 3) 自检 ----
    warn: list[str] = []
    for p in list(root.rglob("*.js")) + list(root.rglob("*.html")):
        for ln, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            for m in re.finditer(r"""fetch\(\s*['"`](/[a-zA-Z][^'"`]*)['"`]""", line):
                warn.append(f"未收口的 fetch: {p.relative_to(root)}:{ln} fetch({m.group(1)})")
            for m in re.finditer(r"""(?:href|src)=["'](/[a-zA-Z][^"']*)["']""", line):
                if not m.group(1).startswith(prefix + "/"):
                    warn.append(f"未加前缀的资源: {p.relative_to(root)}:{ln} {m.group(1)}")
    return changed, warn


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", help="Antigravity-Proxy 源码目录（含 backend/public）")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    a = ap.parse_args()

    public = Path(a.src) / "backend" / "public"
    if not public.is_dir():
        raise SystemExit(f"不是 Antigravity-Proxy 源码目录（缺 {public}）")

    changed, warn = patch_public(public, a.prefix)

    if changed:
        print("已改动：")
        for c in changed:
            print("  " + c)
    else:
        print("没有改动（已经打过补丁，或上游已原生支持子路径）")

    if warn:
        print(f"\n⚠ {len(warn)} 处未收口：")
        for w in warn:
            print("  " + w)
        return 1
    print("\n✔ 所有 fetch / 静态资源引用均已收口")
    return 0


if __name__ == "__main__":
    sys.exit(main())
