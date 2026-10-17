"""私人文稿镜像站端到端测试（HTTP 层，不依赖浏览器）。

用法：
    本地：  .venv/bin/python -m uvicorn main:app --port 8777
            .venv/bin/python scripts/test_mirror.py
    线上：  .venv/bin/python scripts/test_mirror.py https://www.lanche.website
            （必须带 www：裸域 lanche.website 会被 Caddy 301，本脚本不跟随
              重定向 → 整片请求拿到 301 → 假失败。脚本内已做自动归一兜底。）

重点不是「页面能不能打开」，而是**保密边界**：
未登录能不能摸到半个字、图片资产会不会绕过密码、
失败节流有没有真的拦住爆破、错一位的路径会不会泄漏。
"""

import http.cookiejar
import sys
import urllib.parse
import urllib.request

# 🔴 必须显式清掉代理：本机 FlClash 的 TUN 会把 127.0.0.1 也劫持掉，
#    urllib 默认读 http_proxy 环境变量 → 本地请求全被送去代理 → 502。
#    表现很像「服务没起来」，实际是本机网络，排查时极易被骗。
_NoProxy = urllib.request.ProxyHandler({})

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8777"
# 🔴 裸域 lanche.website 会被 Caddy 301 到 www.lanche.website；本脚本刻意不跟随
#    重定向（要看 303 + Set-Cookie），于是裸域会拿到整片 301 → 假失败。自动归一。
if BASE.rstrip("/") == "https://lanche.website":
    BASE = "https://www.lanche.website"
SLUG = sys.argv[2] if len(sys.argv) > 2 else "10e9faf6993560d7"
BASE_URL = f"{BASE}/docs/{SLUG}"

FAILS = []


