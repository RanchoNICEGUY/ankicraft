"""
订单通知模块：把订单事件推送到钉钉群机器人。

设计：
- 用钉钉自定义机器人 webhook（关键词模式：「购买通知」必须出现在消息里）。
- 通知失败绝不阻塞主流程（订单/支付是核心，通知是旁路）。
- webhook 从 .env 的 DINGTALK_WEBHOOK 读取，未配置则静默跳过。

推送的事件：
- 订单创建（order_created）
- 支付成功（order_paid）
- 支付失败 / 超时（order_failed / order_expired）
- 退款（order_refunded）
"""
import json
import os
import urllib.request

# 钉钉消息必须包含的关键词（自定义机器人安全设置）
KEYWORD = "购买通知"


def _webhook() -> str:
    return os.getenv("DINGTALK_WEBHOOK", "").strip()


def is_configured() -> bool:
    return bool(_webhook())


def send_text(text: str) -> bool:
    """发送一条 markdown 文本到钉钉。失败返回 False（不抛异常）。"""
    url = _webhook()
    if not url:
        return False
    # 确保含关键词，否则钉钉会拦截
    content = text if KEYWORD in text else f"【{KEYWORD}】\n{text}"
    payload = {
        "msgtype": "markdown",
        "markdown": {
            "title": KEYWORD,
            "text": content,
        },
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = resp.read().decode("utf-8", "ignore")
        return '"errcode":0' in body or '"errcode": 0' in body
    except Exception:
        return False


def _fmt_amount(x) -> str:
    try:
        return f"{float(x):.2f}"
    except (TypeError, ValueError):
        return str(x)


def notify_order_created(order: dict) -> bool:
    """订单创建通知。"""
    text = (
        f"### 【{KEYWORD}】新订单创建\n"
        f"- **订单号**：{order.get('out_order_id', '-')}\n"
        f"- **商品**：{order.get('product', '-')}\n"
        f"- **金额**：¥{_fmt_amount(order.get('price'))}\n"
        f"- **积分**：{order.get('quota_add', 0)}\n"
        f"- **用户**：{order.get('user_email') or '（未登录/未绑定）'}\n"
        f"- **状态**：待支付"
    )
    return send_text(text)


def notify_order_paid(order: dict, mbd_order_id: str = "", granted: float = 0,
                      vip_label: str = "") -> bool:
    """支付成功通知。订阅单额外带一行会员有效期。"""
    text = (
        f"### 【{KEYWORD}】✅ 支付成功\n"
        f"- **订单号**：{order.get('out_order_id', '-')}\n"
        f"- **面包多单号**：{mbd_order_id or '-'}\n"
        f"- **商品**：{order.get('product', '-')}\n"
        f"- **金额**：¥{_fmt_amount(order.get('price'))}\n"
        f"- **已发积分**：{granted or order.get('quota_add', 0)}\n"
        f"- **用户**：{order.get('user_email') or '（未绑定）'}"
    )
    label = vip_label or order.get("vip_label") or ""
    if label:
        text += f"\n- **会员**：{label}"
    return send_text(text)


def notify_order_failed(order: dict, reason: str = "") -> bool:
    """支付失败/超时通知。"""
    text = (
        f"### 【{KEYWORD}】⚠️ 订单异常\n"
        f"- **订单号**：{order.get('out_order_id', '-')}\n"
        f"- **商品**：{order.get('product', '-')}\n"
        f"- **金额**：¥{_fmt_amount(order.get('price'))}\n"
        f"- **用户**：{order.get('user_email') or '（未绑定）'}\n"
        f"- **原因**：{reason or '支付失败或订单超时'}"
    )
    return send_text(text)


def notify_order_refunded(order: dict, revoked: float = 0, vip_revoked: int = 0) -> bool:
    """退款通知（含积分回收 / 会员撤销）。"""
    text = (
        f"### 【{KEYWORD}】↩️ 订单已退款\n"
        f"- **订单号**：{order.get('out_order_id', '-')}\n"
        f"- **商品**：{order.get('product', '-')}\n"
        f"- **金额**：¥{_fmt_amount(order.get('price'))}\n"
        f"- **已回收积分**：{revoked}\n"
        f"- **用户**：{order.get('user_email') or '（未绑定）'}"
    )
    if vip_revoked:
        text += "\n- **会员**：已撤销并还原至退款前有效期"
    return send_text(text)
