"""把 Notion 页面抓取成「干净 HTML + 本地资产」，落盘到 docs_mirror/。

用法（token 走环境变量，**不要写进 .env**）：
    NOTION_TOKEN=ntn_xxx .venv/bin/python scripts/notion_export.py \
        --out docs_mirror --roots <page_id> [<page_id> ...]

🔴 NOTION_TOKEN 绝不能放进 .env：
    docker-compose 用 `env_file: .env` 把每个键都注进 web 容器环境，
    等于把「能读你整个 Notion」的长期凭据塞进一台对外服务器里。
    导出是**一次性、本地完成**的动作，用完即弃；真要续期就去 Notion 后台
    看一眼 Connections 列表，把不再使用的 integration 断掉。

产出：
    docs_mirror/index.json                  所有文档的清单（后端据此渲染导航）
    docs_mirror/<slug>/meta.json            标题 / 源 id / 导出时间 / 目录
    docs_mirror/<slug>/content.html         正文 HTML
    docs_mirror/assets/<slug>/<n>.<ext>     图片等二进制资产

🔴 三条不能改的设计：

1. **图片必须落盘本地重托管。**
   Notion API 返回的图片 URL 是带签名的临时地址（AWS Signed URL），
   通常几小时就过期。直接把 URL 写进镜像页面，第二天就是一片碎图。

2. **正文里的资源路径必须是相对路径。**
   访问入口 `/docs/<随机串>` 是保密的；如果导出的文件里写死了这个串，
   等于把「密钥」烘进了静态文件，任何同步/备份/审查都会泄漏它。
   相对路径 `assets/<slug>/x.png` 由浏览器自己按当前 URL 解析，
   存在 defaultdict 里的正文因此完全不含密钥。

3. **子页面用 marker 先占位、导出完成后再回填链接。**
   导出顺序决定 slug 生成顺序，抓 A 的时候还不知道后面会不会抓到它指向的页面，
   所以先写 `<a data-target-page="...">`，全部导出完统一改写成真实相对链接；
   指向没导出的页面则显示成「原站已下线」而不是假的可点链接。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
# Notion 限流约 3 req/s（实测 burst 也会被 429），命中的状态码退避重试
RETRY_CODES = (429, 500, 502, 503, 504)


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _slugify(title: str, fallback="doc") -> str:
    """中文标题做不出有意义的 slug，退化成 md5 短串，保证 URL 是 ASCII 且稳定。"""
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", title.strip().lower()).strip("-")
    if len(s.encode("utf-8")) <= 3:          # 纯中文/中文为主会被洗成极短串
        return f"{fallback}-{hashlib.md5(title.encode('utf-8')).hexdigest()[:8]}"
    return s[:60]


# --------------------------------------------------------------------------
# 传输层
# --------------------------------------------------------------------------
class Notion:
    def __init__(self, token: str):
        if not token:
            print("❌ 缺 NOTION_TOKEN（环境变量里的 Notion Integration token）")
            sys.exit(1)
        self.token = token
        self.req_count = 0

    def _request(self, method: str, url: str, body=None, timeout=45):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Notion-Version", NOTION_VERSION)
        req.add_header("User-Agent", "lanche-mirror-exporter/1.0")
        if data:
            req.add_header("Content-Type", "application/json")
        self.req_count += 1
        last = None
        for attempt in range(6):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as e:
                last = e
                if e.code in RETRY_CODES and attempt < 5:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        raise last

    def page(self, page_id: str) -> dict:
        return self._request("GET", f"{API}/pages/{page_id}")

    def blocks(self, block_id: str, page_size=100) -> list:
        out, cursor = [], None
        while True:
            path = f"{API}/blocks/{block_id}/children?page_size={page_size}"
            if cursor:
                path += "&start_cursor=" + cursor
            d = self._request("GET", path)
            out.extend(d.get("results", []))
            if not d.get("has_more"):
                break
            cursor = d.get("next_cursor")
        return out


def raw_get(url: str, timeout=90) -> bytes:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# --------------------------------------------------------------------------
# 富文本 → 内联 HTML
# --------------------------------------------------------------------------
def rich_text_to_html(rts: list) -> str:
    """Notion rich_text 数组 → 内联 HTML。

    同一段话会被切成多个 span（比如只有中间两个字加粗），
    所以必须逐 span 渲染再拼接；直接 join(plain_text) 会把格式全丢。
    """
    parts = []
    for t in rts or []:
        txt = _esc(t.get("plain_text", ""))
        if not txt:
            continue
        ann = t.get("annotations") or {}
        href = (t.get("href") or "").strip()

        # 顺序即优先级（嵌套由内到外）：code 最内层，链接最外层
        if ann.get("code"):
            txt = f"<code>{txt}</code>"
        if ann.get("bold"):
            txt = f"<strong>{txt}</strong>"
        if ann.get("italic"):
            txt = f"<em>{txt}</em>"
        if ann.get("strikethrough"):
            txt = f"<del>{txt}</del>"
        if ann.get("underline"):
            txt = f"<u>{txt}</u>"
        color = ann.get("color", "default")
        if color and color != "default":
            txt = f'<span class="nc-{color}">{txt}</span>'
        if href:
            # 外链统一新窗口 + noopener，别把 window.opener 送给第三方站
            txt = f'<a href="{_esc(href)}" target="_blank" rel="noopener noreferrer">{txt}</a>'
        parts.append(txt)
    return "".join(parts)


# --------------------------------------------------------------------------
# block → HTML
# --------------------------------------------------------------------------
class Ctx:
    """一次导出任务的共享状态。"""

    def __init__(self, api: Notion, slug: str, assets_root: Path):
        self.api = api
        self.slug = slug
        self.page_title = ""
        self.assets_dir = assets_root / slug
        self.url_dir = f"assets/{slug}"       # 相对写入正文，见文件头第 2 条
        self.downloaded: dict[str, str] = {}
        self.missing: list[str] = []
        self.child_pages: list[dict] = []
        self.toc: list[dict] = []
        self.n_seen: int = 0

    def save_asset(self, url: str, hint="bin") -> str:
        if url in self.downloaded:
            return self.downloaded[url]
        clean = url.split("?")[0]
        ext = os.path.splitext(urllib.parse.urlparse(clean).path)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp",
                       ".ico", ".pdf", ".mp4", ".mp3", ".docx", ".zip", ".mov"):
            ext = "." + hint
        self.n_seen += 1
        name = f"{self.n_seen:03d}{ext}"
        try:
            data = raw_get(url)
            self.assets_dir.mkdir(parents=True, exist_ok=True)
            (self.assets_dir / name).write_bytes(data)
            local = f"{self.url_dir}/{name}"
            self.downloaded[url] = local
            return local
        except Exception as e:
            self.missing.append(f"{url} :: {e}")
            return ""


def _src(body: dict) -> str:
    """Notion file 对象的 URL 可能在 file.url 或 external.url。"""
    if body.get("type") == "external" and body.get("external"):
        return body["external"].get("url", "")
    if body.get("file"):
        return body["file"].get("url", "")
    return body.get("url", "")


def render_block(b: dict, ctx: Ctx) -> str:
    t = b.get("type", "")
    body = b.get(t) or {}
    rt = lambda: rich_text_to_html(body.get("rich_text", []))  # noqa: E731

    if t == "paragraph":
        inner = rt()
        return '<p class="spacer"></p>' if not inner.strip() else f"<p>{inner}</p>"

    if t in ("heading_1", "heading_2", "heading_3"):
        lvl = int(t[-1])
        txt = rt()
        plain = re.sub(r"<[^>]+>", "", txt)
        anchor = "s" + hashlib.md5(plain.encode()).hexdigest()[:8]
        if lvl <= 2:
            ctx.toc.append({"level": lvl, "text": plain, "anchor": anchor})
        return f'<h{lvl} id="{anchor}">{txt}</h{lvl}>'

    if t == "quote":
        return f"<blockquote>{rt()}</blockquote>"

    if t == "callout":
        icon = (body.get("icon") or {}).get("emoji", "")
        kids = _children(b, ctx)
        return (f'<div class="callout"><span class="co-icon">{icon}</span>'
                f'<div class="co-body">{rt()}{kids}</div></div>')

    if t == "code":
        lang = _esc(body.get("language", "text"))
        return (f'<pre class="code" data-lang="{lang}">'
                f"<code>{_esc(rt())}</code></pre>")

    if t == "toggle":
        return (f'<details class="toggle"><summary>{rt()}</summary>'
                f'<div class="tg-body">{_children(b, ctx)}</div></details>')

    if t == "column_list":
        cols = ctx.api.blocks(b["id"])
        inner = "".join(f'<div class="col">{_children(c, ctx)}</div>' for c in cols)
        return f'<div class="cols">{inner}</div>'

    if t == "table":
        rows = ctx.api.blocks(b["id"])
        trs = []
        for ri, r in enumerate(rows):
            cells = (r.get("table_row") or {}).get("cells", [])
            tag = "th" if (ri == 0 and body.get("has_column_header")) else "td"
            trs.append("<tr>" + "".join(
                f"<{tag}>{rich_text_to_html([c])}</{tag}>" for c in cells) + "</tr>")
        return '<div class="table-wrap"><table>' + "".join(trs) + "</table></div>"

    if t == "image":
        src = _src(body)
        local = ctx.save_asset(src, "png") if src else ""
        if not local:
            return '<p class="broken-asset">[图片拉取失败]</p>'
        cap = rich_text_to_html(body.get("caption", []))
        alt = _esc(re.sub(r"<[^>]+>", "", cap) or "")
        fig = f"<figcaption>{cap}</figcaption>" if cap else ""
        return f'<figure><img src="{local}" alt="{alt}" loading="lazy">{fig}</figure>'

    if t == "video":
        local = ctx.save_asset(_src(body), "mp4") if _src(body) else ""
        return (f'<figure><video src="{local}" controls playsinline></video></figure>'
                if local else "")

    if t == "file":
        src = _src(body)
        local = ctx.save_asset(src, "bin") if src else ""
        name = _esc(body.get("name") or "附件")
        return f'<p class="filelink"><a href="{local}" download>{name}</a></p>' if local else ""

    if t == "pdf":
        local = ctx.save_asset(_src(body), "pdf") if _src(body) else ""
        return f'<p class="filelink"><a href="{local}" target="_blank">PDF 附件</a></p>' if local else ""

    if t == "divider":
        return "<hr>"

    if t == "Bookmark" or t == "bookmark":
        u = _esc(body.get("url", ""))
        cap = rich_text_to_html(body.get("caption", [])) or u
        return (f'<p class="bookmark"><a href="{u}" target="_blank" '
                f'rel="noopener noreferrer">{cap}</a></p>')

    if t == "embed":
        u = _esc(body.get("url", ""))
        return (f'<div class="embed"><a href="{u}" target="_blank" '
                f'rel="noopener noreferrer">嵌入内容：{u}</a></div>')

    if t == "child_page":
        title = body.get("title") or "未命名"
        slug = _slugify(title)
        ctx.child_pages.append({"id": b["id"], "title": title, "slug": slug})
        # 先占位，导出全部文档后再回填真实链接（可能这条后续会被真正导出）
        return (f'<p class="childpage" data-page-slug="{_esc(slug)}">'
                f'<a href="#">📄 {_esc(title)}</a></p>')

    if t == "link_to_page":
        tgt = body.get("page_id") or body.get("database_id") or ""
        return f'<p class="linktopage" data-page-id="{_esc(tgt)}"><span>🔗 页面链接</span></p>'

    if t == "table_of_contents":
        return '<div class="tocslot"></div>'

    if t == "child_database":
        return '<p class="nosupport">[此处是一个 Notion 数据表，镜像站未搬运]</p>'

    if t in ("breadcrumb", "template_button", "synced_block"):
        return ""      # 站外才有意义，或会重复渲染

    if t == "unsupported":
        return '<p class="nosupport">[Notion 不支持导出此内容块]</p>'

    return f"<!-- 未处理块类型: {t} -->"


def _children(b: dict, ctx: Ctx) -> str:
    if not b.get("has_children"):
        return ""
    return blocks_to_html(b["id"], ctx)


def blocks_to_html(holder_id: str, ctx: Ctx) -> str:
    """渲染一个 block（或 page）的全部直接子节点。"""
    items, mode, buf = [], None, []

    def flush():
        nonlocal mode, buf
        if not mode:
            return
        cls = ' class="todolist"' if mode == "todo" else ""
        tag = "ol" if mode == "ol" else "ul"
        items.append(f"<{tag}{cls}>" + "".join(buf) + f"</{tag}>")
        mode, buf = None, []

    for b in ctx.api.blocks(holder_id):
        t = b.get("type", "")

        # 连续同类列表项合并进同一个 <ul>/<ol>，
        # 否则每段一个 <ul> 会让相邻项之间多出 margin，看起来像断开了。
        if t in ("bulleted_list_item", "numbered_list_item", "to_do"):
            want = {"bulleted_list_item": "ul",
                    "numbered_list_item": "ol", "to_do": "todo"}[t]
            if mode and mode != want:
                flush()
            mode = want
            body = b.get(t) or {}
            inner = rich_text_to_html(body.get("rich_text", []))
            if t == "to_do":
                done = " done" if body.get("checked") else ""
                inner = (f'<span class="tbox{done}" aria-hidden="true"></span>'
                         f"<span>{inner}</span>")
            buf.append(f"<li>{inner}{_children(b, ctx)}</li>")
            continue

        flush()
        items.append(render_block(b, ctx))

    flush()
    return "".join(items)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def fetch_title(api: Notion, page_id: str) -> str:
    d = api.page(page_id)
    for p in (d.get("properties") or {}).values():
        if p.get("type") == "title":
            return "".join(x.get("plain_text", "") for x in (p.get("title") or []))
    return "未命名"


def export_one(api: Notion, page_id: str, root: Path) -> dict:
    title = fetch_title(api, page_id)
    slug = _slugify(title)
    out = root / slug
    out.mkdir(parents=True, exist_ok=True)

    ctx = Ctx(api, slug, root / "assets")
    ctx.page_title = title
    html = blocks_to_html(page_id, ctx)

    (out / "content.html").write_text(html, encoding="utf-8")
    meta = {
        "id": page_id,
        "title": title,
        "slug": slug,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "toc": ctx.toc,
        "child_pages": ctx.child_pages,
        "asset_count": len(ctx.downloaded),
        "missing_assets": ctx.missing,
        "chars": len(re.sub(r"<[^>]+>", "", html)),
    }
    (out / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    flag = " ⚠️缺图" if ctx.missing else ""
    print(f"   ✅ {title[:34]:<36} {meta['chars']:>6} 字  "
          f"资产{len(ctx.downloaded)}{flag}")
    return meta


def relink(root: Path, index: list):
    """导出全部完成后，回填 child_page / link_to_page 的真实链接。

    🔴 为什么必须后置：抓 A 时还不知道队列后面会不会抓到它指向的页面，
    顺序决定了 slug 何时产生。现在映射表齐了，一次改完最省事也最可靠。
    """
    by_slug = {d["slug"]: d for d in index}
    by_id = {d["id"].replace("-", ""): d for d in index}

    for doc in index:
        p = root / doc["slug"] / "content.html"
        html = p.read_text(encoding="utf-8")

        # child_page：先按 slug 找，找不到再当外站处理
        def sub_cp(m):
            slug = m.group(1)
            tgt = by_slug.get(slug)
            if tgt:
                return (f'<p class="childpage"><a href="{slug}.html">'
                        f'📄 {_esc(tgt["title"])}</a></p>')
            return '<p class="nosupport">[指向的页面不在本次镜像范围内]</p>'

        html = re.sub(
            r'<p class="childpage" data-page-slug="([^"]*)">.*?</p>',
            sub_cp, html, flags=re.S)

        def sub_ltp(m):
            pid = m.group(1).replace("-", "")
            tgt = by_id.get(pid)
            if tgt:
                return (f'<p class="childpage"><a href="{tgt["slug"]}.html">'
                        f'📄 {_esc(tgt["title"])}</a></p>')
            return ('<p class="nosupport">[这是 Notion 内部页面链接，'
                    '镜像站不含该页面]</p>')

        html = re.sub(
            r'<p class="linktopage" data-page-id="([^"]*)">.*?</p>',
            sub_ltp, html, flags=re.S)

        p.write_text(html, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs_mirror")
    ap.add_argument("--roots", nargs="+", required=True)
    ap.add_argument("--max-depth", type=int, default=3)
    args = ap.parse_args()

    api = Notion(os.getenv("NOTION_TOKEN", "").strip())
    root = Path(args.out)
    (root / "assets").mkdir(parents=True, exist_ok=True)

    index, seen, queue = [], set(), [(p.replace("-", ""), 0) for p in args.roots]
    while queue:
        pid, depth = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        meta = export_one(api, pid, root)
        index.append(meta)
        if depth < args.max_depth:
            for c in meta["child_pages"]:
                cid = c["id"].replace("-", "")
                if cid not in seen:
                    queue.append((cid, depth + 1))

    relink(root, index)

    bundle = {"exported_at": datetime.now(timezone.utc).isoformat(), "docs": index}
    (root / "index.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")

    total = sum(d["chars"] for d in index)
    print(f"\n📦 导出 {len(index)} 篇 / 共 {total} 字 → {root}/"
          f"   （API 请求 {api.req_count} 次）")


if __name__ == "__main__":
    main()
