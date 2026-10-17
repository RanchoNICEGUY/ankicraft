#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一个「AnkiWeb 上传包」打出来：所有要上传的文件 + 可直接粘贴的文案 + 一份操作说明。

为什么打包而不是让你自己一个个找
--------------------------------
要上传的东西散在三个地方（仓库的 decks/、插件的 dist/、项目 docs/），
加上要给每个牌组填标题/描述/标签。散着放必然出现「传了牌组忘了描述」或
「用了上一个版本的文件」。打成一个包，顺序和文案都是现成的。

🔴 文案的唯一来源在本脚本里（DESCRIPTIONS）。AnkiWeb 后台表单是纯手工填的，
   所以文案必须能直接复制——放在 .txt 里比放在 Markdown 文档里更顺手。
   docs/AnkiWeb提交包-*.md 是「为什么这么传」的说明，两边内容一致。

用法
    .venv/bin/python scripts/build_upload_bundle.py
输出
    dist/ankiweb-上传包-<日期>/        可直接用的目录
    dist/ankiweb-上传包-<日期>.zip     同内容的压缩包
"""
from __future__ import annotations

import os
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
REPO = Path.home() / "WorkBuddy" / "anki-card-templates"
DOCS = PROJECT / "docs"
DIST = PROJECT / "dist"
DATE = "2026-10-13"

# --------------------------------------------------------------------------
# 建议先上传的 4 个：3 套辨识度最高的模板 + 1 个英文内容牌组
# （内容牌组面向全球用户，英文，且与站内 /flashcards 页面对应，值得先上）
# --------------------------------------------------------------------------
PRIORITY = ["med_foldout", "interactive_choice", "cornell_divided"]
CONTENT_DECK = "spaced-repetition-flashcards"

# 描述文案：标题 / 描述正文 / 标签。逐条对应 AnkiWeb 表单的字段。
DESCRIPTIONS = {
    "med_foldout": {
        "title": "医考折叠模板 · 答案分层折叠的记忆卡（含示例）",
        "tags": "template, medical, 医学, 模板, anki-template, foldout",
        "body": """\
一套「答案分层折叠」的 Anki 卡片模板，配 6 张医学示例卡。

为什么需要它：医学知识是分层级的——先记住大类，再记细节。普通模板一次把全部答案铺开，
你会在一眼看到结论之后失去回忆的过程；这套模板把答案拆成可逐层展开的区块，
复习时先回想「有哪几类」，再展开核对具体内容。

包含内容
· 1 个笔记类型（模板 + 样式），字段：Front / Back
· 6 张示例卡（心输出量、休克分期、急性左心衰、高钾心电图、消化性溃疡并发症、DKA 处理）
· 样式已内联，不需要任何插件，手机上显示一致

用法
下载后双击导入。想换成自己的内容，把卡片内容替换掉即可，模板不用改。

预览图（真实卡片渲染，非示意图）
https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/med_foldout.png

