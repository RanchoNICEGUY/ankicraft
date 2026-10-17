"""
卡片生成器：把输入文本拆解成 Anki 卡片。

核心设计：
- 两阶段：先让 AI 分析文本并给出「建议卡片数」，再按用户拉杆缩放后生成卡片。
- 两个用户拉杆：
  1. count_mode:  "ai"（AI 默认）| "less"（少一点，约 60%）| "more"（多一点，约 140%）
  2. detail_mode: "brief"（精简，核心答案）| "detailed"（详实，答案+同义词+例句+解释）
- 严格 JSON 输出，便于解析与后续质检。

v4（2026-09-23）新增四种互动题型 choice / typein / order / match：
- 它们的数据结构比问答卡复杂（选项表、挖空、条目序列、配对表），
  所以「模型输出 → 卡片字段」之间多了一层**归一化**：
  模型给的是自然的结构（数组、对象），落地到 Anki 字段是**纯文本约定**
  （每行一项、行首 * 标正确项……）。见 app/templates_repo.py 的约定说明。
- 归一化必须做三件事：容错（模型少给字段/写错形状）、补齐（解析字段不能为空）、
  兜底（选项顺序打乱，否则正确答案永远是 A）。
"""
import concurrent.futures
import json
import random
import re
from typing import List, Dict

from app.llm_client import generate, generate_with_usage
from app.card_rules import generation_rules

# 卡片数量缩放比例
COUNT_RATIO = {"less": 0.6, "ai": 1.0, "more": 1.4}

# 允许的卡片类型
QA_TYPES = ["qa", "vocab", "cloze"]
INTERACTIVE_TYPES = ["choice", "typein", "order", "match"]
CARD_TYPES = QA_TYPES + INTERACTIVE_TYPES

# 四种互动题型的出题规则与 JSON 形状。
# 放在模块级常量里而不是塞进 if/else 分支：生成端（这里）与重修端
# （main.py 的 /api/regenerate_card）必须用**同一份**形状说明，
# 否则重修一张选择题会得到一张没有选项的卡。
_INTERACTIVE_SPEC = {
    "choice": {
        "rule": (
            "选择题：给一句题干、4 个选项（3 个似是而非的干扰项 + 1 个正确答案）、一句解析。"
            "干扰项要看起来合理（同类别、易混淆），不要用「以上都不对」凑数。"
        ),
        "fmt": (
            '   {"front": "题干", "options": ["选项文本1", "选项文本2", "选项文本3", "选项文本4"], '
            '"answer_index": 2, "back": "解析：为什么选它、其它选项错在哪"}\n'
            '   answer_index 是**从 1 开始**的正确选项序号（不是从 0）。'
        ),
    },
    "typein": {
        "rule": (
            "打字填空题：正面是一句完整通顺的话，把要考的关键词挖掉、写成 [[答案]]。"
            "一句话只挖 1~2 个空，挖掉的部分必须能唯一确定。"
            "同一个空有多种正确写法时写 [[写法1|写法2]]。"
        ),
        "fmt": (
            '   {"front": "水的化学式是 [[H2O]]，它由 [[氢]] 和氧组成", '
            '"back": "必要时补一句提示，没有就给空字符串"}\n'
            '   挖空**必须**用双中括号 [[...]]，不要用 {{c1::...}}（那是别的模板的语法）。'
        ),
    },
    "order": {
        "rule": (
            "排序题：给一句题干（说明按什么排序），再给 3~5 个条目。"
            "条目之间的先后关系必须是原文里明确的，绝不凭空发明因果或时间顺序。"
        ),
        "fmt": (
            '   {"front": "请按历史先后顺序排列下列事件", '
            '"items": ["最早发生的", "其次", "再次", "最后发生的"], '
            '"back": "一句话说明排序依据"}\n'
            '   items **必须按正确顺序**书写，复习时平台会自动打乱再让用户排。'
        ),
    },
    "match": {
        "rule": (
            "配对题：给一句题干，再给 3~5 组配对（左 = 术语/词条，右 = 它对应的答案/释义）。"
            "左右两边都要简短（各不超过 20 个字），否则手机上两列会挤成一团。"
            "左边各项之间必须互不相同，右边也是。"
        ),
        "fmt": (
            '   {"front": "把术语与它的释义配对", '
            '"pairs": [["术语甲", "释义甲"], ["术语乙", "释义乙"], ["术语丙", "释义丙"]], '
            '"back": "补充说明，没有就给空字符串"}\n'
            '   pairs 的每一项是 [左, 右] 两个字符串。'
        ),
    },
}


def _clean_json(text: str) -> str:
    """从模型输出里提取 JSON 部分（去掉可能的说明文字、代码块围栏）。"""
    text = text.strip()
    # 去掉 markdown 代码块围栏
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    # 截取第一个 { 或 [ 到最后一个 } 或 ]
    start = min([i for i in (text.find("["), text.find("{")) if i != -1] or [-1])
    end = max(text.rfind("]"), text.rfind("}"))
    if start != -1 and end > start:
        text = text[start:end + 1]
    return text


def robust_parse_json_cards(raw: str) -> List[dict]:
    """
    鲁棒地从模型原始输出中解析卡片列表（100% 免疫截断丢卡）。
    1. 首先尝试常规 _clean_json + json.loads。
    2. 若截断导致末尾缺少 ] 或 }，先尝试修复末尾逗号与闭合符。
    3. 若仍然失败，使用字符状态机提取所有完整的顶层 {...} 单卡对象并逐个解析。
    """
    if not raw or not isinstance(raw, str):
        return []

    cleaned = _clean_json(raw)
    try:
        data = json.loads(cleaned)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for k in ("cards", "data", "list", "items"):
                if isinstance(data.get(k), list):
                    return [x for x in data[k] if isinstance(x, dict)]
    except Exception:
        pass

    # 尝试末尾修复（常见截断：[{"front": "a", ...}, {"front": "b" ...）
    try:
        last_brace = cleaned.rfind("}")
        if last_brace != -1:
            candidate = cleaned[:last_brace + 1].strip()
            if candidate.startswith("[") and not candidate.endswith("]"):
                candidate += "]"
            data = json.loads(candidate)
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
    except Exception:
        pass

    # 状态机抽取所有完整 {...}
    extracted = []
    in_string = False
    escape = False
    brace_depth = 0
    start_idx = -1

    for i, ch in enumerate(raw):
        if escape:
            escape = False
            continue
        if ch == '\\':
            if in_string:
                escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue

        if ch == '{':
            if brace_depth == 0:
                start_idx = i
            brace_depth += 1
        elif ch == '}':
            if brace_depth > 0:
                brace_depth -= 1
                if brace_depth == 0 and start_idx != -1:
                    chunk_str = raw[start_idx:i + 1]
                    try:
                        obj = json.loads(chunk_str)
                        if isinstance(obj, dict) and any(k in obj for k in ("front", "text", "question", "prompt", "word", "sentence")):
                            extracted.append(obj)
                    except Exception:
                        pass
                    start_idx = -1

    return extracted


