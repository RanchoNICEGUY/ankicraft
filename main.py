"""
FastAPI 入口：串通「上传/输入 → 生成 → 质检 → 导出」全流程，挂载前端静态文件。

接口：
- GET  /                     → 前端页面
- GET  /api/health           → 健康检查
- GET  /api/templates        → 模板列表
- POST /api/generate         → 生成卡片（含质检结果）
- POST /api/parse            → 解析上传文件（.txt/.docx/.pdf/.pptx/.xlsx）提取文本
- POST /api/regenerate_card  → 单卡重生成
- POST /api/export           → 导出 .apkg（返回文件）
"""
from pathlib import Path
import os
import re
import time
import tempfile
import base64
import hashlib
import hmac
import asyncio
import threading
import html as _html_mod
import mimetypes
from urllib.parse import quote as _urlquote
# 自托管字体必须以正确 MIME 提供，否则 Chrome/Firefox 会因 MIME 不符拒载 @font-face。
mimetypes.add_type("font/woff2", ".woff2")
from typing import Dict, List, Optional, Union

from fastapi import FastAPI, File, Form, UploadFile, HTTPException, Request, BackgroundTasks
from fastapi.responses import FileResponse, Response, RedirectResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictFloat, StrictInt

from app import config
from app import templates_repo
from app import auth
from app import dictionary
from app import credits
from app.card_generator import generate_cards, mock_cards, generate_cards_stream, build_card_plan
from app.quality_check import check_cards
from app.apkg_builder import build_apkg
from app.doc_parser import parse_file, ParseError
from app import doc_parser
from app.anki_processor import unpack_apkg, retheme_apkg_cards, extract_apkg_media, batch_enhance_cards, _enhance_one_batch, ApkgProcessError
from app import payment
from app import orders
from app import admin
from app import webauthn_auth
from app import logbuf
from app import site_copy
from app import mirror
from app import collections
from app import seo_pages
from app import blog
from app import promos
from app import decks
from app.task_manager import task_manager

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"

# 单次生成允许的最大输入字数（配合长文档智能提炼，提升至 35000 字支持大文档）
MAX_INPUT_CHARS = 35000

# /api/export 的资源保护参数。
# 单次卡片数上限：2026-10-02 从 200 放宽到 5000。
#   原来的 200 会卡住大词表（30 课时 300+ 词）的单牌组导出，强迫用户分批，
#   是产品层面的「限制」而非必要的「保护」。
#   真正的资源保护靠下面两条：限流（30 次/10 分钟）挡「循环刷」，
#   这里保留 5000 的硬上限挡「单次恶意超大请求」（几万张卡的极端输入）。
MAX_EXPORT_CARDS = 5000
# 限流：同一 IP+指纹 10 分钟内最多 30 次导出。
# 正常用户「生成 → 导出 → 改几张 → 再导出」十次以内足够；
# 30 次对脚本刷量则太慢，起不到放大作用。
EXPORT_RATE_LIMIT = 30
EXPORT_RATE_WINDOW = 600.0

# 拆卡方案接口限流（[FIX S-01] 2026-10-08）。
# 为什么必须加：/api/generate/plan 每次都会真实调用一次模型，却既不扣积分，
# 原先也只对**匿名**用户做次数校验 —— 登录用户完全不受约束，可以循环刷。
# 归属本身也要分维度：按账号刷（同一人换 IP）与按 IP 刷（同机器多账号）都要挡。
# 取值 20 次/10 分钟：正常用户一次制卡只调 1 次（且失败会重试几次），
# 20 次是宽裕的；对脚本刷量则足够慢。
PLAN_RATE_LIMIT = 20
PLAN_RATE_WINDOW = 600.0

# 对外推广路径。所有对外发出的链接（邀请、外链推广）都指到这里，
# 它就是工具页本身，不再经过门户页。
# 定义在文件头部而非路由附近，因为邀请链接生成（下面的 /api/invite/me）
# 也要用它，放在使用点之前更安全。
SUB_PATH = "/AI-Anki"

# pending 订单自动补查的节流参数。
# 「打开充值记录」「登录」「3 秒轮询」几条路径都会触发补查，而每次补查都是
# 一次同步的外部 HTTP 调用（timeout=15s）。不节流的话接口会被拖垮。
_PENDING_RESYNC_PER_CALL = 3        # 单次请求最多真查几笔
_PENDING_RESYNC_COOLDOWN = 60       # 同一笔多久之内不重复查（秒）