授权与来源
模板设计：LC Learning · Anki 小工坊（CC BY 4.0）
更多模板与其他 10 套：https://www.lanche.website/templates
源码与可导入包：https://github.com/langcher752-droid/anki-card-templates""",
    },
    "interactive_choice": {
        "title": "互动选择题模板 · 在 Anki 里直接作答并判分（含示例）",
        "tags": "template, multiple choice, 选择题, 互动, anki-template",
        "body": """\
一套可以在卡片里直接点选作答并即时判分的 Anki 模板，配 6 张示例卡。

Anki 原生只有问答卡和填空卡，选择题要靠装插件才能做。这套模板把运行时直接内联进卡片，
所以：不需要装任何插件、导入即可用、手机端同样能点选。

包含内容
· 1 个笔记类型，字段：Front / Options / Back（Options 里每行一个选项，正确项行首加 *）
· 6 张示例卡（间隔重复、评分按钮、牌组与标签、记忆原则等）
· 点选后立刻判分并高亮正确项，背面可写解析

用法
下载后双击导入。"Options" 字段每行一个选项，正确的那一行在行首加一个星号 *。

预览图（真实卡片渲染，非示意图）
https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/interactive_choice.png

授权与来源
模板设计：LC Learning · Anki 小工坊（CC BY 4.0）
更多模板与其他 10 套：https://www.lanche.website/templates
源码与可导入包：https://github.com/langcher752-droid/anki-card-templates""",
    },
    "cornell_divided": {
        "title": "康奈尔双栏模板 · 左线索右笔记的 Anki 卡片（含示例）",
        "tags": "template, cornell, 康奈尔, 笔记法, anki-template",
        "body": """\
把康奈尔笔记法搬进 Anki 的卡片模板，配 6 张示例卡。

左栏放线索（问题 / 关键词），右栏放笔记与结论。复习时先看左栏自己回想，
再读右栏核对——和纸质康奈尔笔记的动作一致，但自动按间隔重复排期。

包含内容
· 1 个笔记类型，字段：Front / Back
· 6 张示例卡（最小信息原则、复习量为什么会失控、为什么不建议重读等）
· 样式已内联，不需要任何插件

用法
下载后双击导入。左栏写线索，右栏写笔记；用换行与箭头表示推导过程。

预览图（真实卡片渲染，非示意图）
https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/cornell_divided.png

授权与来源
模板设计：LC Learning · Anki 小工坊（CC BY 4.0）
更多模板与其他 10 套：https://www.lanche.website/templates
源码与可导入包：https://github.com/langcher752-droid/anki-card-templates""",
    },
    CONTENT_DECK: {
        "title": "Spaced Repetition Flashcards — 12 cards that explain how Anki works",
        "tags": "flashcards, spaced repetition, study skills, active recall, english",
        "body": """\
Twelve flashcards on how spaced repetition actually works: when to review, why active
recall beats re-reading, what makes a card too large, and when flashcards are the wrong tool.

These are the cards we use to explain the method to someone who has never opened Anki.
Every answer is a checkable statement — no predictions, no opinions.

Includes
· 12 cards, one note type (template + styling)
· Styles inlined: no add-on required, identical rendering on desktop and mobile

How to use
Import the file, then replace each answer with one you wrote yourself — that is the
exercise that actually sticks.

Preview (rendered by Anki itself, not a mockup)
https://www.lanche.website/flashcards

License & source
Cards by LC Learning · Anki 小工坊 (CC BY 4.0), attribution required.
Web version: https://www.lanche.website/flashcards
Source: https://github.com/langcher752-droid/anki-card-templates""",
    },
}

ADDON_DESC = """\
Anki 小工坊 · 模板一键安装

三个功能：
① **生成面板**：在 Anki 主窗口右侧粘贴材料直接制卡，不用打开网站。
   界面是插件自带的本地页面，断网也能正常显示；只有登录与生成需要联网。
② 一次把 11 套卡片模板装进你的集合，省掉「新建笔记类型 → 逐个加字段 → 粘贴正反面模板 →
   粘贴 CSS」这一串手工步骤。
③ 在网站生成完卡片后点「发送到 Anki」，卡片**直接进你的集合**，不用下载 .apkg 再导入。

用法
工具 → Anki 小工坊 → 生成面板（在这里制卡）       主窗口右侧的侧栏，最常用
工具 → Anki 小工坊 → 安装卡片模板…              勾选要装的模板
工具 → Anki 小工坊 → 启动 / 停止接收服务          站上「发送到 Anki」的开关
工具 → Anki 小工坊 → 显示配对码…                站上第一次发送时要填的 6 位数字
工具 → Anki 小工坊 → 接收服务状态…              已导入 / 失败 / 拒绝的次数
工具 → Anki 小工坊 → 打开模板展厅               到浏览器里看每套模板的真实效果

包含的模板
现代简约 / 学术雅致 / 荧光高亮 / 极简代码 / 医考折叠 / 康奈尔双栏 / 纸质荧光
互动·选择题 / 互动·填空题 / 互动·排序题 / 互动·配对题

行为约定
· 只新增，不覆盖：已存在同名笔记类型时直接跳过，绝不改动你已有的笔记类型
· 模板安装功能完全不联网、不需要账号、不上报任何数据
· 生成面板需要主站账号（在面板里登录一次，凭证有效期 30 天）。密码只用于换取凭证，
  **不会保存在插件里**；生成在主站上跑，消耗你账号的算力。
· 接收服务会在本机开一个端口（从 8765 起，被占就往上让）。它只绑 127.0.0.1，
  插件自己不会向外发任何请求，数据流只有「你的浏览器 → 本机端口」一个方向；
  三道校验缺一不可：Host 必须本机（挡 DNS rebinding）、Origin 必须本站、配对码必须匹配。
  不想开这个端口可以在菜单里随时关掉。
· 装完就是普通笔记类型，卸载插件后模板照常存在，可自由修改

兼容性
按 Anki 26.9.2 的 API 编写，并在该版本的临时收藏夹里通过四套测试
（与主站通信 28 项、模板安装 95 项、发送桥 19 项、Qt 胶水层 32 项）。

授权
模板设计由 LC Learning · Anki 小工坊创作（CC BY 4.0），转载需署名并链接回
https://www.lanche.website
"""


