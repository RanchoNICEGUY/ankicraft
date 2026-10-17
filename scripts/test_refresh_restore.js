#!/usr/bin/env node
/**
 * 刷新恢复回归：页面加载时若有未完成任务，必须从云端把卡片捞回来。
 *
 * 背景：用户反馈「生成到一半卡住，一刷新就全没了」。
 * 根因之一：`ankicraft_active_task_id` 只被 setItem/removeItem，从未 getItem，
 * 刷新后前端完全不知道该去 `/api/generate/task/{id}` 恢复任务。
 *
 * 这条测试盯行为（jsdom 层）：
 *   localStorage 里存在 task_id → restoreActiveTask 被调用 →
 *   走 pollTaskUntilDone 打 `/api/generate/task/{id}` →
 *   拿到 done 任务 → applyGeneratedResult 把卡片渲染进工作台。
 *
 * 注意：pollTaskUntilDone 首次轮询前有 1500ms 延时，测试需等待约 2 秒。
 * 跑法：node scripts/test_refresh_restore.js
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

// ---- 预置一个「未完成任务」到 localStorage ----
window.localStorage.setItem("ankicraft_active_task_id", "task_test_restore_123");

// ---- fetch 桩：/api/generate/task/{id} 返回一个已完成任务 ----
let taskFetchCount = 0;
const DONE_TASK = {
  task_id: "task_test_restore_123",
  status: "done",
  percent: 100,
  message: "并发制卡全部完成！共提炼 3 张高质量卡片",
  cards_count: 3,
  cards: [
    { front: "apple", back: "苹果" },
    { front: "banana", back: "香蕉" },
    { front: "cherry", back: "樱桃" },
  ],
  quality: { ok: true },
  deck_title: "测试词汇",
  quota: 97,
  cost: 3,
  tokens: 120,
  anon: false,
  error: null,
};
window.fetch = function (url) {
  if (String(url).indexOf("/api/generate/task/") >= 0) {
    taskFetchCount++;
    return Promise.resolve({
      ok: true, status: 200,
      json: () => Promise.resolve(DONE_TASK),
    });
  }
  // 其它接口（quota、announcements 等）静默返回空
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
};

// ---- 加载 app.js，导出 restoreActiveTask / applyGeneratedResult / state ----
const EXPORT = "\n;window.__T = { restoreActiveTask, applyGeneratedResult, state };\n";
try {
  window.eval(appJs + EXPORT);
} catch (e) {
  console.error("app.js 加载失败：" + e.message);
  process.exit(1);
}
const T = window.__T;

console.log("== 刷新恢复回归（一刷新就全没了的修复验证） ==");

(async () => {
  // 直接调 restoreActiveTask（等价于 DOMContentLoaded 触发）
  await T.restoreActiveTask();

  // 断言 1：确实打了任务恢复接口
  check("页面加载后调用了 /api/generate/task/{id} 恢复接口", taskFetchCount >= 1,
    "count=" + taskFetchCount);

  // 断言 2：卡片已恢复到 state
  check("卡片恢复到 state.cards（3 张）",
    T.state && T.state.cards && T.state.cards.length === 3,
    "len=" + (T.state && T.state.cards ? T.state.cards.length : 0));

  // 断言 3：积分余额已同步（quota=97）
  check("积分余额已同步（quota=97）",
    T.state && T.state.quota === 97,
    "quota=" + (T.state ? T.state.quota : undefined));

  // 断言 4：工作台已切换为可见（empty-state 隐藏、card-workshop 显示）
  const emptyState = document.getElementById("empty-state");
  const workshop = document.getElementById("card-workshop");
  check("工作台已切换可见",
    emptyState && emptyState.style.display === "none" &&
    workshop && workshop.style.display === "flex",
    "empty=" + (emptyState ? emptyState.style.display : "?") +
    " workshop=" + (workshop ? workshop.style.display : "?"));

  // 断言 5：恢复完成后 task_id 已从 localStorage 清除（防止下次误恢复）
  check("恢复完成后 task_id 已清除",
    window.localStorage.getItem("ankicraft_active_task_id") === null ||
    window.localStorage.getItem("ankicraft_active_task_id") === "",
    "残留=" + window.localStorage.getItem("ankicraft_active_task_id"));

  // 断言 6：卡片列表 DOM 已渲染出 3 个 .card-item
  const cardItems = document.querySelectorAll(".card-item");
  check("卡片 DOM 已渲染（3 个 .card-item）", cardItems.length === 3,
    "count=" + cardItems.length);

  console.log("\n结果: " + pass + " 通过, " + fail + " 失败");
  if (failures.length) {
    console.log("\n失败项:");
    failures.forEach((f) => console.log("  - " + f));
  }
  process.exit(fail > 0 ? 1 : 0);
})().catch((e) => {
  console.log("  FAIL  restoreActiveTask 抛出异常: " + e.message);
  console.log(e.stack);
  console.log("\n结果: " + pass + " 通过, " + (fail + 1) + " 失败");
  process.exit(1);
});
