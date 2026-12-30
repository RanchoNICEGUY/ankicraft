"""
邮箱验证码登录模块：防机器验证码 → 邮箱验证码 → 会话 token。

流程：
1. 前端 GET /api/auth/captcha 拿到 {captcha_id, svg}（SVG 扭曲字符图，防机器）。
2. 用户填邮箱 + 图中字符 → POST /api/auth/send-code
   （服务端先校验验证码，再限频，再发 6 位邮箱验证码，10 分钟有效）。
3. 用户填收到的验证码 → POST /api/auth/login
   （校验通过：老用户直接登录；新用户自动建号送 100 积分）
   → 返回 session token（30 天）。
4. 后续请求带 X-Auth-Token 头。

存储：与 app.db 同一个 SQLite（users / email_codes / sessions / captchas 表）。
"""
import hashlib
import hmac
import os
import random
import re
import secrets
import sqlite3
import time
from pathlib import Path

from app import config, mailer, credits

_DB_PATH = Path(config.database_path()).resolve()

CODE_TTL = 10 * 60            # 邮箱验证码有效期 10 分钟
SESSION_TTL = 30 * 24 * 3600  # 会话 30 天
CAPTCHA_TTL = 10 * 60         # 图形验证码 10 分钟
RESEND_INTERVAL = 60          # 同一邮箱两次发码最小间隔
DAILY_LIMIT_PER_EMAIL = 5     # 每邮箱每天最多 5 条
DAILY_LIMIT_PER_IP = 20       # 每 IP 每天最多 20 条
FREE_CREDITS = credits.FREE_CREDITS   # 新用户赠送积分（100）

# 密码安全策略
PASSWORD_MIN_LENGTH = 6       # 密码最短 6 位
PASSWORD_MAX_LENGTH = 64      # 密码最长 64 位
PASSWORD_MAX_ATTEMPTS = 5     # 密码允许连续输错最多 5 次
PASSWORD_LOCK_DURATION = 15 * 60  # 连续输错达上限后临时锁定 15 分钟

# 单条邮箱验证码允许的最大错误次数。达到即作废，强制重新获取。
# 6 位数字码在 10 分钟窗口内如果没有这道闸，配合无 IP 限流的接口层
# 是可以被暴力枚举的；设 5 次后攻击面直接塌掉。
EMAIL_CODE_MAX_ATTEMPTS = 5

EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")

# 图形验证码字符集（去掉易混淆的 0/O/1/I/l）
_CAPTCHA_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


class AuthError(Exception):
    """登录/验证码业务错误，message 面向用户。"""


def _conn() -> sqlite3.Connection:
    # 统一连接出口（WAL/busy_timeout=10s），见 app/config.py B-02
    return config.connect_db()


