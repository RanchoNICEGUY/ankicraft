"""
格式质检（纯规则，零 token 消耗）。

第一版只做「格式质检」：
- 字段是否为空
- 是否含明显乱码/截断
- 字段长度是否合理

返回每张卡是否合格 + 原因。不合格的卡会被标记，前端可提示用户「免费重生成」。

v4 增补互动题型专项：选择题必须恰好标出一个正确项、填空题必须有挖空标记、
排序/配对必须有足够条目。这类校验**只能在这里做**：
生成端已经尽力兜底，但「兜不住」的情况（模型没标正确项）不能靠猜，
必须如实标出来让用户看见并重修，否则导出的卡片是做不了题的废卡。

⚠️ 这里的分隔符/标记约定必须与 static/ix.js 的解析逻辑保持一致
（* 标正确项、[[ ]] 挖空、:: 配对）。改一边就要回头看另一边。
"""
import re
from typing import List, Dict

from app.card_rules import FRONT_MAX_CHARS, BACK_MAX_CHARS

# Anki 挖空语法：{{c1::答案}} 或 {{c2::答案}} 等
CLOZE_RE = re.compile(r"\{\{c\d+::.+?\}\}")

# 互动题型：各字段的书写约定（与 static/ix.js 对应）
_OPT_MARK_RE = re.compile(r"^\s*[*＊✓✔√+]\s*")
_INLINE_BLANK_RE = re.compile(r"\[\[.+?\]\]")
_PAIR_SEP_RE = re.compile(r"\s*(?:::|\|｜|=>|→)\s*")

_INTERACTIVE_TYPES = ("choice", "typein", "order", "match")


# 乱码判定：白名单外的字符「**连续**出现 5 个以上」才算异常。
#
# 🔴 曾经的真 bug：docstring 写的是「连续 5 个以上」，实现却是
#    `len(re.findall(..., text)) > 5` —— 数的是**总数**而不是连续段。
#    于是卡片里只要散落着 6 个白名单外的符号就判「疑似乱码」。
#    互动题型正好踩中：填空题正面天然含 `[[ ]]` `[[ ]]` 共 8 个括号字符，
#    结果**每张填空卡的正面都被判乱码** → 用户一生成就看到「免费重生成」提示，
#    而卡片内容完全正常。这类「误报」比漏报更伤，因为它会诱导用户重做无问题的卡。
#    → 教训：注释与实现不一致时，以注释表达的**意图**为准去改实现。
#
# 白名单里额外放行互动/挖空语法用到的符号：[] * | ｜ → > + - / _ = ~ { }
_GARBLE_RE = re.compile(
    r"[^\u4e00-\u9fffA-Za-z0-9\s"
    r"，。！？、；：“”‘’（）《》—…·,.!?;:'\"()"
    r"\[\]\{\}*｜|→>+\-/_\=~]"
    r"{5,}"
)

# 旧版保留一处兼容名，避免外部引用报 AttributeError（本模块内已不再使用）
_WEIRD_RE = _GARBLE_RE


def _is_garbled(text: str) -> bool:
    """粗略判断是否含乱码（替换字符、或连续 5 个以上的异常符号）。"""
    if not text:
        return True
    # 替换字符 \ufffd 是编码损坏的典型标志
    if "\ufffd" in text:
        return True
    # 关键：用 {5,} 匹配**连续**段；不能 findall 之后数总数（见上方注释）。
    return bool(_GARBLE_RE.search(text))


def _too_long(text: str, limit: int = 2000) -> bool:
    return len(text) > limit


# 「一卡多考点」启发式：背面出现多个并列结论的常见写法。
# 只做软提示（warning 级别），不判硬失败——因为「；」「、」也可能
# 只是一个考点内部的正常列举。真正判定交给语义质检。
_MULTI_POINT_RE = re.compile(
    r"(?:^|\s)(?:\d+[.、)]|[①-⑨]|[一二三四五六七八九十]+[、])"
)


def _multi_point_hint(text: str) -> bool:
    """背面是否疑似塞了多个并列考点（启发式）。"""
    if not text:
        return False
    # 出现 2 个以上的编号点，且每个点后都有内容
    marks = _MULTI_POINT_RE.findall(text)
    return len(marks) >= 2


def _check_cloze_syntax(text: str) -> bool:
    """填空卡正面必须包含有效的 {{c1::...}} 挖空语法。"""
    return bool(CLOZE_RE.search(text))


def _nonempty_lines(text) -> list:
    return [x.strip() for x in str(text or "").splitlines() if x.strip()]


