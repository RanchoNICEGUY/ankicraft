#!/usr/bin/env node
/**
 * done 立即渲染回归：前端收到 done 事件后必须立即 break 渲染，绝不等待流关闭。
 *
 * 背景：后端语义质检原本在 done 之后串行跑（15 张卡 × LLM），会拖住流的关闭。
 * 若前端 while(true) 一直读到 reader.read() 返回 done:true 才退出，就会白等 20~30 秒，
 * 表现为「卡住、动画停」。修复：done 事件一到立即 break。
 *
 * 这条测试构造一个「流在 done 后延迟关闭」的假 SSE：
 *   第一次 read 返回 done 事件（带 cards），
 *   后续 read 挂起（用一个永不 resolve 的 Promise 模拟后端拖尾），
 *   断言 handleGenerate 依然能在合理时间内完成并渲染出卡片。
 *
 * 跑法：node scripts/test_done_break.js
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
    // jsdom 不提供流解码器，直接使用 Node 的原生实现。
    window.TextDecoder = TextDecoder;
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

// ---- 构造「done 事件之后流不关闭」的假 SSE ----
// 第一次 read 返回 done 事件（含 cards）；第二次 read 返回一个永不 resolve 的 Promise，
// 模拟后端语义质检拖尾导致流迟迟不关。若前端没在 done 处 break，就会卡在这里直到超时。
const DONE_EVENT = {
  step: "done", percent: 100,
  cards: [
    { front: "apple", back: "苹果" },
    { front: "banana", back: "香蕉" },
  ],
  quality: { ok: true },
  deck_title: "测试",
  quota: 98, cost: 2, tokens: 80, anon: false,
  message: "并发制卡全部完成！共提炼 2 张高质量卡片",
};

const neverResolve = new Promise(() => {}); // 永不 resolve，模拟流拖尾

let readCount = 0;
const reader = {
  read() {
    readCount++;
    if (readCount === 1) {
      // 第一个包：done 事件（前面可能还有 pilot/worker/quality，这里简化为直接 done）
      const payload = "data: " + JSON.stringify(DONE_EVENT) + "\n\n";
      const enc = new TextEncoder().encode(payload);
      return Promise.resolve({ done: false, value: enc });
    }
    // 第二个包起：模拟后端拖尾，流迟迟不关闭
    return neverResolve;
  },
};

let streamFetchCount = 0;
window.fetch = function (url) {
  if (String(url).indexOf("/api/generate/stream") >= 0) {
    streamFetchCount++;
    return Promise.resolve({
      ok: true, status: 200,
      headers: { get: () => "" },
      body: { getReader: () => reader },
    });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
};

const EXPORT = "\n;window.__T = { handleGenerate, state };\n";
try {
  window.eval(appJs + EXPORT);
} catch (e) {
  console.error("app.js 加载失败：" + e.message);
  process.exit(1);
}
const T = window.__T;

console.log("== done 立即渲染回归（不等流关闭） ==");

(async () => {
  const input = document.getElementById("input-text");
  input.value = "测试材料：间隔重复";
  if (T.state) { T.state.uploadedFile = null; T.state.cardType = "vocab"; }

  // 给 handleGenerate 设一个 3 秒的看门狗：若它没在 done 处 break，
  // 就会挂在第二次 read 的 neverResolve 上，看门狗触发即判定失败。
  let finished = false;
  let watchdog = setTimeout(() => {
    if (!finished) {
      check("前端在 done 后立即 break（未被流拖尾卡住）", false,
        "3 秒后仍未完成，说明卡在第二次 read");
      console.log("\n结果: " + pass + " 通过, " + (fail) + " 失败");
      process.exit(1);
    }
  }, 3000);

  try {
    await T.handleGenerate();
    finished = true;
    clearTimeout(watchdog);

    check("前端在 done 后立即 break（未被流拖尾卡住）", true, "正常完成");
    check("只提交一次生成，只读取一次流", streamFetchCount === 1 && readCount === 1,
      `POST=${streamFetchCount}, read=${readCount}`);
    check("卡片已渲染到 state（2 张）",
      T.state && T.state.cards && T.state.cards.length === 2,
      "len=" + (T.state && T.state.cards ? T.state.cards.length : 0));

    const cardItems = document.querySelectorAll(".card-item");
    check("卡片 DOM 已渲染（2 个 .card-item）", cardItems.length === 2,
      "count=" + cardItems.length);

    console.log("\n结果: " + pass + " 通过, " + fail + " 失败");
    if (failures.length) {
      console.log("\n失败项:");
      failures.forEach((f) => console.log("  - " + f));
    }
    process.exit(fail > 0 ? 1 : 0);
  } catch (e) {
    finished = true;
    clearTimeout(watchdog);
    console.log("  FAIL  handleGenerate 抛出异常: " + e.message);
    console.log("\n结果: " + pass + " 通过, " + (fail + 1) + " 失败");
    process.exit(1);
  }
})();
