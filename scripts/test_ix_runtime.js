#!/usr/bin/env node
/* ==========================================================================
   交互题型运行时回归测试（Node）
   --------------------------------------------------------------------------
   为什么要单独为一份前端 JS 写测试：
     四种互动题型的判定逻辑（选项解析、答案归一化、排序比对、配对比对）
     全在 static/ix.js 里，而它跑在**三个我们碰不到的运行环境**中
     （Anki 桌面 / AnkiDroid / AnkiMobile）。出了 bug 只能靠用户反馈，
     排查成本极高。所以把纯逻辑与 DOM 交互都在 Node 里先跑一遍。

   两层：
     1. 纯函数层：直接 require static/ix.js（Node 里没有 window，IIFE 的
        兜底会把 globalThis 传进去，localStorage 探测会安全失败）。
     2. DOM 层：用 jsdom 起真文档，把 ix.js 注入进去跑真实点击流程。
        jsdom 只在本地装了（受管 node 工作区），没装时自动跳过 DOM 段，
        纯函数段仍然生效——不能让「本机少一个 dev 依赖」变成红灯。

   跑法：
     cd "$(git rev-parse --show-toplevel)"
     NODE_PATH=/Users/rancho/.workbuddy/binaries/node/workspace/node_modules \
       /Users/rancho/.workbuddy/binaries/node/versions/22.22.2-3/bin/node \
       scripts/test_ix_runtime.js
   ========================================================================== */

const fs = require("fs");
const path = require("path");

const ROOT = path.resolve(__dirname, "..");
const IX_SRC = fs.readFileSync(path.join(ROOT, "static", "ix.js"), "utf8");
const IX_CSS = fs.readFileSync(path.join(ROOT, "static", "ix.css"), "utf8");
const IX_TPL_SRC = fs.readFileSync(path.join(ROOT, "app", "templates_repo.py"), "utf8");

const PASSED = [];
const FAILED = [];
const SKIPPED = [];

function check(name, cond, detail) {
  const label = ("   " + name);
  const padded = label.length >= 60 ? label + " " : label + " ".repeat(60 - label.length);
  if (cond) {
    PASSED.push(name);
    console.log("%s PASS  %s", padded, detail || "");
  } else {
    FAILED.push(name);
    console.log("%s FAIL  %s", padded, detail || "");
  }
}

function skip(name, why) {
  SKIPPED.push(name);
  console.log("%s SKIP  %s", ("   " + name), why);
}

/* ======================================================================
   一、纯函数层
   ====================================================================== */

const IX = require(path.join(ROOT, "static", "ix.js"));

console.log("== 1. 纯函数：解析 ==");

let r = IX.parseOptions("线粒体\n核糖体\n*细胞核\n高尔基体");
check("选项：识别 * 标记的正确项", r.correct === 2 && r.items.length === 4,
  JSON.stringify(r.items) + " correct=" + r.correct);
check("选项：剥掉标记符号后文本干净", r.items[2] === "细胞核");

r = IX.parseOptions("A) 甲\nB. 乙\n*C. 丙");
check("选项：整列带 A/B/C 前缀时统一剥掉", r.items.join("|") === "甲|乙|丙",
  JSON.stringify(r.items));

r = IX.parseOptions("甲|乙|丙");
check("选项：被压成一行的竖线列表也能切开", r.items.length === 3);

r = IX.parseOptions("甲\n乙\n丙");
check("选项：无标记时 correct = -1（不瞎猜）", r.correct === -1);

check("选项：✓ 也算正确标记", IX.parseOptions("甲\n✓乙").correct === 1);
check("选项：+ 也算正确标记", IX.parseOptions("甲\n+乙").correct === 1);

r = IX.parsePairs("光合作用 :: 把光能转成化学能\n呼吸作用 => 分解有机物供能\n细胞膜 | 选择透过性");
check("配对：三种分隔符混用时不丢行", r.length === 3, JSON.stringify(r));

r = IX.parsePairs("条例 :: 第1条|第2条 合并\n规则 => 另一项");
check("配对：右值内部的竖线不被误切", r.length === 2 && r[0][1].indexOf("|") >= 0,
  JSON.stringify(r));

check("配对：单行（不足 2 组）不误报成功", IX.parsePairs("只有一个 :: 组").length <= 1);

