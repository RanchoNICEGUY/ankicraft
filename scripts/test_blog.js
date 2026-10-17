#!/usr/bin/env node
/**
 * 山长公益博客 · 前端行为回归（jsdom）
 *
 * 跑法：NODE_PATH=./node_modules node scripts/test_blog.js
 *
 * 验的是两件 curl 验不到的事：
 *   1. VIP 去广告：同域 localStorage 的 ankicraft_token → /api/me 判 vip_active
 *      → 是则移除 .promo-slot。四种分支都要对（无 token / 非会员 / 会员 / 401）。
 *   2. 列表筛选/搜索/加载更多的基本联动。
 *
 * 🔴 jsdom 的两个坑（项目里已踩过多次）：
 *   · jsdom **不实现 fetch**，必须自己注入垫片，否则脚本顶层就 ReferenceError。
 *   · 内联脚本要用 window.eval 跑，塞进 innerHTML 的 <script> 不会执行。
 */
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const ROOT = path.resolve(__dirname, "..");
const BLOG_PY = fs.readFileSync(path.join(ROOT, "app", "blog.py"), "utf8");

// 从 app/blog.py 里抠出 INDEX_JS 字符串常量（唯一真源，避免测试抄一份过期副本）
// 常量里含 <script>…</script> 外壳，eval 前要剥掉，否则 SyntaxError: Unexpected token '<'
const m = BLOG_PY.match(/INDEX_JS = """([\s\S]*?)"""/);
if (!m) {
  console.error("!! 无法从 app/blog.py 提取 INDEX_JS");
  process.exit(2);
}
const SCRIPT = m[1]
  .replace(/^\s*<script>\s*/, "")
  .replace(/\s*<\/script>\s*$/, "");
if (!SCRIPT.trim().startsWith("(function")) {
  console.error("!! INDEX_JS 剥壳后不是预期形态，前 60 字：" + SCRIPT.trim().slice(0, 60));
  process.exit(2);
}

const POSTS = [
  { id: "2021-0001", year: 2021, date: "2021-03-18", type: "回答", title: "柔道防身", chars: 100 },
  { id: "2024-0001", year: 2024, date: "2024-01-01", type: "文章", title: "泰拳锦标赛", chars: 200 },
  { id: "2026-0001", year: 2026, date: "2026-01-01", type: "想法", title: "随想一则", chars: 50 },
];

let pass = 0, fail = 0;
function check(ok, name, extra) {
  if (ok) { pass++; console.log("  ✓ " + name); }
  else { fail++; console.log("  ✗ " + name + (extra ? "  → " + extra : "")); }
}

const PAGE = `<!doctype html><html><body>
<div class="topnav"><a href="/blog" data-nav="home"></a></div>
<div class="promos promo-slot" data-t="promos">广告位</div>
<div class="pnote promo-slot" id="promo-note">说明</div>
<div class="filters">
  <a class="f on" href="/blog" data-year="全部">全部</a>
  <a class="f" href="/blog/year/2024" data-year="2024">2024</a>
  <button class="f" data-type="全部">全部</button>
  <button class="f" data-type="文章">文章</button>
  <input class="search" id="q" type="search">
</div>
<div id="artlist"></div>
<button class="more" id="more"></button>
</body></html>`;

async function run({ token, meResp, meStatus, label, expectAds }) {
  console.log(`\n== ${label} ==`);
  const dom = new JSDOM(PAGE, { url: "https://www.lanche.website/blog", runScripts: "outside-only" });
  const w = dom.window;

  let fetchCalls = 0;
  w.fetch = function (url) {
    fetchCalls++;
    if (String(url).indexOf("/api/me") === 0) {
      if (meStatus && meStatus !== 200) {
        return Promise.resolve({ ok: false, status: meStatus, json: () => Promise.resolve({}) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(meResp || {}) });
    }
    return Promise.resolve({
      ok: true, status: 200,
      json: () => Promise.resolve(POSTS),
    });
  };

  if (token) w.localStorage.setItem("ankicraft_token", token);

  w.eval(SCRIPT);
  // 让 fetch 的 promise 链跑完
  for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r));

  const slots = w.document.querySelectorAll(".promo-slot").length;
  const rows = w.document.querySelectorAll("#artlist .post").length;

  check(slots === expectAds, `推广位剩余 ${slots}（期望 ${expectAds}）`, `实际 ${slots}`);
  check(w.document.querySelectorAll("#artlist .post").length > 0, `列表渲染出 ${rows} 条`);
  return { w, fetchCalls, dom };
}

(async () => {
  // 1) 未登录：广告保留，不该去问 /api/me
  const a = await run({ label: "未登录读者", expectAds: 2 });
  check(a.fetchCalls === 1, "只调了 /blog/api/posts，没调 /api/me", `实际 ${a.fetchCalls} 次`);

  // 2) 已登录但非会员：广告保留
  await run({ token: "tok", meResp: { email: "u@x.com", vip_active: false },
              label: "已登录 · 普通用户", expectAds: 2 });

  // 3) 已登录且是会员：广告移除
  await run({ token: "tok", meResp: { email: "u@x.com", vip_active: true },
              label: "已登录 · 会员（应去广告）", expectAds: 0 });

  // 4) token 失效（401）：广告保留，不炸
  await run({ token: "stale", meStatus: 401, label: "token 失效（401）", expectAds: 2 });

  // 5) 筛选联动
  console.log("\n== 列表筛选 / 搜索 ==");
  const { w } = await run({ label: "筛选基础态", expectAds: 2 });
  const list = w.document.getElementById("artlist");
  check(list.querySelectorAll(".post").length === 3, "初始渲染 3 条", `实际 ${list.querySelectorAll(".post").length}`);

  w.document.querySelector('[data-type="文章"]').dispatchEvent(new w.Event("click"));
  check(list.querySelectorAll(".post").length === 1, "按类型「文章」筛选 → 1 条", `实际 ${list.querySelectorAll(".post").length}`);

  w.document.querySelector('[data-type="全部"]').dispatchEvent(new w.Event("click"));
  const q = w.document.getElementById("q");
  q.value = "泰拳";
  q.dispatchEvent(new w.Event("input"));
  check(list.querySelectorAll(".post").length === 1, "搜「泰拳」→ 1 条", `实际 ${list.querySelectorAll(".post").length}`);

  q.value = "不存在的词";
  q.dispatchEvent(new w.Event("input"));
  check(list.querySelector(".empty") !== null, "无结果 → 显示空态");

  console.log(`\n结果：${pass} 通过 / ${fail} 失败`);
  process.exit(fail === 0 ? 0 : 1);
})();
