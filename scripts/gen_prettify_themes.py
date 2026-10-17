#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 anki-prettify（MIT）的三套主题 CSS 生成为 `app/prettify_themes.py`。

为什么用生成器而不是手抄进 templates_repo.py：
  · 三套主题各 ~7.5KB，手抄必然抄错（尤其 hex 色值）；
  · 上游若更新版本，重跑一次即可，不用比对 300 行 CSS；
  · 生成物是纯 Python 字符串常量，`AUTO_DIRS = {"app": ".py"}` 会自动带上线。

对上游做的两处**有意的**改动（MIT 允许修改，已在生成物头部注明）：
  1. 删掉全部 `@font-face` 块 —— 它们指向 `_Inter-Regular.woff2` 这类媒体文件，
     而我们不随卡组分发字体。缺失引用会让 Anki 反复尝试加载不存在的媒体，
     而 `local("Inter-Regular")` 那半条腿本来也够用（字体列表里仍有 "Inter"）。
  2. 在 `--font-family` 末尾补上中文字体回退 —— 上游那串在中文环境下
     会掉到 Arial → 由系统兜底，字形不可控；显式写 PingFang/雅黑/思源更稳。

用法：
    python3 scripts/gen_prettify_themes.py [上游仓库根目录]
    默认读 /tmp/anki-prettify-main，写 app/prettify_themes.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DEFAULT = Path("/tmp/anki-prettify-main")
OUT = ROOT / "app" / "prettify_themes.py"

THEMES = [
    # (slug, Python 标识符, 上游字体名)
    ("minimal", "PRETTIFY_MINIMAL", "Inter"),
    ("nord", "PRETTIFY_NORD", "Rubik"),
    ("dracula", "PRETTIFY_DRACULA", "Source Sans Pro"),
]

# 中文环境下的字体回退链，接在每套主题原有的字体列表之后
CJK_FALLBACK = ('"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", '
                '"Noto Sans SC", "Source Han Sans SC"')

HEADER = '''# -*- coding: utf-8 -*-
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

'''

ALIAS_BLOCK = '''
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
'''


def strip_font_faces(css: str) -> str:
    """删掉 @font-face 块（含嵌套括号）。"""
    out = []
    i = 0
    while True:
        j = css.find("@font-face", i)
        if j == -1:
            out.append(css[i:])
            break
        out.append(css[i:j])
        k = css.find("{", j)
        if k == -1:
            break
        depth, m = 0, k
        while m < len(css):
            if css[m] == "{":
                depth += 1
            elif css[m] == "}":
                depth -= 1
                if depth == 0:
                    break
            m += 1
        # 连同后面的空行一起吃掉
        m += 1
        while m < len(css) and css[m] in "\r\n":
            m += 1
        i = m
    return "".join(out)


def add_cjk_fallback(css: str) -> str:
    """在 --font-family 声明的末尾补上中文字体回退。"""
    def repl(m):
        head = m.group(1).rstrip().rstrip(",")
        return head + ", " + CJK_FALLBACK + ";"
    # 匹配 --font-family: ...;（可能跨行）
    return re.sub(r"(--font-family:[^;]*?);", repl, css)


def py_literal(text: str) -> str:
    """生成一个安全的 Python 字符串字面量（三引号 + 转义潜在冲突）。"""
    body = text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if body.endswith('"'):
        body += " "
    return '"""' + body + '"""'


def main() -> int:
    src_root = Path(sys.argv[1]) if len(sys.argv) > 1 else SRC_DEFAULT
    css_dir = src_root / "src" / "styles" / "css"
    if not css_dir.is_dir():
        print("找不到上游 CSS 目录：%s" % css_dir)
        return 1

    chunks = [HEADER]
    names = []
    for slug, const_name, _font in THEMES:
        f = css_dir / ("%s.css" % slug)
        raw = f.read_text(encoding="utf-8")
        before = len(raw)
        css = strip_font_faces(raw)
        css = add_cjk_fallback(css) + ALIAS_BLOCK
        names.append((slug, const_name))
        chunks.append("# ---- Prettify %s（上游 %s.css，%d → %d 字节）----\n"
                      % (slug.capitalize(), slug, before, len(css)))
        chunks.append("%s = %s\n\n" % (const_name, py_literal(css)))

    chunks.append("THEMES = {\n")
    for slug, const_name in names:
        chunks.append('    "%s": %s,\n' % (slug, const_name))
    chunks.append("}\n")

    OUT.write_text("".join(chunks), encoding="utf-8")
    print("已生成 %s（%d 字节）" % (OUT.relative_to(ROOT), OUT.stat().st_size))
    for slug, const_name in names:
        print("   %-10s -> %s" % (slug, const_name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
