# -*- coding: utf-8 -*-
"""anki-prettify 主题 CSS（自动生成，请勿手改）。

上游：https://github.com/pranavdeshai/anki-prettify
授权：MIT License · Copyright (c) 2022 Deshai Pranav (@pranavdeshai)

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in
    all copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
    THE SOFTWARE.

本文件由 `scripts/gen_prettify_themes.py` 生成，包含三套主题的 CSS 原文，
外加两处**有意**改动（MIT 允许）：

  1. 删除全部 `@font-face` 块。它们引用 `_Inter-Regular.woff2` 之类的媒体文件，
     我们不随卡组分发字体，留着只会让 Anki 反复尝试加载不存在的媒体。
     字体回退仍由 `--font-family` 里的 `"Inter"` 等系统字体名承担。
  2. 在 `--font-family` 末尾补中文字体回退（PingFang / 雅黑 / 思源），
     否则中文会掉到 Arial 再由系统兜底，字形不可控。

每套主题都额外追加了一段「平台适配」CSS：把本平台自己的设计令牌
（--bg / --surface / --text / --muted / --border / --accent / --accent-soft）
映射到 prettify 的令牌上，让词典条目块（.dict-entry / .de-*，由
app/dictionary.py 预渲染）能直接复用，无需复制一套样式。
"""

