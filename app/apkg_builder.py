"""
.apkg 打包器：把卡片列表打包成 Anki 可直接导入的 .apkg 文件。

v3 重构（模板与类型解耦）：
- 模型字段结构由模板自己声明（app.templates_repo）。
- 卡片数据以「字段名」为键（front/back/phonetic/pos/example/hint/text）。
- 按字段名对齐填充，缺失字段留空，配合模板条件渲染自动隐藏。
- 整批卡片统一使用一个 template_id（方案 A）。

字段名归一化：
- 卡片内小写键（front/back/...）→ 模板字段名（Front/Back/...）
"""
import os
import re
import hashlib
import secrets
import time
import genanki

from app import templates_repo

# 默认基础 Deck ID；不同卡包名通过 hash 派生独立 ID，避免 Anki 导入时不同主题卡包意外合并
DEFAULT_DECK_ID = 2059400110
DECK_ID = DEFAULT_DECK_ID


def get_deck_id(deck_name: str) -> int:
    """根据卡包名称生成确定性且隔离的 32 位 Deck ID。"""
    if not deck_name:
        return DEFAULT_DECK_ID
    h = int(hashlib.md5(deck_name.strip().encode("utf-8")).hexdigest()[:8], 16)
    return 1000000000 + (h % 1000000000)

# 每个模板需要独立的模型 ID（同一模板 + 同一字段结构 = 同一模型）
_TEMPLATE_MODEL_IDS = {
    # v2（2026-09-23）：三套模板都新增了 Dict 字段承载 ECDICT 词典条目块。
    # 因为字段结构变了，model id 必须同步换新——沿用旧 id 会让 Anki 认为
    # 「同名记事类型结构被改」并弹更新提示，对用户是纯粹的噪音。
    "modern_qa": 1607392339,
    "elegant_vocab": 1607392340,
    "cloze_highlight": 1607392341,
    # v3：引入 anki-prettify（MIT）后新增的四套。
    # 其中三套标准型字段结构相同（Front/Back/Dict），但**不能共用 model id**：
    # 它们的 CSS 不同，共用会让用户在 Anki 里切换模板时互相覆盖样式。
    "prettify_minimal": 1607392342,
    "prettify_nord": 1607392343,
    "prettify_dracula": 1607392344,
    "prettify_cloze": 1607392345,
    # v4（2026-09-23）：互动题型。字段结构各不相同，必须各自独立。
    "interactive_choice": 1607392346,
    "interactive_typein": 1607392347,
    "interactive_order": 1607392348,
    "interactive_match": 1607392349,
    # v5（2026-09-28）：高阶专业与学科模板。
    "code_craft": 1607392350,
    "med_foldout": 1607392351,
    "cornell_divided": 1607392352,
    "marker_highlight": 1607392353,
}

# 卡片数据键（小写）→ 模板字段名（首字母大写）的映射
_FIELD_ALIAS = {
    "front": "Front",
    "back": "Back",
    "phonetic": "Phonetic",
    "pos": "Pos",
    "example": "Example",
    "root": "Root",
    "hint": "Hint",
    "text": "Text",
    # 词典条目块：由 app/dictionary.render_entry_html 预渲染的 HTML 字符串。
    # 用一个字段承载整个条目，而不是拆成 Pos/Meaning/Exchange/... 一堆字段——
    # 后者会让模板条件渲染逻辑爆炸式增长，且用户无法整体隐藏。
    "dict_html": "Dict",
    # 互动题型的结构化数据（书写约定见 app/templates_repo.py 的互动题型段）
    "options": "Options",   # 选择题：每行一个选项，正确项行首 *
    "items": "Items",       # 排序题：每行一项，按正确顺序书写
    "pairs": "Pairs",       # 配对题：每行一组，左右用 :: 分隔
}


def _normalize_lesson_tag(lesson) -> str:
    """把 LLM 返回的 lesson 字段规范化成统一的「课时N」标签。

    LLM 可能返回「课时1」「课时 1」「Lesson 1」「第1课」甚至裸「1」，
    若不归一，「课时 1」和「课时1」会被 Anki 当成两个不同标签，导致
    用户在左侧导航栏按课时分组时出现断裂。统一收敛成「课时N」。
    无法识别课时号时返回空串（宁可不要标签，也不塞一个脏标签）。
    """
    if not lesson:
        return ""
    s = str(lesson).strip()
    if not s:
        return ""
    m = re.search(r'(\d+)', s)
    if not m:
        return ""
    return f"课时{m.group(1)}"


