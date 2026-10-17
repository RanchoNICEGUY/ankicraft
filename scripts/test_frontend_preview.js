#!/usr/bin/env node
/**
 * 前端预览渲染冒烟测试。
 *
 * 为什么需要：`node --check` 只验语法，验不出「函数跑起来抛异常」。
 * 而模板预览是硬编码分支（每个模板一套 if），加模板时最容易漏改——
 * 漏了就是用户点一下模板卡片，整块预览白屏。
 *
 * 做法：给 app.js 造一套最小 DOM 桩，在 vm 里加载它，
 * 然后把 state / buildFrontHtml / buildBackHtml 导出来逐个模板真跑一遍。
 * 因为 app.js 顶层只有一句 document.addEventListener，所以这招可行。
 *
 * 跑法：node scripts/test_frontend_preview.js
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");
const APP_JS = path.join(ROOT, "static", "app.js");

// ---------- 最小 DOM 桩 ----------
// 元素桩要支持 appendChild / querySelectorAll(".tpl-item") / classList，
// 模板网格的过滤测试得靠它真跑一遍 renderTemplateGrid。
function makeElement() {
  const classes = new Set();
  const node = {
    style: {}, dataset: {}, className: "", value: "",
    textContent: "",
    children: [], childNodes: [], nodes: [],
    addEventListener: () => {}, removeChild: () => {}, remove: () => {},
    setAttribute: () => {}, getAttribute: () => null,
    querySelector: () => null,
    appendChild(c) { node.children.push(c); return c; },
    querySelectorAll(sel) {
      if (sel === ".tpl-item") {
        return node.children.filter((c) => String(c.className).indexOf("tpl-item") >= 0);
      }
      return [];
    },
  };
  // innerHTML 要真清子节点：renderTemplateGrid 靠 `grid.innerHTML = ""` 重建网格，
  // 桩里只存字符串的话，旧项会一直堆着，过滤测试就永远是假绿。
  let html = "";
  Object.defineProperty(node, "innerHTML", {
    get: () => html,
    set: (v) => { html = String(v); if (html === "") node.children.length = 0; },
    enumerable: true,
  });
  node.classList = {
    add: (c) => classes.add(c),
    remove: (c) => classes.delete(c),
    contains: (c) => classes.has(c),
    toggle: (c, on) => {
      const want = on === undefined ? !classes.has(c) : !!on;
      if (want) classes.add(c); else classes.delete(c);
      return want;
    },
  };
  return node;
}

function makeStub() {
  const noop = () => {};
  const el = makeElement;
  const registry = {};
  const document = {
    addEventListener: noop,
    removeEventListener: noop,
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementById: (id) => registry[id] || null,
    createElement: el,
    body: el(),
    documentElement: el(),
    readyState: "complete",
    _registry: registry,
  };
  class ResponseStub {
    constructor(body, init) { this._b = body; this.status = (init && init.status) || 200; this.ok = this.status < 400; }
    json() { return Promise.resolve(JSON.parse(this._b)); }
    text() { return Promise.resolve(String(this._b)); }
    blob() { return Promise.resolve({}); }
  }
  class HeadersStub { constructor() {} get() { return null; } set() {} }
  const storage = {};
  return {
    document,
    window: { addEventListener: noop, matchMedia: () => ({ matches: false, addEventListener: noop }), open: noop, location: { href: "http://x/" } },
    navigator: { userAgent: "node", language: "zh-CN", languages: ["zh-CN"], clipboard: { writeText: () => Promise.resolve() } },
    location: { href: "http://x/", search: "", hash: "", pathname: "/", replace: noop, reload: noop },
    localStorage: {
      getItem: (k) => (k in storage ? storage[k] : null),
      setItem: (k, v) => { storage[k] = String(v); },
      removeItem: (k) => { delete storage[k]; },
      clear: () => { for (const k of Object.keys(storage)) delete storage[k]; },
    },
    sessionStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    fetch: () => Promise.reject(new Error("network disabled in test")),
    Response: ResponseStub,
    Headers: HeadersStub,
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    setTimeout, clearTimeout, setInterval, clearInterval,
    requestAnimationFrame: (cb) => setTimeout(() => cb(Date.now()), 0),
    cancelAnimationFrame: clearTimeout,
    console,
    alert: noop, confirm: () => true,
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
    performance: { now: () => Date.now() },
    Blob: class { constructor() {} },
    URL: { createObjectURL: () => "blob:x", revokeObjectURL: noop },
    CanvasRenderingContext2D: class {},
    Image: class { constructor() { this.onload = null; } },
    Notification: class { static requestPermission() { return Promise.resolve("granted"); } },
    MutationObserver: class { observe() {} disconnect() {} },
    HTMLCanvasElement: class {},
  };
}

// ---------- 加载 ----------
const src = fs.readFileSync(APP_JS, "utf8");
const EXPORT = `
;globalThis.__T = { state, TEMPLATES_META, buildFrontHtml, buildBackHtml,
  getTplClass, isPrettifyTemplate, prettifyTheme, escapeHtml,
  setTemplate, TEMPLATES_BY_ID: ({}),
  renderTemplateGrid, templatesForType, templateSupportsType,
  defaultTemplateFor, templateForTypeSwitch, setCardType, selectTemplate,
  IX_TEMPLATE_BY_TYPE, CARD_TYPE_LABEL,
  listIds: () => TEMPLATES_META.map(t => t.id) };
`;

const sandbox = makeStub();
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

const results = [];
function check(name, cond, detail) {
  results.push(!!cond);
  console.log("   " + name.padEnd(52) + " " + (cond ? "PASS" : "FAIL") + "  " + (detail || ""));
}

let T;
try {
  vm.runInContext(src + EXPORT, sandbox, { filename: "app.js", timeout: 10000 });
  T = sandbox.__T;
} catch (e) {
  console.error("❌ app.js 加载失败：" + e.message);
  process.exit(1);
}

console.log("== 前端预览渲染冒烟 ==");

const ids = T.listIds();
console.log("   前端模板数：" + ids.length + " -> " + ids.join(", "));

// 每个模板都要在前端有元数据，否则用户根本选不到
const EXPECT_BACKEND = [
  "modern_qa", "elegant_vocab", "cloze_highlight",
  "prettify_minimal", "prettify_nord", "prettify_dracula", "prettify_cloze",
];
for (const id of EXPECT_BACKEND) {
  check("模板元数据存在：" + id, ids.indexOf(id) >= 0);
}

// 一张带词典的卡，把所有渲染分支都踩到
const card = {
  front: "ubiquitous",
  back: "adj. 无处不在的，普遍存在的",
  phonetic: "/juːˈbɪkwɪtəs/",
  pos: "adj.",
  example: "Smartphones are ubiquitous in modern life.",
  dict_html: '<div class="dict-entry"><div class="de-head"><span class="de-source">ECDICT</span></div></div>',
  dict_verified: true,
};
// 挖空卡
const clozeCard = {
  front: "债权人转让债权的，应当通知债务人。未经{{c1::通知}}，该转让对债务人{{c2::不发生效力}}。",
  back: "《民法典》第 546 条",
  dict_html: "",
};

for (const id of ids) {
  T.state.templateId = id;
  T.state.cards = [card];
  let f = null, b = null, err = "";
  try {
    f = T.buildFrontHtml(id === "prettify_cloze" || id === "cloze_highlight" ? clozeCard : card);
    b = T.buildBackHtml(id === "prettify_cloze" || id === "cloze_highlight" ? clozeCard : card);
  } catch (e) {
    err = e.name + ": " + e.message;
  }
  check(id + " 正反面渲染不抛异常", !err, err);
  check(id + " getTplClass 有返回", !!T.getTplClass(), "");

  // 模板缩略图
  const meta = T.TEMPLATES_META.find((t) => t.id === id);
  let pv = "";
  try { pv = meta.renderPreview(); } catch (e) { err = e.message; }
  check(id + " 缩略图渲染不抛异常", pv.indexOf("<div") >= 0, err);

  // 含词典的卡必须把词典 HTML 注入背面（原样注入，不得转义）
  if (id !== "prettify_cloze" && id !== "cloze_highlight") {
    check(id + " 背面注入词典块", b.indexOf("dict-entry") >= 0);
  }
}

// prettify 专属断言
const pf = ["prettify_minimal", "prettify_nord", "prettify_dracula", "prettify_cloze"];
for (const id of pf) {
  T.state.templateId = id;
  check(id + " 使用 tpl-prettify 样式类",
        T.isPrettifyTemplate() === true && T.getTplClass() === "tpl-prettify");
}
T.state.templateId = "prettify_dracula";
check("prettify 主题识别 dracula", T.prettifyTheme() === "dracula");
T.state.templateId = "prettify_nord";
check("prettify 主题识别 nord", T.prettifyTheme() === "nord");
T.state.templateId = "prettify_minimal";
check("prettify 主题识别 minimal", T.prettifyTheme() === "minimal");
T.state.templateId = "prettify_cloze";
check("prettify_cloze 正面用遮罩而非明示", T.buildFrontHtml(clozeCard).indexOf("pf-cloze--masked") >= 0);
check("prettify_cloze 背面揭示答案", T.buildBackHtml(clozeCard).indexOf("pf-cloze") >= 0);
check("prettify 卡片含 MIT 署名", T.buildBackHtml(card).indexOf("Prettify") >= 0);

// 非 prettify 模板不该被误判
T.state.templateId = "modern_qa";
check("modern_qa 未被误判为 prettify", T.isPrettifyTemplate() === false && T.getTplClass() === "tpl-modern");

/* ============================================================
 * 模板网格按卡片类型过滤
 * ------------------------------------------------------------
 * 用户诉求原话：「上面选择了什么，下面只会出现适合的，
 * 比如 Q&A 就不要显示什么互动选项了」。
 * 模板是绑字段结构的，串类型会导出空卡，而且是**静默**的。
 * ============================================================ */
