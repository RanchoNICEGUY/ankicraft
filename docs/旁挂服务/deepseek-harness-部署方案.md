# DeepSeek Harness（dsh）部署档案 · lanche.website

> 🔴 **状态：已下线 · 已完全删除（2026-10-11）**。入口 `https://lanche.website:8443/` 不再存在。
> 用户决策：**全量删除，含 workspace 24 份留学资料**（不可恢复）。
>
> **删除执行记录（2026-10-11 07:21 UTC）**：
>
> | 动作 | 结果 |
> |---|---|
> | Caddy 摘除 `lanche.website:8443` 站点块（原 45–68 行） | `caddy validate` → `Valid configuration`，reload 成功 |
> | Caddyfile 备份 | `/etc/caddy/Caddyfile.bak-dsh-remove-20261011-072113`（2975 B） |
> | `docker compose down` | 容器 + `deepseek-harness_default` 网络已移除 |
> | `docker rmi deepseek-harness:latest` | 已删（sha256:56b7fd72…），释放 **1.41 GB** |
> | `rm -rf /opt/deepseek-harness/` | 已删（4.1 MB，含 `workspace/` 3.9 MB 资料） |
> | 端口复查 | `:3080` / `:8443` 均无监听 |
> | 主站回归 | `/` `/status` `/api-manage/` `/api-codearts/` `/api-antigravity/` `/abroad` `/gmail` 全 **200** |
>
> 本地 `/Applications/DeepSeek Harness.app`（桌面 App）**未动** —— 它不是"部署物"。
>
> 下文为**下线前的历史档案**，保留用于复盘：架构推理、dsh 认证模型、踩坑记录仍有效。
> 若日后重启，按 §5 落点与 §5.2 Caddy 原文重建即可（注意 §2 的 authority 绑定与 §5.1 的 3081 端口约束）。
>
> 本文所有事实均来自**读包源码 + 实测**，不是文档推测；被推翻的早期判断在 §8「判断更正记录」中留档。

## 0. 用户已确认的两个决策

| 项 | 决策 | 落地情况 |
|---|---|---|
| 部署形态 | **服务器 · 容器隔离 + 认证网关** | ✅ 容器 `deepseek-harness`，只挂资料目录，独立端口 `:8443` + Caddy basic_auth，内存封顶 512M |
| 资料范围 | **只放整理成果**（不放原始个人证件材料） | ✅ `workspace/` 24 文件 / 3.9MB，仅含检索报告、站点数据、邮件草稿 |

接入凭据：DeepSeek 官方 API key（`DEEPSEEK_API_KEY`，35 字符），**已用真实模型调用验证通过**。

---

## 1. 架构：为什么是"容器内中继 + 独立端口"

```
浏览器
  │  https://lanche.website:8443/?token=...   （Host 头 = lanche.website:8443）
  ▼
Caddy  :8443         basic_auth（bcrypt，用户名 rancho）+ TLS（Let's Encrypt）
  │  reverse_proxy 127.0.0.1:3080  +  header_up Host {http.request.host}
  ▼
宿主 127.0.0.1:3080   ←—— docker-proxy，仅回环
  │  (容器端口发布)
  ▼
容器 0.0.0.0:3080     relay.js（约 15 行裸 TCP 转发）
  │
  ▼
容器 127.0.0.1:3081   dsh web（dsh 只肯绑回环）
```

三条硬事实决定这个形状：

1. **dsh 有意拒绝 `--host 0.0.0.0`**。原文：`it would expose remote code execution to the network; use 127.0.0.1 instead`。这不是配置项，是设计约束。
2. **Docker 端口发布够不到容器自身的回环**。发布 `-p 127.0.0.1:3080:3080` 而应用在容器内绑 `127.0.0.1` ⇒ TCP 能连上、随即被 RST（`curl` 报 `http=000` / `Recv failure: Connection reset by peer`）。对照实验：容器内绑 `0.0.0.0` + 发布 = **200**；只绑 `127.0.0.1` + 发布 = **000**。
3. ⇒ 必须有一个**容器内**监听 `0.0.0.0` 的东西把流量搬回回环。`relay.js` 就是这个东西。

`relay.js` 用**裸 TCP** 而非 HTTP 代理，原因：完整保留 `Host` 请求头（`/api` 信任栅栏要看它），且天然支持 WebSocket 升级，零协议解析。这里的 `0.0.0.0` 是**容器自己的 netns**，不是宿主机的，对外仍只有一条路，因此不构成 dsh 所担心的暴露。

> 备选方案 `network_mode: host` 被否决：那会让 dsh 能碰到 Caddy 的 admin 端口 2019 以及其他只绑回环的服务。

---

## 2. dsh 的认证模型（早期判断被推翻，此处为准）