# ---- Prettify Minimal（上游 minimal.css，7594 → 10118 字节）----
PRETTIFY_MINIMAL = """/* Prettify by @pranavdeshai: Minimal

Version: 0.1.3
Readme: https://github.com/pranavdeshai/anki-prettify
Links:
- Reddit: https://www.reddit.com/user/Various_Breadfruit48
- GitHub: https://github.com/pranavdeshai
- Buy Me a Coffee: https://www.buymeacoffee.com/pranavdeshai
- Ko-fi: https://ko-fi.com/pranavdeshai

/* -------------------------------------------------- PREFERENCES */
:root {
  --card-max-width: 40em;
  --card-text-align: left;
  --font-size-regular: 16px;
  --font-size-small: 14px;
  --font-family: "Inter", -apple-system, sytem-ui, BlinkMacSystemFont, Segoe UI,
    Roboto, Helvetica, Arial, sans-serif, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", "Source Han Sans SC";
  --img-width: 50%;
  --img-brightness: 0.75;
  --img-filter: none;
}

/* -------------------------------------------------- COLORS */
.card {
  /* Light theme */
  background-color: #cfd6d8;
  --text-fg: #333333e6;
  --text-fg-faint: #333333cc;
  --text-bg-selected: #3333331a;
  --card-bg: #ffffff;
  --card-border: #f7f7f7;
  --card-box-shadow: #3c42570f;
  --divider: #3333331a;
  --tag-fg: #333333cc;
  --tag-bg: #3333330f;
  --tag-fg-active: #333333;
  --tag-bg-active: #3333331a;
  --tag-border: transparent;
  --cloze-fg: #348ccb;
  --cloze-bg: transparent;
  --link-fg: #2a70a2;
  --link-bg: transparent;
  --link-fg-active: #2f7eb6;
  --link-bg-active: transparent;
  --bold-fg: var(--text-fg);
  --italic-fg: var(--text-fg);
  --bold-italic-fg: var(--text-fg);
  --underline-fg: var(--text-fg);
}

.card.night_mode {
  /* Dark theme */
  background-color: #242426;
  --text-fg: #ffffffe6;
  --text-fg-faint: #ffffffb3;
  --text-bg-selected: #ffffff1f;
  --card-bg: #2e2f31;
  --card-border: #ffffff0a;
  --card-box-shadow: #0000001f;
  --divider: #ffffff1f;
  --tag-fg: #ffffffb3;
  --tag-bg: #ffffff14;
  --tag-fg-active: #ffffff;
  --tag-bg-active: #ffffff1f;
  --tag-border: transparent;
  --cloze-fg: #99ebff;
  --cloze-bg: transparent;
  --link-fg: #5da3d5;
  --link-bg: transparent;
  --link-fg-active: #71afda;
  --link-bg-active: transparent;
  --bold-fg: var(--text-fg);
  --italic-fg: var(--text-fg);
  --bold-italic-fg: var(--text-fg);
  --underline-fg: var(--text-fg);
}

/* -------------------------------------------------- BACKGROUND */
.card {
  cursor: default;
  padding: 0.5em 0;
}
html:not(.mobile) .card {
  padding: 0.5em;
}
.card::-webkit-scrollbar {
  display: none;
}

/* -------------------------------------------------- FLASHCARD */
.prettify-flashcard {
  background-color: var(--card-bg);
  border-radius: 0.25em;
  border: 1px solid var(--card-border);
  box-shadow: var(--card-box-shadow) 0px 7px 14px 0px, var(--card-box-shadow) 0px 3px 6px 0px;
  color: var(--text-fg);
  font-family: var(--font-family);
  font-size: var(--font-size-regular);
  line-height: 1.5;
  margin: 0 auto;
  max-width: var(--card-max-width);
  text-align: var(--card-text-align);
  word-wrap: break-word;
}
.prettify-flashcard ::selection {
  background-color: var(--text-bg-selected);
}

/* -------------------------------------------------- FIELDS */
.prettify-field {
  margin: 2em;
}
.mobile .prettify-field {
  margin: 1em;
}

.prettify-field--back {
  color: var(--text-fg-faint);
  font-size: var(--font-size-small);
}

/* -------------------------------------------------- CLOZE */
.cloze {
  background-color: var(--cloze-bg);
  color: var(--cloze-fg);
}

/* -------------------------------------------------- DECK */
.prettify-deck {
  margin: 2em;
  display: flex;
  color: var(--text-fg-faint);
  font-size: var(--font-size-small);
  white-space: nowrap;
}
.mobile .prettify-deck {
  margin: 1em;
}

.prettify-subdeck {
  text-decoration: underline;
  text-overflow: ellipsis;
  overflow: hidden;
}

/* -------------------------------------------------- TAGS */
.prettify-tags {
  margin: 2em;
  display: flex;
  flex-flow: row wrap;
  font-size: var(--font-size-small);
}
.mobile .prettify-tags {
  margin: 1em;
}

.prettify-tag {
  all: initial;
  background-color: var(--tag-bg);
  border-radius: 0.2em;
  color: var(--tag-fg);
  display: inline;
  font-size: var(--font-size-small);
  font-family: var(--font-family);
  margin: 0 0.5em 0.5em 0;
  padding: 0.25em;
  transition: all 0.25s;
  word-break: break-word;
}
.prettify-tag:hover {
  background-color: var(--tag-bg-active);
  color: var(--tag-fg-active);
  cursor: pointer;
}

/* -------------------------------------------------- DIVIDER */
.prettify-divider {
  background-color: transparent;
  border: none;
  border-bottom: 1px dashed var(--divider);
  margin: 1em;
  padding: 0;
}

.prettify-divider--answer {
  margin: 0 0 1em;
}

/* -------------------------------------------------- IMAGES */
img {
  border-radius: 0.25em;
  display: block;
  margin: 1em auto;
  max-width: var(--img-width) !important;
  transition: max-width 0.25s 0.1s, opacity 0.25s 0.1s, filter 0.1s, transform 0s;
}
.night_mode img {
  filter: var(--img-filter);
  opacity: var(--img-brightness);
}
img:hover {
  cursor: zoom-in;
  filter: none;
  max-width: 100% !important;
  opacity: 1;
}
img + br {
  display: none;
}
html:not(.mobile) img:active {
  border: 1px solid var(--link-fg-active);
  cursor: zoom-out;
  filter: none;
  left: 0;
  max-width: 95% !important;
  opacity: 1;
  position: fixed;
  top: 0;
  transform: translate(calc(50vw - 50%), calc(50vh - 50%));
  z-index: 100;
}

/* -------------------------------------------------- TABLES */
table {
  border-collapse: separate;
  border-spacing: 0;
  margin: 0 auto;
  max-width: 100%;
}
table thead {
  background-color: var(--card-border);
}
table tr:nth-of-type(even) {
  background-color: var(--card-border);
}
table tr:first-child th:first-child {
  border-top-left-radius: 0.25em;
}
table tr:first-child th:last-child {
  border-top-right-radius: 0.25em;
}
table tr:last-child td:first-child {
  border-bottom-left-radius: 0.25em;
}
table tr:last-child td:last-child {
  border-bottom-right-radius: 0.25em;
}
table th {
  border-bottom: solid 1px var(--text-bg-selected);
  border-left: solid 1px var(--text-bg-selected);
  border-top: solid 1px var(--text-bg-selected);
  padding: 0.5em;
}
table th:last-child {
  border-right: solid 1px var(--text-bg-selected);
}
table td {
  border-bottom: solid 1px var(--text-bg-selected);
  border-left: solid 1px var(--text-bg-selected);
  padding: 0.5em;
}
table td:last-of-type {
  border-right: solid 1px var(--text-bg-selected);
}

/* -------------------------------------------------- HYPERLINKS */
a, a:visited {
  text-decoration: none;
  color: var(--link-fg);
}
a:hover, a:active {
  text-decoration: underline;
  color: var(--link-fg-active);
}

/* -------------------------------------------------- FORMATTING */
b {
  color: var(--bold-fg);
}

i {
  color: var(--italic-fg);
}

b > i,
i > b {
  color: var(--bold-italic-fg);
}

u {
  color: var(--underline-fg);
}

pre {
  white-space: normal;
}

/* -------------------------------------------------- CUSTOM FONTS */
/* -------------------------------------------------- END OF THEME */

/* ===== 平台适配：把本站设计令牌映射到 prettify 令牌 =====
   app/dictionary.py 的 render_entry_html() 只渲染一份 HTML，
   站内（static/style.css）与导出（本文件）共用同一套类名。
   这里把 prettify 的令牌别名成本站令牌，词典块样式即可原样复用，
   避免「站内预览好看、导出到 Anki 变样」的漂移。 */
.card {
  --bg: var(--card-bg);
  --surface: var(--tag-bg);
  --text: var(--text-fg);
  --muted: var(--text-fg-faint);
  --border: var(--divider);
  --accent: var(--link-fg);
  --accent-soft: var(--tag-bg-active);
}

/* ===== 协议脚注（MIT 署名，不可移除） ===== */
.card .license-foot {
  margin: 1.5em 2em 2em;
  padding-top: 0.8em;
  border-top: 1px solid var(--divider);
  color: var(--text-fg-faint);
  font-family: var(--font-family);
  font-size: 11px;
  text-align: center;
  line-height: 1.5;
}
.card .license-foot a {
  color: var(--link-fg);
}

/* ===== 词典条目块（与 static/style.css 同名类，务必同步改） ===== */
.card .dict-entry {
  margin-top: 1.2em;
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 0.25em;
  font-size: var(--font-size-small);
  line-height: 1.6;
  text-align: left;
}
.card .de-head { margin-bottom: 9px; }
.card .de-source {
  font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted);
}
.card .de-badges {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-bottom: 11px;
}
.card .de-star { color: #e0a92b; letter-spacing: 1px; font-size: 14px; }
.card .de-oxford {
  font-size: 11px; font-weight: 600; color: var(--accent);
  background: var(--accent-soft); border-radius: 999px; padding: 1px 9px;
}
.card .de-senses, .card .de-defs { margin: 0; padding: 0; list-style: none; }
.card .de-sense {
  display: flex; gap: 8px; padding: 5px 0;
  border-bottom: 1px dashed var(--border);
}
.card .de-sense:last-child { border-bottom: none; }
.card .de-pos {
  flex-shrink: 0; font-size: 11.5px; font-weight: 600; font-style: italic;
  color: var(--accent); min-width: 38px; padding-top: 2px;
}
.card .de-zh { flex: 1; }
.card .de-section { margin-top: 13px; }
.card .de-section-label {
  font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted); margin-bottom: 6px;
}
.card .de-def {
  display: flex; gap: 7px; padding: 3px 0;
  font-size: 13px; color: var(--muted);
}
.card .de-pos-en { color: var(--muted); }
.card .de-forms { display: flex; flex-wrap: wrap; gap: 6px; }
.card .de-form {
  font-size: 12px; background: var(--bg);
  border: 1px solid var(--border); border-radius: 6px; padding: 3px 9px;
}
.card .de-form i {
  font-style: normal; color: var(--muted); margin-right: 5px; font-size: 11px;
}
.card .de-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 13px; }
.card .de-tag {
  font-size: 11px; font-weight: 600; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 999px;
  padding: 1px 9px; opacity: .85;
}
.card .de-freq {
  margin-top: 11px; padding-top: 9px; border-top: 1px solid var(--border);
  font-size: 11px; color: var(--muted);
}

/* ===== 平台自定义字段块 ===== */
.card .pf-dict-slot { margin: 1em 2em; }
.mobile .card .pf-dict-slot { margin: 1em; }
"""