# 🔴 docs_url / redoc_url / openapi_url 全部关掉：
#   1. /docs 这个路径要让给**私人文稿镜像站**（见文末「镜像站」一节），
#      不关掉的话两者路径冲突，且 FastAPI 的 Swagger 会先命中。
#   2. Swagger 和 openapi.json 会把本站全部接口（含支付、管理、
#      配额调整）原样列出来给人翻。该防的还得靠鉴权本身，
#      但没必要亲手递一份接口清单出去。
app = FastAPI(
    title="Anki 智能卡片平台",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# 进程退出前把 access_log 内存队列里剩余的埋点写完。
# 排水不设这一步的话，容器正常重启会丢掉最后几十秒的访问记录。
import atexit
atexit.register(admin.flush_access_log_on_exit)
atexit.register(admin.flush_event_log_on_exit)  # G-01：events 队列同样兜底


# 规范域（canonical origin）：www 与裸域的权重必须收敛到一处。
# 百度搜索资源平台明确建议使用 www，且百度/Bing 站长平台验证、主动推送
# token 全部绑在 www.lanche.website，所以裸域一律 301 到 www。
# 用 PUBLIC_BASE_URL 而不是写死，是为了本地/预演环境可以换域名。
_CANONICAL_ORIGIN = (
    os.getenv("PUBLIC_BASE_URL") or "https://www.lanche.website"
).rstrip("/")
# 从规范源反推裸域主机名：https://www.lanche.website → lanche.website。
# 只做字符串切分，不引 urllib（本文件其余地方用不到）。
_canonical_host = _CANONICAL_ORIGIN.split("://", 1)[-1].split("/", 1)[0]
_bare_host = _canonical_host[4:] if _canonical_host.startswith("www.") else ""

# 管理后台会话 Cookie 需同时覆盖裸域与 www：Caddy 会把裸域 301 到 www，
# 若 Cookie 只绑单一 host，登录会话在跳转后被浏览器丢弃 → /status 重定向环。
# 仅在规范域带 www 时设 domain（localhost / IP 场景不设，否则浏览器拒绝下发）。
_ADMIN_COOKIE_DOMAIN = ("." + _bare_host) if _bare_host else None


@app.middleware("http")
async def _bare_domain_to_www_middleware(request: Request, call_next):
    """裸域 → www 301（SEO #3）。

    为什么放在应用层而不是 Caddy：
      这条规则随仓库走，部署即生效，不依赖记得手动改服务器配置；
      Caddy 当前把 www 与裸域都反代到本容器（裸域返回 200 就是证据），
      所以在这里按 Host 头跳转可靠。
    只拦截 host 恰好等于裸域的请求；www / localhost / 127.0.0.1 / 容器 IP /
    直接用 IP 健康检查全部原样放行。
    """
    host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower()
    if _bare_host and host == _bare_host:
        # 🔴 子路径门禁的校验端点（/api/admin/gate，Caddy forward_auth 内部调用）
        # 子请求带的是客户端原始 Host（可能是裸域）。这条路径不是面向用户的 SEO
        # 页面，若在此 301，会把 Cookie 跨 host 拐丢、门禁永远拿不到会话 →
        # 登录后陷入 /status 重定向环。故直接放行，不做域名归一。
        if request.url.path.startswith("/api/admin/"):
            return await call_next(request)
        target = _CANONICAL_ORIGIN + request.url.path
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(url=target, status_code=301)
    return await call_next(request)


@app.middleware("http")
async def _access_log_middleware(request: Request, call_next):
    """记录访问埋点（后台统计用）。埋点失败绝不影响主流程。

    注意：这里**不做磁盘 IO**——admin.log_access 只把记录塞进内存队列，
    攒够一批才落库。原因见 app/admin.py 里 _ACCESS_QUEUE 上方的注释。
    """
    response = await call_next(request)
    try:
        # 统一走 _client_ip()：这段逻辑原先在 middleware 里又抄了一份，
        # 抄漏一处就是上面 send-code 那种「取到代理 IP」的静默故障。
        admin.log_access(
            request.url.path, request.method, response.status_code,
            _client_ip(request), request.headers.get("User-Agent") or "",
        )
    except Exception:
        pass
    return response


# ============ 管理后台鉴权：Basic 层已移除（2026-10-11） ============
# 原 S-06 在应用层加了一道 HTTP Basic，作为 /status* 与 /api/admin/* 的第二因子。
# 代价是浏览器会先弹一次**原生**账号密码框，进到网页里还要再登一次 —— 要输两遍。
# 2026-10-11 起移除该层，改为「站点内 WebAuthn（passkey / Touch ID / Face ID）」，
# 见 app/webauthn_auth.py 与下方 /api/admin/webauthn/* 路由。
#
# 移除后的认证链：
#   /status（公开 HTML 壳）
#     → POST /api/admin/login                （账号密码）
#       或 POST /api/admin/webauthn/login/* （passkey / 生物识别）
#     → 拿到 X-Admin-Token → 所有 /api/admin/* 数据接口
# ⚠️ 因此 /status 的 HTML 壳现在是公开的。它只是一张空壳（无任何数据），
#    真正的内容全靠带 token 的接口拉取，所以这一层移除不泄露任何信息。
#    原 _admin_basic_user / _admin_basic_pass / _basic_auth_ok / 中间件一并删除。


def _auth_user(request: Request):
    """从请求头解析登录用户（X-Auth-Token 或 Authorization: Bearer）。"""
    token = request.headers.get("X-Auth-Token") or ""
    if not token:
        authz = request.headers.get("Authorization") or ""
        if authz.startswith("Bearer "):
            token = authz[6:]
    return auth.user_from_token(token)


def _client_ip(request: Request) -> str:
    """取真实客户端 IP（优先反代传来的 X-Forwarded-For 首项）。"""
    ip = request.client.host if request.client else ""
    fwd = request.headers.get("X-Forwarded-For") or ""
    if fwd:
        ip = fwd.split(",")[0].strip()
    return ip or ""


def _client_fingerprint(request: Request) -> str:
    """由请求头拼一个稳定的客户端指纹（弱指纹，用于免登录限次的辅助维度）。

    不是强指纹（浏览器指纹需前端采集 canvas/UA 等），但作为服务端侧
    可独立计算的第二维度已经够用：User-Agent + Accept-Language 已能
    区分绝大多数「同一 IP 背后的不同浏览器/设备」。
    """
    ua = (request.headers.get("User-Agent") or "").strip()
    lang = (request.headers.get("Accept-Language") or "").strip()
    return f"{ua[:180]}|{lang[:80]}"


# ==========================================================================
# 轻量限流：进程内滑动窗口
# --------------------------------------------------------------------------
# 用途界定（很重要，别拿它当「钱」的闸）：
#   ✅ 给**不花钱但烧 CPU/带宽**的匿名接口设闸（如 /api/export 打包）。
#   ❌ 绝不用它替代计费链路的约束 —— 积分扣减必须走 credits/orders 的
#      数据库原子操作（见 app/orders.py 的 _credit_quota(conn=...)）。
#      内存计数器重启即清零、多进程不共享，用它守钱一定会漏。
#
# 为什么可以放内存：web 容器是**单进程 uvicorn**（见 docker-compose.yml），
# 与 _ADMIN_FAILS 同一套前提。若日后扩到多 worker / 多副本，
# 这里必须换成共享存储，否则限流形同虚设 —— 这条写在这里以免被遗忘。
# ==========================================================================
_RATE_BUCKETS: Dict[str, List[float]] = {}
_RATE_MAX_KEYS = 4096          # 防止被大量不同 key 撑爆内存


def _rate_limited(bucket: str, key: str, limit: int, window: float) -> bool:
    """滑动窗口限流。返回 True 表示**已超限，应拒绝**。"""
    now = time.time()
    k = f"{bucket}|{key}"
    hits = [t for t in _RATE_BUCKETS.get(k, []) if now - t < window]
    allowed = len(hits) < limit
    if allowed:
        hits.append(now)
    _RATE_BUCKETS[k] = hits
    if len(_RATE_BUCKETS) > _RATE_MAX_KEYS:
        # 顺手清理已完全过期的桶，避免长期运行后内存单调增长
        for kk in [x for x, v in _RATE_BUCKETS.items()
                   if not v or now - max(v) >= window]:
            _RATE_BUCKETS.pop(kk, None)
    return not allowed


class GenerateRequest(BaseModel):
    text: str
    # qa | vocab | cloze | choice | typein | order | match
    # 后四种是互动题型，必须与模板一一对应（见 app/templates_repo.py）
    card_type: str = "qa"
    count_mode: str = "ai"          # less | ai | more
    detail_mode: str = "brief"      # brief | detailed
    template_id: str = "modern_qa"  # 模板 ID
    instruction: str = ""           # 用户特别备注/指定要求（如文档说明、指定卡片数、严禁偷懒等）
    etymology: bool = False         # 词汇卡是否附带词根词缀拆解（仅 vocab 生效）
    task_id: Optional[str] = None   # 客户端任务追踪标识（用于断线重连与短轮询）


def extract_deck_title(text: str, cards: list = None) -> str:
    """从输入文本或生成的卡片中智能提炼 4~14 字的高清卡包名称。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in lines[:3]:
        cleaned = re.sub(r'^(?:#+|\d+[.、)）]|第[一二三四五六七八九十\d]+[章节讲课回]|【[^】]+】|《[^》]+》|\*+)\s*', '', ln).strip()
        cleaned = re.sub(r'[\r\n\t]+', ' ', cleaned).strip()
        if 4 <= len(cleaned) <= 18 and not re.search(r'[。！？!?]$', cleaned):
            return f"《{cleaned}》"
    if cards and isinstance(cards, list) and len(cards) > 0:
        first = cards[0]
        front = first.get("front", "") or first.get("text", "")
        front_clean = re.sub(r'<[^>]+>', '', front)
        front_clean = re.sub(r'\[\[(?:[^|\]]*\|)?([^\]]+)\]\]', r'\1', front_clean)
        front_clean = re.sub(r'[\r\n\t]+', ' ', front_clean).strip()
        snippet = re.sub(r'[,，。！？!?：:；;（）()].*', '', front_clean).strip()
        if len(snippet) >= 3:
            return f"《{snippet[:14]}》"
    return "《精选记忆卡包》"


class GenerateResponse(BaseModel):
    cards: list
    quality: dict
    mock: bool
    quota: Optional[float] = None   # 扣减后剩余积分（免登录为 None）
    cost: float = 0            # 本次消耗积分
    tokens: int = 0            # 本次消耗 token 数
    anon: bool = False         # 是否免登录试用（前端据此引导注册认领）
    deck_title: str = ""       # 智能推导的卡包主题名


class RegenerateRequest(BaseModel):
    card: dict          # 原卡片内容
    card_type: str = "qa"        # qa | vocab | cloze
    detail_mode: str = "brief"   # brief | detailed
    instruction: str = ""        # 修改诉求：更简练/更详细/换个问法（可选）
    context: str = ""            # 上下文（原始文本片段，可选）
    # 仅接受数字。省略沿用原价，显式传空值、布尔值、数字字符串均拒绝。
    max_charge: Union[StrictInt, StrictFloat] = Field(default_factory=lambda: float(auth.REGEN_PRICE))


class ExportRequest(BaseModel):
    cards: list
    deck_name: str = "AI 生成卡片"
    template_id: str = "modern_qa"


class SaveDeckRequest(BaseModel):
    title: str = "未命名卡包"
    cards: list
    card_type: str = "qa"
    template_id: str = "modern_qa"


class PayCreateRequest(BaseModel):
    product: str          # coupon9.9 | subscribe25


class PayQueryRequest(BaseModel):
    out_order_id: str


class RedeemRequest(BaseModel):
    card_key: str


@app.get("/api/health")
def health():
    return {"status": "ok", "mock_mode": config.mock_mode()}


@app.get("/api/templates")
def list_templates():
    return {"templates": templates_repo.list_templates()}


@app.post("/api/parse")
async def parse_upload(file: UploadFile = File(...)):
    """解析上传的 .txt / .docx / .pdf / .pptx / .xlsx 文件，返回提取的文本。

    🔴 大小限制必须**边读边判**（2026-09-23 修）
    旧写法是 `data = await file.read()` 再交给 parse_file 判长度 ——
    也就是说校验发生在「整个上传体已经被读进内存」之后，形同虚设：
    上传 1GB 文件时进程内存会先被吃满，才轮到那句「文件超过 15MB 限制」。
    现在分块读，累计一超标立刻中断返回 400，最多只占 MAX_UPLOAD_BYTES 内存。
    """
    chunks = []
    total = 0
    while True:
        chunk = await file.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > doc_parser.MAX_FILE_SIZE:
            raise HTTPException(
                status_code=400,
                detail=f"文件超过 {doc_parser.MAX_FILE_SIZE // 1024 // 1024}MB 限制",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    try:
        text = parse_file(file.filename or "", data)
    except ParseError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"text": text, "filename": file.filename, "length": len(text)}


@app.post("/api/generate", response_model=GenerateResponse)
def generate(req: GenerateRequest, request: Request):
    user = _auth_user(request)

    # ---- 输入校验：限制单次文本长度 --------------------------------------
    # 为什么必须限制：text 是裸 str，无上限时用户可塞任意长度，
    # 单次调用的 token 消耗就由别人掌控（可用来刷爆 API 额度）。
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请先粘贴要处理的内容")
    if len(text) > MAX_INPUT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"内容太长啦：单次最多 {MAX_INPUT_CHARS} 字，当前 {len(text)} 字。"
                   f"建议分几次生成，效果也更好。",
        )

    # ---- 免登录体验前置（Aha Moment）-------------------------------------
    # 未登录用户允许免费生成一次（IP + 指纹双重限次），看到精美卡片后
    # 再在「导出」环节引导注册认领。这是把「强制门禁」改成「成果已在眼前，
    # 只差一步认领」的关键。
    is_anon = user is None
    anon_ip = ""
    anon_fp = ""
    if is_anon:
        anon_ip = _client_ip(request)
        anon_fp = _client_fingerprint(request)
        allowed, msg = auth.anon_can_trial(anon_ip, anon_fp)
        if not allowed:
            raise HTTPException(status_code=401, detail=msg)

    # 模拟模式：不调 AI，用内置示例卡片，跑通流程不花钱
    if config.mock_mode():
        # 示例卡由 card_generator.mock_cards() 统一产出，并且**过一遍真实路径的
        # 归一化**。老实现把只含 front/back 的示例卡写死在这里，
        # 结果选「互动·选择题」时前端拿不到 Options 字段，渲染出一张**空选项卡**
        # （实测 ix-opt 数量 = 0）—— 而 mock 正是文档里「不花钱跑通全流程」的
        # 入口，它失真等于把「跑通了」这句话变成假的。
        cards = mock_cards(req.card_type)
        quality = check_cards(cards)
        quota = user["quota"] if user else 100.0
        deck_title = extract_deck_title(text, cards)
        return GenerateResponse(cards=cards, quality=quality, mock=True,
                                quota=quota, cost=0, tokens=0,
                                anon=is_anon, deck_title=deck_title)

    # ---- 预扣算力（必须在调用 AI **之前**）--------------------------------
    # 顺序至关重要。原先的实现是「先调 AI → 再算钱 → 最后扣」，结果是：
    # 余额为 0 甚至为负的用户依然能触发真实 API 调用，钱已经花掉了，
    # 扣成负数只是记账结果，止损是零。
    # 现在改为「预估 → 原子预扣 → 调 AI → 按实际冲正」。
    # 免登录用户**不预扣**（没账号可扣），但受上面的双重限次保护。
    reserve = max(
        credits.estimate_request_credits(text, req.count_mode, req.detail_mode, req.instruction),
        credits.estimate_min_reserve(),
    )
    if not is_anon:
        try:
            auth.reserve_quota(user["email"], reserve)
        except auth.InsufficientQuota as e:
            raise HTTPException(status_code=402, detail=str(e))

    # ---- 调用 AI ----------------------------------------------------------
    try:
        cards, total_tokens = generate_cards(
            text=text,
            card_type=req.card_type,
            count_mode=req.count_mode,
            detail_mode=req.detail_mode,
            instruction=req.instruction,
            etymology=req.etymology,
        )
    except Exception:
        # AI 调用失败 → 原路退还预扣，绝不能因为上游故障让用户白掉积分
        if not is_anon:
            auth.refund_quota(user["email"], reserve)
        logbuf.push("ERROR", f"生成失败已退还预扣 {reserve:g} 积分：{user['email'] if user else '匿名'}",
                    source="generate")
        raise

    quality = check_cards(cards)

    # ---- 空结果必须退款 ----------------------------------------------------
    # generate_cards 在模型返回的 JSON 解析失败时会返回 ([], tokens) 而不是抛异常，
    # 所以「调用成功但一张卡都没产出」会走到下面按 token 全额结算的分支：
    # 用户看到「未能拆解出有效知识点」，但积分照扣。
    # 这里显式转成异常，复用上面那条 refund 路径（不含这条分支时，只有真的
    # 抛异常的失败才会退钱，空结果是最容易漏掉的一种「失败」）。
    if not cards:
        if not is_anon:
            auth.refund_quota(user["email"], reserve)
        logbuf.push("WARN",
                    f"生成结果为空已退还预扣 {reserve:g} 积分："
                    f"{user['email'] if user else '匿名'}",
                    source="generate")
        raise HTTPException(
            status_code=422,
            detail="未能从这段内容里拆解出有效知识点，已退还本次预扣积分。"
                   "可以换一段表述更完整的材料再试。",
        )

    deck_title = extract_deck_title(text, cards)

    # ---- 免登录：生成成功才记录一次试用额度 -----------------------------
    if is_anon:
        auth.anon_record_trial(anon_ip, anon_fp)
        admin.log_generate("(匿名试用)", len(cards), total_tokens, 0, req.card_type)
        return GenerateResponse(cards=cards, quality=quality, mock=False,
                                quota=None, cost=0, tokens=total_tokens,
                                anon=True, deck_title=deck_title)

    # ---- 按实际 token 结算（多退少补）-------------------------------------
    cost = credits.tokens_to_credits(total_tokens)
    quota_left = auth.settle_quota(user["email"], reserve, cost)

    # 埋点：记录本次生成（后台统计用）
    admin.log_generate(user["email"], len(cards), total_tokens, cost, req.card_type)

    return GenerateResponse(cards=cards, quality=quality, mock=False,
                            quota=quota_left, cost=cost, tokens=total_tokens,
                            anon=False, deck_title=deck_title)


@app.post("/api/generate/plan")
async def generate_plan(req: GenerateRequest, request: Request):
    """
    生成前拆卡方案（用户确认环节的第一步）。

    让 AI 先「读懂」材料，吐出：材料类型判断 + 计划卡数 + 考点清单 +
    2~3 张样例卡。用户看样例满意后再调 /api/generate/stream 全量生成，
    把「猜错用户意图」的废卡挡在成本最低的位置。

    这个端点**不扣算力**（只做一次轻量规划，样例不落地），
    但为了防刷，仍做匿名试用次数校验。

    [FIX S-01] 2026-10-08：匿名校验只覆盖了未登录用户，登录用户可循环刷。
    现补一道按「账号 + IP」的限流，两种维度都要挡：
      · 按账号 —— 同一个人换 IP 继续刷；
      · 按 IP   —— 同一台机器开多个账号刷。
    """
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请先粘贴要处理的内容")
    if len(text) > MAX_INPUT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"内容太长啦：单次最多 {MAX_INPUT_CHARS} 字，当前 {len(text)} 字。",
        )

    user = _auth_user(request)
    is_anon = user is None
    ip = _client_ip(request)
    if is_anon:
        allowed, msg = auth.anon_can_trial(ip, _client_fingerprint(request))
        if not allowed:
            raise HTTPException(status_code=401, detail=msg)

    # [FIX S-01] 防刷闸：账号维度与 IP 维度各限一次。
    # 与 /api/export 同理，这里只加闸门、不加门禁——正常路径必须畅通。
    rl_subject = user["email"] if user else f"anon|{_client_fingerprint(request)[:60]}"
    if _rate_limited("plan", rl_subject, PLAN_RATE_LIMIT, PLAN_RATE_WINDOW) \
            or _rate_limited("plan_ip", ip, PLAN_RATE_LIMIT * 2, PLAN_RATE_WINDOW):
        raise HTTPException(
            status_code=429,
            detail="方案预览请求太频繁了，请稍等一会儿再试",
        )

    plan = build_card_plan(
        text=text,
        card_type=req.card_type,
        count_mode=req.count_mode,
        instruction=req.instruction,
    )
    if plan is None:
        # 规划失败不阻塞主流程，前端回退到直接生成
        return {"ok": False, "message": "方案生成失败，可直接开始制卡"}

    return {"ok": True, "plan": plan}


@app.post("/api/generate/stream")
async def generate_stream(req: GenerateRequest, request: Request):
    """
    真实进度流式生成接口（Server-Sent Events）。
    让大文件制卡、长篇讲义拆分拥有真实的每一步进展反馈与百分比推进，
    并在最后返回完整的 cards、quality、deck_title。
    """
    user = _auth_user(request)
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请先粘贴要处理的内容")
    if len(text) > MAX_INPUT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"内容太长啦：单次最多 {MAX_INPUT_CHARS} 字，当前 {len(text)} 字。",
        )

    is_anon = user is None
    anon_ip = ""
    anon_fp = ""
    if is_anon:
        anon_ip = _client_ip(request)
        anon_fp = _client_fingerprint(request)
        allowed, msg = auth.anon_can_trial(anon_ip, anon_fp)
        if not allowed:
            raise HTTPException(status_code=401, detail=msg)

    # 预扣算力（免登录不扣）
    reserve = max(credits.estimate_request_credits(text, req.count_mode, req.detail_mode, req.instruction),
                  credits.estimate_min_reserve())
    if not is_anon:
        try:
            auth.reserve_quota(user["email"], reserve)
        except auth.InsufficientQuota as e:
            raise HTTPException(status_code=402, detail=str(e))

    import json
    import queue
    import threading

    task = task_manager.create_task(
        task_id=req.task_id,
        user_email=user["email"] if user else None,
        is_anon=is_anon,
        reserve=reserve,
        ip=anon_ip,
        fp=anon_fp,
    )
    task_id = task.task_id

    # 线程安全的事件通信队列
    event_q: queue.Queue = queue.Queue()

    def background_worker():
        """后台独立执行线程：完全不受客户端网络断连/切后台/GeneratorExit 影响！"""
        last_cards = []
        total_tokens = 0
        try:
            for step_event in generate_cards_stream(
                text=text,
                card_type=req.card_type,
                count_mode=req.count_mode,
                detail_mode=req.detail_mode,
                instruction=req.instruction,
                etymology=req.etymology,
            ):
                step_event["task_id"] = task_id
                step = step_event.get("step")

                if step == "pilot_start":
                    task_manager.update_progress(task_id, step_event.get("percent", 8), step_event.get("message", ""))
                elif step == "pilot_done":
                    task_manager.update_progress(task_id, step_event.get("percent", 20), step_event.get("message", ""), pilot=step_event.get("pilot"))
                elif step == "worker_done":
                    task_manager.update_progress(task_id, step_event.get("percent", 50), step_event.get("message", ""), worker_event=step_event)
                elif step == "quality":
                    task_manager.update_progress(task_id, step_event.get("percent", 94), step_event.get("message", ""))
                elif step == "done":
                    last_cards = step_event.get("cards", [])
                    total_tokens = step_event.get("tokens", 0)
                    deck_title = extract_deck_title(text, last_cards)
                    quality = check_cards(last_cards)

                    if is_anon:
                        auth.anon_record_trial(anon_ip, anon_fp)
                        admin.log_generate("(匿名试用)", len(last_cards), total_tokens, 0, req.card_type)
                        quota_left = None
                        cost = 0
                    elif not last_cards:
                        # 🔴 空结果退款（与同步 /api/generate 对齐）：模型调用成功但
                        #    一张卡都没拆出来，绝不能照扣积分。流式路径原先漏了这层，
                        #    用户「未能拆解出有效知识点」却白掉余额。
                        quota_left = auth.refund_quota(user["email"], reserve)
                        cost = 0
                    else:
                        cost = credits.tokens_to_credits(total_tokens)
                        quota_left = auth.settle_quota(user["email"], reserve, cost)
                        admin.log_generate(user["email"], len(last_cards), total_tokens, cost, req.card_type)

                    # G-01：生成完成埋点（漏斗核心节点之一）
                    try:
                        admin.log_event(
                            name="generate_done",
                            email="" if is_anon else user["email"],
                            ip=anon_ip if is_anon else "",
                            props={"cards": len(last_cards), "tokens": total_tokens,
                                   "card_type": req.card_type,
                                   "model": step_event.get("model", "")},
                        )
                    except Exception:
                        pass

                    step_event["deck_title"] = deck_title
                    step_event["quality"] = quality
                    step_event["quota"] = quota_left
                    step_event["cost"] = cost

                    # 标记任务圆满完工（锁定结算状态）
                    task_manager.mark_done(task_id, last_cards, total_tokens, deck_title, quality, quota_left, cost)

                event_q.put(step_event)

            # ===== 语义质检抽查：剥离到独立线程，绝不阻塞流关闭 =====
            # 原实现在此处同步执行 semantic_audit（串行抽 15 张卡 × LLM），
            # 会拖住 event_q.put(None) —— done 事件已到但流迟迟不关，
            # 前端若等流关闭才渲染就会被白拖 20~30 秒（线上实测 quality→done 间隔 23.88s）。
            # 改为独立 daemon 线程：done 立即关流，质检结果单独下发、不影响主链路。
            if last_cards:
                def _audit_worker(cards_snapshot, source_text):
                    try:
                        from app.semantic_audit import semantic_audit
                        audit = semantic_audit(cards_snapshot, source_text)
                        if audit and audit.get("flagged"):
                            event_q.put({
                                "step": "audit",
                                "percent": 100,
                                "task_id": task_id,
                                "checked": audit["checked"],
                                "flagged": audit["flagged"],
                                "message": f"质量复查发现 {len(audit['flagged'])} 张卡可能有问题，可一键重生成",
                            })
                    except Exception:
                        # 语义质检失败绝不阻塞主流程，静默跳过
                        pass

                audit_thread = threading.Thread(
                    target=_audit_worker,
                    args=(list(last_cards), text),
                    daemon=True,
                    name=f"semantic-audit-{task_id}",
                )
                audit_thread.start()

            event_q.put(None)
        except Exception as e:
            if not is_anon and not task.settled:
                auth.refund_quota(user["email"], reserve)
            task_manager.mark_error(task_id, str(e))
            err_payload = {"step": "error", "percent": 0, "message": f"生成失败：{e}", "task_id": task_id}
            event_q.put(err_payload)
            event_q.put(None)

    # 启动后台守护工作线程
    worker_thread = threading.Thread(target=background_worker, daemon=True)
    worker_thread.start()

    async def event_generator():
        try:
            while True:
                try:
                    ev = event_q.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.08)
                    continue

                if ev is None:
                    break
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except (GeneratorExit, asyncio.CancelledError):
            # 客户端连接意外断开（切后台、弱网断流）
            # 后台线程已在独立运转并将结果安全落盘至 task_manager
            pass
        except Exception:
            pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Task-ID": task_id,
        }
    )


@app.get("/api/generate/task/{task_id}")
def get_generate_task(task_id: str):
    """
    短轮询/断线恢复取卡接口。
    客户端在 SSE 断开或移动端切回前台后，根据 task_id 轮询最新进度与产出的全量卡片。
    """
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return task.to_dict()


@app.post("/api/apkg/unpack")
async def api_apkg_unpack(file: UploadFile = File(...)):
    """逆向解析上传的旧 .apkg 文件，提取其卡片列表与概要。"""
    chunks = []
    total = 0
    while True:
        chunk = await file.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > doc_parser.MAX_FILE_SIZE:
            raise HTTPException(status_code=400, detail="卡包大小超过限制")
        chunks.append(chunk)

    data = b"".join(chunks)
    try:
        cards = unpack_apkg(data)
    except ApkgProcessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "filename": file.filename,
        "total": len(cards),
        "cards": cards[:50],
        "sample": cards[0] if cards else None,
    }


@app.post("/api/apkg/retheme")
async def api_apkg_retheme(
    request: Request,
    file: UploadFile = File(...),
    template_id: str = Form("modern_qa"),
    deck_name: str = Form("翻新卡包"),
):
    """零算力极速换皮肤：上传旧 .apkg，换上新模板直接输出新 .apkg 文件。

    🔴 鉴权（2026-10-17 补）：旧实现零鉴权零扣费，匿名可无限调用。
    换肤虽零 LLM 成本，但仍属「处理用户卡包并打包导出」的重资源动作，
    与 /api/export 对齐收紧：登录 + 畅学会员（VIP）专属，不另扣积分。
    """
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录后使用卡包换肤")
    if not user.get("vip_active"):
        raise HTTPException(
            status_code=402,
            detail="卡包换肤是会员专享功能，开通会员后即可使用。",
        )
    chunks = []
    total = 0
    while True:
        chunk = await file.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > doc_parser.MAX_FILE_SIZE:
            raise HTTPException(status_code=400, detail="卡包大小超过限制")
        chunks.append(chunk)

    data = b"".join(chunks)
    try:
        cards = unpack_apkg(data)
    except ApkgProcessError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # 媒体迁移：把老卡包里的图片/音频一并带进新卡包（否则换肤后媒体全丢）。
    # 提取到临时目录，打包完成后即清理（媒体已并入 .apkg）。
    with tempfile.TemporaryDirectory(prefix="retheme_media_") as media_dir:
        media_files = extract_apkg_media(data, media_dir)
        try:
            apkg_path, count = retheme_apkg_cards(
                cards, target_template=template_id, deck_name=deck_name,
                media_files=media_files,
            )
        except ApkgProcessError as e:
            raise HTTPException(status_code=400, detail=str(e))

    clean_name = f"{deck_name}_{template_id}.apkg"
    return FileResponse(
        apkg_path,
        media_type="application/octet-stream",
        filename=clean_name,
        background=_DeleteAfterSend(apkg_path),
    )


@app.post("/api/apkg/enhance")
async def api_apkg_enhance(
    request: Request,
    file: UploadFile = File(...),
    template_id: str = Form("modern_qa"),
    deck_name: str = Form("助记强化翻新卡包"),
):
    """老卡包 AI 智能助记强化（VIP 专享 · 流式进度）。

    🔴 鉴权（2026-09-28 补）：这是**真实调用 LLM 的付费能力**，定价页宣传为
    「VIP 难啃助记模式」。旧实现零鉴权零计费——匿名可无限白嫖模型。
    现在改为：非登录 401；非 VIP 返回 402 + 明确的「请开通会员」引导。
    VIP 专属不另扣积分。

    流式：上传 .apkg → 解析 → 分批强化（每批 15 张，逐批推真实进度）→
    完成后返回强化后的卡片数据，由前端复用 /api/export 打包下载。
    """
    import json as _json

    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录后使用助记强化")
    if not user.get("vip_active"):
        raise HTTPException(
            status_code=402,
            detail="AI 助记强化是会员专享功能，开通会员后即可使用。",
        )

    chunks = []
    total = 0
    while True:
        chunk = await file.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > doc_parser.MAX_FILE_SIZE:
            raise HTTPException(status_code=400, detail="卡包大小超过限制")
        chunks.append(chunk)

    data = b"".join(chunks)

    try:
        cards = unpack_apkg(data)
    except ApkgProcessError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not cards:
        raise HTTPException(status_code=400, detail="卡包内没有可强化的卡片")

    async def event_generator():
        yield f"data: {_json.dumps({'step': 'parsed', 'percent': 8, 'total': len(cards)}, ensure_ascii=False)}\n\n"

        # 逐批强化放到线程池执行（_enhance_one_batch 见顶部 import）：
        # 它内部是同步 LLM 网络调用，若直接在 async 事件循环里串行迭代会阻塞
        # 整个事件循环（单进程 uvicorn 下其他请求全卡住）。
        # 用 run_in_threadpool 把阻塞部分甩到线程池，事件循环保持响应。
        import asyncio
        from fastapi.concurrency import run_in_threadpool

        batch_size = 15
        total_batches = (len(cards) + batch_size - 1) // batch_size
        all_enhanced = []
        total_enhanced = 0
        try:
            for b in range(total_batches):
                start = b * batch_size
                end = min(start + batch_size, len(cards))
                chunk = cards[start:end]
                enhanced_chunk, n = await run_in_threadpool(_enhance_one_batch, chunk)
                all_enhanced.extend(enhanced_chunk)
                total_enhanced += n
                percent = 8 + int(84 * (end / max(1, len(cards))))
                yield f"data: {_json.dumps({'step': 'enhancing', 'percent': percent, 'batch': b + 1, 'total_batches': total_batches, 'cards_done': end, 'cards_total': len(cards), 'cumulative_enhanced': total_enhanced}, ensure_ascii=False)}\n\n"

            yield f"data: {_json.dumps({'step': 'done', 'percent': 100, 'cards': all_enhanced, 'enhanced': total_enhanced, 'total': len(cards)}, ensure_ascii=False)}\n\n"
        except Exception as e:
            yield f"data: {_json.dumps({'step': 'error', 'percent': 0, 'message': f'助记强化失败：{e}'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _study_fields(card: dict, kind: str) -> tuple:
    """只比较会显示的学习内容。选择题的随机排列不能单独算一次改进。"""
    fields = ["front", "back"]
    if kind == "vocab":
        fields.append("example")
    values = tuple(" ".join(str(card.get(key) or "").split()) for key in fields)
    field = {"choice": "options", "match": "pairs", "order": "items"}.get(kind)
    if not field:
        return values
    rows = [row.strip() for row in str(card.get(field) or "").splitlines() if row.strip()]
    if kind == "choice":
        rows = [re.sub(r"^\*\s*", "*", row) for row in rows]
    elif kind == "match":
        rows = [re.sub(r"\s*::\s*", "::", row) for row in rows]
    return values + tuple(rows if kind == "order" else sorted(rows))


@app.post("/api/regenerate_card")
def regenerate_card(req: RegenerateRequest, request: Request):
    """每账号累计前五次免费。已确认免费的本次请求不会自动转为收费。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录后再使用重修功能")

    email = user["email"]
    import json
    from app.card_generator import regen_format_spec, merge_regenerated
    from app.llm_client import generate as llm_generate

    card = req.card
    ctype = req.card_type or card.get("type", "qa")
    instruction = req.instruction or "保持原意，优化表达"

    # 互动题型的结构化数据必须一并喂给模型，否则它只会重写题干，
    # 而模型看不到的 options/items/pairs 会在合并时被"保留原样"——
    # 结果就是「题干换了、选项还是旧的」，题干和选项对不上，比不改还糟。
    extra = ""
    if ctype == "choice":
        extra = "原选项（行首 * 是当前标注的正确项）：\n%s\n" % card.get("options", "")
    elif ctype == "order":
        extra = "原条目（按正确顺序）：\n%s\n" % card.get("items", "")
    elif ctype == "match":
        extra = "原配对：\n%s\n" % card.get("pairs", "")
    elif ctype == "typein":
        extra = "原句子里 [[...]] 包起来的是挖空答案。\n"

    messages = [{
        "role": "system",
        "content": "你是 Anki 卡片专家，精通「最小信息量」原则。只输出 JSON，不要解释。",
    }, {
        "role": "user",
        "content": (
            f"请根据诉求重新生成这张 Anki 卡片。\n"
            f"卡片类型：{ctype}\n"
            f"原正面：{card.get('front', '')}\n"
            f"原背面：{card.get('back', '')}\n"
            f"原例句：{card.get('example', '')}\n"
            f"{extra}"
            f"修改诉求：{instruction}\n"
            f"上下文参考：{req.context}\n\n"
            f"{regen_format_spec(ctype)}"
        ),
    }]

    max_charge = req.max_charge
    if max_charge not in (0.0, auth.REGEN_PRICE):
        raise HTTPException(status_code=422, detail="请核对本次允许的最高费用。")
    changed = "免费重修次数已变化。本次未扣积分，请核对费用后再决定是否重修。"
    try:
        entry_id, charged, free_left = auth.claim_regen(email, max_charge=max_charge)
    except auth.RegenPriceChanged:
        raise HTTPException(status_code=409, detail=changed) from None
    except auth.InsufficientQuota:
        raise HTTPException(
            status_code=402,
            detail=("免费重修次数已用完，继续重修每次消耗 %g 积分。"
                    "当前积分不足，请先充值" % auth.REGEN_PRICE),
        ) from None
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="暂时无法确认重修记录，尚未请求模型，请先核对次数和余额。",
        ) from None

    try:
        raw = llm_generate(messages, max_tokens=800, temperature=0.4)
        new_card = json.loads(raw.strip().strip("`").removeprefix("json").strip())
        if not isinstance(new_card, dict) or not new_card:
            raise ValueError("未获得可用的重修内容")
        if any(key in new_card and not isinstance(new_card[key], str)
               for key in ("front", "back", "example")):
            raise ValueError("卡片字段格式错误")
        result_card = merge_regenerated(card, ctype, new_card)
        if not isinstance(result_card, dict) or _study_fields(result_card, ctype) == _study_fields(card, ctype):
            raise ValueError("未获得有效的卡片改动")
        quality = check_cards([{**result_card, "type": ctype}])
        if quality["failed"]:
            raise ValueError("重修内容未通过检查")
    except Exception:
        if charged:
            try:
                auth.release_paid_regen(email, entry_id, charged)
            except Exception:
                raise HTTPException(
                    status_code=503,
                    detail="重修未完成，积分恢复情况未确认。请联系人工核对，请勿重复提交。",
                ) from None
        raise HTTPException(
            status_code=500,
            detail="重修未完成，本次未消耗免费次数或积分。",
        ) from None

    if not charged:
        try:
            _, _, free_left = auth.claim_regen(email, commit_free=True)
        except auth.RegenPriceChanged:
            raise HTTPException(status_code=409, detail=changed) from None
        except Exception:
            raise HTTPException(
                status_code=503,
                detail="免费重修记录未确认，本次未扣积分，请先核对次数。",
            ) from None

    return {"card": result_card, "quality": quality,
            "charged": charged, "free_left": free_left}


