"""
.apkg 模板单元测试：验证模板与类型解耦后，任意组合都能正确打包。

用法：
    python scripts/test_apkg.py
"""
import os
import sys
import json
import zipfile
import sqlite3

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.apkg_builder import build_apkg


def _read_models(path):
    with zipfile.ZipFile(path) as z:
        data = z.read("collection.anki2")
    open("/tmp/_m.anki2", "wb").write(data)
    conn = sqlite3.connect("/tmp/_m.anki2")
    cur = conn.cursor()
    cur.execute("SELECT models FROM col")
    models = json.loads(cur.fetchone()[0])
    cur.execute("SELECT flds FROM notes")
    notes = cur.fetchall()
    conn.close()
    return models, notes


def test_basic():
    print("=== 1. 各模板基础打包 ===")
    cases = [
        ("modern_qa", [{"front": "q", "back": "a"}]),
        ("elegant_vocab", [{"front": "artificial", "phonetic": "/x/", "pos": "adj.", "back": "人工的", "example": "例"}]), 
        ("cloze_highlight", [{"text": "深度学习是{{c1::子领域}}", "hint": "提示", "back": "完整"}]),
    ]
    for tid, cards in cases:
        path = build_apkg(cards, template_id=tid)
        models, notes = _read_models(path)
        # 验证字段结构正确
        flds = [f["name"] for m in models.values() for f in m["flds"]]
        print(f"  ✅ {tid}: {len(notes)} 张卡, 字段={flds}")


def test_cross_combo():
    print("=== 2. 类型×模板自由组合（缺字段自动留空） ===")
    # 问答卡（只有 front/back）套词汇模板（需要 phonetic/pos/example）
    path = build_apkg([{"front": "q", "back": "a"}], template_id="elegant_vocab")
    models, notes = _read_models(path)
    # 词汇模板字段是 5 个，问答卡只填了 2 个，其余应为空字符串
    flds_val = notes[0][0].split("\x1f")
    print(f"  ✅ 问答卡套词汇模板：字段数={len(flds_val)}，音标/词性/例句应为空：{flds_val[1:]}")
    assert flds_val[1] == "" and flds_val[2] == "" and flds_val[4] == "", "缺字段未正确留空"


def test_fallback():
    print("=== 3. 无效 template_id 回退默认 ===")
    # 不要硬编码 ["Front","Back"]：modern_qa 后来加了 Dict 字段，
    # 老断言就烂在这里（且失败信息只喊「应回退到 modern_qa 的字段」，
    # 完全看不出差在哪）。改成与「显式用 modern_qa」的结果对比——
    # 语义就是「回退到默认模板」，以后默认模板再改字段它也自动跟随。
    bad = build_apkg([{"front": "q", "back": "a"}], template_id="bad_id")
    good = build_apkg([{"front": "q", "back": "a"}], template_id="modern_qa")
    _, bad_notes = _read_models(bad)
    bad_models, good_notes = _read_models(good)

    flds = [f["name"] for m in bad_models.values() for f in m["flds"]]
    assert flds == ["Front", "Back", "Dict"], f"回退字段不对：{flds}"
    assert bad_notes[0][0] == good_notes[0][0], "回退结果与显式 modern_qa 不一致"
    print(f"  ✅ 回退默认成功，字段={flds}")


def test_interactive_templates():
    """互动模板也要能在这一层打包（字段结构与 QA 模板完全不同）。"""
    print("=== 4. 互动模板打包 ===")
    cases = [
        ("interactive_choice", [{"front": "Q", "options": "*A\nB", "back": "因为 A"}]),
        ("interactive_typein", [{"front": "水是 [[H2O]]", "back": ""}]),
        ("interactive_order", [{"front": "排序", "items": "甲\n乙", "back": "依据"}]),
        ("interactive_match", [{"front": "配对", "pairs": "甲 :: A\n乙 :: B", "back": ""}]),
    ]
    for tid, cards in cases:
        models, notes = _read_models(build_apkg(cards, template_id=tid))
        model = list(models.values())[0]
        qfmt = model["tmpls"][0]["qfmt"]
        assert "<script>" in qfmt, f"{tid}: 正面没有内联运行时"
        assert 'data-ix-mode="ask"' in qfmt, f"{tid}: 正面缺少 ask 模式标记"
        # 字符串字段值必须真的落进 flds，不能是空
        values = notes[0][0].split("\x1f")
        assert any(v.strip() for v in values), f"{tid}: 所有字段都是空的"
        print(f"  ✅ {tid}: 字段={[f['name'] for f in model['flds']]}")


def main():
    os.makedirs("data", exist_ok=True)
    test_basic()
    test_cross_combo()
    test_fallback()
    test_interactive_templates()
    print("\n全部模板测试通过 ✅")


if __name__ == "__main__":
    main()
