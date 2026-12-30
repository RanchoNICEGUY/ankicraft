/* 线下工作台回归。Node 20+ 和 jsdom，运行 node scripts/test_workshop_guards.js。
 * 禁用浏览器资源加载，所有接口均返回合成内容。
 */
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const read = name => fs.readFileSync(path.join(__dirname, "..", "static", name), "utf8");
const html = read("index.html");
const app = read("app.js");
const result = { status:"done", step:"done", cards:[{ front:"地球的天然卫星", back:"月球" }], quality:{ok:true} };
const json = (body, status = 200) => ({ ok: status === 200, status, json:async () => body });
const tick = () => new Promise(resolve => setImmediate(resolve));
let passed = 0;

function stream(events, taskId = "example-001", tail = "\n\n") {
  const encoded = new TextEncoder().encode(events.map(ev => "data:" + JSON.stringify(ev)).join("\n\n") + tail);
  let i = 0;
  return {
    ok:true, status:200, headers:{get: key => key === "X-Task-ID" ? taskId : ""},
    body:{ getReader:() => ({
      // 在 UTF-8 多字节字符中间拆包。
      read:async () => i < encoded.length
        ? {done:false, value:encoded.subarray(i, i += 7)} : {done:true}
    }) }
  };
}

async function test(name, exercise) {
  const dom = new JSDOM(html, {
    url:"https://workshop.example.test/AI-Anki",
    runScripts:"outside-only", pretendToBeVisual:true
  });
  const w = dom.window;
  const byId = id => w.document.getElementById(id);
  const calls = [];
  const routes = new Map();
  w.TextDecoder = TextDecoder;
  w.Response = class extends Response {};
  w.matchMedia = () => ({matches:false, addListener(){}, addEventListener(){}});
  const timeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms, ...args) => timeout(fn, ms === 1500 ? 1 : ms, ...args);
  w.fetch = async (url, options = {}) => {
    const route = String(url);
    calls.push([options.method || "GET", route, options.body]);
    const handler = routes.get(route);
    if (handler) return handler(options);
    if (route.startsWith("/api/generate/") || route === "/api/parse") throw new Error("未声明的制卡调用");
    return json({});
  };
  try {
    w.eval(app + "\nwindow.fixture={handleGenerate,restoreActiveTask,forceAbortGeneration,activeTask,readDeckResponse,state};");
    await tick();
    byId("input-text").value = "合成练习";
    const generation = () => calls.filter(c => c[1].startsWith("/api/generate/"));
    await exercise({w, byId, calls, routes, generation, ...w.fixture});
    passed++;
    console.log("通过", name);
  } finally {
    w.close();
  }
}

