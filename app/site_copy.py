"""站点文案外部化。

为什么要有这一层
----------------
改一句话要动 HTML、要部署、要找我，成本太高。用户（站主）自己最清楚该怎么写，
所以把「会反复改的营销文案」抽成键值，后台能直接编辑并立即生效。

设计原则
--------
1. **默认值编译进代码**。JSON 只做覆盖层。
   这样 JSON 缺失/损坏/被误删时页面照常显示默认文案，绝不会出现空白或
   `{{key}}` 残留在页面上——外部化最怕的就是把「内容」变成「依赖」。
2. **只存字符串**。键 → 一段文字，后台就是一张可搜索的键值表。
   不做列表/嵌套结构：那需要专门的编辑器，改起来反而更难。
   所以评价区这种「N 条」的内容，用 tm1_name / tm1_role / tm1_text 这种
   带序号的平铺键，虽然啰嗦，但编辑器只需要一个 textarea。
3. **只外部化「营销文案」**。UI 标签（按钮、表单提示、错误提示）不进来——
   它们是交互契约的一部分，改错一个字就可能让前后端对不上。

用法
----
    from app import site_copy
    html = site_copy.render(html)          # 把 {{key}} 换成当前文案
    site_copy.save({"app.feat1_title": "..."})

数据位置：`data/site_copy.json`（宿主机挂载卷，跨部署保留）。
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

# 与 main.py 的 data 目录保持同一处：容器里 /app/data 是挂载卷
_DATA_DIR = Path(os.getenv("DATA_DIR", "") or (Path(__file__).resolve().parent.parent / "data"))
_PATH = _DATA_DIR / "site_copy.json"

_LOCK = threading.Lock()

# {{key}} 占位符。只认 [a-zA-Z0-9_.-]，避免误吃页面里的其它花括号
# （内联 <style>/<script> 里有大量 {{ 之外的花括号，必须窄匹配）。
_PLACEHOLDER = re.compile(r"\{\{([a-zA-Z0-9_.\-]+)\}\}")


# ==========================================================================
# 默认文案
# --------------------------------------------------------------------------
# 🔴 这里是「大白话」基线。写文案时的硬规矩：
#    · 不写行话：CSS 注入 / 渲染引擎 / 最小信息元 / 认知科学 / 抗遗忘率 /
#      A 级质检 / 挖空语法 / 交互遮罩 / 记忆资产 / 并发通道 / 所见即所得
#    · 不自我评价：「真正能用的东西」「专业级」「完美适配」一律不写
#    · 说「你能得到什么」，不说「我们用了什么技术」
# ==========================================================================
DEFAULTS: dict[str, str] = {
    # ---------------- 工具页 /app ----------------
    "app.brand_sub": "输入文字或 Word，一键出卡",
    "app.panel_title": "左边选什么，右边就是什么",
    "app.panel_desc": "不用先生成再猜效果。左边选好模板，右边这张卡就按那个样子显示。",
    "app.feat1_title": "卡片自带排版",
    "app.feat1_desc": "导入 Anki 就是排好的样子，电脑、手机、深色模式都好看",
    "app.feat2_title": "导入前先检查一遍",
    "app.feat2_desc": "会检查有没有空着的、填错的，尽量让你导入时不报错",
    "app.feat3_title": "一键导出 .apkg",
    "app.feat3_desc": "下载一个文件，双击就进 Anki，不用手动一张张加",
    "app.generate_btn": "一键生成卡片",
    "app.progress_text": "正在拆解内容…",
    "app.progress_sub": "把长材料拆成一个个好背的点",
    "app.empty_title": "右边这张卡，就是你会得到的样子",
    "app.ix_note": "这类卡片能直接在 Anki 里点、拖、填。导出后一样能用，断网也没问题。",
    "app.golden_title": "一个提醒",
    "app.golden_text": "一张卡只放一个知识点，记得更牢。「详细」会补上同义词和例句，但仍然一张卡只讲一件事。",
    # 工具页底部的推广位（联盟链接），内容本身在 app/promos.py
    "app.promo_title": "广告",
    "app.promo_sub": "",
    "app.promo_vip_link": "开通会员去广告",

    # ---------------- 产品介绍页 /intro ----------------
    "intro.badge": "输入材料 · 自动生成 · 导入就能背",
    "intro.h1": "把学习材料变成能背的卡片",
    "intro.sub": "输入文字或 Word 文档，自动拆成一张张卡片，下载后双击就进 Anki",
    "intro.feat1_title": "自动拆分",
    "intro.feat1_desc": "长篇材料自动拆成「一张卡一个问题」，不用自己切",
    "intro.feat2_title": "自带排版",
    "intro.feat2_desc": "卡片是排好版的，导入就能看，深色模式也对",
    "intro.feat3_title": "一键导出",
    "intro.feat3_desc": "下载一个文件，双击直接进 Anki 官方客户端",
    "intro.feat4_title": "长文档不丢内容",
    "intro.feat4_desc": "几十上百个课时的材料，自动拆成多路同时处理，不会只挑开头几页",
    "intro.feat5_title": "能点能拖的卡片",
    "intro.feat5_desc": "选择题、配对、排序、填空，在 Anki 里直接点选作答，不是只能看",
    "intro.feat6_title": "老卡包也能翻新",
    "intro.feat6_desc": "上传已有的 .apkg，一键换上新排版；词卡还会自动补音标和词性",
    "intro.steps_title": "三步就能用",
    "intro.step1": "粘贴材料",
    "intro.step2": "选模板生成",
    "intro.step3": "导出到 Anki",
    "intro.cta": "免费试试",
    "intro.cta_note": "新用户注册即送 100 积分，可先免费试用",

    # ---------------- 门户页 / ----------------
    "portal.title": "学习工具开发者",
    "portal.bio": "本名胡启岩，Rancho。我在做学习工具，也在用它学自己的东西。",
    "portal.about_lead": "我在做学习工具。产品的思路，来自我自己学语言时踩过的坑。",
    "portal.about_p1": "语言是我最早认真做的一件事。为了让成绩上去，我把「怎么学」拆成了一套能检查的流程：先提取关键信息，再定位逻辑词，最后给每道错题归因。",
    "portal.about_p2": "后来我发现，这套流程里最管用的部分——把知识拆到最小，再逼自己主动想起来——正好就是 Anki 在做的事。区别是我一直在手工做，很慢。",
    "portal.about_p3": "Anki 小工坊就是把这段手工活自动化：你给一段文字或一个 Word 文档，它负责拆解、排版、打包成能直接导入的文件。这个项目还在做，我也还在用它整理自己学的东西。",
    "portal.principles_title": "我做工具的几个前提",
    "portal.principles_lead": "这三条决定了小工坊怎么拆知识点、怎么出题。",
    "portal.prin1_src": "最小信息量",
    "portal.prin1_title": "一张卡只放一个点",
    "portal.prin1_desc": "宁可拆成十张小的，也不要一张塞满。塞满的卡，复习时只会被跳过。",
    "portal.prin2_src": "主动回忆",
    "portal.prin2_title": "能自己说出来才算记住",
    "portal.prin2_desc": "看过一遍不算数。合上材料能复述，才算过。工具该做的是逼你输出，而不是让你舒服地重读。",
    "portal.prin3_src": "可检查的流程",
    "portal.prin3_title": "把「认真学」拆成能打勾的项",
    "portal.prin3_desc": "「认真」没法执行，「提取关键信息 → 定位逻辑词 → 错误归因」可以。抽象要求必须落到具体动作上。",
    "portal.prin4_src": "先用起来",
    "portal.prin4_title": "我自己每天在用",
    "portal.prin4_desc": "小工坊最早是给我自己做的。现在功能多了，但我还是拿它整理自己要背的东西。",

    # ---------------- 常见顾虑（原「用户评价」板块） ----------------
    # 🔴 这里**不放任何虚构的用户评价**。原先那 4 条（林小满 / 陈默 / Yuki / 赵一鸣）是编出来的
    #    示例，属于虚假广告（《广告法》第二十八条点名「虚构用户评价」），也违背本项目的真实底线，
    #    2026-10-14 按站主要求全部删除。宁可没有评价，也不写假的。
    #    替代方案：换成「用户最担心的问题」，答案只用本站能负责、可核验的事实。
    #    将来真拿到用户原话，在 /status/copy 里加 ck5.q / ck5.a … 并在 landing.html 增一张卡即可。
    "ck.title": "你可能担心的问题",
    "ck.lead": "这几条是新用户问得最多的。答案只写我们能负责、能核验的部分。",
    "ck1.q": "我上传的材料会被保存或公开吗？",
    "ck1.a": "只用来生成卡片，不会公开，也不会拿去训练任何东西。不放心的话，别传含个人信息的文件。",
    "ck2.q": "AI 生成的卡片准确吗？",
    "ck2.a": "工具会约束模型不补充材料之外的事实，释义、音标这类优先取内置词典，而不是让模型自由发挥。生成后建议先抽查十张再批量用。",
    "ck3.q": "以后不付费了，导出的卡片还能用吗？",
    "ck3.a": "能。.apkg 导入 Anki 后，卡片、排版和媒体都在你本地，永久可用，不依赖本站的账号或积分。",
    "ck4.q": "和 Anki 官方是什么关系？",
    "ck4.a": "本站是第三方制卡工具，与 Anki 官方没有隶属关系，也不用登录 Anki 账号。Anki 是 Ankitects Pty Ltd 的注册商标。",
}


def _read_json() -> dict:
    """读覆盖层。任何异常都退化成空 dict——外部化不能成为新的故障源。"""
    try:
        if not _PATH.exists():
            return {}
        raw = _PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        # 只接受字符串值，脏数据直接丢掉（默认值会顶上）
        return {k: v for k, v in data.items()
                if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        return {}


def get_all() -> dict:
    """默认值 + 覆盖层合并后的完整文案表。"""
    merged = dict(DEFAULTS)
    merged.update(_read_json())
    return merged


def get(key: str) -> str:
    """取一条文案；没有就用默认值，再没有就返回空串。"""
    override = _read_json()
    if key in override:
        return override[key]
    return DEFAULTS.get(key, "")


def is_modified(key: str) -> bool:
    if key not in _read_json():
        return False
    return _read_json()[key] != DEFAULTS.get(key)


def render(html: str) -> str:
    """把 HTML 里的 {{key}} 换成当前文案。

    未登记的键**保留原样**而不是替换成空串——这样在页面上能一眼看到
    `{{忘了登记的键}}`，比悄悄变成空白好排查得多。
    """
    if "{{" not in html:
        return html
    merged = get_all()

    def sub(m: "re.Match[str]") -> str:
        key = m.group(1)
        return merged.get(key, m.group(0))

    return _PLACEHOLDER.sub(sub, html)


def save(updates: dict) -> dict:
    """合并写入覆盖层。只接受字符串值，且只写 DEFAULTS 里登记过的键。

    限制「只写已登记的键」是为了防止后台编辑器往 JSON 里塞垃圾键，
    时间一长变成没人看得懂的坟场。
    """
    with _LOCK:
        cur = _read_json()
        n = 0
        for k, v in (updates or {}).items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            if k not in DEFAULTS:
                continue
            if v.strip() == DEFAULTS[k]:
                # 改回默认值 → 直接删掉覆盖，保持 JSON 干净
                cur.pop(k, None)
            else:
                cur[k] = v
            n += 1
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        _PATH.write_text(
            json.dumps(cur, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return {"ok": True, "saved": n, "path": str(_PATH)}


def reset_all() -> dict:
    """清空全部覆盖，回到默认文案。"""
    with _LOCK:
        try:
            _PATH.write_text("{}", encoding="utf-8")
        except Exception:
            pass
    return {"ok": True, "saved": 0, "path": str(_PATH)}
