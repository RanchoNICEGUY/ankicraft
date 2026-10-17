/**
 * Anki小工坊 · sparkle 创意动效层（非侵入式）
 * --------------------------------------------------------------------------
 * 职责：只做「氛围增强」，绝不接管任何业务逻辑。
 *   · reveal-on-scroll：IntersectionObserver 给 .sparkle-reveal 打 .is-revealed
 *   · 光标跟随光斑：桌面 hover 设备上让 .sparkle-cursor-dot 漂移
 *   · 磁性按钮：可选，把 .sparkle-magnetic 按钮向光标轻微吸附
 *
 * 安全原则：
 *   · 所有查找都用「找不到就跳过」，绝不因 DOM 缺失抛错。
 *   · 不依赖 app.js 的任何内部变量，不覆盖其事件绑定。
 *   · 脚本体放在 DOMContentLoaded 后执行，避免抢跑。
 * ========================================================================== */
(function () {
  "use strict";

  // 系统开启「减少动态」时，整层退出，不做任何事。
  var reduceMotion = window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduceMotion) {
    document.documentElement.classList.add("sparkle-ready");
    return;
  }

  // 标记就绪，激活 CSS 的「初始隐藏 → reveal」逻辑（见 sparkle.css）。
  document.documentElement.classList.add("sparkle-ready");

  function onReady() {
    initReveal();
    initCursor();
    initMagnetic();
  }

  /* ---------- reveal-on-scroll ---------- */
  function initReveal() {
    var els = document.querySelectorAll(".sparkle-reveal");
    if (!els.length) return;

    // 已经处于视口内、或没有 IntersectionObserver 时，直接全部显示（兜底）。
    if (!("IntersectionObserver" in window)) {
      els.forEach(function (el) { el.classList.add("is-revealed"); });
      return;
    }

    var io = new IntersectionObserver(function (entries, obs) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-revealed");
          obs.unobserve(entry.target);
        }
      });
    }, { threshold: 0.12, rootMargin: "0px 0px -6% 0px" });

    els.forEach(function (el) { io.observe(el); });
  }

  /* ---------- 光标跟随光斑 ---------- */
  function initCursor() {
    // 仅桌面精细指针设备启用，触屏不显示。
    var finePointer = window.matchMedia &&
      window.matchMedia("(hover: hover) and (pointer: fine)").matches;
    if (!finePointer) return;

    var dot = document.querySelector(".sparkle-cursor-dot");
    if (!dot) return;

    var raf = null;
    var mx = window.innerWidth / 2;
    var my = window.innerHeight / 3;
    var cx = mx, cy = my;

    function onMove(e) {
      mx = e.clientX;
      my = e.clientY;
      if (!raf) raf = requestAnimationFrame(step);
    }
    function step() {
      raf = null;
      cx += (mx - cx) * 0.12;
      cy += (my - cy) * 0.12;
      dot.style.transform = "translate3d(" + cx + "px, " + cy + "px, 0)";
      dot.style.opacity = "1";
    }

    window.addEventListener("pointermove", onMove, { passive: true });
    // 光标离开窗口时淡出
    document.documentElement.addEventListener("mouseleave", function () {
      if (dot) dot.style.opacity = "0";
    });
  }

  /* ---------- 磁性按钮（可选） ---------- */
  function initMagnetic() {
    var finePointer = window.matchMedia &&
      window.matchMedia("(hover: hover) and (pointer: fine)").matches;
    if (!finePointer) return;

    var btns = document.querySelectorAll(".sparkle-magnetic");
    if (!btns.length) return;

    btns.forEach(function (btn) {
      btn.addEventListener("pointermove", function (e) {
        var r = btn.getBoundingClientRect();
        var dx = e.clientX - (r.left + r.width / 2);
        var dy = e.clientY - (r.top + r.height / 2);
        btn.style.transform =
          "translate(" + (dx * 0.18) + "px, " + (dy * 0.18) + "px)";
      });
      btn.addEventListener("pointerleave", function () {
        btn.style.transform = "";
      });
    });
  }

  // 兜底：若脚本执行时 DOM 仍在 loading，等 DOMContentLoaded；
  // 但「DOMContentLoaded 已经触发过、此刻 readyState 却仍是 loading」的
  // 极端情况（某些测试环境/时序）会永远等不到回调，故同时监听两种时机。
  if (document.readyState === "loading") {
    var started = false;
    var kick = function () {
      if (started) return;
      started = true;
      onReady();
    };
    document.addEventListener("DOMContentLoaded", kick);
    // 保险：若 1 秒内仍未触发（异常时序），强制启动，避免 reveal 卡住。
    setTimeout(kick, 1000);
  } else {
    onReady();
  }
})();
