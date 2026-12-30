/**
 * Anki小工坊 · 旗舰级智能记忆工坊前端交互引擎 (Studio Engine v3)
 */

/* ============================================================
 * 响应解析兜底垫片
 * ------------------------------------------------------------
 * 为什么需要：全站有 25 处 `await resp.json()`，全都没有防护。
 * 只要服务器返回的非 JSON，前端就会抛 SyntaxError 直接掉进 catch，
 * 用户看到的是「网络错误」而不是真实原因——排查起来很痛苦。
 *
 * 什么情况下会拿到非 JSON：
 *   1. 请求打到了不存在的接口（后端已修成回 JSON，但历史版本/灰度中
 *      的反代缓存仍可能吐 HTML）
 *   2. Caddy 网关故障：502/504 会回一页 HTML 或纯文本
 *      （实测代理层就回过 `upstream connect failed: Connection refused`）
 *   3. 服务器重启瞬间的维护页
 *
 * 修法：重写 Response.prototype.json，解析失败时不抛错，而是降级成
 * 一个带 error 字段的对象。这样下游所有 `if (data.error)` 分支照常
 * 工作，用户能读到人话提示，而不是一次莫名其妙的崩溃。
 * 用原型垫片而不是改 25 个调用点：覆盖面完整，且未来新增接口自动生效。
 * ============================================================ */
(function () {
  const _origJson = Response.prototype.json;

  function _degrade(err, resp) {
    console.warn(
      "[api] 响应不是合法 JSON，已降级为空对象。url=",
      (resp && resp.url) || "?",
      "status=",
      resp && resp.status,
      err
    );
    return { error: "服务器返回了预期外的响应，请稍后重试" };
  }

  Response.prototype.json = function () {
    // 真实 fetch 的 json() 是异步 reject，走 catch 分支即可；
    // 外层 try 是保险：万一某些运行环境同步抛错，也不会漏出去。
    try {
      return _origJson.call(this).catch((err) => _degrade(err, this));
    } catch (err) {
      return Promise.resolve(_degrade(err, this));
    }
  };
})();

const state = {
  cardType: "qa",
  templateId: "modern_qa",
  countMode: "ai",
  detailMode: "brief",
  etymology: false,   // 词汇卡是否附带词根词缀拆解（仅 vocab 生效）
  cards: [],
  quality: null,
  quota: null,
  // 顶部胶囊里那个数字的**语义**：登录用户是积分余额，匿名访客是剩余试用次数。
  // 两者共用同一个 DOM 位置，但绝不能共用文案——否则匿名用户会看到
  // 「积分: 10」这种根本不存在的钱包（老 /api/quota 返回的就是那个 10）。
  quotaMode: "anon",        // "credit" | "anon"
  freeRegen: null,
  regenBusy: false,
  deckName: "小工坊_Deck",
  viewMode: "stream",       // "stream" | "study"
  studyIndex: 0,
  studyFlipped: false,
  uploadedFile: null,
  nickname: "",
  vip: 0,
  // 会员有效期（由 /api/me 与登录接口返回）。vip 只表示「当前是否算会员」，
  // 到期日单独存，才能显示「有效期至 X」或「已于 X 天前过期」。
  vipExpiresAt: 0,
  vipState: "none",      // none | active | expired | permanent
  vipLabel: "普通用户",
  vipDaysLeft: null,
  vipDaysAgo: 0,
  // 会员「当前是否生效」（/api/me 的 vip_active）。与 vip 的区别：vip 是历史
  // 标记（买过就算），vipActive 才是「今天有没有权益」。去广告只认 vipActive，
  // 否则过期会员会永远看不到推广位。
  vipActive: false,
  anonTrial: false,   // 本次生成是否为免登录试用（导出时引导登录认领）
  // 「卡片类型 → 上次选过的模板」记忆。切换类型时不至于把用户的选择冲掉
  // （在问答卡下挑了 Prettify 暗夜，去词汇卡转一圈回来还是暗夜）。
  tplMemory: {},
  _loadTimer: null,   // 生成中的计时器句柄（用于清理，避免多个计时器叠加）
  // [F-03] 死亡开关三件套：
  // _stuckTimer    120s 后弹出「卡住了」提示块的计时器
  // _genAbortCtrl  「强制关闭」时中断流式 fetch（AbortController）
  // _genUserAborted 区分「用户主动取消」与「网络超时」，避免误报错误 toast
  _stuckTimer: null,
  _genAbortCtrl: null,
  _genUserAborted: false,
};

/* ============================================================
 * [F-03] 生成遮罩超时死亡开关
 * ------------------------------------------------------------
 * 流式生成正常情况下会随 SSE done 收起遮罩；但断流、容器重启、
 * 反向代理吞掉响应时，前端永远收不到结束信号，遮罩无限转圈，
 * 用户唯一出路是刷新页面。120 秒后给出两个出口：
 *   继续等待 —— 可能是长材料真的慢，再给 60 秒；
 *   强制关闭 —— abort 掉请求并解锁界面，用户可立即重试。
 * 方案确认弹窗期间遮罩是隐藏的，计时器必须撤掉（见 handleGenerate）。
 * ============================================================ */
const STUCK_DELAY_FIRST = 120000;   // 首次提示：2 分钟
const STUCK_DELAY_REPEAT = 60000;   // 点「继续等待」后：再给 1 分钟

/* ============================================================
 * G-01 漏斗埋点上报（前端）
 * ------------------------------------------------------------
 * 浏览器端的所有业务事件统一走这里（enter_tool / click_generate /
 * click_export / click_buy 等）。后端事件由 main.py 直接调
 * admin.log_event()（generate_done / export_done / signup_complete /
 * login_complete / order_created / payment_success）。
 *
 * 设计要点：
 *   - 失败静默：埋点绝不影响用户操作
 *   - sendBeacon 优先（页面卸载也能送达），降级 fetch keepalive
 *   - 同一会话共用 session_id（同浏览器多次访问聚合到同一漏斗）
 * ============================================================ */
let _funnelSessionId = (function () {
  try {
    const k = "anki_funnel_sid";
    let v = sessionStorage.getItem(k);
    if (!v) {
      v = (crypto.randomUUID && crypto.randomUUID()) ||
          (Date.now().toString(36) + Math.random().toString(36).slice(2, 10));
      sessionStorage.setItem(k, v);
    }
    return v;
  } catch (e) {
    return "";
  }
})();

function reportEvent(name, props) {
  try {
    const body = JSON.stringify({
      name: String(name || "").slice(0, 64),
      session_id: _funnelSessionId,
      props: props || {},
    });
    const url = "/api/event";
    if (navigator.sendBeacon) {
      const blob = new Blob([body], { type: "application/json" });
      const ok = navigator.sendBeacon(url, blob);
      if (ok) return;
    }
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body,
      keepalive: true,
    }).catch(() => {});
  } catch (e) {
    // 埋点失败静默，绝不影响业务
  }
}

function armStuckWatch(delay) {
  clearTimeout(state._stuckTimer);
  const box = document.getElementById("loading-stuck");
  if (box) box.style.display = "none";
  state._stuckTimer = setTimeout(() => {
    const loading = document.getElementById("loading");
    // 遮罩已被收起（成功/失败/方案弹窗）时不打扰
    if (!loading || loading.style.display === "none") return;
    if (box) box.style.display = "block";
  }, delay);
}

function disarmStuckWatch() {
  clearTimeout(state._stuckTimer);
  state._stuckTimer = null;
  const box = document.getElementById("loading-stuck");
  if (box) box.style.display = "none";
}

// 「强制关闭」的界面收拾。abort 后 fetch 抛 AbortError 会进入 catch/finally，
// 这里先把可见状态收拾好，保证哪怕异常路径漏了，用户也不会被留在转圈里。
function forceAbortGeneration() {
  state._genUserAborted = true;
  try { if (state._genAbortCtrl) state._genAbortCtrl.abort(); } catch (e) {}
  clearInterval(state._loadTimer);
  GEN_PROGRESS.reset();
  disarmStuckWatch();
  const btn = document.getElementById("generate-btn");
  const loading = document.getElementById("loading");
  if (btn) btn.disabled = false;
  if (loading) loading.style.display = "none";
  showToast("已停止等待。服务器可能仍在处理，请先查看原任务或核对余额。", "info", 5500);
}

function bindStuckActions() {
  const waitBtn = document.getElementById("loading-stuck-wait");
  const abortBtn = document.getElementById("loading-stuck-abort");
  // 静态 HTML 里的按钮，整个页面生命周期只绑一次
  if (waitBtn) waitBtn.addEventListener("click", () => armStuckWatch(STUCK_DELAY_REPEAT));
  if (abortBtn) abortBtn.addEventListener("click", forceAbortGeneration);
}

// 生成加载态副标题的默认文案。计时结束后要还原回来，下次生成才重新计时。
const LOADING_SUB_DEFAULT = "一张卡一个重点，复习更高效";

// 只显示服务端报告的百分比。未返回数字时保留阶段说明和已用时间。
const GEN_PROGRESS = (() => {
  let last = 0;
  function paint(value) {
    const bar = document.getElementById("loading-bar");
    const label = document.getElementById("loading-pct");
    const fill = document.getElementById("loading-fill");
    if (Number.isFinite(value)) {
      last = Math.max(last, Math.min(100, Math.round(value)));
      bar?.setAttribute("aria-valuenow", String(last));
      if (label) label.textContent = last + "%";
      if (fill) fill.style.width = last + "%";
    } else {
      last = 0;
      bar?.removeAttribute("aria-valuenow");
      if (label) label.textContent = "";
      if (fill) fill.style.width = "0%";
    }
  }
  return { start: () => paint(), set: paint, finish: () => paint(100), reset: () => paint() };
})();

// 预设模板元数据
const TEMPLATES_META = [
  {
    id: "modern_qa",
    name: "现代简约",
    tag: "学术与通用",
    // `types` = 这套模板能吃哪些卡片类型（左侧药丸的 data-value）。
    // 左侧「卡片类型」一变，下面的模板网格就按这个字段过滤——
    // 选了 Q&A 就不该出现互动题型的模板（反之亦然），
    // 否则用户能选到一套字段结构对不上的模板，导出后卡片是空的。
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview">
        <div class="micro-line primary"></div>
        <div class="micro-line" style="width:80%"></div>
        <div class="micro-line accent"></div>
      </div>
    `
  },
  {
    id: "elegant_vocab",
    name: "学术雅致",
    tag: "考研/GRE高阶",
    types: ["vocab"],
    renderPreview: () => `
      <div class="micro-card-preview">
        <div class="micro-line primary" style="height:6px;width:50%"></div>
        <div class="micro-line badge"></div>
        <div class="micro-line" style="border-left:2px solid #2563eb;padding-left:2px;width:75%"></div>
      </div>
    `
  },
  {
    id: "cloze_highlight",
    name: "荧光高亮",
    tag: "法考/医学挖空",
    types: ["cloze"],
    renderPreview: () => `
      <div class="micro-card-preview">
        <div class="micro-line" style="width:85%"></div>
        <div class="micro-line cloze-mark"></div>
        <div class="micro-line" style="width:70%"></div>
      </div>
    `
  },
  // ---- 学科专业与高阶模板（自研 / MIT / CC-BY）----
  {
    id: "code_craft",
    name: "极简代码",
    tag: "CS / 编程题",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview tpl-prev-code">
        <div class="micro-code-bar"><span class="mcb-d mcb-r"></span><span class="mcb-d mcb-y"></span><span class="mcb-d mcb-g"></span></div>
        <div class="micro-line primary" style="width:75%"></div>
        <div class="micro-line accent" style="width:50%"></div>
      </div>
    `
  },
  {
    id: "med_foldout",
    name: "医考折叠",
    tag: "医学 / 临床解剖",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview tpl-prev-med">
        <div class="micro-line badge" style="background:#0891b2;width:38%"></div>
        <div class="micro-line primary" style="width:85%"></div>
        <div class="micro-line" style="width:65%"></div>
      </div>
    `
  },
  {
    id: "cornell_divided",
    name: "康奈尔双栏",
    tag: "法考 / 考研大题",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview tpl-prev-cornell">
        <div class="micro-line badge" style="background:#d97706;width:42%"></div>
        <div class="micro-line primary" style="width:80%"></div>
        <div class="micro-line" style="border-top:1px dashed #d97706;width:90%"></div>
      </div>
    `
  },
  {
    id: "marker_highlight",
    name: "纸质荧光",
    tag: "手账 / 划重点",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview tpl-prev-marker">
        <div class="micro-line" style="background:#fbbf24;height:4px;width:30%"></div>
        <div class="micro-line primary" style="width:80%"></div>
        <div class="micro-line" style="background:rgba(251,191,36,0.25);width:90%"></div>
      </div>
    `
  },
  // ---- anki-prettify（MIT）系列 ----
  // 上游 https://github.com/pranavdeshai/anki-prettify · 作者 @pranavdeshai
  // CSS 逐字取自上游（app/prettify_themes.py），不是仿制。
  {
    id: "prettify_minimal",
    name: "Prettify 极简",
    tag: "MIT 开源模板",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview pf-mini">
        <div class="micro-line" style="width:34%;height:3px;opacity:.45"></div>
        <div class="micro-line primary" style="width:72%"></div>
        <div class="micro-line" style="width:88%"></div>
      </div>
    `
  },
  {
    id: "prettify_nord",
    name: "Prettify 北欧",
    tag: "MIT 开源模板",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview pf-nord">
        <div class="micro-line" style="width:34%;height:3px;opacity:.45"></div>
        <div class="micro-line pf-ink" style="width:72%"></div>
        <div class="micro-line" style="width:88%"></div>
      </div>
    `
  },
  {
    id: "prettify_dracula",
    name: "Prettify 暗夜",
    tag: "MIT · 纯暗色设计",
    types: ["qa"],
    renderPreview: () => `
      <div class="micro-card-preview pf-dracula">
        <div class="micro-line" style="width:34%;height:3px;opacity:.5"></div>
        <div class="micro-line pf-ink" style="width:72%"></div>
        <div class="micro-line" style="width:88%"></div>
      </div>
    `
  },
  {
    id: "prettify_cloze",
    name: "Prettify 填空",
    tag: "MIT 开源模板",
    types: ["cloze"],
    renderPreview: () => `
      <div class="micro-card-preview pf-mini">
        <div class="micro-line" style="width:82%"></div>
        <div class="micro-line pf-cloze-mark"></div>
        <div class="micro-line" style="width:66%"></div>
      </div>
    `
  },
  // ---- 互动题型（自研，平台护城河）----
  // 这四套会把交互运行时（static/ix.js）逐字内联进模板，
  // 导出的 .apkg 在 Anki 里可以直接点选 / 拖拽 / 打字。
  {
    id: "interactive_choice",
    name: "互动·选择题",
    tag: "可点选 · 离线可跑",
    types: ["choice"],
    renderPreview: () => `
      <div class="micro-card-preview ixp">
        <div class="ixp-bar dark" style="width:60%"></div>
        <div class="ixp-row"><span class="ixp-key"></span><span class="ixp-bar" style="flex:1"></span></div>
        <div class="ixp-row"><span class="ixp-key on"></span><span class="ixp-bar accent" style="flex:1"></span></div>
        <div class="ixp-row"><span class="ixp-key"></span><span class="ixp-bar" style="flex:1"></span></div>
      </div>
    `
  },
  {
    id: "interactive_typein",
    name: "互动·填空题",
    tag: "打字作答 · 判对错",
    types: ["typein"],
    renderPreview: () => `
      <div class="micro-card-preview ixp">
        <div class="ixp-row">
          <span class="ixp-bar" style="width:26%"></span>
          <span class="ixp-blank"></span>
          <span class="ixp-bar" style="flex:1"></span>
        </div>
        <div class="ixp-row"><span class="ixp-bar dark" style="width:52%"></span></div>
        <div class="ixp-row"><span class="ixp-bar accent" style="width:38%"></span></div>
      </div>
    `
  },
  {
    id: "interactive_order",
    name: "互动·排序题",
    tag: "拖拽 / 点选排序",
    types: ["order"],
    renderPreview: () => `
      <div class="micro-card-preview ixp">
        <div class="ixp-row"><span class="ixp-num">1</span><span class="ixp-bar accent" style="flex:1"></span></div>
        <div class="ixp-row"><span class="ixp-num">2</span><span class="ixp-bar" style="flex:1"></span></div>
        <div class="ixp-row"><span class="ixp-num">3</span><span class="ixp-bar" style="flex:1"></span></div>
      </div>
    `
  },
  {
    id: "interactive_match",
    name: "互动·配对题",
    tag: "两列连线配对",
    types: ["match"],
    renderPreview: () => `
      <div class="micro-card-preview ixp">
        <div class="ixp-cols">
          <div>
            <span class="ixp-bar" style="width:100%"></span>
            <span class="ixp-bar" style="width:78%"></span>
          </div>
          <div>
            <span class="ixp-bar" style="width:70%"></span>
            <span class="ixp-bar accent" style="width:100%"></span>
          </div>
        </div>
      </div>
    `
  }
];

// 内置精品测试样本
const SAMPLES = {
  kaoyan: {
    type: "vocab",
    template: "elegant_vocab",
    text: `Epiphany /ɪˈpɪfəni/ n. 顿悟，对事物真谛的瞬间灵感与觉醒
Anomaly /əˈnɒməli/ n. 异常，反常，偏离常规的现象
Pragmatic /præɡˈmætɪk/ adj. 务实的，实事求是的，注重实效的
Serendipity /ˌserənˈdɪpəti/ n. 意外发现珍奇事物的机缘，无意中的幸运碰撞
Ubiquitous /juːˈbɪkwɪtəs/ adj. 无处不在的，普遍存在的`
  },
  medical: {
    type: "qa",
    template: "modern_qa",
    text: `肉芽组织的主要成分及核心功能是什么？
答：主要由新生的毛细血管和成纤维细胞组成，常伴有炎细胞浸润。功能为抗感染保护创面、填补组织缺损及机化坏死物。

阿育斯小体（Aschoff body）的病理特征及临床意义？
答：风湿病的特征性病变。镜下中心为纤维素样坏死，周围聚集风湿细胞（Aschoff细胞）及淋巴细胞浸润，标志着风湿活动的发生。

心肌梗死最常见的致死性并发症有哪些？
答：心律失常（室颤最常见）、心力衰竭、心源性休克、心脏破裂（游离壁或室间隔破裂）及附壁血栓形成。`
  },
  law: {
    type: "cloze",
    template: "cloze_highlight",
    text: `民法典第584条规定：当事人一方不履行合同义务造成对方损失的，损失赔偿额应当相当于因违约所造成的损失，包括合同履行后可以获得的利益；但是，不得超过违约一方订立合同时{{c1::预见到或者应当预见到的}}因违约可能造成的损失。

民法典第148条规定：一方以{{c1::欺诈手段}}，使对方在违背真实意思的情况下实施的民事法律行为，受欺诈方有权请求人民法院或者仲裁机构予以{{c2::撤销}}。

债权人转让债权的，应当通知债务人。未经{{c1::通知}}，该转让对债务人{{c2::不发生效力}}。`
  },
  // 互动题型样本：喂给 AI 的仍然是普通文字材料，
  // 由 AI 拆成结构化题目（选项表 / 配对表），平台再连同交互脚本一起打包。
  choice: {
    type: "choice",
    template: "interactive_choice",
    text: `线粒体：细胞进行有氧呼吸的主要场所，被称为「动力车间」，含少量 DNA。
核糖体：蛋白质合成的场所，附着在内质网上或游离在细胞质基质中。
细胞核：遗传物质 DNA 的主要储存场所，是细胞代谢和遗传的控制中心。
高尔基体：对来自内质网的蛋白质进行加工、分类和包装，植物细胞中还与细胞壁形成有关。
叶绿体：绿色植物进行光合作用的场所，含叶绿素和类胡萝卜素。`
  },
  match: {
    type: "match",
    template: "interactive_match",
    text: `光合作用：把光能转变成化学能储存在有机物中
呼吸作用：分解有机物、释放能量，为生命活动供能
蒸腾作用：通过气孔散失水分，拉动水分和无机盐向上运输
渗透作用：水分子通过半透膜从低浓度溶液向高浓度溶液扩散
主动运输：需要载体蛋白并消耗 ATP，可逆浓度梯度运输`
  }
};

// 矢量图标库
const ICONS = {
  edit: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>`,
  regen: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>`,
  trash: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>`,
  check: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" width="14" height="14"><polyline points="20 6 9 17 4 12"/></svg>`
};

/* ---------- 登录态管理 ---------- */
const authState = {
  token: localStorage.getItem("ankicraft_token") || "",
  email: localStorage.getItem("ankicraft_email") || "",
  hasPassword: localStorage.getItem("ankicraft_has_pwd") === "1",
};

function saveAuth(token, email, hasPassword) {
  if (authState.token !== (token || "")) {
    state._genAbortCtrl?.abort();
    clearTask();
    state.freeRegen = null;
    state.quota = null;
    state.quotaMode = token ? "credit" : "anon";
    localStorage.removeItem("ankicraft_quota");
    localStorage.removeItem("ankicraft_regen");
  }
  authState.token = token || "";
  authState.email = email || "";
  if (hasPassword !== undefined) {
    authState.hasPassword = !!hasPassword;
  }
  if (token) {
    localStorage.setItem("ankicraft_token", token);
    localStorage.setItem("ankicraft_email", email || "");
    if (hasPassword !== undefined) {
      localStorage.setItem("ankicraft_has_pwd", hasPassword ? "1" : "0");
    }
  } else {
    localStorage.removeItem("ankicraft_token");
    localStorage.removeItem("ankicraft_email");
    localStorage.removeItem("ankicraft_has_pwd");
    authState.hasPassword = false;
  }
}

function isLoggedIn() {
  return !!authState.token;
}

function authHeaders() {
  return authState.token ? { "X-Auth-Token": authState.token } : {};
}

/* ---------- 优雅提示系统（替代浏览器 alert/confirm） ---------- */

// toast：轻量浮动提示，自动消失
function showToast(message, type = "info", duration = 2600) {
  let container = document.getElementById("toast-container");
  if (!container) {
    container = document.createElement("div");
    container.id = "toast-container";
    container.setAttribute("role", "status");
    container.setAttribute("aria-live", "polite");
    document.body.appendChild(container);
  }
  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  toast.innerHTML = `
    <span class="toast-icon">${type === "success" ? ICONS.check : type === "error" ? "✕" : "ℹ"}</span>
    <span class="toast-text"></span>
  `;
  toast.querySelector(".toast-text").textContent = message;
  while (container.childElementCount >= 2) container.firstElementChild.remove();
  container.appendChild(toast);
  // 触发进入动画
  requestAnimationFrame(() => toast.classList.add("show"));
  setTimeout(() => {
    toast.classList.remove("show");
    toast.classList.add("hide");
    setTimeout(() => toast.remove(), 300);
  }, duration);
}

/**
 * 充值到账庆祝动画：全屏 confetti 五彩纸屑。
 *
 * 零依赖（不引 canvas-confetti 之类的库），用原生 canvas 从视口两侧
 * 向中心喷射彩色纸屑，受重力下落并旋转，约 2.8 秒后自动清理。
 * 触发点：支付到账（claim 确认 / 付完回来自动检测 / 轮询到账）。
 */
function celebrate() {
  if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
  const canvas = document.createElement("canvas");
  canvas.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:99999;";
  canvas.width = window.innerWidth;
  canvas.height = window.innerHeight;
  document.body.appendChild(canvas);
  const ctx = canvas.getContext("2d");

  const colors = [
    "#f43f5e", "#f59e0b", "#10b981", "#3b82f6",
    "#8b5cf6", "#facc15", "#ef4444", "#22c55e", "#ec4899",
  ];
  const parts = [];
  const COUNT = 180;
  for (let i = 0; i < COUNT; i++) {
    const fromLeft = i % 2 === 0;
    parts.push({
      x: fromLeft ? -20 : canvas.width + 20,
      y: canvas.height * (0.35 + Math.random() * 0.35),
      vx: (fromLeft ? 1 : -1) * (5 + Math.random() * 9),
      vy: -(4 + Math.random() * 10),
      g: 0.20 + Math.random() * 0.13,
      w: 6 + Math.random() * 7,
      h: 4 + Math.random() * 4,
      rot: Math.random() * Math.PI * 2,
      vr: (Math.random() - 0.5) * 0.32,
      color: colors[(Math.random() * colors.length) | 0],
      circle: Math.random() < 0.25,
    });
  }

  const DURATION = 2800;
  const start = performance.now();

  function frame(now) {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    for (const p of parts) {
      p.vy += p.g;
      p.x += p.vx;
      p.y += p.vy;
      p.rot += p.vr;
      ctx.save();
      ctx.translate(p.x, p.y);
      ctx.rotate(p.rot);
      ctx.fillStyle = p.color;
      if (p.circle) {
        ctx.beginPath();
        ctx.arc(0, 0, p.w / 2, 0, Math.PI * 2);
        ctx.fill();
      } else {
        ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h);
      }
      ctx.restore();
    }
    if (now - start < DURATION) {
      requestAnimationFrame(frame);
    } else {
      canvas.remove();
    }
  }
  requestAnimationFrame(frame);
}

