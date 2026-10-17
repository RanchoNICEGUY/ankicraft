"""山长公益博客：/blog 下的公开子路径。

结构与 docs_mirror 类似，但**公开、可被索引**（公益博客，做推广用）：
  - 数据源在 blog_data/（由 scripts/build_blog.py 从「清一山长知乎（原创）」
    docx 抽取，index.json + posts.json + blog_media/）
  - /blog                博文列表 + 推荐（顶尖推广位）
  - /blog/year/{year}    单年归档（服务端渲染全量链接，给爬虫一条到每篇的路）
  - /blog/post/{id}      单篇博文阅读页
  - /blog/api/posts      返回基础元数据 JSON（列表页搜索/筛选用）
  - /blog/feed.xml       RSS（便于聚合与二次分发）

设计目标：
  这既是一个「山长的智慧文章」公益文集，也是一个推广位（顶部 AI 产品
  推荐，读者经推广链接下载即可支持本站运维）。因此首页既要好看好读、
  也要让推广位自然露出 —— 同时**已登录会员可一键隐藏推广位**。

SEO 要点（与 /learn /compare 等内容簇同一套规范）：
  - 每页都有 canonical / og / twitter / robots 与 JSON-LD 结构化数据；
  - 正文**服务端渲染**，抓取方不执行 JS 也能读到全文；
  - 每篇都有可爬内链（首页 → 年份归档 → 单篇，或 上一篇/下一篇）；
  - 推广位链接一律 rel="nofollow sponsored"，不把权重漏给联盟页。

配图：正文里的 <img src="IMG:xxx.webp"> 在渲染时按 BLOG_IMG_BASE 展开成
真实地址（默认走本站 /blog/img/，也可一行切到对象存储/图床）。
"""
from __future__ import annotations

import json
import os
import re
from html import escape as _esc
from pathlib import Path

from app.promos import active_promos, promo_note

ROOT = Path(__file__).resolve().parent.parent
BLOG_DIR = ROOT / "blog_data"
INDEX_FILE = BLOG_DIR / "index.json"

SITE_BASE = os.getenv("PUBLIC_BASE_URL", "https://www.lanche.website").rstrip("/")
BLOG_URL = f"{SITE_BASE}/blog"

# 配图基址：默认本站 /blog/img（由 main.py 的静态路由提供）。
# 换成对象存储时只改这一个环境变量，无需重建数据。
IMG_BASE = os.getenv("BLOG_IMG_BASE", "/blog/img").rstrip("/")
IMG_TOKEN_RE = re.compile(r'src="IMG:([^"]+)"')

# 主站入口（内链 + 转化）：博客读者看完可以直接去用工具
MAIN_SITE_URL = f"{SITE_BASE}/AI-Anki"

# ---- 推广位 --------------------------------------------------------------
# 🔴 数据源统一在 app/promos.py：工具页（/AI-Anki）用的是**同一份**，
#    各写一份的话改链接必然漏掉一边。本模块只 import，不再本地定义。
#    （见文件顶部 `from app.promos import active_promos, promo_note`）
#    这里用 active_promos() 而不是 PROMOS：下线某一条只改 promos._ACTIVE，
#    否则博客会把已下线的推广位继续挂着。
#    联盟链接由 promos.cards_html() 统一带 rel="nofollow sponsored"。
BLOG_TITLE = "山长文集 · 公益博客"
BLOG_SUB = "清一山长知乎原创智慧文章 · 公益整理，免费阅读"
OG_IMAGE = f"{SITE_BASE}/apple-touch-icon.png"


# --------------------------------------------------------------------------
# 数据存取（两文件 + 轻量 mtime 缓存）
# --------------------------------------------------------------------------
_cache = {"idx_m": 0, "idx": None, "body_m": 0, "body": None}


def _load_cached(field, path, key_attr):
    try:
        m = path.stat().st_mtime
    except Exception:
        return {} if field == "body" else {"count": 0, "posts": []}
    if _cache[key_attr] != m:
        _cache[key_attr] = m
        try:
            _cache[field] = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            _cache[field] = {} if field == "body" else {"count": 0, "posts": []}
    return _cache[field]


def load_index() -> dict:
    return _load_cached("idx", INDEX_FILE, "idx_m")


def _load_bodies() -> dict:
    return _load_cached("body", BLOG_DIR / "posts.json", "body_m")


