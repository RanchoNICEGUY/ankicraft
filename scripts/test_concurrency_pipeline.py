"""
两阶段并发流水线回归测试：覆盖本轮修复的几个关键 bug。

修复内容：
1. apkg_builder.py 缺 `import re` → vocab 卡带 _chunk_title 且无 lesson 时导出崩溃。
2. estimate_target_count 用「课时数」而非「词目数」估算 → 912 词只估 101 张卡。
3. lesson 字段未规范化 → 「课时 1」「课时1」「Lesson 5」被当成不同标签。

用法：
    python scripts/test_concurrency_pipeline.py
"""
import os
import sys
import re
import zipfile
import sqlite3

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.card_generator import estimate_target_count, plan_document_workers, _count_lesson_words
from app.apkg_builder import build_apkg, _normalize_lesson_tag


def _make_lesson_text(n_lessons: int, words_per_lesson: int) -> str:
    """构造「课时N + 词条串」形态的模拟词汇清单。"""
    lines = ["词汇清单", f"{n_lessons} 课时"]
    for i in range(1, n_lessons + 1):
        lines.append(f"课时{i} Topic{i}")
        words = "  ".join(f"word{i}_{w}" for w in range(words_per_lesson))
        lines.append(words)
    return "\n".join(lines)


def test_lesson_word_count():
    print("=== 1. 词目数统计 ===")
    text = _make_lesson_text(100, 16)
    cnt = _count_lesson_words(text)
    print(f"  100 课时 × 16 词 = 期望 1600，实测 {cnt}")
    assert cnt == 1600, f"词目数统计错误：{cnt}"
    print("  ✅ 词目数统计正确")


def test_estimate_uses_word_count():
    print("=== 2. 估算按词目数而非课时数 ===")
    # 用不触 1500 上限的中等词表验证缩放（1600 词会触发平顶保护）
    text = _make_lesson_text(100, 16)  # 1600 词 → ai 模式触 1500 上限
    est = estimate_target_count(text, "ai")
    print(f"  1600 词 → ai 模式估算 {est}（旧实现只给 100~120）")
    assert est >= 800, f"估算过低，仍按课时数截断：{est}"

    # 用小词表验证 more/less 缩放不被上限干扰
    small = _make_lesson_text(30, 6)  # 180 词
    s_ai = estimate_target_count(small, "ai")
    s_more = estimate_target_count(small, "more")
    s_less = estimate_target_count(small, "less")
    print(f"  180 词 → ai={s_ai} more={s_more} less={s_less}")
    assert s_more > s_ai > s_less, f"缩放异常：ai={s_ai} more={s_more} less={s_less}"
    print("  ✅ 估算按词目数，缩放正确")


def test_plan_worker_split_by_words():
    print("=== 3. worker 按词目密度切分 ===")
    text = _make_lesson_text(100, 16)  # 1600 词 → 期望约 15 个 worker
    plan = plan_document_workers(text, card_type="vocab")
    n = len(plan["chunks"])
    print(f"  1600 词 → {n} 个 worker（旧实现固定 7 个）")
    assert n >= 9, f"worker 数过少，仍按课时粗切：{n}"
    # 每个 chunk 词目数应接近 WORDS_PER_WORKER(110)
    for c in plan["chunks"]:
        w = _count_lesson_words(c["text"])
        # 允许首尾 chunk 有偏差，但不应超过单 worker 产出能力的 2 倍
        assert w <= 260, f"chunk 词目过多：{c['title']} 有 {w} 词"
    print("  ✅ worker 按词目切分均匀")


def test_apkg_export_with_chunk_title():
    print("=== 4. 导出带 _chunk_title 的卡（re 缺失 bug 回归） ===")
    # 这是最容易触发 NameError 的场景：vocab 卡有 _chunk_title 但无 lesson
    cards = [
        {"front": "able", "back": "能够的", "_chunk_title": "课时 1~12"},
        {"front": "ability", "back": "能力", "_chunk_title": "课时 1~12"},
    ]
    path = build_apkg(cards, template_id="elegant_vocab")
    print(f"  导出成功：{path}")
    # 验证 tag 正确提取
    with zipfile.ZipFile(path) as z:
        data = z.read("collection.anki2")
    open("/tmp/_reg.anki2", "wb").write(data)
    conn = sqlite3.connect("/tmp/_reg.anki2")
    tags = [r[0] for r in conn.execute("SELECT tags FROM notes")]
    conn.close()
    print(f"  note tags: {tags}")
    assert any("课时1" in t for t in tags), f"tag 未正确提取课时号：{tags}"
    print("  ✅ 导出不再崩溃，tag 正确")


def test_lesson_tag_normalize():
    print("=== 5. lesson 字段规范化 ===")
    cases = {
        "课时1": "课时1",
        "课时 1": "课时1",
        "Lesson 5": "课时5",
        "第3课": "课时3",
        "课时 12~15": "课时12",
        "foobar": "",
        "": "",
        None: "",
    }
    for raw, want in cases.items():
        got = _normalize_lesson_tag(raw)
        assert got == want, f"{raw!r} → {got!r}，期望 {want!r}"
    print("  ✅ lesson 字段规范化正确")


def main():
    test_lesson_word_count()
    test_estimate_uses_word_count()
    test_plan_worker_split_by_words()
    test_apkg_export_with_chunk_title()
    test_lesson_tag_normalize()
    print("\n全部并发流水线回归测试通过 ✅")


if __name__ == "__main__":
    main()
