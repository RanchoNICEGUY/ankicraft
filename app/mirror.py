"""私有文稿镜像站：/docs/<随机串> 后面的密码门 + 阅读页。

这是**独立于主站的第二个站点**——不复用 Anki 品牌样式、不出现在导航里、
不被搜索引擎收录。它只做一件事：让拿着密码的人能顺畅读完一篇长文。

🔴 四条不能改的设计：

1. **入口路径 = /docs/<MIRROR_SLUG>，slug 是保密的。**
   它等价于一把满是齿的钥匙随机数补齐。所以导出的正文里**一律用相对路径**
   引用图片（见 scripts/notion_export.py 文件头），任何静态文件里都不出现
   这个 slug；拿不到 .env 就拼不出入口，也就拿不到全部内容。

2. **鉴权在服务端，不在前端 JS。**
   前端校验等于把答案写在卷子上——右键查看源码就能拿到密码。
   这里走「表单 POST → 服务端 compare_digest 比对 → 签发 HttpOnly 签名 Cookie」。

3. **所有响应强制 noindex。**
   密码保护挡得住人，挡不住搜索引擎。镜像站这种半公开内容只要漏一个入口
   被蜘蛛抓走就永久在线（快照删不掉）。所以 HTML head 里写 meta robots，
   **响应头再写一遍 X-Robots-Tag**——只写 meta 的话，图片/附件这类非 HTML
   响应根本轮不到 meta 生效。

4. **口令是弱密码，必须配失败节流。**
   密码由站主口述方便为主，几乎必然是可猜词。没有节流等于把 Impossible 的
   7e19 组合砍到几百次尝试。这里按 IP 做「10 分钟内错 8 次锁 15 分钟」。

环境变量（.env）：
    MIRROR_SLUG   入口随机串（16 位 hex 即可）
    MIRROR_PASS   访问口令
    MIRROR_TTL    可选，Cookie 有效期秒数，默认 7 天
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
MIRROR_DIR = Path(os.getenv("MIRROR_DIR", "") or (_ROOT / "docs_mirror"))
INDEX_FILE = MIRROR_DIR / "index.json"


# --------------------------------------------------------------------------
# 配置与开关
# --------------------------------------------------------------------------
def creds() -> tuple[str, str]:
    return (os.getenv("MIRROR_SLUG", "").strip(),
            os.getenv("MIRROR_PASS", "").strip())


def enabled() -> bool:
    slug, pwd = creds()
    return bool(slug) and bool(pwd)


def _ttl() -> int:
    try:
        return max(600, int(os.getenv("MIRROR_TTL", str(7 * 24 * 3600))))
    except ValueError:
        return 7 * 24 * 3600


# --------------------------------------------------------------------------
# 签名 Cookie
# --------------------------------------------------------------------------
def _sign_key() -> bytes:
    return hashlib.sha256(("lanche-mirror:" + creds()[1]).encode()).digest()


def issue_token() -> str:
    raw = f"{secrets.token_urlsafe(20)}.{int(time.time())}"
    sig = hmac.new(_sign_key(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def verify_token(token: str) -> bool:
    """校验签名 + 有效期。缺一不可：只看签名，旧 token 永不过期。"""
    if not token or token.count(".") != 2:
        return False
    rand, ts, sig = token.split(".")
    expect = hmac.new(_sign_key(), f"{rand}.{ts}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expect):
        return False
    try:
        return int(time.time()) - int(ts) <= _ttl()
    except ValueError:
        return False


# --------------------------------------------------------------------------
# 失败节流（见文件头第 4 条）
# --------------------------------------------------------------------------
_FAIL_WINDOW = 600      # 统计窗口 10 分钟
_FAIL_MAX = 8
_LOCK_TIME = 900        # 锁定 15 分钟
_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()


def _prune(now: float, hits: list[float]) -> list[float]:
    return [t for t in hits if now - t < _FAIL_WINDOW]


def is_locked(ip: str) -> bool:
    with _fails_lock:
        hits = _prune(time.time(), _fails.get(ip, []))
        return len(hits) >= _FAIL_MAX


def lock_left(ip: str) -> int:
    """还剩多少秒解锁。"""
    with _fails_lock:
        hits = _prune(time.time(), _fails.get(ip, []))
        if len(hits) < _FAIL_MAX:
            return 0
        return max(0, int(_LOCK_TIME - (time.time() - hits[-1])))


def note_fail(ip: str) -> None:
    with _fails_lock:
        hits = _prune(time.time(), _fails.get(ip, []))
        hits.append(time.time())
        _fails[ip] = hits


def note_ok(ip: str) -> None:
    with _fails_lock:
        _fails.pop(ip, None)


def check_password(candidate: str) -> bool:
    """常数时间比对，防时序侧信道。"""
    return hmac.compare_digest((candidate or "").strip(), creds()[1])


# --------------------------------------------------------------------------
# 文稿索引（带 mtime 缓存，省掉每次请求都读盘）
# --------------------------------------------------------------------------
_cache = {"stamp": 0.0, "data": None}


def load_index() -> dict:
    try:
        stamp = INDEX_FILE.stat().st_mtime
    except OSError:
        return {"docs": []}
    if _cache["data"] is not None and _cache["stamp"] == stamp:
        return _cache["data"]
    try:
        data = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {"docs": []}
    _cache["stamp"], _cache["data"] = stamp, data
    return data


def find_doc(slug: str) -> dict | None:
    for d in load_index().get("docs", []):
        if d["slug"] == slug:
            return d
    return None


def read_content(slug: str) -> str:
    p = MIRROR_DIR / slug / "content.html"
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return '<p class="nosupport">正文读取失败，请稍后再试。</p>'


# --------------------------------------------------------------------------
# 页面渲染
# --------------------------------------------------------------------------
# CSS 用普通字符串（不是 f-string）：里面全是 {}，
# 一旦写成 f-string 就得把每个花括号翻倍，可读性归零。
CSS = """
:root{
  --bg:#f7f4ee; --paper:#fffdf9; --ink:#26221e; --ink-soft:#5d554c;
  --line:#e4ddd1; --accent:#9a3b2b; --accent-soft:#f0e3dd;
  --shadow:0 1px 2px rgba(60,45,30,.05),0 8px 28px rgba(60,45,30,.06);
}
[data-theme="dark"]{
  --bg:#161513; --paper:#1d1c1a; --ink:#e8e3da; --ink-soft:#a09a90;
  --line:#302d29; --accent:#e0856f; --accent-soft:#33231f;
  --shadow:0 1px 2px rgba(0,0,0,.3),0 8px 28px rgba(0,0,0,.35);
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0; background:var(--bg); color:var(--ink);
  font-family:"Songti SC","Noto Serif CJK SC",Georgia,"Times New Roman",serif;
  font-size:17px; line-height:1.9; letter-spacing:.01em;
  transition:background .25s,color .25s;
}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1120px;margin:0 auto;padding:0 24px}
.top{
  position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 88%,transparent);
  backdrop-filter:saturate(1.4) blur(10px);border-bottom:1px solid var(--line);
}
.top .wrap{display:flex;align-items:center;gap:14px;height:56px}
.top .mark{font-size:15px;letter-spacing:.28em;color:var(--ink-soft);font-weight:600}
.top .grow{flex:1}
.tbtn{
  border:1px solid var(--line);background:var(--paper);color:var(--ink-soft);
  border-radius:999px;padding:6px 13px;font-size:13px;cursor:pointer;font-family:inherit;
}
.tbtn:hover{color:var(--ink);border-color:var(--ink-soft)}

