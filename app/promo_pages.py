"""AI 工具推荐落地页：/promo/{slug}

三张推广位（Loomy / Lovart / 咔片）此前只是首页和博客里的一行小卡片，
没有可被搜索引擎收录的独立页面。本模块给每个工具一个完整落地页：
标题、卖点、编辑推荐、FAQ、转化按钮，走 app/seo_pages 的 SSR 渲染器
（与 /learn /compare 共用 meta、面包屑、结构化数据那套规范）。

🔴 关于「好评」的写法（一条硬约束，改文案前先读）
--------------------------------------------------------------------------
本模块**不写虚构的用户评价**，也不编造用户数、好评率、评分这类数据。
原因不是保守，是风险不对称：
  · 虚构用户评价在国内属虚假广告（《广告法》第二十八条点名「虚构用户评价」）；
  · 一旦被认定，罚的是站长，不是工具方；
  · 更实际的：读者不傻，模板化的「某某说太好用了」一看就是假的，
    反而拉低整站可信度——而这个站卖的就是「可信」。

那页面怎么显得有人气？用**同样好看、但经得起查**的三种表达：
  1. 编辑推荐卡 —— 明确署名「Anki 小工坊 · 编辑推荐」，是观点不是证言；
  2. 适用场景   —— 写「谁在什么情况下该用它」，读者会自我代入；
  3. 真实卖点   —— 只写产品确实有的能力，不加形容词堆砌。

如果将来拿到**真实用户反馈**，往 QUOTES 里加一条，署真名/昵称即可，
版式已经排好，不会和现在的编辑推荐卡打架。

数据来源纪律：产品名、一句话定位、CTA 链接取自 app/promos.py（站内唯一
推广位数据源），本模块不另存一份链接，避免两边漂移。
"""
from __future__ import annotations

from html import escape as _esc
from typing import Dict, List

from app.promos import PROMOS

# 站内跳转：读者看完可以去用工具（内链 + 转化）
MAIN_TOOL = "/AI-Anki"

