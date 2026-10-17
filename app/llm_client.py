"""
多模型 LLM 客户端：统一封装各 OpenAI 兼容平台，支持「主用 + 备用」自动切换。

用法：
    from app.llm_client import generate
    text = generate(messages=[...], purpose="generation")
"""
import logging
import threading
import time
from typing import List, Optional

from openai import (
    APIConnectionError,
    APITimeoutError,
    InternalServerError,
    OpenAI,
    RateLimitError,
)

from app import config

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 并发闸：同一 provider 同时最多允许 N 个请求在飞。
#
# 为什么必须有：批量制卡会用 ThreadPoolExecutor 起 12 个 worker，每个 worker
#   独立走「主用→备用」链路，结果 12 个请求同时砸向同一个 provider——
#   千问先集体超时，再集体切七牛 → 七牛 RPM 被打爆（429），再依次把
#   GitCode（额度尽）、vsllm、NVIDIA、OpenRouter 全踩一遍。
#   这是「请求侧放大」导致的全链路雪崩，光靠 provider 切换救不回来。
#
# 用 per-provider 信号量把并发压到一个安全水位，让多 worker 的请求
# 排队错峰，而不是同秒齐射。默认 3：对 RPM 型网关（七牛）足够温和，
#   又不至于把总吞吐压死。
# ---------------------------------------------------------------------------
_PROVIDER_SEMAPHORES: dict = {}
_SEM_LOCK = threading.Lock()
_PROVIDER_MAX_CONCURRENCY = 3


def _semaphore_for(name: str) -> threading.Semaphore:
    with _SEM_LOCK:
        sem = _PROVIDER_SEMAPHORES.get(name)
        if sem is None:
            sem = threading.Semaphore(_PROVIDER_MAX_CONCURRENCY)
            _PROVIDER_SEMAPHORES[name] = sem
        return sem


# ---------------------------------------------------------------------------
# 熔断器：一个 provider 连续失败 N 次后，短时间（冷却期）内直接跳过它，
# 不再让它排队阻塞后续 worker。
#
# 为什么必须有：信号量只能限制「同时几个请求在飞」，拦不住「坏 provider
# 占着队列让后面的 worker 干等它超时」。例如千问超时 15s，12 个 worker 会
# 排成 4 轮 × 15s = 60s 都在等千问，七牛/其它好模型全程空转。
# 熔断后，后续 worker 直接跳过坏 provider，立刻落到下一个可用模型。
#
# 用「滑动失败计数 + 冷却时间戳」实现，不引入外部依赖。冷却期保守 30s，
# 足够让一次批量制卡（约 1~2 分钟）内的坏 provider 只被试探一两次就熔断。
# ---------------------------------------------------------------------------
_PROVIDER_FAIL_STATE: dict = {}  # name -> {"fails": int, "open_until": float}
_CIRCUIT_LOCK = threading.Lock()
_CIRCUIT_FAIL_THRESHOLD = 2     # 连续失败 2 次即熔断
_CIRCUIT_COOLDOWN_SEC = 30.0    # 熔断冷却 30 秒


def _circuit_open(name: str) -> bool:
    """该 provider 是否处于熔断（应跳过）状态。"""
    st = _PROVIDER_FAIL_STATE.get(name)
    if not st:
        return False
    if time.time() < st["open_until"]:
        return True
    return False


def _record_success(name: str) -> None:
    with _CIRCUIT_LOCK:
        _PROVIDER_FAIL_STATE.pop(name, None)


def _record_failure(name: str) -> None:
    with _CIRCUIT_LOCK:
        st = _PROVIDER_FAIL_STATE.get(name)
        if st is None:
            st = {"fails": 0, "open_until": 0.0}
            _PROVIDER_FAIL_STATE[name] = st
        st["fails"] += 1
        if st["fails"] >= _CIRCUIT_FAIL_THRESHOLD:
            st["open_until"] = time.time() + _CIRCUIT_COOLDOWN_SEC
            st["fails"] = 0


def _report_health(name: str, ok: bool, latency_ms: float = 0.0, detail: str = "") -> None:
    """把供应商调用结果写进 admin.api_health（埋点，失败静默）。"""
    try:
        from app import admin
        admin.log_api_health(name, ok, latency_ms, detail)
    except Exception:
        pass


