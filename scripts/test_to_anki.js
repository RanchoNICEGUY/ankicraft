#!/usr/bin/env node
/**
 * 「直接发送到 Anki」端到端回归（jsdom 层，真实点击路径）。
 *
 * 盯住的行为：
 *   1. 端口**逐个探**：8765 被占（本机常态）时能落到 8767，而不是直接失败
 *   2. 正常链路：/api/export 取包 → base64 → POST 到插件 → 提示成功、记住配对码
 *   3. 没装插件：给出可执行的安装指引（含插件编号），不抛异常、不打断下载路径
 *   4. 配对码错误（403）：清掉本地记错的码，并把输入行重新露出来
 *   5. 首次使用（还没有配对码）：只弹出输入行，**不发** /import
 *   6. 未登录：走注册/登录引导，不发任何请求
 *   7. 取包失败（后端 500）：把后端的 detail 显示出来，不谎报成功
 *
 * 为什么这些要测：这条链路横跨「浏览器 → 本机端口 → Anki 集合」，
 * 任何一段错了用户在界面上只会看到「失败」两个字，无法自查。
 *
 * 跑法：node scripts/test_to_anki.js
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

const GOOD_CODE = "482913";

function makeDom(opts) {
  opts = opts || {};
  const dom = new JSDOM(html, {
    url: "https://lanche.website/app",
    runScripts: "outside-only",
    pretendToBeVisual: true,
    beforeParse(window) {
      window.Response = window.Response || function () {};
      window.Response.prototype.json = function () { return Promise.resolve({}); };
      window.Headers = window.Headers || function () {};
      window.Request = window.Request || function () {};
      if (!window.AbortController) {
        window.AbortController = function () { return { signal: {}, abort() {} }; };
      }
      window.matchMedia = window.matchMedia || function () {
        return { matches: false, addListener() {}, removeListener() {},
                 addEventListener() {}, removeEventListener() {} };
      };
    },
  });
  const { window } = dom;
  window.console.error = () => {};
  window.console.warn = () => {};

  // 登录态：app.js 从 localStorage 读 ankicraft_token
  if (opts.loggedIn) {
    window.localStorage.setItem("ankicraft_token", "tok_test");
    window.localStorage.setItem("ankicraft_email", "a@b.c");
  }
  if (opts.savedCode) window.localStorage.setItem("ankiBridgeCode", opts.savedCode);

  const calls = { probes: [], imports: [], exports: 0 };
  window.fetch = function (url, init) {
    const u = String(url);
    if (u.indexOf("127.0.0.1:") >= 0) {
      const isPing = u.indexOf("/ping") >= 0;
      calls.probes.push(u);
      if (isPing) {
        if (opts.bridgePort && u.indexOf(":" + opts.bridgePort + "/") >= 0) {
          return Promise.resolve({ ok: true, status: 200,
            json: () => Promise.resolve({ ok: true, app: "anki_studio_templates" }) });
        }
        // 端口没人听 → 模拟浏览器的连接失败
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      // /import
      calls.imports.push({ url: u, body: init && init.body ? JSON.parse(init.body) : null });
      if (opts.importStatus === 403) {
        return Promise.resolve({ ok: false, status: 403,
          json: () => Promise.resolve({ ok: false, message: "配对码不正确" }) });
      }
      return Promise.resolve({ ok: true, status: 200,
        json: () => Promise.resolve({ ok: true, message: "已导入 3 张卡", notes: 3 }) });
    }
    if (u.indexOf("/api/export") >= 0) {
      calls.exports++;
      if (opts.exportStatus && opts.exportStatus !== 200) {
        return Promise.resolve({ ok: false, status: opts.exportStatus,
          json: () => Promise.resolve({ detail: "算力不足，请充值" }) });
      }
      return Promise.resolve({ ok: true, status: 200,
        blob: () => Promise.resolve(new window.Blob([new Uint8Array([80, 75, 3, 4, 1, 2, 3])])) });
    }
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
  };

  const EXPORT = "\n;window.__T = { sendToAnki, state, showExportModal };\n";
  try {
    window.eval(appJs + EXPORT);
  } catch (e) {
    console.error("app.js 加载失败：" + e.message);
    process.exit(1);
  }
  const T = window.__T;
  // 预置卡片：sendToAnki 在没有卡片时会直接返回
  T.state.cards = [{ front: "a", back: "b" }, { front: "c", back: "d" }, { front: "e", back: "f" }];
  T.state.deckName = "测试卡组";
  return { window, document: window.document, T, calls };
}

function hintText(document) {
  const el = document.getElementById("to-anki-hint");
  return el ? (el.textContent || "") : "";
}
function hintKind(document) {
  const el = document.getElementById("to-anki-hint");
  return el ? (el.className || "") : "";
}
function wait(ms) { return new Promise((r) => setTimeout(r, ms)); }

(async () => {
  console.log("== 1. 端口逐个探 + 正常链路 ==");
  {
    const { window, document, T, calls } = makeDom({
      loggedIn: true, bridgePort: 8767, savedCode: GOOD_CODE });
    await T.sendToAnki("");
    await wait(60);
    check("探过 8765（被占）与 8767", 
      calls.probes.some((u) => u.indexOf(":8765/") >= 0) && calls.probes.some((u) => u.indexOf(":8767/") >= 0),
      calls.probes.join(" | "));
    check("没有在 8765 上发过 /import", !calls.imports.some((c) => c.url.indexOf(":8765/") >= 0));
    check("取包走的是 /api/export", calls.exports === 1, "exports=" + calls.exports);
    check("POST 到插件的是 8767", calls.imports.length === 1 && calls.imports[0].url.indexOf(":8767/") >= 0,
      JSON.stringify(calls.imports.map((c) => c.url)));
    const body = calls.imports[0] && calls.imports[0].body;
    check("请求带上了配对码", body && body.code === GOOD_CODE, JSON.stringify(body && body.code));
    check("包内容是 base64（zip 头 PK 编码后以 UE 开头）",
      !!(body && body.apkg_b64 && body.apkg_b64.indexOf("UE") === 0),
      body ? String(body.apkg_b64).slice(0, 12) : "无");
    check("提示为成功态", /已导入 Anki/.test(hintText(document)) && /is-ok/.test(hintKind(document)),
      hintText(document) + " / " + hintKind(document));
    check("配对码已记住", window.localStorage.getItem("ankiBridgeCode") === GOOD_CODE);
  }

  console.log("== 2. 端口被占满 / 没装插件 ==");
  {
    const { document, T, calls } = makeDom({ loggedIn: true, savedCode: GOOD_CODE, bridgePort: 0 });
    await T.sendToAnki("");
    await wait(60);
    check("探过全部候选端口", calls.probes.length >= 11, "probes=" + calls.probes.length);
    check("没发过 /import", calls.imports.length === 0);
    check("没去取包（省一次请求）", calls.exports === 0, "exports=" + calls.exports);
    check("提示里给出插件编号 905039649", hintText(document).indexOf("905039649") >= 0, hintText(document));
    check("提示为错误态", /is-error/.test(hintKind(document)));
    check("提示里保留了下载这条退路", hintText(document).indexOf("立即下载") >= 0);
  }

  console.log("== 3. 配对码不对（403）==");
  {
    const { window, document, T, calls } = makeDom({
      loggedIn: true, savedCode: "000000", bridgePort: 8765, importStatus: 403 });
    await T.sendToAnki("");
    await wait(60);
    check("确实发了 /import", calls.imports.length === 1);
    check("提示指出配对码不对", hintText(document).indexOf("配对码") >= 0, hintText(document));
    check("错误态", /is-error/.test(hintKind(document)));
    check("清掉了本地记错的码", !window.localStorage.getItem("ankiBridgeCode"),
      String(window.localStorage.getItem("ankiBridgeCode")));
    const row = document.getElementById("to-anki-row");
    check("输入行重新露出", row && row.style.display === "flex", row ? row.style.display : "无");
  }

  console.log("== 4. 首次使用：还没有配对码 ==");
  {
    const { document, T, calls } = makeDom({ loggedIn: true, bridgePort: 8765 });
    await T.sendToAnki("");
    await wait(60);
    check("没有发 /import", calls.imports.length === 0);
    check("也没有去取包", calls.exports === 0, "exports=" + calls.exports);
    check("提示要用户去 Anki 里看配对码", hintText(document).indexOf("显示配对码") >= 0, hintText(document));
    const row = document.getElementById("to-anki-row");
    check("输入行已显示", row && row.style.display === "flex", row ? row.style.display : "无");
  }

  console.log("== 5. 未登录 ==");
  {
    const { document, T, calls } = makeDom({ loggedIn: false, savedCode: GOOD_CODE, bridgePort: 8765 });
    await T.sendToAnki("");
    await wait(60);
    check("没有发 /import", calls.imports.length === 0);
    check("没有探端口（先拦登录）", calls.probes.length === 0, "probes=" + calls.probes.length);
    const modal = document.getElementById("login-modal");
    check("弹出了登录/注册引导", !!modal && modal.style.display !== "none",
      modal ? modal.style.display : "找不到 login-modal");
  }

  console.log("== 6. 取包失败：后端给了 detail ==");
  {
    const { document, T } = makeDom({
      loggedIn: true, savedCode: GOOD_CODE, bridgePort: 8765, exportStatus: 500 });
    await T.sendToAnki("");
    await wait(60);
    check("把后端的 detail 显示出来", hintText(document).indexOf("算力不足") >= 0, hintText(document));
    check("错误态", /is-error/.test(hintKind(document)));
  }

  console.log("== 7. 打开导出弹窗：没装插件时整块不显示 ==");
  {
    const { document, T } = makeDom({ loggedIn: true, bridgePort: 0 });
    T.showExportModal();
    await wait(120);   // 探活是异步的，给一点时间
    const box = document.getElementById("to-anki-box");
    check("没插件 → 「发送到 Anki」整块隐藏", box && box.style.display === "none",
      box ? box.style.display : "找不到 to-anki-box");
    check("没有把错误文案甩给用户", (document.getElementById("to-anki-hint").textContent || "") === "",
      document.getElementById("to-anki-hint").textContent);
  }

  console.log("== 8. 打开导出弹窗：装了插件才显示 ==");
  {
    const { document, T } = makeDom({ loggedIn: true, bridgePort: 8768 });
    T.showExportModal();
    await wait(150);
    const box = document.getElementById("to-anki-box");
    check("有插件 → 整块显示出来", box && box.style.display === "block",
      box ? box.style.display : "找不到 to-anki-box");
  }

  console.log("\n" + (fail === 0 ? "全部 " + pass + " 项通过" : pass + " 通过 / " + fail + " 失败"));
  if (fail) { console.log("失败项：" + failures.join("、")); process.exit(1); }
  process.exit(0);
})();
