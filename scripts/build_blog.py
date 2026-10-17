#!/usr/bin/env python3
"""把「清一山长知乎」原创 docx 文集抽取为公益博客数据。

说明
----
- 数据源：「清一山长知乎 <年份>（原创）.docx」（2021–2026）。
- 「赞同」版是转载他人内容，不在本博客范围，跳过。
- 每篇文章以样式 paragraph style 「heading 2」 开头，标题即该段文字；
  下一行是元数据（类型：标题　发布日期：…　来源：…），随后是正文，
  到下一个 heading2 为止。
- 正文里的**内嵌图片**会被抽出、压成 WebP、按内容哈希去重后落到
  blog_media/（扁平目录，一张图只存一份）。
- 正文里的粗体用 <strong> 保留。

样式 → 标签的映射（六份 docx 里实际出现过的样式，已逐个实测）
-------------------------------------------------------------
  heading 2       → 文章标题（不是正文，用作分篇）
  heading 3       → <h3>              （2023×3、2025×7、2026×2）
  Quote           → <blockquote>      （2026×1，真正的 Word「引用」样式）
  List Bullet     → <ul><li>          （2022×32、2023×4、2025×166、2026×17）
  List Number     → <ol><li>          （2026×3）
  Normal (Web)    → <p>（2026×1048，就是普通正文，无额外语义）
  Title / heading 1 → 封面页，在首篇之前，已由 in_header 跳过

🔴 三条踩过的坑
--------------
1. **没有 <w:hyperlink>**：六份原创 docx 的超链接数恒为 0，正文里是**纯文本 URL**，
   靠 URL_RE 转 <a>。所以「原文链接」只能来自元数据行的「来源」；2024 与部分
   2023/2026 的导出里连「来源」也没有 —— 不是解析 bug，是源文件就没有。
2. **URL 会被 Word 拆进多个 run**：例如 2025-0226 的
   `https://...%E7%A4%BA` + `&` + `lt;br/>(示意图…)` 被切成三个 run。
   逐 run 做 linkify 会把 URL 截断、并产出 `&amp;</a>lt;br/&gt;` 这种畸形串。
   → 必须先拼完整段文本、在**整段**上匹配 URL，再套粗体。
3. **图片批注（图注）没有专门样式**：靠两个信号联合识别 ——
   段落**居中**（w:jc=center）且**紧挨在图片段之后**。全库实测 624 处命中、
   仅 9 个居中段落不满足（都在封面/目录，已被 in_header 跳过）。
   识别到就嵌成 <figure> 里的 <figcaption>，而不是散落成普通 <p>。
   注：`word/comments.xml`（Word 审阅批注）六份 docx **都不存在**，
   本文所说的「批注」= 图注。

产物
----
blog_data/index.json     文章元数据列表（含配图数）
blog_data/posts.json     每篇正文（单文件，键=文章 id，值=HTML 片段）
blog_media/<hash>.webp   去重后的正文配图（<hash> = 原图字节 md5 前 12 位）
"""
from __future__ import annotations

import hashlib
import html as _html
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path

from lxml import etree

try:
    from PIL import Image
except ImportError:  # 允许无 Pillow 环境只跑文字（图片跳过）
    Image = None  # type: ignore

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
# 图片的 alt 文本（w:docPr/@descr）在这个命名空间下
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
# 🔴 .rels 的子元素在**默认命名空间**里（xmlns=...package/2006/relationships），
#    用裸标签 "Relationship" 匹配不到任何节点 —— 关系表会静默变空，图全丢。
PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"

# 零宽空格：导出器塞进正文的不可见字符，会让文本比对/复制/检索出现怪现象。
ZWSP = "\u200b"

SRC_DIR = Path(os.getenv("SZ_SRC", "/Users/rancho/Desktop/山长知乎文集"))
ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "blog_data"
MEDIA_DIR = ROOT / "blog_media"
YEARS = [2021, 2022, 2023, 2024, 2025, 2026]