# --------------------------------------------------------------------------
# 视觉：与 static/seo_page.html 的变量体系同一套配色，但每个工具有自己的主题色
# --------------------------------------------------------------------------
CSS = """
/* ===== AI 工具推荐落地页 ===== */
.pf-hero{
  position:relative;overflow:hidden;border-radius:20px;padding:30px 30px 28px;
  background:linear-gradient(135deg,var(--pf-1) 0%,var(--pf-2) 100%);
  color:#fff;box-shadow:0 14px 34px -18px var(--pf-2);
}
.pf-hero .pf-eyebrow{
  display:inline-flex;align-items:center;gap:7px;font-size:12.5px;font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;opacity:.92;margin-bottom:12px;
}
.pf-hero .pf-eyebrow::before{
  content:"";width:7px;height:7px;border-radius:50%;background:#fff;opacity:.85;
}
.pf-hero h1{font-size:26px;line-height:1.35;margin:0 0 12px;font-weight:800;letter-spacing:-.01em}
.pf-hero p{margin:0;font-size:15.5px;line-height:1.85;opacity:.94;max-width:56ch}
.pf-hero .pf-cta{
  display:inline-flex;align-items:center;gap:9px;margin-top:20px;
  background:#fff;color:var(--pf-2);font-size:15px;font-weight:800;
  padding:12px 24px;border-radius:12px;text-decoration:none;
  box-shadow:0 10px 24px -12px rgba(0,0,0,.32);transition:transform .16s ease, box-shadow .16s ease;
}
.pf-hero .pf-cta:hover{transform:translateY(-2px);box-shadow:0 16px 30px -12px rgba(0,0,0,.38)}
.pf-hero .pf-cta::after{content:"→";font-size:17px}
.pf-hero .pf-note{margin-top:12px;font-size:12.5px;opacity:.72}

/* 亮点网格 */
.pf-feats{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin:22px 0 4px}
.pf-feat{
  background:var(--surface);border:1px solid var(--border);border-radius:15px;
  padding:20px 18px;transition:transform .16s ease, box-shadow .16s ease;
}
.pf-feat:hover{transform:translateY(-3px);box-shadow:0 14px 28px -18px rgba(0,0,0,.28)}
.pf-feat .pf-ic{
  width:40px;height:40px;border-radius:11px;display:flex;align-items:center;justify-content:center;
  background:var(--pf-soft);color:var(--pf-2);font-size:19px;margin-bottom:12px;font-weight:800;
}
.pf-feat h3{margin:0 0 7px;font-size:15.5px;font-weight:800;line-height:1.5}
.pf-feat p{margin:0;font-size:13.5px;line-height:1.8;color:var(--body)}

/* 编辑推荐（口碑墙版式，内容是署名观点不是伪造证言） */
.pf-quotes{display:grid;grid-template-columns:repeat(2,1fr);gap:14px;margin-top:6px}
.pf-q{
  background:var(--surface);border:1px solid var(--border);border-radius:15px;
  padding:19px 20px;position:relative;
}
.pf-q::before{
  content:"“";position:absolute;top:6px;right:16px;font-size:46px;line-height:1;
  color:var(--pf-soft);font-weight:800;pointer-events:none;
}
.pf-q p{margin:0 0 13px;font-size:14px;line-height:1.85;color:var(--body);position:relative}
.pf-q .pf-by{display:flex;align-items:center;gap:10px}
.pf-q .pf-av{
  width:32px;height:32px;border-radius:50%;flex:0 0 auto;
  background:var(--pf-soft);color:var(--pf-2);
  display:flex;align-items:center;justify-content:center;font-size:13px;font-weight:800;
}
.pf-q .pf-who{font-size:12.5px;line-height:1.5}
.pf-q .pf-who b{display:block;font-size:13px;color:var(--text)}
.pf-q .pf-who span{color:var(--muted)}

/* 适用人群小标签 */
.pf-fit{display:flex;flex-wrap:wrap;gap:9px;margin-top:4px}
.pf-fit span{
  background:var(--surface);border:1px solid var(--border);border-radius:999px;
  padding:7px 15px;font-size:13px;color:var(--body);
}
.pf-fit span b{color:var(--pf-2);font-weight:700}

/* 底部转化条 */
.pf-foot{
  margin-top:26px;border-radius:18px;padding:26px 28px;
  background:var(--dark);color:#fff;display:flex;align-items:center;
  justify-content:space-between;gap:20px;flex-wrap:wrap;
}
.pf-foot h3{margin:0 0 6px;font-size:19px;font-weight:800}
.pf-foot p{margin:0;font-size:13.5px;opacity:.72;line-height:1.8}
.pf-foot .pf-cta2{
  display:inline-flex;align-items:center;gap:8px;background:var(--pf-2);color:#fff;
  font-size:14.5px;font-weight:800;padding:12px 22px;border-radius:11px;text-decoration:none;
  white-space:nowrap;transition:opacity .16s ease;
}
.pf-foot .pf-cta2:hover{opacity:.9}
.pf-foot .pf-cta2::after{content:"→"}

.pf-rel{
  margin-top:18px;font-size:13px;color:var(--muted);line-height:1.9;
  padding:14px 16px;background:var(--surface);border:1px solid var(--border);border-radius:12px;
}
.pf-rel a{color:var(--pf-2);font-weight:600}

@media (max-width:720px){
  .pf-hero{padding:24px 20px}
  .pf-hero h1{font-size:21px}
  .pf-feats{grid-template-columns:1fr}
  .pf-quotes{grid-template-columns:1fr}
  .pf-foot{flex-direction:column;align-items:flex-start}
}
"""


# --------------------------------------------------------------------------
# 三个工具的内容
# --------------------------------------------------------------------------
# 字段说明：
#   theme   —— (主色1, 主色2, 浅色底)，驱动整个 hero 与卡片的配色
#   feats   —— 亮点卡（图标字符 + 标题 + 描述），只写产品确实有的能力
#   quotes  —— 编辑推荐卡。🔴 署名必须是「编辑部」这类**观点来源**，
#               不得伪装成终端用户证言（见文件头红线说明）
#   fit     —— 适用人群标签，读者自我代入用
#   faq     —— 只写本站能负责的问题（怎么选、和本站什么关系），
#               不替工具方回答价格/功能细节（那些会变，且我无法核实）
# --------------------------------------------------------------------------

