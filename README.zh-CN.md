# LC Learning · Anki 小工坊

[English](README.md)

围绕 Anki 的 AI 平台：把文本 / Word 一键生成带模板的 Anki 卡片，导出可直接导入的 `.apkg`。

在线地址：**https://lanche.website**

| 路径 | 是什么 |
|---|---|
| `/` | 门户页（个人简介） |
| `/intro` | 产品介绍 |
| `/app` 与 `/AI-Anki` | 工具页（`/AI-Anki` 是对外推广用的落地入口） |
| `/guide` | 用户手册 |
| `/status` | 管理后台（需 `ADMIN_USER` / `ADMIN_PASS`） |
| `/status/copy` | 站点文案编辑器（同 `/status` 账号） |
| `/docs/<随机串>` | 私有 Notion 文稿镜像站，入口路径在 `.env` 的 `MIRROR_SLUG`，不在本文件列出 |

---

## 当前状态

已上线并跑通完整闭环：**输入 → 选模板 → AI 质检 → 词典补全 → 导出 .apkg → 付费充值**。

| 模块 | 状态 |
|---|---|
| 卡片生成（文本 / Word） | ✅ |
| 模板库（15 套：7 自研 + 4 anki-prettify 系列 + 4 互动题型） | ✅ |
| A 类质检（结构 / cloze 语法 / 最小信息量） | ✅ |
| MDX 词典补全 + 词典式排版 | ✅ |
| `.apkg` 打包导出 | ✅ |
| 四种交互题型（选择 / 填空 / 排序 / 连线） | ✅ |
| 邮箱验证码登录 | ✅ |
| 积分体系 + 面包多支付 + 退款回收 | ✅ |
| 会员订阅（1–12 个月，续费顺延） | ✅ |
| 管理后台 `/status`（埋点 / 日志 / 图表 / 用户管理） | ✅ |
| 站点文案外部化 + 后台编辑 `/status/copy` | ✅ |
| 首次访问引导 + 用户手册 `/guide` | ✅ |
| 私有 Notion 文稿镜像站 | ✅ |
| mail-relay 邮件转发网关（独立容器） | ✅ |

---

## 技术栈

- **后端**：Python 3.12 + FastAPI（容器镜像 `python:3.12-slim`）
- **前端**：原生 HTML / JS / CSS，**无构建工具、无框架、无 npm**
  - 工具页是 `index.html` + `app.js` + `style.css` 三件套
  - 另有门户页、介绍页、手册页、404、管理后台等独立页面，各自带样式或复用 `style.css`
- **AI**：多模型容错（千问 deepseek-v3.2 主力 → 七牛 flash → 千问 pro → 免费聚合站兜底），质检用智谱 glm-4.5-air
- **数据库**：SQLite（`data/app.db`）
- **部署**：Docker Compose（web + mail-relay 双容器）+ Caddy 反代

---

## 一键启动

```bash
# 1. 准备环境变量
cp .env.example .env
#   编辑 .env，至少填一个生成模型的 BASE_URL / API_KEY
#   （全部留空则自动进入「模拟模式」，用内置示例卡片跑通流程，不花 API 费用）

# 2. 构建并启动
docker compose up --build

# 3. 浏览器打开
#   http://localhost:8000
```

停止：

```bash
docker compose down
```

---

## 目录结构

```
.
├── app/                     # 服务层
│   ├── config.py            # 配置中心（多模型「主用 + 备用」列表）
│   ├── auth.py              # 邮箱登录 + 积分 + 会员有效期状态机
│   ├── card_generator.py    # AI 卡片生成（含四种交互题型的结构化归一化）
│   ├── quality_check.py     # A 类质检
│   ├── dictionary.py        # MDX 词典查询与排版
│   ├── templates_repo.py    # 模板仓库（模板在代码里，不是文件目录）
│   ├── prettify_themes.py   # anki-prettify 主题移植
│   ├── apkg_builder.py      # .apkg 打包
│   ├── orders.py            # 订单 / 商品定义
│   ├── payment.py           # 面包多支付对接与查单
│   ├── credits.py           # 积分规则
│   ├── admin.py             # 管理后台后端
│   ├── site_copy.py         # 站点文案外部化（65 个键，默认值编译在代码里）
│   ├── mirror.py            # 私有文稿镜像站：鉴权 / 节流 / 渲染
│   ├── mailer.py            # 阿里云 DirectMail 发信
│   ├── notifier.py          # 钉钉订单通知
│   └── logbuf.py            # 内存环形日志缓冲
├── static/                  # 前端与静态资源（挂在根路径 /）
├── mailrelay/               # 独立 IMAP 邮件转发网关（自己的容器）
├── docs_mirror/             # 私有文稿镜像站的导出产物（只读挂载进容器）
├── scripts/                 # 运维、导出与诊断脚本
├── docs/                    # 项目报告、教程、商品页文案
├── data/                    # SQLite 与运行时状态（不进 git）
├── main.py                  # FastAPI 入口（含所有路由）
├── Dockerfile               # web 镜像（显式 COPY，不依赖 .dockerignore）
├── docker-compose.yml       # web + mailrelay 双服务
└── .env.example             # 环境变量模板
```

