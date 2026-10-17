#!/usr/bin/env python3
"""山长公益博客 · 正文抽取回归（纯标准库，无需 jsdom / 无网络）

跑法
----
  .venv/bin/python scripts/test_blog_content.py

验的是 curl 和 jsdom **都验不到**的事：`blog_data/posts.json` 里的 HTML
结构本身是否合法。对应三类最容易出问题的内容：

  引用        <blockquote>  —— 源 docx 的 Word「Quote」样式
  超链接      <a href>      —— 源 docx 里是纯文本 URL，靠 URL_RE 转链
  图片批注    <figure>/<figcaption>/<img alt>

为什么单独立一个脚本：这三类都是「静默损坏」——页面上还看得过去，
但结构已经坏了（比如 URL 被 Word 拆进多个 run 后被截断，产出
`&amp;</a>lt;br/&gt;` 这种畸形串）。不写断言就没人在意。
"""
from __future__ import annotations

import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "blog_data"
MEDIA = ROOT / "blog_media"

VOID = {"img", "br", "hr", "meta", "link", "input", "source", "wbr", "col"}

A_RE = re.compile(r'<a\s+([^>]*?)>(.*?)</a>', re.S)
ATTR_RE = re.compile(r'(\w[\w:-]*)\s*=\s*"([^"]*)"')
FIG_RE = re.compile(r"<figure>(.*?)</figure>", re.S)
IMG_RE = re.compile(r"<img\s+([^>]*?)>")
IMG_TOKEN_RE = re.compile(r'IMG:([0-9a-f]{12}\.webp)')
LI_RE = re.compile(r"<li>(.*?)</li>", re.S)

# 畸形转义的指纹：URL 被 run 切开后，href 把源文本里的半截实体一起吞了进去。
# 🔴 注意 `&amp;lt;` **不在**此列 —— 源文本里就有字面 `&lt;`（作者从 AI 输出里
#    粘过来的），把它转义成 `&amp;lt;` 是正确行为，不是 bug。
BROKEN = ("&amp;</a>", "</a>lt;", "</a>gt;")

pass_n = 0
fail_n = 0


def check(ok: bool, name: str, extra: str = "") -> None:
    global pass_n, fail_n
    if ok:
        pass_n += 1
        print(f"  ✓ {name}")
    else:
        fail_n += 1
        print(f"  ✗ {name}" + (f"  → {extra}" if extra else ""))