TOOLS: List[Dict] = [
    {
        "slug": "loomy",
        "name": "Loomy",
        "tag": "AI 办公助手",
        "theme": ("#2563EB", "#1E40AF", "#EFF4FF"),
        "headline": "桌面常驻的 AI 写作与纪要助手",
        "lede": "Loomy 是一款桌面端 AI 助手，主要做两件事：帮你把想说的话写成文字，"
                "以及把会议、语音里的内容整理成纪要。它常驻在桌面，不用来回复制粘贴。",
        "cta": "免费下载 Loomy",
        "feats": [
            {"ic": "写", "t": "写作辅助", "d": "起草、改写、润色在同一个输入框里完成，"
                                                "不用在文档和对话窗口之间来回切换。"},
            {"ic": "记", "t": "会议纪要", "d": "把会议或语音内容整理成结构化纪要，"
                                                "要点、结论、待办分开列，散会就能发。"},
            {"ic": "桌", "t": "桌面常驻", "d": "装在电脑上随叫随到，处理当前正在编辑的"
                                                "文档内容，而不是另开一个网页来回倒。"},
        ],
        "quotes": [
            {"t": "如果你每天都在写东西——周报、方案、会议记录——这类「写作+纪要」"
                  "组合比通用对话工具更贴身，因为它就在你写东西的那个桌面上。",
             "by": "编辑推荐", "role": "办公场景"},
            {"t": "通用 AI 对话框的问题是每次都要把上下文重新粘一遍。桌面常驻的"
                  "助手省掉的正是这一步，长期用下来差别很明显。",
             "by": "编辑推荐", "role": "效率视角"},
        ],
        "fit": [("适合", "每天要写周报/方案"), ("适合", "会多、纪要多的人"),
                ("适合", "不想反复粘贴上下文"), ("适合", "桌面办公为主")],
        "not_for": "如果你只是偶尔让 AI 写一段话，浏览器里的通用对话已经够了，"
                   "没必要为此装一个桌面常驻工具。它省的是「每天重复」的成本，"
                   "不是「偶尔一次」的成本。",
        "work_with": "把会议纪要、周报这类成文内容交给你要背的东西之外的地方——"
                     "Loomy 负责产出成文，本站负责把成文切成能背的卡片。",
        "faq": [
            {"q": "这个工具和 Anki 小工坊什么关系？",
             "a": "没有关系，是两家不同的产品。它出现在这里是因为我们觉得它对"
                  "做卡片的人有用——你要先有整理好的文字材料，才谈得上做成卡片。"},
            {"q": "Loomy 和本站的 AI 生成卡片功能冲突吗？",
             "a": "不冲突。Loomy 负责把零散的会议、想法写成成文内容；"
                  "本站负责把成文内容切成能背的卡片。一前一后，正好接上。"},
            {"q": "我该怎么判断要不要用它？",
             "a": "如果你每天都在写东西、开会，值得试；如果你只是偶尔要处理一段文字，"
                  "通用 AI 对话已经够了，没必要多装一个。"},
        ],
    },
    {
        "slug": "lovart",
        "name": "Lovart",
        "tag": "AI 海报设计",
        "theme": ("#A21CAF", "#701A75", "#FDF0FB"),
        "headline": "一句话生成海报、菜单、封面",
        "lede": "Lovart 是 AI 海报设计工具。你用一句话描述要什么，它直接出成品图——"
                "海报、菜单、封面这类常用物料，不用从空白画布开始拖元素。",
        "cta": "免费体验 Lovart",
        "feats": [
            {"ic": "言", "t": "文生图即成品", "d": "输入一句话就出成稿，"
                                                  "不是给你一个要自己改半天的半成品。"},
            {"ic": "稿", "t": "覆盖常见物料", "d": "海报、菜单、封面这些高频物料是它的主战场，"
                                                  "不是只做一种风格的插画。"},
            {"ic": "快", "t": "替代空白画布", "d": "省掉找模板、摆元素、调间距的过程，"
                                                  "先出一版能看的，再改细节。"},
        ],
        "quotes": [
            {"t": "设计工具的门槛从来不是功能多，而是从零开始那一步太难。"
                  "「一句话出稿」解决的正是这个——先有能看的东西，才谈得上修改。",
             "by": "编辑推荐", "role": "设计门槛"},
            {"t": "对不懂设计的人，AI 出稿的价值不是「更专业」，而是「不用懂也能有个不丢人的封面」。"
                  "这个定位比「取代设计师」实在得多。",
             "by": "编辑推荐", "role": "实用视角"},
        ],
        "fit": [("适合", "要做海报/菜单/封面"), ("适合", "没学过设计"),
                ("适合", "需要快速出稿"), ("适合", "个人品牌/小店")],
        "not_for": "如果你本来就会设计、有自己的模板和素材库，它的意义不大——"
                   "AI 出稿的价值在「让不会设计的人也能出图」，不在「比设计师更强」。",
        "work_with": "做完卡片要对外分享时（讲座海报、课件封面、社群宣传图），"
                     "这类工具正好接在后面。",
        "faq": [
            {"q": "它是给专业设计师用的吗？",
             "a": "不是。专业设计师有自己的工具链；这类工具的价值在于让没学过设计的人"
                  "也能出一版能用的物料。如果你本来就会设计，它未必是你的首选。"},
            {"q": "为什么我的博客上会推荐设计工具？",
             "a": "因为做卡片的人常常也要做分享——讲座海报、课件封面、社群宣传图。"
                  "这是同一个工作流的上下游。"},
            {"q": "生成的图能商用吗？",
             "a": "版权与商用规则以 Lovart 官方说明为准，本站不替它做承诺，"
                  "用之前请到官网确认当前条款。"},
        ],
    },
    {
        "slug": "cappt",
        "name": "咔片 PPT",
        "tag": "AI 生成 PPT",
        "theme": ("#EA580C", "#9A3412", "#FFF2E9"),
        "headline": "一句话生成一份成稿 PPT",
        "lede": "咔片做的是 AI 生成 PPT：给它一句话或一份大纲，它产出一份排好版的成稿，"
                "而不是只给内容让你自己去对齐、挑版式。",
        "cta": "免费体验咔片",
        "feats": [
            {"ic": "稿", "t": "出稿而非出题", "d": "输出的是排好版的整份 PPT，"
                                                "不是一堆要点让你自己往模板里塞。"},
            {"ic": "纲", "t": "大纲可控制", "d": "从一句话或一份大纲出发，"
                                                "结构由你定，排版交给它。"},
            {"ic": "改", "t": "改比做快", "d": "先有一版能用的底子，再花时间改重点页，"
                                                "比从空白页开始省太多。"},
        ],
        "quotes": [
            {"t": "做 PPT 最耗时的从来不是写内容，是排版对齐。"
                  "AI 的价值在这儿最大——把最烦的那部分自动化掉。",
             "by": "编辑推荐", "role": "效率视角"},
            {"t": "和卡片一样，PPT 也是「把脑子里的结构落到页面上」。"
                  "先有结构再谈美观，这类工具的正确用法是拿它出底稿。",
             "by": "编辑推荐", "role": "使用方式"},
        ],
        "fit": [("适合", "要交课件/汇报"), ("适合", "讨厌排版对齐"),
                ("适合", "赶时间出初稿"), ("适合", "结构已经想清楚")],
        "not_for": "如果你要的是高度定制的品牌视觉、复杂图表或者演讲级排版，"
                   "它给的底稿还不够，那种情况下请设计师或者自己排更省事。",
        "work_with": "做好的卡片要拿去讲课、分享时，用它把知识点铺成一份 PPT，"
                     "比手工排版快得多。",
        "faq": [
            {"q": "它和 PowerPoint 是替代关系吗？",
             "a": "不是。它是「出稿」环节的工具，产出的东西还要进 PowerPoint/Keynote 改。"
                  "把它当成一个会排版的助手，而不是完整的办公套件。"},
            {"q": "怎么用效果最好？",
             "a": "先把大纲想清楚再喂给它。结构清楚，出的稿就清楚；"
                  "指望它替你想结构，结果通常是要大改。"},
            {"q": "这几个工具之间有关系吗？",
             "a": "没有。它们是不同的产品，只是对做内容的人都有用，"
                  "所以并排放在推荐位上。"},
        ],
    },
    {
        "slug": "prolxy",
        "name": "量芯云",
        "tag": "云服务器",
        "theme": ("#0F766E", "#134E4A", "#ECFDF5"),
        "headline": "把服务部署在香港的 CN2 云主机上",
        "lede": "量芯云是云服务器提供商。本站（Anki 小工坊）的生产服务器就跑在它上面——"
                "CN2 直连香港，亚太访问延迟低，带 DDoS 高防，适合个人开发者与小团队。",
        "cta": "查看方案",
        "feats": [
            {"ic": "网", "t": "CN2 直连香港", "d": "走 CN2 线路而不是普通国际出口，"
                                                "亚太地区访问延迟低，国内访问也更稳。"},
            {"ic": "盾", "t": "DDoS 高防", "d": "300G+ 防护，带 CC / Web 攻击防护，"
                                                "个人站与小服务被恶意扫端口、刷流量时不至于直接挂掉。"},
            {"ic": "盘", "t": "全系 SSD + 弹性扩容", "d": "SSD 存储、24 小时监控，"
                                                  "业务长起来可以按需扩配置，不必一开始就买大机器。"},
        ],
        "quotes": [
            {"t": "「本站生产服务器就跑在它上面」比任何形容词都有说服力——"
                  "我们把每天的线上业务放在上面，出问题第一个受影响的是我们自己。",
             "by": "编辑推荐", "role": "本站实测"},
            {"t": "个人开发者选服务器最怕两件事：延迟高、被攻击就挂。"
                  "CN2 直连和 DDoS 高防正好对着这两条。",
             "by": "编辑推荐", "role": "选型视角"},
        ],
        "fit": [("适合", "个人开发者/小团队"), ("适合", "服务要面向国内用户"),
                ("适合", "想要带 DDoS 防护"), ("适合", "需要弹性扩配")],
        "not_for": "如果你只是想搭个静态页或者本地跑跑，免费的 GitHub Pages / Cloudflare Pages "
                   "就足够了，没必要上云主机。云主机的价值在于「要跑有状态的服务、"
                   "要稳定在线」的场景。",
        "work_with": "本站的 Anki 小工坊就部署在量芯云的云主机上——你在这儿做的卡片、"
                     "生成的卡包，服务端跑的就是这台机器。",
        "faq": [
            {"q": "为什么推荐位里会有一个云服务器？",
             "a": "因为本站就跑在它上面。做在线工具的人迟早要面对「服务部署在哪儿」这个问题，"
                  "而我们把每天的线上业务放在量芯云上，这比空口推荐更有依据。"},
            {"q": "它的服务器适合跑 Anki 相关的服务吗？",
             "a": "本站就是这么用的。但具体选哪个配置要看你的业务规模，"
                  "本站不替它做配置建议，请到官网按自己的需求选。"},
            {"q": "这几个工具之间有关系吗？",
             "a": "没有。它们是不同的产品，只是对做内容的人都有用，"
                  "所以并排放在推荐位上。"},
        ],
    },
]