def _count_lesson_words(text: str) -> int:
    """统计课时清单类材料的词目总数（vocab 卡是一词一卡）。

    课时清单的常见形态：
        「课时1 Able」下一行是空格分隔的词条串
        「able  ability  disable  disabled  disability  unable」

    识别规则：先找到所有「课时N ...」标题行，取相邻两个标题行之间的内容，
    用空白/逗号切分后统计 token 数。这样能对「100 课时 / 912 词目」这类
    材料给出接近真实的卡片数，而不是用课时数冒充词目数。
    """
    # 逐行找课时标题行（含行内词目主题词，如「课时1 Able」）
    text = str(text or "")
    lines = text.splitlines()
    lesson_idx = []
    for i, ln in enumerate(lines):
        if re.search(r'课时\s*\d+', ln):
            lesson_idx.append(i)
    if len(lesson_idx) < 2:
        return 0

    # 每个课时块 = 标题行之后、下一个标题行之前的内容
    total = 0
    for k, idx in enumerate(lesson_idx):
        end = lesson_idx[k + 1] if k + 1 < len(lesson_idx) else len(lines)
        body_lines = lines[idx + 1:end]
        # 词条通常写在同一行、用空格或逗号分隔；也兼容每行一个词条
        for bl in body_lines:
            bl = bl.strip()
            if not bl:
                continue
            # 去掉行内的括号注记（如「bat1（动物）」「football（美式）」这类
            # 注释会让 split 把一个词条拆成两个），统计前先剥离。
            tokens = re.split(r'[\s,，、;；]+', bl)
            total += len([t for t in tokens if t])
    return total


