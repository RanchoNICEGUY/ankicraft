"""
模板仓库：定义并管理多套高质量 Anki 卡片 CSS 样式。

设计原则（v2，模板与类型解耦）：
- 卡片「内容」由 type（qa/vocab/cloze）决定有哪些数据。
- 「模板」只负责视觉呈现，用户可整批统一选择。
- 模板声明自己需要的字段；当某张卡缺少该字段时，对应区块自动隐藏，
  不会出现空白残缺卡。

v3（2026-09-23）引入 anki-prettify（MIT）：
- 上游 https://github.com/pranavdeshai/anki-prettify，作者 @pranavdeshai。
- CSS 由 scripts/gen_prettify_themes.py 从上游原文生成到 app/prettify_themes.py，
  本文件只负责拼装 HTML 骨架与字段。
- MIT 要求保留版权声明：模板源码里带 HTML 注释，卡片底部另有可见脚注，
  两处都不可移除。
- 原有的三套自研模板保持不变，用户自行选择。
"""
from functools import lru_cache
from pathlib import Path
from typing import Dict, List

from app import prettify_themes

# 协议脚注（自研模板）
#
# 品牌名统一为 LC Learning（站点品牌是「Anki 小工坊 / LC」）。
# 曾经这里写 "Anki Smart Platform"，而站内预览写 "LC Learning"——
# 同一套模板在「预览」和「导出后」显示两个不同的署名，是明确的 bug。
_LICENSE_FOOTER = (
    '<div class="license-foot">Design: <a href="https://creativecommons.org/licenses/by/4.0/">CC-BY-4.0</a> | LC Learning</div>'
)

# 词典条目块。由 app/dictionary.py 的 render_entry_html 预渲染成 HTML 字符串，
# 通过 Dict 字段注入。用 {{#Dict}} 条件渲染——非词汇卡（QA/填空）该字段为空，
# 区块自动隐藏，不会出现空白框。
#
# 为什么三套模板都带它：用户是按「整批统一模板」选的，如果只在词汇模板里放，
# 那么「词汇卡 + 现代简约模板」这个组合就看不到词典块了，属于功能凭空消失。
_DICT_BLOCK = '{{#Dict}}<div class="dict-entry">{{Dict}}</div>{{/Dict}}'

# 通用基础样式（变量 + 暗黑模式 + 通用排版）
_BASE_CSS = """
/* ===== 基础变量 + 暗黑模式 ===== */
.card {
  --bg: #ffffff;
  --surface: #f7f8fa;
  --text: #1f2329;
  --muted: #8a919f;
  --border: #e5e7eb;
  --accent: #185fa5;
  --accent-soft: #e6f1fb;
  box-sizing: border-box;
  max-width: 560px;
  margin: 0 auto;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, "PingFang SC", "Segoe UI", "Noto Sans", sans-serif;
  font-size: 18px;
  line-height: 1.65;
  padding: 28px 30px;
  border-radius: 16px;
}

@media (prefers-color-scheme: dark) {
  .card {
    --bg: #1e2126;
    --surface: #2a2e35;
    --text: #e6e8eb;
    --muted: #9aa3af;
    --border: #3a3f47;
    --accent: #6cb2ff;
    --accent-soft: #25364a;
  }
}

.card .front-label {
  font-size: 13px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--muted);
  margin-bottom: 14px;
}
.card .back-label {
  font-size: 13px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--accent);
  margin-bottom: 10px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
}
.card hr {
  border: none;
  border-top: 1px solid var(--border);
  margin: 18px 0;
}
.card .license-foot {
  margin-top: 24px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--muted);
  text-align: center;
}

/* ============ 词典条目块（ECDICT） ============
   这份 CSS 与 static/style.css 里的 .dict-entry 是**同一套类名**。
   后端（app/dictionary.py 的 render_entry_html）只渲染一次 HTML，
   两边各自提供样式，避免「站内预览好看、导出到 Anki 变样」的漂移。
   改动这里时务必同步改 static/style.css 里对应的那段。 */
.card .dict-entry {
  margin-top: 20px;
  padding: 16px 18px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  font-size: 15px;
  line-height: 1.6;
}
.card .de-head { margin-bottom: 10px; }
.card .de-source {
  font-size: 10.5px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--muted);
}
.card .de-badges {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.card .de-star { color: #e0a92b; letter-spacing: 1px; font-size: 14px; }
.card .de-oxford {
  font-size: 11px;
  font-weight: 600;
  color: var(--accent);
  background: var(--accent-soft);
  border-radius: 999px;
  padding: 1px 9px;
}
.card .de-senses,
.card .de-defs {
  margin: 0;
  padding: 0;
  list-style: none;
  counter-reset: none;
}
.card .de-sense {
  display: flex;
  gap: 8px;
  padding: 5px 0;
  border-bottom: 1px dashed var(--border);
}
.card .de-sense:last-child { border-bottom: none; }
.card .de-pos {
  flex-shrink: 0;
  font-size: 11.5px;
  font-weight: 600;
  font-style: italic;
  color: var(--accent);
  /* 38px 而非 32px：规范化后会出现 adj./adv./prep. 这类 4~5 字符词性 */
  min-width: 38px;
  padding-top: 2px;
}
.card .de-zh { flex: 1; }
.card .de-section { margin-top: 14px; }
.card .de-section-label {
  font-size: 10.5px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--muted);
  margin-bottom: 7px;
}
.card .de-def {
  display: flex;
  gap: 7px;
  padding: 3px 0;
  font-size: 14px;
  color: var(--muted);
}
.card .de-pos-en { color: var(--muted); }
.card .de-forms {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.card .de-form {
  font-size: 12.5px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 3px 9px;
}
.card .de-form i {
  font-style: normal;
  color: var(--muted);
  margin-right: 5px;
  font-size: 11px;
}
.card .de-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 14px;
}
.card .de-tag {
  font-size: 11px;
  font-weight: 600;
  color: var(--accent);
  border: 1px solid var(--accent);
  border-radius: 999px;
  padding: 1px 9px;
  opacity: 0.85;
}
.card .de-freq {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--muted);
}
"""


