# 把一段文字变成能背的 Anki 卡片：Anki 小工坊上手教程

> 本文是 **Anki 小工坊**（LC Learning）的介绍与使用教程，含完整操作截图、导出的卡片样式、
> GitHub 开源仓库与 Anki 插件安装方式。全程不需要装任何插件，也不需要会写模板代码。
>
> 网站：<https://www.lanche.website/AI-Anki>

---

## 一、它解决什么问题

Anki 好用，但制卡劝退。手工做卡的速率大约是 **一小时 60–80 张**，而一章教材的考点通常在
200–400 个之间——也就是说，一章要花掉 4–6 小时纯复制粘贴。绝大多数人做到一半就停了。

更麻烦的还不是速度，是**排版**。Anki 原生只有问答卡和填空卡，想要选择题、连线题、
康奈尔双栏、医考折叠，就得自己改模板：新建笔记类型 → 加字段 → 粘贴正反面 HTML → 粘贴 CSS。
这一步劝退了更多人。

**Anki 小工坊做的就是这两件事**：把材料自动拆成卡片，把排版自动做好，最后导出一个
能直接双击导入的 `.apkg` 文件。

![Anki 小工坊工具页](文章素材/01-工具页总览.png)

---

## 二、三分钟上手：五步走完整个流程

下面用一段真实的心肌梗死病理材料演示，你可以照着自己的材料复现。

### 第 1 步：打开工具页，粘贴材料

打开 <https://www.lanche.website/AI-Anki>，把你的材料粘进左边的输入框。

**材料最好是「成篇的」**——段落完整、有上下文、考点密集的讲义或教材章节。零散的书摘、
只有大纲的讲义、需要现场推导的数学证明，都不适合（拆出来的是没有价值的标题卡或背答案卡）。

![粘贴材料](文章素材/02-粘贴材料.png)

粘进去之后，输入框下方会实时告诉你：**这段材料预计能拆成多少张卡、消耗多少积分**。
先看一眼再决定要不要继续，不会点完才发现拆多了。

### 第 2 步：选卡片类型和排版模板

左边往下是「卡片类型」和「排版模板」：

| 卡片类型 | 适合什么材料 |
|---|---|
| 问答卡（Q&A） | 概念、机制、问答形式的考点 |
| 词汇卡（Vocab） | 单词、名词解释、术语 |
| 填空卡（Cloze） | 原文背诵、法条、定义填空 |
| 选择题 / 打字填空 / 排序 / 配对 | 想自测「认不认得」而不是「背没背」 |

排版模板选好之后，**卡片类型会自动筛掉不兼容的模板**（比如选了问答卡就看不到互动题型的模板），
避免选错导致导出后卡片是空的。

### 第 3 步：点击生成，等待 AI 拆解

点「一键生成卡片」。AI 会按**最小信息原则**把材料拆成一张张卡——不是简单按段落切，
而是保证每张卡只考一个点。这一步通常几十秒。

![AI 生成中](文章素材/03-生成中.png)

### 第 4 步：核对卡片（这一步别跳过）

生成完在右侧看到卡片列表，每张卡都标着 `QUESTION · 问题`，点一下翻转看答案。

![生成的卡片](文章素材/04-生成的卡片.png)

> **建议把省下来的时间全部花在这里：核对。** AI 拆解偶尔会漏、会多、会拆得过细。
> 单张卡可以直接重新生成，也可以手动改。核对完的卡包质量远高于直接导出的。

### 第 5 步：导出 .apkg

点「导出」，会按 **Anki 官方打包规范**生成 `.apkg` 文件：

![导出 .apkg 卡包](文章素材/05-导出卡包.png)

导出框里有三件事值得看一眼：

1. **1 秒双击导入** —— 下载后双击 `.apkg` 文件，Anki 自动弹「导入成功」，排版即刻生效
2. **手机/平板同步** —— 导入后在 Anki 里点同步，手机端（AnkiDroid / AnkiMobile）就能看到同样的排版
3. **模板版权合规** —— 模板授权清楚，不需要你去追查能不能用

导出还有两种玩法：直接「发送到 Anki」（不用下载文件），或者下载 `.apkg` 自己存档。

### 第 6 步：导入 Anki

电脑上双击 `.apkg` 文件即可。想换成自己的内容，把卡片内容替换掉就行，模板不用动。

---

## 三、导出的卡片长什么样

这是**用 Anki 自己的渲染器跑出来的真实卡片**（不是示意图），每张图并列展示正面与背面：