def get_post(pid: str) -> dict | None:
    meta = None
    for p in load_index().get("posts", []):
        if p["id"] == pid:
            meta = p
            break
    if meta is None:
        return None
    body = _load_bodies().get(pid, "")
    return {"meta": meta, "html": body}


def posts_json() -> str:
    """列表页所需字段（正文不开箱）。"""
    idx = load_index()
    slim = [
        {"id": p["id"], "year": p["year"], "date": p["date"],
         "type": p["type"], "title": p["title"], "chars": p.get("chars", 0),
         "imgs": p.get("imgs", 0)}
        for p in idx.get("posts", [])
    ]
    return json.dumps(slim, ensure_ascii=False)


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _excerpt(html: str, n: int = 96) -> str:
    """从正文 HTML 里取纯文本摘要（跳过图片，用于 description / og）。"""
    txt = re.sub(r"<[^>]+>", "", IMG_TOKEN_RE.sub("", html))
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:n]


def _img_url(key: str) -> str:
    return f"{IMG_BASE}/{key}"


def _expand_images(html: str) -> str:
    return IMG_TOKEN_RE.sub(lambda m: f'src="{_img_url(m.group(1))}"', html)


def _schema(obj: dict) -> str:
    """JSON-LD：转义 < 防止正文里的 </script> 提前闭合脚本块。"""
    return json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")


def _pages() -> list:
    return load_index().get("posts", [])


def _neighbors(pid: str) -> tuple:
    """(上一批, 下一篇)：按 index 顺序取相邻两篇。"""
    ps = _pages()
    for i, p in enumerate(ps):
        if p["id"] == pid:
            prev = ps[i - 1] if i > 0 else None
            nxt = ps[i + 1] if i + 1 < len(ps) else None
            return prev, nxt
    return None, None