def _unlink_quiet(path: str) -> None:
    """尽最大努力删文件；失败绝不影响已经发出去的响应。"""
    try:
        os.unlink(path)
    except OSError:
        pass


# 为什么要单独包一层而不是直接用 BackgroundTask：
#   FastAPI 的 `BackgroundTasks`（复数）是「收集器」，把它当 background 传进去
#   不会执行任何东西；真正能跑的是 starlette 的 `BackgroundTask`（单数）。
#   这里显式写一个可调用的延迟删除，语义清楚，也不容易被后人误改。
class _DeleteAfterSend:
    """响应体发送完毕后删除临时 .apkg。

    为什么必须删：导出文件名只带秒级时间戳，同一秒内的两个请求会写到同一路径
    互相覆盖（A 用户可能拿到 B 用户的卡组）；而且 data/ 目录只增不减，
    长期会把磁盘占满。发送后立即删除，两个问题一起解决。
    """

    def __init__(self, path: str):
        self.path = path

    async def __call__(self) -> None:
        _unlink_quiet(self.path)


@app.post("/api/export")
def export(req: ExportRequest, request: Request):
    # 入口做元素类型校验：req.cards 只是裸 list，若不校验，
    # 传 [1,"a",null] 会让 apkg_builder 里的 card.get(...) 抛 AttributeError → 500。
    if not req.cards or not all(isinstance(c, dict) for c in req.cards):
        raise HTTPException(status_code=400, detail="卡片数据格式不正确，无法导出")

    # ---- 门禁：导出必须登录（2026-10-11 起） ------------------------------
    # 产品口径改为「不注册也能生成，导出 .apkg 要注册」：
    #   生成 → 免登录可试（/api/generate 有匿名试用闸门，见 anon_can_trial）
    #   导出 → 需要账号（成果落到自己的账号里，也顺便完成一次自然注册）
    # 🔴 必须在**服务端**拦，不能只在按钮上做提示：前端拦截只是体验，
    #    接口裸奔时任何人循环打它就能白拿 .apkg，注册这道门形同虚设。
    user = _auth_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="导出 .apkg 需要先注册/登录账号（生成卡片不用）。"
                   "注册即赠 100 积分，卡片可以直接存进「我的卡包」。",
        )

    # ---- 资源保护 --------------------------------------------------------
    # 已登录用户仍要限流：这个接口会跑 build_apkg（纯 CPU 打包 + 写临时文件），
    # 既不花钱但能耗死机器，属于「不花钱但烧 CPU」的那类缺口。
    if len(req.cards) > MAX_EXPORT_CARDS:
        raise HTTPException(
            status_code=400,
            detail=f"单次最多导出 {MAX_EXPORT_CARDS} 张卡片，当前 {len(req.cards)} 张。"
                   f"建议按主题分批导出成多个牌组。",
        )
    rl_key = f"{_client_ip(request)}|{_client_fingerprint(request)[:60]}"
    if _rate_limited("export", rl_key, EXPORT_RATE_LIMIT, EXPORT_RATE_WINDOW):
        raise HTTPException(status_code=429,
                            detail="导出太频繁了，请稍等一会儿再试")

    try:
        filepath = build_apkg(
            req.cards, deck_name=req.deck_name,
            output_dir=str(DATA_DIR), template_id=req.template_id,
        )
    except Exception as e:                          # noqa: BLE001
        logbuf.push("ERROR", "导出 .apkg 失败：%s: %s" % (type(e).__name__, e),
                    source="export")
        raise HTTPException(status_code=500, detail="打包失败，请稍后重试")

    raw_name = (req.deck_name or "Anki记忆卡包").strip()
    clean_name = re.sub(r'[/\\:*?"<>|\r\n\t]+', '_', raw_name).strip()
    if not clean_name:
        clean_name = "Anki记忆卡包"
    if not clean_name.endswith(".apkg"):
        clean_name += ".apkg"

    # G-01：导出成功埋点
    try:
        admin.log_event(
            name="export_done",
            email=user["email"],
            ip=_client_ip(request),
            props={"cards": len(req.cards), "template_id": req.template_id or "",
                   "source": "fresh"},
        )
    except Exception:
        pass

    return FileResponse(filepath, media_type="application/octet-stream",
                        filename=clean_name,
                        background=_DeleteAfterSend(filepath))


# ============ 用户卡包库（保存 / 回看 / 重导出） ============

@app.post("/api/decks/save")
def save_deck(req: SaveDeckRequest, request: Request):
    """保存当前生成的卡包。需登录。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录再保存卡包")
    if not req.cards or not all(isinstance(c, dict) for c in req.cards):
        raise HTTPException(status_code=400, detail="卡片数据格式不正确")

    try:
        record = decks.save_deck(
            email=user["email"],
            title=req.title,
            cards=req.cards,
            card_type=req.card_type,
            template_id=req.template_id,
            is_vip=bool(user.get("vip_active")),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    limit = decks.limit_for(bool(user.get("vip_active")))
    used = decks.count_for(user["email"])
    return {"ok": True, "deck": record, "used": used, "limit": limit}


@app.get("/api/decks")
def list_decks(request: Request):
    """列出我的卡包（元数据，不含卡片正文）。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    decks_list = decks.list_decks(user["email"])
    limit = decks.limit_for(bool(user.get("vip_active")))
    return {"ok": True, "decks": decks_list, "used": len(decks_list), "limit": limit}


@app.get("/api/decks/{deck_id}")
def get_deck(deck_id: int, request: Request):
    """取单个卡包（含卡片正文）。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    deck = decks.get_deck(user["email"], deck_id)
    if deck is None:
        raise HTTPException(status_code=404, detail="卡包不存在")
    return {"ok": True, "deck": deck}


@app.delete("/api/decks/{deck_id}")
def delete_deck(deck_id: int, request: Request):
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    if not decks.delete_deck(user["email"], deck_id):
        raise HTTPException(status_code=404, detail="卡包不存在")
    return {"ok": True}


@app.post("/api/decks/{deck_id}/export")
def export_deck(deck_id: int, request: Request):
    """从已保存的卡包重新导出 .apkg（套用当前最新模板 CSS）。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    deck = decks.get_deck(user["email"], deck_id)
    if deck is None:
        raise HTTPException(status_code=404, detail="卡包不存在")

    cards = deck.get("cards", [])
    if not cards:
        raise HTTPException(status_code=400, detail="卡包为空")

    if len(cards) > MAX_EXPORT_CARDS:
        raise HTTPException(
            status_code=400,
            detail=f"单次最多导出 {MAX_EXPORT_CARDS} 张卡片，当前 {len(cards)} 张。",
        )

    rl_key = f"{_client_ip(request)}|{_client_fingerprint(request)[:60]}"
    if _rate_limited("export", rl_key, EXPORT_RATE_LIMIT, EXPORT_RATE_WINDOW):
        raise HTTPException(status_code=429, detail="导出太频繁了，请稍等一会儿再试")

    template_id = deck.get("template_id") or "modern_qa"
    try:
        filepath = build_apkg(
            cards, deck_name=deck.get("title", "Anki记忆卡包"),
            output_dir=str(DATA_DIR), template_id=template_id,
        )
    except Exception as e:  # noqa: BLE001
        logbuf.push("ERROR", "卡包重导出失败：%s: %s" % (type(e).__name__, e),
                    source="deck_export")
        raise HTTPException(status_code=500, detail="打包失败，请稍后重试")

    clean_name = re.sub(r'[/\\:*?"<>|\r\n\t]+', '_', deck.get("title", "Anki记忆卡包")).strip()
    if not clean_name:
        clean_name = "Anki记忆卡包"
    if not clean_name.endswith(".apkg"):
        clean_name += ".apkg"

    return FileResponse(filepath, media_type="application/octet-stream",
                        filename=clean_name,
                        background=_DeleteAfterSend(filepath))


# ============ 支付与充值（面包多 mbd.pub） ============

# ============ B-05：导出 .apkg 孤儿文件清扫 ============
# 正常链路里响应发送完会 _DeleteAfterSend 删掉文件；但进程被重启/杀死、
# 请求中途断连时，anki-cards-*.apkg 会永久残留在 data/（容器重建才消失）。
# 策略：启动先扫一次 + 守护线程每 6 小时扫一次，删 mtime 超过 24h 的。
# 24h 阈值保证：正在下载/排队的文件（最多几分钟寿命）永远不会被误删。
_APKG_MAX_AGE = 24 * 3600
_APKG_SWEEP_INTERVAL = 6 * 3600


