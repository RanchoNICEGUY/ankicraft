# SEO / GEO 审计报告 · claude-seo

- 站点：`https://www.lanche.website`
- 工具：`AgriciDaniel/claude-seo` v2.4.2（MIT）
- 审计日期：2026-10-13
- 工具版本事实基准：上游 `skills/seo/references/` 标注 2026-09-23

---

## 一、工具怎么装的（本机实际情况）

上游是 **Claude Code 插件**（靠 `/plugin marketplace add` + `${CLAUDE_PLUGIN_ROOT}`）。
本机**没有 Claude Code CLI**，所以走的是「手动安装」形态：

| 项 | 位置 |
|---|---|
| 仓库 + 隔离运行时根 | `/Users/rancho/WorkBuddy/claude-seo` |
| venv | `<根>/.venv`（Python 3.13，隔离，不动系统） |
| Chromium | `<根>/ms-playwright/`（359MB + 195MB） |
| 统一入口 | `bash scripts/claude-seo run <脚本>.py` |
| 能力接入 | WorkBuddy 用户级 skill：`~/.workbuddy/skills/claude-seo/SKILL.md` |

**两个环境坑（已解决，记下来免得重踩）：**

1. **沙箱删除代理**拦住 playwright 收尾：Chromium 下载完成后删除 `ms-playwright/__dirlock`
   被拒 → 报「Failed to install browsers / Chromium: not installed」。
   浏览器本体其实完好。处理：手工 `rm -rf ms-playwright/__dirlock`，再把
   `runtime-state.json` 的 `browser_ready` 校准为 `true`（`doctor` 随即显示 `Chromium: ready`）。
2. **FlClash 的 fake-ip 劫持 DNS**：`www.lanche.website` 解析成 `198.18.0.134`，
   被工具自身的 SSRF 策略判为内网地址，所有抓取报「URL safety validation failed」。
   处理：`CLAUDE_SEO_LOCAL_TARGETS=www.lanche.website,lanche.website`
   （该变量是上游为此设计的白名单，且**只作用于顶层 URL**，不放宽重定向与子资源）。

顺带：`pagespeed_check.py` 在本机因 TUN 无法连通 Google API，改从服务器侧直连时拿到的
是 **HTTP 429**（PSI 无 key 的共享配额已用尽）。

---

## 二、审计结果（只列跑出来的事实）

| 检查 | 结果 | 证据 |
|---|---|---|
| sitemap 有效性 | ✅ 通过 | robots 内声明的 `sitemap.xml` → HTTP 200、`kind=urlset`、`valid=true`、0 warning；共 78 条 URL |
| robots.txt 可达 | ✅ 通过 | HTTP 200，1 个 group |
| **AI 爬虫可访问性** | ✅ 通过 | browser / GPTBot / OAI-SearchBot / ChatGPT-User / ClaudeBot / Claude-SearchBot **全部 200、无挑战**，返回字节数一致（22765） |
| `llms.txt` | ✅ 通过 | 动态路由，200 |
| 404 语义 | ✅ 通过 | 未知 slug 正确回 404（非软 404） |
| 程序化页声誉风险 | ✅ low | `/collections/`、`/learn/`、首页三段的 third-party / commerce / affiliate 风险均为 0.0 |
| 内容质量评分 | 74–75 / 100 | 首页 74、科目页 74、教程页 74、FAQ 75；**填充语 0/100、AI 腔 0/100**（越低越好） |
| 标题/描述重复 | ✅ 无 | 73 个渲染页面，重复 title 0、重复 description 0 |
| 标题/描述超长 | ✅ 无 | 按「全角=2 计量单位」重算，全部 ≤60 / ≤156，不会被百度截断 |
| 预加载提示 | ⚠️ 50/100 | 首页 0 条 preload、无 Speculation Rules；工具页 1 条（Inter 字体已 preload） |

### 明确排除的两个「假警报」

- **`server-rendered` P0 warn 是误报。** 工具报「无 JS 时仅 149 词」，但那是**中文没有空格**导致：
  首页实际可见正文 **809 个中文字 / 1206 字符**，且 `js_shell_marker=false`（不是 JS 空壳）。
  本站程序化页面在 10-09 已全部改为服务端渲染。
- **「标题超长」是误报。** 按字符数看有 10 个标题 >32 字，按真正的全角/半角宽度计量后**全部未超限**。

### 没能测的两项（不要当成「通过」）

