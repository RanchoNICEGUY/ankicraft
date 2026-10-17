#!/usr/bin/env node
/**
 * F-01 回归：拆卡方案确认弹窗必须真的可点。
 *
 * 为什么需要这条测试：
 *   handleGenerate() 会先显示全屏加载遮罩 `.gen-fullscreen-overlay`（z-index 99999），
 *   再 await showPlanConfirm()。而方案弹窗用的是 `.modal-overlay`（z-index 1000）。
 *   层级一高一低，遮罩就把弹窗盖死了 —— 用户点不到「确认/跳过」，
 *   Promise 永不 resolve，真正的生成请求从头到尾没发出去。
 *   现象是「已用 N 秒」一直涨、进度停在 96%（前端爬升上限）。
 *
 * 这条测试盯的不是「有没有写对某行代码」，而是**行为**：
 *   在方案弹窗出现的那一刻，加载遮罩必须已经隐藏。
 *   （jsdom 没有布局引擎，getBoundingClientRect 全为 0，也不实现
 *     elementFromPoint，所以「层级遮挡」这一层由真实 Chrome 脚本验证 ——
 *     见 scripts/check_plan_modal_zindex.sh。）
 *
 * 两层验证的分工：
 *   · 本脚本（jsdom）：流程行为 —— 遮罩状态、接口调用次数、请求是否真发出。
 *   · Chrome 脚本：渲染层级 —— 确认按钮是否真的没被遮罩盖住。
 *
 * 前提：F-02 之后「方案确认弹窗」由工具页开关 #preview-plan-check 控制（默认关）。
 *       本测试内部会显式打开该开关，模拟用户启用此功能后的路径。
 *
 * 跑法：node scripts/test_plan_modal_fix.js
 */
"use strict";
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const ROOT = path.resolve(__dirname, "..");
const STATIC = path.join(ROOT, "static");

const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const appJs = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");

let pass = 0, fail = 0;
const failures = [];
function check(name, cond, detail) {
  if (cond) { pass++; console.log("  PASS  " + name + (detail ? "  " + detail : "")); }
  else { fail++; failures.push(name); console.log("  FAIL  " + name + (detail ? "  " + detail : "")); }
}

const dom = new JSDOM(html, {
  url: "https://lanche.website/app",
  runScripts: "outside-only",
  pretendToBeVisual: true,
  beforeParse(window) {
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

window.console.error = () => {};
window.console.warn = () => {};

// ---- fetch 桩：plan 返回一个方案；stream 立即结束，避免测试挂住 ----
let planFetchCount = 0;
let streamFetchCount = 0;
window.fetch = function (url) {
  if (String(url).indexOf("/api/generate/plan") >= 0) {
    planFetchCount++;
    return Promise.resolve({
      ok: true, status: 200,
      json: () => Promise.resolve({
        ok: true,
        plan: { doc_kind: "测试材料", total: 5, points: ["考点一"], samples: [{ front: "问", back: "答" }] },
      }),
    });
  }
  if (String(url).indexOf("/api/generate/stream") >= 0) {
    streamFetchCount++;
    return Promise.resolve({
      ok: true, status: 200,
      headers: { get: () => "" },
      body: { getReader: () => ({ read: () => Promise.resolve({ done: true, value: undefined }) }) },
    });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
};

// ---- 加载 app.js，并把 handleGenerate 导出来 ----
const EXPORT = "\n;window.__T = { handleGenerate, state };\n";
try {
  window.eval(appJs + EXPORT);
} catch (e) {
  console.error("app.js 加载失败：" + e.message);
  process.exit(1);
}
const T = window.__T;

console.log("== F-01 拆卡方案弹窗可点性回归 ==");

// ---- 准备输入 ----
const input = document.getElementById("input-text");
input.value = "测试材料：间隔重复原理";
if (T.state) { T.state.uploadedFile = null; T.state.cardType = "qa"; }

// 🔴 F-02 之后「生成前确认」改为工具页开关 #preview-plan-check，默认关闭。
//    本测试要验的是「弹窗可点」这条路径，故显式打开开关；
//    否则 handleGenerate() 会直接进入正式生成，弹窗永不出现（曾是误报来源）。
const previewChk = document.getElementById("preview-plan-check");
if (previewChk) previewChk.checked = true;

const loading = document.getElementById("loading");
const planModal = document.getElementById("plan-modal");
const confirmBtn = document.getElementById("plan-confirm");

// 记录弹窗出现那一刻的遮罩状态
let maskAtPlanShow = null;
let modalVisibleObserved = false;

const generatePromise = T.handleGenerate();

// 轮询等待方案弹窗出现（showPlanConfirm 会把 display 设为 flex）
const poll = setInterval(() => {
  if (planModal && planModal.style.display === "flex" && !modalVisibleObserved) {
    modalVisibleObserved = true;
    maskAtPlanShow = loading.style.display;

    // 核心断言：弹窗出现时，加载遮罩必须是隐藏的。
    // 这是 F-01 的修复实质 —— 遮罩只要还在，它 99999 的层级就必然盖住弹窗，
    // 用户点不到按钮，流程就死在 await showPlanConfirm() 上。
    check("弹窗出现时加载遮罩已隐藏", loading.style.display === "none",
      "display=" + String(loading.style.display));

    // 模拟用户点击「确认，开始生成」，让流程继续
    try { confirmBtn.click(); } catch (e) { /* 事件派发失败仅记录 */ }
  }
}, 5);

// ---- 收尾 ----
generatePromise.then(() => {
  clearInterval(poll);
  check("方案弹窗已出现（说明流程走到了确认环节）", modalVisibleObserved);
  check("方案接口被调用且仅一次", planFetchCount === 1, "count=" + planFetchCount);
  check("用户确认后，真正的生成请求已发出", streamFetchCount === 1, "count=" + streamFetchCount);

  console.log("\n结果: " + pass + " 通过, " + fail + " 失败");
  if (failures.length) {
    console.log("\n失败项:");
    failures.forEach((f) => console.log("  - " + f));
  }
  process.exit(fail > 0 ? 1 : 0);
}).catch((e) => {
  clearInterval(poll);
  console.log("  FAIL  handleGenerate 抛出异常: " + e.message);
  console.log("\n结果: " + pass + " 通过, " + (fail + 1) + " 失败");
  process.exit(1);
});