def _cleanup_old_apkg(max_age: int = _APKG_MAX_AGE) -> int:
    """删除 data/ 下超过 max_age 秒的 anki-cards-*.apkg，返回删除数量。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    cutoff = time.time() - max_age
    removed = 0
    for p in DATA_DIR.glob("anki-cards-*.apkg"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            # 单个文件删不掉（权限/正好被移动）不应中断整轮清扫
            continue
    return removed


def _apkg_sweeper_loop() -> None:
    while True:
        time.sleep(_APKG_SWEEP_INTERVAL)
        try:
            n = _cleanup_old_apkg()
            if n:
                logbuf.push("INFO", f"定时清扫：删除 {n} 个超过 24 小时的 .apkg 残留文件", source="server")
        except Exception:
            # 清扫是后台保健动作，任何异常都不能影响主进程
            pass


@app.on_event("startup")
def _init_orders():
    logbuf.install_log_capture()

    # B-02：先切 WAL 再建表/开服务，让首批写入就走 WAL（否则要等重启）
    try:
        wal_mode = config.enable_wal()
        logbuf.push("INFO", f"SQLite journal_mode={wal_mode}（WAL 已启用）", source="server")
    except Exception as e:
        logbuf.push("WARN", f"WAL 启用失败（沿用默认 journal 模式）：{e}", source="server")

    orders.init_db()
    auth.init_db()
    admin.init_db()
    decks.init_db()
    task_manager.init_db()  # B-01：建 generation_tasks 表（重启后可恢复任务）

    # B-05：启动即清扫一轮，随后交给守护线程
    try:
        n = _cleanup_old_apkg()
        if n:
            logbuf.push("INFO", f"启动清扫：删除 {n} 个过期 .apkg 残留文件", source="server")
    except Exception:
        pass
    threading.Thread(target=_apkg_sweeper_loop, name="apkg-sweeper", daemon=True).start()

    logbuf.push("INFO", "Anki 小工坊 服务已启动", source="server")


@app.get("/api/quota")
def get_quota(request: Request):
    """匿名访客今日还剩几次免登录试用（登录用户请用 `/api/me` 取积分）。

    🔴 语义修正（2026-09-23）：这个接口原先直接返回 MVP 时代的
       **单机全局账户算力** `orders.get_quota()`（`account` 表，默认 10.0）。
       两个问题：
         1. 平台早已改成「按用户积分」（`users.quota`）。两套账本混用，
            前端在未登录分支 fetch 它并显示成「积分: 10」，等于给匿名访客
            看了一个**不存在的钱包**；
         2. 它**未登录可调**，对外暴露一个与任何真实余额都不对应的数字。
       现在与 `/api/generate` 里的 `auth.anon_can_trial()` **同源**：
       返回「今日剩余试用次数」，并补 `mode` 字段让调用方明确语义。
       `quota` 这个字段名保留，以免破坏前端既有契约。
    """
    ip = _client_ip(request)
    fp = _client_fingerprint(request)
    c = auth.anon_trial_count(ip, fp)
    # 双维度取更紧的那个：IP 每日 3 次、指纹每日 1 次，同时满足才放行。
    remaining = max(0, min(c["ip_limit"] - c["ip_used"],
                           c["fp_limit"] - c["fp_used"]))
    return {
        "quota": float(remaining),
        "mode": "anonymous_trial",
        "trials_remaining": remaining,
        "ip_limit": c["ip_limit"],
        "fp_limit": c["fp_limit"],
    }


# ============ 登录（邮箱验证码 + 防机器验证码） ============

class SendCodeRequest(BaseModel):
    email: str
    captcha_id: str
    captcha_answer: str
    # 仅影响邮件文案（注册 / 重置密码 / 登录），不影响任何校验逻辑。
    # 默认 login 是为了兼容可能仍在外面的旧前端缓存。
    purpose: str = "login"


class LoginRequest(BaseModel):
    email: str
    code: str
    invite_code: str = ""   # 可选：通过邀请链接进入时携带


class RegisterRequest(BaseModel):
    """注册：邮箱 + 邮箱验证码 + 自设密码（一次完成建号与设密码）。"""
    email: str
    code: str
    password: str
    invite_code: str = ""   # 可选：通过邀请链接进入时携带


class LoginPasswordRequest(BaseModel):
    email: str
    password: str


class SetPasswordRequest(BaseModel):
    password: str
    old_password: str = ""


class ResetPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str


@app.get("/api/auth/captcha")
def auth_captcha():
    """获取防机器验证码（SVG 图，点击可换一张）。"""
    return auth.create_captcha()


@app.post("/api/auth/send-code")
def auth_send_code(req: SendCodeRequest, request: Request):
    """校验人机验证后发送邮箱验证码。"""
    # 🔴 必须用 _client_ip()（读 X-Forwarded-For），**不能**用 request.client.host。
    #    线上结构是 Caddy -> uvicorn:8000，request.client.host 拿到的是 **Caddy 的容器 IP**，
    #    全站每一个用户都是同一个值。于是「每 IP 每天 20 条」退化成**全站共享 20 条**：
    #    第 21 个想注册的人当天就登不进来（而且报错文案是「当前网络今日发送次数已达上限」，
    #    用户完全看不懂，我们也极难联想到是自己取错了 IP）。
    #    这是拉新主链路，属 P0。
    ip = _client_ip(request)
    try:
        return auth.send_code(req.email, req.captcha_id, req.captcha_answer, ip,
                              purpose=(req.purpose or "login"))
    except auth.AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=503, detail="邮件发送失败，请稍后重试")


def _audit_refunds_for(email: str) -> None:
    """
    登录时顺带巡检该用户的退款（后台任务，不阻塞登录）。

    为什么需要它：
    面包多退款**不会主动通知我们**（回调需闪电支付资质，未开通），
    用户在线下退款后，我们这边积分还留着 —— 相当于敞着口子被薅。
    用户回来登录是最自然的巡检时机：成本极低、无需定时任务、覆盖面足够。

    策略：
    - 只查 state='paid' 的订单（pending 没发积分，无可回收）；
    - 每单都用面包多 order_id 查（唯一可靠通道）；
    - 单次最多查 20 单，避免订单多的用户登录变慢；
    - 任何异常都吞掉 —— 巡检绝不能影响用户登录。
    """
    try:
        # 顺手收掉「点了购买但没付款」的僵尸单，免得永远挂在「未到账」列表里
        orders.expire_stale_pending(email, hours=24)
    except Exception:
        pass
    try:
        if not payment.is_configured():
            return
        for o in orders.list_paid_orders(email)[:20]:
            try:
                r = payment.query_order(order_id=o.get("order_id") or "")
            except Exception:
                continue
            if r and payment.is_refunded(r):
                orders.mark_refunded(o["out_order_id"], revoke_quota=True)
    except Exception:
        pass


@app.post("/api/auth/login")
def auth_login(req: LoginRequest, request: Request, background: BackgroundTasks):
    """邮箱验证码登录/注册。返回 {token, email, quota, is_new, invited_reward, has_password}。"""
    try:
        result = auth.login(req.email, req.code, req.invite_code)
    except auth.AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 登录成功后异步核一遍退款（失败静默，不影响登录）
    try:
        background.add_task(_audit_refunds_for, result.get("email") or req.email)
    except Exception:
        pass
    # G-01：注册 / 登录埋点。is_new=True 表示这是首次激活账号。
    try:
        admin.log_event(
            name="signup_complete" if result.get("is_new") else "login_complete",
            email=result.get("email") or req.email,
            ip=_client_ip(request),
        )
    except Exception:
        pass
    return result


@app.post("/api/auth/register")
def auth_register(req: RegisterRequest, request: Request, background: BackgroundTasks):
    """邮箱验证码注册（建号 + 设密码 + 登录，一个请求完成）。

    与 /api/auth/login 的分工：
      login    —— 老用户凭验证码进来（也兼容历史「验证码即注册」的入口）；
      register —— 新用户在「注册」页签里一次把邮箱、密码定下来。
    两个入口共用 auth.login() 的建号/送积分/邀请逻辑，规则改动只需改一处。
    """
    try:
        result = auth.register(req.email, req.code, req.password, req.invite_code)
    except auth.AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        background.add_task(_audit_refunds_for, result.get("email") or req.email)
    except Exception:
        pass
    # G-01：注册埋点。is_new=False 说明这个邮箱早就注册过，走错了页签。
    try:
        admin.log_event(
            name="signup_complete" if result.get("is_new") else "login_complete",
            email=result.get("email") or req.email,
            ip=_client_ip(request),
            props={"via": "register_tab",
                   "password_unchanged": bool(result.get("password_unchanged"))},
        )
    except Exception:
        pass
    return result


@app.post("/api/auth/login-password")
def auth_login_password(req: LoginPasswordRequest, request: Request, background: BackgroundTasks):
    """邮箱 + 密码直接登录。返回 {token, email, quota, vip, has_password, ...}。"""
    try:
        result = auth.login_with_password(req.email, req.password)
    except auth.AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        background.add_task(_audit_refunds_for, result.get("email") or req.email)
    except Exception:
        pass
    # G-01：密码登录埋点
    try:
        admin.log_event(
            name="login_complete",
            email=result.get("email") or req.email,
            ip=_client_ip(request),
        )
    except Exception:
        pass
    return result


@app.post("/api/auth/set-password")
def auth_set_password(req: SetPasswordRequest, request: Request):
    """已登录用户设置或修改密码。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        auth.set_password(user["email"], req.password, old_password=req.old_password)
        return {"ok": True, "message": "密码设置成功"}
    except auth.AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/auth/reset-password")
def auth_reset_password(req: ResetPasswordRequest):
    """通过邮箱验证码重置密码（忘记密码场景）。"""
    try:
        auth.reset_password_with_code(req.email, req.code, req.new_password)
        return {"ok": True, "message": "密码重置成功，请使用新密码登录"}
    except auth.AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    token = request.headers.get("X-Auth-Token") or ""
    auth.logout(token)
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    """当前登录用户信息（含会员有效期及密码状态）。未登录返回 401。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    return {"email": user["email"], "quota": user["quota"],
            "nickname": user.get("nickname", ""),
            "vip": user.get("vip", 0),
            "has_password": user.get("has_password", False),
            # 会员有效期：前端直接用 vip_label 显示，不必自己算日期
            "vip_expires_at": user.get("vip_expires_at", 0),
            "vip_state": user.get("vip_state", "none"),
            "vip_active": user.get("vip_active", False),
            "vip_days_left": user.get("vip_days_left"),
            "vip_days_ago": user.get("vip_days_ago", 0),
            "vip_label": user.get("vip_label", "普通用户")}


class NicknameRequest(BaseModel):
    nickname: str


@app.post("/api/me/nickname")
def update_nickname(req: NicknameRequest, request: Request):
    """修改用户名（昵称）。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    auth.update_nickname(user["email"], req.nickname)
    return {"ok": True, "nickname": (req.nickname or "").strip()[:24]}


class TaskRequest(BaseModel):
    task_type: str    # 仅 share（invite 已改为「注册后结算」）