# ============ 1. modern_qa 现代简约风 ============
MODERN_QA_CSS = _BASE_CSS + """
.card { box-shadow: 0 1px 3px rgba(0,0,0,0.06), 0 8px 24px rgba(0,0,0,0.05); }
.card .front-content { font-size: 20px; font-weight: 600; }
.card .back-content { font-size: 18px; color: var(--text); }
"""

MODERN_QA_QFMT = (
    '<div class="card">'
    '<div class="front-label">Question</div>'
    '<div class="front-content">{{Front}}</div>'
    "</div>"
)
MODERN_QA_AFMT = (
    '<div class="card">'
    '<div class="front-label">Question</div>'
    '<div class="front-content">{{Front}}</div>'
    '<hr>'
    '<div class="back-label">Answer</div>'
    '<div class="back-content">{{Back}}</div>'
    + _DICT_BLOCK +
    _LICENSE_FOOTER +
    "</div>"
)


# ============ 2. elegant_vocab 专业词汇风 ============
ELEGANT_VOCAB_CSS = _BASE_CSS + """
.card { box-shadow: 0 2px 6px rgba(0,0,0,0.05), 0 12px 32px rgba(0,0,0,0.06); }
.card .word { font-size: 34px; font-weight: 700; letter-spacing: 0.01em; }
.card .phonetic { color: var(--muted); font-size: 16px; font-style: italic; margin: 6px 0 14px; }
.card .pos-badge {
  display: inline-block;
  font-size: 12px;
  font-weight: 600;
  color: var(--accent);
  background: var(--accent-soft);
  border-radius: 999px;
  padding: 2px 12px;
  margin-bottom: 12px;
}
.card .definition { font-size: 18px; }
.card .root {
  font-size: 13px;
  line-height: 1.5;
  color: var(--accent);
  background: var(--accent-soft);
  border-radius: 8px;
  padding: 8px 12px;
  margin-top: 12px;
}
.card .example {
  font-style: italic;
  color: var(--muted);
  border-left: 3px solid var(--accent);
  padding-left: 14px;
  margin-top: 12px;
}
"""

# 词汇模板：音标/词性/例句是可选字段，用 {{#Phonetic}}...{{/Phonetic}} 条件渲染，缺则隐藏
ELEGANT_VOCAB_QFMT = (
    '<div class="card">'
    '<div class="front-label">Word</div>'
    '<div class="word">{{Front}}</div>'
    "</div>"
)
ELEGANT_VOCAB_AFMT = (
    '<div class="card">'
    '<div class="front-label">Word</div>'
    '<div class="word">{{Front}}</div>'
    '{{#Phonetic}}<div class="phonetic">{{Phonetic}}</div>{{/Phonetic}}'
    '{{#Pos}}<div class="pos-badge">{{Pos}}</div>{{/Pos}}'
    '<div class="definition">{{Back}}</div>'
    '{{#Root}}<div class="root">🧩 {{Root}}</div>{{/Root}}'
    '{{#Example}}<div class="example">{{Example}}</div>{{/Example}}'
    + _DICT_BLOCK +
    _LICENSE_FOOTER +
    "</div>"
)


# ============ 3. cloze_highlight 高亮填空风 ============
CLOZE_HIGHLIGHT_CSS = _BASE_CSS + """
.card { box-shadow: 0 1px 2px rgba(0,0,0,0.05), 0 6px 20px rgba(0,0,0,0.04); }
.card .cloze { font-size: 20px; line-height: 2.0; }
.cloze-deletion {
  font-weight: 700;
  color: var(--accent);
  border-bottom: 3px solid var(--accent);
  padding: 0 4px;
  border-radius: 4px;
  background: var(--accent-soft);
}
.card .hint-text { font-size: 14px; color: var(--muted); margin-top: 16px; }
"""