# --------------------------------------------------------------------------
# 页面外壳
# --------------------------------------------------------------------------
CSS = """
:root{
  --paper:#fffdf8;--paper2:#f7f3ea;--ink:#2b2620;--ink-soft:#7a7266;
  --line:#e7e0d3;--accent:#8a2f1f;--accent-soft:#f6ebe6;--ok:#1f6f43;
  --shadow:0 10px 28px rgba(60,40,10,.08);
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',
  'Hiragino Sans GB','Microsoft YaHei',sans-serif;background:var(--paper);
  color:var(--ink);line-height:1.8;font-size:17px}
a{color:inherit}
.wrap{max-width:860px;margin:0 auto;padding:0 22px}
.top{background:var(--ink);color:#f5efe4}
.top .wrap{display:flex;align-items:center;gap:16px;padding-top:14px;padding-bottom:14px}
.brand{font-weight:700;letter-spacing:.5px;color:#fff;text-decoration:none}
.brand small{display:block;font-weight:400;font-size:12px;color:#cdc3b2;margin-top:2px}
.topnav{margin-left:auto;display:flex;gap:8px;flex-wrap:wrap}
.topnav a,.topnav button{background:none;border:1px solid #5a524a;color:#e9e2d6;
  border-radius:999px;padding:6px 14px;cursor:pointer;font-size:14px;text-decoration:none}
.topnav a:hover,.topnav button:hover{border-color:#fff;color:#fff}
.topnav .on{background:#fff;color:var(--ink);border-color:#fff;font-weight:600}
.hero{background:linear-gradient(180deg,#fffdf8,#fbf6ec);border-bottom:1px solid var(--line)}
.hero .wrap{padding-top:40px;padding-bottom:34px}
.hero h1{margin:0 0 8px;font-size:30px;line-height:1.3}
.hero p{margin:0;color:var(--ink-soft)}
.hero .stat{margin-top:14px;display:flex;flex-wrap:wrap;gap:10px}
.hero .stat span{background:var(--paper2);border:1px solid var(--line);
  border-radius:999px;font-size:13px;color:var(--ink-soft);padding:5px 12px}
.hero .stat a{text-decoration:none}
section.sect{margin:34px 0}
h2.sec-h{font-size:21px;margin:0 0 18px;padding-left:12px;border-left:4px solid var(--accent)}
/* ---- 面包屑 ---- */
.crumb{font-size:13px;color:var(--ink-soft);padding-top:18px}
.crumb a{color:var(--ink-soft);text-decoration:none}
.crumb a:hover{color:var(--accent)}
/* ---- 推荐 ---- */
.promos{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.card{background:#fff;border:1px solid var(--line);border-radius:16px;
  padding:22px;box-shadow:var(--shadow)}
.card .tag{display:inline-block;font-size:12px;background:var(--accent-soft);
  color:var(--accent);border-radius:999px;padding:3px 10px;margin-bottom:10px}
.card h3{margin:0 0 8px;font-size:19px}
/* 卡片名是站内链接（通往 /promo 落地页），去掉下划线、给个明确的 hover 反馈 */
.card h3 a{text-decoration:none;color:inherit}
.card h3 a:hover{color:var(--accent)}
.card p{margin:0 0 14px;color:var(--ink-soft);font-size:15px}
.cta{display:inline-block;background:var(--accent);color:#fff;text-decoration:none;
  border-radius:10px;padding:10px 18px;font-size:15px;font-weight:600}
.cta:hover{opacity:.9}
.pnote{margin-top:18px;background:var(--paper2);border:1px solid var(--line);
  border-left:4px solid var(--accent);padding:12px 16px;border-radius:10px;
  font-size:14px;color:var(--ink-soft)}
/* ---- 列表 ---- */
.filters{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 16px}
.filters .f{background:var(--paper2);border:1px solid var(--line);border-radius:999px;
  padding:5px 14px;font-size:14px;cursor:pointer;color:var(--ink-soft);
  text-decoration:none;display:inline-block}
.filters .f.on{background:var(--ink);color:#fff;border-color:var(--ink)}
.filters .search{margin-left:auto;border:1px solid var(--line);border-radius:999px;
  padding:6px 14px;font-size:14px;background:#fff;min-width:200px}
.post{display:block;text-decoration:none;border-bottom:1px solid var(--line);
  padding:16px 2px}
.post:hover .pt{color:var(--accent)}
.post .pti{display:flex;align-items:baseline;gap:10px}
.post .pt{font-size:17px;font-weight:600;line-height:1.5}
.post .meta{font-size:13px;color:var(--ink-soft);margin-top:5px}
.badge{font-size:11px;background:var(--accent-soft);color:var(--accent);
  border-radius:6px;padding:1px 6px;flex:0 0 auto}
.more{display:block;margin:22px auto 0;background:var(--paper2);
  border:1px solid var(--line);border-radius:999px;padding:9px 22px;
  cursor:pointer;font-size:15px;color:var(--ink)}
.more:hover{border-color:var(--accent);color:var(--accent)}
.empty{color:var(--ink-soft);text-align:center;padding:40px 0}
/* ---- 转化条 ---- */
.goto{display:block;margin:44px 0 0;background:var(--ink);color:#f5efe4;
  border-radius:16px;padding:22px 24px;text-decoration:none}
.goto b{display:block;font-size:18px;margin-bottom:6px;color:#fff}
.goto span{font-size:14px;color:#cdc3b2}
/* ---- 阅读页 ---- */
.art{padding-top:8px;padding-bottom:60px}
.art .back{display:inline-block;color:var(--ink-soft);text-decoration:none;
  font-size:14px;margin-bottom:18px}
.art .back:hover{color:var(--accent)}
.art h1{font-size:27px;line-height:1.45;margin:0 0 12px}
.art .ameta{color:var(--ink-soft);font-size:14px;margin-bottom:28px;
  border-bottom:1px solid var(--line);padding-bottom:20px}
.art .ameta a{color:var(--accent);text-decoration:none}
.art-body{max-width:760px}
.art-body p{margin:0 0 18px;text-align:justify}
.art-body a{color:var(--accent)}
.art-body img{max-width:100%;height:auto;border-radius:10px;display:block}
.art-body figure{margin:22px 0}
/* 图片批注（图片的说明文字），来自源 docx 里居中的图注段 */
.art-body figcaption{margin-top:9px;text-align:center;font-size:13.5px;
  line-height:1.7;color:var(--ink-soft)}
/* Word「引用」样式 */
.art-body blockquote{margin:20px 0;padding:14px 20px;background:var(--accent-soft);
  border-left:3px solid var(--accent);border-radius:0 12px 12px 0;
  color:#5c5348;font-size:16px}
.art-body blockquote a{color:var(--accent)}
/* 列表与三级标题（源 docx 的 List Bullet / List Number / heading 3） */
.art-body ul,.art-body ol{margin:0 0 18px;padding-left:26px}
.art-body ul{list-style:disc}
.art-body ol{list-style:decimal}
.art-body li{margin:0 0 8px}
.art-body h3{font-size:19px;line-height:1.5;margin:28px 0 12px;
  padding-left:10px;border-left:3px solid var(--line)}
.pager{display:flex;gap:12px;margin-top:46px;border-top:1px solid var(--line);
  padding-top:22px;font-size:15px}
.pager a{flex:1;text-decoration:none;color:var(--ink-soft);line-height:1.6}
.pager a:hover{color:var(--accent)}
.pager a b{display:block;font-size:13px;color:var(--ink-soft);font-weight:400}
.pager a.nx{text-align:right}
footer{border-top:1px solid var(--line);margin-top:50px;padding:26px 0;
  color:var(--ink-soft);font-size:13px;text-align:center}
footer a{color:var(--ink-soft)}
@media(max-width:640px){
  body{font-size:16px}
  .hero h1{font-size:24px}
  .promos{grid-template-columns:1fr}
  .filters .search{min-width:100%;margin-top:6px}
  .pager{flex-direction:column}
  .pager a.nx{text-align:left}
}
"""