def init_db() -> None:
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            email      TEXT PRIMARY KEY,
            quota      REAL NOT NULL DEFAULT 100.0,
            nickname   TEXT DEFAULT '',
            vip        INTEGER DEFAULT 0,
            vip_expires_at INTEGER DEFAULT 0,
            password_hash TEXT DEFAULT '',
            password_failed_attempts INTEGER DEFAULT 0,
            password_locked_until INTEGER DEFAULT 0,
            created_at INTEGER
        );        CREATE TABLE IF NOT EXISTS email_codes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            email      TEXT,
            code       TEXT,
            ip         TEXT DEFAULT '',
            used       INTEGER DEFAULT 0,
            attempts   INTEGER DEFAULT 0,   -- 校验失败次数（达上限即作废）
            created_at INTEGER,
            expires_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token      TEXT PRIMARY KEY,
            email      TEXT,
            created_at INTEGER,
            expires_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS captchas (
            captcha_id TEXT PRIMARY KEY,
            answer     TEXT,
            used       INTEGER DEFAULT 0,
            created_at INTEGER,
            expires_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS task_rewards (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            email      TEXT,
            task_type  TEXT,          -- invite / share
            reward     REAL,
            created_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS invite_codes (
            code       TEXT PRIMARY KEY,   -- 邀请码（8 位）
            email      TEXT,               -- 归属用户
            created_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS invite_records (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            code          TEXT,            -- 被使用的邀请码
            inviter_email TEXT,            -- 邀请人
            invitee_email TEXT,            -- 被邀请人（注册后回填）
            ip            TEXT DEFAULT '',
            status        TEXT DEFAULT 'clicked',  -- clicked / registered
            created_at    INTEGER
        );
        CREATE TABLE IF NOT EXISTS anonymous_trials (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ip          TEXT,              -- 客户端 IP
            fingerprint TEXT,              -- 弱指纹（UA + Accept-Language）
            created_at  INTEGER
        );
        CREATE TABLE IF NOT EXISTS regen_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            email      TEXT,               -- 谁重修的
            charged    REAL DEFAULT 0,     -- 本次收了多少积分（0 = 走的免费额度）
            created_at INTEGER
        );
        """)
        # 旧库迁移：补 nickname / vip 列
        cols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
        if "nickname" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN nickname TEXT DEFAULT ''")
        if "vip" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN vip INTEGER DEFAULT 0")
        # 会员到期时间（unix 秒）。0 = 无到期限制（管理员手动开的永久 VIP，或从未订阅）。
        # 为什么要单独一列而不是复用 vip：
        #   面包多的 ¥25 是「订阅型」商品，买家可选 1/2/3/6/12 个月，一次性付款。
        #   只存 vip=0/1 会导致「买了 3 个月却在 1 个月后就掉会员」——
        #   必须把绝对到期时间落到库里，前端才能显示「有效期至 X」或「已过期 N 天」。
        if "vip_expires_at" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN vip_expires_at INTEGER DEFAULT 0")
        if "invited_by" not in cols:
            # 记录该用户是被谁邀请注册的
            c.execute("ALTER TABLE users ADD COLUMN invited_by TEXT DEFAULT ''")
        if "password_hash" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN password_hash TEXT DEFAULT ''")
        if "password_failed_attempts" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN password_failed_attempts INTEGER DEFAULT 0")
        if "password_locked_until" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN password_locked_until INTEGER DEFAULT 0")
        # S-04 防刷：新用户积分分批发放所需列
        if "signup_bonus_staged" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN signup_bonus_staged REAL DEFAULT 0")
        if "bonus_unlocked" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN bonus_unlocked INTEGER DEFAULT 0")
            # 祖父化：存量用户（部署前已存在）一律视为「已解锁」，
            # 否则老用户首次生成后也领不到分享奖励（S-02 的门槛会误伤他们）。
            # 部署后才注册的新用户显式写入 0（见 login），不受这条影响。
            c.execute("UPDATE users SET bonus_unlocked = 1 WHERE bonus_unlocked = 0")
        # 旧库迁移：验证码失败计数列（见 login() 里的爆破防护）
        code_cols = [r[1] for r in c.execute("PRAGMA table_info(email_codes)").fetchall()]
        if "attempts" not in code_cols:
            c.execute("ALTER TABLE email_codes ADD COLUMN attempts INTEGER DEFAULT 0")
        # 清理过期数据（顺手做，无需后台任务）
        now = int(time.time())
        c.execute("DELETE FROM email_codes WHERE expires_at < ?", (now - 86400,))
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        c.execute("DELETE FROM captchas WHERE expires_at < ?", (now - 86400,))


# ============ 会员（VIP / 订阅）有效期 ============
#
# 背景（2026-09-23）：
#   面包多的 ¥25 商品是**订阅型**：买家在商品页可选 1/2/3/6/12 个月，一次性付款。
#   旧实现只有一个 `vip` 0/1 开关，买多久都是「永久 VIP」，也没法显示到期日——
#   用户明确要求「不要买了 3 个月显示你一个月后过期」，因此必须存绝对到期时间。
#
# 存储约定（users.vip_expires_at，unix 秒）：
#   > 0  → 该时间点到期（订阅）
#   == 0 → 无到期限制（管理员手动开的永久 VIP，或从未订阅过）
#   判断是否 VIP 必须同时看 vip 与 vip_expires_at，不能只看 vip。

# 会员状态机取值
VIP_NONE = "none"            # 从未订阅过
VIP_ACTIVE = "active"        # 订阅有效期内
VIP_EXPIRED = "expired"      # 订阅已过期
VIP_PERMANENT = "permanent"  # 无到期限制（管理员授予）


def _add_months(ts: int, months: int) -> int:
    """把 unix 时间戳往后推 N 个自然月（按日历月，不是 30×N 天）。

    为什么要按自然月：买 12 个月若按 30 天算只有 360 天，用户会发现
    「明明买了一年，却提前 5 天到期」。按日历月推进才不会少给。
    月末夹取：1 月 31 日 + 1 月 → 2 月 28/29 日（而不是溢出到 3 月）。
    """
    import calendar
    import datetime

    months = int(months or 0)
    if months <= 0:
        return int(ts)
    d = datetime.datetime.fromtimestamp(int(ts))
    total = d.month - 1 + months
    year = d.year + total // 12
    month = total % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    nxt = d.replace(year=year, month=month, day=day)
    return int(nxt.timestamp())


def vip_state(vip, expires_at, now: int = None) -> dict:
    """把 (vip 开关, 到期时间) 归一成前端可直接展示的状态。

    返回 {state, active, expires_at, days_left, days_ago, label}
      · active     ：当前是否算会员
      · days_left  ：active 时剩余天数（向上取整，剩 1 小时也算 1 天）
      · days_ago   ：expired 时已过期天数（向下取整，刚过期不到一天算 1 天）
      · label      ：一句可直接显示的中文，前端不必自己拼
    """
    now = int(now or time.time())
    exp = int(expires_at or 0)
    flag = int(vip or 0)

    if exp > now:
        days = max(1, -(-(exp - now) // 86400))   # ceil
        return {"state": VIP_ACTIVE, "active": True, "expires_at": exp,
                "days_left": days, "days_ago": 0,
                "label": f"有效期至 {_fmt_date(exp)}（剩 {days} 天）"}

    if exp > 0:
        # 已过期：注意这里**不看 vip 开关**——时间到了就是过期，
        # 否则会出现「vip=1 但已过期」这种自相矛盾的展示。
        days = max(1, (now - exp) // 86400)
        return {"state": VIP_EXPIRED, "active": False, "expires_at": exp,
                "days_left": 0, "days_ago": days,
                "label": f"会员已于 {_fmt_date(exp)} 到期（{days} 天前）"}

    if flag:
        return {"state": VIP_PERMANENT, "active": True, "expires_at": 0,
                "days_left": None, "days_ago": 0, "label": "永久会员"}

    return {"state": VIP_NONE, "active": False, "expires_at": 0,
            "days_left": None, "days_ago": 0, "label": "普通用户"}


def _fmt_date(ts: int) -> str:
    """unix 秒 → 本地时区 YYYY-MM-DD。"""
    import datetime
    return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")


def compute_subscription_expiry(cur_expires_at=0, months: int = 0,
                                expire_at: int = 0, now: int = None) -> int:
    """算出「授予后」的绝对到期时间。纯函数，不落库，便于复用与测试。

    优先级：
      1) expire_at（面包多给的绝对到期时间）> now → 取 max(当前, expire_at)
      2) 否则从「当前未过期的到期时间」或「现在」往后推 months 个自然月

    之所以单独抽出来：下单时若用户尚未登录（没有邮箱），我们仍然需要把
    「这单本该授予到什么时候」算出来并记在订单上，等用户绑定邮箱后补发。
    如果这段逻辑只写在落库分支里，无邮箱的单就会永久丢失会员。
    """
    now = int(now or time.time())
    cur = int(cur_expires_at or 0)
    exp = int(expire_at or 0)
    if exp > now:
        return max(cur, exp)
    m = int(months or 0)
    if m <= 0:
        m = 1                       # 兜底：至少 1 个月，不能不发
    base = cur if cur > now else now
    return _add_months(base, m)


def grant_subscription(email: str, months: int = 0, expire_at: int = 0,
                       conn=None) -> dict:
    """给用户授予/延长会员。返回 {ok, expires_at, months, state}。

    到期时间怎么算 → 见 compute_subscription_expiry()。

    两条路径，优先级从高到低：

    1) expire_at（面包多给的**绝对到期时间戳**，最可信）
       直接取 max(当前到期, expire_at)。为什么用 max 而不是覆盖：
       面包多自己维护订阅的绝对到期时间，续费后它会把 expire_at 往后推，
       所以它是权威值；而 max 还能保住「管理员手动开的更长期限」不被缩短。

    2) months（拿不到 expire_at 时的兜底）
       从「当前未过期的到期时间」或「现在」往后推 N 个自然月。
       这是关键：**续费必须顺延**。若从 now 起算，用户还剩 20 天时
       再买 1 个月会被吞掉那 20 天。

    永不降级：已是永久会员（vip=1 且 expires_at=0）时直接返回，不做任何修改。
    """
    email = (email or "").strip().lower()
    if not email:
        return {"ok": False, "reason": "missing_email"}

    own = conn is None
    if own:
        conn = _conn()
    try:
        row = conn.execute(
            "SELECT vip, vip_expires_at FROM users WHERE email = ?", (email,)
        ).fetchone()
        if row is None:
            return {"ok": False, "reason": "user_not_found"}

        cur_vip = int(row["vip"] or 0)
        cur_exp = int(row["vip_expires_at"] or 0)

        # 永久会员不降级
        if cur_vip and cur_exp == 0:
            return {"ok": True, "expires_at": 0, "months": 0,
                    "state": VIP_PERMANENT, "unchanged": True}

        new_exp = compute_subscription_expiry(cur_exp, months, expire_at)

        conn.execute(
            "UPDATE users SET vip = 1, vip_expires_at = ? WHERE email = ?",
            (new_exp, email),
        )
        if own:
            conn.commit()
        return {"ok": True, "expires_at": new_exp, "months": int(months or 0),
                "state": VIP_ACTIVE, "prev_expires_at": cur_exp}
    finally:
        if own:
            conn.close()


def revoke_subscription(email: str, restore_expires_at: int = 0, conn=None) -> dict:
    """退款时撤销会员，把到期时间还原到订阅前的值（精确回滚，不是清零）。

    为什么是「还原」而不是「清零」：用户可能先买 1 个月、又买 3 个月，
    然后只退掉后一笔。若直接清零，前一笔的剩余期限就被误删了。
    """
    email = (email or "").strip().lower()
    if not email:
        return {"ok": False, "reason": "missing_email"}
    own = conn is None
    if own:
        conn = _conn()
    try:
        prev = int(restore_expires_at or 0)
        now = int(time.time())
        conn.execute(
            "UPDATE users SET vip = ?, vip_expires_at = ? WHERE email = ?",
            (1 if prev > now else 0, prev, email),
        )
        if own:
            conn.commit()
        return {"ok": True, "expires_at": prev}
    finally:
        if own:
            conn.close()


def get_vip(email: str) -> dict:
    """读某用户的会员状态（供管理后台/接口使用）。"""
    email = (email or "").strip().lower()
    with _conn() as c:
        row = c.execute(
            "SELECT vip, vip_expires_at FROM users WHERE email = ?", (email,)
        ).fetchone()
    if row is None:
        return {"email": email, "exists": False, **vip_state(0, 0)}
    st = vip_state(row["vip"], row["vip_expires_at"])
    return {"email": email, "exists": True, "vip": int(row["vip"] or 0), **st}


# ============ 防机器：SVG 图形验证码 ============

def _random_chars(n: int = 4) -> str:
    return "".join(random.choices(_CAPTCHA_CHARS, k=n))


def _captcha_svg(text: str) -> str:
    """生成扭曲字符 + 干扰线的 SVG 验证码图（纯标准库，无第三方依赖）。"""
    width, height = 168, 52
    palette = ["#2563eb", "#7c3aed", "#0891b2", "#db2777", "#059669", "#d97706"]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        f'<rect width="{width}" height="{height}" rx="8" fill="#f1f5f9"/>',
    ]
    # 干扰线
    for _ in range(3):
        x1, y1 = random.randint(0, width // 3), random.randint(6, height - 6)
        x2, y2 = random.randint(width * 2 // 3, width), random.randint(6, height - 6)
        color = random.choice(palette)
        parts.append(
            f'<path d="M{x1},{y1} Q{width // 2},{random.randint(4, height - 4)} {x2},{y2}" '
            f'stroke="{color}" stroke-width="1" fill="none" opacity="0.35"/>'
        )
    # 干扰点
    for _ in range(24):
        parts.append(
            f'<circle cx="{random.randint(4, width - 4)}" cy="{random.randint(4, height - 4)}" '
            f'r="1.2" fill="{random.choice(palette)}" opacity="0.4"/>'
        )
    # 扭曲字符
    step = (width - 40) // len(text)
    for i, ch in enumerate(text):
        x = 22 + i * step + random.randint(-4, 4)
        y = height // 2 + random.randint(-4, 4)
        rot = random.randint(-22, 22)
        size = random.randint(26, 31)
        color = random.choice(palette)
        parts.append(
            f'<text x="{x}" y="{y}" font-family="Georgia, serif" font-size="{size}" '
            f'font-weight="bold" fill="{color}" text-anchor="middle" '
            f'dominant-baseline="central" '
            f'transform="rotate({rot} {x} {y})">{ch}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def create_captcha() -> dict:
    """生成一张图形验证码。返回 {captcha_id, svg}。"""
    answer = _random_chars()
    captcha_id = secrets.token_urlsafe(16)
    now = int(time.time())
    with _conn() as c:
        c.execute(
            "INSERT INTO captchas (captcha_id, answer, used, created_at, expires_at) "
            "VALUES (?, ?, 0, ?, ?)",
            (captcha_id, answer, now, now + CAPTCHA_TTL),
        )
    return {"captcha_id": captcha_id, "svg": _captcha_svg(answer)}


def _verify_captcha(captcha_id: str, answer: str) -> bool:
    """校验图形验证码（一次性、大小写不敏感、过期无效）。"""
    if not captcha_id or not answer:
        return False
    now = int(time.time())
    with _conn() as c:
        row = c.execute(
            "SELECT answer, used, expires_at FROM captchas WHERE captcha_id = ?",
            (captcha_id,),
        ).fetchone()
        if row is None or row["used"] or row["expires_at"] < now:
            return False
        # 一次性：无论对错都作废，防止暴力枚举
        c.execute("UPDATE captchas SET used = 1 WHERE captcha_id = ?", (captcha_id,))
    return row["answer"].upper() == answer.strip().upper()


# ============ 邮箱验证码 ============

def send_code(email: str, captcha_id: str, captcha_answer: str, client_ip: str = "",
              purpose: str = "login") -> dict:
    """
    校验图形验证码后，给邮箱发送 6 位数字验证码。
    返回 {"ok": True, "expires_in": CODE_TTL}；失败抛 AuthError。

    purpose 只影响**邮件文案**，不影响任何校验逻辑：
    同一个邮箱在同一个 10 分钟窗口里只该收到一封「你正在做什么」的邮件，
    主题写着「注册验证码」实际是重置密码，用户会怀疑是钓鱼。
    取值："register"（注册）| "reset"（重置密码）| "login"（默认，兼容旧前端）。
    """
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("邮箱格式不正确，请检查后重试")

    if not _verify_captcha(captcha_id, captcha_answer):
        raise AuthError("人机验证未通过，请点击图片换一张再试")

    if not mailer.is_configured():
        raise AuthError("邮件服务未配置，请联系管理员")

    now = int(time.time())
    today0 = now - (now % 86400)  # UTC 当日零点

    with _conn() as c:
        # 🔴 注册页签挡老用户：邮箱已注册**且已有密码**的人不该走注册流程——
        #    那等于让老用户为一封「注册验证码」邮件白等 1 分钟。直接把他送去
        #    登录页签（detail 文案前端会识别「已经注册」并自动切换，别改动措辞）。
        #    已注册但**没密码**（早期验证码用户）不拦：register() 会给他补设密码。
        #    位置在图形验证码之后（机器人过不了 captcha，不能拿它枚举邮箱）、
        #    限频之前（老用户不该为一封不会发出的邮件吃限频）。
        if purpose == "register":
            u = c.execute(
                "SELECT password_hash FROM users WHERE email = ?", (email,)
            ).fetchone()
            if u and u["password_hash"]:
                raise AuthError("该邮箱已经注册过了，直接用密码登录就行")

        # 限频：同邮箱 60s
        row = c.execute(
            "SELECT MAX(created_at) AS last FROM email_codes WHERE email = ?", (email,)
        ).fetchone()
        if row["last"] and now - row["last"] < RESEND_INTERVAL:
            raise AuthError("发送太频繁，请 1 分钟后再试")
        # 限频：每邮箱每天 5 条
        n = c.execute(
            "SELECT COUNT(*) AS n FROM email_codes WHERE email = ? AND created_at >= ?",
            (email, today0),
        ).fetchone()["n"]
        if n >= DAILY_LIMIT_PER_EMAIL:
            raise AuthError("该邮箱今日验证码次数已用完，请明天再试")
        # 限频：每 IP 每天 20 条
        if client_ip:
            n = c.execute(
                "SELECT COUNT(*) AS n FROM email_codes WHERE ip = ? AND created_at >= ?",
                (client_ip, today0),
            ).fetchone()["n"]
            if n >= DAILY_LIMIT_PER_IP:
                raise AuthError("当前网络今日发送次数已达上限，请明天再试")

        code = f"{random.randint(0, 999999):06d}"
        c.execute(
            "INSERT INTO email_codes (email, code, ip, used, created_at, expires_at) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            (email, code, client_ip or "", now, now + CODE_TTL),
        )

    # 按用途给主题/标题/引导语 —— 内容模板只有这一处，改文案不必翻三个地方
    _MAIL_COPY = {
        "register": ("注册验证码", "注册 Anki 小工坊",
                     "你正在注册 Anki 小工坊。输入下面的验证码即可完成注册并自动登录。"),
        "reset": ("重置密码验证码", "重置 Anki 小工坊登录密码",
                  "你正在重置 Anki 小工坊的登录密码。输入下面的验证码后即可设置新密码。"),
        "login": ("登录验证码", "Anki 小工坊 登录验证码",
                  "你正在登录 Anki 小工坊。输入下面的验证码即可完成登录。"),
    }
    subject_tail, heading, lead = _MAIL_COPY.get(purpose, _MAIL_COPY["login"])
    subject = f"Anki 小工坊 {subject_tail}"
    body = (
        f"<div style=\"font-family:-apple-system,'PingFang SC',sans-serif;max-width:480px;"
        f"margin:0 auto;padding:28px;border:1px solid #e5e7eb;border-radius:12px;\">"
        f"<h2 style=\"margin:0 0 8px;font-size:18px;color:#1f2329;\">{heading}</h2>"
        f"<p style=\"margin:0 0 12px;color:#4b5563;font-size:14px;\">{lead}</p>"
        f"<p style=\"margin:0 0 16px;color:#8a919f;font-size:14px;\">"
        f"验证码 10 分钟内有效，请勿泄露给他人。</p>"
        f"<div style=\"font-size:34px;font-weight:700;letter-spacing:8px;color:#2563eb;"
        f"background:#eff6ff;border-radius:10px;padding:14px 0;text-align:center;\">{code}</div>"
        f"<p style=\"margin:16px 0 0;color:#8a919f;font-size:12px;\">"
        f"如果这不是你本人的操作，请忽略本邮件，账号不会有任何变化。</p></div>"
    )
    mailer.send_mail(email, subject, body, body_type="html")
    return {"ok": True, "expires_in": CODE_TTL}


def login(email: str, code: str, invite_code: str = "") -> dict:
    """
    校验邮箱验证码并登录。新用户自动注册（送 FREE_CREDITS 积分）。
    若新用户带了有效邀请码 → 给邀请人发放奖励（真实验证，非点击即得）。
    返回 {token, email, quota, nickname, vip, is_new, invited_reward,
          vip_expires_at, vip_state, vip_active, vip_days_left, vip_days_ago, vip_label}。
    """
    email = (email or "").strip().lower()
    code = (code or "").strip()
    invite_code = (invite_code or "").strip().upper()
    now = int(time.time())

    with _conn() as c:
        row = c.execute(
            "SELECT * FROM email_codes WHERE email = ? AND used = 0 AND expires_at >= ? "
            "ORDER BY id DESC LIMIT 1",
            (email, now),
        ).fetchone()
        if row is None:
            raise AuthError("验证码已过期或未发送，请重新获取")
        if row["code"] != code:
            # 🔴 失败要计数并最终作废（2026-09-23 修）
            # 旧实现校验失败直接抛异常：既不消耗该码也不记失败次数。
            # 验证码是 6 位数字、有效期 10 分钟，且在窗口内可被无限次尝试
            # （接口层也没有 IP 限流），理论上足够被暴力枚举。
            # 现在每次失败 +1，达到上限即把这条码作废，强制重新获取。
            attempts = int(row["attempts"] or 0) + 1
            if attempts >= EMAIL_CODE_MAX_ATTEMPTS:
                c.execute("UPDATE email_codes SET used = 1, attempts = ? WHERE id = ?",
                          (attempts, row["id"]))
                c.commit()
                raise AuthError("验证码错误次数过多，该验证码已失效，请重新获取")
            c.execute("UPDATE email_codes SET attempts = ? WHERE id = ?",
                      (attempts, row["id"]))
            c.commit()
            left = EMAIL_CODE_MAX_ATTEMPTS - attempts
            raise AuthError(f"验证码不正确，还可尝试 {left} 次")
        c.execute("UPDATE email_codes SET used = 1 WHERE id = ?", (row["id"],))

        # 老用户 or 新用户
        user = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        is_new = user is None
        invited_reward = 0.0
        staged = 0.0
        if is_new:
            # 校验邀请码（不能邀请自己，且邀请码必须存在）
            inviter_email = ""
            if invite_code:
                inv = c.execute(
                    "SELECT email FROM invite_codes WHERE code = ?", (invite_code,)
                ).fetchone()
                if inv and inv["email"] != email:
                    inviter_email = inv["email"]

            # 注册即送全额（2026-10-17）：SIGNUP_BONUS_IMMEDIATE == FREE_CREDITS，
            # staged 恒为 0。锁仓字段保留（老库结构兼容），但不再分批。
            immediate = credits.SIGNUP_BONUS_IMMEDIATE
            staged = round(float(credits.FREE_CREDITS) - immediate, 2)
            c.execute(
                "INSERT INTO users (email, quota, created_at, invited_by, "
                "signup_bonus_staged, bonus_unlocked) VALUES (?, ?, ?, ?, ?, 0)",
                (email, immediate, now, inviter_email, staged),
            )
            quota = immediate
            nickname = ""
            vip = 0
            vip_expires_at = 0

            # 发放邀请奖励给邀请人（同一邀请码只对首个注册者生效，防刷）
            if inviter_email:
                reward = credits.TASKS.get("invite", {}).get("reward", 25.0)
                # 每个邀请码只结算一次注册奖励
                already = c.execute(
                    "SELECT 1 FROM invite_records WHERE code = ? AND status = 'registered'",
                    (invite_code,),
                ).fetchone()
                # 邀请人奖励次数上限（防刷）
                counted = c.execute(
                    "SELECT COUNT(*) AS n FROM invite_records "
                    "WHERE inviter_email = ? AND status = 'registered'",
                    (inviter_email,),
                ).fetchone()["n"]
                if not already and counted < credits.INVITE_MAX_REWARD:
                    c.execute(
                        "UPDATE users SET quota = quota + ? WHERE email = ?",
                        (reward, inviter_email),
                    )
                    c.execute(
                        "INSERT INTO task_rewards (email, task_type, reward, created_at) "
                        "VALUES (?, 'invite', ?, ?)",
                        (inviter_email, reward, now),
                    )
                    # 调用方已存在的 clicked 记录 → 置为 registered，否则新建
                    rec = c.execute(
                        "SELECT id FROM invite_records WHERE code = ? AND status = 'clicked' "
                        "ORDER BY id LIMIT 1",
                        (invite_code,),
                    ).fetchone()
                    if rec:
                        c.execute(
                            "UPDATE invite_records SET status = 'registered', "
                            "invitee_email = ? WHERE id = ?",
                            (email, rec["id"]),
                        )
                    else:
                        c.execute(
                            "INSERT INTO invite_records (code, inviter_email, invitee_email, "
                            "status, created_at) VALUES (?, ?, ?, 'registered', ?)",
                            (invite_code, inviter_email, email, now),
                        )
                    invited_reward = reward
        else:
            quota = float(user["quota"])
            nickname = user["nickname"] or ""
            vip = int(user["vip"] or 0)
            # 老库可能没有这一列（迁移未跑到的极端情况），用 keys() 兜底
            vip_expires_at = int(user["vip_expires_at"] or 0) if "vip_expires_at" in user.keys() else 0
            # 邮箱验证码登录成功，解除密码输错的临时锁定
            c.execute(
                "UPDATE users SET password_failed_attempts = 0, password_locked_until = 0 WHERE email = ?",
                (email,),
            )

        token = secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO sessions (token, email, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, email, now, now + SESSION_TTL),
        )

    has_pwd = bool(user["password_hash"]) if (not is_new and user and "password_hash" in user.keys() and user["password_hash"]) else False
    vs = vip_state(vip, vip_expires_at, now=now)
    return {"token": token, "email": email, "quota": quota,
            "nickname": nickname,
            # 对外暴露的 vip 一律是**当前是否真的算会员**（到期即自动变 0），
            # 库里那一列保留历史值不动，避免"已过期却仍戴着 VIP 光环"。
            "vip": 1 if vs["active"] else 0,
            "is_new": is_new,
            # S-04 锁仓剩余积分：前端据此把「先到 50、首单后解锁剩余」讲清楚
            "signup_bonus_staged": staged,
            "invited_reward": invited_reward,
            "has_password": has_pwd,
            # 会员有效期（前端直接读 vip_label 展示即可，不必自己算日期）
            "vip_expires_at": vs["expires_at"],
            "vip_state": vs["state"],
            "vip_active": vs["active"],
            "vip_days_left": vs["days_left"],
            "vip_days_ago": vs["days_ago"],
            "vip_label": vs["label"]}


# ============ 密码认证体系 ============

def _hash_password(password: str) -> str:
    """使用 PBKDF2-HMAC-SHA256 生成密码哈希。
    格式：pbkdf2:sha256:100000${salt_hex}${hash_hex}
    纯 Python 标准库（hashlib + secrets），无额外第三方 C 扩展依赖。
    """
    salt = secrets.token_hex(16)
    iterations = 100000
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return f"pbkdf2:sha256:{iterations}${salt}${dk.hex()}"


def _verify_password_hash(password: str, hashed: str) -> bool:
    """校验密码与哈希（恒定时间比较，抗时序侧信道攻击）。"""
    if not hashed or not password:
        return False
    try:
        parts = hashed.split("$")
        if len(parts) != 3:
            return False
        header, salt, expected_hash = parts
        algo_info = header.split(":")
        if len(algo_info) != 3 or algo_info[0] != "pbkdf2" or algo_info[1] != "sha256":
            return False
        iterations = int(algo_info[2])
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
        return hmac.compare_digest(dk.hex(), expected_hash)
    except Exception:
        return False


def set_password(email: str, password: str, old_password: str = "", force: bool = False) -> dict:
    """为指定用户设置或修改登录密码。

    - 若此前已有密码且 force=False，必须核对原密码；
    - 长度须在 PASSWORD_MIN_LENGTH ~ PASSWORD_MAX_LENGTH 之间；
    - 设置成功后自动清零失败计数与临时锁定。
    """
    email = (email or "").strip().lower()
    password = (password or "").strip()
    if not email:
        raise AuthError("邮箱不能为空")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise AuthError(f"密码长度不能少于 {PASSWORD_MIN_LENGTH} 位")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise AuthError(f"密码长度不能超过 {PASSWORD_MAX_LENGTH} 位")

    with _conn() as c:
        user = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None:
            raise AuthError("用户不存在")

        existing_hash = user["password_hash"] if ("password_hash" in user.keys() and user["password_hash"]) else ""
        if existing_hash and not force:
            if not old_password:
                raise AuthError("请输入原密码")
            if not _verify_password_hash(old_password, existing_hash):
                raise AuthError("原密码不正确")

        new_hash = _hash_password(password)
        c.execute(
            "UPDATE users SET password_hash = ?, password_failed_attempts = 0, "
            "password_locked_until = 0 WHERE email = ?",
            (new_hash, email),
        )
    return {"ok": True}


def reset_password_with_code(email: str, code: str, new_password: str) -> dict:
    """通过邮箱验证码重置密码（忘记密码场景）。"""
    email = (email or "").strip().lower()
    code = (code or "").strip()
    new_password = (new_password or "").strip()
    now = int(time.time())

    if not email:
        raise AuthError("邮箱不能为空")
    if len(new_password) < PASSWORD_MIN_LENGTH:
        raise AuthError(f"密码长度不能少于 {PASSWORD_MIN_LENGTH} 位")
    if len(new_password) > PASSWORD_MAX_LENGTH:
        raise AuthError(f"密码长度不能超过 {PASSWORD_MAX_LENGTH} 位")

    with _conn() as c:
        row = c.execute(
            "SELECT * FROM email_codes WHERE email = ? AND used = 0 AND expires_at >= ? "
            "ORDER BY id DESC LIMIT 1",
            (email, now),
        ).fetchone()
        if row is None:
            raise AuthError("验证码已过期或未发送，请重新获取")
        if row["code"] != code:
            attempts = int(row["attempts"] or 0) + 1
            if attempts >= EMAIL_CODE_MAX_ATTEMPTS:
                c.execute("UPDATE email_codes SET used = 1, attempts = ? WHERE id = ?",
                          (attempts, row["id"]))
                c.commit()
                raise AuthError("验证码错误次数过多，该验证码已失效，请重新获取")
            c.execute("UPDATE email_codes SET attempts = ? WHERE id = ?",
                      (attempts, row["id"]))
            c.commit()
            left = EMAIL_CODE_MAX_ATTEMPTS - attempts
            raise AuthError(f"验证码不正确，还可尝试 {left} 次")
        c.execute("UPDATE email_codes SET used = 1 WHERE id = ?", (row["id"],))

        user = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None:
            raise AuthError("用户不存在，请先使用验证码登录自动注册")

        new_hash = _hash_password(new_password)
        c.execute(
            "UPDATE users SET password_hash = ?, password_failed_attempts = 0, "
            "password_locked_until = 0 WHERE email = ?",
            (new_hash, email),
        )
    return {"ok": True}


def register(email: str, code: str, password: str, invite_code: str = "") -> dict:
    """邮箱验证码注册：校验验证码 → 建号（送 100 积分）→ 设密码 → 发 token。

    为什么要有它，而不是让前端「先调 login 再调 set-password」：
      · 两步走会留下中间态 —— 第一步成功后第二步失败，用户就成了
        「已注册但没密码」的账号，下次登录只能再收一次邮件，很困惑；
      · 两步走还会把「注册」和「登录」的埋点混在一起，后台看不出新号从哪来。
    这里合成一个动作，对外只有一个 /api/auth/register。

    密码策略（三种情况分开处理，都不做危险动作）：
      · 新邮箱          → 建号 + 设密码；
      · 老邮箱、无密码  → 补设密码（早期只用验证码登录的用户终于有了密码）；
      · 老邮箱、有密码  → **不覆盖**，直接登录并回 password_unchanged=True。
        凭据是「收到了这封邮件的验证码」，所以这不是越权；但覆盖别人的密码
        会让用户以为在注册、实际上重置了账号 —— 前端会明确提示「已注册，直接进来了」。
    """
    email = (email or "").strip().lower()
    password = (password or "").strip()
    if not email:
        raise AuthError("请填写邮箱地址")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise AuthError(f"密码长度不能少于 {PASSWORD_MIN_LENGTH} 位")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise AuthError(f"密码长度不能超过 {PASSWORD_MAX_LENGTH} 位")

    # 先查「是否已有密码」再消费验证码 —— 顺序反过来的话，验证码已经被
    # 标记 used，我们却还没决定要不要改密码，失败时用户要重新收一封。
    with _conn() as c:
        row = c.execute("SELECT password_hash FROM users WHERE email = ?",
                        (email,)).fetchone()
    had_password = bool(row and row["password_hash"])

    # 复用 login()：验证码校验 / 建号送积分 / 邀请奖励 / 发 session 全在那一处，
    # 复制一份出来迟早会两边不同步（积分规则一改就漏）。
    result = login(email, code, invite_code)

    if had_password:
        result["password_unchanged"] = True
    else:
        # 验证码已证明邮箱归属，无需原密码；force=True 同时清掉失败计数与锁定
        set_password(email, password, force=True)
        result["has_password"] = True
        result["password_unchanged"] = False
    return result


def login_with_password(email: str, password: str) -> dict:
    """使用邮箱 + 密码直接登录（无需人机图形码和邮件验证码）。

    - 连续输错 5 次临时锁定 15 分钟（防止暴力枚举扫号）；
    - 成功颁发与验证码登录同规格的 30 天 session token。
    """
    email = (email or "").strip().lower()
    password = (password or "").strip()
    if not email:
        raise AuthError("请填写邮箱地址")
    if not password:
        raise AuthError("请输入登录密码")

    now = int(time.time())
    with _conn() as c:
        user = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None:
            raise AuthError("该邮箱尚未注册，请使用验证码登录自动注册")

        pwd_hash = user["password_hash"] if ("password_hash" in user.keys() and user["password_hash"]) else ""
        if not pwd_hash:
            raise AuthError("该账号尚未设置密码，请先使用验证码登录后设置密码")

        locked_until = int(user["password_locked_until"] or 0) if "password_locked_until" in user.keys() else 0
        if locked_until > now:
            mins = max(1, -(-(locked_until - now) // 60))
            raise AuthError(f"密码错误次数过多，账号已临时锁定，请 {mins} 分钟后再试，或直接使用验证码登录")

        if not _verify_password_hash(password, pwd_hash):
            attempts = (int(user["password_failed_attempts"] or 0) if "password_failed_attempts" in user.keys() else 0) + 1
            if attempts >= PASSWORD_MAX_ATTEMPTS:
                lock_time = now + PASSWORD_LOCK_DURATION
                c.execute(
                    "UPDATE users SET password_failed_attempts = ?, password_locked_until = ? WHERE email = ?",
                    (attempts, lock_time, email),
                )
                c.commit()
                raise AuthError(f"密码连续错误 {PASSWORD_MAX_ATTEMPTS} 次，账号已临时锁定 15 分钟。您仍可使用邮箱验证码直接登录。")
            c.execute(
                "UPDATE users SET password_failed_attempts = ? WHERE email = ?",
                (attempts, email),
            )
            c.commit()
            left = PASSWORD_MAX_ATTEMPTS - attempts
            raise AuthError(f"密码不正确，还可尝试 {left} 次（支持切换为验证码登录）")

        # 密码校验通过，重置失败状态
        c.execute(
            "UPDATE users SET password_failed_attempts = 0, password_locked_until = 0 WHERE email = ?",
            (email,),
        )

        quota = float(user["quota"])
        nickname = user["nickname"] or ""
        vip = int(user["vip"] or 0)
        vip_expires_at = int(user["vip_expires_at"] or 0) if "vip_expires_at" in user.keys() else 0

        token = secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO sessions (token, email, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, email, now, now + SESSION_TTL),
        )

    vs = vip_state(vip, vip_expires_at, now=now)
    return {"token": token, "email": email, "quota": quota,
            "nickname": nickname,
            "vip": 1 if vs["active"] else 0,
            "is_new": False,
            "invited_reward": 0.0,
            "has_password": True,
            "vip_expires_at": vs["expires_at"],
            "vip_state": vs["state"],
            "vip_active": vs["active"],
            "vip_days_left": vs["days_left"],
            "vip_days_ago": vs["days_ago"],
            "vip_label": vs["label"]}


def user_from_token(token: str):
    """由 token 取当前用户 {email, quota, nickname, vip, vip_*, has_password}；无效/过期返回 None。"""
    token = (token or "").strip()
    if not token:
        return None
    now = int(time.time())
    with _conn() as c:
        row = c.execute(
            "SELECT s.email AS email, u.quota AS quota, u.nickname AS nickname, "
            "u.vip AS vip, u.vip_expires_at AS vip_expires_at, "
            "u.password_hash AS password_hash FROM sessions s "
            "JOIN users u ON u.email = s.email "
            "WHERE s.token = ? AND s.expires_at >= ?",
            (token, now),
        ).fetchone()
    if row is None:
        return None
    vs = vip_state(row["vip"], row["vip_expires_at"], now=now)
    has_pwd = bool(row["password_hash"] if ("password_hash" in row.keys() and row["password_hash"]) else False)
    return {"email": row["email"], "quota": float(row["quota"]),
            "nickname": row["nickname"] or "",
            "vip": 1 if vs["active"] else 0,
            "has_password": has_pwd,
            "vip_expires_at": vs["expires_at"],
            "vip_state": vs["state"],
            "vip_active": vs["active"],
            "vip_days_left": vs["days_left"],
            "vip_days_ago": vs["days_ago"],
            "vip_label": vs["label"]}


def update_nickname(email: str, nickname: str) -> None:
    """改用户名（昵称），最长 24 字符。"""
    nickname = (nickname or "").strip()[:24]
    with _conn() as c:
        c.execute("UPDATE users SET nickname = ? WHERE email = ?", (nickname, email))


def get_invite_code(email: str) -> str:
    """取用户的邀请码；没有则生成一个（8 位大写字母数字）。"""
    email = (email or "").strip().lower()
    with _conn() as c:
        row = c.execute(
            "SELECT code FROM invite_codes WHERE email = ? LIMIT 1", (email,)
        ).fetchone()
        if row:
            return row["code"]
        # 生成不重复的码
        for _ in range(10):
            code = "".join(random.choices("ABCDEFGHJKMNPQRSTUVWXYZ23456789", k=8))
            exists = c.execute(
                "SELECT 1 FROM invite_codes WHERE code = ?", (code,)
            ).fetchone()
            if not exists:
                c.execute(
                    "INSERT INTO invite_codes (code, email, created_at) VALUES (?, ?, ?)",
                    (code, email, int(time.time())),
                )
                return code
    raise AuthError("邀请码生成失败，请重试")


def record_invite_click(code: str, ip: str = "") -> bool:
    """记录一次邀请链接点击（用于统计转化，不发放积分）。返回码是否有效。"""
    code = (code or "").strip().upper()
    if not code:
        return False
    with _conn() as c:
        inv = c.execute(
            "SELECT email FROM invite_codes WHERE code = ?", (code,)
        ).fetchone()
        if not inv:
            return False
        c.execute(
            "INSERT INTO invite_records (code, inviter_email, ip, status, created_at) "
            "VALUES (?, ?, ?, 'clicked', ?)",
            (code, inv["email"], ip or "", int(time.time())),
        )
        return True


def invite_stats(email: str) -> dict:
    """邀请统计：已注册人数、已获积分、剩余可获次数。"""
    email = (email or "").strip().lower()
    with _conn() as c:
        registered = c.execute(
            "SELECT COUNT(*) AS n FROM invite_records "
            "WHERE inviter_email = ? AND status = 'registered'",
            (email,),
        ).fetchone()["n"]
        clicked = c.execute(
            "SELECT COUNT(*) AS n FROM invite_records WHERE inviter_email = ?",
            (email,),
        ).fetchone()["n"]
    reward = credits.TASKS.get("invite", {}).get("reward", 25.0)
    return {
        "registered": registered,
        "clicked": clicked,
        "credits_earned": registered * reward,
        "max_reward": credits.INVITE_MAX_REWARD,
        "reward_each": reward,
    }


def invite_list(email: str, limit: int = 20) -> list:
    """邀请记录明细（最近 N 条）。"""
    email = (email or "").strip().lower()
    with _conn() as c:
        rows = c.execute(
            "SELECT invitee_email, status, created_at FROM invite_records "
            "WHERE inviter_email = ? ORDER BY id DESC LIMIT ?",
            (email, limit),
        ).fetchall()
    return [
        {
            "invitee": (r["invitee_email"] or "") or "未注册（仅点击）",
            "status": r["status"],
            "created_at": int(r["created_at"] or 0),
        }
        for r in rows
    ]


def award_task(email: str, task_type: str) -> dict:
    """
    完成任务奖励积分（仅用于「分享」等即时可验证的任务）。
    邀请奖励不走这里——邀请必须在被邀请人注册时才结算（见 login）。
    每个任务每个用户只奖励一次。
    """
    reward = credits.TASKS.get(task_type, {}).get("reward")
    if reward is None:
        return {"ok": False, "message": "未知任务类型", "quota_add": 0}

    with _conn() as c:
        # S-02 防刷：分享奖励要求账号已「建立」（首次生成已解锁），
        # 否则纯新号点一下就白拿 25。已建立 = bonus_unlocked == 1。
        if task_type == "share":
            u = c.execute(
                "SELECT quota, bonus_unlocked FROM users WHERE email = ?", (email,)
            ).fetchone()
            if u is None or int(u["bonus_unlocked"] or 0) == 0:
                return {"ok": False,
                        "message": "完成首次制卡后即可领取分享奖励",
                        "quota_add": 0,
                        "quota": float(u["quota"]) if u else 0.0}
        dup = c.execute(
            "SELECT 1 FROM task_rewards WHERE email = ? AND task_type = ?",
            (email, task_type),
        ).fetchone()
        if dup:
            quota = float(c.execute(
                "SELECT quota FROM users WHERE email = ?", (email,)
            ).fetchone()["quota"])
            return {"ok": False, "message": "该任务已领取过奖励", "quota_add": 0, "quota": quota}

        c.execute("UPDATE users SET quota = quota + ? WHERE email = ?", (reward, email))
        c.execute(
            "INSERT INTO task_rewards (email, task_type, reward, created_at) VALUES (?, ?, ?, ?)",
            (email, task_type, reward, int(time.time())),
        )
        quota = float(c.execute(
            "SELECT quota FROM users WHERE email = ?", (email,)
        ).fetchone()["quota"])

    return {"ok": True, "message": "任务完成，积分已到账", "quota_add": reward, "quota": quota}


def logout(token: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE token = ?", ((token or "").strip(),))


def get_quota(email: str) -> float:
    with _conn() as c:
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
    return float(row["quota"]) if row else 0.0


def add_quota(email: str, amount: float) -> None:
    with _conn() as c:
        c.execute("UPDATE users SET quota = quota + ? WHERE email = ?", (amount, email))


def deduct_quota(email: str, amount: float) -> float:
    """扣减算力，返回扣后的余额。

    ⚠️ 这是**不校验余额**的裸扣，仅供「事后冲正」等已知安全的场景使用。
    面向用户请求的入口请用 `reserve_quota`（带余额判定，原子操作）。
    """
    with _conn() as c:
        c.execute("UPDATE users SET quota = quota - ? WHERE email = ?", (amount, email))
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
    return float(row["quota"]) if row else 0.0


class InsufficientQuota(Exception):
    """算力不足。message 面向用户。"""


def reserve_quota(email: str, amount: float) -> float:
    """
    预扣算力（**原子**，余额不足则拒绝）。返回扣后余额。

    为什么要「预扣」而不是「先调 AI 再扣」：
        扣款发生在 AI 调用**之后**时，余额为 0 的用户仍能触发真实 API 调用——
        钱已经花了，扣成负数只是记账结果，止损是零。
        所以必须在调用 AI **之前**先把钱锁定。

    为什么必须是**原子**的 UPDATE ... WHERE quota >= ?：
        若先 SELECT 查余额再 UPDATE 扣减，两个并发请求会同时读到「余额够」，
        双双放行，双双扣款 —— 经典的 check-then-act 竞态。
        把判定写进 WHERE 子句，由 SQLite 的单条语句原子性来保证不会超扣。

    失败抛 InsufficientQuota（调用方转成 402）。
    """
    amount = float(amount)
    if amount <= 0:
        # 不花钱的操作（如 mock 模式）不该走预扣，直接返回当前余额
        return get_quota(email)

    with _conn() as c:
        cur = c.execute(
            "UPDATE users SET quota = quota - ? WHERE email = ? AND quota >= ?",
            (amount, email, amount),
        )
        if cur.rowcount == 0:
            row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
            have = float(row["quota"]) if row else 0.0
            raise InsufficientQuota(
                f"算力不足：本次预计需要 {amount:g} 积分，当前余额 {have:g} 积分。"
                f"请充值或完成邀请任务获取积分。"
            )
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
    return float(row["quota"]) if row else 0.0


def settle_quota(email: str, reserved: float, actual: float) -> float:
    """
    结算：把「预扣的 reserved」按「实际的 actual」冲正。返回最终余额。

    - actual < reserved（AI 实际更省）→ 退还差额
    - actual > reserved（AI 实际超支）→ 补扣差额；**但余额不会被扣成负数**
      （补扣时余额可能已不足，此时只扣到 0 为止，差额由平台承担——
       这是有意的：宁可少收几分钱，也不制造「欠费用户」这种运营麻烦）

    这是把「预扣」的安全性与「按实际 token 计费」的公平性结合起来的关键一步。
    """
    reserved = float(reserved or 0)
    actual = float(actual or 0)
    delta = reserved - actual            # >0 表示该退，<0 表示该补
    if abs(delta) < 1e-9:
        return unlock_signup_bonus(email)

    with _conn() as c:
        if delta > 0:
            c.execute("UPDATE users SET quota = quota + ? WHERE email = ?", (delta, email))
        else:
            # 补扣：用 MAX(0, ...) 保证不出现负数余额
            c.execute(
                "UPDATE users SET quota = MAX(0, quota + ?) WHERE email = ?",
                (delta, email),
            )
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
    return unlock_signup_bonus(email)


def unlock_signup_bonus(email: str) -> float:
    """
    S-04 防刷：首次成功生成后，解锁注册时分批发放的剩余积分。幂等。

    注册时只给了 SIGNUP_BONUS_IMMEDIATE，余下 signup_bonus_staged 锁着。
    用户在 settle_quota（首次真实生成结算）里触发本函数，把 staged 并入 quota，
    并置 bonus_unlocked=1。之后受 S-02 门槛约束的分享奖励也才领得到。
    老用户（祖父化 bonus_unlocked=1）与无 staged 的用户直接返回当前余额，无副作用。
    """
    with _conn() as c:
        row = c.execute(
            "SELECT quota, signup_bonus_staged, bonus_unlocked "
            "FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        if row is None:
            return 0.0
        if int(row["bonus_unlocked"] or 0):
            return float(row["quota"])
        staged = float(row["signup_bonus_staged"] or 0)
        if staged <= 0:
            c.execute("UPDATE users SET bonus_unlocked = 1 WHERE email = ?", (email,))
            return float(row["quota"])
        c.execute(
            "UPDATE users SET quota = quota + ?, signup_bonus_staged = 0, "
            "bonus_unlocked = 1 WHERE email = ?",
            (staged, email),
        )
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
    return float(row["quota"]) if row else 0.0


def refund_quota(email: str, amount: float) -> float:
    """原路退还预扣（AI 调用失败时用）。返回退还后余额。"""
    amount = float(amount or 0)
    if amount <= 0:
        return get_quota(email)
    with _conn() as c:
        c.execute("UPDATE users SET quota = quota + ? WHERE email = ?", (amount, email))
        row = c.execute("SELECT quota FROM users WHERE email = ?", (email,)).fetchone()
    return float(row["quota"]) if row else 0.0


# ============ 免登录体验前置（Aha Moment） ============
#
# 产品背景：强制「注册后才能看到 AI 生成效果」的门禁，在公网陌生人推广
# 中流失率极高。改为「先免费生成一次、看到精美卡片后再引导登录认领」，
# 转化率显著更高。
#
# 限次策略（用户拍板）：IP + 指纹双重限次。
# 每 IP 每天最多 3 次、每指纹每天最多 1 次——两者同时满足才放行。
# 指纹维度用于兜住「同一 WiFi 下多台设备」，IP 维度用于兜住「同一设备
# 清 cookie 换指纹」。双保险让白嫖刷量成本抬到「换 IP 还得换设备指纹」。

# 额度可用 .env 覆盖（ANON_FP_LIMIT / ANON_IP_LIMIT），不必改代码。
#
# 🔴 为什么不能「无限免登录生成」（2026-10-11 调过一轮）：
#    产品口径是「不注册也能生成」，但那说的是**不设门禁**，不是**不设上限**。
#    每生成一次就真实调用一次大模型，额度本质是**烧钱的闸门**。
#    原来的 1 次/指纹太紧 —— 用户试第二次就被拦住，体验上等于「必须注册」，
#    与「生成不用注册」自相矛盾；所以放宽到 3 次/指纹、10 次/IP，
#    既让陌生人能完整试一轮（生成 → 看卡 → 改数量 → 再生成），
#    又保证白嫖刷量的成本远高于收益。
ANON_IP_LIMIT = int(os.getenv("ANON_IP_LIMIT", "10"))   # 每 IP 每天最多免登录生成次数
ANON_FP_LIMIT = int(os.getenv("ANON_FP_LIMIT", "3"))    # 每指纹每天最多免登录生成次数


def anon_trial_count(ip: str, fingerprint: str) -> dict:
    """查询某 IP/指纹今日已用的免登录次数。"""
    now = int(time.time())
    today0 = now - (now % 86400)
    with _conn() as c:
        ip_n = c.execute(
            "SELECT COUNT(*) AS n FROM anonymous_trials WHERE ip = ? AND created_at >= ?",
            (ip, today0),
        ).fetchone()["n"]
        fp_n = c.execute(
            "SELECT COUNT(*) AS n FROM anonymous_trials WHERE fingerprint = ? AND created_at >= ?",
            (fingerprint, today0),
        ).fetchone()["n"]
    return {"ip_used": ip_n, "fp_used": fp_n,
            "ip_limit": ANON_IP_LIMIT, "fp_limit": ANON_FP_LIMIT}


def anon_can_trial(ip: str, fingerprint: str) -> tuple:
    """返回 (是否允许, 提示文案)。"""
    c = anon_trial_count(ip, fingerprint)
    if c["fp_used"] >= ANON_FP_LIMIT:
        return False, ("今天的免登录生成次数用完了。"
                       "注册一个账号（免费，立送 100 积分）就能继续生成，"
                       "还能把卡片导出成 .apkg 存进自己的卡包。")
    if c["ip_used"] >= ANON_IP_LIMIT:
        return False, ("当前网络今日的免登录生成次数已达上限。"
                       "注册后可继续使用（免费，立送 100 积分）。")
    return True, ""


def anon_record_trial(ip: str, fingerprint: str) -> None:
    """记录一次免登录生成（在 AI 调用**成功后**才记，失败不占用额度）。"""
    with _conn() as c:
        c.execute(
            "INSERT INTO anonymous_trials (ip, fingerprint, created_at) VALUES (?, ?, ?)",
            (ip, fingerprint, int(time.time())),
        )


# ============ 单卡重修额度 ============
#
# 为什么必须放在服务端：前端只用一个 localStorage 计数器（state.freeRegen）
# 挡住用户，服务端本来**完全没有约束**——既不计数也不计费。
# 直接循环打 /api/regenerate_card 就能无限次触发真实模型调用，
# 与 /api/generate 里「必须在调用 AI 之前预扣积分」形成明显缺口。
#
# 规则（与前端文案「免费重修 5 次」对齐，并给付费用户留出继续用的路）：
#   · 每个账号累计前 FREE_REGEN_LIMIT 次免费；
#   · 超出后每次收 REGEN_PRICE 积分（1 积分 = 1 张卡，重修正好产出 1 张卡）；
#   · 积分不足则明确拒绝，不再白跑模型。
FREE_REGEN_LIMIT = 5
REGEN_PRICE = 1.0


def regen_used(email: str) -> int:
    """该账号累计已用掉的免费重修次数（只数收费为 0 的那些）。"""
    if not email:
        return 0
    with _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM regen_log WHERE email = ? AND charged = 0",
            (email,),
        ).fetchone()
    return int(row["n"]) if row else 0


class RegenPriceChanged(Exception):
    """本次只允许免费处理，剩余次数已经变化。"""


def _regen_change(change):
    """在同一个短事务里更新重修记录和积分，释放写锁后才能请求模型。"""
    with _conn() as c:
        if c.in_transaction:
            # sqlite3 的 autocommit=False 已经自动开始事务。先取得写锁，
            # 不改任何一行，提交和回滚交给外层连接上下文。
            c.execute("UPDATE regen_log SET charged = charged WHERE 0")
            return change(c)
        c.execute("BEGIN IMMEDIATE")
        try:
            result = change(c)
            c.execute("COMMIT")
            return result
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise


def claim_regen(email: str, *, commit_free: bool = False, max_charge=None) -> tuple:
    """收费须先预扣并记账。免费结果只在完成后登记，名额变化时禁止自动转收费。"""
    def claim(c):
        row = c.execute(
            "SELECT COUNT(*) AS n FROM regen_log WHERE email = ? AND charged = 0",
            (email,),
        ).fetchone()
        used = int(row["n"])
        if used < FREE_REGEN_LIMIT:
            if not commit_free:
                return None, 0.0, FREE_REGEN_LIMIT - used
            charged = 0.0
        else:
            charged = float(REGEN_PRICE)
            if commit_free or (max_charge is not None and charged > max_charge):
                raise RegenPriceChanged()
            debit = c.execute(
                "UPDATE users SET quota = quota - ? WHERE email = ? AND quota >= ?",
                (charged, email, charged),
            )
            if debit.rowcount != 1:
                raise InsufficientQuota("重修积分不足")
        entry = c.execute(
            "INSERT INTO regen_log (email, charged, created_at) "
            "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM users WHERE email = ?)",
            (email, charged, int(time.time()), email),
        )
        if entry.rowcount != 1 or entry.lastrowid is None:
            raise RuntimeError("重修记录未写入")
        return int(entry.lastrowid), charged, max(0, FREE_REGEN_LIMIT - used - 1)

    return _regen_change(claim)


def release_paid_regen(email: str, entry_id: int, charged: float) -> None:
    """只撤销本次付费预留。记录不匹配时不退款，撤销失败则保留账目。"""
    if not entry_id or charged <= 0:
        raise RuntimeError("不是有效的付费预留")

    def release(c):
        entry = c.execute(
            "DELETE FROM regen_log WHERE id = ? AND email = ? AND charged = ?",
            (entry_id, email, charged),
        )
        if entry.rowcount != 1:
            raise RuntimeError("无法确认本次重修预留")
        credit = c.execute(
            "UPDATE users SET quota = quota + ? WHERE email = ?", (charged, email)
        )
        if credit.rowcount != 1:
            raise RuntimeError("重修退款未写入")

    _regen_change(release)


def regen_record(email: str, charged: float = 0.0) -> None:
    """记一次重修。charged=0 表示这次消耗的是免费额度。"""
    with _conn() as c:
        c.execute(
            "INSERT INTO regen_log (email, charged, created_at) VALUES (?, ?, ?)",
            (email, float(charged), int(time.time())),
        )