/* ---- 密码门 ---- */
.gate{min-height:100vh;display:grid;place-items:center;padding:24px}
.gcard{
  width:100%;max-width:400px;background:var(--paper);border:1px solid var(--line);
  border-radius:16px;padding:38px 32px;box-shadow:var(--shadow);text-align:center;
}
.gcard .lock{font-size:30px;line-height:1;margin-bottom:14px}
.gcard h1{margin:0 0 8px;font-size:19px;letter-spacing:.02em;font-weight:600}
.gcard p.sub{margin:0 0 22px;color:var(--ink-soft);font-size:14px;line-height:1.7}
.gcard input{
  width:100%;padding:12px 14px;font-size:16px;font-family:inherit;
  border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--ink);
  text-align:center;letter-spacing:.12em;
}
.gcard input:focus{outline:2px solid var(--accent-soft);border-color:var(--accent)}
.gcard button{
  width:100%;margin-top:12px;padding:12px;font-size:15px;font-family:inherit;
  background:var(--accent);color:#fff;border:0;border-radius:10px;cursor:pointer;
  letter-spacing:.1em;
}
.gcard button:hover{filter:brightness(1.08)}
.gcard .err{margin-top:14px;color:var(--accent);font-size:13.5px;min-height:20px}

/* ---- 目录 ---- */
.shelf{padding:44px 0 80px}
.shelf h1{font-size:26px;margin:0 0 6px;letter-spacing:.01em;font-weight:600}
.shelf .meta{color:var(--ink-soft);font-size:13.5px;margin-bottom:32px}
.cards{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(320px,1fr))}
.cardx{
  display:block;background:var(--paper);border:1px solid var(--line);border-radius:14px;
  padding:22px 24px;box-shadow:var(--shadow);transition:transform .18s,border-color .18s;
}
.cardx:hover{transform:translateY(-2px);border-color:var(--accent);text-decoration:none}
.cardx h2{margin:0 0 10px;font-size:19px;line-height:1.5;font-weight:600;color:var(--ink)}
.cardx .stat{color:var(--ink-soft);font-size:13px}