// 优雅确认框（返回 Promise<boolean>）
function showConfirm(message, opts = {}) {
  const title = opts.title || "确认操作";
  const confirmText = opts.confirmText || "确定";
  const cancelText = opts.cancelText || "取消";
  const danger = opts.danger || false;

  return new Promise((resolve) => {
    let overlay = document.getElementById("confirm-modal");
    if (overlay) { resolve(false); return; }
    overlay = document.createElement("div");
    overlay.className = "modal-overlay";
    document.getElementById("toast-container")?.replaceChildren();
    overlay.id = "confirm-modal";
    overlay.setAttribute("role","dialog");
    overlay.setAttribute("aria-modal","true");
    overlay.setAttribute("aria-label",title);
    overlay.innerHTML = `
      <div class="modal-box confirm-modal-box">
        <div class="modal-head">
          <h3>${escapeHtml(title)}</h3>
          <p>${escapeHtml(message)}</p>
        </div>
        <div class="modal-actions">
          <button class="ghost-btn" id="confirm-cancel">${escapeHtml(cancelText)}</button>
          <button class="primary-btn ${danger ? "danger-btn" : ""}" id="confirm-ok">${escapeHtml(confirmText)}</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    overlay.style.display = "flex";

    const trigger = document.activeElement;
    overlay.querySelector("#confirm-cancel").focus();
    const close = (result) => {
      overlay.remove();
      if (trigger?.isConnected) trigger.focus();
      resolve(result);
    };
    overlay.addEventListener("keydown", e => {
      if (e.key === "Tab") {
        e.preventDefault();
        const cancel = overlay.querySelector("#confirm-cancel");
        const ok = overlay.querySelector("#confirm-ok");
        (document.activeElement === ok ? cancel : ok).focus();
      }
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(false); }
    });
    overlay.querySelector("#confirm-cancel").addEventListener("click", () => close(false));
    overlay.querySelector("#confirm-ok").addEventListener("click", () => close(true));
    overlay.addEventListener("click", (e) => { if (e.target === overlay) close(false); });
  });
}

/* ---------- 通用 fetch 超时封装（防止后端卡死时前端无限转圈） ---------- */
async function fetchWithTimeout(url, options = {}, timeoutMs = 60000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const stop = () => controller.abort();
  if (options.signal?.aborted) stop();
  else options.signal?.addEventListener("abort", stop, { once: true });
  try {
    // 自动附带登录 token（不覆盖已有 header，也不动 FormData 的 Content-Type）
    const headers = { ...(options.headers || {}), ...authHeaders() };
    return await fetch(url, { ...options, headers, signal: controller.signal });
  } finally {
    clearTimeout(timer);
    options.signal?.removeEventListener("abort", stop);
  }
}

/* ---------- 初始化 ---------- */
document.addEventListener("DOMContentLoaded", () => {
  captureRefCode();
  initTheme();
  initQuota();
  initAuth();
  initTemplateGrid();
  bindPillGroups();
  bindInputTabs();
  bindCharCount();
  bindSamples();
  bindDropzone();
  bindRetheme();
  bindEnhance();
  bindInstructionTags();
  bindViewSwitcher();
  bindStudyKeyboard();
  bindStudyFullscreen();
  bindModals();
  bindLoginModal();
  initLiveDemoCard();

  // G-01：进工具页埋点（漏斗起点）。失败静默，绝不阻塞页面初始化。
  reportEvent("enter_tool");

  // 断线后只读恢复原任务。结束查看不会取消已经发往服务器的请求。
  document.getElementById("resume-task")?.addEventListener("click", restoreActiveTask);
  document.getElementById("dismiss-task")?.addEventListener("click", async () => {
    const task = activeTask();
    if (!task || state._genAbortCtrl) return;
    const close = await showConfirm("服务器可能仍在处理。本页将不再恢复这个任务，重新制卡可能再次扣费。", {
      title: "结束查看原任务？", confirmText: "结束查看", cancelText: "保留任务"
    });
    if (close && !state._genAbortCtrl && activeTask()?.id === task.id) clearTask();
  });
  restoreActiveTask();

  document.getElementById("generate-btn").addEventListener("click", handleGenerate);
  document.getElementById("btn-flip-all").addEventListener("click", flipAllCards);
  document.getElementById("export-btn").addEventListener("click", () => {
    // G-01：点击导出埋点
    try { reportEvent("click_export"); } catch (e) {}
    showExportModal();
  });
  document.getElementById("btn-poster").addEventListener("click", generatePoster);
  document.getElementById("clear-btn").addEventListener("click", clearInput);
  document.getElementById("btn-save-deck").addEventListener("click", handleSaveDeck);
  document.getElementById("btn-my-decks").addEventListener("click", openMyDecks);
  // 顶栏常驻「我的卡包」入口：未生成卡片时也能找到已保存的词卡
  const btnMyDecksTop = document.getElementById("btn-my-decks-top");
  if (btnMyDecksTop) {
    btnMyDecksTop.addEventListener("click", () => {
      if (!isLoggedIn()) {
        openLoginModal("登录后查看我的卡包");
        return;
      }
      openMyDecks();
    });
  }

  // [F-03] 超时死亡开关按钮（静态元素，整页只绑一次）
  bindStuckActions();

  // 进工具页**不再**自动弹登录框（2026-10-11 改）。
  // 产品口径是「不注册也能生成，导出 .apkg 才需要注册」：首屏就弹登录
  // 与这句话直接矛盾，等于把还没看懂产品的人拦在门外。
  // 现在只在真正需要账号的动作上引导（导出、保存卡包、我的卡包、助记）。

  // 深链：/app?pricing=1 直接打开定价弹窗。
  // 门户页的「购买积分」入口靠它落地——否则用户点进来还得自己找按钮。
  try {
    const qs = new URLSearchParams(location.search);

    // [F-04] 深链：/app?login=1 直接打开登录弹窗（门户/落地页「登录」入口用）
    if (qs.get("login") === "1") {
      // 这个是明确的「登录」入口，不给智能猜测，固定登录页签
      openLoginModal(null, "login");
      qs.delete("login");
      const rest0 = qs.toString();
      if (history.replaceState) {
        history.replaceState({}, "", location.pathname + (rest0 ? "?" + rest0 : "") + location.hash);
      }
    }

    if (qs.get("pricing") === "1") {
      openPricingModal();
      // 清掉参数，避免刷新时反复弹
      qs.delete("pricing");
      const rest = qs.toString();
      if (history.replaceState) {
        history.replaceState({}, "", location.pathname + (rest ? "?" + rest : "") + location.hash);
      }
    }

    // 模板深链：/app?tpl=code_craft 从模板展厅一键套用跳转直达
    const targetTpl = (qs.get("tpl") || "").trim();
    if (targetTpl && TEMPLATES_META.some((t) => t.id === targetTpl)) {
      selectTemplate(targetTpl);
      qs.delete("tpl");
      const rest = qs.toString();
      if (history.replaceState) {
        history.replaceState({}, "", location.pathname + (rest ? "?" + rest : "") + location.hash);
      }
    }
  } catch (e) { /* 老浏览器没有 URLSearchParams 时静默跳过 */ }
});

/* ---------- 邀请码捕获（链接被复制到其它浏览器也能生效） ---------- */
const REF_KEY = "ankicraft_ref";

function captureRefCode() {
  const params = new URLSearchParams(location.search);
  const ref = (params.get("ref") || "").trim().toUpperCase();
  if (!ref) return;
  localStorage.setItem(REF_KEY, ref);
  // 记录一次点击（匿名可调，仅统计）
  fetch("/api/invite/click", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code: ref }),
  }).catch(() => {});
  // 清掉地址栏参数，避免用户反复刷新重复计数
  if (history.replaceState) {
    const usp = new URLSearchParams(location.search);
    usp.delete("ref");
    const qs = usp.toString();
    history.replaceState({}, "", location.pathname + (qs ? "?" + qs : ""));
  }
}

function getRefCode() {
  return (localStorage.getItem(REF_KEY) || "").trim();
}

function clearRefCode() {
  localStorage.removeItem(REF_KEY);
}

/* ---------- 主题管理 ---------- */
function initTheme() {
  const saved = localStorage.getItem("ankicraft_theme") || "light";
  document.documentElement.setAttribute("data-theme", saved);
  document.getElementById("theme-toggle").addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme");
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("ankicraft_theme", next);
  });
}

/* ---------- 算力与重修状态 ---------- */
let quotaRequest = 0;
async function initQuota() {
  const request = ++quotaRequest;
  const session = authState.token;
  state.quotaMode = session ? "credit" : "anon";
  try {
    const resp = await fetchWithTimeout(session ? "/api/me" : "/api/quota", {}, 10000);
    if (session !== authState.token || request !== quotaRequest) return;
    if (resp.status === 401 && session) {
      saveAuth("", "");
      updateQuotaDisplay();
      return initQuota();
    }
    const data = resp.ok ? await resp.json() : {};
    if (session !== authState.token || request !== quotaRequest) return;
    state.quota = Number.isFinite(data.quota) ? data.quota : null;
  } catch (_) {
    if (session !== authState.token || request !== quotaRequest) return;
    state.quota = null;
  }
  updateQuotaDisplay();
}

function quotaText() {
  return Number.isFinite(state.quota) ? String(Number(state.quota.toFixed(2))) : "—";
}

function updateQuotaDisplay() {
  const label = document.getElementById("quota-label");
  if (label) {
    label.textContent = state.quotaMode === "anon" ? "免费试用: " : "积分: ";
  }
  document.getElementById("quota-num").textContent = quotaText();
  const counter = document.getElementById("regen-count");
  counter.textContent = state.freeRegen === null ? "重修规则" : `上次剩余免费 ${state.freeRegen} 次`;
  counter.title = "每个账号累计前 5 次免费，所有卡包共用，第 6 次起每次 1 积分。";
}

/* ---------- 登录 / 注册 / 忘记密码（三个视图共用一个弹窗） ----------
 *
 * 视图切换与「发码 → 填码」两步走的状态都收在这一处：
 *   loginView     当前视图：login | register | reset
 *   *_Step        该视图处于第几步；发码成功后进入第二步
 *   *_CaptchaId   图形验证码 id（一次性，服务端校验后立即作废）
 *
 * 为什么把三个流程都塞进一个弹窗而不是开三个弹窗：
 *   注册/重置失败后用户往往要回登录重试，多弹窗叠在一起时关闭顺序
 *   很容易错乱（关掉上层露出的是下层还是空白，取决于点击顺序）。
 */
let loginView = "login";
const captchaIds = { register: "", reset: "" };
const codeStep = { register: false, reset: false };

/**
 * 把后端返回的用户信息（/api/me 或登录接口）落到 state。
 *
 * 集中一处的原因：会员有效期字段有 6 个，登录、刷新两条路径都要写。
 * 之前是各写各的，加字段时必然漏一处 —— 表现就是「刚登录时显示到期日，
 * 刷新后变成普通用户」。
 */
function applyUserInfo(data) {
  if (!data) return;
  if (typeof data.quota === "number") state.quota = data.quota;
  if (typeof data.nickname === "string") state.nickname = data.nickname;
  if (data.vip !== undefined) state.vip = data.vip || 0;
  if (data.vip_expires_at !== undefined) state.vipExpiresAt = data.vip_expires_at || 0;
  if (data.vip_state !== undefined) state.vipState = data.vip_state || "none";
  if (data.vip_label !== undefined) state.vipLabel = data.vip_label || "普通用户";
  if (data.vip_days_left !== undefined) state.vipDaysLeft = data.vip_days_left;
  if (data.vip_days_ago !== undefined) state.vipDaysAgo = data.vip_days_ago || 0;
  if (data.vip_active !== undefined) state.vipActive = !!data.vip_active;
  if (data.has_password !== undefined) {
    authState.hasPassword = !!data.has_password;
    localStorage.setItem("ankicraft_has_pwd", authState.hasPassword ? "1" : "0");
  }
  // 会员去广告只在这里判定一次：/api/me、密码登录、注册、验证码登录
  // 四条路径最后都走 applyUserInfo，分散写必然漏一处。
  applyPromoVisibility();
}

/**
 * 会员去广告：给工具页的推广位整块加/去 .promo-hidden。
 * 判定用 vipActive（当下是否生效），不是 vip（历史购买标记）——
 * 用错的话会员到期后推广位永远不再出现，等于白送权益。
 * 未登录 / 登录但非会员 → 显示（本来就该是默认态）。
 */
function applyPromoVisibility() {
  const strip = document.getElementById("promo-strip");
  if (!strip) return;
  strip.classList.toggle("promo-hidden", !!state.vipActive);
}

/**
 * 会员标签的展示文案与样式。
 * 已过期时**不能**再显示「VIP 会员」——那是最容易让用户觉得被坑的地方。
 */
function vipTagHtml() {
  const s = state.vipState;
  if (s === "active" || s === "permanent") {
    return '<span class="vip-tag">VIP 会员</span>';
  }
  if (s === "expired") {
    const d = state.vipDaysAgo || 0;
    return `<span class="vip-tag expired">已过期 ${d} 天</span>`;
  }
  return '<span class="vip-tag none">普通用户</span>';
}

/** 会员有效期那一行（放在下拉菜单里，比标签更详细）。 */
function vipDetailHtml() {
  const s = state.vipState;
  if (s === "permanent") {
    return '<div class="avatar-menu-vip">永久会员 · 无到期时间</div>';
  }
  if (s === "active") {
    // 后端 vipLabel 已含「有效期至 YYYY-MM-DD（剩 N 天）」，前端不要再拼一遍，
    // 否则出现「有效期至 2026-11-09（剩 47 天） · 还剩 47 天」这种重复。
    return `<div class="avatar-menu-vip">${escapeHtml(state.vipLabel)}</div>`;
  }
  if (s === "expired") {
    return `<div class="avatar-menu-vip expired">${escapeHtml(state.vipLabel)}` +
           '<span class="vip-renew">续费即可恢复</span></div>';
  }
  return "";
}

/**
 * 打开定价弹窗。
 * 抽成函数是因为有三个入口：顶栏「升级畅学会员」、会员过期的「续费即可恢复」、
 * 以及门户页的 /app?pricing=1 深链。三处各写一遍 style.display 迟早会漏。
 */
function openPricingModal() {
  const pm = document.getElementById("pricing-modal");
  if (pm) pm.style.display = "flex";
}

async function initAuth() {
  updateLoginLabel();
  updateAvatar();
  if (isLoggedIn()) {
    // 静默校验 token 并刷新积分
    try {
      const resp = await fetchWithTimeout("/api/me", {}, 10000);
      if (resp.ok) {
        const data = await resp.json();
        applyUserInfo(data);
        updateQuotaDisplay();
        updateAvatar();
      } else if (resp.status === 401) {
        saveAuth("", "");
        state.vipActive = false;
        applyPromoVisibility();
        updateLoginLabel();
        updateAvatar();
      }
    } catch (e) { /* 忽略 */ }
  }
}

function updateLoginLabel() {
  const label = document.getElementById("login-label");
  if (label) {
    label.textContent = isLoggedIn()
      ? (state.nickname || authState.email)
      : "登录 / 注册";
  }
}

// 头像 + 下拉菜单
function updateAvatar() {
  const btn = document.getElementById("btn-login");
  // 顶栏常驻「我的卡包」入口：登录后显示，未登录隐藏（点登录后自然出现）
  const btnMyDecksTop = document.getElementById("btn-my-decks-top");
  if (btnMyDecksTop) {
    btnMyDecksTop.style.display = isLoggedIn() ? "" : "none";
  }
  if (!btn) return;
  const av = btn.querySelector(".avatar-circle");
  if (!isLoggedIn()) {
    // 未登录：显示登录图标
    btn.innerHTML = `
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
      <span id="login-label">登录 / 注册</span>
    `;
    return;
  }
  // 已登录：显示头像（VIP 有彩色圈）
  const initial = (state.nickname || authState.email || "?").charAt(0).toUpperCase();
  const vipRing = state.vip ? " avatar-vip" : "";
  btn.innerHTML = `
    <span class="avatar-circle${vipRing}">${escapeHtml(initial)}</span>
    <span id="login-label">${escapeHtml(state.nickname || authState.email)}</span>
    <svg class="avatar-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="12" height="12"><path d="M6 9l6 6 6-6"/></svg>
  `;
}

/* ================================================================
 * 登录弹窗：视图切换 + 三条流程
 * ================================================================ */

const LOGIN_VIEW_HEAD = {
  login:    ["SIGN IN", "登录 Anki小工坊", "用注册时设的邮箱和密码登录"],
  register: ["SIGN UP", "注册 Anki小工坊", "邮箱 + 自设密码，收一封验证码就完成 · 送 100 积分"],
  reset:    ["RESET PASSWORD", "重置登录密码", "给邮箱发一封验证码，验证后设新密码"],
};

/** 切视图。tab 参数只对 login / register 有效；reset 由「忘记密码」进入。 */
function switchLoginView(view) {
  if (!LOGIN_VIEW_HEAD[view]) view = "login";
  loginView = view;

  const isTabbed = view === "login" || view === "register";
  const tabs = document.getElementById("login-tabs");
  if (tabs) tabs.style.display = isTabbed ? "" : "none";

  const tabLogin = document.getElementById("tab-login");
  const tabReg = document.getElementById("tab-register");
  if (tabLogin) tabLogin.classList.toggle("active", view === "login");
  if (tabReg) tabReg.classList.toggle("active", view === "register");

  ["login", "register", "reset"].forEach((v) => {
    const el = document.getElementById("view-" + v);
    if (el) el.style.display = v === view ? "flex" : "none";
  });

  const [kicker, title, sub] = LOGIN_VIEW_HEAD[view];
  const k = document.getElementById("login-kicker");
  const t = document.getElementById("login-title");
  const s = document.getElementById("login-subdesc");
  if (k) k.textContent = kicker;
  if (t) t.textContent = title;
  if (s) s.textContent = sub;

  // 每次进注册视图都重置步骤并换一张验证码：上一个人的半截状态不能留给下一个人
  if (view === "register") resetRegisterStep();
  if (view === "reset") resetResetStep();

  clearLoginErrors();
  setTimeout(() => {
    const focusId = { login: "login-pwd-email", register: "reg-email", reset: "reset-email" }[view];
    document.getElementById(focusId)?.focus();
  }, 80);
}

function clearLoginErrors() {
  ["login-pwd-error", "reg-error", "reset-error"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.style.display = "none";
  });
}

function openLoginModal(message, view) {
  const modal = document.getElementById("login-modal");
  if (!modal) return;
  clearLoginErrors();
  modal.style.display = "flex";
  // 没指定视图时按「这台机器上有没有登录过」来猜：
  //   从没登录过 → 直接给注册页签（新访客占绝大多数，少点一次）
  //   登录过但已退出 → 给登录页签（多半是老用户回来）
  switchLoginView(view || (authState.email ? "login" : "register"));
  // 调用方给的提示（如「导出需要先注册」）显示在当前视图的错误条里。
  // 用错误条而不是 toast：toast 会飘走，用户回头找不到「我为什么被拦下来」。
  if (message) {
    const box = document.getElementById(loginView === "register" ? "reg-error"
      : loginView === "reset" ? "reset-error" : "login-pwd-error");
    if (box) { box.textContent = message; box.style.display = "block"; }
  }
}

/** 直接打开注册页签（导出被拦下来时用，用户一步就走对路）。 */
function openRegisterModal(message) { openLoginModal(message, "register"); }

function closeLoginModal() {
  const modal = document.getElementById("login-modal");
  if (modal) modal.style.display = "none";
}

function togglePasswordVisibility(inputId, btnId) {
  const input = document.getElementById(inputId);
  if (!input) return;
  const isPwd = input.type === "password";
  input.type = isPwd ? "text" : "password";
  const btn = document.getElementById(btnId);
  if (btn) {
    btn.innerHTML = isPwd
      ? `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`
      : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>`;
  }
}

async function handlePasswordLoginSubmit() {
  const emailInput = document.getElementById("login-pwd-email");
  const pwdInput = document.getElementById("login-pwd-input");
  const errBox = document.getElementById("login-pwd-error");
  const btn = document.getElementById("btn-login-pwd-submit");

  const email = (emailInput?.value || "").trim();
  const password = pwdInput?.value || "";

  errBox.style.display = "none";
  if (!email) return showFieldError("login-pwd-error", "请先填写邮箱");
  if (!password) return showFieldError("login-pwd-error", "请输入密码");

  btn.disabled = true;
  btn.textContent = "正在登录…";
  try {
    const resp = await fetchWithTimeout("/api/auth/login-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    }, 15000);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail || "登录失败，请检查邮箱和密码";
      showFieldError("login-pwd-error", detail);
      // 「没注册 / 没设密码」不是错误，是走错了页签。直接把注册页签打开
      // 并带上邮箱 —— 让用户自己去点一次「注册」比读一句报错再找按钮快得多。
      if (/尚未注册|尚未设置密码/.test(detail)) {
        const regEmail = document.getElementById("reg-email");
        if (regEmail) regEmail.value = email;
        // 老账号只是没密码 → 用「忘记密码」补一个，比重新注册更对
        if (/尚未设置密码/.test(detail)) {
          const rEmail = document.getElementById("reset-email");
          if (rEmail) rEmail.value = email;
          switchLoginView("reset");
          showFieldError("reset-error", "这个邮箱注册过，但还没设过密码。收一封验证码设好就能登录。");
        } else {
          switchLoginView("register");
        }
      }
      return;
    }

    finishLogin(data, `欢迎回来，${data.nickname || data.email}！`);
  } catch (e) {
    showFieldError("login-pwd-error", "网络连接异常，请稍后重试");
  } finally {
    btn.disabled = false;
    btn.textContent = "登 录";
  }
}

function openSetPasswordModal() {
  const modal = document.getElementById("set-pwd-modal");
  if (!modal) return;
  const title = document.getElementById("set-pwd-title");
  const desc = document.getElementById("set-pwd-desc");
  const oldField = document.getElementById("old-pwd-field");
  const errBox = document.getElementById("set-pwd-error");

  errBox.style.display = "none";
  document.getElementById("new-pwd-input").value = "";
  document.getElementById("confirm-pwd-input").value = "";
  const oldInput = document.getElementById("old-pwd-input");
  if (oldInput) oldInput.value = "";

  if (authState.hasPassword) {
    if (title) title.textContent = "修改登录密码";
    if (desc) desc.textContent = "验证原密码后更新登录密码";
    if (oldField) oldField.style.display = "flex";
  } else {
    if (title) title.textContent = "设置登录密码";
    if (desc) desc.textContent = "设置密码后，下次登录无需再接验证码";
    if (oldField) oldField.style.display = "none";
  }
  modal.style.display = "flex";
  setTimeout(() => {
    if (authState.hasPassword && oldInput) {
      oldInput.focus();
    } else {
      document.getElementById("new-pwd-input")?.focus();
    }
  }, 100);
}

function closeSetPasswordModal() {
  const modal = document.getElementById("set-pwd-modal");
  if (modal) modal.style.display = "none";
}

async function handleSetPasswordSubmit() {
  const errBox = document.getElementById("set-pwd-error");
  const btn = document.getElementById("btn-set-pwd-submit");
  const oldPwd = (document.getElementById("old-pwd-input")?.value || "").trim();
  const newPwd = (document.getElementById("new-pwd-input")?.value || "").trim();
  const confirmPwd = (document.getElementById("confirm-pwd-input")?.value || "").trim();

  errBox.style.display = "none";
  if (authState.hasPassword && !oldPwd) {
    errBox.textContent = "请输入当前使用的原密码";
    errBox.style.display = "block";
    return;
  }
  if (!newPwd) {
    errBox.textContent = "请输入新密码";
    errBox.style.display = "block";
    return;
  }
  if (newPwd.length < 6) {
    errBox.textContent = "新密码长度不能少于 6 位";
    errBox.style.display = "block";
    return;
  }
  if (newPwd !== confirmPwd) {
    errBox.textContent = "两次输入的新密码不一致，请检查后重试";
    errBox.style.display = "block";
    return;
  }

  btn.disabled = true;
  btn.textContent = "正在保存…";
  try {
    const resp = await fetchWithTimeout("/api/auth/set-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: newPwd, old_password: oldPwd }),
    }, 15000);
    const data = await resp.json();
    if (!resp.ok) {
      errBox.textContent = data.detail || "密码保存失败";
      errBox.style.display = "block";
      return;
    }

    authState.hasPassword = true;
    localStorage.setItem("ankicraft_has_pwd", "1");
    closeSetPasswordModal();
    showToast("密码设置成功！下次可直接使用密码登录", "success");
  } catch (e) {
    errBox.textContent = "网络连接异常，请稍后重试";
    errBox.style.display = "block";
  } finally {
    btn.disabled = false;
    btn.textContent = "确认保存密码";
  }
}

/* ---------- 图形验证码：注册 / 重置各一张，各自独立 ---------- */
const CAPTCHA_BOX = { register: "reg-captcha-img", reset: "reset-captcha-img" };

async function loadCaptcha(which) {
  const boxId = CAPTCHA_BOX[which];
  const box = boxId && document.getElementById(boxId);
  if (!box) return;
  box.innerHTML = '<span class="captcha-loading">加载中…</span>';
  try {
    const resp = await fetchWithTimeout("/api/auth/captcha", {}, 10000);
    const data = await resp.json();
    captchaIds[which] = data.captcha_id;
    box.innerHTML = data.svg;
  } catch (e) {
    captchaIds[which] = "";
    box.innerHTML = '<span class="captcha-loading">加载失败，点击重试</span>';
  }
}

function showFieldError(boxId, msg) {
  const box = document.getElementById(boxId);
  if (!box) return;
  box.textContent = msg;
  box.style.display = "block";
}

/** 注册流程：第一步发码 / 第二步带密码提交，共用一个按钮。 */
function resetRegisterStep() {
  codeStep.register = false;
  const codeField = document.getElementById("reg-code-field");
  if (codeField) codeField.style.display = "none";
  const btn = document.getElementById("btn-register-submit");
  if (btn) btn.textContent = "发送邮箱验证码";
  const code = document.getElementById("reg-code");
  if (code) code.value = "";
  const ans = document.getElementById("reg-captcha-answer");
  if (ans) ans.value = "";
  loadCaptcha("register");
}

/** 重置密码流程：第一步发码 / 第二步填验证码 + 新密码。 */
function resetResetStep() {
  codeStep.reset = false;
  ["reset-code-field", "reset-newpwd-field"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.style.display = "none";
  });
  const btn = document.getElementById("btn-reset-submit");
  if (btn) btn.textContent = "发送重置验证码";
  ["reset-code", "reset-newpwd", "reset-captcha-answer"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.value = "";
  });
  loadCaptcha("reset");
}

/**
 * 60 秒重发倒计时：发码成功后禁用「重新发送」按钮并倒数，
 * 与后端同邮箱 60s 限频对齐，杜绝用户狂点刷邮件。
 */
function startResendCountdown(which) {
  const btn = document.getElementById(which === "register" ? "btn-resend-reg-code" : "btn-resend-reset-code");
  if (!btn) return;
  const original = btn.textContent || "重新发送";
  let left = 60;
  let timer = null;
  btn.disabled = true;
  const tick = () => {
    btn.textContent = `重新发送 (${left}s)`;
    left -= 1;
    if (left < 0) {
      btn.disabled = false;
      btn.textContent = original;
      clearInterval(timer);
    }
  };
  tick();
  timer = setInterval(tick, 1000);
}

/**
 * 发一封邮箱验证码（注册 / 重置共用）。
 * 返回 true 表示发送成功，调用方据此进入第二步。
 */
async function sendEmailCode({ which, email, captchaAnswer, purpose, btn, errBoxId, busyText }) {
  btn.disabled = true;
  const original = btn.textContent;
  btn.textContent = busyText;
  try {
    const resp = await fetchWithTimeout("/api/auth/send-code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email,
        captcha_id: captchaIds[which],
        captcha_answer: captchaAnswer,
        purpose,
      }),
    }, 20000);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      // 验证码是一次性的：无论对错都已作废，失败即换一张
      await loadCaptcha(which);
      const ansId = which === "register" ? "reg-captcha-answer" : "reset-captcha-answer";
      const ansEl = document.getElementById(ansId);
      if (ansEl) ansEl.value = "";
      // 🔴 老用户走错页签：邮箱已注册且有密码，后端拒绝发「注册验证码」。
      //    自动切到登录页签并把邮箱带过去，别让用户再手动点一次「去登录」。
      const detail = data.detail || "";
      if (which === "register" && detail.indexOf("已经注册") >= 0) {
        switchLoginView("login");
        const loginEmail = document.getElementById("login-pwd-email");
        if (loginEmail) loginEmail.value = email;
        const pwdInput = document.getElementById("login-pwd-input");
        if (pwdInput) pwdInput.focus();
        showToast(detail + "，已帮你切换到登录", "info", 4200);
        return false;
      }
      showFieldError(errBoxId, detail || "验证码发送失败，请稍后重试");
      return false;
    }
    startResendCountdown(which);
    return true;
  } catch (e) {
    showFieldError(errBoxId, "网络异常，请稍后重试");
    return false;
  } finally {
    btn.disabled = false;
    // 成功时调用方会把按钮文案改成下一步；失败则还原
    if (btn.textContent === busyText) btn.textContent = original;
  }
}

/** 登录成功后统一的收尾（密码登录 / 注册 都走这里）。 */
function finishLogin(data, welcome) {
  saveAuth(data.token, data.email, data.has_password);
  clearRefCode();
  applyUserInfo(data);
  updateQuotaDisplay();
  updateLoginLabel();
  updateAvatar();
  closeLoginModal();
  if (welcome) showToast(welcome, "success");
}

/* ---------- 注册 ---------- */
async function handleRegisterSubmit() {
  const btn = document.getElementById("btn-register-submit");
  const email = (document.getElementById("reg-email")?.value || "").trim();
  const password = document.getElementById("reg-pwd")?.value || "";

  if (!codeStep.register) {
    // ---- 第一步：校验输入 → 发邮箱验证码 ----
    if (!email) return showFieldError("reg-error", "请先填写邮箱");
    if (!/^[\w.+-]+@[\w-]+(\.[\w-]+)+$/.test(email)) {
      return showFieldError("reg-error", "邮箱格式看起来不对，请检查一下");
    }
    if (!password) return showFieldError("reg-error", "请设置一个登录密码");
    if (password.length < 6) return showFieldError("reg-error", "密码至少 6 位");
    if (password.length > 64) return showFieldError("reg-error", "密码最多 64 位");
    const captchaAnswer = (document.getElementById("reg-captcha-answer")?.value || "").trim();
    if (!captchaAnswer) return showFieldError("reg-error", "请输入图中字符，完成人机验证");

    const ok = await sendEmailCode({
      which: "register", email, captchaAnswer, purpose: "register",
      btn, errBoxId: "reg-error", busyText: "正在发送…",
    });
    if (!ok) return;

    codeStep.register = true;
    const codeField = document.getElementById("reg-code-field");
    if (codeField) codeField.style.display = "block";
    const hint = document.getElementById("reg-code-hint");
    if (hint) hint.textContent = `已发送至 ${email}`;
    btn.textContent = "完成注册";
    clearLoginErrors();
    document.getElementById("reg-code")?.focus();
    return;
  }

  // ---- 第二步：验证码 + 密码一次提交 ----
  const code = (document.getElementById("reg-code")?.value || "").trim();
  if (!code) return showFieldError("reg-error", "请输入邮件里的 6 位验证码");

  btn.disabled = true;
  btn.textContent = "正在注册…";
  try {
    const resp = await fetchWithTimeout("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, code, password, invite_code: (document.getElementById("reg-invite")?.value || "").trim() || getRefCode() }),
    }, 20000);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showFieldError("reg-error", data.detail || "注册失败，请稍后重试");
      return;
    }

    // 老账号（已有密码）走注册页签时后端不会覆盖密码，要说清楚，
    // 否则用户以为「刚设的密码没生效」。
    const welcome = data.password_unchanged
      ? "这个邮箱之前注册过，已直接登录（密码保持原样，忘了就点「忘记密码」）"
      : `注册成功！已赠送 ${data.quota} 积分，可以导出卡片了`;
    finishLogin(data, welcome);
  } catch (e) {
    showFieldError("reg-error", "网络异常，请稍后重试");
  } finally {
    btn.disabled = false;
    btn.textContent = "完成注册";
  }
}

/* ---------- 忘记密码 → 重置 ---------- */
async function handleResetSubmit() {
  const btn = document.getElementById("btn-reset-submit");
  const email = (document.getElementById("reset-email")?.value || "").trim();

  if (!codeStep.reset) {
    if (!email) return showFieldError("reset-error", "请填写注册时用的邮箱");
    const captchaAnswer = (document.getElementById("reset-captcha-answer")?.value || "").trim();
    if (!captchaAnswer) return showFieldError("reset-error", "请输入图中字符，完成人机验证");

    const ok = await sendEmailCode({
      which: "reset", email, captchaAnswer, purpose: "reset",
      btn, errBoxId: "reset-error", busyText: "正在发送…",
    });
    if (!ok) return;

    codeStep.reset = true;
    ["reset-code-field", "reset-newpwd-field"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.style.display = "block";
    });
    const hint = document.getElementById("reset-code-hint");
    if (hint) hint.textContent = `已发送至 ${email}`;
    btn.textContent = "确认重置密码";
    clearLoginErrors();
    document.getElementById("reset-code")?.focus();
    return;
  }

  const code = (document.getElementById("reset-code")?.value || "").trim();
  const newPwd = document.getElementById("reset-newpwd")?.value || "";
  if (!code) return showFieldError("reset-error", "请输入邮件里的 6 位验证码");
  if (newPwd.length < 6) return showFieldError("reset-error", "新密码至少 6 位");

  btn.disabled = true;
  btn.textContent = "正在重置…";
  try {
    const resp = await fetchWithTimeout("/api/auth/reset-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, code, new_password: newPwd }),
    }, 20000);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showFieldError("reset-error", data.detail || "重置失败，请稍后重试");
      return;
    }
    // 重置成功 → 直接把邮箱带到登录页签，少一步输入
    switchLoginView("login");
    const emailInput = document.getElementById("login-pwd-email");
    if (emailInput) emailInput.value = email;
    const pwdInput = document.getElementById("login-pwd-input");
    if (pwdInput) pwdInput.value = "";
    showToast("密码已重置，请用新密码登录", "success");
    document.getElementById("login-pwd-input")?.focus();
  } catch (e) {
    showFieldError("reset-error", "网络异常，请稍后重试");
  } finally {
    btn.disabled = false;
    btn.textContent = "确认重置密码";
  }
}

async function handleLogout() {
  try {
    await fetchWithTimeout("/api/auth/logout", { method: "POST" }, 10000);
  } catch (e) { /* 忽略 */ }
  saveAuth("", "");
  state.vipActive = false;
  applyPromoVisibility();
  updateLoginLabel();
  updateAvatar();
  showToast("已退出登录", "info");
}

function bindLoginModal() {
  document.getElementById("btn-login").addEventListener("click", () => {
    if (isLoggedIn()) {
      toggleAvatarMenu();
    } else {
      openLoginModal();
    }
  });
  document.getElementById("login-close-x").addEventListener("click", closeLoginModal);

  // ---- 图形验证码：点图或点刷新按钮换一张 ----
  document.getElementById("reg-captcha-img")?.addEventListener("click", () => loadCaptcha("register"));
  document.getElementById("reg-captcha-refresh")?.addEventListener("click", () => loadCaptcha("register"));
  document.getElementById("reset-captcha-img")?.addEventListener("click", () => loadCaptcha("reset"));
  document.getElementById("reset-captcha-refresh")?.addEventListener("click", () => loadCaptcha("reset"));

  // ---- 页签与视图互切 ----
  document.getElementById("tab-login")?.addEventListener("click", () => switchLoginView("login"));
  document.getElementById("tab-register")?.addEventListener("click", () => switchLoginView("register"));
  document.getElementById("link-to-register")?.addEventListener("click", () => switchLoginView("register"));
  document.getElementById("link-to-login")?.addEventListener("click", () => switchLoginView("login"));
  document.getElementById("link-back-login")?.addEventListener("click", () => switchLoginView("login"));
  document.getElementById("btn-forgot-pwd")?.addEventListener("click", () => switchLoginView("reset"));

  // ---- 注册 / 重置：主按钮 + 重发 + 回车 ----
  document.getElementById("btn-register-submit")?.addEventListener("click", handleRegisterSubmit);
  document.getElementById("btn-reset-submit")?.addEventListener("click", handleResetSubmit);
  document.getElementById("btn-register-submit")?.addEventListener("keydown", e => {
    if (e.key === "Enter") handleRegisterSubmit();
  });
  document.getElementById("btn-resend-reg-code")?.addEventListener("click", () => {
    resetRegisterStep();
    showToast("已换一张验证码，重新走一次即可再发一封", "info");
  });
  document.getElementById("btn-resend-reset-code")?.addEventListener("click", () => {
    resetResetStep();
    showToast("已换一张验证码，重新走一次即可再发一封", "info");
  });
  ["reg-email", "reg-pwd", "reg-captcha-answer", "reg-code"].forEach((id) => {
    document.getElementById(id)?.addEventListener("keydown", e => {
      if (e.key === "Enter") handleRegisterSubmit();
    });
  });
  ["reset-email", "reset-captcha-answer", "reset-code", "reset-newpwd"].forEach((id) => {
    document.getElementById(id)?.addEventListener("keydown", e => {
      if (e.key === "Enter") handleResetSubmit();
    });
  });

  // ---- 密码登录提交与回车 ----
  document.getElementById("btn-login-pwd-submit")?.addEventListener("click", handlePasswordLoginSubmit);
  document.getElementById("login-pwd-email")?.addEventListener("keydown", e => {
    if (e.key === "Enter") handlePasswordLoginSubmit();
  });
  document.getElementById("login-pwd-input")?.addEventListener("keydown", e => {
    if (e.key === "Enter") handlePasswordLoginSubmit();
  });

  // ---- 密码显示/隐藏切换 ----
  document.getElementById("btn-toggle-pwd")?.addEventListener("click", () => {
    togglePasswordVisibility("login-pwd-input", "btn-toggle-pwd");
  });
  document.getElementById("btn-toggle-reg-pwd")?.addEventListener("click", () => {
    togglePasswordVisibility("reg-pwd", "btn-toggle-reg-pwd");
  });
  document.getElementById("btn-toggle-reset-pwd")?.addEventListener("click", () => {
    togglePasswordVisibility("reset-newpwd", "btn-toggle-reset-pwd");
  });
  document.getElementById("btn-toggle-new-pwd")?.addEventListener("click", () => {
    togglePasswordVisibility("new-pwd-input", "btn-toggle-new-pwd");
  });

  // ---- 设置密码弹窗提交与关闭 ----
  document.getElementById("set-pwd-close-x")?.addEventListener("click", closeSetPasswordModal);
  document.getElementById("btn-set-pwd-submit")?.addEventListener("click", handleSetPasswordSubmit);
  document.getElementById("old-pwd-input")?.addEventListener("keydown", e => {
    if (e.key === "Enter") handleSetPasswordSubmit();
  });
  document.getElementById("new-pwd-input")?.addEventListener("keydown", e => {
    if (e.key === "Enter") handleSetPasswordSubmit();
  });
  document.getElementById("confirm-pwd-input")?.addEventListener("keydown", e => {
    if (e.key === "Enter") handleSetPasswordSubmit();
  });

  // 点击遮罩关闭
  document.getElementById("login-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "login-modal") closeLoginModal();
  });
  document.getElementById("set-pwd-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "set-pwd-modal") closeSetPasswordModal();
  });

  // 点击页面其他处关闭头像菜单
  document.addEventListener("click", (e) => {
    const menu = document.getElementById("avatar-menu");
    if (menu && !e.target.closest("#btn-login") && !e.target.closest("#avatar-menu")) {
      menu.remove();
    }
  });

  bindEscapeCloseModals();
}