| 模板 | 效果图 | 适合 |
|---|---|---|
| 现代简约 | [modern_qa.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/modern_qa.png) | 学术与通用 |
| 学术雅致 | [elegant_vocab.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/elegant_vocab.png) | 词汇卡、考研/GRE |
| 荧光高亮 | [cloze_highlight.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/cloze_highlight.png) | 填空、法考/医学 |
| 极简代码 | [code_craft.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/code_craft.png) | CS、编程题 |
| 医考折叠 | [med_foldout.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/med_foldout.png) | 医学、答案分层折叠 |
| 康奈尔双栏 | [cornell_divided.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/cornell_divided.png) | 大题、左线索右笔记 |
| 纸质荧光 | [marker_highlight.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/marker_highlight.png) | 手账、划重点 |

在线看全部 15 套：<https://www.lanche.website/templates>

![模板展厅](文章素材/06-模板展厅.png)

### 四种互动题型：Anki 原生做不到的部分

这四套模板把交互脚本直接内联进卡片，**不需要装任何插件**，导入后手机上同样能点选：

| 题型 | 效果图 | 交互方式 |
|---|---|---|
| 选择题 | [interactive_choice.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/interactive_choice.png) | 点选作答，即时判分并高亮正确项 |
| 填空题 | [interactive_typein.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/interactive_typein.png) | 打字作答，自动判对错 |
| 排序题 | [interactive_order.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/interactive_order.png) | 拖拽/点选排序 |
| 配对题 | [interactive_match.png](https://raw.githubusercontent.com/langcher752-droid/anki-card-templates/main/previews/interactive_match.png) | 左右两列连线配对 |

![卡片样式特写](文章素材/07-卡片样式特写.png)

---

## 四、不想做卡，只想装模板？——用 Anki 插件

如果你已经有一套自己的制卡流程，只是缺模板，可以直接装插件，省掉
「新建笔记类型 → 逐个加字段 → 粘贴正反面模板 → 粘贴 CSS」这一串手工步骤。

**插件地址：<https://ankiweb.net/shared/info/905039649>**

### 怎么装

1. 在 Anki 里点 **工具 → 插件 → 获取插件**
2. 填入插件编号 **`905039649`**，确定
3. 重启 Anki 生效

或者直接在上面的 AnkiWeb 页面点「下载」，系统会唤起 Anki 自动安装。

### 装完之后

```
工具 → Anki 小工坊 → 安装卡片模板…    勾选要装的模板
工具 → Anki 小工坊 → 打开模板展厅     到浏览器里看每套模板的真实效果
```

插件的行为约定值得说清楚：

- **只新增，不覆盖** —— 已存在同名笔记类型时直接跳过，绝不改动你已有的笔记类型
- **不联网、不需要账号、不上报任何数据** —— 安装过程完全本地
- **装完就是普通笔记类型** —— 卸载插件后模板照常存在，可自由修改

兼容性：按 Anki 26.9.2 的 API 编写，并在该版本的临时收藏夹里通过 **95 项断言**
（字段、模板、CSS、cloze 类型标记、幂等性、真实建卡）。

---

## 五、源码开源

卡片模板全部开源，MIT/CC BY 4.0 授权，可以直接拿去用、改、二次分发（署名即可）：

**GitHub：<https://github.com/langcher752-droid/anki-card-templates>**

仓库里有：

- 11 套模板的完整源码（HTML + CSS）
- `previews/` 目录：每套模板的真实渲染图（本文用的就是这些）
- `decks/` 目录：可直接导入的示例 `.apkg`
- `addon/` 目录：Anki 插件的源码

想直接看卡片效果不用 clone 仓库，模板展厅就有：<https://www.lanche.website/templates>

---

## 六、常见问题

**生成的卡片质量怎么样？需要自己改吗？**
AI 按最小信息原则拆解，大部分卡片可用，但**建议一定核对一遍**。偶尔会漏考点、
或把一个考点拆得过细。单张卡可以重新生成，也可以手动编辑。核对这一步省不得。

**导出的卡片手机上能正常显示吗？**
能。样式是内联进卡片的，不依赖插件、不请求外网，AnkiDroid 与 AnkiMobile 显示一致。
互动题型（选择/填空/排序/配对）在手机上同样可以点选作答。

**一定要用这个网站做卡吗？**
不一定。如果你已经有稳定的制卡流程，直接用上面的**插件装模板**就够了，
不用换工具。

**收费情况？**
新用户有免费试用额度，可以先跑通整个流程再决定。导出的 `.apkg` 导入 Anki 后永久可用，
不依赖本站账号。

---

## 七、链接汇总

| 内容 | 地址 |
|---|---|
| 在线工具 | <https://www.lanche.website/AI-Anki> |
| 模板展厅（15 套） | <https://www.lanche.website/templates> |
| 使用手册 | <https://www.lanche.website/guide> |
| GitHub 源码 | <https://github.com/langcher752-droid/anki-card-templates> |
| Anki 插件（编号 905039649） | <https://ankiweb.net/shared/info/905039649> |