CLOZE_HIGHLIGHT_QFMT = (
    '<div class="card">'
    '<div class="front-label">Cloze</div>'
    '<div class="cloze">{{cloze:Text}}</div>'
    "</div>"
)
CLOZE_HIGHLIGHT_AFMT = (
    '<div class="card">'
    '<div class="front-label">Cloze</div>'
    '<div class="cloze">{{cloze:Text}}</div>'
    '{{#Back Extra}}<hr><div class="back-label">Answer</div>'
    '<div class="back-content">{{Back Extra}}</div>{{/Back Extra}}'
    + _DICT_BLOCK +
    _LICENSE_FOOTER +
    "</div>"
)


# ============ 4. code_craft 极简代码卡 (MIT) ============
CODE_CRAFT_CSS = _BASE_CSS + """
.card.card-code {
  max-width: 600px;
  background: var(--surface);
  border: 1px solid var(--border);
  box-shadow: 0 4px 20px rgba(0,0,0,0.08);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  padding: 0;
  overflow: hidden;
  border-radius: 14px;
}
.card.card-code .code-window-bar {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 10px 16px;
  background: var(--bg);
  border-bottom: 1px solid var(--border);
}
.card.card-code .win-dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
.card.card-code .dot-red { background: #ff5f56; }
.card.card-code .dot-yellow { background: #ffbd2e; }
.card.card-code .dot-green { background: #27c93f; }
.card.card-code .win-title {
  margin-left: auto;
  font-size: 11px;
  color: var(--muted);
  font-weight: 600;
  letter-spacing: 0.05em;
  font-family: -apple-system, "PingFang SC", sans-serif;
}
.card.card-code .front-content, .card.card-code .back-content {
  padding: 22px 24px;
  font-size: 16px;
  line-height: 1.65;
}
.card.card-code .front-content { font-weight: 600; color: var(--text); }
.card.card-code .code-divider { border-top: 1px dashed var(--border); margin: 0; }
.card.card-code .license-foot { margin: 16px 20px 14px; }
"""

CODE_CRAFT_QFMT = (
    '<div class="card card-code">'
    '<div class="code-window-bar">'
    '<span class="win-dot dot-red"></span><span class="win-dot dot-yellow"></span><span class="win-dot dot-green"></span>'
    '<span class="win-title">Code Craft</span>'
    '</div>'
    '<div class="front-content">{{Front}}</div>'
    '</div>'
)

CODE_CRAFT_AFMT = (
    '<div class="card card-code">'
    '<div class="code-window-bar">'
    '<span class="win-dot dot-red"></span><span class="win-dot dot-yellow"></span><span class="win-dot dot-green"></span>'
    '<span class="win-title">Code Craft</span>'
    '</div>'
    '<div class="front-content">{{Front}}</div>'
    '<div class="code-divider"></div>'
    '<div class="back-content">{{Back}}</div>'
    + _DICT_BLOCK +
    '<div class="license-foot">Design: MIT | LC Learning</div>'
    '</div>'
)

# ============ 5. med_foldout 医考·层级折叠卡 (CC-BY-4.0) ============
MED_FOLDOUT_CSS = _BASE_CSS + """
.card.card-med {
  border-top: 5px solid #0891b2;
  box-shadow: 0 4px 20px rgba(8, 145, 178, 0.08);
}
.card.card-med .med-badge {
  display: inline-block;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: #0891b2;
  background: #ecfeff;
  padding: 3px 10px;
  border-radius: 999px;
  margin-bottom: 12px;
}
@media (prefers-color-scheme: dark) {
  .card.card-med .med-badge { background: #164e63; color: #67e8f9; }
}
.card.card-med .front-content { font-size: 19px; font-weight: 700; line-height: 1.6; }
.card.card-med .back-content { font-size: 17px; line-height: 1.7; }
"""

MED_FOLDOUT_QFMT = (
    '<div class="card card-med">'
    '<div class="med-badge">MED FOCUS</div>'
    '<div class="front-content">{{Front}}</div>'
    '</div>'
)

MED_FOLDOUT_AFMT = (
    '<div class="card card-med">'
    '<div class="med-badge">MED FOCUS</div>'
    '<div class="front-content">{{Front}}</div>'
    '<hr>'
    '<div class="back-label" style="color:#0891b2">Clinical Analysis · 诊断解析</div>'
    '<div class="back-content">{{Back}}</div>'
    + _DICT_BLOCK +
    _LICENSE_FOOTER +
    '</div>'
)