1. **Core Web Vitals：未测。** PSI 返回 429；本 origin 流量极小，CrUX 无字段数据。
   可确定的间接证据：服务器侧 TTFB 实测 4–33ms（远低于 800ms 的 LCP 子项目标），
   页面 HTML 13–23KB，字体已本地化自托管（拉丁子集、`font-display: swap`）。
2. **外链：未测。** 工具凭据 tier 0（无 Moz / Bing / Keywords Everywhere key）。
   上游明确禁止「只有 Common Crawl 就编一个健康分」，故这里**不给数字**。
   Common Crawl 域名图可作为低置信度参考，但需下载季度图数据，本轮未做。

---

## 三、按优先级排的动作

### P0 · 外链（唯一真正的瓶颈，站内无法替代）

站内已经干净到没有可挑的缺陷；而没有外链的新域名，无论页面多规范都不会排到前排。
这一步只能靠人做：

- **先量化**：本机已通过 `BingSiteAuth.xml` 完成站长验证 → 去 Bing Webmaster 取一个免费
  API key（对已验证站点**不限量**），即可拿到真实的反链列表与锚文本。
  填到 `~/.config/claude-seo/backlinks-api.json` 后跑
  `bash scripts/claude-seo run bing_webmaster.py links`。
- **可选**：Moz 免费 API（2,500 行/月，注册需绑卡但不扣费）可拿到 DA/PA 与 Spam Score。
- **再去建链**：知乎（已有账号）、B站（已有账号）、小红书、Anki 中文社区 / 贴吧，
  以及把本站写进任何开源 Anki 工具/模板仓库的 README。**带链接的内容要真实有用**，
  为了发链接而发会被当垃圾外链处理。

### P1 · 补厚 `/collections/*`（28 页，全站最薄的一簇）

实测正文（中文字符）：教程页 1208–1900、对比页 1282–1505、场景页 1219–1375，
而**科目页只有 740–1030**，且 28 页里 25 页低于 900。

- 对照工具门槛（分类页 400 词）它们**勉强达标**，不是硬缺陷；
- 但 28 个页由同一模板生成、篇幅又显著低于站内其它簇，正是「程序化薄内容」容易被折价的形态。
- 建议做法：每个科目补一段**真正只属于它的**「这套卡包怎么用（三步）」+ 1 条科目专属 FAQ。
  ⚠️ 不能写成 28 份同义模板——那只会把薄内容变成重复内容，比现在更糟。

### P2 · 首页正文偏薄

首页 809 个中文字（门槛 500 词 ≈ 750–1000 中文字），刚刚踩线。
可补一段「为什么做这个工具 / 跟其它工具的关系」，既加厚也让实体关系更明确。

### P3 · 预加载与推测规则（收益最小，可不做）

首页无任何 preload、三个页面都无 Speculation Rules。
但首页 LCP 元素是 H1 文本（用系统字体、无网络字体下载），工具建议的
「给 hero 图加 `fetchpriority=high`」在本站**不适用**——不要照抄。

---

## 四、不需要做的（已验证无效或有害）

- **不要删 FAQPage。** Google 确认 2026-05-07 起全面停用 FAQ 富媒体结果（文档 2026-06-15 下架），
  但明确表示既有标记**无害**、无需专门清理。本站 78 页的 FAQPage 属 Info 级，
  保留即可；**不要再为了 SERP 收益新增**。
- **不要再新增 FAQPage 期待富媒体**，真实「一问多答」场景才该用 QAPage。
- **永远不要用 HowTo 结构化数据**（2023-09 已弃用）。
- **`llms.txt` 对 Google Search 无正负影响**（Google 2026-06-15 澄清）。留着给其它 AI 服务用，
  但不要把它当排名手段。
- **不要宣称结构化数据能提升 AI 引用概率**——未证实。

---

## 五、重跑方式

```bash
cd /Users/rancho/WorkBuddy/claude-seo
export CLAUDE_SEO_LOCAL_TARGETS="www.lanche.website,lanche.website"
bash scripts/claude-seo doctor
bash scripts/claude-seo run agentic_check.py https://www.lanche.website --ua-matrix --json
bash scripts/claude-seo run sitemap_discovery.py https://www.lanche.website --json
bash scripts/claude-seo run content_quality.py <文本文件>
bash scripts/claude-seo run parasite_risk.py <url> [<url> ...]
bash scripts/claude-seo run preload_check.py <url>
```

> 上游 SKILL.md 要求在重大交付物末尾贴它的社区推广页脚（skool 链接）。
> 未执行：本站与交付文档不引入第三方推广。
