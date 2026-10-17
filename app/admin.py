"""
管理后台（/status）后端：独立账号认证 + 站点统计埋点 + 系统信息采集。

设计要点：
- 管理员账号走**独立环境变量**（ADMIN_USER / ADMIN_PASS），与前台邮箱用户体系完全隔离，
  不占用 users 表，也不会被普通用户登录逻辑影响。
- Token：登录成功后发一个 HMAC 签名的短 token（密钥由 ADMIN_PASS 派生），
  存 admin_sessions 表，带过期时间。不引入额外依赖。
- 埋点：access_log 记录每次 HTTP 请求；generate_log 记录每次卡片生成。
- 统计：访问总数 / UV / PV / 生成卡片数 / 各 API 健康状态 / uptime。

表：
- access_log:   请求日志（path/method/status/ip/ua/created_at）
- generate_log: 生成记录（email/cards/tokens/credits/template/created_at）
- api_health:   各 LLM 供应商最近一次调用结果（name/ok/latency/checked_at）
- admin_sessions: 管理员会话（token/created_at/expires_at）
"""
import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path

from app import config

_DB_PATH = Path(config.database_path()).resolve()

ADMIN_SESSION_TTL = 12 * 3600   # 管理员会话 12 小时
ACCESS_LOG_KEEP_DAYS = 30       # 访问日志保留 30 天
QUOTA_ADJUST_MAX = 100000.0     # 单次手动加/减积分上限（防误操作）


def _conn() -> sqlite3.Connection:
    # 统一连接出口（WAL/busy_timeout=10s），见 app/config.py B-02
    return config.connect_db()


# ============ 初始化 ============