@app.post("/api/task/reward")
def task_reward(req: TaskRequest, request: Request):
    """完成任务领取积分奖励（当前仅分享）。邀请奖励由被邀请人注册时自动结算。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="亲，需要登录哟～")
    if req.task_type == "invite":
        return {"ok": False, "quota_add": 0,
                "message": "邀请奖励已改为「好友注册后自动到账」，请复制下方专属链接邀请好友"}
    result = auth.award_task(user["email"], req.task_type)
    return result


# ============ 邀请（专属链接，真实注册才发奖） ============

@app.get("/api/invite/me")
def invite_me(request: Request):
    """我的邀请信息：邀请码、邀请链接、统计。"""
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    code = auth.get_invite_code(user["email"])
    stats = auth.invite_stats(user["email"])
    base = (os.getenv("PUBLIC_BASE_URL") or "https://www.lanche.website").rstrip("/")
    # 邀请链接指向推广落地页（工具页），不指向门户页。
    # 门户页是「我是谁」的个人介绍，只对熟人有效；被邀请人是从小红书/
    # 知乎点进来的陌生人，第一眼就该看到工具本身，多一跳就多一层流失。
    return {
        "code": code,
        "url": f"{base}{SUB_PATH}?ref={code}",
        "stats": stats,
        "records": auth.invite_list(user["email"]),
    }


class InviteClickRequest(BaseModel):
    code: str


@app.post("/api/invite/click")
def invite_click(req: InviteClickRequest, request: Request):
    """记录一次邀请链接点击（匿名可调，仅做统计，不发积分）。"""
    # 同 /api/auth/send-code：走 Caddy 后 request.client.host 是代理 IP，
    # 会让「点击来源」统计全部落到同一个值上，口径失真。
    ip = _client_ip(request)
    ok = auth.record_invite_click(req.code, ip)
    return {"ok": ok}


# ============ 词典查询（ECDICT，MIT） ============

@app.get("/api/dict/lookup")
def dict_lookup(word: str):
    """查词典（供前端/卡片生成回填音标与权威释义）。"""
    entry = dictionary.lookup(word or "")
    if entry is None:
        return {"found": False, "word": word, "entry": None}
    return {"found": True, "word": entry["word"], "entry": entry}


@app.post("/api/pay/create")
def pay_create(req: PayCreateRequest, request: Request):
    """
    创建购买订单：生成 out_order_id 落库，返回面包多购买页跳转地址。
    用户跳转支付，支付成功后由回调/查单确认充值。
    充值归属：登录用户充到个人算力；未登录充到全局账户（兼容旧流程）。
    """
    product = orders.get_product(req.product)
    if product is None:
        raise HTTPException(status_code=400, detail="未知的商品类型")

    name, price, quota, url_key, *rest = product
    if not url_key:
        raise HTTPException(status_code=503, detail="该商品尚未在面包多后台配置（缺少 url_key）")

    if not payment.is_configured():
        raise HTTPException(status_code=503, detail="支付功能未配置（缺少 MBD_DEV_KEY）")

    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录后再充值，算力将充到你的账号")

    out_order_id = payment.build_out_order_id()
    orders.create_local_order(out_order_id, req.product, price, quota, user_email=user["email"])
    # G-01：订单创建埋点
    try:
        admin.log_event(
            name="order_created",
            email=user["email"],
            ip=_client_ip(request),
            props={"product": req.product, "price": price, "quota": quota},
        )
    except Exception:
        pass
    # 注意：只传 out_order_id，不带 email —— 邮箱只用于本地订单归属。
    # 带上会被面包多回跳时拼的 ?after_pay=1 污染，导致订单号不被记录（见 payment.build_buy_url 注释）。
    buy_url = payment.build_buy_url(url_key, out_order_id)

    return {
        "out_order_id": out_order_id,
        "product": req.product,
        "name": name,
        "price": price,
        "quota": quota,
        "buy_url": buy_url,
    }


class PayCancelRequest(BaseModel):
    out_order_id: str = ""


@app.post("/api/pay/cancel")
def pay_cancel(req: PayCancelRequest, request: Request):
    """
    用户主动取消订单（弹窗上的「取消订单」）。

    为什么需要它：用户点了购买、跳到面包多、又反悔了不想买 ——
    没有这个接口的话，本地会留一条 pending 一直挂在「未到账」里，
    用户每次打开充值记录都会看到一笔莫名其妙的待确认订单。

    安全约束：**只能取消自己的、且仍处于 pending 的订单**。
    已支付的订单一律拒绝（钱都付了不能靠前端点一下取消）。
    """
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="亲，需要登录哟～")

    out_order_id = (req.out_order_id or "").strip()
    if not out_order_id:
        raise HTTPException(status_code=400, detail="缺少订单号")

    order = orders.get_order(out_order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")

    owner = order.get("user_email") or ""
    if owner and owner != user["email"]:
        raise HTTPException(status_code=403, detail="该订单属于其他账号")

    r = orders.mark_cancelled(out_order_id)
    if r is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    if not r.get("ok"):
        # 已支付等情况：如实告知，不假装成功
        raise HTTPException(status_code=409, detail=r.get("reason") or "当前状态不能取消")
    return {"ok": True, "state": "cancelled"}


class ClaimRequest(BaseModel):
    out_order_id: str = ""    # 我们的订单号
    order_id: str = ""        # 面包多订单号（用户直接下单时手上有这个）


@app.post("/api/pay/claim")
def pay_claim(req: ClaimRequest, request: Request):
    """
    认领订单：把订单绑定到当前登录邮箱。

    场景：用户把购买链接复制到别的浏览器支付，登录态丢失，
    系统查不到归属。用户登录后回填订单号即可认领。
    """
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录后再认领订单")

    order = None
    if req.out_order_id:
        order = orders.get_order(req.out_order_id)
    if order is None and req.order_id:
        order = orders.find_order_by_mbd_id(req.order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="未找到该订单，请核对订单号")

    # 🔴 归属校验（2026-09-23 修，原本缺这一步 = IDOR 越权）
    # 认领的本意是「匿名下单后登录补绑」——即订单当前**无主**。
    # 若无这一层校验，任何登录用户只要拿到别人的 out_order_id / 面包多订单号，
    # 就能把别人的订单改绑到自己邮箱：若该单尚未支付，对方之后的付款会充进
    # 攻击者账号；被害者在「充值记录」里还看不到这笔订单。
    # 同文件的 /api/pay/resync 本来就有这层校验，claim 这里漏了。
    owner = (order.get("user_email") or "").strip()
    if owner and owner != user["email"]:
        raise HTTPException(status_code=403,
                            detail="该订单已归属于其他账号，无法认领")

    orders.bind_order_email(order["out_order_id"], user["email"])
    # 认领后立即补查一次，若已支付则发积分
    r = _resync_order(order["out_order_id"])
    return {"ok": True, "out_order_id": order["out_order_id"], "state": r["state"]}


@app.post("/api/pay/query")
def pay_query(req: PayQueryRequest):
    """
    前端轮询：查询订单是否已支付，已支付则触发充值并返回激活码。

    注意：回调（call_back_url）需开通闪电支付才生效，因此这里不能只读本地状态，
    必须顺手做一次「主动查单补发」——用户付款后前端每 3 秒轮询一次，
    查到面包多说 success 就立刻充值。这是当前无人认证条件下的自动发货主通道。
    """
    order = orders.get_order(req.out_order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")

    # 未确认支付的订单，主动去面包多核对一次（幂等，重复调用不会重复加积分）
    r = {"need_order_id": False}
    if order["state"] != "paid":
        r = _resync_order(req.out_order_id)
        order = orders.get_order(req.out_order_id)

    result = {
        "out_order_id": req.out_order_id,
        "state": order["state"],
        "product": order["product"],
        # 查不到时前端提示用户「粘贴面包多订单号」，而不是无限转圈
        "need_order_id": bool(r.get("need_order_id")),
    }
    if order["state"] == "paid":
        result["card_key"] = order.get("card_key", "")
    return result


@app.post("/api/pay/notify")
async def pay_notify(request: Request):
    """
    面包多异步回调：POST JSON {order_id, out_order_id, product_name, amount, state}。
    必须响应 200。

    🔴 安全铁律（2026-09-23 修，原实现是一个可白嫖积分的漏洞）
    回调请求体是**完全不可信的**——任何人只要知道（或猜到自己下单得到的）
    out_order_id，就能 `curl -d '{"state":1,"out_order_id":"..."}'` 打过来。

    原实现在「主动查单」失败时写的是：
        except payment.PaymentError:
            pass          # ← 注释说「查单失败不阻塞」，然后无条件 mark_paid
    而 payment.OrderNotFound（面包多答"无此订单"）是 PaymentError 的**子类**，
    会被这个 pass 直接吞掉。于是变成：未付款 → 查单报"无此订单" → 吞掉 →
    照样发积分。更糟的是，本仓库自己的注释就写明「面包多不保证记录
    out_order_id，实测经常落空」—— 也就是说这条异常路径恰恰是**常态**。

    现在：回调**只作为「该去核对一次」的触发器**，发货判定 100% 交给
    _resync_order()。它一定会拿订单号（优先面包多 order_id）去面包多查单，
    只有 is_paid() 为真的结果才允许 mark_paid。查不到/查单失败 → 什么都不做。
    """
    try:
        body = await request.json()
    except Exception:
        return Response(content="bad request", status_code=400)

    if not isinstance(body, dict):
        return Response(content="bad request", status_code=400)

    if body.get("state") != 1:
        # 未成功支付，不处理
        return Response(content="success")

    out_order_id = str(body.get("out_order_id") or "").strip()
    mbd_order_id = str(body.get("order_id") or "").strip()

    # 回调可能只带面包多订单号，先把它翻译成我们自己的订单号
    if not out_order_id and mbd_order_id:
        found = orders.find_order_by_mbd_id(mbd_order_id)
        if found:
            out_order_id = found["out_order_id"]

    if not out_order_id or orders.get_order(out_order_id) is None:
        # 认不出是哪笔单：什么都不做（但仍回 200，否则面包多会不断重试轰炸）
        logbuf.push("WARN", "支付回调：无法定位订单 out=%r mbd=%r"
                    % (out_order_id, mbd_order_id), source="pay")
        return Response(content="success")

    # 真正的发货判定在 _resync_order 里（必然重新查单 + is_paid 校验）
    try:
        _resync_order(out_order_id)
    except Exception as e:                      # noqa: BLE001
        # 回调不能再抛异常，否则面包多会重试；记下来即可
        logbuf.push("WARN", "支付回调核对失败：%s: %s" % (type(e).__name__, e),
                    source="pay")
    return Response(content="success")


@app.post("/api/pay/redeem")
def pay_redeem(req: RedeemRequest, request: Request):
    """用激活码兑换算力（转赠/找回场景）。登录用户充到个人账号。"""
    user = _auth_user(request)
    return orders.redeem_card(req.card_key, user_email=user["email"] if user else "")


def _resync_order(out_order_id: str, revoke_quota: bool = True) -> dict:
    """
    主动查单补发：拿 out_order_id 去面包多核对，按真实状态推进订单。

    返回 {"out_order_id", "state": paid|refunded|failed|expired|pending|unknown,
          "quota_add", "revoked"}

    设计说明（重要）：
    - 面包多「回调」需开通闪电支付 + 实名认证才生效，门槛较高。
    - 「主动查单 order-detail」无门槛、所有开发者可用，是当前唯一自动通道。
    - 本函数按面包多返回的状态推进本地订单：
        success        -> mark_paid（发积分）
        refund(payway) -> mark_refunded（回收积分）
        cancel         -> mark_failed（失败）
        invalid        -> mark_failed（超时过期）

    revoke_quota=False：发现退款时只改状态、不扣回积分。
    仅用于运营明确决定不追回的场景（如补偿单），默认必须为 True。
    """
    order = orders.get_order(out_order_id)
    if order is None:
        return {"out_order_id": out_order_id, "state": "unknown", "quota_add": 0}

    if order["state"] == "refunded":
        return {"out_order_id": out_order_id, "state": "refunded",
                "quota_add": order["quota_add"], "revoked": 0}

    if not payment.is_configured():
        return {"out_order_id": out_order_id, "state": order["state"], "quota_add": 0}

    # ---------- 查单：三级回退，任何一条腿能站住就行 ----------
    # 1) 面包多 order_id（最可信，一查就中）
    # 2) 我们自生成的 out_order_id（面包多不保证记录，实测经常落空）
    # 3) 兜底匹配：按 作品urlkey + 金额 + 时间窗 从订单列表里找回
    result = None

    mbd_id = (order.get("order_id") or "").strip()
    if mbd_id:
        try:
            result = payment.query_order(order_id=mbd_id)
        except payment.PaymentError:
            result = None

    if result is None:
        try:
            result = payment.query_order(out_order_id=out_order_id)
        except payment.OrderNotFound:
            result = None
        except payment.PaymentError:
            # 认证/网络故障：不值得再兜底匹配，直接返回原状态
            return {"out_order_id": out_order_id, "state": order["state"], "quota_add": 0}

    if result is None:
        # 兜底：按商品 + 金额 + 下单时间，找回那笔真实订单
        try:
            product = orders.get_product(order["product"]) or ()
            url_key = product[3] if len(product) > 3 else ""
            price = float(order["price"] or 0)
            matched = payment.find_order_by_amount(
                url_key, price,
                after_ts=int(order["created_at"] or 0) - 300,   # 容忍 5 分钟时钟偏差
            )
            if matched and matched.get("orderid"):
                funds_id = str(matched["orderid"])
                orders.bind_mbd_order_id(out_order_id, funds_id)
                result = payment.query_order(order_id=funds_id)
                if result is not None:
                    # 记录这笔是靠兜底找回来的，便于运营核查
                    orders.mark_recovered(out_order_id, funds_id)
        except Exception:                            # noqa: BLE001
            # 这里是「三级回退」的最后一条腿，本质是 best-effort：
            # 任何异常都只意味着「兜底没成功」，没有理由把它变成 500。
            # （原实现只捕获 4 类异常，漏了 AttributeError 等，一旦漏网即 500。）
            result = None

    if result is None:
        # 三条腿都站不住 —— 这通常意味着面包多没记录我们的 out_order_id。
        # 明确告诉前端「需要用户提供面包多订单号」，而不是静默空转。
        return {"out_order_id": out_order_id, "state": order["state"],
                "quota_add": 0, "need_order_id": True}

    raw_state = str(result.get("state", "") or "")
    orders.set_order_checked(out_order_id, raw_state)

    # 退款优先（payway=refund 时 state 可能仍为 success）
    if payment.is_refunded(result):
        if order["state"] == "paid":
            ref = orders.mark_refunded(out_order_id, revoke_quota=revoke_quota)
            return {"out_order_id": out_order_id, "state": "refunded",
                    "quota_add": order["quota_add"],
                    "revoked": (ref.get("revoked", 0) if ref else 0)}
        orders.mark_refunded(out_order_id, revoke_quota=revoke_quota)
        return {"out_order_id": out_order_id, "state": "refunded",
                "quota_add": order["quota_add"], "revoked": 0}

    if payment.is_paid(result):
        if order["state"] != "paid":
            # 把面包多原始结果一并交给 mark_paid：
            # 订阅单要靠它读 expire_at / rounds / orderamount 来算会员时长与积分倍数，
            # 只传 order_id 的话订阅信息全丢，只能退化成「按 1 个月」兜底。
            paid = orders.mark_paid(out_order_id,
                                    order_id=str(result.get("orderid", "") or ""),
                                    mbd_result=result)
            # G-01：支付成功埋点（仅首次：state 从未支付 → 已支付）
            try:
                u_email = order.get("user_email") or ""
                admin.log_event(
                    name="payment_success",
                    email=u_email,
                    props={"product": order.get("product", ""),
                           "price": order.get("price", 0),
                           "quota_add": (paid.get("quota_add") if paid else 0)},
                )
            except Exception:
                pass
            return {"out_order_id": out_order_id, "state": "paid",
                    "quota_add": (paid["quota_add"] if paid else order["quota_add"]),
                    "vip_until": (paid.get("vip_until", 0) if paid else 0),
                    "vip_label": (paid.get("vip_label", "") if paid else "")}
        return {"out_order_id": out_order_id, "state": "paid",
                "quota_add": order["quota_add"]}

    if payment.is_failed(result):
        orders.mark_failed(out_order_id, reason="支付被取消/失败", state="failed")
        return {"out_order_id": out_order_id, "state": "failed", "quota_add": 0}

    if payment.is_expired(result):
        orders.mark_failed(out_order_id, reason="订单已过期", state="expired")
        return {"out_order_id": out_order_id, "state": "expired", "quota_add": 0}

    return {"out_order_id": out_order_id, "state": order["state"], "quota_add": 0}


class ResyncRequest(BaseModel):
    out_order_id: str = ""   # 留空则补查该用户所有未确认订单
    mbd_order_id: str = ""   # 用户手动粘贴的面包多订单号（终极兜底）


def _guess_product_from_mbd(mbd_result: dict) -> tuple:
    """
    用面包多订单详情反推商品（product, price, quota）。

    依据：面包多返回里有 `urlkey` 和 `orderamount`，
    拿 urlkey 去 PRODUCTS 里反查即可确定商品；查不到则退回默认卡券包规格。
    """
    urlkey = str(mbd_result.get("urlkey", "") or "").strip().lstrip("/")

    # PRODUCTS: {pid: (名称, 价格, 积分, url_key)}
    for pid, spec in orders.PRODUCTS.items():
        key = str(spec[3] or "").strip().lstrip("/")
        # 面包多的 urlkey 不带 mbd- 前缀，这里做归一化比较
        if key.replace("mbd-", "") == urlkey.replace("mbd-", "") and urlkey:
            return pid, spec[1], float(spec[2])

    # 反查不到（商品配置变过）：按面包多实付金额兜底
    try:
        amount = float(mbd_result.get("orderamount") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if amount > 0:
        for pid, spec in orders.PRODUCTS.items():
            try:
                if abs(float(spec[1]) - amount) < 0.01:
                    return pid, spec[1], float(spec[2])
            except (TypeError, ValueError):
                continue

    # 最终兜底：默认按 9.9 卡券包处理（宁可少发也不错发）
    default = orders.PRODUCTS.get("coupon9.9")
    if default:
        return "coupon9.9", default[1], float(default[2])
    return "coupon9.9", "9.90", 1000.0


@app.post("/api/pay/resync")
def pay_resync(req: ResyncRequest, request: Request):
    """
    手动补查订单（「我付了但没到账」按钮）。

    三种用法：
    1. 传 out_order_id：补查指定订单
    2. 传 mbd_order_id：用户粘贴面包多订单号，直接绑定并查单（最可靠）
    3. 都不传：补查当前用户所有未确认订单
    """
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="亲，需要登录哟～")

    # --- 用法 2：用户提供了面包多订单号（终极兜底） ---
    if req.mbd_order_id:
        # 面包多**不 trim**（实测带空格直接报长度错误），且用户从网页复制
        # 极易带上空格/换行/零宽字符，甚至整条 URL，所以先统一清洗。
        mbd_id = payment.clean_order_id(req.mbd_order_id)
        # 面包多订单号是 32 位字符串（hex，字母数字混合，**不是纯数字**）
        if len(mbd_id) != 32:
            raise HTTPException(
                status_code=400,
                detail="订单号应为 32 位字符（在面包多「支付成功」页可复制），请检查是否漏抄或多了空格")

        # 先验证这个订单号在面包多真实存在（避免用户瞎填被绑定）
        try:
            probe = payment.query_order(order_id=mbd_id)
        except payment.OrderNotFound:
            raise HTTPException(status_code=404,
                                detail="面包多查不到这个订单号，请到支付成功页核对后重试")
        except payment.PaymentError as e:
            raise HTTPException(status_code=502, detail=f"查询失败，请稍后重试：{e}")

        # 先看这个订单号是否已经绑过本地订单
        local = orders.find_order_by_mbd_id(mbd_id)
        if local is None and req.out_order_id:
            cand = orders.get_order(req.out_order_id)
            if cand is not None:
                # 归属校验后再绑定
                owner0 = cand.get("user_email") or ""
                if owner0 and owner0 != user["email"]:
                    raise HTTPException(status_code=403, detail="该订单属于其他账号")
                orders.bind_mbd_order_id(req.out_order_id, mbd_id)
                local = orders.get_order(req.out_order_id)

        if local is None:
            # 用户只给了订单号，本地却没有对应订单。
            # 场景：弹窗已关闭 / 换了浏览器 / 订单是别人代付的。
            # 只要面包多能查到这笔订单（上面已 probe 过），就为用户补建一笔本地订单，
            # 避免用户"钱付了却因为找不到订单号而拿不到积分"。
            product_guess, price_guess, quota_guess = _guess_product_from_mbd(probe)
            new_id = payment.build_out_order_id()
            orders.create_local_order(new_id, product_guess, price_guess,
                                      quota_guess, user_email=user["email"],
                                      notify=False)
            orders.bind_mbd_order_id(new_id, mbd_id)
            orders.mark_recovered(new_id, mbd_id)
            local = orders.get_order(new_id)

        # 绑定后走标准补查流程
        owner = local.get("user_email") or ""
        if owner and owner != user["email"]:
            raise HTTPException(status_code=403, detail="该订单属于其他账号")
        if not owner:
            orders.bind_order_email(local["out_order_id"], user["email"])

        r = _resync_order(local["out_order_id"])
        fresh = _auth_user(request) or user
        # 只有真正发放了积分才回传 quota_add，避免退款单给出误导性的 1000
        granted = float(r.get("quota_add") or 0) if r["state"] == "paid" else 0.0
        return {"ok": True, "healed": 1 if r["state"] == "paid" else 0,
                "quota_add": granted,
                "quota": fresh["quota"], "state": r["state"],
                "out_order_id": local["out_order_id"],
                "pending": len(orders.list_pending_orders(user["email"]))}

    targets = []
    if req.out_order_id:
        owner = orders.get_order_owner(req.out_order_id)
        if owner and owner != user["email"]:
            raise HTTPException(status_code=403, detail="无权查询该订单")
        targets = [{"out_order_id": req.out_order_id}]
    else:
        targets = orders.list_pending_orders(user["email"])

    healed, quota_add, need_order_id = 0, 0.0, False
    now = int(time.time())
    checked = 0
    for od in targets:
        # 与 /api/me/orders 同样的节流：外部 HTTP 调用不能无限铺开
        if not req.out_order_id:
            if checked >= _PENDING_RESYNC_PER_CALL:
                break
            last = int(od.get("last_checked") or 0)
            if last and now - last < _PENDING_RESYNC_COOLDOWN:
                continue
            checked += 1
        r = _resync_order(od["out_order_id"])
        if r["state"] == "paid":
            healed += 1
            quota_add += float(r["quota_add"] or 0)
        if r.get("need_order_id"):
            need_order_id = True

    fresh = _auth_user(request) or user
    return {"ok": True, "healed": healed, "quota_add": quota_add,
            "quota": fresh["quota"], "pending": len(orders.list_pending_orders(user["email"])),
            "need_order_id": need_order_id}


@app.get("/api/me/orders")
def my_orders(request: Request):
    """
    当前用户的充值记录 + 未到账订单数。
    会顺手把 pending 订单做一次补查（登录即自动兜底，无需用户操作）。
    """
    user = _auth_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")

    # 登录时自动补查：把漏掉的已付订单补上（用户付完直接关浏览器也不丢单）
    #
    # 🔴 必须限条数 + 加冷却（2026-09-23 修）
    # 这是一串**同步的外部网络调用**（每次 timeout=15s）。pending 攒到十几笔时，
    # 这个接口会挂住几十秒甚至被反代超时切断，前端只显示「加载失败」——
    # 而这个接口恰好是用户查看自己充值记录的入口，卡死体感极差。
    # 所以：① 60 秒内刚查过的跳过；② 单次最多查 3 笔。
    # 漏掉的单不会被永久忽略 —— 下一轮（再打开页面 / 3 秒轮询 / 手动补查）
    # 冷却期一过就轮到它。
    healed = 0
    now = int(time.time())
    checked = 0
    for od in orders.list_pending_orders(user["email"]):
        if checked >= _PENDING_RESYNC_PER_CALL:
            break
        last = int(od.get("last_checked") or 0)
        if last and now - last < _PENDING_RESYNC_COOLDOWN:
            continue
        checked += 1
        r = _resync_order(od["out_order_id"])
        if r["state"] == "paid":
            healed += 1

    user = _auth_user(request) or user          # 补查后刷新余额
    return {
        "orders": orders.list_user_orders(user["email"]),
        "pending": len(orders.list_pending_orders(user["email"])),
        "healed": healed,
        "quota": user["quota"],
    }


# ============ 管理后台 /status（独立账号，与前台用户体系隔离） ============

class AdminLoginRequest(BaseModel):
    username: str
    password: str


# ---- WebAuthn（passkey / Touch ID / Face ID）请求体 ----
class WebAuthnRegisterCompleteRequest(BaseModel):
    challenge_id: str
    credential: dict
    nickname: str = ""


class WebAuthnLoginBeginRequest(BaseModel):
    mode: str = "biometric"      # biometric（强制用户验证） | passkey


class WebAuthnLoginCompleteRequest(BaseModel):
    challenge_id: str
    credential: dict


class WebAuthnDeleteRequest(BaseModel):
    credential_id: str


def _admin_token(request: Request) -> str:
    return request.headers.get("X-Admin-Token") or ""


# ============ 子路径门禁：/notion2api 管理台的 passkey 前置闸门 ============
# 背景：Notion2API 的管理台挂在 https://lanche.website/notion2api/admin 下。
# 它自己有一道密码（服务端强制要求非空），但「进门这一层」我们希望认 passkey，
# 而不是再维护一套密码。于是 Caddy 用 forward_auth 把每个进入 /notion2api/admin
# 的请求先打到这里校验（见 Caddyfile 的 @n2aAdmin 块）。
#
# 🔴 为什么用 Cookie 而不是 X-Admin-Token：
#   forward_auth 面对的是浏览器的**整页导航**。导航请求带不上自定义头
#   （那是 XHR 才有的能力），只有 Cookie 会自己跟过去。所以登录时除了返回
#   token，还要把它写进一枚 HttpOnly Cookie。
#
# Cookie 的值就是管理员会话 token 本身（app/admin.py: issue_session）。
# 它已经被签名并落库（admin_sessions，12 小时过期），所以这里不需要另造一套
# 签名密钥；登出与过期的语义也天然一致。
_ADMIN_COOKIE = "lanadm"

# forward_auth 的校验端点路径。Caddyfile 里写的是同一个字面量，改要一起改。
ADMIN_GATE_PATH = "/api/admin/gate"


def _set_admin_cookie(resp, token: str) -> None:
    """登录成功后，把管理员会话 token 同时写进 Cookie（供子路径门禁校验）。"""
    resp.set_cookie(
        _ADMIN_COOKIE,
        token or "",
        max_age=admin.ADMIN_SESSION_TTL,
        path="/",
        domain=_ADMIN_COOKIE_DOMAIN,   # 裸域/ www 共享，跳转不掉会话
        httponly=True,
        secure=True,          # 全站 HTTPS；Secure 防明文回落到 http 时泄露
        samesite="lax",       # 顶层导航会带上；跨站 POST 不带（顺带防 CSRF）
    )


def _clear_admin_cookie(resp) -> None:
    resp.delete_cookie(_ADMIN_COOKIE, path="/", domain=_ADMIN_COOKIE_DOMAIN)


def _require_admin(request: Request) -> None:
    if not admin.verify_admin(_admin_token(request)):
        raise HTTPException(status_code=401, detail="管理会话已失效，请重新登录")


# ---- 管理后台登录：失败退避（防爆破） ----------------------------------
# 账号固定为 .env 里的 ADMIN_USER（默认 admin），安全性完全押在 .env 密码强度上，
# 而接口层原本**没有任何节流**——可以无限次试。这里做进程内的失败计数 +
# 锁定：同一「来源 IP + 账号」连错 5 次即锁 15 分钟，登录成功即清零。

# 为什么用内存而不落库：管理后台是单人使用场景，容器重启清零对运维更友好
# （万一密码丢了不会把自己永久锁在门外）；攻击者也没法靠重启容器绕过。
_ADMIN_FAILS: dict = {}
_ADMIN_MAX_FAILS = 5
_ADMIN_LOCK_SECONDS = 15 * 60


def _admin_throttle_key(request: Request, username: str) -> str:
    return "%s|%s" % (_client_ip(request), (username or "").strip().lower())


def _admin_locked_for(key: str) -> int:
    """返回剩余锁定秒数；0 表示未锁定。顺带清理过期条目，防字典无限增长。"""
    if len(_ADMIN_FAILS) > 500:
        cutoff = time.time() - _ADMIN_LOCK_SECONDS * 2
        for k in [k for k, (_, ts) in _ADMIN_FAILS.items() if ts < cutoff]:
            _ADMIN_FAILS.pop(k, None)

    rec = _ADMIN_FAILS.get(key)
    if not rec:
        return 0
    n, last = rec
    if n < _ADMIN_MAX_FAILS:
        return 0
    left = int(_ADMIN_LOCK_SECONDS - (time.time() - last))
    if left <= 0:
        _ADMIN_FAILS.pop(key, None)
        return 0
    return left


@app.post("/api/admin/login")
def admin_login(req: AdminLoginRequest, request: Request):
    """管理员登录（账号密码走 .env 的 ADMIN_USER / ADMIN_PASS）。"""
    key = _admin_throttle_key(request, req.username)
    left = _admin_locked_for(key)
    if left:
        logbuf.push("WARN", "管理后台登录处于锁定中：%s（剩余 %ds）" % (key, left),
                    source="admin")
        raise HTTPException(
            status_code=429,
            detail="登录失败次数过多，请 %d 分钟后再试" % max(1, left // 60 + 1),
        )

    result = admin.admin_login(req.username, req.password)
    if not result.get("ok"):
        n = (_ADMIN_FAILS.get(key) or (0, 0.0))[0] + 1
        _ADMIN_FAILS[key] = (n, time.time())
        logbuf.push("WARN", f"管理后台登录失败：{req.username}（第 {n} 次）",
                    source="admin")
        if n >= _ADMIN_MAX_FAILS:
            raise HTTPException(
                status_code=429,
                detail="登录失败次数过多，账号已临时锁定 15 分钟",
            )
        raise HTTPException(status_code=401, detail=result.get("message", "登录失败"))

    _ADMIN_FAILS.pop(key, None)                 # 成功即清零
    logbuf.push("INFO", f"管理后台登录成功：{req.username}", source="admin")
    resp = JSONResponse(result)
    _set_admin_cookie(resp, result.get("token", ""))
    return resp


@app.post("/api/admin/logout")
def admin_logout(request: Request):
    admin.admin_logout(_admin_token(request))
    resp = JSONResponse({"ok": True})
    _clear_admin_cookie(resp)                   # 门禁 Cookie 与 token 同源，一起清
    return resp


@app.get(ADMIN_GATE_PATH, include_in_schema=False)
def admin_gate(request: Request):
    """子路径门禁的校验端点（Caddy forward_auth 专用）。

    契约：
      · 200 → Caddy 放行 /notion2api/admin/*
      · 401 → 未登录。给 XHR / 静态资源用：前端能识别成「没权限」，
              而不是解析到一坨 HTML。
      · 302 → 未登录且是**浏览器整页导航**（Accept: text/html）：
              弹去 /status 用 passkey 登录，登录完回跳原路径。

    这条路径是公开可达的。它只回答「这枚 Cookie 是不是有效会话」，
    不返回任何数据、不回显账号，也不区分「没登录」与「登录过期」。
    """
    if admin.verify_admin(request.cookies.get(_ADMIN_COOKIE, "")):
        return Response(status_code=200)

    if "text/html" not in (request.headers.get("accept") or ""):
        return Response(status_code=401)

    nxt = (request.query_params.get("next") or "").strip()
    # 🔴 只接受站内相对路径：`//evil.com` 与 `https://…` 一律拒掉 ——
    #    否则这就是一个开放重定向。
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    return RedirectResponse("/status?next=" + _urlquote(nxt, safe="/"),
                            status_code=302)


# ============ WebAuthn：passkey / Touch ID / Face ID（2026-10-11） ============
# 为什么要这一层：见文件上方「管理后台鉴权：Basic 层已移除」与 app/webauthn_auth.py 的模块注释。
# 路由分两类：
#   · register/*    —— 需要已登录（X-Admin-Token），用于添加新 passkey
#   · login/*       —— **公开**（登录本身没 token 可用），带失败退避限流
# 公开端点里唯一能泄露信息的是 status，它只回答「是否已注册过 passkey」。

@app.get("/api/admin/webauthn/status")
def webauthn_status():
    """登录页判断要不要显示 passkey 按钮（不泄露凭据细节）。"""
    return {
        "enabled": webauthn_auth.enabled(),
        "available": webauthn_auth.enabled() and webauthn_auth.count_credentials() > 0,
        "count": webauthn_auth.count_credentials() if webauthn_auth.enabled() else 0,
        "rp_id": webauthn_auth.rp_id(),
    }


@app.post("/api/admin/webauthn/register/begin")
def webauthn_register_begin(request: Request):
    _require_admin(request)
    try:
        return webauthn_auth.begin_registration(_admin_token(request))
    except webauthn_auth.WebAuthnError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/admin/webauthn/register/complete")
def webauthn_register_complete(req: WebAuthnRegisterCompleteRequest, request: Request):
    _require_admin(request)
    try:
        saved = webauthn_auth.complete_registration(
            req.challenge_id, req.credential, req.nickname)
    except webauthn_auth.WebAuthnError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logbuf.push("INFO", "管理后台新增 passkey：%s" % saved.get("credential_id", "")[:16],
                source="admin")
    return {"ok": True, **saved}


@app.get("/api/admin/webauthn/credentials")
def webauthn_credentials(request: Request):
    _require_admin(request)
    return {"credentials": webauthn_auth.list_credentials()}


@app.post("/api/admin/webauthn/credentials/delete")
def webauthn_credentials_delete(req: WebAuthnDeleteRequest, request: Request):
    _require_admin(request)
    ok = webauthn_auth.delete_credential(req.credential_id)
    if ok:
        logbuf.push("WARN", "管理后台删除 passkey：%s" % (req.credential_id or "")[:16],
                    source="admin")
    return {"ok": ok}


@app.post("/api/admin/webauthn/login/begin")
def webauthn_login_begin(req: WebAuthnLoginBeginRequest, request: Request):
    if not webauthn_auth.enabled():
        raise HTTPException(status_code=400, detail="服务端未启用 passkey 登录")
    if webauthn_auth.count_credentials() == 0:
        raise HTTPException(status_code=400, detail="尚未注册任何 passkey")
    try:
        return webauthn_auth.begin_authentication(req.mode)
    except webauthn_auth.WebAuthnError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/admin/webauthn/login/complete")
def webauthn_login_complete(req: WebAuthnLoginCompleteRequest, request: Request):
    # 与密码登录共用同一套「来源 IP + 维度」失败退避，防刷。
    key = _admin_throttle_key(request, "passkey")
    left = _admin_locked_for(key)
    if left:
        raise HTTPException(
            status_code=429,
            detail="登录失败次数过多，请 %d 分钟后再试" % max(1, left // 60 + 1),
        )
    try:
        cred = webauthn_auth.complete_authentication(req.challenge_id, req.credential)
    except webauthn_auth.WebAuthnError as e:
        n = (_ADMIN_FAILS.get(key) or (0, 0.0))[0] + 1
        _ADMIN_FAILS[key] = (n, time.time())
        logbuf.push("WARN", "管理后台 passkey 登录失败（第 %d 次）：%s" % (n, e),
                    source="admin")
        raise HTTPException(status_code=401, detail=str(e))

    _ADMIN_FAILS.pop(key, None)
    logbuf.push("INFO", "管理后台 passkey 登录成功（%s，user_verified=%s）"
                % (cred.get("credential_id", "")[:16], cred.get("user_verified")),
                source="admin")
    result = admin.issue_session()
    resp = JSONResponse(result)
    _set_admin_cookie(resp, result.get("token", ""))
    return resp


@app.get("/api/admin/overview")
def admin_overview(request: Request):
    """概览：访问/生成/用户/订单 + 系统信息 + 推送状态 + AI 供应商状态。"""
    _require_admin(request)
    return {
        "stats": admin.stats_overview(),
        "system": admin.system_info(),
        "notifier": admin.notifier_status(),
        "providers": admin.ai_providers_status(),
    }


@app.get("/api/admin/orders")
def admin_orders(request: Request, limit: int = 100, state: str = ""):
    """全部订单（可按 state 过滤）。"""
    _require_admin(request)
    return {"orders": admin.list_orders(limit, state)}


@app.get("/api/admin/users")
def admin_users(request: Request, limit: int = 100):
    _require_admin(request)
    return {"users": admin.list_users(limit)}


@app.get("/api/admin/generates")
def admin_generates(request: Request, limit: int = 50):
    _require_admin(request)
    return {"generates": admin.list_generates(limit)}


@app.get("/api/admin/access")
def admin_access(request: Request, limit: int = 60):
    """最近访问明细 + 热门路径。"""
    _require_admin(request)
    return {"recent": admin.recent_access(limit), "top": admin.top_paths(10)}


@app.get("/api/admin/logs")
def admin_logs(request: Request, after: int = 0, limit: int = 200):
    """
    实时日志增量拉取。
    - 首次调用传 after=0，返回最近 200 条快照。
    - 之后带上一次返回的最大 id，只拿新增。
    """
    _require_admin(request)
    lines = logbuf.since(after, limit)
    return {"lines": lines, "latest": logbuf.latest_id()}


@app.get("/api/admin/charts")
def admin_charts(request: Request, days: int = 14):
    """图表数据：订单量与金额、生成卡片数（按天）。"""
    _require_admin(request)
    return {"orders": admin.order_daily(days), "generates": admin.gen_daily(days)}


@app.get("/api/admin/funnel")
def admin_funnel(request: Request, days: int = 14):
    """漏斗数据（G-01）：每步的唯一会话数 + 与上一步的转化率。

    days 默认 14 天，最多 90 天（events 表清理阈值）。
    """
    _require_admin(request)
    days = max(1, min(int(days or 14), 90))
    return admin.get_funnel(days=days)


@app.post("/api/admin/test-api")
def admin_test_api(request: Request):
    """逐个实测所有 AI 供应商（真实请求），返回每家的通断/延迟/返回内容。

    区别于 overview 里的 providers（读缓存）：这里主动打一次请求，
    立刻暴露 key 失效 / 额度耗尽 / 网关挂。可能耗时数十秒（并发实测）。
    """
    _require_admin(request)
    results = admin.test_providers()
    ok_count = sum(1 for r in results if r["ok"])
    return {"total": len(results), "ok": ok_count, "results": results}


# ---------- 用户管理（升级 / 加减积分 / 删除） ----------

class VipRequest(BaseModel):
    email: str
    vip: bool = True
    months: int = 0          # >0 时按 N 个自然月授予（订阅式）；0 = 永久


class QuotaAdjustRequest(BaseModel):
    email: str
    amount: float
    reason: str = ""


class DeleteUserRequest(BaseModel):
    email: str
    keep_orders: bool = True


@app.get("/api/admin/users/detail")
def admin_user_detail(request: Request, email: str):
    """单个用户详情（操作前确认用）。"""
    _require_admin(request)
    u = admin.get_user(email)
    if u is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return {"user": u}


@app.post("/api/admin/users/vip")
def admin_set_vip(req: VipRequest, request: Request):
    """升级 / 取消用户会员。months>0 时按订阅式授予 N 个月。"""
    _require_admin(request)
    r = admin.set_vip(req.email, req.vip, months=req.months)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "操作失败"))
    logbuf.push("INFO", f"[管理] {r['message']}：{r['email']}", source="admin")
    return r


@app.post("/api/admin/users/quota")
def admin_adjust_quota(req: QuotaAdjustRequest, request: Request):
    """给指定用户加 / 减积分（写入审计表）。"""
    _require_admin(request)
    r = admin.adjust_quota(req.email, req.amount, req.reason)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "操作失败"))
    logbuf.push("INFO",
                f"[管理] {r['email']} {r['message']}，当前余额 {r['quota']:g}"
                + (f"（原因：{req.reason}）" if req.reason else ""),
                source="admin")
    return r


@app.post("/api/admin/users/delete")
def admin_delete_user(req: DeleteUserRequest, request: Request):
    """删除用户（默认保留订单作为财务凭证）。"""
    _require_admin(request)
    r = admin.delete_user(req.email, keep_orders=req.keep_orders)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "操作失败"))
    logbuf.push("WARN",
                f"[管理] 已删除用户 {r['email']}，清理明细 {r['cleaned']}", source="admin")
    return r


@app.get("/api/admin/quota-adjusts")
def admin_quota_adjusts(request: Request, limit: int = 50):
    """手动积分调整审计记录。"""
    _require_admin(request)
    return {"adjusts": admin.list_quota_adjusts(limit)}


# ---------- 全局通知（管理员侧） ----------

class AnnouncementRequest(BaseModel):
    title: str = ""
    content: str
    level: str = "info"          # info / warning / success
    duration_hours: float = 0    # 0 = 永不过期


class AnnouncementIdRequest(BaseModel):
    id: int


@app.get("/api/admin/announcements")
def admin_announcements(request: Request, limit: int = 30):
    """全部通知（含已撤回 / 已过期）。"""
    _require_admin(request)
    return {"announcements": admin.list_announcements(limit, include_inactive=True)}


@app.post("/api/admin/announcements")
def admin_create_announcement(req: AnnouncementRequest, request: Request):
    """发布全局通知（前台所有用户顶部横幅可见）。"""
    _require_admin(request)
    r = admin.create_announcement(req.title, req.content, req.level, req.duration_hours)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "发布失败"))
    span = ("永久有效" if not r["expires_at"] else
            time.strftime("%Y-%m-%d %H:%M", time.localtime(r["expires_at"])))
    logbuf.push("INFO", f"[管理] 发布通知 #{r['id']}「{req.title or '无标题'}」（{span}）",
                source="admin")
    return r


@app.post("/api/admin/announcements/revoke")
def admin_revoke_announcement(req: AnnouncementIdRequest, request: Request):
    """撤回通知（立即从前台下线，记录保留）。"""
    _require_admin(request)
    r = admin.revoke_announcement(req.id)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "撤回失败"))
    logbuf.push("INFO", f"[管理] 撤回通知 #{req.id}", source="admin")
    return r


@app.post("/api/admin/announcements/delete")
def admin_delete_announcement(req: AnnouncementIdRequest, request: Request):
    """彻底删除通知及其已读记录。"""
    _require_admin(request)
    r = admin.delete_announcement(req.id)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "删除失败"))
    logbuf.push("WARN", f"[管理] 删除通知 #{req.id}", source="admin")
    return r


# ---------- 全局通知（前台用户侧） ----------

class AnnouncementReadRequest(BaseModel):
    id: int


@app.get("/api/announcements")
def user_announcements(request: Request):
    """
    当前生效且该用户未读的通知。
    未登录也可读取（不记已读），保证匿名访客同样看到重要公告。
    """
    user = _auth_user(request)
    email = user["email"] if user else ""
    items = admin.active_announcements(email, limit=5)
    return {"announcements": items, "count": len(items), "logged_in": bool(user)}


@app.post("/api/announcements/read")
def user_announcement_read(req: AnnouncementReadRequest, request: Request):
    """标记通知已读（关闭横幅时调用）。"""
    user = _auth_user(request)
    if user:
        admin.mark_announcement_read(user["email"], req.id)
    return {"ok": True}


# ==========================================================================
# 站点文案编辑（后台）
# --------------------------------------------------------------------------
# 目的：改一句文案不必再翻 HTML、不必重新部署。站主自己在后台改完即刻生效。
#
# 安全边界：只接受 site_copy.DEFAULTS 里**已登记的键**。
#   否则编辑器会往 JSON 里塞任意键，几个月后变成没人看得懂的坟场，
#   而且删掉某个功能后残留的键永远没人清理。
# ==========================================================================

class SiteCopySaveRequest(BaseModel):
    updates: Dict[str, str]


@app.get("/api/admin/copy")
def admin_get_copy(request: Request):
    """返回 {key: {default, current, modified}}，供编辑器渲染。"""
    _require_admin(request)
    overrides = site_copy._read_json()
    return {
        "items": [
            {
                "key": k,
                "default": site_copy.DEFAULTS[k],
                "current": overrides.get(k, site_copy.DEFAULTS[k]),
                "modified": k in overrides and overrides[k] != site_copy.DEFAULTS[k],
            }
            for k in site_copy.DEFAULTS
        ],
        "overridden": len(overrides),
        "path": str(site_copy._PATH),
    }


@app.post("/api/admin/copy")
def admin_save_copy(req: SiteCopySaveRequest, request: Request):
    """保存文案覆盖层。"""
    _require_admin(request)
    r = site_copy.save(req.updates)
    logbuf.push("INFO", f"[管理] 更新站点文案 {r.get('saved', 0)} 条", source="admin")
    return r


@app.post("/api/admin/copy/reset")
def admin_reset_copy(request: Request):
    """全部恢复为默认文案。"""
    _require_admin(request)
    r = site_copy.reset_all()
    logbuf.push("WARN", "[管理] 站点文案已全部恢复默认", source="admin")
    return r


@app.get("/status/copy", include_in_schema=False)
def status_copy_page():
    """文案编辑器页面（独立页，不塞进 status.html 以免动到已有的 SPA 结构）。"""
    return Response(content=_render_page("copy-editor.html"), media_type="text/html")


@app.get("/status", include_in_schema=False)
def status_page():
    """管理后台页面（登录态由前端 token 控制）。"""
    return FileResponse(str(STATIC_DIR / "status.html"))


# ============ 多页面路由（个人门户 → 产品介绍 → 工具页） ============

# 推广位注入点：index.html 里的一行注释占位。
# 为什么用服务端注入：链接/文案的唯一数据源是 app/promos.py（与 /blog 共用），
# 写死进 HTML 就变成两处维护，改一个链接必然漏一边。
_PROMO_TOKEN = "<!--PROMO_STRIP-->"


def _inject_promos(src: str, place: str = "app") -> str:
    """把 index.html 里的 <!--PROMO_STRIP--> 换成真正的推广区块。

    注意调用顺序：必须在 `site_copy.render()` **之前**注入 ——
    区块标题用的是 {{app.promo_title}} 占位符，要靠那一步才被替换成文案。
    """
    if _PROMO_TOKEN not in src:
        return src
    note = _html_mod.escape(promos.promo_note(place))
    strip = (
        '<section class="promo-strip promo-slot" id="promo-strip" '
        'aria-label="站内推广位（联盟链接）">'
        '<div class="promo-inner">'
        '<h2 class="promo-h">{{app.promo_title}}</h2>'
        f'<div class="promo-grid">{promos.cards_html()}</div>'
        f'<p class="promo-note">{note}</p>'
        '</div></section>'
    )
    return src.replace(_PROMO_TOKEN, strip)


def _static_fingerprint(name: str) -> str:
    """静态文件的内容指纹（md5 前 8 位），用作 cache-busting 版本号。

    🔴 为什么必须有这个（2026-10-11 实锤的故障）：
       静态文件走 etag 协商缓存、响应头里**没有 cache-control**，
       浏览器会启发式缓存。后果是「服务端已上线新版 CSS/JS，用户浏览器
       还在用旧文件」——新版服务端 HTML 注入了推广位，配的却是旧 CSS，
       整块渲染成裸文字（用户原话：「没有任何 UI 呀你这个广告，太鬼畜了」）。
       HTML 是动态渲染的、每次都新，CSS/JS 却可能旧——这种**半新半旧**
       比「整站旧」难查得多。给引用加 ?v=<内容指纹> 后，文件一变 URL 就变，
       浏览器必然重新拉，这类问题从根上消失。
    """
    try:
        data = (STATIC_DIR / name).read_bytes()
        return hashlib.md5(data).hexdigest()[:8]
    except OSError:
        return "dev"


# 匹配 href/src 指向本地 .css/.js 的引用（外链在替换函数里排除）
_ASSET_VER_RE = re.compile(r'((?:href|src)=")((?!https?:)[^"?]+?\.(?:css|js))(")')


def _bust_assets(html: str) -> str:
    """给页面里所有本地 CSS/JS 引用追加 ?v=<内容指纹>。"""
    def _sub(m):
        url = m.group(2)
        if url.startswith("//"):          # 协议相对外链，不动
            return m.group(0)
        name = url.rsplit("/", 1)[-1]
        ver = _static_fingerprint(name)
        return f"{m.group(1)}{url}?v={ver}{m.group(3)}"
    return _ASSET_VER_RE.sub(_sub, html)


def _render_page(filename: str, prefix: str = "") -> str:
    """读静态页 → 重写资源前缀 → 注入文案，返回 HTML 字符串。

    为什么要走这一步而不是直接 FileResponse：
      1. 子路径（/AI-Anki）下相对资源引用必须补前缀，否则白屏（见 _render_index_html）；
      2. 文案外部化后要在这里做 {{key}} 替换；
      3. CSS/JS 引用要加内容指纹，否则用户浏览器缓存旧文件会渲染成半新半旧
        （见 _static_fingerprint 的注释，2026-10-11 实锤）。
    三者都在**返回前**完成，所以浏览器拿到的永远是最终字符串，没有二次请求。
    """
    html = _render_index_html(prefix) if filename == "index.html" \
        else (STATIC_DIR / filename).read_text(encoding="utf-8")
    if filename == "index.html":
        # 推广位注入要在 site_copy.render() 之前（区块标题是 {{key}} 占位符）
        html = _inject_promos(html, "app")
    html = _bust_assets(html)
    return site_copy.render(html)


@app.get("/", include_in_schema=False)
def portal():
    """首页：个人简介门户。"""
    return Response(content=_render_page("portal.html"), media_type="text/html")


@app.get("/intro", include_in_schema=False)
def intro():
    """产品介绍页。"""
    return Response(content=_render_page("landing.html"), media_type="text/html")


@app.get("/app", include_in_schema=False)
def app_page():
    """工具页（Anki 小工坊）。旧路径，保留不删——已发出的链接和已有订单页都指这里。"""
    return Response(content=_render_page("index.html"), media_type="text/html")


@app.get("/guide", include_in_schema=False)
def guide_page():
    """用户手册：从放材料到导入 Anki 的完整说明。

    为什么要单独一页而不是塞进工具页的弹窗：
      工具页首屏已经很密（输入区 + 模板 + 演示卡），再塞一份长说明会把它压垮；
      而手册是**被检索**的东西——用户遇到问题时是回来查，不是第一次就通读。
      独立页面还能被搜索引擎收录、能被直接分享给朋友。
    入口：工具页页脚「用户手册」，以及首访引导里的链接。
    """
    return Response(content=_render_page("guide.html"), media_type="text/html")


@app.get("/templates", include_in_schema=False)
def templates_showroom():
    """模板验货展厅：0 算力免登录体验全部 15 套模板与互动题型。"""
    return Response(content=_render_page("templates.html"), media_type="text/html")


@app.get("/satmath", include_in_schema=False)
def satmath_page():
    """SAT 数学模考结果演示页（平板横屏，自包含单文件，供录屏短片用）。"""
    return FileResponse(str(STATIC_DIR / "satmath.html"))


# ============ 山长公益博客：/blog ============
#
# 独立公开子路径：山长知乎原创智慧文章的公益文集 + 顶部推广位。
# 数据在 blog_data/（index.json + posts.json，由 scripts/build_blog.py 生成），
# 配图在 blog_media/（同脚本产出，WebP，已按内容哈希去重），
# 页面由 app/blog.py 服务端渲染并按需拉取 /blog/api/posts 做搜索/筛选。

BLOG_MEDIA_DIR = BASE_DIR / "blog_media"

# 配图文件名是「原图字节 md5 前 12 位 + .webp」，形如 a1b2c3d4e5f6.webp。
# 用严格白名单校验而不是拼接路径，从根上杜绝 ../ 之类的路径穿越。
_BLOG_IMG_RE = re.compile(r"^[0-9a-f]{12}\.webp$")


@app.get("/blog", include_in_schema=False)
def blog_home():
    """博文列表 + 推荐页。（公开、可索引）"""
    return Response(content=blog.homepage_full(), media_type="text/html")


@app.get("/blog/api/posts", include_in_schema=False)
def blog_api_posts():
    """返回全部博文元数据（供首页 JS 搜索/筛选/加载更多）。"""
    return Response(content=blog.api_posts(), media_type="application/json")


@app.get("/blog/img/{name}", include_in_schema=False)
def blog_img(name: str):
    """博客配图（WebP）。内容哈希命名 → 可长期强缓存。

    为什么不直接 StaticFiles 挂载：这里要的是「白名单文件名 + 长缓存 +
    不存在时干净 404」，三条都自己控住比挂载更直接。
    """
    if not _BLOG_IMG_RE.match(name):
        raise HTTPException(status_code=404, detail="Not Found")
    fp = BLOG_MEDIA_DIR / name
    if not fp.is_file():
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(
        str(fp),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/blog/year/{year}", include_in_schema=False)
def blog_year(year: int):
    """单年归档页：服务端渲染该年全部文章链接，给爬虫一条到每篇的路。"""
    html = blog.year_page(year)
    if html is None:
        return _noindex(Response(content="Not Found", status_code=404))
    return Response(content=html, media_type="text/html")


@app.get("/blog/feed.xml", include_in_schema=False)
def blog_feed():
    """RSS：便于聚合站与读者订阅，也是搜索引擎的一个发现入口。"""
    return Response(content=blog.feed_xml(), media_type="application/rss+xml; charset=utf-8")


@app.get("/blog/post/{pid}", include_in_schema=False)
def blog_post(pid: str):
    """单篇博文阅读页。"""
    html = blog.article_page(pid)
    if html is None:
        return _noindex(Response(content="Not Found", status_code=404))
    return Response(content=html, media_type="text/html")


# ============ 程序化落地页：/collections（SEO / GEO） ============
#
# 为什么要有这一套：
#   SEO 与 GEO 拼的不是页面炫不炫，而是「可被检索的答案数量」。
#   首页/intro/guide 是功能壳，不回答任何具体问题；搜索引擎与生成式
#   引擎（豆包/文心/元宝）抓取时需要的是「答案型段落」——某个科目怎么
#   背、适合谁、难点在哪、卡包怎么来。
#
#   /collections/{slug} 每个科目一个独立 URL，标题/描述/正文/JSON-LD
#   齐全，专攻中文长尾词（雅思Anki、考研政治anki、医学anki……）。
#   这些词 anki-decks.com 这类英文站覆盖不到，是国内搜索引擎的空白。
#
# 实现要点：
#   - 数据源在 app/collections.py，加一个科目 = 加一条记录，路由与
#     sitemap 自动带上，无需改这里。
#   - 渲染统一走 app/seo_pages.render()：**服务端渲染**，正文直接写进 HTML。
#     （旧版把数据塞进 JSON 由前端 JS 填正文，抓取方只能看到「加载中…」，
#      对百度尤其致命——它不执行 JS。）
#   - 结构化数据：BreadcrumbList + CollectionPage + FAQPage，让搜索引擎
#     出面包屑，让生成式引擎能直接引用 FAQ 的问答对。

def _render_collection(c: "collections.Collection") -> str:
    """渲染单个科目落地页。

    2026-10-09 改造：原来用 static/collection.html 把数据塞进 JSON、由前端 JS
    填正文，抓取方拿到的是「加载中…」。现在统一交给 app/seo_pages 的 SSR 渲染器，
    正文直接出现在 HTML 里，同时补齐 BreadcrumbList/FAQPage/CollectionPage
    结构化数据，并与教程页/对比页共用同一套视觉与内链体系。
    """
    return seo_pages.render("collections", seo_pages.page_from_collection(c))


def _ssr(kind: str, slug: str) -> Response:
    """按内容簇渲染一个程序化页面。

    slug 为空表示 hub 页（/learn、/compare、/use、/collections、/faq）。
    未知 slug 回 404——不给搜索引擎留下「软 404」，那会让整簇页面的权重一起被稀释。
    """
    page = seo_pages.get(kind, slug)
    if page is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return Response(content=seo_pages.render(kind, page), media_type="text/html")


@app.get("/collections", include_in_schema=False)
def collections_index():
    """卡包专题总目录页（服务端渲染，列全部科目）。"""
    return _ssr("collections", "")


@app.get("/collections/{slug}", include_in_schema=False)
def collection_page(slug: str):
    """单个科目落地页。未知 slug 回 404。"""
    c = collections.get_collection(slug)
    if c is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return Response(content=_render_collection(c), media_type="text/html")


# ============ 内容簇：/learn、/compare、/use、/faq（SEO / GEO） ============
#
# 为什么除了 /collections 还要这三簇：
#   科目页解决「XX 科目怎么背」，但用户搜得更多的是「Anki 怎么用」「Anki 和
#   Quizlet 哪个好」「医学生怎么背」这类**问题**。这类词搜索量更大、竞争更小，
#   而且答案型段落正是生成式引擎（豆包/元宝/文心）愿意引用的形态。
#
# 数据源在 app/seo_pages.py：加一页 = 加一条记录，路由、sitemap、内链自动带上。

@app.get("/learn", include_in_schema=False)
def learn_hub():
    """教程中心。"""
    return _ssr("learn", "")


@app.get("/learn/{slug}", include_in_schema=False)
def learn_page(slug: str):
    return _ssr("learn", slug)


@app.get("/compare", include_in_schema=False)
def compare_hub():
    """工具对比总目录。"""
    return _ssr("compare", "")


@app.get("/compare/{slug}", include_in_schema=False)
def compare_page(slug: str):
    return _ssr("compare", slug)


@app.get("/use", include_in_schema=False)
def use_hub():
    """人群与场景总目录。"""
    return _ssr("use", "")


@app.get("/use/{slug}", include_in_schema=False)
def use_page(slug: str):
    return _ssr("use", slug)


@app.get("/faq", include_in_schema=False)
def faq_hub():
    """常见问题中心（单页汇聚问答，配 FAQPage 结构化数据）。"""
    return _ssr("faq", "")


@app.get("/flashcards", include_in_schema=False)
def flashcards_page():
    """英文闪卡示例页（配 Education Q&A / Quiz+Flashcard 结构化数据）。

    为什么是英文：Google 的 Education Q&A 轮播只对英语、葡语、西语（仅墨西哥）、
    越南语开放，中文不在其中。做中文页拿不到这个富媒体。
    页面本身真实呈现 12 张闪卡（问题直接可见、答案可展开），不是为标记造的空壳。
    """
    return _ssr("flashcards", "")


@app.get("/promo", include_in_schema=False)
def promo_hub():
    """AI 工具推荐总目录（编辑部推荐，非广告联盟证言）。"""
    return _ssr("promo", "")


@app.get("/promo/{slug}", include_in_schema=False)
def promo_page(slug: str):
    return _ssr("promo", slug)


@app.get("/llms.txt", include_in_schema=False)
def llms_txt():
    """给生成式引擎看的站点摘要（动态生成，加页自动同步）。

    为什么不是静态文件：页面数量会持续增长，静态文件必须每次手工同步，
    迟早漏页。这里从 seo_pages 注册表直接生成。
    """
    return Response(content=seo_pages.render_llms_txt(), media_type="text/plain; charset=utf-8")


# ============ 动态 sitemap：合并静态页 + 科目落地页 ============

@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request):
    """动态生成 sitemap：静态核心页 + /collections/{slug} 落地页。

    原来 sitemap.xml 是 static/ 下的静态文件，但科目是程序化生成的，
    硬编码的静态 sitemap 会漏掉它们。这里改成动态路由，把两边合并。
    """
    base = "https://www.lanche.website"
    static_urls = [
        ("/", "daily", "1.0"),
        # 工具主入口：所有外链/推广都落这里，canonical 也是它，必须主动提交。
        # /app 是同一页面的旧路径，canonical 已指向 /AI-Anki，故不列入，
        # 避免在 sitemap 里主动声明重复 URL。
        ("/AI-Anki", "weekly", "0.9"),
        ("/intro", "weekly", "0.9"),
        ("/guide", "weekly", "0.9"),
        ("/templates", "weekly", "0.8"),
        # 山长公益博客：博文列表页。
        ("/blog", "weekly", "0.8"),
    ]
    # 内容簇页（/learn、/compare、/use、/faq、/collections 及其子页）由
    # app/seo_pages 统一登记，这里只取清单，避免两处各维护一份而漏页。
    generated = seo_pages.all_page_paths()
    urls = []
    for path, freq, prio in static_urls:
        urls.append(
            f"  <url>\n    <loc>{base}{path}</loc>\n"
            f"    <changefreq>{freq}</changefreq>\n    <priority>{prio}</priority>\n  </url>"
        )
    for path, freq, prio in generated:
        urls.append(
            f"  <url>\n    <loc>{base}{path}</loc>\n"
            f"    <changefreq>{freq}</changefreq>\n    <priority>{prio}</priority>\n  </url>"
        )
    # 山长公益博客：每篇单列，便于全部收录（不走 JS 也能被爬虫直接读到）。
    blog_posts = blog.load_index().get("posts", [])
    for p in blog_posts:
        urls.append(
            f'  <url>\n    <loc>{base}/blog/post/{p["id"]}</loc>\n'
            f"    <changefreq>never</changefreq>\n    <priority>0.6</priority>\n  </url>"
        )
    # 博客年份归档页：既是给读者的入口，也是「首页 → 归档 → 单篇」这条
    # 爬取通路的中间层，单列出来能显著提高 2175 篇的被收录率。
    for y in sorted({int(p["year"]) for p in blog_posts}, reverse=True):
        urls.append(
            f"  <url>\n    <loc>{base}/blog/year/{y}</loc>\n"
            f"    <changefreq>weekly</changefreq>\n    <priority>0.7</priority>\n  </url>"
        )
    body = "\n".join(urls)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{body}\n</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml")


# ============ 对外推广路径：/AI-Anki ============
#
# 为什么要有这个路径：
#   1. 推广入口。带 ?ref=xxx 的邀请链接和外部（小红书/知乎/贴吧）推广链接
#      直接落到工具页，跳过门户页。公网陌生人点进来第一眼就该看到工具本身，
#      而不是「我是谁」的个人门户——那是给熟人看的。
#   2. 路径里含 AI 与 Anki 两个关键词，用户和搜索引擎都能一眼看出是干什么的。
#
# 为什么必须显式声明路由，而不能只靠 StaticFiles 兜底：
#   静态资源挂在根路径（/app.js、/style.css），若直接让 /AI-Anki 由
#   StaticFiles 处理，浏览器解析 index.html 里的相对路径会请求
#   /AI-Anki/app.js → 404 → 页面白屏。index.html 由 _render_index()
#   重写资源前缀来解决这个问题。

# 在子路径下需要重写前缀的资源引用。
# index.html 里 style.css / app.js 是相对路径，必须补上路径前缀；
# /logo.svg 等是绝对路径，必须加上同样的前缀才能命中。


def _render_index_html(prefix: str = "") -> str:
    """读取 index.html，把资源引用重写到指定路径前缀下。

    prefix 为空时（即原 /app 路径）返回原文，行为与改造前完全一致，
    这样旧路径零风险。
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    if not prefix:
        return html
    # 相对引用：href="style.css" / src="app.js" → "/AI-Anki/style.css"
    # 只在前面不已有 "/" 时补，避免出现 //AI-Anki 这种双斜杠
    html = html.replace('href="style.css"', f'href="{prefix}/style.css"')
    html = html.replace('href="ix.css"', f'href="{prefix}/ix.css"')
    html = html.replace('src="app.js"', f'src="{prefix}/app.js"')
    html = html.replace('src="ix.js"', f'src="{prefix}/ix.js"')
    # 绝对引用：/logo.svg、/wecom-qr.jpg → 加前缀
    # 品牌资产要列全：漏一个，/AI-Anki 下就是 404（暗色 logo 尤其容易忘，
    # 因为它是后加的，肉眼在亮色模式下根本看不出少了）。
    for asset in ("/logo.svg", "/logo-light.svg",
                  "/logo-wordmark.svg", "/logo-wordmark-light.svg",
                  "/favicon.svg", "/favicon-light.svg", "/favicon.ico",
                  "/apple-touch-icon.png", "/avatar.png",
                  "/wecom-qr.jpg", "/pay-orderid-demo.png",
                  "/anki-logo.svg", "/anki-logo.png"):
        html = html.replace(f'"{asset}"', f'"{prefix}{asset}"')
    return html


@app.get("/AI-Anki", include_in_schema=False)
def ai_anki_page():
    """推广落地页：直接是工具页，不再经过门户页。

    注意：这里刻意**不带尾斜杠**。带斜杠的 /AI-Anki/ 交给下面的
    StaticFiles 处理，负责提供 app.js / style.css。两者配合才完整。
    """
    return Response(content=_render_page("index.html", SUB_PATH), media_type="text/html")


# ==========================================================================
# 私人文稿镜像站：/docs/<随机 slug>，口令进入后可读 N 篇 Notion 镜像文章
#
# 🔴 为什么要有独立这一套，而不是直接放进主站：
#   这是**第二个站点**。它不该有主站的品牌、导航、营销入口，
#   也不该被搜索引擎看到。唯一入口是一串只有站主知道的随机路径。
#
# 🔴 为什么根挂载（StaticFiles）前面占位很重要：
#   文末 StaticFiles(html=True) 挂在 "/" 上会吞掉一切未匹配路径。
#   镜像站的 404 若落到它手里，会返回挂着主站品牌的 404 页，
#   等于告诉探测者「这个路径存在且属于 lanche.website」。
#   所以这里对**任何** /docs/... 都自己接住，不匹配的统一回主站 404 语义。
# ==========================================================================

_MIRROR_COOKIE = "lanmir"


def _noindex(resp):
    """给镜像站所有响应打 noindex。

    meta robots 只对 HTML 生效；图片、附件这类二进制响应必须靠响应头。
    """
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, noimageindex"
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/docs/{full:path}", include_in_schema=False)
async def docs_view(full: str, request: Request):
    full = (full or "").strip("/")
    slug_cfg, _pwd = mirror.creds()
    if not mirror.enabled():
        return _noindex(Response(content="Not Found", status_code=404))

    parts = [p for p in full.split("/") if p]
    if not parts or parts[0] != slug_cfg:
        # 路径不对：一律当成不存在，不提示「差一点对了」
        return _noindex(Response(content="Not Found", status_code=404))

    base = "/docs/" + slug_cfg
    ip = _client_ip(request)

    # ---------- 资产（图片/附件）：未登录一律 404，不返回任何内容 ----------
    # 🔴 len(parts) 必须先判：parts 可能只有一段（就是目录页本身），
    #    直接 parts[1] 会 IndexError → 500，而 500 会把整个镜像站打挂，
    #    看起来像「密码门坏了」，实际是索引越界。
    if len(parts) >= 2 and parts[1] == "assets" and len(parts) >= 4:
        if not mirror.verify_token(request.cookies.get(_MIRROR_COOKIE, "")):
            return _noindex(Response(content="Not Found", status_code=404))
        # 只允许数字命名的导出资产，杜绝 ../ 之类的路径穿越
        doc_slug, fname = parts[2], parts[3]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_slug) or \
           not re.fullmatch(r"[0-9]{3}\.[A-Za-z0-9]{1,5}", fname):
            return _noindex(Response(content="Not Found", status_code=404))
        fp = mirror.MIRROR_DIR / "assets" / doc_slug / fname
        if not fp.is_file():
            return _noindex(Response(content="Not Found", status_code=404))
        media = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        return _noindex(FileResponse(str(fp), media_type=media))

    # ---------- 口令校验 ----------
    authed = mirror.verify_token(request.cookies.get(_MIRROR_COOKIE, ""))
    if not authed:
        if mirror.is_locked(ip):
            left = mirror.lock_left(ip)
            body = mirror.gate_page(f"尝试次数过多，请 {max(1, left // 60)} 分钟后再试。")
            return _noindex(Response(content=body, media_type="text/html"))
        return _noindex(Response(content=mirror.gate_page(), media_type="text/html"))

    # ---------- 已登录：目录页 / 正文页 ----------
    if len(parts) == 1:
        return _noindex(Response(content=mirror.shelf_page(base), media_type="text/html"))

    doc_slug = parts[1]
    if doc_slug.endswith(".html"):
        doc_slug = doc_slug[:-5]          # 导出正文里的相对链接带 .html 尾巴
    doc = mirror.find_doc(doc_slug)
    if not doc:
        return _noindex(Response(content="Not Found", status_code=404))
    return _noindex(Response(content=mirror.doc_page(base, doc), media_type="text/html"))


@app.post("/docs/{full:path}", include_in_schema=False)
async def docs_unlock(full: str, request: Request):
    """口令提交。这里只处理目录页那个表单，资产路径不提供 POST。"""
    full = (full or "").strip("/")
    slug_cfg, _pwd = mirror.creds()
    if not mirror.enabled():
        return _noindex(Response(content="Not Found", status_code=404))

    parts = [p for p in full.split("/") if p]
    if not parts or parts[0] != slug_cfg:
        return _noindex(Response(content="Not Found", status_code=404))

    ip = _client_ip(request)
    if mirror.is_locked(ip):
        left = mirror.lock_left(ip)
        body = mirror.gate_page(f"尝试次数过多，请 {max(1, left // 60)} 分钟后再试。")
        return _noindex(Response(content=body, media_type="text/html"))

    form = await request.form()
    pwd = str(form.get("pwd", ""))
    if not mirror.check_password(pwd):
        mirror.note_fail(ip)
        msg = "密码不对，请重试。"
        if mirror.is_locked(ip):
            msg = "尝试次数过多，请 15 分钟后再试。"
        return _noindex(Response(content=mirror.gate_page(msg), media_type="text/html"))

    mirror.note_ok(ip)
    # 回到「他本来想看的地方」而不是永远跳回目录页。
    # 场景：朋友被直接发了一篇文章的深链接，输完密码应该落在那篇文章上，
    #      而不是被扔回目录再让他再点一次。
    target = "/docs/" + slug_cfg
    rest = parts[1] if len(parts) >= 2 else ""
    if rest:
        doc_slug = rest[:-5] if rest.endswith(".html") else rest
        if mirror.find_doc(doc_slug):
            target = "/docs/" + slug_cfg + "/" + doc_slug
    resp = RedirectResponse(url=target, status_code=303)
    # Path 限定在这个私密目录下：别的业务路径不会带上这枚 Cookie
    resp.set_cookie(
        _MIRROR_COOKIE,
        mirror.issue_token(),
        max_age=mirror._ttl(),
        httponly=True,
        samesite="lax",
        secure=True,
        path="/docs/" + slug_cfg,
    )
    return _noindex(resp)


class FeedbackRequest(BaseModel):
    contact: str = ""
    content: str = ""


class EventRequest(BaseModel):
    name: str
    session_id: str = ""
    props: dict = {}


# ============ G-01：业务事件埋点入口 ============
#
# 前端事件采集（enter_tool / click_generate / click_export / click_buy）走这里。
# 后端事件（generate_done / export_done / signup_complete / login_complete /
# order_created / payment_success）直接在对应路由里调 admin.log_event()。
#
# 设计要点：
#   - 公开 POST：免登录、免鉴权——埋点门槛越低越准
#   - 限流：按 IP 防脚本刷脏数据；按事件名白名单防日志注入
#   - 不读敏感信息：props 长度上限 + 字段名白名单可选
#   - 错误静默：埋点接口失败返回 200（不让前端被自己影响）
_EVENT_LIMIT = 60              # 同一 IP 每 60 秒最多 60 条
_EVENT_WINDOW = 60
_EVENT_PROPS_MAX = 2000        # props 序列化后字节上限


@app.post("/api/event")
def submit_event(req: EventRequest, request: Request):
    """业务事件埋点上报（G-01 漏斗）。错误一律静默返回 200。"""
    try:
        name = (req.name or "").strip()
        if name not in admin.FUNNEL_EVENTS:
            return {"ok": True}        # 未知事件不报错，免得污染前端
        ip = _client_ip(request)
        # 限流：单 IP 在窗口内最多 _EVENT_LIMIT 条
        rl_key = f"ip:{ip or 'unknown'}"
        if _rate_limited("event", rl_key, _EVENT_LIMIT, _EVENT_WINDOW):
            return {"ok": True}
        # props 长度限制
        import json as _json
        try:
            props_str = _json.dumps(req.props or {}, ensure_ascii=False)
        except Exception:
            return {"ok": True}
        if len(props_str) > _EVENT_PROPS_MAX:
            return {"ok": True}
        user = _auth_user(request)
        email = user["email"] if user else ""
        admin.log_event(
            name=name,
            email=email,
            session_id=(req.session_id or "").strip()[:64],
            ip=ip,
            props=req.props or {},
        )
        return {"ok": True}
    except Exception:
        return {"ok": True}


# S-03：反馈是免登录可提交、还会转发到钉钉群的通道，必须防刷 + 防注入。
_FEEDBACK_CONTENT_MAX = 1000   # 正文上限（字符）
_FEEDBACK_CONTACT_MAX = 200    # 联系方式上限
_FEEDBACK_LIMIT = 3            # 同一身份每 10 分钟最多 3 条
_FEEDBACK_WINDOW = 600

# 钉钉 Markdown 注入面：反引号能逃逸行内代码，*/# 能伪造排版，[] 能塞链接。
# 只转义这五类最小必要字符，避免把中文标点和正常短横打出反斜杠。
_MD_INJECT_RE = re.compile(r"([\\`*#\[\]])")