# ============ 6. cornell_divided 考研·康奈尔双栏卡 (MIT) ============
CORNELL_DIVIDED_CSS = _BASE_CSS + """
.card.card-cornell {
  border: 1px solid var(--border);
  box-shadow: 0 4px 20px rgba(0,0,0,0.06);
}
.card.card-cornell .cornell-header { margin-bottom: 14px; }
.card.card-cornell .cornell-tag {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: #854d0e;
  background: #fef9c3;
  padding: 3px 9px;
  border-radius: 6px;
}
@media (prefers-color-scheme: dark) {
  .card.card-cornell .cornell-tag { background: #713f12; color: #fef08a; }
}
.card.card-cornell .front-content { font-size: 19px; font-weight: 700; }
.card.card-cornell .cornell-divider { border-top: 2px solid var(--border); margin: 18px 0; }
.card.card-cornell .back-content { font-size: 17px; }
"""

CORNELL_DIVIDED_QFMT = (
    '<div class="card card-cornell">'
    '<div class="cornell-header"><span class="cornell-tag">CORNELL NOTES</span></div>'
    '<div class="front-content">{{Front}}</div>'
    '</div>'
)

CORNELL_DIVIDED_AFMT = (
    '<div class="card card-cornell">'
    '<div class="cornell-header"><span class="cornell-tag">CORNELL NOTES</span></div>'
    '<div class="front-content">{{Front}}</div>'
    '<div class="cornell-divider"></div>'
    '<div class="back-label" style="color:#854d0e">Key Breakdown · 要点展开</div>'
    '<div class="back-content">{{Back}}</div>'
    + _DICT_BLOCK +
    '<div class="license-foot">Design: MIT | LC Learning</div>'
    '</div>'
)

# ============ 7. marker_highlight 手绘荧光卡 (MIT) ============
MARKER_HIGHLIGHT_CSS = _BASE_CSS + """
.card.card-marker {
  background: #faf8f5;
  border: 1px solid #ebd9c8;
  box-shadow: 0 4px 18px rgba(180, 140, 100, 0.08);
}
@media (prefers-color-scheme: dark) {
  .card.card-marker { background: #232220; border-color: #423e38; }
}
.card.card-marker .marker-tape {
  width: 44px;
  height: 10px;
  background: rgba(251, 191, 36, 0.4);
  border-radius: 2px;
  margin-bottom: 14px;
}
.card.card-marker .front-content { font-size: 19px; font-weight: 700; }
.card.card-marker hr.paper-line { border: none; border-top: 1.5px dashed #ebd9c8; margin: 18px 0; }
@media (prefers-color-scheme: dark) {
  .card.card-marker hr.paper-line { border-top-color: #423e38; }
}
.card.card-marker .back-content { font-size: 17px; }
"""

MARKER_HIGHLIGHT_QFMT = (
    '<div class="card card-marker">'
    '<div class="marker-tape"></div>'
    '<div class="front-label">Prompt</div>'
    '<div class="front-content">{{Front}}</div>'
    '</div>'
)

MARKER_HIGHLIGHT_AFMT = (
    '<div class="card card-marker">'
    '<div class="marker-tape"></div>'
    '<div class="front-label">Prompt</div>'
    '<div class="front-content">{{Front}}</div>'
    '<hr class="paper-line">'
    '<div class="back-label" style="color:#d97706">Review · 考点复习</div>'
    '<div class="back-content">{{Back}}</div>'
    + _DICT_BLOCK +
    '<div class="license-foot">Design: MIT | LC Learning</div>'
    '</div>'
)


# ============ 8~11. anki-prettify（MIT）系列 ============
#
# 上游 https://github.com/pranavdeshai/anki-prettify · 作者 @pranavdeshai · MIT。
#
# HTML 和 CSS 适配了本项目的词典字段、中文字体回退和本地资源策略。
#
# 上游模板的标记，原位编辑和可点击标签的可用性取决于客户端及插件：
#   {{Deck}}            当前牌组名（上游用它做「面包屑」导航）
#   {{Tags}}            笔记标签（上游把它渲染成可点击的 chip）
#   {{edit:...}}        桌面端原地编辑
#   {{clickable:Tags}}  标签可点击
#
# MIT 合规：版权声明同时出现在两处——模板源码顶部的 HTML 注释（不影响渲染），
# 以及卡片底部的可见脚注。两处都不可移除。

# 把许可全文写入模型，离线导入和分享卡组时仍能查阅。
_MIT_TERMS = """Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE."""
_PRETTIFY_NOTICE = (
    "<!--\n"
    "Template: Prettify — https://github.com/pranavdeshai/anki-prettify\n"
    "CSS adapted for Chinese font fallback and dictionary fields. Fonts not bundled.\n"
    "MIT License\n\nCopyright (c) 2022 Deshai Pranav (@pranavdeshai)\n\n"
    + _MIT_TERMS + "\n-->"
)

_PRETTIFY_FOOTER = (
    '<div class="license-foot">Template: '
    '<a href="https://github.com/pranavdeshai/anki-prettify">Prettify</a> '
    'by @pranavdeshai · MIT License</div>'
)