HEAD = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<meta name="description" content="{desc}">
<meta name="robots" content="index, follow, max-image-preview:large">
<link rel="canonical" href="{canonical}">
<meta property="og:type" content="{ogtype}">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{canonical}">
<meta property="og:site_name" content="{site_name}">
<meta property="og:image" content="{ogimage}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{ogimage}">
<link rel="alternate" type="application/rss+xml" title="{site_name}" href="/blog/feed.xml">
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<script type="application/ld+json">{schema}</script>
<style>{css}</style>
</head><body>
"""

FOOT = "</body></html>"


def _topbar(on: str) -> str:
    def cls(k: str) -> str:
        return " class=\"on\"" if on == k else ""
    return (
        '<div class="top"><div class="wrap">'
        f'<a class="brand" href="/blog">山长文集<small>公益博客 · 免费阅读</small></a>'
        '<div class="topnav">'
        f'<a href="/blog" data-nav="home"{cls("home")}>博文</a>'
        f'<a href="/blog#s-reco" data-nav="reco"{cls("reco")}>推荐</a>'
        f'<a href="{MAIN_SITE_URL}">Anki 小工坊 →</a>'
        "</div></div></div>"
    )


def _footer() -> str:
    years = sorted({p["year"] for p in _pages()}, reverse=True)
    ylinks = " · ".join(f'<a href="/blog/year/{y}">{y} 年</a>' for y in years)
    return (f'<footer><div class="wrap">{ylinks}<br>'
            f'本站为<a href="{MAIN_SITE_URL}">Anki 小工坊</a>运营的公益文集；'
            '文章版权归原作者所有，均附知乎原文出处。</div></footer>')


def _shell(*, title: str, desc: str, canonical: str, body: str, on: str,
           schema: dict, ogtype: str = "website", ogimage: str = OG_IMAGE) -> str:
    head = HEAD.format(
        title=_esc(title), desc=_esc(desc), canonical=_esc(canonical),
        ogtype=ogtype, ogimage=_esc(ogimage), site_name="山长文集 · 公益博客",
        schema=_schema(schema), css=CSS,
    )
    return head + _topbar(on) + body + _footer() + FOOT


def _crumb_html(parts: list) -> str:
    """parts = [(文字, href|None), ...]"""
    bits = []
    for text, href in parts:
        bits.append(f'<a href="{_esc(href)}">{_esc(text)}</a>' if href
                    else f"<span>{_esc(text)}</span>")
    return '<nav class="crumb wrap">' + " / ".join(bits) + "</nav>"


# --------------------------------------------------------------------------
# 首页（博文 + 推荐）
# --------------------------------------------------------------------------
def _post_rows(posts: list) -> str:
    return "".join(
        f'<a class="post" href="/blog/post/{p["id"]}">'
        f'<div class="pti"><span class="pt">{_esc(p["title"])}</span>'
        f'<span class="badge">{_esc(p["type"])}</span></div>'
        f'<div class="meta">{_esc(p["date"])} · {p.get("chars", 0)} 字'
        + (f' · {p["imgs"]} 图' if p.get("imgs") else "")
        + "</div></a>"
        for p in posts
    )


def _promos_html() -> str:
    from app.promo_pages import promo_path_for  # 局部导入，避免与 promos 形成加载顺序耦合
    return "".join(
        f'<div class="card">'
        f'<span class="tag">{_esc(p["tag"])}</span>'
        # 卡片名是**站内链接**（follow）：读者点进来看清「适合谁、什么情况下不必用」
        # 再决定，转化比直跳联盟更实在；落地页也因此拿到内链，利于收录。
        f'<h3><a href="{_esc(promo_path_for(p.get("slug", "")))}">{_esc(p["name"])}</a></h3>'
        f'<p>{_esc(p["desc"])}</p>'
        # 🔴 联盟链接：nofollow + sponsored，不把权重漏出去
        f'<a class="cta" href="{_esc(p["url"])}" target="_blank" '
        f'rel="noopener nofollow sponsored">{_esc(p["cta"])} →</a>'
        f"</div>"
        for p in active_promos()
    )


def homepage() -> str:
    posts = _pages()
    years = sorted({int(p["year"]) for p in posts}, reverse=True)

    # 年份胶囊直接是链接（服务端渲染的归档页），JS 只负责原地筛选
    year_html = "".join(
        f'<a class="f" href="/blog/year/{y}" data-year="{y}">{y}</a>' for y in years
    )
    type_html = "".join(
        f'<button class="f" data-type="{t}">{t}</button>'
        for t in ("全部", "文章", "回答", "想法")
    )

    first, last = (posts[0]["year"], posts[-1]["year"]) if posts else ("-", "-")
    body = f"""