# ---- Prettify Nord（上游 nord.css，7725 → 10249 字节）----
PRETTIFY_NORD = """/* Prettify by @pranavdeshai: Nord

Version: 0.1.3
Readme: https://github.com/pranavdeshai/anki-prettify
Links:
- Reddit: https://www.reddit.com/user/Various_Breadfruit48
- GitHub: https://github.com/pranavdeshai
- Buy Me a Coffee: https://www.buymeacoffee.com/pranavdeshai
- Ko-fi: https://ko-fi.com/pranavdeshai

/* -------------------------------------------------- PREFERENCES */
:root {
  --card-max-width: 40em;
  --card-text-align: left;
  --font-size-regular: 16px;
  --font-size-small: 14px;
  --font-family: "Rubik", -apple-system, sytem-ui, BlinkMacSystemFont, Segoe UI,
    Roboto, Helvetica, Arial, sans-serif, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", "Source Han Sans SC";
  --img-width: 50%;
  --img-brightness: 1;
  --img-filter: none;
}

/* -------------------------------------------------- COLORS */
.card {
  /* Light theme */
  background-color: #ececec;
  --text-fg: #434c5e;
  --text-fg-faint: #4c566a;
  --text-bg-selected: #eceff4;
  --card-bg: #ffffff;
  --card-border: transparent;
  --card-box-shadow: #b8c2d740;
  --divider: #d8dee9;
  --tag-fg: #4c566a;
  --tag-bg: transparent;
  --tag-fg-active: #8fbcbb;
  --tag-bg-active: transparent;
  --tag-border: #d8dee9;
  --tag-border-active: #8fbcbb;
  --cloze-fg: #88c0d0;
  --cloze-bg: transparent;
  --link-fg: #81a1c1;
  --link-bg: transparent;
  --link-fg-active: #8fbcbb;
  --link-bg-active: #eceff4;
  --bold-fg: #bf616a;
  --italic-fg: #ebcb8b;
  --bold-italic-fg: #d08770;
  --underline-fg: #a3be8c;
}

.card.night_mode {
  /* Dark theme */
  background-color: #242933;
  --text-fg: #e7e9f0;
  --text-fg-faint: #d8dee9;
  --text-bg-selected: #3b4252;
  --card-bg: #2e3440;
  --card-border: transparent;
  --card-box-shadow: #0f111540;
  --divider: #4c566a;
  --tag-fg: #d8dee9;
  --tag-bg: transparent;
  --tag-fg-active: #8fbcbb;
  --tag-bg-active: transparent;
  --tag-border: #4c566a;
  --tag-border-active: #8fbcbb;
  --cloze-fg: #88c0d0;
  --cloze-bg: transparent;
  --link-fg: #81a1c1;
  --link-bg: transparent;
  --link-fg-active: #8fbcbb;
  --link-bg-active: #434c5e;
  --bold-fg: #bf616a;
  --italic-fg: #ebcb8b;
  --bold-italic-fg: #d08770;
  --underline-fg: #a3be8c;
}

/* -------------------------------------------------- BACKGROUND */
.card {
  cursor: default;
  padding: 0.5em 0;
}
html:not(.mobile) .card {
  padding: 0.5em;
}
.card::-webkit-scrollbar {
  display: none;
}

/* -------------------------------------------------- FLASHCARD */
.prettify-flashcard {
  background-color: var(--card-bg);
  border-radius: 0.5em;
  border: 1px solid var(--card-border);
  box-shadow: var(--card-box-shadow) 0px 4px 6px;
  color: var(--text-fg);
  font-family: var(--font-family);
  font-size: var(--font-size-regular);
  line-height: 1.5;
  margin: 0 auto;
  max-width: var(--card-max-width);
  text-align: var(--card-text-align);
  word-wrap: break-word;
}
.prettify-flashcard ::selection {
  background-color: var(--text-bg-selected);
}

/* -------------------------------------------------- FIELDS */
.prettify-field {
  margin: 2em;
}
.mobile .prettify-field {
  margin: 1em;
}

.prettify-field--back {
  color: var(--text-fg-faint);
  font-size: var(--font-size-small);
}

/* -------------------------------------------------- CLOZE */
.cloze {
  background-color: var(--cloze-bg);
  color: var(--cloze-fg);
}

/* -------------------------------------------------- DECK */
.prettify-deck {
  margin: 2em;
  display: flex;
  color: var(--text-fg-faint);
  font-size: var(--font-size-small);
  white-space: nowrap;
}
.mobile .prettify-deck {
  margin: 1em;
}

.prettify-subdeck {
  text-decoration: underline;
  text-overflow: ellipsis;
  overflow: hidden;
}

/* -------------------------------------------------- TAGS */
.prettify-tags {
  margin: 2em;
  display: flex;
  flex-flow: row wrap;
  font-size: var(--font-size-small);
}
.mobile .prettify-tags {
  margin: 1em;
}

.prettify-tag {
  all: initial;
  background-color: var(--tag-bg);
  border-radius: 0.25em;
  border: 1px solid var(--tag-border);
  color: var(--tag-fg);
  display: inline;
  font-size: var(--font-size-small);
  font-family: var(--font-family);
  font-style: italic;
  margin: 0 0.5em 0.5em 0;
  padding: 0.25em;
  transition: all 0.25s;
  word-break: break-word;
}
.prettify-tag:hover {
  background-color: var(--tag-bg-active);
  border: 1px solid var(--tag-border-active);
  color: var(--tag-fg-active);
  cursor: pointer;
}

/* -------------------------------------------------- DIVIDER */
.prettify-divider {
  background-color: transparent;
  border: none;
  border-bottom: 1px dashed var(--divider);
  margin: 1em;
  padding: 0;
}

.prettify-divider--answer {
  border-bottom: 1px solid var(--divider);
}

/* -------------------------------------------------- IMAGES */
img {
  border-radius: 0.25em;
  display: block;
  margin: 1em auto;
  max-width: var(--img-width) !important;
  transition: max-width 0.25s 0.1s, opacity 0.25s 0.1s, filter 0.1s, transform 0s;
}
.night_mode img {
  filter: var(--img-filter);
  opacity: var(--img-brightness);
}
img:hover {
  cursor: zoom-in;
  filter: none;
  max-width: 100% !important;
  opacity: 1;
}
img + br {
  display: none;
}
html:not(.mobile) img:active {
  border: 1px solid var(--link-fg-active);
  cursor: zoom-out;
  filter: none;
  left: 0;
  max-width: 95% !important;
  opacity: 1;
  position: fixed;
  top: 0;
  transform: translate(calc(50vw - 50%), calc(50vh - 50%));
  z-index: 100;
}

/* -------------------------------------------------- TABLES */
table {
  border-collapse: separate;
  border-spacing: 0;
  margin: 0 auto;
  max-width: 100%;
}
table thead {
  background-color: var(--text-bg-selected);
}
table tr:nth-of-type(even) {
  background-color: var(--text-bg-selected);
}
table tr:first-child th:first-child {
  border-top-left-radius: 0.5em;
}
table tr:first-child th:last-child {
  border-top-right-radius: 0.5em;
}
table tr:last-child td:first-child {
  border-bottom-left-radius: 0.5em;
}
table tr:last-child td:last-child {
  border-bottom-right-radius: 0.5em;
}
table th {
  border-bottom: solid 1px var(--card-border);
  border-left: solid 1px var(--card-border);
  border-top: solid 1px var(--card-border);
  padding: 0.5em;
}
table th:last-child {
  border-right: solid 1px var(--card-border);
}
table td {
  border-bottom: solid 1px var(--card-border);
  border-left: solid 1px var(--card-border);
  padding: 0.5em;
}
table td:last-of-type {
  border-right: solid 1px var(--card-border);
}

/* -------------------------------------------------- HYPERLINKS */
a, a:visited {
  text-decoration: none;
  color: var(--link-fg);
  border-radius: 0.25em;
  padding: 0 0.1em;
  transition: all 0.1s;
}
a:hover, a:active {
  color: var(--link-fg-active);
  background-color: var(--link-bg-active);
}

/* -------------------------------------------------- FORMATTING */
b,
strong {
  color: var(--bold-fg);
}

i,
em {
  color: var(--italic-fg);
}

b > i,
i > b {
  color: var(--bold-italic-fg);
}

u {
  color: var(--underline-fg);
}

pre {
  white-space: normal;
}

/* -------------------------------------------------- CUSTOM FONTS */
/* -------------------------------------------------- END OF THEME */

/* ===== 平台适配：把本站设计令牌映射到 prettify 令牌 =====
   app/dictionary.py 的 render_entry_html() 只渲染一份 HTML，
   站内（static/style.css）与导出（本文件）共用同一套类名。
   这里把 prettify 的令牌别名成本站令牌，词典块样式即可原样复用，
   避免「站内预览好看、导出到 Anki 变样」的漂移。 */
.card {
  --bg: var(--card-bg);
  --surface: var(--tag-bg);
  --text: var(--text-fg);
  --muted: var(--text-fg-faint);
  --border: var(--divider);
  --accent: var(--link-fg);
  --accent-soft: var(--tag-bg-active);
}

/* ===== 协议脚注（MIT 署名，不可移除） ===== */
.card .license-foot {
  margin: 1.5em 2em 2em;
  padding-top: 0.8em;
  border-top: 1px solid var(--divider);
  color: var(--text-fg-faint);
  font-family: var(--font-family);
  font-size: 11px;
  text-align: center;
  line-height: 1.5;
}
.card .license-foot a {
  color: var(--link-fg);
}

/* ===== 词典条目块（与 static/style.css 同名类，务必同步改） ===== */
.card .dict-entry {
  margin-top: 1.2em;
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 0.25em;
  font-size: var(--font-size-small);
  line-height: 1.6;
  text-align: left;
}
.card .de-head { margin-bottom: 9px; }
.card .de-source {
  font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted);
}
.card .de-badges {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-bottom: 11px;
}
.card .de-star { color: #e0a92b; letter-spacing: 1px; font-size: 14px; }
.card .de-oxford {
  font-size: 11px; font-weight: 600; color: var(--accent);
  background: var(--accent-soft); border-radius: 999px; padding: 1px 9px;
}
.card .de-senses, .card .de-defs { margin: 0; padding: 0; list-style: none; }
.card .de-sense {
  display: flex; gap: 8px; padding: 5px 0;
  border-bottom: 1px dashed var(--border);
}
.card .de-sense:last-child { border-bottom: none; }
.card .de-pos {
  flex-shrink: 0; font-size: 11.5px; font-weight: 600; font-style: italic;
  color: var(--accent); min-width: 38px; padding-top: 2px;
}
.card .de-zh { flex: 1; }
.card .de-section { margin-top: 13px; }
.card .de-section-label {
  font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted); margin-bottom: 6px;
}
.card .de-def {
  display: flex; gap: 7px; padding: 3px 0;
  font-size: 13px; color: var(--muted);
}
.card .de-pos-en { color: var(--muted); }
.card .de-forms { display: flex; flex-wrap: wrap; gap: 6px; }
.card .de-form {
  font-size: 12px; background: var(--bg);
  border: 1px solid var(--border); border-radius: 6px; padding: 3px 9px;
}
.card .de-form i {
  font-style: normal; color: var(--muted); margin-right: 5px; font-size: 11px;
}
.card .de-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 13px; }
.card .de-tag {
  font-size: 11px; font-weight: 600; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 999px;
  padding: 1px 9px; opacity: .85;
}
.card .de-freq {
  margin-top: 11px; padding-top: 9px; border-top: 1px solid var(--border);
  font-size: 11px; color: var(--muted);
}

/* ===== 平台自定义字段块 ===== */
.card .pf-dict-slot { margin: 1em 2em; }
.mobile .card .pf-dict-slot { margin: 1em; }
"""

