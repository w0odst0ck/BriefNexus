"""通用重试策略：指数退避 + 尊重服务端 ``Retry-After``。

用途：
    各采集器都在重复写「429 等多久、5xx 重试几次」。这里只保留站点无关的
    重试机制；哪个状态码该重试、业务上怎么解析响应，仍由应用层决定。

用法::

    from briefnexus.antiblock import RetryPolicy, RetryableError, with_retry

    policy = RetryPolicy(max_retries=2, base=1.0, cap=30.0)
    resp = with_retry(lambda: sess.get(url), policy)

    # 或者在自定义逻辑里主动标记「这个错值得重试」
    raise RetryableError("临时 TLS 失败", retry_after=2.0)

设计取舍：
    - 只重试两类东西：调用方显式抛出的 ``RetryableError``、以及 requests 的
      网络异常。业务代码的 ``ValueError`` 之类必须原样冒泡——把 bug 吞成
      「重试三次后成功」是最难排查的故障。
    - ``Retry-After`` 只解析 delta-seconds 形式（多数 API 用它）；HTTP-date
      形式返回 None，退回到指数退避，避免为了一个少见格式引入日期解析分支。
    - 指数项用 ``2.0 ** min(attempt, 60)``，防止恶意/异常大的 attempt 构造出
      巨型整数把 CPU 拖死；反正最终都会被 cap 截断。
"""
from __future__ import annotations

import math
import random
import time

import requests

# 网络层可重试异常：requests 会把底层 socket/连接错误包装成 RequestException；
# 少数场景（比如裸 socket 代码）会直接抛内置异常，也一并接住。
_NETWORK_ERRORS = (requests.RequestException, TimeoutError, ConnectionError)


class RetryableError(Exception):
    """调用方主动抛出的「这个错误值得重试」信号。

    可选携带 ``retry_after``（秒）：服务端若已给出等待时间，``with_retry`` 会
    优先听它的（仍受 policy 的 cap 约束）。
    """

    def __init__(self, message: str = "", retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class RetryPolicy:
    """通用重试策略（无状态，因此天然线程安全）。

    为什么 429 不重试：
        429 = 服务端在说「你太快了」。此时重试等于告诉风控「我是脚本」
        （人才不会死磕），会把限制从「请求层降速」升级成「内容层弹验证码」。
        正确做法是退让：降低该域名的 QPS、冷却当前代理、让调用方稍后再来。
        5xx 才是「服务端故障」，与我们行为无关，值得重试。
    """

    def __init__(
        self,
        max_retries: int = 2,
        base: float = 1.0,
        cap: float = 30.0,
        jitter_ratio: float = 0.2,
        # ⚠️ 429 **不在**重试列表。见下方"为什么 429 不重试"。
        retry_on_status: tuple = (500, 502, 503, 504),
    ):
        if max_retries < 0:
            raise ValueError("max_retries 不能为负")
        if base < 0 or cap < 0:
            raise ValueError("base / cap 不能为负")
        if jitter_ratio < 0:
            raise ValueError("jitter_ratio 不能为负")

        self.max_retries = int(max_retries)
        self.base = float(base)
        self.cap = float(cap)
        self.jitter_ratio = float(jitter_ratio)
        self.retry_on_status = tuple(int(s) for s in retry_on_status)

    def should_retry(
        self,
        status: int | None,
        attempt: int,
        exc: Exception | None = None,
    ) -> bool:
        """是否该重试。``attempt`` 从 0 开始（0 表示第一次失败后）。

        - 已达 ``max_retries`` 上限 → 不再重试；
        - 传了异常时只看异常类型（``RetryableError`` / 网络异常），不看 status；
        - 没传异常时看 status 是否在 ``retry_on_status`` 里。
        """
        if attempt >= self.max_retries:
            return False
        if exc is not None:
            return isinstance(exc, (RetryableError, *_NETWORK_ERRORS))
        if status is None:
            return False
        return status in self.retry_on_status

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        """本次重试该等多久（秒）。

        有 ``Retry-After`` 时优先听服务端的（受 cap 约束）；否则用
        ``base * 2**attempt``，封顶 cap，再乘 ``(1 ± jitter_ratio)`` 抖动。
        """
        if retry_after is not None:
            seconds = float(retry_after)
            if not math.isfinite(seconds):
                return 0.0
            return max(0.0, min(seconds, self.cap))

        safe_attempt = max(0, int(attempt))
        backoff = min(self.base * (2.0 ** min(safe_attempt, 60)), self.cap)
        if self.jitter_ratio:
            backoff *= 1.0 + random.uniform(-self.jitter_ratio, self.jitter_ratio)
        return max(0.0, backoff)

    @staticmethod
    def parse_retry_after(headers) -> float | None:
        """从响应头解析 ``Retry-After``（只支持 delta-seconds 形式）。

        非法值、缺失、HTTP-date、NaN/inf 都返回 None，让调用方走指数退避。
        """
        if headers is None:
            return None

        raw = None
        try:
            raw = headers.get("Retry-After")
        except AttributeError:
            return None
        if raw is None:
            # 普通 dict 可能是小写或混合大小写，逐项比对一次。
            try:
                items = headers.items()
            except AttributeError:
                return None
            for name, value in items:
                if isinstance(name, str) and name.lower() == "retry-after":
                    raw = value
                    break

        if raw is None or isinstance(raw, (list, tuple)):
            return None
        try:
            seconds = float(str(raw).strip())
        except (TypeError, ValueError):
            return None
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)


def _status_of(result) -> int | None:
    """从响应对象里取状态码；bool 是 int 子类，要排除。"""
    status = getattr(result, "status_code", None)
    if status is None:
        status = getattr(result, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def _headers_of(result):
    return getattr(result, "headers", None)


def _notify(on_retry, attempt: int, delay: float, outcome) -> None:
    """通知回调，签名固定为 (attempt, delay, outcome)。

    outcome 是响应对象或异常对象，方便调用方打日志/埋点。回调自己抛错就让它抛，
    不在这里吞掉。
    """
    if on_retry is not None:
        on_retry(attempt, delay, outcome)


def with_retry(fn, policy: RetryPolicy | None = None, on_retry=None):
    """执行 ``fn``，按 ``policy`` 重试。

    两种失败信号：
      1. ``fn`` 抛 ``RetryableError`` 或网络异常；
      2. ``fn`` 返回带 ``status`` / ``status_code`` 的对象。

    重试次数耗尽后：异常继续往上抛；可重试状态码则返回最后一次响应，交给
    调用方判断（这里不替业务决定「最终失败」长什么样）。
    """
    policy = policy or RetryPolicy()
    attempt = 0

    while True:
        try:
            result = fn()
        except RetryableError as exc:
            if not policy.should_retry(None, attempt, exc):
                raise
            delay = policy.delay_for(attempt, getattr(exc, "retry_after", None))
            _notify(on_retry, attempt, delay, exc)
            time.sleep(delay)
            attempt += 1
            continue
        except _NETWORK_ERRORS as exc:
            if not policy.should_retry(None, attempt, exc):
                raise
            delay = policy.delay_for(attempt, getattr(exc, "retry_after", None))
            _notify(on_retry, attempt, delay, exc)
            time.sleep(delay)
            attempt += 1
            continue

        status = _status_of(result)
        if status is None or not policy.should_retry(status, attempt, None):
            return result

        retry_after = RetryPolicy.parse_retry_after(_headers_of(result))
        delay = policy.delay_for(attempt, retry_after)
        _notify(on_retry, attempt, delay, result)
        time.sleep(delay)
        attempt += 1
