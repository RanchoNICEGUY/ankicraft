#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""llm_client 回归：把「外壳」调到能确定性地造出各种畸形响应。

为什么这条要单独测（而不是只靠 scripts/test_api.py 打真接口）：
  test_api.py 打的是真模型，只能证明「此刻这几家是通的」，
  证明不了**响应畸形时我们会怎么处理**——而线上真正会出事的就是这一类：
    · 网关只回思维链、不回正文（实测 121628 在预算偏小时就是这样）；
    · content 为空但 finish_reason=stop。
  旧实现遇到空正文会**默默把 reasoning_content 当正文返回**，
  用户拿到的卡片正文是 `We need answer user says ...` 这种英文碎碎念，
  全程不报错、不进日志，只能靠人肉发现。所以这里把那条路钉死：
  空正文 → 抛异常 → 上层切备用模型。

跑法：.venv/bin/python scripts/test_llm_client.py
"""

import sys
import types
from pathlib import Path

from openai import APITimeoutError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app import llm_client  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    pad = " " * max(1, 62 - len(name))
    print("  %s%s%s%s" % (name, pad, "PASS" if ok else "FAIL", ("  " + str(detail)) if detail else ""))


class _Msg:
    def __init__(self, content, reasoning=None):
        self.content = content
        if reasoning is not None:
            self.reasoning_content = reasoning


class _Choice:
    def __init__(self, msg, finish="stop"):
        self.message = msg
        self.finish_reason = finish


class _Resp:
    def __init__(self, choice, tokens=123):
        self.choices = [choice]
        self.usage = types.SimpleNamespace(total_tokens=tokens)


class _FakeCompletions:
    def __init__(self, resp):
        self._resp = resp
        self.last_kwargs = None

    def create(self, **kwargs):
        self.last_kwargs = kwargs
        return self._resp


class _FakeClient:
    """假的 OpenAI 客户端：把固定响应交回去，并记下收到的参数。"""

    def __init__(self, resp):
        self.chat = types.SimpleNamespace(completions=_FakeCompletions(resp))


def with_fake(resp):
    """把 llm_client._client_for 换成返回假客户端，返回 (provider, 假 completions)。"""
    holder = {}

    def _factory(provider):
        c = _FakeClient(resp)
        holder["provider"] = provider
        holder["completions"] = c.chat.completions
        return c

    llm_client._client_for = _factory
    return holder


def main():
    orig = llm_client._client_for
    prov = config.ModelProvider("测试家", "http://x/v1", "k", "m", reasoning=True)

    print("== 1. 空正文必须判失败，绝不拿思维链顶替 ==")
    h = with_fake(_Resp(_Choice(_Msg("", reasoning="We need answer user says '收到'"))))
    try:
        out = llm_client._call_one(prov, [{"role": "user", "content": "hi"}], 64, 0.3)
        check("空正文 + 有思维链 → 抛异常", False, "竟然返回了 %r" % (out,))
    except RuntimeError as e:
        check("空正文 + 有思维链 → 抛异常", True)
        check("报错里点明是哪个模型", "测试家" in str(e), str(e)[:70])
        check("报错里带上思维链片段（便于排查）", "We need answer" in str(e))
        check("报错里带 finish_reason", "stop" in str(e))
    except Exception as e:  # noqa: BLE001
        check("空正文 + 有思维链 → 抛异常", False, "抛的是 %s" % type(e).__name__)

    print("== 2. 空白字符也算空 ==")
    with_fake(_Resp(_Choice(_Msg("   \n\t "))))
    try:
        llm_client._call_one(prov, [], 64, 0.3)
        check("纯空白正文 → 抛异常", False)
    except RuntimeError:
        check("纯空白正文 → 抛异常", True)

    print("== 3. 正常正文原样返回，并带 token 用量 ==")
    with_fake(_Resp(_Choice(_Msg("  光合作用是……  ")), tokens=456))
    txt, tk = llm_client._call_one(prov, [], 2000, 0.3)
    check("正常正文：去首尾空白后返回", txt == "光合作用是……", repr(txt))
    check("正常正文：token 用量透传", tk == 456, tk)

    print("== 3b. 平台「软失败」提示语必须判失败，绝不吐给用户 ==")
    # GitCode 额度耗尽会返回 HTTP 200 + content='每月token额度已不足'，
    # 旧代码把它当正常正文，卡片正文就变成这句提示。这里钉死：判失败切备用。
    for bad in ["每月token额度已不足", "余额不足，请充值", "Rate limit reached for RPM",
                "insufficient quota", "账户余额不足"]:
        with_fake(_Resp(_Choice(_Msg(bad))))
        try:
            llm_client._call_one(prov, [], 2000, 0.3)
            check("软失败提示「%s」→ 抛异常" % bad[:16], False, "竟当正文返回了")
        except RuntimeError as e:
            check("软失败提示「%s」→ 抛异常" % bad[:16], "测试家" in str(e), str(e)[:60])
    # 正常中文正文（哪怕含「不足」二字）不能被误伤
    with_fake(_Resp(_Choice(_Msg("这个知识点记忆强度不足，需要间隔重复"))))
    txt2, _ = llm_client._call_one(prov, [], 2000, 0.3)
    check("正常正文（含「不足」二字）不被误判", txt2 == "这个知识点记忆强度不足，需要间隔重复", repr(txt2))
    # 长正文（>120 字）即使含提示词也不误判
    with_fake(_Resp(_Choice(_Msg("余额" + "足" * 200))))
    txt3, _ = llm_client._call_one(prov, [], 2000, 0.3)
    check("超长正文不被软失败误判", len(txt3) > 120)

    print("== 4. reasoning=True 的家必须带 enable_thinking=False ==")
    with_fake(_Resp(_Choice(_Msg("ok"))))
    h = with_fake(_Resp(_Choice(_Msg("ok"))))
    llm_client._call_one(prov, [], 2000, 0.3)
    sent = h["completions"].last_kwargs or {}
    check("reasoning 家：extra_body.enable_thinking=False",
          (sent.get("extra_body") or {}).get("enable_thinking") is False, sent.get("extra_body"))

    prov2 = config.ModelProvider("非推理家", "http://x/v1", "k", "m")
    h2 = with_fake(_Resp(_Choice(_Msg("ok"))))
    llm_client._call_one(prov2, [], 2000, 0.3)
    sent2 = h2["completions"].last_kwargs or {}
    check("非推理家：不传 extra_body（部分平台传了会 400）",
          "extra_body" not in sent2, sent2.get("extra_body"))

    print("== 5. UA 只在配置了才注入 ==")
    ua_prov = config.ModelProvider("UA家", "http://x/v1", "k", "m",
                                  user_agent=config.BROWSER_UA)
    client = orig(ua_prov)          # 真的建一次，确认 default_headers 被接受
    hdrs = getattr(client, "default_headers", None) or {}
    check("_client_for：配置了 UA 就进 default_headers",
          hdrs.get("User-Agent") == config.BROWSER_UA,
          "UA=%r" % hdrs.get("User-Agent"))
    plain = orig(prov)              # 未配置 UA → 应保持 SDK 自带的默认 UA
    plain_ua = (getattr(plain, "default_headers", None) or {}).get("User-Agent", "")
    # 注意：OpenAI SDK 自己就会塞一个 `OpenAI/Python x.y.z`，所以不能断言
    # 「没有 User-Agent」——那永远是假失败。要断言的是「没被我们改成浏览器 UA」。
    check("_client_for：未配置 UA 时保持 SDK 默认（不冒充浏览器）",
          plain_ua != config.BROWSER_UA,
          "UA=%r" % plain_ua)
    check("121628 家确实配了 UA（Cloudflare 1010 的解药）",
          any(p.user_agent for p in config.GENERATION_PROVIDERS
              if p.name.startswith("121628")))

    print("== 6. 全部主力为空的链路：异常能冒到上层 ==")
    llm_client._client_for = lambda p: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        llm_client.generate_with_usage([{"role": "user", "content": "x"}], purpose="generation")
        check("所有 provider 都失败 → 上抛 RuntimeError", False, "没抛")
    except RuntimeError as e:
        check("所有 provider 都失败 → 上抛 RuntimeError", "boom" in str(e), str(e)[:60])

    llm_client._client_for = orig

    print("== 7. finish_reason=length 但 content 非空：判失败（JSON 被截断） ==")
    h = with_fake(_Resp(_Choice(_Msg("[{\"front\":\"完整", reasoning=None), finish="length")))
    try:
        llm_client._call_one(prov, [], 2000, 0.3)
        check("截断正文(finish=length) → 抛异常", False, "竟当完整正文返回了")
    except RuntimeError as e:
        check("截断正文(finish=length) → 抛异常", "截断" in str(e), str(e)[:70])

    print("== 8. 瞬时故障（超时/429）→ 带退避重试一次，第二次成功即返回 ==")
    # 让 _do_call 第一次抛 _RetryableError，第二次成功。这里直接 monkeypatch
    # llm_client._RetryableError 相关路径：用一个会「第一次失败第二次成功」的假 client。
    calls = {"n": 0}

    class _FlakyCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise APITimeoutError(request=object())
            return _Resp(_Choice(_Msg("第二次成功了")))

    class _FlakyClient:
        def __init__(self):
            self.chat = types.SimpleNamespace(completions=_FlakyCompletions())

    llm_client._client_for = lambda p: _FlakyClient()
    try:
        txt, _ = llm_client._call_one(prov, [], 2000, 0.3)
        check("超时后重试一次成功返回", txt == "第二次成功了", repr(txt))
        check("确实重试了（调用 2 次）", calls["n"] == 2, calls["n"])
    except Exception as e:  # noqa: BLE001
        check("超时后重试一次成功返回", False, "%s: %s" % (type(e).__name__, str(e)[:60]))

    llm_client._client_for = orig

    print("-" * 70)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：%s" % ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
