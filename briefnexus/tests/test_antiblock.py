"""antiblock 工具集测试 — 不依赖网络，只用 mock 和短睡眠。

覆盖任务书里列出的 15 项验收点，另加少量边界用例（with_retry 集成、
代理 URL 补 scheme、非 Chromium 不发 hints）。
"""
from __future__ import annotations

import threading
import time
from unittest import mock

import pytest
import requests

from briefnexus.antiblock import (
    ProxyPool,
    RetryableError,
    RetryPolicy,
    SessionFactory,
    Throttle,
    ThrottledSession,
    UserAgentPool,
    with_retry,
)

_WIN_CHROME_131 = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _FakeResponse:
    """最小响应桩：with_retry 只认 status_code / headers。"""

    def __init__(self, status_code: int, headers: dict | None = None):
        self.status_code = status_code
        self.headers = headers or {}


# ---------------------------------------------------------------------------
# Throttle
# ---------------------------------------------------------------------------


def test_throttle_same_key_waits_min_interval():
    """同 key 连续两次 wait()，第二次至少睡到 min_interval。"""
    throttle = Throttle(min_interval=0.08, jitter=0.0)
    throttle.wait("a")
    start = time.monotonic()
    slept = throttle.wait("a")
    elapsed = time.monotonic() - start

    assert slept >= 0.06
    assert elapsed >= 0.06


def test_throttle_keys_are_isolated():
    """a 还在节流窗口内时，全新的 b 不应被拖慢。"""
    throttle = Throttle(min_interval=0.2, jitter=0.0)
    throttle.wait("a")
    assert throttle.next_delay("a") > 0
    assert throttle.next_delay("b") == 0

    start = time.monotonic()
    slept = throttle.wait("b")
    elapsed = time.monotonic() - start

    assert slept == 0
    assert elapsed < 0.1


def test_throttle_next_delay_does_not_sleep():
    """next_delay() 只计算，不阻塞。"""
    throttle = Throttle(min_interval=5.0)
    throttle.record("x")

    start = time.monotonic()
    delay = throttle.next_delay("x")
    elapsed = time.monotonic() - start

    assert delay > 4.0
    assert elapsed < 0.05


def test_throttle_is_thread_safe():
    """10 线程并发 wait()，不崩溃且调用次数不丢。"""
    throttle = Throttle(min_interval=0.005, jitter=0.0)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            for _ in range(3):
                throttle.wait(f"key-{index % 2}")
        except BaseException as exc:  # 线程里的异常不会自动冒泡，先收集
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert sum(item["calls"] for item in throttle.stats().values()) == 30


# ---------------------------------------------------------------------------
# RetryPolicy
# ---------------------------------------------------------------------------


def test_retry_policy_respects_retry_after():
    """429 带 Retry-After 时优先听服务端（仍受 cap 约束）。"""
    policy = RetryPolicy(base=1.0, cap=30.0, jitter_ratio=0.0)
    assert policy.delay_for(0, retry_after=7.0) == 7.0
    assert policy.delay_for(0, retry_after=999.0) == 30.0


def test_retry_policy_parse_retry_after_invalid_returns_none():
    assert RetryPolicy.parse_retry_after(None) is None
    assert RetryPolicy.parse_retry_after({}) is None
    assert RetryPolicy.parse_retry_after({"Retry-After": "abc"}) is None
    assert RetryPolicy.parse_retry_after({"Retry-After": ""}) is None
    assert (
        RetryPolicy.parse_retry_after(
            {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}
        )
        is None
    )
    # 合法 delta-seconds 形式（大小写不敏感）
    assert RetryPolicy.parse_retry_after({"retry-after": "12.5"}) == 12.5


def test_retry_policy_stops_after_max_retries():
    policy = RetryPolicy(max_retries=2)
    # 5xx 是服务端故障，值得重试
    assert policy.should_retry(500, 0) is True
    assert policy.should_retry(503, 1) is True
    assert policy.should_retry(500, 2) is False
    assert policy.should_retry(404, 0) is False
    # 只重试 RetryableError / 网络异常，普通业务异常一律不重试
    assert policy.should_retry(None, 0, ValueError("bug")) is False
    assert policy.should_retry(None, 0, RetryableError("temp")) is True
    assert policy.should_retry(None, 0, requests.ConnectionError("断网")) is True


def test_retry_policy_backoff_grows_and_caps():
    policy = RetryPolicy(base=1.0, cap=5.0, jitter_ratio=0.0)
    assert policy.delay_for(0) == 1.0
    assert policy.delay_for(1) == 2.0
    assert policy.delay_for(2) == 4.0
    assert policy.delay_for(3) == 5.0
    assert policy.delay_for(20) == 5.0


# ---------------------------------------------------------------------------
# UserAgentPool
# ---------------------------------------------------------------------------


def test_useragent_hints_match_ua_version():
    """sec-ch-ua 的大版本必须和 UA 里的 Chrome 版本一致。"""
    hints = UserAgentPool.hints_for(_WIN_CHROME_131)
    assert hints["sec-ch-ua"] == '"Chromium";v="131", "Not_A Brand";v="24"'
    assert hints["sec-ch-ua-mobile"] == "?0"
    assert hints["sec-ch-ua-platform"] == '"Windows"'


def test_useragent_macos_and_linux_platform():
    mac = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
    )
    linux = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    assert UserAgentPool.hints_for(mac)["sec-ch-ua-platform"] == '"macOS"'
    assert '"Chromium";v="133"' in UserAgentPool.hints_for(mac)["sec-ch-ua"]
    assert UserAgentPool.hints_for(linux)["sec-ch-ua-platform"] == '"Linux"'


