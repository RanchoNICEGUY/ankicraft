#!/usr/bin/env python3
"""IndexNow 推送：把 URL 批量提交给 Bing / Yandex / Seznam 等支持方。

为什么单独一个脚本，而不是塞进 seo_push.py
------------------------------------------
百度与 IndexNow 是两套完全不同的协议、不同的配额、不同的鉴权方式：
  · 百度   —— data.zz.baidu.com，有**每日配额**，超了返回 over quota
  · IndexNow —— api.indexnow.org，**无日配额**，单次最多一万条
两者共用同一份 sitemap 与同样的路径过滤规则，但失败重试语义不同
（百度要记账分批，IndexNow 一次性发完即可），揉在一起只会互相拖累。

IndexNow 协议要求
----------------
站点根目录必须能访问 `https://<host>/<key>.txt`，内容就是 key 本身。
本仓库把它放在 static/ 下（StaticFiles 挂在根路径，天然可访问）。
key 用 secrets.token_hex(16) 生成，换了 key 要同时更新这里与 static/ 里的文件。

用法：
    .venv/bin/python scripts/indexnow_push.py \\
        --only /compare --only /blog --skip /blog/post --skip /blog/year

    不带过滤参数 = 提交 sitemap 全量（含山长文集，慎用）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

# 复用 seo_push 的 sitemap 解析，避免两处各写一份解析逻辑
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from seo_push import BAIDU_SITE, get_sitemap_urls  # noqa: E402

HOST = "www.lanche.website"
# 🔴 与 static/<KEY>.txt 文件名、文件内容三者必须一致。
#    换 key 的步骤：生成新 key → 重命名 static 里的文件 → 改这一行。
KEY = "6254606338fcda8ea5d392093c64f524"
KEY_LOCATION = f"https://{HOST}/{KEY}.txt"
ENDPOINT = "https://api.indexnow.org/indexnow"

# 单次提交上限：IndexNow 规范是 10,000 条，留点余量
BATCH_LIMIT = 9000


def submit(urls: list) -> tuple:
    """提交 URL 列表，返回 (是否成功, 原始响应文本)。"""
    if not urls:
        return False, "empty url list"
    body = json.dumps(
        {"host": HOST, "key": KEY, "keyLocation": KEY_LOCATION, "urlList": urls},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        ENDPOINT,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return 200 <= res.status < 300, f"HTTP {res.status}"
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")[:300]
        return False, f"HTTP {e.code} {raw}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def main() -> int:
    ap = argparse.ArgumentParser(description="IndexNow 推送（Bing/Yandex/Seznam）")
    ap.add_argument("--only", action="append", default=[], metavar="PATH",
                    help="只推路径以此开头的 URL（可重复）")
    ap.add_argument("--skip", action="append", default=[], metavar="PATH",
                    help="跳过路径以此开头的 URL（可重复）")
    ap.add_argument("--status", action="store_true", help="只看待推清单，不提交")
    args = ap.parse_args()

    urls = get_sitemap_urls()
    base = BAIDU_SITE.rstrip("/")

    def _norm(p: str) -> str:
        p = p.strip()
        return p if p.startswith("http") else base + p

    if args.only:
        keep = tuple(_norm(p) for p in args.only)
        urls = [u for u in urls if u.startswith(keep)]
    if args.skip:
        drop = tuple(_norm(p) for p in args.skip)
        urls = [u for u in urls if not u.startswith(drop)]

    print(f"==> IndexNow 推送（host={HOST}）")
    print(f"   key 校验位置: {KEY_LOCATION}")
    print(f"   待推 {len(urls)} 条")
    if args.status:
        for u in urls:
            print(f"   · {u}")
        return 0

    if not urls:
        print("   ⚠️ 过滤后没有 URL 可推")
        return 1

    # 先自检 key 文件是否真的能被 IndexNow 拿到（拿不到会被整体拒绝）
    try:
        with urllib.request.urlopen(KEY_LOCATION, timeout=15) as res:
            got = res.read().decode().strip()
        if got != KEY:
            print(f"   ❌ key 文件内容不符：期望 {KEY}，实际 {got}")
            return 1
        print("   ✅ key 文件校验通过")
    except Exception as e:
        print(f"   ❌ 无法访问 {KEY_LOCATION}：{e}")
        print("   （IndexNow 要求该 URL 可访问，否则整批拒绝。先部署 key 文件再跑。）")
        return 1

    ok_all = True
    for i in range(0, len(urls), BATCH_LIMIT):
        batch = urls[i:i + BATCH_LIMIT]
        ok, msg = submit(batch)
        print(f"   批次 {i // BATCH_LIMIT + 1}（{len(batch)} 条）："
              f"{'✅ 成功' if ok else '❌ 失败'} · {msg}")
        ok_all = ok_all and ok

    # 202 = 已接收，IndexNow 规范里 200/202 都算成功；上面按 2xx 判定已涵盖
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