# ---- 图片处理参数（改这里就能调总量 / 画质）----
IMG_MAX_SIDE = int(os.getenv("SZ_IMG_MAX", "1200"))   # 长边上限（px）
IMG_QUALITY = int(os.getenv("SZ_IMG_Q", "80"))        # WebP 质量
IMG_MIN_SIDE = int(os.getenv("SZ_IMG_MIN", "120"))    # 短于这个边长的图丢弃（头像/表情）
IMG_MIN_BYTES = 2048                                  # 小于 2KB 的图丢弃

META_RE = re.compile(
    r"^(?:类型)?[:：]?\s*(回答|文章|想法)[:：\u3000\s]*.*?"
    r"((?:19|20)\d{1,2}-\d{1,2}-\d{1,2})"
    r"[^\u4e00-\u9fa5]*?(?:来源)?[:：]?\s*(\S*http\S+)?",
    re.S,
)
DATE_RE = re.compile(r"(?:19|20)\d{2}-\d{1,2}-\d{1,2}")
SEP_RE = re.compile(r"^[—–\-_=~\s]{15,}$")  # 文章间的长分隔线

# 正文里的裸链接（知乎导出把视频/外链直接写成纯文本，不是 <w:hyperlink>）
URL_RE = re.compile(r"https?://[^\s<>\"'）)】]+")

# 标题里的冗余类型前缀（「回答：xx」「文章：xx」）。
# 列表页已经用徽章单独显示类型了，标题再带一遍既重复又拉低搜索结果观感。
TITLE_PREFIX_RE = re.compile(r"^(回答|文章|想法)\s*[:：]\s*")


# --------------------------------------------------------------------------
# zip 内资源读取
# --------------------------------------------------------------------------
def load_rels(zf: zipfile.ZipFile) -> dict:
    """word/_rels/document.xml.rels → {rId: target}（图片与超链接共用）。"""
    out: dict[str, str] = {}
    try:
        raw = zf.read("word/_rels/document.xml.rels")
    except KeyError:
        return out
    for _ev, el in etree.iterparse(io.BytesIO(raw), events=("end",), tag=f"{PKG}Relationship"):
        rid = el.get("Id")
        if rid:
            out[rid] = el.get("Target") or ""
        el.clear()
    return out


def style_names(zf: zipfile.ZipFile) -> dict:
    """styles.xml → {styleId: 样式名（小写）}。

    不能只认 heading 2：正文里还出现 Quote / List Bullet / List Number /
    heading 3，它们各自要映射成不同标签。把整张表读出来统一判断。
    """
    out: dict[str, str] = {}
    with zf.open("word/styles.xml") as fh:
        for _ev, el in etree.iterparse(fh, events=("end",), tag=f"{W}style", recover=True):
            sid = el.get(f"{W}styleId")
            if sid:
                name = el.find(f"{W}name")
                out[sid] = ((name.get(f"{W}val") if name is not None else "") or "").strip().lower()
            el.clear()
    return out


def _pick(styles: dict, *names: str) -> set:
    """样式名 → styleId 集合。同一样式名在不同年份的 docx 里 styleId 可能不同。"""
    want = {n.lower() for n in names}
    return {sid for sid, nm in styles.items() if nm in want}


def doc_stream(zf: zipfile.ZipFile):
    """流式产出 document.xml 的段落（不把整份 XML 读进内存）。"""
    with zf.open("word/document.xml") as fh:
        for _ev, el in etree.iterparse(fh, events=("end",), tag=f"{W}p", recover=True):
            yield el
            el.clear()


# --------------------------------------------------------------------------
# 段落 → 内联 HTML / 图片引用
# --------------------------------------------------------------------------
def _runs(el) -> list[tuple[str, bool]]:
    """把一段里的 w:r 拆成 [(文本, 是否粗体)]，保留 w:tab / w:br，剥掉零宽空格。"""
    out: list[tuple[str, bool]] = []
    for r in el.iter(f"{W}r"):
        bold = r.find(f"{W}rPr/{W}b") is not None
        buf: list[str] = []
        for child in r:
            tag = child.tag
            if tag == f"{W}t":
                buf.append(child.text or "")
            elif tag == f"{W}tab":
                buf.append("\t")
            elif tag in (f"{W}br", f"{W}cr"):
                buf.append("\n")
        chunk = "".join(buf).replace(ZWSP, "")
        if chunk:
            out.append((chunk, bold))
    return out