/* ---- 正文 ---- */
.doc{display:grid;grid-template-columns:1fr;gap:0}
@media(min-width:1060px){
  .doc{grid-template-columns:228px minmax(0,1fr);gap:44px;align-items:start}
}
.side{position:sticky;top:82px;padding-top:34px}
.side .back{display:inline-block;font-size:13.5px;margin-bottom:18px}
.side ol{list-style:none;margin:0;padding:0;border-left:2px solid var(--line)}
.side li a{
  display:block;padding:7px 0 7px 14px;margin-left:-2px;font-size:14px;
  border-left:2px solid transparent;color:var(--ink-soft);line-height:1.55;
}
.side li a:hover,.side li a.on{color:var(--accent);border-left-color:var(--accent);text-decoration:none}
.article{max-width:720px;padding:34px 0 96px}
.article .dtitle{font-size:29px;line-height:1.42;margin:0 0 10px;font-weight:600}
.article .dmeta{color:var(--ink-soft);font-size:13.5px;margin-bottom:34px}
.article p{margin:0 0 1.25em}
.article p.spacer{height:.55em}
.article blockquote{
  margin:1.9em 0;padding:.85em 1.2em;border-left:3px solid var(--accent);
  background:var(--accent-soft);border-radius:0 8px 8px 0;color:var(--ink);
}
.article h1,.article h2,.article h3{line-height:1.5;margin:2.1em 0 .8em;font-weight:600}
.article h1{font-size:23px}.article h2{font-size:20px}.article h3{font-size:17px}
.article ul,.article ol{margin:0 0 1.3em;padding-left:1.5em}
.article li{margin:.35em 0}
.article ul.todolist{list-style:none;padding-left:2px}
.tbox{
  display:inline-block;width:.82em;height:.82em;border:1.5px solid var(--ink-soft);
  border-radius:3px;margin-right:.6em;vertical-align:-.06em;
}
.tbox.done{background:var(--accent);border-color:var(--accent);position:relative}
.tbox.done::after{
  content:"";position:absolute;left:.16em;top:.02em;width:.3em;height:.52em;
  border:solid #fff;border-width:0 1.6px 1.6px 0;transform:rotate(42deg);
}
.callout{
  display:flex;gap:12px;margin:1.7em 0;padding:14px 16px;border-radius:10px;
  background:var(--accent-soft);
}
.co-icon{font-size:18px;line-height:1.5}
.co-body{flex:1;min-width:0}
.co-body>*:last-child{margin-bottom:0}
.toggle{margin:1.4em 0;padding:12px 16px;border:1px solid var(--line);border-radius:10px;background:var(--paper)}
.toggle summary{cursor:pointer;font-weight:600}
.tg-body{margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
.code{
  background:var(--paper);border:1px solid var(--line);border-radius:10px;
  padding:14px 16px;overflow-x:auto;font-size:14px;line-height:1.7;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
}
.table-wrap{overflow-x:auto;margin:1.6em 0}
table{border-collapse:collapse;width:100%;font-size:15px}
th,td{border:1px solid var(--line);padding:8px 12px;text-align:left}
th{background:var(--accent-soft);font-weight:600}
figure{margin:1.8em 0}
figure img,figure video{max-width:100%;border-radius:10px;display:block}
figcaption{color:var(--ink-soft);font-size:13px;text-align:center;margin-top:9px}
hr{border:0;border-top:1px solid var(--line);margin:2.4em 0}
.childpage{margin:1.6em 0;padding:14px 18px;border:1px dashed var(--accent);border-radius:10px;background:var(--accent-soft)}
.filelink,.bookmark,.embed,.nosupport{
  margin:1.4em 0;padding:12px 16px;border:1px solid var(--line);border-radius:10px;
  font-size:15px;background:var(--paper);
}
.nosupport{color:var(--ink-soft)}
.spacer2{height:40px}
@media(max-width:1059px){
  .side{position:static;padding-top:0;margin-bottom:26px}
  .side ol{display:none}
  .article{padding-top:26px}
  .doc{padding:0}
}
@media(max-width:640px){
  body{font-size:16.5px}
  .wrap{padding:0 18px}
  .article .dtitle{font-size:24px}
}
"""

HEAD = """<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow,noarchive,noimageindex">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Ctext y='24' font-size='24'%3E%F0%9F%93%84%3C/text%3E%3C/svg%3E">
<style>{css}</style>
</head><body>
<script>
// 主题在 body 绘制前落地，避免刷新时闪一下白底
try{{var t=localStorage.getItem('mt');if(t)document.documentElement.setAttribute('data-theme',t);}}catch(e){{}}
</script>
"""

FOOT = """
<script>
(function(){
  var btn=document.getElementById('tt');
  if(btn){btn.addEventListener('click',function(){
    var cur=document.documentElement.getAttribute('data-theme')||'light';
    var nxt=cur==='dark'?'light':'dark';
    document.documentElement.setAttribute('data-theme',nxt);
    try{localStorage.setItem('mt',nxt);}catch(e){}
    btn.textContent=nxt==='dark'?'☀ 日间':'☾ 夜间';
  });}
})();
</script>
</body></html>
"""


def _topbar(back_href: str = "") -> str:
    back = f'<a class="tbtn" href="{back_href}">← 全部文稿</a>' if back_href else ""
    return (
        '<div class="top"><div class="wrap">'
        '<span class="mark">文稿</span><span class="grow"></span>'
        f"{back}"
        '<button class="tbtn" id="tt" type="button">☾ 夜间</button>'
        "</div></div>"
    )


def page(title: str, body: str, back_href: str = "") -> str:
    return (HEAD.format(title=title, css=CSS)
            + _topbar(back_href)
            + body
            + FOOT)


def gate_page(err: str = "") -> str:
    body = (
        '<div class="gate"><form class="gcard" method="post" autocomplete="off">'
        '<div class="lock">🔒</div>'
        "<h1>需要访问密码</h1>"
        '<p class="sub">这是私人文稿镜像，请输入作者给你的密码。</p>'
        '<input type="password" name="pwd" placeholder="访问密码" autofocus>'
        "<button type=\"submit\">进入阅读</button>"
        f'<div class="err">{err}</div>'
        "</form></div>"
    )
    return page("需要访问密码", body)


def shelf_page(base: str) -> str:
    idx = load_index()
    docs = idx.get("docs", [])
    cards = []
    for d in docs:
        when = (d.get("exported_at") or "")[:10]
        cards.append(
            f'<a class="cardx" href="{base}/{d["slug"]}">'
            f'<h2>{_e(d["title"])}</h2>'
            f'<span class="stat">{d.get("chars", 0)} 字 · 镜像于 {when}</span>'
            "</a>"
        )
    body = (
        '<div class="wrap shelf">'
        "<h1>文稿</h1>"
        f'<div class="meta">共 {len(docs)} 篇 · 从 Notion 镜像，'
        f'{ (idx.get("exported_at") or "")[:10] }</div>'
        '<div class="cards">' + "".join(cards) + "</div>"
        "</div>"
    )
    return page("文稿", body)


def doc_page(base: str, doc: dict) -> str:
    others = load_index().get("docs", [])
    nav = "".join(
        f'<li><a class="{"on" if o["slug"] == doc["slug"] else ""}" '
        f'href="{base}/{o["slug"]}">{_e(o["title"])}</a></li>'
        for o in others
    )
    when = (doc.get("exported_at") or "")[:10]
    body = (
        '<div class="wrap doc">'
        '<nav class="side">'
        f'<a class="back" href="{base}">← 全部文稿</a>'
        f"<ol>{nav}</ol>"
        "</nav>"
        '<article class="article">'
        f'<h1 class="dtitle">{_e(doc["title"])}</h1>'
        f'<div class="dmeta">{doc.get("chars",0)} 字 · 镜像于 {when}</div>'
        + read_content(doc["slug"])
        + "</article></div>"
    )
    return page(doc["title"], body, back_href=base)


def _e(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))
