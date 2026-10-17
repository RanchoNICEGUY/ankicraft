"""站内推广位（联盟链接）的唯一数据源。

为什么要单独一个模块
--------------------
同一批推广位现在出现在**两个**地方：公益博客（`/blog`）和工具页
（`/AI-Anki`）。如果两边各写一份，改一个链接就得记得改两处，漏一处
就会出现「博客上是新链接、工具页还是旧的」这种极难发现的不一致。

设计约束
--------
1. **文案与链接都不硬编码死**：`PROMO_*_URL` 可用 `.env` 覆盖
   （已在 `scripts/deploy.py` 的 `ENV_KEYS` 里，会同步到服务器）。
2. **联盟链接必须带 `rel="noopener nofollow sponsored"`**。
   `sponsored` 是给搜索引擎看的：这是付费/返佣链接，不要把权重传出去。
3. **渲染器与数据分离**：各页面用自己的 class 前缀渲染，避免
   `.card` / `.cta` 这种通用类名与各页自己的样式表打架。
"""
from __future__ import annotations

import html as _html
import os

# --------------------------------------------------------------------------
# 推广位数据
# --------------------------------------------------------------------------
PROMOS: list[dict] = [
    {
        "slug": "loomy",                    # 站内落地页 /promo/loomy 的锚点（稳定，不随改名变）
        "name": "Loomy",
        "logo": "/promo-loomy.png",          # 讯飞 Loomy 官方吉祥物图标
        "tag": "AI 办公助手",
        "desc": "讯飞出品的桌面常驻 AI 写作与纪要助手，不用在文档和网页之间来回复制粘贴。",
        "benefits": [
            "起草、改写与润色在同一个输入框里完成",
            "实时语音转文字，把会议内容整理成结构化纪要",
            "兼容 Openclaw 技能生态，支持自定义扩展",
        ],
        "cta": "免费下载",
        "url": os.getenv("PROMO_LOOMY_URL", "https://loomy.cgref.cn/s/1oe7g2me23"),
    },
    {
        "slug": "lovart",
        "name": "Lovart",
        "logo": "/promo-lovart.png",          # Lovart 官方 logo
        "tag": "AI 海报设计",
        "desc": "AI 海报与视觉设计工具，用一句话描述需求即可直接生成成品图，省去空白画布排版。",
        "benefits": [
            "海报、菜单、封面与社媒配图一句话成稿",
            "覆盖常见高频宣传物料与版式设计",
            "适合没学过设计、需要快速出稿的个人与小团队",
        ],
        "cta": "免费体验",
        "url": os.getenv("PROMO_LOVART_URL", "https://lovart.cgref.cn/s/ogew6p4kp2"),
    },
    {
        "slug": "cappt",
        "name": "咔片 PPT",
        "logo": "/promo-cappt.png",           # 咔片官方图标
        "tag": "AI 生成 PPT",
        "desc": "输入一句话或一份大纲，自动产出一份排好版的成稿 PPT，基础功能免费。",
        "benefits": [
            "工作总结、教学课件与汇报材料快速出底稿",
            "结构由大纲控制，AI 自动完成排版与配色对齐",
            "支持在线逐页微调编辑与多格式导出",
        ],
        "cta": "免费体验",
        "url": os.getenv("PROMO_CAPPT_URL", "https://cappt.cgref.cn/s/qyk4928e87"),
    },
    {
        "slug": "prolxy",
        "name": "量芯云",
        "logo": "/promo-prolxy.png",          # 量芯云官方图标（本站实际在用）
        "tag": "云服务器",
        "desc": "本站生产服务器部署在量芯云上。CN2 直连香港，低延迟高稳定，适合个人与小团队。",
        "benefits": [
            "CN2 高速直连，亚太地区访问延迟低",
            "300G+ DDoS 高防，抵御常见 CC 与 Web 攻击",
            "全系 SSD 存储与 24 小时监控，支持按需弹性扩容",
        ],
        "cta": "查看方案",
        "url": os.getenv("PROMO_PROLXY_URL", "https://prolxy.com/?ic7afe6"),
    },
]

# 每张卡是否处于启用状态（保留位；将来要下线某一个只改这里为 False）
_ACTIVE = [True, True, True, True]


def active_promos() -> list[dict]:
    """当前启用的推广位列表。"""
    return [p for p, on in zip(PROMOS, _ACTIVE) if on]


def _esc(s) -> str:
    return _html.escape(str(s), quote=True)


# --------------------------------------------------------------------------
# 说明文案
# --------------------------------------------------------------------------
def promo_note(place: str = "blog") -> str:
    """推广位说明文案（保留 place 参数以兼容公益博客与工具页调用方）。"""
    _ = place
    return "开通会员可隐藏本页与博客的推广位。"


# --------------------------------------------------------------------------
# 渲染（工具页变体：独立 class 前缀，不碰 style.css 里的通用类名）
# --------------------------------------------------------------------------
def cards_html(cls: str = "promo") -> str:
    """生成推广卡片 HTML。cls 为 class 前缀，默认 promo-*。

    卡片结构：
      ┌─────────────────────────────────────────┐
      │ [logo] 产品名            [tag 标签]      │
      │ desc 一句话描述                          │
      │ • 好处 1                                 │
      │ • 好处 2                                 │
      │ • 好处 3                                 │
      │ [CTA 按钮 →]                             │
      └─────────────────────────────────────────┘
    """
    out = []
    for p in active_promos():
        logo_html = ""
        if p.get("logo"):
            logo_html = (
                f'<img class="{cls}-logo" src="{_esc(p["logo"])}" '
                f'alt="{_esc(p["name"])} logo" loading="lazy" width="40" height="40">'
            )
        benefits_html = ""
        if p.get("benefits"):
            items = "".join(
                f'<li class="{cls}-benefit-item">{_esc(b)}</li>'
                for b in p["benefits"]
            )
            benefits_html = f'<ul class="{cls}-benefits">{items}</ul>'
        out.append(
            f'<article class="{cls}-card">'
            f'<div class="{cls}-head">'
            f'{logo_html}'
            f'<div class="{cls}-head-text">'
            f'<h3 class="{cls}-name">{_esc(p["name"])}</h3>'
            f'<span class="{cls}-tag">{_esc(p["tag"])}</span>'
            f'</div>'
            f'</div>'
            f'<p class="{cls}-desc">{_esc(p["desc"])}</p>'
            f'{benefits_html}'
            # 🔴 联盟链接：nofollow + sponsored，不把权重漏出去
            f'<a class="{cls}-cta" href="{_esc(p["url"])}" target="_blank" '
            f'rel="noopener nofollow sponsored">{_esc(p["cta"])} →</a>'
            f'</article>'
        )
    return "".join(out)