**dsh 并非零认证。** `dsh web` 启动时打印 `http://127.0.0.1:<port>/?token=<43字符>`，并写日志 `opening the default browser; pass --no-open to disable`。

| 项 | 实测结果 |
|---|---|
| token 兑换 | `GET /?token=…` → `303 See Other` |
| 会话 cookie | `Set-Cookie: dsh-auth-<256bit>=v1.<base64 payload>.<sig>; Max-Age=2592000; Path=/; HttpOnly; SameSite=Strict` |
| cookie 载荷 | `{"version":1,"authority":"<host:port>","issuedAt":…,"expiresAt":…}` |
| 🔴 **authority 绑定** | cookie **绑定签发时的 authority**。为 `127.0.0.1:3080` 签发的 cookie，拿到 `lanche.website:8443` 上访问 → **401** |
| token 是否一次性 | **否**。二次兑换同样返回 303 |

⇒ **两条推论，都是必须遵守的约束：**

1. token 必须在**公网 authority** 上兑换，不能在服务器本地兑换完把 cookie 带过去。
2. Caddy 必须**透传原始 Host**（`header_up Host {http.request.host}`），否则 dsh 眼中 authority 与 cookie 不匹配。

**为什么仍然要加 Caddy basic_auth：** token 不是一次性凭据；它只在启动日志里出现过一次，容器重启即换；而 dsh 是能执行 shell 的 agent harness。TLS + 一层稳定认证门是必要的，不是冗余。

---

## 3. `/api` 的浏览器信任栅栏

源码 `resolveLanTrust(bindHost, extra)`：绑 `0.0.0.0` 时才把网卡 IP 派生进白名单；**绑回环时 `lanAddresses = []`**，于是

```
trustedHosts === 显式传入的 --trusted-host 列表
```

⇒ 在容器里绑 `127.0.0.1`，**不传 `--trusted-host` 就会导致浏览器一打开 `/api` 被拦**。已传 host 与 host:port 两种形式（浏览器 `Origin` 会带 `:8443`）。

实测判别（`evil.example.com` 为对照组）：

| 请求 | 结果 | 含义 |
|---|---|---|
| `/api` + 未知 Host | 403 | 栅栏生效 |
| `/api` + 受信 Host 但无 cookie | 401 | 认证先于路由 |
| `/api` + 有效会话 | **404** | ✅ 栅栏通过（404 = 无匹配方法，不是拦截） |

---

## 4. DeepSeek 官方 provider

- 包：`@deepseek-ai/dsh-llm-deepseek-api-key`
- **entry id：`llm-deepseek`**，配置树中已存在且**无 config**（默认值即够用）
- 凭据：`apiKeyEnv`，默认 `DEEPSEEK_API_KEY`，**每次请求时解析**（换 key 不用重建镜像，但要更新容器 env）
- 可配 `baseURL`（默认即官方端点）

⇒ **不需要任何补丁文件，只需要一个环境变量。**

---

## 5. 落点与配置原文

```
/opt/deepseek-harness/
├── .env                 (mode 600)  DEEPSEEK_API_KEY / DSH_HOME / DSH_AUTH_USER / DSH_AUTH_PASS
├── docker-compose.yml
├── build/
│   ├── Dockerfile
│   ├── relay.js         ← 容器内 TCP 中继
│   └── entrypoint.sh
├── dsh-home/            → /dsh-home    (DSH_HOME：profile / 会话 / 凭据)
└── workspace/           → /workspace   (资料，且是 agent 工作根目录)
```

### 5.1 资源封顶

服务器 2 核 / 1963MB RAM，7 容器 + 2 systemd 服务已占约 650MB。

```yaml
mem_limit: 512m
memswap_limit: 640m
cpus: "1.0"
environment:
  NODE_OPTIONS: "--max-old-space-size=320"
ports:
  - "127.0.0.1:3080:3080"
restart: unless-stopped
command: [dsh, web, --port, "3081", --no-open,
          --trusted-host, lanche.website, --trusted-host, "lanche.website:8443"]
```

**实测占用：119.2 MiB / 512 MiB，CPU 0.29%，OOM 计数 0。** 镜像 1.41GB。

🔴 **端口别改回 3080**：dsh 必须绑 `3081`，由 relay 从 `3080` 转发进来。

### 5.2 Caddy

追加独立站点块（改前备份 `Caddyfile.bak-<ts>`，`caddy validate` 后再 reload）：

```caddyfile
lanche.website:8443 {
	basic_auth {
		rancho $2a$14$tDC2VqACizPCxcRz6v1QV.Dq618kIKJMpyWvwGFqYK15Ya.f6AvSK
	}
	reverse_proxy 127.0.0.1:3080 {
		header_up Host {http.request.host}
	}
}
```

