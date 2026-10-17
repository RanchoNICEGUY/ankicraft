#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""互动题型端到端回归：归一化 → 质检 → 打包，一条链走通。

为什么这条链要单独测（而不是只测前端 ix.js）：
  四种互动题型的「数据」由 AI 用自然结构给出（数组、对象），
  落到 Anki 字段里却是**纯文本约定**（每行一项、行首 * 标正确项……）。
  中间那层归一化是最容易悄悄坏的地方：
    · 模型换个字段名（options → choices）就整题空掉；
    · 归一化写漏一个 key，.apkg 里的 Options 字段就是空的，
      而 qfmt/afmt 全都"看起来正常"——只有用户导入后才发现点不动。
  所以这里真打包、真解包、真读回字段值。

跑法：.venv/bin/python scripts/test_interactive.py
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

from app import apkg_builder, card_generator, quality_check, templates_repo  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append(bool(cond))
    label = "   " + name
    pad = label if len(label) >= 58 else label + " " * (58 - len(label))
    print("%s %s  %s" % (pad, "PASS" if cond else "FAIL", detail))


def read_back_models(cards, template_id):
    """真打包 + 真解包，返回 (model, 字段名列表, 每个 note 的字段值列表)。"""
    tmp = tempfile.mkdtemp(prefix="ix-")
    path = apkg_builder.build_apkg(cards, deck_name="互动测试",
                                   output_dir=tmp, template_id=template_id)
    with zipfile.ZipFile(path) as z:
        db_bytes = z.read("collection.anki2")
    db = Path(tmp) / "collection.anki2"
    db.write_bytes(db_bytes)
    con = sqlite3.connect(str(db))
    models = json.loads(con.execute("SELECT models FROM col").fetchone()[0])
    notes = con.execute("SELECT flds FROM notes").fetchall()
    con.close()
    model = list(models.values())[0]
    return model, [n[0] for n in notes]


# ======================================================================
print("== 1. 归一化：模型给什么形状都能落地 ==")

c = card_generator._normalize_card(
    {"front": "细胞中储存遗传物质的是？",
     "options": ["线粒体", "核糖体", "细胞核", "高尔基体"],
     "answer_index": 3, "back": "细胞核含 DNA"}, "choice")
check("选择题：标准输入归一化成功", c and c["type"] == "choice")
opts = (c or {}).get("options", "").splitlines()
check("选择题：选项写成了每行一项", len(opts) == 4, repr(c and c["options"]))
check("选择题：恰好一个选项带 * 标记",
      sum(1 for o in opts if o.startswith("*")) == 1
      if c else False)
check("选择题：标 * 的正是 answer_index 指的那项",
      c and [o.lstrip("*") for o in opts if o.startswith("*")] == ["细胞核"])

c = card_generator._normalize_card(
    {"front": "Q", "options": ["a", "b", "c"], "correct": "c"}, "choice")
check("选择题：没有 answer_index 时按 correct 文本兜底",
      c and "*c" in c["options"].splitlines())

# 注意：选项在 _norm_choice 里会被洗牌，所以不能断言「第 0 项是乙」——
# 只能断言「带 * 的那项是乙」且「没有任何选项还留着 A)/B. 前缀」。
c = card_generator._normalize_card(
    {"front": "Q", "options": ["A) 甲", "*B) 乙", "C) 丙"]}, "choice")
_lines = c["options"].splitlines() if c else []
check("选择题：剥掉模型自带的 A)/B. 序号",
      c and [o.lstrip("*") for o in _lines if o.startswith("*")] == ["乙"]
      and not any(re.match(r"^[A-Za-z]\s*[).、．:：]", o) for o in _lines),
      repr(c and c["options"]))

c = card_generator._normalize_card({"front": "Q", "options": ["只有一个"]}, "choice")
check("选择题：选项不足 2 个 → 直接判废（不产出残缺卡）", c is None)

# 正确答案被洗牌：模型的默认习惯是把它写在第一个，不洗用户就能靠位置蒙
positions = set()
for _ in range(60):
    x = card_generator._normalize_card(
        {"front": "Q", "options": ["A", "B", "C", "D"], "answer_index": 1}, "choice")
    positions.add([i for i, o in enumerate(x["options"].splitlines())
                   if o.startswith("*")][0])
check("选择题：正确项位置被真正打乱（不会永远在第一个）",
      len(positions) >= 2, "出现过位置 " + str(sorted(positions)))

