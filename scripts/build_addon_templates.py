#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把自研模板导出成 Anki 插件用的 templates.json。

为什么要有这一步
----------------
插件的模板数据**不能写死在 Python 代码里**：模板改了要改两处（站内 + 插件），
迟早不一致，而且不一致的失败是静默的（用户装到的和站上看到的不一样）。
所以插件只读一份 json，json 由这个脚本从 templates_repo 生成——单一数据源。

输出位置默认指向 anki-card-templates 仓库里的插件目录；仓库不在时可 --out 指定。

用法
    .venv/bin/python scripts/build_addon_templates.py
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import templates_repo as tr  # noqa: E402

DEFAULT_OUT = Path.home() / "WorkBuddy" / "anki-card-templates" / "addon" / "anki_studio_templates"

# 发布清单：只含自研模板。id 必须与 templates_repo.TEMPLATES 的键一致。
# 展示名与 build_share_decks.py 保持同一套说法，避免站点/仓库/插件三处名称不一。
PUBLISH = {
    "modern_qa": ("现代简约 Modern QA", "一问一答，正文层级清晰，通用性最好"),
    "elegant_vocab": ("学术雅致 Elegant Vocab", "带音标、词性、词根与例句的词汇卡"),
    "cloze_highlight": ("荧光高亮 Cloze Highlight", "挖空后以荧光色标出，适合背句子与法条"),
    "code_craft": ("极简代码 Code Craft", "等宽字体与代码块样式，适合编程类记忆"),
    "med_foldout": ("医考折叠 Med Foldout", "答案分层折叠，先看大类再展开细节"),
    "cornell_divided": ("康奈尔双栏 Cornell Divided", "左线索右笔记的双栏结构"),
    "marker_highlight": ("纸质荧光 Marker Highlight", "模拟纸质荧光笔的重点标注观感"),
    "interactive_choice": ("互动 · 选择题 Choice", "在卡片里直接作答并即时判分"),
    "interactive_typein": ("互动 · 填空题 Type-in", "打字输入答案，自动比对"),
    "interactive_order": ("互动 · 排序题 Order", "拖拽排出正确顺序"),
    "interactive_match": ("互动 · 配对题 Match", "左右两列配对"),
}

# 第三方作品，永不进插件（也不进仓库）
EXCLUDE = ("prettify_minimal", "prettify_nord", "prettify_dracula", "prettify_cloze")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    items = []
    for tid, (name, desc) in PUBLISH.items():
        assert tid not in EXCLUDE, f"{tid} 是第三方作品，不得进入插件"
        tpl = tr.get_template(tid)
        if tpl is None:
            print(f"  ⚠️ 未知模板 {tid}，跳过")
            continue
        items.append({
            "id": tid,
            "name": name,
            "description": desc,
            "fields": tpl["fields"],
            "qf": tpl["qf"],
            "af": tpl["af"],
            "css": tpl["css"],
            "cloze": bool(tpl.get("cloze")),
            "interactive": tpl.get("interactive", ""),
            "license": tpl.get("license") or "CC-BY-4.0 | LC Learning",
        })

    target = out / "templates.json"
    target.write_text(
        json.dumps({
            "source": "https://www.lanche.website/templates",
            "license": "CC BY 4.0 · LC Learning（署名要求见 NOTICE.md）",
            "templates": items,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"写出 {len(items)} 套模板 → {target}  ({target.stat().st_size} B)")
    for it in items:
        print(f"  · {it['id']:20s} {it['name']:28s} 字段={len(it['fields'])} css={len(it['css'])}B cloze={it['cloze']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
