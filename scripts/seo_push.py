#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SEO 搜索引擎资源自动推送工具
- 百度搜索资源平台 API 主动推送
- 自动解析 sitemap.xml 提取规范 URL
- 可独立执行，也可在部署完成后自动触发
"""

import os
import sys
import time
import xml.etree.ElementTree as ET
import urllib.request
import urllib.error
import json

BAIDU_SITE = "https://www.lanche.website"
BAIDU_TOKEN = os.getenv("BAIDU_TOKEN", "8tX59jyCe8MWkHQT")
BAIDU_API_URL = f"http://data.zz.baidu.com/urls?site={BAIDU_SITE}&token={BAIDU_TOKEN}"

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# sitemap 已改为服务端动态生成（main.py 的 /sitemap.xml 路由，合并静态页与
# 程序化科目落地页），本地 static/sitemap.xml 早已不存在。所以优先从线上
# 拉真源——只读本地文件会永远拿不到 6 个 /collections/{slug} 科目页。
SITEMAP_URL = f"{BAIDU_SITE}/sitemap.xml"
SITEMAP_PATH = os.path.join(ROOT_DIR, "static", "sitemap.xml")

# 线上和本地都拿不到时的兜底：与动态 sitemap 的静态页保持一致。
# 注意不放 /app——它与 /AI-Anki 是同一页面，canonical 指向 /AI-Anki。
_FALLBACK_URLS = [
    f"{BAIDU_SITE}/",
    f"{BAIDU_SITE}/AI-Anki",
    f"{BAIDU_SITE}/intro",
    f"{BAIDU_SITE}/guide",
    f"{BAIDU_SITE}/templates",
    f"{BAIDU_SITE}/collections",
]


def _extract_locs(raw: bytes) -> list:
    """从 sitemap.xml 字节串里提取全部 <loc>，兼容带/不带命名空间。"""
    root = ET.fromstring(raw)
    namespace = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
    urls = []
    for loc in root.findall(f".//{namespace}loc"):
        url = (loc.text or "").strip()
        if url:
            urls.append(url)
    return urls


def get_sitemap_urls() -> list:
    """按「线上动态 sitemap → 本地静态文件 → 兜底列表」取待推送 URL。"""
    # 1) 线上动态 sitemap：科目页是程序化生成的，只有这一份最全
    try:
        with urllib.request.urlopen(SITEMAP_URL, timeout=15) as resp:
            urls = _extract_locs(resp.read())
        if urls:
            return urls
        print("⚠️ 线上 sitemap 解析结果为空，尝试本地文件")
    except Exception as e:
        print(f"⚠️ 拉取线上 sitemap 失败（{e}），尝试本地 static/sitemap.xml")

    # 2) 本地静态 sitemap（兼容旧部署残留的文件）
    if os.path.exists(SITEMAP_PATH):
        try:
            with open(SITEMAP_PATH, "rb") as f:
                urls = _extract_locs(f.read())
            if urls:
                return urls
        except Exception as e:
            print(f"⚠️ 解析本地 sitemap.xml 出错（{e}），使用默认 URL 列表")

    # 3) 兜底
    return list(_FALLBACK_URLS)


def push_to_baidu(urls: list) -> dict:
    """向百度主动推送 API 发送 URL 列表。"""
    if not urls:
        print("⚠️ 未发现可推送的 URL")
        return {}

    body = "\n".join(urls).encode("utf-8")
    req = urllib.request.Request(
        BAIDU_API_URL,
        data=body,
        headers={"Content-Type": "text/plain"},
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            raw = res.read().decode("utf-8", errors="ignore")
            data = json.loads(raw)
            return data
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")
        try:
            return {"error": e.code, "detail": json.loads(raw)}
        except Exception:
            return {"error": e.code, "detail": raw}
    except Exception as e:
        return {"error": -1, "detail": str(e)}


def _state_path() -> str:
    return os.path.join(ROOT_DIR, "data", "seo_push_state.json")


def _load_pushed() -> set:
    """读取已成功推送过的 URL 集合。

    为什么要有这个状态：百度普通收录的主动推送有**每日配额**（新站通常只有
    个位数到十条）。站点现在有近百个 URL，一天推不完，必须分批——
    没有状态文件就会每天都从头推同样的一批，配额全浪费在重复提交上。
    """
    try:
        with open(_state_path(), encoding="utf-8") as f:
            return set(json.load(f).get("pushed", []))
    except Exception:
        return set()


def _save_pushed(pushed: set) -> None:
    os.makedirs(os.path.dirname(_state_path()), exist_ok=True)
    tmp = _state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"pushed": sorted(pushed), "updated": time.strftime("%Y-%m-%d %H:%M:%S")},
                  f, ensure_ascii=False, indent=2)
    os.replace(tmp, _state_path())  # 原子替换：写到一半被杀不会留下损坏的状态


def main():
    import argparse
    ap = argparse.ArgumentParser(description="百度搜索资源平台主动推送（配额感知，可分批）")
    ap.add_argument("--limit", type=int, default=10,
                    help="本次最多推送多少条（默认 10，对应百度给新站的日配额）")
    ap.add_argument("--all", action="store_true",
                    help="忽略 limit 与已推记录，全量重推一次")
    ap.add_argument("--status", action="store_true", help="只看进度，不推送")
    ap.add_argument("--only", action="append", default=[], metavar="PATH",
                    help="只推路径以此开头的 URL（可重复）。如 --only /compare")
    ap.add_argument("--skip", action="append", default=[], metavar="PATH",
                    help="跳过路径以此开头的 URL（可重复）。如 --skip /blog/post")
    args = ap.parse_args()

    urls = get_sitemap_urls()
    # 路径过滤：为什么需要——sitemap 是给爬虫的全集，但主动推送要按商业优先级
    # 排序。例如山长文集 2175 篇与知乎原文重复度高，主动推它们会白白占掉
    # 每日配额；真正该优先的是对比页/工具页这类自有转化页。
    # --only 是白名单（给了就只留命中的），--skip 是黑名单，两者可叠加。
    #
    # 注意匹配的是**完整 URL 前缀**：sitemap 里存的是 https://… 形式，
    # 所以传进来的 /compare 这类路径要先拼上站点域名再比。
    def _norm(p: str) -> str:
        p = p.strip()
        return p if p.startswith("http") else BAIDU_SITE.rstrip("/") + p

    if args.only:
        keep = tuple(_norm(p) for p in args.only)
        urls = [u for u in urls if u.startswith(keep)]
    if args.skip:
        drop = tuple(_norm(p) for p in args.skip)
        urls = [u for u in urls if not u.startswith(drop)]
    pushed = set() if args.all else _load_pushed()
    todo = [u for u in urls if u not in pushed]

    print(f"==> 百度主动推送 ({BAIDU_SITE})")
    print(f"   sitemap 共 {len(urls)} 条；已推成功 {len(pushed)} 条；待推 {len(todo)} 条")
    if args.status:
        for u in todo:
            print(f"   · 待推 {u}")
        return 0
    if not todo:
        print("   ✅ 全部 URL 已推送过，无需重复提交（配额应留给新页面）")
        return 0

    batch = todo if args.all else todo[:max(1, args.limit)]
    if len(batch) < len(todo):
        print(f"   本次提交前 {len(batch)} 条（剩余 {len(todo) - len(batch)} 条留待明日，避免超出日配额）")
    for u in batch:
        print(f"   · {u}")

    res = push_to_baidu(batch)
    if "success" in res:
        # 关键：只登记「确实成功」的 URL。失败时保持未推状态，下次继续尝试。
        pushed.update(batch)
        _save_pushed(pushed)
        print(f"   ✅ 推送成功！本次提交 {len(batch)} 条，百度返回成功 {res.get('success')} 条，"
              f"当日剩余配额 {res.get('remain')}")
        print(f"   📝 进度已记录：累计 {len(pushed)}/{len(urls)}")
        if res.get("not_same_site"):
            print(f"   ⚠️ 非本站链接未处理: {res.get('not_same_site')}")
        if res.get("not_valid"):
            print(f"   ⚠️ 不合法链接: {res.get('not_valid')}")
    else:
        print(f"   ❌ 推送失败: {res}")
        print("   （失败不登记进度，下次会重推这同一批）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