class Balance(HTMLParser):
    """标签开合校验器。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack:
            self.errors.append(f"多余的 </{tag}>")
            return
        if self.stack[-1] == tag:
            self.stack.pop()
            return
        self.errors.append(f"</{tag}> 与未闭合的 <{self.stack[-1]}> 交叉")
        if tag in self.stack:
            while self.stack and self.stack.pop() != tag:
                pass

    def handle_startendtag(self, tag, attrs):
        pass


def main() -> int:
    idx_path = DATA / "index.json"
    posts_path = DATA / "posts.json"
    if not posts_path.exists():
        print(f"缺 {posts_path} —— 先跑 scripts/build_blog.py")
        return 2

    index = json.loads(idx_path.read_text(encoding="utf-8"))
    posts = json.loads(posts_path.read_text(encoding="utf-8"))
    meta = {p["id"]: p for p in index["posts"]}

    print(f"篇数 index={len(meta)} / posts={len(posts)}")
    print()

    # ---------- 全局计数 ----------
    print("== 全局计数 ==")
    doc = "\n".join(posts.values())
    counters = {
        "<p>": doc.count("<p>"),
        "<figure>": doc.count("<figure>"),
        "<figcaption>": doc.count("<figcaption>"),
        "<blockquote>": doc.count("<blockquote>"),
        "<li>": doc.count("<li>"),
        "<h3>": doc.count("<h3>"),
        "<a href": doc.count("<a href"),
        "img": len(IMG_RE.findall(doc)),
        "img 带 alt": len([m for m in IMG_RE.findall(doc) if 'alt="' in m]),
        "img alt 非空": len([m for m in IMG_RE.findall(doc) if re.search(r'alt="[^"]+"', m)]),
    }
    for k, v in counters.items():
        print(f"     {k:14} {v}")

    check(counters["<figcaption>"] >= 600,
          f"图片批注 <figcaption> = {counters['<figcaption>']}（应 ≥ 600）")
    check(counters["<blockquote>"] >= 1,
          f"引用 <blockquote> = {counters['<blockquote>']}（应 ≥ 1）")
    check(counters["<li>"] >= 200,
          f"列表项 <li> = {counters['<li>']}（应 ≥ 200）")
    check(counters["<a href"] == len(A_RE.findall(doc)),
          "链接标签成对（<a href 数 == <a>…</a> 数）")
    check(counters["img"] == counters["img 带 alt"],
          "每张 <img> 都带 alt 属性（哪怕是空 alt）")
    print()

    # ---------- 逐篇校验 ----------
    print("== 逐篇结构校验 ==")
    bad_balance: list[tuple[str, str]] = []
    bad_broken: list[str] = []
    bad_link: list[tuple[str, str]] = []
    bad_fig: list[tuple[str, str]] = []
    bad_li: list[tuple[str, str]] = []
    bad_zwsp: list[str] = []
    bad_img_token: list[tuple[str, str]] = []
    missing_media: set[str] = set()

    for pid, html in posts.items():
        b = Balance()
        b.feed(html)
        b.close()
        if b.errors or b.stack:
            bad_balance.append((pid, "; ".join(b.errors) or f"未闭合 {b.stack}"))

        for f in BROKEN:
            if f in html:
                bad_broken.append(f"{pid}: 含 {f!r}")

        if "\u200b" in html:
            bad_zwsp.append(pid)

        for attrs, text in A_RE.findall(html):
            a = dict(ATTR_RE.findall(attrs))
            href = a.get("href", "")
            if not href.startswith("http"):
                bad_link.append((pid, f"href 起点异常 {href[:50]!r}"))
            elif re.search(r"&(?!amp;|lt;|gt;|quot;|#)", href):
                # href 里裸 & 会让浏览器解析歧义（应为 &amp;）
                bad_link.append((pid, f"href 含裸 & {href[:60]!r}"))
            if not text.strip():
                bad_link.append((pid, "锚文本为空"))
            if "\n" in href or " " in href:
                bad_link.append((pid, f"href 含空白 {href[:60]!r}"))

        for inner in FIG_RE.findall(html):
            if "<img" not in inner:
                bad_fig.append((pid, "figure 里没有 img"))
            caps = re.findall(r"<figcaption>(.*?)</figcaption>", inner, re.S)
            if len(caps) > 1:
                bad_fig.append((pid, f"figure 里有 {len(caps)} 个 figcaption"))

        # figcaption 不能出现在 figure 外面
        no_fig = re.sub(r"<figure>.*?</figure>", "", html, flags=re.S)
        if "<figcaption>" in no_fig:
            bad_fig.append((pid, "figcaption 跑到了 figure 外面"))

        # li 必须包在 ul/ol 里：先把列表容器整体挖掉，再看还有没有漏网的 <li>
        no_list = re.sub(r"<(ul|ol)>.*?</\1>", "", html, flags=re.S)
        if "<li>" in no_list:
            bad_li.append((pid, "li 跑到了 ul/ol 外面"))

        for tok in IMG_TOKEN_RE.findall(html):
            if not (MEDIA / tok).exists():
                missing_media.add(tok)
                bad_img_token.append((pid, tok))

    check(not bad_balance, f"全部 {len(posts)} 篇标签开合正确",
          f"{len(bad_balance)} 篇异常，例：{bad_balance[:2]}")
    check(not bad_broken, "无畸形转义（跨 run 链接未再断裂）",
          f"{len(bad_broken)} 处，例：{bad_broken[:3]}")
    check(not bad_zwsp, "无零宽空格残留", f"{len(bad_zwsp)} 篇，例：{bad_zwsp[:3]}")
    check(not bad_link, "全部超链接 href 合法、锚文本非空",
          f"{len(bad_link)} 处，例：{bad_link[:3]}")
    check(not bad_fig, "figure / figcaption 嵌套正确",
          f"{len(bad_fig)} 处，例：{bad_fig[:3]}")
    check(not bad_li, "li 都在列表容器内", f"{len(bad_li)} 处，例：{bad_li[:3]}")
    check(not bad_img_token, "所有 IMG: 占位都指向真实文件",
          f"缺 {len(missing_media)} 个，例：{list(missing_media)[:3]}")
    print()

    # ---------- 已知问题样本（必须已修） ----------
    print("== 定点回归：曾经坏掉的两处 ==")
    h = posts.get("2025-0226", "")
    check("&amp;</a>" not in h and "</a>lt;" not in h,
          "2025-0226 的跨-run URL 畸形串已消失")
    check('placeholder.com/400x200?text=%E5%85%A8%E7%90%83SAT%E6%88%90%E7%BB%A9%E5%88%86%E5%B8%83%E5%9B%BE%E7%A4%BA"'
          in h,
          "2025-0226 的 URL 完整截到实体之前（未被后续半句吞掉）")
    a2026 = [pid for pid, x in posts.items() if "<blockquote>" in x]
    check(bool(a2026), f"Word「Quote」样式已转 <blockquote>（命中 {a2026[:3]}）")
    print()

    print(f"结果：{pass_n} 通过 / {fail_n} 失败")
    return 0 if fail_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