console.log("== 模板网格按卡片类型过滤 ==");

const CARD_TYPES = ["qa", "vocab", "cloze", "choice", "typein", "order", "match"];
const IX_BY_TYPE = { choice: "interactive_choice", typein: "interactive_typein",
                     order: "interactive_order", match: "interactive_match" };

let missing = T.TEMPLATES_META.filter((t) => !Array.isArray(t.types) || !t.types.length).map((t) => t.id);
check("每套模板都声明了适用卡片类型", missing.length === 0, missing.join(","));

let badTypes = [];
for (const t of T.TEMPLATES_META) {
  for (const ty of (t.types || [])) if (CARD_TYPES.indexOf(ty) < 0) badTypes.push(t.id + ":" + ty);
}
check("types 只含合法卡片类型", badTypes.length === 0, badTypes.join(","));

let empties = CARD_TYPES.filter((ty) => T.templatesForType(ty).length === 0);
check("每种卡片类型都至少有一套模板", empties.length === 0, empties.join(","));

// 孤儿模板：没被任何类型引用 → 用户永远看不到它
const referenced = new Set();
T.TEMPLATES_META.forEach((t) => (t.types || []).forEach(() => referenced.add(t.id)));
const orphans = T.TEMPLATES_META.filter((t) => !referenced.has(t.id)).map((t) => t.id);
check("没有永不展示的孤儿模板", orphans.length === 0, orphans.join(","));

