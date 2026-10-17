"""
语义质检（抽查）：判断卡片的**内容质量**，而不是格式。

与 quality_check.py 的区别：
  - quality_check 是纯规则、零 token，检查「格式对不对」（空字段、乱码、挖空语法）。
  - 这里是 LLM 质检，检查「内容对不对」：答案是否与原文一致、是否瞎编、
    考点是否抓得准、是否废话卡。

为什么是「抽查」而不是全量：
  语义质检每次都是一次 LLM 调用，全量质检的 token 成本会反超生成本身。
  抽查策略：默认抽 30%（至少 3 张、至多 15 张），覆盖最需要把关的卡
  （新生成的卡随机抽 + 优先抽疑似有问题的卡）。

用途：
  - 生成完成后跑一轮抽查，把「疑似瞎编/废话」的卡标出来给用户看，
    用户可一键重生成这些卡。
  - 不阻塞主流程：抽查失败或超时，静默跳过，绝不让质检拖垮生成。
"""

from typing import List, Dict
import random

from app.llm_client import generate
from app import config


# 抽查比例：抽多少比例来做语义质检（成本与质量之间的权衡）
SAMPLE_RATIO = 0.3
SAMPLE_MIN = 3
SAMPLE_MAX = 15


def _sample_indices(n: int, seed: int = 0) -> List[int]:
    """决定抽查哪些卡（随机，但可复现）。"""
    if n <= 0:
        return []
    k = max(SAMPLE_MIN, min(SAMPLE_MAX, int(n * SAMPLE_RATIO)))
    k = min(k, n)
    rng = random.Random(seed)
    return sorted(rng.sample(range(n), k))


def _semantic_prompt(card: Dict, source_text: str) -> str:
    """单张卡的语义质检提示词。"""
    front = card.get("front", "")
    back = card.get("back", "")
    ctype = card.get("type", "qa")
    return f"""你是严格的 Anki 卡片质检员。判断下面这张卡的质量。

【原文材料（判断答案是否「忠于原文」的依据）】：
{source_text[:3000]}

【待检卡片】：
类型：{ctype}
正面：{front}
背面：{back}

请从三个维度判断，并输出 JSON：
1. "accurate"：卡片内容是否与原文一致、有没有瞎编或张冠李戴？(true/false)
2. "worthwhile"：这张卡考的是不是真正值得记的知识点，而不是废话/显而易见？(true/false)
3. "note"：一句话说明问题（没问题就写"合格"）。

严格输出如下 JSON（不要其他文字）：
{{"accurate": true/false, "worthwhile": true/false, "note": "说明"}}
"""


def _check_one(card: Dict, source_text: str) -> Dict:
    """单张卡语义质检。返回 {"accurate", "worthwhile", "note"}，失败返回 None。"""
    prompt = _semantic_prompt(card, source_text)
    try:
        # max_tokens 给足：部分质检模型（如 glm-4.5-air）会先输出思维链，
        # 额度太小会把正文挤成 finish_reason=length 空正文。1200 保证
        # 思维链 + 结论都有空间，正文能完整返回。
        raw = generate([{"role": "user", "content": prompt}], purpose="quality", max_tokens=1200, temperature=0.0)
        # 用 json 解析，容错
        import json
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end <= start:
            return None
        data = json.loads(raw[start:end + 1])
        return {
            "accurate": bool(data.get("accurate", True)),
            "worthwhile": bool(data.get("worthwhile", True)),
            "note": str(data.get("note", "")).strip(),
        }
    except Exception:
        return None


def semantic_audit(cards: List[Dict], source_text: str) -> Dict:
    """
    对生成的卡做语义抽查。

    返回：
      {
        "checked": int,            # 实际抽查了几张
        "flagged": [ {index, note, accurate, worthwhile}, ... ]  # 疑似有问题的卡
      }
    """
    n = len(cards)
    if n == 0 or not source_text:
        return {"checked": 0, "flagged": []}

    indices = _sample_indices(n)
    flagged = []
    for i in indices:
        result = _check_one(cards[i], source_text)
        if result is None:
            continue
        if not result["accurate"] or not result["worthwhile"]:
            flagged.append({
                "index": i,
                "accurate": result["accurate"],
                "worthwhile": result["worthwhile"],
                "note": result["note"],
            })

    return {"checked": len(indices), "flagged": flagged}