/* ---------- Esc 关闭弹窗（统一收口） ----------
 * 改造前只有图片查看器支持 Esc，其余弹窗（登录 / 定价 / 兑换码 / 导出 /
 * 我的卡包 / 套餐 / 反馈 / 视频 / 微信 / 改密码）都得伸手去点 ✕ 或遮罩。
 * 现代 Web 的预期是 Esc 就能关，尤其登录弹窗会盖住整页 ——
 * 找不到 ✕ 的人会以为页面卡死，直接刷新掉整个生成流程。
 *
 * 实现要点：一次只关**最上层那个**可见弹窗，不连锁关掉底下还开着的；
 * 需要走自定义收尾逻辑的（登录、改密）调用它们自己的 close 函数，
 * 其余直接置 display:none，与各自 ✕ 按钮行为一致。
 */
function bindEscapeCloseModals() {
  const CLOSERS = {
    "login-modal": closeLoginModal,
    "set-pwd-modal": closeSetPasswordModal,
    "plan-modal": () => document.getElementById("plan-skip")?.click(),
  };
  const IDS = [
    "login-modal", "set-pwd-modal", "pricing-modal", "export-modal",
    "redeem-modal", "mydecks-modal", "plan-modal", "feedback-modal",
    "video-modal", "wecom-modal",
  ];
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    // 从后往前找：DOM 靠后的一般是后开的、叠在上层
    for (let i = IDS.length - 1; i >= 0; i--) {
      const el = document.getElementById(IDS[i]);
      if (!el || getComputedStyle(el).display === "none") continue;
      const fn = CLOSERS[IDS[i]];
      if (fn) fn();
      else el.style.display = "none";
      e.preventDefault();
      return;
    }
  });
}

/* ---------- 头像下拉菜单（积分条 / VIP / 改用户名 / 任务 / 退出） ---------- */
function toggleAvatarMenu() {
  const existing = document.getElementById("avatar-menu");
  if (existing) { existing.remove(); return; }

  const menu = document.createElement("div");
  menu.id = "avatar-menu";
  menu.className = "avatar-menu";
  const vipTag = vipTagHtml();
  const vipDetail = vipDetailHtml();
  // 未设置昵称时，名号行用邮箱 @ 前缀兜底，避免与下面邮箱行一模一样。
  const menuDisplayName = state.nickname || (authState.email ? authState.email.split("@")[0] : "未命名用户");
  menu.innerHTML = `
    <div class="avatar-menu-head">
      <div class="avatar-menu-name-row">
        <span class="avatar-menu-name">${escapeHtml(menuDisplayName)}</span>
        ${vipTag}
      </div>
      <div class="avatar-menu-email">${escapeHtml(authState.email)}</div>
      ${vipDetail}
    </div>
    <div class="avatar-menu-quota">
      <div class="quota-bar-label"><span>积分余额</span><span><b>${quotaText()}</b> 积分</span></div>
    </div>
    <div class="avatar-menu-items">
      <button class="avatar-menu-item" id="menu-orders">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>
        <span>充值记录</span>
      </button>
      <button class="avatar-menu-item" id="menu-rename">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
        <span>修改用户名</span>
      </button>
      <button class="avatar-menu-item" id="menu-password">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
        <span>${authState.hasPassword ? "修改登录密码" : "设置登录密码"}</span>
      </button>
      <button class="avatar-menu-item" id="menu-invite">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><polyline points="20 12 20 22 4 22 4 12"/><rect x="2" y="7" width="20" height="5"/><line x1="12" y1="22" x2="12" y2="7"/><path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z"/><path d="M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>
        <span>邀请好友得积分</span>
      </button>
      <button class="avatar-menu-item" id="menu-share">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg>
        <span>分享平台</span>
      </button>
      <button class="avatar-menu-item danger" id="menu-logout">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
        <span>退出登录</span>
      </button>
    </div>
  `;
  document.body.appendChild(menu);

  // 定位到按钮下方
  const btn = document.getElementById("btn-login");
  const rect = btn.getBoundingClientRect();
  menu.style.top = (rect.bottom + 8) + "px";
  menu.style.right = (window.innerWidth - rect.right) + "px";

  menu.querySelector("#menu-orders").addEventListener("click", () => {
    menu.remove();
    showOrdersModal();
  });
  menu.querySelector("#menu-rename").addEventListener("click", () => {
    menu.remove();
    promptRename();
  });
  menu.querySelector("#menu-password").addEventListener("click", () => {
    menu.remove();
    openSetPasswordModal();
  });
  menu.querySelector("#menu-invite").addEventListener("click", () => {
    menu.remove();
    showInviteModal();
  });
  menu.querySelector("#menu-share").addEventListener("click", () => {
    menu.remove();
    claimTask("share");
  });
  // 会员过期时的「续费即可恢复」——点一下直接开定价弹窗
  const renewBtn = menu.querySelector(".vip-renew");
  if (renewBtn) {
    renewBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      menu.remove();
      openPricingModal();
    });
  }
  menu.querySelector("#menu-logout").addEventListener("click", async () => {
    menu.remove();
    const ok = await showConfirm("退出后需重新登录才能生成卡片。", { title: "退出登录", confirmText: "退出", danger: true });
    if (ok) handleLogout();
  });
}

/* ---------- 充值记录（含「补查未到账」） ---------- */
const PRODUCT_NAMES = { "coupon9.9": "卡券包", "subscribe25": "畅学订阅" };

async function showOrdersModal() {
  const overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.id = "orders-modal";
  overlay.innerHTML = `
    <div class="modal-box orders-modal-box">
      <div class="modal-head text-center">
        <div class="modal-kicker">RECHARGE HISTORY</div>
        <h3>充值记录</h3>
        <p>付了钱没到账？填一次面包多订单号即可到账</p>
      </div>
      <div class="orders-list" id="orders-list">
        <div class="orders-loading">加载中…</div>
      </div>

      <details id="orders-manual" class="pay-guide-manual" style="margin-top:12px">
        <summary>付了钱没到账？填面包多订单号立即补</summary>
        <p class="pay-guide-sub" style="margin:8px 0">
          打开面包多「我的订单」，复制那串 32 位订单号填进来：
        </p>
        <input type="text" id="orders-oid" class="pay-guide-input"
               placeholder="例如 35b10782567373c7290760deaa7a9dff" autocomplete="off">
        <button class="ghost-btn" id="orders-claim" style="width:100%;margin-top:8px">
          提交订单号并到账
        </button>
      </details>

      <div class="modal-actions">
        <button class="ghost-btn" id="orders-resync" style="flex:1">补查未到账订单</button>
        <button class="primary-btn" id="orders-close" style="flex:1">关闭</button>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);
  overlay.style.display = "flex";

  const listEl = overlay.querySelector("#orders-list");

  const renderList = (orders, pending) => {
    if (!orders || orders.length === 0) {
      listEl.innerHTML = `<div class="orders-empty">还没有充值记录</div>`;
      return;
    }
    listEl.innerHTML = orders.map(o => {
      const name = PRODUCT_NAMES[o.product] || o.product;
      const isPaid = o.state === "paid";
      const isRefunded = o.state === "refunded";
      const date = o.created_at
        ? new Date(o.created_at * 1000).toLocaleString("zh-CN", { hour12: false })
        : "";
      const stateText = isPaid ? "已到账" : (isRefunded ? "已退款" : "待确认");
      const stateCls = isPaid ? "paid" : (isRefunded ? "refunded" : "pending");
      return `
        <div class="order-row">
          <div class="order-main">
            <span class="order-name">${escapeHtml(name)}</span>
            <span class="order-meta">¥${escapeHtml(String(o.price))} · ${escapeHtml(date)}</span>
          </div>
          <div class="order-right">
            <span class="order-quota">${isRefunded ? "" : "+" + Math.round(o.quota_add) + " 积分"}</span>
            <span class="order-state ${stateCls}">${stateText}</span>
          </div>
        </div>
      `;
    }).join("");
  };

  const load = async () => {
    listEl.innerHTML = `<div class="orders-loading">加载中…</div>`;
    try {
      const resp = await fetchWithTimeout("/api/me/orders", {}, 25000);
      if (!resp.ok) throw new Error();
      const data = await resp.json();
      state.quota = data.quota;
      updateQuotaDisplay();
      renderList(data.orders, data.pending);
      if (data.healed > 0) {
        showToast(`已为你补查到 ${data.healed} 笔订单，积分已到账`, "success");
      }
    } catch (e) {
      listEl.innerHTML = `<div class="orders-empty">加载失败，请稍后重试</div>`;
    }
  };

  overlay.querySelector("#orders-close").addEventListener("click", () => overlay.remove());
  overlay.addEventListener("click", (e) => { if (e.target === overlay) overlay.remove(); });

  // 补查未到账订单
  overlay.querySelector("#orders-resync").addEventListener("click", async () => {
    const btn = overlay.querySelector("#orders-resync");
    btn.disabled = true;
    btn.textContent = "补查中…";
    try {
      const resp = await fetchWithTimeout("/api/pay/resync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      }, 30000);
      const d = await resp.json();
      if (d.healed > 0) {
        showToast(`补查成功，${d.healed} 笔订单积分已到账`, "success");
      } else if (d.need_order_id) {
        // 面包多未开放回传接口，自动补查注定失败 —— 直接引导用户填单号
        overlay.querySelector("#orders-manual").open = true;
        overlay.querySelector("#orders-oid").focus();
        showToast("自动补查不可用，请填写面包多订单号", "info");
      } else {
        showToast("没有查到新的已支付订单", "info");
      }
    } catch (e) {
      showToast("补查失败，请稍后重试", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "补查未到账订单";
      await load();
    }
  });

  // 提交面包多订单号认领（终极兜底，也是当前唯一可靠的到账通道）
  overlay.querySelector("#orders-claim").addEventListener("click", async () => {
    const btn = overlay.querySelector("#orders-claim");
    const inp = overlay.querySelector("#orders-oid");
    const mbdId = (inp.value || "").trim();
    if (mbdId.length !== 32) {
      showToast("订单号应为 32 位字符，请核对", "warn");
      return;
    }
    btn.disabled = true;
    btn.textContent = "验证中…";
    try {
      const resp = await fetchWithTimeout("/api/pay/resync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mbd_order_id: mbdId }),
      }, 30000);
      const d = await resp.json();
      if (!resp.ok) {
        showToast(d.detail || "提交失败，请核对订单号", "error");
      } else if (d.state === "paid") {
        celebrate();
        showToast(`积分已到账 +${Math.round(d.quota_add || 0)}`, "success", 6000);
        inp.value = "";
        overlay.querySelector("#orders-manual").open = false;
      } else if (d.state === "refunded") {
        showToast("这笔订单已退款，积分不会发放", "warn");
      } else {
        showToast(`订单状态：${d.state || "未知"}，如有疑问请联系客服`, "info");
      }
    } catch (e) {
      showToast("提交失败，请稍后重试", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "提交订单号并到账";
      await load();
    }
  });

  await load();
}

async function promptRename() {  const name = state.nickname || authState.email.split("@")[0];
  const overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.id = "rename-modal";
  overlay.innerHTML = `
    <div class="modal-box rename-modal-box">
      <div class="modal-head text-center">
        <div class="modal-kicker">PROFILE</div>
        <h3>修改用户名</h3>
      </div>
      <div class="login-form">
        <div class="login-field">
          <input type="text" id="rename-input" value="${escapeHtml(name)}" maxlength="24" placeholder="输入新用户名">
        </div>
        <button class="primary-btn login-submit" id="rename-ok">保存</button>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);
  overlay.style.display = "flex";
  const input = overlay.querySelector("#rename-input");
  input.focus(); input.select();

  const doSave = async () => {
    const nickname = input.value.trim();
    if (!nickname) return showToast("用户名不能为空", "error");
    try {
      const resp = await fetchWithTimeout("/api/me/nickname", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nickname }),
      }, 10000);
      if (resp.ok) {
        state.nickname = nickname;
        updateLoginLabel();
        updateAvatar();
        overlay.remove();
        showToast("用户名已更新", "success");
      } else {
        showToast("保存失败，请重试", "error");
      }
    } catch (e) {
      showToast("网络异常，请稍后重试", "error");
    }
  };
  overlay.querySelector("#rename-ok").addEventListener("click", doSave);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") doSave(); });
  overlay.addEventListener("click", (e) => { if (e.target === overlay) overlay.remove(); });
}

/* ---------- 邀请好友（专属链接，注册后才到账） ---------- */
async function showInviteModal() {
  const overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.id = "invite-modal";
  overlay.innerHTML = `
    <div class="modal-box invite-modal-box">
      <div class="modal-head text-center">
        <div class="modal-kicker">INVITE FRIENDS</div>
        <h3>邀请好友</h3>
        <p>好友通过你的链接注册成功，你即得 <b>25 积分</b></p>
      </div>
      <div class="invite-body" id="invite-body">
        <div class="orders-loading">加载中…</div>
      </div>
      <div class="modal-actions">
        <button class="ghost-btn" id="invite-close" style="flex:1">关闭</button>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);
  overlay.querySelector("#invite-close").addEventListener("click", () => overlay.remove());
  overlay.addEventListener("click", (e) => { if (e.target === overlay) overlay.remove(); });

  const body = overlay.querySelector("#invite-body");
  try {
    const resp = await fetchWithTimeout("/api/invite/me", { headers: authHeaders() }, 10000);
    if (!resp.ok) throw new Error("load failed");
    const d = await resp.json();
    const st = d.stats || {};
    const rows = (d.records || []).map((r) => `
      <div class="invite-record-row">
        <span class="invite-record-email">${escapeHtml(r.invitee)}</span>
        <span class="invite-record-status ${r.status === "registered" ? "ok" : ""}">
          ${r.status === "registered" ? "已注册 +25" : "仅点击"}
        </span>
      </div>`).join("") || `<div class="invite-empty">还没有邀请记录，复制链接发给好友试试</div>`;

    body.innerHTML = `
      <div class="invite-stats">
        <div class="invite-stat"><b>${st.registered || 0}</b><span>成功注册</span></div>
        <div class="invite-stat"><b>${st.credits_earned || 0}</b><span>已获积分</span></div>
        <div class="invite-stat"><b>${st.clicked || 0}</b><span>链接点击</span></div>
      </div>
      <div class="invite-link-label">你的专属邀请链接</div>
      <div class="invite-link-row">
        <input class="invite-link-input" id="invite-link" readonly value="${escapeHtml(d.url)}">
        <button class="primary-btn" id="invite-copy">复制</button>
      </div>
      <div class="invite-code-line">邀请码：<b>${escapeHtml(d.code)}</b>
        <span class="invite-hint">（上限 ${st.max_reward} 位好友，已获 ${st.registered}）</span>
      </div>
      <div class="invite-records">
        <div class="invite-records-title">邀请记录</div>
        ${rows}
      </div>
    `;
    body.querySelector("#invite-copy").addEventListener("click", async () => {
      const input = body.querySelector("#invite-link");
      try {
        await navigator.clipboard.writeText(input.value);
        showToast("邀请链接已复制，发好友吧！", "success");
      } catch (e) {
        input.select();
        document.execCommand("copy");
        showToast("邀请链接已复制", "success");
      }
    });
  } catch (e) {
    body.innerHTML = `<div class="invite-empty">加载失败，请稍后重试</div>`;
  }
}

async function claimTask(taskType) {
  try {
    const resp = await fetchWithTimeout("/api/task/reward", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task_type: taskType }),
    }, 10000);
    const data = await resp.json();
    if (resp.ok && data.ok) {
      state.quota = data.quota;
      updateQuotaDisplay();
      showToast(`任务完成，+${data.quota_add} 积分！`, "success");
    } else {
      showToast(data.message || data.detail || "领取失败", "info");
    }
  } catch (e) {
    showToast("网络异常，请稍后重试", "error");
  }
}

/* ---------- 活体演示卡片 (Demo Card) ----------
 *
 * 空状态里那张样卡必须**跟着左边的卡片类型一起变**，否则整个页面就是
 * 「左边选了填空题、右边还在演词汇卡」，所谓「所见即所得」名不副实。
 *
 * 设计要点：
 *   · 每种类型一组样例数据（DEMO_CARDS），字段结构与真实卡片一致，
 *     这样 ixPreview() 能直接吃——互动题型的演示不是「画个假的」，而是
 *     真的把 ix.js 挂起来让用户点得动。
 *   · 演示卡只演**这张卡在这套模板下长什么样**，不承诺数据就是最终输出。
 *     所以文案里带模板名，让用户知道对应关系。
 *   · 翻面状态在切换类型时重置（新内容不该继承旧的翻面方向）。
 */

/** 每种卡片类型的演示数据 + 展示元信息。 */
const DEMO_CARDS = {
  qa: {
    tplLabel: "Modern Q&A · 现代问答",
    kicker: "问答卡 · Question & Answer",
    front: {
      title: "为什么间隔重复能提高长期记忆留存？",
      sub: "Learning Science · 主动回忆",
    },
    back: {
      title: "间隔重复（Spaced Repetition）",
      badge: "核心机制",
      def: "在「快要遗忘但还没忘」的临界点安排复习，每次成功回忆都会让遗忘曲线变得更平缓，从而用更少的总次数把信息推入长期记忆。",
      example: "同一张卡片，当天复习 1 次 + 第 3 天 + 第 10 天，留存率远高于当天连背 3 次。",
    },
  },
  vocab: {
    tplLabel: "Elegant Vocab · 学术雅致",
    kicker: "词汇卡 · Vocabulary",
    front: {
      title: "Epiphany",
      titleClass: "live-card-front-title",
      phonetic: "/ɪˈpɪf.ən.i/",
    },
    back: {
      title: "Epiphany",
      badge: "noun · 顿悟 / 灵光乍现",
      def: "突然对事物的本质或深层真理产生顿悟与顿开茅塞的理解。",
      example: "\u201CIn that quiet moment of reflection, he had a sudden epiphany about his life path.\u201D",
      license: "例句改编自 Oxford Learner's Dictionaries",
    },
  },
  cloze: {
    tplLabel: "Cloze Highlight · 挖空高亮",
    kicker: "填空卡 · Cloze Deletion",
    front: {
      cloze: "海马体（Hippocampus）是把<u>短期记忆</u>转化为<u>长期记忆</u>的关键脑区。",
      hint: "点击高亮处揭晓答案",
    },
    back: {
      title: "记忆的生理基础",
      badge: "cloze · 2 处挖空",
      def: "海马体（Hippocampus）负责把短时记忆巩固为长时记忆，睡眠中的记忆重放主要发生在这里。",
      example: "实验：海马体受损的患者仍能学新技能，但记不住「自己学过」。",
    },
  },
  choice: {
    tplLabel: "Interactive Choice · 选择题",
    kicker: "选择题 · Multiple Choice",
    front: {
      q: "下面哪一项最符合「主动回忆（Active Recall）」的定义？",
      // 格式约定见 static/ix.js：选项用 | 分隔，正确项行首加 *
      options: "* 尽力从脑中提取答案，而不是重读材料|把材料反复读三遍|把笔记抄写整齐|用荧光笔划重点",
    },
    back: { title: "主动回忆", badge: "答案与解析" },
  },
  typein: {
    tplLabel: "Interactive Type-In · 打字填空",
    kicker: "打字填空 · Fill In",
    // ⚠️ 字段名是 front：ixPreview() 对 typein 读的正是 card.front
    //（填空题的题干就是那句带挖空的话，没有独立题干区）。
    // 格式约定见 static/ix.js：挖空写 [[答案]]，多个正确写法用 [[对1|对2]]
    front: {
      front: "Anki 的核心调度算法基于 [[间隔重复]] 曲线，会在即将遗忘时安排复习。",
    },
    back: { title: "打字填空", badge: "答案与解析" },
  },
  order: {
    tplLabel: "Interactive Order · 排序题",
    kicker: "排序题 · Ordering",
    front: {
      q: "把下面「间隔重复」的执行步骤排成正确顺序：",
      // 格式约定见 static/ix.js：每行一项，且必须按正确顺序书写
      items: "首次学习新卡片|当天内第一次复习|第 3 天复习|第 10 天复习|第 30 天复习",
    },
    back: { title: "间隔重复执行顺序", badge: "答案与解析" },
  },
  match: {
    tplLabel: "Interactive Match · 配对题",
    kicker: "配对题 · Matching",
    front: {
      q: "把脑区与它最核心的功能配对：",
      // 格式约定见 static/ix.js：配对用 :: 分隔（优于 | ，因为释义里常有竖线）
      pairs: "海马体 :: 记忆巩固|前额叶 :: 工作记忆与决策|杏仁核 :: 情绪与威胁识别|小脑 :: 运动协调与程序性记忆",
    },
    back: { title: "脑区与功能配对", badge: "答案与解析" },
  },
};

/** 当前类型对应的演示数据（未知类型回落到问答卡）。 */
function demoCardFor(cardType) {
  return DEMO_CARDS[cardType] || DEMO_CARDS.qa;
}

/** 互动题型的演示正面：直接复用真实运行时骨架，用户能真答题。 */
function buildDemoIxFront(cardType) {
  const d = demoCardFor(cardType);
  return ixPreview(cardType, "ask", d.front);
}

/** 非互动题型的演示正面（问答 / 词汇 / 填空），按类型手排。 */
function buildDemoFrontHtml(cardType) {
  const d = demoCardFor(cardType);
  const tag = `<div class="card-tpl-tag">${escapeHtml(d.tplLabel)}</div>`;

  // 互动题型（选择/打字/排序/配对）走真实运行时骨架，
  // 让用户能当场点一道题——「演示」就该是能玩的。
  if (IX_TEMPLATE_BY_TYPE[cardType]) {
    return tag + buildDemoIxFront(cardType);
  }
  if (cardType === "vocab") {
    return `${tag}
      <div class="live-card-front-title">${escapeHtml(d.front.title)}</div>
      <div class="live-card-phonetic">${escapeHtml(d.front.phonetic)}</div>
      <div class="live-card-hint"><span class="hint-key">[空格]</span> 或点击卡片翻看释义与例句</div>`;
  }
  if (cardType === "cloze") {
    return `${tag}
      <div class="live-card-cloze">${d.front.cloze}</div>
      <div class="live-card-hint">${escapeHtml(d.front.hint)}</div>`;
  }
  // qa（默认）
  return `${tag}
    <div class="live-card-kicker">${escapeHtml(d.front.sub)}</div>
    <div class="live-card-front-title qa-title">${escapeHtml(d.front.title)}</div>
    <div class="live-card-hint"><span class="hint-key">[空格]</span> 或点击卡片翻转查看答案</div>`;
}

/** 演示卡的背面。互动题型在背面回放作答结果，走真实 ixPreview(show)。 */
function buildDemoBackHtml(cardType) {
  const d = demoCardFor(cardType);
  const tag = `<div class="card-tpl-tag">${escapeHtml(d.tplLabel)}</div>`;

  if (IX_TEMPLATE_BY_TYPE[cardType]) {
    return `${tag}${ixPreview(cardType, "show", d.front)}`;
  }
  const license = d.back.license
    ? `<div class="live-card-license">${escapeHtml(d.back.license)}</div>`
    : `<div class="live-card-license">Design: CC-BY-4.0 | LC Learning</div>`;
  const titleCls = cardType === "vocab"
    ? "live-card-front-title mini"
    : "live-card-back-title";
  return `${tag}
    <div class="${titleCls}">${escapeHtml(d.back.title)}</div>
    <div class="live-card-pos-badge">${escapeHtml(d.back.badge)}</div>
    <div class="live-card-def">${escapeHtml(d.back.def)}</div>
    <div class="live-card-example">${escapeHtml(d.back.example)}</div>
    ${license}`;
}

/**
 * 重绘空状态演示卡。
 *
 * 只在空状态可见时做事（有卡片时右侧是真实卡片区，改这里没意义）。
 * 切换类型时会重置翻面状态——新内容不该继承旧的翻转方向。
 */
function renderDemoCard() {
  const wrap = document.getElementById("live-demo-card");
  const inner = document.getElementById("demo-card-inner");
  if (!wrap || !inner) return;

  const cardType = state.cardType || "qa";
  const d = demoCardFor(cardType);

  inner.classList.remove("flipped");
  inner.innerHTML = `
    <div class="live-card-face front">${buildDemoFrontHtml(cardType)}</div>
    <div class="live-card-face back">${buildDemoBackHtml(cardType)}</div>
  `;

  // 互动题型：innerHTML 注入的 <script> 不会执行，必须显式挂运行时。
  // 正反面各挂一次，用户翻过去才能看到自己的作答回放。
  inner.querySelectorAll(".ix-root").forEach((root) => {
    root.dataset.ixClickGuard = "1";
    root.addEventListener("click", (e) => e.stopPropagation());
  });
  mountIx(inner);

  // 高亮可点击的挖空（cloze 模板）
  inner.querySelectorAll(".live-card-cloze u, .live-card-cloze .cloze-mask").forEach((u) => {
    u.classList.add("demo-cloze-target");
  });

  const hint = document.getElementById("demo-type-hint");
  if (hint) {
    hint.textContent = `示例题型 · ${CARD_TYPE_LABEL[cardType] || cardType}　${d.tplLabel}`;
  }
}

function initLiveDemoCard() {
  const inner = document.getElementById("demo-card-inner");
  if (!inner) return;
  const flip = document.getElementById("toggle-sample");
  flip?.addEventListener("click", () => inner.click());
  const syncFace = () => {
    if (!flip) return;
    const back = inner.classList.contains("flipped");
    const frontFace = inner.querySelector(".live-card-face.front");
    const backFace = inner.querySelector(".live-card-face.back");
    if (frontFace) frontFace.inert = back;
    if (backFace) backFace.inert = !back;
    flip.setAttribute("aria-pressed",String(back));
    flip.textContent = back ? "回到题面" : "查看答案";
  };
  if (flip) new MutationObserver(syncFace).observe(inner,{attributes:true,attributeFilter:["class"],childList:true});
  // 翻面用事件委托，因为 renderDemoCard() 会重建内层 DOM
  inner.addEventListener("click", (e) => {
    // 互动区自己吞掉点击（上面挂了 stopPropagation），这里只会收到翻卡意图
    inner.classList.toggle("flipped");
    if (inner.classList.contains("flipped")) {
      // 翻到背面时重挂一次，背面才能拿到刚作答的结果
      remountIx(inner);
    }
  });
  renderDemoCard();
}

/* ---------- 模板微缩选择器 ---------- */

/** 左侧卡片类型的中文名（用于筛选说明文案）。 */
const CARD_TYPE_LABEL = {
  qa: "问答卡", vocab: "词汇卡", cloze: "填空卡",
  choice: "选择题", typein: "打字填空", order: "排序题", match: "配对题",
};

/** 某卡片类型下可用的模板，保持 TEMPLATES_META 的声明顺序。 */
function templatesForType(cardType) {
  return TEMPLATES_META.filter((t) => (t.types || []).indexOf(cardType) >= 0);
}

/** 这套模板能不能吃这种卡片类型。 */
function templateSupportsType(tplId, cardType) {
  return templatesForType(cardType).some((t) => t.id === tplId);
}

/**
 * 某卡片类型的默认模板。
 *
 * 互动题型是**一对一定死**的（选择题的数据结构只有 interactive_choice 渲染得
 * 出来），所以不算「推荐」而是「绑定」；其余类型给最经典的那套。
 */
function defaultTemplateFor(cardType) {
  const ix = IX_TEMPLATE_BY_TYPE[cardType];
  if (ix) return ix;
  if (cardType === "vocab") return "elegant_vocab";
  if (cardType === "cloze") return "cloze_highlight";
  return "modern_qa";
}

/**
 * 切到某个卡片类型时该用哪套模板。
 * 优先复用「上次在这个类型下选过的」，让来回切换不丢选择；
 * 但会校验它仍然适用——模板表调整后，老记忆可能已经失效。
 */
function templateForTypeSwitch(cardType) {
  const memo = state.tplMemory[cardType];
  if (memo && templateSupportsType(memo, cardType)) return memo;
  return defaultTemplateFor(cardType);
}

/** 把网格里的高亮挪到 state.templateId 上（不重建 DOM）。 */
function paintActiveTemplate() {
  const grid = document.getElementById("template-grid");
  if (!grid) return;
  grid.querySelectorAll(".tpl-item").forEach((el) => {
    const selected = el.dataset.tplId === state.templateId;
    el.classList.toggle("active", selected);
    el.setAttribute("aria-pressed", String(selected));
  });
}

/** 已有卡片时按当前模板重绘（没有卡片就是空操作）。 */
function refreshCardsIfAny() {
  if (state.cards.length > 0) {
    renderCards();
    renderStudyCard();
  }
}

/** 模板网格下方那行「已按 X 筛选」的说明。 */
function updateTplFilterNote(count, cardType) {
  const note = document.getElementById("tpl-filter-note");
  if (!note) return;
  const label = CARD_TYPE_LABEL[cardType] || cardType;
  note.textContent = `已按「${label}」筛选 · ${count === 1 ? "仅 1 套" : count + " 套"}适配模板`;
  note.hidden = false;
}

/**
 * 按当前卡片类型重建模板网格（过滤掉字段结构对不上的模板）。
 *
 * 为什么必须过滤：模板是绑字段结构的——`interactive_choice` 要 `Options`
 * 字段、`cloze_highlight` 要 `Text`。把 Q&A 的卡片塞进互动模板，导出的卡片
 * 是空的；用户看不出是「选错了模板」，只会得出「这工具生成的卡片没内容」。
 *
 * 内容没变时只挪高亮、不重建 DOM：点击模板也会走到这里，
 * 重建会把刚被点中的节点连同事件一起销毁，视觉上闪一下。
 */
function renderTemplateGrid() {
  const grid = document.getElementById("template-grid");
  if (!grid) return;

  const cardType = state.cardType;
  let visible = templatesForType(cardType);
  // 兜底：万一某种类型下一套模板都没声明，宁可全量展示也不给空白面板。
  if (!visible.length) visible = TEMPLATES_META.slice();

  // 当前模板被过滤掉了 → 落到该类型下的第一选择。
  // 不做这一步，state.templateId 会指向一个看不见的模板：界面上没有任何
  // 高亮，用户以为「没选中」，导出用的却是那套隐藏模板。
  if (!visible.some((t) => t.id === state.templateId)) {
    state.templateId = templateForTypeSwitch(cardType);
    if (!visible.some((t) => t.id === state.templateId)) {
      state.templateId = visible[0].id;
    }
    state.tplMemory[cardType] = state.templateId;
  }

  const signature = visible.map((t) => t.id).join(",");
  if (grid.dataset.tplIds === signature) {
    paintActiveTemplate();
    updateTplFilterNote(visible.length, cardType);
    return;
  }
  grid.dataset.tplIds = signature;
  grid.dataset.count = String(visible.length);

  grid.innerHTML = "";
  visible.forEach((tpl) => {
    const item = document.createElement("button");
    item.type = "button";
    item.setAttribute("aria-pressed", String(tpl.id === state.templateId));
    item.className = `tpl-item ${tpl.id === state.templateId ? "active" : ""}`;
    item.dataset.tplId = tpl.id;
    item.innerHTML = `
      ${tpl.renderPreview()}
      <div class="tpl-info">
        <span class="tpl-name">${tpl.name}</span>
        <span class="tpl-tag">${tpl.tag}</span>
      </div>
    `;
    item.addEventListener("click", () => selectTemplate(tpl.id));
    grid.appendChild(item);
  });
  updateTplFilterNote(visible.length, cardType);
}

/** 初始化模板网格（按当前卡片类型过滤后渲染）。 */
function initTemplateGrid() {
  renderTemplateGrid();
}

/**
 * 选中一套模板。
 *
 * 模板与卡片类型是绑定的：选了只服务「词汇卡」的模板，上面的类型药丸也得
 * 跟着切，否则会出现「药丸显示问答卡、实际按词汇模板渲染」这种割裂。
 */
function selectTemplate(tplId) {
  const tpl = TEMPLATES_META.find((t) => t.id === tplId);

  if (tpl && tpl.types && tpl.types.indexOf(state.cardType) < 0) {
    // 说明用户点的是「别的类型」的模板 → 把类型一起切过去。
    // 记忆要记在**目标类型**名下：记成旧类型的话，
    // 下次切回旧类型会翻出一套本来就不属于它的模板（白记一笔）。
    state.templateId = tplId;
    state.tplMemory[tpl.types[0]] = tplId;
    setCardType(tpl.types[0]);   // 内部会重过滤网格并重绘卡片，此处不必再刷新
    return;
  }

  state.templateId = tplId;
  state.tplMemory[state.cardType] = tplId;
  paintActiveTemplate();
  refreshCardsIfAny();
}

/** 兼容旧调用名。 */
function setTemplate(tplId) {
  selectTemplate(tplId);
}

/**
 * 唯一改 state.cardType 的入口：同步药丸高亮 + 重过滤模板网格 + 重绘卡片。
 *
 * 卡片必须重绘：模板可能因过滤而换了一套（例如从 modern_qa 换成
 * elegant_vocab），卡片区还按老模板渲染就是「所见非所得」。
 */
function setCardType(value) {
  if (!value) return;
  const hasCards = state.cards.length > 0;
  const prevTemplate = state.templateId;
  state.cardType = value;

  const group = document.getElementById("card-type");
  if (group) {
    group.querySelectorAll("button").forEach((b) => {
      b.classList.toggle("active", b.dataset.value === value);
    });
  }
  // 只有互动题型会打包交互脚本，那行说明也只对它们有意义。
  const note = document.getElementById("card-type-note");
  if (note) note.hidden = !IX_TEMPLATE_BY_TYPE[value];

  // 词根词缀开关只在词汇卡下有意义（qa/cloze/互动题型没有词根概念）
  const etymSection = document.getElementById("etymology-section");
  if (etymSection) etymSection.style.display = (value === "vocab") ? "" : "none";

  renderTemplateGrid();
  refreshCardsIfAny();
  // 空状态那张演示卡也要跟着换——它是「所见即所得」的样板，
  // 左边选了填空、右边还演词汇卡，就是自打脸。
  renderDemoCard();

  // 已经生成过卡片又换了模板 → 卡片是按老模板生成的，字段对不上新模板
  //（问答卡切到互动题型，卡片里没有 options），卡片区会变成一排空壳。
  // 不提示的话用户只会觉得「怎么突然没内容了」。
  if (hasCards && state.templateId !== prevTemplate) {
    showToast("卡片类型已切换，请重新生成以套用新题型", "info", 3200);
  }
}

/** 兼容旧调用名（互动模板反向联动时用的就是它）。 */
function syncCardTypePills(value) {
  setCardType(value);
}

/* ---------- 单选药丸逻辑 ---------- */
function bindPillGroups() {
  // 卡片类型。模板的联动（推荐 / 绑定 / 过滤）全在 setCardType 里，
  // 这里只负责把意图传进去——分散在两处就会再次出现「药丸和模板不同步」。
  document.querySelectorAll("#card-type button").forEach((btn) => {
    btn.addEventListener("click", () => {
      const value = btn.dataset.value;
      if (value === state.cardType) return;   // 重复点同一项不做无谓重绘
      setCardType(value);
    });
  });

  // 数量偏好
  document.querySelectorAll("#count-mode button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#count-mode button").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      state.countMode = btn.dataset.value;
    });
  });

  // 细节深度
  document.querySelectorAll("#detail-mode button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#detail-mode button").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      state.detailMode = btn.dataset.value;
      const hint = document.getElementById("detail-hint");
      hint.style.display = btn.dataset.value === "detailed" ? "block" : "none";
    });
  });

  // 词根词缀开关（仅词汇卡）
  const etymCheck = document.getElementById("etymology-check");
  if (etymCheck) {
    etymCheck.addEventListener("change", () => {
      state.etymology = etymCheck.checked;
    });
  }
}

/* ---------- 输入 Tabs 切换 ---------- */
function bindInputTabs() {
  const tabs = document.querySelectorAll("#input-tabs button");
  const paramMatrix = document.querySelector(".param-matrix");
  const actionFooter = document.querySelector(".action-footer");
  tabs.forEach(tab => {
    tab.setAttribute("aria-pressed",String(tab.classList.contains("active")));
    tab.setAttribute("aria-controls","pane-" + tab.dataset.mode);
    tab.addEventListener("click", () => {
      tabs.forEach(t => {
        t.classList.toggle("active",t === tab);
        t.setAttribute("aria-pressed",String(t === tab));
      });
      const mode = tab.dataset.mode;
      document.getElementById("pane-text").style.display = mode === "text" ? "block" : "none";
      document.getElementById("pane-file").style.display = mode === "file" ? "block" : "none";
      const pRetheme = document.getElementById("pane-retheme");
      if (pRetheme) pRetheme.style.display = mode === "retheme" ? "block" : "none";
      const pEnhance = document.getElementById("pane-enhance");
      if (pEnhance) pEnhance.style.display = mode === "enhance" ? "block" : "none";

      // 🔴 翻新老卡包 / AI 助记强化都是「上传 .apkg 处理已有卡包」，不生成新卡，
      //    也不需要选类型/模板/数量。若不隐藏参数区和主生成按钮，用户会同时看到
      //    「一键生成卡片」+「换肤导出」+「助记强化」一堆互不对应的操作。
      //    这两个模式下只保留各自 pane 里自己的操作按钮。
      const isApkgMode = mode === "retheme" || mode === "enhance";
      // 文档导入（file）也走渐进式：没传文件前先收起参数区，传完再展开。
      const hideParams = isApkgMode || (mode === "file" && !state.uploadedFile);
      if (paramMatrix) paramMatrix.style.display = hideParams ? "none" : "";
      if (actionFooter) actionFooter.style.display = hideParams ? "none" : "";
      // 🔴 「试试」样本胶囊只在文本解析 Tab 有意义；翻新/文档/强化下纯属占位，隐藏。
      const samplePills = document.querySelector(".sample-pills");
      if (samplePills) samplePills.style.display = mode === "text" ? "" : "none";
    });
  });
}

/* ---------- AI 特别指令与快捷标签 ---------- */
function bindInstructionTags() {
  const container = document.getElementById("instruction-tags");
  const input = document.getElementById("input-instruction");
  if (!container || !input) return;
  container.querySelectorAll(".instruction-tag").forEach(tag => {
    tag.addEventListener("click", () => {
      const text = tag.dataset.text || tag.textContent.trim();
      if (!input.value.trim()) {
        input.value = text;
      } else if (!input.value.includes(text)) {
        input.value += "；" + text;
      }
      input.focus();
    });
  });
}

/* ---------- 字符统计与清空 ---------- */
// 前端轻量估算卡片数：识别「课时清单」的词目密度，否则按字符密度粗估。
// 与后端 credits._estimate_card_count 语义对齐，但只做纯前端、零请求的版本。
function _estimateCards(text) {
  if (!text || !text.trim()) return 0;
  const lines = text.split("\n");
  // 课时清单：找「课时N」标题行，统计后续词条串的分词数
  let lessonIdx = [];
  for (let i = 0; i < lines.length; i++) {
    if (/课时\s*\d+/.test(lines[i])) lessonIdx.push(i);
  }
  if (lessonIdx.length >= 20) {
    let total = 0;
    for (let k = 0; k < lessonIdx.length; k++) {
      const end = k + 1 < lessonIdx.length ? lessonIdx[k + 1] : lines.length;
      for (let j = lessonIdx[k] + 1; j < end; j++) {
        const tokens = lines[j].trim().split(/[\s,，、;；]+/).filter(Boolean);
        total += tokens.length;
      }
    }
    if (total >= 30) return total;
  }
  // 普通长文：约 80~120 字一张卡
  return Math.max(1, Math.round(text.trim().length / 100));
}

function bindCharCount() {
  const ta = document.getElementById("input-text");
  const counter = document.getElementById("char-count");
  const estimate = document.getElementById("estimate");
  const clearBtn = document.getElementById("clear-btn");

  ta.addEventListener("input", () => {
    const len = ta.value.trim().length;
    counter.textContent = len;
    clearBtn.style.display = len > 0 ? "inline-block" : "none";

    estimate.textContent = len ? `预计约 ${_estimateCards(ta.value)} 张，按实际用量结算` : "等待输入";
  });
}

function clearInput() {
  const ta = document.getElementById("input-text");
  ta.value = "";
  ta.dispatchEvent(new Event("input"));
}

/* ---------- 一键样本 ---------- */
function bindSamples() {
  document.querySelectorAll(".sample-pill").forEach(pill => {
    pill.addEventListener("click", async () => {
      const key = pill.dataset.sample;
      const sample = SAMPLES[key];
      if (!sample) return;

      const ta = document.getElementById("input-text");
      const previous = ta.value;
      if (previous.trim() && previous !== sample.text) {
        const replace = await showConfirm("当前文本会替换为示例。已选文档仍会保留。", {
          title: "使用示例材料？", confirmText: "替换文本", cancelText: "保留草稿"
        });
        if (!replace || previous !== ta.value) return;
      }
      document.querySelector(`#input-tabs [data-mode="text"]`).click();
      ta.value = sample.text;
      ta.dispatchEvent(new Event("input"));

      // 联动切换类型与模板：selectTemplate 会顺着模板反查它适用的卡片类型
      // 并把上面那排药丸一起切过去，这里不必再手动点一遍药丸
      //（点两次会多跑一轮网格重建 + 卡片重绘）。
      selectTemplate(sample.template);
    });
  });
}