const qaList = T.templatesForType("qa").map((t) => t.id);
check("问答卡下不含互动模板", qaList.every((id) => id.indexOf("interactive_") !== 0), qaList.join(","));
check("问答卡下不含填空模板",
      qaList.indexOf("cloze_highlight") < 0 && qaList.indexOf("prettify_cloze") < 0, qaList.join(","));

const clozeList = T.templatesForType("cloze").map((t) => t.id);
check("填空卡只给 cloze 系模板（字段是 Text 不是 Front）",
      clozeList.length > 0 && clozeList.every((id) => id === "cloze_highlight" || id === "prettify_cloze"),
      clozeList.join(","));

const vocabList = T.templatesForType("vocab").map((t) => t.id);
check("词汇卡只给带音标/词性字段的模板",
      vocabList.length === 1 && vocabList[0] === "elegant_vocab", vocabList.join(","));

// 互动模板与卡片类型必须一一对应（多一个少一个都是 bug）
for (const ty of Object.keys(IX_BY_TYPE)) {
  const list = T.templatesForType(ty).map((t) => t.id);
  check("「" + ty + "」只关联它自己的互动模板",
        list.length === 1 && list[0] === IX_BY_TYPE[ty], list.join(","));
}

// ---------- 真跑一遍 renderTemplateGrid ----------
const grid = sandbox.document.createElement("div");
sandbox.document._registry["template-grid"] = grid;
const filterNote = sandbox.document.createElement("p");
sandbox.document._registry["tpl-filter-note"] = filterNote;

T.state.cards = [];               // 清空，避免重绘卡片区碰到别的 DOM
T.setCardType("qa");
let gridIds = grid.children.map((c) => c.dataset.tplId);
check("网格渲染出问答卡的全部模板",
      gridIds.length === T.templatesForType("qa").length && gridIds.indexOf("prettify_dracula") >= 0,
      gridIds.join(","));
