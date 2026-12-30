#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模板仓库回归测试：逐个模板打包 .apkg，再解包回读校验。

为什么必须要这一步：
  .apkg 里真正生效的是 `collection.anki2` 的 `col.models` JSON。
  「py 文件里字符串看着对」和「Anki 打开后确实是那样」之间隔着一层
  序列化 + model_type + 字段结构，必须真打包再真解包才对得上。

校验项：
  1. 每个模板都能成功打包（不抛异常）
  2. 字段列表与注册表一致，且顺序正确
  3. 填空模板必须是 model_type=1，标准模板必须是 0
     （写反了 Anki 就不会把 {{cloze:...}} 渲染成挖空）
  4. prettify 系列：CSS 里必须**没有** @font-face（缺字体文件）、
     必须带 MIT 版权声明、模板源码里必须带版权注释
  5. 所有模板都必须带 {{Deck}} 与 {{Dict}} 的渲染位
  6. 互动题型：运行时（static/ix.js）必须被**逐字**内联进 qfmt 与 afmt，
     正反面分别带 data-ix-mode="ask"/"answer"；而且模板与 CSS 里
     **不允许出现任何外部资源引用**——卡组要能离线跑，
     一个 <link> / <script src> / url(http…) 就会让整张卡白屏。

跑法：.venv/bin/python scripts/test_templates.py
"""

import json
import re
import sqlite3
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import templates_repo, apkg_builder  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append(bool(cond))
    print("   %-52s %s  %s" % (name, "PASS" if cond else "FAIL", detail))


def build_and_read(template_id: str) -> dict:
    """打一个最小 .apkg，解包读出 models JSON。"""
    tpl = templates_repo.get_template(template_id)
    fields = tpl["fields"]
    f = {k: "" for k in ("front", "back", "phonetic", "pos", "example",
                         "hint", "text", "back_extra")}
    f["front"] = "Q"
    f["text"] = "A {{c1::B}} C"
    f["dict_html"] = ""
    # 互动题型的结构化数据
    f["options"] = "甲\n*乙\n丙"
    f["items"] = "第一\n第二\n第三"
    f["pairs"] = "甲 :: A\n乙 :: B"

    tmp = tempfile.mkdtemp(prefix="tpl-")
    path = apkg_builder.build_apkg(
        [f], deck_name="模板测试", output_dir=tmp, template_id=template_id)

    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        db_bytes = z.read("collection.anki2")
    db = Path(tmp) / "collection.anki2"
    db.write_bytes(db_bytes)
    con = sqlite3.connect(str(db))
    models = json.loads(con.execute("SELECT models FROM col").fetchone()[0])
    # 仅检查模型/笔记会漏掉可选词典为空时生成零张卡的故障。
    note_count, card_count = con.execute(
        "SELECT (SELECT count(*) FROM notes), (SELECT count(*) FROM cards)"
    ).fetchone()
    con.close()
    check("%-18s 正面有效、词典留空仍能生成卡片" % template_id,
          note_count == card_count == 1)
    model = list(models.values())[0]
    model["__nemes__"] = names
    return model


def main():
    print("== 模板仓库回归（真打包 + 真解包）==")
    ids = list(templates_repo.TEMPLATES.keys())
    print("   模板数：%d -> %s" % (len(ids), ", ".join(ids)))

    for tid in ids:
        tpl = templates_repo.get_template(tid)
        try:
            model = build_and_read(tid)
        except Exception as e:                                # noqa: BLE001
            check("%s 打包" % tid, False, "%s: %s" % (type(e).__name__, e))
            continue

        want_cloze = bool(tpl.get("cloze"))
        names = [x["name"] for x in model["flds"]]
        tmpl = model["tmpls"][0]
        css = model["css"]

        ok = True
        if names != tpl["fields"]:
            ok = False
        check("%-18s 字段 = %s" % (tid, names), ok)

        got_cloze = (model["type"] == 1)
        check("%-18s model_type=%d（期望 %d）"
              % (tid, model["type"], 1 if want_cloze else 0),
              got_cloze == want_cloze)

        # 词典槽位：每个模板背面都要有，否则「词汇卡 + 该模板」会看不到词典块
        check("%-18s 背面含词典槽位" % tid,
              "{{Dict}}" in tmpl["afmt"] or "{{#Dict}}" in tmpl["afmt"])

        check("%-18s 模板逐项声明许可" % tid,
              tpl.get("license", "").startswith(("MIT", "CC-BY-4.0")))
        if tpl.get("license", "").startswith("MIT"):
            check("%-18s 含 MIT 许可正文" % tid,
                  "Permission is hereby granted" in tmpl["afmt"]
                  and "IN NO EVENT SHALL" in tmpl["afmt"])
        else:
            check("%-18s 含 CC BY 4.0 许可地址" % tid,
                  "https://creativecommons.org/licenses/by/4.0/" in tmpl["afmt"])

        # prettify 专项
        if tid.startswith("prettify"):
            # 牌组面包屑是 prettify 的招牌功能之一。
            # 自研三套**有意**不动：改了 qfmt/afmt 就等于改了模型，
            # 会给老用户弹「记事类型已变更」，收益不值这个打扰。
            check("%-18s 含 {{Deck}} 面包屑" % tid,
                  "{{Deck}}" in tmpl["qfmt"] and "{{Deck}}" in tmpl["afmt"])
            check("%-18s CSS 无 @font-face（缺字体文件）" % tid,
                  "@font-face" not in css)
            check("%-18s CSS 含 MIT 版权声明" % tid,
                  "MIT" in css and "pranavdeshai" in css)
            check("%-18s 模板源码含版权注释" % tid,
                  "MIT License" in tmpl["qfmt"]
                  and "pranavdeshai" in tmpl["qfmt"])
            check("%-18s 卡片带可见署名脚注" % tid,
                  "license-foot" in tmpl["afmt"])

        # 互动题型专项
        if tid.startswith("interactive_"):
            kind = tpl.get("interactive")
            check("%-18s 声明了 interactive=%s" % (tid, kind), bool(kind))

            # 运行时必须是**逐字**内联，不能是外链
            ix_js = (ROOT / "static" / "ix.js").read_text(encoding="utf-8")
            ix_css = (ROOT / "static" / "ix.css").read_text(encoding="utf-8")
            check("%-18s qfmt 逐字内联了 ix.js" % tid, ix_js in tmpl["qfmt"])
            check("%-18s afmt 逐字内联了 ix.js" % tid, ix_js in tmpl["afmt"])
            check("%-18s CSS 逐字内联了 ix.css" % tid, ix_css in css)

            check("%-18s 正面 data-ix-mode=ask" % tid,
                  'data-ix-mode="ask"' in tmpl["qfmt"])
            check("%-18s 背面 data-ix-mode=answer" % tid,
                  'data-ix-mode="answer"' in tmpl["afmt"])
            check("%-18s data-ix 与题型一致" % tid,
                  ('data-ix="%s"' % kind) in tmpl["qfmt"]
                  and ('data-ix="%s"' % kind) in tmpl["afmt"])

            # 离线硬约束：不能有任何外部资源引用
            blob = tmpl["qfmt"] + tmpl["afmt"] + css
            bad = re.findall(r"<script[^>]+src=|<link[^>]+>|@import|url\(\s*['\"]?https?:",
                             blob, flags=re.I)
            check("%-18s 无任何外部资源引用（离线可跑）" % tid,
                  not bad, str(bad[:3]))

            # 正面要有判定按钮，背面不能有（背面是直接给结果的）。
            # 只看 HTML 部分：内联的 ix.js 里也有 'data-ix-act="check"'
            # 这个查询字符串，不切开就会误判。
            q_html = tmpl["qfmt"].split("<script>")[0]
            a_html = tmpl["afmt"].split("<script>")[0]
            check("%-18s 正面有检查按钮、背面没有" % tid,
                  'data-ix-act="check"' in q_html
                  and 'data-ix-act="check"' not in a_html)

            # 结构化字段必须真的进了模板占位符
            probe = {"choice": "{{Options}}", "typein": "{{Front}}",
                     "order": "{{Items}}", "match": "{{Pairs}}"}[kind]
            check("%-18s 数据字段占位符就位（%s）" % (tid, probe),
                  probe in tmpl["qfmt"] and probe in tmpl["afmt"])

    print("-" * 76)
    if all(RESULTS):
        print("全部 %d 项通过" % len(RESULTS))
        return 0
    print("%d 项失败" % RESULTS.count(False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