def _ensure(p: Path) -> Path:
    """沙箱的写入代理在目录已存在时抛 PermissionError(EEXIST)，
    所以不能用 mkdir(exist_ok=True)，必须先判存在。"""
    if not p.exists():
        p.mkdir(parents=True)
    return p


def build() -> Path:
    bundle = DIST / f"ankiweb-上传包-{DATE}"
    if bundle.exists():
        shutil.rmtree(bundle)
    _ensure(DIST)

    pri = _ensure(bundle / "01-建议先提这4个")
    rest = _ensure(bundle / "02-其余模板-有下载量后再提")
    addon = _ensure(bundle / "03-插件")
    prev = _ensure(bundle / "04-预览图")
    text = _ensure(bundle / "05-描述文案-可直接粘贴")
    art = _ensure(bundle / "06-文章")

    deck_src = REPO / "decks"
    missing = []

    # 1) 牌组
    for name in PRIORITY + [CONTENT_DECK]:
        src = deck_src / f"{name}.apkg"
        if src.exists():
            shutil.copy2(src, pri / src.name)
        else:
            missing.append(src.name)
    for src in sorted(deck_src.glob("*.apkg")):
        if src.stem in PRIORITY or src.stem == CONTENT_DECK:
            continue
        shutil.copy2(src, rest / src.name)

    # 2) 插件
    addon_zips = sorted((REPO / "dist").glob("anki-studio-templates-*.zip"))
    if addon_zips:
        shutil.copy2(addon_zips[-1], addon / addon_zips[-1].name)
    else:
        missing.append("dist/anki-studio-templates-*.zip（插件包未生成）")

    # 3) 预览图
    for png in sorted((REPO / "previews").glob("*.png")):
        shutil.copy2(png, prev / png.name)

    # 4) 描述文案
    for slug, d in DESCRIPTIONS.items():
        (text / f"{slug}.txt").write_text(
            f"【标题】\n{d['title']}\n\n【描述】\n{d['body']}\n\n【标签】\n{d['tags']}\n",
            encoding="utf-8")
    (text / "插件描述.txt").write_text(ADDON_DESC, encoding="utf-8")

    # 5) 文章
    for md in DOCS.glob("实操文章-*.md"):
        shutil.copy2(md, art / md.name)

    # 6) 总说明
    addon_zip_name = addon_zips[-1].name if addon_zips else "（插件包未生成）"
    (bundle / "00-先看这个.md").write_text(INDEX.format(
        n_pri=len(PRIORITY) + 1,
        n_rest=len(list(rest.glob("*.apkg"))),
        addon_zip=addon_zip_name,
        missing="\n".join(f"- ⚠️ 缺少：{m}" for m in missing) or "- 无（全部齐备）",
    ), encoding="utf-8")

    # 7) 压缩包
    zip_path = DIST / f"ankiweb-上传包-{DATE}.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(bundle.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(bundle.parent))
    return bundle, zip_path, missing