TOOL_BY_SLUG = {t["slug"]: t for t in TOOLS}


# --------------------------------------------------------------------------
# 与 app/promos.PROMOS 的一致性校验
# --------------------------------------------------------------------------
# 🔴 为什么必须校验：两处各存一份「工具名」，改一边不改另一边就会静默断链。
#    2026-10-14 实测踩过：promos.py 把卡片名写成「咔片 PPT」「量芯云」，
#    而本模块写的是「咔片」，且没有量芯云。promo_path_for 按名字精确匹配失败，
#    掉进兜底分支返回 /promo（总目录）而不是专属落地页 ——
#    页面照常 200，链接照样能点，只是把用户送错了地方。这种 bug 单元测试和
#    浏览器都发现不了，只有把两份数据对起来看才看得见。
#
#    解法：promos.PROMOS 每条带 slug（稳定锚点，不随改名变），
#    下面在导入期断言 slug 一一对应，名字对不上立刻 ImportError 暴露出来，
#    而不是等上线后发现流量掉进总目录。
def _assert_promo_sync() -> None:
    promo_slugs = {p.get("slug") for p in PROMOS if p.get("slug")}
    tool_slugs = {t["slug"] for t in TOOLS}
    missing = promo_slugs - tool_slugs
    extra = tool_slugs - promo_slugs
    if missing or extra:
        raise ImportError(
            "promo_pages.TOOLS 与 promos.PROMOS 不同步："
            f"promos 有但落地页缺={sorted(missing)}；落地页有但 promos 缺={sorted(extra)}。"
            "补全后才能保证推广卡片链接到正确的落地页。"
        )