/* ---------- 文档上传 ---------- */
function bindDropzone() {
  const dropzone = document.getElementById("dropzone");
  const fileInput = document.getElementById("file-input");
  const parsedHint = document.getElementById("parsed-hint");
  const fileNameSpan = document.getElementById("parsed-file-name");
  const fileStatSpan = document.getElementById("parsed-file-stat");
  const removeBtn = document.getElementById("btn-remove-file");

  dropzone.addEventListener("click", e => { if (e.target !== fileInput) fileInput.click(); });
  dropzone.addEventListener("keydown", e => {
    if (e.target === dropzone && ["Enter"," "].includes(e.key)) {
      e.preventDefault();
      fileInput.click();
    }
  });
  dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    if (e.dataTransfer.files.length) handleFile(e.dataTransfer.files[0]);
  });

  fileInput.addEventListener("change", () => {
    if (fileInput.files.length) handleFile(fileInput.files[0]);
  });

  removeBtn.addEventListener("click", () => {
    const restoreFocus = document.activeElement === removeBtn;
    state.uploadedFile = null;
    fileInput.value = "";
    parsedHint.style.display = "none";
    dropzone.style.display = "block";
    if (restoreFocus) dropzone.focus();
    // 移除文件后收起参数区，回到渐进式初始态
    const paramMatrix = document.querySelector(".param-matrix");
    const actionFooter = document.querySelector(".action-footer");
    if (paramMatrix) paramMatrix.style.display = "none";
    if (actionFooter) actionFooter.style.display = "none";
  });

  function handleFile(file) {
    const ALLOWED = [".txt", ".docx", ".pdf", ".pptx", ".xlsx", ".md", ".markdown", ".csv"];
    const ext = file.name.lastIndexOf(".") >= 0
      ? file.name.slice(file.name.lastIndexOf(".")).toLowerCase()
      : "";
    if (!ALLOWED.includes(ext)) {
      showToast("支持格式：.docx .pdf .pptx .xlsx .md .txt .csv", "error");
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      showToast("文件不可超过 15MB", "error");
      return;
    }

    const keyboardUpload = document.activeElement === dropzone;
    state.uploadedFile = file;
    dropzone.style.display = "none";
    parsedHint.style.display = "flex";
    fileNameSpan.textContent = file.name;
    fileStatSpan.textContent = `${(file.size / 1024).toFixed(1)} KB · 准备就绪`;
    if (keyboardUpload) {
      parsedHint.tabIndex = -1;
      parsedHint.setAttribute("role", "group");
      parsedHint.setAttribute("aria-labelledby", "parsed-file-name parsed-file-stat");
      parsedHint.focus();
    }
    // 渐进式：文件就绪后展开卡片类型/模板/数量配置
    const paramMatrix = document.querySelector(".param-matrix");
    const actionFooter = document.querySelector(".action-footer");
    if (paramMatrix) paramMatrix.style.display = "";
    if (actionFooter) actionFooter.style.display = "";
  }
}

/* ---------- 🎴 翻新老卡包绑定 ---------- */
function bindRetheme() {
  const dropzone = document.getElementById("retheme-dropzone");
  const fileInput = document.getElementById("retheme-file-input");
  const hint = document.getElementById("retheme-hint");
  const fileNameSpan = document.getElementById("retheme-file-name");
  const fileStatSpan = document.getElementById("retheme-file-stat");
  const clearBtn = document.getElementById("btn-retheme-clear");
  const runBtn = document.getElementById("btn-retheme-run");
  const configWrap = document.getElementById("retheme-config");

  let apkgFile = null;
  let rethemeTemplateId = "modern_qa";
  let rethemeCards = [];

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      if (e.dataTransfer.files.length) handleApkg(e.dataTransfer.files[0]);
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files.length) handleApkg(fileInput.files[0]);
    });
  }

  // 换肤只产出 front/back 卡片，互动题型（interactive_*）需要 Options/Items/Pairs
  // 字段，结构对不上 → 从换肤模板里剔除。
  function renderRethemeTplGrid() {
    const grid = document.getElementById("retheme-tpl-grid");
    if (!grid) return;
    const tpls = TEMPLATES_META.filter((t) => !String(t.id).startsWith("interactive_"));
    grid.dataset.count = String(tpls.length);
    grid.innerHTML = "";
    tpls.forEach((tpl) => {
      const item = document.createElement("div");
      item.className = `tpl-item ${tpl.id === rethemeTemplateId ? "active" : ""}`;
      item.dataset.tplId = tpl.id;
      item.innerHTML = `
        ${tpl.renderPreview()}
        <div class="tpl-info">
          <span class="tpl-name">${tpl.name}</span>
          <span class="tpl-tag">${tpl.tag}</span>
        </div>
      `;
      item.addEventListener("click", () => {
        rethemeTemplateId = tpl.id;
        grid.querySelectorAll(".tpl-item").forEach((el) => el.classList.toggle("active", el.dataset.tplId === tpl.id));
      });
      grid.appendChild(item);
    });
  }

  function renderRethemeCardList(cards, total) {
    const list = document.getElementById("retheme-card-list");
    const countEl = document.getElementById("retheme-card-count");
    if (!list) return;
    if (countEl) countEl.textContent = `共 ${total} 张 · 展示前 ${Math.min(cards.length, 8)} 张`;
    list.innerHTML = cards.slice(0, 8).map((c, i) => `
      <div class="retheme-card-item">
        <div class="retheme-card-idx">${i + 1}</div>
        <div class="retheme-card-body">
          <div class="retheme-card-front">${escapeHtml(c.front || "")}</div>
          ${c.back ? `<div class="retheme-card-back">${escapeHtml(c.back)}</div>` : ""}
        </div>
      </div>
    `).join("");
  }

  async function handleApkg(file) {
    if (!file.name.toLowerCase().endsWith(".apkg")) {
      showToast("请上传 .apkg 格式的卡包文件", "error");
      return;
    }
    apkgFile = file;
    dropzone.style.display = "none";
    hint.style.display = "flex";
    fileNameSpan.textContent = file.name;
    fileStatSpan.textContent = "正在快速解析卡包...";

    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await fetch("/api/apkg/unpack", { method: "POST", body: fd });
      const info = await res.json();
      if (res.ok && info.total) {
        rethemeCards = info.cards || [];
        fileStatSpan.textContent = `成功提取 ${info.total} 张卡片 · 下方选模板后一键换肤导出`;
        renderRethemeTplGrid();
        renderRethemeCardList(rethemeCards, info.total);
        if (configWrap) configWrap.style.display = "block";
      } else {
        fileStatSpan.textContent = (info && info.detail) ? info.detail : "解析失败，请确认是合法 .apkg";
      }
    } catch (e) {
      fileStatSpan.textContent = "解析失败，请重试";
    }
  }

  if (clearBtn) {
    clearBtn.addEventListener("click", () => {
      apkgFile = null;
      rethemeCards = [];
      if (fileInput) fileInput.value = "";
      hint.style.display = "none";
      dropzone.style.display = "block";
      if (configWrap) configWrap.style.display = "none";
    });
  }

  if (runBtn) {
    runBtn.addEventListener("click", async () => {
      if (!apkgFile) {
        showToast("请先选择要翻新的 .apkg 卡包", "error");
        return;
      }
      runBtn.disabled = true;
      runBtn.textContent = "正在换肤打包...";
      const fd = new FormData();
      fd.append("file", apkgFile);
      fd.append("template_id", rethemeTemplateId || "modern_qa");
      const deckName = apkgFile.name.replace(/\.apkg$/i, "") + "-高颜值翻新版";
      fd.append("deck_name", deckName);

      try {
        const res = await fetch("/api/apkg/retheme", {
          method: "POST",
          headers: { ...authHeaders() },
          body: fd,
        });
        if (res.status === 401) {
          const err = await res.json().catch(() => ({}));
          openLoginModal(err.detail || "请先登录后使用卡包换肤");
          throw new Error("请先登录");
        }
        if (res.status === 402) {
          const err = await res.json().catch(() => ({}));
          showToast(err.detail || "卡包换肤是会员专享功能", "error", 4200);
          openPricingModal && openPricingModal();
          throw new Error("非会员");
        }
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err.detail || "换肤导出失败");
        }
        const blob = await readDeckResponse(res);
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `${deckName}.apkg`;
        a.click();
        URL.revokeObjectURL(url);
        showToast("🎉 老卡包换肤成功！已开始下载", "success", 4000);
      } catch (err) {
        if (err.message !== "请先登录" && err.message !== "非会员") {
          showToast(err.message, "error");
        }
      } finally {
        runBtn.disabled = false;
        runBtn.textContent = "🎨 换肤导出";
      }
    });
  }
}

/* ---------- 🧠 AI 助记强化绑定（独立入口 + 进度条 + VIP 拦截） ---------- */
function bindEnhance() {
  const dropzone = document.getElementById("enhance-dropzone");
  const fileInput = document.getElementById("enhance-file-input");
  const hint = document.getElementById("enhance-hint");
  const fileNameSpan = document.getElementById("enhance-file-name");
  const fileStatSpan = document.getElementById("enhance-file-stat");
  const clearBtn = document.getElementById("btn-enhance-clear");
  const runBtn = document.getElementById("btn-enhance-run");
  const progressWrap = document.getElementById("enhance-progress");
  const progressText = document.getElementById("enhance-progress-text");
  const progressPct = document.getElementById("enhance-progress-pct");
  const progressFill = document.getElementById("enhance-progress-fill");

  let apkgFile = null;

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      if (e.dataTransfer.files.length) handleEnhanceFile(e.dataTransfer.files[0]);
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files.length) handleEnhanceFile(fileInput.files[0]);
    });
  }

  async function handleEnhanceFile(file) {
    if (!file.name.toLowerCase().endsWith(".apkg")) {
      showToast("请上传 .apkg 格式的卡包文件", "error");
      return;
    }
    apkgFile = file;
    dropzone.style.display = "none";
    hint.style.display = "flex";
    fileNameSpan.textContent = file.name;
    fileStatSpan.textContent = "正在解析卡包...";

    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await fetch("/api/apkg/unpack", { method: "POST", body: fd });
      const info = await res.json();
      if (res.ok && info.total) {
        fileStatSpan.textContent = `成功提取 ${info.total} 张卡片 · 点击下方开始助记强化`;
      }
    } catch (e) {
      fileStatSpan.textContent = "已就绪 · 点击开始助记强化";
    }
  }

  if (clearBtn) {
    clearBtn.addEventListener("click", () => {
      apkgFile = null;
      if (fileInput) fileInput.value = "";
      hint.style.display = "none";
      dropzone.style.display = "block";
      if (progressWrap) progressWrap.style.display = "none";
    });
  }

  if (runBtn) {
    runBtn.addEventListener("click", async () => {
      if (!apkgFile) {
        showToast("请先选择要强化的 .apkg 卡包", "error");
        return;
      }

      runBtn.disabled = true;
      runBtn.textContent = "AI 正在提炼口诀...";
      if (progressWrap) progressWrap.style.display = "block";
      if (progressText) progressText.textContent = "正在解析卡包...";
      if (progressFill) progressFill.style.width = "0%";
      if (progressPct) progressPct.textContent = "0%";

      const fd = new FormData();
      fd.append("file", apkgFile);
      fd.append("template_id", state.templateId || "modern_qa");
      const deckName = apkgFile.name.replace(/\.apkg$/i, "") + "-AI助记强化版";

      try {
        const res = await fetch("/api/apkg/enhance", {
          method: "POST",
          headers: { ...authHeaders() },
          body: fd,
        });

        if (res.status === 401) {
          const err = await res.json().catch(() => ({}));
          openLoginModal(err.detail || "请先登录后使用助记强化");
          throw new Error("请先登录");
        }
        if (res.status === 402) {
          const err = await res.json().catch(() => ({}));
          // VIP 专属：引导开通会员
          showToast(err.detail || "AI 助记强化是会员专享功能", "error", 4200);
          openPricingModal && openPricingModal();
          throw new Error("非会员");
        }
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err.detail || "助记强化失败");
        }

        // SSE 流式进度
        const reader = res.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        let finalCards = null;

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop();
          for (const line of lines) {
            const trimmed = line.trim();
            if (!trimmed.startsWith("data: ")) continue;
            try {
              const ev = JSON.parse(trimmed.slice(6));
              if (ev.step === "error") {
                throw new Error(ev.message || "助记强化遇到异常");
              }
              if (ev.step === "parsed") {
                if (progressText) progressText.textContent = `已解析 ${ev.total} 张卡片，开始提炼口诀...`;
                if (progressFill) progressFill.style.width = "8%";
                if (progressPct) progressPct.textContent = "8%";
              } else if (ev.step === "enhancing") {
                if (progressText) progressText.textContent = `正在提炼第 ${ev.batch}/${ev.total_batches} 批（已处理 ${ev.cards_done}/${ev.cards_total} 张，已生成 ${ev.cumulative_enhanced} 条口诀）`;
                if (progressFill) progressFill.style.width = ev.percent + "%";
                if (progressPct) progressPct.textContent = ev.percent + "%";
              } else if (ev.step === "done") {
                finalCards = ev.cards;
                if (progressText) progressText.textContent = `口诀提炼完成！共 ${ev.enhanced}/${ev.total} 张卡生成口诀，正在打包...`;
                if (progressFill) progressFill.style.width = "100%";
                if (progressPct) progressPct.textContent = "100%";
              }
            } catch (e) {
              if (e.message && e.message.includes("助记强化遇到异常")) throw e;
            }
          }
        }

        if (!finalCards || !finalCards.length) {
          showToast("未能完成助记强化，请稍后重试", "error");
          return;
        }

        // 复用 /api/export 打包下载（强化后的卡片）
        const exportRes = await fetch("/api/export", {
          method: "POST",
          headers: { "Content-Type": "application/json", ...authHeaders() },
          body: JSON.stringify({ cards: finalCards, deck_name: deckName, template_id: state.templateId || "modern_qa" }),
        });
        if (!exportRes.ok) {
          const err = await exportRes.json().catch(() => ({}));
          throw new Error(err.detail || "打包下载失败");
        }
        const blob = await readDeckResponse(exportRes);
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `${deckName}.apkg`;
        a.click();
        URL.revokeObjectURL(url);
        showToast("🎉 AI 助记口诀已注入卡包！已开始下载", "success", 4500);
      } catch (err) {
        if (err.message !== "请先登录" && err.message !== "非会员") {
          showToast(err.message || "助记强化失败", "error");
        }
      } finally {
        runBtn.disabled = false;
        runBtn.textContent = "🧠 开始助记强化";
      }
    });
  }
}

/* 只保存任务编号和版式。请求已送出时，恢复只允许 GET，绝不重发制卡 POST。 */
const TASK_KEY = "ankicraft_active_task_id";
const LAYOUT_KEY = "ankicraft_active_layout";
const validTaskId = id => typeof id === "string" && /^[a-zA-Z0-9_-]{1,128}$/.test(id);
let pendingTask = null;
function activeTask() {
  if (pendingTask) return pendingTask;
  try {
    const id = localStorage.getItem(TASK_KEY);
    if (!validTaskId(id)) return null;
    const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) || "null");
    pendingTask = saved?.id === id && templateSupportsType(saved.templateId, saved.cardType)
      ? {id, templateId:saved.templateId, cardType:saved.cardType} : {id};
    return pendingTask;
  } catch (_) { return null; }
}
function showTaskAction() {
  const action = document.getElementById("task-actions");
  if (action) action.hidden = !activeTask() || !!state._genAbortCtrl;
}
function rememberTask(id) {
  if (!validTaskId(id)) return "";
  pendingTask = {id, cardType:state.cardType, templateId:state.templateId};
  try {
    localStorage.setItem(TASK_KEY, id);
    localStorage.setItem(LAYOUT_KEY, JSON.stringify(pendingTask));
  } catch (_) { /* 仍可在当前页查询 */ }
  return id;
}
function clearTask(id) {
  if (!id || pendingTask?.id === id) pendingTask = null;
  try {
    if (!id || localStorage.getItem(TASK_KEY) === id) {
      localStorage.removeItem(TASK_KEY);
      localStorage.removeItem(LAYOUT_KEY);
    }
  } catch (_) { /* 隐私窗口可能禁止本地存储 */ }
  showTaskAction();
}
function assertWaiting(signal) {
  if (signal?.aborted) throw new DOMException("Stopped", "AbortError");
}
function taskFailure(message) {
  return Object.assign(new Error(message), {terminal:true});
}
function requireCards(result) {
  if (!result) throw new Error("未确认生成结果。请先核对账户记录，避免重复提交。");
  if (!Array.isArray(result.cards) || !result.cards.length) {
    throw taskFailure("没有收到有效卡片，请先核对材料及账户记录。");
  }
  return result;
}
async function pollTaskUntilDone(taskId, callbacks = {}) {
  const signal = state._genAbortCtrl?.signal;
  const until = Date.now() + 90000;
  let failed = 0;
  for (let attempt = 0; Date.now() < until; attempt++) {
    if (attempt) await new Promise(resolve => setTimeout(resolve, 1500));
    assertWaiting(signal);
    let task;
    try {
      const resp = await fetchWithTimeout("/api/generate/task/" + encodeURIComponent(taskId), {signal}, 12000);
      if ([401,403,404,410].includes(resp.status)) {
        throw taskFailure("原任务已失效或当前账号无权查看。请先核对账户记录。");
      }
      if (!resp.ok) throw new Error();
      task = await resp.json();
      assertWaiting(signal);
      if (!task || !["running","done","error"].includes(task.status)) throw new Error();
      failed = 0;
    } catch (error) {
      assertWaiting(signal);
      if (error.terminal) throw error;
      if (++failed >= 3) break;
      continue;
    }
    callbacks.onProgress?.(task.percent, task.message);
    if (task.pilot) callbacks.onPilot?.(task.pilot);
    if (task.workers) callbacks.onWorkerUpdate?.(task.workers);
    if (task.status === "done") return requireCards(task);
    if (task.status === "error") throw taskFailure(task.error || task.message || "生成未完成，请核对账户记录。");
  }
  throw new Error("暂时无法确认结果。网络恢复后可继续查看原任务，无需重新制卡。");
}

/* ---------- 用户卡包库：保存 / 回看 / 重导出 ---------- */

async function handleSaveDeck() {
  if (!state.cards || state.cards.length === 0) {
    showToast("还没有可保存的卡片，请先生成", "warning");
    return;
  }
  const title = (document.getElementById("deck-name")?.value || "未命名卡包").trim();
  const resp = await fetch("/api/decks/save", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({
      title: title,
      cards: state.cards,
      card_type: state.cardType,
      template_id: state.templateId,
    }),
  });
  const data = await resp.json();
  if (resp.status === 401) {
    openLoginModal("登录后才能保存卡包");
    return;
  }
  if (!resp.ok || !data.ok) {
    showToast(data.detail || "保存失败，请稍后重试", "error");
    return;
  }
  showToast(`已保存「${data.deck.title}」（${data.used}/${data.limit}）`, "success");
}

async function openMyDecks() {
  const modal = document.getElementById("mydecks-modal");
  const list = document.getElementById("mydecks-list");
  const hint = document.getElementById("mydecks-count-hint");
  if (!modal) return;

  modal.style.display = "flex";
  list.innerHTML = `<div class="mydecks-empty">加载中...</div>`;

  const resp = await fetch("/api/decks", { headers: authHeaders() });
  const data = await resp.json();

  if (resp.status === 401) {
    list.innerHTML = `<div class="mydecks-empty">请先登录</div>`;
    openLoginModal("登录后查看我的卡包");
    return;
  }

  if (hint) hint.textContent = `已保存 ${data.used || 0} / ${data.limit || 10} 个卡包`;

  const decks = data.decks || [];
  if (!decks.length) {
    list.innerHTML = `<div class="mydecks-empty">还没有保存的卡包。生成卡片后点「保存卡包」即可。</div>`;
    return;
  }

  list.innerHTML = decks.map(d => `
    <div class="mydeck-item">
      <div class="md-info">
        <div class="md-title">${escapeHtml(d.title)}</div>
        <div class="md-meta">${d.card_count} 张 · ${escapeHtml(d.card_type)} · ${fmtTime(d.updated_at)}</div>
      </div>
      <div class="md-actions">
        <button class="md-btn" data-act="load" data-id="${d.id}">载入</button>
        <button class="md-btn" data-act="export" data-id="${d.id}">导出</button>
        <button class="md-btn danger" data-act="del" data-id="${d.id}">删除</button>
      </div>
    </div>
  `).join("");

  list.querySelectorAll(".md-btn").forEach(btn => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.id;
      const act = btn.dataset.act;
      if (act === "del") {
        await deleteDeck(id);
        openMyDecks();
      } else if (act === "load") {
        await loadDeck(id);
        modal.style.display = "none";
      } else if (act === "export") {
        await exportSavedDeck(id, btn);
      }
    });
  });
}

async function deleteDeck(id) {
  const resp = await fetch(`/api/decks/${id}`, { method: "DELETE", headers: authHeaders() });
  if (resp.ok) {
    showToast("卡包已删除", "success");
  } else {
    const d = await resp.json().catch(() => ({}));
    showToast(d.detail || "删除失败", "error");
  }
}

async function loadDeck(id) {
  const resp = await fetch(`/api/decks/${id}`, { headers: authHeaders() });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    showToast(data.detail || "加载失败", "error");
    return;
  }
  const deck = data.deck;
  state.cards = deck.cards || [];
  state.cardType = deck.card_type || "qa";
  state.templateId = deck.template_id || "modern_qa";
  state.studyIndex = 0;
  state.studyFlipped = false;
  document.getElementById("deck-name").value = deck.title || "";
  state.deckName = deck.title || "";

  document.getElementById("empty-state").style.display = "none";
  document.getElementById("card-workshop").style.display = "flex";
  renderCards();
  renderStudyCard();
  updateToolbarMeta();
  showToast(`已载入「${deck.title}」（${state.cards.length} 张）`, "success");
}

/**
 * 从已保存的卡包重新导出 .apkg。
 *
 * 🔴 这里以前是 `window.location.href = /api/decks/{id}/export`，
 *    而那个接口是 **POST** —— 浏览器发的是 GET，只会拿到 405，
 *    用户点了「导出」什么都不发生（也没有报错，最难查的那种）。
 *    现在改成带 token 的 POST + blob 下载，与「导出」按钮同一条路。
 */