# 上游脚本做了两件事：层级标签只显示最后一级、牌组名渲染成面包屑。
#
# 相对上游修正了几个前端缺陷（上游把 html 当隐式全局变量，
# 且在没有 .prettify-tags 时会 null 解引用）：
#   · 全部声明为局部变量，不再污染全局；
#   · 用 IIFE 包裹，避免同页多卡时函数名冲突；
#   · 元素不存在时直接返回，不抛异常。
_PRETTIFY_SCRIPTS = """
<script>
(function () {
  var box = document.querySelector(".prettify-tags");
  if (!box) return;
  var kids = box.querySelectorAll(":scope > *");
  if (kids.length > 0) {
    Array.prototype.forEach.call(kids, function (el) {
      el.classList.add("prettify-tag");
      var parts = el.innerHTML.split("::").filter(Boolean);
      el.innerHTML = parts[parts.length - 1].trim();
    });
  } else {
    var names = box.innerHTML.split(" ").filter(Boolean);
    box.innerHTML = names.map(function (t) {
      var parts = t.split("::").filter(Boolean);
      return "<span class='prettify-tag'>" + parts[parts.length - 1] + "</span>";
    }).join("");
  }
})();
</script>

<script>
(function () {
  var el = document.querySelector(".prettify-deck");
  if (!el) return;
  var parts = el.innerHTML.split("::").filter(Boolean);
  el.innerHTML = parts.map(function (p) {
    return "<span class='prettify-subdeck'>" + p + "</span>";
  }).join("&nbsp;/&nbsp;");
})();
</script>
"""

# 词典条目块。与自研模板共用同一个预渲染 HTML（app/dictionary.py），
# 但外面套 prettify 自己的栅格类，让左右边距与其它字段对齐。
_PRETTIFY_DICT_BLOCK = '{{#Dict}}<div class="pf-dict-slot">{{Dict}}</div>{{/Dict}}'


def _prettify_head() -> str:
    return _PRETTIFY_NOTICE + '\n<div class="prettify-flashcard">\n  <div class="prettify-deck">{{Deck}}</div>\n'


def _prettify_tail(footer: str = _PRETTIFY_FOOTER) -> str:
    return (
        '  {{#Tags}}\n  <div class="prettify-tags">{{clickable:Tags}}</div>\n  {{/Tags}}\n'
        + "  " + footer + "\n"
        "</div>\n"
        + _PRETTIFY_SCRIPTS
    )


# ---- 标准型（QA / 词汇）：Front + Back ----
# genanki 通过正面模板判断是否建卡。它无法识别 edit:Front 过滤器，
# 会将可选的 Dict 也算成必填，导致有笔记却无卡片。正面使用原生字段，
# 背面仍保留两字段的原位编辑能力，字段名、顺序和模型 ID 均不变。
PRETTIFY_STD_QFMT = (
    _prettify_head()
    + '  <div class="prettify-field prettify-field--front">{{Front}}</div>\n'
    + _prettify_tail()
)
PRETTIFY_STD_AFMT = (
    _prettify_head()
    + '  <div class="prettify-field prettify-field--front">{{edit:Front}}</div>\n'
      '  <hr class="prettify-divider prettify-divider--answer" id="answer" />\n'
      '  <div class="prettify-field prettify-field--back">{{edit:Back}}</div>\n'
    + "  " + _PRETTIFY_DICT_BLOCK + "\n"
    + _prettify_tail()
)

# ---- 填空型：Text + Back Extra ----
PRETTIFY_CLOZE_QFMT = (
    _prettify_head()
    + '  <div class="prettify-field prettify-field--front">{{edit:cloze:Text}}</div>\n'
    + _prettify_tail()
)
PRETTIFY_CLOZE_AFMT = (
    _prettify_head()
    + '  <div class="prettify-field prettify-field--front">{{edit:cloze:Text}}</div>\n'
      '  <hr class="prettify-divider prettify-divider--answer" id="answer" />\n'
      '  {{#Back Extra}}\n'
      '  <div class="prettify-field prettify-field--back">{{Back Extra}}</div>\n'
      '  {{/Back Extra}}\n'
    + "  " + _PRETTIFY_DICT_BLOCK + "\n"
    + _prettify_tail()
)


