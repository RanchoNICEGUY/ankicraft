"""
阿里云邮件推送（DirectMail）发信模块。

用 API 方式发信（SingleSendMail），用 RAM AccessKey 认证（无需 SMTP 密码）。

阿里云 DirectMail SingleSendMail 接口（版本 2015-11-23）：
- 端点：https://dm.aliyuncs.com/
- 认证：RAM AccessKeyId / AccessKeySecret（需授予 dm:SingleSendMail 权限）
- 发信地址：控制台已验证的发信地址，如 admin@mail.lanche.website

配置（.env）：
- ALIYUN_ACCESS_KEY_ID      RAM AccessKeyId
- ALIYUN_ACCESS_KEY_SECRET  RAM AccessKeySecret
- ALIYUN_MAIL_ACCOUNT       发信地址，如 admin@mail.lanche.website

用法：
    from app.mailer import send_mail
    send_mail("收件人@qq.com", "标题", "正文", body_type="html")
"""
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request

DM_ENDPOINT = "https://dm.aliyuncs.com/"
DM_VERSION = "2015-11-23"


def _ak_id() -> str:
    return os.getenv("ALIYUN_ACCESS_KEY_ID", "").strip()


def _ak_secret() -> str:
    return os.getenv("ALIYUN_ACCESS_KEY_SECRET", "").strip()


def _account() -> str:
    return os.getenv("ALIYUN_MAIL_ACCOUNT", "").strip()


def is_configured() -> bool:
    """是否已配置发信所需的 AK 与发信地址。"""
    return bool(_ak_id() and _ak_secret() and _account())


def _sign(params: dict) -> str:
    """阿里云 RPC 签名 V1（HMAC-SHA1），与已验证通过的实现保持一致。"""
    sorted_params = sorted(params.items(), key=lambda x: x[0])
    query = urllib.parse.urlencode(sorted_params, quote_via=urllib.parse.quote)
    string_to_sign = "POST&%2F&" + urllib.parse.quote(query, safe="")
    key = (_ak_secret() + "&").encode("utf-8")
    h = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha1)
    return base64.b64encode(h.digest()).decode("utf-8")


def _call(api: str, params: dict) -> dict:
    """调用阿里云 DirectMail 接口，返回 JSON 结果。"""
    body = dict(params)
    body.update({
        "AccessKeyId": _ak_id(),
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "SignatureNonce": str(int(time.time() * 1000)),
        "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "Format": "JSON",
        "Version": DM_VERSION,
        "Action": api,
    })
    body["Signature"] = _sign(body)
    data = urllib.parse.urlencode(body).encode("utf-8")
    req = urllib.request.Request(DM_ENDPOINT, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
    result = json.loads(raw)
    if "Code" in result and result["Code"] != "OK":
        raise RuntimeError(f"邮件发送失败: {result.get('Message', result.get('Code'))}")
    return result


def send_mail(to_addr: str, subject: str, body: str, body_type: str = "plain") -> bool:
    """
    发送一封邮件。返回是否成功。

    body_type: "plain" 纯文本 | "html" HTML 正文
    """
    if not is_configured():
        raise RuntimeError("邮件未配置（缺少 ALIYUN_ACCESS_KEY_ID / ALIYUN_ACCESS_KEY_SECRET / ALIYUN_MAIL_ACCOUNT）")

    params = {
        "AccountName": _account(),
        # 发件人昵称：不配的话邮件客户端会直接显示 AccountName 前缀（如 admin），
        # 看着像垃圾邮件。用品牌名，可用 .env 的 ALIYUN_MAIL_FROM_ALIAS 覆盖。
        "FromAlias": os.getenv("ALIYUN_MAIL_FROM_ALIAS", "Anki 小工坊"),
        "ReplyToAddress": "false",
        "AddressType": "1",  # 1=触发邮件
        "ToAddress": to_addr,
        "Subject": subject,
    }
    if body_type == "html":
        params["HtmlBody"] = body
    else:
        params["TextBody"] = body

    _call("SingleSendMail", params)
    return True