check("网格里没有互动模板", gridIds.every((id) => id.indexOf("interactive_") !== 0), gridIds.join(","));
check("筛选说明指向当前卡片类型", String(filterNote.textContent).indexOf("问答卡") >= 0, filterNote.textContent);

T.setCardType("choice");
gridIds = grid.children.map((c) => c.dataset.tplId);
check("切到选择题后网格只剩互动选择题",
      gridIds.length === 1 && gridIds[0] === "interactive_choice", gridIds.join(","));
check("模板自动跟到互动选择题", T.state.templateId === "interactive_choice", T.state.templateId);

T.setCardType("vocab");
gridIds = grid.children.map((c) => c.dataset.tplId);
check("词汇卡只剩学术雅致", gridIds.length === 1 && gridIds[0] === "elegant_vocab", gridIds.join(","));
check("data-count 写对（CSS 靠它收列数，避免半排空白）",
      String(grid.dataset.count) === "1", grid.dataset.count);

// 记忆：在问答卡下挑了 Prettify 暗夜，去词汇卡转一圈回来不该被冲掉
T.setCardType("qa");
T.selectTemplate("prettify_dracula");
check("选中模板被记住", T.state.templateId === "prettify_dracula", T.state.templateId);
T.setCardType("vocab");
T.setCardType("qa");
check("切回问答卡后仍记得 Prettify 暗夜", T.state.templateId === "prettify_dracula", T.state.templateId);

// 点一套「别的类型」的模板，卡片类型药丸也得跟着切，否则药丸与模板割裂
T.setCardType("cloze");
T.selectTemplate("interactive_match");
check("选中配对模板时类型自动切到配对题",
      T.state.cardType === "match" && T.state.templateId === "interactive_match",
      T.state.cardType + " / " + T.state.templateId);

// 反查生效后，网格里应当只有配对题那一套
gridIds = grid.children.map((c) => c.dataset.tplId);
check("切类型后网格同步重建",
      gridIds.length === 1 && gridIds[0] === "interactive_match", gridIds.join(","));

// 记忆不能串类型：切到配对题时选的那套模板，不该被记到「问答卡」名下，
// 否则切回问答卡会翻出一套本不属于它的模板。
T.setCardType("qa");
const qaMemo = T.state.tplMemory["qa"];
check("问答卡记忆未被别的类型污染",
      !qaMemo || T.templateSupportsType(qaMemo, "qa"), String(qaMemo));

/* ============================================================
 * index.html / style.css 契约
 * ------------------------------------------------------------
 * 上面那些断言用的是**同一个 id 字符串**去塞 DOM 桩，
 * 两边一起拼错照样全绿。所以必须回到真文件里核一遍。
 * ============================================================ */
console.log("== 真实文件契约 ==");

const html = fs.readFileSync(path.join(ROOT, "static", "index.html"), "utf8");
const css = fs.readFileSync(path.join(ROOT, "static", "style.css"), "utf8");

for (const id of ["template-grid", "tpl-filter-note", "card-type", "card-type-note"]) {
  check("index.html 里存在 #" + id, html.indexOf('id="' + id + '"') >= 0);
}

// 药丸的 data-value 必须和 JS 的卡片类型表一模一样：
// HTML 加了新题型而 TEMPLATES_META 没声明 types，用户点进去就是空面板。
const ctBlock = html.slice(html.indexOf('id="card-type"'));
const pillValues = [...ctBlock.slice(0, ctBlock.indexOf("</div>")).matchAll(/data-value="([a-z]+)"/g)]
  .map((m) => m[1]);
check("卡片类型药丸与 JS 卡片类型表一致",
      pillValues.slice().sort().join(",") === CARD_TYPES.slice().sort().join(","),
      pillValues.join(","));
check("每个药丸都有中文名（筛选说明要用）",
      pillValues.every((v) => !!T.CARD_TYPE_LABEL[v]), pillValues.join(","));

check("style.css 有按数量收列数的规则",
      css.indexOf('.template-selector[data-count="1"]') >= 0 &&
      css.indexOf('.template-selector[data-count="2"]') >= 0);
check("style.css 有筛选说明的样式", css.indexOf(".tpl-filter-note") >= 0);

console.log("-".repeat(76));
const failed = results.filter((x) => !x).length;
if (failed === 0) {
  console.log("全部 " + results.length + " 项通过");
  process.exit(0);
}
console.log(failed + " 项失败");
process.exit(1);
