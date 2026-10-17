"""
面包多（mbd.pub）对接模块。

方案：面包多「作品购买页」+ 独立订单号（out_order_id）+ 回调 + 主动查单。

流程：
1. 前端点「获取卡券/订阅」→ 后端生成 out_order_id 落库。
2. 后端返回面包多购买页 URL（作品 url_key + ?out_order_id=xxx），前端跳转。
3. 用户支付成功 → 面包多回调 POST /api/pay/mbd/notify（JSON，含 out_order_id + state=1）。
4. 后端验单：回调 + 主动查单（order-detail）双重验证 → 充值算力 + 发激活码。

关键接口（已核实）：
- 基础 URL：https://x.mbd.pub/api/ ，所有请求 Header 带 x-token（开发者 key）
- 回调：POST JSON {order_id, out_order_id, product_name, amount, state}，state=1 成功，响应 200
- 查单：GET https://x.mbd.pub/api/order-detail?out_order_id=xxx （header x-token），state=="success" 已支付
- 购买页跳转：https://mbd.pub/o/bread/<url_key>?out_order_id=<你的订单号>

所有密钥从 .env 读取，绝不硬编码。
"""
import os
import time
from typing import Optional

import httpx

# 面包多 API 基础地址
MBD_API_BASE = "https://x.mbd.pub/api/"


class PaymentError(Exception):
    """支付相关业务异常。"""


class OrderNotFound(PaymentError):
    """订单在面包多不存在（最常见：out_order_id 未被记录 / 尚未支付）。

    单独成类是为了让上层能用「换个渠道再查」而不是直接放弃。
    """


def _token() -> str:
    return os.getenv("MBD_DEV_KEY", "").strip()


def is_configured() -> bool:
    """是否已配置开发者 key。"""
    return bool(_token())


def _headers() -> dict:
    return {"x-token": _token()}


def build_out_order_id(prefix: str = "ankicraft") -> str:
    """生成不可重复的独立订单号。"""
    ts = int(time.time() * 1000)
    return f"{prefix}{ts}{os.urandom(3).hex()}"


def build_buy_url(url_key: str, out_order_id: str) -> str:
    """
    生成带独立订单号的面包多购买页跳转地址。

    ⚠️ 血的教训（2026-09-22 实测）：
    绝对不要在这里追加 out_order_id 以外的任何参数。

    面包多支付完成后会往当前 URL 末尾硬拼 `?after_pay=1`（而不是判断是否已存在 `?`）。
    一旦我们多传了 `email=xxx`，这个 after_pay 就会被并进 email 的值里，
    变成 `email=user***@example.com?after_pay=1`，进而破坏面包多对 query 的解析，
    最终结果是 **out_order_id 根本不会被面包多记录**，查单永远返回「无此订单」。

    实测证据：
    - 用户实际 URL: ...?out_order_id=ankicraft179...&email=user***%40qq.com%3Fafter_pay%3D1
    - 用 out_order_id 查单 -> 400 无此订单（各种变体都查不到）
    - 但用面包多自己的 order_id 查单 -> 200，订单真实存在（9.9 元）

    因此：只传 out_order_id，用户邮箱仅保留在本地库做归属，绝不进 URL。

    2026-09-23：原先签名里留了个 `email=""` 参数（注释写「保留仅为向后兼容，不拼进 URL」）。
    实测发现这种「留着但不用」的参数反而最危险——后来人看到它，很容易顺手拼回 URL，
    把上面这个坑重踩一遍。已彻底删除，从签名上消灭误用可能。
    """
    from urllib.parse import quote

    key = url_key.strip().lstrip("/")
    # 只带 out_order_id，绝不追加其他参数（见上方说明）
    return f"https://mbd.pub/o/bread/{key}?out_order_id={quote(out_order_id, safe='')}"