INDEX = """\
# AnkiWeb 上传包 · 使用说明

这个包里是**需要你手动上传的**全部文件，加上可以直接复制粘贴的文案。
上传动作我做不了——AnkiWeb 要你本人账号登录，也没有开放提交 API。

## 目录

| 目录 | 内容 |
|---|---|
| `01-建议先提这4个/` | {n_pri} 个牌组。**先只提这些**，理由见下 |
| `02-其余模板-有下载量后再提/` | {n_rest} 个牌组。**不要一次全上** |
| `03-插件/` | 插件包，上传后要回填编号（见下） |
| `04-预览图/` | 11 张真实卡片预览图，供贴图或核对用 |
| `05-描述文案-可直接粘贴/` | 每个牌组的标题 / 描述 / 标签，逐项对应 AnkiWeb 表单 |
| `06-文章/` | 实操文章（内有 3 处【待你填】需补真实数字） |

## 上传步骤

### 一、共享牌组（4 个）

1. 登录 <https://ankiweb.net/account/login>
2. 打开 <https://ankiweb.net/shared/upload>
3. 逐个上传 `01-建议先提这4个/` 里的 `.apkg`，**每个都要打开
   `05-描述文案-可直接粘贴/` 里同名的 .txt 抄标题、描述、标签**
4. 上传后自己点一遍牌组页，确认卡片显示正常

**为什么只提 4 个**：AnkiWeb 按下载量与评分排序，一次铺十几个同源牌组会被当低质刷量。
等这几个有了下载量，再从 `02-` 里逐步补。

### 二、插件

1. 同一个站点，进入 <https://ankiweb.net/shared/addons>
2. 上传 `03-插件/{addon_zip}`
   （压缩包根目录就是 `__init__.py` 和 `manifest.json`，这是 AnkiWeb 要求的布局）
3. **编号已回填，不需要再做别的**。清单里的 `package` 现在是 `905039649`，
   与 AnkiWeb 分配的编号一致；版本号是 `1.1.0`。

   **这一版新增了「发送到 Anki」**：在网站生成完卡片后点一下，卡片直接进你的集合，
   不用下载 `.apkg` 再导入。所以**值得传这一版**——已装旧版的用户会收到更新。

   > 记两个为什么：
   > · `package` 是 Anki 安装插件时读取的字段，安装后作为插件身份写入元数据。
   >   如果它和 AnkiWeb 的编号不一致，插件会被装成另一个编号，更新检查就会去查
   >   一个不存在的编号——用户永远收不到更新。
   > · 版本号每次都要往上走（1.0.0 → 1.0.1 → 1.1.0）：同号重传不会触发更新，
   >   已经装过的人就永远停在旧版。
4. 描述用 `05-描述文案-可直接粘贴/插件描述.txt`（已含新功能的说明）

**可选改进**：AnkiWeb 当前的列表标题显示为 `anki studio templates`。
列表标题会出现在搜索结果里，改成能被人搜到的写法更好，例如
`Anki 卡片模板一键安装 / Anki Card Templates Installer`。
（这只是我从公开页面看到的显示，没有验证它在后台是否可改。）

## 两件没做完 / 要你决定的事

### 1. 模板授权口径（需要你拍板）

项目内部口径不一致：

- `app/templates_repo.py` 的元数据里，`code_craft` / `cornell_divided` / `marker_highlight`
  标的是 **MIT**，`med_foldout` 标的是 **CC-BY-4.0**；
- 但**每张导出卡片的页脚**印的是 `Design: CC-BY-4.0 | LC Learning`。

仓库目前按 **CC-BY-4.0** 发布（与页脚一致，而且强制署名——正是外链需要的）。
如果你要改成 MIT，改仓库的 `LICENSE` 与 `NOTICE.md` 即可，我也可以顺手做。

### 2. 文章里的 3 处【待你填】

`06-文章/` 里的文章我留了 3 处空：材料规模、抽查发现的问题数、一周后的观察。
**这三处我不知道真实数字，所以留空而不是编。** 尤其是「一周后的观察」——那段由你写才可信。

## 核验记录

- 文件完整性：
{missing}
- 插件包已在 Anki 26.9.2 的临时收藏夹里跑通 **95 项断言**（字段 / 模板 / CSS /
  cloze 类型 / 幂等 / 真实建卡），**没有碰你的真实收藏夹**。
- 预览图由 **Anki 自己的渲染器**产出（非示意图），已逐张目视核对。
- 生成脚本：`scripts/build_upload_bundle.py`（文案唯一来源在脚本里）
"""


def main() -> int:
    if not (REPO / "decks").is_dir():
        print(f"找不到仓库：{REPO}")
        return 1
    bundle, zip_path, missing = build()
    print(f"目录：{bundle}")
    for d in sorted(bundle.iterdir()):
        if d.is_dir():
            files = sorted(d.iterdir())
            print(f"  {d.name}/  （{len(files)} 个文件）")
        else:
            print(f"  {d.name}")
    print(f"\n压缩包：{zip_path}  ({zip_path.stat().st_size // 1024} KB)")
    if missing:
        print("\n⚠️ 缺少以下文件：")
        for m in missing:
            print("   ·", m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