def _para_text(el) -> tuple[str, list[bool]]:
    """整段纯文本 + 逐字符的粗体标记。

    🔴 必须在**整段**上做链接识别，不能逐 run —— Word 会把同一个 URL 拆进多个
    run（实测 2025-0226 被切成 3 段），逐 run 匹配会把 URL 截断，还会产出
    `&amp;</a>lt;br/&gt;` 这类畸形转义串。
    """
    chars: list[str] = []
    bolds: list[bool] = []
    for text, bold in _runs(el):
        chars.append(text)
        bolds.extend([bold] * len(text))
    return "".join(chars), bolds


# 源文本里被作者连 URL 一起粘进来的 HTML 实体（`...)&lt;br/>(示意图…)`）。
# 它们不是 URL 的一部分，遇到就切断，否则整个后面半句都会被吞进 href。
_URL_ENTITY_CUT = re.compile(r"&(?:lt|gt|nbsp|quot|apos|#\d+);", re.I)

# URL 尾随的标点（句读、括号、引号）不属于链接本身
TRAIL_CHARS = "，。、；;：:）)】》\"'"


def _clean_url(u: str) -> str:
    m = _URL_ENTITY_CUT.search(u)
    if m:
        u = u[: m.start()]
    return u.rstrip(TRAIL_CHARS)


def para_inline_html(el) -> str:
    """段落 → 内联 HTML：保留 <strong>，裸链接转 <a>，其余按 HTML 转义。

    顺序：整段文本 → 定位 URL 区间 → 区间整段成链、区间外按粗体切块。
    这样 URL 跨 run、或粗体恰好在 URL 中间断开，都不会把标签切坏。
    """
    text, bolds = _para_text(el)
    if not text.strip():
        return ""

    out: list[str] = []

    def emit(a: int, b: int) -> None:
        """输出 [a,b) 的普通文本，按粗体状态切块后转义。"""
        i = a
        while i < b:
            j = i
            cur = bolds[i]
            while j < b and bolds[j] == cur:
                j += 1
            piece = _html.escape(text[i:j])
            out.append(f"<strong>{piece}</strong>" if cur else piece)
            i = j

    pos = 0
    for m in URL_RE.finditer(text):
        url = _clean_url(m.group(0))
        if not url:
            continue
        end = m.start() + len(url)
        emit(pos, m.start())
        out.append(f'<a href="{_html.escape(url, quote=True)}" target="_blank" '
                   f'rel="noopener nofollow">{_html.escape(url)}</a>')
        pos = end
    emit(pos, len(text))
    return "".join(out)


def _media_target(tgt: str) -> str:
    return tgt.lstrip("/").replace("word/", "", 1) if tgt.startswith("word/") else tgt


def para_images(el, rels: dict) -> list[tuple[str, str]]:
    """段落里按顺序的 (图片 rel 目标, alt 文本)。

    alt 取自 w:docPr/@descr（Word 里的「替代文字」）。实测只有 2026 的 210 张图
    带它，值是 `IMG_258` 这类原文件名 —— 不够好，但比 alt="" 强：
    空 alt 在无障碍上等于「装饰图」，而搜索引擎也拿不到任何线索。
    """
    out: list[tuple[str, str]] = []
    for dr in el.iter(f"{WP}inline", f"{WP}anchor"):
        blip = dr.find(f".//{A}blip")
        if blip is None:
            continue
        rid = blip.get(f"{R_NS}embed")
        if not rid:
            continue
        tgt = rels.get(rid)
        if not tgt:
            continue
        dp = dr.find(f"{WP}docPr")
        alt = (dp.get("descr") or "").strip() if dp is not None else ""
        out.append((_media_target(tgt), alt))
    return out