def clean_order_id(raw: str) -> str:
    """
    清洗用户粘贴的面包多订单号。

    ⚠️ 2026-09-22 实测：面包多**自己不 trim**。
    传 `" <32位> "` 会直接报「order_id应为长度32位的字符串」，
    传正确长度但带不可见字符同样报错。而用户从支付成功页复制时，
    极易带上首尾空格、换行、或从网页复制来的零宽字符，所以必须由我们洗。

    实测结论（订单号格式）：
    - 是 **32 位字符串**，字母数字混合（hex，含 a-f），**不是纯数字**；
      构造一个 32 位纯数字反而「查无此订单」。
    - **大小写均可命中**（小写/大写都返回同一订单）。
    - 前后带空格 → 报长度错误，所以 strip 是必须的。

    清洗动作：去掉所有空白与零宽字符、去掉常见的复制噪音、统一转小写。
    """
    if not raw:
        return ""
    s = str(raw)
    # 去掉所有空白（含全角空格）与零宽 / BOM 类不可见字符
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u00a0", "\u3000"):
        s = s.replace(ch, "")
    s = "".join(s.split())
    # 用户可能连标签一起复制，例如 "订单号：xxx" / "订单号: xxx"
    for prefix in ("订单号：", "订单号:", "订单号", "order_id=", "order_id:", "订单id："):
        if s.startswith(prefix):
            s = s[len(prefix):]
    # 用户可能连面包多支付成功页的整条 URL 一起复制，尝试抽出订单号
    if "order_id=" in s:
        s = s.split("order_id=")[-1]
    # 去掉可能黏上的 query 后缀（面包多会往 URL 拼 ?after_pay=1）
    for cut in ("?", "&", "#", "/", " "):
        if cut in s:
            s = s.split(cut)[0]
    return s.strip().lower()


def query_order(out_order_id: Optional[str] = None, order_id: Optional[str] = None) -> dict:
    """
    主动查询订单（用独立订单号或面包多订单号二选一）。
    返回 result 字典；state == "success" 表示已支付。

    异常语义（重要）：
    - OrderNotFound：面包多明确说「无此订单」——属于可预期的正常情况，
      调用方应据此尝试其他查单渠道，而不是当作系统故障。
    - PaymentError：网络异常、认证失败、响应非 JSON 等真正的故障。

    ⚠️ 面包多业务错误也返回 HTTP 400，但响应体是合法 JSON，
    所以不能只看状态码，要先尝试解析 JSON 再判断。
    """
    if not is_configured():
        raise PaymentError("支付未配置（缺少 MBD_DEV_KEY）")

    params = {}
    # 面包多不 trim，订单号一律先清洗再送出去（见 clean_order_id 注释）
    _oid = clean_order_id(order_id) if order_id else ""
    _out = str(out_order_id).strip() if out_order_id else ""
    if _oid:
        params["order_id"] = _oid
    elif _out:
        params["out_order_id"] = _out
    else:
        raise PaymentError("查询订单需要 out_order_id 或 order_id")
    # 供错误文案使用（避免把原始脏字符串回显给用户）
    order_id, out_order_id = _oid or order_id, _out or out_order_id

    try:
        resp = httpx.get(f"{MBD_API_BASE}order-detail", params=params,
                         headers=_headers(), timeout=15)
    except httpx.HTTPError as e:
        raise PaymentError(f"查询订单网络异常: {e}") from e

    # 面包多的业务错误也用 HTTP 400，但 body 是 JSON，所以先尝试解析
    try:
        data = resp.json()
    except ValueError:
        raise PaymentError(
            f"查询订单失败：响应非 JSON（HTTP {resp.status_code}）"
        ) from None

    # 🔴 必须是 dict 才能继续（2026-09-23 修）
    # 网关/反代在 502 等场景可能返回 JSON 数组或裸字符串，此时 data.get 会抛
    # AttributeError —— 它既不是 PaymentError 也不是 ValueError，
    # 会穿透所有 `except payment.PaymentError` 直达接口层变成 500。
    if not isinstance(data, dict):
        raise PaymentError(
            f"查询订单失败：响应结构异常（HTTP {resp.status_code}）"
        )

    code = data.get("code")
    if code != 200:
        info = str(data.get("error_info", "") or "")
        # 「无此订单」是可预期结果，单独归类，便于上层回退到其他渠道
        if "无此订单" in info or "订单不存在" in info:
            raise OrderNotFound(f"查无此订单: {out_order_id or order_id}")
        # ⚠️ 2026-09-22 实测补充：面包多对**格式不合法**的订单号也返回业务错误，
        # 文案是「order_id应为长度32位的字符串」。这属于**用户输入问题**而非系统故障，
        # 必须归到 OrderNotFound，否则上层会把它当成 502 甩给用户看，体验很差。
        # 实测该文案在传空串/带空格/长度不对时都会出现。
        if "长度32位" in info or "32位" in info or "应为" in info:
            raise OrderNotFound(f"订单号格式不正确: {info}")
        raise PaymentError(f"查询订单失败: {info or f'HTTP {resp.status_code}'}")
    result = data.get("result", {})
    # 上层（is_paid / is_refunded / _guess_product_from_mbd）都对 result 调 .get()，
    # 所以这里必须保证它一定是 dict，不能把 list/str/None 漏出去。
    return result if isinstance(result, dict) else {}