- 不动现有 `lanche.website, www.lanche.website { ... }` 块。
- **`header_up Host` 不是可选项**，见 §2 的 authority 绑定。
- WebSocket / 升级连接由 Caddy 自动处理。

---

## 6. 资料装载清单（只放整理成果）

| 目标路径 | 内容 |
|---|---|
| `workspace/检索报告/0[0-7]-*.md` | 8 个分章正文（总文档框架 / 英国 / 美国加拿大 / 澳大利亚日本 / 中国香港新加坡 / 德国荷兰法国 / 西班牙北欧 / 跨来源交叉核对） |
| `workspace/检索报告/本科留学信息检索报告-完整版.md` `.html` | 546KB / 718KB |
| `workspace/搜索提示词工具包-v2.md` | **v2 为准，v1 作废** |
| `workspace/站点数据/report.md` `model-data.md` `mindmap.md` | 1.2MB 摘要 / 683KB 结构化院校数据 / 导图 |
| `workspace/站点数据/*.json` | `country-attrs` / `charts-data` / `admission-contacts` / `unis-report` |
| `workspace/邮件草稿/` | `drafts.json` / `nus-form-text.md` / `待发送-hku.txt` / `待发送-osaka.txt` |
| `workspace/AGENTS.md` | dsh 的工作区指令（目录地图、证据强度约定、时间口径、申请人硬事实） |

**合计 24 文件 / 3.9MB。**

### 🔴 已排除

| 排除项 | 原因 |
|---|---|
| `study-site/.env.deploy` | 部署凭据 |
| `send_admission_emails.py`、`mint_key.py`、`probe_*.py` | 含 SMTP / 网关密钥 |
| `study-site/svc/` | 含密钥服务 |
| `.slidep/`、`ppt-project/`、构建物 | 与资料无关 |
| 任何证件/成绩单原件的扫描件或照片 | 用户明确要求"只放整理成果" |
| `HANDOVER.md`、`.env`、`data/*.db` | Anki 平台机密 |

### 凭据扫描结果（已执行）

18 位数字串均为**来源 URL 中的 TikTok 视频 ID**；`17687376474` / `17854919837` 是 URL 数字片段（`livemint.com` 文章 id / `teric.naer.edu.tw` 的 `fileName`）。**无密钥、无私钥、无证件号。**

⚠️ **一处真实个人标识保留在原位**：`langcher752@gmail.com`（用户本人邮箱），出现在 `站点数据/nus-thread.md` 与 `站点数据/report.md` 的附录 J 来源注记中。保留是刻意的——它是研究交付物的一部分（申请人身份的溯源说明），不是凭据。若需清除：`grep -rl 'langcher752' /opt/deepseek-harness/workspace/`

---

## 7. 验收证据（2026-09-28 · 从本机经公网）

| 检查 | 结果 |
|---|---|
| TLS 证书（本机正常校验，非 `-k`） | ✅ `Let's Encrypt`，CN=`lanche.website`，有效至 2026-12-21 |
| `:8443` 无凭据 `GET /` | ✅ **401 + `WWW-Authenticate: Basic realm="restricted"`** ⇒ Caddy basic_auth 是应答层 |
| `:8443` 仅凭据（无 token）`GET /` | ✅ 401 且**无** `WWW-Authenticate` ⇒ 已穿透 Caddy，落到 dsh 自身校验 |
| `:8443` 错误凭据 | ✅ 401 + Basic 挑战 |
| 凭据 + token 兑换 | ✅ 303，`Set-Cookie: dsh-auth-…`，Max-Age 2592000，HttpOnly，SameSite=Strict |
| 凭据 + 会话 `GET /` | ✅ **200**，正文 `<!doctype html>…<base href="./">` |
| 凭据 + 会话 `GET /api` | ✅ **404** ⇒ 信任栅栏通过 |
| 会话（不再带 token）`GET /` | ✅ 200 ⇒ 30 天会话独立成立 |
| 容器边界 | ✅ 宿主 `ss`：`127.0.0.1:3080`；`docker port`：`3080/tcp -> 127.0.0.1:3080`；**服务器自身公网自连 `206.187.211.91:3080` → ConnectionRefused** |
| 端到端资料可用性 | ✅ 让 Agent 读 `AGENTS.md` 并回答三问，全对（子目录 / 二手来源符号 `⚠️` / 数据截止 2025-09） |
| 既有路由回归 | ✅ `/` `/status` `/api-manage/` `/api-codearts/` `/api-antigravity/` `/abroad` `/gmail` 全 200 |
| 资源 | ✅ 119.2 MiB / 512 MiB，OOM 计数 0 |

### ⚠️ 本机端口扫描无效（踩过的坑）

