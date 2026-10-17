#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成「可对外分发」的模板包：每个自研模板一个 .apkg + 一份模板源码。

用途
----
发布到 GitHub 与 AnkiWeb 共享牌组时，需要的是**别人能直接用**的产物，而不是站内 ID：
  · decks/<id>.apkg      双击导入即得一套带示例卡的牌组（也是 AnkiWeb 的上传件）
  · templates/<id>/*     正/背面模板与 CSS 原文，可粘进 Anki 的模板编辑器
  · decks/MANIFEST.json  清单（id / 名称 / 授权 / 卡片数 / 字节数），供 README 与核对使用

为什么不做成一次性脚本
  模板改了就要重新发布。脚本化之后「改模板 → 重跑 → 提交 PR/上传」是一条可重复的路，
  而不是每次靠手抄 CSS。

授权红线（脚本里显式声明，不靠记忆）
  · 只导出**自研**模板（LC Learning 原创）。
  · Prettify 系列（MIT, @pranavdeshai）是第三方作品，**不打包、不放进本仓库**；
    只在仓库 README/NOTICE 里致谢。
  · 每套模板的授权取 templates_repo 的声明，缺省按 CC-BY-4.0（与导出的卡片页脚一致）。

用法
    .venv/bin/python scripts/build_share_decks.py \
        --out ~/WorkBuddy/anki-card-templates
"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import templates_repo as tr  # noqa: E402
from app.apkg_builder import build_apkg  # noqa: E402

# --------------------------------------------------------------------------
# 对外分发清单：模板 id → (对外英文/中文名, 授权, 示例卡)
# 示例卡刻意写成「有实际内容」的演示，而不是 abc/123——
# 下载者导入后能直接看到这套模板长什么样，也顺手拿到一点真东西。
# --------------------------------------------------------------------------
SAMPLE_CARDS = {
    "modern_qa": [
        {"front": "间隔重复的核心是什么？", "back": "在「即将遗忘」的时刻安排复习——太早是浪费，太晚等于重学。"},
        {"front": "Anki 里一张卡片应该放多少内容？", "back": "一个可独立回忆的点。答案控制在一句话内。"},
        {"front": "Anki 的四个评分按钮如何使用？", "back": "按真实情况选。评分是算法的输入，乱按会让排期失真。"},
        {"front": "为什么「重读」比「回忆」效果差？", "back": "重读只产生「看起来很熟」的错觉；考试要求的是从零把答案调出来。"},
        {"front": "Anki 里什么是「顽固卡」(leech)？", "back": "反复答错的卡。正确处置是改写或删除，而不是加大复习频率。"},
        {"front": "每天新卡量该定多少？", "back": "按你能承受的日复习量倒推。稳态日复习量约为日新卡量的 5–10 倍。"},
        {"front": "为什么答案里最好保留出处或例句？", "back": "线索能降低孤立记忆的难度；没有锚点的答案遗忘更快。"},
        {"front": "Anki 的牌组和标签分别用来做什么？", "back": "牌组控制复习节奏（上限/预设），标签负责多维度分类。"},
    ],
    "elegant_vocab": [
        {"front": "retention", "phonetic": "/rɪˈtenʃn/", "pos": "n.", "back": "保持；记忆力", "root": "retain + -tion", "example": "Regular review improves long-term retention of vocabulary."},
        {"front": "spacing", "phonetic": "/ˈspeɪsɪŋ/", "pos": "n.", "back": "间隔；间距", "root": "space + -ing", "example": "Spacing effect: distributed practice beats massed practice."},
        {"front": "cumulative", "phonetic": "/ˈkjuːmjələtɪv/", "pos": "adj.", "back": "累积的", "root": "cumulate + -ive", "example": "Knowledge is cumulative: each card builds on the last."},
        {"front": "retrieve", "phonetic": "/rɪˈtriːv/", "pos": "v.", "back": "取回；检索", "root": "re- + triv- (find)", "example": "You must retrieve the answer before revealing it."},
        {"front": "elaborate", "phonetic": "/ɪˈlæbərət/", "pos": "v.", "back": "详述；阐述", "root": "e- + labor + -ate", "example": "Elaborating on an answer deepens encoding."},
        {"front": "consolidate", "phonetic": "/kənˈsɒlɪdeɪt/", "pos": "v.", "back": "巩固；合并", "root": "con- + solid + -ate", "example": "Sleep consolidates what you studied during the day."},
        {"front": "override", "phonetic": "/ˌəʊvəˈraɪd/", "pos": "v.", "back": "推翻；凌驾于", "root": "over- + ride", "example": "Do not override the scheduler by hand."},
        {"front": "dilute", "phonetic": "/daɪˈluːt/", "pos": "v.", "back": "稀释；削弱", "root": "di- + lu- (wash)", "example": "Too many new cards dilute the value of daily review."},
    ],
    "cloze_highlight": [
        {"front": "间隔重复的收益来自{{c1::按时}}复习，而不是复习总时长。", "back": "间隔是按天计算的，中断会打乱整条曲线。"},
        {"front": "一张卡片只放{{c1::一个}}可独立回忆的知识点。", "back": "卡片过大时，答错也无法定位错在哪一处。"},
        {"front": "Anki 的评分按钮有四档：重来、困难、{{c1::良好}}、简单。", "back": "评分是算法输入，不是自我安慰。"},
        {"front": "答错时，算法会{{c1::缩短}}下一次复习的间隔。", "back": "所以手动改间隔是在和算法打架。"},
        {"front": "填空卡的挖空语法用{{c1::双}}层花括号，且必须用英文输入法。", "back": "中文全角花括号无效，这是最常见的失败原因。"},
        {"front": "IOS 端的 Anki 客户端叫 {{c1::AnkiMobile}}，是付费应用。", "back": "桌面端与安卓端免费。"},
    ],
    "code_craft": [
        {"front": "用一条命令查看当前目录下各文件占用空间（人类可读）：", "back": "du -sh *"},
        {"front": "撤销最近一次提交但保留改动：", "back": "git reset --soft HEAD~1"},
        {"front": "在 git 中查看某个文件的历史改动逐行来源：", "back": "git blame <file>"},
        {"front": "找出监听 8080 端口的进程：", "back": "lsof -i :8080"},
        {"front": "Python 中把一个列表按每 3 个元素切块：", "back": "[lst[i:i+3] for i in range(0, len(lst), 3)]"},
        {"front": "SQL 中统计每个分组的行数并按数量降序：", "back": "SELECT k, COUNT(*) c FROM t GROUP BY k ORDER BY c DESC;"},
    ],
    "med_foldout": [
        {"front": "心输出量的决定因素", "back": "心输出量 = 心率 × 每搏输出量。\n每搏输出量取决于前负荷、后负荷与心肌收缩力。"},
        {"front": "休克的分期与主要表现", "back": "代偿期：血压尚可、心率增快、脉压减小。\n失代偿期：血压下降、尿量减少、意识改变。\n不可逆期：多器官功能衰竭。"},
        {"front": "急性左心衰的典型表现", "back": "端坐呼吸、夜间阵发性呼吸困难、咳粉红色泡沫痰、双肺满布湿啰音。"},
        {"front": "高钾血症的心电图改变顺序", "back": "T 波高尖 → P 波低平/消失 → QRS 增宽 → 正弦波。"},
        {"front": "消化性溃疡的并发症", "back": "出血、穿孔、幽门梗阻、癌变（胃溃疡需警惕）。"},
        {"front": "糖尿病酮症酸中毒的处理要点", "back": "补液优先 → 小剂量胰岛素 → 纠正电解质（尤其钾）→ 寻找诱因。"},
    ],
    "cornell_divided": [
        {"front": "左栏线索：为什么睡眠后复习效果更好？", "back": "睡眠期间记忆会被巩固（consolidation），白天学的内容在睡眠中被转移为长期记忆。\n\n→ 把新卡放在睡前复习，比放在疲劳的下午更划算。"},
        {"front": "左栏线索：什么是「最小信息原则」？", "back": "一张卡只承载一个可独立回忆的点。\n\n→ 违反它的症状是：答错时你无法判断是哪一个点没记住。"},
        {"front": "左栏线索：复习量为什么会失控？", "back": "新卡数在几周后被间隔重复放大 5–10 倍。\n\n→ 所以「每天 100 张新卡」的真实代价是稳态每天 500+ 张复习。"},
        {"front": "左栏线索：为什么要主动回忆而不是重读？", "back": "重读制造「已掌握」的错觉，那是识别而非回忆。\n\n→ 先自己答、再翻面，顺序不能颠倒。"},
        {"front": "左栏线索：卡片为什么要写出处？", "back": "线索降低孤立记忆难度，也便于回查原文。\n\n→ 没有锚点的答案遗忘更快。"},
        {"front": "左栏线索：什么内容不该做成卡片？", "back": "需要现场构建的内容：数学推导、写代码、写文章。\n\n→ 卡片只负责「记住」，不负责「会用」。"},
    ],
    "marker_highlight": [
        {"front": "纸质荧光：为什么纸质笔记抄一遍就记住是错觉？", "back": "抄写是低强度的重复动作，产生熟悉感但不产生可检索的记忆。"},
        {"front": "纸质荧光：荧光笔标记的关键问题是什么？", "back": "标记太多等于没标记——你的眼睛会习惯所有颜色，重点消失。"},
        {"front": "纸质荧光：什么内容值得手工做卡？", "back": "你的错题、你自己的理解偏差、教材里没有明说的坑。"},
        {"front": "纸质荧光：卡片正面应该避免什么？", "back": "避免提示。有提示的正面会让你被提示引导，而不是真的回忆。"},
        {"front": "纸质荧光：为什么答案要短？", "back": "超过三行，复习就变成阅读理解，效率断崖下降。"},
        {"front": "纸质荧光：多久复习一次？", "back": "让算法决定：答得越熟，间隔会自动拉得越长。"},
    ],
    "interactive_choice": [
        {"front": "在 Anki 中，「最小信息原则」指的是？", "options": "*一张卡只承载一个可独立回忆的知识点\n一张卡的答案不能超过三行\n所有卡片必须使用同一种模板\n卡片必须包含图片", "back": "卡片过大时，答错也无法定位是哪一个点没记住。"},
        {"front": "下列哪项不是 Anki 的评分按钮？", "options": "重来\n困难\n*跳过\n简单", "back": "四个按钮是重来／困难／良好／简单，没有「跳过」。"},
        {"front": "关于间隔重复，正确的说法是？", "options": "复习总时长决定了记忆效果\n*在即将遗忘时复习，收益最大\n间隔越短记得越牢\n每天复习越多越好", "back": "在遗忘曲线的临界点复习，单位时间的收益最高。"},
        {"front": "Anki 的牌组（Deck）主要用来做什么？", "options": "*控制复习节奏（上限与预设）\n对卡片做多维度分类\n存储卡片里的图片\n备份整个集合", "back": "牌组是节奏单位；多维度分类应当用标签。"},
        {"front": "哪种内容最不适合做成卡片？", "options": "外语词汇\n法律条文期限\n*需要现场推导的数学证明\n医学名词", "back": "卡片只负责「记住」，不负责「现场构建」。"},
        {"front": "答错一张卡后，算法通常会？", "options": "*缩短下一次复习的间隔\n把该卡永久删除\n不改变任何安排\n延长下一次复习的间隔", "back": "答错是「还没记住」的信号，间隔会被缩短。"},
    ],
    "interactive_typein": [
        {"front": "Anki 的 iOS 客户端叫 [[AnkiMobile]]。", "back": "桌面端与安卓端免费，iOS 端为付费应用。"},
        {"front": "填空卡的挖空语法是 [[{{c1::答案}}]]（写出语法）。", "back": "双层花括号 + c 编号，必须英文输入法。"},
        {"front": "间隔重复的理论基础是 [[艾宾浩斯]] 遗忘曲线。", "back": "遗忘先快后慢，所以复习应前密后疏。"},
        {"front": "Anki 中反复记不住的卡片被称为 [[顽固卡]] 或 leech。", "back": "处置方式是改写或删除，而不是加大频率。"},
        {"front": "制卡时，一张卡应只包含 [[一]] 个知识点。", "back": "答错时才能定位到具体是哪一处没记住。"},
        {"front": "Anki 导出牌组的文件后缀是 [[.apkg]]。", "back": "整个集合的完整备份是 .colpkg，导入会覆盖。"},
    ],
    "interactive_order": [
        {"front": "把「建立一套可持续的 Anki 复习流程」排成正确顺序：", "items": "整理材料，找出可考的知识点\n按最小信息原则拆成问答对\n导入 Anki 并设定新卡上限\n每天清空到期卡，如实评分\n定期清理顽固卡", "back": "顺序错了最常见的后果是：一上来就导入几千张卡，然后被复习量劝退。"},
        {"front": "把「卡片改写得更好的步骤」排序：", "items": "观察这张卡反复失败的具体原因\n判断是卡片太大、太抽象、还是没理解\n拆分或补充线索\n放到复习队列里验证", "back": "先诊断再动手，否则改完还是记不住。"},
        {"front": "把「新手上手 Anki」的步骤排序：", "items": "安装桌面端客户端\n注册 AnkiWeb 并开启同步\n导入或制作一副小牌组\n每天限量的复习，坚持两周\n根据实际时间再调整新卡上限", "back": "起步阶段宁可少，也不要一次给满。"},
        {"front": "把「一次复习中的正确动作」排序：", "items": "读正面问题，先自己回忆\n翻到背面核对\n如实选择评分按钮\n进入下一张", "back": "先看答案就等于把主动回忆变成了阅读。"},
        {"front": "把「处理顽固卡」的步骤排序：", "items": "筛出带 leech 标签的卡\n逐张判断失败原因\n改写、拆分或删除\n回到队列验证", "back": "集中处理比在复习队列里反复遭遇高效得多。"},
        {"front": "把「按材料类型选择制卡方式」的顺序排好：", "items": "零散心得与错题 → 手工做卡\n已整理成两列的数据 → 表格导入\n成篇的讲义与真题 → 交给工具自动拆卡", "back": "选错方式的时间成本，比制卡本身还高。"},
    ],
    "interactive_match": [
        {"front": "把 Anki 的四个评分按钮与它们的含义配对：", "pairs": "重来 :: 没想起来，卡片很快再来\n困难 :: 勉强想起，间隔小幅增长\n良好 :: 正常想起\n简单 :: 秒答且很熟，间隔大幅拉长", "back": "评分是算法的输入。"},
        {"front": "把内容类型与最合适的卡片形式配对：", "pairs": "句子、语法、法条原文 :: 填空卡\n单词与术语 :: 问答卡\n步骤与流程 :: 有序问答卡\n判断说法对错 :: 选择题卡", "back": "形式选错会把可背的内容变成难背的内容。"},
        {"front": "把 Anki 各端与收费情况配对：", "pairs": "Windows / macOS :: 免费\n安卓 AnkiDroid :: 免费\niOS AnkiMobile :: 官方付费应用\nAnkiWeb 同步 :: 免费", "back": "Anki 官方没有订阅制客户端。"},
        {"front": "把问题与处置方式配对：", "pairs": "卡片太大 :: 拆成多张\n答案太抽象 :: 补线索与出处\n概念本身没懂 :: 暂停卡片，先理解\n内容不重要 :: 直接删除", "back": "删低价值卡是止损，不是浪费。"},
        {"front": "把数据文件与用途配对：", "pairs": ".apkg :: 单个牌组的导出包，导入时与现有内容合并\n.colpkg :: 整个集合的完整备份，导入会覆盖\n.apkg 中的媒体 :: 图片与音频一并打包", "back": "误用 .colpkg 是常见的丢数据方式。"},
        {"front": "把复习量概念与其数量级配对：", "pairs": "每天 10–15 张新卡 :: 约 80–120 张稳态复习\n每天 20–30 张新卡 :: 约 150–250 张稳态复习\n每天 40–60 张新卡 :: 约 300–500 张稳态复习", "back": "新卡量会被放大 5–10 倍，这是劝退的主要来源。"},
    ],
}

# 对外发布时的模板展示名（中文名 + 一句说明），避免只给内部 id
DISPLAY = {
    "modern_qa": ("现代简约 Modern QA", "一问一答，正文层级清晰，通用性最好。"),
    "elegant_vocab": ("学术雅致 Elegant Vocab", "带音标、词性、词根与例句的词汇卡。"),
    "cloze_highlight": ("荧光高亮 Cloze Highlight", "挖空后以荧光色标出，适合背句子与法条。"),
    "code_craft": ("极简代码 Code Craft", "等宽字体与代码块样式，适合编程类记忆。"),
    "med_foldout": ("医考折叠 Med Foldout", "答案分层折叠，先看大类再展开细节。"),
    "cornell_divided": ("康奈尔双栏 Cornell Divided", "左线索右笔记的双栏结构。"),
    "marker_highlight": ("纸质荧光 Marker Highlight", "模拟纸质荧光笔的重点标注观感。"),
    "interactive_choice": ("互动 · 选择题 Choice", "在卡片里直接作答并即时判分。"),
    "interactive_typein": ("互动 · 填空题 Type-in", "打字输入答案，自动比对。"),
    "interactive_order": ("互动 · 排序题 Order", "拖拽排出正确顺序。"),
    "interactive_match": ("互动 · 配对题 Match", "左右两列配对。"),
}

# 明确排除：第三方作品不进本仓库（只致谢）。
EXCLUDE_THIRD_PARTY = ("prettify_minimal", "prettify_nord", "prettify_dracula", "prettify_cloze")


def _ensure_dir(p: Path) -> Path:
    """建目录，已存在就直接返回。

    🔴 为什么不写 `mkdir(parents=True, exist_ok=True)`：本机沙箱的写入代理在
    「目标已存在」时抛的是 `PermissionError(EEXIST)`，不是 `FileExistsError`，
    `exist_ok=True` 拦不住 —— 第二次跑这个脚本就会崩在 mkdir 上。
    显式判存在再建，两种异常都不会发生。
    """
    if not p.exists():
        p.mkdir(parents=True)
    return p


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path.home() / "WorkBuddy" / "anki-card-templates"))
    args = ap.parse_args()

    out = Path(args.out).expanduser().resolve()
    decks_dir = _ensure_dir(out / "decks")
    tpl_dir = _ensure_dir(out / "templates")

    rows = []
    for tid in SAMPLE_CARDS:
        assert tid not in EXCLUDE_THIRD_PARTY, f"{tid} 是第三方作品，不应进入分发包"
        tpl = tr.get_template(tid)
        if tpl is None:
            print(f"  ⚠️ 跳过未知模板 {tid}")
            continue
        cards = SAMPLE_CARDS[tid]
        deck_name = f"模板示例 · {DISPLAY[tid][0]}"
        path = build_apkg(cards, deck_name=deck_name, output_dir=str(decks_dir), template_id=tid)

        # 统一文件名：build_apkg 用时间戳+随机后缀（防并发覆盖），
        # 但对发布物来说可预测的名字才有意义。
        target = decks_dir / f"{tid}.apkg"
        shutil.move(path, target)

        # 模板源码：方便别人直接粘进 Anki 的模板编辑器
        d = _ensure_dir(tpl_dir / tid)
        (d / "front.html").write_text(tpl["qf"], encoding="utf-8")
        (d / "back.html").write_text(tpl["af"], encoding="utf-8")
        (d / "style.css").write_text(tpl["css"], encoding="utf-8")
        (d / "README.txt").write_text(
            f"{DISPLAY[tid][0]}\n{DISPLAY[tid][1]}\n\n"
            f"笔记类型字段：{', '.join(tpl['fields'])}\n"
            f"授权：{tpl.get('license') or 'CC-BY-4.0 | LC Learning'}\n\n"
            "用法：在 Anki 里「工具 → 管理笔记类型 → 添加」，把 front.html / back.html "
            "分别粘进正面与背面模板，style.css 粘进「样式」框。\n",
            encoding="utf-8",
        )

        rows.append({
            "id": tid,
            "name": DISPLAY[tid][0],
            "description": DISPLAY[tid][1],
            "license": tpl.get("license") or "CC-BY-4.0 | LC Learning",
            "fields": tpl["fields"],
            "interactive": tpl.get("interactive", ""),
            "cloze": bool(tpl.get("cloze")),
            "cards": len(cards),
            "file": f"decks/{tid}.apkg",
            "bytes": target.stat().st_size,
        })
        print(f"  ✅ {tid:20s} {target.name:24s} {target.stat().st_size:>7d} B  {len(cards)} 张")

    # ------------------------------------------------------------------
    # 内容牌组：站点 /flashcards 页面上的那 12 张英文闪卡。
    #
    # 🔴 为什么不手写一份：页面文案已承诺「这 12 张也打包成了 .apkg」，
    #    而卡片内容住在 app/seo_pages.py 的 FLASHCARDS 里。如果这里另抄一份，
    #    两边迟早不一致——页面显示的与用户下载到的不是同一批卡。
    #    所以牌组从**同一份数据**生成，页面文案才站得住。
    # ------------------------------------------------------------------
    from app import seo_pages as _sp  # noqa: PLC0415

    cards_en = [{"front": c["front"], "back": c["back"]} for c in _sp.FLASHCARDS]
    path = build_apkg(cards_en, deck_name="Spaced Repetition Flashcards",
                      output_dir=str(decks_dir), template_id="modern_qa")
    en_target = decks_dir / "spaced-repetition-flashcards.apkg"
    shutil.move(path, en_target)
    rows.append({
        "id": "spaced-repetition-flashcards",
        "name": "Spaced Repetition Flashcards (content deck)",
        "description": "12 English flashcards explaining spaced repetition; "
                       "same content as the /flashcards page",
        "license": "CC-BY-4.0 | LC Learning",
        "fields": tr.get_template("modern_qa")["fields"],
        "interactive": "",
        "cloze": False,
        "cards": len(cards_en),
        "file": f"decks/{en_target.name}",
        "bytes": en_target.stat().st_size,
        "note": "内容牌组，不是模板；无对应的 previews/ 图",
    })
    print(f"  ✅ {'flashcards':20s} {en_target.name:24s} {en_target.stat().st_size:>7d} B  {len(cards_en)} 张")

    (decks_dir / "MANIFEST.json").write_text(
        json.dumps({"generated_by": "scripts/build_share_decks.py",
                    "source_page": "https://www.lanche.website/flashcards",
                    "templates": rows}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"\n输出目录：{out}")
    print(f"共 {len(rows)} 个包（11 套模板 + 1 个内容牌组）；清单：decks/MANIFEST.json")
    print(f"已排除的第三方模板（不打包）：{', '.join(EXCLUDE_THIRD_PARTY)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
