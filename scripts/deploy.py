#!/usr/bin/env python3
"""
部署脚本：把本轮改动上传到香港服务器 /opt/ankicraft 并 rebuild Docker。

用法：
    SSH_PASSWORD=xxx .venv/bin/python scripts/deploy.py

改动文件清单：
  - 新增：static/logo.svg, static/portal.html, static/landing.html, app/credits.py
  - 改动：main.py, app/auth.py, app/orders.py, app/llm_client.py,
          app/card_generator.py, static/index.html, static/app.js, static/style.css

流程：
  1. 逐文件 SFTP 上传到 /opt/ankicraft 对应路径
  2. 远程 nohup 后台 docker compose up --build -d
  3. 轮询构建日志 /tmp/deploy_build.log 直到完成
  4. curl 验证 / 、/intro、/app、/api/health
"""
import ast
import hashlib
import json
import os
import sys
import time

import paramiko

HOST = "206.187.211.91"
USER = "root"
SSH_PORT = int(os.getenv("SSH_PORT", "22"))
PASSWORD = os.getenv("SSH_PASSWORD", "")
REMOTE_BASE = "/opt/ankicraft"

# 需要上传的文件（本地相对路径）
# ==========================================================================
# 部署文件清单
# --------------------------------------------------------------------------
# 🔴 为什么从「手写清单」改成「目录自动发现」：
#   原实现是一份人工维护的 FILES 列表，已经**两次**因为「新增/改动了文件但
#   忘了往清单里加」导致线上跑的还是旧代码。最恶劣的是它的失败是**静默的**：
#   部署脚本一路打 ✅、大小比对也过（因为只比对清单内的文件），
#   只有功能层面「怎么改都没反应」，排查成本极高。
#   实测两次踩坑：
#     · 第一次 static/404.html 不在清单里 → 线上 404 页永远不生效
#     · 第二次 app/dictionary.py、app/templates_repo.py、app/apkg_builder.py
#       不在清单里 → 词典功能上线了但后端还是旧的（本次）
#   目录整体上传可以从结构上消灭这一类错误：以后新增模块/静态资源无需改脚本。
# ==========================================================================

# 自动发现的目录：{目录: 后缀过滤}。None 表示不过滤（全部上传）。
# static/ 必须全量——漏一个图片就是线上 404。
AUTO_DIRS = {
    "app": ".py",
    "static": None,
    # 私人文稿镜像站的导出产物（HTML + 图片资产）。
    # 它**刻意不在 static/ 下**——放在那里会被 StaticFiles 直接对外提供，
    # 密码保护形同虚设，图片和正文全泄漏。走单独目录由鉴权路由按需吐出。
    # 注意：这个目录里绝不能出现 MIRROR_SLUG（说明见 app/mirror.py 文件头）。
    "docs_mirror": None,
    # 山长公益博客的数据（index.json + posts.json，共 2 个文件）。
    "blog_data": None,
}

# 🔴 大目录：走「整包 tar 流」上传，不逐个 SFTP put。
#
# 为什么不能跟 AUTO_DIRS 一起逐个上传：
#   blog_media/ 有 2000+ 个 WebP。逐个 put 是 2000+ 次往返（实测 ~26 分钟），
#   而且**每次部署都要对每个文件再做一次 stat + 远端 md5** —— 内容明明没变，
#   光「检查」就要跑十几分钟。图片是内容哈希命名的不可变对象，
#   整包重建（一条 tar 流）比逐文件比对又快又简单。
BULK_DIRS = ["blog_media"]


def _active_bulk_dirs() -> list:
    """返回本次部署真正需要整包上传的大目录。

    BLOG_IMG_BASE 指向对象存储（http/https）时，服务器不再需要 blog_media/ 本地
    副本 —— 那 2000+ 个 WebP 是内容哈希命名的不可变一次性产物，线上图片直接由
    OSS 出。此时跳过整包上传，一次部署省掉 ~173MB 传输。

    回退方式：把 .env 里的 BLOG_IMG_BASE 清空或删掉，下次部署会自动重新整包
    上传 blog_media/，图片回落到本站 /blog/img/ 路由（该路由一直留着）。
    """
    val = ""
    try:
        for line in open(os.path.join(LOCAL_BASE, ".env"), encoding="utf-8"):
            s = line.strip()
            if s.startswith("BLOG_IMG_BASE="):
                val = s.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    if val.startswith(("http://", "https://")):
        print("==> BLOG_IMG_BASE 指向对象存储 → 跳过 blog_media/ 整包上传")
        return []
    return BULK_DIRS