def _md_escape(s: str) -> str:
    return _MD_INJECT_RE.sub(r"\\\1", s or "")


@app.post("/api/feedback")
def submit_feedback(req: FeedbackRequest, request: Request):
    content = (req.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="反馈内容不能为空")
    if len(content) > _FEEDBACK_CONTENT_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"反馈内容请控制在 {_FEEDBACK_CONTENT_MAX} 字以内（当前 {len(content)} 字）",
        )
    contact = (req.contact or "").strip()
    if len(contact) > _FEEDBACK_CONTACT_MAX:
        raise HTTPException(status_code=400, detail="联系方式过长，请检查后重试")

    user = _auth_user(request)
    user_email = user["email"] if user else ""
    ip = _client_ip(request)

    # 限流身份：登录用户按邮箱，匿名按 IP。内存窗口与其他匿名接口同一前提
    # （单进程 uvicorn；多 worker 时需换共享存储，见 _rate_limited 上方注释）。
    rl_key = f"user:{user_email}" if user_email else f"ip:{ip or 'unknown'}"
    if _rate_limited("feedback", rl_key, _FEEDBACK_LIMIT, _FEEDBACK_WINDOW):
        raise HTTPException(status_code=429, detail="提交太频繁，请稍后再试")

    try:
        from app import notifier
        # 换行压成空格：正文在列表项里拼接，保留换行能打断 Markdown 列表结构。
        safe_content = _md_escape(content).replace("\r", " ").replace("\n", " ")
        msg = (
            f"### 网站问题与建议反馈\n\n"
            f"- **反馈内容**：{safe_content}\n"
            f"- **联系方式**：{_md_escape(contact) or '(未留)'}\n"
            f"- **登录用户**：{_md_escape(user_email) or '(未登录)'}\n"
            f"- **来源 IP**：`{_md_escape(ip)}`\n"
        )
        notifier.send_text(msg)
    except Exception:
        pass

    return {"ok": True, "message": "感谢你的反馈！我们会尽快跟进处理。"}