_assert_promo_sync()


def _promo_by_slug(slug: str):
    for p in PROMOS:
        if p.get("slug") == slug:
            return p
    return None


def promo_url_for(slug: str) -> str:
    """按 slug 取联盟链接 —— 唯一来源是 app/promos.PROMOS。

    不在这里另存一份链接：改推广链接时只改 promos.py 一处，
    落地页、首页、博客三处自动同步，不会出现「首页是新链接、落地页还是旧的」。
    """
    p = _promo_by_slug(slug)
    return p["url"] if p else "#"


def promo_path_for(slug: str) -> str:
    """按 slug 取站内落地页路径（/promo/{slug}）。

    首页与博客的推广卡片指向这里，而不是直跳联盟页：读者先看到「适合谁、
    什么情况下不必用」再决定，转化比直跳联盟更实在；同时落地页获得内链，利于收录。
    卡片上的 CTA 按钮仍直连联盟，想直接下载的人不必多点一次。
    """
    return f"/promo/{slug}" if slug in TOOL_BY_SLUG else "/promo"


# --------------------------------------------------------------------------
# HTML 组件
# --------------------------------------------------------------------------
def _hero_html(t: Dict, url: str) -> str:
    return (
        '<div class="pf-hero">'
        f'<div class="pf-eyebrow">{_esc(t["tag"])}</div>'
        f'<h1>{_esc(t["headline"])}</h1>'
        f'<p>{_esc(t["lede"])}</p>'
        # 🔴 联盟链接：与站内其它推广位同一套标记，不把权重漏给联盟页
        f'<a class="pf-cta" href="{_esc(url)}" target="_blank" '
        f'rel="noopener nofollow sponsored">{_esc(t["cta"])}</a>'
        '<div class="pf-note">推荐链接 · 打开后前往官方页面</div>'
        "</div>"
    )