async function exportSavedDeck(id, btn) {
  const label = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "打包中…"; }
  try {
    const resp = await fetch(`/api/decks/${id}/export`, {
      method: "POST",
      headers: authHeaders(),
    });
    if (resp.status === 401) {
      openLoginModal("登录后才能导出卡包");
      return;
    }
    if (!resp.ok) {
      const d = await resp.json().catch(() => ({}));
      showToast(d.detail || "导出失败", "error");
      return;
    }
    const blob = await readDeckResponse(resp);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    // 文件名优先用响应头里的（后端已做过非法字符清洗），拿不到再退回默认
    const cd = resp.headers.get("Content-Disposition") || "";
    const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
    a.download = m ? decodeURIComponent(m[1]) : "Anki记忆卡包.apkg";
    a.click();
    URL.revokeObjectURL(url);
    showToast("已开始下载 .apkg 文件", "success");
  } catch (e) {
    showToast("导出失败：" + e.message, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/* ---------- 拆卡方案确认弹窗 ---------- */
function showPlanConfirm(plan) {
  return new Promise((resolve) => {
    const modal = document.getElementById("plan-modal");
    if (!modal) { resolve(false); return; }

    // 填充内容
    const docKind = document.getElementById("plan-doc-kind");
    const total = document.getElementById("plan-total");
    const points = document.getElementById("plan-points");
    const samples = document.getElementById("plan-samples");
    if (docKind) docKind.textContent = `材料：${plan.doc_kind || "未识别"}`;
    if (total) total.textContent = `计划：约 ${plan.total || 0} 张`;

    if (points) {
      const pts = (plan.points || []).slice(0, 12);
      points.innerHTML = pts.length
        ? pts.map(p => `<span class="plan-point">${escapeHtml(p)}</span>`).join("")
        : `<span class="plan-point">（AI 未列出考点清单）</span>`;
    }

    if (samples) {
      const smps = (plan.samples || []).slice(0, 3);
      samples.innerHTML = smps.map(s => {
        const front = s.front || s.text || "";
        let back = s.back || "";
        // 词汇卡：背面拼上音标/词性/例句，让用户看到完整效果
        if (!back && s.example) back = s.example;
        return `<div class="plan-sample">
          <div class="ps-front">${escapeHtml(front)}</div>
          <div class="ps-back">${escapeHtml(back) || "（背面待生成）"}</div>
        </div>`;
      }).join("");
    }

    modal.style.display = "flex";

    const confirm = document.getElementById("plan-confirm");
    const skip = document.getElementById("plan-skip");
    const closeX = document.getElementById("plan-close-x");

    const keepFocus = event => {
      if (event.key !== "Tab") return;
      const buttons = [closeX, confirm, skip].filter(Boolean);
      const first = buttons[0], last = buttons[buttons.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    modal.addEventListener("keydown", keepFocus);
    const cleanup = () => {
      modal.style.display = "none";
      modal.removeEventListener("keydown", keepFocus);
      confirm && confirm.removeEventListener("click", onConfirm);
      skip && skip.removeEventListener("click", onSkip);
      closeX && closeX.removeEventListener("click", onSkip);
    };
    const onConfirm = () => { cleanup(); resolve(true); };
    const onSkip = () => { cleanup(); resolve(false); };
    skip?.focus();

    confirm && confirm.addEventListener("click", onConfirm);
    skip && skip.addEventListener("click", onSkip);
    closeX && closeX.addEventListener("click", onSkip);
  });
}

/* ---------- 语义质检结果提示 ---------- */
function handleAuditEvent(audit) {
  if (!audit || !audit.flagged || audit.flagged.length === 0) return;
  const idx = audit.flagged.map(f => f.index + 1).join("、");
  showToast(
    `质量复查：第 ${idx} 张卡可能有问题（${audit.flagged.length} 张），可点卡片右上角「重修」优化`,
    "warning",
    6000
  );
  // 存下可疑卡索引，供后续高亮
  state.auditFlagged = audit.flagged.map(f => f.index);
}

/* 把一次生成的结果渲染到工作台（handleGenerate 与刷新恢复共用） */
function applyGeneratedResult(data) {
  state.cards = data.cards;
  state.quality = data.quality;
  state.studyIndex = 0;
  state.studyFlipped = false;
  state.anonTrial = !!data.anon;   // 免登录试用标记

  // 扣减积分：以服务端返回的个人余额为准（免登录为 null，不改本地展示）
  if (typeof data.quota === "number") {
    state.quota = data.quota;
  }
  updateQuotaDisplay();

  // 默认卡组名智能命名
  let defaultDeck = "";
  if (state.docTopic) {
    defaultDeck = `《${state.docTopic}》-Anki小工坊`;
  } else if (data.deck_title) {
    defaultDeck = `${data.deck_title}-Anki小工坊`;
  } else {
    defaultDeck = `《精选记忆卡包》-Anki小工坊`;
  }
  const deckNameEl = document.getElementById("deck-name");
  if (deckNameEl) deckNameEl.value = defaultDeck;
  state.deckName = defaultDeck;

  // 切换到工作台展示
  document.getElementById("empty-state").style.display = "none";
  document.getElementById("card-workshop").style.display = "flex";

  renderCards();
  renderStudyCard();
  updateToolbarMeta();

  if (data.anon) {
    // 免登录试用成功了，别在这里催注册 —— 用户正看着卡片。
    // 只在导出那一步才需要账号，到那时再讲（见 executeDownload）。
    showToast(`已生成 ${data.cards.length} 张卡！导出 .apkg 时注册一个账号就行`, "success", 4200);
  } else if (data.cost > 0) {
    showToast(`已生成 ${data.cards.length} 张卡。本次用量折合 ${data.cost} 积分，实扣请核对账户余额。`, "success");
  }
}

/* 刷新后继续查看，完成时恢复原题型和模板。 */
async function restoreActiveTask() {
  const task = activeTask();
  if (!task || state._genAbortCtrl) return;
  const loading = document.getElementById("loading");
  const stepText = document.getElementById("loading-step-text");
  const btn = document.getElementById("generate-btn");
  if (!loading || !btn) return;
  const ctrl = new AbortController();
  state._genAbortCtrl = ctrl;
  state._genUserAborted = false;
  btn.disabled = true;
  showTaskAction();
  loading.style.display = "flex";
  stepText.textContent = "正在查询上次制卡结果…";
  GEN_PROGRESS.start();
  armStuckWatch(STUCK_DELAY_FIRST);
  try {
    const result = await pollTaskUntilDone(task.id, {
      onProgress: (p, msg) => {
        if (Number.isFinite(p)) GEN_PROGRESS.set(p);
        if (msg) stepText.textContent = msg;
      }
    });
    assertWaiting(ctrl.signal);
    const kind = result.cards[0].type || task.cardType || "qa";
    const type = templatesForType(kind).length ? kind : "qa";
    state.templateId = templateSupportsType(task.templateId, type) ? task.templateId : defaultTemplateFor(type);
    state.tplMemory[type] = state.templateId;
    setCardType(type);
    applyGeneratedResult(result);
    clearTask(task.id);
  } catch (err) {
    if (err.terminal) clearTask(task.id);
    if (!ctrl.signal.aborted) showToast(err.message, "error", 5500);
  } finally {
    state._genAbortCtrl = null;
    disarmStuckWatch();
    GEN_PROGRESS.reset();
    loading.style.display = "none";
    btn.disabled = false;
    showTaskAction();
  }
}

async function handleGenerate() {
  if (state._genAbortCtrl) return;
  if (activeTask()) return restoreActiveTask();
  const mode = document.querySelector("#input-tabs button.active")?.dataset?.mode || "text";
  if (mode !== "file" && mode !== "text") return;
  const field = document.getElementById("input-text");
  const file = mode === "file" ? state.uploadedFile : null;
  const textVal = mode === "text" ? field.value.trim() : "";
  if (!textVal && !file) {
    showToast("请先粘贴文本或上传文档材料", "error");
    return;
  }

  // 仅记录用户选择的方式和材料长度。
  try {
    const cardType = state.cardType || "qa";
    reportEvent("click_generate", {
      card_type: cardType,
      text_len: textVal.length,
      has_upload: !!file,
    });
  } catch (e) { /* 静默 */ }

  const btn = document.getElementById("generate-btn");
  const loading = document.getElementById("loading");
  const stepText = document.getElementById("loading-step-text");

  btn.disabled = true;
  loading.style.display = "flex";
  stepText.textContent = "正在分析材料并提取重点...";

  // [F-03] 每次生成重新建立取消信号与死亡开关
  state._genUserAborted = false;
  const ctrl = new AbortController();
  state._genAbortCtrl = ctrl;
  let activeTaskId = "";
  let submitted = false;
  armStuckWatch(STUCK_DELAY_FIRST);

  // 服务端返回第一个进度事件前不显示百分比。
  GEN_PROGRESS.start();

  // 计时器：让用户看到秒数在推进。
  // 静态的加载动画再好看，用户面对超过 5 秒的等待仍会怀疑「是不是卡了」。
  // 一个持续跳动的秒数是最低成本、最有效的「系统还活着」信号。
  // 与进度条是互补关系：进度条给「还有多久」的量感，秒数给「确实在动」的实证。
  clearInterval(state._loadTimer);
  const _t0 = Date.now();
  const _subEl = loading.querySelector(".loading-sub");
  if (_subEl) _subEl.textContent = LOADING_SUB_DEFAULT;
  state._loadTimer = setInterval(() => {
    const sec = Math.floor((Date.now() - _t0) / 1000);
    if (_subEl) _subEl.textContent = `已用 ${sec} 秒 · 正在整理卡片`;
  }, 1000);

  // 成功标记：决定结束时是「补满进度条并停留一瞬」还是「直接收起」。
  let _succeeded = false;

  try {
    let sourceText = textVal;

    // 若为文档上传：先解析文件提取文本，再走文本生成流程
    state.docTopic = "";
    if (file) {
      stepText.textContent = "正在快速解析文档内容...";
      const formData = new FormData();
      formData.append("file", file);
      const parseResp = await fetchWithTimeout("/api/parse", { method: "POST", body: formData, signal: ctrl.signal }, 60000);
      const parseData = await parseResp.json();
      assertWaiting(ctrl.signal);
      if (!parseResp.ok || !parseData.text) {
        throw new Error(parseData.detail || "文档解析失败，请检查文件格式");
      }
      sourceText = parseData.text.trim();
      if (!sourceText) {
        throw new Error("文档内容为空，无法提取文字");
      }
      // 隐藏栏可能已经有另一份文本草稿。
      if (!field.value.trim()) {
        field.value = sourceText;
        field.dispatchEvent(new Event("input"));
      }
      state.docTopic = (file.name || "").replace(/\.[^.]+$/, "").trim();
      if (state._genUserAborted) return;
    }

    const instructionVal = (document.getElementById("input-instruction")?.value || "").trim();

    // ===== 生成前确认环节（可选开关，默认关闭；开启会多一次模型往返）=====
    // 先让 AI 读一遍材料、给出拆卡方案与样例，用户确认后再全量生成，
    // 把「猜错用户意图」的废卡挡在成本最低的位置。默认关闭以缩短等待。
    // F-02 整改：原先无条件执行，等于每次生成都白等多一次模型往返；
    // 现改为工具页「先预览拆卡方案」开关，默认关，想看的人主动开。
    if (document.getElementById("preview-plan-check")?.checked) {
      stepText.textContent = "正在分析材料，生成制卡方案...";
      try {
        const planResp = await fetchWithTimeout("/api/generate/plan", {
          method: "POST", signal: ctrl.signal,
          headers: { "Content-Type": "application/json", ...authHeaders() },
          body: JSON.stringify({
            text: sourceText,
            card_type: state.cardType,
            count_mode: state.countMode,
            detail_mode: state.detailMode,
            instruction: instructionVal,
          }),
        }, 30000);
        const planData = await planResp.json();
        if (state._genUserAborted) return;
        if (planResp.ok && planData.ok && planData.plan) {
          // [FIX F-01] 弹出方案弹窗前，先隐藏加载遮罩，避免遮罩盖住弹窗导致用户点不到按钮
          loading.style.display = "none";
          clearInterval(state._loadTimer);
          // [F-03] 用户看方案可能看很久，这期间「卡住」计时必须暂停
          disarmStuckWatch();
          if (!await showPlanConfirm(planData.plan)) {
            requestAnimationFrame(() => document.getElementById("generate-btn")?.focus({preventScroll:true}));
            showToast("已返回修改，未提交制卡。");
            return;
          }
          // 用户确认后，重新显示遮罩并恢复计时器
          loading.style.display = "flex";
          // 正式流式生成重新给完整的 120 秒
          armStuckWatch(STUCK_DELAY_FIRST);
          state._loadTimer = setInterval(() => {
            const sec = Math.floor((Date.now() - _t0) / 1000);
            if (_subEl) _subEl.textContent = `已用 ${sec} 秒 · 正在整理卡片`;
          }, 1000);
        } else {
          showToast("方案暂不可用，未提交制卡。请稍后重试。", "error");
          return;
        }
      } catch (e) {
        if (ctrl.signal.aborted) return;
        showToast("未能读取方案，未提交制卡。请检查网络后重试。", "error");
        return;
      }
    }
    if (state._genUserAborted) return;

    assertWaiting(ctrl.signal);
    stepText.textContent = "已提交材料，正在等待制卡结果…";
    submitted = true;

    const resp = await fetch("/api/generate/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      // [F-03] 把中断信号交给 fetch，「强制关闭」时 reader 立即抛 AbortError
      signal: state._genAbortCtrl ? state._genAbortCtrl.signal : undefined,
      body: JSON.stringify({
        text: sourceText,
        card_type: state.cardType,
        count_mode: state.countMode,
        detail_mode: state.detailMode,
        template_id: state.templateId,
        instruction: instructionVal,
        etymology: state.etymology,
      }),
    });

    if (resp.status === 401) {
      const err = await resp.json().catch(() => ({}));
      // 401 在这里有两种含义：免登录额度用完，或登录态失效。
      // 文案以后端 detail 为准（后端写的是「注册后继续生成」那条），别覆盖它。
      openLoginModal(err.detail || "需要登录后才能继续生成");
      throw new Error("请先登录");
    }
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || "生成失败，请稍后重试");
    }

    assertWaiting(ctrl.signal);
    activeTaskId = rememberTask(resp.headers.get("X-Task-ID"));

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let data = null;

    // 重置拓扑协同视图
    const pilotStatus = document.getElementById("pilot-status-desc");
    const pilotSpecs = document.getElementById("pilot-spec-chips");
    const specFront = document.getElementById("spec-chip-front");
    const specBack = document.getElementById("spec-chip-back");
    const workersGrid = document.getElementById("workers-grid");
    const workersCountTag = document.getElementById("workers-count-tag");
    if (pilotStatus) pilotStatus.textContent = "正在拆解内容，制定制卡规则...";
    if (pilotSpecs) pilotSpecs.style.display = "none";
    if (workersGrid) workersGrid.innerHTML = "";
    if (workersCountTag) workersCountTag.textContent = "准备中...";

    try {
      streamLoop:
      while (true) {
        const { done, value } = await reader.read();
        assertWaiting(ctrl.signal);
        buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
        if (done && !buffer) break;
        const lines = buffer.split("\n");
        buffer = done ? "" : lines.pop();

        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed.startsWith("data:")) continue;
          try {
            const ev = JSON.parse(trimmed.slice(5).trimStart());
            if (!activeTaskId) activeTaskId = rememberTask(ev.task_id);
            if (ev.step === "error") {
              throw taskFailure(ev.message || "生成未完成，请先核对账户记录。");
            }
            if (typeof ev.percent === "number") {
              GEN_PROGRESS.set(Math.min(100, Math.max(0, ev.percent)));
            }
            if (ev.message) {
              stepText.textContent = ev.message;
            }

            // 拓扑节点事件分发
            if (ev.step === "pilot_start") {
              if (pilotStatus) pilotStatus.textContent = ev.message;
            } else if (ev.step === "pilot_done") {
              if (pilotStatus) pilotStatus.textContent = ev.message;
              if (ev.pilot) {
                if (pilotSpecs && specFront && specBack) {
                  specFront.textContent = "正面: " + (ev.pilot.front_spec || "问题");
                  specBack.textContent = "背面: " + (ev.pilot.back_spec || "答案");
                  pilotSpecs.style.display = "flex";
                }
                if (workersCountTag) {
                  workersCountTag.textContent = `预计 ${ev.pilot.total_target || 0} 张卡`;
                }
                if (workersGrid && Array.isArray(ev.pilot.workers)) {
                  workersGrid.innerHTML = ev.pilot.workers.map((w, idx) => `
                    <div class="worker-node-card is-running" id="worker-node-${escapeHtml(w.id)}" style="--idx: ${idx};">
                      <div class="worker-node-head">
                        <span class="worker-node-title" title="${escapeHtml(w.title)}">${escapeHtml(w.title)}</span>
                        <span class="worker-status-badge">⚡</span>
                      </div>
                      <div class="worker-node-body">
                        <span class="worker-node-status">
                          <span class="worker-typing-cursor"></span>
                          正在生成...
                        </span>
                        <span class="worker-node-count">0 张</span>
                      </div>
                      <div class="worker-scan-bar"></div>
                    </div>
                  `).join("");
                }
              }
            } else if (ev.step === "worker_done") {
              const wCard = document.getElementById(`worker-node-${ev.worker_id}`);
              if (wCard) {
                wCard.classList.remove("is-running");
                wCard.classList.add("is-done");
                const badge = wCard.querySelector(".worker-status-badge");
                if (badge) badge.textContent = "✓";
                const statusEl = wCard.querySelector(".worker-node-status");
                if (statusEl) statusEl.textContent = "提炼完成";
                const countEl = wCard.querySelector(".worker-node-count");
                if (countEl) countEl.textContent = `${ev.cards_count || 0} 张`;
              }
            } else if (ev.step === "done") {
              data = ev;
              if (workersGrid) {
                workersGrid.querySelectorAll(".worker-node-card").forEach(el => {
                  el.classList.remove("is-running");
                  el.classList.add("is-done");
                  const b = el.querySelector(".worker-status-badge");
                  if (b) b.textContent = "✓";
                });
              }
              // [FIX] done 事件一到立即渲染，绝不等流关闭。
              // 后端 done 之后还有语义质检拖尾（已剥离到独立线程），
              // 若继续 while(true) 读流，会白等直到流关闭才退出，表现为「卡住、动画停」。
              // 注意：这里必须 break 掉最外层 while(true)，不能只 break 内层 for。
              break streamLoop;
            } else if (ev.step === "audit") {
              // 语义质检抽查结果：done 之后异步到达
              handleAuditEvent(ev);
            }
          } catch (e) {
            if (!(e instanceof SyntaxError)) throw e;
          }
        }
        if (done) break;
      }
    } catch (streamErr) {
      if (streamErr.terminal || ctrl.signal.aborted) throw streamErr;
    }

    // 关键兜底：如果 SSE 发生断流但后台任务有 TaskID，自动降级为短轮询取卡
    if (!data && activeTaskId) {
      if (stepText) stepText.textContent = "检测到连接微弱/网络波动，已通过云端通道自动同步制卡进度...";
      data = await pollTaskUntilDone(activeTaskId, {
        onProgress: (p, msg) => {
          if (typeof p === "number") GEN_PROGRESS.set(Math.min(100, Math.max(0, p)));
          if (msg && stepText) stepText.textContent = msg;
        },
        onPilot: (pilot) => {
          if (pilotSpecs && specFront && specBack) {
            specFront.textContent = "正面: " + (pilot.front_spec || "问题");
            specBack.textContent = "背面: " + (pilot.back_spec || "答案");
            pilotSpecs.style.display = "flex";
          }
          if (workersCountTag) {
            workersCountTag.textContent = `分 ${pilot.workers_count || 1} 块并行处理 · 计划 ${pilot.total_target || 0} 张卡`;
          }
          if (workersGrid && workersGrid.children.length === 0 && Array.isArray(pilot.workers)) {
            workersGrid.innerHTML = pilot.workers.map((w, idx) => `
              <div class="worker-node-card is-running" id="worker-node-${escapeHtml(w.id)}" style="--idx: ${idx};">
                <div class="worker-node-head">
                  <span class="worker-node-title" title="${escapeHtml(w.title)}">${escapeHtml(w.title)}</span>
                  <span class="worker-status-badge">⚡</span>
                </div>
                <div class="worker-node-body">
                  <span class="worker-node-status">
                    <span class="worker-typing-cursor"></span>
                    正在码字...
                  </span>
                  <span class="worker-node-count">0 张</span>
                </div>
                <div class="worker-scan-bar"></div>
              </div>
            `).join("");
          }
        },
        onWorkerUpdate: (workers) => {
          if (workersGrid && Array.isArray(workers)) {
            workers.forEach(w => {
              const wCard = document.getElementById(`worker-node-${w.id}`);
              if (wCard && w.status === "done") {
                wCard.classList.remove("is-running");
                wCard.classList.add("is-done");
                const b = wCard.querySelector(".worker-status-badge");
                if (b) b.textContent = "✓";
                const s = wCard.querySelector(".worker-node-status");
                if (s) s.textContent = "已完成";
                const c = wCard.querySelector(".worker-node-count");
                if (c) c.textContent = `${w.cards_count || 0} 张`;
              }
            });
          }
        }
      });
    }

    assertWaiting(ctrl.signal);
    applyGeneratedResult(requireCards(data));
    if (activeTaskId) clearTask(activeTaskId);
    _succeeded = true;
  } catch (err) {
    if (err.terminal && activeTaskId) clearTask(activeTaskId);
    if (!ctrl.signal.aborted && err.message !== "请先登录") {
      const unknown = submitted && !activeTaskId && !err.terminal && (err.name === "AbortError" || err.name === "TypeError");
      showToast(unknown ? "未确认生成结果。请先核对账户记录，避免重复提交。" : err.message, "error", 5500);
    }
  } finally {
    clearInterval(state._loadTimer);
    disarmStuckWatch();
    state._genAbortCtrl = null;
    showTaskAction();
    if (_subEl) _subEl.textContent = LOADING_SUB_DEFAULT;

    if (_succeeded) {
      // 成功时把进度补满并停留一瞬。「跑满」这个动作本身就是完成感的来源，
      // 立刻隐藏等于让进度条白做。480ms 是既感知得到、又不拖慢出结果的取值。
      GEN_PROGRESS.finish();
      setTimeout(() => {
        btn.disabled = false;
        loading.style.display = "none";
        GEN_PROGRESS.reset();
      }, 480);
    } else {
      GEN_PROGRESS.reset();
      btn.disabled = false;
      loading.style.display = "none";
    }
  }
}

/* ---------- 渲染卡片 (真实套用模板 + CSS Grid 防高度塌陷) ---------- */
function renderCards() {
  const list = document.getElementById("card-list");
  list.innerHTML = "";

  state.cards.forEach((card, index) => {
    const item = document.createElement("div");
    item.className = "card-item";
    // 挂上索引：让后续按卡定位（如重修时的进行中指示器）不必依赖位置选择器
    item.dataset.index = index;

    // 操作悬浮条
    const actBar = document.createElement("div");
    actBar.className = "card-action-bar";

    const editBtn = document.createElement("button");
    editBtn.className = "card-act-btn";
    editBtn.innerHTML = ICONS.edit;
    editBtn.title = "原地编辑";
    editBtn.addEventListener("click", (e) => { e.stopPropagation(); enterEditMode(index); });

    const regenBtn = document.createElement("button");
    regenBtn.className = "card-act-btn";
    regenBtn.innerHTML = ICONS.regen;
    regenBtn.title = "重修这张卡";
    regenBtn.addEventListener("click", (e) => { e.stopPropagation(); regenerateSingleCard(index); });

    const delBtn = document.createElement("button");
    delBtn.className = "card-act-btn danger";
    delBtn.innerHTML = ICONS.trash;
    delBtn.title = "删除此卡";
    delBtn.addEventListener("click", (e) => { e.stopPropagation(); deleteCard(index); });

    const flipBtn = document.createElement("button");
    flipBtn.type = "button";
    flipBtn.className = "card-act-btn flip-one";
    flipBtn.textContent = "答案";
    flipBtn.setAttribute("aria-label", `翻转第 ${index+1} 张卡片`);
    actBar.appendChild(flipBtn);
    actBar.appendChild(editBtn);
    actBar.appendChild(regenBtn);
    actBar.appendChild(delBtn);
    item.appendChild(actBar);

    // 翻转容器 (CSS Grid 双层包裹)
    const inner = document.createElement("div");
    inner.className = "card-inner";

    // 正面
    const frontFace = document.createElement("div");
    frontFace.className = `card-face front ${getTplClass()}`;
    frontFace.innerHTML = buildFrontHtml(card);

    // 背面
    const backFace = document.createElement("div");
    backFace.className = `card-face back ${getTplClass()}`;
    backFace.innerHTML = buildBackHtml(card);

    inner.appendChild(frontFace);
    inner.appendChild(backFace);
    item.appendChild(inner);

    const setFace = back => {
      inner.classList.toggle("flipped",back);
      frontFace.inert = back;
      backFace.inert = !back;
      flipBtn.setAttribute("aria-pressed",String(back));
      flipBtn.textContent = back ? "题面" : "答案";
      if (back && isIxTemplate()) remountIx(backFace);
    };
    setFace(false);
    flipBtn.addEventListener("click", () => setFace(!inner.classList.contains("flipped")));
    frontFace.addEventListener("click", () => setFace(true));
    backFace.addEventListener("click", () => setFace(false));

    // 填空遮罩交互（三套挖空模板：荧光高亮 / Prettify 填空 都要能点开）
    if (state.cardType === "cloze" || state.templateId === "cloze_highlight"
        || state.templateId === "prettify_cloze") {
      item.querySelectorAll(".cloze-mask, .pf-cloze--masked").forEach(mask => {
        mask.addEventListener("click", (e) => {
          e.stopPropagation();
          mask.classList.toggle("revealed");
        });
      });
    }

    list.appendChild(item);
  });

  // 互动题型的运行时挂载。必须放在最后：要等所有卡片的 DOM 都进树了，
  // 才能一次性挂（mountAll 会跳过已经挂过的，重复调用是安全的）。
  if (isIxTemplate()) mountIx(list);
}

function getTplClass() {
  if (state.templateId === "elegant_vocab") return "tpl-vocab";
  if (state.templateId === "cloze_highlight") return "tpl-cloze";
  if (isPrettifyTemplate()) return "tpl-prettify";
  if (isIxTemplate()) return "tpl-ix";
  if (state.templateId === "code_craft") return "tpl-code";
  if (state.templateId === "med_foldout") return "tpl-med";
  if (state.templateId === "cornell_divided") return "tpl-cornell";
  if (state.templateId === "marker_highlight") return "tpl-marker";
  return "tpl-modern";
}

/** 当前选中的是不是 anki-prettify 系列模板。 */
function isPrettifyTemplate() {
  return String(state.templateId || "").indexOf("prettify") === 0;
}

/* ================= 互动题型（选择题 / 打字填空 / 排序 / 配对） =================
   与后端 app/templates_repo.py 的 IX_TEMPLATE_BY_TYPE 是同一份映射：
   互动模板和卡片类型是**一一对应**的，选模板就等于选题型，反之亦然。
   两边不同步的话就会出现「界面显示问答卡、导出的却是选择题」这种割裂。
   改这里时务必同时改 templates_repo.py（有测试守着，见 scripts/test_ix_runtime.js）。 */
const IX_TEMPLATE_BY_TYPE = {
  choice: "interactive_choice",
  typein: "interactive_typein",
  order: "interactive_order",
  match: "interactive_match",
};
const IX_TYPE_BY_TEMPLATE = {
  interactive_choice: "choice",
  interactive_typein: "typein",
  interactive_order: "order",
  interactive_match: "match",
};
const IX_KICKER = {
  choice: "MULTIPLE CHOICE · 选择题",
  typein: "FILL IN · 打字填空",
  order: "ORDER · 排序题",
  match: "MATCH · 配对题",
};

/** 当前模板对应的交互实现名（choice/typein/order/match）；非互动返回空串。 */
function ixKind() {
  return IX_TYPE_BY_TEMPLATE[state.templateId] || "";
}

function isIxTemplate() {
  return !!IX_TYPE_BY_TEMPLATE[state.templateId];
}

/**
 * 互动题型的站内预览骨架。
 *
 * 结构与 app/templates_repo.py 里 _ix_template() 生成的一模一样——
 * 这不是巧合：同一份 static/ix.js 要吃这两边的 DOM。
 * 结构一改，Anki 里能跑、站内跑不了（或反之），所以两边必须同步改。
 */
function ixPreview(kind, mode, card) {
  const bar = mode === "ask" ? `
      <div class="ix-bar">
        <button type="button" class="ix-btn ix-btn--primary" data-ix-act="check">检查答案</button>
        <button type="button" class="ix-btn" data-ix-act="reset">重做</button>
      </div>` : "";

  let qHtml = "";
  let srcHtml = "";
  if (kind === "typein") {
    // 填空题的题干就是那句带挖空的话本身，没有独立的题干区
    srcHtml = `<div class="ix-sent">${escapeHtml(card.front || "")}</div>`;
  } else {
    qHtml = `<div class="ix-q">${escapeHtml(card.front || "")}</div>`;
    const field = kind === "choice" ? card.options
      : (kind === "order" ? card.items : card.pairs);
    srcHtml = `<div class="ix-src">${escapeHtml(field || "")}</div>`;
  }

  return `
    <div class="ix-root ix-${kind}" data-ix="${kind}" data-ix-mode="${mode}">
      <div class="ix-kicker">${IX_KICKER[kind]}</div>
      ${qHtml}
      ${srcHtml}
      ${bar}
      <div class="ix-verdict" role="status" hidden></div>
      <div class="ix-hint"></div>
    </div>
  `;
}

/**
 * 把刚渲染出来的卡片里的互动题型挂起来。
 *
 * 为什么必须显式调用：站内预览的卡片是 innerHTML 注入的，而浏览器
 * **不会执行 innerHTML 里的 <script>**（安全策略）。Anki 端则会执行，
 * 因为那是真正的文档解析过程。两端共用同一份 ix.js，但触发方式不同：
 *   · Anki  → ix.js 末尾的自动挂载（autoInit）
 *   · 站内  → 这里显式调 mountAll
 */
function mountIx(scope) {
  if (!window.IX || !scope) return;
  try {
    window.IX.mountAll(scope);
  } catch (e) {
    return;
  }
  // 交互区里的点击不该把卡片翻面——用户是在答题，不是在翻卡。
  // 想翻卡就点卡片空白处（.ix-root 之外仍属于 face）。
  scope.querySelectorAll(".ix-root").forEach((root) => {
    if (root.dataset.ixClickGuard === "1") return;
    root.dataset.ixClickGuard = "1";
    root.addEventListener("click", (e) => e.stopPropagation());
  });
}

/**
 * 强制重挂某个区域里的互动题型。
 * 用于「翻到背面」的时刻：背面在页面加载时就一起渲染了，
 * 那时候用户还没作答，所以背面回放的「你的作答」永远是空的。
 * 翻面时重建一次，背面才能显示真实结果。
 */
function remountIx(scope) {
  if (!window.IX || !scope) return;
  scope.querySelectorAll(".ix-root[data-ix-ready]").forEach((root) => {
    root.removeAttribute("data-ix-ready");
    root.querySelectorAll(".ix-src, .ix-sent").forEach((host) => {
      // 还原被运行时改写的容器（原件在首次挂载时快照在元素上）
      if (host.__ixRawHtml !== undefined) {
        host.innerHTML = host.__ixRawHtml;
        host.className = host.__ixRawClass;
        delete host.__ixRawHtml;
        delete host.__ixRawClass;
      }
    });
    root.classList.remove("is-locked");
    const v = root.querySelector(".ix-verdict");
    if (v) {
      v.hidden = true;
      v.innerHTML = "";
    }
  });
  mountIx(scope);
}

/** 同步「卡片类型」药丸的高亮状态（互动模板是反向联动过来的）。 */
function syncCardTypePills(value) {
  state.cardType = value;
  const group = document.getElementById("card-type");
  if (group) {
    group.querySelectorAll("button").forEach((b) => {
      b.classList.toggle("active", b.dataset.value === value);
    });
  }
  const note = document.getElementById("card-type-note");
  if (note) note.hidden = !IX_TEMPLATE_BY_TYPE[value];
}

/** 当前 prettify 主题名（用于给预览加主题类）。 */
function prettifyTheme() {
  const t = String(state.templateId || "");
  if (t.indexOf("nord") >= 0) return "nord";
  if (t.indexOf("dracula") >= 0) return "dracula";
  return "minimal";
}

/**
 * prettify 预览外壳。
 *
 * 为什么预览不复用导出用的那份 CSS：prettify 的样式表里有 `img{}`、`table{}`、
 * `b{}`、`a{}` 这类**全局元素选择器**，直接引进来会把整个站点页面的
 * 图片/表格/链接全部改样。所以站内用一套独立、作用域限定的 `.pf-*`
 * 近似样式（见 style.css 的 .tpl-prettify 段），只求观感一致，
 * 真正的排版以导出的 .apkg 为准（那份是上游原文）。
 */
function prettifyShell(inner) {
  return `
    <div class="pf-shell pf-${prettifyTheme()}">
      <div class="pf-card">
        <div class="pf-deck"><span class="pf-subdeck">我的牌组</span></div>
        ${inner}
      </div>
    </div>
  `;
}