async function main() {
  await test("本页评分、再练、隐藏面与键盘边界", async ({w, state, byId, calls}) => {
    const summary = () => byId("study-session-summary").textContent;
    const flip = byId("study-flip");
    const next = byId("study-practice-next");
    const key = (target, code, options = {}) => target.dispatchEvent(
      new w.KeyboardEvent("keydown", { bubbles:true, cancelable:true, code, ...options })
    );
    state.cards = [{front:"一", back:"甲"}, {front:"二", back:"乙"}];
    state.cardType = "qa";
    state.templateId = "modern_qa";
    const before = calls.length;
    w.document.querySelector(".view-btn[data-view=study]").click();
    assert.equal(w.document.activeElement, flip);
    assert.equal(byId("study-back-content").getAttribute("aria-hidden"), "true");
    assert.equal(next.disabled, true);
    flip.click();
    assert.equal(byId("study-front-content").inert, true);
    for (const opts of [{ctrlKey:true}, {shiftKey:true}, {repeat:true}, {isComposing:true}]) {
      key(flip, "Digit1", opts);
    }
    key(byId("input-text"), "Digit1");
    assert.equal(state.studyIndex, 0);
    key(flip, "Digit1");
    assert.equal(summary(), "已评 1 / 2 张 · 再练 1 张");
    assert.equal(state.studyIndex, 1);
    assert.equal(state.studyFlipped, false);
    assert.equal(byId("study-back-content").inert, true);
    next.click();
    assert.equal(state.studyIndex, 0);
    assert.equal(w.document.querySelector(".grade-btn.again").getAttribute("aria-pressed"), "true");
    key(flip, "Digit3");
    assert.equal(summary(), "已评 1 / 2 张 · 再练 0 张");
    assert.equal(next.disabled, true);
    key(flip, "Digit4");
    assert.equal(summary(), "已评 2 / 2 张 · 再练 0 张");
    assert.equal(calls.length, before);
  });

  await test("文本与文档分别保留，只提交当前页签", async ({state, routes, handleGenerate, calls, generation, byId}) => {
    state.uploadedFile = {name:"sample.txt"};
    routes.set("/api/generate/stream", () => stream([result], "utf8", ""));
    await handleGenerate();
    assert.equal(calls.some(c => c[1] === "/api/parse"), false);
    assert.equal(JSON.parse(generation()[0][2]).text, byId("input-text").value);
    assert.equal(state.cards[0].back, "月球");
  });
  await test("预扣后用量超出可用余额，费用文案区分折算与实扣", async ({state,routes,handleGenerate,byId}) => {
    state.quota = 2.4;
    routes.set("/api/generate/stream", () => stream([{...result, cost:4, quota:0, tokens:1000}]));
    await handleGenerate();
    assert.equal(byId("quota-num").textContent,"0");
    const notice = byId("toast-container").textContent;
    assert.ok(notice.includes("用量折合 4 积分"));
    assert.ok(!notice.includes("消耗 4 积分"));
  });
  for (const action of ["plan-skip","plan-close-x","Escape","backdrop","error"]) {
    await test("预览退出后不制卡 · " + action, async ({w, routes, byId, handleGenerate, generation}) => {
      byId("preview-plan-check").checked = true;
      routes.set("/api/generate/plan", () => action === "error" ? json({},503) : json({ok:true,plan:{}}));
      const running = handleGenerate();
      await tick();
      if (action === "Escape") w.document.dispatchEvent(new w.KeyboardEvent("keydown", {key:"Escape"}));
      else if (action === "backdrop") byId("plan-modal").click();
      else if (action !== "error") byId(action).click();
      await running;
      assert.deepEqual(generation().map(c => c.slice(0,2)), [["POST","/api/generate/plan"]]);
      assert.equal(byId("generate-btn").disabled,false);
      assert.equal(byId("loading").style.display,"none");
    });
  }
  await test("丢失结束事件后只查询原任务", async ({state,routes,handleGenerate,generation,activeTask}) => {
    routes.set("/api/generate/stream", () => stream([{step:"generating", task_id:"existing"}], ""));
    routes.set("/api/generate/task/existing", () => json(result));
    await handleGenerate();
    assert.deepEqual(generation().map(c => c.slice(0,2)), [
      ["POST","/api/generate/stream"],["GET","/api/generate/task/existing"]
    ]);
    assert.equal(state.cards.length,1);
    assert.equal(activeTask(),null);
  });
  await test("短暂断网保留入口，恢复后沿用原版式", async ({state,routes,handleGenerate,byId,generation,activeTask}) => {
    state.templateId = "code_craft";
    routes.set("/api/generate/stream", () => stream([]));
    routes.set("/api/generate/task/example-001", () => json({},503));
    await handleGenerate();
    assert.equal(activeTask().id,"example-001");
    assert.equal(byId("task-actions").hidden,false);
    state.templateId = "modern_qa";
    routes.set("/api/generate/task/example-001", () => json(result));
    await handleGenerate();
    assert.equal(generation().filter(c => c[0] === "POST").length,1);
    assert.equal(generation().filter(c => c[0] === "GET").length,4);
    assert.equal(state.templateId,"code_craft");
    assert.equal(byId("task-actions").hidden,true);
  });
  await test("停止等待不清除原任务，不覆盖已有结果", async ({routes,state,handleGenerate,forceAbortGeneration,activeTask}) => {
    routes.set("/api/generate/stream", () => stream([]));
    routes.set("/api/generate/task/example-001", options => new Promise((resolve, reject) => {
      options.signal.addEventListener("abort", () => reject(new Error("stopped")), {once:true});
      forceAbortGeneration();
    }));
    await handleGenerate();
    assert.equal(activeTask().id,"example-001");
    assert.equal(state.cards.length,0);
    assert.equal(state._genAbortCtrl,null);
  });
  for (const kind of ["stream-error","task-error","empty","expired"]) {
    await test("异常有明确终态 · " + kind, async ({routes,handleGenerate,activeTask,generation,state,byId}) => {
      const fail = {step:"error", status:"error", message:"合成错误"};
      routes.set("/api/generate/stream", () => stream(kind === "stream-error" ? [fail] : []));
      routes.set("/api/generate/task/example-001", () => kind === "expired" ? json({},410)
        : json(kind === "empty" ? {...result,cards:[]} : fail));
      await handleGenerate();
      assert.equal(activeTask(),null);
      assert.equal(generation().length, kind === "stream-error" ? 1 : 2);
      assert.equal(byId("generate-btn").disabled,false);
      assert.equal(state.cards.length,0);
      assert.ok(byId("toast-container").textContent.includes(kind.endsWith("error") ? "合成错误" :
        kind === "expired" ? "已失效" : "有效卡片"));
    });
  }
  await test("错误响应和中断文件不会交给下载器", async ({readDeckResponse}) => {
    for (const [status, type, data] of [
      [200,"text/html","<html>processing</html>"],
      [206,"application/zip","fragment"],
      [200,"application/octet-stream","PK\u0003\u0004" + "0".repeat(98)]
    ]) {
      const response = new Response(data,{status,headers:{"content-type":type}});
      await assert.rejects(() => readDeckResponse(response),/没有收到完整卡包/);
    }
  });
}

const watchdog = setTimeout(() => {
  console.error("回归超时，最后通过的组数", passed);
  process.exit(1);
}, 25000);
main().then(() => {
  console.log("工作台回归", passed, "组通过");
}).catch(err => {
  console.error(err);
  process.exitCode = 1;
}).finally(() => clearTimeout(watchdog));