def _client_for(provider: "config.ModelProvider") -> OpenAI:
    """为某个服务构建 OpenAI 客户端（所有平台共用一套 SDK）。"""
    kwargs = {}
    # 少数网关（Cloudflare 前置的免费聚合站）会按 UA 指纹拦截请求，
    # 默认的 SDK UA 会被判成爬虫，直接返回 403 / error code 1010。
    ua = getattr(provider, "user_agent", None)
    if ua:
        kwargs["default_headers"] = {"User-Agent": ua}
    # 🔴 关掉 SDK 自带重试（默认 max_retries=2）：一次超时会连发 3 次，
    #    每次各等 timeout 秒，最坏一个 provider 就耗 3×timeout。
    #    我们有「多模型串行切换」兜底，不需要 SDK 在同一 provider 上死磕，
    #    立刻失败立刻切下一个，整体更快。
    kwargs["max_retries"] = 0
    return OpenAI(
        base_url=provider.base_url,
        api_key=provider.api_key,
        timeout=provider.timeout,
        **kwargs,
    )


# 🔴 平台「软失败」提示语：这些平台在额度耗尽 / 触发限流 / 余额不足时，
#   不返回 HTTP 错误，而是返回 200 + 一句提示文字当 content。
#   若不识别，这句话会被当卡片正文 / 质检结论直接吐给用户（血坑）。
#   命中的响应一律判失败，交给上层切换备用。
_PLATFORM_ERROR_MARKERS = (
    "额度已不足", "额度不足", "余额不足", "余额已不足",
    "token 额度", "token额度", "token 余额", "token余额",
    "quota exceeded", "quota limit", "insufficient quota", "insufficient balance",
    "rate limit", "too many requests", "请求过于频繁", "限流",
    "充值", "recharge", "top up", "out of credit", "no credit",
    "account balance", "api key is invalid", "invalid api key", "unauthorized",
)


def _looks_like_platform_error(text: str) -> bool:
    """判断一段正文是否其实是平台的错误/提示语，而不是模型真正产出的内容。"""
    t = text.strip().lower()
    if not t:
        return False
    # 错误提示通常很短；正文卡片不会短到只剩一句平台报错。
    if len(t) > 120:
        return False
    for m in _PLATFORM_ERROR_MARKERS:
        if m in t:
            return True
    return False


def _call_one(provider, messages, max_tokens, temperature) -> tuple:
    """调用单个服务，返回 (content, total_tokens)。抛出异常由上层切换备用。

    内部对「可重试」的瞬时故障（超时 / 限流 429 / 连接失败 / 上游 5xx）
    做一次带退避的重试；对「确定性」故障（空正文 / 平台软失败 / 4xx）不重试，
    立刻抛出让上层切下一个模型，避免在坏 provider 上死磕浪费时间。
    """
    client = _client_for(provider)
    # 🔴 reasoning 模型补偿：推理模型的思维链会占用 completion 预算，
    #    即使传了 enable_thinking=False，部分平台（NVIDIA/OpenRouter/七牛）
    #    仍会先吐一段 reasoning_content 再吐正文，导致正文还没写完就 hit
    #    max_tokens → finish_reason=length → 空正文。
    #    对 reasoning 模型把预算上调 60%（封顶 16k），给思维链留出余量，
    #    保证正文能写完。非推理模型不动，省 token。
    effective_max_tokens = max_tokens
    if provider.reasoning:
        effective_max_tokens = min(16000, int(max_tokens * 1.6))
    kwargs = dict(
        model=provider.model,
        messages=messages,
        max_tokens=effective_max_tokens,
        temperature=temperature,
    )
    # 关闭思维链：卡片生成不需要"思考"，思考既慢又烧 token。
    # 各平台字段名不一，用 extra_body 传常见写法，不支持的平台会忽略或报错后切换备用。
    # 🔴 用 should_suppress_thinking 而非直接看 reasoning：NVIDIA 是推理模型
    #    但不认 enable_thinking 参数（传了 400），由 suppress_thinking=False 跳过。
    if provider.should_suppress_thinking:
        kwargs["extra_body"] = {"enable_thinking": False}

    sem = _semaphore_for(provider.name)
    sem.acquire()
    try:
        # 第一次尝试
        try:
            return _do_call(client, provider, kwargs, effective_max_tokens)
        except _RetryableError as e:
            # 可重试故障：退避后重试一次，仍失败则上抛。
            time.sleep(0.6)
            try:
                return _do_call(client, provider, kwargs, effective_max_tokens)
            except _RetryableError:
                raise
    finally:
        sem.release()


class _RetryableError(RuntimeError):
    """标记「瞬时、可重试」的调用失败（超时 / 429 / 连接 / 5xx）。"""