/* 动态组装正面 HTML (所见即所得) */
function buildFrontHtml(card) {
  const fText = escapeHtml(card.front || "");
  if (isIxTemplate()) {
    return ixPreview(ixKind(), "ask", card);
  }
  if (isPrettifyTemplate()) {
    if (state.templateId === "prettify_cloze") {
      // 挖空在正面要用「遮罩」呈现（与 cloze_highlight 同一套交互），
      // 直接显示答案会让正面预览失去意义。
      const masked = fText.replace(/\{\{c\d+::(.+?)\}\}/g,
                                   '<span class="pf-cloze pf-cloze--masked">$1</span>');
      return prettifyShell(`<div class="pf-field">${masked}</div>`);
    }
    return prettifyShell(`<div class="pf-field">${fText}</div>`);
  }
  if (state.templateId === "elegant_vocab") {
    // 词汇模板正面：大单词 + 音标（优先用服务端/词典回填的 phonetic 字段）
    let phonetic = escapeHtml(card.phonetic || "");
    let cleanWord = fText;
    if (!phonetic) {
      const matchPhonetic = fText.match(/(\/.*?\/|\[.*?\])/);
      if (matchPhonetic) {
        phonetic = escapeHtml(matchPhonetic[0]);
        cleanWord = fText.replace(matchPhonetic[0], "").trim();
      }
    } else {
      // phonetic 是独立字段时，front 若混入了音标也清掉
      cleanWord = fText.replace(/\/.*?\/|\[.*?\]/g, "").trim();
    }
    return `
      <div class="face-kicker">VOCABULARY · 词汇</div>
      <div class="vocab-word">${cleanWord || fText}</div>
      ${phonetic ? `<div class="vocab-phonetic">${phonetic}</div>` : ""}
      <div class="live-card-hint" style="margin-top:14px;"><span class="hint-key">[点击]</span> 翻看权威释义与例句</div>
    `;
  } else if (state.templateId === "cloze_highlight") {
    // 填空模板正面：挖空荧光遮罩
    const maskedText = fText.replace(/\{\{c\d+::(.+?)\}\}/g, "<span class=\"cloze-mask\">$1</span>");
    return `
      <div class="face-kicker">CLOZE · 填空记忆</div>
      <div class="cloze-body">${maskedText}</div>
      <div class="live-card-hint" style="margin-top:16px;"><span class="hint-key">[点击遮罩]</span> 揭示挖空答案</div>
    `;
  } else if (state.templateId === "code_craft") {
    return `
      <div class="code-window-bar"><span class="win-dot dot-red"></span><span class="win-dot dot-yellow"></span><span class="win-dot dot-green"></span><span class="win-title">Code Craft</span></div>
      <div class="face-kicker">CODE & TECH · 问题</div>
      <div class="front-text">${fText}</div>
      <div class="live-card-hint" style="margin-top:14px;"><span class="hint-key">[点击]</span> 翻看代码实现与复杂度分析</div>
    `;
  } else if (state.templateId === "med_foldout") {
    return `
      <div class="med-badge">MED FOCUS · 临床聚焦</div>
      <div class="front-text">${fText}</div>
      <div class="live-card-hint" style="margin-top:14px;"><span class="hint-key">[点击]</span> 展开病理要点与诊疗依据</div>
    `;
  } else if (state.templateId === "cornell_divided") {
    return `
      <div class="cornell-header"><span class="cornell-tag">CORNELL NOTES · 核心考点</span></div>
      <div class="front-text">${fText}</div>
      <div class="live-card-hint" style="margin-top:14px;"><span class="hint-key">[点击]</span> 查看要点线索与分析</div>
    `;
  } else if (state.templateId === "marker_highlight") {
    return `
      <div class="marker-tape"></div>
      <div class="face-kicker">HIGHLIGHT · 重点标记</div>
      <div class="front-text">${fText}</div>
      <div class="live-card-hint" style="margin-top:14px;"><span class="hint-key">[点击]</span> 翻看手账复习重点</div>
    `;
  } else {
    // 现代简约
    return `
      <div class="face-kicker">QUESTION · 问题</div>
      <div class="front-text">${fText}</div>
      <div class="live-card-hint" style="margin-top:14px;"><span class="hint-key">[点击]</span> 翻转查看答案</div>
    `;
  }
}

/* 动态组装背面 HTML (所见即所得) */
function buildBackHtml(card) {
  const bText = escapeHtml(card.back || "");
  // 词典条目块。card.dict_html 是**后端预渲染**的 HTML（app/dictionary.py 的
  // render_entry_html），内容已逐项 html.escape 过，所以这里按原样注入，
  // 不能再走 escapeHtml——否则会把标签转义成可见文本。
  // 与 apkg 侧共用同名类名（.dict-entry / .de-*），样式定义在 style.css。
  const dictEntry = card.dict_html || "";

  if (isIxTemplate()) {
    // 背面 = 已解答的互动区（data-ix-mode="answer"，运行时自己重建判定结果）
    //        + 解析 + 词典块
    const expl = bText ? `
      <div class="card-divider"></div>
      <div class="face-kicker" style="color:var(--accent)">EXPLANATION · 解析</div>
      <div class="back-text">${bText}</div>` : "";
    return `
      ${ixPreview(ixKind(), "answer", card)}
      ${expl}
      ${dictEntry}
      <div class="tpl-license-footer">Design: CC-BY-4.0 | LC Learning</div>
    `;
  }

  if (isPrettifyTemplate()) {
    // prettify 的招牌结构：牌组面包屑 → 正面 → 虚线分隔 → 背面 → 标签 → 署名
    const isCloze = state.templateId === "prettify_cloze";
    const frontRaw = escapeHtml(card.front || "");
    const frontHtml = isCloze
      ? frontRaw.replace(/\{\{c\d+::(.+?)\}\}/g, '<span class="pf-cloze">$1</span>')
      : frontRaw;
    // 标签位留空：prettify 的标签来自 Anki 笔记自带的 tags，
    // 本平台不写入 tags，所以预览里不该凭空造几个假标签出来。
    return prettifyShell(
      `<div class="pf-field">${frontHtml}</div>
       <hr class="pf-divider">
       <div class="pf-field pf-field--back">${bText}</div>
       ${dictEntry ? `<div class="pf-dict">${dictEntry}</div>` : ""}
       <div class="pf-foot">Template: Prettify by @pranavdeshai · MIT License</div>`
    );
  }

  if (state.templateId === "elegant_vocab") {
    // 词汇模板背面：词性徽章 + 释义 + 独立例句块（对应模板 .example 样式）
    const pos = escapeHtml(card.pos || "").trim();
    const example = escapeHtml(card.example || "").trim();
    const root = escapeHtml(card.root || "").trim();
    // 权威性提示：有完整条目块时由条目块自带的「ECDICT 权威词库」表头承担，
    // 再叠一个徽标就是重复信号，反而显得业余。所以徽标只在**没有**条目块
    // （例如词典只回填到音标）时作为退路出现。
    const dictBadge = (card.dict_verified && !dictEntry)
      ? `<div class="dict-verified-badge" title="本卡音标/词性/释义经 ECDICT 权威英汉词库校对">
           <span class="dict-badge-ico">📗</span><span>ECDICT 权威词库校对</span>
         </div>`
      : "";
    return `
      <div class="face-kicker">DEFINITION & USAGE</div>
      <div class="vocab-pos-badge">${pos ? escapeHtml(pos) : "核心考频释义"}</div>
      <div class="vocab-def">${bText}</div>
      ${root
        ? `<div class="vocab-root">🧩 ${root}</div>`
        : ""}
      ${example
        ? `<div class="vocab-example">“${example}”</div>`
        : ""}
      ${dictEntry}
      ${dictBadge}
      <div class="tpl-license-footer">Design: CC-BY-4.0 | LC Learning</div>
    `;
  } else if (state.templateId === "cloze_highlight") {
    return `
      <div class="face-kicker">FULL ANSWER & EXTENSION</div>
      <div class="cloze-body" style="margin-bottom:12px;">${bText}</div>
      ${dictEntry}
      <div class="tpl-license-footer">Design: CC-BY-4.0 | LC Learning</div>
    `;
  } else if (state.templateId === "code_craft") {
    return `
      <div class="code-window-bar"><span class="win-dot dot-red"></span><span class="win-dot dot-yellow"></span><span class="win-dot dot-green"></span><span class="win-title">Solution</span></div>
      <div class="card-divider"></div>
      <div class="face-kicker" style="color:var(--accent)">SOLUTION · 核心实现与复杂度</div>
      <div class="back-text">${bText}</div>
      ${dictEntry}
      <div class="card-divider"></div>
      <div class="tpl-license-footer">Design: MIT | LC Learning</div>
    `;
  } else if (state.templateId === "med_foldout") {
    return `
      <div class="med-badge">MED FOCUS · 诊断解析</div>
      <div class="card-divider"></div>
      <div class="back-text">${bText}</div>
      ${dictEntry}
      <div class="card-divider"></div>
      <div class="tpl-license-footer">Design: CC-BY-4.0 | LC Learning</div>
    `;
  } else if (state.templateId === "cornell_divided") {
    return `
      <div class="cornell-header"><span class="cornell-tag">CORNELL BREAKDOWN</span></div>
      <div class="card-divider"></div>
      <div class="back-text">${bText}</div>
      ${dictEntry}
      <div class="card-divider"></div>
      <div class="tpl-license-footer">Design: MIT | LC Learning</div>
    `;
  } else if (state.templateId === "marker_highlight") {
    return `
      <div class="marker-tape"></div>
      <div class="card-divider"></div>
      <div class="back-text">${bText}</div>
      ${dictEntry}
      <div class="card-divider"></div>
      <div class="tpl-license-footer">Design: MIT | LC Learning</div>
    `;
  } else {
    return `
      <div class="face-kicker" style="color:var(--accent)">ANSWER · 准确答案</div>
      <div class="back-text">${bText}</div>
      ${dictEntry}
      <div class="card-divider"></div>
      <div class="tpl-license-footer">Design: CC-BY-4.0 | LC Learning</div>
    `;
  }
}

/* ---------- 原地编辑 ---------- */
function enterEditMode(index) {
  const list = document.getElementById("card-list");
  const item = list.children[index];
  const card = state.cards[index];

  const inner = item.querySelector(".card-inner");
  const actBar = item.querySelector(".card-action-bar");
  inner.style.display = "none";
  actBar.style.display = "none";

  const editBox = document.createElement("div");
  editBox.className = "card-edit-box";
  editBox.innerHTML = `
    <label>正面内容 (Front)</label>
    <textarea class="edit-front">${escapeHtml(card.front || "")}</textarea>
    <label>背面内容 (Back)</label>
    <textarea class="edit-back">${escapeHtml(card.back || "")}</textarea>
    <div class="edit-btn-row">
      <button class="ghost-btn cancel-btn">取消</button>
      <button class="primary-btn save-btn">${ICONS.check} 确认修改</button>
    </div>
  `;
  item.appendChild(editBox);

  editBox.querySelector(".cancel-btn").addEventListener("click", () => {
    editBox.remove();
    inner.style.display = "grid";
    actBar.style.display = "flex";
  });

  editBox.querySelector(".save-btn").addEventListener("click", () => {
    if (state.cards[index] !== card) return;
    const front = editBox.querySelector(".edit-front").value.trim();
    const back = editBox.querySelector(".edit-back").value.trim();
    if (front !== card.front || back !== card.back) {
      practiceMarks.delete(card);
      if (state.studyIndex === index) state.studyFlipped = false;
      card.front = front;
      card.back = back;
    }
    renderCards();
    renderStudyCard();
  });
}

/* ---------- 单卡重修 ---------- */
async function regenerateSingleCard(index) {
  if (!isLoggedIn()) return openLoginModal("登录后可使用单卡重修。");
  if (state.regenBusy) return;
  const card = state.cards[index], session = authState.token;
  if (!card) return;
  const approved = await showConfirm(
    `重修第 ${index+1} 张卡片？每个账号累计前 5 次免费，所有卡包共用。第 6 次起每次 1 积分，实际费用由服务器按账号记录结算。`,
    {title:"单卡重修", confirmText:"确认重修，最多 1 积分"});
  if (!approved || session !== authState.token || state.cards[index] !== card) return;
  state.regenBusy = true;

  // 单卡重修原先没有任何进行中反馈——按钮点下去只是「静住」几秒，
  // 用户无法区分「在处理」与「点了没反应」。这里挂一个小型旋转指示器
  // （用户提供的 loading-29 方案），放在该卡的操作条里，粒度与操作粒度一致。
  const regenHost = document.querySelector(
    `#card-list .card-item[data-index="${index}"] .card-action-bar`
  );
  const spin = document.createElement("span");
  spin.className = "loading-29";
  spin.title = "正在重修";
  if (regenHost) regenHost.appendChild(spin);
  const noteId = "regen-note-" + index;
  const retry = regenHost?.querySelector('[title*="重修"]');
  document.getElementById(noteId)?.remove();
  retry?.removeAttribute("aria-describedby");
  const refreshAfterIssue = async (message) => {
    if (session !== authState.token) return;
    state.freeRegen = null;
    state.quota = null;
    updateQuotaDisplay();
    showToast(message, "error");
    if (regenHost?.isConnected) {
      const note = document.createElement("p");
      note.id = noteId;
      note.className = "param-note";
      note.style.margin = "10px 12px";
      note.textContent = message;
      regenHost.after(note);
      retry?.setAttribute("aria-describedby", noteId);
    }
    await initQuota();
  };

  try {
    const resp = await fetchWithTimeout("/api/regenerate_card", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        card: card,
        card_type: state.cardType,
        detail_mode: state.detailMode,
        max_charge: 1
      })
    }, 60000);
    const data = await resp.json();
    if (session !== authState.token) return;
    // 先判服务端错误，再判业务数据。原实现只看 data.card，于是 402（免费额度
    // 用完/积分不足）、500（后端异常）这些情况下 spinner 静默消失、一句提示都没有，
    // 用户完全无法区分「失败」与「点了没反应」，而且免费次数不会减少——
    // 看起来像按钮坏了。这里把三类错误都显式反馈出来。
    if (!resp.ok) {
      if (resp.status === 401) {
        openLoginModal((data && data.detail) || "请先登录后再使用重修功能");
        return;
      }
      const message = typeof data?.detail === "string" ? data.detail : "重修失败（HTTP " + resp.status + "）";
      if ([402, 409, 503].includes(resp.status)) {
        await refreshAfterIssue(message);
      } else {
        showToast(message, "error");
      }
      return;
    }
    if (data.card) {
      state.freeRegen = Number.isInteger(data.free_left) ? data.free_left : null;
      if (Number.isFinite(data.quota)) state.quota = data.quota;
      updateQuotaDisplay();
      if (data.charged && !Number.isFinite(data.quota)) void initQuota();
      const current = state.cards.indexOf(card);
      if (current < 0) return;
      if (state.studyIndex === current) state.studyFlipped = false;
      state.cards[current] = data.card;
      renderCards();
      renderStudyCard();
      const remaining = state.freeRegen === null ? "" : "剩余免费 " + state.freeRegen + " 次。";
      showToast(data.charged ? "重修完成，扣除 " + data.charged + " 积分。" :
        "重修完成，本次免费。" + remaining, "success");
    } else {
      await refreshAfterIssue("没有收到可用结果，请先核对账户记录。");
    }
  } catch (e) {
    await refreshAfterIssue("未确认重修结果。请先核对余额，避免重复提交。");
  } finally {
    state.regenBusy = false;
    // 必须在 finally 里收——401 分支是 return，走不到下面的正常路径。
    // 成功后 renderCards() 已重建 DOM，此处 remove 作用在游离节点上，无副作用。
    spin.remove();
  }
}

/* ---------- 删除卡片 ---------- */
async function deleteCard(index) {
  const ok = await showConfirm(`确定删除第 ${index+1} 张卡片吗？`, { title: "删除卡片", confirmText: "删除", danger: true });
  if (ok) {
    if (index <= state.studyIndex) state.studyFlipped = false;
    state.cards.splice(index, 1);
    if (state.cards.length === 0) {
      document.getElementById("card-workshop").style.display = "none";
      document.getElementById("empty-state").style.display = "flex";
    } else {
      renderCards();
      if (state.studyIndex >= state.cards.length) state.studyIndex = state.cards.length - 1;
      renderStudyCard();
      updateToolbarMeta();
    }
    showToast("已删除", "info");
  }
}

/* ---------- 全部翻转 ---------- */
function flipAllCards() {
  const inners = document.querySelectorAll("#card-list .card-inner");
  const anyFlipped = Array.from(inners).some(el => el.classList.contains("flipped"));
  inners.forEach(el => {
    if (el.classList.contains("flipped") === anyFlipped) el.closest(".card-item").querySelector(".flip-one").click();
  });
}

/* ---------- 工具栏状态指示 ---------- */
function updateToolbarMeta() {
  const count = state.cards.length;
  document.getElementById("card-count-pill").textContent = `共 ${count} 张卡`;
  document.getElementById("study-time-pill").textContent = `预计通关 ${Math.max(1, Math.round(count * 0.8))} 分钟`;
  
  const badge = document.getElementById("quality-badge");
  if (state.quality && state.quality.failed > 0) {
    badge.className = "meta-pill";
    badge.style.color = "#d97706";
    badge.textContent = `${state.quality.failed} 张需微调`;
  } else {
    badge.className = "meta-pill quality-ok";
    badge.textContent = "格式 100% 合格";
  }
}

/* ==========================================================================
   图片放大查看（支付教程里的整页截图在弹窗里太小，点一下看大图）
   ========================================================================== */
function openImageZoom(src, alt) {
  if (!src) return;
  let box = document.getElementById("img-zoom");
  if (!box) {
    box = document.createElement("div");
    box.id = "img-zoom";
    box.className = "img-zoom-overlay";
    box.innerHTML =
      '<div class="img-zoom-inner">' +
      '<img class="img-zoom-img" alt="">' +
      '<div class="img-zoom-hint">点任意处关闭</div>' +
      "</div>";
    document.body.appendChild(box);
    box.addEventListener("click", () => { box.style.display = "none"; });
    // ESC 也能关，符合直觉
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && box.style.display === "flex") box.style.display = "none";
    });
  }
  const im = box.querySelector(".img-zoom-img");
  im.src = src;
  im.alt = alt;
  box.style.display = "flex";
}

/* ==========================================================================
   沉浸背卡器模式 (Study Mode Logic)
   ========================================================================== */
// 只按当前卡片对象保存练习记录。换牌组、重修或移除卡片都不会沿用旧评分。
const practiceMarks = new WeakMap();
function shouldPractice(card) {
  const mark = practiceMarks.get(card);
  return mark === "1" || mark === "2";
}

function updatePractice() {
  const current = state.cards[state.studyIndex];
  const marked = state.cards.filter(card => practiceMarks.has(card)).length;
  const waiting = state.cards.filter(shouldPractice).length;
  document.getElementById("study-session-summary").textContent =
    `已评 ${marked} / ${state.cards.length} 张 · 再练 ${waiting} 张`;
  document.getElementById("study-practice-next").disabled = waiting === 0;
  for (const button of document.querySelectorAll("#pane-study .grade-btn")) {
    button.setAttribute("aria-pressed", String(practiceMarks.get(current) === button.dataset.grade));
  }
}

function syncStudyFace() {
  const back = state.studyFlipped;
  const flip = document.getElementById("study-flip");
  flip.setAttribute("aria-pressed", String(back));
  flip.textContent = back ? "回到题面" : "查看答案";
  for (const [id, hidden] of [["study-front-content", back], ["study-back-content", !back]]) {
    const face = document.getElementById(id);
    face.inert = hidden;
    face.setAttribute("aria-hidden", String(hidden));
  }
}

function bindViewSwitcher() {
  const streamBtn = document.querySelector(`.view-btn[data-view="stream"]`);
  const studyBtn = document.querySelector(`.view-btn[data-view="study"]`);
  const streamPane = document.getElementById("pane-stream");
  const studyPane = document.getElementById("pane-study");

  streamBtn.addEventListener("click", () => {
    streamBtn.classList.add("active");
    studyBtn.classList.remove("active");
    streamPane.style.display = "block";
    studyPane.style.display = "none";
    state.viewMode = "stream";
  });

  const flip = document.getElementById("study-flip");
  flip.addEventListener("click", () => toggleStudyFlip());
  document.getElementById("study-practice-next").addEventListener("click", () => {
    const count = state.cards.length;
    for (let offset = 1; offset <= count; offset++) {
      const i = (state.studyIndex + offset) % count;
      if (!shouldPractice(state.cards[i])) continue;
      state.studyIndex = i;
      state.studyFlipped = false;
      renderStudyCard();
      flip.focus();
      break;
    }
  });
  studyBtn.addEventListener("click", event => {
    studyBtn.classList.add("active");
    streamBtn.classList.remove("active");
    streamPane.style.display = "none";
    studyPane.style.display = "block";
    state.viewMode = "study";
    renderStudyCard();
    if (event.detail === 0) flip.focus();
  });

  // 背卡视窗点击翻转
  document.getElementById("study-card-inner").addEventListener("click", toggleStudyFlip);

  // 4 个掌握度评分按钮
  document.querySelectorAll(".grade-btn").forEach(btn => {
    btn.addEventListener("click", event => {
      handleGrade(btn.dataset.grade);
      if (event.detail === 0) flip.focus();
    });
  });
}

// 在视图切换、重新评分或切题后，题面可能仍在屏幕外。卡片已可见时不打断阅读。
function keepQuestionVisible() {
  const area = document.querySelector("#pane-study .study-card-viewport");
  if (!area || state.viewMode !== "study") return;
  window.requestAnimationFrame(() => {
    if (state.viewMode !== "study" || !state.cards.length || anyModalOpen()) return;
    const rect = area.getBoundingClientRect();
    if (!rect.height) return;
    const viewport = window.visualViewport;
    const top = viewport?.offsetTop || 0;
    const height = viewport?.height || window.innerHeight;
    const shown = Math.min(top + height, rect.bottom) - Math.max(top, rect.top);
    if (shown < Math.min(rect.height, height) * 0.85 || rect.top < top - 12) {
      area.scrollIntoView({ block: "center", behavior: "instant" });
    }
  });
}

function renderStudyCard() {
  if (state.cards.length === 0) return;
  const card = state.cards[state.studyIndex];
  const inner = document.getElementById("study-card-inner");
  const frontEl = document.getElementById("study-front-content");
  const backEl = document.getElementById("study-back-content");
  const counterEl = document.getElementById("study-counter");
  const progressFill = document.getElementById("study-progress-fill");

  counterEl.textContent = `卡片 ${state.studyIndex + 1} / ${state.cards.length}`;
  progressFill.style.width = `${((state.studyIndex + 1) / state.cards.length) * 100}%`;

  frontEl.className = `study-card-face front ${getTplClass()}`;
  frontEl.innerHTML = buildFrontHtml(card);

  backEl.className = `study-card-face back ${getTplClass()}`;
  backEl.innerHTML = buildBackHtml(card);

  inner.classList.toggle("flipped", state.studyFlipped);
  syncStudyFace();
  updatePractice();
  // 换卡时直接落到新题面，避免上一次翻转短暂露出下一题的答案。
  if (!state.studyFlipped) {
    for (const face of [inner, frontEl, backEl]) {
      for (const transition of face.getAnimations?.() || []) {
        if (["transform", "visibility"].includes(transition.transitionProperty)) transition.finish();
      }
    }
  }

  // 遮罩交互：三套挖空模板都要能点开
  const clozeLike = (state.cardType === "cloze"
    || state.templateId === "cloze_highlight"
    || state.templateId === "prettify_cloze");
  if (clozeLike) {
    document.querySelectorAll(
      ".study-card-face .cloze-mask, .study-card-face .pf-cloze--masked"
    ).forEach(mask => {
      mask.addEventListener("click", (e) => {
        e.stopPropagation();
        mask.classList.toggle("revealed");
      });
    });
  }

  // 互动题型：背卡视窗同样是 innerHTML 注入的，要显式挂运行时
  if (isIxTemplate()) mountIx(inner);
  keepQuestionVisible();
}

function toggleStudyFlip(e) {
  if (e && e.target && (e.target.closest("button") || e.target.closest("input") || e.target.closest("textarea") || e.target.closest(".cloze-mask") || e.target.closest(".pf-cloze--masked") || e.target.closest(".ix-root"))) {
    return;
  }
  state.studyFlipped = !state.studyFlipped;
  const inner = document.getElementById("study-card-inner");
  inner.classList.toggle("flipped", state.studyFlipped);
  syncStudyFace();
  // 翻到背面时重挂，让背面能回放用户的作答
  if (state.studyFlipped && isIxTemplate()) {
    remountIx(document.getElementById("study-back-content"));
  }
}

function handleGrade(grade) {
  const card = state.cards[state.studyIndex];
  if (!card || !["1", "2", "3", "4"].includes(grade)) return;
  practiceMarks.set(card, grade);
  state.studyFlipped = false;
  if (state.studyIndex < state.cards.length - 1) {
    state.studyIndex += 1;
  } else {
    const waiting = state.cards.filter(shouldPractice).length;
    const done = state.cards.every(item => practiceMarks.has(item));
    showToast(waiting ? `还有 ${waiting} 张卡片可以再练。` :
      done ? "本轮已完成。" : "已回到第一张。", "success");
    state.studyIndex = 0;
  }
  renderStudyCard();
}

function bindStudyKeyboard() {
  window.addEventListener("keydown", (e) => {
    if (state.viewMode !== "study" || !state.cards.length || e.defaultPrevented ||
        e.isComposing || e.altKey || e.metaKey || e.ctrlKey || e.shiftKey) return;
    const studyControl = e.target.matches?.("#study-flip, #pane-study .grade-btn, #study-practice-next");
    if (e.repeat) {
      if (studyControl && (e.code === "Space" || e.code === "Enter")) e.preventDefault();
      return;
    }
    if (anyModalOpen() || document.querySelector(".onb-mask")) return;
    // 原生控件保留空格和回车。正文上的快捷键不接管输入、导航和互动题。
    if (studyControl && e.code === "Space") return;
    if (!studyControl && e.target.closest?.(
      "input, textarea, select, button, a, summary, [contenteditable], [role=dialog], [role=button], .ix-root"
    )) return;
    if (e.code === "Space") {
      e.preventDefault();
      toggleStudyFlip();
    } else if (e.code === "ArrowRight") {
      e.preventDefault();
      if (state.studyIndex < state.cards.length - 1) {
        state.studyIndex++;
        state.studyFlipped = false;
        renderStudyCard();
      }
    } else if (e.code === "ArrowLeft") {
      e.preventDefault();
      if (state.studyIndex > 0) {
        state.studyIndex--;
        state.studyFlipped = false;
        renderStudyCard();
      }
    } else if (["Digit1", "Digit2", "Digit3", "Digit4"].includes(e.code)) {
      e.preventDefault();
      const g = e.code.replace("Digit", "");
      handleGrade(g);
    }
  });
}

/* ==========================================================================
   沉浸背卡全屏 (Study Fullscreen)
   用浏览器 Fullscreen API 让背卡区铺满整块屏幕，减少干扰、放大卡片。
   再次点击或按 Esc 退出；fullscreenchange 同步按钮文案/图标状态。
   ========================================================================== */
function bindStudyFullscreen() {
  const pane = document.getElementById("pane-study");
  const btn = document.getElementById("study-fullscreen-btn");
  if (!pane || !btn) return;

  btn.addEventListener("click", () => {
    if (document.fullscreenElement) {
      document.exitFullscreen && document.exitFullscreen();
    } else if (pane.requestFullscreen) {
      pane.requestFullscreen().catch(() => { /* 全屏被浏览器拒绝时静默降级 */ });
    }
  });

  document.addEventListener("fullscreenchange", () => {
    const fs = document.fullscreenElement === pane;
    btn.classList.toggle("active", fs);
    const label = btn.querySelector("span");
    if (label) label.textContent = fs ? "退出全屏" : "全屏";
    // 全屏切换后，卡片可读区域随视口变化，交给 CSS 的 :fullscreen 规则自适应
  });
}

/* ==========================================================================
   弹窗交互 (Pricing Modal & Export Modal)
   ========================================================================== */
