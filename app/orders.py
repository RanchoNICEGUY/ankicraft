"""
订单、充值、激活码存储（SQLite）。

面包多模式流程：
1. 用户点购买 → 后端生成 out_order_id 落库（state=pending）+（可选）绑定邮箱。
2. 用户跳转面包多支付 → 支付成功 → 回调/查单确认。
3. 确认后：标记 paid + 给账户加积分 + 生成一张激活码（可转赠/找回）。
4. 退款：检测到 refund 后回收已发积分，标记 refunded。

订单状态机（orders.state）：
    pending  → 已创建，待支付
    paid     → 已支付，积分已发放
    failed   → 支付失败（面包多返回 cancel 等）
    expired  → 订单超时/过期（invalid）
    refunded → 已退款（积分已回收）

表：
- orders:       本地订单（out_order_id 主键，全量记录）
- recharge_log: 充值流水
- card_keys:    激活码（兑换码），充值后生成
- account:      算力账户（MVP 单机全局一个）
"""
import secrets
import sqlite3
import time
from pathlib import Path

from app import config

_DB_PATH = Path(config.database_path()).resolve()


def _conn() -> sqlite3.Connection:
    # 统一连接出口（WAL/busy_timeout=10s），见 app/config.py B-02
    return config.connect_db()


def init_db() -> None:
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS orders (
            out_order_id  TEXT PRIMARY KEY,
            order_id      TEXT,           -- 面包多订单号（回调/查单回填）
            product       TEXT,           -- coupon9.9 / subscribe25
            state         TEXT DEFAULT 'pending',
            quota_add     REAL,           -- 本单应发积分
            quota_granted REAL DEFAULT 0, -- 已实际发放的积分（用于退款回收）
            price         TEXT,
            created_at    INTEGER,
            paid_at       INTEGER,
            refunded_at   INTEGER,
            last_checked  INTEGER,        -- 最后一次查单时间
            raw_state     TEXT,           -- 面包多原始 state 快照
            recovered     INTEGER DEFAULT 0, -- 是否靠「金额+时间」兜底匹配找回
            mbd_order_id  TEXT,           -- 兜底匹配命中的面包多订单号（审计留痕）
            user_email    TEXT DEFAULT '', -- 归属用户（登录后下单才有）
            vip_until     INTEGER DEFAULT 0, -- 本单授予的会员到期时间（0=非订阅单）
            vip_prev      INTEGER DEFAULT 0, -- 授予前的到期时间（退款时精确还原）
            vip_months    INTEGER DEFAULT 0  -- 本单订阅周期数（面包多 rounds，审计用）
        );
        CREATE TABLE IF NOT EXISTS recharge_log (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            out_order_id TEXT,
            product      TEXT,
            price        TEXT,
            quota_add    REAL,
            card_key     TEXT,
            created_at   INTEGER
        );
        CREATE TABLE IF NOT EXISTS card_keys (
            card_key     TEXT PRIMARY KEY,
            product      TEXT,
            quota        REAL,
            state        TEXT DEFAULT 'unused',  -- unused / used
            created_at   INTEGER,
            used_at      INTEGER
        );
        CREATE TABLE IF NOT EXISTS account (
            id          INTEGER PRIMARY KEY CHECK (id = 1),
            quota       REAL DEFAULT 10.0
        );
        INSERT OR IGNORE INTO account (id, quota) VALUES (1, 10.0);
        """)
        # ---- 旧库迁移：补齐所有新列 ----
        cols = [r[1] for r in c.execute("PRAGMA table_info(orders)").fetchall()]
        migrations = {
            "user_email": "ALTER TABLE orders ADD COLUMN user_email TEXT DEFAULT ''",
            "quota_granted": "ALTER TABLE orders ADD COLUMN quota_granted REAL DEFAULT 0",
            "paid_at": "ALTER TABLE orders ADD COLUMN paid_at INTEGER",
            "refunded_at": "ALTER TABLE orders ADD COLUMN refunded_at INTEGER",
            "last_checked": "ALTER TABLE orders ADD COLUMN last_checked INTEGER",
            "raw_state": "ALTER TABLE orders ADD COLUMN raw_state TEXT",
            "recovered": "ALTER TABLE orders ADD COLUMN recovered INTEGER DEFAULT 0",
            "mbd_order_id": "ALTER TABLE orders ADD COLUMN mbd_order_id TEXT",
            "vip_until": "ALTER TABLE orders ADD COLUMN vip_until INTEGER DEFAULT 0",
            "vip_prev": "ALTER TABLE orders ADD COLUMN vip_prev INTEGER DEFAULT 0",
            "vip_months": "ALTER TABLE orders ADD COLUMN vip_months INTEGER DEFAULT 0",
        }
        for col, sql in migrations.items():
            if col not in cols:
                c.execute(sql)


# 产品定义：ID → (名称, 价格, 增加的积分, 面包多作品 url_key, 是否订阅型)
# url_key 来自面包多作品链接 https://mbd.pub/o/bread/<url_key>
# 积分制：1 积分 ≈ 1 张卡。免费送 100 积分。
#
# 第 5 位「是否订阅型」决定付款后是否授予会员（VIP）：
#   False = 一次性积分包，只加积分，不涉及会员有效期
#   True  = 订阅型，买家可选 1/2/3/6/12 个月，需写入 users.vip_expires_at
PRODUCTS = {
    "coupon9.9":     ("考研/考证卡券包", "9.90", 1000.0, "mbd-YZaVlp1raQ==", False),
    "subscribe25":   ("畅学会员订阅",   "25.00", 10000.0, "mbd-YZaVlp1rag==", True),
}


def get_product(product: str):
    return PRODUCTS.get(product)


def is_subscription(product: str) -> bool:
    """该商品是否为订阅型（付款后要授予会员有效期）。"""
    p = PRODUCTS.get(product)
    return bool(p and len(p) > 4 and p[4])


def product_base_price(product: str) -> float:
    """商品单价（订阅型 = 每月价格）。用于按实付金额反推购买月数。"""
    p = PRODUCTS.get(product)
    try:
        return float(p[1]) if p else 0.0
    except (TypeError, ValueError):
        return 0.0


def create_local_order(out_order_id: str, product: str, price: str, quota: float,
                       user_email: str = "", notify: bool = True) -> None:
    """
    创建本地订单（state=pending），可选推送钉钉通知。

    用户邮箱绑定：即使下单时未登录（user_email 为空），后续也可通过
    bind_order_email() 补绑（用户在兑换页填邮箱找回）。
    """
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO orders "
            "(out_order_id, product, state, quota_add, quota_granted, price, created_at, user_email) "
            "VALUES (?, ?, 'pending', ?, 0, ?, ?, ?)",
            (out_order_id, product, quota, price, int(time.time()), user_email or ""),
        )
    if notify:
        try:
            from app import notifier
            notifier.notify_order_created(get_order(out_order_id) or {})
        except Exception:
            pass


def bind_order_email(out_order_id: str, email: str) -> bool:
    """把订单绑定到某个邮箱（用户事后认领订单时用）。

    订阅单若在未登录时支付（当时没有邮箱可发会员），这里补发一次。
    """
    if not out_order_id or not email:
        return False
    with _conn() as c:
        c.execute("UPDATE orders SET user_email = ? WHERE out_order_id = ?",
                  (email.strip().lower(), out_order_id))
    # 补发会员（幂等；非订阅单/未支付/已有记录时内部会直接返回）
    try:
        apply_order_vip(out_order_id)
    except Exception:
        pass
    return True


def set_order_checked(out_order_id: str, raw_state: str = "") -> None:
    """记录一次查单动作（时间 + 面包多原始状态快照）。"""
    with _conn() as c:
        c.execute("UPDATE orders SET last_checked = ?, raw_state = ? WHERE out_order_id = ?",
                  (int(time.time()), raw_state or "", out_order_id))


def bind_mbd_order_id(out_order_id: str, mbd_order_id: str) -> None:
    """
    回填面包多订单号（order_id）。

    重要：这是「兜底匹配」找到真实订单后的关键动作 —— 一旦回填成功，
    后续查单就走最可信的 order_id 通道，不再依赖面包多是否记录了 out_order_id。
    """
    if not out_order_id or not mbd_order_id:
        return
    with _conn() as c:
        c.execute("UPDATE orders SET order_id=? WHERE out_order_id=?",
                  (str(mbd_order_id).strip(), out_order_id))


def mark_recovered(out_order_id: str, mbd_order_id: str) -> None:
    """标记该订单是靠兜底匹配找回的，便于运营核查异常单量。"""
    with _conn() as c:
        c.execute("UPDATE orders SET recovered=1, mbd_order_id=? WHERE out_order_id=?",
                  (str(mbd_order_id or "").strip(), out_order_id))


def mark_failed(out_order_id: str, reason: str = "", state: str = "failed") -> None:
    """
    标记订单失败/超时（且推送钉钉）。仅对仍处于 pending 的订单生效，避免覆盖已支付订单。
    state: failed（支付失败）| expired（超时过期）
    """
    order = get_order(out_order_id)
    if order is None:
        return
    if order["state"] in ("paid", "refunded"):
        return
    with _conn() as c:
        c.execute("UPDATE orders SET state = ?, last_checked = ? WHERE out_order_id = ?",
                  (state, int(time.time()), out_order_id))
    try:
        from app import notifier
        notifier.notify_order_failed(get_order(out_order_id) or {}, reason=reason)
    except Exception:
        pass


def get_order(out_order_id: str):
    with _conn() as c:
        row = c.execute("SELECT * FROM orders WHERE out_order_id=?", (out_order_id,)).fetchone()
    return dict(row) if row else None


def find_order_by_mbd_id(order_id: str):
    """用面包多订单号反查本地订单。"""
    if not order_id:
        return None
    with _conn() as c:
        row = c.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def _gen_card_key() -> str:
    """生成易读激活码：ANKI-XXXX-XXXX-XXXX。"""
    raw = secrets.token_hex(6).upper()  # 12 hex chars
    return "ANKI-" + "-".join(raw[i:i+4] for i in range(0, 12, 4))


def _credit_quota(email: str, amount: float, conn: sqlite3.Connection = None) -> None:
    """
    把算力充到指定用户；用户不存在（老流程/异常）则充到全局账户。

    重要：接受可选的 conn 参数，以便在调用方已有事务时复用同一连接。
    SQLite 同一时刻只允许一个写事务，若在事务内另开连接写库会
    直接抛 "database is locked"（支付充值场景踩过此坑）。
    """
    own = conn is None
    if own:
        conn = _conn()
    try:
        credited = False
        if email:
            row = conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone()
            if row:
                conn.execute("UPDATE users SET quota = quota + ? WHERE email = ?",
                             (amount, email))
                credited = True
        if not credited:
            conn.execute("UPDATE account SET quota = quota + ? WHERE id=1", (amount,))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def mark_paid(out_order_id: str, order_id: str = "", mbd_result: dict = None) -> dict:
    """
    把订单标记为已支付：加积分 +（订阅型）授予会员 + 生成激活码。幂等。
    返回订单信息（含 card_key / vip_until）；订单不存在返回 None。

    mbd_result：面包多的查单原始结果。传进来才能拿到订阅信息
    （expire_at / rounds / orderamount），否则订阅单只能按「1 个月」兜底。

    🔴 并发安全（2026-09-23 修，曾是一处会真金白银漏钱的竞态）
    旧实现是「get_order() 判 state != paid → 另开连接写」——典型的
    check-then-act：两个并发请求会同时读到 pending，双双执行 UPDATE 与
    _credit_quota，**一笔付款发两倍积分 + 两张激活码**。
    触发面很大，同一个订单同时可能被这几条路径撞上：
      · 前端支付成功页每 3 秒轮询 /api/pay/query
      · 打开「充值记录」自动补查所有 pending 单
      · 用户手动点「补查」/ 粘贴订单号认领
      · 面包多回调 /api/pay/notify（并发重试）

    现在改成 `BEGIN IMMEDIATE` 事务：它立刻申请 SQLite 的 RESERVED 写锁，
    并发调用会在此排队（连接 timeout=10s）而不是同时读到 pending；
    后到者拿到锁时读到的已是 paid，走幂等分支只回读激活码。
    整个过程在**同一个事务**里落地，不存在「已标 paid 但积分没发」的中间态。
    会员授予同样在这把锁内完成，所以也不会被并发重复顺延。
    """
    from app import auth as _auth
    from app import payment as _payment

    now = int(time.time())
    card_key = ""
    # 订阅相关（非订阅单保持 0）
    vip_until = 0
    vip_prev = 0
    vip_months = 0
    vip_label = ""
    quota_add = 0.0

    with _conn() as c:
        # 立刻拿写锁：把并发调用串行化，而不是让它们同时读到 pending
        c.execute("BEGIN IMMEDIATE")

        row = c.execute("SELECT * FROM orders WHERE out_order_id=?",
                        (out_order_id,)).fetchone()
        if row is None:
            return None
        order = dict(row)

        if order["state"] == "paid":
            # ---- 幂等分支：只回读激活码，绝不再发一次积分/会员 ----
            r = c.execute(
                "SELECT card_key FROM recharge_log WHERE out_order_id=?", (out_order_id,)
            ).fetchone()
            order["card_key"] = r["card_key"] if r else ""
            order["vip_until"] = int(order.get("vip_until") or 0)
            order["vip_months"] = int(order.get("vip_months") or 0)
            return order

        is_sub = is_subscription(str(order.get("product") or ""))
        quota_add = float(order.get("quota_add") or 0)

        # ---------- 1) 按实付金额还原「买了几份」----------
        # 订阅型商品 ¥25 是**每月单价**，买家选 3 个月实际付 ¥75。
        # 因此积分与会员时长都要按「实付 / 单价」缩放，不能一律按 1 个月发。
        sub = {"expire_at": 0, "months": 0, "pay_time": 0, "source": ""}
        multiplier = 1.0
        if mbd_result:
            sub = _payment.subscription_info(mbd_result)
            base_price = product_base_price(str(order.get("product") or ""))
            try:
                paid_amt = float(mbd_result.get("orderamount") or 0)
            except (TypeError, ValueError):
                paid_amt = 0.0
            if base_price > 0 and paid_amt > 0:
                m = paid_amt / base_price
                # 只接受 1~24 的整数倍（容差 2%），异常值一律当 1 份，防脏数据放大发放
                if 1 <= m <= 24.5 and abs(m - round(m)) <= 0.02:
                    multiplier = float(round(m))
                elif abs(m - 1) <= 0.02:
                    multiplier = 1.0
            if is_sub and multiplier > 1:
                quota_add = round(float(order.get("quota_add") or 0) * multiplier, 2)

        # ---------- 2) 订阅型：授予/顺延会员 ----------
        if is_sub:
            email = (order.get("user_email") or "").strip().lower()
            months = int(sub.get("months") or 0)
            if not months and multiplier > 1:
                months = int(multiplier)          # 拿不到周期数就用金额倍数兜底
            if months <= 0:
                months = 1
            vip_months = months
            # 先读「授予前」的到期时间：既是退款还原的依据，也是续费顺延的基准
            prow = (c.execute("SELECT vip, vip_expires_at FROM users WHERE email = ?",
                              (email,)).fetchone() if email else None)
            vip_prev = int(prow["vip_expires_at"] or 0) if prow else 0
            # 无论有没有邮箱，都把「本单应授予到什么时间」算出来记在订单上。
            # 否则未登录下单（无邮箱）的订阅单会连目标时间都没有，
            # 用户事后绑定邮箱时无从补发（见 apply_order_vip）。
            vip_until = _auth.compute_subscription_expiry(
                vip_prev, months=months, expire_at=int(sub.get("expire_at") or 0), now=now
            )
            if email:
                res = _auth.grant_subscription(
                    email, months=months,
                    expire_at=int(sub.get("expire_at") or 0), conn=c,
                )
                if res.get("ok"):
                    vip_until = int(res.get("expires_at") or vip_until)
                    st = _auth.vip_state(1, vip_until, now=now)
                    vip_label = st["label"]
            if not vip_label and vip_until:
                # 无邮箱（未登录下单）时也给个文案，便于钉钉通知里看到目标期限
                vip_label = _auth.vip_state(1, vip_until, now=now)["label"] + "（待绑定邮箱后生效）"

        card_key = _gen_card_key()
        c.execute(
            "UPDATE orders SET state='paid', order_id=COALESCE(NULLIF(?, ''), order_id), "
            "quota_add=?, quota_granted=?, paid_at=?, "
            "vip_until=?, vip_prev=?, vip_months=? WHERE out_order_id=?",
            (order_id, quota_add, quota_add, now,
             vip_until, vip_prev, vip_months, out_order_id),
        )
        # 充值归属：登录用户的订单充到个人，否则充到全局账户
        # 复用同一连接，避免事务内嵌套连接导致 database is locked
        _credit_quota(order.get("user_email") or "", quota_add, conn=c)
        c.execute(
            "INSERT INTO recharge_log (out_order_id, product, price, quota_add, card_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (out_order_id, order["product"], order["price"], quota_add, card_key, now),
        )
        c.execute(
            "INSERT INTO card_keys (card_key, product, quota, state, created_at) "
            "VALUES (?, ?, ?, 'unused', ?)",
            (card_key, order["product"], quota_add, now),
        )

    order["state"] = "paid"
    order["card_key"] = card_key
    order["quota_add"] = quota_add
    order["quota_granted"] = quota_add
    order["vip_until"] = vip_until
    order["vip_months"] = vip_months
    # vip_prev 是「本单授予**之前**的到期时间」，退款还原时的唯一依据。
    # 上面已经写进库了，这里同步进返回值，让接口/通知/诊断脚本看到的值与库里一致——
    # 否则排查「退款没还原对」时会看到 vip_prev 空着，误以为没记录。
    order["vip_prev"] = vip_prev
    order["vip_label"] = vip_label
    try:
        from app import notifier
        notifier.notify_order_paid(order, mbd_order_id=order_id,
                                   granted=quota_add, vip_label=vip_label)
    except Exception:
        pass
    return order


def apply_order_vip(out_order_id: str) -> dict:
    """把某笔已支付订阅单的会员补发给它的归属邮箱（幂等）。

    为什么需要这条路径：下单时若用户尚未登录（user_email 为空），
    mark_paid 里没有邮箱可发，会员就会被漏掉。而订单一旦置为 paid，
    再走 mark_paid 会命中幂等分支直接返回，永远不会补发。
    所以用户在兑换页绑定邮箱后，由这里按订单已记录的目标到期时间补发。
    """
    from app import auth as _auth

    order = get_order(out_order_id)
    if order is None:
        return {"ok": False, "reason": "order_not_found"}
    if order["state"] != "paid":
        return {"ok": False, "reason": "not_paid"}
    if not is_subscription(str(order.get("product") or "")):
        return {"ok": False, "reason": "not_subscription"}
    email = (order.get("user_email") or "").strip().lower()
    if not email:
        return {"ok": False, "reason": "no_email"}
    if int(order.get("vip_until") or 0) <= 0:
        return {"ok": False, "reason": "no_vip_recorded"}

    months = int(order.get("vip_months") or 0) or 1
    res = _auth.grant_subscription(email, months=months,
                                   expire_at=int(order["vip_until"]))
    return {"ok": bool(res.get("ok")), "email": email,
            "expires_at": res.get("expires_at", 0), **res}


def list_paid_orders(user_email: str) -> list:
    """
    列出某用户所有「已支付且发放过积分」的订单。

    用途：登录时自动巡检退款 —— 面包多退款**不会主动通知我们**
    （回调需闪电支付资质，未开通），只能在用户回来时主动去核。
    只捞 paid 状态的，因为 pending 本来就没发积分，没什么可回收的。
    """
    if not user_email:
        return []
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM orders WHERE user_email=? AND state='paid' "
            "AND order_id IS NOT NULL AND order_id != '' "
            "ORDER BY created_at DESC LIMIT 100",
            (user_email,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_cancelled(out_order_id: str) -> dict:
    """
    用户主动取消订单（「我不买了」）。

    严格约束：**只能取消 pending**。已支付/已退款的订单一律不动 ——
    用户钱都付了，界面上点个「取消」就把订单置为取消，是灾难。
    返回 {ok, state, reason}；订单不存在返回 None。
    """
    order = get_order(out_order_id)
    if order is None:
        return None
    cur = (order.get("state") or "").strip()
    if cur == "cancelled":
        return {"ok": True, "state": "cancelled", "reason": "已取消"}   # 幂等
    if cur != "pending":
        return {"ok": False, "state": cur,
                "reason": "订单已支付，不能取消" if cur == "paid" else f"订单状态为 {cur}，不能取消"}
    with _conn() as c:
        c.execute(
            "UPDATE orders SET state='cancelled', raw_state='user_cancel' WHERE out_order_id=? AND state='pending'",
            (out_order_id,),
        )
    return {"ok": True, "state": "cancelled", "reason": ""}


def expire_stale_pending(email: str, hours: int = 24) -> int:
    """
    把「点了购买但一直没付款」的僵尸 pending 单收成 expired。

    场景：用户跳到面包多后直接关掉页面 → 本地留一条永久 pending，
    既污染「未到账」列表让用户困惑，也让「补查」按钮永远查不到东西。
    超过 hours 小时仍未支付的，基本可以判定不会付了。

    返回清理条数。注意：pending 单从没发过积分，所以这里不涉及积分回滚。
    """
    if not email:
        return 0
    cutoff = int(time.time()) - hours * 3600
    with _conn() as c:
        cur = c.execute(
            "UPDATE orders SET state='expired', raw_state='stale', last_checked=? "
            "WHERE user_email=? AND state='pending' AND created_at < ?",
            (int(time.time()), email, cutoff),
        )
        return cur.rowcount or 0


def mark_refunded(out_order_id: str, revoke_quota: bool = True) -> dict:
    """
    标记订单已退款。默认回收已发放的积分 +（订阅型）撤销会员。幂等。
    返回订单信息（含 revoked 回收积分）；订单不存在返回 None。

    revoke_quota=False 用于「只改状态、保留积分」的场景
    （例如客服补偿、或运营决定不追回测试单）。

    🔴 会员回滚用「还原」而非「清零」：
    用户可能先买 1 个月、再买 3 个月，只退掉后一笔。
    若直接清零，前一笔的剩余期限会被误删。所以 mark_paid 时把
    「授予前的到期时间」记在 orders.vip_prev，这里原样写回去。
    """
    from app import auth as _auth

    order = get_order(out_order_id)
    if order is None:
        return None
    if order["state"] == "refunded":
        order["revoked"] = 0
        order["vip_revoked"] = 0
        return order

    granted = float(order.get("quota_granted") or 0) if revoke_quota else 0.0
    now = int(time.time())
    vip_revoked = 0
    with _conn() as c:
        c.execute(
            "UPDATE orders SET state='refunded', refunded_at=?, raw_state='refund' WHERE out_order_id=?",
            (now, out_order_id),
        )
        if granted > 0:
            # 回收积分（余额可为负，代表欠账；复用同一连接避免锁冲突）
            _credit_quota(order.get("user_email") or "", -granted, conn=c)
        if revoke_quota:
            c.execute("UPDATE orders SET quota_granted=0 WHERE out_order_id=?", (out_order_id,))
            # ---- 订阅型：把会员到期时间还原到本单授予之前 ----
            email = (order.get("user_email") or "").strip().lower()
            vip_until = int(order.get("vip_until") or 0)
            if (email and is_subscription(str(order.get("product") or ""))
                    and vip_until > 0):
                _auth.revoke_subscription(
                    email, restore_expires_at=int(order.get("vip_prev") or 0), conn=c
                )
                vip_revoked = vip_until

    order["state"] = "refunded"
    order["revoked"] = granted
    order["vip_revoked"] = vip_revoked
    try:
        from app import notifier
        notifier.notify_order_refunded(order, revoked=granted, vip_revoked=vip_revoked)
    except Exception:
        pass
    return order


def get_quota() -> float:
    with _conn() as c:
        row = c.execute("SELECT quota FROM account WHERE id=1").fetchone()
    return float(row["quota"]) if row else 10.0


def list_user_orders(user_email: str, limit: int = 50) -> list:
    """列出某个用户绑定的所有订单（最新的在前），供「充值记录」展示。"""
    if not user_email:
        return []
    with _conn() as c:
        rows = c.execute(
            "SELECT out_order_id, order_id, product, state, quota_add, quota_granted, "
            "price, created_at, paid_at, refunded_at, vip_until, vip_months "
            "FROM orders WHERE user_email = ? ORDER BY created_at DESC LIMIT ?",
            (user_email, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def list_pending_orders(user_email: str) -> list:
    """列出某用户所有「未确认支付」的订单（用于兜底补查）。"""
    if not user_email:
        return []
    with _conn() as c:
        rows = c.execute(
            "SELECT out_order_id, order_id, product, quota_add, quota_granted, price, created_at "
            "FROM orders WHERE user_email = ? AND state = 'pending' "
            "ORDER BY created_at DESC",
            (user_email,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_order_owner(out_order_id: str) -> str:
    """取订单归属邮箱（校验补查权限用）。"""
    order = get_order(out_order_id)
    return (order.get("user_email") or "") if order else ""


def redeem_card(card_key: str, user_email: str = "") -> dict:
    """
    用激活码兑换算力。返回 {ok, message, quota_add}。
    登录用户充到个人算力，未登录充到全局账户（兼容）。

    🔴 并发安全（2026-09-23 修）
    旧实现「先 SELECT state 判重 → 另开连接 UPDATE」，且 UPDATE 没带
    `AND state='unused'`。同一张卡密的两个并发请求都能通过判定，
    **同一张码重复到账**，而 card_keys 最终只记一次已用 —— 账实不符。
    现在整个「判重 → 置已用 → 充值」在 `BEGIN IMMEDIATE` 事务里完成，
    UPDATE 还带 `state!='used'` 条件，rowcount==0 即说明被别人抢先。
    """
    key = card_key.strip().upper()
    now = int(time.time())

    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM card_keys WHERE card_key=?", (key,)).fetchone()
        if row is None:
            return {"ok": False, "message": "激活码不存在，请检查输入"}
        if row["state"] == "used":
            return {"ok": False, "message": "该激活码已被使用"}

        cur = c.execute(
            "UPDATE card_keys SET state='used', used_at=? "
            "WHERE card_key=? AND state!='used'",
            (now, key),
        )
        if cur.rowcount == 0:
            # 竞态兜底：拿到锁时已被别人用掉
            return {"ok": False, "message": "该激活码已被使用"}
        _credit_quota(user_email, row["quota"], conn=c)

    return {"ok": True, "message": "充值成功", "quota_add": row["quota"]}