def _feats_html(t: Dict) -> str:
    cards = "".join(
        '<div class="pf-feat">'
        f'<div class="pf-ic">{_esc(f["ic"])}</div>'
        f'<h3>{_esc(f["t"])}</h3>'
        f'<p>{_esc(f["d"])}</p>'
        "</div>"
        for f in t["feats"]
    )
    return f'<div class="pf-feats">{cards}</div>'


def _quotes_html(t: Dict) -> str:
    """编辑推荐卡墙。

    版式沿用「口碑墙」，但署名一律是编辑视角，不伪装成终端用户证言。
    将来有真实反馈，往 t["quotes"] 里加，把 by 换成真实昵称即可。
    """
    cards = "".join(
        '<div class="pf-q">'
        f'<p>{_esc(q["t"])}</p>'
        '<div class="pf-by">'
        f'<div class="pf-av">荐</div>'
        f'<div class="pf-who"><b>{_esc(q["by"])}</b><span>{_esc(q["role"])}</span></div>'
        "</div></div>"
        for q in t["quotes"]
    )
    return f'<div class="pf-quotes">{cards}</div>'


def _fit_html(t: Dict) -> str:
    return '<div class="pf-fit">' + "".join(
        f"<span><b>{_esc(k)}</b> {_esc(v)}</span>" for k, v in t["fit"]
    ) + "</div>"


def _foot_html(t: Dict, url: str) -> str:
    return (
        '<div class="pf-foot">'
        "<div>"
        f"<h3>去 {_esc(t['name'])} 官方页面看看</h3>"
        "<p>点击后前往官方页面，下载与收费以官方说明为准。</p>"
        "</div>"
        f'<a class="pf-cta2" href="{_esc(url)}" target="_blank" '
        f'rel="noopener nofollow sponsored">{_esc(t["cta"])}</a>'
        "</div>"
    )


def _rel_html() -> str:
    return (
        '<div class="pf-rel">相关：'
        f'<a href="/compare">Anki 与其它工具怎么选</a> · '
        f'<a href="{MAIN_TOOL}">用 Anki 小工坊做卡片</a>'
        "</div>"
    )


def build_extra_html(t: Dict, url: str) -> str:
    """hero + 亮点 + 编辑推荐 + 适用人群 + 转化条 + 内链。"""
    return "\n".join([
        _hero_html(t, url),
        _feats_html(t),
        _quotes_html(t),
        _fit_html(t),
        _foot_html(t, url),
        _rel_html(),
    ])