function bindModals() {
  // 会员定价弹窗
  const pricingModal = document.getElementById("pricing-modal");
  document.getElementById("btn-pro").addEventListener("click", () => pricingModal.style.display = "flex");
  document.getElementById("pricing-modal-close-x").addEventListener("click", () => pricingModal.style.display = "none");
  pricingModal.addEventListener("click", (e) => {
    if (e.target === pricingModal) pricingModal.style.display = "none";
  });

  // 定价按钮：发起支付下单
  const couponBtn = pricingModal.querySelector('[data-action="buy-coupon"]');
  const subscribeBtn = pricingModal.querySelector('[data-action="buy-subscribe"]');
  if (couponBtn) {
    couponBtn.addEventListener("click", () => startPayment("coupon9.9"));
  }
  if (subscribeBtn) {
    subscribeBtn.addEventListener("click", () => startPayment("subscribe25"));
  }

  // 企业微信二维码弹窗（从定价弹窗的「遇到问题怎么联系」里打开）
  const wecomModal = document.getElementById("wecom-modal");
  if (wecomModal) {
    const openWecom = () => { wecomModal.style.display = "flex"; };
    const closeWecom = () => { wecomModal.style.display = "none"; };
    // 按 data 属性绑而不是按 id：页脚也放了入口，
    // 用 id 就只能有一个触发点（顶栏那个），页脚那个点了没反应。
    document.querySelectorAll("[data-open-wecom]").forEach((b) => {
      b.addEventListener("click", openWecom);
    });
    const wecomX = document.getElementById("wecom-modal-close-x");
    if (wecomX) wecomX.addEventListener("click", closeWecom);
    const wecomDone = document.getElementById("wecom-modal-close");
    if (wecomDone) wecomDone.addEventListener("click", closeWecom);
    wecomModal.addEventListener("click", (e) => {
      if (e.target === wecomModal) closeWecom();
    });
  }

  // 兑换码弹窗（顶栏常驻入口）
  const redeemModal = document.getElementById("redeem-modal");
  if (redeemModal) {
    const openRedeem = () => {
      document.getElementById("redeem-error").style.display = "none";
      document.getElementById("redeem-key").value = "";
      redeemModal.style.display = "flex";
      setTimeout(() => document.getElementById("redeem-key").focus(), 50);
    };
    const closeRedeem = () => { redeemModal.style.display = "none"; };
    document.getElementById("btn-redeem").addEventListener("click", openRedeem);
    document.getElementById("redeem-close-x").addEventListener("click", closeRedeem);
    document.getElementById("redeem-close").addEventListener("click", closeRedeem);
    redeemModal.addEventListener("click", (e) => {
      if (e.target === redeemModal) closeRedeem();
    });
    document.getElementById("btn-redeem-submit").addEventListener("click", handleRedeem);
    document.getElementById("redeem-key").addEventListener("keydown", (e) => {
      if (e.key === "Enter") handleRedeem();
    });
  }

  // ================= 遇到问题 ❓ 帮助、反馈与视频演示 =================
  const helpFabBtn = document.getElementById("help-fab-btn");
  const topbarHelpBtn = document.getElementById("topbar-help-btn");
  const helpPopover = document.getElementById("help-popover");
  const helpPopoverClose = document.getElementById("help-popover-close");

  const toggleHelpPopover = (forceState) => {
    if (!helpPopover) return;
    const isShowing = helpPopover.style.display === "block";
    const nextState = typeof forceState === "boolean" ? forceState : !isShowing;
    helpPopover.style.display = nextState ? "block" : "none";
  };

  if (helpFabBtn) {
    helpFabBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleHelpPopover();
    });
  }
  if (topbarHelpBtn) {
    topbarHelpBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleHelpPopover();
    });
  }
  if (helpPopoverClose) {
    helpPopoverClose.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleHelpPopover(false);
    });
  }
  document.addEventListener("click", (e) => {
    if (!helpPopover || helpPopover.style.display !== "block") return;
    if (e.target.closest("#help-fab-wrap") || e.target.closest("#topbar-help-btn")) return;
    toggleHelpPopover(false);
  });

  // 视频演示弹窗
  const videoModal = document.getElementById("video-modal");
  const videoPlayer = document.getElementById("intro-video-player");
  const openVideoModal = () => {
    toggleHelpPopover(false);
    if (!videoModal) return;
    videoModal.style.display = "flex";
    if (videoPlayer) {
      videoPlayer.currentTime = 0;
      videoPlayer.play().catch(() => {});
    }
  };
  const closeVideoModal = () => {
    if (!videoModal) return;
    videoModal.style.display = "none";
    if (videoPlayer) {
      videoPlayer.pause();
    }
  };

  const btnWatchDemo = document.getElementById("btn-watch-demo");
  if (btnWatchDemo) btnWatchDemo.addEventListener("click", openVideoModal);

  const btnOpenVideoHelp = document.getElementById("btn-open-video-help");
  if (btnOpenVideoHelp) btnOpenVideoHelp.addEventListener("click", openVideoModal);

  const videoModalCloseX = document.getElementById("video-modal-close-x");
  if (videoModalCloseX) videoModalCloseX.addEventListener("click", closeVideoModal);

  const videoModalClose = document.getElementById("video-modal-close");
  if (videoModalClose) videoModalClose.addEventListener("click", closeVideoModal);

  if (videoModal) {
    videoModal.addEventListener("click", (e) => {
      if (e.target === videoModal) closeVideoModal();
    });
  }

  // 帮助菜单点击触发企业微信弹窗
  const btnOpenWecomHelp = document.getElementById("btn-open-wecom-help");
  if (btnOpenWecomHelp) {
    btnOpenWecomHelp.addEventListener("click", () => {
      toggleHelpPopover(false);
      const wm = document.getElementById("wecom-modal");
      if (wm) wm.style.display = "flex";
    });
  }

  // 反馈弹窗与提交
  const feedbackModal = document.getElementById("feedback-modal");
  const feedbackContent = document.getElementById("feedback-content");
  const feedbackContact = document.getElementById("feedback-contact");
  const feedbackError = document.getElementById("feedback-error");
  const btnOpenFeedback = document.getElementById("btn-open-feedback");
  const btnFeedbackSubmit = document.getElementById("btn-feedback-submit");
  const feedbackCloseX = document.getElementById("feedback-close-x");
  const btnFeedbackClose = document.getElementById("btn-feedback-close");

  const openFeedbackModal = () => {
    toggleHelpPopover(false);
    if (!feedbackModal) return;
    if (feedbackError) feedbackError.style.display = "none";
    if (feedbackContent) feedbackContent.value = "";
    if (feedbackContact && !feedbackContact.value) {
      const curUser = state && state.user;
      if (curUser && curUser.email) feedbackContact.value = curUser.email;
    }
    feedbackModal.style.display = "flex";
    setTimeout(() => { if (feedbackContent) feedbackContent.focus(); }, 80);
  };
  const closeFeedbackModal = () => {
    if (!feedbackModal) return;
    feedbackModal.style.display = "none";
  };

  if (btnOpenFeedback) btnOpenFeedback.addEventListener("click", openFeedbackModal);
  if (feedbackCloseX) feedbackCloseX.addEventListener("click", closeFeedbackModal);
  if (btnFeedbackClose) btnFeedbackClose.addEventListener("click", closeFeedbackModal);
  if (feedbackModal) {
    feedbackModal.addEventListener("click", (e) => {
      if (e.target === feedbackModal) closeFeedbackModal();
    });
  }

  if (btnFeedbackSubmit) {
    btnFeedbackSubmit.addEventListener("click", async () => {
      const content = (feedbackContent ? feedbackContent.value : "").trim();
      const contact = (feedbackContact ? feedbackContact.value : "").trim();
      if (!content) {
        if (feedbackError) {
          feedbackError.textContent = "请填写您遇到的问题或建议描述";
          feedbackError.style.display = "block";
        }
        if (feedbackContent) feedbackContent.focus();
        return;
      }
      if (feedbackError) feedbackError.style.display = "none";
      btnFeedbackSubmit.disabled = true;
      const originalText = btnFeedbackSubmit.textContent;
      btnFeedbackSubmit.textContent = "提交中...";

      try {
        const res = await fetch("/api/feedback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content, contact })
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.detail || "提交失败，请稍后重试");
        }
        closeFeedbackModal();
        showToast(data.message || "感谢你的反馈！我们会尽快跟进处理。", "success", 3000);
      } catch (err) {
        if (feedbackError) {
          feedbackError.textContent = err.message || "提交失败，请稍后重试";
          feedbackError.style.display = "block";
        }
      } finally {
        btnFeedbackSubmit.disabled = false;
        btnFeedbackSubmit.textContent = originalText;
      }
    });
  }

  // 支付教程里的整页截图放大（图是动态渲染的，所以用事件委托挂在 document 上）
  document.addEventListener("click", (e) => {
    const img = e.target && e.target.closest && e.target.closest("#pay-shot-img");
    if (!img) return;
    openImageZoom(img.getAttribute("src"), img.getAttribute("alt") || "");
  });

  // 导出引导弹窗
  const exportModal = document.getElementById("export-modal");
  document.getElementById("modal-close").addEventListener("click", () => exportModal.style.display = "none");
  exportModal.addEventListener("click", (e) => {
    if (e.target === exportModal) exportModal.style.display = "none";
  });

  // 我的卡包库弹窗
  const mydecksModal = document.getElementById("mydecks-modal");
  const mydecksClose = document.getElementById("mydecks-close");
  const mydecksCloseX = document.getElementById("mydecks-close-x");
  if (mydecksClose) mydecksClose.addEventListener("click", () => { mydecksModal.style.display = "none"; });
  if (mydecksCloseX) mydecksCloseX.addEventListener("click", () => { mydecksModal.style.display = "none"; });
  if (mydecksModal) {
    mydecksModal.addEventListener("click", (e) => {
      if (e.target === mydecksModal) mydecksModal.style.display = "none";
    });
  }

  // 拆卡方案确认弹窗的遮罩点击关闭
  const planModal = document.getElementById("plan-modal");
  if (planModal) {
    planModal.addEventListener("click", (e) => {
      if (e.target === planModal) document.getElementById("plan-skip")?.click();
    });
  }

  // 导出弹窗 Tabs
  const guideTabs = document.querySelectorAll(".guide-tab");
  const guideContent = document.getElementById("guide-content");

  const GUIDES = {
    import: `
      <strong>导入到 Anki</strong>
      <p>下载 .apkg，在 Anki 电脑端选择「文件 → 导入」，核对卡组名称和导入报告。</p>
      <p>相同内容换版式后再导入时，Anki 可能保留原卡。请先备份，再试导少量笔记。</p>
      <a href="https://apps.ankiweb.net/" target="_blank" rel="noopener noreferrer">获取 Anki 电脑客户端</a>
    `,
    sync: `
      <strong>手机/平板极速同步：</strong><br>
      1. 在电脑端 Anki 点击顶部的 <strong>同步 (Sync)</strong> 按钮；<br>
      2. 打开 iPhone / iPad (AnkiMobile) 或 Android 手机 (AnkiDroid)，同样点击同步，卡片排版自动同步到移动端，深色模式完美自适应。
      <div style="margin-top:10px; font-size:12.5px; color:var(--text-muted);">
        注：Android 版 AnkiDroid 也是完全开源免费的；iOS 版在 App Store 搜索「AnkiMobile」。
      </div>
    `,
    license: `
      <strong>按所选模板核对许可</strong>
      <p>标注 CC BY 4.0 的模板在分发时须适当署名、附许可链接并说明改动。标注 MIT 的模板在分发全部或重要部分时须保留版权及许可声明。</p>
      <p>卡片文字、插图和音频的权利需另行确认。可在<a href="/templates" target="_blank" rel="noopener">模板展厅</a>查看每套模板的许可。</p>
    `
  };

  guideContent.innerHTML = GUIDES.import;

  guideTabs.forEach(tab => {
    tab.addEventListener("click", () => {
      guideTabs.forEach(t => t.classList.remove("active"));
      tab.classList.add("active");
      guideContent.innerHTML = GUIDES[tab.dataset.guide];
    });
  });

  document.getElementById("modal-download").addEventListener("click", executeDownload);

  // 「直接发送到 Anki」：按钮先探活，找不到插件就给出安装指引，不打断下载路径。
  const btnToAnki = document.getElementById("btn-to-anki");
  if (btnToAnki) {
    btnToAnki.addEventListener("click", function () { sendToAnki(""); });
  }
  const btnToAnkiSave = document.getElementById("btn-to-anki-save");
  if (btnToAnkiSave) {
    btnToAnkiSave.addEventListener("click", function () {
      const input = document.getElementById("to-anki-code");
      const v = (input && input.value ? input.value : "").replace(/\D/g, "").slice(0, 6);
      if (v.length !== 6) {
        setToAnkiHint("配对码是 6 位数字：在 Anki 里点「工具 → Anki 小工坊 → 显示配对码」。", "error");
        return;
      }
      sendToAnki(v);
    });
    // 输入框里直接按回车等于点「保存并发送」
    const codeInput = document.getElementById("to-anki-code");
    if (codeInput) {
      codeInput.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") { ev.preventDefault(); btnToAnkiSave.click(); }
      });
    }
  }
}

function showExportModal() {
  if (state.cards.length === 0) return;
  // 每次打开都清掉上一次的提示与配对码输入行：残留的「配对码不对」会让人以为
  // 是这次操作报的错。
  setToAnkiHint("", "");
  showToAnkiCodeRow(false);
  const codeInput = document.getElementById("to-anki-code");
  if (codeInput) codeInput.value = "";
  document.getElementById("export-modal").style.display = "flex";
  // 静默探一次：装了插件才露出这一块（不 await，别拖慢弹窗）
  refreshToAnkiVisibility();
}

/* ---------- 兑换码（卡密） ---------- */
async function handleRedeem() {
  const key = document.getElementById("redeem-key").value.trim();
  const errBox = document.getElementById("redeem-error");
  if (!key) {
    errBox.textContent = "请输入卡密";
    errBox.style.display = "block";
    return;
  }
  const btn = document.getElementById("btn-redeem-submit");
  btn.disabled = true;
  btn.textContent = "正在兑换…";
  try {
    const resp = await fetchWithTimeout("/api/pay/redeem", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ card_key: key }),
    }, 15000);
    const data = await resp.json();
    if (!resp.ok) {
      errBox.textContent = data.detail || "兑换失败";
      errBox.style.display = "block";
      return;
    }
    if (data.ok) {
      document.getElementById("redeem-modal").style.display = "none";
      showToast(`兑换成功！积分 +${data.quota_add}`, "success");
      await refreshQuota();
    } else {
      errBox.textContent = data.message || "兑换失败";
      errBox.style.display = "block";
    }
  } catch (e) {
    errBox.textContent = "网络异常，请稍后重试";
    errBox.style.display = "block";
  } finally {
    btn.disabled = false;
    btn.textContent = "立即兑换";
  }
}

/* ---------- 支付充值（面包多） ---------- */
async function startPayment(product) {
  // 充值必须登录，算力才能充到个人账号
  if (!isLoggedIn()) {
    openLoginModal("请先登录后再充值，算力将充到你的账号");
    return;
  }
  // G-01：点击购买埋点（在调用后端前埋，不计登录弹窗这种被打断的）
  try { reportEvent("click_buy", { product }); } catch (e) {}
  // 关闭定价弹窗
  document.getElementById("pricing-modal").style.display = "none";

  try {
    const resp = await fetchWithTimeout("/api/pay/create", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ product }),
    }, 30000);
    const data = await resp.json();

    if (!resp.ok) {
      throw new Error(data.detail || "下单失败，请稍后重试");
    }

    const outOrderId = data.out_order_id;
    const buyUrl = data.buy_url;

    // 打开支付引导弹窗（含「我已完成支付」和「我付了但没到账」两个动作）
    showPayGuide(outOrderId, data, buyUrl);
  } catch (e) {
    showToast("下单失败: " + e.message, "error");
  }
}

/* ---------- 支付引导弹窗（面包多）2026-09-22 全面重构 ----------
 *
 * ⚠️ 产品背景（决定了本弹窗的形态，改动前必读）：
 * 实测确认面包多**未实现**「独立订单号」功能 —— order-detail 响应体里
 * 根本没有 out_order_id 字段，order-list 恒返回 count:0。因此：
 *
 *   ❌ 「用户付完自动到账」在当前 API 条件下不可能实现
 *   ✅ 唯一可靠路径：用户从面包多支付成功页复制订单号 → 粘贴回来 → 我们查单
 *
 * 本弹窗据此设计成两个界面，对应两个真实场景：
 *
 *   ① tutorial 态（教程）：用户点了「购买」之后。
 *      **不自动跳转**。先把「要去第三方平台、要复制单号」讲清楚，
 *      用户看懂后再手动点按钮去支付。避免用户跳过去付完钱
 *      回来一片茫然「订单号是什么？在哪？」。
 *
 *   ② claim 态（认领）：用户从面包多付完回来（URL 带 after_pay）。
 *      直接给「刷新到账状态 + 粘贴订单号 + 取消订单」三个动作，
 *      不再重复教程（用户刚付完，不需要再看一遍怎么付）。
 */

// 粘贴框里的示例订单号（纯展示用，帮助用户理解「要找什么形状的字符串」）。
// 2026-09-22：刻意用 aaaa…/1111… 这种一眼假的形状，避免用户误以为这是真实单号去照抄。
const PAY_SAMPLE_ORDER_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90";

function showPayGuide(outOrderId, data, buyUrl, view = "tutorial") {
  // 同一时刻只允许一个支付弹窗，避免重复打开叠在一起
  const dup = document.getElementById("pay-guide-modal");
  if (dup) dup.remove();

  const overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.id = "pay-guide-modal";
  overlay.dataset.outOrderId = outOrderId;
  overlay.dataset.buyUrl = buyUrl;
  overlay.dataset.view = view;
  overlay.innerHTML = buildPayGuideHTML(outOrderId, data, buyUrl, view);
  document.body.appendChild(overlay);
  overlay.style.display = "flex";

  bindPayGuideEvents(overlay, outOrderId, data, buyUrl);
}

/* 生成弹窗骨架。view = "tutorial" | "claim" */
function buildPayGuideHTML(outOrderId, data, buyUrl, view) {
  const price = escapeHtml(String(data.price));
  const name = escapeHtml(data.name);

  if (view === "tutorial") {
    return `
    <div class="modal-box pay-guide-box">
      <div class="modal-head text-center">
        <div class="modal-kicker">充值 · 第 1 步</div>
        <h3>先看一下怎么操作</h3>
        <p>${name} · ¥${price} · ${Math.round(data.quota)} 积分</p>
      </div>

      <div class="pay-guide-body">
        <div class="pay-warn-strip">
          ⚠️ 付款要在<b>面包多</b>（第三方平台）完成，本站不直接收款
        </div>

        <ol class="pay-steps">
          <li>
            <span class="pay-step-no">1</span>
            <div class="pay-step-txt">
              <b>点下面的按钮去面包多付款</b>
              <span>付款方式支持微信、支付宝。页面会新开一个标签，本站不会关掉。</span>
            </div>
          </li>
          <li>
            <span class="pay-step-no">2</span>
            <div class="pay-step-txt">
              <b>付完后，在面包多页面上找到「订单号」并复制</b>
              <span>付款成功后，面包多会在商品页<b>下方</b>显示一串 32 位字符，长得像这样：</span>
              <code class="pay-oid-demo">${PAY_SAMPLE_ORDER_ID}</code>
              <div class="pay-shot-slot">
                <img src="/pay-orderid-demo.png" alt="面包多支付完成后显示订单号的位置"
                     class="pay-shot-img" id="pay-shot-img" title="点一下放大看">
                <span class="pay-shot-hint">整页就是这样，找「订单号」这行右边那串字符（点图可放大）</span>
              </div>
            </div>
          </li>
          <li>
            <span class="pay-step-no">3</span>
            <div class="pay-step-txt">
              <b>回到本站，粘贴订单号，立即到账</b>
              <span>付完后回到这里会自动跳到确认页，把单号粘进输入框就行。</span>
            </div>
          </li>
        </ol>

        <div class="pay-guide-tip">
          为什么要复制订单号？面包多没有开放自动回传接口，需要你手动填一次。
          全程只填这一次，填完积分立刻到账。
        </div>
      </div>

      <div class="modal-actions">
        <button class="ghost-btn" id="pay-guide-later" style="flex:1">暂不购买</button>
        <button class="primary-btn" id="pay-guide-go" style="flex:1.6">去面包多支付 →</button>
      </div>
      <button class="pay-guide-close" id="pay-guide-close">关闭</button>
    </div>`;
  }

  // ---------- claim 态：付完回来了 ----------
  return `
    <div class="modal-box pay-guide-box">
      <div class="modal-head text-center">
        <div class="modal-kicker">充值 · 第 2 步</div>
        <h3>粘贴订单号，马上到账</h3>
        <p>${name} · ¥${price} · ${Math.round(data.quota)} 积分</p>
      </div>

      <div class="pay-guide-body">
        <div class="pay-status-card" id="pay-guide-status-card">
          <div class="pay-status-dot" id="pay-guide-dot"></div>
          <div class="pay-status-text">
            <b id="pay-guide-status-title">正在检测支付状态…</b>
            <span id="pay-guide-status-sub">如果你已经付款，可以直接粘贴订单号</span>
          </div>
        </div>

        <label class="pay-oid-label" for="pay-guide-oid">
          在面包多页面上找到「订单号」，复制后粘贴到这里
        </label>
        <input type="text" id="pay-guide-oid" class="pay-guide-input"
               placeholder="${PAY_SAMPLE_ORDER_ID}" autocomplete="off" spellcheck="false">
        <div class="pay-oid-help">
          付款成功后，面包多会在商品页<b>下方</b>显示这串 32 位字符
          ${"（可连同空格一起粘贴，我们会自动清理）"}
        </div>

        <button class="primary-btn" id="pay-guide-claim" style="width:100%;margin-top:10px">
          确认到账
        </button>

        <div class="pay-guide-mini-actions">
          <button class="link-btn" id="pay-guide-refresh">刷新支付状态</button>
          <button class="link-btn" id="pay-guide-reopen">重新打开面包多页面</button>
        </div>
      </div>

      <div class="modal-actions">
        <button class="ghost-btn" id="pay-guide-cancel" style="flex:1">取消订单</button>
        <button class="ghost-btn" id="pay-guide-done" style="flex:1">稍后再弄</button>
      </div>
    </div>`;
}

/* 绑定两个界面的事件。抽出来是因为两种 view 的 DOM 差异较大。 */
function bindPayGuideEvents(overlay, outOrderId, data, buyUrl) {
  const view = overlay.dataset.view;
  const $ = (sel) => overlay.querySelector(sel);

  const close = () => overlay.remove();

  /* ================= tutorial 态 ================= */
  if (view === "tutorial") {
    $("#pay-guide-close").addEventListener("click", close);
    $("#pay-guide-later").addEventListener("click", close);

    // 关键：**不自动跳转**，用户看完教程自己点。
    // 跳转时立刻把弹窗切成 claim 态 —— 这样用户付完回来（或被浏览器
    // 拦在外面切回来）已经看到确认界面，不用再回想一遍教程。
    $("#pay-guide-go").addEventListener("click", () => {
      if (!buyUrl) {
        showToast("支付链接获取失败，请关闭弹窗后重新点击充值", "error");
        return;
      }
      window.open(buyUrl, "_blank");
      // 切到 claim 态：告诉用户「付完把单号粘下面」
      overlay.dataset.view = "claim";
      overlay.innerHTML = buildPayGuideHTML(outOrderId, data, buyUrl, "claim");
      // ⚠️ 这里**不要**再显式调 startPayPolling：bindPayGuideEvents 在 claim
      // 分支末尾已经会启动轮询，多调一次会让两个轮询循环并行（请求量翻倍，
      // 到账时还会叠两次 toast）。
      bindPayGuideEvents(overlay, outOrderId, data, buyUrl);
      const inp = overlay.querySelector("#pay-guide-oid");
      if (inp) setTimeout(() => inp.focus(), 120);
    });

    overlay.addEventListener("click", (e) => { if (e.target === overlay) close(); });
    return;
  }

  /* ================= claim 态 ================= */
  const statusTitle = $("#pay-guide-status-title");
  const statusSub = $("#pay-guide-status-sub");
  const statusCard = $("#pay-guide-status-card");
  const oidInput = $("#pay-guide-oid");
  const claimBtn = $("#pay-guide-claim");

  const setStatus = (title, sub = "", kind = "") => {
    if (statusTitle) statusTitle.textContent = title;
    if (statusSub) statusSub.textContent = sub;
    if (statusCard) statusCard.className = "pay-status-card " + kind;
  };

  const finish = async (msg) => {
    overlay.dataset.settled = "1";
    await refreshQuota();
    close();
    celebrate();
    showToast(msg || "支付成功，积分已到账！", "success", 6000);
  };

  // 「确认到账」：先自动清一遍输入（用户可能连空格一起粘），再提交
  claimBtn.addEventListener("click", async () => {
    const raw = (oidInput.value || "").trim();
    if (!raw) {
      setStatus("还没填订单号", "请在面包多页面上复制那串 32 位字符", "warn");
      oidInput.focus();
      return;
    }
    claimBtn.disabled = true;
    claimBtn.textContent = "正在核验…";
    setStatus("正在向面包多核验这笔订单…", "通常 1-2 秒", "busy");
    try {
      const resp = await fetchWithTimeout("/api/pay/resync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ out_order_id: outOrderId, mbd_order_id: raw }),
      }, 25000);
      const d = await resp.json();
      if (!resp.ok) {
        setStatus("核验没通过", d.detail || "请检查订单号是否复制完整", "warn");
      } else if (d.state === "paid") {
        await finish(`到账成功！+${Math.round(d.quota_add || data.quota)} 积分`);
        return;
      } else if (d.state === "refunded") {
        setStatus("这笔订单已退款", "退款订单不发放积分。如有疑问请联系客服", "warn");
      } else {
        setStatus("订单已记录，但还没显示已支付",
                  "如果你刚付完，等 10 秒点「刷新支付状态」试试", "warn");
      }
    } catch (e) {
      setStatus("网络异常，没提交成功", "请检查网络后重试", "warn");
    } finally {
      claimBtn.disabled = false;
      claimBtn.textContent = "确认到账";
    }
  });

  // 回车即提交，省一次点击
  oidInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") claimBtn.click();
  });

  // 用户一粘贴就自动提交 —— 这是主路径，尽量少让用户动手
  oidInput.addEventListener("paste", () => {
    setTimeout(() => {
      const v = (oidInput.value || "").trim();
      if (v.length >= 30) claimBtn.click();
    }, 60);
  });

  // 「刷新支付状态」：查一次后端
  $("#pay-guide-refresh").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    setStatus("正在查询支付状态…", "", "busy");
    try {
      const resp = await fetchWithTimeout("/api/pay/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ out_order_id: outOrderId }),
      }, 15000);
      const d = await resp.json();
      if (d.state === "paid") { await finish(); return; }
      if (d.state === "refunded") {
        setStatus("这笔订单已退款", "", "warn");
      } else if (d.need_order_id) {
        setStatus("还没查到付款记录", "如果已付款，请把订单号粘贴到上面", "warn");
        oidInput.focus();
      } else {
        setStatus("暂未查到付款记录", "如果已付款，请把订单号粘贴到上面", "warn");
      }
    } catch (err) {
      setStatus("查询失败", "请稍后重试", "warn");
    } finally {
      btn.disabled = false;
    }
  });

  $("#pay-guide-reopen").addEventListener("click", () => {
    // 空链接要挡住：window.open("") 只会开一个 about:blank 白页，
    // 用户会以为是支付页打不开。这种情况出现在「回跳后重开弹窗」的路径上
    // （showPayReturnModal 只能从 URL 里拿到 out_order_id，拿不到 buy_url）。
    const url = overlay.dataset.buyUrl || buyUrl;
    if (!url) {
      setStatus("无法自动打开支付页", "请回到网站的充值入口重新点击购买", "warn");
      return;
    }
    window.open(url, "_blank");
    setStatus("已重新打开面包多页面", "付完后把订单号粘到上面即可", "");
  });

  // 「取消订单」：只能取消 pending，后端会拒已支付的
  $("#pay-guide-cancel").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    if (!confirm("确定要取消这笔订单吗？\n\n如果你已经付款，请不要取消 —— 取消后积分不会到账。")) {
      return;
    }
    btn.disabled = true;
    btn.textContent = "取消中…";
    try {
      const resp = await fetchWithTimeout("/api/pay/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ out_order_id: outOrderId }),
      }, 15000);
      const d = await resp.json();
      if (!resp.ok) {
        // 最常见：已经付过了，后端拒绝取消
        setStatus("没法取消", d.detail || "该订单当前状态不允许取消", "warn");
      } else {
        overlay.dataset.settled = "1";
        close();
        showToast("订单已取消，没有扣费", "success");
      }
    } catch (err) {
      setStatus("取消失败", "请稍后重试", "warn");
    } finally {
      btn.disabled = false;
      btn.textContent = "取消订单";
    }
  });

  $("#pay-guide-done").addEventListener("click", close);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) close(); });

  // 进入 claim 态即开始轮询（用户可能已经付完，几秒内就能自动到账）
  startPayPolling(overlay, outOrderId, data);
}

/**
 * claim 态的后台轮询。
 *
 * ⚠️ 已实测确认面包多不会自动回传，所以这里**不指望**自动到账。
 * 轮询的定位是「万一用户在我们修好通道后付款」的兜底探测，
 * 以及给用户「系统在看」的确定感。真正的路径是用户粘贴订单号。
 * 因此：轮询间隔放宽、次数有限、一旦用户手动到账立即停止。
 */
function startPayPolling(overlay, outOrderId, data) {
  let alive = true;
  // 停止信号走 overlay.dataset.settled / 节点被移除即可，不需要自定义事件。
  // （原来这里还监听过一个 `payguide:settled` 事件，但全站——app.js 与
  //   index.html——没有任何地方 dispatch 它，是纯死代码，已删。）

  (async () => {
    // 最多查 20 次（约 1 分钟），够了。用户真有耐心会去点「刷新」。
    for (let i = 0; i < 20 && alive; i++) {
      await new Promise(r => setTimeout(r, 3000));
      if (!alive || overlay.dataset.settled === "1" || !document.body.contains(overlay)) return;
      try {
        const resp = await fetchWithTimeout("/api/pay/query", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ out_order_id: outOrderId }),
        }, 15000);
        const d = await resp.json();
        if (d.state === "paid") {
          alive = false;
          overlay.dataset.settled = "1";
          await refreshQuota();
          overlay.remove();
          celebrate();
          showToast("支付成功，积分已到账！", "success", 6000);
          return;
        }
        if (d.state === "refunded") {
          alive = false;
          const t = overlay.querySelector("#pay-guide-status-title");
          const s = overlay.querySelector("#pay-guide-status-sub");
          const c = overlay.querySelector("#pay-guide-status-card");
          if (t) t.textContent = "这笔订单已退款";
          if (s) s.textContent = "退款订单不发放积分";
          if (c) c.className = "pay-status-card warn";
          return;
        }
      } catch (e) { /* 网络抖动，继续 */ }
    }
  })();
}

// 兼容旧调用：轮询到账（保留，内部逻辑已并入后端主动查单）
async function pollPayment(outOrderId) {
  for (let i = 0; i < 60; i++) {
    await new Promise(r => setTimeout(r, 3000));
    try {
      const resp = await fetchWithTimeout("/api/pay/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ out_order_id: outOrderId }),
      }, 15000);
      const data = await resp.json();
      if (data.state === "paid") {
        await refreshQuota();
        return true;
      }
    } catch (e) { /* 忽略 */ }
  }
  return false;
}

async function refreshQuota() {
  try {
    if (isLoggedIn()) {
      const resp = await fetchWithTimeout("/api/me", {}, 10000);
      if (resp.ok) {
        const data = await resp.json();
        state.quota = data.quota;
        updateQuotaDisplay();
      }
    } else {
      const resp = await fetch("/api/quota");
      if (resp.ok) {
        const data = await resp.json();
        state.quota = data.quota;
        updateQuotaDisplay();
      }
    }
  } catch (e) { /* 忽略 */ }
}

/**
 * 取回后端的 .apkg 二进制内容。
 *
 * 两条路径共用：① 常规下载 ② 直接发送到 Anki。
 * 🔴 不要再抄第二份：这里的「401 自愈」和「错误体不是 JSON」两段处理很容易在副本里走样，
 *    而走样的表现是用户拿到一个其实是 {"detail": "..."} 的文件，Anki 只会报「文件损坏」——
 *    极难从现象追回原因。
 *
 * @returns {{blob?: Blob, authExpired?: boolean, error?: string}}
 */
async function fetchApkgBlob(deckTitle) {
  const resp = await fetch("/api/export", {
    method: "POST",
    // 🔴 必须带 token：后端 /api/export 要求登录，不带 header 只会收到 401。
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({
      cards: state.cards,
      deck_name: deckTitle,
      template_id: state.templateId
    })
  });

  // token 过期 / 被后台踢掉也要能自愈，否则用户会一直点、一直失败。
  if (resp.status === 401) return { authExpired: true };

  if (!resp.ok) {
    let msg = `导出失败（HTTP ${resp.status}）`;
    try {
      const err = await resp.json();
      if (err && err.detail) msg = err.detail;
    } catch (_) { /* 响应体不是 JSON，用兜底文案 */ }
    return { error: msg };
  }
  try { return { blob: await readDeckResponse(resp) }; }
  catch (error) { return {error:error.message}; }
}

// 只检查服务器返回的本产品文件封装。避免把错误 HTML、返回片段或中断响应保存成 .apkg。
// 不在浏览器里展开数据库。笔记内容与真实导入仍由打包器及 Anki 验证。
async function readDeckResponse(response) {
  const incomplete = () => new Error("没有收到完整卡包，未开始下载。请检查网络后重新导出。");
  const type = response.headers.get("content-type") || "";
  if (response.status !== 200 || !/^application\/(?:octet-stream|zip|x-apkg|x-anki-package)(?:\s*;|$)/i.test(type)) throw incomplete();
  const file = await response.blob();
  const length = Number(response.headers.get("content-length"));
  if (file.size < 64 || (length > 0 && !response.headers.get("content-encoding") && length !== file.size)) throw incomplete();
  const first = new DataView(await file.slice(0,4).arrayBuffer());
  if (first.getUint32(0,true) !== 0x04034b50) throw incomplete();
  // 末尾的 ZIP 目录记录包含目录偏移、字节数、条目数和注释长度。
  const tail = new DataView(await file.slice(-65557).arrayBuffer());
  for (let pos = tail.byteLength - 22; pos >= 0; pos--) {
    if (tail.getUint32(pos,true) !== 0x06054b50) continue;
    if (pos + 22 + tail.getUint16(pos + 20,true) !== tail.byteLength) continue;
    const end = file.size - tail.byteLength + pos;
    const directory = tail.getUint32(pos+16,true);
    const size = tail.getUint32(pos+12,true);
    if (tail.getUint16(pos+10,true) < 2 || directory + size !== end || size < 92) throw incomplete();
    const header = new DataView(await file.slice(directory,directory+4).arrayBuffer());
    if (header.getUint32(0,true) !== 0x02014b50) throw incomplete();
    return file;
  }
  throw incomplete();
}

/* ---------- 直接发送到 Anki（免下载） ----------
 *
 * 与插件侧的约定（见 anki-card-templates 仓库的 addon/bridge.py）：
 *   · 插件只监听 127.0.0.1，端口从 8765 起，被占就往上让（最多 11 个）
 *   · GET  /ping   探活，返回 {app: "anki_studio_templates"}
 *   · POST /import {code, apkg_b64} → 插件直接导入集合
 *
 * 🔴 端口必须**逐个探**，不能写死：本机 8765 就常被别的本地服务占着，
 *    写死的话用户只会看到「发送失败」，而插件其实好好地跑在 8767 上。
 */
const ANKI_BRIDGE_PORTS = (function () {
  const ports = [];
  for (let p = 8765; p <= 8775; p++) ports.push(p);
  return ports;
})();
const ANKI_BRIDGE_APP = "anki_studio_templates";
const ANKI_CODE_KEY = "ankiBridgeCode";
// 只在「本来检测到了、发送时才失败」的情况下会出现，所以写得短。
// 从没装插件的情况根本不显示这一块（见 refreshToAnkiVisibility），不该甩错误给用户。
const ANKI_INSTALL_HINT =
  "没检测到 Anki 插件（它可能刚被关掉）。装一次：Anki → 工具 → 插件 → 获取插件 → 905039649。" +
  "也可以用下面「立即下载 .apkg 文件」。";

/** 静默探活：装了插件才显示「发送到 Anki」这一块。
 *  为什么要探而不是常显：没装插件的用户占多数，给他们看一个点了会报错的按钮是纯噪声。 */