def _check_interactive(card: Dict, ctype: str) -> List[str]:
    """互动题型专项质检。返回问题列表。"""
    problems = []

    if ctype == "choice":
        opts = _nonempty_lines(card.get("options"))
        if len(opts) < 2:
            problems.append("选择题选项不足 2 个")
        marked = sum(1 for o in opts if _OPT_MARK_RE.match(o))
        if marked == 0:
            problems.append("选择题没有标出正确答案（正确选项行首需加 *）")
        elif marked > 1:
            problems.append("选择题标了 %d 个正确答案（应只有 1 个）" % marked)
        if any(len(_OPT_MARK_RE.sub("", o)) > 80 for o in opts):
            problems.append("选择题有选项过长（建议 ≤80 字）")

    elif ctype == "typein":
        if not _INLINE_BLANK_RE.search(str(card.get("front") or "")):
            problems.append("填空题没有挖空标记（需要 [[答案]]）")

    elif ctype == "order":
        items = _nonempty_lines(card.get("items"))
        if len(items) < 2:
            problems.append("排序题条目不足 2 个")
        elif len(set(items)) != len(items):
            problems.append("排序题有条目重复（重复项会让题目无解）")
        elif len(items) > 8:
            problems.append("排序题条目过多（%d 条，建议 ≤8 条）" % len(items))

    elif ctype == "match":
        lines = _nonempty_lines(card.get("pairs"))
        pairs = [l for l in lines if len(_PAIR_SEP_RE.split(l)) == 2
                 and all(p.strip() for p in _PAIR_SEP_RE.split(l))]
        if len(lines) < 2:
            problems.append("配对题不足 2 组")
        elif len(pairs) != len(lines):
            problems.append("配对题有 %d 行缺少分隔符（左右需用 :: 分隔）"
                            % (len(lines) - len(pairs)))
        else:
            lefts = [_PAIR_SEP_RE.split(l)[0].strip() for l in pairs]
            rights = [_PAIR_SEP_RE.split(l)[1].strip() for l in pairs]
            if len(set(lefts)) != len(lefts) or len(set(rights)) != len(rights):
                problems.append("配对题左右两侧有重复项（会导致一题多解）")

    return problems


def check_card(card: Dict[str, str]) -> Dict:
    """
    检查单张卡。

    返回：{"ok": bool, "problems": [硬失败原因], "warnings": [软提示]}
    - problems：会导致卡片不可用的问题（空字段、乱码、挖空语法缺失等）。
    - warnings：不影响可用、但影响质量的问题（过长、一卡多考点），
      前端可提示用户「建议拆卡」，但不强制重修。
    """
    problems = []
    warnings = []
    ctype = card.get("type", "qa")
    front = str(card.get("front") or "").strip()
    back = str(card.get("back") or "").strip()

    if not front:
        problems.append("正面为空")
    if not back:
        problems.append("背面为空")
    if front and _is_garbled(front):
        problems.append("正面疑似乱码")
    if back and _is_garbled(back):
        problems.append("背面疑似乱码")

    # 简洁性（软提示，不判硬失败）：正面/背面过长，说明塞了答案或堆了百科。
    # 用 card_rules 里的阈值，与提示词要求保持一致。
    if front and len(front) > FRONT_MAX_CHARS:
        warnings.append(f"正面偏长（{len(front)} 字，建议 ≤{FRONT_MAX_CHARS} 字）")
    if back and len(back) > BACK_MAX_CHARS:
        warnings.append(f"背面偏长（{len(back)} 字，建议 ≤{BACK_MAX_CHARS} 字）")

    # 一卡多考点（软提示）
    if back and _multi_point_hint(back):
        warnings.append("背面疑似含多个考点，建议拆成多张卡")

    # 填空卡专项：正面必须含有效挖空语法
    if ctype == "cloze" and front and not _check_cloze_syntax(front):
        problems.append("填空卡未包含有效的 {{c1::...}} 语法")

    # 互动题型专项
    if ctype in _INTERACTIVE_TYPES:
        problems.extend(_check_interactive(card, ctype))

    return {"ok": len(problems) == 0, "problems": problems, "warnings": warnings}


def check_cards(cards: List[Dict[str, str]]) -> Dict:
    """
    批量质检。

    返回：{"total": n, "passed": m, "failed": k, "results": [...]}
    """
    results = [check_card(c) for c in cards]
    passed = sum(1 for r in results if r["ok"])
    failed = len(results) - passed
    return {
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "results": results,
    }