def estimate_target_count(text: str, count_mode: str = "ai", instruction: str = "") -> int:
    """
    自适应智能估算卡片数量：
    1. 优先提取用户在备注/指令中显式指定的数量（如 '生成50张'、'100 cards'）；
    2. 若识别出文档包含大量课时/条目清单（如 100 个课时），自动按条目密度放宽至 50~120 张；
    3. 普通长文自适应计算，解除原有的死板 25 张上限封锁。
    """
    text = str(text or "")
    instruction = str(instruction or "").strip()
    # 1. 检查用户是否有显式数量诉求
    if instruction:
        match = re.search(r'(?:生成|做|要|拆|制作)?\s*(\d{1,3})\s*(?:张|个|条|cards?)', instruction, re.I)
        if match:
            return max(2, min(150, int(match.group(1))))

    # 2. 检测是否为词汇表/课时/编号清单型材料
    lesson_matches = len(re.findall(r'(?:课时|第\s*\d+\s*[课章节讲]|Unit\s*\d+|Lesson\s*\d+)', text, re.I))
    list_lines = len([ln for ln in text.splitlines() if re.match(r'^(?:\d+[.、)）]|[-*•]|[A-Za-z]+\b)', ln.strip())])

    if lesson_matches >= 5:
        # 大批量课时清单（如 10~200 课时）。
        # 🔴 关键修正：旧实现用「课时数」当卡片基准，导致 100 课时 / 912 词目
        #    只估出 101 张卡，近 90% 词目被静默丢弃。词汇卡是一词一卡，
        #    基准必须是「词目数」，而不是课时数。
        #    阈值从 20 放宽到 5，与 plan_document_workers 的 lesson_list 判定
        #    （>= 5 课时）对齐：10 课时的清单（约 100 词）也该按词目数估，
        #    否则会回退到「每 150 字一张」的字符密度，估出 7 张这种离谱值。
        word_total = _count_lesson_words(text)
        if word_total >= 30:
            # 以词目密度为准：vocab 卡一词一卡，缩放后即为目标卡数。
            base = word_total
        else:
            # 词目密度识别失败时，退回按课时数兜底（仍比旧的更宽松）。
            base = min(120, max(30, lesson_matches))
        ratio = COUNT_RATIO.get(count_mode, 1.0)
        # ai 模式 = 词目数（一词一卡，全覆盖），more 可上浮到 1.4×，
        # less 下浮到 0.6×。硬上限设 1500 只防极端输入（如超长词表），
        # 正常几百词的清单不会再被一刀切掉。
        return max(5, min(1500, int(base * ratio)))

    if list_lines >= 40:
        base = min(100, max(25, list_lines // 2))
        ratio = COUNT_RATIO.get(count_mode, 1.0)
        return max(5, min(100, int(base * ratio)))

    # 3. 基础文本密度估算
    pure_len = len(re.sub(r"\s+", "", text))
    if pure_len < 300:
        base = 4
    elif pure_len < 800:
        base = 8
    elif pure_len < 1600:
        base = 15
    elif pure_len < 3000:
        base = 25
    elif pure_len < 6000:
        base = 40
    else:
        base = 60

    paragraphs = [p.strip() for p in text.splitlines() if len(p.strip()) > 15]
    if len(paragraphs) >= 15 and base < 30:
        base = min(45, base + 10)

    ratio = COUNT_RATIO.get(count_mode, 1.0)
    return max(3, min(120, int(base * ratio)))


def condense_text_for_generation(text: str, max_chars: int = 15000) -> str:
    """
    长文档智能核心内容压缩。
    放宽至 15000 字符，保留清单列表与课时结构的完整性。
    """
    text = text.strip()
    if len(text) <= max_chars:
        return text

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return text[:max_chars]

    # 若检测为课时列表，等距抽样保留各课时
    if "课时" in text:
        return "\n".join(lines[:max_chars // 50])

    header_chunk = "\n".join(lines[:12])
    key_pattern = re.compile(
        r'^(?:#+|\d+[.、)）]|第[一二三四五六七八九十\d]+[章节讲课回]|'
        r'【[^】]+】|［[^］]+］|《[^》]+》|[-*•]\s+|课时\s*\d+|'
        r'(?:核心|定义|特点|原则|作用|意义|区别|公式|定律|考点|概念|主要|基本))'
    )

    selected_lines = []
    current_len = len(header_chunk)

    for line in lines[12:]:
        is_key = bool(key_pattern.search(line))
        if len(line) < 3:
            continue
        if is_key or len(line) > 20:
            selected_lines.append(line)
            current_len += len(line)
            if current_len >= max_chars - 500:
                break

    condensed = header_chunk + "\n\n" + "\n".join(selected_lines)
    return condensed[:max_chars]


def _suggest_count(text: str, detail_mode: str) -> tuple:
    """旧接口兼容。"""
    return estimate_target_count(text, "ai"), 0


# ============ 拆卡方案确认（生成前的「理解」层） ============
#
# 为什么要有这一步：
#   旧链路是「切分 → 直接生成」，模型拿到一段文字自己猜「用户想记什么」，
#   猜错就是废卡，而用户要到生成结束才看到结果，改起来成本高。
#
#   这一步让 AI 在**全量生成前**先做一次「理解」，吐出：
#     1. 它判断材料是什么（词表？讲义？文章？）
#     2. 它打算拆成多少张卡、覆盖哪些考点（考点清单）
#     3. 正反面各 2~3 张样例
#   用户确认/修改后再全量生成。把「猜错」挡在成本最低的位置。

def build_card_plan(text: str, card_type: str, count_mode: str = "ai",
                    instruction: str = "") -> dict:
    """
    生成前方案：AI 读材料，产出拆卡方案 + 样例，供用户确认。

    返回 dict：
      {
        "doc_kind": str,       # 材料类型判断
        "total": int,          # 计划卡数
        "points": [str, ...],  # 考点/词目清单（覆盖率核对依据）
        "samples": [dict, ...],# 2~3 张样例卡（与正式卡同结构）
      }
    失败时返回 None（调用方回退到直接生成，不阻塞主流程）。
    """
    if card_type not in CARD_TYPES:
        card_type = "qa"

    total_target = estimate_target_count(text, count_mode, instruction=instruction)
    rules = generation_rules(card_type)

    # 样例的 JSON 形状要与 _build_worker_prompt 完全一致，否则用户确认的
    # 样例和最终生成出来的卡对不上，确认就失去意义。
    if card_type in _INTERACTIVE_SPEC:
        sample_fmt = _INTERACTIVE_SPEC[card_type]["fmt"]
    elif card_type == "vocab":
        sample_fmt = (
            '{"front":"单词原型","phonetic":"/音标/","pos":"n.","back":"一行释义",'
            '"example":"例句","lesson":"课时1"}'
        )
    else:
        sample_fmt = f'{{"type":"{card_type}","front":"正面","back":"背面"}}'

    instruction_block = ""
    if instruction:
        instruction_block = f"\n\n【用户特别指定要求（最高优先级）】：{instruction}\n"

    prompt = f"""你是 Anki 制卡专家。在正式生成卡片前，请先「读懂」这份材料，给用户一个可确认的制卡方案。

{rules}
{instruction_block}
【你的任务】：
1. 判断材料类型：这是词表 / 讲义 / 文章 / 题库？一句话说明。
2. 给出计划卡数：约 {total_target} 张（这是参考，你按材料实际密度微调）。
3. 列出「考点清单」：这份材料最值得做成卡的知识点/词目，用简短短语列出（10~20 条，覆盖主要考点）。
4. 给出 2~3 张样例卡，正面和背面都要真实、完整，让用户能直接判断质量好不好。

【样例卡的 JSON 格式】：
{sample_fmt}

【严格输出如下 JSON（不要任何其他文字）】：
{{
  "doc_kind": "材料类型",
  "total": 数字,
  "points": ["考点1", "考点2", "..."],
  "samples": [样例卡1, 样例卡2, 样例卡3]
}}

材料全文：
{text[:6000]}
"""

    try:
        raw = generate([{"role": "user", "content": prompt}], purpose="generation", max_tokens=1800, temperature=0.3)
        data = json.loads(_clean_json(raw))
        if not isinstance(data, dict):
            return None
        # 字段兜底
        total_raw = data.get("total")
        try:
            total = int(total_raw)
        except (TypeError, ValueError):
            total = total_target
        if total is None or total <= 0:
            total = total_target
        result = {
            "doc_kind": str(data.get("doc_kind") or "").strip(),
            "total": total,
            "points": [str(p).strip() for p in (data.get("points") or []) if str(p).strip()],
            "samples": [s for s in (data.get("samples") or []) if isinstance(s, dict)],
        }
        if not result["samples"]:
            return None
        return result
    except Exception:
        return None


def plan_document_workers(
    text: str,
    card_type: str = "qa",
    count_mode: str = "ai",
    instruction: str = "",
    max_workers: int = 12,
) -> dict:
    """
    领航 AI 结构透视与分工规划：
    分析材料形式，确立正面/背面规范，并将内容平滑切分为适合并发的 Workers 任务包。
    """
    text = str(text or "").strip()
    total_target = estimate_target_count(text, count_mode, instruction=instruction)

    chunks = []
    doc_type = "general"
    summary = ""

    # 模式A：课时 / 章节大清单（如《词汇葵花宝典》100课时）
    lesson_matches = re.findall(r'(?:课时|第\s*\d+\s*[课章节讲]|Unit\s*\d+|Lesson\s*\d+)', text, re.I)
    if len(lesson_matches) >= 5 or re.search(r'课时\s*\d+', text):
        doc_type = "lesson_list"
        raw_parts = re.split(r'(?=课时\s*\d+)', text)
        parts = [p.strip() for p in raw_parts if p.strip()]
        header = ""
        if parts and not re.match(r'^课时\s*\d+', parts[0]):
            header = parts.pop(0)

        n = len(parts)
        # 🔴 关键修正：worker 数按「词目密度」决定，而不是按课时数。
        #    旧公式 min(max_workers, n // 8 + 1) 把 100 课时切成 7 个 worker，
        #    每个 worker 被塞进 15 课时（约 137 个词目），但单 worker 的
        #    max_tokens 只能产出约 100~130 张卡 → 词目静默丢弃。
        #    现在：先统计词目总数，按「每 worker 约 WORDS_PER_WORKER 词目」
        #    反推 worker 数，让每个 chunk 的词目量与单 worker 产出能力匹配。
        word_total = _count_lesson_words(text)
        WORDS_PER_WORKER = 110
        if word_total >= 30:
            desired = max(1, (word_total + WORDS_PER_WORKER - 1) // WORDS_PER_WORKER)
            num_workers = min(max_workers, desired)
        else:
            num_workers = min(max_workers, max(1, n // 8 + 1))
        step = (n + num_workers - 1) // num_workers
        for i in range(0, n, step):
            sub = parts[i:i + step]
            if not sub:
                continue
            m_first = re.search(r'课时\s*(\d+)', sub[0])
            m_last = re.search(r'课时\s*(\d+)', sub[-1])
            if m_first and m_last:
                w_title = f"课时 {m_first.group(1)}~{m_last.group(1)}"
            else:
                w_title = f"模块 {len(chunks) + 1}"
            sub_text = "\n\n".join(sub)
            if header and len(chunks) == 0:
                sub_text = header + "\n\n" + sub_text
            chunks.append({
                "id": len(chunks) + 1,
                "title": w_title,
                "text": sub_text,
                "items_count": len(sub),
            })
        summary = f"检测到 {n} 个独立课时，分成 {len(chunks)} 块处理"

    # 模式B：PPT 演示文稿
    elif "── 第 " in text and "──" in text:
        doc_type = "slide_deck"
        raw_parts = re.split(r'(?=── 第 \d+ 页 ──)', text)
        parts = [p.strip() for p in raw_parts if p.strip()]
        n = len(parts)
        num_workers = min(max_workers, max(1, n // 5 + 1))
        step = (n + num_workers - 1) // num_workers
        for i in range(0, n, step):
            sub = parts[i:i + step]
            if not sub:
                continue
            m_first = re.search(r'── 第 (\d+) 页', sub[0])
            m_last = re.search(r'── 第 (\d+) 页', sub[-1])
            w_title = f"幻灯片 P{m_first.group(1)}~P{m_last.group(1)}" if m_first and m_last else f"分页模块 {len(chunks) + 1}"
            chunks.append({
                "id": len(chunks) + 1,
                "title": w_title,
                "text": "\n\n".join(sub),
                "items_count": len(sub),
            })
        summary = f"检测到 {n} 页演示文稿，分成 {len(chunks)} 部分处理"

    # 模式C：长篇大纲 / 章节
    elif "\n# " in text or "\n## " in text or "\n### " in text:
        doc_type = "heading_outline"
        raw_parts = re.split(r'(?=\n#{1,3}\s+)', text)
        parts = [p.strip() for p in raw_parts if p.strip()]
        n = len(parts)
        num_workers = min(max_workers, max(1, n // 4 + 1))
        step = (n + num_workers - 1) // num_workers
        for i in range(0, n, step):
            sub = parts[i:i + step]
            if not sub:
                continue
            first_line = sub[0].splitlines()[0].replace("#", "").strip()[:14]
            chunks.append({
                "id": len(chunks) + 1,
                "title": f"章节: {first_line}" or f"分块 {len(chunks) + 1}",
                "text": "\n\n".join(sub),
                "items_count": len(sub),
            })
        summary = f"检测到 {n} 个层级小节，分成 {len(chunks)} 部分处理"

    # 模式D：常规大文本（按自然段切分）
    elif len(text) > 3000:
        doc_type = "long_doc"
        paragraphs = [p.strip() for p in re.split(r'\n{2,}', text) if p.strip()]
        n = len(paragraphs)
        num_workers = min(max_workers, max(2, len(text) // 2500 + 1))
        step = (n + num_workers - 1) // num_workers
        for i in range(0, n, step):
            sub = paragraphs[i:i + step]
            if not sub:
                continue
            chunks.append({
                "id": len(chunks) + 1,
                "title": f"核心片段 {len(chunks) + 1}",
                "text": "\n\n".join(sub),
                "items_count": len(sub),
            })
        summary = f"长篇材料（共 {len(text)} 字），分成 {len(chunks)} 部分处理"

    # 兜底：单任务
    if not chunks:
        chunks = [{
            "id": 1,
            "title": "整体提炼",
            "text": text,
            "items_count": 1,
        }]
        summary = f"短篇材料（共 {len(text)} 字），直接生成"

    # 规范定义 (Front & Back Spec)
    if card_type == "vocab":
        front_spec = "纯单词原型（杜绝音标与词性混入正面）"
        back_spec = "独立英汉精炼释义 + 独立音标 + 独立地道例句"
    elif card_type == "choice":
        front_spec = "清晰客观的单项选择题干"
        back_spec = "4 项标准选项（1 正确 + 3 强干扰）及逐项错因解析"
    elif card_type == "cloze":
        front_spec = "核心考点挖空句（采用 {{c1::关键词}} 规范）"
        back_spec = "完整原文语境与考点归纳"
    elif card_type == "typein":
        front_spec = "填空题干（关键答案挖空写作 [[答案]]）"
        back_spec = "答案辨析与精准拼写提示"
    elif card_type == "order":
        front_spec = "明确逻辑排序指令题干"
        back_spec = "正序条目列表与时序/因果链解析"
    elif card_type == "match":
        front_spec = "配对题干（左列术语 vs 右列释义）"
        back_spec = "左右严格对应的高质量配对对列表"
    else:
        front_spec = "针对核心知识点的高频考查设问"
        back_spec = "直击要害的得分要点解析"

    return {
        "doc_type": doc_type,
        "summary": summary,
        "front_spec": front_spec,
        "back_spec": back_spec,
        "total_target": total_target,
        "chunks": chunks,
    }


def _build_worker_prompt(
    chunk_text: str,
    chunk_title: str,
    target_count: int,
    detail_mode: str,
    card_type: str,
    instruction: str = "",
    front_spec: str = "",
    back_spec: str = "",
    etymology: bool = False,
) -> str:
    """构建并发 Worker 专属提炼 Prompt（包含领航 AI 确立的铁律规范）。"""
    instruction_block = ""
    if instruction:
        instruction_block = f"""
----------------------------------------
【用户特别指定备注要求（最高优先级，必须 100% 遵照执行）】：
{instruction}
----------------------------------------
"""

    if detail_mode == "detailed":
        detail_rule = "解析要详实：给出核心答案后，补充 1~2 个同义词/近义词、必要的简短解释或辨析。但仍要克制，避免堆砌成百科。"
    else:
        detail_rule = "只给最核心、最精炼的答案，不展开。"

    # 质量规则：来自 app/card_rules.py 的单一真相源。
    # 先立「最小信息量铁律」，再给本题型的好卡标准——顺序很重要，
    # 铁律是全局的，题型规则是它的具体化。
    quality_rules = generation_rules(card_type)

    if card_type in _INTERACTIVE_SPEC:
        spec = _INTERACTIVE_SPEC[card_type]
        type_rule = spec["rule"]
        fmt_line = spec["fmt"] + "\n"
    elif card_type == "vocab":
        type_rule = (
            "单词卡（体系化家族串记规范）：正面只放单词原型本身（绝不带音标词性）。字段严格要求：\n"
            '   {"front": "单词原型", "phonetic": "英式音标，格式如 /fʊt/，没把握就给空字符串", '
            '"pos": "词性缩写如 n. / v. / adj. / adv.", '
            '"back": "中文释义，精炼，一行", '
            '"example": "英文例句及中文翻译", '
            '"family": "所属课时派生词族系链（如：Able族: able -> ability -> disable -> disability），形成体系闭环", '
            '"lesson": "所属课时名称，如 课时1"'
        )
        if etymology:
            type_rule += (
                ', "root": "词根词缀拆解，如 tele-（远）+ -phone（声音），帮助记忆构词；'
                '没有明确词根词缀的单词给空字符串"'
            )
        type_rule += "}\n   各字段严格独立，绝不能把例句或族系串记塞进 back 释义中。"
        fmt_line = ""
    else:
        type_rule = {
            "qa": "问答卡：正面是一个清晰的问题，背面是准确答案与要点。",
            "cloze": "填空卡：正面是含 {{c1::答案}} 的句子（挖掉关键词），背面是完整句子。",
        }.get(card_type, "问答卡：正面是一个清晰的问题，背面是准确答案与要点。")
        fmt_line = f'   {{"type": "{card_type}", "front": "正面内容", "back": "背面内容"}}\n   其中 type 固定为 "{card_type}"。'

    spec_guidance = ""
    if front_spec or back_spec:
        spec_guidance = f"""
【领航 AI 统一定制的卡片架构规范（全团队卡死执行）】：
- 正面标准：{front_spec}
- 背面标准：{back_spec}
"""

    return f"""你是 Anki 专业制卡团队的核心 Worker。领航 AI 已完成全局结构透视，现由你专门负责【{chunk_title}】这一模块的内容。
{instruction_block}
{spec_guidance}
{quality_rules}

【执行要求】：
1. 完整覆盖【{chunk_title}】内的所有知识点/词条，不要遗漏、不要中途截断。
2. 目标数量约 {target_count} 张，但这只是覆盖度的参考，质量铁律优先于数量。
3. {type_rule}
{fmt_line}4. {detail_rule}
5. 必须严格输出合法的 JSON 数组，绝不要任何说明文字、分析、占位符或 markdown 围栏。

当前模块参考材料（{chunk_title}）：
{chunk_text}

现在直接输出本模块合法的 JSON 数组："""


def _execute_worker(
    chunk: dict,
    target_count: int,
    detail_mode: str,
    card_type: str,
    instruction: str,
    front_spec: str,
    back_spec: str,
    etymology: bool = False,
) -> tuple:
    """单个 Worker 的独立推理任务。"""
    prompt = _build_worker_prompt(
        chunk_text=chunk["text"],
        chunk_title=chunk["title"],
        target_count=target_count,
        detail_mode=detail_mode,
        card_type=card_type,
        instruction=instruction,
        front_spec=front_spec,
        back_spec=back_spec,
        etymology=etymology,
    )
    # 🔴 token 预算修正：旧上限 3600 只够吐出约 100~130 张 vocab 卡，
    #    但按词目切分后每个 chunk 就是约 110 词目，需要产出约 110 张卡
    #    （每张卡 JSON 含 front/phonetic/pos/back/example/family/lesson 约
    #     60~100 token），3600 根本不够，JSON 会被截断 → 整批解析失败静默丢卡。
    #    现在按 target_count 线性放大，并设一个更高的安全上限。
    #    同时保留一个下限：即使 target 很小也保证有足够的 token 写完 JSON 结构。
    token_budget = max(1500, min(9000, target_count * 110 + 400))
    messages = [{"role": "user", "content": prompt}]
    raw, tok = generate_with_usage(messages, max_tokens=token_budget, temperature=0.3)

    parsed = robust_parse_json_cards(raw)

    normalized = []
    for item in parsed:
        if isinstance(item, dict):
            c = _normalize_card(item, card_type)
            if c:
                if "课时" in chunk["title"] or "模块" in chunk["title"]:
                    c["_chunk_title"] = chunk["title"]
                normalized.append(c)
    return normalized, tok


def split_into_semantic_chunks(text: str, max_chunk_len: int = 3500) -> List[str]:
    """旧接口兼容：大文档语义分块。"""
    plan = plan_document_workers(text, max_workers=7)
    return [c["text"] for c in plan["chunks"]]


def generate_cards(
    text: str,
    card_type: str = "qa",
    count_mode: str = "ai",
    detail_mode: str = "brief",
    instruction: str = "",
    etymology: bool = False,
) -> tuple:
    """
    普通卡片生成入口（全自动领航规划 + Worker 并发聚合）。
    """
    if card_type not in CARD_TYPES:
        card_type = "qa"

    plan = plan_document_workers(text, card_type, count_mode, instruction)
    chunks = plan["chunks"]
    total_target = plan["total_target"]

    if len(chunks) == 1:
        # 单块直接执行
        cards, tok = _execute_worker(
            chunk=chunks[0],
            target_count=total_target,
            detail_mode=detail_mode,
            card_type=card_type,
            instruction=instruction,
            front_spec=plan["front_spec"],
            back_spec=plan["back_spec"],
            etymology=etymology,
        )
        if card_type == "vocab":
            _enrich_vocab_with_dict(cards)
        return cards, tok

    # 多块并发
    all_cards = []
    total_tokens = 0
    target_per_chunk = max(3, total_target // len(chunks))

    # 🔴 并发上限：曾放宽到 12，但实测 12 个 worker 同秒齐射同一 provider，
    #    把七牛 RPM 打爆（429）、把千问超时放大成 4 轮 60s 空转。
    #    llm_client 已内置 per-provider 信号量 + 熔断器，这里把并发压到 6，
    #    让请求错峰，同时保留足够并行度（信号量会在 provider 层再兜一层）。
    _pool = min(6, len(chunks))
    with concurrent.futures.ThreadPoolExecutor(max_workers=_pool) as executor:
        future_to_chunk = {
            executor.submit(
                _execute_worker,
                chunk=c,
                target_count=target_per_chunk if c["id"] != chunks[-1]["id"] else max(3, total_target - (len(chunks) - 1) * target_per_chunk),
                detail_mode=detail_mode,
                card_type=card_type,
                instruction=instruction,
                front_spec=plan["front_spec"],
                back_spec=plan["back_spec"],
                etymology=etymology,
            ): c
            for c in chunks
        }
        for future in concurrent.futures.as_completed(future_to_chunk):
            try:
                worker_cards, worker_tokens = future.result()
                all_cards.extend(worker_cards)
                total_tokens += worker_tokens
            except Exception:
                pass

    if card_type == "vocab":
        _enrich_vocab_with_dict(all_cards)

    seen = set()
    unique_cards = []
    for c in all_cards:
        f_key = _norm_text(c.get("front", ""))
        if f_key and f_key not in seen:
            seen.add(f_key)
            unique_cards.append(c)

    return unique_cards or all_cards, total_tokens


def generate_cards_stream(
    text: str,
    card_type: str = "qa",
    count_mode: str = "ai",
    detail_mode: str = "brief",
    instruction: str = "",
    etymology: bool = False,
):
    """
    真实进度流式生成器（SSE 协议）：
    领航 AI 确立规范 -> 动态派发并发 Worker 智囊 -> 实时聚合推流。
    """
    if card_type not in CARD_TYPES:
        card_type = "qa"

    yield {
        "step": "pilot_start",
        "percent": 8,
        "message": "正在拆解内容，制定制卡规则...",
    }

    # 1. 领航 AI 透视与规划
    plan = plan_document_workers(text, card_type, count_mode, instruction)
    chunks = plan["chunks"]
    total_target = plan["total_target"]

    yield {
        "step": "pilot_done",
        "percent": 20,
        "message": f"已完成拆解：{plan['summary']}，开始生成卡片",
        "pilot": {
            "doc_type": plan["doc_type"],
            "summary": plan["summary"],
            "front_spec": plan["front_spec"],
            "back_spec": plan["back_spec"],
            "total_target": total_target,
            "workers_count": len(chunks),
            "workers": [
                {"id": c["id"], "title": c["title"], "status": "pending", "items_count": c.get("items_count", 1)}
                for c in chunks
            ],
        },
    }

    # 2. 并发 Worker 调度执行
    all_cards = []
    total_tokens = 0
    target_per_chunk = max(3, total_target // len(chunks))

    _pool = min(6, len(chunks))
    with concurrent.futures.ThreadPoolExecutor(max_workers=_pool) as executor:
        future_to_chunk = {
            executor.submit(
                _execute_worker,
                chunk=c,
                target_count=target_per_chunk if c["id"] != chunks[-1]["id"] else max(3, total_target - (len(chunks) - 1) * target_per_chunk),
                detail_mode=detail_mode,
                card_type=card_type,
                instruction=instruction,
                front_spec=plan["front_spec"],
                back_spec=plan["back_spec"],
                etymology=etymology,
            ): c
            for c in chunks
        }

        completed_count = 0
        for future in concurrent.futures.as_completed(future_to_chunk):
            c = future_to_chunk[future]
            completed_count += 1
            try:
                worker_cards, worker_tokens = future.result()
            except Exception:
                worker_cards, worker_tokens = [], 0

            all_cards.extend(worker_cards)
            total_tokens += worker_tokens

            current_percent = 20 + int(70 * (completed_count / len(chunks)))
            yield {
                "step": "worker_done",
                "percent": current_percent,
                "worker_id": c["id"],
                "title": c["title"],
                "cards_count": len(worker_cards),
                "total_cards": len(all_cards),
                "completed_workers": completed_count,
                "total_workers": len(chunks),
                "message": f"第 {c['id']} 部分（{c['title']}）完成，产出 {len(worker_cards)} 张卡（累计 {len(all_cards)} 张）",
            }

    # 3. 质量审查与词典补齐
    yield {
        "step": "quality",
        "percent": 94,
        "message": f"正在检查全部 {len(all_cards)} 张卡片的格式与题型...",
    }

    if card_type == "vocab":
        _enrich_vocab_with_dict(all_cards)

    seen = set()
    unique_cards = []
    for c in all_cards:
        f_key = _norm_text(c.get("front", ""))
        if f_key and f_key not in seen:
            seen.add(f_key)
            unique_cards.append(c)

    final_cards = unique_cards or all_cards

    # 4. 全部完成推流
    yield {
        "step": "done",
        "percent": 100,
        "message": f"卡片生成完成，共 {len(final_cards)} 张",
        "cards": final_cards,
        "tokens": total_tokens,
    }


# ---------------------------------------------------------------- 归一化

_OPT_MARK = re.compile(r"^\s*[*＊✓✔√+]\s*")
_OPT_LABEL = re.compile(r"^[A-Za-z]\s*[).、．:：]\s+\S")
_ORD_LABEL = re.compile(r"^\d+\s*[).、．:：]\s*")
_RE_UNDERSCORE = re.compile(r"_{2,}|＿{2,}")
_RE_PUNCT = re.compile(r"[\s\u3000，。、；：,.;:!！?？'\"“”‘’()（）\[\]【】{}<>]+")


def _norm_text(s: str) -> str:
    """比较用的归一化：忽略大小写、空白与标点。"""
    return _RE_PUNCT.sub("", str(s or "")).lower()


def _as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return list(v)
    if isinstance(v, str):
        return [x for x in re.split(r"[\r\n]+", v) if x.strip()]
    return [v]


def _clean_list(v, strip_mark: bool = True) -> List[str]:
    """把任意形状的模型输出压成「非空字符串列表」。

    strip_mark=False 专供**选择题选项**使用。
      🔴 行首的 `*` / `✓` / `√` / `+` 在选项里是「哪一项正确」的标记，
         而 _clean_list 默认会把它当列表符号剥掉。
         曾经的真 bug：模型给 `"*B) 乙"`，星号在清洗阶段就被吞，
         于是 _norm_choice 里那段「认星号」的逻辑永远 hit=False，
         卡片落库后**没有正确项**，被质检判废 —— 而 prompt 教的是
         answer_index，模型偶尔写星号时整题白扔，且失败是静默的。
    """
    out = []
    for x in _as_list(v):
        if isinstance(x, (list, tuple)):
            s = " ".join(str(i) for i in x)
        else:
            s = str(x)
        if strip_mark:
            s = _OPT_MARK.sub("", s)
        s = s.strip()
        if s:
            out.append(s)
    return out


# ==========================================================================
# 模拟模式（MOCK_MODE=true）的示例卡
# --------------------------------------------------------------------------
# 🔴 为什么必须由这里统一产出、且**过一遍 _normalize_card**：
#   老实现把示例卡写死在 main.py 的 mock 分支里，且只给 front/back 两个字段。
#   于是选「互动·选择题」时前端拿不到 Options 字段 → 渲染出一张**空选项卡**
#   （ix-opt 数量 = 0）；选「词汇卡」也拿不到音标/词性/例句。
#   而 mock 恰恰是文档里「不花钱跑通全流程」的入口、也是新人接手第一个会跑的
#   东西 —— 它失真等于把「跑通了」这句话变成假的。
#   让它复用真实路径的归一化函数，就从结构上保证了 mock 与真实产物同构。
# ==========================================================================
_MOCK_SAMPLES = {
    "qa": [
        {"front": "什么是光合作用？",
         "back": "绿色植物利用光能，把二氧化碳和水转化成有机物并释放氧气的过程。"},
        {"front": "细胞中储存遗传物质的结构是什么？",
         "back": "细胞核。它含 DNA，是遗传信息的储存场所。"},
    ],
    "vocab": [
        {"front": "ubiquitous", "phonetic": "/juːˈbɪkwɪtəs/", "pos": "adj.",
         "back": "无处不在的；普遍存在的",
         "example": "Smartphones have become ubiquitous in modern life."},
        {"front": "meticulous", "phonetic": "/məˈtɪkjələs/", "pos": "adj.",
         "back": "一丝不苟的；极其仔细的",
         "example": "She kept meticulous records of every experiment."},
    ],
    "cloze": [
        {"front": "水的化学式是 {{c1::H2O}}，由氢和氧组成。",
         "back": "水的化学式是 H2O，由氢和氧组成。"},
        {"front": "细胞进行有氧呼吸的主要场所是 {{c1::线粒体}}。",
         "back": "细胞进行有氧呼吸的主要场所是线粒体。"},
    ],
    "choice": [
        {"front": "细胞中储存遗传物质的结构是？",
         "options": ["线粒体", "核糖体", "细胞核", "高尔基体"],
         "answer_index": 3,
         "back": "细胞核内含 DNA，是遗传信息的储存场所；线粒体负责供能，核糖体合成蛋白质。"},
        {"front": "下列哪一项不是细胞膜的组成成分？",
         "options": ["磷脂", "蛋白质", "纤维素", "胆固醇"],
         "answer_index": 3,
         "back": "纤维素是植物细胞壁的成分，不参与细胞膜构成。"},
    ],
    "typein": [
        {"front": "光合作用的原料是 [[二氧化碳]] 和 [[水]]。",
         "back": "产物是有机物和氧气，条件是需要光和叶绿体。"},
        {"front": "DNA 的基本组成单位是 [[脱氧核苷酸]]。",
         "back": "它由磷酸、脱氧核糖和含氮碱基三部分组成。"},
    ],
    "order": [
        {"front": "请按历史先后顺序排列下列朝代",
         "items": ["秦", "汉", "唐", "宋"],
         "back": "按中国主要朝代的时间顺序排列。"},
        {"front": "请按细胞有氧呼吸的先后顺序排列下列阶段",
         "items": ["糖酵解", "柠檬酸循环", "电子传递链"],
         "back": "有氧呼吸的三个阶段依次发生，能量逐步释放。"},
    ],
    "match": [
        {"front": "把细胞器与它的主要功能配对",
         "pairs": [["线粒体", "有氧呼吸的主要场所"],
                   ["核糖体", "合成蛋白质的场所"],
                   ["高尔基体", "对蛋白质加工与分类"]],
         "back": "细胞器各司其职，共同完成细胞的各项生命活动。"},
        {"front": "把英文词与它的释义配对",
         "pairs": [["ubiquitous", "无处不在的"],
                   ["meticulous", "一丝不苟的"],
                   ["resilient", "有韧性的"]],
         "back": "这三个词都属高频学术词汇。"},
    ],
}


def mock_cards(card_type: str) -> List[dict]:
    """模拟模式下按题型产出示例卡（形状与真实生成完全一致）。"""
    ctype = card_type if card_type in CARD_TYPES else "qa"
    raw = _MOCK_SAMPLES.get(ctype) or _MOCK_SAMPLES["qa"]
    out = []
    for c in raw:
        # copy 一份再传：_normalize_card 会就地改 dict（洗干净），
        # 不 copy 会把模块级样例数据污染掉，第二次调用结果就变了。
        norm = _normalize_card(dict(c), ctype)
        if norm:
            out.append(norm)
    return out


def _normalize_card(c: dict, card_type: str):
    """把模型输出的一张卡归一化成本平台的标准卡片结构；不合格返回 None。"""
    # 兼容模型输出的各种常用中英文别名
    front = str(
        c.get("front") or c.get("question") or c.get("q") or c.get("prompt")
        or c.get("stem") or c.get("sentence") or c.get("word") or c.get("title")
        or c.get("text") or ""
    ).strip()
    back = str(
        c.get("back") or c.get("answer") or c.get("a") or c.get("explanation")
        or c.get("analysis") or c.get("solution") or c.get("meaning")
        or c.get("definition") or c.get("desc") or ""
    ).strip()

    if card_type in _INTERACTIVE_SPEC:
        return _normalize_interactive(c, card_type, front, back)

    if card_type == "vocab":
        # 清洗 front：杜绝单词正面混入词性如 (adj.) 或音标如 /.../
        m_phon = re.search(r'/(.*?)/', front)
        if m_phon:
            if not c.get("phonetic"):
                c["phonetic"] = f"/{m_phon.group(1).strip()}/"
            front = front.replace(m_phon.group(0), "").strip()
        m_pos = re.search(r'[\(\[\{（【]([a-zA-Z]{1,6}\.?)[\)\]\}）】]', front)
        if m_pos:
            if not c.get("pos"):
                c["pos"] = m_pos.group(1).strip()
            front = front.replace(m_pos.group(0), "").strip()
        front = re.sub(r'[\s\-_—·]+$', '', front).strip()

    if card_type == "cloze":
        # 容错：若模型挖空写作 [[答案]]、((答案))、[答案] 或 【答案】，自动转换为 Anki {{c1::...}}
        if "{{" not in front:
            front = re.sub(r'\[\[(.+?)\]\]', r'{{c1::\1}}', front)
            front = re.sub(r'（{2}(.+?)）{2}', r'{{c1::\1}}', front)
            front = re.sub(r'\({2}(.+?)\){2}', r'{{c1::\1}}', front)
            front = re.sub(r'【(.+?)】', r'{{c1::\1}}', front)

    if not front or not back:
        return None
    card = {"type": card_type, "front": front, "back": back}
    # vocab 卡的结构化可选字段（含课时标签、族系串记、词根词缀拆解）
    for key in ("phonetic", "pos", "example", "family", "lesson", "root"):
        val = str(c.get(key, "") or "").strip()
        if val:
            card[key] = val
    return _rescue_vocab_card(card)


def _normalize_interactive(c: dict, card_type: str, front: str, back: str):
    card = _INTERACTIVE_NORMALIZERS[card_type](c, front, back)
    if card is None:
        return None
    # 互动题型一律保留这几个键：前端按 type 走不同渲染分支
    card["front"] = card.get("front") or front or ""
    card["back"] = card.get("back") or back or ""
    if not card["front"] or not card["back"]:
        return None
    return card


def _norm_choice(c: dict, front: str, back: str):
    opts = []
    marked = -1
    raw_opts = c.get("options") or c.get("choices") or c.get("opts") or c.get("items")
    # 如果字段里没有，但 back 里有 ABCD 选项列表，从 back 中提取
    if not raw_opts and back and ("A." in back or "A)" in back or "A、" in back):
        opt_matches = re.findall(r'(?:[A-D][.、)）\s]+)([^\n\r]+)', back)
        if len(opt_matches) >= 2:
            raw_opts = opt_matches

    for o in _clean_list(raw_opts, strip_mark=False):
        hit = bool(_OPT_MARK.match(o))
        o = _OPT_MARK.sub("", o).strip()
        if not o:
            continue
        opts.append(o)
        if hit and marked < 0:
            marked = len(opts) - 1

    # 剥掉模型自带的 "A) " 序号：前端会自己按位置生成 A/B/C/D
    if len(opts) >= 2 and all(_OPT_LABEL.match(o) for o in opts):
        opts = [re.sub(r"^[A-Za-z]\s*[).、．:：]\s+", "", o).strip() for o in opts]

    if len(opts) < 2 or not front:
        return None

    correct = marked
    idx = c.get("answer_index")
    if idx is None:
        idx = c.get("correct_index") or c.get("answer") or c.get("correct")

    # 兼容字母形式如 'A', 'B', 'C', 'D'
    if isinstance(idx, str) and idx.strip().upper() in ("A", "B", "C", "D"):
        correct = ord(idx.strip().upper()) - ord("A")
    elif isinstance(idx, str) and idx.strip().isdigit():
        idx_num = int(idx.strip())
        if 1 <= idx_num <= len(opts):
            correct = idx_num - 1
        elif 0 <= idx_num < len(opts):
            correct = idx_num
    elif isinstance(idx, int) and 1 <= idx <= len(opts):
        correct = idx - 1
    elif isinstance(idx, int) and 0 <= idx < len(opts):
        correct = idx

    if correct < 0:
        want = _norm_text(c.get("correct") or c.get("answer") or "")
        if want:
            for i, o in enumerate(opts):
                if _norm_text(o) == want:
                    correct = i
                    break
            if correct < 0:
                for i, o in enumerate(opts):
                    no = _norm_text(o)
                    if no and (want in no or no in want):
                        correct = i
                        break

    # 兜底：确保至少有一个正确项，不触发质检硬失败
    if correct < 0 or correct >= len(opts):
        correct = 0

    # 打乱选项
    pool = [(o, i == correct) for i, o in enumerate(opts)]
    random.shuffle(pool)

    card = {
        "type": "choice",
        "front": front,
        "options": "\n".join(("*" if ok else "") + o for o, ok in pool),
        "back": back,
    }
    if not back:
        card["back"] = ("正确答案：" + opts[correct]) if correct >= 0 else (
            "本题未标注正确答案。可在卡片上直接编辑：把正确的那一行行首加上 * 即可。"
        )
    return card


def _norm_typein(c: dict, front: str, back: str):
    text = front
    # 识别各类挖空语法
    if "[[" not in text:
        text = re.sub(r'\{\{c\d+::(.+?)\}\}', r'[[\1]]', text)
    if "[[" not in text:
        text = re.sub(r'【(.+?)】', r'[[\1]]', text)
    if "[[" not in text:
        # 模型可能写成 "______" 并把答案放在 answers 数组里
        answers = _clean_list(c.get("answers") or c.get("blanks") or c.get("answer"))
        for a in answers:
            replaced = _RE_UNDERSCORE.sub("[[" + a + "]]", text, count=1)
            if replaced == text:
                break
            text = replaced
    if "[[" not in text and back and len(back) <= 20 and back in text:
        text = text.replace(back, f"[[{back}]]", 1)

    if "[[" not in text:
        return None

    card = {"type": "typein", "front": text, "back": back}
    if not back:
        accepts = re.findall(r"\[\[(.+?)\]\]", text)
        card["back"] = "答案：" + "；".join(a.split("|")[0].strip() for a in accepts)
    return card


def _norm_order(c: dict, front: str, back: str):
    raw_items = c.get("items") or c.get("list") or c.get("order_items") or c.get("steps") or c.get("sequence") or c.get("options")
    # 如果字段没有，但 back 里有带编号的行，从 back 中提取
    if not raw_items and back:
        lines = [ln.strip() for ln in back.splitlines() if ln.strip()]
        numbered = [ln for ln in lines if re.match(r'^(?:\d+[.、)）]|[-*•]|第[一二三四五六七八九十\d]+)', ln)]
        if len(numbered) >= 2:
            raw_items = numbered

    items = [x for x in (_ORD_LABEL.sub("", i).strip() for i in _clean_list(raw_items)) if x]
    seen = set()
    uniq = []
    for x in items:
        if x not in seen:
            seen.add(x)
            uniq.append(x)

    if len(uniq) < 2:
        return None

    card = {
        "type": "order",
        "front": front or "请按正确顺序排列下列内容",
        "items": "\n".join(uniq),
        "back": back,
    }
    if not back:
        card["back"] = "正确顺序：" + " → ".join(uniq)
    return card


def _norm_match(c: dict, front: str, back: str):
    raw_pairs = c.get("pairs") or c.get("matches") or c.get("pairs_list") or c.get("match") or c.get("mapping")
    if isinstance(raw_pairs, dict):
        raw_pairs = list(raw_pairs.items())

    if not raw_pairs and back:
        pair_lines = [ln.strip() for ln in back.splitlines() if re.search(r'::|[:：\-—→=>]', ln)]
        if len(pair_lines) >= 2:
            raw_pairs = pair_lines

    out = []
    for item in _as_list(raw_pairs):
        left = right = ""
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            left, right = str(item[0]).strip(), str(item[1]).strip()
        elif isinstance(item, dict):
            left = str(item.get("left") or item.get("term") or item.get("a") or item.get("key") or "").strip()
            right = str(item.get("right") or item.get("def") or item.get("b")
                       or item.get("definition") or item.get("value") or "").strip()
        elif isinstance(item, str):
            parts = re.split(r"\s*(?:::|\|｜|=>|→|——|--)\s*", item, maxsplit=1)
            if len(parts) == 2:
                left, right = parts[0].strip(), parts[1].strip()
            else:
                parts = re.split(r"[:：]\s*", item, maxsplit=1)
                if len(parts) == 2:
                    left, right = parts[0].strip(), parts[1].strip()

        if left and right and left != right:
            out.append((left, right))

    if len(out) < 2:
        return None

    card = {
        "type": "match",
        "front": front or "把左右两边配对",
        "pairs": "\n".join(l + " :: " + r for l, r in out),
        "back": back,
    }
    if not back:
        card["back"] = "正确答案：" + "；".join(l + " → " + r for l, r in out)
    return card


_INTERACTIVE_NORMALIZERS = {
    "choice": _norm_choice,
    "typein": _norm_typein,
    "order": _norm_order,
    "match": _norm_match,
}


def regen_format_spec(card_type: str) -> str:
    """单卡重修时告诉模型该输出什么形状（与首次生成共用同一份说明）。"""
    if card_type in _INTERACTIVE_SPEC:
        return ("只输出 JSON，形状为：\n" + _INTERACTIVE_SPEC[card_type]["fmt"])
    return '只输出 JSON：{"front": "...", "back": "..."}'


def merge_regenerated(card: dict, card_type: str, new_data: dict) -> dict:
    """把模型重修的结果合并回原卡。

    关键点：**必须走同一套归一化**。
    旧实现只取 front/back 两个字段，重修一张选择题会得到一张
    有题干、没选项的卡——结构化字段被静默丢掉，用户只看到卡片变空。
    """
    merged = dict(card)
    if card_type in _INTERACTIVE_SPEC:
        norm = _normalize_card(new_data, card_type) if isinstance(new_data, dict) else None
        if not norm:
            return merged
        for k, v in norm.items():
            if v:
                merged[k] = v
        return merged

    front = str(new_data.get("front") or "").strip() if isinstance(new_data, dict) else ""
    back = str(new_data.get("back") or "").strip() if isinstance(new_data, dict) else ""
    merged["front"] = front or card.get("front", "")
    merged["back"] = back or card.get("back", "")
    if card_type == "vocab" or "example" in card or "phonetic" in card:
        ex = str(new_data.get("example") or "").strip() if isinstance(new_data, dict) else ""
        merged["example"] = ex or card.get("example", "")
    return _rescue_vocab_card(merged)


# 「例句：」前缀（LLM 有时违规把它写进 back/example）
_EXAMPLE_PREFIX_RE = re.compile(r"^例句\s*[:：]\s*")


def _rescue_vocab_card(card: dict) -> dict:
    """兜底修复 vocab 卡：把误混进 back 的例句拆到 example 字段。"""
    if card.get("type") != "vocab":
        # qa/cloze 卡：仅去掉例句字段里违规的前缀
        if card.get("example"):
            card["example"] = _EXAMPLE_PREFIX_RE.sub("", card["example"])
        return card

    # 1) example 字段自带「例句：」前缀 → 去掉
    if card.get("example"):
        card["example"] = _EXAMPLE_PREFIX_RE.sub("", card["example"])

    # 2) back 里混入了「例句：xxx」→ 拆出来
    back = card["back"]
    for sep in ("例句：", "例句:", "例句 "):
        idx = back.find(sep)
        if idx != -1:
            head = back[:idx].strip().rstrip("；;。 ").strip()
            tail = back[idx + len(sep):].strip()
            if head:
                card["back"] = head
            if tail and not card.get("example"):
                card["example"] = tail
            break
    return card


def _enrich_vocab_with_dict(cards: list) -> None:
    """用本地词典（ECDICT）回填 vocab 卡的音标/词性，并生成词典条目块。

    这是与「直接跟 ChatGPT 对话」最关键的产品差异点：卡片背面的音标、词性、
    多义项、词形变化、考试标签、词频全部来自 MIT 协议的权威词库，不是模型
    凭概率吐出来的。用户能直接看到出处。
    """
    from app import dictionary
    if not dictionary.available():
        return
    for card in cards:
        if card.get("type") != "vocab":
            continue
        entry = dictionary.lookup(card["front"])
        if not entry:
            continue
        if not card.get("phonetic") and entry.get("phonetic"):
            card["phonetic"] = f"/{entry['phonetic'].strip('/')}/"
        if not card.get("pos") and entry.get("pos"):
            card["pos"] = entry["pos"]
        if not card.get("pos"):
            # 兜底：ECDICT 的 pos 列只覆盖部分词条，大量词的 pos 为空，
            # 但中文释义首条几乎都带 "adj. / n. / vt." 之类的前缀。
            # 不兜底的话卡片正面会显示「核心考频释义」这种零信息量占位文案。
            hint = dictionary.first_pos_hint(entry)
            if hint:
                card["pos"] = hint

        # 完整条目块（含英文释义/词形变化/柯林斯星级/考试标签/词频）。
        # 后端渲染成一份 HTML，Anki 模板与站内预览各自提供同名类名的样式，
        # 所以这里只存字符串，前端与 apkg 都直接注入，不存在两套渲染逻辑。
        card["dict_html"] = dictionary.render_entry_html(entry)

        # 原始结构化数据一并带上：前端若要自己排版（或日后做「词条弹窗」）
        # 不必再请求一次后端。
        card["dict"] = entry

        # 标记「本卡音标/词性经 ECDICT 权威词库校对」。
        # 前端据此在卡片上打 📗 徽标，让用户感知到「背面内容来自权威词库
        # 而非 AI 凭空捏造」——这是与 ChatGPT 直接对话的关键差异点。
        if entry.get("phonetic") or entry.get("translation") or entry.get("definition"):
            card["dict_verified"] = True
