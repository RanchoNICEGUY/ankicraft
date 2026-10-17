#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mailrelay.py

IMAP IDLE listener that relays incoming mail to multiple IM sinks.

Supported sinks (configured in config.json -> notify):
  dingtalk    DingTalk custom robot webhook (+ optional signing secret)
  wecom       WeCom / 企业微信群机器人 webhook
  serverchan  Server酱 SendKey -> WeChat  (https://sct.ftqq.com)
  pushplus    PushPlus token -> WeChat    (http://www.pushplus.plus)
  onebot      OneBot / NapCat / go-cqhttp HTTP endpoint -> QQ
  generic     arbitrary JSON webhook (Bark, custom relay, ...)
  macos       macOS Notification Center

Usage:
  python3 mailrelay.py --daemon        continuous IDLE listener
  python3 mailrelay.py --once          poll once, print new mail as JSON, mark watermark
  python3 mailrelay.py --notify-once   poll once and dispatch notifications
  python3 mailrelay.py --test          send a test notice to every configured sink
  python3 mailrelay.py --status        print current watermark state
"""

from __future__ import annotations

import argparse
import base64
import email
import hashlib
import hmac
import imaplib
import json
import os
import re
import select
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from email.header import decode_header
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.getenv("MAILRELAY_CONFIG") or (HERE / "config.json"))
STATE_PATH = Path(os.getenv("MAILRELAY_STATE") or (HERE / "state.json"))
# 日志路径：容器内走 /app/data（已挂 volume），本机保留原有的 macOS 位置
LOG_PATH = Path(os.getenv("MAILRELAY_LOG")
                or (Path.home() / "Library/Logs/mail-relay.log"))

SNIPPET_LIMIT = 700
MAX_FETCH_BYTES = 512 * 1024

# IDLE 单次保持时长的本地上限（秒）。
#
# ⚠️ 务必小于服务端自己的 IDLE 上限，否则服务端会先发 `* BYE` 再关连接，
#    而客户端还以为会话有效，直到超时往死 socket 写 `DONE` 才报
#    `EOF occurred in violation of protocol` / `[Errno 32] Broken pipe`。
#    实测阿里云企业邮（imap.qiye.aliyun.com）上限约 300s，这里留足余量。
IDLE_TIMEOUT = int(os.getenv("MAILRELAY_IDLE_TIMEOUT") or 180)
# 单次「读一行」允许的最长等待（秒）。这是兜底保险丝，正常路径不会触发——
# 正常的等待由 select 在外面做，见 _sock_readable() 的说明。
IDLE_READ_GRACE = 20
RECONNECT_BASE = 5
RECONNECT_MAX = 300
MAX_PER_ROUND = 25

imaplib._MAXLINE = 20_000_000


# ------------------------------ logging ------------------------------

def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# --------------------------- mime helpers ----------------------------

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def text(self):
        return "".join(self.parts)


def html_to_text(s: str) -> str:
    p = _HTMLStripper()
    try:
        p.feed(s)
        return p.text()
    except Exception:
        return s


def decode_mime(value) -> str:
    if not value:
        return ""
    try:
        out = []
        for chunk, enc in decode_header(value):
            if isinstance(chunk, bytes):
                out.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(chunk)
        return "".join(out).strip()
    except Exception:
        return str(value)


def to_text(payload: bytes, charset: str = None) -> str:
    if payload is None:
        return ""
    for cs in (charset, "utf-8", "gb18030", "big5", "latin-1"):
        if not cs:
            continue
        try:
            return payload.decode(cs, errors="strict")
        except Exception:
            continue
    return payload.decode("utf-8", errors="replace")


def normalize(text: str, limit: int = SNIPPET_LIMIT) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n… (已截断)"
    return text


def _flatten_addresses(raw_from: str) -> str:
    pairs = getaddresses([raw_from or ""])
    if not pairs:
        return raw_from or ""
    nice = []
    for name, addr in pairs:
        name = name.strip()
        nice.append("%s <%s>" % (name, addr) if name else addr)
    return ", ".join(nice)


def body_snippet(msg) -> str:
    plain = None
    rich = None
    # 🔴 charset 必须按分支分开存（2026-09-23 修）
    # 旧实现让 text/plain 与 text/html 两个分支共用同一个 `charset` 变量，
    # 于是「plain 部分 payload 为空、html 部分带 charset」时，plain 会误用
    # html 的字符集。这不会抛异常 —— to_text 的候选链里有 gb18030，
    # 几乎任意字节序列都能「成功」解码 —— 结果是安静地产出**乱码正文**。
    plain_cs = None
    rich_cs = None

    def grab(part):
        try:
            return part.get_payload(decode=True), part.get_content_charset()
        except Exception:
            return None, None

    if msg.is_multipart():
        for part in msg.walk():
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            ctype = part.get_content_type()
            payload, cs = grab(part)
            if ctype == "text/plain" and plain is None:
                plain, plain_cs = payload, cs
            elif ctype == "text/html" and rich is None:
                rich, rich_cs = payload, cs
            if plain:
                break
    else:
        payload, cs = grab(msg)
        if msg.get_content_type() == "text/html":
            rich, rich_cs = payload, cs
        else:
            plain, plain_cs = payload, cs

    text = ""
    if plain:
        text = to_text(plain, plain_cs)
    elif rich:
        text = html_to_text(to_text(rich, rich_cs))
    return normalize(text)


def build_notice(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw)
    subject = decode_mime(msg.get("Subject")) or "(无主题)"
    sender = _flatten_addresses(decode_mime(msg.get("From")))
    rcpt = _flatten_addresses(decode_mime(msg.get("To")))
    try:
        dt = parsedate_to_datetime(msg.get("Date"))
        datestr = dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        datestr = msg.get("Date") or ""

    body = body_snippet(msg)
    title = "新邮件 · %s" % (subject if len(subject) <= 60 else subject[:57] + "…")

    lines = [
        "**%s**" % subject,
        "",
        "> 发件人：%s" % (sender or "未知"),
        "> 收件人：%s" % (rcpt or "-"),
        "> 时间：%s" % datestr,
    ]
    if body:
        lines += ["", "---", "", body]

    return {
        "title": title,
        "text": "\n".join(lines),
        "subject": subject,
        "sender": sender,
        "recipient": rcpt,
        "date": datestr,
        "body": body,
    }


# ------------------------------ HTTP ---------------------------------

def post(url: str, data, ctype: str = "application/json", headers: dict = None,
         urlencoded: bool = False, timeout: int = 15):
    if isinstance(data, dict):
        if urlencoded:
            body = urllib.parse.urlencode(data).encode("utf-8")
        else:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    else:
        body = data.encode("utf-8") if isinstance(data, str) else data

    req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
    for k, v in (headers or {}).items():
        req.headers[k] = v
    # Deterministic: ignore env proxies (the app proxy may not exist under launchd).
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return True, "%s %s" % (resp.status, resp.read().decode("utf-8", "replace")[:200])
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def post_json(url, payload, headers=None, timeout=20):
    """POST JSON -> (ok, parsed_body, raw_text)."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                headers={"Content-Type": "application/json"})
    for k, v in (headers or {}).items():
        req.headers[k] = v
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return True, json.loads(raw), raw
            except Exception:
                return True, {}, raw
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        try:
            return False, json.loads(raw), raw
        except Exception:
            return False, {}, (raw or "HTTP %s" % e.code)
    except Exception as e:
        return False, {}, "%s: %s" % (type(e).__name__, e)


# ------------------------------ sinks --------------------------------

_DT_TOKEN = {"token": None, "expire": 0.0, "key": None}
_DT_USER = {}


def dingtalk_token(cfg):
    """换取并缓存企业内部应用的 accessToken（提前 5 分钟续期）。"""
    appkey = cfg.get("appkey")
    appsecret = cfg.get("appsecret")
    now = time.time()
    if (_DT_TOKEN["token"] and _DT_TOKEN["key"] == (appkey, appsecret)
            and _DT_TOKEN["expire"] - 300 > now):
        return _DT_TOKEN["token"], None
    ok, body, raw = post_json(
        "https://api.dingtalk.com/v1.0/oauth2/accessToken",
        {"appKey": appkey, "appSecret": appsecret})
    token = body.get("accessToken") if isinstance(body, dict) else None
    if not token:
        return None, "换取 accessToken 失败: %s" % (raw[:200])
    _DT_TOKEN.update(token=token,
                     expire=now + int(body.get("expireIn") or 7200),
                     key=(appkey, appsecret))
    return token, None


def dingtalk_userids(cfg, token):
    """把手机号解析成钉钉 userId（结果按会话缓存）。"""
    ids = list(cfg.get("user_ids") or [])
    for mobile in (cfg.get("mobiles") or []):
        if mobile in _DT_USER:
            if _DT_USER[mobile]:
                ids.append(_DT_USER[mobile])
            continue
        ok, body, raw = post_json(
            "https://oapi.dingtalk.com/topapi/v2/user/getbymobile"
            "?access_token=%s" % token,
            {"mobile": mobile})
        uid = ""
        if isinstance(body, dict):
            uid = (body.get("result") or {}).get("userid") or ""
        _DT_USER[mobile] = uid
        if uid:
            ids.append(uid)
        else:
            log("手机号 %s 未查到钉钉用户: %s" % (mobile, raw[:160]))
    seen, out = set(), []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def sink_dingtalk_app(cfg, title, text):
    """企业内部应用 -> 机器人批量单聊消息。"""
    token, err = dingtalk_token(cfg)
    if not token:
        return False, err
    userids = dingtalk_userids(cfg, token)
    if not userids:
        return False, "无接收人（mobiles / user_ids 均未命中）"
    msgkey = cfg.get("msg_key") or "sampleMarkdown"
    if msgkey == "sampleMarkdown":
        param = {"title": title, "text": text}
    else:
        param = {"content": text}
    ok, body, raw = post_json(
        "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
        {"robotCode": cfg.get("appkey"),
         "userIds": userids,
         "msgKey": msgkey,
         "msgParam": json.dumps(param, ensure_ascii=False)},
        headers={"x-acs-dingtalk-access-token": token})
    if not ok:
        return False, raw[:220]
    return True, "已投递给 %d 人" % len(userids)


def sink_dingtalk(cfg, title, text):
    if cfg.get("appkey") and cfg.get("appsecret"):
        return sink_dingtalk_app(cfg, title, text)
    url = cfg.get("webhook") or cfg.get("url")
    if not url:
        return False, "未配置 webhook / appkey"
    secret = cfg.get("secret") or ""
    if secret:
        ts = str(int(round(time.time() * 1000)))
        to_sign = ("%s\n%s" % (ts, secret)).encode("utf-8")
        digest = hmac.new(secret.encode("utf-8"), to_sign, hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest))
        sep = "&" if "?" in url else "?"
        url = "%s%stimestamp=%s&sign=%s" % (url, sep, ts, sign)

    # 安全加签以外的另一种校验方式：关键词。钉钉要求消息正文里必须包含它。
    keyword = cfg.get("keyword") or ""
    if keyword:
        if keyword not in text:
            text = "**%s**\n\n%s" % (keyword, text)
        if keyword not in title:
            title = "%s · %s" % (keyword, title)

    return post(url, {"msgtype": "markdown", "markdown": {"title": title, "text": text}})


def sink_wecom(cfg, title, text):
    url = cfg.get("webhook") or cfg.get("url")
    if not url:
        return False, "未配置 webhook"
    return post(url, {"msgtype": "markdown", "markdown": {"content": text}})


def sink_serverchan(cfg, title, text):
    key = cfg.get("sendkey") or cfg.get("key")
    if not key:
        return False, "未配置 SendKey"
    host = cfg.get("host") or "https://sctapi.ftqq.com"
    return post("%s/%s.send" % (host.rstrip("/"), key),
                {"title": title, "desp": text},
                ctype="application/x-www-form-urlencoded", urlencoded=True)


def sink_pushplus(cfg, title, text):
    token = cfg.get("token")
    if not token:
        return False, "未配置 token"
    return post("http://www.pushplus.plus/send", {
        "token": token, "title": title, "content": text,
        "template": cfg.get("template", "markdown"),
        "topic": cfg.get("topic", ""),
    })


def sink_onebot(cfg, title, text):
    url = cfg.get("url")
    if not url:
        return False, "未配置 OneBot HTTP 地址"
    payload = {"message": text}
    if cfg.get("user_id"):
        payload["user_id"] = cfg["user_id"]
    if cfg.get("group_id"):
        payload["group_id"] = cfg["group_id"]
    headers = {}
    if cfg.get("access_token"):
        headers["Authorization"] = "Bearer %s" % cfg["access_token"]
    return post(url, payload, headers=headers)


def sink_generic(cfg, title, text):
    url = cfg.get("url")
    if not url:
        return False, "未配置 url"
    return post(url, {"title": title, "text": text, "content": text},
                headers=cfg.get("headers") or {})


def sink_macos(cfg, title, text):
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    subj = cfg.get("subtitle") or ""
    body = esc(text)[:400]
    script = 'display notification "%s" with title "%s"%s' % (
        body, esc(title), (' subtitle "%s"' % esc(subj)) if subj else "")
    try:
        subprocess.run(["osascript", "-e", script], timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "ok"
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


SINKS = {
    "dingtalk": sink_dingtalk,
    "wecom": sink_wecom,
    "serverchan": sink_serverchan,
    "pushplus": sink_pushplus,
    "onebot": sink_onebot,
    "generic": sink_generic,
    "macos": sink_macos,
}


def _entries(spec):
    if spec is None:
        return []
    if isinstance(spec, dict):
        return [spec]
    if isinstance(spec, list):
        return [s for s in spec if isinstance(s, dict)]
    return []


def dispatch(cfg: dict, notice: dict) -> list:
    results = []
    notify = cfg.get("notify") or {}
    for name, fn in SINKS.items():
        for idx, entry in enumerate(_entries(notify.get(name))):
            if entry.get("enabled") is False:
                continue
            try:
                ok, info = fn(entry, notice["title"], notice["text"])
            except Exception as e:
                ok, info = False, "%s: %s" % (type(e).__name__, e)
            results.append({"sink": name, "index": idx, "ok": ok, "info": info})
            log("  -> %s[%d] %s | %s" % (name, idx, "OK " if ok else "FAIL", info))
    if not results:
        log("  !! 没有任何可用的推送通道")
    return results


# ------------------------------ state --------------------------------

def load_config() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_state() -> dict:
    try:
        if STATE_PATH.exists():
            with STATE_PATH.open("r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


# ------------------------------- IMAP --------------------------------

class IdleDead(Exception):
    """IDLE 期间底层连接已被服务端断开，本次会话没有正常收尾。

    与「本地超时正常退出」区分开：这种情况**不能**再往 socket 写 `DONE`
    （只会得到 EOF / Broken pipe 噪声），必须直接重连。
    """


def _enable_keepalive(sock) -> None:
    """打开 TCP keepalive，让内核帮忙探活，避免半开连接悄悄烂掉。"""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except Exception:
        return
    # 平台差异：Linux 用 TCP_KEEPIDLE/_KEEPINTVL/_KEEPCNT，
    # macOS 只有 TCP_KEEPALIVE（等价于 KEEPIDLE）。
    for opt, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPALIVE", 60),
                     ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        name = getattr(socket, opt, None)
        if name is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, name, val)
        except Exception:
            pass


def connect(cfg: dict):
    im = cfg["imap"]
    if im.get("ssl", True):
        M = imaplib.IMAP4_SSL(im["host"], im.get("port", 993))
    else:
        M = imaplib.IMAP4(im["host"], im.get("port", 143))
        try:
            M.starttls()
        except Exception:
            pass
    try:
        _enable_keepalive(M.sock)
    except Exception:
        pass
    M.login(im["user"], im["password"])
    return M


def current_max_uid(M) -> int:
    typ, dat = M.uid("SEARCH", None, "ALL")
    ids = dat[0].split() if dat and dat[0] else []
    return int(ids[-1]) if ids else 0


def fetch_new(M, last_uid: int):
    # 🔴 阿里云企业邮（imap.qiye.aliyun.com）**不实现** UID SEARCH 的范围语法：
    #   无论发 `UID SEARCH UID 12:*` 还是 `UID SEARCH 12:*`，服务端都返回
    #   当前最大 UID（`* SEARCH 11`）而非「大于 12 的 UID 列表」，等于把
    #   「取新邮件」静默变成「永远取不到」。表现为 last_event 停在某天不再动，
    #   而邮箱里其实一直有新邮件进来。这里改用 `UID SEARCH ALL` 拿全量 UID，
    #   在客户端过滤 > last_uid 的部分（与 current_max_uid 同一写法，已验证）。
    typ, dat = M.uid("SEARCH", None, "ALL")
    if typ != "OK":
        raise RuntimeError("UID SEARCH 失败: %s" % typ)
    ids = dat[0].split() if dat and dat[0] else []
    out = []
    for uid in ids:
        u = int(uid)
        if u <= last_uid:
            continue
        try:
            # NOTE: Aliyun IMAP rejects (RFC822.PEEK); (BODY.PEEK[]) works and also avoids \Seen.
            typ, md = M.uid("FETCH", uid, "(BODY.PEEK[])")
        except Exception as e:
            log("FETCH UID=%d 失败: %s" % (u, e))
            continue
        raw = None
        for item in md or []:
            if isinstance(item, tuple) and len(item) == 2:
                raw = item[1]
                break
        if raw is None:
            continue
        if len(raw) > MAX_FETCH_BYTES:
            raw = raw[:MAX_FETCH_BYTES]
        out.append((u, raw))
        if len(out) >= MAX_PER_ROUND:
            break
    return out


def _sock_readable(sock, timeout: float) -> bool:
    """等 socket 可读。True = 有数据（或 SSL 缓冲里已有解密数据）。

    🔴 为什么必须用 select，而不是 `sock.settimeout()` + `readline()`
    imaplib 的 `M.file` 是 `socket.makefile('rb')` 拿到的**缓冲对象**。
    `socket.SocketIO` 一旦发生读超时，就会置位内部标记 `_timeout_occurred`，
    此后**这个 file 对象永远读不了**，后续每次读都抛：
        OSError: cannot read from timed out object
    而这个标记只在同一个 SocketIO 的 `write()` 成功时才被清掉 ——
    imaplib 的 `send()` 是直接写 raw socket、根本不经过那个包装。
    于是：**一次读超时 = 这条 IMAP 连接彻底报废**。

    这正是线上现象的成因：每 180 秒准时出现一次
    「IDLE 收尾中断：cannot read from timed out object」，
    因为本地超时一到，M.file 就废了，连 DONE 的回应都读不回来。

    正确做法是把等待挪到外层：用 select 判断「现在该不该读」，
    只在真的有数据时才调 readline()，readline() 因此**永远不会超时**，
    连接可以一直健康地复用下去——这才是 IDLE 该有的样子。
    """
    try:
        # SSL 层可能已经把 TCP 数据解密并缓存了，这时 select 不会报可读
        if sock.pending():
            return True
    except Exception:
        pass
    try:
        r, _, _ = select.select([sock], [], [], timeout)
        return bool(r)
    except (OSError, ValueError):
        # select 本身出错（fd 已关等）：当作可读，让上层 readline 去暴露真因
        return True


def _idle_done(M, tag_s: str) -> bool:
    """结束 IDLE：发 DONE 并等 tagged OK。返回「连接是否仍然可用」。"""
    try:
        M.send(b"DONE\r\n")
    except Exception as e:
        log("IDLE 收尾写入失败：%s" % e)
        return False

    deadline = time.time() + IDLE_READ_GRACE
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            # 没在时限内等到 tagged OK。这**不足以判定连接已死**——
            # 交给下一轮 UID SEARCH 做真实验证即可，别在这里误杀。
            return True
        if not _sock_readable(M.sock, remaining):
            return True
        try:
            M.sock.settimeout(IDLE_READ_GRACE)
            line = M.readline()
        except Exception as e:
            log("IDLE 收尾中断：%s" % e)
            return False
        finally:
            try:
                M.sock.settimeout(None)
            except Exception:
                pass
        if not line:
            log("IDLE 收尾时连接已关闭")
            return False
        if line.decode("utf-8", "replace").lstrip().startswith(tag_s):
            return True


def idle_wait(M, timeout: int = IDLE_TIMEOUT):
    """以 IMAP IDLE 挂住连接，直到有事件 / 到达本地时限 / 服务端挂断。

    返回本轮收到的原始事件行列表。

    与旧版的区别：
      * 等待由 select 完成（见 _sock_readable），**不让 readline 超时**，
        因此连接可以跨多轮 IDLE 复用，不再每 3 分钟断一次；
      * 服务端 `* BYE` / EOF / 读错误 → 抛 :class:`IdleDead`，
        调用方直接重连，绝不往已经死掉的 socket 写 DONE；
      * 收到 EXISTS / EXPUNGE → 正常收尾后返回事件。
    """
    tag = M._new_tag()
    tag_s = tag.decode() if isinstance(tag, bytes) else str(tag)
    M.send(("%s IDLE\r\n" % tag_s).encode())
    try:
        M.sock.settimeout(IDLE_READ_GRACE)
        resp = M.readline()
    except Exception as e:
        raise IdleDead("IDLE 握手失败：%s" % e) from e
    finally:
        try:
            M.sock.settimeout(None)
        except Exception:
            pass
    # RFC 3501 的续行是 `+ idling`，但个别服务端只回一个 `+`，所以只判前缀。
    if not resp.startswith(b"+"):
        raise RuntimeError("IDLE 被拒绝: %r" % resp)

    events = []
    alive = True
    deadline = time.time() + timeout

    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            break                                   # 到点：走正常 DONE 收尾
        # 分段等待：这样对「服务端静默」和「到点收尾」都反应及时，
        # 也不会因为一次 long select 而错过 KeyboardInterrupt。
        if not _sock_readable(M.sock, min(remaining, 30.0)):
            continue

        try:
            M.sock.settimeout(IDLE_READ_GRACE)
            line = M.readline()
        except Exception as e:
            alive = False
            log("IDLE 读取中断：%s" % e)
            break
        finally:
            try:
                M.sock.settimeout(None)
            except Exception:
                pass

        if not line:
            alive = False                           # EOF：服务端已关闭
            log("IDLE 会话被服务端关闭（EOF）")
            break
        stripped = line.strip().upper()
        if stripped.startswith(b"* BYE") or stripped.startswith(b"BYE"):
            alive = False                           # 服务端主动挂断（多为 IDLE 超限）
            log("IDLE 被服务端挂断（BYE），立即重连")
            break
        if not stripped:
            continue                                # 心跳空行：不算事件
        events.append(line)
        if b"EXISTS" in stripped or b"EXPUNGE" in stripped:
            break

    if alive:
        alive = _idle_done(M, tag_s)

    if not alive:
        raise IdleDead("IMAP 连接已失效（服务端断连）")
    return events


# ------------------------------- modes -------------------------------

def poll_once(cfg: dict, notify: bool = False) -> list:
    state = load_state()
    last_uid = int(state.get("last_uid", 0))
    M = connect(cfg)
    notices = []
    try:
        typ, _ = M.select("INBOX", readonly=True)
        if typ != "OK":
            raise RuntimeError("SELECT INBOX 失败: %s" % typ)
        if last_uid == 0:
            last_uid = current_max_uid(M)
            state["last_uid"] = last_uid
            save_state(state)
            log("首次运行，水位设置为 UID=%d（历史邮件不推送）" % last_uid)
            return []
        new = fetch_new(M, last_uid)
        for uid, raw in new:
            info = build_notice(raw)
            info["uid"] = uid
            if notify:
                log("推送 UID=%d | %s" % (uid, info["title"]))
                dispatch(cfg, info)
            notices.append(info)
            last_uid = max(last_uid, uid)
        if new:
            state["last_uid"] = last_uid
            state["last_event"] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_state(state)
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return notices


def run_daemon(cfg: dict) -> None:
    state = load_state()
    last_uid = int(state.get("last_uid", 0))
    delay = RECONNECT_BASE
    idle_timeout = int((cfg.get("imap") or {}).get("idle_timeout") or IDLE_TIMEOUT)
    log("=== mail-relay 启动 (pid=%d) ===" % os.getpid())
    log("IDLE 单次保持上限 %ds（小于服务端上限，避免被 BYE 挂断）" % idle_timeout)
    while True:
        M = None
        try:
            M = connect(cfg)
            log("IMAP 已连接：%s@%s" % (cfg["imap"]["user"], cfg["imap"]["host"]))
            typ, _ = M.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError("SELECT INBOX 失败: %s" % typ)
            if last_uid == 0:
                last_uid = current_max_uid(M)
                state["last_uid"] = last_uid
                save_state(state)
                log("水位初始化 UID=%d，历史邮件不推送" % last_uid)
            delay = RECONNECT_BASE

            while True:
                try:
                    new = fetch_new(M, last_uid)
                except Exception as e:
                    log("拉取失败: %s" % e)
                    break
                if new:
                    for uid, raw in new:
                        try:
                            info = build_notice(raw)
                            log("新邮件 UID=%d | 来自 %s | %s" % (uid, info["sender"], info["subject"]))
                            dispatch(cfg, info)
                        except Exception as e:
                            log("推送 UID=%d 异常: %s" % (uid, e))
                        last_uid = max(last_uid, uid)
                    state["last_uid"] = last_uid
                    state["last_event"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    save_state(state)
                try:
                    events = idle_wait(M, idle_timeout)
                    if events:
                        for ev in events:
                            log("IDLE 事件: %s" % ev.decode("utf-8", "replace").strip())
                except IdleDead as e:
                    # 服务端挂断属于预期内的会话轮换，不是故障：静默重连即可。
                    log("IDLE 会话轮换：%s" % e)
                    break
                except Exception as e:
                    log("IDLE 异常，准备重连: %s" % e)
                    break
        except KeyboardInterrupt:
            log("收到中断信号，退出")
            return
        except Exception as e:
            log("连接层异常: %s: %s" % (type(e).__name__, e))
            log(traceback.format_exc().strip().replace("\n", " | "))
        finally:
            if M is not None:
                try:
                    M.logout()
                except Exception:
                    pass
        log("%d 秒后重连…" % delay)
        time.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX)


def test_notify(cfg: dict) -> None:
    notice = {
        "title": "mail-relay 联通测试",
        "text": "\n".join([
            "**mail-relay 联通测试**",
            "",
            "> 发件人：Smith <agent@localhost>",
            "> 收件人：%s" % cfg.get("imap", {}).get("user", ""),
            "> 时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
            "",
            "---",
            "",
            "如果你看到这条消息，说明该通道已经打通。",
        ]),
    }
    log("发送测试消息：%s" % notice["title"])
    dispatch(cfg, notice)


def status(cfg: dict) -> None:
    st = load_state()
    print(json.dumps({
        "mailbox": cfg.get("imap", {}).get("user"),
        "host": cfg.get("imap", {}).get("host"),
        "watermark_uid": st.get("last_uid"),
        "last_event": st.get("last_event"),
        "config_path": str(CONFIG_PATH),
        "state_path": str(STATE_PATH),
        "log_path": str(LOG_PATH),
        "configured_sinks": sorted(SINKS.keys()),
    }, ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description="IMAP -> IM channels relay")
    ap.add_argument("--daemon", action="store_true", help="常驻 IDLE 监听")
    ap.add_argument("--once", action="store_true", help="轮询一次并输出 JSON")
    ap.add_argument("--notify-once", action="store_true", help="轮询一次并推送")
    ap.add_argument("--test", action="store_true", help="向所有通道发测试消息")
    ap.add_argument("--status", action="store_true", help="打印状态")
    args = ap.parse_args()

    cfg = load_config()

    if args.status:
        status(cfg)
        return 0
    if args.test:
        test_notify(cfg)
        return 0
    if args.once:
        notices = poll_once(cfg, notify=False)
        print(json.dumps(notices, ensure_ascii=False, indent=2))
        return 0
    if args.notify_once:
        poll_once(cfg, notify=True)
        return 0
    run_daemon(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