def test_useragent_rotate_false_always_first():
    pool = UserAgentPool(agents=["UA-A", "UA-B", "UA-C"], rotate=False)
    assert {pool.pick() for _ in range(10)} == {"UA-A"}


def test_useragent_non_chromium_has_no_hints():
    """给 Firefox 发 Chromium 的 Client Hints 等于自报身份，应当不发。"""
    firefox = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0"
    assert UserAgentPool.hints_for(firefox) == {}


# ---------------------------------------------------------------------------
# ProxyPool
# ---------------------------------------------------------------------------


def test_proxy_pool_empty_returns_none():
    assert ProxyPool().pick() is None
    assert ProxyPool(proxies=[]).requests_proxies() is None


def test_proxy_pool_cooldown_after_failures():
    proxy = "http://127.0.0.1:1"
    pool = ProxyPool(proxies=[proxy], cooldown=60.0, fail_threshold=3)
    for _ in range(3):
        pool.report_fail(proxy)

    assert pool.pick() is None
    stats = pool.stats()[proxy]
    assert stats["available"] is False
    assert stats["cooldown_until"] is not None


def test_proxy_pool_recovers_after_cooldown():
    proxy = "http://127.0.0.1:1"
    pool = ProxyPool(proxies=[proxy], cooldown=0.05, fail_threshold=1)
    pool.report_fail(proxy)
    assert pool.pick() is None

    time.sleep(0.1)

    assert pool.pick() == proxy
    assert pool.stats()[proxy]["available"] is True


def test_proxy_pool_requests_proxies_adds_scheme():
    pool = ProxyPool(proxies=["127.0.0.1:7890"])
    assert pool.requests_proxies() == {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
    }


# ---------------------------------------------------------------------------
# SessionFactory / ThrottledSession
# ---------------------------------------------------------------------------


def test_session_factory_build_headers():
    factory = SessionFactory(
        ua_pool=UserAgentPool(agents=[_WIN_CHROME_131], rotate=False),
        proxy_pool=ProxyPool(),
        throttle=Throttle(min_interval=0.0),
        default_headers={"X-Default": "1"},
    )
    session = factory.build(headers={"X-Extra": "2"}, cookies={"sid": "abc"})

    assert isinstance(session, requests.Session)
    assert isinstance(session, ThrottledSession)
    assert session.headers["User-Agent"] == _WIN_CHROME_131
    assert session.headers["sec-ch-ua"] == '"Chromium";v="131", "Not_A Brand";v="24"'
    assert session.headers["sec-ch-ua-platform"] == '"Windows"'
    assert session.headers["X-Default"] == "1"
    assert session.headers["X-Extra"] == "2"
    assert session.cookies.get("sid") == "abc"


def test_throttled_session_calls_throttle():
    """request() 必须先用 host 作为 key 走一次节流。"""
    throttle = mock.Mock()
    throttle.wait.return_value = 0.0
    session = ThrottledSession(
        throttle=throttle,
        retry_policy=RetryPolicy(max_retries=0, base=0.0, jitter_ratio=0.0),
    )
    response = _FakeResponse(200)

    with mock.patch.object(requests.Session, "request", return_value=response) as base:
        got = session.request("GET", "https://example.com/path?q=1")

    assert got is response
    throttle.wait.assert_called_once_with("example.com")
    base.assert_called_once()


def test_throttled_session_reports_proxy_health():
    """代理成功/失败要回报给池子。"""
    proxy = "http://127.0.0.1:1"
    pool = ProxyPool(proxies=[proxy], fail_threshold=1, cooldown=60.0)
    session = ThrottledSession(
        throttle=Throttle(min_interval=0.0),
        proxy_pool=pool,
        retry_policy=RetryPolicy(max_retries=0),
    )

    with mock.patch.object(
        requests.Session, "request", return_value=_FakeResponse(200)
    ):
        session.request("GET", "https://example.com/")
    assert pool.stats()[proxy]["ok"] == 1

    with mock.patch.object(
        requests.Session, "request", return_value=_FakeResponse(503)
    ):
        session.request("GET", "https://example.com/")
    assert pool.stats()[proxy]["fail"] == 1


# ---------------------------------------------------------------------------
# with_retry 集成
# ---------------------------------------------------------------------------


def test_with_retry_retries_retryable_error_then_succeeds():
    calls = {"n": 0}
    policy = RetryPolicy(max_retries=2, base=0.0, jitter_ratio=0.0)

    def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RetryableError("临时失败")
        return "ok"

    assert with_retry(fn, policy) == "ok"
    assert calls["n"] == 3


def test_with_retry_honours_retry_after_header():
    """Retry-After 只对可重试的 5xx 生效；429 本身不进入重试。"""
    responses = [
        _FakeResponse(503, {"Retry-After": "0"}),
        _FakeResponse(200),
    ]
    seen: list[tuple] = []

    def fn():
        return responses.pop(0)

    result = with_retry(
        fn,
        RetryPolicy(max_retries=2, base=100.0, jitter_ratio=0.0),
        on_retry=lambda attempt, delay, outcome: seen.append((attempt, delay)),
    )

    assert result.status_code == 200
    assert seen == [(0, 0.0)]


def test_with_retry_does_not_swallow_plain_exceptions():
    def fn():
        raise ValueError("这是 bug，不该重试")

    with pytest.raises(ValueError):
        with_retry(fn, RetryPolicy(max_retries=3, base=0.0))


def test_429_is_never_retried():
    """429 是「退让」信号不是「重试」信号。

    重试会让风控把限制从「限速」升级到「验证码」，见 RetryPolicy docstring。
    """
    policy = RetryPolicy(max_retries=5)
    assert policy.should_retry(429, 0) is False
    assert policy.should_retry(429, 3) is False