c = card_generator._normalize_card(
    {"front": "水的化学式是 [[H2O]]，由 [[氢|氢气]] 和氧组成", "back": ""}, "typein")
check("填空题：[[ ]] 原样保留、解析自动补齐",
      c and "[[H2O]]" in c["front"] and "H2O" in c["back"])

c = card_generator._normalize_card(
    {"front": "水的化学式是 ______", "answers": ["H2O"]}, "typein")
check("填空题：模型写成下划线 + answers 数组也能救回来",
      c and c["front"] == "水的化学式是 [[H2O]]")

c = card_generator._normalize_card({"front": "没有挖空的一句话"}, "typein")
check("填空题：完全没有挖空标记 → 判废", c is None)

c = card_generator._normalize_card(
    {"front": "按时间排序", "items": ["秦", "汉", "唐"]}, "order")
check("排序题：条目按行落地", c and c["items"].splitlines() == ["秦", "汉", "唐"])
check("排序题：解析字段自动补正确顺序", c and "秦 → 汉 → 唐" in c["back"])

c = card_generator._normalize_card(
    {"front": "", "items": ["1. 甲", "2. 甲", "乙"]}, "order")
check("排序题：剥掉自带序号并去重（重复项会让题目无解）",
      c and c["items"].splitlines() == ["甲", "乙"], repr(c and c["items"]))

c = card_generator._normalize_card({"front": "配对", "pairs": [["甲", "A"], ["乙", "B"]]}, "match")
check("配对题：[[左,右]] 列表 → 纯文本行", c and c["pairs"] == "甲 :: A\n乙 :: B")

c = card_generator._normalize_card(
    {"pairs": [{"left": "x", "right": "y"}, "a :: b", {"term": "t", "def": "d"}]}, "match")
check("配对题：对象 / 字符串混着来也能解析",
      c and len(c["pairs"].splitlines()) == 3, repr(c and c["pairs"]))

c = card_generator._normalize_card({"pairs": [["甲", "A"]]}, "match")
check("配对题：不足 2 组 → 判废", c is None)

print("")
print("== 2. 重修：结构化字段不能被吞掉 ==")

old = {"type": "choice", "front": "旧题干", "options": "*甲\n乙", "back": "旧解析"}
m = card_generator.merge_regenerated(old, "choice", {"front": "新题干", "back": "新解析"})
check("重修：模型只改题干时选项原样保留", m["options"] == "*甲\n乙", repr(m["options"]))
check("重修：模型给出新选项时以新的为准",
      "*Q" in card_generator.merge_regenerated(
          old, "choice", {"front": "Q", "options": ["P", "Q"], "answer_index": 2}
      )["options"])
check("重修：模型返回垃圾时整卡原样退回（不产生空卡）",
      card_generator.merge_regenerated(old, "choice", {"front": "x"})["options"]
      == "*甲\n乙")

spec = card_generator.regen_format_spec("order")
check("重修：prompt 形状说明包含 items 键", "items" in spec)
check("重修：四种互动题型都有形状说明", all(
    card_generator.regen_format_spec(t) for t in card_generator.INTERACTIVE_TYPES))

print("")
print("== 3. 质检：说不合格就得不合格 ==")

good = {"type": "choice", "front": "Q", "options": "甲\n*乙\n丙", "back": "解析"}
check("质检：正常选择题通过", quality_check.check_card(good)["ok"])

bad = dict(good, options="甲\n乙\n丙")
r = quality_check.check_card(bad)
check("质检：没标正确项 → 拦下", not r["ok"] and any("没有标出" in p for p in r["problems"]),
      str(r["problems"]))

bad = dict(good, options="*甲\n*乙")
r = quality_check.check_card(bad)
check("质检：标了两个正确项 → 拦下", not r["ok"] and any("标了 2 个" in p for p in r["problems"]),
      str(r["problems"]))

r = quality_check.check_card({"type": "typein", "front": "没有挖空", "back": "x"})
check("质检：填空题缺 [[ ]] → 拦下", not r["ok"], str(r["problems"]))

r = quality_check.check_card({"type": "order", "front": "Q", "items": "甲\n甲", "back": "x"})
check("质检：排序题条目重复 → 拦下", not r["ok"], str(r["problems"]))