def _to_template_fields(card: dict, fields: list, template_id: str = None) -> list:
    """把卡片数据按模板字段顺序对齐，缺失留空。

    特殊处理：
    - cloze 模板的 Text 字段承载「含挖空的句子」，生成端用 front 存放 → 优先取 front。
    - cloze 模板的 Back Extra 字段承载背面附加内容，生成端用 back 存放 → 取 back。
    """
    values = []
    for f in fields:
        if f == "Text":
            val = (card.get("text") or card.get("front") or "")
        elif f == "Back Extra":
            val = (card.get("back_extra") or card.get("back") or "")
        else:
            key = next((k for k, v in _FIELD_ALIAS.items() if v == f), None)
            val = (card.get(key) if key else "") or ""
            if f == "Example" and card.get("family"):
                fam_text = str(card.get("family") or "").strip()
                if fam_text:
                    fam_html = f"<div class='vocab-family' style='margin-top:10px;padding:6px 10px;background:rgba(37,99,235,0.06);border-left:3px solid #2563eb;border-radius:4px;font-size:13px;color:#1e40af;'><strong>🔗 课程串记：</strong>{fam_text}</div>"
                    val = f"{val}<br>{fam_html}" if val else fam_html
        values.append(str(val or ""))
    return values


def build_apkg(cards: list, deck_name: str = "AI 生成卡片",
               output_dir: str = "data", template_id: str = None,
               media_files=None) -> str:
    """
    把卡片打包成 .apkg（整批统一模板）。

    cards: [{"front": "...", "back": "...", ...}, ...]  字段名见 _FIELD_ALIAS
    template_id: "modern_qa" | "elegant_vocab" | "cloze_highlight"
    media_files: 要并入卡包的媒体文件路径列表（图片/音频），缺省为空。

    返回：生成的 .apkg 文件绝对路径。
    """
    template_id = template_id or templates_repo.DEFAULT_TEMPLATE
    tpl = templates_repo.get_template(template_id)

    model_id = _TEMPLATE_MODEL_IDS.get(template_id, 1607392319)
    fields = tpl["fields"]

    # 填空模板必须用 cloze 模型类型（type=1），否则 Anki 不识别 {{cloze:...}} 挖空。
    # 判定交给模板自己声明（templates_repo.is_cloze_template），
    # 不要再写回 `template_id == "cloze_highlight"` 那种硬编码——
    # 本轮新增 prettify 填空模板时，那种写法必然漏改。
    is_cloze = templates_repo.is_cloze_template(template_id)
    model = genanki.Model(
        model_id,
        f"卡片-{tpl['name']}",
        fields=[{"name": f} for f in fields],
        templates=[{"name": tpl["name"], "qfmt": tpl["qf"], "afmt": tpl["af"]}],
        css=tpl["css"],
        model_type=1 if is_cloze else 0,
    )

    deck = genanki.Deck(get_deck_id(deck_name), deck_name)

    for card in cards:
        values = _to_template_fields(card, fields, template_id)
        tags = []
        # 🔴 课时标签生成：优先用 LLM 精确返回的 lesson（单卡级），
        #    缺失时回退到 chunk 级 _chunk_title（「课时 1~12」→ 提取起始课时）。
        #    两者都做规范化：lesson 可能被 LLM 写成「课时1」「课时 1」「1」，
        #    统一收敛成「课时N」这一个 Anki 标签，避免「课时 1」和「课时1」
        #    被当成两个不同标签、分组失效。
        lesson_tag = _normalize_lesson_tag(card.get("lesson"))
        if lesson_tag:
            tags.append(lesson_tag)
        elif card.get("_chunk_title"):
            m = re.search(r'课时\s*(\d+)', str(card["_chunk_title"]))
            if m:
                tags.append(f"课时{m.group(1)}")
        note = genanki.Note(model=model, fields=values, tags=tags)
        deck.add_note(note)

    os.makedirs(output_dir, exist_ok=True)
    # 文件名必须唯一：只用秒级时间戳的话，同一秒内的两个请求会写到同一路径
    # 互相覆盖（先写的那个用户的响应体已经被读取/正在读取，会拿到别人的卡组）。
    # 叠一个随机后缀把它变成实际不可能碰撞。
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    filename = f"anki-cards-{timestamp}-{secrets.token_hex(4)}.apkg"
    filepath = os.path.join(output_dir, filename)

    media_files = list(media_files) if media_files else []
    genanki.Package(deck, media_files=media_files).write_to_file(filepath)
    return os.path.abspath(filepath)