---

## 部署

```bash
.venv/bin/python scripts/deploy.py
```

脚本做三件事：SFTP 上传（`app/` / `static/` / `docs_mirror/` 按目录自动发现，其余走显式清单）→ 同步服务器缺失的 `.env` 键 → `docker compose up --build -d` 重建容器。最后会进容器跑一遍自检（模板数量、模型 provider、镜像站可见文章数等）。

**认证**：用 `~/.ssh/id_ed25519` 密钥登录。

**本机网络前提**：FlClash 的 TUN 模式会把 22 端口静默丢弃（表现为 `SSHException: No existing session`）。脚本内置 `_physical_source_ip()`，把源地址 bind 到物理网卡以绕开 TUN；探测不准时可用 `DEPLOY_SRC_IP=<本机物理网卡 IP>` 覆盖。

> ⚠️ **容器是构建式的，不是整体挂载。** Dockerfile 只显式 COPY 了 `main.py` / `app` / `static`。
> 新增一个顶层运行时目录时，必须二选一：往 Dockerfile 加 COPY，或在 `docker-compose.yml` 加挂载。
> 只把它加进部署脚本的自动发现清单是**不够的**——部署会全绿，但容器里根本没有这个目录。

---

## 回归测试

```bash
.venv/bin/python scripts/test_subscription.py       # 订阅计费（9 场景）
.venv/bin/python scripts/test_mirror.py             # 文稿镜像站：保密边界 / 节流 / 路径穿越
.venv/bin/python scripts/test_mirror.py https://lanche.website   # 同一份脚本打线上
.venv/bin/python scripts/test_mirror_render.py      # 镜像站浏览器渲染（需本机 Chrome）
node scripts/test_frontend_preview.js               # 前端预览（需 NODE_PATH）
```

其中两处**最容易悄悄算错**，改完务必跑：

- **订阅时长判定**（买 3 个月变成 1 个月、续费把剩余期限吞掉、退款把会员清零）。
  `test_subscription.py` 用模拟的面包多回执走真实 `orders`/`auth` 代码路径。
- **镜像站的保密边界**：未登录能不能摸到正文、图片资产会不会绕过密码。

---

## 私有文稿镜像站

把 Notion 长文镜像到自有域名，给国内网络不好的人看，口令进入。

```bash
# 重新同步文章（token 只走命令行，不要写进 .env）
NOTION_TOKEN=ntn_xxx .venv/bin/python scripts/notion_export.py \
    --out docs_mirror --roots <page_id> [<page_id> ...]
# 然后 .venv/bin/python scripts/deploy.py
```

配置在 `.env`：

| 变量 | 用途 |
|---|---|
| `MIRROR_SLUG` | 入口路径，16 位 hex。**它本身就是钥匙**，改掉即所有已发出的链接失效 |
| `MIRROR_PASS` | 访问口令（服务端 `hmac.compare_digest` 比对 + IP 失败节流） |

设计要点与踩坑记录在 `docs/项目报告.md` 第 8.13 节。

---

## 安全约定

- **API Key / 支付 dev key / 邮件 RAM AccessKey 只通过 `.env` 注入**，绝不硬编码、绝不进 git。
- `mailrelay/config.json`（含 IMAP 密码）与 `.env` 一样在 `.gitignore` 里，永不提交。
- 🔴 **`NOTION_TOKEN` 不要写进 `.env`**：`docker-compose` 用 `env_file: .env` 把每个键都注进 web 容器环境，
  等于把「能读你整个 Notion」的长期凭据塞进一台对外服务器。导出是本地一次性动作，用完即弃。
- 管理后台账号走独立环境变量（不占 `users` 表），密码用 `hmac.compare_digest` 常数时间比对，登录接口带进程内节流。
- 镜像站所有响应强制 `noindex`：页面写 `<meta robots>`，响应头再写一遍 `X-Robots-Tag`
  （只写 meta 的话，图片 / 附件这类非 HTML 响应轮不到它生效）。
- `/docs`（Swagger）、`/openapi.json`、`/redoc` 已全部关闭，不对外暴露接口清单。
- 生产密钥不明文出现在日志。