# ============ 8~11. 互动题型（自研，平台护城河） ============
#
# 为什么这四套是护城河：市面上「AI 帮你生成 Anki 卡」的产品，交付物都是
# **静态**的问答卡——AI 单独就能做到。而「卡片本身可以点、可以拖、可以填」
# 需要把一套运行时 JS 连同数据格式一起设计好，再塞进 Anki 的模板机制里，
# 这是纯 prompt 做不到的工程量。
#
# Anki 的卡片模板是允许带 <script> 的，所以只要**完全自包含**（不引任何
# 外部 JS/CSS），交互就能在桌面端 / AnkiDroid / AnkiMobile 上离线跑。
#
# 三条必须遵守的约束：
#   1. 运行时（static/ix.js、static/ix.css）在构建模板时被**逐字内联**，
#      绝不能改成外链——卡组要能离线用，也没有服务器可以依赖。
#   2. 运行时只用 ES5。老 AnkiDroid 的 WebView 可能不支持箭头函数。
#      这条约束写在 static/ix.js 头部，改那个文件前请重读。
#   3. 正反面各自要重挂一次运行时。Anki 展示答案时是**把整页 HTML 换成
#      afmt**，不是 CSS 切换类名——正面那份 JS 的上下文已随页面销毁，
#      指望它给背面打判定结果是不可能的。背面因此带上 data-ix-mode="answer"，
#      由运行时自己重建「已解答」状态。
#
# 数据格式（各字段的书写约定，生成端 app/card_generator.py 按同样的约定输出）：
#   Options  每行一个选项，正确项行首标 *（也认 ✓ / √ / +）
#   Front    填空题的句子，挖空写成 [[答案]]，同义答案用 [[答案1|答案2]]
#   Items    排序题条目，每行一项，**按正确顺序**书写（复习时自动打乱）
#   Pairs    配对题，每行一组，左右用 :: 分隔
#   Back     解析/说明，四套都复用同一个字段


@lru_cache(maxsize=None)
def _static_asset(name: str) -> str:
    """读取站内静态资源原文（static/ 是唯一来源）。"""
    path = Path(__file__).resolve().parent.parent / "static" / name
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        # 刻意不做兜底：读不到就必须在上线前炸掉。
        # 「静默降级成空字符串」会让导出的 .apkg 里带一份没有交互的模板，
        # 用户下载后才发现点不动——那比启动失败难查得多。
        raise RuntimeError(
            f"互动题型缺少运行时资源 {path}（{e}）。"
            f"它必须随镜像一起部署，不能只存在于本地。"
        ) from e


_IX_CSS = _static_asset("ix.css")
_IX_JS = _static_asset("ix.js")

# 互动题型共用的 CSS：基础排版（含 .dict-entry 词典样式）+ 交互运行时样式
_IX_CSS_ALL = _BASE_CSS + "\n" + _IX_CSS

# 背面固定的「解析」区块。与其它模板的取舍一致：Back 为空时整块隐藏，
# 而不是留一个孤零零的「解析」标签下面空着。
_IX_ANSWER_BLOCK = (
    "{{#Back}}\n"
    "<hr>\n"
    '<div class="back-label">解析</div>\n'
    '<div class="back-content">{{Back}}</div>\n'
    "{{/Back}}\n"
    + _DICT_BLOCK
)


def _ix_template(kind: str, kicker: str, mode: str,
                 q_html: str, src_html: str) -> str:
    """拼一套互动题型的正面/背面 HTML。

    kind   —— choice | typein | order | match，运行时就靠它选交互实现
    mode   —— ask（正面，可作答）| answer（背面，直接给判定结果）
    q_html —— 题干区块（填空题的题干就是句子本身，所以传空串）
    src_html —— 承载结构化数据的容器（.ix-src / .ix-sent）
    """
    out = [
        '<div class="card">',
        '  <div class="ix-root ix-%s" data-ix="%s" data-ix-mode="%s">' % (kind, kind, mode),
        '    <div class="ix-kicker">%s</div>' % kicker,
    ]
    if q_html:
        out.append('    <div class="ix-q">' + q_html + "</div>")
    out.append("    " + src_html)
    if mode == "ask":
        out.append('    <div class="ix-bar">')
        out.append('      <button type="button" class="ix-btn ix-btn--primary" '
                   'data-ix-act="check">检查答案</button>')
        out.append('      <button type="button" class="ix-btn" '
                   'data-ix-act="reset">重做</button>')
        out.append("    </div>")
    # role=status 让屏幕阅读器也能播报判定结果（Anki 里用得上的人不少）
    out.append('    <div class="ix-verdict" role="status" hidden></div>')
    out.append('    <div class="ix-hint"></div>')
    out.append("  </div>")
    if mode == "answer":
        out.append(_IX_ANSWER_BLOCK)
    out.append("  " + _LICENSE_FOOTER)
    out.append("</div>")
    out.append("<script>")
    out.append(_IX_JS)
    out.append("</script>")
    return "\n".join(out) + "\n"


# 每套题型：题干字段 / 数据字段 / 题眉文案
_IX_SPECS = {
    "choice": {
        "kicker": "MULTIPLE CHOICE · 选择题",
        "q_html": "{{Front}}",
        "src_html": '<div class="ix-src">{{Options}}</div>',
        "fields": ["Front", "Options", "Back", "Dict"],
        "name": "互动·选择题",
    },
    "typein": {
        "kicker": "FILL IN · 打字填空",
        "q_html": "",
        "src_html": '<div class="ix-sent">{{Front}}</div>',
        "fields": ["Front", "Back", "Dict"],
        "name": "互动·填空题",
    },
    "order": {
        "kicker": "ORDER · 排序题",
        "q_html": "{{Front}}",
        "src_html": '<div class="ix-src">{{Items}}</div>',
        "fields": ["Front", "Items", "Back", "Dict"],
        "name": "互动·排序题",
    },
    "match": {
        "kicker": "MATCH · 配对题",
        "q_html": "{{Front}}",
        "src_html": '<div class="ix-src">{{Pairs}}</div>',
        "fields": ["Front", "Pairs", "Back", "Dict"],
        "name": "互动·配对题",
    },
}