async function refreshToAnkiVisibility() {
  const box = document.getElementById("to-anki-box");
  if (!box) return;
  box.style.display = "none";
  if (state.cards.length === 0) return;
  const port = await findAnkiBridgePort();
  if (port) box.style.display = "block";
}

function ankiPairCode() {
  try { return (localStorage.getItem(ANKI_CODE_KEY) || "").trim(); } catch (e) { return ""; }
}
function saveAnkiPairCode(v) {
  try { localStorage.setItem(ANKI_CODE_KEY, v); } catch (e) { /* 隐私模式写不进去，不影响本次 */ }
}

/** 探活：找到插件的端口，找不到返回 0。失败是常态（没装插件），一律静默继续。 */
async function findAnkiBridgePort() {
  for (let i = 0; i < ANKI_BRIDGE_PORTS.length; i++) {
    const port = ANKI_BRIDGE_PORTS[i];
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(function () { ctrl.abort(); }, 700);
      const resp = await fetch("http://127.0.0.1:" + port + "/ping", { signal: ctrl.signal });
      clearTimeout(timer);
      if (!resp.ok) continue;
      const data = await resp.json();
      if (data && data.app === ANKI_BRIDGE_APP) return port;
    } catch (e) { /* 没装 / 没启动 / 被浏览器拦：试下一个端口 */ }
  }
  return 0;
}

function blobToBase64(blob) {
  return new Promise(function (resolve, reject) {
    const reader = new FileReader();
    reader.onload = function () {
      const s = String(reader.result || "");
      const comma = s.indexOf(",");
      resolve(comma >= 0 ? s.slice(comma + 1) : "");
    };
    reader.onerror = function () { reject(new Error("读取包内容失败")); };
    reader.readAsDataURL(blob);
  });
}

function setToAnkiHint(text, kind) {
  const box = document.getElementById("to-anki-hint");
  if (!box) return;
  box.textContent = text || "";
  box.className = "to-anki-hint" + (kind ? " is-" + kind : "");
  box.style.display = text ? "block" : "none";
}

function showToAnkiCodeRow(show) {
  const row = document.getElementById("to-anki-row");
  if (row) row.style.display = show ? "flex" : "none";
}

/** 主流程。code 为空表示「先向用户要配对码」。 */
async function sendToAnki(code) {
  if (state.cards.length === 0) return;
  if (!isLoggedIn()) {
    openRegisterModal("发送到 Anki 与导出一样需要账号（生成不用）。注册免费、立送 100 积分；"
                      + "已注册的点「去登录」用邮箱密码直接进。");
    return;
  }
  const btn = document.getElementById("btn-to-anki");
  const saveBtn = document.getElementById("btn-to-anki-save");
  const restore = btn.textContent;
  btn.disabled = true;
  if (saveBtn) saveBtn.disabled = true;
  btn.textContent = "正在发送…";
  setToAnkiHint("正在检测本机 Anki 插件…");

  try {
    const port = await findAnkiBridgePort();
    if (!port) {
      setToAnkiHint(ANKI_INSTALL_HINT, "error");
      return;
    }

    const useCode = code || ankiPairCode();
    if (!useCode) {
      setToAnkiHint("第一次使用：在 Anki 里点「工具 → Anki 小工坊 → 显示配对码」，"
                    + "把 6 位数字填到下面。", "");
      showToAnkiCodeRow(true);
      return;
    }

    setToAnkiHint("正在打包卡片…");
    const deckTitle = (document.getElementById("deck-name").value || "").trim() || state.deckName;
    const got = await fetchApkgBlob(deckTitle);
    if (got.authExpired) {
      saveAuth("", "");
      updateLoginLabel();
      updateAvatar();
      openLoginModal("登录状态已过期，请重新登录后再发送");
      return;
    }
    if (got.error) {
      setToAnkiHint(got.error, "error");
      return;
    }

    setToAnkiHint("正在发送到 Anki…");
    const b64 = await blobToBase64(got.blob);
    const resp = await fetch("http://127.0.0.1:" + port + "/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: useCode, apkg_b64: b64, deck: deckTitle })
    });
    let data = {};
    try { data = await resp.json(); } catch (_) { /* 正常情况下插件一定回 JSON */ }

    if (resp.ok && data.ok) {
      saveAnkiPairCode(useCode);
      showToAnkiCodeRow(false);
      setToAnkiHint("已导入 Anki：" + (data.message || "成功") + "。切到 Anki 就能看到。", "ok");
      showToast("已发送到 Anki", "success");
      return;
    }

    if (resp.status === 403) {
      saveAnkiPairCode("");
      setToAnkiHint("配对码不对。请在 Anki 里点「显示配对码」核对后重填。", "error");
      showToAnkiCodeRow(true);
      return;
    }
    setToAnkiHint((data && data.message) || ("发送失败（HTTP " + resp.status + "）"), "error");
  } catch (e) {
    setToAnkiHint("发送失败：" + (e && e.message ? e.message : e) + "。可改用下面「立即下载」。", "error");
  } finally {
    btn.disabled = false;
    btn.textContent = restore;
    if (saveBtn) saveBtn.disabled = false;
  }
}

async function executeDownload() {
  // 导出 .apkg 需要账号（生成不需要）——这是唯一一处硬门禁。
  // 提示语解释清楚「为什么到这里才要注册」，而不是干巴巴一句「请先登录」：
  // 用户已经看到卡片了，此刻最想知道的是「注册要多久、值不值」。
  if (!isLoggedIn()) {
    openRegisterModal("卡片已经生成好了。导出 .apkg 需要一个账号（生成不用），"
                      + "注册免费、立送 100 积分。已经注册过的老朋友：点下面「去登录」，"
                      + "用邮箱密码直接登录就行，不用再收验证码邮件。");
    return;
  }
  const btn = document.getElementById("modal-download");
  btn.disabled = true;
  btn.textContent = "正在打包 .apkg...";

  try {
    const deckTitle = document.getElementById("deck-name").value.trim() || state.deckName;
    const got = await fetchApkgBlob(deckTitle);

    // 后端 401（token 过期 / 被后台踢掉）也要能自愈：清掉本地登录态并引导重登，
    // 否则用户会一直点导出、一直失败，还以为是自己网络有问题。
    if (got.authExpired) {
      saveAuth("", "");
      updateLoginLabel();
      updateAvatar();
      openLoginModal("登录状态已过期，请重新登录后再导出");
      return;
    }
    // 必须判错误：后端 500/400 时返回的是 JSON 错误体，不判的话浏览器会把它存成
    // 「<卡组名>.apkg」，还弹「已开始下载」——用户拿着一个其实是 {"detail": "..."}
    // 的文件去 Anki 导入，只会报「文件损坏」。
    if (got.error) {
      showToast(got.error, "error");
      return;
    }

    const url = URL.createObjectURL(got.blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = deckTitle.endsWith(".apkg") ? deckTitle : `${deckTitle}.apkg`;
    a.click();
    URL.revokeObjectURL(url);
    document.getElementById("export-modal").style.display = "none";
    showToast("已开始下载 .apkg 文件", "success");
  } catch (e) {
    showToast("导出失败: " + e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "立即下载 .apkg 文件";
  }
}


/* ---------- 打卡分享海报（Canvas 拼装竖版图） ---------- */
/**
 * 生成一张竖版「今日学习打卡」海报，可下载分享到朋友圈/小红书。
 * 用纯 Canvas 拼装，不依赖任何外部库。
 *
 * 海报要素：
 *   1. 品牌头（Anki 小工坊 · 今日学习打卡）
 *   2. 1~2 张卡片预览（取 front 文本，浅色卡片样式）
 *   3. 底部：已沉淀 N 个记忆元 + 推广二维码（企业微信码）
 */
function generatePoster() {
  if (!state.cards || state.cards.length === 0) {
    showToast("请先生成卡片，再来做打卡海报", "error");
    return;
  }

  // 海报画布：竖版 1080 × 1500（适配小红书/朋友圈 3:4 比例）
  const W = 1080, H = 1500;
  const canvas = document.createElement("canvas");
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext("2d");

  const isDark = document.documentElement.getAttribute("data-theme") === "dark";
  const bg = isDark ? "#0f172a" : "#f8fafc";
  const cardBg = isDark ? "#1e293b" : "#ffffff";
  const title = isDark ? "#f1f5f9" : "#0f172a";
  const sub = isDark ? "#94a3b8" : "#64748b";
  const accent = "#2563eb";
  const cardText = isDark ? "#e2e8f0" : "#1e293b";

  // 背景
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, W, H);

  // 顶部装饰条
  ctx.fillStyle = accent;
  ctx.fillRect(0, 0, W, 12);

  // 品牌头
  ctx.textAlign = "left";
  ctx.fillStyle = accent;
  ctx.font = "bold 40px 'PingFang SC', 'Microsoft YaHei', sans-serif";
  ctx.fillText("Anki 小工坊", 72, 120);

  ctx.fillStyle = title;
  ctx.font = "bold 76px 'PingFang SC', 'Microsoft YaHei', sans-serif";
  ctx.fillText("今日学习打卡", 72, 210);

  ctx.fillStyle = sub;
  ctx.font = "34px 'PingFang SC', 'Microsoft YaHei', sans-serif";
  const dateStr = new Date().toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric" });
  ctx.fillText(`${dateStr} · 已沉淀 ${state.cards.length} 个记忆元`, 72, 268);

  // 卡片预览（最多 2 张）
  const previewCards = state.cards.slice(0, 2);
  let cardY = 340;
  previewCards.forEach((card, idx) => {
    const boxH = 360;
    // 卡片阴影
    ctx.fillStyle = "rgba(0,0,0,0.08)";
    roundRect(ctx, 76, cardY + 8, W - 152, boxH, 24);
    ctx.fill();
    // 卡片主体
    ctx.fillStyle = cardBg;
    roundRect(ctx, 72, cardY, W - 144, boxH, 24);
    ctx.fill();
    ctx.strokeStyle = isDark ? "#334155" : "#e2e8f0";
    ctx.lineWidth = 2;
    roundRect(ctx, 72, cardY, W - 144, boxH, 24);
    ctx.stroke();

    // 卡片角标
    ctx.fillStyle = accent;
    ctx.font = "bold 26px 'PingFang SC', sans-serif";
    ctx.fillText(`卡片 ${idx + 1}`, 108, cardY + 64);

    // 卡片文本（自动换行）
    ctx.fillStyle = cardText;
    ctx.font = "38px 'PingFang SC', 'Microsoft YaHei', sans-serif";
    const frontText = (card.front || "").trim();
    wrapText(ctx, frontText, 108, cardY + 140, W - 216, 58, 4);

    cardY += boxH + 40;
  });

  // 底部推广区
  const qrSize = 240;
  const qrX = W / 2 - qrSize / 2;
  const qrY = H - 360;

  ctx.fillStyle = sub;
  ctx.textAlign = "center";
  ctx.font = "30px 'PingFang SC', sans-serif";
  ctx.fillText("扫码添加 · 一起高效记忆", W / 2, qrY - 30);

  // 二维码（若已加载则绘制）
  const qrImg = document.getElementById("wecom-qr-img");
  if (qrImg && qrImg.complete && qrImg.naturalWidth > 0) {
    ctx.fillStyle = "#ffffff";
    roundRect(ctx, qrX - 16, qrY - 16, qrSize + 32, qrSize + 32, 20);
    ctx.fill();
    try {
      ctx.drawImage(qrImg, qrX, qrY, qrSize, qrSize);
    } catch (e) { /* 跨域或加载失败则跳过二维码 */ }
  } else {
    // 未加载出二维码时，画占位提示
    ctx.strokeStyle = sub;
    ctx.lineWidth = 2;
    ctx.setLineDash([8, 8]);
    roundRect(ctx, qrX, qrY, qrSize, qrSize, 16);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = sub;
    ctx.font = "28px 'PingFang SC', sans-serif";
    ctx.fillText("二维码加载中", W / 2, qrY + qrSize / 2 + 10);
  }

  ctx.fillStyle = sub;
  ctx.font = "28px 'PingFang SC', sans-serif";
  ctx.fillText("Anki 小工坊 · lanche.website/AI-Anki", W / 2, H - 40);

  // 触发下载
  try {
    const url = canvas.toDataURL("image/png");
    const a = document.createElement("a");
    a.href = url;
    a.download = `打卡海报_${new Date().toISOString().slice(0, 10)}.png`;
    a.click();
    showToast("海报已生成，去朋友圈/小红书打卡吧", "success");
  } catch (e) {
    showToast("海报生成失败: " + e.message, "error");
  }
}

// 圆角矩形路径辅助
function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

// 文本自动换行（超出 maxLines 时截断加省略号）
function wrapText(ctx, text, x, y, maxWidth, lineHeight, maxLines) {
  const chars = Array.from(text);
  let line = "";
  let lines = [];
  for (const ch of chars) {
    const test = line + ch;
    if (ctx.measureText(test).width > maxWidth && line) {
      lines.push(line);
      line = ch;
      if (lines.length === maxLines) break;
    } else {
      line = test;
    }
  }
  if (line && lines.length < maxLines) lines.push(line);
  if (lines.length === maxLines) {
    // 最后一行截断加省略号
    let last = lines[maxLines - 1];
    while (last.length > 1 && ctx.measureText(last + "…").width > maxWidth) {
      last = last.slice(0, -1);
    }
    lines[maxLines - 1] = last + "…";
  }
  lines.forEach((ln, i) => {
    ctx.fillText(ln, x, y + i * lineHeight);
  });
}


/* ---------- 全局通知横幅（管理员发布 → 所有用户工作台顶部可见） ---------- */

const ANN_DISMISSED_KEY = "ankicraft_ann_dismissed";
let annTimer = null;

function annDismissedSet() {
  try {
    return new Set(JSON.parse(localStorage.getItem(ANN_DISMISSED_KEY) || "[]"));
  } catch (e) {
    return new Set();
  }
}

function annMarkDismissed(id) {
  const s = annDismissedSet();
  s.add(id);
  // 只保留最近 100 条，防止 localStorage 无限增长
  const arr = Array.from(s).slice(-100);
  try { localStorage.setItem(ANN_DISMISSED_KEY, JSON.stringify(arr)); } catch (e) {}
}

/**
 * 拉取并渲染顶部通知横幅。
 * 未登录用户也能看到（后端不记已读），登录用户关闭后不再重复弹出。
 */
async function loadAnnouncements() {
  let data;
  try {
    const resp = await fetch("/api/announcements", { headers: authHeaders() });
    if (!resp.ok) return;
    data = await resp.json();
  } catch (e) {
    return;
  }
  const items = (data && data.announcements) || [];
  const host = document.getElementById("ann-banner-host");
  if (!host) return;

  const dismissed = annDismissedSet();
  const visible = items.filter((a) => !dismissed.has(a.id));
  if (!visible.length) { host.innerHTML = ""; return; }

  host.innerHTML = visible.map((a) => `
    <div class="ann-banner ann-${a.level || "info"}" data-ann-id="${a.id}">
      <span class="ann-icon">${a.level === "warning" ? "!" : (a.level === "success" ? "\u2605" : "i")}</span>
      <div class="ann-body">
        ${a.title ? `<div class="ann-title">${escapeHtml(a.title)}</div>` : ""}
        <div class="ann-text">${escapeHtml(a.content)}</div>
      </div>
      <button class="ann-close" title="知道了" aria-label="关闭">\u2715</button>
    </div>
  `).join("");

  host.querySelectorAll(".ann-close").forEach((btn) => {
    btn.addEventListener("click", () => {
      const box = btn.closest(".ann-banner");
      const id = Number(box.dataset.annId);
      box.classList.add("ann-hide");
      setTimeout(() => box.remove(), 220);
      annMarkDismissed(id);
      // 登录用户同步到服务端，换设备也不再重复提示
      if (isLoggedIn()) {
        fetch("/api/announcements/read", {
          method: "POST",
          headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
          body: JSON.stringify({ id }),
        }).catch(() => {});
      }
    });
  });
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

/** 启动横幅轮询：进入页面拉一次，之后每 60 秒检查新通知。 */
function initAnnouncements() {
  loadAnnouncements();
  if (annTimer) clearInterval(annTimer);
  annTimer = setInterval(loadAnnouncements, 60000);
}

document.addEventListener("DOMContentLoaded", initAnnouncements);

/* ---------- 面包多回跳检测（after_pay）2026-09-22 新增 ----------
 *
 * 面包多支付完成后，会把用户送回到「去付款时所在的那个 URL」，
 * 并往末尾**硬拼** `?after_pay=1`（实测它不判断是否已存在 `?`，
 * 所以实际形状取决于我们当初怎么给的 URL，见下）。
 *
 * 已知的几种回跳 URL 形状：
 *   A) ?after_pay=1                                    ← 我们没给 query
 *   B) ?out_order_id=xxx&after_pay=1                   ← 正常情况
 *   C) ?out_order_id=xxx%3Fafter_pay%3D1               ← 面包多把 ? 编码进了值里
 *   D) ?out_order_id=xxx％3Fafter_pay％3D1              ← 极小概率的编码变体
 *
 * 所以检测策略是「宽进」：只要 URL 里出现 after_pay 的任意形态就触发，
 * 不苛求某种固定格式。宁可多弹一次（用户关掉即可），也不要漏掉
 * ——漏掉的话用户付完钱回来什么都没发生，是最糟的体验。
 *
 * 触发后：从 URL 里尽量把 out_order_id 抠出来，直接打开 claim 态弹窗。
 */
function detectPayReturn() {
  const search = location.search || "";

  // 宽进：解码后的整个 URL 里找 after_pay
  let decoded = search;
  try { decoded = decodeURIComponent(search); } catch (e) { /* 解码失败用原文 */ }
  const hasAfterPay = /after_pay/i.test(search) || /after_pay/i.test(decoded);
  if (!hasAfterPay) return;

  // 从 URL 里抠出我们的 out_order_id（可能被 after_pay 污染，用宽松匹配）
  // 形如：out_order_id=ankicraft179008067498899e510?after_pay=1
  let outOrderId = "";
  const m = /out_order_id=([A-Za-z0-9_\-]+)/.exec(decoded);
  if (m) outOrderId = m[1];

  // 清理地址栏，免得用户刷新页面又被弹一次
  cleanPayReturnParams(decoded);

  // 没抠到订单号（形状 A）：走「补查该用户所有未确认订单」的路径。
  // showPayGuide 需要一个 outOrderId，这里传空串，claim 态的「确认到账」
  // 在 outOrderId 为空时仍可用（后端 resync 支持只传 mbd_order_id）。
  showPayReturnModal(outOrderId);

  function cleanPayReturnParams(d) {
    try {
      const url = new URL(location.href);
      ["after_pay", "out_order_id"].forEach((k) => url.searchParams.delete(k));
      // 处理被编码进值里的 ?after_pay=1（形状 C）
      Array.from(url.searchParams.keys()).forEach((k) => {
        const v = url.searchParams.get(k) || "";
        if (/after_pay/i.test(v)) url.searchParams.delete(k);
      });
      const clean = url.pathname + (url.searchParams.toString() ? "?" + url.searchParams.toString() : "") + url.hash;
      history.replaceState(null, "", clean);
    } catch (e) { /* 清理失败不影响主流程 */ }
  }
}

/**
 * 打开「付完回来了」的弹窗。
 *
 * 与正常下单不同：这里没有 data（商品名/价格/积分），因为用户可能是
 * 换了标签页、刷新过页面才回来的。所以先向后端问一次「我有哪些未确认订单」，
 * 拿到最近一笔的信息来渲染弹窗；问不到就退化成通用文案。
 */
async function showPayReturnModal(outOrderId) {
  let data = { name: "充值订单", price: "—", quota: 0 };

  // 只有登录用户才能认领到积分；未登录先引导登录
  if (!isLoggedIn()) {
    openLoginModal("登录后即可完成充值确认，积分充到你的账号");
    return;
  }

  // 尝试用后端返回的真实订单信息补齐弹窗文案
  if (outOrderId) {
    try {
      const resp = await fetchWithTimeout("/api/pay/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ out_order_id: outOrderId }),
      }, 15000);
      const d = await resp.json();
      if (d.state === "paid") {
        await refreshQuota();
        celebrate();
        showToast("这笔订单已经到账啦，积分已入账", "success", 5000);
        return;
      }
      if (d.name) data.name = d.name;
      if (d.price) data.price = d.price;
      if (typeof d.quota === "number") data.quota = d.quota;
    } catch (e) { /* 拿不到就用通用文案 */ }
  }

  // 没有 outOrderId 时，后端 resync 支持只传 mbd_order_id，
  // 所以这里传空串也能正常工作（用户粘贴单号即可认领）。
  showPayGuide(outOrderId || "", data, "", "claim");
}

document.addEventListener("DOMContentLoaded", detectPayReturn);

/* ============================================================
 * 首次访问引导（Onboarding）
 * ------------------------------------------------------------
 * 第一次进工具页的人不知道先点哪。这一段用「聚光灯 + 说明卡片」把四步
 * 指给他看：放材料 → 选卡片 → 生成 → 命名导出。
 *
 * 四条实现上的硬约束（每一条都对应一个会真出错的场景）：
 *
 *   1. 覆盖层必须 pointer-events:none。
 *      否则整块蒙版会把下面的按钮全挡住 —— 引导本该是帮忙，却成了障碍。
 *      「点到高亮元素就进入下一步」因此靠 document 上的监听实现，
 *      不是靠蒙版本身接收点击。
 *
 *   2. 位置必须每帧重算（rAF），不能只在切步时算一次。
 *      页面会滚动、演示卡会重排、字体加载完高度会变；
 *      算一次的位置几秒后就错位，聚光灯飘到别的地方去。
 *
 *   3. 目标可能根本不可见。
 *      第 4 步的「卡组名 / 导出按钮」在生成完成前是 display:none，
 *      取不到可见矩形。这时退化成「不画聚光灯 + 卡片居中」，
 *      而不是把聚光灯画到 (0,0) —— 那会在页顶留一个莫名其妙的亮框。
 *
 *   4. 有弹窗打开时不自动弹引导。
 *      定价弹窗、深链 /app?login=1 打开的登录框都可能盖在引导上方，
 *      两个浮层叠在一起互相抢焦点，谁也点不动。
 *
 * 状态存在 localStorage 的 ONB_KEY：
 *   "done"  = 不再自动显示（勾着「不再显示」结束时写入）
 *   "later" = 这次看完了，下次还想看（取消勾选时写入）
 * 手册页的「重新看一遍引导」会清掉这个键再跳回来。
 * ============================================================ */

const ONB_KEY = "ankicraft_onb_v1";

const ONB_STEPS = [
  {
    sel: ["#input-tabs"],
    title: "先把材料放进来",
    body: "直接把一段文字粘进下面的框；或者切到「文件」，上传 Word 或 TXT（拖进来也行）。",
  },
  {
    sel: ["#card-type", "#template-grid"],
    title: "决定卡片长什么样",
    body: "上面选卡片类型：问答、词汇、填空，或者能在手机上点的互动卡。下面挑一套模板外观——选完类型，模板会自动只剩能用的那些。",
  },
  {
    sel: ["#generate-btn"],
    title: "开始生成",
    body: "点这里。材料越长等得越久，一般几十秒到两三分钟，这段时间别关页面。",
  },
  {
    sel: ["#deck-name", "#export-btn"],
    title: "起个名字，导出",
    body: "生成完成后这块会出现。先给卡组起个名字（它是进 Anki 之后的牌组名，建议带上章节），再点导出，下载一个 .apkg，双击就进 Anki。",
    hiddenHint: "这一步的区域要等生成完才会出现，所以这里先不圈位置。",
  },
];

let onb = null;   // { idx, mask, hole, card, raf }

function onbVisibleRects(step) {
  const rects = [];
  step.sel.forEach(function (s) {
    document.querySelectorAll(s).forEach(function (el) {
      const r = el.getBoundingClientRect();
      // 宽高为 0 通常是 display:none 或还没布局出来，不能拿它画聚光灯
      if (r.width > 4 && r.height > 4) rects.push(r);
    });
  });
  return rects;
}

function onbUnion(rects) {
  let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
  rects.forEach(function (r) {
    left = Math.min(left, r.left);
    top = Math.min(top, r.top);
    right = Math.max(right, r.right);
    bottom = Math.max(bottom, r.bottom);
  });
  return { left: left, top: top, right: right, bottom: bottom,
           width: right - left, height: bottom - top };
}

function anyModalOpen() {
  return Array.prototype.slice.call(
    document.querySelectorAll(".modal-overlay")
  ).some(function (m) {
    return getComputedStyle(m).display !== "none";
  });
}

function onbBuild() {
  const mask = document.createElement("div");
  mask.className = "onb-mask";

  const hole = document.createElement("div");
  hole.className = "onb-hole";

  const card = document.createElement("div");
  card.className = "onb-card";
  card.setAttribute("role", "dialog");
  card.setAttribute("aria-label", "使用引导");

  mask.appendChild(hole);
  mask.appendChild(card);
  document.body.appendChild(mask);
  return { mask: mask, hole: hole, card: card };
}

function onbRenderCard() {
  const step = ONB_STEPS[onb.idx];
  const last = onb.idx === ONB_STEPS.length - 1;
  const total = ONB_STEPS.length;

  let dots = "";
  for (let i = 0; i < total; i++) {
    dots += '<span class="onb-dot' + (i === onb.idx ? " on" : "") + '"></span>';
  }

  onb.card.innerHTML =
    '<div class="onb-head">' +
      '<span class="onb-step">第 ' + (onb.idx + 1) + " / " + total + " 步</span>" +
      '<button class="onb-x" type="button" data-act="close" aria-label="关闭引导">✕</button>' +
    "</div>" +
    "<h4></h4>" +
    "<p></p>" +
    (step.hiddenHint ? '<p class="onb-hint"></p>' : "") +
    '<div class="onb-dots">' + dots + "</div>" +
    '<div class="onb-actions">' +
      '<button class="onb-btn ghost" type="button" data-act="prev"' +
        (onb.idx === 0 ? " disabled" : "") + ">上一步</button>" +
      '<button class="onb-btn primary" type="button" data-act="next">' +
        (last ? "知道了" : "下一步") + "</button>" +
    "</div>" +
    '<div class="onb-foot">' +
      '<label class="onb-chk"><input type="checkbox" id="onb-never" checked> 不再显示</label>' +
      '<a class="onb-link" href="/guide" target="_blank" rel="noopener">完整用户手册 →</a>' +
    "</div>";

  // 文案一律用 textContent 写，不拼进 innerHTML：
  // 万一哪天文案里出现尖括号，拼 HTML 会把它当标签吃掉。
  onb.card.querySelector("h4").textContent = step.title;
  onb.card.querySelector("p").textContent = step.body;
  if (step.hiddenHint) {
    onb.card.querySelector(".onb-hint").textContent = step.hiddenHint;
  }
}

function onbLayout() {
  const step = ONB_STEPS[onb.idx];
  const rects = onbVisibleRects(step);
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const narrow = vw <= 640;

  if (!rects.length) {
    onb.hole.style.display = "none";
  } else {
    const u = onbUnion(rects);
    const pad = 8;
    onb.hole.style.display = "block";
    onb.hole.style.left = Math.max(0, u.left - pad) + "px";
    onb.hole.style.top = Math.max(0, u.top - pad) + "px";
    onb.hole.style.width = (u.width + pad * 2) + "px";
    onb.hole.style.height = (u.height + pad * 2) + "px";
  }

  if (narrow) {
    // 窄屏不贴着元素摆：空间不够，卡片会被挤出屏幕。固定成底部抽屉。
    onb.card.classList.add("onb-sheet");
    return;
  }

  onb.card.classList.remove("onb-sheet");
  const cw = onb.card.offsetWidth;
  const ch = onb.card.offsetHeight;

  if (!rects.length) {
    onb.card.style.left = Math.round((vw - cw) / 2) + "px";
    onb.card.style.top = Math.round((vh - ch) / 2) + "px";
    return;
  }

  const u = onbUnion(rects);
  // 优先放下方，放不下翻到上方；左右都夹在视口内
  let top = u.bottom + 16;
  if (top + ch > vh - 12) top = u.top - ch - 16;
  if (top < 12) top = Math.min(vh - ch - 12, 12);
  let left = u.left + u.width / 2 - cw / 2;
  left = Math.max(12, Math.min(left, vw - cw - 12));

  onb.card.style.left = Math.round(left) + "px";
  onb.card.style.top = Math.round(Math.max(12, top)) + "px";
}

function onbTick() {
  if (!onb) return;
  onbLayout();
  onb.raf = requestAnimationFrame(onbTick);
}

function onbGo(i) {
  onb.idx = Math.max(0, Math.min(ONB_STEPS.length - 1, i));
  onbRenderCard();

  // 把这一步滚进视野。取不到可见元素时（第 4 步）就不滚，
  // 免得毫无理由地跳到页面底部。
  const rects = onbVisibleRects(ONB_STEPS[onb.idx]);
  if (rects.length) {
    const u = onbUnion(rects);
    if (u.bottom < 80 || u.top > window.innerHeight - 80) {
      const first = document.querySelector(ONB_STEPS[onb.idx].sel[0]);
      if (first && first.scrollIntoView) {
        first.scrollIntoView({ block: "center", behavior: "smooth" });
      }
    }
  }
  onbLayout();
}

function onbStop(persist) {
  if (!onb) return;
  if (persist) {
    const never = onb.card.querySelector("#onb-never");
    const done = !never || never.checked;
    try {
      localStorage.setItem(ONB_KEY, done ? "done" : "later");
    } catch (e) { /* 隐私模式下写不进去，忽略即可 */ }
  }
  cancelAnimationFrame(onb.raf);
  document.removeEventListener("click", onbClick, true);
  window.removeEventListener("resize", onbLayout);
  window.removeEventListener("keydown", onbKey);
  if (onb.mask.parentNode) onb.mask.parentNode.removeChild(onb.mask);
  onb = null;
}

function onbNext() {
  if (onb.idx >= ONB_STEPS.length - 1) onbStop(true);
  else onbGo(onb.idx + 1);
}

function onbKey(e) {
  if (!onb) return;
  if (e.key === "Escape") onbStop(true);
  if (e.key === "ArrowRight") onbNext();
  if (e.key === "ArrowLeft" && onb.idx > 0) onbGo(onb.idx - 1);
}

// 点到「正在高亮的元素」就当作学会了，自动进入下一步。
// 走捕获阶段：元素自己的 click 照常执行（比如切标签页），互不干扰。
function onbClick(e) {
  if (!onb) return;
  if (e.target.closest && e.target.closest(".onb-card")) return;
  const step = ONB_STEPS[onb.idx];
  let hit = false;
  step.sel.forEach(function (s) {
    if (!hit && e.target.closest && e.target.closest(s)) hit = true;
  });
  if (hit) onbNext();
}

function onbStart(force) {
  if (onb) return;
  if (!force) {
    let seen = "";
    try { seen = localStorage.getItem(ONB_KEY) || ""; } catch (e) {}
    if (seen === "done") return;
  }
  // 已经有弹窗打开时不插一脚（未登录进工具页会先弹登录框）
  if (anyModalOpen()) return;

  const built = onbBuild();
  built.idx = 0;
  built.raf = 0;
  onb = built;

  onb.card.addEventListener("click", function (e) {
    const btn = e.target.closest ? e.target.closest("[data-act]") : null;
    if (!btn) return;
    const act = btn.getAttribute("data-act");
    if (act === "close") onbStop(true);
    else if (act === "next") onbNext();
    else if (act === "prev" && onb.idx > 0) onbGo(onb.idx - 1);
  });

  document.addEventListener("click", onbClick, true);
  window.addEventListener("resize", onbLayout);
  window.addEventListener("keydown", onbKey);

  onbGo(0);
  onb.raf = requestAnimationFrame(onbTick);
}

/* 引导由手册深链或页面上的帮助入口打开。 */
document.addEventListener("DOMContentLoaded", function () {
  let force = false;
  try {
    const qs = new URLSearchParams(location.search);
    if (qs.get("guide") === "1") {
      force = true;
      qs.delete("guide");
      const rest = qs.toString();
      if (history.replaceState) {
        history.replaceState({}, "", location.pathname + (rest ? "?" + rest : "") + location.hash);
      }
    }
  } catch (e) { /* 老浏览器没有 URLSearchParams */ }

  if (force) requestAnimationFrame(() => onbStart(true));

  const again = document.getElementById("foot-restart-guide");
  if (again) {
    again.addEventListener("click", function (e) {
      e.preventDefault();
      try { localStorage.removeItem(ONB_KEY); } catch (err) {}
      onbStart(true);
    });
  }
});