def is_paid(order_result: dict) -> bool:
    """判断订单查询结果是否已支付。"""
    return order_result.get("state") == "success"


def is_refunded(order_result: dict) -> bool:
    """
    判断订单是否已退款。

    面包多的退款特征（实测）：
    - payway == "refund" 表示该笔为退款/已退款；
    - 部分情况 state 会变为 cancel/refund 等。
    只要命中任一特征即视为已退款。
    """
    payway = str(order_result.get("payway", "") or "").lower()
    if payway == "refund":
        return True
    return str(order_result.get("state", "") or "").lower() in ("refund", "refunded")


def is_failed(order_result: dict) -> bool:
    """判断订单是否支付失败/取消（未成功且不会再成功）。"""
    return str(order_result.get("state", "") or "").lower() == "cancel"


def is_expired(order_result: dict) -> bool:
    """判断订单是否已过期。"""
    return str(order_result.get("state", "") or "").lower() == "invalid"


# ============ 订阅（会员有效期）字段解析 ============
#
# 背景：¥25 商品是「订阅型」——买家在面包多商品页可选 1/2/3/6/12 个月，一次性付款。
# 我们需要从查单结果里还原「这次到底买了多久 / 到期是什么时候」。
#
# ⚠️ 诚实说明（2026-09-23）：账号当前 0 笔真实订单，**没能实测到订阅单的字段名**。
#   因此这里采取「多字段名兼容 + 原始快照留痕」的防御式解析：
#     · 绝对到期时间：expire_at / expire_time / expireAt / end_time / expire
#     · 订阅周期数（月）：rounds / round / months / month / period / duration / cycle
#     · 支付时间：paytime / pay_time / ordertime / order_time
#   任何一项命中即可。若全都没命中，调用方会退化成「按 1 个月」兜底，
#   并把整份 result 存进 orders.raw_state 供事后核对（见 scripts/diag_subscription.py）。

# 时间戳字段名候选（按可信度排序）
_EXPIRE_KEYS = ("expire_at", "expire_time", "expireAt", "expire", "end_time", "endtime")
_ROUNDS_KEYS = ("rounds", "round", "months", "month", "period", "duration", "cycle", "cycles")
_PAYTIME_KEYS = ("paytime", "pay_time", "ordertime", "order_time", "paid_at")


def _to_int(v) -> int:
    """宽松转 int：容忍 str / float / None / 带空白的数字。"""
    if v is None or v == "":
        return 0
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return 0


def _pick(result: dict, keys) -> int:
    """按候选顺序取第一个能解析出正整数的字段。"""
    for k in keys:
        n = _to_int(result.get(k))
        if n > 0:
            return n
    return 0


def subscription_info(order_result: dict) -> dict:
    """从面包多查单结果里解析订阅信息（**只如实提取，不做任何顺延推算**）。

    返回 {expire_at, months, pay_time, source, raw}
      · expire_at：面包多给的绝对到期时间戳（0 = 未提供）
      · months   ：订阅周期数（0 = 未提供）
      · pay_time ：面包多记录的支付时间（0 = 未提供）
      · source   ：expire_at 的来源字段名，便于排查（'' 表示没拿到）

    顺延（续费要接着原到期日往后加）**不在这里做**，由
    auth.grant_subscription() 负责——只有它能看到用户当前的到期时间。
    """
    r = order_result if isinstance(order_result, dict) else {}

    expire_at = 0
    source = ""
    for k in _EXPIRE_KEYS:
        n = _to_int(r.get(k))
        if n > 0:
            expire_at = n
            source = k
            break

    months = _pick(r, _ROUNDS_KEYS)
    pay_time = _pick(r, _PAYTIME_KEYS)

    # 面包多的 expire_at 若给的是毫秒时间戳（13 位），统一降到秒
    if expire_at > 10_000_000_000:
        expire_at //= 1000
    if pay_time > 10_000_000_000:
        pay_time //= 1000

    # ⚠️ 这里**刻意不**用「支付时间 + months」去反推 expire_at（2026-09-23 踩坑）：
    #   一开始这么做了，结果续费场景被算错 —— 反推出来的是「本次支付起算 N 个月」，
    #   而正确语义是「在原到期日基础上顺延 N 个月」。两者在续费时差一整段剩余期限
    #   （实测：已剩 3 个月时再买 6 个月，被算成只剩到「今天+6 个月」，
    #    等于白吞掉用户已付的 3 个月）。
    #   因此 expire_at 只如实反映面包多给的值；顺延逻辑统一交给
    #   auth.grant_subscription()，那里能同时看到「当前到期时间」。
    #
    # 只给了到期时间没给周期数时，反推月数仅用于「开通 N 个月」的文案与审计，
    # 不参与任何计费/时长计算。
    if expire_at and not months and pay_time and expire_at > pay_time:
        months = max(1, round((expire_at - pay_time) / (30 * 86400)))

    return {"expire_at": expire_at, "months": months,
            "pay_time": pay_time, "source": source, "raw": r}