# 题型 → 模板 ID（生成端与前端共用同一份映射，避免两边各写一套）
IX_TEMPLATE_BY_TYPE = {k: "interactive_" + k for k in _IX_SPECS}


# ============ 模板注册表 ============
# 每个模板声明：字段列表（决定 note 的字段结构）+ 正反面 HTML + CSS
#
# `cloze: True` 表示该模板必须用 Anki 的填空模型（model_type=1），
# 否则 {{cloze:...}} 不会被解析成挖空。
# 之前这件事是硬编码 `template_id == "cloze_highlight"` 判断的，
# 加 prettify 填空模板时必然漏改，所以改成模板自带声明。
TEMPLATES: Dict[str, dict] = {
    "modern_qa": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": "现代简约",
        "fields": ["Front", "Back", "Dict"],
        "css": MODERN_QA_CSS,
        "qf": MODERN_QA_QFMT,
        "af": MODERN_QA_AFMT,
    },
    "elegant_vocab": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": "学术雅致",
        "fields": ["Front", "Phonetic", "Pos", "Back", "Root", "Example", "Dict"],
        "css": ELEGANT_VOCAB_CSS,
        "qf": ELEGANT_VOCAB_QFMT,
        "af": ELEGANT_VOCAB_AFMT,
    },
    "cloze_highlight": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": "荧光高亮",
        "fields": ["Text", "Back Extra", "Dict"],
        "css": CLOZE_HIGHLIGHT_CSS,
        "qf": CLOZE_HIGHLIGHT_QFMT,
        "af": CLOZE_HIGHLIGHT_AFMT,
        "cloze": True,
    },
    # ---- 专业学科与高阶卡片（自研 / MIT / CC-BY）----
    "code_craft": {
        "name": "极简代码",
        "fields": ["Front", "Back", "Dict"],
        "css": CODE_CRAFT_CSS,
        "qf": CODE_CRAFT_QFMT,
        "af": CODE_CRAFT_AFMT,
        "license": "MIT | LC Learning",
    },
    "med_foldout": {
        "name": "医考折叠",
        "fields": ["Front", "Back", "Dict"],
        "css": MED_FOLDOUT_CSS,
        "qf": MED_FOLDOUT_QFMT,
        "af": MED_FOLDOUT_AFMT,
        "license": "CC-BY-4.0 | LC Learning",
    },
    "cornell_divided": {
        "name": "康奈尔双栏",
        "fields": ["Front", "Back", "Dict"],
        "css": CORNELL_DIVIDED_CSS,
        "qf": CORNELL_DIVIDED_QFMT,
        "af": CORNELL_DIVIDED_AFMT,
        "license": "MIT | LC Learning",
    },
    "marker_highlight": {
        "name": "纸质荧光",
        "fields": ["Front", "Back", "Dict"],
        "css": MARKER_HIGHLIGHT_CSS,
        "qf": MARKER_HIGHLIGHT_QFMT,
        "af": MARKER_HIGHLIGHT_AFMT,
        "license": "MIT | LC Learning",
    },
    # ---- anki-prettify（MIT）----
    "prettify_minimal": {
        "name": "Prettify 极简",
        "fields": ["Front", "Back", "Dict"],
        "css": prettify_themes.PRETTIFY_MINIMAL,
        "qf": PRETTIFY_STD_QFMT,
        "af": PRETTIFY_STD_AFMT,
        "license": "MIT · Prettify by @pranavdeshai",
    },
    "prettify_nord": {
        "name": "Prettify 北欧",
        "fields": ["Front", "Back", "Dict"],
        "css": prettify_themes.PRETTIFY_NORD,
        "qf": PRETTIFY_STD_QFMT,
        "af": PRETTIFY_STD_AFMT,
        "license": "MIT · Prettify by @pranavdeshai",
    },
    "prettify_dracula": {
        "name": "Prettify 暗夜",
        "fields": ["Front", "Back", "Dict"],
        "css": prettify_themes.PRETTIFY_DRACULA,
        "qf": PRETTIFY_STD_QFMT,
        "af": PRETTIFY_STD_AFMT,
        "license": "MIT · Prettify by @pranavdeshai",
    },
    "prettify_cloze": {
        "name": "Prettify 填空",
        "fields": ["Text", "Back Extra", "Dict"],
        "css": prettify_themes.PRETTIFY_MINIMAL,
        "qf": PRETTIFY_CLOZE_QFMT,
        "af": PRETTIFY_CLOZE_AFMT,
        "cloze": True,
        "license": "MIT · Prettify by @pranavdeshai",
    },
    # ---- 互动题型（自研）----
    # `interactive` 字段声明它对应哪种交互实现（前端与生成端都读它）。
    # 不再写 `template_id == "interactive_choice"` 这种硬编码判断——
    # 上一轮加 prettify 填空时，硬编码的 is_cloze 就是这么漏改的。
    "interactive_choice": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": _IX_SPECS["choice"]["name"],
        "fields": _IX_SPECS["choice"]["fields"],
        "css": _IX_CSS_ALL,
        "qf": _ix_template("choice", _IX_SPECS["choice"]["kicker"], "ask",
                           _IX_SPECS["choice"]["q_html"],
                           _IX_SPECS["choice"]["src_html"]),
        "af": _ix_template("choice", _IX_SPECS["choice"]["kicker"], "answer",
                           _IX_SPECS["choice"]["q_html"],
                           _IX_SPECS["choice"]["src_html"]),
        "interactive": "choice",
    },
    "interactive_typein": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": _IX_SPECS["typein"]["name"],
        "fields": _IX_SPECS["typein"]["fields"],
        "css": _IX_CSS_ALL,
        "qf": _ix_template("typein", _IX_SPECS["typein"]["kicker"], "ask",
                           _IX_SPECS["typein"]["q_html"],
                           _IX_SPECS["typein"]["src_html"]),
        "af": _ix_template("typein", _IX_SPECS["typein"]["kicker"], "answer",
                           _IX_SPECS["typein"]["q_html"],
                           _IX_SPECS["typein"]["src_html"]),
        "interactive": "typein",
    },
    "interactive_order": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": _IX_SPECS["order"]["name"],
        "fields": _IX_SPECS["order"]["fields"],
        "css": _IX_CSS_ALL,
        "qf": _ix_template("order", _IX_SPECS["order"]["kicker"], "ask",
                           _IX_SPECS["order"]["q_html"],
                           _IX_SPECS["order"]["src_html"]),
        "af": _ix_template("order", _IX_SPECS["order"]["kicker"], "answer",
                           _IX_SPECS["order"]["q_html"],
                           _IX_SPECS["order"]["src_html"]),
        "interactive": "order",
    },
    "interactive_match": {
        "license": "CC-BY-4.0 | LC Learning",
        "name": _IX_SPECS["match"]["name"],
        "fields": _IX_SPECS["match"]["fields"],
        "css": _IX_CSS_ALL,
        "qf": _ix_template("match", _IX_SPECS["match"]["kicker"], "ask",
                           _IX_SPECS["match"]["q_html"],
                           _IX_SPECS["match"]["src_html"]),
        "af": _ix_template("match", _IX_SPECS["match"]["kicker"], "answer",
                           _IX_SPECS["match"]["q_html"],
                           _IX_SPECS["match"]["src_html"]),
        "interactive": "match",
    },
}