<div class="hero"><div class="wrap">
  <h1>山长文集</h1>
  <p>{_esc(BLOG_SUB)}</p>
  <div class="stat">
    <span>收录 {len(posts)} 篇（{first}–{last}）</span>
    <span>文章 / 回答 / 想法</span>
    <span>公益整理 · 免费阅读</span>
    <span><a href="/blog/feed.xml">RSS 订阅</a></span>
  </div>
</div></div>

<div class="wrap">
  <section class="sect" id="s-reco">
    <h2 class="sec-h">推荐 · 支持公益博客</h2>
    <div class="promos promo-slot">{_promos_html()}</div>
    <div class="pnote promo-slot" id="promo-note">{_esc(promo_note())}</div>
  </section>

  <section class="sect" id="s-home">
    <h2 class="sec-h">博文 · 全部文章</h2>
    <div class="filters">
      <a class="f on" href="/blog" data-year="全部">全部</a>{year_html}
      {type_html}
      <input class="search" id="q" type="search" placeholder="搜索标题…">
    </div>
    <div id="artlist">{_post_rows(posts[:40])}</div>
    <button class="more" id="more" style="display:{'' if len(posts) > 40 else 'none'}">加载更多</button>
  </section>

  <a class="goto" href="{MAIN_SITE_URL}">
    <b>把这些内容做成 Anki 卡片 →</b>
    <span>AI 小工坊：粘一段文字或传一份 Word，自动生成可导入 Anki 的 .apkg 卡包。</span>
  </a>