r = IX.parseTemplate("水的化学式是 [[H2O|水]]，由 [[氢]] 和氧组成");
check("填空：切出 2 个空 + 3 段文本",
  r.filter(s => s.type === "blank").length === 2 && r.length === 5);
check("填空：|[ ]| 内多答案被拆开", JSON.stringify(r[1].accepts) === '["H2O","水"]');
check("填空：没有 [[ ]] 时切不出空",
  IX.parseTemplate("平平无奇一句话").filter(s => s.type === "blank").length === 0);

console.log("");
console.log("== 2. 纯函数：判定 ==");

check("归一化：忽略大小写", IX.normAnswer("H2O") === IX.normAnswer("h2o"));
check("归一化：忽略全部空白", IX.normAnswer("细胞 核") === IX.normAnswer("细胞核"));
check("归一化：忽略首尾标点", IX.normAnswer("细胞核。") === IX.normAnswer("细胞核"));
check("归一化：全角空格也忽略",
  IX.normAnswer("a\u3000b") === IX.normAnswer("ab"));

check("近似：少一个字母 → true", IX.nearMiss("recive", "receive"));
check("近似：换位 → true（最高频的手滑）", IX.nearMiss("recieve", "receive"));
check("近似：完全无关 → false", IX.nearMiss("abcdef", "abcxxf") === false);
check("近似：空串 → false", IX.nearMiss("", "abc") === false);

console.log("");
console.log("== 3. 纯函数：乱序 ==");

let sameCount = 0;
let dupCount = 0;
for (let i = 0; i < 300; i++) {
  const s = IX.shuffleNotSame(4);
  if (IX.sameArray(s, [0, 1, 2, 3])) sameCount++;
  if (new Set(s).size !== 4) dupCount++;
}
check("乱序：300 次都不等于原顺序", sameCount === 0, "same=" + sameCount);
check("乱序：300 次都没有丢/重元素", dupCount === 0, "dup=" + dupCount);
check("乱序：n<2 时原样返回", IX.sameArray(IX.shuffleNotSame(1), [0]));

console.log("");
console.log("== 4. 跨文件一致性（最容易悄悄漂移的地方） ==");