r = quality_check.check_card({"type": "match", "front": "Q", "pairs": "甲 :: A\n乙没有分隔符", "back": "x"})
check("质检：配对题少分隔符 → 拦下", not r["ok"], str(r["problems"]))

r = quality_check.check_card(
    {"type": "match", "front": "Q", "pairs": "甲 :: A\n甲 :: B", "back": "x"})
check("质检：配对题左侧重复 → 拦下", not r["ok"], str(r["problems"]))

# 原来的三种题型不能被互动题型的规则误伤
for t, card in (
    ("qa", {"type": "qa", "front": "Q", "back": "A"}),
    ("cloze", {"type": "cloze", "front": "A {{c1::B}} C", "back": "A B C"}),
    ("vocab", {"type": "vocab", "front": "apple", "back": "苹果"}),
):
    check("质检：%s 卡不受互动规则影响" % t, quality_check.check_card(card)["ok"])

print("")
print("== 4. 打包：真打真解，字段值必须落到 Anki 里 ==")

cases = [
    ("interactive_choice", "choice", {"front": "Q", "options": "甲\n*乙\n丙", "back": "解析"}),
    ("interactive_typein", "typein", {"front": "水的化学式是 [[H2O]]", "back": "解析"}),
    ("interactive_order", "order", {"front": "排序", "items": "一\n二\n三", "back": "解析"}),
    ("interactive_match", "match", {"front": "配对", "pairs": "甲 :: A\n乙 :: B", "back": "解析"}),
]
want = {
    "interactive_choice": ("Options", "甲\n*乙\n丙"),
    "interactive_typein": ("Front", "水的化学式是 [[H2O]]"),
    "interactive_order": ("Items", "一\n二\n三"),
    "interactive_match": ("Pairs", "甲 :: A\n乙 :: B"),
}
for tid, kind, card in cases:
    model, flds = read_back_models([card], tid)
    names = [x["name"] for x in model["flds"]]
    field, expect = want[tid]
    idx = names.index(field)
    got = flds[0].split("\x1f")[idx]
    check("%-18s 字段结构正确" % tid, names == templates_repo.get_template(tid)["fields"],
          str(names))
    check("%-18s %s 字段值落到 .apkg 里" % (tid, field), got == expect, repr(got))

print("")
print("== 5. 打包：内联的运行时必须是逐字原文（离线可跑的前提）==")

ix_js = (ROOT / "static" / "ix.js").read_text(encoding="utf-8")
ix_css = (ROOT / "static" / "ix.css").read_text(encoding="utf-8")
model, _ = read_back_models([cases[0][2]], "interactive_choice")
tmpl = model["tmpls"][0]
check("打包：qfmt 里是逐字的 ix.js", ix_js in tmpl["qfmt"])
check("打包：afmt 里是逐字的 ix.js", ix_js in tmpl["afmt"])
check("打包：模型 CSS 里是逐字的 ix.css", ix_css in model["css"])
check("打包：模型 CSS 里也含词典块样式（.dict-entry）", ".dict-entry" in model["css"])

print("")
print("== 6. 模板注册表一致性 ==")

check("注册表：四种互动模板都在", all(
    t in templates_repo.TEMPLATES for t in templates_repo.IX_TEMPLATE_BY_TYPE.values()))
check("注册表：模板声明与映射表互逆", all(
    templates_repo.interactive_type(tid) == kind
    for kind, tid in templates_repo.IX_TEMPLATE_BY_TYPE.items()))
check("注册表：互动模板都不是 cloze 模型（[[ ]] 是自己的语法）", all(
    not templates_repo.is_cloze_template(tid)
    for tid in templates_repo.IX_TEMPLATE_BY_TYPE.values()))
check("注册表：模型 ID 全局唯一（重复会让 Anki 报记事类型冲突）",
      len(set(apkg_builder._TEMPLATE_MODEL_IDS.values()))
      == len(apkg_builder._TEMPLATE_MODEL_IDS))
check("注册表：字段别名覆盖 Options/Items/Pairs",
      all(k in apkg_builder._FIELD_ALIAS for k in ("options", "items", "pairs")))
check("注册表：list_templates 暴露 interactive 字段",
      all("interactive" in t for t in templates_repo.list_templates()))

print("-" * 74)
if all(RESULTS):
    print("全部 %d 项通过" % len(RESULTS))
    sys.exit(0)
print("%d 项失败" % RESULTS.count(False))
sys.exit(1)