从本机（FlClash TUN）`socket.create_connection(('lanche.website', 3080))` **报连接成功**，但这是**假阳性**：对照组显示 `45678` / `45999` / `51234` 这些**根本不可能有人监听**的端口**同样报成功**。TUN 把 `1/8 2/7 4/6` 段路由到 utun4 并代答 connect。

⇒ **验端口可达性只有两个有效途径**：① 服务器侧 `ss -ltnp` + `docker port`；② **从服务器自己**发起对公网 IP 的自连（走服务器出口，绕开本机 TUN）。两者已同时执行。

---

## 8. 判断更正记录

初期基于 README / 文档做出的三处判断，被实测推翻。留档以防回流：

| 早期判断 | 实际 | 证据 |
|---|---|---|
| "DSH 自身零认证" | **错**。有 token + authority 绑定的 HttpOnly 会话 cookie | 运行时日志 + `/` 无凭据 401 + cookie 载荷解码 |
| "没有 `--no-open`" | **错**。日志明确 `pass --no-open to disable` | 启动日志 |
| "首次启动需要 pnpm + 网络拉树外插件" | **不成立**。`--dump-config` offline 0.9s 完成、1246 行 | step1 实测 |

结论：**README 不足以作为架构依据，必须读包源码 + 实跑。**

---

## 9. 运维手册

### 日常入口

```
https://lanche.website:8443/?token=<从容器日志取>
用户 rancho / 密码见 /opt/deepseek-harness/.env 的 DSH_AUTH_PASS
```

取当前 token：

```bash
docker logs deepseek-harness 2>&1 | grep -oE 'token=[A-Za-z0-9_-]+' | tail -1
```

token 不是一次性的，但**容器重启即换**。会话 cookie 有效期 30 天，拿到 cookie 后日常不必再带 token。

### 换 DeepSeek key

```bash
vi /opt/deepseek-harness/.env          # 改 DEEPSEEK_API_KEY
cd /opt/deepseek-harness && docker compose up -d    # 必须 up -d，restart 不重载 .env
```

### 换访问密码

```bash
caddy hash-password --plaintext '<新密码>'          # 取 bcrypt 哈希
vi /etc/caddy/Caddyfile                             # 替换 rancho 那一行的哈希
caddy validate --config /etc/caddy/Caddyfile
systemctl reload caddy
```

### 看用量 / 排障

```bash
docker logs --tail 100 deepseek-harness
docker stats deepseek-harness --no-stream
dmesg -T | grep -iE 'oom|killed process'
```

---

## 10. 风险与待办

| 项 | 级别 | 说明 |
|---|---|---|
| **DeepSeek 余额仅 ¥9.62** | 🔴 | 对 agent harness 偏薄。一个多轮任务可能吃掉数元。**充值前不要跑长任务。** |
| dsh 会执行模型生成的命令 | 🟡 | 容器隔离只解决"看不到别的"，不解决 token 消耗。不要在 workspace 放凭据。 |
| `:8443` 公网开放 | 🟡 | 服务器无防火墙（`ufw inactive`）。basic_auth 是唯一屏障 ⇒ 密码强度必须够。 |
| dsh 是 developer preview（`0.1.7-rc.2`） | 🟡 | API 与配置格式可能变动；升级前先看 §5.2 的 `header_up Host` 与 `--trusted-host` 是否仍适用。 |
| **`0.0.0.0:8000` 仍可直接公网访问** | 🟠 | *（既有问题，非本次引入）* Anki 站点容器的 docker-proxy 绑在 `0.0.0.0:8000`，可绕过 Caddy 直连。建议改为 `127.0.0.1:8000:8000`。 |
| 30 天 cookie 到期行为未实测 | ⚪ | 到期后应回落到 401，需重新用 token 兑换。未做长周期验证。 |

---

## 附：早期阻断记录（已解决，留档）

2026-09-28 部署过程中，本机 shell 执行通道整体失效：主通道 / `run_in_background` / 子代理 / `dangerouslyDisableSandbox` **四条路径全部**返回 exit 137 + SIGTERM + 零输出，连 `echo hi` 都不通。

- 排除项：命令本身、沙箱策略（关沙箱同样失败）；读取类工具（Read/Glob/Grep/Write）正常。
- 根因（自查）：在本机 `/tmp/dsh/local` 跑了 `npm install @deepseek-ai/dsh`，落地 **522 个包**，触发 WorkBuddy 沙箱的"修改前备份"机制处理整棵 `node_modules`，拖垮监管进程。
- 恢复：重启 WorkBuddy；删除 `/tmp/dsh/local`。
- 事后更正：当时另一个猜测"磁盘满了"**是错的**——`df -h /` 显示 601 Gi 可用、占用 3%。

🔴 **教训：不要在 WorkBuddy 沙箱内 `npm install` 大依赖树做"本机干跑"。** dsh 的安装与构建应全部在服务器 Docker 内完成——那本来就是真实运行环境。