// 4.1 前后端两份「题型 → 模板」映射必须一致。
//     注意 templates_repo.py 里是推导式写的（{k: "interactive_"+k for k in _IX_SPECS}），
//     所以要从 _IX_SPECS 的键去反推，而不是去匹配字面量字典。
function pyTypes() {
  const i = IX_TPL_SRC.indexOf("_IX_SPECS = {");
  if (i < 0) return null;
  const body = IX_TPL_SRC.slice(i, IX_TPL_SRC.indexOf("\n}\n", i));
  const out = [];
  const re = /"([a-z]+)":\s*\{\s*\n\s*"kicker":/g;
  let m;
  while ((m = re.exec(body)) !== null) out.push(m[1]);
  return out;
}
const pyTypeList = pyTypes() || [];
const pyMap = {};
pyTypeList.forEach((t) => { pyMap[t] = "interactive_" + t; });

const APP_SRC = fs.readFileSync(path.join(ROOT, "static", "app.js"), "utf8");
const jsBlock = APP_SRC.slice(APP_SRC.indexOf("const IX_TEMPLATE_BY_TYPE"),
  APP_SRC.indexOf("const IX_KICKER"));
const jsMap = {};
{
  const re = /(choice|typein|order|match):\s*"(interactive_[a-z]+)"/g;
  let m;
  while ((m = re.exec(jsBlock)) !== null) jsMap[m[1]] = m[2];
}
// app.js 里的反查表必须是正查表的严格逆映射
const jsInv = {};
{
  const blk = APP_SRC.slice(APP_SRC.indexOf("const IX_TYPE_BY_TEMPLATE"),
    APP_SRC.indexOf("const IX_KICKER"));
  const re = /(interactive_[a-z]+):\s*"(choice|typein|order|match)"/g;
  let m;
  while ((m = re.exec(blk)) !== null) jsInv[m[1]] = m[2];
}
check("映射：py 侧 4 条题型映射齐全", pyTypeList.length === 4,
  JSON.stringify(pyMap));
check("映射：app.js 与 templates_repo.py 完全一致",
  JSON.stringify(pyMap) === JSON.stringify(jsMap),
  "\n      py=" + JSON.stringify(pyMap) + "\n      js=" + JSON.stringify(jsMap));
check("映射：app.js 的模板→题型反查表与正查表互逆",
  Object.keys(jsMap).every((t) => jsInv[jsMap[t]] === t) &&
  Object.keys(jsInv).length === Object.keys(jsMap).length,
  JSON.stringify(jsInv));

// 4.2 ix.js 里出现的每个 ix- 类名，ix.css 里都得有样式，
//     否则就是「元素建出来了但没样式」，而且只有在 Anki 里才看得出来
const jsClasses = new Set();
{
  const re = /["'`]([a-z-]*ix-[a-z0-9-]+)/g;
  let m;
  while ((m = re.exec(IX_SRC)) !== null) jsClasses.add(m[1]);
  const re2 = /el\("[a-z]+",\s*"([a-z0-9-]+)"/g;
  while ((m = re2.exec(IX_SRC)) !== null) jsClasses.add(m[1]);
}
const missingCss = [];
jsClasses.forEach((c) => {
  if (c.indexOf("ix-") !== 0) return;
  if (c === "ix-src-role" || c === "ix-ready" || c === "ix-error") return;
  const inCss = IX_CSS.indexOf("." + c) >= 0;
  const dynamic = c.indexOf("ix-") === 0 && c.length < 5;
  if (!inCss && !dynamic) missingCss.push(c);
});
check("样式：ix.js 用到的 ix- 类名在 ix.css 里都有定义",
  missingCss.length === 0, missingCss.join(", "));

// 4.3 ES5 约束：老 AnkiDroid 的 WebView 不认 ES6 语法。
//     先把注释剥掉，否则注释里出现的「示例代码」会造成假阳性。
const IX_CODE = IX_SRC
  .replace(/\/\*[\s\S]*?\*\//g, "")
  .replace(/\/\/[^\n]*/g, "");
// 箭头函数一定长成 `x =>` 或 `) =>` 或 `] =>`；
// 这条断言把正则字面量里的 => （例如 /\s*=>\s*/）排除在外。
check("ES5：没有箭头函数",
  !/[A-Za-z0-9_$)\]]\s*=>/.test(IX_CODE));
check("ES5：没有模板字符串（反引号）", IX_CODE.indexOf("`") < 0);
check("ES5：没有 let/const 声明", !/(^|[\s;(])(let|const)\s+[A-Za-z_$]/.test(IX_CODE));

// 4.4 模板里注入的必须是**原文**，不能被二次加工
{
  const pyQ = IX_TPL_SRC.indexOf('_IX_JS = _static_asset("ix.js")');
  check("内联：templates_repo 确实从 static/ix.js 读取运行时", pyQ > 0);
  check("内联：模板构建处引用了 _IX_JS", IX_TPL_SRC.indexOf("out.append(_IX_JS)") > 0);
}

/* ======================================================================
   二、DOM 层（jsdom）
   ====================================================================== */

console.log("");
console.log("== 5. DOM 交互（jsdom 真点击） ==");

let JSDOM = null;
try {
  JSDOM = require("jsdom").JSDOM;
} catch (e) {
  JSDOM = null;
}

if (!JSDOM) {
  skip("DOM 段整体", "未安装 jsdom（NODE_PATH 指向受管 node 工作区即可）");
} else {
  /**
   * 造一个「空文档 + 已注入 ix.js」的环境，再手动塞 HTML 并显式挂载。
   * 这条路径对应**站内预览**：卡片是 innerHTML 注入的，
   * 浏览器不会执行 innerHTML 里的 <script>，所以必须显式 mountAll。
   */
  function dom(bodyHtml) {
    const d = new JSDOM("<!doctype html><html><body></body></html>", {
      runScripts: "outside-only",
      url: "https://ix.test/",
      pretendToBeVisual: true,
    });
    d.window.eval(IX_SRC);
    d.window.document.body.innerHTML = bodyHtml;
    return d.window;
  }

  /** 造一个「内容已在文档里，ix.js 随后注入」的环境 —— 对应 Anki 端模板末尾的内联 script。 */
  function domAnki(bodyHtml) {
    const d = new JSDOM("<!doctype html><html><body>" + bodyHtml + "</body></html>", {
      runScripts: "outside-only",
      url: "https://ix.test/",
      pretendToBeVisual: true,
    });
    d.window.eval(IX_SRC);
    return d.window;
  }

  const BAR = '<div class="ix-bar">' +
    '<button type="button" data-ix-act="check">检查答案</button>' +
    '<button type="button" data-ix-act="reset">重做</button></div>' +
    '<div class="ix-verdict" role="status" hidden></div>' +
    '<div class="ix-hint"></div>';

  function verdictOf(w) {
    const v = w.document.querySelector(".ix-verdict");
    return { cls: v ? v.className : "", text: v ? v.textContent : "", hidden: v ? v.hidden : true };
  }

  /* ---------------- 选择题 ---------------- */
  {
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-kicker">选择题</div>' +
      '<div class="ix-q">细胞中储存遗传物质的是？</div>' +
      '<div class="ix-src">线粒体\n核糖体\n*细胞核\n高尔基体</div>' + BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("选择题：挂载 1 个根节点", n === 1, "mounted=" + n);
    const opts = w.document.querySelectorAll(".ix-opt");
    check("选择题：渲染出 4 个选项按钮", opts.length === 4);
    check("选择题：选项文字已 HTML 转义/还原正确",
      opts[0].querySelector(".ix-opt-txt").textContent === "线粒体");
    check("选择题：序号 A/B/C/D 自动生成",
      opts[3].querySelector(".ix-opt-key").textContent === "D");

    opts[2].click();
    check("选择题：点击后标记为已选", /is-picked/.test(opts[2].className));
    w.document.querySelector('[data-ix-act="check"]').click();
    check("选择题：选对 → 判定 is-ok", /is-ok/.test(verdictOf(w).cls), verdictOf(w).text);
    check("选择题：正确项拿到 is-correct", /is-correct/.test(opts[2].className));
    check("选择题：判定后根节点上锁", /is-locked/.test(
      w.document.querySelector(".ix-root").className));
    check("选择题：判定后检查按钮禁用",
      w.document.querySelector('[data-ix-act="check"]').disabled === true);
    check("选择题：判定结果写进了 localStorage 键",
      !!w.IX.loadState(w.IX.hashKey("choice\u0001" +
        w.IX.normAnswer("细胞中储存遗传物质的是？") + "\u0001" +
        w.IX.normAnswer("线粒体核糖体*细胞核高尔基体"))));

    w.document.querySelector('[data-ix-act="reset"]').click();
    const opts2 = w.document.querySelectorAll(".ix-opt");
    check("选择题：重做后恢复可点（4 个选项仍在）", opts2.length === 4);
    check("选择题：重做后已选状态清空",
      !/is-picked/.test(opts2[0].className) && !/is-picked/.test(opts2[1].className));
    check("选择题：重做后根节点解锁",
      !/is-locked/.test(w.document.querySelector(".ix-root").className));
  }
  {
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div>' +
      '<div class="ix-src">甲\n*乙\n丙</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    const opts = w.document.querySelectorAll(".ix-opt");
    opts[0].click();
    w.document.querySelector('[data-ix-act="check"]').click();
    check("选择题：选错 → 判定 is-bad 且提示正确答案",
      /is-bad/.test(verdictOf(w).cls) && verdictOf(w).text.indexOf("正确答案") >= 0,
      verdictOf(w).text);
    check("选择题：选错时错误项拿到 is-wrong", /is-wrong/.test(opts[0].className));
    check("选择题：选错时正确项同时被高亮", /is-correct/.test(opts[1].className));
  }

  /* ---------------- 打字填空 ---------------- */
  {
    const w = dom('<div class="ix-root" data-ix="typein" data-ix-mode="ask">' +
      '<div class="ix-kicker">填空</div>' +
      '<div class="ix-sent">水的化学式是 [[H2O]]，它由 [[氢|氢气]] 和氧组成</div>' +
      BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("填空：挂载成功", n === 1);
    const inputs = w.document.querySelectorAll(".ix-blank");
    check("填空：渲染出 2 个输入框", inputs.length === 2);
    check("填空：输入框有占位最小宽度（不泄露答案长度）",
      inputs[0].style.width !== "");

    inputs[0].value = "h2o";
    inputs[1].value = "氢";
    w.document.querySelector('[data-ix-act="check"]').click();
    check("填空：大小写/全角差异不影响判定",
      /is-ok/.test(verdictOf(w).cls), verdictOf(w).text);
    check("填空：判定后输入框只读", inputs[0].readOnly === true);
    check("填空：判定后正确框拿到 is-correct",
      /is-correct/.test(inputs[0].className));
  }
  {
    const w = dom('<div class="ix-root" data-ix="typein" data-ix-mode="ask">' +
      '<div class="ix-sent">答案是 [[h2o]]</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    const input = w.document.querySelector(".ix-blank");
    input.value = "h2o。";
    w.document.querySelector('[data-ix-act="check"]').click();
    check("填空：末尾多打一个句号仍判对", /is-ok/.test(verdictOf(w).cls),
      verdictOf(w).text);
  }
  {
    const w = dom('<div class="ix-root" data-ix="typein" data-ix-mode="ask">' +
      '<div class="ix-sent">答案是 [[mitochondria]]</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    w.document.querySelector(".ix-blank").value = "mitochondira";
    w.document.querySelector('[data-ix-act="check"]').click();
    check("填空：拼写换位 → 判为 is-near（黄灯而非红灯）",
      /is-near/.test(verdictOf(w).cls), verdictOf(w).text);
  }
  {
    const w = dom('<div class="ix-root" data-ix="typein" data-ix-mode="ask">' +
      '<div class="ix-sent">答案是 [[abc]]</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    w.document.querySelector(".ix-blank").value = "完全不沾边";
    w.document.querySelector('[data-ix-act="check"]').click();
    check("填空：答错 → is-bad 并给出正确答案",
      /is-bad/.test(verdictOf(w).cls) && verdictOf(w).text.indexOf("正确答案") >= 0,
      verdictOf(w).text);
  }
  {
    // 正反面联动：正面答完，背面必须能回放
    const w = dom('<div class="ix-root" data-ix="typein" data-ix-mode="ask">' +
      '<div class="ix-sent">水的化学式是 [[H2O]]</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    w.document.querySelector(".ix-blank").value = "CO2";
    w.document.querySelector('[data-ix-act="check"]').click();

    w.document.body.innerHTML = '<div class="ix-root" data-ix="typein" data-ix-mode="answer">' +
      '<div class="ix-sent">水的化学式是 [[H2O]]</div>' +
      '<div class="ix-verdict" hidden></div></div>';
    const n2 = w.IX.mountAll(w.document);
    const v = verdictOf(w);
    check("填空：背面重挂成功", n2 === 1);
    check("填空：背面用绿色揭示正确答案",
      w.document.querySelectorAll(".ix-reveal").length === 1);
    check("填空：背面回放了「你写了 CO2」",
      v.text.indexOf("CO2") >= 0 && /is-bad/.test(v.cls), v.text);
  }

  /* ---------------- 排序 ---------------- */
  {
    const w = dom('<div class="ix-root" data-ix="order" data-ix-mode="ask">' +
      '<div class="ix-kicker">排序</div>' +
      '<div class="ix-q">按时间排序</div>' +
      '<div class="ix-src">秦\n汉\n唐</div>' + BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("排序：挂载成功", n === 1);
    const list = w.document.querySelector(".ix-list");
    check("排序：渲染出 3 个条目", list.querySelectorAll(".ix-item").length === 3);

    function kids() {
      return Array.prototype.slice.call(list.querySelectorAll(".ix-item"));
    }
    check("排序：初始顺序被真正打乱过（不等于正确顺序）",
      kids().map(x => Number(x.getAttribute("data-idx"))).join(",") !== "0,1,2",
      kids().map(x => x.getAttribute("data-idx")).join(","));

    // 用「点一个 → 点目标位置」把顺序调正
    for (let target = 0; target < 3; target++) {
      if (Number(kids()[target].getAttribute("data-idx")) === target) continue;
      const p = kids().findIndex(x => Number(x.getAttribute("data-idx")) === target);
      kids()[p].click();
      kids()[target].click();
    }
    check("排序：点选移动后顺序正确",
      kids().map(x => Number(x.getAttribute("data-idx"))).join(",") === "0,1,2",
      kids().map(x => x.getAttribute("data-idx")).join(","));

    w.document.querySelector('[data-ix-act="check"]').click();
    check("排序：全对 → is-ok", /is-ok/.test(verdictOf(w).cls), verdictOf(w).text);
    check("排序：判定后每一项都变成 ✓",
      kids().every(x => x.querySelector(".ix-num").textContent === "✓"));
  }
  {
    const w = dom('<div class="ix-root" data-ix="order" data-ix-mode="ask">' +
      '<div class="ix-q">按时间排序</div>' +
      '<div class="ix-src">秦\n汉\n唐</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    w.document.querySelector('[data-ix-act="check"]').click();
    const v = verdictOf(w);
    const bad = /is-bad/.test(v.cls);
    // 初始必然是乱序（shuffleNotSame 保证），所以直接检查一定是错
    check("排序：不打乱就直接提交必然判错，且给出正确顺序",
      bad && v.text.indexOf("秦 → 汉 → 唐") >= 0, v.text);
    check("排序：判错时标 ✗",
      Array.prototype.some.call(
        w.document.querySelectorAll(".ix-item .ix-num"), e => e.textContent === "✗"));
  }

  /* ---------------- 配对 ---------------- */
  {
    const w = dom('<div class="ix-root" data-ix="match" data-ix-mode="ask">' +
      '<div class="ix-kicker">配对</div>' +
      '<div class="ix-q">把术语与释义配对</div>' +
      '<div class="ix-src">甲 :: A\n乙 :: B\n丙 :: C</div>' + BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("配对：挂载成功", n === 1);
    const cols = w.document.querySelectorAll(".ix-col");
    check("配对：渲染出左右两列", cols.length === 2);
    const left = cols[0].querySelectorAll(".ix-card");
    const right = cols[1].querySelectorAll(".ix-card");
    check("配对：每列 3 张卡片", left.length === 3 && right.length === 3);

    function byIdx(col, idx) {
      return Array.prototype.find.call(col.querySelectorAll(".ix-card"),
        el => Number(el.getAttribute("data-idx")) === idx);
    }
    // 故意把第 2 组配错
    byIdx(cols[0], 0).click();
    byIdx(cols[1], 0).click();
    byIdx(cols[0], 1).click();
    byIdx(cols[1], 2).click();
    byIdx(cols[0], 2).click();
    byIdx(cols[1], 1).click();
    check("配对：配对成功后挂上数字角标",
      byIdx(cols[0], 0).getAttribute("data-badge") === "1");
    check("配对：右侧同组拿到同一个角标",
      byIdx(cols[1], 0).getAttribute("data-badge") === "1");

    w.document.querySelector('[data-ix-act="check"]').click();
    const v = verdictOf(w);
    check("配对：2 对 1 错 → is-bad", /is-bad/.test(v.cls), v.text);
    check("配对：错的那组被标红，对的保持绿",
      /is-wrong/.test(byIdx(cols[0], 1).className) &&
      /is-correct/.test(byIdx(cols[0], 0).className));
    check("配对：给出了正确答案",
      v.text.indexOf("正确答案") >= 0 && v.text.indexOf("乙") >= 0, v.text);
  }
  {
    const w = dom('<div class="ix-root" data-ix="match" data-ix-mode="ask">' +
      '<div class="ix-q">配对</div>' +
      '<div class="ix-src">甲 :: A\n乙 :: B</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    const cols = w.document.querySelectorAll(".ix-col");
    function byIdx2(col, idx) {
      return Array.prototype.find.call(col.querySelectorAll(".ix-card"),
        el => Number(el.getAttribute("data-idx")) === idx);
    }
    byIdx2(cols[0], 0).click();
    byIdx2(cols[1], 0).click();
    byIdx2(cols[0], 1).click();
    byIdx2(cols[1], 1).click();
    w.document.querySelector('[data-ix-act="check"]').click();
    check("配对：全对 → is-ok", /is-ok/.test(verdictOf(w).cls), verdictOf(w).text);

    w.document.querySelector('[data-ix-act="reset"]').click();
    // 重做是「还原 DOM 再重挂」，所以旧节点已经脱离文档，必须重新查询
    const colsAfter = w.document.querySelectorAll(".ix-col");
    const leftAfter = Array.prototype.find.call(
      colsAfter[0].querySelectorAll(".ix-card"),
      el => Number(el.getAttribute("data-idx")) === 0);
    check("配对：重做后角标清空", !leftAfter.getAttribute("data-badge"));
    check("配对：重做后卡片恢复可点（无 is-correct 残留）",
      !/is-correct/.test(leftAfter.className) && !/is-locked/.test(
        w.document.querySelector(".ix-root").className));
  }

  /* ---------------- 降级与容错 ---------------- */
  {
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div><div class="ix-src"></div>' + BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("容错：选项为空时不崩、给出可读提示",
      n === 1 && verdictOf(w).text.indexOf("没有选项数据") >= 0, verdictOf(w).text);
  }
  {
    const w = dom('<div class="ix-root" data-ix="order" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div><div class="ix-src">只有一个</div>' + BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("容错：排序条目不足 2 个时给出提示",
      n === 1 && verdictOf(w).text.indexOf("至少需要 2 个") >= 0, verdictOf(w).text);
  }
  {
    const w = dom('<div class="ix-root" data-ix="typein" data-ix-mode="ask">' +
      '<div class="ix-sent">这句话没有挖空</div>' + BAR + "</div>");
    const n = w.IX.mountAll(w.document);
    check("容错：填空题没有 [[ ]] 时给出提示",
      n === 1 && verdictOf(w).text.indexOf("挖空") >= 0, verdictOf(w).text);
  }
  {
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div><div class="ix-src">甲\n乙\n丙</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    w.document.querySelector('[data-ix-act="check"]').click();
    check("容错：未标注正确项时如实告知（不猜）",
      verdictOf(w).text.indexOf("没有标注正确答案") >= 0, verdictOf(w).text);
  }
  {
    // Anki 端触发路径：模板末尾的内联 <script> 同步执行时，
    // 卡片 DOM 已经在文档里了，ix.js 末尾的 autoInit 应当自己把它挂上。
    const w = domAnki('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div><div class="ix-src">甲\n*乙</div>' + BAR + "</div>");
    if (w.document.readyState === "loading") {
      // 真实浏览器里，模板末尾的内联 script 执行时文档仍在解析中
      // （readyState === "loading"），运行时会把挂载挂到 DOMContentLoaded 上。
      // jsdom 的文档解析是同步完成的，这里手动补一次事件，忠实还原那条时序。
      w.document.dispatchEvent(new w.Event("DOMContentLoaded"));
    }
    const root = w.document.querySelector(".ix-root");
    check("Anki 路径：脚本加载即自动挂载（无需外部调用）",
      root.getAttribute("data-ix-ready") === "1",
      "ready=" + root.getAttribute("data-ix-ready"));
    check("Anki 路径：自动挂载后选项已建好",
      w.document.querySelectorAll(".ix-opt").length === 2);
  }
  {
    const w = dom('<div class="ix-root" data-ix="unknown-type">x</div>');
    const n = w.IX.mountAll(w.document);
    check("容错：未知题型直接跳过，不抛异常", n === 0);
  }
  {
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div><div class="ix-src">甲\n*乙</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    const n2 = w.IX.mountAll(w.document);
    check("幂等：重复 mountAll 不会重复挂载", n2 === 0, "second=" + n2);
    check("幂等：选项数量没有被翻倍",
      w.document.querySelectorAll(".ix-opt").length === 2);
  }
  {
    // 换行只以裸 \n 形式存在（宿主没转 <br>）时也必须解析正确
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div><div class="ix-src">甲\n乙\n*丙</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    check("兼容：裸换行（未转 <br>）也能正确切分选项",
      w.document.querySelectorAll(".ix-opt").length === 3);
  }
  {
    // Anki 会把字段换行渲染成 <br>——这条是 Anki 端的真实形态
    const w = dom('<div class="ix-root" data-ix="choice" data-ix-mode="ask">' +
      '<div class="ix-q">Q</div>' +
      '<div class="ix-src">甲<br>乙<br>*丙</div>' + BAR + "</div>");
    w.IX.mountAll(w.document);
    const opts = w.document.querySelectorAll(".ix-opt");
    check("兼容：<br> 换行（Anki 真实形态）也能正确切分",
      opts.length === 3 && opts[2].querySelector(".ix-opt-txt").textContent === "丙",
      "count=" + opts.length);
  }
}

/* ======================================================================
   汇总
   ====================================================================== */

console.log("-".repeat(78));
console.log("通过 %d 项，失败 %d 项，跳过 %d 项",
  PASSED.length, FAILED.length, SKIPPED.length);
if (FAILED.length) {
  console.log("失败清单：");
  FAILED.forEach(f => console.log("   · " + f));
  process.exit(1);
}
console.log("全部通过");