# ---- Prettify Dracula（上游 dracula.css，7193 → 9613 字节）----
PRETTIFY_DRACULA = """/* Prettify by @pranavdeshai: Dracula

Version: 0.1.3
Readme: https://github.com/pranavdeshai/anki-prettify
Links:
- Reddit: https://www.reddit.com/user/Various_Breadfruit48
- GitHub: https://github.com/pranavdeshai
- Buy Me a Coffee: https://www.buymeacoffee.com/pranavdeshai
- Ko-fi: https://ko-fi.com/pranavdeshai

/* -------------------------------------------------- PREFERENCES */
:root {
  --card-max-width: 40em;
  --card-text-align: left;
  --font-size-regular: 16px;
  --font-size-small: 14px;
  --font-family: "Source Sans Pro", -apple-system, sytem-ui, BlinkMacSystemFont,
    Segoe UI, Roboto, Helvetica, Arial, sans-serif, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", "Source Han Sans SC";
  --img-width: 50%;
  --img-brightness: 1;
  --img-filter: none;
}

/* -------------------------------------------------- COLORS */
.card,
.card.night_mode {
  /* Dark theme only */
  background-color: #1d1f27;
  --text-fg: #f8f8f2;
  --text-fg-faint: #6272a4;
  --text-bg-selected: #323543;
  --card-bg: #282a36;
  --card-border: #44475a;
  --card-box-shadow: transparent;
  --divider: #6272a4;
  --tag-fg: #282a36;
  --tag-bg: #bd93f9;
  --tag-fg-active: #6272a4;
  --tag-bg-active: #bd93f9;
  --tag-border: transparent;
  --tag-border-active: #bd93f9;
  --cloze-fg: #8be9fd;
  --cloze-bg: transparent;
  --link-fg: #f8f8f2;
  --link-bg: transparent;
  --link-fg-active: #8be9fd;
  --link-bg-active: transparent;
  --bold-fg: #ff79c6;
  --italic-fg: #f1fa8c;
  --bold-italic-fg: #ff5555;
  --underline-fg: #50fa7b;
}

/* -------------------------------------------------- BACKGROUND */
.card {
  cursor: default;
  padding: 0.5em 0;
}
html:not(.mobile) .card {
  padding: 0.5em;
}
.card::-webkit-scrollbar {
  display: none;
}

/* -------------------------------------------------- FLASHCARD */
.prettify-flashcard {
  background-color: var(--card-bg);
  border-radius: 0.5em;
  border: 1px solid var(--card-border);
  box-shadow: var(--card-box-shadow) 0px 4px 6px;
  color: var(--text-fg);
  font-family: var(--font-family);
  font-size: var(--font-size-regular);
  line-height: 1.5;
  margin: 0 auto;
  max-width: var(--card-max-width);
  text-align: var(--card-text-align);
  word-wrap: break-word;
}
.prettify-flashcard ::selection {
  background-color: var(--text-bg-selected);
}

/* -------------------------------------------------- FIELDS */
.prettify-field {
  margin: 2em;
}
.mobile .prettify-field {
  margin: 1em;
}

.prettify-field--back {
  color: var(--text-fg);
  font-size: var(--font-size-small);
}

/* -------------------------------------------------- CLOZE */
.cloze {
  background-color: var(--cloze-bg);
  color: var(--cloze-fg);
}

/* -------------------------------------------------- DECK */
.prettify-deck {
  margin: 2em;
  display: flex;
  color: var(--text-fg-faint);
  font-size: var(--font-size-small);
  white-space: nowrap;
}
.mobile .prettify-deck {
  margin: 1em;
}

.prettify-subdeck {
  text-decoration: underline;
  text-overflow: ellipsis;
  overflow: hidden;
}

/* -------------------------------------------------- TAGS */
.prettify-tags {
  margin: 2em;
  display: flex;
  flex-flow: row wrap;
  font-size: var(--font-size-small);
}
.mobile .prettify-tags {
  margin: 1em;
}

.prettify-tag {
  all: initial;
  background-color: var(--tag-bg);
  border-radius: 0.25em;
  border: 1px solid var(--tag-border);
  color: var(--tag-fg);
  display: inline;
  font-size: var(--font-size-small);
  font-family: var(--font-family);
  margin: 0 0.5em 0.5em 0;
  padding: 0.25em;
  transition: all 0.25s;
  word-break: break-word;
}
.prettify-tag:hover {
  background-color: var(--tag-bg-active);
  border: 1px solid var(--tag-border-active);
  color: var(--tag-fg-active);
  cursor: pointer;
}

/* -------------------------------------------------- DIVIDER */
.prettify-divider {
  background-color: transparent;
  border: none;
  border-bottom: 1px dashed var(--divider);
  margin: 1em;
  padding: 0;
}

.prettify-divider--answer {
  border-bottom: 1px solid var(--divider);
}

/* -------------------------------------------------- IMAGES */
img {
  border-radius: 0.25em;
  display: block;
  margin: 1em auto;
  max-width: var(--img-width) !important;
  transition: max-width 0.25s 0.1s, opacity 0.25s 0.1s, filter 0.1s, transform 0s;
}
.night_mode img {
  filter: var(--img-filter);
  opacity: var(--img-brightness);
}
img:hover {
  cursor: zoom-in;
  filter: none;
  max-width: 100% !important;
  opacity: 1;
}
img + br {
  display: none;
}
html:not(.mobile) img:active {
  border: 1px solid var(--link-fg-active);
  cursor: zoom-out;
  filter: none;
  left: 0;
  max-width: 95% !important;
  opacity: 1;
  position: fixed;
  top: 0;
  transform: translate(calc(50vw - 50%), calc(50vh - 50%));
  z-index: 100;
}

/* -------------------------------------------------- TABLES */
table {
  border-collapse: separate;
  border-spacing: 0;
  margin: 0 auto;
  max-width: 100%;
}
table thead {
  background-color: var(--text-bg-selected);
}
table tr:nth-of-type(even) {
  background-color: var(--text-bg-selected);
}
table tr:first-child th:first-child {
  border-top-left-radius: 0.5em;
}
table tr:first-child th:last-child {
  border-top-right-radius: 0.5em;
}
table tr:last-child td:first-child {
  border-bottom-left-radius: 0.5em;
}
table tr:last-child td:last-child {
  border-bottom-right-radius: 0.5em;
}
table th {
  border-bottom: solid 1px var(--card-border);
  border-left: solid 1px var(--card-border);
  border-top: solid 1px var(--card-border);
  padding: 0.5em;
}
table th:last-child {
  border-right: solid 1px var(--card-border);
}
table td {
  border-bottom: solid 1px var(--card-border);
  border-left: solid 1px var(--card-border);
  padding: 0.5em;
}
table td:last-of-type {
  border-right: solid 1px var(--card-border);
}

/* -------------------------------------------------- HYPERLINKS */
a, a:visited {
  text-decoration: none;
  color: var(--link-fg-active);
  border-radius: 0.25em;
  padding: 0 0.1em;
  transition: all 0.1s;
}
a:hover, a:active {
  text-decoration: underline;
  color: var(--link-fg-active);
  background-color: var(--link-bg-active);
}

/* -------------------------------------------------- FORMATTING */
b,
strong {
  color: var(--bold-fg);
}

i,
em {
  color: var(--italic-fg);
}

b > i,
i > b {
  color: var(--bold-italic-fg);
}

u {
  color: var(--underline-fg);
}

pre {
  white-space: normal;
}

/* -------------------------------------------------- CUSTOM FONTS */
/* -------------------------------------------------- END OF THEME */

/* ===== 平台适配：把本站设计令牌映射到 prettify 令牌 =====
   app/dictionary.py 的 render_entry_html() 只渲染一份 HTML，
   站内（static/style.css）与导出（本文件）共用同一套类名。
   这里把 prettify 的令牌别名成本站令牌，词典块样式即可原样复用，
   避免「站内预览好看、导出到 Anki 变样」的漂移。 */
.card {
  --bg: var(--card-bg);
  --surface: var(--tag-bg);
  --text: var(--text-fg);
  --muted: var(--text-fg-faint);
  --border: var(--divider);
  --accent: var(--link-fg);
  --accent-soft: var(--tag-bg-active);
}

/* ===== 协议脚注（MIT 署名，不可移除） ===== */
.card .license-foot {
  margin: 1.5em 2em 2em;
  padding-top: 0.8em;
  border-top: 1px solid var(--divider);
  color: var(--text-fg-faint);
  font-family: var(--font-family);
  font-size: 11px;
  text-align: center;
  line-height: 1.5;
}
.card .license-foot a {
  color: var(--link-fg);
}

/* ===== 词典条目块（与 static/style.css 同名类，务必同步改） ===== */
.card .dict-entry {
  margin-top: 1.2em;
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 0.25em;
  font-size: var(--font-size-small);
  line-height: 1.6;
  text-align: left;
}
.card .de-head { margin-bottom: 9px; }
.card .de-source {
  font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted);
}
.card .de-badges {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-bottom: 11px;
}
.card .de-star { color: #e0a92b; letter-spacing: 1px; font-size: 14px; }
.card .de-oxford {
  font-size: 11px; font-weight: 600; color: var(--accent);
  background: var(--accent-soft); border-radius: 999px; padding: 1px 9px;
}
.card .de-senses, .card .de-defs { margin: 0; padding: 0; list-style: none; }
.card .de-sense {
  display: flex; gap: 8px; padding: 5px 0;
  border-bottom: 1px dashed var(--border);
}
.card .de-sense:last-child { border-bottom: none; }
.card .de-pos {
  flex-shrink: 0; font-size: 11.5px; font-weight: 600; font-style: italic;
  color: var(--accent); min-width: 38px; padding-top: 2px;
}
.card .de-zh { flex: 1; }
.card .de-section { margin-top: 13px; }
.card .de-section-label {
  font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted); margin-bottom: 6px;
}
.card .de-def {
  display: flex; gap: 7px; padding: 3px 0;
  font-size: 13px; color: var(--muted);
}
.card .de-pos-en { color: var(--muted); }
.card .de-forms { display: flex; flex-wrap: wrap; gap: 6px; }
.card .de-form {
  font-size: 12px; background: var(--bg);
  border: 1px solid var(--border); border-radius: 6px; padding: 3px 9px;
}
.card .de-form i {
  font-style: normal; color: var(--muted); margin-right: 5px; font-size: 11px;
}
.card .de-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 13px; }
.card .de-tag {
  font-size: 11px; font-weight: 600; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 999px;
  padding: 1px 9px; opacity: .85;
}
.card .de-freq {
  margin-top: 11px; padding-top: 9px; border-top: 1px solid var(--border);
  font-size: 11px; color: var(--muted);
}

/* ===== 平台自定义字段块 ===== */
.card .pf-dict-slot { margin: 1em 2em; }
.mobile .card .pf-dict-slot { margin: 1em; }
"""

THEMES = {
    "minimal": PRETTIFY_MINIMAL,
    "nord": PRETTIFY_NORD,
    "dracula": PRETTIFY_DRACULA,
}
