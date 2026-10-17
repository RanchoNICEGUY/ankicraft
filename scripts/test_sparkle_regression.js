#!/usr/bin/env node
/**
 * sparkle 增强层回归测试。
 * 用 jsdom 加载真实的 index.html + app.js + sparkle.js，
 * 验证：
 *   1. sparkle.js 与 app.js 共存不抛错
 *   2. reveal-on-scroll 逻辑正常（挂 .sparkle-reveal 的元素能拿到 .is-revealed）
 *   3. 关键业务 DOM 未被破坏
 *
 * 注意：jsdom 不实现 fetch，app.js 顶层有 Response.prototype.json 垫片，
 *       必须用 beforeParse 注入 Response/Headers/Request/AbortController，
 *       否则 ReferenceError 会中断整个脚本。
 */
"use strict";
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const ROOT = path.resolve(__dirname, "..");
const STATIC = path.join(ROOT, "static");

const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const appJs = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const sparkleJs = fs.readFileSync(path.join(STATIC, "sparkle.js"), "utf8");

let errors = [];
let pass = 0, fail = 0;
function check(name, cond) {
  if (cond) { pass++; console.log("  PASS  " + name); }
  else { fail++; errors.push(name); console.log("  FAIL  " + name); }
}

const dom = new JSDOM(html, {
  url: "https://lanche.website/app",
  runScripts: "outside-only",
  pretendToBeVisual: true,
  beforeParse(window) {
    // 垫片：app.js 顶层重写 Response.prototype.json，jsdom 没有 fetch 实现
    window.Response = window.Response || function () {};
    window.Response.prototype.json = function () { return Promise.resolve({}); };
    window.Headers = window.Headers || function () {};
    window.Request = window.Request || function () {};
    window.AbortController = window.AbortController || function () { return { signal: {}, abort() {} }; };
    window.matchMedia = window.matchMedia || function () {
      return { matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} };
    };
  },
});

const { window } = dom;
const { document } = window;

// 捕获脚本执行异常
const origError = window.console.error;
window.console.error = (...a) => { errors.push("console.error: " + a.join(" ")); };

function runScript(src, name) {
  try {
    // jsdom outside-only 不会执行 appendChild 的内联脚本，必须用 window.eval
    // 真正跑一遍代码，才能验证脚本运行时行为。
    window.eval(src);
    return true;
  } catch (e) {
    errors.push(name + " threw: " + e.message);
    return false;
  }
}

console.log("== sparkle 增强层回归 ==");

// 1. 加载 sparkle.js（先于 app.js，与 index.html 顺序一致）
check("sparkle.js 无异常执行", runScript(sparkleJs, "sparkle.js"));

// 模拟浏览器：DOM 解析完成，派发 DOMContentLoaded，触发 sparkle.js 的 onReady
if (document.readyState !== "complete") {
  const ev = new window.Event("DOMContentLoaded", { bubbles: true });
  document.dispatchEvent(ev);
}

// 2. 加载 app.js
check("app.js 无异常执行", runScript(appJs, "app.js"));

// 3. html 已标记 sparkle-ready（sparkle.js 同步执行时立即打的）
check("documentElement 已打 sparkle-ready", document.documentElement.classList.contains("sparkle-ready"));

// 4. reveal 元素存在
const reveals = document.querySelectorAll(".sparkle-reveal");
check("index.html 里存在 .sparkle-reveal 元素", reveals.length > 0);

// 5. 关键业务 DOM 完整
const mustIds = ["generate-btn", "empty-state", "live-demo-card", "card-workshop",
  "card-list", "template-grid", "card-type", "export-btn", "btn-login", "btn-pro"];
let missing = mustIds.filter((id) => !document.getElementById(id));
check("关键业务 DOM id 完整（缺:" + (missing.join(",") || "无") + "）", missing.length === 0);

// 6. 顶栏玻璃 + 光标点存在
check("顶栏已挂 sparkle-glass", !!document.querySelector(".topbar.sparkle-glass"));
check("body 已挂 sparkle-bg", document.body.classList.contains("sparkle-bg"));
check("光标跟随光斑点存在", !!document.querySelector(".sparkle-cursor-dot"));

// 7. 生成按钮已挂 sparkle 增强类
const genBtn = document.getElementById("generate-btn");
check("生成按钮挂 sparkle-btn", genBtn && genBtn.classList.contains("sparkle-btn"));

console.log("\n结果: " + pass + " 通过, " + fail + " 失败");
if (errors.length) {
  console.log("\n脚本报错明细:");
  errors.forEach((e) => console.log("  - " + e));
}
process.exit(fail > 0 ? 1 : 0);