def is_subscription_result(order_result: dict) -> bool:
    """判断这份查单结果是否携带订阅信息（即：这是一笔订阅单，不是一次性卡券）。"""
    info = subscription_info(order_result)
    return bool(info["expire_at"] or info["months"])


def list_orders(page: int = 1, limit: int = 50) -> list:
    """拉取面包多账号下的订单列表（GET order-list）。失败返回空列表。"""
    if not is_configured():
        return []
    try:
        resp = httpx.get(f"{MBD_API_BASE}order-list",
                         params={"page": page, "limit": limit},
                         headers=_headers(), timeout=15)
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    if data.get("code") != 200:
        return []
    return (data.get("result") or {}).get("orders") or []


def find_order_by_amount(url_key: str, amount: float,
                         after_ts: int = 0, tolerance: float = 0.01) -> Optional[dict]:
    """
    辅助匹配：按「作品 + 金额 + 时间窗」从订单列表里找回真实订单。

    ⚠️ 实测限制（2026-09-22）：
    order-list 接口 **不包含已退款订单**（账号 count=0，但退款单用 order_id 能查到）。
    因此本函数只对「未退款的有效订单」有效，不能作为主兜底通道。

    真正的兜底通道是「用户提供面包多订单号」→ 见 find_order_by_mbd_id / 前端认领入口。
    本函数保留作为辅助：当订单有效且列表接口正常时，可自动补齐。

    ⚠️ 金额必须是**单价的正整数倍**（2026-09-23 修）：
    订阅型商品 ¥25 是「每月」单价，买家选 3 个月实际付 ¥75。
    旧实现只认 `abs(amount - 25) <= 0.01`，会把 75 元的真实订单判为不匹配，
    导致「用户付了 3 个月的钱，兜底查单永远找不回这笔单」。
    现在接受 amount / base ∈ {1,2,3,...,24} 的整数倍（容差 2%，覆盖分账抹零）。

    返回匹配到的最新订单 dict；匹配不到返回 None。
    """
    if not url_key:
        return None

    want_key = url_key.strip().lstrip("/")
    # 面包多的 urlkey 不带 mbd- 前缀，这里做一次归一化兼容
    norm = lambda s: (s or "").strip().lstrip("/").replace("mbd-", "")
    base = float(amount or 0)

    def _amount_ok(amt: float) -> bool:
        if base <= 0:
            return abs(amt - base) <= tolerance
        if abs(amt - base) <= tolerance:
            return True
        mult = amt / base
        # 允许 1..24 个月的整数倍，容差 2%（覆盖平台抹零/优惠）
        if 1 <= mult <= 24.5 and abs(mult - round(mult)) <= 0.02:
            return True
        return False

    best = None
    for o in list_orders(page=1, limit=50):
        if norm(o.get("urlkey")) != norm(want_key):
            continue
        try:
            amt = float(o.get("orderamount") or 0)
        except (TypeError, ValueError):
            continue
        if not _amount_ok(amt):
            continue
        try:
            ot = int(o.get("ordertime") or 0)
        except (TypeError, ValueError):
            ot = 0
        if after_ts and ot and ot < after_ts:
            continue
        # 取时间最新的一笔
        if best is None or ot > int(best.get("ordertime") or 0):
            best = o
    return best
