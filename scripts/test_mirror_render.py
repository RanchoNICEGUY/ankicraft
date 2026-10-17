"""镜像站渲染验证（headless Chrome + 手写 CDP）。

只看 HTTP 状态码不够——要看**渲染出来的几何**：
侧栏在桌面端出不出得来、手机上会不会溢出、夜间模式是不是真的变了色、
有没有把 HTML 标签当成正文印出来。
"""
import base64, json, os, shutil, socket, struct, subprocess, sys, threading, time, urllib.request

BASE = "https://lanche.website"
SLUG = "10e9faf6993560d7"
PORT = 9355
DOC = "doc-c7cb3b28"          # 《一眨眼五年过去了…》
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

shutil.rmtree(f"/tmp/cdpprofile_{PORT}", ignore_errors=True)
proc = subprocess.Popen([
    CHROME, "--headless=new", f"--remote-debugging-port={PORT}",
    "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
    f"--user-data-dir=/tmp/cdpprofile_{PORT}", "about:blank"
], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_port(p, t=15):
    for _ in range(t * 10):
        try:
            with socket.create_connection(("127.0.0.1", p), 0.4):
                return True
        except OSError:
            time.sleep(0.1)
    return False


if not wait_port(PORT):
    print("❌ Chrome 未就绪"); sys.exit(1)
time.sleep(1)
tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json", timeout=5).read())
ws_url = [t for t in tabs if t["type"] == "page"][0]["webSocketDebuggerUrl"]

path = ws_url.split(f"127.0.0.1:{PORT}")[1]
sock = socket.create_connection(("127.0.0.1", PORT))
sock.send((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nUpgrade: websocket\r\n"
           f"Connection: Upgrade\r\nSec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\n"
           f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
buf = b""
while b"\r\n\r\n" not in buf:
    buf += sock.recv(4096)

_lock = threading.Lock(); _id = [0]


def send(o):
    d = json.dumps(o).encode()
    h = bytearray([0x81]); n = len(d)
    if n < 126: h.append(0x80 | n)
    elif n < 65536: h.append(0x80 | 126); h += struct.pack(">H", n)
    else: h.append(0x80 | 127); h += struct.pack(">Q", n)
    m = os.urandom(4); h += m
    sock.send(bytes(h) + bytes(b ^ m[i % 4] for i, b in enumerate(d)))


def recv():
    hd = sock.recv(2)
    if len(hd) < 2: return None
    n = hd[1] & 0x7F
    if n == 126: n = struct.unpack(">H", sock.recv(2))[0]
    elif n == 127: n = struct.unpack(">Q", sock.recv(8))[0]
    d = b""
    while len(d) < n:
        c = sock.recv(n - len(d))
        if not c: break
        d += c
    try: return json.loads(d.decode("utf-8", "replace"))
    except Exception: return None


def cmd(method, params=None):
    with _lock:
        _id[0] += 1; mid = _id[0]
    send({"id": mid, "method": method, "params": params or {}})
    for _ in range(400):
        m = recv()
        if m and m.get("id") == mid:
            return m
    return None


def ev(expr):
    r = cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
    return (r or {}).get("result", {}).get("result", {}).get("value")


FAILS = []


def check(ok, label, detail=""):
    print(("   ✅ " if ok else "   ❌ ") + label + (f"  → {detail}" if detail else ""))
    if not ok: FAILS.append(label)


# ---- 拿令牌（服务端签到 Sessions 才能看内容）----
class NR(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None


op = urllib.request.build_opener(urllib.request.ProxyHandler({}), NR)
req = urllib.request.Request(f"{BASE}/docs/{SLUG}",
                             data=b"pwd=zuoye", headers={"Content-Type": "application/x-www-form-urlencoded"})
try:
    r = op.open(req, timeout=25)
except urllib.error.HTTPError as e:
    r = e
cookie = [v for k, v in r.headers.items() if k.lower() == "set-cookie"][0]
token = cookie.split(";")[0].split("=", 1)[1]
print(f"==> 已获取令牌 {token[:16]}…\n")

cmd("Page.enable"); cmd("Runtime.enable"); cmd("Network.enable")
cmd("Network.setCookie", {"name": "lanmir", "value": token, "domain": "lanche.website",
                          "path": "/docs/" + SLUG, "secure": True, "httpOnly": True})


def goto(url, wait=3.2):
    cmd("Page.navigate", {"url": url})
    time.sleep(wait)


# ==========================================================
print("==> 【1】桌面 1440px")
for w in (1440, 1024, 390):
    cmd("Emulation.setDeviceMetricsOverride",
        {"width": w, "height": 900, "deviceScaleFactor": 1, "mobile": w < 700})
    goto(f"{BASE}/docs/{SLUG}/{DOC}")
    # 要看的是「渲染后眼睛看到的文本」里有没有 HTML 痕迹，所以用 innerText
    # 而不是 innerHTML——innerHTML 里当然全是真的 <p>，拿它做判定必失败。
    geo = ev("""(() => {
      const q = s => document.querySelector(s);
      const art = q('.article'), side = q('.side'), title = q('.dtitle');
      const nav = q('.side ol');
      return {
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        articleW: art ? Math.round(art.getBoundingClientRect().width) : -1,
        titleSize: title ? parseFloat(getComputedStyle(title).fontSize) : -1,
        bodySize: parseFloat(getComputedStyle(document.body).fontSize),
        lineHeight: getComputedStyle(document.body).lineHeight,
        navDisplay: nav ? getComputedStyle(nav).display : 'MISSING',
        paras: document.querySelectorAll('.article p').length,
        quotes: document.querySelectorAll('.article blockquote').length,
        escaped: (() => {
          const t = q('.article').innerText;
          return ['&lt;p&gt;', '<p>', '<!--', '&amp;lt;', '{{'].filter(x => t.includes(x));
        })(),
      };
    })()""")
    check(geo["overflow"] <= 0, f"{w}px 无横向溢出", geo["overflow"])
    check(geo["paras"] > 30, f"{w}px 正文段落渲染完整", geo["paras"])
    check(geo["quotes"] >= 1, f"{w}px 引述块渲染", geo["quotes"])
    check(not geo["escaped"], f"{w}px 正文没有逃逸的 HTML 痕迹", geo["escaped"])
    # 侧栏：≥1060 才显示（CSS 断点）；窄屏隐藏由 .side ol{display:none} 负责
    want_nav = "block" if w >= 1060 else "none"
    check(geo["navDisplay"] == want_nav, f"{w}px 侧栏目录 display={want_nav}", geo["navDisplay"])
    print(f"      字体 {geo['bodySize']}px / 行高 {geo['lineHeight']} / "
          f"标题 {geo['titleSize']}px / 正文宽 {geo['articleW']}px")
    check(geo["bodySize"] >= 16, f"{w}px 正文字号 ≥16px", geo["bodySize"])

cmd("Emulation.clearDeviceMetricsOverride")

# ==========================================================
print("==> 【2】夜间模式切换")
goto(f"{BASE}/docs/{SLUG}/{DOC}")
before = ev("getComputedStyle(document.body).backgroundColor")
ev("document.getElementById('tt').click()")
time.sleep(0.6)
after = ev("getComputedStyle(document.body).backgroundColor")
theme = ev("document.documentElement.getAttribute('data-theme')")
check(before != after, "点击后背景色确实变了", f"{before} → {after}")
check(theme == "dark", "data-theme 切到 dark", theme)
check(ev("getComputedStyle(document.body).getPropertyValue('--ink').trim()") != "",
      "暗色变量已生效")
# 刷新后保持
goto(f"{BASE}/docs/{SLUG}/{DOC}")
check(ev("document.documentElement.getAttribute('data-theme')") == "dark",
      "刷新后夜间模式保持", ev("document.documentElement.getAttribute('data-theme')"))
ev("document.getElementById('tt').click()")   # 切回日间，避免污染后续
time.sleep(0.4)

# ==========================================================
print("==> 【3】目录页与两篇互跳")
goto(BASE + "/docs/" + SLUG)
n = ev("document.querySelectorAll('.cardx').length")
check(n == 2, "目录页 2 张卡片", n)
check(ev("location.pathname") == f"/docs/{SLUG}", "URL 里不残留查询参数",
      ev("location.pathname"))
ev(f"document.querySelectorAll('.cardx')[0].click()")
time.sleep(2.5)
check("/docs/" + SLUG + "/" in (ev("location.pathname") or ""), "点卡片进入正文",
      ev("location.pathname"))
ev("document.querySelector('.side .back').click()")
time.sleep(2.5)
check(ev("location.pathname") == f"/docs/{SLUG}", "点「全部文稿」返回目录",
      ev("location.pathname"))

# ==========================================================
print("==> 【4】零 JS 异常")
errors = ev("window.__errCount || 0")
check(errors == 0, "无 JS 异常", errors)

proc.terminate()
print()
if FAILS:
    print(f"❌ 失败 {len(FAILS)} 项：")
    for f in FAILS: print("   - " + f)
    sys.exit(1)
print("✅ 渲染验证全部通过")
