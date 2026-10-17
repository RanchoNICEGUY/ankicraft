#!/usr/bin/env node
/**
 * 登录 / 注册 / 忘记密码 弹窗 + 推广位去广告 · 前端行为回归（jsdom）
 *
 * 跑法：NODE_PATH=./node_modules node scripts/test_login_modal.js
 *
 * 为什么必须有这个测试：
 *   弹窗里有三套流程、十几个 id、还有「发码 → 填码」的两步状态。改文案时
 *   最容易犯的错是「某个 id 改了但 JS 里还是旧的」——jsdom 之外查不出来：
 *   页面照常打开、点开也不报错，只有用户走到那一步才发现按钮没反应。
 *
 * 🔴 jsdom 的四个坑（项目里已踩过多次）：
 *   · jsdom **不实现 fetch**，必须自己注入垫片，否则一调就 ReferenceError；
 *   · jsdom 不暴露 AbortController / URL.createObjectURL，要手动挂；
 *   · 用 runScripts:"outside-only" 防止它去真下载 app.js / style.css；
 *   · a.click() 触发下载会报 "Not implemented: navigation"，用 VirtualConsole 静音。
 */
"use strict";

const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");

const ROOT = path.resolve(__dirname, "..");
const INDEX_HTML = fs.readFileSync(path.join(ROOT, "static", "index.html"), "utf8");
const APP_JS = fs.readFileSync(path.join(ROOT, "static", "app.js"), "utf8");

let pass = 0, fail = 0;
function check(ok, name, extra) {
  if (ok) { pass++; console.log("  ✓ " + name); }
  else { fail++; console.log("  ✗ " + name + (extra ? "  → " + extra : "")); }
}

// --------------------------------------------------------------------------
// 搭 DOM：用**真实的** index.html（id 必须真存在，否则等于自己编一套骗自己）
// --------------------------------------------------------------------------
const vc = new VirtualConsole();
vc.on("jsdomError", () => {});          // 吞掉 a.click() 的 navigation 未实现告警
vc.on("error", () => {});

const dom = new JSDOM(INDEX_HTML, {
  url: "https://www.lanche.website/AI-Anki",
  runScripts: "outside-only",
  pretendToBeVisual: true,
  virtualConsole: vc,
});
const { window } = dom;
const doc = window.document;

// 推广位区块是服务端注入的（index.html 里只有一行注释占位），这里手动补上，
// 结构与 main.py 的 _inject_promos() 一致。
const strip = doc.createElement("section");
strip.id = "promo-strip";
strip.className = "promo-strip promo-slot";
strip.innerHTML = '<div class="promo-inner"><div class="promo-grid"></div></div>';
doc.body.appendChild(strip);

window.AbortController = window.AbortController || AbortController;
window.URL.createObjectURL = () => "blob:stub";
window.URL.revokeObjectURL = () => {};
// 🔴 app.js 顶层有一段 `Response.prototype.json` 垫片（非 JSON 响应降级），
//    jsdom 里没有 Response 全局 → 顶层直接 ReferenceError，整个脚本加载失败。
//    这里补一个最小壳子，只是让那行垫片能挂上去。
window.Response = window.Response || function Response() {};
window.Response.prototype.json = function () { return Promise.resolve({}); };

// --------------------------------------------------------------------------
// fetch 垫片：记录所有请求，按 url 返回预设响应
// --------------------------------------------------------------------------
const requests = [];
let routes = {};

function makeResp(status, body, headers) {
  const text = typeof body === "string" ? body : JSON.stringify(body === undefined ? {} : body);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (headers || {})[String(k).toLowerCase()] || null },
    json: async () => JSON.parse(text),
    text: async () => text,
    blob: async () => ({ size: 1024, type: "application/octet-stream" }),
  };
}

window.fetch = function (url, options) {
  const u = String(url);
  requests.push({ url: u, options: options || {} });
  const r = routes[u];
  if (!r) return Promise.resolve(makeResp(404, { detail: "no route: " + u }));
  return Promise.resolve(makeResp(r.status, r.body, r.headers));
};