def init_db() -> None:
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS access_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            path       TEXT,
            method     TEXT,
            status     INTEGER,
            ip         TEXT DEFAULT '',
            ua         TEXT DEFAULT '',
            created_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_access_created ON access_log(created_at);

        CREATE TABLE IF NOT EXISTS generate_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            email      TEXT DEFAULT '',
            cards      INTEGER DEFAULT 0,
            tokens     INTEGER DEFAULT 0,
            credits    REAL DEFAULT 0,
            template   TEXT DEFAULT '',
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS api_health (
            name       TEXT PRIMARY KEY,
            ok         INTEGER DEFAULT 0,
            latency    REAL DEFAULT 0,
            detail     TEXT DEFAULT '',
            checked_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS admin_sessions (
            token      TEXT PRIMARY KEY,
            created_at INTEGER,
            expires_at INTEGER
        );

        -- WebAuthn 凭据（passkey / Touch ID / Face ID）。2026-10-11 起的管理后台主登录方式。
        -- 只存**公钥**：私钥永不离开用户认证器（安全芯片 / iCloud 钥匙串）。
        -- credential_id 用 base64url（与浏览器回执的 rawId 同编码），便于直接比对。
        CREATE TABLE IF NOT EXISTS admin_webauthn_credentials (
            credential_id TEXT PRIMARY KEY,     -- base64url
            public_key    BLOB NOT NULL,        -- COSE 公钥字节
            sign_count    INTEGER DEFAULT 0,    -- 签名计数（同步型 passkey 常为 0）
            device_type   TEXT DEFAULT '',      -- single_device / multi_device
            backed_up     INTEGER DEFAULT 0,    -- 是否已备份（可跨设备同步）
            transports    TEXT DEFAULT '[]',    -- JSON 数组，如 ["internal"]
            nickname      TEXT DEFAULT '',      -- 用户给的备注名
            aaguid        TEXT DEFAULT '',      -- 认证器型号标识
            created_at    INTEGER,
            last_used_at  INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS announcements (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            title      TEXT DEFAULT '',
            content    TEXT,
            level      TEXT DEFAULT 'info',   -- info / warning / success
            active     INTEGER DEFAULT 1,     -- 1 生效 / 0 已撤回
            expires_at INTEGER DEFAULT 0,     -- 0 = 永不过期
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS announcement_reads (
            announcement_id INTEGER,
            email           TEXT,
            created_at      INTEGER,
            PRIMARY KEY (announcement_id, email)
        );

        CREATE TABLE IF NOT EXISTS quota_adjust_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            email      TEXT,
            amount     REAL DEFAULT 0,
            reason     TEXT DEFAULT '',
            quota_after REAL DEFAULT 0,
            created_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_quota_adjust_email ON quota_adjust_log(email);

        -- ============ 漏斗埋点（G-01）============
        -- 业务事件：用于分析「访问 → 进工具 → 点生成 → 生成完成 → 导出 → 注册 → 支付」漏斗。
        -- 与 access_log 的差异：access_log 是 HTTP 请求层（路径/方法/状态），
        -- events 是**业务事件层**（用户做了什么、走到了哪一步）。
        -- 两者并存：access_log 回答「路径流量」，events 回答「转化率」。
        CREATE TABLE IF NOT EXISTS events (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,           -- 事件名：enter_tool / click_generate / generate_done / ...
            email      TEXT DEFAULT '',         -- 登录用户邮箱（漏斗按登录/匿名拆分）
            session_id TEXT DEFAULT '',         -- 前端生成的 UUID（同一会话多事件聚合）
            ip         TEXT DEFAULT '',         -- 匿名用户用 IP 关联
            props      TEXT DEFAULT '',         -- 额外属性（JSON 字符串，按事件不同）
            created_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_events_name_created ON events(name, created_at);
        CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
        CREATE INDEX IF NOT EXISTS idx_events_email ON events(email);
        """)


# ============ 管理员认证 ============

def _admin_creds() -> tuple:
    """管理员账号密码（环境变量，默认 admin / 无密码则禁用登录）。"""
    user = os.getenv("ADMIN_USER", "admin").strip()
    pwd = os.getenv("ADMIN_PASS", "").strip()
    return user, pwd


def _sign(payload: str) -> str:
    """用 ADMIN_PASS 派生密钥做 HMAC 签名。"""
    _, pwd = _admin_creds()
    key = hashlib.sha256(("ankicraft-admin:" + pwd).encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def issue_session() -> dict:
    """签发一个新的管理员会话 token。

    从 admin_login 里抽出来，供 **passkey 登录**复用（那条路径没有密码可比）。
    返回 {ok, token, expires_in}。
    """
    now = int(time.time())
    raw = f"{secrets.token_urlsafe(24)}.{now}"
    token = f"{raw}.{_sign(raw)}"
    with _conn() as c:
        c.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
        c.execute(
            "INSERT INTO admin_sessions (token, created_at, expires_at) VALUES (?, ?, ?)",
            (token, now, now + ADMIN_SESSION_TTL),
        )
    return {"ok": True, "token": token, "expires_in": ADMIN_SESSION_TTL}


def admin_login(user: str, password: str) -> dict:
    """
    管理员登录。返回 {ok, token, expires_in} 或 {ok: False, message}。
    使用 hmac.compare_digest 做常数时间比较，防时序攻击。
    """
    real_user, real_pwd = _admin_creds()
    if not real_pwd:
        return {"ok": False, "message": "管理后台未配置密码（请在 .env 设置 ADMIN_PASS）"}

    u_ok = hmac.compare_digest((user or "").strip(), real_user)
    p_ok = hmac.compare_digest((password or "").strip(), real_pwd)
    if not (u_ok and p_ok):
        return {"ok": False, "message": "账号或密码不正确"}

    return issue_session()


def verify_admin(token: str) -> bool:
    """校验管理员 token（查库 + 过期检查 + 签名校验）。"""
    token = (token or "").strip()
    if not token or token.count(".") != 2:
        return False
    raw, ts, sig = token.rsplit(".", 1)[0], None, None
    parts = token.split(".")
    raw = parts[0] + "." + parts[1]
    sig = parts[2]
    if not hmac.compare_digest(sig, _sign(raw)):
        return False
    now = int(time.time())
    with _conn() as c:
        row = c.execute(
            "SELECT 1 FROM admin_sessions WHERE token = ? AND expires_at >= ?",
            (token, now),
        ).fetchone()
    return row is not None


def admin_logout(token: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM admin_sessions WHERE token = ?", ((token or "").strip(),))


# ============ 埋点 ============
#
# access_log 的写入策略：**内存队列 + 批量落库**
#
# 为什么不能每个请求同步写一条：
#   线上是 2 核 2G + SQLite。原实现每个 HTTP 请求都在中间件里同步
#   INSERT 一次，等于把所有并发请求串行化到一把写锁上。
#   一旦有爬虫扫描或多用户并发，就极易触发 `database is locked`——
#   而这会直接表现为**用户请求失败**，不只是埋点丢数据。
#   这个坑本项目已在支付充值链路踩过一次（见 MEMORY 的「SQLite 事务内
#   绝不能另开连接写同一个库」）。
#
# 现在的做法：
#   - 中间件只往 deque 里 append（纯内存，纳秒级，无锁竞争）
#   - 累积到 _ACCESS_FLUSH_SIZE 条，或距上次落库超过 _ACCESS_FLUSH_SECS 秒，
#     才做一次 executemany 批量写入
#   - 队列有上限，满了丢**最旧**的（埋点数据可以丢，主流程绝不能阻塞）
#
# 代价：进程被 kill -9 时，最多丢失最近一小批埋点。
# 这个代价是可接受的——access_log 是统计分析用的，不是审计日志。

_ACCESS_QUEUE = deque(maxlen=5000)   # 满时自动丢弃最旧的一条
_ACCESS_LOCK = threading.Lock()
# 初始化为「现在」，而不是 0.0。
# 用 0.0 的话，进程刚启动时 now - 0.0 是个巨大的数，会立刻超过
# _ACCESS_FLUSH_SECS，导致**第一个请求**就触发一次落库——
# 既违背攒批初衷，也让启动瞬间多一次磁盘写。
_ACCESS_LAST_FLUSH = time.time()
_ACCESS_FLUSH_SIZE = 30              # 攒够 30 条落一次
_ACCESS_FLUSH_SECS = 15.0            # 或者最多等 15 秒


def _skip_access_log(path: str, ip: str) -> bool:
    """判断这条访问是否不该埋点。"""
    # 跳过管理后台自身，避免污染统计
    if path.startswith("/api/admin") or path.startswith("/status"):
        return True
    # 跳过容器内健康检查（Docker 网关 IP，会污染 UV）
    if path == "/api/health" and (ip.startswith("172.") or ip.startswith("127.")):
        return True
    # 跳过静态资源与图标（只统计页面与 API）
    # 注意：前端资源挂在**根路径**（/app.js、/style.css），不是 /static/，
    # 所以必须按扩展名过滤——否则每次页面加载都产生 3~4 条无意义埋点，
    # 把 PV 统计灌成垃圾数据。
    if path in ("/favicon.ico",) or path.endswith(
        (".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico",
         ".js", ".css", ".map", ".woff", ".woff2", ".ttf")
    ):
        return True
    return False


def _flush_access_log(force: bool = False) -> int:
    """
    把队列里的访问记录批量落库。返回写入条数。

    force=True 时忽略阈值立即写（用于进程退出前的兜底 flush）。
    """
    global _ACCESS_LAST_FLUSH
    now = time.time()
    with _ACCESS_LOCK:
        n = len(_ACCESS_QUEUE)
        if n == 0:
            return 0
        if not force:
            if n < _ACCESS_FLUSH_SIZE and (now - _ACCESS_LAST_FLUSH) < _ACCESS_FLUSH_SECS:
                return 0
        # 一次性取出当前所有，避免持锁时间过长
        batch = [_ACCESS_QUEUE.popleft() for _ in range(n)]
        _ACCESS_LAST_FLUSH = now

    try:
        with _conn() as c:
            c.executemany(
                "INSERT INTO access_log (path, method, status, ip, ua, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            # 低频清理（1/20 概率触发，避免每次都跑 DELETE）
            if secrets.randbelow(20) == 0:
                c.execute("DELETE FROM access_log WHERE created_at < ?",
                          (int(now) - ACCESS_LOG_KEEP_DAYS * 86400,))
        return len(batch)
    except Exception:
        # 落库失败：不重试、不阻塞（埋点绝不影响主流程）
        return 0


def log_access(path: str, method: str, status: int, ip: str = "", ua: str = "") -> None:
    """记录一次请求（仅入内存队列，不做磁盘 IO）。错误静默。"""
    try:
        if _skip_access_log(path, ip):
            return
        _ACCESS_QUEUE.append((
            path[:200], method[:10], int(status), ip[:64], ua[:300],
            int(time.time()),
        ))
        # 达到阈值才落库；这是本函数唯一的磁盘操作，且频率被严格控制
        _flush_access_log()
    except Exception:
        pass


def flush_access_log_on_exit() -> None:
    """进程退出前的兜底：把队列里剩余的埋点写完。"""
    try:
        _flush_access_log(force=True)
    except Exception:
        pass


def log_generate(email: str, cards: int, tokens: int, credits: float,
                 template: str = "") -> None:
    """记录一次卡片生成。错误静默。"""
    try:
        with _conn() as c:
            c.execute(
                "INSERT INTO generate_log (email, cards, tokens, credits, template, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (email or "", int(cards), int(tokens), float(credits),
                 template or "", int(time.time())),
            )
    except Exception:
        pass


def log_api_health(name: str, ok: bool, latency: float = 0.0, detail: str = "") -> None:
    """记录某模型供应商最近一次调用结果。错误静默。"""
    try:
        with _conn() as c:
            c.execute(
                "INSERT INTO api_health (name, ok, latency, detail, checked_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
                "ok=excluded.ok, latency=excluded.latency, detail=excluded.detail, "
                "checked_at=excluded.checked_at",
                (name, 1 if ok else 0, float(latency), detail[:300], int(time.time())),
            )
    except Exception:
        pass


# ============ 漏斗埋点（G-01）============
#
# 与 access_log 的设计哲学一致：
#   - 内存队列 + 批量落库，埋点 IO 绝不影响主流程
#   - 进程被 kill -9 时最多丢最近一小批，可接受（埋点不是审计）
#
# 与 access_log 的差异：
#   - 独立队列、独立 flush 阈值（事件量小、批次更大更省 IO）
#   - 名字白名单：未知事件名直接丢弃，防日志注入与脏数据
#
# 已知事件名清单（漏斗步骤）。前端 `/api/event` 入口按此校验。
FUNNEL_EVENTS = frozenset({
    "enter_tool",       # 进 /app 工具页（前端，进入页面时上报）
    "click_generate",   # 点「生成」按钮（前端）
    "generate_done",    # 生成完成（后端，SSE done 事件后）
    "generate_fail",    # 生成失败（后端，落地错误时）
    "click_export",     # 点「导出」按钮（前端）
    "export_done",      # 导出成功（后端，POST /api/generate/export 成功）
    "signup_complete",  # 注册成功（后端）
    "login_complete",   # 登录成功（后端）
    "click_buy",        # 点购买按钮（前端）
    "order_created",    # 订单创建（后端，POST /api/orders/create）
    "payment_success",  # 支付回调成功（后端）
})

_EVENT_QUEUE = deque(maxlen=10000)
_EVENT_LOCK = threading.Lock()
_EVENT_LAST_FLUSH = time.time()
_EVENT_FLUSH_SIZE = 20
_EVENT_FLUSH_SECS = 30.0


def _flush_event_log(force: bool = False) -> int:
    """把队列里的 events 批量落库。返回写入条数。"""
    global _EVENT_LAST_FLUSH
    now = time.time()
    with _EVENT_LOCK:
        n = len(_EVENT_QUEUE)
        if n == 0:
            return 0
        if not force:
            if n < _EVENT_FLUSH_SIZE and (now - _EVENT_LAST_FLUSH) < _EVENT_FLUSH_SECS:
                return 0
        batch = [_EVENT_QUEUE.popleft() for _ in range(n)]
        _EVENT_LAST_FLUSH = now
    try:
        with _conn() as c:
            c.executemany(
                "INSERT INTO events (name, email, session_id, ip, props, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            if secrets.randbelow(20) == 0:
                c.execute(
                    "DELETE FROM events WHERE created_at < ?",
                    (int(now) - 90 * 86400,),
                )
        return len(batch)
    except Exception:
        return 0


def log_event(name: str, email: str = "", session_id: str = "",
              ip: str = "", props: dict = None) -> None:
    """记录一个业务事件（漏斗埋点）。

    name        事件名，必须在 FUNNEL_EVENTS 白名单内
    email       登录用户邮箱（匿名留空）
    session_id  前端 UUID（同一会话聚合；匿名留空）
    ip          客户端 IP（匿名用户用此关联）
    props       额外属性字典（会 JSON 序列化）

    错误静默——埋点绝不影响主流程。
    """
    try:
        if name not in FUNNEL_EVENTS:
            return
        import json as _json
        props_str = _json.dumps(props or {}, ensure_ascii=False, separators=(",", ":"))
        _EVENT_QUEUE.append((
            str(name)[:64],
            str(email or "")[:200],
            str(session_id or "")[:64],
            str(ip or "")[:64],
            props_str[:1000],
            int(time.time()),
        ))
        _flush_event_log()
    except Exception:
        pass


def flush_event_log_on_exit() -> None:
    """进程退出前的兜底：把 events 队列里剩余的埋点写完。"""
    try:
        _flush_event_log(force=True)
    except Exception:
        pass


def get_funnel(days: int = 14) -> dict:
    """返回最近 N 天的漏斗数据：每个事件的唯一会话数（按 session_id / ip 聚合）。

    转化率 = 当前步 / 上一步（按 FUNNEL_EVENTS 的顺序）。
    """
    cutoff = int(time.time()) - days * 86400
    with _conn() as c:
        rows = c.execute(
            "SELECT name, COUNT(DISTINCT COALESCE(NULLIF(session_id, ''), ip)) AS u "
            "FROM events WHERE created_at >= ? AND ip != '' "
            "GROUP BY name",
            (cutoff,),
        ).fetchall()
    counts = {r["name"]: int(r["u"]) for r in rows}

    steps = [
        ("enter_tool",      "进入工具页"),
        ("click_generate",  "点击生成"),
        ("generate_done",   "生成完成"),
        ("click_export",    "点击导出"),
        ("export_done",     "导出成功"),
        ("signup_complete", "完成注册"),
        ("click_buy",       "点击购买"),
        ("order_created",   "创建订单"),
        ("payment_success", "支付成功"),
    ]
    funnel = []
    prev = 0
    for name, label in steps:
        n = counts.get(name, 0)
        rate = (n / prev * 100.0) if prev > 0 else None
        funnel.append({
            "name": name,
            "label": label,
            "count": n,
            "conversion_rate": round(rate, 1) if rate is not None else None,
        })
        prev = n if n > 0 else prev
    return {
        "days": days,
        "updated_at": int(time.time()),
        "funnel": funnel,
    }


# ============ 统计查询 ============

def stats_overview() -> dict:
    """概览：访问总数 / 今日 PV·UV / 生成卡片数 / 用户数 / 订单数。"""
    now = int(time.time())
    day_start = now - (now % 86400)
    with _conn() as c:
        def one(sql, args=()):
            r = c.execute(sql, args).fetchone()
            return r[0] if r else 0

        total_visits = one("SELECT COUNT(*) FROM access_log")
        today_pv = one("SELECT COUNT(*) FROM access_log WHERE created_at >= ?", (day_start,))
        today_uv = one("SELECT COUNT(DISTINCT ip) FROM access_log WHERE created_at >= ?",
                       (day_start,))
        total_uv = one("SELECT COUNT(DISTINCT ip) FROM access_log")
        # 「页面浏览」只算真实页面路由，不含 API。
        # /AI-Anki 是推广入口，必须一起统计，否则外链带来的访问量在
        # 后台永远看不到（会误判成「推广没效果」）。
        page_views = one("SELECT COUNT(*) FROM access_log WHERE method = 'GET' "
                         "AND status = 200 "
                         "AND path IN ('/', '/app', '/intro', '/AI-Anki')")

        gen_total = one("SELECT COALESCE(SUM(cards), 0) FROM generate_log")
        gen_batches = one("SELECT COUNT(*) FROM generate_log")
        gen_tokens = one("SELECT COALESCE(SUM(tokens), 0) FROM generate_log")
        gen_credits = one("SELECT COALESCE(SUM(credits), 0) FROM generate_log")
        gen_today = one("SELECT COALESCE(SUM(cards), 0) FROM generate_log "
                        "WHERE created_at >= ?", (day_start,))

        users = one("SELECT COUNT(*) FROM users")
        orders_total = one("SELECT COUNT(*) FROM orders")
        orders_paid = one("SELECT COUNT(*) FROM orders WHERE state = 'paid'")
        orders_pending = one("SELECT COUNT(*) FROM orders WHERE state = 'pending'")
        orders_refunded = one("SELECT COUNT(*) FROM orders WHERE state = 'refunded'")
        revenue = one("SELECT COALESCE(SUM(CAST(price AS REAL)), 0) FROM orders "
                      "WHERE state = 'paid'")

    return {
        "visits": {
            "total": total_visits, "total_uv": total_uv,
            "today_pv": today_pv, "today_uv": today_uv,
            "page_views": page_views,
        },
        "generate": {
            "cards_total": gen_total, "batches": gen_batches,
            "cards_today": gen_today, "tokens_total": gen_tokens,
            "credits_total": round(gen_credits, 2),
        },
        "users": {"total": users},
        "orders": {
            "total": orders_total, "paid": orders_paid,
            "pending": orders_pending, "refunded": orders_refunded,
            "revenue": round(revenue, 2),
        },
    }


def list_orders(limit: int = 100, state: str = "") -> list:
    """全部订单（可按 state 过滤）。"""
    sql = ("SELECT out_order_id, order_id, product, state, quota_add, quota_granted, "
           "price, user_email, created_at, paid_at, refunded_at, raw_state FROM orders ")
    args = []
    if state:
        sql += "WHERE state = ? "
        args.append(state)
    sql += "ORDER BY created_at DESC LIMIT ?"
    args.append(int(limit))
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, args)]


def list_users(limit: int = 100) -> list:
    """
    用户列表（管理后台用）。
    附带：累计获得积分 / 累计消耗 / 生成次数 / 最近登录时间，便于运营判断。
    """
    with _conn() as c:
        rows = c.execute(
            "SELECT email, quota, nickname, vip, vip_expires_at, invited_by, created_at FROM users "
            "ORDER BY created_at DESC LIMIT ?", (int(limit),)
        ).fetchall()
        out = [dict(r) for r in rows]
        if not out:
            return out

        # 累计充值积分（已支付且已发放）
        earned = {}
        try:
            for r in c.execute(
                "SELECT user_email, SUM(quota_granted) AS s FROM orders "
                "WHERE state = 'paid' AND user_email != '' GROUP BY user_email"
            ):
                earned[r["user_email"]] = float(r["s"] or 0)
        except sqlite3.OperationalError:
            pass

        # 生成消耗
        spent, genc = {}, {}
        for r in c.execute(
            "SELECT email, SUM(credits) AS s, COUNT(*) AS n FROM generate_log "
            "GROUP BY email"
        ):
            if r["email"]:
                spent[r["email"]] = float(r["s"] or 0)
                genc[r["email"]] = int(r["n"] or 0)

        # 最近登录
        last = {}
        try:
            for r in c.execute(
                "SELECT email, MAX(created_at) AS t FROM sessions GROUP BY email"
            ):
                last[r["email"]] = int(r["t"] or 0)
        except sqlite3.OperationalError:
            pass

    for u in out:
        e = u["email"]
        u["total_earned"] = earned.get(e, 0.0)
        u["total_spent"] = spent.get(e, 0.0)
        u["gen_count"] = genc.get(e, 0)
        u["last_login"] = last.get(e, 0)
        # 会员状态：后台要能一眼看出「是订阅、还剩几天 / 还是永久」
        try:
            from app import auth as _auth
            st = _auth.vip_state(u.get("vip"), u.get("vip_expires_at"))
            u["vip_state"] = st["state"]
            u["vip_active"] = st["active"]
            u["vip_days_left"] = st["days_left"]
            u["vip_days_ago"] = st["days_ago"]
            u["vip_label"] = st["label"]
            # 对外展示口径：以「当前是否真的算会员」为准
            u["vip_effective"] = 1 if st["active"] else 0
        except Exception:
            u["vip_state"] = "none"
            u["vip_active"] = False
            u["vip_label"] = "普通用户"
            u["vip_effective"] = 0
    return out


def list_generates(limit: int = 50) -> list:
    with _conn() as c:
        rows = c.execute(
            "SELECT email, cards, tokens, credits, template, created_at FROM generate_log "
            "ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    return [dict(r) for r in rows]


def recent_access(limit: int = 60) -> list:
    """最近访问明细（只取页面/接口，供后台查看）。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT path, method, status, ip, created_at FROM access_log "
            "ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    return [dict(r) for r in rows]


def top_paths(limit: int = 10) -> list:
    with _conn() as c:
        rows = c.execute(
            "SELECT path, COUNT(*) AS n FROM access_log "
            "GROUP BY path ORDER BY n DESC LIMIT ?", (int(limit),)
        ).fetchall()
    return [dict(r) for r in rows]


def api_health_all() -> list:
    """所有模型供应商的最近健康状态。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT name, ok, latency, detail, checked_at FROM api_health "
            "ORDER BY name"
        ).fetchall()
    return [dict(r) for r in rows]


def order_daily(days: int = 14) -> list:
    """最近 N 天订单量与金额（按天聚合，供图表）。"""
    now = int(time.time())
    start = now - days * 86400
    with _conn() as c:
        rows = c.execute(
            "SELECT CAST((created_at / 86400) AS INTEGER) AS d, "
            "COUNT(*) AS n, "
            "COALESCE(SUM(CASE WHEN state='paid' THEN CAST(price AS REAL) ELSE 0 END), 0) AS amt "
            "FROM orders WHERE created_at >= ? GROUP BY d ORDER BY d",
            (start,),
        ).fetchall()
    return [{"day": int(r["d"]) * 86400, "count": r["n"], "amount": round(r["amt"], 2)}
            for r in rows]


def gen_daily(days: int = 14) -> list:
    """最近 N 天生成卡片数（按天聚合）。"""
    now = int(time.time())
    start = now - days * 86400
    with _conn() as c:
        rows = c.execute(
            "SELECT CAST((created_at / 86400) AS INTEGER) AS d, "
            "COALESCE(SUM(cards), 0) AS n FROM generate_log WHERE created_at >= ? "
            "GROUP BY d ORDER BY d", (start,)
        ).fetchall()
    return [{"day": int(r["d"]) * 86400, "cards": r["n"]} for r in rows]


# ============ 系统信息 ============

_BOOT_TS = time.time()


def system_info() -> dict:
    """进程 uptime / 内存 / 磁盘 / 数据库体积。"""
    import shutil
    info = {
        "uptime_sec": int(time.time() - _BOOT_TS),
        "now": int(time.time()),
        "pid": os.getpid(),
    }
    # 内存（RSS）
    try:
        rss = 0
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1]) * 1024
                    break
        if rss:
            info["memory_rss"] = rss
    except Exception:
        try:
            import resource
            info["memory_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        except Exception:
            pass
    # 磁盘（数据库所在分区）
    try:
        usage = shutil.disk_usage(str(_DB_PATH.parent))
        info["disk_total"] = usage.total
        info["disk_used"] = usage.used
        info["disk_free"] = usage.free
    except Exception:
        pass
    # 数据库体积
    try:
        info["db_size"] = _DB_PATH.stat().st_size
    except Exception:
        pass
    # 各表行数
    try:
        with _conn() as c:
            counts = {}
            for t in ("users", "orders", "access_log", "generate_log",
                      "task_rewards", "invite_records", "email_codes", "sessions"):
                try:
                    counts[t] = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                except Exception:
                    counts[t] = None
            info["tables"] = counts
    except Exception:
        pass
    return info


def notifier_status() -> dict:
    """钉钉推送在线状态（配置存在 + 最近一次发送结果）。"""
    from app import notifier
    webhook = ""
    try:
        webhook = notifier._webhook() or ""
    except Exception:
        pass
    return {
        "configured": bool(webhook),
        "masked": (webhook[:46] + "…") if webhook else "",
    }


def ai_providers_status() -> list:
    """
    AI 供应商配置与健康状态。
    返回每个 provider 的名称/类型（生成·质检）/是否配好 key/最近调用成功与否。
    """
    from app import config as cfg
    health = {h["name"]: h for h in api_health_all()}
    out = []
    for kind, lst in (("generation", cfg.GENERATION_PROVIDERS),
                      ("quality", cfg.QUALITY_PROVIDERS)):
        for p in lst:
            h = health.get(p.name, {})
            out.append({
                "name": p.name,
                "kind": kind,
                "model": p.model,
                "available": p.available,
                "last_ok": bool(h.get("ok")) if h else None,
                "last_latency": round(float(h.get("latency", 0) or 0), 2) if h else None,
                "last_checked": h.get("checked_at") if h else None,
                "last_detail": h.get("detail", "") if h else "",
            })
    return out


def test_providers() -> list:
    """
    逐个实测所有 AI 供应商，返回每个的「此刻是否真的能通」。

    用途：管理后台「测试 API」按钮。区别于 ai_providers_status()——
    那是读 api_health 表里「最近一次」的缓存结果，可能已经是几小时前的；
    这是**主动打一次真实请求**，立刻暴露「key 失效 / 额度耗尽 / 网关挂」。

    每个 provider 发一个最小请求（"只回复两个字：正常"），
    max_tokens 给 64 足够两个中文字，超时继承 provider 自己的 timeout。
    失败信息截断，避免把整段报错塞进返回。
    """
    import concurrent.futures

    from app import config as cfg
    from app.llm_client import _call_one

    TEST_MSG = [{"role": "user", "content": "只回复两个字：正常"}]

    def _test_one(p):
        t0 = time.time()
        try:
            # 🔴 max_tokens 给 256：推理模型（七牛/智谱/讯飞）会先吐思维链，
            #    64 太小会被思维链吃光 → finish_reason=length 空正文（假失败）。
            #    256 足够「思维链 + 两个字」都放下，才真正测出「模型能不能通」。
            content, _tokens = _call_one(p, TEST_MSG, 256, 0.0)
            return {
                "name": p.name,
                "kind": ("generation" if p in cfg.GENERATION_PROVIDERS else "quality"),
                "ok": True,
                "latency": round((time.time() - t0) * 1000, 0),
                "detail": (content or "").strip()[:40],
            }
        except Exception as e:  # noqa: BLE001
            return {
                "name": p.name,
                "kind": ("generation" if p in cfg.GENERATION_PROVIDERS else "quality"),
                "ok": False,
                "latency": round((time.time() - t0) * 1000, 0),
                "detail": str(e)[:120],
            }

    # 并发实测，但每 provider 内部已有信号量 + 熔断器兜底；
    # 这里用线程池并发所有 provider，整体更快。
    all_providers = list(cfg.GENERATION_PROVIDERS) + list(cfg.QUALITY_PROVIDERS)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(all_providers)) as ex:
        results = list(ex.map(_test_one, all_providers))
    # 按「生成在前、质检在后、原顺序」排回来
    order = {p.name: i for i, p in enumerate(all_providers)}
    results.sort(key=lambda r: order.get(r["name"], 999))
    return results


# ============ 用户管理（升级 / 加减积分 / 删除） ============

def _safe_exec(c, sql: str, args: tuple) -> int:
    """执行删除/更新语句；表不存在时返回 -1 而非崩溃（跨模块表结构解耦）。"""
    try:
        return c.execute(sql, args).rowcount
    except sqlite3.OperationalError:
        return -1


def get_user(email: str) -> dict:
    """取单个用户详情（含会员状态）。"""
    email = (email or "").strip().lower()
    with _conn() as c:
        r = c.execute(
            "SELECT email, quota, nickname, vip, vip_expires_at, invited_by, created_at FROM users "
            "WHERE email = ?", (email,)
        ).fetchone()
    if not r:
        return None
    out = dict(r)
    try:
        from app import auth as _auth
        vs = _auth.vip_state(out.get("vip"), out.get("vip_expires_at"))
        # 字段名与 list_users() 保持一致（vip_ 前缀），否则前端两处要记两套名字。
        out["vip_state"] = vs["state"]
        out["vip_active"] = vs["active"]
        out["vip_days_left"] = vs["days_left"]
        out["vip_days_ago"] = vs["days_ago"]
        out["vip_label"] = vs["label"]
        out["vip_effective"] = 1 if vs["active"] else 0
    except Exception:
        out.setdefault("vip_state", "none")
        out.setdefault("vip_label", "普通用户")
        out.setdefault("vip_effective", 0)
    return out


def set_vip(email: str, vip: bool, months: int = 0) -> dict:
    """升级 / 取消用户会员。

    vip=True, months=0 → 永久会员（vip=1, vip_expires_at=0）
    vip=True, months=N → 有效期 N 个自然月（从当前未过期的到期时间顺延）
    vip=False          → 取消：vip=0 且**同时清掉到期时间**。

    为什么取消时必须清 vip_expires_at：只把 vip 置 0 会留下一个未来的到期时间，
    vip_state() 会因此判定「仍在有效期内」，出现「已取消 VIP 却还显示会员」的矛盾。
    """
    email = (email or "").strip().lower()
    from app import auth as _auth

    with _conn() as c:
        row = c.execute("SELECT quota, nickname, vip, vip_expires_at FROM users WHERE email = ?",
                        (email,)).fetchone()
        if row is None:
            return {"ok": False, "message": "用户不存在"}

        if vip and int(months or 0) > 0:
            res = _auth.grant_subscription(email, months=int(months), conn=c)
            new_exp = int(res.get("expires_at") or 0)
            msg = f"已开通 {int(months)} 个月会员"
        elif vip:
            c.execute("UPDATE users SET vip = 1, vip_expires_at = 0 WHERE email = ?", (email,))
            new_exp = 0
            msg = "已升级为永久 VIP"
        else:
            c.execute("UPDATE users SET vip = 0, vip_expires_at = 0 WHERE email = ?", (email,))
            new_exp = 0
            msg = "已取消 VIP"

        row = c.execute("SELECT quota, nickname, vip, vip_expires_at FROM users WHERE email = ?",
                        (email,)).fetchone()

    st = _auth.vip_state(row["vip"], row["vip_expires_at"])
    return {"ok": True, "email": email, "vip": 1 if st["active"] else 0,
            "vip_expires_at": st["expires_at"], "vip_state": st["state"],
            "vip_label": st["label"],
            "quota": float(row["quota"]), "nickname": row["nickname"] or "",
            "message": msg}


def adjust_quota(email: str, amount: float, reason: str = "") -> dict:
    """手动加减积分（amount 可正可负），并写入 quota_adjust_log 审计。"""
    email = (email or "").strip().lower()
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "message": "积分数量无效"}
    if amount == 0:
        return {"ok": False, "message": "积分数量不能为 0"}
    if abs(amount) > QUOTA_ADJUST_MAX:
        return {"ok": False, "message": f"单次调整不能超过 {int(QUOTA_ADJUST_MAX)} 积分"}

    with _conn() as c:
        cur = c.execute("UPDATE users SET quota = quota + ? WHERE email = ?",
                        (amount, email))
        if cur.rowcount == 0:
            return {"ok": False, "message": "用户不存在"}
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
        quota = float(row["quota"])
        now = int(time.time())
        c.execute(
            "INSERT INTO quota_adjust_log (email, amount, reason, quota_after, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (email, amount, reason[:200], quota, now),
        )
    return {"ok": True, "email": email, "amount": amount, "quota": quota,
            "message": f"已{'增加' if amount > 0 else '扣减'} {abs(amount):g} 积分"}


def delete_user(email: str, keep_orders: bool = True) -> dict:
    """
    删除用户。
    keep_orders=True 时保留订单（订单是财务凭证，不应删），仅把 user_email 置空标注；
    False 则连同订单一起删。

    同时清理：sessions / email_codes / task_rewards / invite_codes /
              invite_records（作为邀请人或被邀请人）/ announcement_reads。
    """
    email = (email or "").strip().lower()
    now = int(time.time())
    with _conn() as c:
        row = c.execute("SELECT email FROM users WHERE email = ?", (email,)).fetchone()
        if row is None:
            return {"ok": False, "message": "用户不存在"}

        counts = {}
        for sql, args, key in (
            ("DELETE FROM sessions WHERE email = ?", (email,), "sessions"),
            ("DELETE FROM email_codes WHERE email = ?", (email,), "email_codes"),
            ("DELETE FROM task_rewards WHERE email = ?", (email,), "task_rewards"),
            ("DELETE FROM invite_codes WHERE email = ?", (email,), "invite_codes"),
            ("DELETE FROM invite_records WHERE inviter_email = ? OR invitee_email = ?",
             (email, email), "invite_records"),
            ("DELETE FROM announcement_reads WHERE email = ?", (email,), "announcement_reads"),
        ):
            counts[key] = _safe_exec(c, sql, args)

        if keep_orders:
            # 保留订单（财务凭证），仅解除归属
            counts["orders_unbound"] = _safe_exec(
                c, "UPDATE orders SET user_email = '' WHERE user_email = ?", (email,))
        else:
            counts["orders_deleted"] = _safe_exec(
                c, "DELETE FROM orders WHERE user_email = ?", (email,))

        c.execute("DELETE FROM users WHERE email = ?", (email,))
    return {"ok": True, "email": email, "cleaned": counts,
            "message": "用户已删除（订单已保留）" if keep_orders else "用户及关联数据已全部删除"}


def list_quota_adjusts(limit: int = 50) -> list:
    """手动积分调整审计记录。"""
    with _conn() as c:
        try:
            rows = c.execute(
                "SELECT email, amount, reason, quota_after, created_at "
                "FROM quota_adjust_log ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []


# ============ 全局通知 ============

def create_announcement(title: str, content: str, level: str = "info",
                        duration_hours: float = 0) -> dict:
    """
    发布全局通知。duration_hours=0 表示永不过期。
    """
    title = (title or "").strip()[:80]
    content = (content or "").strip()[:1000]
    if not content:
        return {"ok": False, "message": "通知内容不能为空"}
    if level not in ("info", "warning", "success"):
        level = "info"
    now = int(time.time())
    expires_at = 0
    if duration_hours and float(duration_hours) > 0:
        expires_at = now + int(float(duration_hours) * 3600)
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO announcements (title, content, level, active, expires_at, created_at) "
            "VALUES (?, ?, ?, 1, ?, ?)",
            (title, content, level, expires_at, now),
        )
        aid = cur.lastrowid
    return {"ok": True, "id": aid, "expires_at": expires_at,
            "message": "通知已发布"}


def list_announcements(limit: int = 30, include_inactive: bool = True) -> list:
    """管理员视角：全部通知（含已撤回/已过期）。"""
    sql = ("SELECT id, title, content, level, active, expires_at, created_at "
           "FROM announcements ")
    if not include_inactive:
        sql += "WHERE active = 1 "
    sql += "ORDER BY id DESC LIMIT ?"
    now = int(time.time())
    with _conn() as c:
        rows = [dict(r) for r in c.execute(sql, (int(limit),))]
    for r in rows:
        r["expired"] = bool(r["expires_at"] and r["expires_at"] < now)
    return rows


def revoke_announcement(aid: int) -> dict:
    """撤回通知（active=0）。"""
    with _conn() as c:
        cur = c.execute("UPDATE announcements SET active = 0 WHERE id = ?", (int(aid),))
        if cur.rowcount == 0:
            return {"ok": False, "message": "通知不存在"}
    return {"ok": True, "message": "通知已撤回"}


def delete_announcement(aid: int) -> dict:
    with _conn() as c:
        cur = c.execute("DELETE FROM announcements WHERE id = ?", (int(aid),))
        if cur.rowcount == 0:
            return {"ok": False, "message": "通知不存在"}
        c.execute("DELETE FROM announcement_reads WHERE announcement_id = ?", (int(aid),))
    return {"ok": True, "message": "通知已删除"}


def active_announcements(for_email: str = "", limit: int = 5) -> list:
    """
    前台视角：当前生效且该用户**未读**的通知。
    未登录用户（for_email 为空）也能收到，只是不记已读。
    """
    now = int(time.time())
    with _conn() as c:
        rows = c.execute(
            "SELECT id, title, content, level, expires_at, created_at "
            "FROM announcements WHERE active = 1 AND (expires_at = 0 OR expires_at > ?) "
            "ORDER BY id DESC LIMIT ?", (now, int(limit))
        ).fetchall()
        items = [dict(r) for r in rows]
        if for_email and items:
            read_ids = {r[0] for r in c.execute(
                "SELECT announcement_id FROM announcement_reads WHERE email = ?",
                ((for_email or "").strip().lower(),)
            )}
            items = [x for x in items if x["id"] not in read_ids]
    return items


def mark_announcement_read(email: str, aid: int) -> None:
    email = (email or "").strip().lower()
    if not email:
        return
    try:
        with _conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO announcement_reads (announcement_id, email, created_at) "
                "VALUES (?, ?, ?)", (int(aid), email, int(time.time())),
            )
    except Exception:
        pass