class _FingerprintedStatic(StaticFiles):
    """带 ?v= 指纹的静态请求下发一年 immutable 缓存。

    指纹由 _bust_assets() 按文件内容生成：内容变 → URL 变 → 浏览器必然重新
    拉取。所以对带指纹的请求可以放心给超长缓存；没带指纹的请求维持原样
    （etag 协商），行为与改造前完全一致。
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        try:
            q = (scope.get("query_string") or b"").decode("latin-1")
        except Exception:
            q = ""
        if "v=" in q:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


# /AI-Anki 下的静态资源。
# 把 static 目录整个挂到 /AI-Anki 上，这样 /AI-Anki/style.css 与
# /AI-Anki/app.js 都能取到。必须放在根挂载**之前**，否则被根的
# StaticFiles 先吞掉（Starlette 按注册顺序匹配）。
app.mount(SUB_PATH, _FingerprintedStatic(directory=str(STATIC_DIR)), name="ai-anki-static")

# ============ /api/ 兜底：不存在的接口必须回 JSON ============
#
# 为什么需要这一条（实测踩坑）：
#   StaticFiles(html=True) 挂在 "/" 上时，**它自己**会在目录里找 404.html
#   并用 404 状态返回。根挂载会吞掉一切未匹配路径，所以 /api/xxx 这种
#   「不存在的接口」也被喂了一页 HTML。
#   后果：前端 res.json() 直接抛解析错误，把一次清晰的「接口不存在」
#   变成一次难以定位的崩溃。
#
#   注意：此时请求根本没走到 FastAPI 的异常处理链，光靠
#   @app.exception_handler(404) 是拦不住的——因为压根没有异常被抛出，
#   StaticFiles 是「正常返回」了这个 404 响应。
#
# 所以修法是在根挂载之前插一条 API 兜底路由：所有真实接口都在本文件
# 更靠前的位置注册、会先命中；走到这里的，必然是没人认领的 /api/ 路径。
# Starlette 按注册顺序匹配，故顺序是：真实接口 → 本条兜底 → 根静态挂载。

@app.api_route(
    "/api/{_unmatched:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
)
async def _api_not_found(_unmatched: str):
    return JSONResponse(
        {"detail": f"接口不存在：/api/{_unmatched}"}, status_code=404
    )


# 静态资源挂载（放最后，避免覆盖 /api 与上面的页面路由）
app.mount("/", _FingerprintedStatic(directory=str(STATIC_DIR), html=True), name="static")


# ============ 自定义 404 页面 ============
#
# 为什么按「状态码 404」注册而不是按异常类：
#   按异常类（StarletteHTTPException）注册会接管 401/402/400/422 等
#   所有 HTTP 错误，等于把 FastAPI 默认的响应格式也一并改写，
#   风险面太大。按状态码注册只影响 404，其余错误行为完全不变。
#
# 为什么还要区分 /api/：
#   API 客户端（前端 fetch）期待的是 JSON。若对 /api/xxx 也返回一页
#   HTML，前端 res.json() 会直接抛解析错误，把一个「接口不存在」
#   变成一次难以定位的崩溃。所以 API 路径保持 JSON 语义。
#
# 注意本条与上面那条 API 兜底路由是**互补关系**，不是重复：
#   兜底路由负责「路径压根没匹配上任何东西」的情况（占比 99%，
#   包括 /api/xxx 不存在）；
#   本 handler 负责「路由匹配上了、但处理函数内部主动 raise 404」
#   的情况——那种 404 是异常，走的是 FastAPI 异常处理链，兜底路由
#   接不到。两条都在，才覆盖完整。

@app.exception_handler(404)
async def _not_found_handler(request: Request, exc):
    if request.url.path.startswith("/api/"):
        detail = getattr(exc, "detail", None) or "Not Found"
        return JSONResponse({"detail": detail}, status_code=404)
    return FileResponse(str(STATIC_DIR / "404.html"), status_code=404)