def _do_call(client, provider, kwargs, max_tokens) -> tuple:
    """发起一次真实请求，把各种异常归一成 _RetryableError / 普通 RuntimeError。"""
    try:
        resp = client.chat.completions.create(**kwargs)
    except (APITimeoutError, APIConnectionError) as e:
        raise _RetryableError(f"{provider.name} 连接/超时: {str(e)[:80]}") from e
    except RateLimitError as e:
        raise _RetryableError(f"{provider.name} 限流(429): {str(e)[:80]}") from e
    except InternalServerError as e:
        raise _RetryableError(f"{provider.name} 上游 5xx: {str(e)[:80]}") from e

    # 统计 token 用量（用于积分计费）。各平台字段名可能不同，做兼容。
    tokens = 0
    usage = getattr(resp, "usage", None)
    if usage is not None:
        tokens = (getattr(usage, "total_tokens", 0)
                  or getattr(usage, "prompt_tokens", 0) + getattr(usage, "completion_tokens", 0))

    choice = resp.choices[0]
    msg = choice.message
    content = (getattr(msg, "content", "") or "").strip()
    finish = getattr(choice, "finish_reason", "")

    if not content:
        # 🔴 绝不拿 reasoning_content 当正文（旧实现就是那么干的）。
        #   推理模型在预算被思维链吃光 / 网关只回思维链时会把 content 留空，
        #   旧代码顺手把思维链当结果返回，用户最终拿到的卡片正文是
        #   `We need answer user says "回复：收到" means ...` 这种英文碎碎念，
        #   而且**全程不报错**，只能靠人肉发现。
        #   现在直接判本次调用失败 → 上层自动切换下一个模型；
        #   思维链只截一小段放进报错里，方便排查是哪个模型在犯病。
        reason = (getattr(msg, "reasoning_content", "") or "").strip()[:120]
        raise RuntimeError(
            f"{provider.name} 返回空正文(finish_reason={finish})"
            + (f"，仅有思维链: {reason}" if reason else "")
        )

    # 🔴 finish_reason=length 但 content 非空：正文大概率被 max_tokens 截断。
    #   对「严格 JSON 输出」的场景，被截断的 JSON 几乎必然解析失败。
    #   这是确定性故障（重试不改变 max_tokens 只会同样截断），直接判失败，
    #   让上层用更大的预算换一个模型重试，而不是把残缺 JSON 吞下去。
    if finish == "length":
        raise RuntimeError(
            f"{provider.name} 正文被截断(finish_reason=length)，已输出 {len(content)} 字符"
        )

    # 🔴 「软失败」防护：平台额度耗尽 / 限流时返回 200 + 一句提示语当 content。
    #   例：GitCode 额度用光返回 `每月token额度已不足`，HTTP 仍是 200，
    #   旧代码会把它当正常正文吐给用户（卡片正文变成这句提示）。判失败切备用。
    if _looks_like_platform_error(content):
        raise RuntimeError(
            f"{provider.name} 疑似返回平台错误提示（非正常正文）: {content[:80]}"
        )

    return content, int(tokens)


def generate(
    messages: List[dict],
    purpose: str = "generation",
    max_tokens: int = 2000,
    temperature: float = 0.3,
) -> str:
    """
    按 purpose 选择服务列表，依次尝试，失败自动切换下一个。

    返回：生成的文本字符串。（兼容旧接口，token 用量请用 generate_with_usage）
    """
    text, _ = generate_with_usage(messages, purpose, max_tokens, temperature)
    return text


def generate_with_usage(
    messages: List[dict],
    purpose: str = "generation",
    max_tokens: int = 2000,
    temperature: float = 0.3,
) -> tuple:
    """
    同 generate，但返回 (text, total_tokens)。

    total_tokens 为本次调用实际消耗的 token 数（prompt + completion）。
    若平台未返回 usage，则为 0，由上层按文本长度估算兜底。
    """
    if purpose == "quality":
        providers = config.QUALITY_PROVIDERS
    else:
        providers = config.GENERATION_PROVIDERS

    last_err: Optional[Exception] = None
    for provider in providers:
        if not provider.available:
            continue
        # 熔断检查：该 provider 刚连续失败过，冷却期内直接跳过，
        # 不让它占着队列让后面的 worker 干等它超时。
        if _circuit_open(provider.name):
            logger.warning("模型 %s 处于熔断冷却期，跳过", provider.name)
            continue
        t0 = time.time()
        try:
            out = _call_one(provider, messages, max_tokens, temperature)
            _record_success(provider.name)
            # 埋点：记录该供应商本次调用成功（后台 /status 用）
            _report_health(provider.name, True, (time.time() - t0) * 1000, "")
            return out
        except Exception as e:  # noqa: BLE001 —— 任何异常都切换备用
            last_err = e
            _record_failure(provider.name)
            _report_health(provider.name, False, (time.time() - t0) * 1000, str(e)[:200])
            logger.warning("模型 %s 调用失败，切换备用: %s", provider.name, str(e)[:120])

    # 全部失败
    raise RuntimeError(f"所有模型均调用失败，最后错误: {last_err}")
