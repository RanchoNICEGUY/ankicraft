#!/usr/bin/env python3
"""Notion2API 门禁信任补丁（幂等）。

背景：
    管理台挂在 https://lanche.website/notion2api/admin 下，前面有一道 Caddy
    forward_auth 的 **passkey 门禁**（校验端点 = Anki 平台的 /api/admin/gate）。

    门禁过了之后，面板自己还要再要一遍密码 —— 那就成了「passkey + 密码」双层，
    比之前被用户否掉的 basic_auth 还烦。所以让面板认识「门禁已放行」这件事：

      Caddy 门禁通过 → header_up X-N2A-Gate <secret>（**覆写**，客户端值被冲掉）
                     → 面板 adminAuthOK() 认这枚头 → 直接放行

    净效果：用户过一次 passkey（Touch ID）就进去了。

改哪一处（只加，不删）：
    internal/app/admin.go
      · adminAuthOK() 里在 token 校验之前插入 adminGateAuthorized(r)
      · 文件末尾追加 adminGateAuthorized() 实现
    crypto/subtle 与 os 该文件**已经导入**，无需改 import 块（脚本会断言这点）。

安全边界：
    · N2A_GATE_SECRET 未设置 → 本特性关闭，行为与上游完全一致。
    · 常数时间比较。
    · Caddy 侧是覆写而非追加；入口只有 127.0.0.1:8787，外部无法直连绕过。

用法：
    python3 scripts/patch_notion2api_gate.py <Notion2API 源码目录> [--revert]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ANCHOR = """	if a.adminTokenValid(adminTokenFromRequest(r)) {
		return true
	}
"""

ANCHOR_PATCHED = """	if adminGateAuthorized(r) {
		return true
	}
	if a.adminTokenValid(adminTokenFromRequest(r)) {
		return true
	}
"""

IMPL = """
// adminGateAuthorized 判断请求是否由上游反向代理的**门禁**放行。
//
// 为什么需要它（子路径部署，见 scripts/patch_notion2api_gate.py）：
//   管理台挂在 https://lanche.website/notion2api/admin 下，前面有一道 Caddy
//   forward_auth 的 passkey 门禁（校验端点 = Anki 平台的 /api/admin/gate）。
//   门禁通过后，Caddy 会给转发进来的请求**覆写**一枚 X-N2A-Gate 头。
//   本函数认这枚头 —— 于是用户过了 passkey 就直达面板，不必再输一遍面板自己的
//   密码（「passkey + 密码」双层是纯粹的体验损失，不增加安全性）。
//
// 安全边界：
//   · 只在配置了 N2A_GATE_SECRET 时才认；未配置 = 本特性关闭，行为与上游一致。
//   · 常数时间比较，防时序猜测。
//   · Caddy 侧对该头是**覆写**（header_up），客户端自带的值会被冲掉；
//     且真实入口只有 127.0.0.1:8787，外部无法直连绕过。
func adminGateAuthorized(r *http.Request) bool {
	secret := strings.TrimSpace(os.Getenv("N2A_GATE_SECRET"))
	if secret == "" {
		return false
	}
	got := strings.TrimSpace(r.Header.Get("X-N2A-Gate"))
	if got == "" {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(got), []byte(secret)) == 1
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", help="Notion2API 源码目录")
    ap.add_argument("--revert", action="store_true", help="撤销补丁")
    a = ap.parse_args()

    root = Path(a.src).resolve()
    fp = root / "internal" / "app" / "admin.go"
    if not fp.is_file():
        raise SystemExit(f"找不到 {fp}（不是 Notion2API 源码目录？）")

    text = fp.read_text(encoding="utf-8")

    # 前置断言：import 块必须已有 os / crypto/subtle，否则补丁会编不过
    head = text.split("\n)\n", 2)[0]
    for need in ("\t\"os\"", "\t\"crypto/subtle\""):
        if need not in head:
            raise SystemExit(
                f"admin.go 的 import 块里没有 {need.strip()}。\n"
                "上游可能调整了导入 —— 先人工核对再改，不要盲目套补丁。")

    if a.revert:
        if ANCHOR_PATCHED not in text:
            print("没有打过补丁，无需撤销")
            return 0
        text = text.replace(ANCHOR_PATCHED, ANCHOR, 1)
        text = text.replace(IMPL, "", 1)
        fp.write_text(text, encoding="utf-8")
        print("已撤销门禁信任补丁")
        return 0

    if ANCHOR_PATCHED in text:
        print("没有改动（已经打过补丁）")
        return 0
    if ANCHOR not in text:
        raise SystemExit(
            "admin.go 里找不到 adminAuthOK 的 token 校验锚点。\n"
            "上游可能重构了鉴权 —— 先人工核对 internal/app/admin.go，"
            "再决定新的注入点，不要盲目改。")

    text = text.replace(ANCHOR, ANCHOR_PATCHED, 1)
    if not text.endswith("\n"):
        text += "\n"
    text += IMPL
    fp.write_text(text, encoding="utf-8")
    print("已改动：internal/app/admin.go → adminAuthOK 认 X-N2A-Gate 门禁头")
    return 0


if __name__ == "__main__":
    sys.exit(main())