def para_is_centered(el) -> bool:
    """段落是否居中（w:jc=center）。

    这是识别「图片批注」的关键信号 —— 图注在源文件里**没有专属样式**，
    唯一稳定特征是：居中，且紧挨在图片段之后。
    """
    jc = el.find(f"{W}pPr/{W}jc")
    return jc is not None and (jc.get(f"{W}val") or "center") == "center"


# --------------------------------------------------------------------------
# 图片压缩
# --------------------------------------------------------------------------
def _compress(raw: bytes) -> tuple[bytes, int, int] | None:
    """原图字节 → (WebP 字节, 宽, 高)。太小/无法解码返回 None。"""
    if Image is None or len(raw) < IMG_MIN_BYTES:
        return None
    try:
        im = Image.open(io.BytesIO(raw))
        im.seek(0)
        w, h = im.size
        if min(w, h) < IMG_MIN_SIDE:
            return None
        if max(w, h) > IMG_MAX_SIDE:
            im.thumbnail((IMG_MAX_SIDE, IMG_MAX_SIDE), Image.LANCZOS)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
        else:
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=IMG_QUALITY, method=5)
        return buf.getvalue(), im.size[0], im.size[1]
    except Exception:
        return None


class MediaSink:
    """按内容哈希去重的图片仓库：同一个哈希只落一份。"""

    def __init__(self) -> None:
        self.done: dict[str, tuple[int, int]] = {}
        self.n_new = 0
        self.n_raw = 0
        self.n_skip = 0
        self.bytes_out = 0

    def put(self, raw: bytes) -> tuple[str, int, int] | None:
        self.n_raw += 1
        key = hashlib.md5(raw).hexdigest()[:12]
        if key in self.done:
            self.n_skip += 1
            return key, *self.done[key]
        got = _compress(raw)
        if got is None:
            self.n_skip += 1
            return None
        data, w, h = got
        try:
            (MEDIA_DIR / f"{key}.webp").write_bytes(data)
        except Exception:
            return None
        self.done[key] = (w, h)
        self.n_new += 1
        self.bytes_out += len(data)
        return key, w, h

    def img_tag(self, key: str, w: int, h: int, *, first: bool, alt: str = "") -> str:
        """输出 <img>：src 用 IMG: 前缀占位，渲染时替换为真实图床地址。

        alt 只在源文件真的提供了替代文字时才写。注意：若这张图下面跟着
        <figcaption>，留空 alt 反而是**正确**的 —— 图注已经是它的可访问名称，
        同一句话让读屏软件念两遍是噪音。
        """
        lazy = "" if first else ' loading="lazy"'
        alt_attr = _html.escape(alt, quote=True) if alt else ""
        return (f'<img src="IMG:{key}.webp" width="{w}" height="{h}"'
                f'{lazy} decoding="async" alt="{alt_attr}">')