# 需要显式列出、不在自动发现目录里的文件
EXPLICIT_FILES = [
    "main.py",
    "docker-compose.yml",
    "Dockerfile",
    "requirements.txt",
    "docs/项目报告.md",
    # 运维脚本：每日数据库热备份（防灾生命线，见 scripts/backup_db.sh 头注释）
    "scripts/backup_db.sh",
    "scripts/backup_cron.txt",
    # mail-relay：独立 IMAP 邮件转发网关（自己的容器，与 web 隔离）
    "mailrelay/mailrelay.py",
    "mailrelay/config.json",
    "mailrelay/Dockerfile",
]

# 永不部署的本地产物
EXCLUDE_NAMES = {"__pycache__", ".DS_Store", ".env", ".git"}
EXCLUDE_SUFFIX = {".pyc", ".pyo", ".bak", ".log", ".swp"}


def discover_files() -> list:
    """扫描出本轮需要上传的完整文件清单（显式清单 + 自动发现的目录）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = [f for f in EXPLICIT_FILES
           if os.path.exists(os.path.join(root, f))]

    for d, suffix in AUTO_DIRS.items():
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            # 原地裁剪 dirnames，os.walk 就不会再往下钻
            dirnames[:] = [x for x in dirnames if x not in EXCLUDE_NAMES]
            for fn in filenames:
                if fn in EXCLUDE_NAMES:
                    continue
                if os.path.splitext(fn)[1] in EXCLUDE_SUFFIX:
                    continue
                if suffix and not fn.endswith(suffix):
                    continue
                abs_p = os.path.join(dirpath, fn)
                out.append(os.path.relpath(abs_p, root))

    return sorted(set(out))


FILES = discover_files()

# .env 需同步的键（服务器缺失时自动补齐，不覆盖已有值）
#
# 🔴 为什么要把「模型 provider」的键也列进来：
#   app/config.py 的 GENERATION_PROVIDERS / QUALITY_PROVIDERS 全靠这些键
#   判断 provider 是否 available。如果服务器 .env 少了一组（例如 A121628_*），
#   该模型会被静默跳过 —— 线上「备用链」就少一环，而页面一切正常、没人会发现。
#   实测 2026-09-23：A121628_* 在服务器上是否齐全是不可见的，必须由部署脚本兜住。
ENV_KEYS = [
    # 运维/后台
    "DINGTALK_WEBHOOK", "ADMIN_USER", "ADMIN_PASS", "PUBLIC_BASE_URL",
    # 私人文稿镜像站（MIRROR_SLUG 就是入口路径，缺了整站进不去）
    "MIRROR_SLUG", "MIRROR_PASS",
    # 山长公益博客的配图基址（对象存储 / 图床）。
    # 🔴 必须同步：缺了它线上会回落到本站 /blog/img/，而图片并不在镜像里，
    #    结果是整站配图 404 —— 页面正常、图全裂，最不容易被发现的那种故障。
    "BLOG_IMG_BASE",
    # 生成链（顺序即 app/config.py 里的优先级）
    "QIANWEN_BASE_URL", "QIANWEN_API_KEY", "QIANWEN_MODEL", "QIANWEN_MODEL_ALT",
    "QIANWEN_MODEL_MAIN",
    "QINIU_BASE_URL", "QINIU_API_KEY", "QINIU_MODEL",
    "A121628_BASE_URL", "A121628_API_KEY", "A121628_MODEL",
    # vsllm / NVIDIA / OpenRouter（2026-10-02 接入，作生成深兜底）
    "VSLLM_BASE_URL", "VSLLM_API_KEY", "VSLLM_MODEL",
    "NVIDIA_BASE_URL", "NVIDIA_API_KEY", "NVIDIA_MODEL",
    "OPENROUTER_BASE_URL", "OPENROUTER_API_KEY", "OPENROUTER_MODEL",
    # 37.gay 免费聚合站（2026-10-10 接入，最末兜底）
    "G37_BASE_URL", "G37_API_KEY", "G37_MODEL",
    # cli.999554.xyz 免费聚合（new-api，2026-10-11 接入，Anki 生成兜底）
    "NEWAPI_BASE_URL", "NEWAPI_API_KEY", "NEWAPI_MODEL",
    # freeapi.site 免费聚合（2026-10-11 接入，Anki 生成兜底）
    "FREEAPI_BASE_URL", "FREEAPI_API_KEY", "FREEAPI_MODEL",
    # 质检链
    "ZHIPU_BASE_URL", "ZHIPU_API_KEY", "ZHIPU_MODEL",
    "SPARK_BASE_URL", "SPARK_API_KEY", "SPARK_MODEL",
    # vsllm.cc 公共 GLM 通道（2026-10-11 新增，质检深兜底）
    "VSLGLM_BASE_URL", "VSLGLM_API_KEY", "VSLGLM_MODEL",
    # 通用开关
    "MOCK_MODE", "DATABASE_PATH",
    # 站内推广位（联盟链接）：数据源 app/promos.py，但链接可用 .env 覆盖。
    # 🔴 必须同步：本机改了联盟链接、线上还是旧的，等于少收一份返佣。
    "PROMO_LOOMY_URL", "PROMO_LOVART_URL", "PROMO_CAPPT_URL", "PROMO_PROLXY_URL",
    # 匿名试用额度（每 IP / 每指纹每天可免登录生成的次数）。
    # 🔴 必须同步：额度是「烧钱的闸门」，本机调紧了线上没调 = 被白嫖。
    "ANON_IP_LIMIT", "ANON_FP_LIMIT",
]

# 🔴 这些键需要「强制覆盖」线上旧值（普通 ENV_KEYS 只补缺失、不覆盖已有值）。
#   典型场景：修了一个 provider 的 base_url / 换了一把 key，但线上 .env 里
#   已存在旧值，普通同步会跳过，导致「本机改了对、线上还是旧的」。
#   2026-10-04 讯飞星火 SPARK_BASE_URL 就是这类——本机去掉了末尾的
#   /chat/completions，但线上旧值还在，不强制覆盖就永远 404。
FORCE_OVERWRITE_KEYS = [
    "SPARK_BASE_URL",
    # 2026-10-12：网关把 deepseek-v3.2 下线了（实测 404 Model not exist），
    # 主力模型必须换成 deepseek-v4.1-flash。但线上 .env 里 QIANWEN_MODEL_ALT
    # 还是旧的 deepseek-v3.2 —— 普通同步只补缺失、不覆盖已存在值，于是
    # 「本地改对了、线上仍是 404 的模型」，每次生成都白跑一次主力再降级兜底。
    # 🔴 换模型名时把对应的 *_MODEL / *_MODEL_ALT 加到本清单，否则改不动线上。
    "QIANWEN_MODEL_ALT", "QIANWEN_MODEL_MAIN",
    # 2026-10-12：121628 的 gemma-26b-a4b-it-free 实测空正文、vsllm 的
    #   deepseek-v4-flash 已下线下线 503，分别换成 deepseek-v4-flash-free /
    #   glm-4.7-flash-free。线上 .env 这两个键是旧值，必须强制覆盖。
    "A121628_MODEL", "VSLLM_MODEL",
    # 2026-10-12：999554 换新 key + 模型名改为 DeepSeek-Flash[free]
    #   （旧模型 DeepSeek-V4-Flash[free] 被站点 400 价格未配置，且已不在 /v1/models）。
    "NEWAPI_API_KEY", "NEWAPI_MODEL",
    # 2026-10-10：37.gay 换 key（旧 sk-HuaG 是收费模型且余额¥0，换成能列免费模型的 sk-zlJ4）
    "G37_API_KEY", "G37_MODEL",
    # 2026-10-11：博客配图从「本站直出」切到对象存储。线上 .env 里若已存在
    # 旧的 BLOG_IMG_BASE，普通同步只补缺失、不覆盖 → 切换不生效（图片继续走
    # 本地，而 blog_media/ 已被 _active_bulk_dirs() 跳过上传 → 图片全裂）。
    "BLOG_IMG_BASE",
]

LOCAL_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 免密登录用的私钥（用户 2026-09-23 已 `ssh-keygen` + `ssh-copy-id` 完成配置）。
KEY_PATH = os.path.expanduser("~/.ssh/id_ed25519")


def _physical_source_ip(host: str = HOST):
    """找出「能真正出网的那张物理网卡」的 IPv4；找不到返回 None。

    🔴 为什么非要这一步（2026-09-23 实际定位，血坑）：
      本机开着 FlClash 的 TUN 模式，路由表把 1/8、2/7、4/6 等整段大网
      全部指向 utun4 的 198.18.0.1（fake-IP）。于是**所有**直连 TCP 都被
      TUN 接管，而该链路会**静默丢弃 22 端口**：
        · 我们自己的服务器 22 端口 → 连上但一个字节都收不到；
        · github.com:22          → 同样收不到（对照组复现）；
        · 走同一条链路的 443      → 真 TLS 握手 3 秒内成功。
      → 结论：不是服务器的问题，是 22 端口在中间被丢弃。

      这个故障的表象极具误导性，两次把我带沟里：
        1. `socket.connect()` 一律「成功」——TUN 先代答，所以端口扫描
           显示服务器「22/2222/8022/不存在的端口 全都是 OPEN」，全假；
        2. paramiko 抛的是 `SSHException: No existing session`，
           看起来像密钥/认证/欢迎语问题，实际是 TCP 建起来了但零数据。

      把源地址 bind 到物理网卡的 IP，包就不再进 utun，直连立刻恢复
      （实测 SSH banner 0.2 秒返回）。可用 DEPLOY_SRC_IP 环境变量覆盖。
    """
    import re as _re
    import subprocess

    override = os.getenv("DEPLOY_SRC_IP", "").strip()
    if override:
        return override

    def _iface(cmd):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=5).stdout
        except Exception:
            return ""
        m = _re.search(r"^\s*interface:\s*(\S+)", out, _re.M)
        return m.group(1) if m else ""

    def _ipv4(iface):
        if not iface:
            return ""
        try:
            ip = subprocess.run(["ipconfig", "getifaddr", iface],
                                capture_output=True, text=True,
                                timeout=5).stdout.strip()
        except Exception:
            return ""
        return ip if ip and ":" not in ip else ""

    # 正常情况：HOST 的路由本身就在物理网卡上 → 直接用它
    direct = _iface(["route", "-n", "get", host])
    if direct and not direct.startswith("utun"):
        ip = _ipv4(direct)
        if ip:
            return ip

    # 被 TUN 接管：改从默认路由取物理网卡（TUN 通常不抢 default）
    via_default = _iface(["route", "-n", "get", "default"])
    if via_default and not via_default.startswith("utun"):
        return _ipv4(via_default) or None
    return None


def _open_sock(src_ip):
    """建一条**绕过 TUN** 的 TCP 连接（源地址绑到物理网卡）。"""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    try:
        if src_ip:
            sock.bind((src_ip, 0))
        sock.settimeout(30)
        sock.connect((HOST, SSH_PORT))
    except Exception:
        sock.close()
        raise
    return sock


def _connect():
    """连接服务器：**密钥优先，密码兜底**，且强制走物理网卡绕开 TUN。
    为什么是这个顺序：
      用户已配好 ed25519 密钥，日常部署不该再要求手输密码。
      但仍保留密码通道，因为密钥可能被轮换/丢失，那时不该整个部署瘫痪。
    """
    src_ip = _physical_source_ip()
    if src_ip:
        print(f"==> 网络出口：强制绑定物理网卡源地址 {src_ip}（绕开 TUN）")
    else:
        print("==> 网络出口：未检出物理网卡源地址，走系统默认路由")

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    if os.path.exists(KEY_PATH):
        try:
            print(f"==> 尝试密钥登录（{KEY_PATH}）...")
            ssh.connect(
                HOST, port=SSH_PORT, username=USER, key_filename=KEY_PATH,
                sock=_open_sock(src_ip),
                banner_timeout=30, auth_timeout=30,
                allow_agent=False, look_for_keys=False,
            )
            print("   ✅ 密钥登录成功（无需密码）")
            tp = ssh.get_transport()
            if tp:
                tp.set_keepalive(10)
            return ssh
        except Exception as e:
            print(f"   ⚠️ 密钥登录失败：{type(e).__name__}: {e}")
            print("   → 回退到密码登录")
    else:
        print(f"==> 未找到私钥 {KEY_PATH}，直接用密码登录 ...")

    if not PASSWORD:
        print("❌ 密钥不可用，且未设置 SSH_PASSWORD 环境变量")
        sys.exit(1)

    ssh.connect(
        HOST, port=SSH_PORT, username=USER, password=PASSWORD,
        sock=_open_sock(src_ip),
        banner_timeout=45, auth_timeout=45,
        allow_agent=False, look_for_keys=False,
        disabled_algorithms=None,
    )
    print("   ✅ 密码登录成功")
    tp = ssh.get_transport()
    if tp:
        tp.set_keepalive(10)
    return ssh


# ==========================================================================
# 容器内自检脚本（源码字符串）
# --------------------------------------------------------------------------
# 🔴 用 base64 把源码传进容器执行，**不要**拼 `python -c "..."`。
#   这段源码里同时有单引号、双引号和中文字符，任何一层 shell 转义都可能
#   把它弄坏，而弄坏之后的报错会**伪装成「线上代码坏了」**——
#   实测踩过：手工拼命令时 `'qf'` 被吃成裸 `qf`，
#   得到 `NameError: name 'qf' is not defined`，第一反应会去查模板注册表。
#   改用 base64 后这段源码可以随便写，且是**模块级常量**，能被单独调用验证。
# ==========================================================================
CONTAINER_SENTINEL_SRC = r'''
import sys
sys.path.insert(0, "/app")
from app import dictionary, templates_repo as t, apkg_builder as a, config as c

print("render_entry_html=" + str(hasattr(dictionary, "render_entry_html")))
print("tpl_count=" + str(len(t.TEMPLATES)))
print("dict_alias=" + str(a._FIELD_ALIAS.get("dict_html", "MISSING")))
print("ix_types=" + str(sorted(t.IX_TEMPLATE_BY_TYPE)))
# ⚠️ 量文件长度必须按**字节**读（"rb"）。
#    旧写法先 read() 成 str 量到的是**字符数**（42765），
#    而本地 stat 是**字节数**（47610）—— 两个数字对不上，看起来像文件被截断，
#    其实只是中文注释多字节。这个坑真踩过。
print("ix_asset=" + str(len(open("/app/static/ix.js", "rb").read())))
print("ix_css_asset=" + str(len(open("/app/static/ix.css", "rb").read())))
print("ix_inline=" + str([len(t.get_template(x)["qf"].encode("utf-8"))
                          for x in t.IX_TEMPLATE_BY_TYPE.values()]))
print("ix_aliases=" + str([a._FIELD_ALIAS.get(k) for k in ("options", "items", "pairs")]))
# 模型 provider 体检：一眼看出「服务器 .env 是否齐全」「UA 配置是否生效」。
# 少了任何一组，线上备用链就静默少一环 —— 页面不会报错，没人会发现。
print("gen_providers=" + str([(p.name, p.available, bool(p.user_agent))
                              for p in c.GENERATION_PROVIDERS]))
print("qa_providers=" + str([(p.name, p.available, bool(p.user_agent))
                             for p in c.QUALITY_PROVIDERS]))
# 私人文稿镜像站：2026-09-23 踩过的坑——Dockerfile 用的是显式 COPY，
# docs_mirror 不在清单里，导致「部署全绿（文件清单里有、字节数比对也过），
# 线上目录页却是空的」。 FILES 里有 ≠ 容器里有，必须直接看容器内视图。
import json as _j, os as _o
try:
    from app import mirror
    print("mirror_enabled=" + str(mirror.enabled()))
    _idx = mirror.load_index()
    print("mirror_docs=" + str(len(_idx.get("docs", []))))
    print("mirror_dir=" + str(_o.path.isdir("/app/docs_mirror")))
except Exception as _e:
    print("mirror_err=" + repr(_e))
'''


def _sentinel_cmd(container: str = "anki-card-platform") -> str:
    """把自检源码 base64 后包成一条 docker exec 命令（免转义）。"""
    import base64
    b64 = base64.b64encode(CONTAINER_SENTINEL_SRC.encode("utf-8")).decode("ascii")
    return (f'docker exec {container} python -c '
            f'"import base64;exec(base64.b64decode(\'{b64}\').decode(\'utf-8\'))"')


def container_sentinel(ssh, container: str = "anki-card-platform") -> bool:
    """在运行中的容器里跑自检并断言，返回是否全部通过。

    这是唯一能证明「线上真在跑新逻辑」的检查 —— 宿主文件比对通过 ≠
    容器里跑的是新代码（构建缓存 / COPY 范围 / compose 没 recreate 都会造成
    「宿主机新、容器旧」）。
    """
    print("==> 容器内代码新鲜度 ...")
    _, out, err = ssh.exec_command(_sentinel_cmd(container))
    body = out.read().decode().strip()
    errs = err.read().decode().strip()
    if errs:
        print(f"   ⚠️ {errs[:300]}")
    for ln in body.splitlines():
        print(f"   {ln}")

    def _val(key, default=""):
        for ln in body.splitlines():
            if ln.startswith(key + "="):
                return ln.split("=", 1)[1]
        return default

    try:
        ix_asset = int(_val("ix_asset") or 0)
    except ValueError:
        ix_asset = 0
    try:
        ix_inline = json.loads(_val("ix_inline").replace("'", '"'))
    except Exception:
        ix_inline = []

    ok = ("render_entry_html=True" in body
          and "dict_alias=Dict" in body
          and "tpl_count=15" in body
          and "'choice'" in body and "'match'" in body
          and "ix_aliases=['Options', 'Items', 'Pairs']" in body
          and ix_asset > 20000
          and len(ix_inline) == 4 and all(v > ix_asset for v in ix_inline))
    print("   " + ("✅ 容器内已是新版代码（含互动题型运行时已内联）" if ok
                   else "❌ 容器内仍是旧版代码！"))

    # 模型 provider 可用性（.env 是否齐全 + UA 是否生效）
    try:
        gen = ast.literal_eval(_val("gen_providers") or "[]")
        qa = ast.literal_eval(_val("qa_providers") or "[]")
    except Exception:
        gen, qa = [], []
    unavailable = [n for n, av, _ua in gen + qa if not av]
    ua_ok = any(n.startswith("121628") and ua for n, _av, ua in gen)
    prov_ok = bool(gen) and bool(qa) and not unavailable and ua_ok
    print("   " + ("✅ 模型链完整：%d 生成 + %d 质检，且 121628 已带浏览器 UA"
                   % (len(gen), len(qa)) if prov_ok
                   else "❌ 模型链有问题：缺失键的 provider=%s，121628 带 UA=%s"
                        % (unavailable or "无", ua_ok)))

    # 文稿镜像站：必须确认容器**真的看得到**内容。
    # 这块不设为 ok 的必要条件（站点未启用时也算正常），只做显式提示。
    try:
        m_docs = int(_val("mirror_docs") or 0)
    except ValueError:
        m_docs = 0
    m_enabled = _val("mirror_enabled") == "True"
    m_dir = _val("mirror_dir") == "True"
    if not m_dir:
        print("   ⚠️ 容器内没有 /app/docs_mirror —— 镜像站内容没进容器。"
              "检查 Dockerfile 的 COPY 清单或 docker-compose 的挂载。")
    elif not m_enabled:
        print("   ⚠️ 镜像站未启用：MIRROR_SLUG / MIRROR_PASS 缺失。"
              "检查服务器 .env。")
    elif m_docs == 0:
        print("   ⚠️ index.json 里 0 篇文章 —— 导出没跑或没传上去。")
    else:
        print(f"   ✅ 镜像站就绪：容器可见 {m_docs} 篇文稿")
    return bool(ok and prov_ok)


def _md5_file(path: str) -> str:
    """本地文件 md5（分块读，兼容大文件）。"""
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _md5_remote(sftp, remote: str) -> str:
    """远程文件 md5（经 SFTP 流式读，兼容大文件）。"""
    h = hashlib.md5()
    with sftp.open(remote, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def main():
    print(f"==> 连接 {HOST} ...")
    ssh = _connect()
    sftp = ssh.open_sftp()

    # 1. 上传文件（内容比对：md5 相同的文件跳过，杜绝 mtime 误判漏传）
    print("==> 上传改动文件 ...")
    uploaded_count = 0
    skipped_count = 0
    for rel in FILES:
        local = os.path.join(LOCAL_BASE, rel)
        remote = f"{REMOTE_BASE}/{rel}"
        if not os.path.exists(local):
            print(f"   ⚠️ 跳过（本地不存在）: {rel}")
            continue

        l_stat = os.stat(local)
        remote_dir = os.path.dirname(remote)
        need_upload = True
        try:
            r_stat = sftp.stat(remote)
            if r_stat.st_size == l_stat.st_size and l_stat.st_size > 0:
                # 改用 md5 内容比对取代 mtime 跳过：
                # 本地/线上分歧时 mtime 误判（远程 mtime 较新）会漏传内容
                # 其实不同的文件，导致线上跑旧代码。md5 一致才跳过。
                try:
                    if _md5_file(local) == _md5_remote(sftp, remote):
                        need_upload = False
                except Exception:
                    need_upload = True
        except FileNotFoundError:
            try:
                sftp.stat(remote_dir)
            except FileNotFoundError:
                ssh.exec_command(f"mkdir -p {remote_dir}")[1].read()

        if not need_upload:
            skipped_count += 1
            continue

        file_size = l_stat.st_size
        if file_size > 1024 * 1024:
            def _cb(transferred, total):
                pct = int(transferred / total * 100) if total else 0
                sys.stdout.write(f"\r   ⏳ 正在上传 {rel} ({transferred // 1024}KB / {total // 1024}KB, {pct}%)")
                sys.stdout.flush()
            sftp.put(local, remote, callback=_cb)
            sys.stdout.write("\n")
        else:
            sftp.put(local, remote)

        try:
            sftp.utime(remote, (int(l_stat.st_atime), int(l_stat.st_mtime)))
        except Exception:
            pass

        print(f"   ✅ {rel}")
        uploaded_count += 1

    print(f"==> 文件同步完毕：已上传 {uploaded_count} 个，内容一致跳过 {skipped_count} 个")
    sftp.close()

    # 1.2 大目录整包上传（见 BULK_DIRS 注释）
    for d in _active_bulk_dirs():
        local_dir = os.path.join(LOCAL_BASE, d)
        if not os.path.isdir(local_dir):
            continue
        n_local = sum(len(fs) for _r, _dd, fs in os.walk(local_dir))
        _, out, _ = ssh.exec_command(
            f"find {REMOTE_BASE}/{d} -type f 2>/dev/null | wc -l")
        try:
            n_remote = int((out.read().decode() or "0").strip())
        except ValueError:
            n_remote = -1
        if n_remote == n_local:
            print(f"==> {d}/：远端 {n_remote} 个文件，与本地一致，跳过")
            continue
        print(f"==> {d}/：本地 {n_local} 个 → 远端 {n_remote} 个，整包上传 …")
        import tarfile
        mk_stdin, mk_out, _mk_err = ssh.exec_command(
            f"mkdir -p {REMOTE_BASE}/{d} && rm -rf {REMOTE_BASE}/{d}/*")
        mk_out.read()
        mk_stdin.channel.recv_exit_status()
        stdin, stdout, stderr = ssh.exec_command(f"tar xf - -C {REMOTE_BASE}")
        # mode="w|" = 流式、不压缩：WebP 本身已是压缩格式，再 gzip 只烧 CPU
        with tarfile.open(fileobj=stdin, mode="w|") as tar:
            tar.add(local_dir, arcname=d)
        stdin.channel.shutdown_write()
        stdout.read()
        err = stderr.read().decode().strip()
        if err:
            print(f"   ⚠️ tar 远端输出：{err[:300]}")
        _, chk, _ = ssh.exec_command(
            f"find {REMOTE_BASE}/{d} -type f | wc -l")
        got = (chk.read().decode() or "0").strip()
        print(f"   {'✅' if got == str(n_local) else '⚠️'} {d}/ 已同步：远端 {got}/{n_local}")

    # 1.5 同步 .env 缺失的键（不覆盖服务器已有值）
    print("==> 同步 .env 缺失键 ...")
    local_env = os.path.join(LOCAL_BASE, ".env")
    if os.path.exists(local_env):
        kv = {}
        for line in open(local_env, encoding="utf-8").read().splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                kv[k.strip()] = v.strip()
        _, out, _ = ssh.exec_command(f"cat {REMOTE_BASE}/.env")
        rtext = out.read().decode()
        remote_keys = set()
        for line in rtext.splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                remote_keys.add(s.split("=", 1)[0].strip())
        missing = [k for k in ENV_KEYS if k in kv and k not in remote_keys]
        # 强制覆盖：本机值与线上值不同的键，直接覆写（见 FORCE_OVERWRITE_KEYS 注释）。
        overwrite = [k for k in FORCE_OVERWRITE_KEYS
                     if k in kv and remote_keys and rtext.splitlines() and
                     any(l.strip().startswith(k + "=") and l.strip().split("=", 1)[1] != kv[k]
                         for l in rtext.splitlines())]
        if missing or overwrite:
            # 有覆盖时：重写整个 .env（保留原内容，替换/追加目标键）。
            lines = rtext.rstrip("\n").splitlines()
            # 先处理「强制覆盖」：原地替换已存在的键
            if overwrite:
                new_lines = []
                replaced = set()
                for l in lines:
                    s = l.strip()
                    for k in overwrite:
                        if s.startswith(k + "="):
                            new_lines.append(f"{k}={kv[k]}")
                            replaced.add(k)
                            break
                    else:
                        new_lines.append(l)
                lines = new_lines
                # 覆盖列表里可能还有「线上根本没有」的键 → 追加
                overwrite = [k for k in overwrite if k not in replaced]
            # 追加缺失键 + 未命中覆盖键
            add = "\n# ---------- 部署脚本自动同步 ----------\n"
            for k in missing:
                add += f"{k}={kv[k]}\n"
            for k in overwrite:
                add += f"{k}={kv[k]}\n"
            sftp2 = ssh.open_sftp()
            with sftp2.open(f"{REMOTE_BASE}/.env", "w") as f:
                f.write("\n".join(lines).rstrip("\n") + "\n" + add)
            sftp2.close()
            parts = []
            if missing:
                parts.append("补充 " + ", ".join(missing))
            if overwrite:
                parts.append("覆盖 " + ", ".join(overwrite))
            print("   " + "；".join(parts))
        else:
            print("   ✅ 无缺失键，无待覆盖键")

    # 2. 远程 rebuild（nohup 后台，避免 SSH 长连接中断）
    print("==> 远程 docker compose rebuild（后台）...")
    cmd = (
        f"cd {REMOTE_BASE} && "
        f"nohup docker compose up --build -d < /dev/null > /tmp/deploy_build.log 2>&1 &"
    )
    ssh.exec_command(cmd)[1].read()
    print("   已提交后台构建，等待完成 ...")

    # 3. 轮询构建日志
    deadline = time.time() + 300  # 最多等 5 分钟
    last_tail = ""
    while time.time() < deadline:
        _, out, _ = ssh.exec_command("tail -5 /tmp/deploy_build.log")
        tail = out.read().decode().strip()
        if tail != last_tail:
            print(f"   {tail}")
            last_tail = tail
        # 两个容器都要在跑：web + mail-relay
        _, out, _ = ssh.exec_command(
            "docker ps --format '{{.Names}} {{.Status}}' "
            "| grep -E 'anki-card-platform|mail-relay'"
        )
        ps = out.read().decode().strip()
        if ps.count("Up") >= 2:
            print("   ✅ 容器运行中：")
            for ln in ps.splitlines():
                print(f"      {ln}")
            break
        time.sleep(5)
    else:
        print("   ⚠️ 构建超时，请手动检查 /tmp/deploy_build.log")

    # 4. 验证路由
    print("==> 验证路由 ...")
    for path in ["/", "/intro", "/app", "/templates", "/anki-logo.svg",
                 "/AI-Anki", "/AI-Anki/app.js",
                 "/AI-Anki/ix.js", "/ix.css", "/ix.js",
                 "/status", "/api/health", "/api/announcements", "/api/templates",
                 "/blog", "/blog/api/posts"]:
        _, out, _ = ssh.exec_command(
            f"curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:8000{path}"
        )
        code = out.read().decode().strip()
        print(f"   {path} -> HTTP {code}")

    # 5. 全量文件大小比对（grep 不可靠，用字节数验证是否真的更新）
    #
    # 🔴 为什么从「只比对静态资源」扩到「全部文件」：
    #   原实现只比对 static/ 下的几个文件，**Python 模块过期完全检测不到**。
    #   2026-09-23 实测：static 全部 ✅ 一致，但 app/dictionary.py /
    #   templates_repo.py / apkg_builder.py 是旧版（因为不在上传清单里），
    #   于是「部署全绿、功能不生效」。所以现在对 FILES 里的每个文件都比。
    print(f"==> 全量文件大小比对（共 {len(FILES)} 个）...")
    mismatched = []
    for rel in FILES:
        local_path = os.path.join(LOCAL_BASE, rel)
        if not os.path.exists(local_path):
            continue
        local_size = os.path.getsize(local_path)
        _, out, _ = ssh.exec_command(f"stat -c '%s' {REMOTE_BASE}/{rel} 2>/dev/null")
        remote_size = out.read().decode().strip()
        if str(local_size) != remote_size:
            mismatched.append((rel, local_size, remote_size))
    if mismatched:
        print(f"   ❌ {len(mismatched)} 个文件不一致：")
        for rel, ls, rs in mismatched:
            print(f"      {rel}  本地 {ls} / 远程 {rs or '缺失'}")
    else:
        print(f"   ✅ 全部 {len(FILES)} 个文件字节数一致")

    # 5.6 容器内代码新鲜度
    #
    # 为什么还要单独验这一条：宿主文件比对通过 ≠ 容器里跑的是新代码。
    # 容器是从镜像起来的，镜像由宿主文件构建；只要构建缓存、COPY 范围、
    # 或 compose 没真正 recreate，就会出现「宿主机文件是新的、容器里还是旧的」。
    # 这里直接在运行中的容器里 import 关键模块，断言新函数存在——
    # 这是唯一能证明「线上真的在跑新逻辑」的检查。
    container_sentinel(ssh)
    # 5.7 404 语义专项检查
    #
    # 为什么单独验：这是最容易「看起来没事、其实错了」的地方。
    #   StaticFiles(html=True) 自己会去找目录里的 404.html 并用 404 状态返回，
    #   所以「页面 404 正确」并不能证明「API 404 也正确」——两者走的是
    #   完全不同的判定分支。必须分别断言状态码 + 响应体类型。
    print("==> 404 语义隔离检查 ...")
    probe = (
        "P=$(curl -s -o /tmp/r404_page -w '%{http_code}|%{content_type}' "
        "http://127.0.0.1:8000/this-page-does-not-exist); "
        "A=$(curl -s -o /tmp/r404_api -w '%{http_code}|%{content_type}' "
        "http://127.0.0.1:8000/api/this-api-does-not-exist); "
        "echo \"PAGE=$P\"; echo \"API=$A\"; "
        "echo \"PAGE_HAS_BRAND=$(grep -c 'Anki 小工坊' /tmp/r404_page)\"; "
        "echo \"API_IS_JSON=$(grep -c '接口不存在' /tmp/r404_api)\""
    )
    _, out, _ = ssh.exec_command(probe)
    for ln in out.read().decode().strip().splitlines():
        print("   " + ln)
    print("   期望：PAGE=404|text/html  API=404|application/json  "
          "PAGE_HAS_BRAND>=1  API_IS_JSON=1")

    # 6. mail-relay 专项检查
    print("==> mail-relay 邮件转发网关 ...")
    _, out, _ = ssh.exec_command(
        "docker exec mail-relay python mailrelay.py --status 2>&1 | head -20")
    print("   --status:", out.read().decode().strip().replace("\n", "\n   "))
    _, out, _ = ssh.exec_command(
        "docker logs --tail 6 mail-relay 2>&1")
    log_tail = out.read().decode().strip()
    print("   最近日志：")
    for ln in log_tail.splitlines():
        print(f"      {ln}")
    # 确认收到的邮件确实被转发过（关键词「邮箱提示」通道）
    _, out, _ = ssh.exec_command(
        "docker logs mail-relay 2>&1 | grep -c 'dingtalk'" )
    n = out.read().decode().strip()
    print(f"   钉钉转发成功记录数: {n}")

    ssh.close()
    print("==> 部署完成 ✅")

    # 7. 搜索引擎主动推送
    try:
        cur_dir = os.path.dirname(os.path.abspath(__file__))
        if cur_dir not in sys.path:
            sys.path.insert(0, cur_dir)
        import seo_push
        seo_push.main()
    except Exception as e:
        print(f"   ⚠️ 搜索引擎推送跳过: {e}")


if __name__ == "__main__":
    main()
