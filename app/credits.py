"""
积分（credits）体系规则。

核心原则（用户定稿）：
- 积分按「API 实际消耗的 token」计算，而不是按卡片数。
- 一张卡片约等于 1 积分，但真正的计费单位是 token。
- 免费赠送 100 积分（让用户觉得多）。
- 完成任务（邀请好友 / 分享）可 +25 积分。

换算：
- 1 积分 ≈ 1 张卡 ≈ 约 200 token（经验值，可根据实测调整）。
- 生成一批卡片消耗的积分 = ceil(total_tokens / TOKENS_PER_CREDIT)。

商品定价（面包多）也按积分重新定义，见 orders.PRODUCTS。
"""

# 1 积分对应的 token 数。
# 旧值 200 = 「1 积分 ≈ 1 张卡」。实测一张卡（含 prompt 分摊）约 150~250 token，
# 200 这个值偏高估了 token 单价，导致用户体感「一次制卡吃掉太多积分」。
# 上调到 250（相当于全局 8 折优惠）：约 100 张卡消耗从 100 积分降到 80 积分，
# 既保住「按实际 token 计费」的公平性，又不让大词表把用户余额一次掏空。
TOKENS_PER_CREDIT = 250

# 新用户免费赠送积分（对外宣传总额，仍是 100）
FREE_CREDITS = 100.0

# 注册即送（2026-10-17 定稿）：直接全额到账，不再分批锁仓。
#   历史上这里做过 S-04 防刷锁仓（先到 50、首单后解锁 50），
#   但「宣传送 100 实到 50」让真实用户以为被骗，体验伤害大于防刷收益。
#   图形验证码 + 邮箱验证码 + IP/邮箱限频已足以挡住批量白嫖号，
#   故改回全额即时到账。锁仓字段（signup_bonus_staged / unlock_signup_bonus）
#   保留在代码里但不生效（staged 恒为 0），S-02 分享奖励门仍依赖
#   bonus_unlocked（首次制卡后才可领分享奖励），不受影响。
SIGNUP_BONUS_IMMEDIATE = 100.0

# 完成任务奖励积分
TASK_REWARD_CREDITS = 25.0

# 邀请奖励上限：每个邀请人最多因多少个成功注册的好友获得奖励（防刷）
INVITE_MAX_REWARD = 10

# 任务类型
TASKS = {
    "invite": {"name": "邀请好友", "reward": TASK_REWARD_CREDITS},
    "share": {"name": "分享平台", "reward": TASK_REWARD_CREDITS},
}


def tokens_to_credits(total_tokens: int) -> float:
    """
    把 token 用量换算成积分（向上取整到 0.01）。

    例：450 token → 2.25 积分。
    """
    if total_tokens <= 0:
        return 0.0
    return round(total_tokens / TOKENS_PER_CREDIT, 2)


def estimate_credits(total_tokens: int) -> float:
    """同 tokens_to_credits，语义别名（用于前端估算展示）。"""
    return tokens_to_credits(total_tokens)


# ============ 预扣用的成本预估 ============
#
# 为什么需要「预估」：
#   真实的 token 消耗只有等 AI 返回才知道。但钱必须在调用**之前**锁定，
#   否则余额不足的用户依然能触发真实调用（钱花了才记账，止损为零）。
#   所以这里给出一个**保守偏高的上界**预估，先扣住；调用结束后用
#   auth.settle_quota() 按实际 token 冲正。
#
# 为什么取上界而不是均值：
#   预估偏低 → 预扣不足 → 又回到「先花钱后记账」的老问题。
#   预估偏高 → 多扣的会在结算时退回去，用户无感。
#   所以宁可高估。多占用用户几分钟的余额，换取不会被白嫖。

# 卡片数量缩放比例（与 card_generator.COUNT_RATIO 保持一致）
# 这里重复定义一份，是为了避免 credits → card_generator → llm_client 的
# 循环/重量级依赖：积分模块应该保持轻量和无副作用。
COUNT_RATIO = {"less": 0.6, "ai": 1.0, "more": 1.4}


def estimate_request_credits(text: str, count_mode: str = "ai", detail_mode: str = "brief", instruction: str = "") -> float:
    """
    预估一次生成请求的积分消耗（上界）。

    粗算模型（与 llm_client 的实际用量对齐，取保守值）：
      阶段1（问 AI「该拆几张」）：输入 ≈ 文本 token 数，输出固定很小
      阶段2（生成卡片）：输入 ≈ 文本 + prompt 模板；输出按卡片数与细节度估

    中文字符 ≈ 1 token，英文 ≈ 0.3 token，这里统一按 1 字符 ≈ 1 token 保守估。
    """
    import re
    n_chars = len(text or "")

    # 阶段1：整段文本作为输入，输出约 20 token
    stage1 = n_chars + 20

    # 阶段2：输入是「文本 + 指令模板」；输出随细节度放大
    detail_factor = 1.8 if detail_mode == "detailed" else 1.0
    # 卡片数量：优先识别课时清单的词目密度（与 card_generator 的估算对齐），
    # 否则按「每 150 字一张」粗估，再乘拉杆系数。
    # 🔴 上界从 80 提到 1500：课时清单可能一次产出几百张卡，
    #    若这里还卡 80，预扣会严重偏低，余额不足的用户仍能触发
    #    一次大规模生成（先花钱后记账的老问题复发）。
    est_cards = _estimate_card_count(text)
    if instruction:
        m = re.search(r'(\d+)\s*(?:张|个|条|cards?|items?)', instruction, re.IGNORECASE)
        if m:
            explicit_n = int(m.group(1))
            if 1 <= explicit_n <= 1500:
                est_cards = explicit_n
    est_cards = est_cards * COUNT_RATIO.get(count_mode, 1.0)
    est_cards = max(3, min(1500, est_cards))
    # 每张卡输出约 120 token（含 JSON 结构开销）
    stage2 = n_chars + int(est_cards * 120 * detail_factor)

    return tokens_to_credits(int(stage1 + stage2))


def _estimate_card_count(text: str) -> int:
    """粗略估算一张卡所需的卡片数，优先识别「课时清单」的词目密度。

    与 card_generator._count_lesson_words 语义一致，但刻意不 import
    card_generator（避免 credits → card_generator → llm_client 的循环依赖）。
    只做轻量的「课时标题行 + 词条串」计数。
    """
    import re
    n_chars = len(text or "")
    # 课时清单：找「课时N」标题行，统计后续词条串的分词数
    lesson_lines = [ln for ln in (text or "").splitlines() if re.search(r'课时\s*\d+', ln)]
    if len(lesson_lines) >= 5:
        word_total = 0
        lines = (text or "").splitlines()
        idx = [i for i, ln in enumerate(lines) if re.search(r'课时\s*\d+', ln)]
        for k, i in enumerate(idx):
            end = idx[k + 1] if k + 1 < len(idx) else len(lines)
            for bl in lines[i + 1:end]:
                word_total += len([t for t in re.split(r'[\s,，、;；]+', bl.strip()) if t])
        if word_total >= 30:
            return word_total
    # 普通长文：按字符密度粗估
    return max(3, n_chars // 150 + 3)


def estimate_min_reserve() -> float:
    """最低预扣额：即使文本极短也要扣住一点，防止空文本白嫖调用。"""
    return tokens_to_credits(600)