# --------------------------------------------------------------------------
# 单年解析
# --------------------------------------------------------------------------
def parse_year(year: int, sink: MediaSink) -> list[dict]:
    fn = SRC_DIR / f"清一山长知乎 {year}（原创）.docx"
    if not fn.exists():
        return []

    posts: list[dict] = []
    with zipfile.ZipFile(fn) as zf:
        styles = style_names(zf)
        h2 = _pick(styles, "heading 2")
        h3 = _pick(styles, "heading 3")
        quotes = _pick(styles, "quote", "intense quote", "引用")
        bullets = _pick(styles, "list bullet", "list bullet 2", "list bullet 3")
        numbers = _pick(styles, "list number", "list number 2", "list number 3")
        rels = load_rels(zf)

        cur: dict | None = None
        body: list[str] = []
        in_header = True
        img_seq = 0
        prev_img_only = False          # 上一段是否「只有图」——图注识别的前提
        cap_done = False               # 这张图是否已经配过图注
        open_list: str | None = None   # 'ul'/'ol'：连续列表项要合并进同一个容器

        def close_list() -> None:
            nonlocal open_list
            if open_list:
                body.append(f"</{open_list}>")
                open_list = None

        def add_list_item(kind: str, html: str) -> None:
            nonlocal open_list
            if open_list != kind:
                close_list()
                body.append(f"<{kind}>")
                open_list = kind
            body.append(f"<li>{html}</li>")

        for el in doc_stream(zf):
            pstyle = el.find(f"{W}pPr/{W}pStyle")
            style = pstyle.get(f"{W}val") if pstyle is not None else None
            text = "".join(t.text or "" for t in el.iter(f"{W}t")).replace(ZWSP, "")
            is_h2 = style in h2

            if in_header:
                if is_h2:
                    in_header = False
                else:
                    continue

            # 标题 = 新文章
            if is_h2:
                close_list()
                if cur is not None:
                    cur["body"] = body
                    cur["chars"] = sum(len(re.sub(r"<[^>]+>", "", b)) for b in body)
                    posts.append(cur)
                cur = {"title": text.strip(), "type": "文章", "date": None,
                       "url": "", "body": [], "imgs": 0}
                body = []
                prev_img_only = False
                cap_done = False
                continue

            if cur is None:
                continue

            stripped = text.strip()

            # 本段含图 → 先压缩落盘（顺带取出 alt）
            got_imgs: list[tuple[str, int, int, str]] = []
            for rel, alt in para_images(el, rels):
                member = f"word/{rel}" if not rel.startswith("word/") else rel
                try:
                    raw = zf.read(member)
                except KeyError:
                    continue
                res = sink.put(raw)
                if res:
                    got_imgs.append((*res, alt))

            # 空段（且无图）直接跳过，**不改任何状态** ——
            # 图注识别依赖「上一段是图」，中间即使夹了空段也不该把它清掉。
            if not stripped and not got_imgs:
                continue

            # 元数据行（类型/发布日期/来源）不进入正文
            m = META_RE.match(stripped)
            if m and m.group(2) and not got_imgs:
                cur["type"] = m.group(1) or cur["type"]
                cur["date"] = m.group(2)
                urlm = re.search(r"https?://\S+", stripped)
                if urlm:
                    cur["url"] = urlm.group(0).rstrip("，。.。、；;）)】\"'")
                prev_img_only = False
                continue

            # ---- 图片批注：居中 + 紧挨在图片段之后 + 有文字 + 非分隔线 ----
            # 源文件里图注**没有专属样式**，这是唯一稳定的识别信号。
            # 识别到就嵌进上一个 <figure>，而不是让它散落成普通 <p>。
            if (prev_img_only and not cap_done and stripped
                    and not SEP_RE.match(stripped) and para_is_centered(el)):
                html = para_inline_html(el)
                if html.strip() and body and body[-1].startswith("<figure>"):
                    cut = body[-1].rfind("</figure>")
                    body[-1] = (body[-1][:cut] + f"<figcaption>{html}</figcaption>"
                                + body[-1][cut:])
                    cap_done = True
                    prev_img_only = False
                    continue

            if got_imgs:
                close_list()
                # 图片独立成段（知乎导出里图片多为独占一段）
                for key, w, h, alt in got_imgs:
                    body.append("<figure>" + sink.img_tag(
                        key, w, h, first=(img_seq == 0), alt=alt) + "</figure>")
                    img_seq += 1
                    cur["imgs"] += 1
                # 只有「纯图段」才开启图注识别；图带文字的段不参与，
                # 免得把紧随的居中正文误当图注。
                prev_img_only = not stripped
                cap_done = False
                if not stripped:
                    continue
            else:
                prev_img_only = False

            if SEP_RE.match(stripped):
                close_list()
                continue

            inline = para_inline_html(el)
            if not inline.strip():
                continue

            if style in quotes:
                close_list()
                body.append(f"<blockquote>{inline}</blockquote>")
            elif style in bullets:
                add_list_item("ul", inline)
            elif style in numbers:
                add_list_item("ol", inline)
            elif style in h3:
                close_list()
                body.append(f"<h3>{inline}</h3>")
            else:
                close_list()
                body.append(f"<p>{inline}</p>")

        close_list()
        if cur is not None:
            cur["body"] = body
            cur["chars"] = sum(len(re.sub(r"<[^>]+>", "", b)) for b in body)
            posts.append(cur)

    return posts