# 随模型保留 MIT 授权正文，卡片内容的权利仍属于各自权利人。
for _tpl in TEMPLATES.values():
    if _tpl.get("license") == "MIT | LC Learning":
        _tpl["af"] += "\n<!--\nMIT License\n\nCopyright (c) LC Learning\n\n" + _MIT_TERMS + "\n-->"

DEFAULT_TEMPLATE = "modern_qa"

# 所有互动模板共用一份 CSS：`_ix_template` 里已经把运行时 JS 内联进
# qfmt/afmt，CSS 则由 Anki 的模型统一持有（只存一份，不随卡数膨胀）。
# 注意：**不能**为了省体积让四个互动模板共用同一个 model id ——
# 它们的字段结构不同（Options/Items/Pairs），共用会让 Anki 认为
# 「同名记事类型结构被改」并弹提示。


def is_interactive_template(template_id: str) -> bool:
    """该模板是不是互动题型（带运行时 JS、需要走结构化字段）。"""
    return bool(get_template(template_id).get("interactive"))


def interactive_type(template_id: str) -> str:
    """互动模板对应的交互实现名（choice/typein/order/match）；非互动返回空串。"""
    return str(get_template(template_id).get("interactive") or "")



def is_cloze_template(template_id: str) -> bool:
    """该模板是否必须用 Anki 填空模型（model_type=1）。"""
    return bool(get_template(template_id).get("cloze"))


def get_template(template_id: str) -> dict:
    """按 ID 取模板，无效则回退默认。"""
    return TEMPLATES.get(template_id, TEMPLATES[DEFAULT_TEMPLATE])


def list_templates() -> List[dict]:
    """返回模板列表（供前端展示封面/名称）。"""
    return [{"id": k, "name": v["name"], "cloze": bool(v.get("cloze")),
             "interactive": v.get("interactive", ""),
             "license": v.get("license", "")}
            for k, v in TEMPLATES.items()]