</div>
"""
    schema = {
        "@context": "https://schema.org",
        "@type": "Blog",
        "name": BLOG_TITLE,
        "description": BLOG_SUB,
        "url": BLOG_URL,
        "inLanguage": "zh-CN",
        "blogPost": [
            {"@type": "BlogPosting", "headline": p["title"],
             "datePublished": p["date"], "url": f"{BLOG_URL}/post/{p['id']}"}
            for p in posts[:20]
        ],
    }
    return _shell(title=BLOG_TITLE, desc=BLOG_SUB, canonical=BLOG_URL,
                  body=body, on="home", schema=schema)


# --------------------------------------------------------------------------
# 年份归档（给爬虫一条到每篇的路；也是天然的 SEO 落地页）
# --------------------------------------------------------------------------
def year_page(year: int) -> str | None:
    ps = [p for p in _pages() if int(p["year"]) == year]
    if not ps:
        return None
    kinds = sorted({p["type"] for p in ps})
    title = f"{year} 年山长文集（{len(ps)} 篇）· 公益博客"
    desc = (f"清一山长 {year} 年知乎原创合集，共 {len(ps)} 篇"
            f"（{'/'.join(kinds)}），公益整理、免费阅读。")
    body = (
        _crumb_html([("山长文集", "/blog"), (f"{year} 年", None)])
        + '<div class="wrap">'
        f'<section class="sect"><h1 style="font-size:26px;margin:0 0 6px">{year} 年</h1>'
        f'<p style="color:var(--ink-soft);margin:0 0 18px">{_esc(desc)}</p>'
        f'<div id="artlist">{_post_rows(ps)}</div></section>'
        f'</div>'
    )
    schema = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": desc,
        "url": f"{BLOG_URL}/year/{year}",
        "inLanguage": "zh-CN",
        "isPartOf": {"@type": "Blog", "name": BLOG_TITLE, "url": BLOG_URL},
    }
    return _shell(title=title, desc=desc, canonical=f"{BLOG_URL}/year/{year}",
                  body=body, on="home", schema=schema)


# --------------------------------------------------------------------------
# 单篇阅读页
# --------------------------------------------------------------------------
def article_page(pid: str) -> str | None:
    post = get_post(pid)
    if not post:
        return None
    meta = post["meta"]
    body_html = _expand_images(post["html"])
    title = meta["title"]
    canonical = f"{BLOG_URL}/post/{pid}"
    desc = _excerpt(body_html) or f"{meta.get('type','')} · {meta.get('date','')}"

    src = ""
    if meta.get("url"):
        src = (f' · <a href="{_esc(meta["url"])}" target="_blank" '
               f'rel="noopener nofollow">知乎原文</a>')

    prev, nxt = _neighbors(pid)
    pager = ""
    if prev or nxt:
        left = (f'<a href="/blog/post/{prev["id"]}"><b>← 上一篇</b>'
                f'{_esc(prev["title"][:40])}</a>' if prev else "<span></span>")
        right = (f'<a class="nx" href="/blog/post/{nxt["id"]}"><b>下一篇 →</b>'
                 f'{_esc(nxt["title"][:40])}</a>' if nxt else "<span></span>")
        pager = f'<div class="pager">{left}{right}</div>'

    body = (
        _crumb_html([("山长文集", "/blog"), (f'{meta["year"]} 年', f'/blog/year/{meta["year"]}'),
                     (title[:24] + ("…" if len(title) > 24 else ""), None)])
        + '<div class="wrap art">'
        f'<a class="back" href="/blog">← 返回全部博文</a>'
        f'<h1>{_esc(title)}</h1>'
        f'<div class="ameta">{_esc(meta.get("type", ""))} · '
        f'{_esc(meta.get("date", ""))} · 约 {int(meta.get("chars", 0) or 0)} 字{src}</div>'
        f'<article class="art-body">{body_html}</article>'
        f'{pager}'
        f'<a class="goto" href="{MAIN_SITE_URL}">'
        '<b>把这篇内容做成 Anki 卡片 →</b>'
        '<span>AI 小工坊：粘一段文字或传一份 Word，自动生成可导入 Anki 的 .apkg 卡包。</span>'
        "</a></div>"
    )
    schema = {
        "@context": "https://schema.org",
        "@type": "BlogPosting",
        "headline": title,
        "description": desc,
        "datePublished": meta.get("date") or f"{meta['year']}-01-01",
        "inLanguage": "zh-CN",
        "author": {"@type": "Person", "name": "清一山长"},
        "publisher": {"@type": "Organization", "name": "Anki 小工坊",
                      "url": SITE_BASE},
        "mainEntityOfPage": {"@type": "WebPage", "@id": canonical},
        "isPartOf": {"@type": "Blog", "name": BLOG_TITLE, "url": BLOG_URL},
    }
    if meta.get("url"):
        schema["isBasedOn"] = meta["url"]

    schema = {
        "@context": "https://schema.org",
        "@graph": [
            schema,
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "山长文集",
                     "item": BLOG_URL},
                    {"@type": "ListItem", "position": 2, "name": f'{meta["year"]} 年',
                     "item": f"{BLOG_URL}/year/{meta['year']}"},
                    {"@type": "ListItem", "position": 3, "name": title,
                     "item": canonical},
                ],
            },
        ],
    }
    return _shell(title=f"{title} · 山长文集", desc=desc, canonical=canonical,
                  body=body, on="home", schema=schema, ogtype="article")


# --------------------------------------------------------------------------
# RSS
# --------------------------------------------------------------------------
def feed_xml(limit: int = 60) -> str:
    ps = list(reversed(_pages()))[:limit]
    items = []
    for p in ps:
        link = f"{BLOG_URL}/post/{p['id']}"
        items.append(
            "<item>"
            f"<title>{_esc(p['title'])}</title>"
            f"<link>{link}</link>"
            f"<guid isPermaLink=\"true\">{link}</guid>"
            f"<pubDate>{_esc(p['date'])}</pubDate>"
            f"<description>{_esc(p['type'])} · {p.get('chars', 0)} 字</description>"
            "</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>'
        f"<title>{_esc(BLOG_TITLE)}</title>"
        f"<link>{BLOG_URL}</link>"
        f"<description>{_esc(BLOG_SUB)}</description>"
        "<language>zh-CN</language>"
        + "".join(items) +
        "</channel></rss>\n"
    )


# --------------------------------------------------------------------------
# 内联 JS（列表筛选 / 搜索 / 加载更多 / VIP 去广告）
# --------------------------------------------------------------------------
INDEX_JS = """
<script>
(function(){
  /* ---------- 已登录会员：隐藏推广位 ----------
     博客与工具站同域，登录态存在 localStorage.ankicraft_token。
     这里只是「对已付费的人别再显示广告」，不是安全边界，前端隐藏足够。 */
  function hideAds(){
    [].slice.call(document.querySelectorAll('.promo-slot')).forEach(function(el){
      el.parentNode && el.parentNode.removeChild(el);
    });
  }
  try{
    var tk=localStorage.getItem('ankicraft_token');
    if(tk){
      fetch('/api/me',{headers:{'X-Auth-Token':tk}})
        .then(function(r){return r.ok?r.json():null;})
        .then(function(d){ if(d&&d.vip_active){ hideAds(); } })
        .catch(function(){});
    }
  }catch(e){}

  /* ---------- 列表筛选 / 搜索 ---------- */
  var q=document.getElementById('q');
  var list=document.getElementById('artlist');
  var more=document.getElementById('more');
  if(!list) return;
  var state={year:'全部',type:'全部',kw:'',n:40};
  var POSTS=[];
  var loaded=false;

  var yearBtns=[].slice.call(document.querySelectorAll('[data-year]'));
  var typeBtns=[].slice.call(document.querySelectorAll('[data-type]'));
  yearBtns.forEach(function(b){b.addEventListener('click',function(ev){
    ev.preventDefault();
    state.year=b.textContent; yearBtns.forEach(function(x){x.classList.toggle('on',x===b);});
    render(true);
  });});
  typeBtns.forEach(function(b){b.addEventListener('click',function(){
    state.type=b.textContent; typeBtns.forEach(function(x){x.classList.toggle('on',x===b);});
    render(true);
  });});
  if(q) q.addEventListener('input',function(){state.kw=q.value.trim();render(true);});
  if(more) more.addEventListener('click',function(){render(false);});

  function matches(p){
    if(state.year!=='全部' && String(p.year)!==state.year) return false;
    if(state.type!=='全部' && p.type!==state.type) return false;
    if(state.kw && p.title.toLowerCase().indexOf(state.kw.toLowerCase())<0) return false;
    return true;
  }
  function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
  function render(reset){
    if(!loaded) return;
    if(reset) state.n=40;
    var pool=POSTS.filter(matches);
    var shown=pool.slice(0,state.n);
    if(!shown.length){list.innerHTML='<div class="empty">暂无相关文章。</div>';}
    else{
      list.innerHTML=shown.map(function(p){
        var meta=p.date+' · '+p.chars+' 字'+(p.imgs?(' · '+p.imgs+' 图'):'');
        return '<a class="post" href="/blog/post/'+p.id+'">'
          +'<div class="pti"><span class="pt">'+esc(p.title)+'</span>'
          +'<span class="badge">'+esc(p.type)+'</span></div>'
          +'<div class="meta">'+esc(meta)+'</div></a>';
      }).join('');
    }
    if(more) more.style.display=pool.length>state.n?'':'none';
  }
  fetch('/blog/api/posts').then(function(r){return r.json();}).then(function(data){
    POSTS=data||[]; loaded=true; render(true);
  }).catch(function(){});
})();
</script>
"""


def homepage_full() -> str:
    page = homepage()
    return page.replace("</body></html>", INDEX_JS.rstrip() + "\n</body></html>")


def api_posts() -> str:
    return posts_json()
