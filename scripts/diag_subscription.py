#!/usr/bin/env python
"""
诊断面包多「订阅单」到底返回了哪些字段（默认只读，不动任何数据）。

背景：
  面包多的 ¥25 商品是订阅型，买家在商品页可选 1/2/3/6/12 个月。
  我们需要从查单结果里读出「这次买了多久 / 到期是什么时候」，
  但开发阶段账号里 0 笔真实订单，**没能实测到字段名**，
  只能按候选名兼容（见 app/payment.py 的 _EXPIRE_KEYS / _ROUNDS_KEYS）。

  这个脚本就是用来把「猜测」变成「事实」的：你自己真实买一单（哪怕 ¥25），
  然后跑一次，它会打印面包多返回的**全部原始字段**，并告诉你
  我们当前能不能正确解析出到期时间。

用法：
  # 1) 列出面包多账号下所有订单（找订单号）
  .venv/bin/python scripts/diag_subscription.py --list

  # 2) 用订单号查详情，打印原始 JSON + 解析结果
  .venv/bin/python scripts/diag_subscription.py --mbd <32位订单号>

  # 3) 直接看本地某笔订阅单的落库情况（vip_until / vip_months / vip_prev）
  .venv/bin/python scripts/diag_subscription.py --local

  # 4) 看某个用户的会员状态
  .venv/bin/python scripts/diag_subscription.py --user someone@qq.com

只读：不会修改数据库，也不会去面包多下单。
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from app import auth, orders, payment  # noqa: E402


def _fmt_ts(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "-"
    if v <= 0:
        return "-"
    if v > 10_000_000_000:      # 毫秒
        v //= 1000
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))


def cmd_list():
    print("=" * 78)
    print("面包多订单列表（GET order-list）")
    if not payment.is_configured():
        print("❌ 未配置 MBD_DEV_KEY")
        return 1
    rows = payment.list_orders(page=1, limit=50)
    if not rows:
        print("（空）账号下没有有效订单。注意：order-list **不包含已退款订单**。")
        return 0
    for i, o in enumerate(rows, 1):
        print(f"\n[{i}] orderid     = {o.get('orderid')}")
        print(f"    urlkey      = {o.get('urlkey')}")
        print(f"    orderamount = {o.get('orderamount')}")
        print(f"    ordertime   = {o.get('ordertime')}  ({_fmt_ts(o.get('ordertime'))})")
        extra = {k: v for k, v in o.items()
                 if k not in ("orderid", "urlkey", "orderamount", "ordertime")}
        if extra:
            print(f"    其它字段    = {json.dumps(extra, ensure_ascii=False)}")
    print(f"\n共 {len(rows)} 条。挑一条订阅单，用 --mbd <orderid> 看详情。")
    return 0


def cmd_mbd(mbd_id):
    print("=" * 78)
    print(f"面包多订单详情：{mbd_id}")
    try:
        result = payment.query_order(order_id=mbd_id)
    except payment.OrderNotFound as e:
        print(f"❌ 查无此订单：{e}")
        return 1
    except payment.PaymentError as e:
        print(f"❌ 查询失败：{e}")
        return 1

    print("\n--- 面包多返回的全部字段（原始 JSON）---")
    print(json.dumps(result, ensure_ascii=False, indent=2))

    print("\n--- 我们关心的字段 ---")
    print(f"state      = {result.get('state')}   is_paid={payment.is_paid(result)}  "
          f"is_refunded={payment.is_refunded(result)}")
    print(f"payway     = {result.get('payway')}")
    print(f"orderamount= {result.get('orderamount')}")

    info = payment.subscription_info(result)
    print("\n--- 订阅信息解析结果 ---")
    print(f"expire_at  = {info['expire_at']}  ({_fmt_ts(info['expire_at'])})  来源字段={info['source'] or '未命中'}")
    print(f"months     = {info['months']}")
    print(f"pay_time   = {info['pay_time']}  ({_fmt_ts(info['pay_time'])})")

    if info["expire_at"]:
        print("\n✅ 解析成功：能拿到绝对到期时间，会员有效期会准确落库。")
    elif info["months"]:
        print("\n⚠️  只解析到周期数，没拿到绝对到期时间。")
        print("   影响：会按「当前到期日 + N 个月」顺延（逻辑正确，但如果面包多")
        print("   的订阅到期时间与我们的推算有差异，会显示得不准）。")
        print("   建议：把上面「全部字段」里的时间类字段名发我，加进候选列表。")
    else:
        print("\n❌ 既没拿到到期时间也没拿到周期数 —— 会退化成「按 1 个月」兜底。")
        print("   请把上面「面包多返回的全部字段」整段发我，我按真实字段名补解析。")

    # 顺便看看是不是我们自己的订单
    local = orders.find_order_by_mbd_id(mbd_id)
    if local:
        print(f"\n--- 本地订单匹配 ---")
        print(f"out_order_id={local['out_order_id']} product={local['product']} "
              f"state={local['state']} 用户={local['user_email'] or '(未绑定)'}")
    return 0


def cmd_local():
    print("=" * 78)
    print("本地订阅单落库情况（orders 表）")
    with orders._conn() as c:
        rows = c.execute(
            "SELECT out_order_id, product, state, quota_add, quota_granted, user_email, "
            "paid_at, vip_until, vip_prev, vip_months FROM orders "
            "WHERE vip_until > 0 OR product = 'subscribe25' "
            "ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
    if not rows:
        print("（空）还没有任何订阅单记录。")
        return 0
    for r in rows:
        print(f"\n  {r['out_order_id']}")
        print(f"    product={r['product']}  state={r['state']}  用户={r['user_email'] or '(未绑定)'}")
        print(f"    积分   = {r['quota_granted']} / 应发 {r['quota_add']}")
        print(f"    vip_until  = {r['vip_until']}  ({_fmt_ts(r['vip_until'])})")
        print(f"    vip_prev   = {r['vip_prev']}  ({_fmt_ts(r['vip_prev'])})  ← 退款还原用")
        print(f"    vip_months = {r['vip_months']}")
    return 0


def cmd_user(email):
    print("=" * 78)
    st = auth.get_vip(email)
    print(json.dumps(st, ensure_ascii=False, indent=2))
    if st.get("exists"):
        print(f"\n展示文案：{st['label']}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="面包多订阅字段诊断（只读）")
    ap.add_argument("--list", action="store_true", help="列出面包多账号下的订单")
    ap.add_argument("--mbd", metavar="ORDER_ID", help="查某笔面包多订单详情并解析订阅字段")
    ap.add_argument("--local", action="store_true", help="看本地订阅单落库情况")
    ap.add_argument("--user", metavar="EMAIL", help="看某用户的会员状态")
    a = ap.parse_args()

    if a.list:
        return cmd_list()
    if a.mbd:
        return cmd_mbd(a.mbd)
    if a.local:
        return cmd_local()
    if a.user:
        return cmd_user(a.user)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