function setRoutes(map) { routes = map; requests.length = 0; }
function lastReq(url) {
  for (let i = requests.length - 1; i >= 0; i--) if (requests[i].url === url) return requests[i];
  return null;
}
function reqCount(url) { return requests.filter((r) => r.url === url).length; }

// --------------------------------------------------------------------------
// 加载真实 app.js
//
// 🔴 为什么要在源码末尾追加一段导出，而不是「eval 一次、之后再 eval 去取」：
//    app.js 里 state / captchaIds 这些是 `const`，走的是**全局词法环境**。
//    jsdom 的 window.eval 每次调用都是一次独立的全局求值，词法绑定不跨次可见，
//    第二次 eval 里直接 ReferenceError。项目里既有的 test_frontend_preview.js
//    也是用「源码 + 导出表达式一次跑完」这个办法，这里沿用同一套。
//
// 另外**不派发 DOMContentLoaded**：那套 init 要的 DOM 比这里多得多，
//    而且和本测试无关（我们只验弹窗与导出这两条链）。
// --------------------------------------------------------------------------
const EXPORT = `
;globalThis.__T = {
  state, captchaIds, codeStep, authState,
  switchLoginView, openLoginModal, openRegisterModal, clearLoginErrors,
  applyPromoVisibility, applyUserInfo, saveAuth,
  handleRegisterSubmit, handleResetSubmit, handlePasswordLoginSubmit,
  executeDownload, exportSavedDeck, loadCaptcha, bindLoginModal, finishLogin,
  typeofs: {
    maybeGateLogin: typeof maybeGateLogin,
    switchLoginTab: typeof switchLoginTab,
  },
};
`;

try {
  window.eval(APP_JS + EXPORT);
} catch (e) {
  console.error("!! 加载 app.js 顶层失败：" + e.message);
  process.exit(2);
}
const T = window.__T;
if (!T) {
  console.error("!! 导出失败：__T 未挂上，检查 EXPORT 里有没有引用不存在的标识符");
  process.exit(2);
}
// 手动把绑定跑一遍，顺带验证所有 id 都还对得上
try {
  T.bindLoginModal();
} catch (e) {
  console.error("!! bindLoginModal() 抛异常（多半是某个 id 改了没同步）：" + e.message);
  process.exit(2);
}

const el = (id) => doc.getElementById(id);
const shown = (id) => { const n = el(id); return !!n && n.style.display !== "none"; };
const setVal = (id, v) => { el(id).value = v; };