# --------------------------------------------------------------------------
def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)

    want = os.getenv("SZ_YEARS", "").strip()
    loop = YEARS if not want else [int(y) for y in want.split(",") if y.strip()]

    sink = MediaSink()
    all_posts: list[dict] = []
    bodies: dict[str, str] = {}

    for year in loop:
        posts = parse_year(year, sink)
        n_img = sum(p["imgs"] for p in posts)
        print(f"  {year}: {len(posts):4d} 篇, {n_img:4d} 处配图")

        for i, pt in enumerate(posts, 1):
            pid = f"{year}-{i:04d}"
            date = pt.get("date") or f"{year}-01-01"
            all_posts.append({
                "id": pid,
                "year": year,
                "date": date,
                "type": pt.get("type", "文章"),
                "title": TITLE_PREFIX_RE.sub("", pt.get("title", "")).strip() or "（无标题）",
                "url": pt.get("url", ""),
                "chars": pt.get("chars", 0),
                "imgs": pt.get("imgs", 0),
            })
            bodies[pid] = "\n".join(pt.get("body", []) or [])

    all_posts.sort(key=lambda r: (r["year"], r["id"]))
    (OUT_DIR / "index.json").write_text(
        json.dumps({"count": len(all_posts), "posts": all_posts}, ensure_ascii=False),
        encoding="utf-8",
    )
    (OUT_DIR / "posts.json").write_text(
        json.dumps(bodies, ensure_ascii=False), encoding="utf-8"
    )

    print()
    print(f"完成：{len(all_posts)} 篇；配图引用 {sink.n_raw} 次 → "
          f"去重落盘 {sink.n_new} 张（跳过 {sink.n_skip}），"
          f"输出 {sink.bytes_out/1048576:.1f} MB")

    # ---- 元素分布自检：这几项一掉就说明抽取回归了 ----
    doc = "\n".join(bodies.values())
    stats = [
        ("<p>", doc.count("<p>")),
        ("<figure>", doc.count("<figure>")),
        ("<figcaption>", doc.count("<figcaption>")),   # 图片批注，应 ≈ 624
        ("<blockquote>", doc.count("<blockquote>")),   # 引用样式，应 ≥ 1
        ("<li>", doc.count("<li>")),                   # 列表项，应 ≈ 222
        ("<h3>", doc.count("<h3>")),                   # 三级标题，应 ≈ 12
        ("<strong>", doc.count("<strong>")),
        ("<a href", doc.count("<a href")),
        ("img 带 alt", len(re.findall(r'alt="[^"]+"', doc))),
        ("img 空 alt", len(re.findall(r'alt=""', doc))),
    ]
    print("  元素分布：" + "  ".join(f"{k}={v}" for k, v in stats))

    # 结构完整性：标签必须成对，别产出半截 HTML
    for tag in ("figure", "figcaption", "blockquote", "ul", "ol", "li", "p", "h3", "a"):
        o, c = doc.count(f"<{tag}"), doc.count(f"</{tag}>")
        if o != c:
            print(f"  🔴 <{tag}> 开合不匹配：{o} 开 / {c} 闭")
    # 真·畸形指纹：href 把源文本里的半截实体一起吞了进去。
    # 注意 `&amp;lt;` **不算**异常 —— 源文本里就有字面 `&lt;`（作者从 AI 输出里
    # 粘过来的），转义成 `&amp;lt;` 才是对的。
    if any(x in doc for x in ("&amp;</a>", "</a>lt;", "</a>gt;")):
        print("  🔴 检出畸形转义（跨 run 链接又断了）")
    print(f"  blog_media/ : {MEDIA_DIR}")
    print(f"  index.json  : {(OUT_DIR/'index.json').stat().st_size//1024} KB")
    print(f"  posts.json  : {(OUT_DIR/'posts.json').stat().st_size//1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