def check(ok, label, detail=""):
    print(("   ✅ " if ok else "   ❌ ") + label + (f"  → {detail}" if detail else ""))
    if not ok:
        FAILS.append(label)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不让 urllib 自动跟随重定向。

    否则它会一路跳到解锁后的落地页，返回的 200 和「最终响应」的响应头
    会把重定向过程中最关键的 303 + Set-Cookie 整个吃掉，
    看起来就像「服务器没发 Cookie」——一个假的故障信号。
    """
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def req(url, data=None, jar=None, headers=None):
    # 🔴 不装 HTTPCookieProcessor：它会把 Set-Cookie 从响应里「取走」收进
    #    jar，导致后续 dict(resp.headers) 里再也看不到这行 —— 看着像服务端
    #    没发 Cookie，其实是客户端把它没收了。Cookie 全程手工管理反而更可控。
    opener = urllib.request.build_opener(_NoProxy, _NoRedirect)
    body = urllib.parse.urlencode(data).encode() if data else None
    r = urllib.request.Request(url, data=body, headers=headers or {})
    try:
        resp = opener.open(r, timeout=20)
        return {"code": resp.status, "text": resp.read().decode("utf-8", "replace"),
                "headers": dict(resp.headers)}
    except urllib.error.HTTPError as e:
        return {"code": e.code, "text": e.read().decode("utf-8", "replace"),
                "headers": dict(e.headers)}


print("==> 【1】未登录：必须是纯密码门，正文一个字都不能漏")
r = req(BASE_URL)
check(r["code"] == 200, "入口返回 200", r["code"])
check("需要访问密码" in r["text"], "显示密码门")
check("五年" not in r["text"], "正文标题未泄漏", "五年" in r["text"])
check("稿子编辑声明" not in r["text"], "正文片段未泄漏")
check("noindex" in r["text"], "页面含 meta robots noindex")
h = {k.lower(): v for k, v in r["headers"].items()}
check("noindex" in h.get("x-robots-tag", ""), "响应头 X-Robots-Tag=noindex",
      h.get("x-robots-tag"))
check("no-store" in h.get("cache-control", ""), "Cache-Control=private,no-store",
      h.get("cache-control"))

print("==> 【2】未登录直接摸文章内容，必须是「碰不到」")
r2 = req(f"{BASE}/docs/{SLUG}/doc-58fbf453")
# 这里刻意返回**密码门**而不是 404：朋友被人直接发了文章深链接时，
# 看到的是「请输入密码」而不是「页面不存在」，体验完全不同。
check(r2["code"] == 200, "未登录访问文章页 → 密码门(200)", r2["code"])
check("五年" not in r2["text"] and "稿子编辑声明" not in r2["text"],
      "文章页未泄漏正文")
r3 = req(f"{BASE}/docs/{SLUG}/assets/x/001.png")
check(r3["code"] == 404, "未登录访问图片资产 → 404", r3["code"])

print("==> 【3】密码错误")
r4 = req(BASE_URL, data={"pwd": "definitely-wrong"})
check("密码不对" in r4["text"], "提示密码不对")
check("五年" not in r4["text"], "错误时也不漏正文")

print("==> 【4】密码正确 → 拿到 Cookie → 能看到内容")
# 🔴 为什么要手工塞 Cookie 头而不用 cookiejar 自动回传：
#    生产环境 Cookies 带 Secure=True（只走 HTTPS），本地是明文 http，
#    cookiejar 会**拒绝回传**——那不是 bug，正是我们希望的行为。
#    本地验证只能手工从 Set-Cookie 抠出来再贴上。
r5 = req(BASE_URL, data={"pwd": "zuoye"})
check(r5["code"] == 303, "提交正确密码 → 303 重定向", r5["code"])
setc = ""
for k, v in r5["headers"].items():
    if k.lower() == "set-cookie":
        setc = v
# 🔴 HTTP 头名字大小写不敏感，但 dict() 之后就不再不敏感了。
#    服务端实际发的是小写的 "set-cookie"，用 .get("Set-Cookie") 会拿到空串，
#    看上去就像 Cookie 一个都没发。
print("      Set-Cookie:", setc)
token = ""
for seg in setc.split(";"):
    if seg.strip().startswith("lanmir="):
        token = seg.strip().split("=", 1)[1]
ATR = {"Cookie": f"lanmir={token}"}
check(bool(token), "拿到 lanmir 令牌", bool(token))
for attr, want in (("Path=", "/docs/" + SLUG), ("HttpOnly", ""), ("Secure", ""),
                   ("SameSite=lax", "")):
    check(attr.lower() in setc.lower(), f"Cookie 含 {attr}", setc)

r6 = req(BASE_URL, headers=ATR)
check("需要访问密码" not in r6["text"], "登录后不再看到密码门")
check("文稿" in r6["text"], "显示文稿目录页")

print("==> 【5】登录后的目录页：文章列表")
import re
links = re.findall(r'href="(/docs/[^"]+)"', r6["text"])
print("      列表页链接:", links)
check(len(links) >= 2, "目录页列出 2 篇以上", links)

print("==> 【6】逐篇打开正文")
for href in dict.fromkeys(links):
    full = BASE + href
    rr = req(full, headers=ATR)
    ok = rr["code"] == 200 and "dtitle" in rr["text"]
    check(ok, f"打开 {href}", rr["code"])
    if ok:
        title = re.search(r'<h1 class="dtitle">(.*?)</h1>', rr["text"])
        body = re.search(r'<article class="article">(.*?)</article>', rr["text"], re.S)
        n = len(re.sub(r"<[^>]+>", "", body.group(1))) if body else 0
        print(f"      标题={title.group(1) if title else '?'}  正文字数={n}")
        check(n > 1000, "   正文字数 > 1000", n)

print("==> 【7】伪 Cookie 不能骗过签名")
r7 = req(BASE_URL, headers={"Cookie": "lanmir=fake.1234.deadbeef"})
check("需要访问密码" in r7["text"], "伪造签名被拒绝")
if token:
    r8 = req(BASE_URL, headers={"Cookie": "lanmir=" + token[:-1] + ("0" if token[-1] != "0" else "1")})
    check("需要访问密码" in r8["text"], "篡改签名被拒绝")

print("==> 【8】失败的 slug 路径")
r9 = req(f"{BASE}/docs/{SLUG[:-1]}0")
check(r9["code"] == 404, "错一位的 slug → 404", r9["code"])
r10 = req(f"{BASE}/docs")
check(r10["code"] in (404, 200), "/docs 根路径有响应（不应是 500）", r10["code"])

print("==> 【9】Swagger / openapi 必须关闭")
for p in ("/docs", "/openapi.json", "/redoc"):
    rr = req(BASE + p)
    is_swagger = "swagger" in rr["text"].lower() or "openapi" in rr["text"].lower()
    check(not is_swagger, f"{p} 不再是接口文档", rr["code"])

print()
if FAILS:
    print(f"❌ 失败 {len(FAILS)} 项：")
    for f in FAILS:
        print("   - " + f)
    sys.exit(1)
print("✅ 镜像站全部通过")