(async function run() {

  console.log("\n== 1. 三个视图的切换 ==");
  {
    T.switchLoginView("login");
    check(shown("view-login") && !shown("view-register") && !shown("view-reset"),
          "login 视图独占显示");
    check(el("login-tabs").style.display !== "none", "login 视图显示页签");
    check(el("login-title").textContent.includes("登录"), "标题是登录", el("login-title").textContent);
    check(el("tab-login").classList.contains("active"), "「登录」页签高亮");

    T.switchLoginView("register");
    check(shown("view-register") && !shown("view-login"), "register 视图独占显示");
    check(el("login-title").textContent.includes("注册"), "标题是注册", el("login-title").textContent);
    check(!shown("reg-code-field"), "进注册视图时验证码输入还在隐藏（第一步）");
    check(el("btn-register-submit").textContent === "发送邮箱验证码",
          "注册按钮第一步文案", el("btn-register-submit").textContent);

    T.switchLoginView("reset");
    check(shown("view-reset") && !shown("view-login"), "reset 视图独占显示");
    check(el("login-tabs").style.display === "none", "重置视图隐藏页签（不是登录/注册）");
    check(!shown("reset-newpwd-field"), "重置第一步不显示新密码框");
  }

  console.log("\n== 2. 图形验证码：注册与重置各自独立 ==");
  {
    T.captchaIds.register = "CAP-REG";
    T.captchaIds.reset = "CAP-RST";
    check(T.captchaIds.register === "CAP-REG" && T.captchaIds.reset === "CAP-RST",
          "两个视图的 captcha_id 互不覆盖");
    check(el("reg-captcha-img") !== null && el("reset-captcha-img") !== null,
          "注册/重置各有一个验证码图容器");
  }

  console.log("\n== 3. 注册第一步：输入校验 + 发码 ==");
  {
    T.switchLoginView("register");
    setRoutes({ "/api/auth/captcha": { status: 200, body: { captcha_id: "CAP-REG", svg: "<svg/>" } } });

    setVal("reg-email", ""); setVal("reg-pwd", ""); setVal("reg-captcha-answer", "");
    await T.handleRegisterSubmit();
    check(el("reg-error").textContent.includes("邮箱"), "无邮箱时报错", el("reg-error").textContent);

    setVal("reg-email", "bad-email"); setVal("reg-pwd", "abcdef");
    await T.handleRegisterSubmit();
    check(el("reg-error").textContent.includes("格式"), "邮箱格式错时报错", el("reg-error").textContent);

    setVal("reg-email", "a@b.com"); setVal("reg-pwd", "12345");
    await T.handleRegisterSubmit();
    check(el("reg-error").textContent.includes("6 位"), "密码太短时报错", el("reg-error").textContent);

    setVal("reg-pwd", "abcdef"); setVal("reg-captcha-answer", "");
    await T.handleRegisterSubmit();
    check(el("reg-error").textContent.includes("人机验证"), "缺图形验证码时报错",
          el("reg-error").textContent);

    // 图形验证码答对 → 走 send-code
    setVal("reg-captcha-answer", "ABCD");
    setRoutes({
      "/api/auth/captcha": { status: 200, body: { captcha_id: "CAP-REG", svg: "<svg/>" } },
      "/api/auth/send-code": { status: 200, body: { ok: true, expires_in: 600 } },
    });
    T.captchaIds.register = "CAP-REG";
    await T.handleRegisterSubmit();
    const sc = lastReq("/api/auth/send-code");
    check(!!sc, "注册第一步真的调了 send-code");
    const payload = sc ? JSON.parse(sc.options.body) : {};
    check(payload.email === "a@b.com", "send-code 带上邮箱", payload.email);
    check(payload.captcha_id === "CAP-REG", "send-code 带上图形验证码 id", payload.captcha_id);
    check(payload.captcha_answer === "ABCD", "send-code 带上图形验证码答案");
    check(payload.purpose === "register", "send-code 的 purpose=register（决定邮件主题）",
          payload.purpose);
    check(shown("reg-code-field"), "发码成功后出现验证码输入框");
    check(el("btn-register-submit").textContent === "完成注册",
          "按钮切到第二步文案", el("btn-register-submit").textContent);
  }

  console.log("\n== 4. 注册第二步：一次提交建号 + 设密码 ==");
  {
    setRoutes({ "/api/auth/register": { status: 200, body: {
      token: "TOK-1", email: "a@b.com", quota: 50, has_password: true, is_new: true,
      password_unchanged: false, vip: 0, vip_state: "none", vip_active: false,
      vip_label: "普通用户",
    } } });
    setVal("reg-code", "");
    await T.handleRegisterSubmit();
    check(el("reg-error").textContent.includes("验证码"), "缺邮箱验证码时报错",
          el("reg-error").textContent);

    setVal("reg-code", "246810");
    await T.handleRegisterSubmit();
    const rq = lastReq("/api/auth/register");
    check(!!rq, "调了 /api/auth/register");
    const p = rq ? JSON.parse(rq.options.body) : {};
    check(p.email === "a@b.com" && p.code === "246810", "带上邮箱与验证码");
    check(p.password === "abcdef", "带上注册时设的密码", p.password);
    check(window.localStorage.getItem("ankicraft_token") === "TOK-1",
          "注册成功后 token 落到 localStorage");
    check(el("login-modal").style.display === "none", "注册成功后关闭弹窗");
  }

  console.log("\n== 5. 登录：只有密码 + 忘记密码入口 ==");
  {
    T.switchLoginView("login");
    const ids = ["login-pwd-email", "login-pwd-input", "btn-login-pwd-submit", "btn-forgot-pwd"];
    check(ids.every((i) => el(i) !== null), "登录视图的邮箱/密码/忘记密码控件都在");
    check(el("view-login").querySelector("input[type=text]") === null,
          "登录视图里已无「验证码登录」的输入框");

    await T.handlePasswordLoginSubmit();
    check(el("login-pwd-error").textContent.includes("邮箱"), "空邮箱时报错",
          el("login-pwd-error").textContent);

    setVal("login-pwd-email", "nobody@example.com");
    setVal("login-pwd-input", "whatever");
    setRoutes({ "/api/auth/login-password": { status: 400, body: { detail: "该邮箱尚未注册，请使用验证码登录自动注册" } } });
    await T.handlePasswordLoginSubmit();
    check(shown("view-register"), "「尚未注册」自动跳到注册页签");
    check(el("reg-email").value === "nobody@example.com", "并把邮箱带过去");

    // 「尚未设置密码」→ 走「忘记密码」补一个，而不是让人重新注册
    setRoutes({ "/api/auth/login-password": { status: 400, body: { detail: "该账号尚未设置密码，请先使用验证码登录后设置密码" } } });
    T.switchLoginView("login");
    setVal("login-pwd-email", "legacy@example.com");
    setVal("login-pwd-input", "whatever");
    await T.handlePasswordLoginSubmit();
    check(shown("view-reset"), "「尚未设置密码」跳到重置密码视图");
    check(el("reset-email").value === "legacy@example.com", "并把邮箱带过去");
  }

  console.log("\n== 6. 忘记密码：发码 → 验证码 + 新密码 ==");
  {
    T.switchLoginView("reset");
    T.captchaIds.reset = "CAP-RST";
    setVal("reset-email", "forgot@example.com");
    setVal("reset-captcha-answer", "WXYZ");
    setRoutes({
      "/api/auth/send-code": { status: 200, body: { ok: true } },
      "/api/auth/captcha": { status: 200, body: { captcha_id: "CAP-RST", svg: "<svg/>" } },
    });
    await T.handleResetSubmit();
    const sc = lastReq("/api/auth/send-code");
    check(sc && JSON.parse(sc.options.body).purpose === "reset",
          "重置流程的 purpose=reset（邮件主题会写「重置密码」）",
          sc ? JSON.parse(sc.options.body).purpose : "");
    check(shown("reset-code-field") && shown("reset-newpwd-field"),
          "第二步同时出现验证码与新密码框");

    setVal("reset-code", "135790");
    setVal("reset-newpwd", "12345");
    await T.handleResetSubmit();
    check(el("reset-error").textContent.includes("6 位"), "新密码太短时报错",
          el("reset-error").textContent);

    setVal("reset-newpwd", "NewPass123");
    setRoutes({ "/api/auth/reset-password": { status: 200, body: { ok: true } } });
    await T.handleResetSubmit();
    const rq = lastReq("/api/auth/reset-password");
    check(!!rq, "调了 /api/auth/reset-password");
    const p = rq ? JSON.parse(rq.options.body) : {};
    check(p.email === "forgot@example.com" && p.code === "135790" && p.new_password === "NewPass123",
          "带上邮箱/验证码/新密码");
    check(shown("view-login"), "重置成功后回到登录视图");
    check(el("login-pwd-email").value === "forgot@example.com", "邮箱已带到登录框");
  }

  console.log("\n== 6.5 老用户走注册页签：被拦下并自动切到登录 ==");
  {
    // 已注册且有密码的邮箱，后端 send-code(purpose=register) 会拒绝，
    // detail 含「已经注册」→ 前端应自动切登录页签、把邮箱带过去。
    T.switchLoginView("register");
    setRoutes({
      "/api/auth/captcha": { status: 200, body: { captcha_id: "CAP-REG2", svg: "<svg/>" } },
      "/api/auth/send-code": { status: 400, body: { detail: "该邮箱已经注册过了，直接用密码登录就行" } },
    });
    T.captchaIds.register = "CAP-REG2";
    setVal("reg-email", "old@user.com");
    setVal("reg-pwd", "abcdef");
    setVal("reg-captcha-answer", "WXYZ");
    await T.handleRegisterSubmit();

    check(shown("view-login"), "被拦下后自动切到登录视图");
    check(el("login-pwd-email").value === "old@user.com",
          "登录页签的邮箱已自动带上", el("login-pwd-email").value);
    check(!el("reg-error").textContent.includes("已经注册"),
          "注册视图没把「已注册」写成报错（而是切走了）", el("reg-error").textContent);
    check(JSON.parse(lastReq("/api/auth/send-code").options.body).purpose === "register",
          "确实是以注册用途发的码");
  }

  console.log("\n== 7. 导出：登录门禁 + 必须带 token ==");
  {
    window.localStorage.clear();
    T.saveAuth("", "");
    T.state.cards = [{ front: "q", back: "a" }];
    setRoutes({});
    await T.executeDownload();
    check(shown("view-register"), "未登录点导出 → 打开注册视图（而不是干巴巴的登录）");
    check(el("reg-error").textContent.includes("导出"), "并且说明了为什么要注册",
          el("reg-error").textContent.slice(0, 40));
    check(reqCount("/api/export") === 0, "未登录时根本没打导出接口");

    // 登录后再点导出：必须带 X-Auth-Token
    T.saveAuth("TOK-9", "u@example.com", true);
    setVal("deck-name", "我的卡组");
    setRoutes({ "/api/export": { status: 200, body: "PK" } });
    await T.executeDownload();
    const ex = lastReq("/api/export");
    check(!!ex, "登录后调了 /api/export");
    const h = ex ? ex.options.headers : {};
    check(h["X-Auth-Token"] === "TOK-9",
          "导出请求带 X-Auth-Token（不带就是 401）", JSON.stringify(h));

    // 401 要能自愈：清本地登录态并引导重登
    setRoutes({ "/api/export": { status: 401, body: { detail: "导出 .apkg 需要先注册/登录账号" } } });
    await T.executeDownload();
    check(window.localStorage.getItem("ankicraft_token") === null,
          "导出遇 401 时清掉失效的本地 token");
  }

  console.log("\n== 8. 我的卡包：重新导出走 POST + token ==");
  {
    T.saveAuth("TOK-9", "u@example.com", true);
    setRoutes({ "/api/decks/7/export": { status: 200, body: "PK" } });
    await T.exportSavedDeck("7", null);
    const rq = lastReq("/api/decks/7/export");
    check(!!rq, "卡包导出真的发了请求");
    check(rq && rq.options.method === "POST",
          "用 POST（旧的 window.location 是 GET → 405）", rq ? rq.options.method : "");
    check(rq && rq.options.headers["X-Auth-Token"] === "TOK-9", "带上登录 token");
  }

  console.log("\n== 9. 推广位：会员去广告 ==");
  {
    const cls = () => el("promo-strip").className;
    T.state.vipActive = false;
    T.applyPromoVisibility();
    check(!cls().includes("promo-hidden"), "非会员：推广位显示");

    T.state.vipActive = true;
    T.applyPromoVisibility();
    check(cls().includes("promo-hidden"), "会员：推广位隐藏");

    T.state.vipActive = false;
    T.applyPromoVisibility();
    check(!cls().includes("promo-hidden"), "退出会员后重新显示");

    // applyUserInfo 是唯一入口，四条登录路径都走它
    T.applyUserInfo({ vip_active: true });
    check(cls().includes("promo-hidden"), "applyUserInfo(vip_active:true) 会立即隐藏");
    T.applyUserInfo({ vip_active: false });
    check(!cls().includes("promo-hidden"), "applyUserInfo(vip_active:false) 会立即恢复");
  }

  console.log("\n== 10. 不再有进页自动弹登录 ==");
  {
    check(T.typeofs.maybeGateLogin === "undefined",
          "maybeGateLogin 已彻底移除（进页不拦人）");
    check(T.typeofs.switchLoginTab === "undefined",
          "旧的 switchLoginTab 已移除（密码/验证码两个页签已换成登录/注册）");
  }

  console.log("\n" + "-".repeat(72));
  console.log(`结果：${pass} 通过 / ${fail} 失败`);
  process.exit(fail === 0 ? 0 : 1);
})();
